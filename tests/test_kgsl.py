"""Offline checks for both native GPU profiles and the desktop consumer."""
from contextlib import contextmanager
import csv
import io
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import gpu_counters as gpu
import kgsl
import MobilePerfMonitor as app


def packet(ms, **events):
    pairs = " ".join("%s=%d" % item for item in events.items())
    return ("A650v1 %d %s\r\n" % (ms * 1000000, pairs)).encode()


def a730(ms, **events):
    return packet(ms, **events).replace(b"A650v1", b"A730v1")


def axi(ms, always, a, b):
    return ("axi %d %d %d %d\n" % (ms * 1000000, always, a, b)).encode()


def init730(**errors):
    status = dict.fromkeys(sorted(kgsl.RAW_730), 0)
    status.update(errors)
    return ("init A730v1 max_hz=0 max_errno=13 " +
            " ".join("%s=%d" % entry for entry in status.items()) + "\n").encode()


def switch_line(stage="enable", **kwargs):
    fields = dict(before=0, before_errno=0, open_errno=0, write_result=1,
                  write_errno=0, close_errno=0, after=1, after_errno=0)
    fields.update(kwargs)
    return ("perfcounter " + stage + " " +
            " ".join("%s=%d" % entry for entry in fields.items()) + "\n").encode()


