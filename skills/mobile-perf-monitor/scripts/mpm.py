"""Explicit, bounded command line for the Mobile Perf Monitor skill."""
import argparse
import json
import os
from pathlib import Path
import sys

FOCUS = ("overview", "frames", "power", "cpu", "gpu", "memory", "thermal", "network", "all")


def application(root=None):
    # Resolve code from the skill's own checkout or a trusted installation,
    # never from a recording folder or from the calling project's imports.
    here = Path(__file__).resolve()
    selected = root or os.getenv("MPM_HOME")
    candidates = [Path(selected)] if selected else [here.parents[3], Path("D:/Codes/MobilePerfMonitor")]
    for folder in candidates:
        src = folder.expanduser().resolve() / "src"
        if (src / "MobilePerfMonitor.py").is_file() and (src / "android_sampler.py").is_file():
            sys.path.insert(0, str(src))
            import MobilePerfMonitor as app
            return app
    raise ValueError("找不到 MobilePerfMonitor 源码。用 --root 指定包含 src 的项目根目录，或设置 MPM_HOME。")


def session_dir(app, directory):
    if directory:
        return Path(directory).expanduser().resolve()
    return Path(app.session_directory(app.load_config()))


def recent(app, directory, limit):
    folder = session_dir(app, directory)
    paths = sorted((p for p in folder.glob("*.json") if p.is_file()),
                   key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
    rows = []
    for path in paths:
        try:
            meta, series = app.load_session(str(path))
            if not any(isinstance(v, list) and v for k, v in series.items()
                       if k not in ("annotations", "interval_marks", "tags")):
                continue
            rows.append(dict(path=str(path), app=meta.get("pkg"), source=meta.get("source"),
                             started=meta.get("started_at"), frame_samples=len(series.get("frame_ms", [])),
                             fps_samples=len(series.get("fps", [])), power_samples=len(series.get("power", []))))
        except (OSError, ValueError, TypeError, app.ToolError):
            continue
        if len(rows) == limit:
            break
    if not rows:
        raise ValueError("没有找到可分析的 JSON 会话。请指定文件或 --sessions 目录。查找位置 %s" % folder)
    return rows


def parser():
    parser = argparse.ArgumentParser(description="MobilePerfMonitor 本地采集与分析。输出紧凑 JSON。")
    parser.add_argument("--root", help="MobilePerfMonitor 源码根目录")
    sub = parser.add_subparsers(dest="command", required=True)
    ls = sub.add_parser("list", help="最近的有效 JSON 录制")
    ls.add_argument("--limit", type=int, default=5)
    ls.add_argument("--sessions")
    for name, desc in (("summary", "分析单份录制"), ("compare", "对照基线与目标录制")):
        cmd = sub.add_parser(name, help=desc)
        cmd.add_argument("file", help="会话 JSON、导出 CSV 或 latest")
        if name == "compare":
            cmd.add_argument("other", help="目标文件或 latest")
            cmd.add_argument("--other-range", type=float, nargs=2, metavar=("START", "END"))
        else:
            cmd.add_argument("--seconds-out", help="另存逐秒明细 CSV，要求有逐帧记录，拒绝覆盖")
        cmd.add_argument("--sessions", help="latest 使用的目录")
        cmd.add_argument("--range", type=float, nargs=2, metavar=("START", "END"),
                         help="相对录制起点的区间，单位秒，左闭右开")
        cmd.add_argument("--focus", choices=FOCUS, default="overview")
        cmd.add_argument("--top", type=int, default=3, help="慢帧、低 FPS 窗口和线程的最大条数，0 到 10")
        cmd.add_argument("--marks", action="store_true", help="显示最多 12 个区间或标注")
    for name, desc in (("devices", "查看已连接设备"), ("record", "对指定设备做限时采集")):
        cmd = sub.add_parser(name, help=desc)
        cmd.add_argument("--platform", choices=("android", "ios"), default="android")
        cmd.add_argument("--adb", help="指定已有 ADB 路径")
        if name == "record":
            cmd.add_argument("--serial", required=True, help="ADB 设备地址或 iOS UDID")
            cmd.add_argument("--device-id", help="核验 Android 无线地址实际对应的硬件序列号")
            cmd.add_argument("--pkg", required=True, help="前台应用包名或 Bundle ID")
            cmd.add_argument("--seconds", type=int, required=True)
            cmd.add_argument("--interval", type=float, choices=(0.5, 1, 2, 5), default=1)
            cmd.add_argument("--preset", choices=("common", "power", "gpu", "detail"), default="common")
            cmd.add_argument("--timestats", action="store_true", help="明确允许 Android 聚合采集替代逐帧模式")
            cmd.add_argument("--out", help="新会话 JSON，不会覆盖现有文件")
    return parser


def dispatch(app, args):
    if args.command == "list":
        if not 1 <= args.limit <= 30:
            raise ValueError("--limit 应为 1 到 30")
        return recent(app, args.sessions, args.limit)
    if args.command in ("record", "devices"):
        import mpm_capture
        return mpm_capture.run(app, args)
    import mpm_analysis
    if not 0 <= args.top <= 10:
        raise ValueError("--top 应为 0 到 10")
    latest = None

    def analyze(path, window):
        nonlocal latest
        if path == "latest":
            if not latest:
                latest = recent(app, args.sessions, 1)[0]["path"]
            path = latest
        return mpm_analysis.analyze(app, Path(path).expanduser(), args, window)

    base = analyze(args.file, args.range)
    if args.command == "summary":
        return base
    other = analyze(args.other, args.other_range or args.range)
    return mpm_analysis.compare(base, other)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        app = application(args.root)
        try:
            result = dispatch(app, args)
        except app.ToolError as exc:
            raise ValueError(str(exc)) from exc
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
        return 0
    except (ValueError, OSError, ImportError, TypeError, IndexError, KeyError) as exc:
        print(json.dumps({"error": str(exc)[:300]}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    sys.exit(main())
