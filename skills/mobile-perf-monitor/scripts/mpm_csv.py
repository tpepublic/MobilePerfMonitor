"""Read the timestamp-sparse desktop CSV and the latency CLI CSV."""
import csv
import json
import math
from collections import defaultdict


def value(row, field):
    raw = row.get(field)
    if raw is None or not raw.strip():
        return None
    number = float(raw)
    if not math.isfinite(number):
        raise ValueError("CSV 存在非有限数值 " + field)
    return number


def load(app, path):
    s = defaultdict(list)
    refresh = None
    frame_column = None
    legacy_rss = False
    metadata = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream)
        keys = set(rows.fieldnames or ())
        cli = {"present_time_ns", "frame_time_ms"} <= keys
        if not cli and not {"t_ms", "fps", "frame_time_ms"} <= keys:
            raise ValueError("需要 MobilePerfMonitor 导出的时序 CSV 或会话 JSON。")
        ios = "cpu_app_pct_ios_normalized" in keys or "app_phys_footprint_mb" in keys
        scalar = {
            "cpu_usage": "cpu_total_pct",
            "app_cpu": "cpu_app_pct_ios_normalized" if ios else "cpu_app_pct_single_core_100",
            "gpu_usage": "gpu_usage_pct", "gpu_freq": "gpu_freq_mhz", "app_rss": "app_rss_mb",
            "battery_level": "battery_level_pct", "brightness": "brightness_pct",
            "battery_temp": "battery_temp_fallback_c",
            "refresh_rate": "refresh_hz", "thermal_status": "thermal_status",
        }
        scalar.update({k: k for k in app.EXTRA_METRICS})
        scalar = {k: col for k, col in scalar.items() if col in keys}
        mem = {1: "app_phys_footprint_mb" if ios else "app_pss_mb", 2: "meminfo_rss_mb",
               3: "app_native_heap_mb", 4: "app_graphics_mb", 5: "app_swap_pss_mb",
               6: "app_vss_mb", 12: "device_available_memory_mb", 13: "app_java_heap_mb",
               20: "app_vm_swap_mb", 21: "android_avail_mem_mb"}
        legacy_mem = not ios and "meminfo_rss_mb" not in keys
        packed = {"thermal": ["battery_temp_c", "cpu_temp_c", "gpu_temp_c", "cpuss_0_temp_c"],
                  "network": ["network_rx_kib_s", "network_tx_kib_s"],
                  "app_memory": [mem.get(i) for i in range(1, 22)]}
        labels = {}
        threads = [k for k in keys if k.startswith("thread_") and k.endswith("_cpu_pct")]
        records = []
        for row in rows:
            t = value(row, "present_time_ns" if cli else "t_ms")
            if t is None:
                continue
            period = value(row, "refresh_ms")
            if period is not None:
                if period <= 0 or (refresh is not None and refresh != period):
                    raise ValueError("CSV 刷新周期无效或不一致。")
                refresh = period
            col = value(row, "frame_column")
            if col is not None:
                if col not in (0, 1, 2) or (frame_column is not None and frame_column != col):
                    raise ValueError("CSV 帧时间来源无效或不一致。")
                frame_column = int(col)
            if cli:
                t /= 1e6
            if row.get("frame_metadata"):
                extra = json.loads(row["frame_metadata"])
                if metadata or not isinstance(extra, dict):
                    raise ValueError("CSV 帧窗口元数据无效或重复。")
                metadata = {key: extra[key] for key in ("fps_origin_ms", "selected_range_ms",
                            "frame_context", "sample_breaks") if key in extra}
            if value(row, "frame_break") == 1:
                metadata.setdefault("sample_breaks", {}).setdefault("fps", []).append(t)
            ft = value(row, "frame_time_ms")
            if ft is not None and ft > 0:
                records.append((t, ft))
            if cli:
                continue
            duration = value(row, "window_duration_s")
            if duration is not None:
                hist = json.loads(row.get("window_histogram_ms") or "{}")
                count, rate = value(row, "window_frames"), value(row, "window_fps")
                if (duration < 0 or (count is not None and (count < 0 or not count.is_integer()))
                        or (rate is not None and rate < 0) or not isinstance(hist, dict)
                        or any(not k.isdecimal() or type(v) is not int or v < 0 for k, v in hist.items())):
                    raise ValueError("CSV 聚合帧数据无效。")
                s["timestats_samples"].append([t, count, rate, hist, duration])
            # Old desktop exports wrote meminfo last, overwriting a coincident
            # process sample. A memory row must never be counted in both series.
            if legacy_mem and row.get("app_rss_mb"):
                legacy_rss = True
                if any(row.get(c) for c in mem.values()):
                    row["meminfo_rss_mb"] = row.pop("app_rss_mb")
            fps = value(row, "fps")
            if fps is not None:
                s["fps_ts_ms"].append(t)
                s["fps"].append(fps)
            for key, col in scalar.items():
                v = value(row, col)
                if v is not None:
                    s[key].append([t, v])
            power = [value(row, col) for col in ("current_ua", "voltage_uv", "power_mw", "capacity")]
            if any(v is not None for v in power[:3]):
                s["power"].append([t] + power + [row.get("power_source") or "unknown"])
            for key, cols in packed.items():
                if any(row.get(c) for c in cols if c):
                    s[key].append([t] + [value(row, c) if c else None for c in cols])
            samples = [[int(col.split("_")[1]), row.get(col[:-7] + "name", ""), value(row, col)]
                       for col in threads if row.get(col)]
            if samples:
                s["thread_cpu"].append([t, samples])
            if row.get("point_annotation") or row.get("marker"):
                s["annotations"].append({"t": t, "text": row.get("point_annotation") or row["marker"]})
            for prefix, field in (("interval", "interval_label"), ("selected_interval", "selected_interval_note")):
                start = value(row, prefix + "_start_ms")
                if start is not None:
                    labels[prefix, start] = {"start_ms": start, "end_ms": value(row, prefix + "_end_ms"),
                                             "text": row.get(field) or ""}
        for t, ft in sorted(records, key=lambda item: item[0]):
            s["t_ms"].append(t)
            s["frame_ms"].append(ft)
        s["interval_marks"] = list(labels.values())
        # CSV has no device clock or trustworthy FPS alignment metadata.
        # Do not silently reconstruct per-frame cost from unaligned observations.
        for k in app.FRAME_METRICS:
            s.setdefault(k, [])
        source = "csv"
        if s.get("timestats_samples"):
            if records:
                raise ValueError("CSV 同时包含逐帧和聚合帧数据。")
            source = "ios" if ios else "timestats"
        # Zero requests the original elapsed-time calculation for legacy JSON.
        if frame_column is None and records:
            frame_column = "csv_interval"
        return {"platform": "ios" if ios else "android", "source": source,
                "refresh_ms": refresh, "legacy_rss": legacy_rss,
                "frame_column": frame_column, **metadata}, dict(s)
