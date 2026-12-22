"""Summarize through the desktop replay engine, retaining missing data and units."""
from collections import Counter, defaultdict
import math
import statistics


def finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def stats(values):
    return {"n": len(values), "mean": round(statistics.mean(values), 3),
            "min": round(min(values), 3), "max": round(max(values), 3)}


def replay(app, path):
    if path.suffix.lower() == ".csv":
        import mpm_csv
        meta, raw = mpm_csv.load(app, path)
    else:
        meta, raw = app.load_session(str(path))
    notes = []
    ambiguous_fps = False
    for k, v in (("t_ms", "frame_ms"), ("fps_ts_ms", "fps")):
        t = raw.get(k, [])
        if len(t) != len(raw.get(v, [])) or not all(map(finite, t)):
            raise ValueError("录制的时间戳与数值不匹配 " + k)
        reverse = sum(a > b for a, b in zip(t, t[1:]))
        if reverse:
            # Some older recordings have small clock corrections. Preserve every
            # measured frame interval; wall clock differences are not frame times.
            pairs = sorted(zip(t, raw[v]), key=lambda p: p[0])
            raw[k] = [p[0] for p in pairs]
            raw[v] = [p[1] for p in pairs]
            notes.append("%s 有 %d 处倒序，已按时间排列原始样本，局部对齐需谨慎。" % (k, reverse))
        if k == "fps_ts_ms" and (reverse or len(set(t)) != len(t)):
            ambiguous_fps = True
            notes.append("FPS 窗口重复或倒序，不推断相邻掉帧或补算每帧指标。")
            for key in app.FRAME_METRICS:
                raw.setdefault(key, [])
    for key in ("frame_ms", "fps"):
        if not all(finite(v) and v >= 0 for v in raw.get(key, [])):
            raise ValueError("无效数据 " + key)
    hub = app.CollectorHub("latency", "", meta.get("pkg"), meta.get("interval") or 1, 300,
                           "", None, power=False)
    hub.replay_meta, hub.replay_series = meta, raw
    snap = hub.snapshot(all_data=True)
    return meta, raw, snap, notes, ambiguous_fps


def frames(app, meta, s, inside, rel, top, notes):
    samples = [x for x in s["timestats_samples"] if inside(x[0])]
    pairs = [(t, v) for t, v in zip(s["t"], s["ft"]) if inside(t) and v > 0]
    fps = [(t, v) for t, v in zip(s["fps_t"], s["fps"]) if inside(t)]
    stamps, rates = [t for t, _ in fps], [v for _, v in fps]
    source = meta.get("source")
    refresh = meta.get("refresh_ms") or app.REFRESH_MS_DEFAULT
    out = {}
    if source in ("ios", "timestats") and samples:
        if source == "ios":
            out = app.summarize_ios_fps(samples, rates)
        else:
            out = app.summarize_timestats(samples, refresh, rates)
        if not out.get("frames_known"):
            out.pop("frames", None)
        if source == "ios" or not any(r[3] for r in samples):
            out = {k: out[k] for k in ("avg_fps", "duration_s", "frames", "drop") if k in out}
        else:
            notes.append("帧时间为 TimeStats 直方图近似值。")
        if not any(r[2] is not None or r[1] is not None or r[3] for r in samples) and not rates:
            out = {}
    elif pairs and source not in ("ios", "timestats") and meta.get("platform") != "ios":
        ft = [v for _, v in pairs]
        if meta.get("frame_column"):
            out = app.summarize_latency(ft, refresh, stamps, rates)
        else:
            elapsed = (pairs[-1][0] - pairs[0][0]) / 1000
            out = app.summarize(ft, elapsed, refresh, rates)
            if not elapsed:
                out.pop("avg_fps", None)
        if not rates:
            out.pop("drop", None)
        if top:
            worst = {}
            for t, v in pairs:
                second = int(rel(t))
                if second not in worst or worst[second][1] < v:
                    worst[second] = [rel(t), round(v, 2)]
            out["worst_frames_s_ms"] = sorted(worst.values(), key=lambda row: -row[1])[:top]
    elif rates:
        out = {"avg_fps": round(statistics.mean(rates), 2)}
        notes.append("FPS 为采样点均值，缺少可复原逐帧耗时的数据。")
    if not out:
        notes.append("所选范围没有帧率或帧时间样本。")
        return {}
    if "jank" in out:
        out["jank_threshold_ms"] = round(refresh * app.JANK_MULT, 3)
        if not meta.get("refresh_ms"):
            notes.append("录制缺少刷新周期，Jank 使用工具默认帧预算。")
    if rates:
        out["fps_samples"] = len(rates)
        if top:
            out["lowest_fps_s_value"] = [[rel(t), v] for t, v in sorted(fps, key=lambda p: p[1])[:top]]
    return out


