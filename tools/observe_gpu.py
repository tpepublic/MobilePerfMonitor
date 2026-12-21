"""Compare Android GPU profiling state without starting a producer or trace."""

import argparse
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from MobilePerfMonitor import ToolError, adb_shell, default_adb, resolve_serial


# Filter on the phone. Do not return unrelated paths, process maps or log messages.
# Avoid gpubusy reads here because the kernel can reset its window on read.
OBSERVE = r"""
p=/sys/class/kgsl/kgsl-3d0/perfcounter
value=$(cat "$p" 2>/dev/null)
case "$value" in 0|1) ;; *) value=unknown ;; esac
if [ -w "$p" ]; then writable=yes; else writable=no; fi
echo "KGSL perfcounter=$value writable=$writable"
perfetto --query 2>/dev/null | awk '
    /^Tracing sessions:/ {sessions=$3}
    /^gpu\.counters([.a-zA-Z0-9_-]+)?[[:space:]]/ {names=names " " $1}
    END {print "Perfetto sessions=" (sessions=="" ? "unknown" : sessions) \
               " registered=" (names=="" ? "none-visible" : names)}'
for name in PerfDogServer PerfDogServerExt gpu_counter_producer; do
    for pid in $(pidof "$name" 2>/dev/null); do
        libs=$(awk '/\/(libgpudataproducer|libgsl|libQualcommProfiler(Api|Core)|libq3dtools_adreno|vulkan\.adreno|libGLESv2_adreno)\.so$/ {
            n=split($NF,path,"/"); if (!seen[path[n]]++) print path[n]
        }' "/proc/$pid/maps" 2>/dev/null) || libs=unknown
        fds=$(ls -l "/proc/$pid/fd" 2>/dev/null) || fds=unknown
        case "$fds" in *"/dev/kgsl-3d0"*) device=yes ;; unknown) device=unknown ;; *) device=no ;; esac
        echo "$name kgsl_fd=$device libs=${libs:-none-visible}"
    done
done
true
"""


def observe(adb, serial, seconds):
    start = time.monotonic()
    last = None
    while True:
        state = adb_shell(adb, serial, [OBSERVE], timeout=8).strip()
        elapsed = time.monotonic() - start
        if state != last:
            print("[+%.1fs]\n%s" % (elapsed, state), flush=True)
            last = state
        if elapsed >= seconds:
            return
        time.sleep(min(2, seconds - elapsed))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="只读对比 GPU 采集状态，不启动 PerfDog 或 Perfetto 跟踪")
    ap.add_argument("--adb", default=default_adb())
    ap.add_argument("--serial", help="ADB 设备序列号")
    ap.add_argument("--seconds", type=int, default=0, help="观察时长，默认只读一次，期间只打印变化")
    args = ap.parse_args()
    try:
        observe(args.adb, resolve_serial(args.adb, args.serial), args.seconds)
    except (ToolError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
