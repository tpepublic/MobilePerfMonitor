"""Hardware-free fixtures for the Android metric paths."""

import csv
import io
from contextlib import contextmanager
from pathlib import Path
import struct
import sys
import threading
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
import gpu_counters as gpu
import MobilePerfMonitor as app
from tools import verify_adreno


def varint(value):
    data = bytearray()
    while value >= 128:
        data.append(128 + (value & 127))
        value >>= 7
    data.append(value)
    return bytes(data)


def field(key, value):
    if isinstance(value, int):
        return varint(key << 3) + varint(value)
    if isinstance(value, float):
        return varint((key << 3) | 1) + struct.pack("<d", value)
    return varint((key << 3) | 2) + varint(len(value)) + value


def packet(ms, values):
    counters = b"".join(field(2, field(1, cid) + field(3 if isinstance(v, float) else 2, v))
                        for cid, v in values.items())
    return field(1, field(8, ms * 1000000) + field(52, counters))


def source(name, counters):
    specs = b"".join(field(1, field(1, k) + field(2, v)) for k, v in counters.items())
    return field(2, field(1, field(1, name) + field(5, specs)))


def hub():
    return app.CollectorHub("latency", "", "com.test", 1.0, 1, "adb", "device")


class PerfettoTests(unittest.TestCase):
    def test_only_requested_counters_are_probed_or_streamed(self):
        query = (source(b"gpu.counters", {1: b"Clocks / Second", 2: b"% Texture L1 Miss"}) +
                 source(b"gpu.counters.adreno", {1: b"Vertex Instructions / Second",
                                                  3: b"Read Total (Bytes/sec)"}))
        monitor = gpu.GpuCounters("adb", "one", metrics={"gpu_vs_instructions_per_s"})
        with patch.object(monitor, "_call", return_value=query) as call:
            name, mapping = monitor._query()
        self.assertEqual(call.call_count, 1)
        self.assertEqual(name, "gpu.counters.adreno")
        self.assertEqual(set(mapping), {1})
        with self.assertRaises(ValueError):
            gpu.GpuCounters("adb", "one", metrics={"unknown_event"})
        off = gpu.GpuCounters("adb", "one", metrics=())
        with patch.object(off, "_call", side_effect=AssertionError("touched device")):
            off.collect(lambda: 1, Mock())

    def test_names_resolved_by_descriptor(self):
        # Deliberately different IDs from Adreno 730.
        names = {12: b"Clocks / Second", 234: b"Fragments Shaded / Second",
                 6: b"Vertex Instructions / Second", 174: b"Fragment Instructions / Second",
                 85: b"Read Total (Bytes/sec)", 33: b"Texture Memory Read BW (Bytes/Second)",
                 70: b"% Texture L1 Miss", 11: b"Vertices Shaded / Second", 32: b"GPU Frequency",
                 678: b"Pre-clipped Polygons / Second"}
        query = source(b"android.gpu.memory", {}) + source(b"gpu.counters", names)
        name, mapping = gpu.discover(query)
        self.assertEqual(name, "gpu.counters")
        self.assertEqual({v[0] for v in mapping.values()}, set(gpu.METRICS))
        self.assertEqual(mapping[234][0], "gpu_fragments_shaded_per_s")
        self.assertEqual(mapping[678][0], app.POLYGON_RATE)
        self.assertEqual(mapping[33][0], "gpu_texture_read_bytes_per_s")
        self.assertNotIn(11, mapping)
        self.assertNotIn(32, mapping)

    def test_prefer_readable_source_without_mixing_counter_ids(self):
        query = (source(b"gpu.counters", {1: b"Clocks / Second", 2: b"% Texture L1 Miss"}) +
                 source(b"gpu.counters.adreno", {1: b"Vertex Instructions / Second"}))
        monitor = gpu.GpuCounters("adb", "")
        idle = b"Tracing sessions: 0"
        with patch.object(monitor, "_call", side_effect=[
                query, idle, packet(250, {1: 0, 2: 0}), idle, packet(500, {1: 40})]) as run:
            name, mapping = monitor._query()
        self.assertEqual(name, "gpu.counters.adreno")
        self.assertEqual(mapping, {1: ("gpu_vs_instructions_per_s", "Vertex Instructions / Second")})
        self.assertIn('name: "gpu.counters.adreno"', run.call_args[0][1])
        self.assertNotIn("counter_ids: 2", run.call_args[0][1])
        with patch.object(monitor, "_call", side_effect=[query, b"Tracing sessions: 1"]):
            self.assertEqual(monitor._query(), gpu.discover(query))
        with patch.object(monitor, "_call", side_effect=[
                query, idle, packet(250, {1: 0}), idle, packet(500, {1: 0})]):
            self.assertEqual(monitor._query(), gpu.discover(query))

    def test_no_extra_trials_for_one_matching_source(self):
        query = (source(b"gpu.counters", {1: b"Clocks / Second"}) +
                 source(b"gpu.counters", {1: b"Clocks / Second"}) +
                 source(b"gpu.counters.other", {2: b"GPU Frequency"}))
        probe = Mock()
        self.assertEqual(gpu.discover(query, probe)[0], "gpu.counters")
        probe.assert_not_called()

    def test_packet_splits_and_invalid_values(self):
        mapping = {1: ("gpu_cycles_per_s", "clocks"), 109: ("gpu_tex_l1_miss_pct", "miss")}
        data = (field(1, field(7, b"x" * 150)) +
                packet(1000, {1: 80000000, 109: 2.5, 999: 123}) +
                packet(1250, {1: 0, 109: 101.0}) + packet(1500, {1: float("nan")}))
        rows = list(gpu.trace_samples((bytes([b]) for b in data), mapping))
        self.assertEqual(rows, [(1000, {"gpu_cycles_per_s": 80000000, "gpu_tex_l1_miss_pct": 2.5}),
                                (1250, {"gpu_cycles_per_s": 0})])
        with self.assertRaises(ValueError):
            list(gpu.trace_samples([b"\n" + varint(2**30)], mapping))

    def test_all_zero_startup_then_live_and_idle(self):
        @contextmanager
        def fake_process(*args, **kwargs):
            yield None

        monitor = gpu.GpuCounters("adb", "")
        monitor._query = lambda: ("gpu.counters", {1: ("gpu_cycles_per_s", "clocks")})
        monitor._call = lambda *args: b"100.0 0"
        monitor._controlled = fake_process
        points = []

        def stream(_process):
            for i in range(6):
                yield packet(i * 250, {1: 0})
            self.assertFalse(points)
            self.assertIn("全零", monitor.note)
            for i, value in enumerate((100, 50, 30, 0, 0)):
                yield packet(1500 + i * 250, {1: value})
            monitor.stopped.set()

        monitor._chunks = stream
        monitor.collect(lambda: 0.5, lambda t, v: points.append(v["gpu_cycles_per_s"]))
        self.assertEqual(points, [100, 40, 0])

    def test_kgsl_denial_requires_our_pid_and_matching_driver_error(self):
        monitor = gpu.GpuCounters("adb", "")
        denied = b"IOCTL_KGSL_PERFCOUNTER_READ) failed: errno 1 Operation not permitted"
        with patch.object(monitor, "_call") as run:
            self.assertFalse(monitor._kgsl_denied())
            run.assert_not_called()
        monitor._launcher = ("/data/local/tmp/mpm-gpu-test", "12-17 21:00:00.000")
        with patch.object(monitor, "_call", side_effect=[b"320\n", denied]) as run:
            self.assertTrue(monitor._kgsl_denied())
            cmd = run.call_args[0][1]
            self.assertIn("--pid=320 ", cmd)
            self.assertIn("-T '12-17 21:00:00.000'", cmd)
            self.assertIn("-s Adreno-GSL:W", cmd)
        for replies in ([b"320 321"], [b"320", b"IOCTL_KGSL_PERFCOUNTER_READ failed: errno 13"],
                        [b"320", b"IOCTL_KGSL_PERFCOUNTER_GET failed: errno 1"], [OSError()]):
            with patch.object(monitor, "_call", side_effect=replies):
                self.assertFalse(monitor._kgsl_denied())

    def test_verify_reads_skips_busy_devices_and_distinguishes_zero(self):
        monitor = gpu.GpuCounters("adb", "")
        mapping = {1: ("gpu_cycles_per_s", "clocks")}
        with patch.object(monitor, "_call", return_value=b"Tracing sessions: 1") as run:
            self.assertIn("跳过", monitor._check_reads("gpu.counters", mapping))
            self.assertEqual(run.call_count, 1)
        for value, denied, expected in ((0, False, "零值"), (7, False, "非零"),
                                         (0, True, gpu.KGSL_DENIED)):
            with patch.object(monitor, "_call", side_effect=[
                    b"Tracing sessions: 0 (started: 0)", packet(250, {1: value})]) as run, \
                    patch.object(monitor, "_kgsl_denied", return_value=denied):
                self.assertIn(expected, monitor._check_reads("gpu.counters", mapping))
                self.assertIn("duration_ms: 1500", run.call_args[0][1])
            self.assertIn("flush_period_ms: 500", run.call_args[0][1])
            self.assertIn("flush_timeout_ms: 750", run.call_args[0][1])
            self.assertIn("data_source_stop_timeout_ms: 1000", run.call_args[0][1])

    def test_denied_counters_stop_without_emitting_fake_zeroes(self):
        @contextmanager
        def fake_process(*args, **kwargs):
            yield None

        monitor = gpu.GpuCounters("adb", "")
        monitor._query = lambda: ("gpu.counters", {1: ("gpu_cycles_per_s", "clocks")})
        monitor._call = lambda *args: b"100.0 0"
        monitor._controlled = fake_process
        monitor._kgsl_denied = lambda: True
        for count in (0, 2, 6):
            monitor._chunks = lambda _: [packet(i * 250, {1: 0}) for i in range(count)]
            monitor.collect(lambda: 0.5, lambda *_: self.fail("unexpected reading"))
            self.assertEqual(monitor.note, gpu.KGSL_DENIED)

    def test_gpu_control_counts_only_overlapping_readings(self):
        monitor = gpu.GpuCounters("adb", "test")
        mapping = {1: ("gpu_cycles_per_s", "Clocks / Second"),
                   109: ("gpu_tex_l1_miss_pct", "% Texture L1 Miss")}
        data = b"".join(packet(t, {1: v}) for t, v in
                        [(100, 123), (600, 0), (800, 0), (1200, 456)])
        with patch.object(monitor, "_call", side_effect=[b"Tracing sessions: 0", data]):
            samples = monitor._trial("gpu.counters", mapping)
        windows = verify_adreno.draw_windows({"text": "gpu=Adreno query=0\n"
                                             "boot_s=1.000 window_s=0.500 draws=30\n"})
        report = verify_adreno.summarize(samples, mapping, windows, True)
        self.assertTrue(report["kgsl_eperm"])
        self.assertEqual(report["draws"], 30)
        self.assertEqual(report["packets_during_draws"], 2)
        self.assertEqual(report["metrics"]["gpu_cycles_per_s"]["nonzero"], 0)
        self.assertEqual(report["metrics"]["gpu_cycles_per_s"]["max"], 0)
        self.assertIsNone(report["metrics"]["gpu_tex_l1_miss_pct"]["max"])
        with self.assertRaises(RuntimeError):
            verify_adreno.summarize(samples, mapping, [], True)

    def test_kgsl_switch_check_is_read_only_and_best_effort(self):
        monitor = gpu.GpuCounters("adb", "")
        for result, text in ((b"restricted\n", "ADB"), (b"0", "已关闭"), (b"1", "")):
            with patch.object(monitor, "_call", return_value=result) as run:
                note = monitor._denial_note()
                self.assertTrue(note.startswith(gpu.KGSL_DENIED))
                self.assertIn(text, note)
                self.assertIn(" -w ", run.call_args[0][1])
                self.assertNotIn("echo 1", run.call_args[0][1])
        with patch.object(monitor, "_call", side_effect=OSError()):
            self.assertEqual(monitor._denial_note(), gpu.KGSL_DENIED)

    def test_bundled_arm64_producer(self):
        blob = (ROOT / "assets/android/mpm-gpu-arm64").read_bytes()
        self.assertEqual(blob[:6], b"\x7fELF\x02\x01")
        self.assertEqual(struct.unpack_from("<H", blob, 18)[0], 183)


