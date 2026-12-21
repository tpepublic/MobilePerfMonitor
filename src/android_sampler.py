"""Android chart dependencies and the read-only system mode of the ARM64 service."""
from contextlib import ExitStack
import math
import re
import statistics
import threading
import time
import uuid

if __package__:
    from . import gpu_counters
else:
    import gpu_counters


BASE = frozenset("""
fps power voltage current battery_level cpu_freq cpu_limits cpu_usage cpu_core
app_cpu thread_cpu gpu_freq gpu_usage temperature thermal_status brightness
refresh_rate network memory memory_detail vss
""".split())
BATTERY = frozenset(("power", "current", "voltage", "battery_level", "temperature"))
CPU = frozenset(("cpu_usage", "cpu_core", "app_cpu", "thread_cpu"))
APP = frozenset(("thread_cpu", "app_cpu"))
MEMORY = frozenset(("memory", "memory_detail", "vss"))
STATUS = frozenset(("thermal_status", "brightness", "refresh_rate"))
DEVICE = BATTERY | CPU | {"cpu_freq", "cpu_limits", "gpu_freq", "gpu_usage"}
POWER_PRESET = frozenset(("fps", "power", "current", "voltage", "energy_mj_per_frame"))
COMMON_PRESET = POWER_PRESET | {"cpu_usage", "app_cpu", "gpu_usage", "gpu_freq",
                                "temperature", "memory", "app_cpu_ms_per_frame",
                                "gpu_busy_ms_per_frame"}


def required(selected, frame_metrics):
    """Keep hidden sources alive exactly while a derived chart needs them."""
    needs = set(selected & BASE)
    for name in selected.intersection(frame_metrics):
        needs.update(("fps", frame_metrics[name][3]))
    return frozenset(needs)


def fields(needs):
    # Keep this list in sync with tools/system_sampler.h.
    flags = {"cpu_freq": "F", "cpu_core": "K", "cpu_limits": "L", "app_cpu": "A",
             "thread_cpu": "T", "gpu_freq": "G", "gpu_usage": "U", "temperature": "H"}
    result = "".join(v for k, v in flags.items() if k in needs)
    if needs & CPU and "K" not in result:
        result += "S"
    return result


class DeviceClock:
    """Share one BOOTTIME -> desktop epoch map across a recording.

    SurfaceFlinger uses MONOTONIC, excluding suspend. Only the difference
    from BOOTTIME needs to be refreshed on resume. Use wall time once to
    select a second boundary, never for measuring a phone interval.
    """
    def __init__(self, phase_ms=0):
        self.phase_ms = phase_ms % 1000
        self.ready = threading.Event()
        self._lock = threading.Lock()
        self.offset = self.origin_ns = self._suspend_ns = None
        self.generation = 0

    @staticmethod
    def decode(line):
        ns = tuple(map(int, line.split()))
        if len(ns) != 7:
            raise ValueError("invalid sampling clock")
        boot, mono, wall, gpu, thermal, power, end = ns
        if not (0 < mono <= boot + 1000000 and wall > 0 and
                boot <= gpu <= thermal <= power <= end <= boot + 10000000000):
            raise ValueError("inconsistent sampling timestamps")
        return ns

    def calibrate(self, exchanges):
        # Exclude startup and remote processing. Freeze the best round trip
        # rather than shifting previously mapped frames as Wi-Fi jitters.
        choices = []
        for start, end, ns in exchanges:
            delay = end - start - (ns[-1] - ns[0]) / 1e6
            if -1 <= delay < 1000:
                choices.append((max(0, delay), start, ns))
        if not choices:
            raise ValueError("no valid clock exchange")
        delay, start, ns = min(choices)
        boot, mono, wall = ns[:3]
        with self._lock:
            if self.offset is None:
                self.origin_ns = boot - (wall - round(self.phase_ms * 1e6)) % 1000000000
                self._suspend_ns = boot - mono
                self.rtt_ms = delay
                self.phone_minus_pc_ms = wall / 1e6 - start - delay / 2
                self.offset = start + delay / 2 - boot / 1e6
                self._pc_base = time.time() * 1000 - time.perf_counter() * 1000
                self.ready.set()
        self.observe(ns)

    def observe(self, ns):
        delta = ns[0] - ns[1]
        if self.offset is not None and abs(delta - self._suspend_ns) > 5000000:
            self._suspend_ns = delta
            self.generation += 1

    @property
    def frame_offset(self):
        if self.offset is not None:
            return self.offset + self._suspend_ns / 1e6

    @property
    def origin(self):
        if self.offset is not None:
            return self.offset + self.origin_ns / 1e6

    def boundary(self, stamp):
        return self.origin + math.ceil((stamp - self.origin) / 1000) * 1000

    def now(self):
        return (self._pc_base + time.perf_counter() * 1000 if self.ready.is_set()
                else time.time() * 1000)

    def metadata(self):
        if self.offset is not None:
            return dict(source="android_boottime", epoch_offset_ms=self.offset,
                        origin_ms=self.origin, rtt_ms=self.rtt_ms, phone_minus_pc_ms=self.phone_minus_pc_ms,
                        suspend_ms=self._suspend_ns / 1e6, resume_count=self.generation)


