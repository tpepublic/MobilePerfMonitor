"""Independent counter increments and deliberately shifted relative clocks."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from compare_adreno730 import Capture, EVENTS, summarize


def capture():
    counts = dict.fromkeys(EVENTS, 2**61)
    rows = [[30_000_000_000, counts.copy()]]
    ref = [{"t": 0}]
    for i, pixels in enumerate((71, 123, 50, 112, 101, 42, 70, 92)):
        # 40 snapshots per second. Alternate the pressure on each unit.
        for _ in range(40):
            for k, n in dict(always=480_000, pixels=pixels, axi0=pixels * 2,
                             axi1=10, fs_full=41, fs_half=9, fs_efu=i + 1,
                             tp=25 - i, cmp=10 + 2*i).items():
                counts[k] += n
            rows.append([rows[-1][0] + 25_000_000, counts.copy()])
        if 1 <= i <= 6:
            ref.append(dict(t=i * 1000, pixels=pixels*40, total=(2*pixels + 10)*1280,
                            ps=(183 + i)*40, tex=(35 + i)*1280, ubwc=(10 + 2*i)*1280))
    return {"rows": rows, "reference": ref}


class CompareTests(unittest.TestCase):
    def test_production_formulas_and_offset(self):
        c = Capture(capture())
        offset, score = c.align()
        self.assertAlmostEqual(offset, 31)
        self.assertAlmostEqual(score, 0)
        summary = summarize(list(c.compare(offset)))
        for key in ("ps", "tex", "ubwc"):
            self.assertEqual(summary[key]["n"], 6)
            self.assertAlmostEqual(summary[key]["max_abs_pct"], 0)
        for key in ("efu_x4", "tp_only"):
            self.assertGreater(summary[key]["mape_pct"], 0)

    def test_alignment_cannot_use_calibration_targets(self):
        doc = capture()
        for r in doc["reference"][1:]:
            r.update(ps=1, tex=2, ubwc=0)
        c = Capture(doc)
        t, score = c.align()
        self.assertAlmostEqual(t, 31)
        self.assertAlmostEqual(score, 0)
        self.assertNotIn("ubwc", summarize(list(c.compare(t))))

    def test_skip_missing_and_partial_intervals(self):
        doc = capture()
        del doc["reference"][2]
        c = Capture(doc)
        self.assertEqual([r["end_ms"] for r in c.compare(31)], [1000, 4000, 5000, 6000])
        self.assertEqual([r["end_ms"] for r in c.compare(33.5)], [1000, 4000])

    def test_counter_reset_or_gap_rejected(self):
        doc = capture()
        doc["rows"][50][1]["cmp"] = 0
        with self.assertRaises(ValueError):
            Capture(doc)
        doc = capture()
        del doc["rows"][50:54]
        with self.assertRaises(ValueError):
            Capture(doc)