class GpuRecoveryTests(unittest.TestCase):
    def test_disabled_at_start_no_gpu_probe_or_retry(self):
        h = hub()
        h.set_gpu_counters(())
        for name in ("_run", "_run_aux", "_run_memory", "_run_network"):
            setattr(h, name, Mock())
        with patch.object(gpu, "GpuCounters", side_effect=AssertionError("GPU started")):
            h.start()
            self.assertIsNone(h._gpu_thread)
            self.assertFalse(h.retry_gpu_counters())
            h.stop()
        for thread in (h._thread, h._aux_thread, h._memory_thread, h._network_thread):
            thread.join(1)
        self.assertTrue(h._run_aux.called)

    def test_live_selection_coalesces_and_releases_before_restarting(self):
        h = hub()
        h.running = True
        h.gpu_usage_points.append((100, 42))
        key = "gpu_ps_instructions_per_s"
        other = gpu.kgsl.READ_RATE
        first, closing, release, second = (threading.Event() for _ in range(4))
        log = []

        def service(monitor, interval, emit):
            n = len(log)
            log.append(monitor.metrics)
            monitor.names = {key: "PS"}
            monitor.source = gpu.kgsl.SOURCE_730
            monitor.kgsl_startup["timing"] = {"axi_coverage_pct": 100}
            emit(1000 if n == 0 else 4000, {key: 5, other: 10})
            (first if n == 0 else second).set()
            monitor.stopped.wait(3)
            emit(5000, {key: 99})  # Late packet from a producer that is shutting down.
            if n == 0:
                closing.set()
                release.wait(3)
            log.append("released")

        with patch.object(gpu.GpuCounters, "collect", service):
            try:
                h.set_gpu_counters([key])
                self.assertTrue(first.wait(2))
                h.set_gpu_counters([])
                self.assertTrue(closing.wait(2))
                h.set_gpu_counters([other])
                h.set_gpu_counters([key, other])
                self.assertEqual(log, [{key}])
                release.set()
                self.assertTrue(second.wait(2))
                h.set_gpu_counters([])
                self.assertTrue(h._join_gpu_counters())
                self.assertFalse(h.retry_gpu_counters())
                self.assertTrue(h.running)
            finally:
                release.set()
                h.stop()
                h._join_gpu_counters()
        self.assertEqual(log, [{key}, "released", {key, other}, "released"])
        snap = h.snapshot(all_data=True)
        self.assertFalse(snap["gpu_collecting"])
        self.assertEqual(snap["series"][key], [[1000, 5], [4000, 5]])
        self.assertEqual(snap["series"][other], [[4000, 10]])
        self.assertEqual(snap["series"][gpu.kgsl.READ_COVERAGE], [[4000, 100]])
        self.assertEqual(snap["series"]["gpu_usage"], [[100, 42]])
        self.assertEqual(snap["gpu_breaks"], {key: [4000]})
        ui = app.NativeFPSApp.__new__(app.NativeFPSApp)
        ui.hub, ui.chart_tags, ui.interval_marks = h, [], []
        h.replay_meta, h.replay_series = ui._session_payload()
        self.assertEqual(h.snapshot(all_data=True)["gpu_breaks"], {key: [4000]})
        h.set_gpu_counters([key])
        self.assertFalse(h.gpu_selection)

    def test_recording_stop_cancels_pending_change(self):
        h = hub()
        h.running = True
        started, release = threading.Event(), threading.Event()
        def collect(monitor, interval, emit):
            started.set()
            release.wait(3)
        with patch.object(gpu.GpuCounters, "collect", collect):
            h._start_gpu_counters()
            self.assertTrue(started.wait(2))
            first = h.gpu_monitor
            h.set_gpu_counters([gpu.kgsl.READ_RATE])
            h.stop()
            release.set()
            self.assertTrue(h._join_gpu_counters())
            self.assertIs(h.gpu_monitor, first)

    def test_ui_last_counter_and_group_controls_only_change_counters(self):
        ui = app.NativeFPSApp.__new__(app.NativeFPSApp)
        ui.hub = hub()
        ui.chart_order = ["fps", "gpu_usage"] + list(gpu.METRICS) + [app.TRIANGLES_PER_FRAME]
        ui.chart_visible = dict.fromkeys(ui.chart_order, True)
        ui._apply_chart_layout = ui._refresh_chart_manager = ui._save_cfg = Mock()
        ui._chart_manager_list = Mock()
        ui._chart_manager_list.curselection.return_value = [2]
        ui._set_gpu_charts(False)
        self.assertFalse(ui.hub.gpu_selection)
        self.assertTrue(ui.chart_visible["fps"] and ui.chart_visible["gpu_usage"])
        ui._toggle_selected_chart()
        self.assertEqual(ui.hub.gpu_selection, {ui.chart_order[2]})
        ui._toggle_selected_chart()
        self.assertFalse(ui.hub.gpu_selection)
        ui._set_gpu_charts(True)
        self.assertEqual(ui.hub.gpu_selection, set(gpu.METRICS))
        ui._set_all_charts(False)
        self.assertFalse(ui.hub.gpu_selection)
        self.assertFalse(any(ui.chart_visible.values()))
        ui.hub.replay_series = {}
        ui._set_gpu_charts(True)
        self.assertFalse(ui.hub.gpu_selection)
        ui.hub = app.IOSCollectorHub("test", 1, 5, "phone")
        ui.hub.running = True
        ui._set_gpu_charts(False)
        ui._set_gpu_charts(True)
        self.assertIsNone(ui.hub._gpu_thread)

    def test_retry_preserves_recording_and_only_runs_after_worker_exit(self):
        h = hub()
        h.running = True
        h.fps_points.append((1000, 60))
        h.gpu_usage_points.append((1000, 35))
        h._gpu_thread = Mock()
        h._gpu_thread.is_alive.return_value = True
        self.assertFalse(h.retry_gpu_counters())
        h._gpu_thread.is_alive.return_value = False
        h.paused = True
        self.assertFalse(h.retry_gpu_counters())
        h.paused = False
        h.replay_series = {}
        self.assertFalse(h.retry_gpu_counters())
        h.replay_series = None

        def recovered(monitor, interval, emit):
            monitor.names = {"gpu_cycles_per_s": "Clocks / Second"}
            monitor.note = ""
            emit(2000, {"gpu_cycles_per_s": 18000000})

        with patch.object(gpu.GpuCounters, "collect", recovered):
            self.assertTrue(h.retry_gpu_counters())
            h._gpu_thread.join(timeout=2)
            self.assertFalse(h._gpu_thread.is_alive())
            self.assertFalse(h.retry_gpu_counters())
        series = h.snapshot(all_data=True)["series"]
        self.assertEqual(series["fps"], [60])
        self.assertEqual(series["gpu_usage"], [[1000, 35]])
        self.assertEqual(series["gpu_cycles_per_s"], [[2000, 18000000]])
        h.stop()
        self.assertFalse(h.retry_gpu_counters())

    def test_notice_tracks_visible_missing_charts_without_changing_preferences(self):
        ui = app.NativeFPSApp.__new__(app.NativeFPSApp)
        ui.hub = hub()
        ui.gpu_counter_charts = {k: Mock(title=v[0]) for k, v in gpu.METRICS.items()}
        ui.chart_by_id = dict(ui.gpu_counter_charts, gpu_usage=Mock())
        ui.charts = list(ui.chart_by_id.values())
        ui.chart_order = list(ui.chart_by_id)[::-1]
        ui.chart_visible = dict.fromkeys(ui.chart_order, True)
        ui.chart_visible["gpu_tex_l1_miss_pct"] = False
        visible, order = ui.chart_visible.copy(), list(ui.chart_order)
        ui._empty_gpu_counters = set(gpu.METRICS)
        ui.gpu_notice, ui.gpu_notice_text, ui.gpu_notice_metrics = Mock(), Mock(), Mock()
        ui.gpu_retry_button, ui.chart_scroll, ui.empty_charts_label = Mock(), Mock(), Mock()
        series = {}
        snap = {"series": series, "gpu_counter_note": gpu.KGSL_DENIED, "source": "replay"}

        def refresh():
            ui._refresh_gpu_counters(snap, "android", 16, lambda title, fn: fn())

        ui._apply_chart_layout(reset_scroll=False)
        refresh()
        ui.gpu_notice.pack.assert_called_once()
        ui.gpu_notice_text.configure.assert_called_once_with(text=gpu.KGSL_DENIED)
        titles = ui.gpu_notice_metrics.configure.call_args[1]["text"]
        self.assertTrue(titles.startswith("7 项"))
        self.assertNotIn("TexL1", titles)
        self.assertLess(titles.index("PS"), titles.index("VS"))
        for chart in ui.gpu_counter_charts.values():
            chart.canvas.pack.assert_not_called()
            chart.scrollbar.pack.assert_not_called()
        ui.chart_by_id["gpu_usage"].canvas.pack.assert_called_once()
        ui.gpu_retry_button.grid.assert_not_called()
        refresh()
        ui.gpu_notice.pack.assert_called_once()
        series["gpu_cycles_per_s"] = [[1, 3500000], [2, 0]]
        refresh()
        chart = ui.chart_by_id["gpu_cycles_per_s"]
        chart.canvas.pack.assert_called_once()
        chart.set_data.assert_called_once_with([1, 2], [3.5, 0], 16)
        self.assertNotIn("GPU 时钟周期", ui.gpu_notice_metrics.configure.call_args[1]["text"])
        ui.gpu_notice.pack.reset_mock()
        series.update({key: [[3, 0]] for key in gpu.METRICS})
        refresh()
        ui.gpu_notice.pack.assert_not_called()
        ui.chart_scroll.yview_moveto.assert_not_called()
        self.assertEqual((ui.chart_visible, ui.chart_order), (visible, order))
        series.clear()
        refresh()
        chart.set_data.assert_called_with([], [], 16)
        ui.gpu_notice.pack.reset_mock()
        ui.chart_visible.update(dict.fromkeys(gpu.METRICS, False))
        ui._apply_chart_layout()
        ui.gpu_notice.pack.assert_not_called()


