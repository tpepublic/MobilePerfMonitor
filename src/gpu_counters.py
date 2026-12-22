"""Read Android GPU counters via the native KGSL service or Perfetto over ADB."""

from contextlib import contextmanager, ExitStack
from itertools import chain, islice
import math
from pathlib import Path
import queue
import re
import struct
import subprocess
import sys
import threading
import time
import uuid

if __package__:
    from . import kgsl
else:
    import kgsl


# Raw values are kept in the units advertised by the driver. Only the UI scales
# them. Counter IDs vary with the OEM, GPU and driver version.
METRICS = {
    "gpu_cycles_per_s": ("GPU 时钟周期", "百万周期/s", 1e6, "#62c9fa"),
    "gpu_vs_instructions_per_s": ("VS 指令数", "百万条/s", 1e6, "#c792ea"),
    "gpu_ps_instructions_per_s": ("PS 指令数", "百万条/s", 1e6, "#f06292"),
    "gpu_fragments_shaded_per_s": ("Fragments Shaded", "百万片元/s", 1e6, "#ffb347"),
    "gpu_read_bytes_per_s": ("GPU 读取带宽", "MB/s", 1e6, "#4dd0e1"),
    "gpu_texture_read_bytes_per_s": ("贴图读取带宽", "MB/s", 1e6, "#a4d957"),
    "gpu_tex_l1_miss_pct": ("TexL1 Cache Miss", "%", 1, "#ff7373"),
    kgsl.POLYGON_RATE: ("裁剪前图元 · Pre-clipped Polygons/Second", "百万图元/s", 1e6, "#40dca4"),
}
NAMES = {
    "gpu_cycles_per_s": ("Clocks / Second", "GPU Cycles / Second", "GPU Clocks / Second"),
    "gpu_vs_instructions_per_s": ("Vertex Instructions / Second", "VS Instructions / Second"),
    "gpu_ps_instructions_per_s": ("Fragment Instructions / Second", "PS Instructions / Second"),
    "gpu_fragments_shaded_per_s": ("Fragments Shaded / Second", "Fragment Shaded / Second"),
    "gpu_read_bytes_per_s": ("Read Total (Bytes/sec)", "GPU Memory Read BW (Bytes/Second)"),
    "gpu_texture_read_bytes_per_s": ("Texture Memory Read BW (Bytes/Second)",
                                     "Texture Read Bandwidth (Bytes/sec)"),
    "gpu_tex_l1_miss_pct": ("% Texture L1 Miss", "Texture L1 Cache Miss (%)",
                           "TexL1 Cache Miss (%)"),
    kgsl.POLYGON_RATE: ("Pre-clipped Polygons/Second", "Preclipped Polygons/Second"),
}
KGSL_DENIED = "高通驱动拒绝读取 GPU 硬件计数器（KGSL EPERM）"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
ANDROID_ASSETS = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1] / "assets")) / "android"


def _varint(data, pos):
    number = 0
    for shift in range(0, 70, 7):
        if pos >= len(data):
            raise EOFError
        byte = data[pos]
        pos += 1
        number |= (byte & 127) << shift
        if byte < 128:
            return number, pos
    raise ValueError("Invalid Perfetto varint")


def _fields(data):
    """Skip unknown fields, reading only standard protobuf wire types."""
    pos = 0
    while pos < len(data):
        tag, pos = _varint(data, pos)
        wire = tag & 7
        if wire == 0:
            value, pos = _varint(data, pos)
        elif wire == 2:
            size, pos = _varint(data, pos)
            if size > len(data) - pos:
                raise EOFError
            value = data[pos:pos + size]
            pos += size
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
            if pos + size > len(data):
                raise EOFError
            value = struct.unpack_from("<d" if size == 8 else "<f", data, pos)[0]
            pos += size
        else:
            raise ValueError("Invalid Perfetto wire type")
        yield tag >> 3, value


def _messages(data, field):
    return (v for k, v in _fields(data) if k == field and isinstance(v, bytes))


def _normalize(name):
    return re.sub(r"\s+", "", name.casefold()).replace("/second", "/sec")


