"""Non-interactive Android counter check using our own offscreen draws.

Build in a temporary directory and use shell permissions only. On A730 the
native service attempts to enable perfcounter for the sampling session.
"""

import argparse
import hashlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
from itertools import islice
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
import tempfile
import time
import uuid

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS.parent / "src"))
import gpu_counters as gpu
from MobilePerfMonitor import default_adb, parse_gpu_output


def build(ndk, out, arm32, grid=0):
    host = {"win32": "windows-x86_64", "linux": "linux-x86_64", "darwin": "darwin-x86_64"}[sys.platform]
    suffix = ".exe" if sys.platform == "win32" else ""
    clang = ndk / "toolchains/llvm/prebuilt" / host / "bin" / ("clang" + suffix)
    glslc = ndk / "shader-tools" / host / ("glslc" + suffix)
    defines = ["-DMPM_GRID=%d" % grid] if grid else []
    for stage in ("vert", "frag"):
        src = TOOLS / ("gpu_workload." + stage)
        subprocess.run([str(glslc), *defines, "-mfmt=c", str(src), "-o", str(out / (src.name + ".inc"))],
                       check=True)
    programs = {}
    targets = {"arm64": "aarch64-linux-android28"}
    if arm32:
        targets["armv7"] = "armv7a-linux-androideabi28"
    for abi, target in targets.items():
        for code, libs in (("gpu_extensions", ["-lEGL", "-lGLESv2", "-lvulkan"]),
                           ("kgsl_probe", []), ("gpu_workload", ["-lvulkan"])):
            if code == "gpu_workload" and abi != "arm64":
                continue
            key = code + "-" + abi
            programs[key] = out / key
            subprocess.run([str(clang), "--target=" + target, "-std=gnu11", "-O2", "-Wall", "-Wextra",
                            "-s", *defines, "-I", str(out), str(TOOLS / (code + ".c")), *libs, "-o", str(programs[key])],
                           check=True)
    return programs


@contextmanager
def temporary_program(monitor, path):
    remote = "/data/local/tmp/mpm-check-" + uuid.uuid4().hex
    try:
        monitor._call("push", str(path), remote)
        monitor._call("shell", "chmod", "700", remote)
        yield remote
    finally:
        monitor._call("shell", "rm", "-f", remote)


def run_program(monitor, remote, *args):
    result = subprocess.run(monitor.adb + ["shell", remote] + list(args), timeout=12,
                            capture_output=True, creationflags=gpu.NO_WINDOW)
    return {"exit": result.returncode,
            "text": (result.stdout + result.stderr).decode("utf-8", "replace").replace("\r", "").strip()}


def require_idle(monitor):
    state = monitor._call("exec-out", "perfetto --query 2>/dev/null")
    if not gpu.tracing_idle(state):
        raise RuntimeError("设备已有跟踪会话或无法确认状态，本次测试停止")


def draw_windows(output):
    windows = []
    for line in output["text"].splitlines():
        if line.startswith("boot_s="):
            fields = dict(part.split("=", 1) for part in line.split())
            windows.append({k: float(v) if k.endswith("_s") else int(v) for k, v in fields.items()})
    return windows


def summarize(samples, mapping, windows, denied):
    """Accept only timestamped packets from the actual drawing interval."""
    if not windows:
        raise RuntimeError("离屏渲染没有完成，无法验证计数器")
    start = (windows[0]["boot_s"] - windows[0]["window_s"]) * 1000
    stop = windows[-1]["boot_s"] * 1000
    overlap = [values for t, values in samples if start <= t <= stop]
    metrics = {}
    for cid, (key, name) in mapping.items():
        numbers = [row[key] for row in overlap if key in row]
        metrics[key] = {"id": cid, "name": name, "samples": len(numbers),
                        "nonzero": sum(x > 0 for x in numbers),
                        "min": min(numbers, default=None), "max": max(numbers, default=None)}
    return {"kgsl_eperm": denied, "draws": sum(w["draws"] for w in windows),
            "packets_during_draws": len(overlap), "metrics": metrics}


