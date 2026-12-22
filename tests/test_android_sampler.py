"""Android chart selection, service protocol and clock boundaries. No device needed."""
import csv
import io
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import android_sampler as sampler
import MobilePerfMonitor as app


def hub(keys, source="latency", running=True):
    h = app.CollectorHub(source, "L", "com.game", 1, 60, "adb", "test")
    h.set_charts(keys)
    if running:
        h.running = True
        with h.lock:
            h._update_jobs()
    return h


class DemandTests(unittest.TestCase):
    def test_all_charts_and_derived_sources(self):
        self.assertEqual(33, len(sampler.BASE) + len(app.FRAME_METRICS) + len(app.gpu_counters.METRICS))
        for key in sampler.BASE:
            self.assertEqual({key}, hub([key]).required)
        for key, spec in app.FRAME_METRICS.items():
            h = hub([key])
            self.assertEqual(h.required, {"fps", spec[3]})
            self.assertEqual(h.gpu_selection, {spec[3]} & app.gpu_counters.METRICS.keys())
            self.assertFalse(h._jobs["network"] or h._jobs["detail"])
        h = hub(sampler.POWER_PRESET)
        self.assertFalse(sampler.fields(h.required))
        h.set_charts(sampler.COMMON_PRESET)
        self.assertNotIn("T", sampler.fields(h.required))
        self.assertFalse(h.gpu_selection)
        h = hub(app.gpu_counters.METRICS, running=False)
        self.assertFalse(h.required)
        self.assertEqual(set(app.gpu_counters.METRICS), h.gpu_selection)

    def test_triangles_keeps_only_fps_and_input_primitives_active(self):
        h = hub([app.TRIANGLES_PER_FRAME])
        self.assertEqual(h.gpu_selection, {app.POLYGON_RATE})
        self.assertEqual(h._jobs["frames"], {"fps"})
        self.assertFalse(h._jobs["device"])
        h.running = False
        h.set_charts([app.POLYGON_RATE])
        self.assertFalse(h.required)
        self.assertEqual(h.gpu_selection, {app.POLYGON_RATE})
        h.set_charts([])
        self.assertFalse(h.gpu_selection)

    def test_all_workers_park_even_in_auto_or_timestats(self):
        for source in ("latency", "auto", "timestats"):
            h = hub([], source, running=False)
            idle = threading.Event()
            h._close_system = idle.set
            with patch.object(app, "adb_shell") as shell, patch.object(app, "timestats") as ts:
                h.start()
                try:
                    self.assertTrue(idle.wait(2))
                    self.assertFalse(any(h._jobs.values()))
                    self.assertIsNone(h.gpu_monitor)
                finally:
                    h.stop()
                    for thread in (h._thread, h._aux_thread, h._memory_thread, h._network_thread):
                        thread.join(2)
                        self.assertFalse(thread.is_alive())
                shell.assert_not_called()
                ts.assert_not_called()

    def test_rapid_switch_rejects_stale_network_reply(self):
        h = hub(["network", "fps"])
        h._network_uid = 10
        h._network_prev = (1, 100, 100)
        first = h._jobs["network"]
        frames = h._jobs["frames"]

        def switch(*args):
            h.set_charts(["fps"])
            h.set_charts(["network", "fps"])
            return 300, 400

        with patch.object(app, "fetch_network_bytes", side_effect=switch):
            h._poll_network(first)
        self.assertIsNot(first, h._jobs["network"])
        self.assertIs(frames, h._jobs["frames"])
        with patch.object(app, "fetch_network_bytes", return_value=(500, 600)):
            h._poll_network(h._jobs["network"])
        self.assertFalse(h.network_points)
        self.assertEqual({"network"}, set(h.sample_breaks))

    def test_pause_stops_both_producers_and_resets_deltas(self):
        h = hub(["cpu_usage", "network"])
        h._system_session = Mock()
        h.gpu_monitor = Mock()
        h.set_paused(True)
        self.assertFalse(any(h._jobs.values()))
        h._system_session.transport.stopped.set.assert_called_once()
        h.gpu_monitor.stopped.set.assert_called_once()
        h.set_charts(["cpu_usage"])
        h.set_paused(False)
        self.assertEqual(h._jobs["device"], {"cpu_usage"})
        self.assertFalse(h._jobs["network"])
        self.assertEqual(set(h.sample_breaks), {"cpu_usage", "network"})

    def test_battery_reads_share_one_command(self):
        h = hub(["power", "battery_level", "voltage", "current", "temperature"])
        battery = ("level: 58\nvoltage: 4000\ntemperature: 355\nstatus: 3\n"
                   "Result: Parcel(\n  0x00000000: 00000000 00000000 00000001 000b8538\n"
                   "  0x00000010: 00000000\n)")
        with patch.object(h, "_read_system", return_value={"thermal": ""}), \
                patch.object(app, "parse_thermal_output", return_value={"cpu": 44, "gpu": 42}), \
                patch.object(app, "battery_property_txn", return_value=1), \
                patch.object(app, "adb_shell", return_value=battery) as shell:
            h._poll_device(h._jobs["device"])
        self.assertEqual(shell.call_count, 1)
        self.assertEqual(shell.call_args[0][2], ["dumpsys battery; service call batteryproperties 1 i32 2 || true"])
        self.assertEqual(h.power_points[-1][3], 3020)
        self.assertEqual(h.battery_level_points[-1][1], 58)
        self.assertEqual(h.thermal_points[-1][1:], (35.5, 44, 42))
        h.set_charts(["voltage"])
        with patch.object(app, "adb_shell", return_value=battery) as shell:
            h._poll_device(h._jobs["device"])
        self.assertEqual(shell.call_args[0][2], ["dumpsys battery"])
        self.assertIsNone(h.power_points[-1][3])

    def test_memory_and_display_combined_but_vss_alone_needs_no_dump(self):
        h = hub(["memory", "memory_detail", "brightness", "refresh_rate"])
        result = "TOTAL PSS: 1024 TOTAL RSS: 2048 TOTAL SWAP PSS: 0\nVmSize: 3072 kB\n"
        with patch.object(app, "fetch_app_pid", return_value=91) as pid, \
                patch.object(app, "adb_shell", return_value=result) as shell:
            h._poll_memory_thermal(h._jobs["detail"])
            cmd = shell.call_args[0][2][0]
            for key in ("dumpsys display", "dumpsys meminfo 91", "VmSize", "MemAvailable"):
                self.assertEqual(cmd.count(key), 1)
            self.assertNotIn("thermalservice", cmd)
            self.assertEqual(h.app_memory_points[-1][1:3], (1, 2))
            self.assertEqual(h.app_memory_points[-1][6], 3)
            h.set_charts(["vss"])
            shell.return_value = "VmSize: 4096 kB"
            h._poll_memory_thermal(h._jobs["detail"])
            self.assertNotIn("dumpsys", shell.call_args[0][2][0])
            self.assertNotIn("VmSwap", shell.call_args[0][2][0])
            self.assertIsNone(h.app_memory_points[-1][1])
            self.assertEqual(h.app_memory_points[-1][6], 4)
            pid.assert_called_once()

    def test_vm_swap_and_swap_pss_keep_separate_values_and_old_sessions(self):
        h = hub(["memory"])
        raw = ("TOTAL PSS: 1716908 TOTAL RSS: 1153848 TOTAL SWAP PSS: 719775\n"
               "VmSize: 28327140 kB\nVmSwap: 743588 kB\nMemAvailable: 2658676 kB\n")
        with patch.object(app, "fetch_app_pid", return_value=91), \
                patch.object(app, "adb_shell", return_value=raw) as shell:
            h._poll_memory_thermal(h._jobs["detail"])
            shell.assert_called_once()
            self.assertEqual(shell.call_args[0][2][0].count("/proc/91/status"), 1)
            self.assertIn("VmSwap", shell.call_args[0][2][0])
        row = h.app_memory_points[-1]
        self.assertEqual((row[5], row[20]), (702.9, 726.2))
        self.assertEqual([r[0] for r in app.MEMORY_USAGE_LINES if "Swap" in r[1]], [20, 5])
        h.app_memory_points.append((row[0] + 1000,) + row[1:20])
        stats = app.summarize_interval_series(h.snapshot(True)["series"], row[0], row[0] + 1000)
        self.assertEqual(stats["app_vm_swap"], (726.2, 726.2, 726.2, 1))
        self.assertEqual(stats["app_swap_pss"][-1], 2)
        rows = list(csv.DictReader(io.StringIO(app.export_csv(h))))
        self.assertEqual([(e["app_swap_pss_mb"], e["app_vm_swap_mb"]) for e in rows],
                         [("702.9", "726.2"), ("702.9", "")])
        self.assertEqual(app.parse_meminfo_summary("VmSwap: 0 kB"), {"vm_swap": 0})
        self.assertNotIn("vm_swap", app.parse_meminfo_summary("VmSize: 10 kB"))

    def test_availmem_is_independent_of_memavailable_and_swapcached(self):
        raw = ("MemAvailable: 3222032 kB\nMemFree: 192448 kB\nBuffers: 1064 kB\n"
               "SwapCached: 19984 kB\nCached: 2985692 kB\nSReclaimable: 107944 kB\n")
        values = app.parse_meminfo_summary(raw)
        self.assertEqual(values["android_avail"], (192448 + 2985692) // 1024)
        self.assertEqual(values["available_memory"], round(3222032/1024, 1))
        self.assertNotIn("android_avail", app.parse_meminfo_summary("MemFree: 5 kB\nSwapCached: 1 kB"))
        self.assertNotIn("android_avail", app.parse_meminfo_summary("Cached: 200 kB\nMemFree: -2 kB"))
        self.assertEqual(app.parse_meminfo_summary("MemFree: 0 kB\nCached: 0 kB"), {"android_avail": 0})
        # Add in KiB, then truncate once, including the carry across a MiB boundary.
        self.assertEqual(app.parse_meminfo_summary("MemFree: 888 kB\nCached: 888 kB")["android_avail"], 1)

    def test_named_cpu_sensor_not_confused_with_peak_or_zone_index(self):
        thermal = app.parse_thermal_output(
            "thermal_zone73 cpu-1-7 65700\nthermal_zone10 cpu_therm 56864\n"
            "thermal_zone11 cpu-0-0 57800\nthermal_zone12 cpuss-1 57500\n"
            "thermal_zone51 cpuss-0 61999\n")
        self.assertEqual(thermal, {"cpu": 65.7, "cpuss_0": 61})
        bad = "thermal_zone25 cpuss-0 -273000\nthermal_zone7 cpu-1-3 47\n"
        self.assertEqual(app.parse_thermal_output(bad), {"cpu": 47})
        self.assertNotIn("cpuss_0", app.parse_thermal_output("thermal_zone25 cpu_therm 49001\n"))
        self.assertEqual(app.parse_thermal_output("thermal_zone25 CPUSS-0 46.8\n")["cpuss_0"], 46)

    def test_cpuss_and_availmem_preserve_history_and_share_queries(self):
        h = hub(["temperature", "memory"])
        memory = ("TOTAL PSS: 1716908 TOTAL RSS: 1153848 TOTAL SWAP PSS: 719775\n"
                  "MemAvailable: 3072000 kB\nMemFree: 102400 kB\nCached: 2048000 kB\n")
        thermal = ("thermal_zone39 gpuss-1 60000\nthermal_zone24 cpu_therm 56864\n"
                   "thermal_zone31 cpu-1-2 64000\nthermal_zone25 cpuss-0 61700\n")
        with patch.object(app, "fetch_app_pid", return_value=91), \
                patch.object(app, "adb_shell", return_value=memory) as shell:
            h._poll_memory_thermal(h._jobs["detail"])
            shell.assert_called_once()
            self.assertEqual(shell.call_args[0][2][0].count("/proc/meminfo"), 1)
            self.assertIn("Cached", shell.call_args[0][2][0])
        h._poll_temperatures(h._jobs["device"], {"thermal": thermal}, "temperature: 408\n")
        self.assertEqual(h.thermal_points[-1][1:], (40.8, 64.0, 60.0, 61))
        m = h.app_memory_points[-1]
        self.assertEqual((m[12], m[21]), (3000.0, 2100.0))
        h.thermal_points.append((m[0]+1000, 40, 65, 60))
        h.app_memory_points.append((m[0]+1000,) + m[1:21])
        rows = list(csv.DictReader(io.StringIO(app.export_csv(h))))
        self.assertEqual([r["android_avail_mem_mb"] for r in rows if r["android_avail_mem_mb"]], ["2100"])
        self.assertEqual([r["cpuss_0_temp_c"] for r in rows if r["cpuss_0_temp_c"]], ["61"])
        intervals = app.summarize_interval_series(h.snapshot(True)["series"], m[0]-500, m[0]+1500)
        self.assertEqual(intervals["android_avail_mem"], (2100.0, 2100.0, 2100.0, 1))
        self.assertEqual(intervals["temp_cpuss_0"], (61, 61, 61, 1))
        self.assertEqual(intervals["device_available_memory"][-1], 2)
        self.assertEqual(intervals["temp_cpu"][-1], 2)

    def test_native_failure_uses_only_requested_fallback_and_backs_off(self):
        h = hub(["cpu_freq"])
        h._chip_fetched = True
        h.cores, h.chip_info = 2, {"abi": "arm64-v8a"}
        service = Mock()
        service.transport.stopped.is_set.return_value = False
        service.read.side_effect = EOFError()
        with patch.object(sampler, "SystemSession", return_value=service) as session, \
                patch.object(app, "write_ui_log"), \
                patch.object(app, "adb_shell", return_value="NA\n1333000\nSTAT\n") as shell:
            for _ in range(2):
                h._poll_device(h._jobs["device"])
            session.assert_called_once()
            service.close.assert_called_once()
            service.read.assert_called_once_with("F", 2, None)
            self.assertEqual(shell.call_count, 2)
            self.assertNotIn("/proc/stat", shell.call_args[0][2][0])
        self.assertEqual(h.cpu_freq_points[-1][1], [None, 1333])
        self.assertFalse(h.cpu_usage_points)

    def test_cpu_baselines_and_pid_reuse(self):
        h = hub(["app_cpu"])
        h.cores = 8
        self.assertEqual(set(sampler.fields(h.required)), {"S", "A"})
        with patch.object(h, "_resolve_pid", return_value=32), patch.object(h, "_read_system") as read:
            def poll(ticks, start, total):
                read.return_value = {"cpu": "STAT\ncpu %d 0 0 0 0 0 0" % total,
                                     "app": "APP_STAT\n32 (Game) %d %d" % (ticks, start)}
                h._poll_device(h._jobs["device"])

            poll(11, 17, 800)
            poll(51, 17, 1600)
            self.assertEqual(h.app_cpu_points[-1][1], 40)
            poll(90, 18, 2400)
            h.set_charts([])
            h.set_charts(["app_cpu"])
            poll(130, 18, 3200)
            self.assertEqual(len(h.app_cpu_points), 1)
            self.assertFalse(h.cpu_usage_points or h.thread_cpu_points)
            poll(160, 18, 4000)
            self.assertEqual(h.app_cpu_points[-1][1], 30)

    def test_cpu_only_discovery_and_no_duplicate_probe(self):
        h = hub(["cpu_usage"])
        # Simulate a device without an ARM64 service.
        with patch.object(app, "adb_shell", return_value="POSSIBLE=0-3\nro.product.cpu.abi=x86") as shell:
            for _ in range(2):
                h._read_system(h._jobs["device"], "S", None)
            self.assertEqual(h.cores, 4)
            shell.assert_called_once()
            self.assertNotIn("dumpsys", shell.call_args[0][2][0])
            h.set_charts(["cpu_usage", "gpu_freq"])
            h._read_system(h._jobs["device"], "SG", None)
            self.assertEqual(shell.call_count, 2)
            self.assertIn("GLES:", shell.call_args[0][2][0])

    def test_unchanged_power_source_keeps_its_window(self):
        h = hub(["current"])
        with patch.object(app, "battery_property_txn", return_value=1), \
                patch.object(app, "adb_shell", return_value="level: 10"), patch.object(h, "_poll_power"):
            h._poll_device(h._jobs["device"])
            h._power_change = (1, 2, 3)
            h.set_charts(["current", "power", "voltage"])
            h._poll_device(h._jobs["device"])
            self.assertEqual(h._power_change, (1, 2, 3))
            h.set_charts(["voltage"])
            h.set_charts(["current"])
            h._poll_device(h._jobs["device"])
            self.assertIsNone(h._power_change)

    def test_zero_busy_denominator_stays_missing(self):
        h = hub(["gpu_usage"])
        with patch.object(h, "_read_system", return_value={
                "gpu": "/sys/class/kgsl/kgsl-3d0/gpubusy=0 0\n"}), patch.object(app, "fetch_gpu") as fallback:
            h._poll_device(h._jobs["device"])
            fallback.assert_not_called()
        self.assertFalse(h.gpu_usage_points)


class SystemProtocolTests(unittest.TestCase):
    def test_split_records_and_thread_identity(self):
        session = sampler.SystemSession("adb", "test")
        session.process = Mock(stdin=io.BytesIO())
        session.chunks = iter([b"@cpu\nSTAT\n@ap", b"p\nAPP_THREADS\n7 (Render@1)) 25 120\n@e", b"nd\n"])
        result = session.read("TS", 8, 42)
        self.assertEqual(session.process.stdin.getvalue(), b"TS 8 42\n")
        threads = app.parse_app_metrics_output(result["app"], compact=True, include_start=True)[4]
        self.assertEqual(threads, {7: ("Render@1)", 25, 120)})
        self.assertFalse(app.calculate_thread_cpu({7: ("Render@1)", 20, 119)}, threads, 800, 8))
        self.assertEqual(app.calculate_thread_cpu({7: ("Render@1)", 20, 120)}, threads, 800, 8)[0][2], 5)

    def test_incomplete_duplicate_and_invalid_records_rejected(self):
        session = sampler.SystemSession("adb", "test")
        session.process = Mock(stdin=io.BytesIO())
        for block, error in [(b"@cpu\npartial", EOFError), (b"@app\n@app\n@end\n", ValueError),
                             (b"@oops\n@end\n", ValueError)]:
            session.chunks = iter([block])
            with self.assertRaises(error):
                session.read("S", 8, None)
        with self.assertRaises(ValueError):
            session.read("", 8, None)


class DeviceClockTests(unittest.TestCase):
    @staticmethod
    def packet(boot=10_000_000_000, mono=3_000_000_000):
        return (boot, mono, 20_000_000_000, boot + 10000, boot + 15000,
                boot + 6000000, boot + 10000000)

    def clock(self, phase=0):
        c = sampler.DeviceClock(phase)
        ns = self.packet()
        c.calibrate([(10015, 10105, ns), (9995, 10015, ns)])
        return c

    def test_clock_calibration_selects_fastest_and_is_immutable(self):
        clock = self.clock(75)
        self.assertEqual(clock.offset, 0)
        self.assertEqual(clock.frame_offset, 7000)
        self.assertEqual(clock.boundary(10100), 11075)
        self.assertEqual(clock.metadata()["rtt_ms"], 10)
        clock.calibrate([(9810, 9821, self.packet())])
        self.assertEqual(clock.offset, 0)
        clock.observe(self.packet(11_000_000_000, 3_200_000_000))
        self.assertEqual(clock.frame_offset, 7800)
        self.assertEqual(clock.generation, 1)
        self.assertEqual(clock.offset, 0)

    def test_invalid_protocol_and_clock(self):
        for line in ("1 2", "1 1 2 1 2 3 2", "0 42 0 1 2 3 4", "1 2 x"):
            with self.assertRaises(ValueError):
                sampler.DeviceClock.decode(line)
        with self.assertRaises(ValueError):
            sampler.DeviceClock().calibrate([(2000, 1000, self.packet())])

    def test_shell_uses_uptime_when_valid(self):
        clock = self.clock()
        self.assertEqual(sampler.shell_time("out\nMPM_BOOT=10.20\n", clock, 10000, 10250), 10200)
        self.assertEqual(sampler.shell_time("MPM_BOOT=66.20", clock, 10000, 10250), 10125)
        self.assertEqual(sampler.shell_time("", clock, 10000, 10250), 10125)

    def test_native_batch_retains_real_time_and_never_bursts(self):
        service = sampler.SystemSession("adb", "test")
        service.clock = self.clock()
        service._native = True
        service.process = Mock()
        body = {"clock": " ".join(map(str, self.packet())), "battery": "voltage: 4000"}
        with patch.object(service, "_exchange", side_effect=lambda *args: dict(body)) as exchange, \
                patch.object(service.clock, "now", side_effect=[9800, 10700, 14800]):
            first = service.read("SI", 8, None)
            second = service.read("SI", 8, None)
            late = service.read("SI", 8, None)
        self.assertEqual([v["times"]["target"] for v in [first, second, late]], [10000, 11000, 15000])
        self.assertEqual(first["times"]["power"], 10006)
        self.assertEqual(exchange.call_args_list[1][0][-1], 10_994_000_000)
        self.assertEqual(exchange.call_count, 3)

    def test_one_native_request_and_no_duplicate_battery_command(self):
        h = hub(["temperature", "cpu_usage", "power", "battery_level"])
        sample = ("level: 50\nvoltage: 4000\ntemperature: 365\nstatus: 3\n"
                  "Result: Parcel(\n  0x00000000: 00000000 00000000 00000001 000b8538\n"
                  "  0x00000010: 00000000\n)")
        data = dict(cpu="STAT\ncpu 11 0 0 100 0 0 0", battery=sample,
                    thermal="thermal_zone5 cpuss-0 63300\nthermal_zone6 gpuss-0 61000\n",
                    times={"cpu": 12300, "thermal": 12302, "power": 12307})
        with patch.object(h, "_read_system", return_value=data) as read, \
                patch.object(app, "battery_property_txn", return_value=1), patch.object(app, "adb_shell") as sh:
            h._poll_device(h._jobs["device"])
            sh.assert_not_called()
        self.assertIn("I", read.call_args[0][1])
        self.assertEqual(h.thermal_points[-1][0], 12302)
        self.assertEqual(h.power_points[-1][:4], (12307, 755000, 4000000, 3020))
        self.assertEqual(h.battery_level_points[-1], (12307, 50))

    def test_frames_on_integer_grid_skip_partial_start_and_survive_delayed_return(self):
        h = hub(["fps"])
        h.device_clock = self.clock()
        def read(millis, collection_s):
            rows = [(0, t * 1000000, 0) for t in millis]
            with patch.object(app, "fetch_latency", return_value=(16666666, rows)), \
                    patch.object(app.time, "time", return_value=collection_s):
                h._poll_latency(h._jobs["frames"])
        read([3200], 10.4)
        read([3200, 3400, 3800, 4000, 4100, 4590], 12.7)
        read([4590, 4900, 5000, 5600, 6010], 15)
        self.assertEqual(list(h.fps_points), [(11000, 4), (12000, 2)])
        self.assertEqual([t for t, _, _ in h.frames],
                         [10400, 10800, 11000, 11100, 11590, 11900, 12000, 12600, 13010])
        self.assertEqual(h.frames[-1][2], 410)
        h.device_clock.observe(self.packet(14_000_000_000, 6_200_000_000))
        read([6010, 6200], 15)
        self.assertEqual(len(h.frames), 9)
        self.assertIn("fps", h.sample_breaks)

    def test_energy_matches_completed_window_on_both_sides_of_boundary(self):
        s = dict(fps_t=[1000, 2000], fps=[20, 40],
                 power=[[1995, 0, 0, 1000], [2010, 0, 0, 1000], [2499, 0, 0, 1000], [3000, 0, 0, 1000]])
        self.assertEqual(app.per_frame_series(s, "latency", 1, {"origin_ms": 1000})["energy_mj_per_frame"],
                         [[1995, 50], [2010, 50], [3000, 25]])

    def test_kgsl_shared_time_does_not_query_uptime_again(self):
        gpu = app.gpu_counters.GpuCounters("adb", "test")
        gpu.device_clock = self.clock()
        with patch.object(gpu, "_call") as shell:
            self.assertEqual(gpu._clock_offset(), 0)
            shell.assert_not_called()


class FrameClockTests(unittest.TestCase):
    def read(self, h, times, now, ready_only=False):
        rows = [(0, 0 if ready_only else t * 1000000, (t - 3) * 1000000) for t in times]
        with patch.object(app, "fetch_latency", return_value=(16666667, rows)), \
                patch.object(app.time, "time", return_value=now):
            h._poll_latency(h._jobs["frames"])

    def test_jitter_and_pause_do_not_change_frame_times_or_average(self):
        h = hub(["fps"])
        self.read(h, [80, 100], 10)
        self.assertFalse(h.frames)
        self.read(h, [100, 120, 140], 10.2)
        self.read(h, [140, 160, 180], 10.21)
        h.set_paused(True)
        h.set_paused(False)
        self.read(h, [180, 1900, 2000], 12)
        self.read(h, [2000, 2020, 2040], 12.2)
        snap = h.snapshot(True)
        series = snap["series"]
        self.assertEqual(series["ft"], [20] * 6)
        self.assertEqual(series["t"], sorted(set(series["t"])))
        self.assertEqual(snap["stats"]["avg_fps"], 50)
        self.assertEqual(series["t"][2] - series["t"][1], 20)
        self.assertEqual(snap["frame_column"], 1)
        h.replay_meta = dict(snap["meta"], frame_column=1, source="latency")
        h.replay_series = dict(t_ms=series["t"], frame_ms=series["ft"])
        self.assertEqual(h.snapshot(True)["stats"]["avg_fps"], 50)

    def test_ready_only_device_and_overwritten_ring(self):
        h = hub(["fps"])
        self.read(h, [100, 120], 10, True)
        self.read(h, [120, 140], 10.1, True)
        self.read(h, [1800, 1820, 1840], 12)
        self.assertEqual(h.snapshot(True)["frame_column"], 2)
        self.assertEqual([f[2] for f in h.frames], [20, 20, 20])
        self.assertIn("fps", h.sample_breaks)