def _sources(data):
    """TracingServiceState.data_sources -> DataSourceDescriptor -> GpuCounterSpec."""
    for ds in _messages(data, 2):
        descriptor = dict(_fields(next(_messages(ds, 1), b"")))
        name = descriptor.get(1, b"").decode("utf-8", "replace")
        if not re.fullmatch(r"gpu\.counters(?:\.[a-zA-Z0-9_-]+)?", name):
            continue
        available = {}
        mapping = {}
        for raw in _messages(descriptor.get(5, b""), 1):
            spec = dict(_fields(raw))
            label = spec.get(2, b"").decode("utf-8", "replace")
            if isinstance(spec.get(1), int):
                available[_normalize(label)] = (spec[1], label)
        for key, aliases in NAMES.items():
            for alias in aliases:
                item = available.get(_normalize(alias))
                if item:
                    mapping[item[0]] = (key, item[1])
                    break
        yield name, mapping


def discover(data, probe=None, metrics=None):
    """Prefer coverage, but let a working source beat a larger, unreadable one."""
    # Perfetto selects by name. Never combine IDs belonging to different sources.
    sources = {}
    for name, mapping in _sources(data):
        if metrics is not None:
            mapping = {i: item for i, item in mapping.items() if item[0] in metrics}
        if name not in sources or len(mapping) > len(sources[name]):
            sources[name] = mapping
    ranked = sorted(((name, ids) for name, ids in sources.items() if ids),
                    key=lambda item: len(item[1]), reverse=True)
    if not ranked:
        return next(iter(sources.items()), (None, {}))
    if probe and len(ranked) > 1:
        for name, mapping in ranked:
            readable = probe(name, mapping)
            if readable is None:  # Busy device or cancelled.
                break
            if readable:
                return name, mapping
    # Idle GPUs may return only zeros. Keep listening on the best match.
    return ranked[0]


def valid_value(key, value):
    """Validate a normalized raw counter before storing it, including explicit zero."""
    return (key in METRICS and type(value) in (int, float) and 0 <= value < 2**63
            and math.isfinite(value) and (not key.endswith("_pct") or value <= 100))


def tracing_idle(state):
    # Android 11 prints the raw TracingServiceState text format.
    return bool(re.search(rb"(?m)^(?:Tracing sessions|num_sessions):[ \t]*0\b", state))


def trace_samples(chunks, mapping):
    """Yield (device boottime in ms, metric values) across arbitrary ADB reads."""
    buf = bytearray()
    for chunk in chunks:
        buf.extend(chunk)
        pos = 0
        while pos < len(buf):
            if buf[pos] != 10:  # Trace.packet, field 1
                raise ValueError("Unexpected Perfetto stream")
            try:
                size, start = _varint(buf, pos + 1)
            except EOFError:
                break
            if size > 4 * 1024 * 1024:
                raise ValueError("Invalid trace packet size")
            if start + size > len(buf):
                break
            pos = start + size
            packet = dict(_fields(bytes(buf[start:pos])))
            if not isinstance(packet.get(52), bytes) or not isinstance(packet.get(8), int):
                continue
            values = {}
            for sample in _messages(packet[52], 2):
                fields = dict(_fields(sample))
                item = mapping.get(fields.get(1))
                value = fields.get(2, fields.get(3))
                if not item or not valid_value(item[0], value):
                    continue
                values[item[0]] = value
            if values:
                yield packet[8] / 1e6, values
        del buf[:pos]


def _trace_config(name, mapping, duration_ms=None):
    ids = " ".join("counter_ids: %d" % cid for cid in mapping)
    # A short probe can lose all its counter packets if the producer only
    # flushes on shutdown. Bound both final waits within the 8 s ADB timeout.
    mode = "write_into_file: true file_write_period_ms: 500 flush_period_ms: 500"
    if duration_ms:
        mode += (" duration_ms: %d flush_timeout_ms: 750 data_source_stop_timeout_ms: 1000"
                 % duration_ms)
    return ('buffers { size_kb: 512 } %s '
            'data_sources { config { name: "%s" gpu_counter_config { '
            'counter_period_ns: 250000000 %s } } }' % (mode, name, ids))