def trial(adb, serial, workload, selected=None):
    monitor = gpu.GpuCounters(adb, serial)
    require_idle(monitor)
    with ExitStack() as stack:
        name, ids = monitor._discover(stack)
        if not ids:
            raise RuntimeError("没有匹配的 GPU 计数器")
        ids = {cid: entry for cid, entry in ids.items() if not selected or entry[0] == selected}
        if not ids:
            raise RuntimeError("该指标在重新注册后未出现")
        with ThreadPoolExecutor(2) as pool:
            # No Vulkan statistics queries while testing system-wide hardware access.
            render = pool.submit(run_program, monitor, workload, "4", "draw", "4")
            time.sleep(0.5)
            busy = pool.submit(monitor._call, "exec-out",
                               "sleep 1; cat /sys/class/kgsl/kgsl-3d0/gpubusy 2>/dev/null || true")
            samples = monitor._trial(name, ids)
            if samples is None:
                raise RuntimeError("跟踪已被占用，跳过试读")
            denied = monitor._kgsl_denied()
            rendered = render.result()
            if rendered["exit"]:
                raise RuntimeError(rendered["text"] or "离屏渲染失败")
            report = summarize(samples, ids, draw_windows(rendered), denied)
            raw = busy.result().decode("ascii", "replace").strip()
            _, usage = parse_gpu_output("/sys/class/kgsl/kgsl-3d0/gpubusy=" + raw)
            report.update(source=name, gpu_busy_pct=usage)
            return report


def native_trial(monitor, workload, mode):
    """Exercise the shipped service with device-clock boundaries and no active trace."""
    require_idle(monitor)
    layers = 4 if mode == "draw" else 1
    error = None
    rows = []
    with ThreadPoolExecutor(1) as pool:
        render = pool.submit(run_program, monitor, workload, "3", mode, str(layers))
        # Put even the first READ inside the workload. Independently bracket
        # a failed attempt using the same device boot clock as the renderer.
        time.sleep(0.5)
        before = float(monitor._call("exec-out", "cat /proc/uptime").split()[0])
        try:
            with monitor._kgsl_service() as samples:
                for stamp, values in islice(gpu.kgsl.windows(samples, lambda: 0.5), 12):
                    rows.append((stamp, values))
                    if render.done():
                        break
        except gpu.kgsl.ServiceError as exc:
            after = float(monitor._call("exec-out", "cat /proc/uptime").split()[0])
            error = {"stage": exc.args[0], "errno": exc.args[1], "attempt_boot_s": [before, after]}
        result = render.result()
    windows = draw_windows(result)
    if result["exit"] or not windows:
        raise RuntimeError(result["text"] or "离屏渲染没有完成")
    start = (windows[0]["boot_s"] - windows[0]["window_s"]) * 1000
    stop = windows[-1]["boot_s"] * 1000
    # Check the whole interval, including its baseline, not just the end.
    inside = [row for (t0, _), (t1, row) in zip(rows, rows[1:]) if start <= t0 < t1 <= stop]
    if error:
        error["during_draws"] = start <= before * 1000 <= after * 1000 <= stop
    elif not inside:
        raise RuntimeError("负载期间没有完整的 KGSL 采样窗口")
    rates = {}
    for key in gpu.METRICS:
        values = [row[key] for row in inside if key in row]
        rates[key] = {"n": len(values), "median": median(values) if values else None}
    draws = sum(win["draws"] for win in windows)
    side = 512 if mode == "draw" else 2048
    return {"mode": mode, "draws": draws, "layers": layers, "side": side,
            "draw_boot_s": [start / 1000, stop / 1000], "error": error,
            "startup": monitor.kgsl_startup, "kgsl_eperm": bool(error and
                error["stage"] == "read" and error["errno"] == 1),
            "duration_s": (stop - start) / 1000, "samples": inside, "metrics": rates}


def geometry_trial(monitor, workload, grid, layers):
    """Bracket every submission, including the first and last partial windows."""
    require_idle(monitor)
    rows = []
    with monitor._kgsl_service() as samples, ThreadPoolExecutor(1) as pool:
        rows.append(next(samples))
        if "input_prims" not in rows[0][1]:
            raise RuntimeError("驱动未提供 TSE 输入图元事件")
        render = pool.submit(run_program, monitor, workload, "3", "draw", str(layers))
        for stamp, raw in islice(samples, 48):
            rows.append((stamp, raw))
            if render.done():
                result = render.result()
                draws = draw_windows(result)
                if result["exit"] or not draws:
                    raise RuntimeError(result["text"] or "离屏绘制失败")
                # ADB may deliver several already queued samples at once.
                if stamp / 1e9 > draws[-1]["boot_s"]:
                    break
        else:
            raise RuntimeError("未读到覆盖完整绘制时段的快照")
    counts = [(t, raw["input_prims"]) for t, raw in rows]
    if (counts[0][0] / 1e9 > draws[0]["boot_s"] - draws[0]["window_s"] or
            any(not 0 < t1 - t0 <= 2e9 or not 0 <= b - a < 2**48
                for (t0, a), (t1, b) in zip(counts, counts[1:]))):
        raise RuntimeError("采集间断或计数器发生复位")
    submitted = sum(w["draws"] for w in draws) * grid * grid * 2 * layers
    measured = counts[-1][1] - counts[0][1]
    return dict(grid=grid, layers=layers, submitted=submitted, measured=measured,
                difference=measured - submitted, counts=counts, draws=draws,
                startup=monitor.kgsl_startup)