class PerFrameTests(unittest.TestCase):
    def test_polygon_window_counts_presentations_not_neighbouring_seconds(self):
        # The GPU window is 450 ms off the second. Edges are [start, end).
        clock = {"origin_ms": 1000}
        data = {"t": [1200, 1450, 1600, 1800, 1840, 1950, 2250, 2450, 2500, 2610],
                "fps_t": [1000, 2000], "fps": [6, 4],
                app.POLYGON_RATE: [[1450, 9], [1950, 800], [2450, 1200], [2950, 2]],
                app.POLYGON_WINDOW: [[1450, 500], [1950, 500], [2450, 500], [2950, 500]]}
        def read(gaps=()):
            return app.per_frame_series(data, "latency", 1, clock, gaps)[app.TRIANGLES_PER_FRAME]
        self.assertEqual(read(), [[1950, 100], [2450, 300]])
        self.assertEqual(read([1800]), [[2450, 300]])
        data[app.POLYGON_WINDOW][2][1] = 1000
        self.assertEqual(read(), [[1950, 100], [2450, 200]])
        data["t"] = [1200, 2500, 2610]
        self.assertEqual(read(), [])

    def test_triangles_raw_units_export_stats_and_ui_scale(self):
        h = hub()
        h.fps_points.extend([(1000, 30), (2000, 0), (3000, 60)])
        h.gpu_points[app.POLYGON_RATE].extend([(1400, 15e6), (2400, 1), (3400, 0)])
        snap = h.snapshot(all_data=True)
        s = snap["series"]
        self.assertEqual(s[app.TRIANGLES_PER_FRAME], [[1400, 500000], [3400, 0]])
        self.assertEqual(app.summarize_interval_series(s, 1000, 3000)[app.TRIANGLES_PER_FRAME],
                         (500000, 500000, 500000, 1))
        rows = {float(r["t_ms"]): r for r in csv.DictReader(io.StringIO(app.export_csv(h)))}
        self.assertEqual(float(rows[1400][app.POLYGON_RATE]), 15e6)
        self.assertEqual(float(rows[1400][app.TRIANGLES_PER_FRAME]), 500000)
        self.assertEqual(rows[2400][app.TRIANGLES_PER_FRAME], "")
        ui = app.NativeFPSApp.__new__(app.NativeFPSApp)
        ui.hub = h
        ui.frame_charts = {app.TRIANGLES_PER_FRAME: Mock()}
        ui.aux_vars = {app.TRIANGLES_PER_FRAME: Mock()}
        ui._refresh_frame_metrics(snap, "android", 16, lambda _, fn: fn())
        ui.frame_charts[app.TRIANGLES_PER_FRAME].set_data.assert_called_once_with(
            [1400, 3400], [50, 0], 16)
        h.replay_meta = {"source": "latency"}
        h.replay_series = {app.POLYGON_RATE: [[1000, 15e6]]}
        self.assertEqual(h.snapshot(True)["series"][app.TRIANGLES_PER_FRAME], [])

    def test_polygon_rate_with_aggregate_fps_and_native_clock_fallback(self):
        data = {"fps_t": [1000, 2000], "fps": [50, 25],
                app.POLYGON_RATE: [[1350, 500], [2450, 1000], [3600, 2000]]}
        self.assertEqual(app.per_frame_series(data, "timestats", 1)[app.TRIANGLES_PER_FRAME],
                         [[1350, 20]])
        out = app.per_frame_series(data, "latency", 1, {"origin_ms": 0})
        self.assertEqual(out[app.TRIANGLES_PER_FRAME], [[2450, 20]])

    def test_legacy_demo_has_three_charts_without_inventing_geometry(self):
        h = hub()
        h.replay_meta, h.replay_series = app.load_session(ROOT / "examples/sample_session.json")
        series = h.snapshot(all_data=True)["series"]
        self.assertEqual(series[app.TRIANGLES_PER_FRAME], [])
        for key in ("gpu_busy_ms_per_frame", "app_cpu_ms_per_frame", "energy_mj_per_frame"):
            self.assertGreater(len(series[key]), 1)

    def test_live_values_export_and_selection(self):
        h = hub()
        h.fps_points.extend([(1000, 60), (2000, 30)])
        h.cpu_usage_points.append((1080, 25))
        h.app_cpu_points.extend([(1080, 300), (2080, 90)])
        h.gpu_usage_points.extend([(1090, 60), (2040, 0)])
        h.power_points.extend([(1100, -750000, 4000000, 3000, 82, "battery-current"),
                               (2110, 250000, 4000000, None, 82, "sysfs-plugged")])
        series = h.snapshot(all_data=True)["series"]
        self.assertEqual(series["gpu_busy_ms_per_frame"], [[1090, 10], [2040, 0]])
        self.assertEqual(series["app_cpu_ms_per_frame"], [[1080, 50], [2080, 30]])
        self.assertEqual(series["energy_mj_per_frame"], [[1100, 50]])
        self.assertEqual(app.summarize_interval_series(series, 1000, 2500)
                         ["app_cpu_ms_per_frame"], (40, 30, 50, 2))
        rows = {float(row["t_ms"]): row for row in csv.DictReader(io.StringIO(app.export_csv(h)))}
        self.assertEqual(float(rows[1090]["gpu_busy_ms_per_frame"]), 10)
        self.assertEqual(float(rows[1080]["app_cpu_ms_per_frame"]), 50)
        self.assertEqual(float(rows[1100]["energy_mj_per_frame"]), 50)
        self.assertEqual(rows[2110]["energy_mj_per_frame"], "")
        self.assertEqual(rows[2110]["battery_power_mw"], "1000.0")

    def test_missing_zero_and_out_of_window_rates(self):
        data = {"fps_t": [1000, 2000, 4000], "fps": [60, 0, 20],
                "gpu_usage": [[999, 50], [1000, 0], [1100, None], [1200, 101],
                              [1300, -1], [1800, 60], [2000, 60], [3000, 60],
                              [4000, 60], [5000, 10]],
                "cpu_usage": [[1010, 100]],
                "power": [[1000, 1, 2, None], [1100, 1, 2, 0, 80, "ios-battery-charging"],
                          [1800, None, 4000000, None, 80, "battery-voltage"]]}
        derived = app.per_frame_series(data, "latency", 1)
        self.assertEqual(derived["gpu_busy_ms_per_frame"], [[1000, 0], [1800, 10], [4000, 30]])
        self.assertEqual(derived["app_cpu_ms_per_frame"], [])
        self.assertEqual(derived["energy_mj_per_frame"], [])
        self.assertFalse(any(app.per_frame_series(dict(data, fps=[]), "latency", 1).values()))

    def test_aggregate_fps_uses_measured_end_and_duration(self):
        data = {"fps_t": [2000, 4000], "fps": [40, 20],
                "timestats_samples": [[2000, 60, 40, {}, 1.5], [4000, 10, 20, {}, 0.5]],
                "app_cpu": [[500, 100], [501, 100], [2000, 200], [2600, 20],
                            [3500, 70], [3900, 70], [4001, 60]]}
        for source in ("timestats", "ios"):
            derived = app.per_frame_series(data, source, 1)
            self.assertEqual(derived["app_cpu_ms_per_frame"], [[501, 25], [2000, 50], [3900, 35]])

    def test_legacy_recording_and_clipped_selection(self):
        h = hub()
        original = {"fps_ts_ms": [1000], "fps": [50], "gpu_usage": [[1420, 25]],
                    "app_cpu": [[1425, 220]], "power": [[1430, -500000, 4000000, 2000, 80]]}
        h.replay_meta, h.replay_series = {"source": "latency"}, original
        series = h.snapshot(all_data=True)["series"]
        self.assertEqual(series["gpu_busy_ms_per_frame"], [[1420, 5]])
        self.assertEqual(series["app_cpu_ms_per_frame"], [[1425, 44]])
        self.assertEqual(series["energy_mj_per_frame"], [[1430, 40]])
        saved = dict(original, **{key: series[key] for key in app.FRAME_METRICS})
        h.replay_series = app.slice_session_series(saved, 1400, 1500)
        self.assertEqual(h.replay_series["fps"], [])
        replay = h.snapshot(all_data=True)["series"]
        for key in app.FRAME_METRICS:
            self.assertEqual(replay[key], series[key])
            self.assertNotIn(key, original)

    def test_external_power_with_full_ios_battery(self):
        event = app.parse_ios_modern_line(
            '{"InstantAmperage": 150, "Voltage": 4000, "IsCharging": false, '
            '"ExternalConnected": true}', "battery")[0]
        self.assertTrue(event[2]["charging"])