def measurements(app, meta, s, inside, rel, focus, top, notes):
    result = {}
    rows = {}
    ios = meta.get("platform") == "ios" or meta.get("source") == "ios"
    detail = focus not in ("overview", "frames")

    def field(name, key, col=1, scale=1, accept=None):
        points = [(r[0], r[col] / scale) for r in s.get(key, [])
                  if len(r) > col and inside(r[0]) and finite(r[col]) and (not accept or accept(r))]
        if not points:
            return
        rows[name] = points
        summary = stats([v for _, v in points])
        if detail:
            summary["span_s"] = [rel(points[0][0]), rel(points[-1][0])]
            if len(points) > 1:
                summary["max_gap_s"] = round(max(b[0] - a[0] for a, b in zip(points, points[1:])) / 1000, 3)
        result[name] = summary

    def wants(*modes):
        return focus == "all" or focus in modes

    extra = {}
    if wants("overview", "power"):
        power = [r for r in s.get("power", []) if inside(r[0])]
        plugged = {r[0] for r in power if app.external_power(r)}
        field("discharge_mW", "power", 3, accept=lambda r: r[0] not in plugged and r[3] >= 0)
        field("energy_mJ_per_frame", "energy_mj_per_frame", accept=lambda r: r[0] not in plugged)
        if power:
            extra["power_sources"] = dict(Counter(str(r[5])[:48] if len(r) > 5 else "unlabelled"
                                                 for r in power).most_common(8))
        if plugged:
            notes.append("已排除 %s 个外接电源时间点的放电功耗和每帧能耗。" % len(plugged))
        if detail:
            field("current_mA", "power", 1, 1000)
            field("voltage_V", "power", 2, 1e6)
            field("battery_pct", "battery_level")
    if wants("overview", "cpu"):
        field("cpu_total_pct", "cpu_usage")
        field("app_cpu_ios_pct" if ios else "app_cpu_single_core_pct", "app_cpu")
        if detail:
            field("app_cpu_ms_per_frame", "app_cpu_ms_per_frame")
            hot = defaultdict(list)
            for t, threads in s.get("thread_cpu", []):
                if inside(t):
                    for tid, thread, pct in threads:
                        if finite(pct):
                            hot[tid, str(thread)[:70]].append(pct)
            if hot and top:
                extra["hot_threads"] = [{"tid": k[0], "name": k[1], "cpu_pct": stats(v)}
                                        for k, v in sorted(hot.items(), key=lambda kv: -sum(kv[1]))[:top]]
    if wants("overview", "gpu"):
        field("gpu_busy_pct", "gpu_usage")
        field("gpu_MHz", "gpu_freq")
        if detail:
            field("gpu_busy_ms_per_frame", "gpu_busy_ms_per_frame")
        field("gpu_triangles_per_frame", "gpu_triangles_per_frame")
        counters = app.gpu_counters.METRICS
        coverage = app.gpu_counters.kgsl.READ_COVERAGE
        minimum = app.gpu_counters.kgsl.MIN_AXI_COVERAGE_PCT
        rejected = {t for t, pct in s.get(coverage, []) if inside(t) and finite(pct) and pct < minimum}
        for key, (_, _, scale, _) in counters.items():
            label = key.replace("_bytes_per_s", "_MBps")
            if scale == 1e6 and label == key:
                label = key.replace("_per_s", "_million_per_s")
            field(label, key, scale=scale,
                  accept=(lambda row: row[0] not in rejected) if key == "gpu_read_bytes_per_s" else None)
        field(coverage, coverage)
        if rejected:
            notes.append("GPU 读取带宽已剔除 AXI 覆盖不足 %g%% 的时间点，共 %d 个。" % (minimum, len(rejected)))
        if meta.get("gpu_counter_note"):
            extra["gpu_note"] = str(meta["gpu_counter_note"])[:200]
        if focus == "gpu" or any(s.get(k) for k in counters):
            extra["gpu_counters_available"] = sum(bool(rows.get(k)) for k in rows if
                k.startswith("gpu_") and k.endswith(("_million_per_s", "_MBps", "_miss_pct")))
            if not extra["gpu_counters_available"]:
                notes.append("所选区间没有有效的 GPU 硬件计数器。")
    if wants("overview", "memory"):
        field("app_footprint_MiB" if ios else "app_pss_MiB", "app_memory")
        field("app_rss_MiB", "app_rss")
        if not ios:
            field("meminfo_rss_MiB", "app_memory", 2)
        if meta.get("legacy_rss"):
            notes.append("旧 CSV 共用 RSS 列，已按内存明细行拆分，无法恢复同一时间戳被覆盖的 VmRSS。")
        if detail:
            for i, label in ((3, "native"), (4, "graphics"), (5, "swap_pss"), (6, "vss"),
                             (12, "kernel_available"), (13, "java_heap"), (20, "vm_swap"), (21, "android_available")):
                field(label + "_MiB", "app_memory", i)
            for name, pts in rows.items():
                if name.endswith("_MiB") and len(pts) > 1:
                    result[name]["last_minus_first"] = round(pts[-1][1] - pts[0][1], 2)
    if wants("overview", "thermal", "power"):
        field("battery_C", "thermal", 1)
        if "battery_C" not in result:
            field("battery_C", "battery_temp")
        field("cpu_cpuss0_C", "thermal", 4)
        if detail or "cpu_cpuss0_C" not in result:
            field("cpu_peak_sensor_C", "thermal", 2)
        field("gpu_C", "thermal", 3)
        field("thermal_status", "thermal_status")
        if detail:
            field("brightness_pct", "brightness")
            field("display_Hz", "refresh_rate")
    if wants("network"):
        field("rx_KiB_per_s", "network", 1)
        field("tx_KiB_per_s", "network", 2)
    if not result and focus not in ("frames", "overview"):
        notes.append("所选指标无有效读数。")
    return result, extra