# Shell builtins in an existing request, no extra process or ADB round trip.
UPTIME = 'read mpm_u mpm_rest < /proc/uptime && echo MPM_BOOT=$mpm_u; '


def shell_time(text, clock, sent, received):
    marker = re.search(r"(?m)^MPM_BOOT=([0-9]+[.][0-9]+)\s*$", text)
    if marker and clock.offset is not None:
        stamp = clock.offset + float(marker[1]) * 1000
        if sent - 100 <= stamp <= received + 100:
            return stamp
    return (sent + received) / 2


class SystemSession:
    """One bounded request at a time, using the same ADB transport as GPU counters."""

    def __init__(self, adb, serial):
        self.transport = gpu_counters.GpuCounters(adb, serial, metrics=())
        self.stack = ExitStack()
        self.process = None
        self.chunks = None
        self.clock = DeviceClock()
        self.period = 1.0
        self.next_request = self._target = self._step = None
        self._native = False
        self._power_costs = []

    def _open(self):
        client = self.transport
        remote = "/data/local/tmp/mpm-system-" + uuid.uuid4().hex
        binary = gpu_counters.ANDROID_ASSETS / "mpm-kgsl-arm64"
        try:
            client._call("push", str(binary), remote)
            command = "chmod 700 {0} && exec {0} --system".format(remote)
            self.process = self.stack.enter_context(client._process(command, True))
            self.chunks = client._chunks(self.process)
            header = self._receive(b"\n")
            if header not in ("SYS1", "SYS2"):
                raise ValueError("unsupported system sampler")
            self._native = header == "SYS2"
        finally:
            client._call("shell", "rm", "-f", remote)
        if self._native:
            exchanges = []
            for _ in range(3):
                start = time.time() * 1000
                reply = self._exchange("C", 1, 0, 0)
                exchanges.append((start, time.time() * 1000, self.clock.decode(reply.get("clock", ""))))
            self.clock.calibrate(exchanges)

    def _schedule(self):
        # Send ahead on the existing pipe. The device waits for the absolute
        # boundary. Never burst to catch up after missed requests.
        step = round(self.period * 1e9)
        now = round((self.clock.now() - self.clock.offset) * 1e6)
        due = self._target + step if self._target is not None else None
        if (due is None or self._step != step or due < now - min(step // 2, 150000000)
                or due > now + 1100000000):
            anchor = self.clock.origin_ns
            first = min(step, 1000000000)
            due = anchor + ((now + 50000000 - anchor) // first + 1) * first
        self._target, self._step = due, step
        # Include the occasional PID refresh in the preparation lead time.
        self.next_request = time.monotonic() + (due + step - now) / 1e9 - min(.32, self.period * .4)
        return due

    def _receive(self, end):
        packet = bytearray()
        for chunk in self.chunks:
            packet.extend(chunk)
            if len(packet) > 2 * 1024 * 1024:
                raise ValueError("oversized system sample")
            if packet.endswith(end):
                return packet[:-len(end)].decode("utf-8", "replace")
        raise EOFError("system sampler stopped")

    def read(self, flags, cores, pid):
        if not re.fullmatch(r"[FSKLATGUHBIJ]+", flags):
            raise ValueError("invalid system sample")
        if self.process is None:
            self._open()
        if not self._native:
            flags = re.sub("[BIJ]", "", flags)
            return self._exchange(flags, cores, pid, 0) if flags else {}
        target = self._schedule()
        # Start the batch a little before the edge, using measured query
        # cost, never changing a reported timestamp or polling more often.
        current = "I" in flags or "J" in flags
        if not current:
            self._power_costs.clear()
        advance = int(statistics.median(self._power_costs)) if self._power_costs else 0
        result = self._exchange(flags, cores, pid, target - advance)
        ns = self.clock.decode(result.pop("clock", ""))
        self.clock.observe(ns)
        result["times"] = {key: self.clock.offset + ns[i] / 1e6 for key, i in
                           (("cpu", 0), ("gpu", 3), ("thermal", 4), ("power", 5))}
        result["times"]["target"] = self.clock.offset + target / 1e6
        if "battery_error" in result:
            result.pop("battery", None)
        elif current and "battery" in result:
            self._power_costs = self._power_costs[-4:] + [min(40000000, ns[5] - ns[0])]
        return result

    def _exchange(self, flags, cores, pid, target):
        suffix = " %d" % target if target else ""
        data = ("%s %d %d%s\n" % (flags, cores, pid or 0, suffix)).encode("ascii")
        self.process.stdin.write(data)
        self.process.stdin.flush()
        packet = self._receive(b"@end\n")
        result = {}
        # A thread comm can contain '@'. Only a marker at column zero
        # delimits a section. Never parse a partial or ambiguous response.
        for section in re.split(r"(?m)^@", packet):
            if section:
                key, separator, body = section.partition("\n")
                if (not separator or key in result or
                        key not in ("cpu", "limits", "gpu", "thermal", "app",
                                    "clock", "battery", "battery_error")):
                    raise ValueError("invalid system response")
                result[key] = body
        return result

    def close(self):
        self.transport.stopped.set()
        self.stack.close()
