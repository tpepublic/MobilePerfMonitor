"""Ordered frame intervals. Timestamps and durations are in milliseconds.

An interval belongs to the presentation at its right endpoint. A window counts
those endpoints in [start, end). Its coverage is a separate question: even a
second with no presentations can be covered by one measured long interval.
"""
import csv
import math
from bisect import bisect_left, bisect_right
from collections import deque, namedtuple


JANK_METHOD = "mpm_prev3_reset_v1"
JANK_MS = 2000 / 24
BIG_JANK_MS = 125.0
SLOW_MS = 50.0
SECOND = 1000


class JankDetector:
    """WeTest's historical test plus MPM's inferred baseline reset after a hit."""

    def __init__(self, history=()):
        self.history = deque(history, maxlen=3)

    def push(self, ms):
        """Return 0, 1 (Jank) or 2 (Jank including BigJank)."""
        if not math.isfinite(ms) or ms <= 0:
            self.history.clear()
        elif (ms > JANK_MS and len(self.history) == 3
              and ms > 2 * sum(self.history) / 3):
            self.history.clear()
            return 2 if ms > BIG_JANK_MS else 1
        else:
            self.history.append(ms)
        return 0


Window = namedtuple("Window", "start_ms end_ms coverage_ms status frames fps "
                    "frame_ms_sum max_frame_ms slow50 jank big_jank")


class FrameTimeline:
    """Index a whole recording before taking ranges. Never infer FT from wall time."""

    def __init__(self, stamps, durations, breaks=(), context=None):
        context = context or {}
        self.times, self.ft = [], []
        self.jank, self.big = [], []
        self.segments, self.coverage = [], []
        self.seed = context.get("history_ms", [])[-3:]
        detector = JankDetector(self.seed)
        boundaries = sorted(breaks)
        pairs = zip(stamps, durations)
        # Some old sessions have clock corrections. Don't join history through
        # reordered samples, or change the stored timestamps or durations.
        reversals = [i for i in range(1, len(stamps)) if stamps[i] < stamps[i - 1]]
        if reversals:
            for i in reversals:
                boundaries.extend((stamps[i], stamps[i - 1]))
            boundaries.sort()
            pairs = sorted(pairs, key=lambda row: row[0])
        previous = None
        for t, ms in pairs:
            if ms <= 0 or not math.isfinite(ms):
                detector.history.clear()
                previous = None
                continue
            i = len(self.times)
            # Allow old millisecond-rounded wall timestamps. A real stall has
            # a matching FT, unlike a pause or a lost SurfaceFlinger ring.
            if (previous is None or t <= previous or abs(t - previous - ms) > 1
                    or (boundaries and bisect_right(boundaries, previous) != bisect_right(boundaries, t))):
                if i:
                    detector.history.clear()
                    self.coverage[-1][1] = self.times[-1]
                left = t - ms
                if i:
                    left = max(left, self.times[-1])
                b = bisect_right(boundaries, t)
                if b:
                    left = max(left, boundaries[b - 1])
                self.segments.append(i)
                self.coverage.append([left, t])
            kind = detector.push(ms)
            if kind:
                self.jank.append(i)
                if kind == 2:
                    self.big.append(i)
            self.times.append(t)
            self.ft.append(ms)
            previous = t
        if self.times:
            self.coverage[-1][1] = self.times[-1]
        # An exported slice can end between two presentations. The original
        # observed coverage tells us whether its last window was complete.
        if "coverage_ms" in context:
            self.coverage = context["coverage_ms"]

    def context(self, start, end):
        """Minimal continuation state for a saved selection, including nested clips."""
        i = bisect_left(self.times, start)
        history = []
        if i < len(self.times) and self.times[i] < end:
            segment = self.segments[bisect_right(self.segments, i) - 1]
            hits = bisect_left(self.jank, i)
            if hits:
                segment = max(segment, self.jank[hits - 1] + 1)
            history = ((self.seed if segment == 0 else []) + self.ft[max(segment, i - 3):i])[-3:]
        return {"history_ms": history,
                "coverage_ms": [[max(a, start), min(b, end)] for a, b in self.coverage
                                if a < end and b > start]}

    def counts(self, i, j):
        return tuple(bisect_left(events, j) - bisect_left(events, i)
                     for events in (self.jank, self.big))

    def windows(self, origin, start, end):
        """Yield grid-aligned seconds clipped to [start,end), including partial rows."""
        left = start
        index = math.floor((start - origin) / SECOND)
        i = bisect_left(self.times, left)
        k = 0
        while left < end:
            boundary = origin + index * SECOND
            edge = origin + (index + 1) * SECOND
            if edge <= left or not math.isfinite(edge):
                raise ValueError("FPS 窗口时间戳无效。")
            right = min(edge, end)
            while k < len(self.coverage) and self.coverage[k][1] <= left:
                k += 1
            # A bad clock or a suspended recording may skip days. Compact
            # completely unobserved stretches instead of allocating empty bins.
            next_data = min(self.coverage[k][0] if k < len(self.coverage) else end,
                            self.times[i] if i < len(self.times) else end, end)
            if next_data - left > 300 * SECOND:
                index = math.floor((next_data - origin) / SECOND) - 1
                right = origin + (index + 1) * SECOND
            j = bisect_left(self.times, right, i)
            covered = 0.0
            full = False
            for p in range(k, len(self.coverage)):
                a, b = self.coverage[p]
                if a >= right:
                    break
                covered += max(0, min(b, right) - max(a, left))
                if a <= left and right <= b and left == boundary and right == edge:
                    full = True
            values = self.ft[i:j]
            status = "full" if full else "partial" if covered or values else "gap"
            yield Window(left, right, covered, status, j - i, j - i if full else None,
                         sum(values), max(values, default=None), sum(x >= SLOW_MS for x in values),
                         *self.counts(i, j))
            left, index, i = right, index + 1, j


def write_seconds(path, windows, origin):
    """Create a new audit CSV. Blank FPS distinguishes incomplete windows from zero."""
    with open(path, "x", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream)
        writer.writerow(("start_s", "end_s") + Window._fields + ("jank_method",))
        for w in windows:
            if w.status == "gap":
                w = w._replace(frame_ms_sum=None, slow50=None, jank=None, big_jank=None)
            writer.writerow([round((w.start_ms - origin) / SECOND, 9),
                             round((w.end_ms - origin) / SECOND, 9), *w, JANK_METHOD])