def analyze(app, path, args, window):
    meta, raw, snap, notes, ambiguous_fps = replay(app, path)
    s = snap["series"]
    first, last = app.series_bounds_ms(s)
    if first is None:
        raise ValueError("会话没有采样数据 " + path.name)
    origin = snap["t0"] if snap.get("t0") is not None else first
    start, stop = float("-inf"), float("inf")
    if window:
        if not all(map(finite, window)) or not 0 <= window[0] < window[1]:
            raise ValueError("时间区间应为非负的起点和更大的终点，单位为秒。")
        start, stop = [origin + x * 1000 for x in window]
    def inside(t):
        return start <= t < stop
    def rel(t):
        return round((t - origin) / 1000, 3)
    if start > last or stop <= first:
        raise ValueError("选区与实际采样时间没有交集。")
    if window and stop > last + 1000:
        notes.append("选区超过最后一个采样点，只计算已有数据。")
    if path.suffix.lower() == ".csv":
        notes.append("CSV 不含设备时钟校准信息，跨录制对齐请优先用 JSON。")
    if meta.get("source") == "ios" or meta.get("platform") == "ios":
        notes.append("iOS FPS 为屏幕采样，不能据此推导逐帧卡顿。")
    frame = frames(app, meta, s, inside, rel, args.top, notes)
    if ambiguous_fps or frame.get("fps_samples", 0) < 2:
        frame.pop("drop", None)
    metrics, extra = measurements(app, meta, s, inside, rel, args.focus, args.top, notes)
    data = {"file": path.name, "platform": meta.get("platform") or ("ios" if meta.get("source") == "ios" else "android"),
            "app": meta.get("pkg"), "source": meta.get("source"), "interval_s": meta.get("interval"),
            "recording_span_s": rel(last), "range_s": window, "frames": frame, "metrics": metrics, **extra}
    if args.marks:
        marks = []
        for mark in raw.get("interval_marks", []):
            a, b = mark["start_ms"], mark.get("end_ms")
            if a < stop and (b is None or b >= start):
                marks.append([rel(a), rel(b) if b is not None else None, str(mark.get("text", ""))[:100]])
        for mark in raw.get("annotations") or raw.get("tags") or []:
            if inside(mark["t"]):
                marks.append([rel(mark["t"]), None, str(mark.get("text", ""))[:100]])
        data["marks"] = sorted(marks, key=lambda m: m[0])[:12]
        data["mark_count"] = len(marks)
    for warning in (meta.get("capture_warnings") or [])[:3]:
        if warning and str(warning) != extra.get("gpu_note"):
            notes.append(str(warning)[:160])
    if notes:
        data["notes"] = notes
    return data


def compare(a, b):
    notes = []
    def summary(d):
        return {k: d[k] for k in ("file", "platform", "app", "source", "interval_s",
                                   "recording_span_s", "range_s", "notes", "power_sources",
                                   "gpu_note", "marks", "hot_threads") if k in d}
    for k in ("platform", "app", "source", "interval_s", "power_sources"):
        if a.get(k) != b.get(k):
            if k != "power_sources" or set(a.get(k, {})) != set(b.get(k, {})):
                notes.append(k + " 不一致，需核对采样条件。")
    if a["file"] == b["file"] and a["range_s"] == b["range_s"]:
        notes.append("两次录制同名且区间相同，请核对是否重复选择。")
    same_limit = a["frames"].get("jank_threshold_ms") == b["frames"].get("jank_threshold_ms")
    if not same_limit:
        notes.append("Jank 阈值不同，不直接比较 Jank。")
    def numbers(d):
        f = d["frames"]
        values = {k: f[k] for k in ("avg_fps", "p95_frame_ms", "p99_frame_ms", "max_frame_ms",
                                     "slow50_pct") if k in f and finite(f[k])}
        if f.get("duration_s", 0) > 0:
            for k in ("jank", "big_jank", "drop"):
                if k in f and (k != "jank" or same_limit):
                    values[k + "_per_min"] = round(60 * f[k] / f["duration_s"], 3)
        values.update({k: v["mean"] for k, v in d["metrics"].items()})
        return values
    x, y = numbers(a), numbers(b)
    diffs = {}
    for k in x:
        if k in y:
            v, w = x[k], y[k]
            diffs[k] = [v, w, round(w - v, 3)]
    if not diffs:
        notes.append("没有两边均有效的同名指标。")
    return {"base": summary(a), "target": summary(b), "values": "基线、目标、目标减基线",
            "diff": diffs, "only_base": sorted(set(x) - set(y)), "only_target": sorted(set(y) - set(x)),
            "notes": notes}
