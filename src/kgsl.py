"""Decode device snapshots and reduce the raw events for each Adreno model."""

import re


SOURCE = "kgsl_a650"
SOURCE_730 = "kgsl_a730"
SOURCES = {SOURCE: "Adreno 650", SOURCE_730: "Adreno 730"}
HEADERS = {b"A650v1": SOURCE, b"A730v1": SOURCE_730}
ALWAYSON_HZ = 19_200_000
BYTES_PER_BEAT = 32
READ_RATE = "gpu_read_bytes_per_s"
POLYGON_RATE = "gpu_preclipped_polygons_per_s"
READ_COVERAGE = "gpu_read_coverage_pct"
MIN_AXI_COVERAGE_PCT = 90
EVENTS = {
    "gpu_cycles_per_s": ("CP 时钟周期", ("cp",)),
    "gpu_vs_instructions_per_s": ("VS · ALU + EFU", ("vs_full", "vs_efu")),
    "gpu_ps_instructions_per_s": ("PS · ALU + ½ 半精度 + EFU", ("fs_full", "fs_half", "fs_efu")),
    "gpu_fragments_shaded_per_s": ("HLSQ · 四像素组 × 4", ("quads",)),
    "gpu_read_bytes_per_s": ("GBIF · AXI0 + AXI1", ("axi0", "axi1")),
    "gpu_texture_read_bytes_per_s": ("纹理通路 · TP + UCHE 解压读（含共享访问）",
                                     ("tp", "cmp0", "cmp1")),
    "gpu_tex_l1_miss_pct": ("TP · L1 未命中 / 请求", ("misses", "requests")),
    POLYGON_RATE: ("TSE · 裁剪前输入图元", ("input_prims",)),
}
EVENTS_730 = {
    "gpu_cycles_per_s": EVENTS["gpu_cycles_per_s"],
    "gpu_vs_instructions_per_s": ("VS · SP + BV_SP，四路计数 × 4",
                                 ("vs_full", "vs_efu", "bv_vs_full", "bv_vs_efu")),
    "gpu_ps_instructions_per_s": ("PS · 4 × 全精度 + 2 × 半精度 + EFU",
                                 ("fs_full", "fs_half", "fs_efu")),
    "gpu_fragments_shaded_per_s": ("SP · 着色像素", ("pixels",)),
    "gpu_read_bytes_per_s": EVENTS["gpu_read_bytes_per_s"],
    "gpu_texture_read_bytes_per_s": ("纹理通路 · 32 字节 × (UCHE 4 + CMP 7)（含共享访问）", ("tp", "cmp")),
    "gpu_tex_l1_miss_pct": ("TP + BV_TP · L1 未命中 / 请求",
                            ("misses", "requests", "bv_misses", "bv_requests")),
    POLYGON_RATE: EVENTS[POLYGON_RATE],
}
PROFILES = {SOURCE: EVENTS, SOURCE_730: EVENTS_730}
RAW_730 = {"always"} | {event for _, events in EVENTS_730.values() for event in events}
SWITCH_FIELDS = ("before", "before_errno", "open_errno", "write_result",
                 "write_errno", "close_errno", "after", "after_errno")


def requested_events(metrics, profile):
    """Only trusted raw event names from the built-in tables reach ADB."""
    return {event for key in metrics for event in PROFILES[profile][key][1]}


def supported(info):
    return re.fullmatch(rb"arm64-v8a\s+Adreno(?:650|730)(?:v\d+)?", info.strip()) is not None


class ServiceError(Exception):
    """A terminal error reported by the phone."""


class Counters(dict):
    """Carry the wire profile with its values, even when GET was only partial."""

    def __init__(self, source):
        super().__init__()
        self.source = source
        self.axi_steps = ()


