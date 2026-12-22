"""Offline behavior of the explicit Mobile Perf Monitor skill."""
import csv
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/mobile-perf-monitor/scripts"))
import mpm
import mpm_capture

app = mpm.application(ROOT)


class SkillTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def cmd(self, *args):
        parsed = mpm.parser().parse_args([str(a) for a in args])
        with patch.object(app.subprocess, "Popen", side_effect=AssertionError("unexpected external process")):
            return mpm.dispatch(app, parsed)

    def session(self, file="a.json", source="latency", meta=None, **series):
        path = self.tmp / file
        data = dict(source=source, interval=1, frame_column=1, refresh_ms=16.7)
        data.update(meta or {})
        app.save_session(str(path), data, series)
        return path

    def export(self, path):
        hub = app.CollectorHub("latency", "", "", 1, 300, "", None)
        hub.replay_meta, hub.replay_series = app.load_session(str(path))
        out = path.with_suffix(".csv")
        with out.open("w", encoding="utf-8-sig", newline="") as f:
            f.write(app.export_csv(hub))
        return out

    def test_budget_and_distinct_rss_round_trip_whole_and_range(self):
        path = self.session(meta={"refresh_ms": 8.333333}, t_ms=[0, 500, 1000, 1500],
                            frame_ms=[16.666666, 16.666667, 25, 126],
                            refresh_rate=[[0, 60], [500, 120]],
                            app_rss=[[300, 0], [1100, 239]],
                            app_memory=[[300, 101, 240], [800, 99, 241], [1500, 102, None]])
        out = self.export(path)
        with out.open(encoding="utf-8-sig", newline="") as f:
            rows = {float(row["t_ms"]): row for row in csv.DictReader(f)}
        self.assertEqual(rows[300]["app_rss_mb"], "0")
        self.assertEqual(rows[300]["meminfo_rss_mb"], "240")
        self.assertFalse(rows[800]["app_rss_mb"])
        self.assertFalse(rows[1100]["meminfo_rss_mb"])
        for bounds in [(), ("--range", 0, 1)]:
            a, b = [self.cmd("summary", p, "--focus", "all", *bounds) for p in (path, out)]
            self.assertEqual(a["frames"]["jank"], 0)  # timestamps have gaps, no baseline
            self.assertEqual(a["frames"]["slow50"], 0 if bounds else 1)
            self.assertEqual(a["frames"], b["frames"])
            self.assertEqual(a["metrics"], b["metrics"])
            self.assertEqual(b["metrics"]["meminfo_rss_MiB"]["n"], 2)
            self.assertEqual(b["metrics"]["app_rss_MiB"]["n"], 1 if bounds else 2)
            self.assertFalse(any("默认帧预算" in x for x in b.get("notes", [])))

    def test_overview_range_starts_at_first_sensor_even_before_first_frame(self):
        path = self.session(t_ms=[2000, 2500, 3000], frame_ms=[36, 18, 128],
                            app_memory=[[1000, 100, 225], [2200, 115, 240]],
                            app_rss=[[1200, 199], [2500, 204]])
        a, b = [self.cmd("summary", p, "--range", 0, 1.5) for p in (path, self.export(path))]
        self.assertEqual(a["frames"], b["frames"])
        self.assertEqual(a["metrics"], b["metrics"])
        self.assertEqual(b["frames"]["jank"], 0)
        self.assertEqual(b["frames"]["frames"], 1)
        self.assertEqual(b["metrics"]["app_rss_MiB"]["mean"], 199)
        self.assertEqual(b["metrics"]["meminfo_rss_MiB"]["mean"], 232.5)

    def test_legacy_frames_repeated_times_and_separate_battery_samples(self):
        path = self.session(meta={"frame_column": None, "refresh_ms": 8.333333},
                            t_ms=[0, 30, 50, 50], frame_ms=[15, 30, 20, 17],
                            fps_ts_ms=[0, 1000, 1000], fps=[30, 20, 19],
                            thermal=[[0, 33, 47, 46], [1000, 34, 47, 46]],
                            battery_temp=[[100, 36], [1100, 37]],
                            app_rss=[[500, 10], [500, 12]])
        out = self.export(path)
        for bounds in [(), ("--range", 0.05, 0.9)]:
            a, b = [self.cmd("summary", p, "--focus", "all", *bounds) for p in (path, out)]
            self.assertEqual(a["frames"], b["frames"])
            self.assertEqual(a["metrics"], b["metrics"])
            self.assertEqual(b["metrics"]["app_rss_MiB"]["n"], 2)
            self.assertEqual(b["metrics"]["battery_C"]["mean"], 36 if bounds else 33.5)
            if not bounds:
                self.assertEqual(b["frames"]["fps_samples"], 0)  # 50 ms cannot prove a complete second
                self.assertNotIn("drop", b["frames"])

    def test_offline_export_from_load_does_not_overwrite(self):
        path = self.session(t_ms=[0, 500], frame_ms=[15, 35], app_rss=[[0, 780]],
                            annotations=[{"t": 500, "text": "evt"}])
        original = path.read_bytes()
        out = self.tmp / "output.csv"
        with patch.object(sys, "argv", ["MobilePerfMonitor", "--load", str(path), "--out", str(out)]), \
                patch.object(app.subprocess, "Popen", side_effect=AssertionError("unexpected external process")), \
                patch("builtins.print"):
            app.main()
            saved = out.read_bytes()
            with self.assertRaises(app.ToolError):
                app.main()
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(out.read_bytes(), saved)
        self.assertIn(b"evt", saved)
        self.assertEqual(self.cmd("summary", out)["frames"]["jank"], 0)

    def test_old_rss_rows_are_not_added_twice_and_refresh_is_not_invented(self):
        out = self.tmp / "old.csv"
        out.write_text("t_ms,fps,frame_time_ms,app_rss_mb,app_pss_mb,refresh_hz\n"
                       "0,,20,105,,120\n1,,42,211,180,\n2,,20,107,,\n")
        report = self.cmd("summary", out, "--focus", "memory")
        self.assertEqual(report["metrics"]["app_rss_MiB"]["n"], 2)
        self.assertEqual(report["metrics"]["app_rss_MiB"]["mean"], 106)
        self.assertEqual(report["metrics"]["meminfo_rss_MiB"]["n"], 1)
        self.assertFalse(any("默认帧预算" in x for x in report["notes"]))
        self.assertNotIn("jank_threshold_ms", report["frames"])
        self.assertTrue(any("旧 CSV" in x for x in report["notes"]))

    def test_aggregate_csv_keeps_histogram_and_never_invents_jank(self):
        for src, hist in (("timestats", {"16": 1, "17": 2, "130": 1}),
                          ("timestats", {}), ("ios", {})):
            path = self.session(source=src, meta={"refresh_ms": 8.333333,
                                "platform": "ios" if src == "ios" else "android"},
                                timestats_samples=[[1000, None, 30, hist, 1]],
                                fps_ts_ms=[1000], fps=[30])
            a, b = [self.cmd("summary", p)["frames"] for p in (path, self.export(path))]
            self.assertEqual(a, b)
            for key in ("jank", "big_jank", "jank_method"):
                self.assertNotIn(key, b)
            if hist:
                self.assertEqual(b["slow50"], 1)

    def test_latency_cli_keeps_full_precision_and_rejects_conflicting_budgets(self):
        out = self.tmp / "cli.csv"
        app.write_csv(str(out), [1000000000, 1016666666, 1033333333], 8.333333)
        self.assertEqual(self.cmd("summary", out)["frames"]["jank"], 0)
        with out.open(encoding="utf-8-sig") as f:
            self.assertEqual([r["frame_time_ms"] for r in csv.DictReader(f) if r["frame_time_ms"]],
                             ["16.666666", "16.666667"])
        for period in ("0", "-1", "nan", "8.3"):
            out.write_text("present_time_ns,frame_time_ms,refresh_ms\n"
                           "1020000000,20,16.7\n1040000000,20," + period + "\n")
            with self.assertRaises(ValueError):
                self.cmd("summary", out)

    def test_replay_uses_native_statistics_and_is_offline(self):
        path = ROOT / "examples/sample_session.json"
        before = path.read_bytes()
        data = self.cmd("summary", path)
        meta, raw = app.load_session(str(path))
        hub = app.CollectorHub("latency", "", "", 1, 300, "", None)
        hub.replay_meta, hub.replay_series = meta, raw
        snap = hub.snapshot(all_data=True)
        keys = ("avg_fps", "p95_frame_ms", "p99_frame_ms", "big_jank", "jank", "frames")
        for key in keys:
            self.assertEqual(data["frames"][key], snap["stats"][key])
        self.assertEqual(path.read_bytes(), before)
        self.assertLess(len(json.dumps(data)), 2000)

    def test_gpu_only_csv_and_json_agree_no_fake_fps(self):
        counters = {k: [[500, 0], [1500, 20 if scale == 1 else 4000000]]
                    for k, (_, _, scale, _) in app.gpu_counters.METRICS.items()}
        path = self.session(gpu_read_coverage_pct=[[500, 89], [1500, 100]], **counters)
        report = self.cmd("summary", path, "--focus", "gpu")
        self.assertEqual(report["frames"], {})
        self.assertEqual(report["gpu_counters_available"], 8)
        self.assertEqual(report["metrics"]["gpu_preclipped_polygons_million_per_s"]["mean"], 2)
        self.assertEqual(report["metrics"]["gpu_read_MBps"]["mean"], 4)
        self.assertEqual(report["metrics"]["gpu_texture_read_MBps"]["mean"], 2)
        self.assertEqual(report["metrics"]["gpu_tex_l1_miss_pct"]["mean"], 10)
        hub = app.CollectorHub("latency", "", "", 1, 300, "", None)
        hub.replay_meta, hub.replay_series = app.load_session(str(path))
        csv = self.tmp / "export.csv"
        csv.write_text(app.export_csv(hub), encoding="utf-8-sig")
        other = self.cmd("summary", csv, "--focus", "gpu")
        self.assertEqual(other["metrics"], report["metrics"])

    def test_gpu_recording_retains_startup_timing_and_triangles_in_replay(self):
        timing = {"timing": {"polygon_window_ms": 1000}}
        snap = {"meta": {"pkg": "test.game"}, "kgsl_startup": timing,
                "series": {"gpu_triangles_per_frame": [[1000, 90000], [2000, 120000]]}}
        with patch.object(mpm_capture, "make_hub") as make_hub, \
                patch.object(mpm_capture, "collect", return_value=(snap, 2, [])):
            make_hub.return_value.source = "latency"
            result = self.cmd("record", "--pkg", "test.game", "--serial", "offline",
                              "--seconds", 2, "--preset", "gpu", "--out", self.tmp / "gpu.json")
        path = Path(result["saved"])
        meta, _ = app.load_session(str(path))
        self.assertEqual(meta["kgsl_startup"], timing)
        for recording in (path, self.export(path)):
            summary = self.cmd("summary", recording, "--focus", "gpu")
            self.assertEqual(summary["metrics"]["gpu_triangles_per_frame"]["mean"], 105000)

    def test_power_selection_missing_charging_and_zero_baseline(self):
        path = self.session(power=[[0, 10, 50, 2000, 90, "sysfs-plugged"],
                                   [1000, 10, 50, 0, 90, "sysfs"],
                                   [2000, 10, 50, 300, 90, "sysfs"]])
        data = self.cmd("summary", path, "--focus", "power")
        self.assertEqual(data["metrics"]["discharge_mW"]["mean"], 150)
        self.assertEqual(data["metrics"]["discharge_mW"]["n"], 2)
        other = self.cmd("compare", path, path, "--range", 0, 2, "--other-range", 2, 3)
        self.assertEqual(other["diff"]["discharge_mW"], [0, 300, 300])
        self.assertNotIn("avg_fps", other["diff"])
        with self.assertRaises(ValueError):
            self.cmd("summary", path, "--range", 10, 11)

    def test_frame_statistics_cover_aggregate_and_no_histogram(self):
        samples = [[1000, None, 40, {}, 1], [3000, None, 55, {}, 2]]
        for source in ("ios", "timestats"):
            path = self.session(source=source, timestats_samples=samples, fps_ts_ms=[1000, 3000], fps=[40, 55])
            data = self.cmd("summary", path)["frames"]
            self.assertEqual(data["avg_fps"], 50)
            for invalid in ("frames", "jank", "p95_frame_ms"):
                self.assertNotIn(invalid, data)
        path = self.session(source="timestats", timestats_samples=[[1000, 10, 10, {"20": 9, "130": 1}, 1]])
        data = self.cmd("summary", path)["frames"]
        self.assertEqual(data["p95_frame_ms"], 130)
        self.assertTrue(data["histogram_approximate"])

    def test_window_marks_thresholds_and_gaps(self):
        rows = dict(t_ms=[0, 500, 1000, 6500], frame_ms=[20, 50, 180, 20],
                    fps_ts_ms=[0, 1000, 6000], fps=[50, 44, 10],
                    interval_marks=[{"start_ms": 900, "end_ms": 1001, "text": "scene"}],
                    thread_cpu=[[0, [[7, "game", 79]]]])
        a = self.session(**rows)
        b = self.session("b.json", meta={"refresh_ms": 8.3}, **rows)
        first = self.cmd("summary", a, "--focus", "cpu", "--range", 0, 1, "--marks")
        self.assertEqual(first["frames"]["frames"], 2)
        self.assertEqual(first["frames"]["max_frame_ms"], 50)
        self.assertEqual(first["marks"][0][2], "scene")
        self.assertEqual(first["hot_threads"][0]["name"], "game")
        total = self.cmd("summary", a)
        self.assertNotIn("drop", total["frames"])  # no two verified full seconds
        self.assertEqual(total["frames"]["worst_frames_s_ms"][0], [1, 180])
        comp = self.cmd("compare", a, b)
        self.assertEqual(comp["diff"]["jank_per_min"], [0, 0, 0])  # refresh-independent
        self.assertEqual(comp["diff"]["avg_fps"][2], 0)

    def test_recent_skips_non_session_and_bad_csv(self):
        good = self.session(gpu_usage=[[50, 71]])
        (self.tmp / "settings.json").write_text('{"other":1}')
        (self.tmp / "bad.json").write_text('{"version":2')
        data = self.cmd("summary", "latest", "--sessions", self.tmp)
        self.assertEqual(data["file"], good.name)
        csv = self.tmp / "other.csv"
        csv.write_text("a,b\n15,30\n")
        with self.assertRaises(ValueError):
            self.cmd("summary", csv)
        csv.write_text("present_time_ns,frame_time_ms\n1020000000,20\n1040000000,20\n1000000000,\n")
        self.assertEqual(self.cmd("summary", csv)["frames"]["avg_fps"], 50)

    def test_clock_correction_keeps_measured_intervals(self):
        path = self.session(t_ms=[1100, 1200, 1197, 1300], frame_ms=[20, 30, 145, 32],
                            fps_ts_ms=[1000, 3000, 2000], fps=[60, 48, 21],
                            app_cpu=[[1900, 42]])
        before = path.read_bytes()
        report = self.cmd("summary", path, "--focus", "cpu")
        self.assertEqual(report["frames"]["worst_frames_s_ms"][0], [0.197, 145])
        self.assertNotIn("drop", report["frames"])
        self.assertNotIn("app_cpu_ms_per_frame", report["metrics"])
        self.assertTrue(report["notes"])
        self.assertEqual(path.read_bytes(), before)

    def test_capture_device_check_overwrite_and_presets(self):
        args = ("record", "--pkg", "test.game", "--serial", "wifi", "--seconds", 1,
                "--out", self.tmp / "result.json")
        with patch.object(app, "get_devices", return_value=["wifi"]), \
                patch.object(app, "adb_device_id", return_value="different"), \
                patch.object(app, "app_is_foreground", return_value=True), \
                patch.object(app, "pick_layer", return_value=("game", [])), \
                patch.object(app, "fetch_latency", return_value=(1000, [(0, 10, 10), (0, 20, 20)])):
            with self.assertRaises(ValueError):
                self.cmd(*args, "--device-id", "expected")
            for preset, size in (("common", 0), ("power", 0), ("gpu", 8), ("detail", 0)):
                opts = mpm.parser().parse_args([str(a) for a in (*args, "--preset", preset)])
                hub = mpm_capture.make_hub(app, opts)
                self.assertEqual(len(hub.gpu_selection), size)
                if preset == "power":
                    self.assertNotIn("cpu_usage", hub.required)
        def start(hub):
            hub.fps_points.append((1000, 42))
            hub.frames.append((1010, 1010000000, 30))
            hub.running = True
        with patch.object(mpm_capture, "make_hub", return_value=hub), \
                patch.object(app.CollectorHub, "start", start), \
                patch.object(mpm_capture.time, "sleep", side_effect=KeyboardInterrupt):
            result = self.cmd(*args)
            self.assertFalse(hub.running)
            self.assertTrue(result["warnings"])
            self.assertEqual(self.cmd("summary", result["saved"])["frames"]["max_frame_ms"], 30)
            with self.assertRaises(ValueError):
                self.cmd(*args)

    def test_ios_wired_or_wireless_uses_selected_bundle(self):
        with patch.object(app, "available_ios_modern_tool", return_value="helper"), \
                patch.object(app, "list_ios_devices", return_value=[{"udid": "phone"}]), \
                patch.object(app, "run_ios_modern", return_value="1234"):
            flags = mpm.parser().parse_args(["record", "--platform", "ios", "--seconds", "2",
                                            "--serial", "phone", "--pkg", "com.example"])
            hub = mpm_capture.make_hub(app, flags)
            self.assertEqual((hub.ios_process_id, hub.pkg), ("1234", "com.example"))
            flags.preset = "gpu"
            with self.assertRaises(ValueError):
                mpm_capture.make_hub(app, flags)
