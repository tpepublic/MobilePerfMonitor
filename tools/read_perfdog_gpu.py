"""Read Android GPU samples from existing PerfDog recordings or an SDK callback.

No service is started here. No third-party runtime is required for file input.
"""

import argparse
from collections import Counter
from contextlib import closing, contextmanager
import csv
import json
import math
from pathlib import Path
import sqlite3
import sys
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from perfdog_gpu import (FRAGMENTS, POLYGONS, GPU_COUNTER, METRICS, Sample, _TIME_TO_MS, _metric,
                         _number, recording_rows, replay)
from gpu_feed import Writer


def _cache_units(db):
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"DynamicCategoryInfo", "DynamicKeyInfo"}.issubset(tables):
        return {}
    sql = """SELECT c."group", c.category, k.key, MIN(k.unit)
             FROM DynamicCategoryInfo c JOIN DynamicKeyInfo k ON c.categoryId=k.belongingCategoryId
             WHERE c.dataType=? AND k.unit!=''
             GROUP BY c."group", c.category, k.key HAVING COUNT(DISTINCT k.unit)=1"""
    return {(g, category, key): unit for g, category, key, unit in db.execute(sql, (GPU_COUNTER,))}


def cache_rows(path):
    """Only read a stable desktop cache. Never create a DB, journal or shared memory."""
    path = Path(path).resolve(strict=True)
    for suffix in ("-wal", "-journal"):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.exists() and sidecar.stat().st_size:
            raise ValueError("缓存仍有事务日志，请用已完成的数据库快照或导出的 .pd 文件")
    url = path.as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(url, uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        units = _cache_units(db)
        sql = """SELECT time, "group", category, key, unit, data, sampleCount
                 FROM DynamicData WHERE dataType=? AND typeof(data)='blob' AND length(data)<=32"""
        for stamp, group, category, key, unit, data, count in db.execute(sql, (GPU_COUNTER,)):
            try:
                value = _number(data, 1)
            except (ValueError, EOFError):
                continue
            if value is not None and isinstance(stamp, int) and isinstance(key, str):
                unit = unit or units.get((group, category, key), "")
                yield Sample(stamp, group, category or "", key, unit, value, count)


class ServiceReader:
    """Pass an instance to an existing, authorized Test.set_perf_data_callback."""

    def __init__(self, emit):
        self.emit = emit
        self.units = {}

    def describe(self, device):
        """List available GPU groups without changing enabled types or starting a test."""
        _, descriptors = device.get_available_types()
        groups = [d for d in descriptors if d.type == GPU_COUNTER]
        self._units(groups)
        return groups

    def _units(self, descriptors):
        for desc in descriptors:
            if desc.type == GPU_COUNTER:
                for key in desc.key:
                    if key.unit:
                        origin = desc.group, desc.category, key.key
                        if self.units.setdefault(origin, key.unit) != key.unit:
                            self.units[origin] = ""

    def __call__(self, perf_data):
        if perf_data.HasField("androidPerfData"):
            self._android(perf_data.androidPerfData)

    def on_cache(self, cache_data):
        # CachePerfData uses a capital A, unlike the live PerfData message.
        if cache_data.HasField("AndroidPerfData"):
            self._android(cache_data.AndroidPerfData)

    def _android(self, android):
        if android.HasField("qcomGpuCounterBasic"):
            basic = android.qcomGpuCounterBasic
            if basic.HasField("preClippedPolygonsPerSecond"):
                self.emit(Sample(basic.time, -1, "QComGpuCounterBasic", POLYGONS,
                                 "polygons/s", basic.preClippedPolygonsPerSecond.value))
        if android.HasField("qcomGpuCounterShader"):
            shader = android.qcomGpuCounterShader
            if shader.HasField("fragmentsShadedPerSecond"):
                self.emit(Sample(shader.time, -1, "QComGpuCounterShader", FRAGMENTS,
                                 "fragments/s", shader.fragmentsShadedPerSecond.value))
        if android.HasField("qcomGpuCounterMemory"):
            memory = android.qcomGpuCounterMemory
            if memory.HasField("readTotal"):
                self.emit(Sample(memory.time, -1, "QComGpuCounterMemory", "readTotal",
                                 "", memory.readTotal.value))
        if not android.HasField("dynamicDataList"):
            return
        batch = android.dynamicDataList
        self._units(batch.dynamicInfo)
        for item in batch.dynamicData:
            if item.type != GPU_COUNTER:
                continue
            kind = item.value.WhichOneof("kind")
            if kind not in ("longValue", "doubleValue"):
                continue
            value = getattr(item.value, kind)
            if math.isfinite(value):
                unit = item.unit or self.units.get((item.group, item.category, item.key), "")
                count = item.sampleCount.value if item.HasField("sampleCount") else None
                self.emit(Sample(item.time, item.group, item.category, item.key, unit, value, count))


@contextmanager
def live_reader(device, path):
    """Yield a callback for an authorized SDK session. Caller owns the test lifecycle."""
    origins, last = {}, {}
    with Writer(path, device.uid()) as stream:
        def forward(row):
            result = _metric(row)
            if not result:
                return
            key, value = result
            # A fixed field and a dynamic group can describe the same counter.
            # Pin each chart to the first unambiguous origin for the entire recording.
            origin = (row.group, row.category, row.name, row.unit)
            if origins.setdefault(key, origin) != origin or row.time_raw <= last.get(key, -1):
                return
            stream.write({key: value})
            last[key] = row.time_raw

        reader = ServiceReader(forward)
        reader.describe(device)
        yield reader


def write_csv(path, rows):
    def safe(value):
        if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
            return "'" + value
        return value

    with open(path, "x", encoding="utf-8-sig", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(Sample._fields)
        for row in rows:
            writer.writerow([safe(value) for value in row])


def main(argv=None):
    parser = argparse.ArgumentParser(description="只读检查 PerfDog .pd 记录或离线 .db 缓存中的 GPU 数值")
    parser.add_argument("input", type=Path)
    parser.add_argument("--csv", type=Path, help="导出原始时间、名称、单位、数值和样本数")
    parser.add_argument("--json", type=Path, help="输出 MobilePerfMonitor 回放文件，仅包含可确认的指标")
    parser.add_argument("--time-unit", choices=_TIME_TO_MS, help="原始时间戳单位，生成回放时必填")
    args = parser.parse_args(argv)
    reader = {".pd": recording_rows, ".db": cache_rows}.get(args.input.suffix.lower())
    if not reader:
        parser.error("仅支持 .pd 和 .db")
    if args.json and not args.time_unit:
        parser.error("请用 --time-unit 指定时间戳单位")
    try:
        rows = list(reader(args.input))
        if not rows:
            print("未发现可解码的 GPU 数值样本，未写入文件。")
            return 1
        counts = Counter((row.group, row.category, row.name, row.unit) for row in rows)
        for (group, category, name, unit), count in counts.items():
            print("[%s] %s / %s (%s) × %d" % (group, category, name, unit, count))
        if args.csv:
            write_csv(args.csv, rows)
        if args.json:
            payload = replay(rows, args.time_unit)
            with args.json.open("x", encoding="utf-8") as out:
                json.dump(payload, out, ensure_ascii=False, allow_nan=False)
            print("已写入 %d/%d 项 GPU 指标" % (len(payload["series"]), len(METRICS)))
        return 0
    except (OSError, ValueError, EOFError, TypeError, sqlite3.Error, zipfile.BadZipFile,
            RuntimeError) as exc:
        parser.error(str(exc) or "无法解析记录，文件可能不完整")


if __name__ == "__main__":
    sys.exit(main())
