"""Offline comparison against one identified PerfDog SQLite recording, including WAL."""
import argparse
from bisect import bisect_left
from collections import deque
from contextlib import closing
import csv
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from frame_metrics import BIG_JANK_MS, JANK_METHOD, JANK_MS, JankDetector


def read_cache(path, expected, end_ms):
    # A live WAL can contain measurements absent from the main file. Do not
    # request immutable mode, checkpoint, copy files or change journal mode.
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        info = dict(db.execute("SELECT key, CAST(value AS TEXT) FROM TestInfo "
                               "WHERE key IN ('PackageName', 'AbsStartTime', 'PDVersion')"))
        if info != expected:
            raise ValueError("缓存标识不匹配，停止复核。实际标识 %s" % info)
        frames = list(db.execute("SELECT time, value FROM frameTimeData WHERE time < ? ORDER BY time",
                                 (end_ms,)))
        perf = list(db.execute("SELECT time, jank, bigJank FROM PerfData "
                               "WHERE time > 0 AND time <= ? ORDER BY time", (end_ms,)))
    return frames, perf


def read_reference(path, expected, end_ms):
    """Already exported project QA references, independent of the active cache."""
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if any(str(data["meta"].get(k)) != v for k, v in expected.items()):
        raise ValueError("离线记录标识不匹配。")
    frames = [(r["time"], r["value"]) for r in data["frameTimeData"] if r["time"] < end_ms]
    perf = [(r["time"], r["jank"], r["bigJank"]) for r in data["PerfData"]
            if 0 < r["time"] <= end_ms]
    return frames, perf


def compare(frames, perf, start, end):
    ends = [row[0] for row in perf]
    if (not ends or ends[-1] != end or (start and start not in ends)
            or any(a >= b for a, b in zip(ends, ends[1:]))):
        raise ValueError("请使用原生窗口的结束时间作为边界。")
    # PerfDog frameTimeData.time places samples on a timeline. Its deltas
    # aren't the measured FT. Replay the ordered values, including pre-roll.
    detector = JankDetector()
    history = deque(maxlen=3)
    times, kinds = [], []
    for t, ms in frames:
        historical = 0
        if ms > JANK_MS and len(history) == 3 and ms > 2 * sum(history) / 3:
            historical = 2 if ms > BIG_JANK_MS else 1
        if ms > 0:
            history.append(ms)
        else:
            history.clear()
        times.append(t)
        kinds.append((historical, detector.push(ms)))
    rows = []
    left = 0
    for right, jank, big in perf:
        # PerfData is labelled by the right edge. Use the actual timestamp,
        # since even consecutive nominal seconds may be 999 or 1001 ms apart.
        section = kinds[bisect_left(times, left):bisect_left(times, right)]
        counts = [sum(pair[i] >= level for pair in section) for i in (0, 1) for level in (1, 2)]
        rows.append((left, right, jank, big, *counts))
        left = right

    def summary(lo, hi):
        data = [row for row in rows if lo < row[1] <= hi]
        values = [ms for t, ms in frames if lo <= t < hi and ms > 0]
        if not data or not values:
            raise ValueError("所选区间缺少有效的帧或原生窗口。")
        totals = [sum(col) for col in zip(*data)]
        return dict(range_ms=[lo, hi], frames=len(values), avg_fps=round(len(values) * 1000 / sum(values), 3),
                    windows=len(data), native=totals[2:4], historical=totals[4:6], mpm=totals[6:8],
                    mismatch_windows=sum(row[2:4] != row[6:8] for row in data))

    report = {"method": JANK_METHOD, "selected": summary(start, end)}
    if start:
        report["before"] = summary(0, start)
    return report, rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recording", type=Path, help="PerfDog 缓存数据库或工程离线 reference.json")
    parser.add_argument("--package", required=True)
    parser.add_argument("--abs-start", required=True)
    parser.add_argument("--pd-version", required=True)
    parser.add_argument("--range-ms", nargs=2, type=int, required=True)
    parser.add_argument("--out", type=Path, help="新建逐窗对照 CSV，含选区前时段")
    args = parser.parse_args()
    start, end = args.range_ms
    if not 0 <= start < end:
        parser.error("区间必须满足 0 ≤ start < end")
    info = dict(PackageName=args.package, AbsStartTime=args.abs_start, PDVersion=args.pd_version)
    try:
        reader = read_reference if args.recording.suffix.lower() == ".json" else read_cache
        frames, perf = reader(args.recording, info, end)
        report, rows = compare(frames, perf, start, end)
        if args.out:
            with args.out.open("x", encoding="utf-8-sig", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["start_ms", "end_ms", "native_jank", "native_big_jank",
                                 "historical_jank", "historical_big_jank", "mpm_jank", "mpm_big_jank"])
                writer.writerows(rows)
        print(json.dumps(dict(info=info, **report), indent=2))
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