def _switch_status(fields):
    """Keep a failed write (-1) distinct from a skipped syscall (None)."""
    if len(fields) != len(SWITCH_FIELDS):
        raise ValueError("invalid perfcounter status")
    status = {}
    for key, field in zip(SWITCH_FIELDS, fields):
        name, _, value = field.partition(b"=")
        if name != key.encode("ascii") or not re.fullmatch(rb"-1|[0-9]{1,4}", value):
            raise ValueError("invalid perfcounter field")
        status[key] = None if value == b"-1" else int(value)
    if status["write_errno"]:
        if status["write_result"] is not None:
            raise ValueError("invalid perfcounter write")
        status["write_result"] = -1
    if (any(status[k] not in (0, 1, None) for k in ("before", "after"))
            or status["write_result"] not in (-1, 0, 1, None)
            or (status["write_result"] is None) != (status["write_errno"] is None)
            or (status["open_errno"] == 0) != (status["close_errno"] is not None)
            or (status["open_errno"] != 0 and status["write_errno"] is not None)):
        raise ValueError("inconsistent perfcounter status")
    return status


def switch_description(status):
    def outcome(code):
        if code is None:
            return "未执行"
        if not code:
            return "成功"
        name = {1: "EPERM ", 13: "EACCES "}.get(code, "")
        return "%serrno %d" % (name, code)

    def state(key):
        value = status[key]
        if value is not None:
            return str(value)
        code = status[key + "_errno"]
        return outcome(code) if code else "未知"

    written = status["write_result"]
    write = ("%d/1 字节" % written if written in (0, 1) else outcome(status["write_errno"]))
    return "初值 %s，以写入方式打开 %s，写入 %s，关闭 %s，回读 %s" % (
        state("before"), outcome(status["open_errno"]), write,
        outcome(status["close_errno"]), state("after"))


def snapshots(chunks, startup=None, metrics=None):
    """Read newline-delimited snapshots even when ADB splits a number."""
    pending = b""
    source = None
    expected = None
    switch = None
    axi_steps = []
    anchor = None
    requested = RAW_730 if metrics is None else requested_events(metrics, SOURCE_730) | {"always"}
    for block in chunks:
        lines = (pending + block).split(b"\n")
        pending = lines.pop()
        if len(pending) > 1024:
            raise ValueError("oversized KGSL sample")
        for line in lines:
            if len(line) > 1024:
                raise ValueError("oversized KGSL sample")
            fields = line.split()
            if len(fields) == 3 and fields[0] == b"error":
                stage, code = fields[1].decode("ascii"), int(fields[2])
                if startup is not None and switch:
                    startup["error"] = {"stage": stage, "errno": code}
                raise ServiceError(stage, code)
            if len(fields) < 3:
                raise ValueError("invalid KGSL header")
            if fields[0] == b"axi":
                # Three short reads precede a full A730 snapshot. Keep their
                # device timestamps: an AXI reset can occur inside this batch.
                if (len(fields) != 5 or anchor is None or len(axi_steps) >= 3
                        or switch == b"restore" or any(not s.isdigit() or len(s) > 20 for s in fields[1:])):
                    raise ValueError("invalid AXI sample")
                stamp, ticks, a, b = map(int, fields[1:])
                if not anchor < stamp < 2**63 or max(ticks, a, b) >= 2**64:
                    raise ValueError("invalid AXI counters")
                axi_steps.append((stamp, {"always": ticks, "axi0": a, "axi1": b}))
                anchor = stamp
                continue
            if fields[0] == b"perfcounter":
                if fields[1] == b"enable" and source is None and switch is None:
                    key = "perfcounter"
                elif fields[1] == b"restore" and switch == b"enable":
                    key = "perfcounter_restore"
                else:
                    raise ValueError("invalid perfcounter stage")
                switch = fields[1]
                status = _switch_status(fields[2:])
                if startup is not None:
                    startup[key] = status
                continue
            init = fields[0] == b"init"
            profile = HEADERS.get(fields[1] if init else fields[0])
            if (not profile or (source and (init or profile != source))
                    or switch == b"restore" or (switch and profile != SOURCE_730)):
                raise ValueError("invalid KGSL profile")
            source = profile
            raw = Counters(source)
            for item in fields[2:]:
                key, _, value = item.partition(b"=")
                key = key.decode("ascii")
                if not key or key in raw or not value.isdigit() or len(value) > 20:
                    raise ValueError("invalid KGSL event")
                raw[key] = int(value)
                if raw[key] >= 2**64:
                    raise ValueError("invalid KGSL counter width")
            if init:
                if source != SOURCE_730 or raw.keys() != requested | {"max_hz", "max_errno"}:
                    raise ValueError("invalid KGSL initialization")
                expected = {key for key in requested if not raw[key]}
                if startup is not None:
                    startup.update(source=source, max_hz=raw["max_hz"] or None,
                                   max_errno=raw["max_errno"],
                                   get_errno={key: raw[key] for key in sorted(requested)})
                continue
            if not fields[1].isdigit() or not 0 < int(fields[1]) < 2**63:
                raise ValueError("invalid KGSL timestamp")
            timestamp = int(fields[1])
            if source == SOURCE_730 and (not RAW_730.issuperset(raw) or
                                         (expected is not None and raw.keys() != expected)):
                raise ValueError("inconsistent KGSL event set")
            paired = source == SOURCE_730 and {"always", "axi0", "axi1"} <= raw.keys()
            if axi_steps:
                if not paired or len(axi_steps) != 3 or timestamp <= anchor:
                    raise ValueError("incomplete AXI batch")
                raw.axi_steps = tuple(axi_steps)
                axi_steps.clear()
            anchor = timestamp if paired else None
            yield timestamp, raw
    if pending:
        raise ValueError("truncated KGSL sample")


