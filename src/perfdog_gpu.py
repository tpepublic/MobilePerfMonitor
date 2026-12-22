"""GPU metric definitions and recording reader shared by the UI and the offline CLI."""

from collections import defaultdict
import json
import math
from typing import NamedTuple
import zipfile

if __package__:
    from .gpu_counters import METRICS, NAMES, _fields, _messages, _normalize, valid_value
else:
    from gpu_counters import METRICS, NAMES, _fields, _messages, _normalize, valid_value


class Sample(NamedTuple):
    time_raw: int
    group: int
    category: str
    name: str
    unit: str
    value: float
    sample_count: int = None


GPU_COUNTER = 0  # DynamicPerfDataType in PerfDogService v2
FRAGMENTS = "Fragments Shaded / Second"
POLYGONS = "Pre-clipped Polygons/Second"
MAX_FRAME_SIZE = 256 * 1024 * 1024


def _number(data, tag):
    """Value.longValue/doubleValue or the corresponding point oneof in frame.data."""
    choices = [(k, v) for k, v in _fields(data) if tag <= k <= tag + 2]
    if len(choices) != 1:
        return None
    key, value = choices[0]
    if key == tag and isinstance(value, int) and value < 2**63:
        return value
    if key == tag + 1 and isinstance(value, float) and math.isfinite(value):
        return value


def _wrapped(data, tag):
    # An explicitly present but empty protobuf Int64Value represents a real zero.
    for wrapper in _messages(data, tag):
        if not wrapper:
            yield 0
        else:
            value = _number(wrapper, 1)
            if isinstance(value, int):
                yield value


def _text(fields, tag):
    value = fields.get(tag, b"")
    if not isinstance(value, bytes):
        raise ValueError("未知的 PerfDog 文本字段格式")
    return value.decode("utf-8")


def recording_rows(path):
    """Known desktop .pd schema. Read only frame.data, never unpack the trace."""
    with zipfile.ZipFile(path) as archive:
        entries = [item for item in archive.infolist() if item.filename == "frame.data"]
        if len(entries) != 1 or entries[0].file_size > MAX_FRAME_SIZE:
            raise ValueError("缺少唯一的 frame.data 或文件大于 256 MiB")
        frame = archive.read(entries[0])
    for tag, message in _fields(frame):
        if tag == 1 and isinstance(message, bytes):
            sample = dict(_fields(message))
            stamp = sample.get(1, 0)
            for value in _wrapped(sample.get(39, b""), 2):
                yield Sample(stamp, -1, "QComGpuCounterShader", FRAGMENTS, "fragments/s", value)
            # readTotal has no declared unit. Keep it out of the bandwidth chart.
            for value in _wrapped(sample.get(38, b""), 1):
                yield Sample(stamp, -1, "QComGpuCounterMemory", "readTotal", "", value)
        elif tag == 25 and isinstance(message, bytes):
            for graph in _messages(message, 1):
                props = dict(_fields(graph))
                if props.get(4, 0) != GPU_COUNTER:
                    continue
                group, category = props.get(3, 0), _text(props, 1)
                for series in _messages(graph, 2):
                    props = dict(_fields(series))
                    name, unit = _text(props, 1), _text(props, 4)
                    for point in _messages(series, 2):
                        value = _number(point, 2)
                        if value is not None:
                            fields = dict(_fields(point))
                            yield Sample(fields.get(1, 0), group, category, name,
                                         unit, value, fields.get(5))


_ALIASES = {_normalize(label): key for key, labels in NAMES.items() for label in labels}
_TITLES = {_normalize(title): key for key, (title, *_rest) in METRICS.items()}
_TIME_TO_MS = {"ns": 1e-6, "us": 1e-3, "ms": 1, "s": 1000}


def _metric(row):
    """Only map an explicit rate or percent. Do not infer a unit from magnitude."""
    name = _normalize(row.name)
    key = _ALIASES.get(name) or _TITLES.get(name)
    if not key or not valid_value(key, row.value):
        return None
    unit = row.unit.strip().replace("/second", "/s").replace("/sec", "/s")
    if key.endswith("_pct"):
        units = {"%": 1}
    elif key.endswith("_bytes_per_s"):
        units = {"Bytes/s": 1, "bytes/s": 1, "B/s": 1, "KB/s": 1e3, "MB/s": 1e6,
                 "GB/s": 1e9, "KiB/s": 1024, "MiB/s": 1024**2, "GiB/s": 1024**3}
    elif key == "gpu_cycles_per_s":
        units = {"cycles/s": 1, "clocks/s": 1, "周期/s": 1, "百万周期/s": 1e6}
    elif key == "gpu_fragments_shaded_per_s":
        units = {"fragments/s": 1, "片元/s": 1, "百万片元/s": 1e6}
    elif key == "gpu_preclipped_polygons_per_s":
        units = {"polygons/s": 1, "primitives/s": 1, "图元/s": 1, "百万图元/s": 1e6}
    else:
        units = {"instructions/s": 1, "条/s": 1, "百万条/s": 1e6}
    if name in _ALIASES:  # These names already spell out the unit.
        units[""] = 1
        if key.endswith("_bytes_per_s") and unit and units.get(unit) != 1:
            return None
    scale = units.get(unit)
    if scale and valid_value(key, row.value * scale):
        return key, row.value * scale


def replay(rows, time_unit):
    """Build a GPU-only v2 session without merging unlike groups or filling gaps."""
    series, labels, origins = defaultdict(list), {}, {}
    for row in rows:
        result = _metric(row)
        if result is None or not 0 <= row.time_raw < 2**63:
            continue
        key, value = result
        origin = row.group, row.category, row.name, row.unit
        if origins.setdefault(key, origin) != origin:
            raise ValueError("多个来源对应同一指标 %s，请先用 CSV 核对" % key)
        labels[key] = row.name
        series[key].append([row.time_raw, value])
    if not series:
        raise ValueError("没有名称和单位均可确认的目标样本，未生成回放文件")
    start = min(t for points in series.values() for t, _ in points)
    for points in series.values():
        points.sort(key=lambda pair: pair[0])
        for point in points:
            point[0] = (point[0] - start) * _TIME_TO_MS[time_unit]
    meta = {"source": "perfdog", "gpu_counter_names": labels,
            "gpu_counter_note": "导入的 PerfDog 数据未包含可确认的以下指标",
            "original_time_unit": time_unit, "original_start": start}
    return {"version": 2, "meta": meta, "series": dict(series)}


def import_recording(source, target, time_unit="ns"):
    """Always open a separate editable session. Never save annotations over a .pd."""
    try:
        payload = replay(recording_rows(source), time_unit)
    except (zipfile.BadZipFile, EOFError, RuntimeError, TypeError) as exc:
        raise ValueError("无法读取该版本的 PerfDog 记录或文件不完整") from exc
    with open(target, "x", encoding="utf-8") as out:
        json.dump(payload, out, ensure_ascii=False, allow_nan=False)
    return target
