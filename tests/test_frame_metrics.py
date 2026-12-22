"""Offline presentation windows and Jank. No device, network or customer data."""
import csv
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "skills/mobile-perf-monitor/scripts"))
import frame_metrics as fm
import MobilePerfMonitor as app
import mpm
import mpm_csv
import verify_perfdog_jank as verify


def replay(meta, series, seconds=300):
    h = app.CollectorHub("latency", "", "", 1, seconds, "", None, power=False)
    h.replay_meta, h.replay_series = meta, series
    return h


def capture(ft, base=0):
    stamps = []
    for ms in ft:
        base += ms
        stamps.append(base)
    return {"source": "latency", "frame_column": 1, "refresh_ms": 8.333333}, {
        "t_ms": stamps, "frame_ms": ft}


class JankTests(unittest.TestCase):
    def test_absolute_and_relative_tests_are_both_strict(self):
        for ft, counts in [
            ([100, 200, 300], (0, 0)),                   # no baseline
            ([16, 16, 16, 2000 / 24], (0, 0)),
            ([16, 16, 16, 83.334], (1, 0)),
            ([16, 16, 16, 125], (1, 0)),
            ([16, 16, 16, 125.0001], (1, 1)),
            ([50, 70, 90, 140], (0, 0)),                # equality with twice prior mean
            ([50, 70, 90, 140.01], (1, 1)),
            ([20, 20, 20, 0, 200], (0, 0)),
            ([16.5, 8.25, 24.75] * 100 + [50], (0, 0))]:
            with self.subTest(ft=ft[-4:]):
                for budget in (8.333333, 16.666667, 33.4):
                    stats = app.summarize(ft, 1, budget)
                    self.assertEqual((stats["jank"], stats["big_jank"]), counts)

    def test_rebuild_three_samples_after_hit_even_across_second(self):
        for skip in (0, 1, 2, 3):
            meta, raw = capture([16] * 3 + [132] + [16] * skip + [400], base=810)
            raw["gpu_usage"] = [[0, 25]]
            hub = replay(meta, raw)
            snap = hub.snapshot(True)
            self.assertEqual(snap["stats"]["big_jank"], 1 + int(skip == 3))
            tail = app.selection_stats(snap, 1000, 1600)
            self.assertEqual(tail["big_jank"], int(skip == 3))
            self.assertEqual(tail["jank"], int(skip == 3))
            self.assertEqual(hub.snapshot(False)["stats"], snap["stats"])

    def test_selection_counts_only_endpoints_and_carries_state(self):
        meta, raw = capture([20, 20, 20, 130, 300, 20, 20, 240])
        snap = replay(meta, raw).snapshot(True)
        left = app.selection_stats(snap, 20, 190)
        mid = app.selection_stats(snap, 190, 490)
        self.assertEqual((left["frames"], left["jank"]), (3, 0))
        self.assertEqual((mid["frames"], mid["jank"], mid["big_jank"]), (1, 1, 1))
        self.assertEqual(mid["avg_fps"], round(1000 / 130, 3))
        self.assertEqual(snap["stats"]["jank"], 2)
        # No edge warmup on the rolling view either.
        tail = replay(meta, raw, seconds=.6).snapshot(False)
        self.assertEqual(tail["stats"]["jank"], 2)
        self.assertEqual(app.selection_stats(tail, 190, 490)["jank"], 1)

    def test_explicit_and_implicit_breaks_reset_history(self):
        meta, raw = capture([16, 16, 16, 200, 16, 16, 16, 140])
        for cut in (49, 248):
            broken = dict(meta, sample_breaks={"fps": [cut]})
            snap = replay(broken, raw).snapshot(True)
            self.assertEqual(snap["stats"]["jank"], 1)
            self.assertEqual(snap["stats"]["slow50"], 2)
        raw["t_ms"][3:] = [t + 5000 for t in raw["t_ms"][3:]]
        self.assertEqual(replay(meta, raw).snapshot(True)["stats"]["big_jank"], 1)


class WindowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.base = 1797912287070.2207
        # 100, 50, 20 and 10 frames/s, each with an exact left boundary.
        self.meta, self.raw = capture([10] * 101 + [20] * 50 + [50] * 20 + [100] * 10,
                                      self.base - 10)
        self.raw.update(fps_ts_ms=[self.base + 748 + i * 1000 for i in range(4)],
                        fps=[88, 41, 13, 1])

    def test_exact_edges_no_cap_no_tail_and_no_mutation(self):
        before = json.dumps(self.raw)
        snap = replay(self.meta, self.raw).snapshot(True)
        self.assertEqual(snap["series"]["fps"], [100, 50, 20, 10])
        self.assertEqual(snap["fps_current"], 10)
        self.assertEqual(snap["stats"]["drop"], 3)
        self.assertEqual(snap["stats"]["frames"], 181)
        self.assertEqual(snap["stats"]["avg_fps"], round(181000 / 4010, 3))
        r = app.selected_frames(snap, self.base + 355, self.base + 3200)
        self.assertEqual(r["fps"], [50, 20])
        self.assertEqual([w.frames for w in r["windows"]], [64, 50, 20, 2])
        self.assertEqual([w.fps for w in r["windows"]], [None, 50, 20, None])
        self.assertEqual(r["stats"]["drop"], 1)
        self.assertEqual(r["stats"]["frames"], 136)
        self.assertEqual(before, json.dumps(self.raw))

    def test_idle_is_measured_but_pause_is_unknown(self):
        timeline = fm.FrameTimeline([0, 3000, 4000], [10, 3000, 1000])
        self.assertEqual([w.fps for w in timeline.windows(0, 0, 4000)], [1, 0, 0, 1])
        meta, raw = capture([10] * 101, -10)
        raw["t_ms"] += [3000 + i * 100 for i in range(11)]
        raw["frame_ms"] += [100] * 11
        meta["sample_breaks"] = {"fps": [1200, 3000]}
        report = app.selected_frames(replay(meta, raw).snapshot(True), 0, 4000)
        self.assertEqual(report["fps"], [100, 10])
        self.assertEqual([w.status for w in report["windows"]], ["full", "partial", "gap", "full"])
        self.assertEqual(report["windows"][1].frames, 1)  # the endpoint at 1000
        self.assertEqual(report["stats"]["drop"], 0)
        self.assertEqual(report["stats"]["avg_fps"], round(111000 / 2010, 3))
        self.assertLess(len(list(timeline.windows(0, 0, 1e12))), 10)

    def test_live_snapshot_uses_relative_grid_and_keeps_device_joins(self):
        h = replay(self.meta, self.raw)
        h.replay_series = None
        h.frames.extend((t, 0, ft) for t, ft in zip(self.raw["t_ms"], self.raw["frame_ms"]))
        h.fps_points.extend(zip(self.raw["fps_ts_ms"], self.raw["fps"]))
        h.app_cpu_points.append((self.base + 800, 88))
        snap = h.snapshot(True)
        self.assertEqual(snap["series"]["fps"], [100, 50, 20, 10])
        self.assertEqual(snap["series"]["app_cpu_ms_per_frame"], [[self.base + 800, 10]])
        self.assertEqual(h.fps_points[0], (self.base + 748, 88))

    def test_clipped_json_and_sparse_csv_preserve_last_covered_bin(self):
        meta, raw = app.select_session(self.meta, self.raw, self.base + 320, self.base + 3000)
        self.assertEqual(raw["fps"], [50, 20])
        self.assertLess(raw["t_ms"][-1], self.base + 3000)
        h = replay(meta, raw)
        self.assertEqual(h.snapshot(True)["series"]["fps"], raw["fps"])
        out = self.path / "clip.csv"
        out.write_text(app.export_csv(h), encoding="utf-8")
        with out.open(encoding="utf-8", newline="") as stream:
            windows = [row for row in csv.DictReader(stream) if row["fps"]]
        self.assertEqual([float(r["fps_end_ms"]) - float(r["fps_start_ms"]) for r in windows],
                         [1000, 1000])
        copy = replay(*mpm_csv.load(app, out)).snapshot(True)
        self.assertEqual(copy["stats"], h.snapshot(True)["stats"])
        self.assertEqual(copy["series"]["fps"], raw["fps"])

    def test_save_clip_preserves_jank_history_and_reset_for_nested_clips(self):
        meta, raw = capture([16, 16, 16, 132, 300, 16, 16, 250])
        for start, hits in [(180, 2), (480, 1), (481, 1), (762, 1)]:
            clipped, series = app.select_session(meta, raw, start, 800)
            h = replay(clipped, series)
            self.assertEqual(h.snapshot(True)["stats"]["jank"], hits)
            out = self.path / "clip.csv"
            out.write_text(app.export_csv(h), encoding="utf-8")
            self.assertEqual(replay(*mpm_csv.load(app, out)).snapshot(True)["stats"]["jank"], hits)
            nested = app.select_session(clipped, series, 762, 800)
            self.assertEqual(replay(*nested).snapshot(True)["stats"]["big_jank"], 1)

    def test_cli_skill_and_desktop_use_same_range(self):
        path = self.path / "sample.json"
        app.save_session(str(path), self.meta, self.raw)
        outputs = [self.path / filename for filename in ("cli.csv", "skill.csv")]
        bounds = ["--range", "0.2", "2.75"]
        with patch.object(sys, "argv", ["mpm", "--load", str(path), *bounds,
                                        "--seconds-out", str(outputs[0])]), patch("builtins.print"):
            app.main()
            with self.assertRaises(app.ToolError):
                app.main()
        args = mpm.parser().parse_args(["summary", str(path), *bounds, "--seconds-out", str(outputs[1])])
        summary = mpm.dispatch(app, args)
        self.assertEqual(outputs[0].read_bytes(), outputs[1].read_bytes())
        self.assertEqual(summary["frames"]["lowest_fps_windows_s"], [[1.0, 2.0, 50]])
        with outputs[0].open(encoding="utf-8-sig") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual([(x["start_s"], x["end_s"], x["fps"]) for x in rows],
                         [("0.2", "1.0", ""), ("1.0", "2.0", "50"), ("2.0", "2.75", "")])
        ui = object.__new__(app.NativeFPSApp)
        ui.hub = replay(self.meta, self.raw)
        ui.fps_chart = Mock()
        ui.charts = [ui.fps_chart]
        ui._selected_range_note = Mock(return_value=None)
        ui._draw_timeline = Mock()
        ui._select_range(self.base + 200, self.base + 2750)
        self.assertIn("均50.0 · 低50 · 高50 FPS", ui.fps_chart.selection_extra)

    def test_aggregate_end_labels_require_full_containment(self):
        for source in ("ios", "timestats"):
            samples = [[1000, 25, 25, {"150": 2}, 1], [3000, 90, 45, {}, 2]]
            snap = replay({"source": source}, {"timestats_samples": samples}).snapshot(True)
            self.assertIsNone(snap["stats"]["jank"])
            self.assertIsNone(snap["stats"]["big_jank"])
            self.assertEqual(app.selected_frames(snap, 1000, 3000)["fps"], [45])
            r = app.selected_frames(snap, 100, 2999)
            self.assertFalse(r["fps"])
            self.assertIsNone(r["stats"]["avg_fps"])
            with self.assertRaises(ValueError):
                app.export_seconds(self.path / "invalid.csv", r, 0)
        self.assertNotIn("2 * refreshMs", app.UI_HTML)
        self.assertIn("/api/selection?", app.UI_HTML)

    def test_cli_displays_a_tab_separated_complete_window(self):
        frames = [(0, ms * 1000000, 0) for ms in range(100, 1121, 20)]
        reads = [(8333333, frames[:1]), (8333333, frames)]
        with patch.object(app, "fetch_latency", side_effect=reads), \
                patch.object(app.time, "sleep"), patch("sys.stdout", new_callable=io.StringIO) as stream:
            app.collect_latency("", "", "", 1, 1, None)
        lines = stream.getvalue().splitlines()
        self.assertTrue(any(row.split("\t")[1:] == ["[0, 1)", "50"] for row in lines))
        self.assertNotIn(r"\t", stream.getvalue())
        self.assertNotIn(r"\n", stream.getvalue())

    def test_cli_startup_ring_and_overwrite_do_not_become_intervals(self):
        def poll(times):
            return 8333333, [(0, ms * 1000000, 0) for ms in times]
        reads = [poll([100, 160, 180]), poll([180, 200, 220, 240]),
                 poll([3000, 3130, 3150, 3170])]
        out = self.path / "poll.csv"
        with patch.object(app, "fetch_latency", side_effect=reads), \
                patch.object(app.time, "sleep"), patch("builtins.print"):
            stats = app.collect_latency("", "", "", 2, 1, str(out))
        meta, raw = mpm_csv.load(app, out)
        self.assertEqual(raw["frame_ms"], [20, 20, 20, 130, 20, 20])
        self.assertEqual(meta["sample_breaks"]["fps"], [3130])
        self.assertEqual(stats["jank"], 0)
        self.assertEqual(stats, replay(meta, raw).snapshot(True)["stats"])

    def test_read_only_reference_guard_and_cross_window_reset(self):
        path = self.path / "reference.db"
        info = {"PackageName": "demo", "AbsStartTime": "123", "PDVersion": "test"}
        db = sqlite3.connect(str(path))
        try:
            db.executescript("CREATE TABLE TestInfo (key, value);"
                             "CREATE TABLE frameTimeData (time, value);"
                             "CREATE TABLE PerfData (time, jank, bigJank);")
            db.executemany("INSERT INTO TestInfo VALUES (?,?)", info.items())
            db.executemany("INSERT INTO frameTimeData VALUES (?,?)",
                           [(840, 16), (860, 16), (880, 16), (999, 198), (1000, 305), (2000, 500)])
            db.executemany("INSERT INTO PerfData VALUES (?,?,?)", [(1000, 1, 1), (2000, 0, 0)])
            db.commit()
        finally:
            db.close()
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            verify.read_cache(path, dict(info, AbsStartTime="124"), 2000)
        frames, perf = verify.read_cache(path, info, 2000)
        report, _ = verify.compare(frames, perf, 1000, 2000)
        self.assertEqual(report["selected"]["historical"], [1, 1])
        self.assertEqual(report["selected"]["mpm"], [0, 0])
        self.assertEqual(report["before"]["mpm"], [1, 1])
        self.assertEqual(report["selected"]["frames"], 1)
        self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