def available(raw):
    profile = PROFILES[getattr(raw, "source", SOURCE)]
    return {key: name for key, (name, events) in profile.items() if raw.keys() >= set(events)}


def rates(delta, seconds, source=SOURCE, read_seconds=None):
    """Aggregate before division, including the request-weighted L1 percentage."""
    values = {}
    for key, (_, events) in PROFILES[source].items():
        if not all(event in delta for event in events):
            continue
        counts = [delta[e] for e in events]
        if key == "gpu_tex_l1_miss_pct":
            misses, requests = sum(counts[::2]), sum(counts[1::2])
            if requests and misses <= requests:
                values[key] = 100.0 * misses / requests
            continue
        total = sum(counts)
        if key == "gpu_ps_instructions_per_s":
            if source == SOURCE_730:
                # Paired A730 measurements use one EFU per SP 39 event.
                # See docs/ADRENO730.md for the independent timing controls.
                total = 4 * delta["fs_full"] + 2 * delta["fs_half"] + delta["fs_efu"]
            else:
                total -= delta["fs_half"] / 2
        elif ((key == "gpu_fragments_shaded_per_s" and source == SOURCE) or
              (key == "gpu_vs_instructions_per_s" and source == SOURCE_730)):
            total *= 4
        elif key.endswith("_bytes_per_s"):
            total *= BYTES_PER_BEAT
        duration = read_seconds if key == READ_RATE and read_seconds is not None else seconds
        values[key] = total / duration
    return values


def _clock_tolerance(elapsed):
    return max(.005, .10 * elapsed)


def _a730_seconds(delta, elapsed, has_timer, timing):
    # Both timestamps are from the phone. GPU idle transitions can reset
    # ALWAYSON even while the other event counters continue to advance.
    ticks = delta.get("always")
    reason = None
    if not has_timer:
        reason = "unavailable"
    elif ticks is None:
        reason = "reset"
    elif not ticks:
        reason = "stalled"
    elif abs(ticks / ALWAYSON_HZ - elapsed) > _clock_tolerance(elapsed):
        reason = "drift"
    if timing is not None:
        timing["clock"] = "BOOTTIME" if reason else "ALWAYSON"
        if reason:
            timing["fallback_windows"] = timing.get("fallback_windows", 0) + 1
            timing["last_reason"] = reason
    return elapsed if reason else ticks / ALWAYSON_HZ