class GpuCounters:
    """One session owns only its own temporary launcher and tracing process."""

    def __init__(self, adb, serial, log=None, metrics=None, on_kgsl_restart=None):
        self.adb = [adb, "-s", serial] if serial else [adb]
        self.metrics = frozenset(METRICS if metrics is None else metrics)
        if not self.metrics.issubset(METRICS):
            raise ValueError("unknown GPU metric")
        self.log = log
        self.names = {}
        self.source = None
        self.kgsl_startup = {}
        self.on_kgsl_restart = on_kgsl_restart
        self._kgsl_interrupted = False
        self.note = "正在探测 GPU 硬件计数器"
        self.stopped = threading.Event()
        self._launcher = None
        self.device_clock = None

    def _call(self, *args):
        return subprocess.run(self.adb + list(args), timeout=8, capture_output=True,
                              check=True, creationflags=NO_WINDOW).stdout

    def _controlled(self, command, stream=False):
        # Closing the control channel also releases the phone-side process if
        # the desktop app exits. Signal only the child of this shell.
        script = command + '\npid=$!; read done; kill -%s "$pid" 2>/dev/null; wait "$pid"' % (
            "INT" if stream else "TERM")
        if stream:
            # A pipe is required here because traced cannot write to the ADB socket.
            script = "printf 'MPM\\n'; (\n" + script + "\n) | cat"
        return self._process(script, stream)

    @contextmanager
    def _process(self, script, stream):
        process = subprocess.Popen(self.adb + ["shell", "-T", script], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE if stream else subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
        try:
            yield process
        finally:
            self._signal_stop(process)
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            if process.stdout:
                process.stdout.close()

    @staticmethod
    def _signal_stop(process):
        if not process.stdin.closed:
            try:
                process.stdin.write(b"\n")
                process.stdin.close()
            except OSError:
                pass

    def _producer(self, stack):
        info = self._call("exec-out", "getprop graphics.gpu.profiler.support; "
                          "getprop ro.product.cpu.abi; command -v gpu_counter_producer").splitlines()
        if self.stopped.is_set():
            return False
        if b"/system/bin/gpu_counter_producer" in info:
            command = "/system/bin/gpu_counter_producer -f"
        elif b"true" in info and b"arm64-v8a" in info:
            binary = ANDROID_ASSETS / "mpm-gpu-arm64"
            remote = "/data/local/tmp/mpm-gpu-" + uuid.uuid4().hex
            try:
                self._call("push", str(binary), remote)
                if self.stopped.is_set():
                    return False
                since = self._call("shell", "chmod 700 " + remote +
                                   " && date '+%m-%d %H:%M:%S.000'").strip()
                if self.stopped.is_set():
                    return False
                if re.fullmatch(rb"\d\d-\d\d \d\d:\d\d:\d\d\.000", since):
                    self._launcher = (remote, since.decode("ascii"))
                stack.enter_context(self._controlled(remote + " >/dev/null 2>&1 &"))
                self.stopped.wait(0.35)
            finally:
                self._call("shell", "rm", "-f", remote)
            return True
        else:
            return False
        stack.enter_context(self._controlled(command + " >/dev/null 2>&1 &"))
        return True

    def _kgsl_denied(self):
        """Only trust driver errors from the producer launched for this session."""
        if not self._launcher:
            return False
        remote, since = self._launcher
        try:
            pid = self._call("exec-out", "pidof " + remote).strip()
            if not re.fullmatch(rb"[1-9]\d{0,8}", pid):
                return False
            cmd = ("logcat -b main -d --pid=%d -v raw -T '%s' -s Adreno-GSL:W "
                   "2>/dev/null | tail -n 32" % (int(pid), since))
            logs = self._call("exec-out", cmd)
            return any(b"IOCTL_KGSL_PERFCOUNTER_READ" in line and
                       re.search(rb"\berrno\s+1\b|\bEPERM\b|Operation not permitted", line)
                       for line in logs.splitlines())
        except (OSError, subprocess.SubprocessError):
            return False

    def _denial_note(self):
        # Prefer the actual syscall over an access check after native teardown.
        status = self.kgsl_startup.get("perfcounter", {})
        for field, operation in (("open_errno", "以写入方式打开"), ("write_errno", "写入")):
            if status.get(field):
                return KGSL_DENIED + " · perfcounter %s失败（errno %d）" % (operation, status[field])
        try:
            status = self._call("exec-out", "p=/sys/class/kgsl/kgsl-3d0/perfcounter; "
                                'if [ ! -w "$p" ]; then echo restricted; '
                                'else cat "$p" 2>/dev/null; fi').strip()
        except (OSError, subprocess.SubprocessError):
            return KGSL_DENIED
        if status == b"restricted":
            return KGSL_DENIED + " · ADB 无法写入计数器开关"
        if status == b"0":
            return KGSL_DENIED + " · 设备的计数器开关已关闭"
        return KGSL_DENIED

    def _chunks(self, process, until_eof=False):
        # Windows adb shell can expand every LF into CRLF. Detect this using
        # the header, then undo just that conversion (also across read splits).
        pending = queue.Queue(maxsize=32)

        def read():
            try:
                crlf = process.stdout.readline(16) == b"MPM\r\n"
                carry = b""
                while until_eof or not self.stopped.is_set():
                    chunk = process.stdout.read1(65536)
                    if not chunk:
                        break
                    if crlf:
                        chunk = carry + chunk
                        carry = b"\r" if chunk.endswith(b"\r") else b""
                        chunk = chunk[:len(chunk) - len(carry)].replace(b"\r\n", b"\n")
                    if chunk:
                        pending.put(chunk, timeout=1)
            except (OSError, ValueError, queue.Full):
                pass
            finally:
                if not pending.full():
                    pending.put(None)

        threading.Thread(target=read, daemon=True).start()
        last = time.monotonic()
        while until_eof or not self.stopped.is_set():
            if until_eof and self.stopped.is_set():
                self._signal_stop(process)
            try:
                block = pending.get(timeout=0.2)
            except queue.Empty:
                if time.monotonic() - last > 10:
                    raise TimeoutError
                continue
            if block is None:
                break
            last = time.monotonic()
            yield block

    def _query(self):
        return discover(self._call("exec-out", "perfetto --query-raw 2>/dev/null"),
                        self._probe_source, self.metrics)

    def _clock_offset(self):
        if self.device_clock is not None and self.device_clock.ready.wait(1.5):
            return self.device_clock.offset
        before = time.time()
        uptime = float(self._call("exec-out", "cat /proc/uptime").split()[0])
        return ((time.time() + before) / 2 - uptime) * 1000

    def _supports_kgsl(self):
        try:
            return kgsl.supported(self._call("exec-out", "getprop ro.product.cpu.abi; "
                                  "cat /sys/class/kgsl/kgsl-3d0/gpu_model 2>/dev/null"))
        except (OSError, subprocess.SubprocessError):
            return False

    @contextmanager
    def _kgsl_service(self):
        self.kgsl_startup = {}
        if not self.metrics or self.stopped.is_set():
            yield iter(())
            return
        remote = "/data/local/tmp/mpm-kgsl-" + uuid.uuid4().hex
        args = ""
        if self.metrics != METRICS.keys():
            events = set().union(*(kgsl.requested_events(self.metrics, model)
                                   for model in kgsl.PROFILES))
            args = " " + " ".join(sorted(events))
        removed = False
        try:
            self._call("push", str(ANDROID_ASSETS / "mpm-kgsl-arm64"), remote)
            if self.stopped.is_set():
                yield iter(())
                return
            # The native process polls the ADB stream for EOF or a stop byte.
            # Remove its executable as soon as the first snapshot proves exec succeeded.
            with self._process("chmod 700 " + remote + " && exec " + remote + args, True) as proc:
                samples = kgsl.snapshots(self._chunks(proc, until_eof=True), self.kgsl_startup,
                                         self.metrics)
                try:
                    first = next(samples, None)
                    if first is None:
                        raise EOFError
                    self._call("shell", "rm", "-f", remote)
                    removed = True
                    self.names = kgsl.available(first[1])
                    if not self.names:
                        raise kgsl.ServiceError("get", 0)
                    self.source = first[1].source
                    yield chain((first,), samples)
                finally:
                    # A consumer may finish after one window. Keep reading the
                    # shutdown report if this service changed the device switch.
                    status = self.kgsl_startup.get("perfcounter", {})
                    if status.get("write_result") == 1 and "perfcounter_restore" not in self.kgsl_startup:
                        self._signal_stop(proc)
                        for _ in samples:
                            pass
        finally:
            if not removed:
                try:
                    self._call("shell", "rm", "-f", remote)
                except (OSError, subprocess.SubprocessError):
                    pass
            if self.log and "perfcounter" in self.kgsl_startup:
                self.log(self._kgsl_description())

    def _kgsl_description(self):
        info = self.kgsl_startup
        source = info.get("source", self.source)
        label = "KGSL · " + kgsl.SOURCES.get(source, "Adreno")
        if "get_errno" in info:
            status = info["get_errno"]
            label += " · 事件申请 %d/%d · %s" % (
                sum(code == 0 for code in status.values()), len(status),
                "ALWAYSON 已申请" if not status["always"] else "ALWAYSON 不可用，使用系统计时")
        timing = info.get("timing", {})
        if timing.get("fallback_windows"):
            label += " · BOOTTIME 计时 %d 个窗口（最近原因 %s），末次计时 %s" % (
                timing["fallback_windows"], timing["last_reason"], timing["clock"])
        if timing.get("axi_rejected_intervals"):
            label += " · AXI 排除 %d 个采样间隔，部分覆盖 %d 个窗口，跳过 %d 个窗口" % (
                timing["axi_rejected_intervals"], timing.get("axi_partial_windows", 0),
                timing.get("axi_skipped_windows", 0))
        if "perfcounter" in info:
            label += " · perfcounter " + kgsl.switch_description(info["perfcounter"])
            if "perfcounter_restore" in info:
                label += " · 恢复 " + kgsl.switch_description(info["perfcounter_restore"])
            elif info["perfcounter"]["write_result"] == 1:
                label += " · 未收到恢复结果"
        if "error" in info:
            label += " · %s errno %d" % (info["error"]["stage"], info["error"]["errno"])
        return label

    def _run_kgsl(self, interval, emit, diagnostic=False):
        """Return False only if no usable sample was obtained. Never mix sources."""
        self._kgsl_interrupted = False
        self.note = "正在启动手机端 KGSL 采集服务"
        emitted = False
        try:
            offset = self._clock_offset()
            with self._kgsl_service() as samples:
                self.note = "正在等待 KGSL 首个采样窗口"
                timing = {}
                windows = kgsl.windows(samples, interval, timing)
                # Count display windows, independent of the phone's sample cadence.
                for t, values in (islice(windows, 3) if diagnostic else windows):
                    if timing:
                        # Publish a complete snapshot for session metadata.
                        # An alternate timebase is not a GPU data-source error.
                        self.kgsl_startup["timing"] = timing.copy()
                    if self.stopped.is_set():
                        return True
                    if not values:
                        # Bandwidth can be the only selected metric. Record the
                        # missing window's coverage without inventing a value.
                        if (not diagnostic and kgsl.READ_RATE in self.metrics
                                and timing.get("axi_coverage_pct", 100) < kgsl.MIN_AXI_COVERAGE_PCT):
                            emit(t + offset, {})
                        self.note = "KGSL 本窗口暂无有效读数"
                        continue
                    if self.source == kgsl.SOURCE_730 and not emitted and not any(values.values()):
                        self.note = "KGSL 等待首个非零硬件计数"
                        continue
                    self.note = ""
                    emit(t + offset, values)
                    emitted = True
                    if diagnostic:
                        return True
                if not self.stopped.is_set() and not diagnostic:
                    self._kgsl_interrupted = True
                    self.note = "手机端 KGSL 采集服务已断开"
        except kgsl.ServiceError as exc:
            stage, code = exc.args
            if stage == "read" and code == 1:
                self.note = KGSL_DENIED
            else:
                self.note = "KGSL 采集失败（%s，errno %d）" % (stage, code)
        except (OSError, ValueError, EOFError, IndexError, subprocess.SubprocessError):
            if not self.stopped.is_set():
                self._kgsl_interrupted = True
                self.note = "手机端 KGSL 采集服务连接失败或数据不完整"
        return emitted or self.stopped.is_set()

    def _recover_kgsl(self, interval, emit):
        # Only a previously productive live session can get here. The previous
        # process has exited. Use a fresh baseline and never splice in Perfetto.
        for attempt, delay in enumerate((0.5, 1.0), 1):
            if not self._kgsl_interrupted or self.stopped.is_set():
                return
            self.note = "KGSL 采集流中断，准备重连（%d/2）" % attempt
            if self.log:
                self.log(self.note)
            if self.stopped.wait(delay):
                return
            self.on_kgsl_restart()
            self._run_kgsl(interval, emit)

    def _discover(self, stack):
        name, mapping = self._query()
        if not name and not self.stopped.is_set() and self._producer(stack):
            for delay in (0.15, 0.45, 1.0):
                if self.stopped.wait(delay):
                    return None, {}
                name, mapping = self._query()
                if name:
                    break
        return name, mapping

    def _trial(self, name, mapping):
        if self.stopped.is_set():
            return None
        state = self._call("exec-out", "perfetto --query 2>/dev/null")
        if self.stopped.is_set() or not tracing_idle(state):
            return None
        cfg = _trace_config(name, mapping, duration_ms=1500)
        data = self._call("exec-out", "echo '%s' | perfetto --txt -c - -o - 2>/dev/null | cat" % cfg)
        return list(trace_samples([data], mapping))

    def _probe_source(self, name, mapping):
        self.note = "正在试读 GPU 硬件计数器 · " + name
        try:
            samples = self._trial(name, mapping)
        except (OSError, ValueError, EOFError, subprocess.SubprocessError):
            return False
        return None if samples is None else any(any(row.values()) for _, row in samples)

    def _check_reads(self, name, mapping):
        samples = self._trial(name, mapping)
        if samples is None:
            return "跳过试读（已有跟踪会话或无法确认会话状态）"
        active = {k for _, row in samples for k, v in row.items() if v}
        if active:
            return "检测到非零值的指标（%d/%d）  %s" % (
                len(active), len(mapping), "、".join(METRICS[k][0] for k in METRICS if k in active))
        if self._kgsl_denied():
            return KGSL_DENIED
        return "仅收到零值，可能处于空闲状态" if samples else "未收到有效样本"

    def diagnose(self):
        """Check whether the matched counters produce any usable readings."""
        native_error = None
        if self._supports_kgsl():
            read = {}
            if self._run_kgsl(lambda: 0.5, lambda t, row: read.update(row), diagnostic=True):
                return "%s · 可用 %d/%d 项 · 本窗口有值 %d 项" % (
                    self._kgsl_description(), len(self.names), len(METRICS), len(read))
            native_error = self.note
            if self.kgsl_startup:
                native_error = self._kgsl_description() + " · " + native_error
        try:
            with ExitStack() as stack:
                name, mapping = self._discover(stack)
                if not mapping:
                    return native_error or "未发现匹配的计数器"
                result = self._check_reads(name, mapping)
                if result == KGSL_DENIED:
                    result = self._denial_note()
                    if native_error and native_error.endswith(KGSL_DENIED):
                        return "%s · %s 匹配 %d/%d 项 · 两条路径均读取失败，%s" % (
                            self._kgsl_description(), name, len(mapping), len(METRICS), result)
                report = "%s · 匹配 %d/%d 项 · %s" % (name, len(mapping), len(METRICS), result)
                return (native_error + "。回退 " + report) if native_error else report
        except (OSError, ValueError, EOFError, TypeError, AttributeError, subprocess.SubprocessError):
            return native_error or "无法确认计数器读取状态"

    def collect(self, interval, emit):
        if not self.metrics:
            self.note = "GPU 硬件计数器已关闭"
            return
        native_error = None
        if not self.stopped.is_set() and self._supports_kgsl():
            if self.stopped.is_set():
                return
            if self._run_kgsl(interval, emit):
                if self.on_kgsl_restart is not None and not self.stopped.is_set():
                    self._recover_kgsl(interval, emit)
                return
            native_error = self.note
        try:
            with ExitStack() as stack:
                if self.stopped.is_set():
                    return
                name, mapping = self._discover(stack)
                if not mapping:
                    self.note = native_error or "设备未提供匹配的 Perfetto GPU 硬件计数器"
                    return
                self.source = "perfetto"
                self.names = {item[0]: item[1] for item in mapping.values()}
                if self.stopped.is_set():
                    return
                self.note = "等待 GPU 有效采样"
                # Match the device's boot clock to the desktop session timeline.
                offset = self._clock_offset()
                if self.stopped.is_set():
                    return
                config = _trace_config(name, mapping)
                # Android mksh redirects stdin of a background here-doc to /dev/null.
                script = "echo '%s' | perfetto --txt -c - -o - 2>/dev/null &" % config
                proc = stack.enter_context(self._controlled(script, stream=True))
                active = False
                zeros = 0
                batch = {}
                last_t = None
                for t, values in trace_samples(self._chunks(proc), mapping):
                    if self.stopped.is_set():
                        return
                    if not active and not any(values.values()):
                        zeros += 1
                        if zeros == 6 or zeros % 20 == 0:
                            if self._kgsl_denied():
                                self.note = self._denial_note()
                                return
                            self.note = "驱动仅返回全零，等待有效计数（设备空闲或计数器受限）"
                        continue
                    active = True
                    self.note = ""
                    for key, value in values.items():
                        batch.setdefault(key, []).append(value)
                    if last_t is None or t - last_t >= 1000 * interval() - 5:
                        emit(t + offset, {k: sum(v) / len(v) for k, v in batch.items()})
                        batch.clear()
                        last_t = t
                if not self.stopped.is_set():
                    # Some producers stop before the sixth zero packet. Check our
                    # producer while it is still alive and its PID can be verified.
                    self.note = (self._denial_note() if not active and self._kgsl_denied()
                                 else "Perfetto GPU 数据流已结束")
        except (OSError, ValueError, EOFError, IndexError, TypeError, AttributeError,
                subprocess.SubprocessError):
            if not self.stopped.is_set():
                self.note = native_error or "设备未开放 GPU 计数器或 Perfetto 连接失败"