class Measurements(unittest.TestCase):
    def test_android_thermal_service(self):
        result = app.parse_device_status_output(
            "Thermal Status: 1\nTemperature{mValue=55, mType=0, mName=cached}\n"
            "Current temperatures from HAL:\nTemperature{mValue=37.25, mType=0, mName=cpu1}\n"
            "Temperature{mValue=40.4, mType=0, mName=cpu2}\n"
            "Temperature{mValue=33.1, mType=1, mName=graphics}\n"
            "Temperature{mValue=49.5, mType=3, mName=skin}")
        self.assertEqual(result["sensor_temps"], {"cpu": 40.4, "gpu": 33.1})
        self.assertEqual(result["thermal_status"], 1)

    def test_sysfs_usability_with_partial_or_idle_data(self):
        for fields, expected in (("current_now=0\nvoltage_now=3900000", (0, 3900000)),
                                 ("current_now=-10000\nvoltage_now=NA", (-10000, None))):
            with patch.object(app, "adb_shell", side_effect=["status: 3", fields]), \
                    patch.object(app, "fetch_battery_current", return_value=None), \
                    patch.object(app, "POWER_NODES", ("battery",)):
                self.assertEqual(app.fetch_power("adb", "dev")[:2], expected)

    def test_thermal_zones(self):
        data = ("thermal_zone1 cpu-1-0 34500\nthermal_zone2 cpuss-0 41200\n"
                "thermal_zone4 gpuss-1 31500\nthermal_zone5 gpu -273000\n"
                "thermal_zone8 battery 29800\nthermal_zone9 cpu_invalid 999999")
        self.assertEqual(app.parse_thermal_output(data),
                         {"cpu": 41.2, "cpuss_0": 41, "gpu": 31.5, "battery": 29.8})

    def test_signed_usb_current_and_unplug(self):
        h = hub()
        with patch.object(app, "adb_shell", side_effect=[
                "USB powered: true\nstatus: 2\nvoltage: 4000\nlevel: 89",
                "USB powered: false\nstatus: 3\nvoltage: 3900\nlevel: 88"]), \
                patch.object(app, "fetch_battery_current", side_effect=[-250000, -300000]):
            h._poll_power()
            self.assertIn("外接电源", h.power_note)
            self.assertEqual(h.power_points[-1][1:4], (-250000, 4000000, None))
            self.assertEqual(app.battery_power_mw(h.power_points[-1]), 1000)
            h._poll_power()
        self.assertIsNone(h.power_note)
        self.assertEqual(h.power_points[-1][1:4], (-300000, 3900000, 1170))
        self.assertEqual(app.battery_power_mw([0, 200000, 4100000, 0, 50, "ios-battery-charging"]), 820)

    def test_partial_battery_measurements_do_not_invent_zero(self):
        h = hub()
        with patch.object(app, "fetch_power", side_effect=[
                (None, 3999000, 50, None, None, None),
                (-500000, None, 50, None, "battery-service", None),
                (300000, 4000000, 50, (1.0, 2000), "dumpsys", {"plugged": True, "status": 2})]):
            for _ in range(3):
                h._poll_power()
        self.assertTrue(h.collect_power)
        self.assertEqual([p[1:4] for p in h.power_points], [
            (None, 3999000, None), (-500000, None, None), (None, 4000000, None)])
        self.assertTrue(all(app.battery_power_mw(p) is None for p in h.power_points))

    def test_csv_and_interval_replay(self):
        h = hub()
        h.thermal_points.append((1000, 29, 40.2, 37.5))
        h.power_points.append((1000, 250000, 4000000, None, 84, "battery-service-plugged"))
        for key, points in h.gpu_points.items():
            points.extend([(1000, 12.5), (3000, 15.5)])
        rows = list(csv.DictReader(io.StringIO(app.export_csv(h))))
        self.assertEqual(rows[0]["battery_power_mw"], "1000.0")
        self.assertEqual(rows[0]["power_mw"], "")
        self.assertEqual(rows[0]["cpu_temp_c"], "40.2")
        self.assertEqual(rows[0]["gpu_temp_c"], "37.5")
        for key in gpu.METRICS:
            self.assertEqual(rows[0][key], "12.5")
        series = h.snapshot(all_data=True)["series"]
        stats = app.summarize_interval_series(series, 500, 3000)
        self.assertEqual(stats["current_ua"][0], 250000)
        self.assertEqual(stats["voltage_uv"][0], 4000000)
        self.assertEqual(stats["battery_power_mw"][0], 1000)
        self.assertNotIn("power", stats)
        cut = app.slice_session_series(series, 500, 1500)
        h.replay_meta, h.replay_series = {"source": "latency"}, series
        replay = h.snapshot()["series"]
        for key in gpu.METRICS:
            self.assertEqual(stats[key], (14, 12.5, 15.5, 2))
            self.assertEqual(cut[key], [[1000, 12.5]])
            self.assertEqual(replay[key], [[3000, 15.5]])


if __name__ == "__main__":
    unittest.main()