class _AxiWindow:
    """Keep the two A730 GBIF channels on exactly the same observed intervals."""

    def __init__(self):
        self.axi0 = self.axi1 = 0
        self.lost_ns = self.rejected = 0
        self.reason = None

    def add(self, previous, raw, ns):
        a = raw["axi0"] - previous["axi0"]
        b = raw["axi1"] - previous["axi1"]
        reason = None
        if max(a, b) >= 2**48:
            reason = "jump"
        elif a < 0:
            reason = "both" if b < 0 else "axi0"
        elif b < 0:
            reason = "axi1"
        elif "always" in raw and raw["always"] != previous["always"]:
            # After an idle restart even the new pair can be larger than
            # the old one. A *moving* timer younger than this interval
            # cannot establish continuity. An absent/frozen timer alone
            # does not invalidate an otherwise monotonic pair.
            elapsed = ns / 1e9
            if raw["always"] / ALWAYSON_HZ < elapsed - _clock_tolerance(elapsed):
                reason = "young_timer"
        if reason:
            self.lost_ns += ns
            self.rejected += 1
            self.reason = reason
        else:
            self.axi0 += a
            self.axi1 += b

    def finish(self, delta, ns, seconds, timing):
        valid_ns = ns - self.lost_ns
        keep = valid_ns * 100 >= ns * MIN_AXI_COVERAGE_PCT
        if timing is not None:
            timing["axi_coverage_pct"] = valid_ns * 100 / ns
            if self.rejected:
                timing["axi_last_reason"] = self.reason
                timing["axi_rejected_intervals"] = timing.get("axi_rejected_intervals", 0) + self.rejected
                key = "axi_partial_windows" if keep else "axi_skipped_windows"
                timing[key] = timing.get(key, 0) + 1
        if keep:
            delta.update(axi0=self.axi0, axi1=self.axi1)
            # The hardware clock may itself have reset at an excluded
            # boundary. Use exactly the retained device time in this case.
            return valid_ns / 1e9 if self.lost_ns else seconds
        return None


def windows(samples, interval, timing=None):
    """Use device time and integer deltas. Discard a reset, never plot a wrap spike."""
    previous = None
    last = 0
    for timestamp, raw in samples:
        source = getattr(raw, "source", SOURCE)
        if (previous is None or not 0 < timestamp - last <= 2_000_000_000
                or raw.keys() != previous.keys() or source != getattr(previous, "source", SOURCE)):
            start = timestamp
            fields = set(raw)
            paired = source == SOURCE_730 and {"axi0", "axi1"} <= fields
            if paired:
                fields.difference_update(("axi0", "axi1"))
            elif timing is not None:
                timing.pop("axi_coverage_pct", None)
        else:
            if paired:
                cursor, pair = last, previous
                for step, counters in raw.axi_steps:
                    axi.add(pair, counters, step - cursor)
                    if not 0 <= counters["always"] - pair["always"] < 2**48:
                        delta.pop("always", None)
                    cursor, pair = step, counters
                axi.add(pair, raw, timestamp - cursor)
                if raw.axi_steps and not 0 <= raw["always"] - pair["always"] < 2**48:
                    delta.pop("always", None)
            for event in list(delta):
                diff = raw[event] - previous[event]
                # Some drivers restart an event with a different, very large
                # offset on power transitions. Reject just that event's window.
                if not 0 <= diff < 2**48:
                    del delta[event]
                else:
                    delta[event] += diff
            elapsed = (timestamp - start) / 1e9
            if elapsed >= interval() - 0.005:
                # Re-evaluate every window. A bad timer must neither take
                # down the stream nor reintroduce reset business events.
                seconds = elapsed
                if source == SOURCE_730:
                    seconds = _a730_seconds(delta, elapsed, "always" in raw, timing)
                if timing is not None and "input_prims" in delta:
                    # The FPS timeline uses device BOOTTIME, even if the GPU
                    # rate is normalized by ALWAYSON.
                    timing["polygon_window_ms"] = (timestamp - start) / 1e6
                read_seconds = axi.finish(delta, timestamp - start, seconds, timing) if paired else None
                yield timestamp / 1e6, rates(delta, seconds, source, read_seconds)
                start = timestamp
        if timestamp == start:
            delta = dict.fromkeys(fields, 0)
            axi = _AxiWindow() if paired else None
        previous, last = raw, timestamp
