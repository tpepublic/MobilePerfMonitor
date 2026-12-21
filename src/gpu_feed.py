"""Exchange live, already collected GPU values on the same PC using UTF-8 JSON Lines."""

import json
import os
import threading
import time

if __package__:
    from .gpu_counters import METRICS, valid_value
else:
    from gpu_counters import METRICS, valid_value


class Writer:
    """Use the PC clock at sample receipt. Never append to another recording."""

    def __init__(self, path, device):
        if not isinstance(device, str) or not device.strip():
            raise ValueError("需要设备序列号")
        self.device = device.strip()
        self.lock = threading.Lock()
        self.file = open(path, "x", encoding="utf-8", newline="\n")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        with self.lock:
            self.file.close()

    def write(self, values):
        if not values or any(not valid_value(k, v) for k, v in values.items()):
            raise ValueError("GPU 指标或单位范围无效")
        with self.lock:
            if self.file.closed:
                return
            row = {"device": self.device, "t_ms": time.time_ns() / 1e6, "values": values}
            self.file.write(json.dumps(row, allow_nan=False, separators=(",", ":")) + "\n")
            self.file.flush()


class LiveCounters:
    """A drop-in source for CollectorHub. Read completed records appended after start."""

    def __init__(self, path, device, metrics=None):
        self.path = path
        self.device = device
        self.metrics = frozenset(METRICS if metrics is None else metrics)
        self.names = {}
        self.note = "等待本地 GPU 实时流"
        self.stopped = threading.Event()
        self.last = {}
        # Match Writer's rounding when both start on the same Windows timer tick.
        self.started_ms = time.time_ns() / 1e6

    def _read(self, line, now_ms):
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            row = None
        if not isinstance(row, dict) or not isinstance(row.get("values"), dict):
            self.note = "本地 GPU 实时流格式无效"
            return
        if not self.device or row.get("device") != self.device:
            self.note = "GPU 实时流设备序列号与当前 Android 设备不一致"
            return
        t = row.get("t_ms")
        if type(t) not in (int, float) or not max(self.started_ms, now_ms - 10000) <= t <= now_ms + 500:
            self.note = "GPU 实时流时间异常或样本已过期"
            return
        values = {k: v for k, v in row["values"].items()
                  if k in self.metrics and valid_value(k, v) and t > self.last.get(k, -1)}
        if values:
            for key in values:
                self.last[key] = t
                self.names[key] = METRICS[key][0]
            self.note = ("" if len(self.names) == len(self.metrics) else
                         "本地 GPU 实时流已收到 %d/%d 项，等待其余指标" % (len(self.names), len(self.metrics)))
            return t, values

    def collect(self, interval, emit):
        # The producer controls its own sampling rate. Never interpolate missing values.
        try:
            with open(self.path, "rb") as source:
                initial = os.fstat(source.fileno())
                source.seek(0, os.SEEK_END)
                self.note = "已打开本地 GPU 实时流，等待新样本"
                last_seen = time.monotonic()
                while not self.stopped.is_set():
                    start = source.tell()
                    line = source.readline(16385)
                    if len(line) > 16384:
                        self.note = "GPU 实时流单行过长，请检查数据格式"
                        return
                    if not line.endswith(b"\n"):
                        source.seek(start)
                        current = os.stat(self.path)
                        if not os.path.samestat(initial, current) or current.st_size < start:
                            self.note = "GPU 实时流文件已变更，请重新选择"
                            return
                        if time.monotonic() - last_seen > 10 and self.last:
                            self.note = "本地 GPU 实时流已超过 10 秒没有新样本"
                        self.stopped.wait(0.1)
                        continue
                    sample = self._read(line, time.time() * 1000)
                    if sample:
                        emit(*sample)
                        last_seen = time.monotonic()
        except OSError:
            self.note = "无法读取本地 GPU 实时流，请检查文件路径和读取权限"