def verify(adb, serial, ndk, individual, native=False, geometry=False):
    native = native or geometry
    monitor = gpu.GpuCounters(adb, serial)
    require_idle(monitor)
    props = monitor._call("exec-out", "getprop ro.product.model; getprop ro.build.version.incremental; "
                          "getprop ro.product.cpu.abilist; cat /sys/class/kgsl/kgsl-3d0/gpu_model")
    model, build_id, abis, chip = props.decode().strip().splitlines()
    if "arm64-v8a" not in abis or "adreno" not in chip.lower():
        raise RuntimeError("该试验只适用于 ARM64 Adreno 设备")
    report = {"model": model, "build": build_id, "gpu": chip, "programs": {}, "trials": {}}
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        if native and not monitor._supports_kgsl():
            raise RuntimeError("KGSL 试验当前仅支持 ARM64 Adreno 650 和 730")
        grid = 128 if geometry else 0
        files = build(ndk, Path(tmp), not native and "armeabi-v7a" in abis, grid)
        if native:
            for path in (gpu.ANDROID_ASSETS / "mpm-kgsl-arm64", files["gpu_workload-arm64"]):
                report["programs"][path.name] = {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            workload = stack.enter_context(temporary_program(monitor, files["gpu_workload-arm64"]))
            if geometry:
                for layers in (1, 4, 8):
                    keys = None if layers == 4 else [gpu.kgsl.POLYGON_RATE]
                    monitor = gpu.GpuCounters(adb, serial, metrics=keys)
                    trial_data = geometry_trial(monitor, workload, grid, layers)
                    report["trials"][str(layers)] = trial_data
                    print(layers, "submitted", trial_data["submitted"], "measured", trial_data["measured"])
                report["source"] = monitor.source
                return report
            for mode in ("draw", "texture", "color", "compressed"):
                result = native_trial(monitor, workload, mode)
                report["trials"][mode] = result
                for key in ("perfcounter", "perfcounter_restore"):
                    if key in result["startup"]:
                        print(key, result["startup"][key], flush=True)
                print(mode, result["metrics"], flush=True)
                if result["error"]:
                    print("KGSL", result["error"], flush=True)
                    break
            report["source"] = monitor.source
            return report
        programs = {k: stack.enter_context(temporary_program(monitor, v)) for k, v in files.items()}
        workload = programs.pop("gpu_workload-arm64")
        for key, path in programs.items():
            result = run_program(monitor, path)
            report["programs"][key] = result
            print(key, result["exit"], result["text"], flush=True)
        report["own_vulkan_queries"] = {}
        for layers in ("1", "4"):
            result = run_program(monitor, workload, "2", "stats", layers)
            report["own_vulkan_queries"][layers] = result
            print("Vulkan layers", layers, draw_windows(result)[:1], flush=True)
        combined = trial(adb, serial, workload)
        report["trials"]["all"] = combined
        print("all", json.dumps(combined, ensure_ascii=False), flush=True)
        if individual:
            for key in combined["metrics"]:
                result = trial(adb, serial, workload, key)
                report["trials"][key] = result
                print(key, json.dumps(result, ensure_ascii=False), flush=True)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="在 ARM64 Adreno 手机上用离屏绘制验证 GPU 计数器")
    parser.add_argument("--adb", default=default_adb())
    parser.add_argument("--serial", required=True)
    parser.add_argument("--ndk", type=Path, default=os.environ.get("ANDROID_NDK_HOME"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--individual", action="store_true", help="全部计数器一起测试后分别单独读取")
    mode.add_argument("--kgsl", action="store_true", help="用内置 KGSL 服务验证着色和三种带宽负载")
    mode.add_argument("--geometry", action="store_true", help="对比三档已知提交量与整机裁剪前图元增量")
    parser.add_argument("--report", type=Path, help="另存诊断 JSON，不覆盖现有文件")
    args = parser.parse_args()
    if not args.ndk:
        parser.error("请设置 ANDROID_NDK_HOME 或指定 --ndk")
    if args.report and args.report.exists():
        parser.error("报告文件已存在")
    try:
        data = verify(args.adb, args.serial, args.ndk, args.individual,
                      native=args.kgsl, geometry=args.geometry)
        if args.report:
            with args.report.open("x", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
        if args.kgsl and any(trial.get("error") for trial in data["trials"].values()):
            parser.exit(1, "KGSL 服务未完成验证，已停止后续负载。\n")
    except (OSError, RuntimeError, EOFError, gpu.kgsl.ServiceError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, str(exc) + "\n")