class KgslTests(unittest.TestCase):
    def test_reset_interrupts_only_polygon_window(self):
        for make in (packet, a730):
            samples = [make(1000 + i * 500, input_prims=v, cp=100*i)
                       for i,v in enumerate((200, 1000, 10, 10, 310))]
            timing = {}
            windows = list(kgsl.windows(kgsl.snapshots(samples), lambda: 1, timing))
            self.assertEqual(windows, [(2000, {"gpu_cycles_per_s": 200}),
                                       (3000, {"gpu_cycles_per_s": 200, kgsl.POLYGON_RATE: 300})])
            self.assertEqual(timing["polygon_window_ms"], 1000)
        for profile in kgsl.PROFILES:
            self.assertEqual(kgsl.requested_events([kgsl.POLYGON_RATE], profile), {"input_prims"})

    def test_live_kgsl_reconnect_rebaselines_and_limits_attempts(self):
        key = "gpu_cycles_per_s"
        hub = app.CollectorHub("latency", "", "", 1, 60, "adb", "test")
        hub.set_gpu_counters([key])
        hub.running = True
        runs = []

        @contextmanager
        def service(worker):
            i = len(runs)
            runs.append(i)
            worker.source = kgsl.SOURCE_730
            worker.names = {key: "Clocks / Second"}
            # Each service begins with different counter values.
            yield kgsl.snapshots([a730(1000 + i * 4000, cp=1000*i),
                                  a730(2000 + i * 4000, cp=1000*i + 10 + i)])

        with patch.object(gpu.GpuCounters, "_kgsl_service", service), \
                patch.object(gpu.GpuCounters, "_clock_offset", return_value=0), \
                patch.object(gpu.GpuCounters, "_supports_kgsl", return_value=True), \
                patch.object(gpu.GpuCounters, "_discover") as fallback, \
                patch.object(app, "write_ui_log"):
            hub._start_gpu_counters()
            self.assertTrue(hub._join_gpu_counters())
            fallback.assert_not_called()
        hub.stop()
        snap = hub.snapshot(True)
        self.assertEqual(runs, [0, 1, 2])
        self.assertEqual(snap["series"][key], [[2000, 10], [6000, 11], [10000, 12]])
        self.assertEqual(snap["gpu_breaks"][key], [6000, 10000])

    def test_live_retry_stops_at_driver_denial_or_user_stop(self):
        for mode in ("denied", "cancel", "error_after_reopen"):
            restart = Mock()
            worker = gpu.GpuCounters("adb", "test", on_kgsl_restart=restart)
            worker._supports_kgsl = lambda: True
            worker._clock_offset = lambda: 0
            worker._discover = Mock(side_effect=AssertionError("mixed sources"))
            entered = []

            @contextmanager
            def service():
                entered.append(True)
                worker.source = kgsl.SOURCE_730
                if len(entered) > 1:
                    raise kgsl.ServiceError("read", 1)
                data = [a730(1000, cp=1), a730(2000, cp=2)]
                if mode == "denied":
                    data.append(b"error read 1\n")
                yield kgsl.snapshots(data)

            worker._kgsl_service = service
            if mode == "cancel":
                worker.log = lambda message: worker.stopped.set()
            worker.collect(lambda: 1, Mock())
            self.assertEqual(len(entered), 2 if mode == "error_after_reopen" else 1)
            self.assertEqual(restart.call_count, len(entered) - 1)
            if mode != "cancel":
                self.assertEqual(worker.note, gpu.KGSL_DENIED)

    def test_bandwidth_only_keeps_a_gap_when_a_reset_loses_the_entire_window(self):
        key = kgsl.READ_RATE
        hub = app.CollectorHub("latency", "", "", 1, 20, "adb", "test")
        hub.set_gpu_counters([key])
        worker = gpu.GpuCounters("adb", "test", metrics=[key])
        worker._supports_kgsl = lambda: True
        worker._clock_offset = lambda: 0

        @contextmanager
        def service():
            worker.source = kgsl.SOURCE_730
            yield kgsl.snapshots([a730(1000*i, axi0=a, axi1=b, always=i*19200000)
                                  for i, (a,b) in enumerate([(10, 20), (20, 40), (1, 2), (11, 22)], 1)])
        worker._kgsl_service = service
        hub.running = True
        with patch.object(gpu, "GpuCounters", return_value=worker):
            hub._start_gpu_counters()
            self.assertTrue(hub._join_gpu_counters())
        hub.stop()
        series = hub.snapshot(all_data=True)["series"]
        self.assertEqual(series[key], [[2000, 960], [4000, 960]])
        self.assertEqual(series[kgsl.READ_COVERAGE], [[2000, 100], [3000, 0], [4000, 100]])

    def test_selection_requests_only_the_dependencies_for_each_adreno(self):
        ps = "gpu_ps_instructions_per_s"
        for model in kgsl.PROFILES:
            self.assertEqual(kgsl.requested_events([kgsl.READ_RATE], model), {"axi0", "axi1"})
            remaining = set(gpu.METRICS) - {kgsl.READ_RATE}
            self.assertFalse(kgsl.requested_events(remaining, model) & {"axi0", "axi1"})
        for selected in ({ps}, {kgsl.READ_RATE}, {kgsl.POLYGON_RATE}, {"gpu_fragments_shaded_per_s"},
                         {"gpu_texture_read_bytes_per_s", "gpu_tex_l1_miss_pct"}):
            service = gpu.GpuCounters("adb", "chosen", metrics=selected)
            service._call = Mock()
            args = set()
            @contextmanager
            def process(cmd, stream):
                args.update(cmd.split("exec ")[1].split()[1:])
                yield Mock()
            service._process = process
            raw = kgsl.requested_events(selected, kgsl.SOURCE_730) | {"always"}
            status = ("init A730v1 max_hz=0 max_errno=13 " +
                      " ".join(k+"=0" for k in sorted(raw)) + "\n").encode()
            service._chunks = Mock(return_value=[status, a730(1000, **dict.fromkeys(raw, 1))])
            with service._kgsl_service() as samples:
                self.assertEqual(set(next(samples)[1]), raw)
                self.assertEqual(set(service.names), selected)
            self.assertEqual(args, set().union(*(kgsl.requested_events(selected, m)
                                                 for m in kgsl.PROFILES)))
            self.assertEqual(set(service.kgsl_startup["get_errno"]), raw)
            with self.assertRaises(ValueError):
                list(kgsl.snapshots([init730()], metrics=selected))

    def test_asset_and_profile(self):
        blob = (ROOT / "assets/android/mpm-kgsl-arm64").read_bytes()
        self.assertEqual(blob[:6], b"\x7fELF\x02\x01")
        self.assertEqual(struct.unpack_from("<H", blob, 18)[0], 183)
        self.assertTrue(kgsl.supported(b"arm64-v8a\r\nAdreno650v3\r\n"))
        self.assertTrue(kgsl.supported(b"arm64-v8a\nAdreno730v2"))
        self.assertTrue(kgsl.supported(b"arm64-v8a\nAdreno730"))
        self.assertIn(b"init A730v1", blob)
        self.assertIn(b"input_prims", blob)
        self.assertIn(b"/sys/class/kgsl/kgsl-3d0/perfcounter", blob)
        for info in (b"arm64-v8a\nAdreno740v2", b"armeabi-v7a\nAdreno650",
                     b"arm64-v8a\nAdreno7300", b"arm64-v8a\nAdreno730v", b""):
            self.assertFalse(kgsl.supported(info))

    def test_730_hardware_time_all_metrics_and_device_timestamp(self):
        delta = dict(cp=120, pixels=53, input_prims=1234, vs_full=2, vs_efu=3, bv_vs_full=5, bv_vs_efu=7,
                     fs_full=11, fs_half=13, fs_efu=17, axi0=31, axi1=37, tp=41, cmp=43,
                     misses=1, requests=10, bv_misses=24, bv_requests=90, always=9_600_000)
        self.assertEqual(set(delta), kgsl.RAW_730)
        base = 2**63 + 10
        data = init730() + a730(1000, **dict.fromkeys(delta, base))
        # Boot clock places the point at 1510 ms. ALWAYSON measured exactly 0.5 s.
        data += a730(1510, **{k: base + v for k, v in delta.items()})
        info = {}
        rows = list(kgsl.snapshots((bytes([x]) for x in data), info))
        self.assertEqual(info["source"], kgsl.SOURCE_730)
        self.assertEqual(info["max_errno"], 13)
        self.assertEqual(len(info["get_errno"]), 19)
        self.assertEqual(set(kgsl.available(rows[0][1])), set(gpu.METRICS))
        self.assertEqual(list(kgsl.windows(rows, lambda: 0.5)), [(1510, dict(
            gpu_cycles_per_s=240, gpu_fragments_shaded_per_s=106, gpu_vs_instructions_per_s=136,
            gpu_ps_instructions_per_s=174, gpu_tex_l1_miss_pct=25, gpu_read_bytes_per_s=4352,
            gpu_texture_read_bytes_per_s=5376, gpu_preclipped_polygons_per_s=2468))])

    def test_730_partial_get_uses_boot_clock_only_for_elapsed_time(self):
        missing = {"always", "bv_vs_full", "bv_misses", "cmp", "cp"}
        data = init730(**dict.fromkeys(missing, 16))
        keys = kgsl.RAW_730 - missing
        data += a730(1000, **dict.fromkeys(keys, 0)) + a730(1500, **dict.fromkeys(keys, 3))
        rows = list(kgsl.snapshots([data]))
        valid = {"gpu_ps_instructions_per_s": 42, "gpu_fragments_shaded_per_s": 6,
                 "gpu_read_bytes_per_s": 384, kgsl.POLYGON_RATE: 6}
        self.assertEqual(set(kgsl.available(rows[0][1])), set(valid))
        self.assertEqual(list(kgsl.windows(rows, lambda: 0.5)), [(1500, valid)])

    def test_730_boot_time_covers_timer_resets_stalls_and_drift(self):
        samples = [a730(1000 + i * 500, cp=2*i, always=t, requests=1, bv_requests=0,
                        misses=1, bv_misses=0)
                   for i, t in enumerate([5, 0, 9_600_000, 9_600_000, 9_600_005, 19_200_005])]
        info = {}
        self.assertEqual(list(kgsl.windows(kgsl.snapshots(samples), lambda: .5, info)),
                         [(t, {"gpu_cycles_per_s": 4}) for t in range(1500, 3501, 500)])
        self.assertEqual(info, {"clock": "ALWAYSON", "fallback_windows": 3, "last_reason": "drift"})

    def test_730_stalled_clock_uses_actual_window_and_returns_to_hardware_time(self):
        # Device timestamps, not the requested interval or ADB delivery times.
        samples = [a730(1000 + i*525, cp=21*i, always=1) for i in range(80)]
        samples.append(a730(1000 + 80*525, cp=21*80, always=9_600_001))
        info = {}
        stream = kgsl.windows(kgsl.snapshots(samples), lambda: .5, info)
        for i in range(1, 80):
            self.assertEqual(next(stream), (1000 + i*525, {"gpu_cycles_per_s": 40.0}))
            self.assertEqual(info["clock"], "BOOTTIME")
        self.assertEqual(next(stream), (43000, {"gpu_cycles_per_s": 42.0}))
        self.assertEqual(info, {"clock": "ALWAYSON", "fallback_windows": 79, "last_reason": "stalled"})

    def test_730_power_transition_skips_only_reset_events_and_rebases_after_gap(self):
        samples = [
            a730(1000, always=3_510_578_454, cp=0, axi0=1000, axi1=1500, tp=1, cmp=10),
            a730(1250, always=142_271, cp=1, axi0=117, axi1=128, tp=3, cmp=11),
            a730(1500, always=148_512, cp=2, axi0=1200, axi1=1600, tp=5, cmp=12),
            a730(4500, always=100, cp=10**10, axi0=2, axi1=4, tp=10, cmp=9),
            # Even the absolute timer is much younger than 500 ms. AXI
            # increased here, but continuity across this gap is unknown.
            a730(5000, always=200, cp=10**10 + 8, axi0=3, axi1=5, tp=12, cmp=11),
            a730(5500, always=9_600_200, cp=10**10 + 16, axi0=4, axi1=6, tp=14, cmp=13),
        ]
        self.assertEqual(list(kgsl.windows(kgsl.snapshots(samples), lambda: .5)), [
            (1500, {"gpu_cycles_per_s": 4, "gpu_texture_read_bytes_per_s": 384}),
            (5000, {"gpu_cycles_per_s": 16, "gpu_texture_read_bytes_per_s": 256}),
            (5500, {"gpu_cycles_per_s": 16, "gpu_read_bytes_per_s": 128,
                    "gpu_texture_read_bytes_per_s": 256})])

    def test_730_axi_single_and_dual_reset_uses_only_paired_time_and_bytes(self):
        for reason, a, b in (("axi0", 1, 9000), ("axi1", 9000, 1),
                             ("both", 1, 1), ("jump", 2**48 + 110, 230)):
            with self.subTest(reason=reason):
                data = [a730(1000, cp=0, axi0=100, axi1=200),
                        a730(1200, cp=2, axi0=110, axi1=230),
                        a730(1300, cp=3, axi0=a, axi1=b),
                        a730(2000, cp=10, axi0=a+300, axi1=b+200),
                        a730(3000, cp=20, axi0=a+300, axi1=b+200)]
                info = {}
                stream = kgsl.windows(kgsl.snapshots(data), lambda: 1, info)
                # 40 and 500 valid beats in 200 and 700 ms. No extrapolated
                # partner, wrap correction or contribution from the lost 100 ms.
                self.assertEqual(next(stream), (2000, {
                    "gpu_cycles_per_s": 10, kgsl.READ_RATE: 540 * 32 / .9}))
                self.assertEqual(info["axi_coverage_pct"], 90)
                self.assertEqual(info["axi_last_reason"], reason)
                self.assertEqual(info["axi_partial_windows"], 1)
                self.assertEqual(next(stream), (3000, {"gpu_cycles_per_s": 10, kgsl.READ_RATE: 0}))
                self.assertEqual(info["axi_coverage_pct"], 100)
                self.assertEqual(info["axi_rejected_intervals"], 1)

    def test_730_axi_hidden_reset_and_frozen_timer(self):
        data = [a730(1000, cp=1, always=102433, axi0=115, axi1=104),
                a730(1250, cp=2, always=142271, axi0=117, axi1=128),
                a730(1500, cp=3, always=4942271, axi0=118, axi1=129),
                a730(2000, cp=4, always=4942271, axi0=119, axi1=130)]
        info = {}
        stream = kgsl.windows(kgsl.snapshots(data), lambda: .5, info)
        self.assertEqual(next(stream), (1500, {"gpu_cycles_per_s": 4}))
        self.assertEqual(info["axi_last_reason"], "young_timer")
        self.assertEqual(info["axi_coverage_pct"], 50)
        self.assertEqual(next(stream), (2000, {"gpu_cycles_per_s": 2, kgsl.READ_RATE: 128}))
        self.assertEqual(info["clock"], "BOOTTIME")
        self.assertEqual(info["axi_coverage_pct"], 100)

    def test_730_axi_coverage_measures_duration_and_never_bridges_gaps(self):
        # Most samples are good, but the two invalid pairs cover 101 ms.
        data = [a730(1000+i*10, cp=i, axi0=i+10, axi1=i+10) for i in range(20)]
        data += [a730(1240, cp=20, axi0=0, axi1=31),
                 a730(1291, cp=21, axi0=1, axi1=0),
                 a730(2000, cp=22, axi0=2, axi1=1),
                 a730(2100, cp=23, axi0=0, axi1=0),
                 a730(5000, cp=30, axi0=90, axi1=100),
                 a730(6000, cp=32, axi0=100, axi1=110)]
        info = {}
        stream = kgsl.windows(kgsl.snapshots(data), lambda: 1, info)
        self.assertEqual(next(stream), (2000, {"gpu_cycles_per_s": 22}))
        self.assertEqual(info["axi_coverage_pct"], 89.9)
        self.assertEqual(info["axi_rejected_intervals"], 2)
        self.assertEqual(info["axi_skipped_windows"], 1)
        self.assertEqual(next(stream), (6000, {"gpu_cycles_per_s": 2, kgsl.READ_RATE: 640}))
        self.assertEqual(info["axi_coverage_pct"], 100)

    def test_730_axi_never_uses_single_lane_or_changes_650(self):
        for packets in ([a730(1000, cp=0, axi0=0), a730(2000, cp=1, axi0=64)],
                        [packet(1000, cp=0, axi0=2, axi1=2), packet(1050, cp=0, axi0=1, axi1=9),
                         packet(2000, cp=1, axi0=3, axi1=12)]):
            info = {}
            self.assertEqual(list(kgsl.windows(kgsl.snapshots(packets), lambda: 1, info)),
                             [(2000, {"gpu_cycles_per_s": 1})])
            self.assertNotIn("axi_coverage_pct", info)

    def test_730_diagnostic_accepts_batched_16_hz_service(self):
        worker = gpu.GpuCounters("adb", "chosen")
        worker._supports_kgsl = lambda: True
        worker._clock_offset = lambda: 0
        worker._discover = Mock(side_effect=AssertionError("switched sources"))
        @contextmanager
        def service():
            worker.source = kgsl.SOURCE_730
            rows = [a730(1000 + i * 125 // 2, axi0=i, axi1=2*i, always=i*1200000)
                    for i in range(9)]
            yield kgsl.snapshots([rows[0], b"".join(rows[1:5]), b"".join(rows[5:])])
        worker._kgsl_service = service
        self.assertIn("本窗口有值 1 项", worker.diagnose())
        self.assertEqual(worker.kgsl_startup["timing"]["axi_coverage_pct"], 100)

    def test_intermediate_reads_match_all_full_rate_counters(self):
        # Start above the exact integer range of a double. No counter
        # other than both GBIF channels and the timer travels at 16 Hz.
        base = 2**59
        full, light = [init730()], [init730()]
        for i in range(81):
            ms = 1000 + i * 125 // 2
            point = {e: base + (j+1)*i for j,e in enumerate(sorted(kgsl.RAW_730))}
            point.update(always=base+1200000*i, requests=base+i*100, bv_requests=base+50*i)
            full.append(a730(ms, **point))
            light.append(full[-1] if i % 4 == 0 else
                         axi(ms, point["always"], point["axi0"], point["axi1"]))
        compact = list(kgsl.snapshots(bytes([x]) for x in b"".join(light)))
        self.assertEqual(len(compact), 21)
        self.assertFalse(compact[0][1].axi_steps)
        self.assertTrue(all(len(row.axi_steps) == 3 for _,row in compact[1:]))
        for period in (.5, 1, 2, 5):
            expected = list(kgsl.windows(kgsl.snapshots(full), lambda: period))
            self.assertEqual(set(expected[0][1]), set(gpu.METRICS))
            self.assertEqual(list(kgsl.windows(compact, lambda: period)), expected)

    def test_intermediate_reset_is_detected_even_when_full_endpoints_increase(self):
        raw = [a730(1000, cp=0, always=0, axi0=25, axi1=100),
               axi(1060, 1152000, 35, 110), axi(1125, 2400000, 5, 130),
               axi(1188, 3609600, 22, 140), a730(1250, cp=25, always=4800000, axi0=40, axi1=150),
               a730(2000, cp=100, always=19200000, axi0=100, axi1=200)]
        info = {}
        values = list(kgsl.windows(kgsl.snapshots(raw), lambda: 1, info))[0][1]
        self.assertAlmostEqual(values[kgsl.READ_RATE], (20+95+70)*32/.935)
        self.assertEqual(values["gpu_cycles_per_s"], 100)
        self.assertEqual(info["axi_coverage_pct"], 93.5)
        self.assertEqual(info["axi_last_reason"], "axi0")

    def test_intermediate_samples_require_ordered_complete_730_pair(self):
        start = a730(1000, cp=10, always=0, axi0=1, axi1=2)
        stop = a730(1250, cp=20, always=4800000, axi0=10, axi1=20)
        short = axi(1062, 1200000, 3, 4)
        three = short + axi(1125, 2400000, 5, 7) + axi(1187, 3600000, 7, 10)
        for wire in (short, packet(1000, cp=1) + short, a730(1000, cp=1) + short,
                     start + short + stop, start + short + short, start + three + axi(1240, 4, 8, 12),
                     start + three + a730(1160, always=10, axi0=1, axi1=2),
                     start + axi(1062, 0, 0, 2**64), start + b"axi 100 1 -1 3\n"):
            with self.assertRaises(ValueError):
                list(kgsl.snapshots([wire]))
        # Stop during a batch. Never expose a partial set as a full sample.
        info = {}
        terminal = switch_line("restore", before=1, after=0)
        self.assertEqual(len(list(kgsl.snapshots([switch_line()+start+short+terminal], info))), 1)
        self.assertEqual(info["perfcounter_restore"]["after"], 0)

    def test_intermediate_timer_reset_controls_the_full_window_clock(self):
        # Only the short reads expose this reset. The two full endpoints
        # alone would pass the clock drift test and scale every metric up.
        rows = [a730(1000, cp=10, always=0, axi0=10, axi1=10),
                axi(1060, 1152000, 20, 20), axi(1125, 800000, 2, 1),
                axi(1187, 1990400, 40, 40),
                a730(1250, cp=35, always=3200000, axi0=50, axi1=50),
                a730(2000, cp=110, always=17600000, axi0=100, axi1=100)]
        info = {}
        values = list(kgsl.windows(kgsl.snapshots(rows), lambda: 1, info))[0][1]
        self.assertEqual(info["last_reason"], "reset")
        self.assertEqual(info["clock"], "BOOTTIME")
        self.assertEqual(values["gpu_cycles_per_s"], 100)

    def test_730_coverage_survives_live_session_replay_and_csv(self):
        hub = app.CollectorHub("latency", "", "", 1, 60, "adb", "chosen")
        worker = gpu.GpuCounters("adb", "chosen")
        worker._supports_kgsl = lambda: True
        worker._clock_offset = lambda: 1000
        worker._call = Mock()
        @contextmanager
        def service():
            worker.source = kgsl.SOURCE_730
            worker.names = kgsl.available(kgsl.Counters(kgsl.SOURCE_730))
            yield kgsl.snapshots([
                a730(1000, cp=0, axi0=220, axi1=210), a730(1050, cp=1, axi0=1, axi1=1),
                a730(2000, cp=2, axi0=96, axi1=96), a730(2250, cp=3, axi0=1, axi1=2),
                a730(3000, cp=4, axi0=50, axi1=50), a730(4000, cp=6, axi0=51, axi1=51)])
        worker._kgsl_service = service
        hub.running = True
        with patch.object(gpu, "GpuCounters", return_value=worker):
            hub._start_gpu_counters()
            hub._gpu_thread.join(2)
        hub.stop()
        self.assertFalse(hub._gpu_thread.is_alive())
        self.assertIn("部分覆盖 1 个窗口，跳过 1 个窗口", worker._kgsl_description())
        ui = app.NativeFPSApp.__new__(app.NativeFPSApp)
        ui.hub, ui.chart_tags, ui.interval_marks = hub, [], []
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "gpu.json"
            ui._write_session(path)
            hub.replay_meta, hub.replay_series = app.load_session(path)
        snap = hub.snapshot(all_data=True)
        self.assertEqual(snap["series"][kgsl.READ_COVERAGE], [[3000, 95], [4000, 75], [5000, 100]])
        self.assertEqual(snap["series"][kgsl.READ_RATE], [[3000, 6400], [5000, 64]])
        rows = list(csv.DictReader(io.StringIO(app.export_csv(hub))))
        self.assertEqual([r[kgsl.READ_RATE] for r in rows], ["6400.0", "", "64.0"])
        self.assertEqual([float(r[kgsl.READ_COVERAGE]) for r in rows], [95, 75, 100])
        chart = Mock(title="GPU 读取带宽")
        ui.gpu_counter_charts = {kgsl.READ_RATE: chart, "gpu_cycles_per_s": Mock()}
        ui._empty_gpu_counters = set()
        def refresh():
            ui._refresh_gpu_counters(snap, "android", 16, lambda title, fn: fn())
        refresh()
        self.assertEqual(chart.sample_coverage, {3000: 95, 4000: 75})
        snap.update(source="latency", running=True, gpu_counter_note="")
        for row in snap["series"].values():
            if row and row[-1][0] == 5000:
                row.pop()
        refresh()
        self.assertIn("75.0%", chart.hint)
        self.assertTrue(chart.suppress_current)
        snap["series"]["gpu_cycles_per_s"].pop()
        snap["series"][kgsl.READ_COVERAGE].pop()
        refresh()
        self.assertIn("95.0%", chart.hint)
        self.assertFalse(chart.suppress_current)

    def test_chart_breaks_lines_at_missing_windows_after_downsampling(self):
        points = [(1, 11), (2, 10), (9, 23), (10, 40), (18, 20)]
        self.assertEqual(list(app.NativeChart._segments(points, [0, 4, 5, 11, 21])),
                         [points[:2], points[2:4], points[4:]])
        self.assertEqual(list(app.NativeChart._segments(points, [])), [points])

    def test_730_chart_does_not_round_rejected_coverage_up_to_threshold(self):
        self.assertEqual(app.gpu_read_coverage_label(89.993), "<90%")
        self.assertEqual(app.gpu_read_coverage_label(90.0), "90.0%")
        self.assertEqual(app.gpu_read_coverage_label(99.999), ">99.9%")
        self.assertEqual(app.gpu_read_coverage_label(100.0), "100.0%")
        chart = app.NativeChart(Mock(), None, "GPU 读取带宽", "MB/s")
        self.assertEqual(chart._format_chart_value(.14286), "0.143MB/s")

    def test_730_clock_fallback_keeps_worker_source_and_clears_on_recovery(self):
        worker = gpu.GpuCounters("adb", "chosen")
        worker._supports_kgsl = lambda: True
        worker._clock_offset = lambda: 1000
        worker._discover = Mock(side_effect=AssertionError("switched sources"))
        @contextmanager
        def service():
            worker.source = kgsl.SOURCE_730
            times = (0, 19_200_000, 40, 40, 42, 31, 19_200_031)
            yield kgsl.snapshots([a730(1000*i + 1000, always=t, cp=5*i)
                                  for i, t in enumerate(times)])
        worker._kgsl_service = service
        emitted = []
        def receive(t, values):
            self.assertEqual(worker.note, "")
            self.assertEqual(values, {"gpu_cycles_per_s": 5})
            emitted.append((t, worker.kgsl_startup["timing"]))
            if len(emitted) == 6:
                worker.stopped.set()
        worker.collect(lambda: 1, receive)
        self.assertEqual([t for t, _ in emitted], list(range(3000, 8001, 1000)))
        self.assertEqual([s["clock"] for _, s in emitted],
                         ["ALWAYSON"] + ["BOOTTIME"] * 4 + ["ALWAYSON"])
        self.assertEqual(emitted[-1][1]["fallback_windows"], 4)
        self.assertEqual(worker.source, kgsl.SOURCE_730)

    def test_730_startup_is_not_a_sample(self):
        worker = gpu.GpuCounters("adb", "chosen")
        @contextmanager
        def process(command, stream):
            yield None
        worker._process = process
        worker._call = Mock()
        worker._supports_kgsl = lambda: True
        worker._clock_offset = lambda: 0
        worker._chunks = lambda _, **kw: [init730(), b"error read 1\n"]
        worker._discover = lambda _: (None, {})
        description = worker.diagnose()
        for label in ("Adreno 730", "事件申请 19/19", "ALWAYSON", "EPERM"):
            self.assertIn(label, description)
        self.assertIsNone(worker.source)
        self.assertEqual(worker.names, {})
        self.assertEqual(worker._call.call_args_list[-1][0][:3], ("shell", "rm", "-f"))
        worker._discover = lambda _: ("gpu.counters", {1: ("gpu_cycles_per_s", "clocks")})
        worker._check_reads = lambda *_: gpu.KGSL_DENIED
        worker._denial_note = lambda: gpu.KGSL_DENIED
        description = worker.diagnose()
        self.assertEqual(description.count("EPERM"), 1)
        self.assertIn("19/19", description)
        self.assertIn("gpu.counters 匹配 1/8", description)

    def test_730_open_denial_does_not_hide_later_get_or_read(self):
        denied = switch_line(before=-1, before_errno=13, open_errno=13, write_result=-1,
                             write_errno=-1, close_errno=-1, after=-1, after_errno=13)
        data = denied + init730() + b"error read 1\n"
        info = {}
        with self.assertRaises(kgsl.ServiceError) as caught:
            list(kgsl.snapshots((bytes([x]) for x in data), info))
        self.assertEqual(caught.exception.args, ("read", 1))
        self.assertEqual(info["error"], {"stage": "read", "errno": 1})
        self.assertEqual(info["get_errno"], dict.fromkeys(kgsl.RAW_730, 0))
        self.assertEqual(info["perfcounter"], dict(
            before=None, before_errno=13, open_errno=13, write_result=None,
            write_errno=None, close_errno=None, after=None, after_errno=13))
        desc = kgsl.switch_description(info["perfcounter"])
        self.assertIn("以写入方式打开 EACCES errno 13", desc)
        self.assertIn("写入 未执行", desc)
        worker = gpu.GpuCounters("adb", "chosen")
        worker.kgsl_startup = info
        worker._call = Mock(side_effect=AssertionError("unexpected ADB call"))
        self.assertIn("errno 13", worker._denial_note())

    def test_730_write_errno_short_write_and_already_enabled(self):
        for packet, result, code in (
                (switch_line(write_result=-1, write_errno=1, close_errno=5, after=0), -1, 1),
                (switch_line(write_result=0, after=0), 0, 0),
                (switch_line(before=1, open_errno=-1, write_result=-1,
                             write_errno=-1, close_errno=-1), None, None)):
            info = {}
            self.assertEqual(list(kgsl.snapshots([packet + init730()], info)), [])
            status = info["perfcounter"]
            self.assertEqual((status["write_result"], status["write_errno"]), (result, code))
            if result == -1:
                self.assertEqual(status["close_errno"], 5)
                self.assertIn("EPERM", kgsl.switch_description(status))

    def test_session_roundtrip_retains_native_diagnostics_after_fallback(self):
        hub = app.CollectorHub("latency", "", "", .5, 10, "adb", "chosen")
        worker = hub.gpu_monitor = gpu.GpuCounters("adb", "chosen")
        worker.source = "perfetto"
        with self.assertRaises(kgsl.ServiceError):
            list(kgsl.snapshots([switch_line(open_errno=13, close_errno=-1,
                                            write_errno=-1, write_result=-1, after=0),
                                 init730(), b"error read 1\n"], worker.kgsl_startup))
        ui = app.NativeFPSApp.__new__(app.NativeFPSApp)
        ui.hub, ui.chart_tags, ui.interval_marks = hub, [], []
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "gpu.json"
            ui._write_session(path)
            hub.replay_meta, hub.replay_series = app.load_session(path)
        hub.gpu_monitor = None
        replay = hub.snapshot(all_data=True)
        self.assertEqual(replay["gpu_counter_source"], "perfetto")
        self.assertEqual(replay["kgsl_startup"], worker.kgsl_startup)
        self.assertFalse(any(replay["series"].get(k) for k in gpu.METRICS))

    def test_730_finish_after_first_snapshot_reads_restore_and_logs(self):
        log = Mock()
        worker = gpu.GpuCounters("adb", "chosen", log=log)
        worker._call = Mock()
        proc = Mock(stdin=io.BytesIO())
        @contextmanager
        def process(command, stream):
            yield proc
        def chunks(p, until_eof):
            self.assertTrue(until_eof)
            yield switch_line() + init730() + a730(1000, **dict.fromkeys(kgsl.RAW_730, 0))
            self.assertTrue(p.stdin.closed)
            yield switch_line("restore", before=1, after=0)
        worker._process = process
        worker._chunks = chunks
        with worker._kgsl_service() as samples:
            self.assertEqual(next(samples)[0], 1000000000)
        self.assertEqual(worker.kgsl_startup["perfcounter_restore"]["after"], 0)
        self.assertIn("恢复", log.call_args[0][0])
        self.assertIn("1/1 字节", log.call_args[0][0])

    def test_730_restore_on_read_error_and_malformed_switch_data(self):
        info = {}
        failed = switch_line("restore", before=1, write_errno=13, write_result=-1)
        with self.assertRaises(kgsl.ServiceError):
            list(kgsl.snapshots([switch_line(), init730(), failed, b"error read 1\n"], info))
        self.assertEqual(info["perfcounter_restore"]["write_errno"], 13)
        self.assertEqual(info["error"]["errno"], 1)
        for data in (failed, switch_line() + switch_line(), switch_line(open_errno=13),
                     switch_line(after=2), switch_line() + packet(1, cp=4),
                     switch_line().replace(b"before=0 ", b""), init730() + switch_line()):
            with self.assertRaises(ValueError):
                list(kgsl.snapshots([data]))

    def test_730_worker_skips_initial_zero_then_preserves_idle_and_source(self):
        worker = gpu.GpuCounters("adb", "chosen")
        @contextmanager
        def process(command, stream):
            yield None
        worker._process = process
        worker._call = Mock()
        worker._supports_kgsl = lambda: True
        worker._clock_offset = lambda: 2000
        worker._discover = Mock(side_effect=AssertionError("mixed sources"))
        chunks = [init730()]
        for i, n in enumerate((0, 0, 1, 1)):
            raw = dict.fromkeys(kgsl.RAW_730, n)
            raw["always"] = i * 9_600_000
            chunks.append(a730(1000 + 500*i, **raw))
        worker._chunks = lambda _, **kw: chunks
        samples = []
        worker.collect(lambda: .5, lambda t, row: samples.append((t, row)))
        self.assertEqual(worker.source, kgsl.SOURCE_730)
        self.assertEqual(set(worker.names), set(gpu.METRICS))
        self.assertEqual([t for t, row in samples], [4000, 4500])
        self.assertEqual(samples[0][1]["gpu_fragments_shaded_per_s"], 2)
        self.assertEqual(samples[1][1]["gpu_fragments_shaded_per_s"], 0)
        self.assertNotIn("gpu_tex_l1_miss_pct", samples[1][1])

    def test_730_invalid_or_mixed_stream(self):
        for data in (init730() + init730(), init730() + a730(1, cp=1),
                     a730(1, quads=1), a730(1, cp=1) + packet(2, cp=2),
                     b"init A730v1 max_hz=0 cp=0\n"):
            with self.assertRaises(ValueError):
                list(kgsl.snapshots([data]))

    def test_split_stream_unsigned_baselines_and_all_metrics(self):
        raw = dict(cp=55, quads=17, input_prims=123, vs_full=3, vs_efu=2, fs_full=11, fs_half=7, fs_efu=1,
                   requests=80, misses=16, axi0=123, axi1=321, tp=16, cmp0=12, cmp1=2)
        base = 2**64 - 10000
        data = packet(30000, **dict.fromkeys(raw, base))
        data += packet(30500, **{k: base + value for k, value in raw.items()})
        rows = kgsl.snapshots(bytes([v]) for v in data)
        ts, values = next(kgsl.windows(rows, lambda: 0.5))
        self.assertEqual(ts, 30500)
        self.assertEqual(values, dict(gpu_cycles_per_s=110, gpu_fragments_shaded_per_s=136,
                                      gpu_vs_instructions_per_s=10, gpu_ps_instructions_per_s=31,
                                      gpu_tex_l1_miss_pct=20, gpu_read_bytes_per_s=28416,
                                      gpu_texture_read_bytes_per_s=1920, gpu_preclipped_polygons_per_s=246))
        self.assertEqual(set(values), set(gpu.METRICS))
        self.assertEqual(set(kgsl.available(raw)), set(gpu.METRICS))

    def test_pause_and_discontinuity_do_not_show_old_values_as_live(self):
        ui = app.NativeFPSApp.__new__(app.NativeFPSApp)
        ui.gpu_counter_charts = {k: Mock(title=m[0]) for k, m in gpu.METRICS.items()}
        ui._empty_gpu_counters = set()
        data = {key: [[1500, 1]] for key in gpu.METRICS}
        data["gpu_read_bytes_per_s"] = [[1000, 3000000]]
        snap = {"series": data, "gpu_counter_source": kgsl.SOURCE, "running": True,
                "gpu_counter_names": {k: v[0] for k, v in kgsl.EVENTS.items()}}
        def refresh():
            ui._refresh_gpu_counters(snap, "android", 16, lambda title, fn: fn())
        refresh()
        chart = ui.gpu_counter_charts["gpu_read_bytes_per_s"]
        self.assertTrue(chart.suppress_current)
        chart.set_data.assert_called_once_with([1000], [3.0], 16)
        self.assertFalse(ui.gpu_counter_charts["gpu_cycles_per_s"].suppress_current)
        data["gpu_read_bytes_per_s"].append([1500, 1000000])
        refresh()
        self.assertFalse(chart.suppress_current)
        snap["paused"] = True
        refresh()
        self.assertTrue(chart.suppress_current)
        snap.update(paused=False, gpu_counter_note="服务断开")
        refresh()
        self.assertEqual(chart.hint, "服务断开")
        self.assertTrue(chart.suppress_current)
        snap.update(source="replay", running=False)
        refresh()
        self.assertIn("KGSL", chart.hint)
        self.assertFalse(chart.suppress_current)
        snap.update(gpu_counter_source=kgsl.SOURCE_730)
        refresh()
        self.assertIn("KGSL", chart.hint)

    def test_missing_events_no_denominator_and_color_reads(self):
        delta = dict(axi0=10, tp=100, cmp=20000, ccu=20000, requests=0, misses=0,
                     vs_full=30, cp=0, quads=0)
        self.assertEqual(kgsl.rates(delta, 1.0), {"gpu_cycles_per_s": 0, "gpu_fragments_shaded_per_s": 0})
        self.assertNotIn("gpu_texture_read_bytes_per_s", kgsl.available(delta))
        delta.update(cmp0=3, cmp1=4, misses=10, requests=9)
        values = kgsl.rates(delta, 2.0)
        self.assertEqual(values["gpu_texture_read_bytes_per_s"], 107 * 16)
        self.assertNotIn("gpu_tex_l1_miss_pct", values)

    def test_reset_gap_and_request_weighted_ratio(self):
        data = [packet(1000, cp=10, requests=0, misses=0), packet(1250, cp=90, requests=1, misses=1),
                packet(1500, cp=3, requests=100, misses=1), packet(2000, cp=53, requests=100, misses=1),
                packet(6000, cp=253, requests=100, misses=1), packet(6500, cp=303, requests=100, misses=1)]
        self.assertEqual(list(kgsl.windows(kgsl.snapshots(data), lambda: 0.5)), [
            (1500, {"gpu_tex_l1_miss_pct": 1}), (2000, {"gpu_cycles_per_s": 100}),
            (6500, {"gpu_cycles_per_s": 100})])

    def test_bad_data(self):
        for row in (b"A650v1 1 cp=-1\n", b"bad\n", b"A650v1 1 cp=5 cp=8\n",
                    packet(1, cp=2**64), b"A650v1 1 cp=2", b"a" * 1025):
            with self.assertRaises(ValueError):
                list(kgsl.snapshots([row]))
        with self.assertRaises(kgsl.ServiceError):
            list(kgsl.snapshots([b"error read 1\n"]))

    def test_trace_status_on_android_11_and_13(self):
        for text in (b"num_sessions: 0\nnum_sessions_started: 0", b"Tracing sessions: 0 (started: 0)"):
            self.assertTrue(gpu.tracing_idle(text))
        for text in (b"num_sessions: 1\nnum_sessions_started: 0", b"", b"Tracing sessions: 3"):
            self.assertFalse(gpu.tracing_idle(text))

    def test_switch_to_slower_period_preserves_device_timing(self):
        samples = [packet(1000 + i * 250, cp=i * 10) for i in range(23)]
        periods = iter([0.5, 0.5] + [5] * 20)
        self.assertEqual(list(kgsl.windows(kgsl.snapshots(samples), lambda: next(periods))), [
            (1500, {"gpu_cycles_per_s": 40}), (6500, {"gpu_cycles_per_s": 40})])

    def test_worker_cleanup_and_time_offset(self):
        worker = gpu.GpuCounters("adb", "chosen")
        @contextmanager
        def process(command, stream):
            self.assertTrue(stream)
            self.assertIn("&& exec /data/local/tmp/mpm-kgsl-", command)
            yield None
        worker._process = process
        worker._supports_kgsl = lambda: True
        worker._clock_offset = lambda: 2000
        worker._call = Mock()
        worker._chunks = lambda p, **kw: [packet(1000, cp=1), packet(1500, cp=3)]
        worker._discover = Mock(side_effect=AssertionError("mixed sources"))
        samples = []
        worker.collect(lambda: .5, lambda t, row: samples.append((t, row)))
        self.assertEqual(samples, [(3500, {"gpu_cycles_per_s": 4})])
        self.assertEqual(worker.source, kgsl.SOURCE)
        self.assertIn("断开", worker.note)
        push, cleanup = worker._call.call_args_list
        self.assertEqual(cleanup[0], ("shell", "rm", "-f", push[0][-1]))

    def test_native_denial_keeps_reason_and_falls_back_only_at_start(self):
        worker = gpu.GpuCounters("adb", "chosen")
        @contextmanager
        def failed():
            raise kgsl.ServiceError("read", 1)
            yield
        with patch.object(worker, "_supports_kgsl", return_value=True), \
                patch.object(worker, "_clock_offset", return_value=0), \
                patch.object(worker, "_kgsl_service", failed), \
                patch.object(worker, "_discover", return_value=(None, {})) as fallback:
            worker.collect(lambda: 1.0, lambda *_: self.fail("unexpected sample"))
            fallback.assert_called_once()
            self.assertEqual(worker.note, gpu.KGSL_DENIED)
