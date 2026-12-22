"""Only imported by devices and record. Collect an already-running app."""
from datetime import datetime
import json
from pathlib import Path
import re
import time


def devices(app, args):
    if args.platform == "ios":
        return [{"serial": row["udid"], "connection": row.get("connection_type"),
                 "name": row.get("name")} for row in app.list_ios_devices()]
    adb = args.adb or app.default_adb()
    result = []
    for serial, state in app.adb_device_states(adb).items():
        row = {"serial": serial, "state": state}
        if state == "device" and ":" in serial:
            row["device_id"] = app.adb_device_id(adb, serial)
        result.append(row)
    return result


def make_hub(app, args):
    if args.platform == "ios":
        if args.preset != "common" or args.timestats or args.adb or args.device_id:
            raise ValueError("iOS 使用独立采集通道，不接受 Android 档位、ADB 或 TimeStats 选项。")
        tool = app.available_ios_modern_tool()
        if not tool:
            raise ValueError("请先准备 MobilePerfMonitorIOS 组件。")
        if not any(d["serial"] == args.serial for d in devices(app, args)):
            raise ValueError("指定的 iOS 设备未连接或未信任。")
        pid = app.run_ios_modern(("developer", "dvt", "process-id-for-bundle-id", args.pkg),
                                 args.serial, timeout=25, tool=tool)
        match = re.search(r"\b[1-9][0-9]*\b", pid)
        if not match:
            raise ValueError("未找到 iOS 目标进程。请先打开目标应用。")
        return app.IOSCollectorHub(args.pkg, args.interval, args.seconds, args.serial,
                                   modern_tool=tool, process_id=match.group())
    adb, serial = args.adb or app.default_adb(), args.serial
    if serial not in app.get_devices(adb):
        raise ValueError("所选设备没有在线或未授权。运行 devices 核对 ADB 地址。")
    if args.device_id and app.adb_device_id(adb, serial) != args.device_id:
        raise ValueError("所选 ADB 地址对应的设备身份不匹配，未开始采集。")
    if not app.app_is_foreground(adb, serial, args.pkg):
        raise ValueError("无法确认目标应用在前台。请检查包名并打开游戏。")
    if args.timestats:
        layer, source = "", "timestats"
    else:
        layer, _ = app.pick_layer(adb, serial, args.pkg)
        _, samples = app.fetch_latency(adb, serial, layer)
        if len(app.present_times(samples)) < 2:
            raise ValueError("没有可读的逐帧时间戳。检查前台渲染场景，或明确选择 --timestats。")
        source = "latency"
    sampler = app.android_sampler
    keys = {"power": sampler.POWER_PRESET, "common": sampler.COMMON_PRESET,
            "gpu": sampler.COMMON_PRESET | set(app.gpu_counters.METRICS),
            "detail": sampler.COMMON_PRESET | sampler.BASE}[args.preset]
    hub = app.CollectorHub(source, layer, args.pkg, args.interval, args.seconds, adb, serial)
    hub.set_charts(keys)
    return hub


def collect(hub, seconds):
    interrupted = False
    started = time.monotonic()
    warnings = []
    try:
        hub.start()
        while hub.running:
            left = seconds - (time.monotonic() - started)
            if left <= 0:
                break
            time.sleep(min(0.25, left))
    except KeyboardInterrupt:
        interrupted = True
    finally:
        hub.stop()
        elapsed = round(time.monotonic() - started, 2)
        if not hub._join_gpu_counters():
            warnings.append("GPU 采集线程未及时退出，需核对手机端服务状态。")
        until = time.monotonic() + 8
        for name in ("_thread", "_aux_thread", "_memory_thread", "_network_thread",
                     "_ios_battery_thread", "_ios_system_thread", "_ios_network_thread"):
            thread = getattr(hub, name, None)
            if thread and thread.is_alive():
                thread.join(max(0, until - time.monotonic()))
                if thread.is_alive():
                    warnings.append(name + " 未及时退出。")
    snap = hub.snapshot(all_data=True)
    for k in ("error", "warning", "gpu_counter_note"):
        if snap.get(k):
            warnings.append(str(snap[k])[:180])
    if interrupted:
        warnings.append("采集被中断。")
    if not any(snap["series"].values()):
        raise ValueError("没有有效样本，未保存空录制。" + " ".join(warnings))
    if not snap["series"].get("fps"):
        warnings.append("未收到完整 FPS 窗口。")
    return snap, elapsed, warnings


def run(app, args):
    if args.command == "devices":
        return devices(app, args)
    if args.seconds <= 0:
        raise ValueError("--seconds 必须为正数。")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", args.pkg):
        raise ValueError("包名或 Bundle ID 格式无效。")
    if args.out:
        path = Path(args.out).expanduser().absolute()
    else:
        folder = Path(app.session_directory(app.load_config()))
        path = folder / app.default_session_path(args.pkg, "")
    if path.suffix.lower() != ".json" or path.exists() or path.is_symlink():
        raise ValueError("--out 需要一个尚不存在的 .json 路径。")
    hub = make_hub(app, args)
    path.parent.mkdir(exist_ok=True, parents=True)
    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    snap, elapsed, warnings = collect(hub, args.seconds)
    meta = dict(snap["meta"], device=args.serial, source=hub.source,
                started_at=started, preset=args.preset, capture_warnings=warnings)
    for k in ("frame_column", "chip", "gpu_available", "gpu_freq_available", "gpu_usage_available",
              "app_process_available", "app_memory_available", "network_available", "power_note",
              "gpu_counter_names", "gpu_counter_note", "gpu_counter_source", "kgsl_startup",
              "gpu_breaks", "sample_breaks"):
        if snap.get(k) is not None:
            meta[k] = snap[k]
    names = {"t": "t_ms", "ft": "frame_ms", "fps_t": "fps_ts_ms"}
    series = {names.get(k, k): v for k, v in snap["series"].items()}
    encoded = json.dumps({"version": 2, "meta": meta, "series": series}, ensure_ascii=False, allow_nan=False)
    with path.open("x", encoding="utf8") as stream:
        stream.write(encoded)
    return {"saved": str(path), "source": hub.source, "elapsed_s": elapsed,
            "fps_samples": len(series.get("fps", [])), "power_samples": len(series.get("power", [])),
            "gpu_counters_with_data": sum(bool(series.get(k)) for k in app.gpu_counters.METRICS),
            "warnings": warnings}
