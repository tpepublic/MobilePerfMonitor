"""Offline comparison of a short paired A730 capture. No device or SDK calls.

Input JSON has rows [[boot_ns, counters], ...] and reference [{t, pixels,
total, ps, tex, ubwc}, ...]. Reference timestamps are relative milliseconds
at the end of a reporting interval. Rates are in counts/s and bytes/s.
"""

import argparse
from bisect import bisect_right
import csv
import json
import math
from pathlib import Path
from statistics import mean
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import kgsl


EVENTS = ("always", "pixels", "axi0", "axi1", "fs_full", "fs_half", "fs_efu", "tp", "cmp")


class Capture:
    def __init__(self, data):
        self.times = [t / 1e9 for t, _ in data["rows"]]
        self.ref = data["reference"]
        if len(self.times) < 2 or len(self.ref) < 5:
            raise ValueError("Not enough samples to align the two streams")
        if any(not 0 < b - a <= .050 for a, b in zip(self.times, self.times[1:])):
            raise ValueError("Unordered timestamps or a gap over 50 ms in raw capture")
        if any(b["t"] <= a["t"] for a, b in zip(self.ref, self.ref[1:])):
            raise ValueError("Reference timestamps must increase")
        # Subtract the integer baseline before interpolation to retain small
        # increments even when hardware counters exceed 2**53.
        origin = data["rows"][0][1]
        self.raw = [{k: row[k] - origin[k] for k in EVENTS} for _, row in data["rows"]]
        if any(b[k] < a[k] for a, b in zip(self.raw, self.raw[1:]) for k in EVENTS):
            raise ValueError("Counter reset inside capture")

    def at(self, t):
        j = min(bisect_right(self.times, t), len(self.times) - 1)
        weight = (t - self.times[j-1]) / (self.times[j] - self.times[j-1])
        a, b = self.raw[j-1], self.raw[j]
        return {k: a[k] + weight * (b[k] - a[k]) for k in EVENTS}

    def intervals(self, offset):
        for prev, ref in zip(self.ref, self.ref[1:]):
            t0, t1 = (offset + row["t"] / 1000 for row in (prev, ref))
            if not self.times[0] <= t0 < t1 <= self.times[-1] or not .95 <= t1 - t0 <= 1.05:
                continue
            a, b = self.at(t0), self.at(t1)
            d = {k: b[k] - a[k] for k in EVENTS}
            dt = d["always"] / kgsl.ALWAYSON_HZ
            if abs(dt - (t1 - t0)) < .01:
                yield ref, d, dt

    def align(self):
        # Use only shaded fragments and total reads. Do not fit either of
        # the two targets, their components, or different offsets per window.
        n = min(len(self.ref) - 1, self.times[-1] - self.times[0])

        def score(offset):
            errors = []
            for r, d, dt in self.intervals(offset):
                if r["pixels"] > 0 and r["total"] > 0:
                    pixels = d["pixels"] / dt
                    total = (d["axi0"] + d["axi1"]) * 32 / dt
                    errors.append((abs(pixels / r["pixels"] - 1) + abs(total / r["total"] - 1)) / 2)
            return mean(errors) if len(errors) >= max(4, n * .7) else math.inf

        start = self.times[0] - self.ref[-1]["t"] / 1000
        end = self.times[-1] - self.ref[0]["t"] / 1000
        grid = [start + .02 * i for i in range(math.ceil((end - start) / .02))]
        coarse = min(grid, key=score)
        fine = min((coarse + i * .00025 for i in range(-100, 101)), key=score)
        if not math.isfinite(score(fine)):
            raise ValueError("Insufficient common one-second windows")
        return fine, score(fine)

    def compare(self, offset):
        for ref, d, dt in self.intervals(offset):
            rates = kgsl.rates(d, dt, kgsl.SOURCE_730)
            ps = rates["gpu_ps_instructions_per_s"]
            tex = rates["gpu_texture_read_bytes_per_s"]
            row = dict(end_ms=ref["t"], seconds=dt, ps=ps, reference_ps=ref["ps"],
                       tex=tex, reference_tex=ref["tex"], ubwc=d["cmp"] * 32 / dt,
                       reference_ubwc=ref["ubwc"], tp_only=d["tp"] * 32 / dt,
                       efu_x4=(4*d["fs_full"] + 2*d["fs_half"] + 4*d["fs_efu"]) / dt)
            for metric, base in (("ps", "ps"), ("tex", "tex"), ("ubwc", "ubwc"),
                                 ("efu_x4", "ps"), ("tp_only", "tex")):
                row[metric + "_error_pct"] = (100 * (row[metric] / ref[base] - 1)
                                              if ref[base] > 0 else None)
            yield row


def summarize(rows):
    result = {}
    for key in ("ps", "tex", "ubwc", "efu_x4", "tp_only"):
        errors = [abs(r[key + "_error_pct"]) for r in rows if r[key + "_error_pct"] is not None]
        if errors:
            result[key] = dict(n=len(errors), mape_pct=mean(errors), max_abs_pct=max(errors))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--csv", type=Path)
    args = parser.parse_args()
    try:
        paired = Capture(json.loads(args.capture.read_text(encoding="utf-8")))
        offset, residual = paired.align()
        rows = list(paired.compare(offset))
        print(json.dumps(dict(boot_offset_s=offset, anchor_mape_pct=100 * residual,
                              metrics=summarize(rows)), indent=2))
        if args.csv:
            with args.csv.open("x", encoding="utf-8-sig", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)
    except (KeyError, ValueError, OSError) as exc:
        parser.error(str(exc))
