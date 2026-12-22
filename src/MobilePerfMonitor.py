#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MobilePerfMonitor.py —— MobilePerfMonitor Android 性能采集工具（无侵入）

原理：通过 adb + 系统接口读取 SurfaceFlinger 数据。
latency 有权限时使用逐帧上屏时间戳；否则用 timestats 聚合 FPS。
各机型可用性不同，不能直接等同 PerfDog 的所有指标口径。

三种数据源（按 shipping/release 版本可用性自动选择）：
  timestats  : dumpsys SurfaceFlinger --timestats  官方为生产(release)游戏 FPS 测量设计，Android 10+，聚合统计+直方图
  latency    : dumpsys SurfaceFlinger --latency <Layer>  逐帧时间戳，实时曲线；部分新系统对非 debuggable 应用有限制（需实测）
  gfxinfo    : dumpsys gfxinfo <pkg> framestats   逐帧阶段时间戳；对非 debuggable 应用在部分版本受限

用法示例：
  python src/MobilePerfMonitor.py --diag --pkg com.game.xxx        # 数据源可用性诊断（先跑这个）
  python src/MobilePerfMonitor.py --list                            # 列出 SurfaceFlinger 全部图层
  python src/MobilePerfMonitor.py --pkg com.game.xxx --duration 60  # 自动选源采集 60 秒
  python src/MobilePerfMonitor.py --layer "SurfaceView[...]@0(BLAST)#123" --duration 30 --out metrics.csv
  python src/MobilePerfMonitor.py --source timestats --pkg com.game.xxx --duration 60
  python src/MobilePerfMonitor.py --selftest                        # 内置样例验证解析器

依赖：Python 3.7+，仅标准库；主机需有 adb，设备开启 USB 调试。
"""

import argparse
import ctypes
import csv
import ipaddress
import io
import json
import math
import os
import re
import shutil
import shlex
import socket
import traceback
import statistics
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from bisect import bisect_left, bisect_right
from collections import OrderedDict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if __package__:
    from . import android_sampler, frame_metrics, gpu_counters, gpu_feed, perfdog_gpu
else:
    import android_sampler
    import frame_metrics
    import gpu_counters
    import gpu_feed
    import perfdog_gpu

# Tkinter is part of the standard Python distribution on Windows.  It is
# imported lazily by the desktop UI below as well, so the command-line
# collector remains usable on machines without a graphical environment.

# Older settings and the helper bundled in the v1.0.0 runtime use this prefix.
LEGACY_NAME = "MyPerfdog"
DEFAULT_IOS_TOOL = os.environ.get("MOBILEPERFMONITOR_TIDEVICE",
                                  os.environ.get(LEGACY_NAME.upper() + "_TIDEVICE", "tidevice"))
IOS_DEVICE_TRANSPORT = {}  # UDID -> usbmux / mobdev2, refreshed by discovery
REFRESH_MS_DEFAULT = 16.7          # 默认 60Hz 帧预算
# Older external skill versions read this constant to label the former
# refresh-budget diagnostic. The Jank detector does not use it.
LEGACY_VSYNC_MULT = 2.0
JANK_MULT = LEGACY_VSYNC_MULT
DROP_DELTA = 8.0
SLOW_FRAME_MS = frame_metrics.SLOW_MS
SAMPLE_INTERVAL_CHOICES = (0.5, 1.0, 2.0, 5.0)


def normalize_sample_interval(value):
    """Use a bounded request period; actual timestamps remain unmodified."""
    try:
        period = float(value)
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(period):
        return 1.0
    return max(0.5, min(5.0, period))


# ---------------------------------------------------------------- 基础工具

class ToolError(RuntimeError):
    pass


PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCAL_DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.local/share"),
                              "MobilePerfMonitor")
BUILD_DIR = os.path.abspath(os.environ.get("MOBILEPERFMONITOR_BUILD_DIR") or PROJECT_DIR)


def program_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return BUILD_DIR


def tool_dirs():
    # Older release packages placed the device tools right beside the EXE.
    base = program_dir()
    return os.path.join(base, "runtime"), base, os.path.join(base, "dist")


def session_directory(cfg):
    """Resolve a portable default beside the desktop app, independent of the working directory."""
    base = program_dir()
    folder = cfg.get("data_dir") or "sessions"
    # Older builds persisted the absolute default, even when the user never chose a folder.
    old_defaults = (os.path.join(LOCAL_DATA_DIR, "dist", "sessions"),
                    os.path.join(LOCAL_DATA_DIR, "data", "sessions"),
                    os.path.join(os.path.dirname(base), "FPSMonitor", "sessions"))
    if os.path.normcase(os.path.normpath(folder)) in map(os.path.normcase, old_defaults):
        folder = "sessions"
    return os.path.normpath(os.path.join(base, folder))


def default_adb():
    for directory in tool_dirs():
        bundled = os.path.join(directory, "adb.exe")
        if os.path.isfile(bundled):
            return bundled
    return "adb"


def _log_ui_error(tag, exc):
    """UI 运行期异常落盘，便于远程诊断（不阻塞界面）。"""
    try:
        with io.open(UI_LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[%s] %s: %s\n%s\n" % (
                time.strftime("%Y-%m-%d %H:%M:%S"), tag, exc,
                "".join(traceback.format_exc())))
    except Exception:
        pass


def _run_adb(cmd, timeout):
    # adb 输出 UTF-8。Windows Python 3.7 按本地代码页解码失败时，读取线程
    # 会提前退出，communicate() 随后访问空列表，掩盖原本的解码错误。
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def run_cmd(cmd, timeout=20):
    """执行 adb 命令，返回 stdout。"""
    p = _run_adb(cmd, timeout)
    if p.returncode != 0:
        raise ToolError("cmd failed (%d): %s\n%s" % (p.returncode, " ".join(cmd), p.stderr[:500]))
    return p.stdout


def run_ios_tool(args, timeout=20, tool=DEFAULT_IOS_TOOL):
    """Run tidevice without displaying a console window."""
    cmd = [tool] + list(args)
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError:
        raise ToolError("未找到 tidevice。请安装可运行的 tidevice，或设置 MOBILEPERFMONITOR_TIDEVICE 路径")
    except OSError as exc:
        raise ToolError("tidevice 无法启动: %s" % exc)
    except subprocess.TimeoutExpired:
        raise ToolError("iOS 设备响应超时；请确认已解锁并信任此电脑")
    if result.returncode:
        detail = (result.stderr or result.stdout or
                  "tidevice 无输出；请检查 Python 安装或在左侧重新选择 iOS 工具").strip()
        raise ToolError("iOS 工具退出码 %d: %s" % (result.returncode, detail[:400]))
    return result.stdout


def available_ios_modern_tool():
    """Prefer the shipped collector so a working iOS setup needs no Python install."""
    explicit = os.environ.get("MOBILEPERFMONITOR_PYMOBILEDEVICE3",
                              os.environ.get(LEGACY_NAME.upper() + "_PYMOBILEDEVICE3"))
    if explicit:
        return explicit
    for helper in ("MobilePerfMonitorIOS", LEGACY_NAME + "IOS"):
        for directory in tool_dirs():
            for subdir in (helper, ""):
                candidate = os.path.join(directory, subdir, helper + ".exe")
                if os.path.isfile(candidate):
                    return candidate
    return shutil.which("pymobiledevice3")


def list_ios_devices(tool=DEFAULT_IOS_TOOL):
    modern = available_ios_modern_tool()
    if modern:
        usb_error = None
        try:
            rows = json.loads(run_ios_modern(("usbmux", "list"), None,
                                             timeout=35, tool=modern))
        except (ToolError, ValueError) as exc:
            rows, usb_error = [], exc
        if not isinstance(rows, list):
            raise ToolError("iOS 工具返回的设备列表格式不正确")
        devices = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            udid = row.get("UniqueDeviceID") or row.get("Identifier")
            connection = row.get("ConnectionType") or ""
            if udid and (udid not in devices or row.get("ConnectionType") == "USB"):
                wireless = devices.get(udid, {}).get("wireless_available", False)
                devices[udid] = {"udid": udid,
                                 "name": row.get("DeviceName") or row.get("ProductType"),
                                 "product_version": row.get("ProductVersion") or "",
                                 "connection_type": connection,
                                 "transport": "usbmux",
                                 "wireless_available": wireless or connection == "Network"}
            elif udid and connection == "Network":
                devices[udid]["wireless_available"] = True
        # Some Windows Apple services omit Wi-Fi devices from usbmux even when
        # they are paired. Bonjour can still find them through lockdown TCP.
        try:
            wifi_rows = json.loads(run_ios_modern(
                ("bonjour", "mobdev2", "--timeout",
                 "2" if devices else "5"), None,
                timeout=12, tool=modern))
        except (ToolError, ValueError) as exc:
            wifi_rows = []
            if usb_error and not devices:
                raise ToolError("iOS USB 与无线发现均失败: %s；%s" % (usb_error, exc))
        if isinstance(wifi_rows, list):
            for row in wifi_rows:
                if not isinstance(row, dict):
                    continue
                udid = row.get("UniqueDeviceID") or row.get("Identifier")
                if not udid:
                    continue
                if udid in devices:
                    devices[udid]["wireless_available"] = True
                    continue
                devices[udid] = {"udid": udid,
                                 "name": row.get("DeviceName") or row.get("ProductType"),
                                 "product_version": row.get("ProductVersion") or "",
                                 "connection_type": "Network",
                                 "transport": "mobdev2",
                                 "wireless_available": True}
        if usb_error and not devices:
            raise ToolError("iOS 设备发现失败: %s" % usb_error)
        IOS_DEVICE_TRANSPORT.clear()
        IOS_DEVICE_TRANSPORT.update({udid: row["transport"]
                                     for udid, row in devices.items()})
        return list(devices.values())
    devices = json.loads(run_ios_tool(["list", "--json"], tool=tool))
    if not isinstance(devices, list):
        raise ToolError("tidevice 返回的设备列表格式不正确")
    return [d for d in devices if isinstance(d, dict) and d.get("udid")]


def list_ios_packages(serial, tool=DEFAULT_IOS_TOOL):
    modern = available_ios_modern_tool()
    if modern:
        apps = json.loads(run_ios_modern(("apps", "list", "--type", "User"),
                                         serial, timeout=35, tool=modern))
        if not isinstance(apps, dict):
            raise ToolError("iOS 工具返回的应用列表格式不正确")
        return sorted(apps)
    output = run_ios_tool(["-u", serial, "applist", "--type", "user"],
                          timeout=35, tool=tool)
    return sorted(set(match.group(1) for line in output.splitlines()
                      for match in [re.match(r"\s*([A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+)\s", line)]
                      if match))


def fetch_ios_device_info(serial, tool=DEFAULT_IOS_TOOL):
    modern = available_ios_modern_tool()
    if modern:
        data = json.loads(run_ios_modern(("lockdown", "info"), serial,
                                         timeout=35, tool=modern))
        if not isinstance(data, dict):
            raise ToolError("iOS 工具返回的设备信息格式不正确")
        fields = ("DeviceName", "ProductType", "ProductVersion", "CPUArchitecture",
                  "SerialNumber", "UniqueDeviceID", "BuildVersion")
        return {field: data[field] for field in fields if field in data}
    data = json.loads(run_ios_tool(["-u", serial, "info", "--json"], tool=tool))
    if not isinstance(data, dict):
        raise ToolError("tidevice 返回的设备信息格式不正确")
    return data


def ios_needs_modern_backend(info):
    """iOS 17 moved Instruments behind RemoteXPC; tidevice's old DDI URL cannot work."""
    version = str(info.get("ProductVersion") or info.get("product_version") or "")
    match = re.match(r"^(\d+)", version)
    return bool(match and int(match.group(1)) >= 17)


def ios_modern_command(tool, serial, *args, transport=None):
    cmd = [tool] + list(args)
    core_device = args[:2] == ("developer", "core-device")
    if serial and not core_device:
        cmd += ["--udid", serial]
    if transport == "mobdev2" and not core_device:
        cmd.append("--mobdev2")
    if transport == "mobdev2" and args and args[0] in ("developer", "mounter"):
        cmd.append("--userspace")
    return cmd


def ios_modern_env(serial, transport, core_device=False):
    if transport != "mobdev2" and not core_device:
        return None
    env = os.environ.copy()
    if transport == "mobdev2":
        env["MOBILEPERFMONITOR_IOS_TRANSPORT"] = "mobdev2"
        # The v1.0.0 helper still reads its original environment keys.
        legacy = LEGACY_NAME.upper() + "_IOS_"
        env[legacy + "TRANSPORT"] = "mobdev2"
        if "MOBILEPERFMONITOR_IOS_DEBUG" in env:
            env[legacy + "DEBUG"] = env["MOBILEPERFMONITOR_IOS_DEBUG"]
    if serial:
        env["PYMOBILEDEVICE3_UDID"] = serial
    return env


def run_ios_modern(args, serial, timeout=180, tool=None, transport=None):
    tool = tool or available_ios_modern_tool()
    if not tool or not (os.path.isfile(tool) or shutil.which(tool)):
        raise ToolError("未找到随 MobilePerfMonitor 分发的 iOS 采集组件；"
                        "请保留 MobilePerfMonitor.exe 旁边的 runtime 文件夹。")
    try:
        transport = transport or IOS_DEVICE_TRANSPORT.get(serial, "usbmux")
        env = ios_modern_env(serial, transport, args[:2] == ("developer", "core-device"))
        result = subprocess.run(ios_modern_command(tool, serial, *args,
                                                   transport=transport),
                                capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=timeout, env=env,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ToolError("pymobiledevice3 连接失败: %s" % exc)
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        combined = "\n".join(detail[-12:])
        if "DeviceLocked" in combined or "Device is password protected" in combined:
            raise ToolError("iPhone 已锁定；请解锁手机并保持屏幕亮起后重试。")
        if serial and transport != "mobdev2" and "Device not found" in combined:
            try:
                list_ios_devices()
            except ToolError:
                pass
            if IOS_DEVICE_TRANSPORT.get(serial) == "mobdev2":
                return run_ios_modern(args, serial, timeout=timeout, tool=tool,
                                      transport="mobdev2")
        if transport == "mobdev2" and ("Connection was terminated abruptly" in combined or
                                        "RemotePairing" in combined or
                                        "userspace tunnel" in combined):
            raise ToolError("iPhone 已通过 Wi-Fi 发现，但无线开发者通道不可用。"
                            "请用 USB 连接并在“无线连接”中完成 RemotePairing 配对。")
        if "Device not found" in combined or "No device" in combined:
            raise ToolError("未找到 iPhone %s；请检查 USB 或同一 Wi-Fi 下的设备发现" % serial)
        raise ToolError("iOS 采集组件失败: %s" % (detail[-1] if detail else result.returncode))
    return result.stdout


def parse_ios_modern_line(line, kind):
    """Convert pymobiledevice3 NDJSON into the existing iOS metric contract."""
    try:
        data = json.loads(line)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    now_ms = time.time() * 1000
    if kind == "graphics":
        events = []
        for metric, source_key in (("fps", "CoreAnimationFramesPerSecond"),
                                   ("gpu", "Device Utilization %")):
            try:
                value = float(data[source_key])
                if math.isfinite(value):
                    events.append((metric, now_ms, {"value": value}))
            except (KeyError, TypeError, ValueError):
                pass
        return events or None
    if kind == "fps":
        try:
            value = float(data["fps"])
        except (KeyError, TypeError, ValueError):
            return None
        if not math.isfinite(value):
            return None
        stamp = data.get("timestamp")
        if isinstance(stamp, str):
            try:
                import datetime
                now_ms = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() * 1000
            except ValueError:
                pass
        return [("fps", now_ms, {"value": value})]
    if kind == "process":
        events = []
        try:
            cpu = float(data["cpuUsage"])
            if math.isfinite(cpu):
                events.append(("cpu", now_ms, {"value": cpu, "pid": data.get("pid")}))
        except (KeyError, TypeError, ValueError):
            pass
        try:
            footprint = float(data["physFootprint"])
            if math.isfinite(footprint):
                events.append(("memory", now_ms, {"value": footprint / (1024 * 1024)}))
        except (KeyError, TypeError, ValueError):
            pass
        return events or None
    if kind == "system":
        try:
            load = float(data["cpu_total_load"])
        except (KeyError, TypeError, ValueError):
            return None
        if not math.isfinite(load) or load < 0:
            return None
        return [("system_cpu", now_ms, {"value": load,
                                         "enabled_cpus": data.get("enabled_cpus")})]
    if kind == "network":
        try:
            rx_delta = float(data["net.rx.bytes.delta"])
            tx_delta = float(data["net.tx.bytes.delta"])
            rx_total = float(data["net.rx.bytes"])
            tx_total = float(data["net.tx.bytes"])
        except (KeyError, TypeError, ValueError):
            return None
        if not all(math.isfinite(v) and v >= 0 for v in
                   (rx_delta, tx_delta, rx_total, tx_total)):
            return None
        stamp = data.get("time")
        if isinstance(stamp, str):
            try:
                import datetime
                now_ms = datetime.datetime.fromisoformat(
                    stamp.replace("Z", "+00:00")).timestamp() * 1000
            except ValueError:
                pass
        return [("network", now_ms, {"value": rx_delta,
                                      "tx_delta": tx_delta,
                                      "rx_total": rx_total,
                                      "tx_total": tx_total,
                                      "pid": data.get("pid")})]
    if kind == "battery":
        try:
            current_ma = float(data["InstantAmperage"])
            voltage_mv = float(data["Voltage"])
        except (KeyError, TypeError, ValueError):
            return None
        if not (math.isfinite(current_ma) and math.isfinite(voltage_mv) and
                abs(current_ma) <= 20000 and 1000 <= voltage_mv <= 6000):
            return None
        return [("battery", now_ms, {"value": current_ma,
                                      "voltage_mv": voltage_mv,
                                      "temperature": data.get("Temperature"),
                                      "capacity": data.get("CurrentCapacity"),
                                      "charging": data.get("IsCharging") is True or
                                                  data.get("ExternalConnected") is True})]
    return None


def parse_ios_perf_line(line, default_kind=None):
    """Parse tidevice `perf --json` output (one metric and JSON object per line)."""
    stripped = line.strip()
    if stripped.startswith("{") and default_kind:
        kind, sep, payload = default_kind, " ", stripped
    else:
        kind, sep, payload = stripped.partition(" ")
    if not sep or kind not in ("cpu", "memory", "fps", "gpu"):
        return None
    try:
        values = json.loads(payload)
    except (TypeError, ValueError):
        return None
    if not isinstance(values, dict):
        return None
    try:
        timestamp = float(values.get("timestamp") or time.time() * 1000)
    except (TypeError, ValueError):
        timestamp = time.time() * 1000
    if timestamp < 100000000000:
        timestamp *= 1000
    return kind, timestamp, values


def copy_system_clipboard(content, root=None):
    """Store Unicode text in the Windows clipboard beyond the Tk window lifetime."""
    if sys.platform != "win32":
        if root is None:
            raise ToolError("当前平台没有可用的剪切板窗口")
        root.clipboard_clear()
        root.clipboard_append(content)
        root.update_idletasks()
        return
    kernel32, user32 = ctypes.windll.kernel32, ctypes.windll.user32
    kernel32.GlobalAlloc.argtypes = (ctypes.c_uint, ctypes.c_size_t)
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = (ctypes.c_void_p,)
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = (ctypes.c_void_p,)
    kernel32.GlobalFree.argtypes = (ctypes.c_void_p,)
    user32.SetClipboardData.argtypes = (ctypes.c_uint, ctypes.c_void_p)
    user32.SetClipboardData.restype = ctypes.c_void_p
    payload = content.encode("utf-16-le") + b"\x00\x00"
    handle = kernel32.GlobalAlloc(0x0002, len(payload))  # GMEM_MOVEABLE
    if not handle:
        raise ToolError("无法分配剪切板内存")
    pointer = kernel32.GlobalLock(handle)
    if not pointer:
        kernel32.GlobalFree(handle)
        raise ToolError("无法锁定剪切板内存")
    ctypes.memmove(pointer, payload, len(payload))
    kernel32.GlobalUnlock(handle)
    opened = False
    try:
        for _ in range(5):
            if user32.OpenClipboard(None):
                opened = True
                break
            time.sleep(0.05)
        if not opened:
            raise ToolError("系统剪切板正被其他程序占用")
        if not user32.EmptyClipboard() or not user32.SetClipboardData(13, handle):
            raise ToolError("写入系统剪切板失败")  # CF_UNICODETEXT
        handle = None  # Clipboard owns the global memory after SetClipboardData.
    finally:
        if opened:
            user32.CloseClipboard()
        if handle:
            kernel32.GlobalFree(handle)


def adb_shell(adb, serial, args, timeout=20):
    base = [adb]
    if serial:
        base += ["-s", serial]
    return run_cmd(base + ["shell"] + args, timeout=timeout)


def dumpsys(adb, serial, args, timeout=30):
    return adb_shell(adb, serial, ["dumpsys"] + args, timeout=timeout)


_BS_UID_RE = re.compile(r"Uid u0a\d+\s*:\s*([\d.]+)")


def fetch_bs_uid_sum(adb, serial, timeout=40):
    """batterystats 功耗模型估算（累计 mAh，自上次 reset）。仅取 Uid 行（~2KB，无线轻量）。

    各 UID 的估算功耗随活动实时更新（~2-5s 粒度），两次 dump 差分可得
    平均电流/功耗，作为 Charge counter（分钟级更新）的快节奏补充。
    """
    out = adb_shell(adb, serial, ["dumpsys", "batterystats", "|", "grep", "Uid"],
                    timeout=timeout)
    total = 0.0
    for line in out.splitlines():
        m = _BS_UID_RE.search(line)
        if m:
            total += float(m.group(1))
    return total


def adb_device_states(adb):
    out = run_cmd([adb, "devices"])
    devices = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] in ("device", "unauthorized", "offline"):
            devices[parts[0]] = parts[1]
    return devices


def get_devices(adb):
    return [d for d, state in adb_device_states(adb).items() if state == "device"]


def adb_disconnected(error):
    return bool(re.search(r"\bdevice(?: \S+)? (?:not found|offline)\b|"
                          r"no devices/emulators found|(?:adb: )?error: closed\b",
                          str(error), re.I))


def adb_device_id(adb, serial):
    return adb_shell(adb, serial, ["getprop", "ro.serialno"], timeout=8).strip() or serial


def connect_adb_target(adb, target, timeout=8):
    """adb connect 返回成功时，设备可能还处于 offline，等到 shell 可用。"""
    result = _run_adb([adb, "connect", target], timeout=timeout)
    output = (result.stdout + result.stderr).strip()
    if result.returncode or "connected to" not in output:
        raise ToolError(output or "ADB 未能连接设备")
    for attempt in range(3):
        try:
            return adb_device_id(adb, target)
        except ToolError:
            if attempt == 2:
                raise
            time.sleep(0.5)


def match_device_label(mapping, identities, wanted_serial, wanted_id):
    """优先保留所选连接。USB 和无线可对应同一台手机，旧 IP 也可能被复用。"""
    if not wanted_serial and not wanted_id:
        return next(iter(mapping)) if len(mapping) == 1 else ""
    fallback = ""
    for label, serial in mapping.items():
        if wanted_id and identities.get(serial) != wanted_id:
            continue
        if serial == wanted_serial:
            return label
        if wanted_id and not fallback:
            fallback = label
    return fallback


def parse_adb_mdns_services(out):
    """Find paired wireless debugging and legacy adb TCP endpoints."""
    endpoints = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 3 or parts[1].rstrip(".") not in ("_adb._tcp", "_adb-tls-connect._tcp"):
            continue
        match = re.fullmatch(r"(\d{1,3}(?:\.\d{1,3}){3}):(\d{1,5})", parts[2])
        if not match:
            continue
        try:
            ipaddress.IPv4Address(match.group(1))
            port = int(match.group(2))
            if 1 <= port <= 65535:
                endpoints.append("%s:%d" % (match.group(1), port))
        except ipaddress.AddressValueError:
            continue
    return list(dict.fromkeys(endpoints))


def connect_adb_mdns_devices(adb):
    """Connect discoverable paired devices; return endpoint and hardware serial."""
    try:
        out = run_cmd([adb, "mdns", "services"], timeout=7)
    except (ToolError, subprocess.TimeoutExpired):
        return []
    connected = []
    online = set(get_devices(adb))
    for endpoint in parse_adb_mdns_services(out):
        try:
            identity = (adb_device_id(adb, endpoint) if endpoint in online else
                        connect_adb_target(adb, endpoint))
            connected.append((endpoint, identity))
        except (OSError, ToolError, subprocess.TimeoutExpired):
            continue
    return connected


def resolve_serial(adb, serial):
    if serial:
        return serial
    devs = get_devices(adb)
    if not devs:
        raise ToolError("没有检测到已连接的 Android 设备，请先 adb devices 确认（需开启 USB 调试）。")
    if len(devs) > 1:
        raise ToolError("检测到多台设备：%s，请用 --serial 指定。" % ", ".join(devs))
    return devs[0]


# ---------------------------------------------------------------- 数据源：latency

def parse_latency(text):
    """解析 `dumpsys SurfaceFlinger --latency <layer>` 输出。

    首行（单列）为 refresh period(ns)，之后每行三列：
      desiredPresentTime  actualPresentTime  frameReadyTime  （ns）
    返回 (refresh_period_ns, frames)，frames 为 [(desired, actual, present)]。
    """
    refresh_ns = None
    frames = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) == 1 and parts[0].isdigit():
            refresh_ns = int(parts[0])
            continue
        if len(parts) >= 3 and all(p.lstrip("-").isdigit() for p in parts[:3]):
            frames.append(tuple(int(p) for p in parts[:3]))
    return refresh_ns, frames


def present_times(frames, col=None):
    """优先用 actualPresentTime（索引 1），缺失时可用 frameReadyTime（索引 2）。

    同一 buffer 被重复显示时 present 时间戳相同，且记录可能乱序；
    真实上屏时间必然严格递增，因此只保留严格递增序列。
    """
    if col is None:
        return present_times(frames, 1) or present_times(frames, 2)
    times = []
    last = None
    for f in frames:
        t = f[col]
        if t <= 0 or t >= (1 << 62):
            # SurfaceFlinger may leave INT64_MAX-like sentinel values in its
            # history ring while a layer is being created or destroyed.
            continue
        if last is not None and t <= last:
            continue          # 重复帧/乱序帧，只计一次
        times.append(t)
        last = t
    return times


def frame_times_ms_from_presents(presents):
    """相邻 present 时间戳之差 → 帧间隔(ms)。"""
    return [(b - a) / 1e6 for a, b in zip(presents, presents[1:]) if b > a]


def fetch_latency(adb, serial, layer):
    args = ["SurfaceFlinger", "--latency"]
    if layer:
        # adb shell joins argv into a remote shell command; layer names often
        # contain spaces, brackets and parentheses, which must stay one arg.
        args.append(shlex.quote(layer))
    out = dumpsys(adb, serial, args, timeout=15)
    period, frames = parse_latency(out)
    return period, frames


def list_layers(adb, serial):
    out = dumpsys(adb, serial, ["SurfaceFlinger", "--list"], timeout=15)
    return [l for l in (x.strip() for x in out.splitlines()) if l]


def pick_layer(adb, serial, pkg):
    """按包名从图层列表里挑目标图层：优先 SurfaceView/BLAST 类（游戏/视频常用）。"""
    layers = list_layers(adb, serial)
    if not layers:
        raise ToolError("dumpsys SurfaceFlinger --list 无输出。")
    hits = [l for l in layers if pkg in l]
    if not hits:
        raise ToolError("未找到包含 '%s' 的图层。可选图层如下：\n%s" % (pkg, "\n".join(layers[:30])))
    # The launch splash can retain valid historical frames after the game
    # surface appears. Never prefer it over a real application layer.
    non_render = ("Splash Screen", "SplashScreen", "InputSink", "Background for",
                  "Bounds for", "ActivityRecord", "Dim Layer")
    render_hits = [l for l in hits if not any(tag in l for tag in non_render)]
    if not render_hits:
        raise ToolError("当前只有启动页图层；等待应用进入实际画面")
    hits = render_hits
    def rank(layer):
        if layer.startswith("SurfaceView[") and "(BLAST)" in layer:
            return 0
        if layer.startswith("SurfaceView["):
            return 1
        if layer.startswith(pkg + "/"):
            return 2
        if "BLAST" in layer and "Background for" not in layer:
            return 3
        if "Background for" in layer or "Bounds for" in layer or "InputSink" in layer:
            return 5
        if "Splash Screen" in layer or "SplashScreen" in layer:
            return 6
        return 4

    candidates = sorted(hits, key=rank)
    # Multiple package layers can exist; prefer one with real present times.
    for layer in candidates:
        try:
            _period, rows = fetch_latency(adb, serial, layer)
            if len(present_times(rows)) >= 2:
                return layer, hits
        except ToolError:
            pass
    return candidates[0], hits


# ---------------------------------------------------------------- 数据源：timestats

def timestats(adb, serial, *flags):
    return dumpsys(adb, serial, ["SurfaceFlinger", "--timestats"] + list(flags), timeout=20)


def parse_timestats(text):
    """解析 `dumpsys SurfaceFlinger --timestats -dump` 输出。

    返回 dict: {layer_name: {total, dropped, avg_fps, histogram:{ms:count}, slow50}}。
    不同 Android 版本字段名略有差异，这里做容错解析。
    """
    layers = {}
    current = None
    in_present_hist = False        # only count the present2present histogram block
    hist_re = re.compile(r"(\d+)ms=(\d+)")
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"Layer:\s*(.*?),\s*\d+", line)       # Android 12+ style
        if m:
            current = {"total": None, "dropped": None, "avg_fps": None,
                       "histogram": {}, "slow50": None}
            layers[m.group(1).strip()] = current
            in_present_hist = False
            continue
        m = re.match(r"layerName\s*=\s*(.+)", line)          # AOSP 10/11, ZUI style
        if m:
            current = {"total": None, "dropped": None, "avg_fps": None,
                       "histogram": {}, "slow50": None}
            layers[m.group(1).strip()] = current
            in_present_hist = False
            continue
        if current is None:
            continue
        if "histogram" in line.lower():
            in_present_hist = ("present2present" in line.lower()
                               or "presenttopresent" in line.lower())
            continue
        m = re.match(r"(?:FramesTotal|totalFrames)\s*[:=]\s*(\d+)", line)
        if m:
            current["total"] = int(m.group(1))
        m = re.match(r"(?:FramesDropped|missedFrames)\s*[:=]\s*(\d+)", line)
        if m:
            current["dropped"] = int(m.group(1))
        m = re.match(r"[aA]verageFPS\s*[:=]\s*([\d.]+)", line)
        if m:
            current["avg_fps"] = float(m.group(1))
        if in_present_hist:
            for bucket, cnt in hist_re.findall(line):
                current["histogram"][int(bucket)] = current["histogram"].get(int(bucket), 0) + int(cnt)
    for layer in layers.values():
        total = layer["total"]
        if total:
            layer["slow50"] = sum(c for ms, c in layer["histogram"].items() if ms >= SLOW_FRAME_MS)
    return layers


# ---------------------------------------------------------------- 数据源：gfxinfo

def fetch_gfxinfo_framestats(adb, serial, pkg):
    return dumpsys(adb, serial, ["gfxinfo", pkg, "framestats"], timeout=20)


def parse_gfxinfo_framestats(text):
    """解析 gfxinfo framestats：跳过表头行，取纯数字行。

    行内字段顺序见官方表头；常用下标：
      idx13 = FrameCompleted, idx17 = DisplayPresentTime（若存在）
    """
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line or "Flags" in line or not line[0].isdigit():
            continue
        parts = line.split()
        if len(parts) >= 13 and all(p.lstrip("-").isdigit() for p in parts):
            rows.append([int(p) for p in parts])
    return rows


def gfxinfo_frame_times_ms(rows, idx=13):
    """用 FrameCompleted 时间戳序列算帧间隔(ms)。"""
    ts = [r[idx] for r in rows if r[idx] > 0]
    return [(b - a) / 1e6 for a, b in zip(ts, ts[1:]) if b > a]


# ---------------------------------------------------------------- 统计

def percentile(data, p):
    if not data:
        return 0.0
    idx = min(len(data) - 1, int(round(p / 100.0 * (len(data) - 1))))
    return sorted(data)[idx]



def fmt_hms(seconds):
    """秒 → HH:MM:SS（不足 1 小时为 MM:SS）。"""
    seconds = max(0, int(round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return "%02d:%02d:%02d" % (h, m, sec)
    return "%02d:%02d" % (m, sec)

def summarize(frame_times_ms, duration_s, refresh_ms=REFRESH_MS_DEFAULT, fps_points=None,
              *, counts=None, intervals=False):
    """Legacy sessions counted the initial presentation. New ones store intervals."""
    n = len(frame_times_ms)
    frames = n if intervals or not n else n + 1
    avg_fps = (frames / duration_s) if duration_s else 0.0
    if counts is None:
        detector = frame_metrics.JankDetector()
        hits = [kind for kind in map(detector.push, frame_times_ms) if kind]
        counts = (len(hits), hits.count(2))
    slow = sum(1 for t in frame_times_ms if t >= SLOW_FRAME_MS)
    fps_points = fps_points or []
    drop = sum(1 for i in range(1, len(fps_points)) if fps_points[i - 1] - fps_points[i] > DROP_DELTA)
    return {
        "frames": frames,
        "duration_s": round(duration_s, 2),
        "avg_fps": round(avg_fps, 3),
        "p95_frame_ms": round(percentile(frame_times_ms, 95), 2),
        "p99_frame_ms": round(percentile(frame_times_ms, 99), 2),
        "max_frame_ms": round(max(frame_times_ms), 2) if frame_times_ms else 0.0,
        "jank": counts[0] if n else None,
        "big_jank": counts[1] if n else None,
        "jank_method": frame_metrics.JANK_METHOD if n else None,
        "slow50": slow,
        "slow50_pct": round(slow / n * 100, 2) if n else 0.0,
        "drop": drop,
    }


def summarize_latency(ft, refresh_ms, stamps, rates, *, counts=None, cuts=()):
    """Each saved row represents one measured interval, including its start.
    Exclude disabled periods from FPS and never infer a drop across a gap.
    """
    seconds = sum(ft) / 1000
    result = summarize(ft, seconds, refresh_ms, counts=counts, intervals=True)
    result["drop"] = sum(1 for i in range(1, min(len(stamps), len(rates)))
                         if stamps[i] - stamps[i - 1] == 1000 and stamps[i] not in cuts
                         and rates[i - 1] - rates[i] > DROP_DELTA)
    return result


def summarize_timestats(samples, refresh_ms=REFRESH_MS_DEFAULT, fps_points=None):
    """汇总 SurfaceFlinger 周期统计，不把每次 dump 误当作一帧。"""
    fps_points = fps_points or []
    duration = sum(max(0.0, float(s[4])) for s in samples)
    frames = sum(max(0, int(s[1] or 0)) for s in samples)
    reported = [(float(s[2]), float(s[4])) for s in samples if s[2] is not None and s[4] > 0]
    hist = {}
    for sample in samples:
        for ms, count in (sample[3] or {}).items():
            bucket = int(ms)
            hist[bucket] = hist.get(bucket, 0) + int(count)
    hist_count = sum(hist.values())
    def hist_percentile(p):
        if not hist_count:
            return 0.0
        rank = hist_count * p / 100.0
        seen = 0
        for ms, count in sorted(hist.items()):
            seen += count
            if seen >= rank:
                return float(ms)
        return float(max(hist))
    if frames == 0 and hist_count:
        frames = hist_count
    frames_known = any(s[1] is not None or s[3] for s in samples)
    avg = (sum(v * dt for v, dt in reported) / sum(dt for _, dt in reported) if reported else
           frames / duration if duration and frames_known else
           statistics.mean(fps_points) if fps_points else None)
    slow = sum(c for ms, c in hist.items() if ms >= SLOW_FRAME_MS)
    return {
        "frames": frames, "duration_s": round(duration, 2),
        "avg_fps": round(avg, 2) if avg is not None else None,
        "p95_frame_ms": hist_percentile(95) if hist_count else None,
        "p99_frame_ms": hist_percentile(99) if hist_count else None,
        "max_frame_ms": float(max(hist)) if hist_count else None,
        "jank": None, "big_jank": None, "slow50": slow if hist_count else None,
        "slow50_pct": round(slow / hist_count * 100, 2) if hist_count else 0.0,
        "drop": None,
        "histogram_approximate": True,
        "frames_known": frames_known,
    }


def summarize_ios_fps(samples, fps_points=None):
    """Core Animation reports sampled FPS; it does not expose frame/Jank counts."""
    values = [float(s[2]) for s in samples if s[2] is not None]
    duration = sum(max(0.0, float(s[4])) for s in samples if s[2] is not None)
    avg = (sum(float(s[2]) * max(0.0, float(s[4])) for s in samples
               if s[2] is not None) / duration if duration else
           statistics.mean(values) if values else None)
    return {"frames": 0, "frames_known": False, "duration_s": round(duration, 2),
            "avg_fps": round(avg, 2) if avg is not None else None, "p95_frame_ms": None,
            "p99_frame_ms": None, "max_frame_ms": None,
            "jank": None, "big_jank": None, "slow50": None, "slow50_pct": None,
            "drop": None}


def fps_per_second(presents):
    """Count interval endpoints in complete seconds, using the first endpoint as zero."""
    return presentation_report([presents])["fps"]


def fps_threshold_shares(fps_points):
    """Percentage of valid FPS samples meeting each inclusive threshold."""
    values = []
    for point in fps_points:
        try:
            value = float(point)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            values.append(value)
    if not values:
        return None
    count = len(values)
    return (round(sum(value >= 18 for value in values) * 100.0 / count, 1),
            round(sum(value >= 25 for value in values) * 100.0 / count, 1))


# ---------------------------------------------------------------- 功耗 / 电流采集

POWER_NODES = ("battery", "main", "BMS", "bms", "main_battery", "ds2784", "max170xx_battery")
_BATTERY_PROPERTY_TXN = {}


def parse_battery_property_parcel(text):
    """Parse service-call reply: exception, status, parcelable flag, signed int64."""
    words = []
    for line in text.splitlines():
        m = re.match(r"\s*0x[0-9a-fA-F]+:\s*(.*)", line)
        if m:
            words.extend(int(w, 16) for w in re.findall(
                r"\b[0-9a-fA-F]{8}\b", m.group(1).split("'", 1)[0]))
    if len(words) < 5 or words[:3] != [0, 0, 1]:
        return None
    value = (words[4] << 32) | words[3]
    if value >= 1 << 63:
        value -= 1 << 64
    return None if value == -(1 << 63) else value


def battery_property_txn(adb, serial):
    key = (adb, serial)
    txn = _BATTERY_PROPERTY_TXN.get(key)
    if txn is None:
        try:
            sdk = int(adb_shell(adb, serial, ["getprop", "ro.build.version.sdk"],
                                timeout=8).strip())
        except (ToolError, ValueError):
            sdk = 0
        txn = 3 if 0 < sdk < 29 else 1
        _BATTERY_PROPERTY_TXN[key] = txn
    return txn


def fetch_battery_current(adb, serial):
    """BatteryManager CURRENT_NOW (uA) through the read-only Binder property."""
    txn = battery_property_txn(adb, serial)
    try:
        out = adb_shell(adb, serial,
                        ["service", "call", "batteryproperties", str(txn), "i32", "2"],
                        timeout=8)
        current = parse_battery_property_parcel(out)
        return current if current is not None and abs(current) <= 20000000 else None
    except ToolError:
        return None


def parse_power_output(text):
    """解析 `cat current_now voltage_now capacity` 输出 → (current_uA, voltage_uV, capacity%)。

    current_now / voltage_now 单位因厂商而异，多数为 uA / uV，部分老设备为 mA / mV；
    返回原始整数行（前两行依次为电流、电压，第三行为电量%），解析失败返回 None。
    """
    nums = []
    for line in text.splitlines():
        s = line.strip()
        if s.lstrip("-").isdigit():
            nums.append(int(s))
    if len(nums) >= 2:
        return nums[0], nums[1], (nums[2] if len(nums) >= 3 else None)
    return None


POLYGON_RATE = gpu_counters.kgsl.POLYGON_RATE
POLYGON_WINDOW = "gpu_polygon_window_ms"
TRIANGLES_PER_FRAME = "gpu_triangles_per_frame"

# Title, display unit, colour, input series and scope of the estimate.
FRAME_METRICS = {
    "gpu_busy_ms_per_frame": ("GPU 每帧忙碌时间", "ms/帧", "#25c9cb", "gpu_usage",
                              "整机 GPU 忙碌度折算 · 估算值"),
    "app_cpu_ms_per_frame": ("应用 CPU 每帧消耗", "ms/帧", "#7ca9ff", "app_cpu",
                             "应用多线程累计 · 单核 100%"),
    "energy_mj_per_frame": ("整机每帧能耗", "mJ/帧", "#ffb347", "power",
                            "整机放电功率折算 · 估算值"),
    TRIANGLES_PER_FRAME: ("每帧三角面数（估算）", "万面/帧", "#70e1bd", POLYGON_RATE,
                          "整机裁剪前图元 ÷ 应用帧数 · 按三角形估算"),
}
EXTRA_METRICS = (tuple(FRAME_METRICS) + tuple(gpu_counters.METRICS)
                 + (gpu_counters.kgsl.READ_COVERAGE, POLYGON_WINDOW))


def gpu_read_coverage_label(pct):
    """Keep rounding from crossing the acceptance or full-coverage boundary."""
    minimum = gpu_counters.kgsl.MIN_AXI_COVERAGE_PCT
    if pct < minimum <= round(pct, 1):
        return "<%d%%" % minimum
    if pct < 100 <= round(pct, 1):
        return ">99.9%"
    return "%.1f%%" % pct


def external_power(row):
    return len(row) > 5 and str(row[5]).endswith(("-plugged", "-charging"))


def series_bounds_ms(series):
    """A recording can start or finish without a single FPS sample."""
    bounds = []
    for key, points in series.items():
        if not points or key in ("fps", "ft"):
            continue
        if key in ("t", "fps_t"):
            bounds.append((points[0], points[-1]))
        elif isinstance(points[0], (list, tuple)):
            bounds.append((points[0][0], points[-1][0]))
    if not bounds:
        return None, None
    return min(a for a, _ in bounds), max(b for _, b in bounds)


def series_breaks(boundaries, key):
    """Return numeric segment boundaries from live or recorded metadata."""
    times = boundaries.get(key) if isinstance(boundaries, dict) else None
    if not isinstance(times, (list, tuple)):
        return []
    return [t for t in times if type(t) in (int, float) and math.isfinite(t)]


def frame_report(series, meta, origin, start=None, end=None):
    """Shared replay, selection and export path. Bounds are absolute milliseconds.

    The screen/TimeStats sources timestamp their *end*. A range can only
    include a whole such observation. Latency uses presentation timestamps,
    never a join between relative seconds and cached device-clock FPS points.
    """
    source = "ios" if meta.get("platform") == "ios" else meta.get("source")
    refresh = meta.get("refresh_ms") or REFRESH_MS_DEFAULT
    aggregate = source in ("ios", "timestats")
    ts = series.get("t", series.get("t_ms", []))
    ft = series.get("ft", series.get("frame_ms", []))
    stamps = series.get("fps_t", series.get("fps_ts_ms", []))
    rates = series.get("fps", [])
    breaks = series_breaks(meta.get("sample_breaks"), "fps")
    context = meta.get("frame_context") or {}
    selected = meta.get("selected_range_ms")
    lo = start if start is not None else -math.inf
    hi = end if end is not None else math.inf
    if selected:
        lo, hi = max(lo, selected[0]), min(hi, selected[1])
    samples = []
    windows = []
    if not aggregate and (ft or "coverage_ms" in context):
        timeline = frame_metrics.FrameTimeline(ts, ft, breaks, context)
        grid = meta.get("fps_origin_ms", origin)
        lo = max(origin, lo)
        # For a whole session include the last endpoint, even on an exact
        # second. Its final bin stays partial until observed through its end.
        if not math.isfinite(hi):
            last = timeline.times[-1] if timeline.times else lo
            hi = grid + (math.floor((last - grid) / 1000) + 1) * 1000
        i, j = bisect_left(timeline.times, lo), bisect_left(timeline.times, hi)
        values = timeline.ft[i:j]
        windows = list(timeline.windows(grid, lo, hi))
        stamps = [w.start_ms for w in windows if w.fps is not None]
        rates = [w.fps for w in windows if w.fps is not None]
        # Even two touching full windows can straddle a segment change.
        cuts = {a for a, _ in timeline.coverage[1:]}
        stats = summarize_latency(values, refresh, stamps, rates,
                                  counts=timeline.counts(i, j), cuts=cuts)
        if not meta.get("frame_column") and values:
            # v2 recordings before frame_column counted an initial frame.
            duration = (timeline.times[j - 1] - timeline.times[i]) / 1000
            stats.update(frames=len(values) + 1, duration_s=round(duration, 2),
                         avg_fps=round((len(values) + 1) / duration, 3) if duration else None)
        if not values:
            stats.update(avg_fps=None, p95_frame_ms=None, p99_frame_ms=None, max_frame_ms=None)
        context = timeline.context(lo, hi)
    else:
        samples = [r for r in series.get("timestats_samples", [])
                   if r[4] > 0 and lo <= r[0] - r[4] * 1000 and r[0] <= hi]
        if aggregate and series.get("timestats_samples"):
            points = [(r[0], r[2]) for r in samples if r[2] is not None]
        elif aggregate:
            # No window duration was saved. Do not guess overlap in a selection.
            points = list(zip(stamps, rates)) if lo == -math.inf and hi == math.inf else []
        else:
            points = [(t, v) for t, v in zip(stamps, rates)
                      if lo <= t and t + 1000 <= hi and not any(t < b < t + 1000 for b in breaks)]
        stamps, rates = [t for t, _ in points], [v for _, v in points]
        stats = (summarize_ios_fps(samples, rates) if source == "ios"
                 else summarize_timestats(samples, refresh, rates))
        if not samples:
            stats.update(avg_fps=round(statistics.mean(rates), 3) if rates else None,
                         frames_known=False)
    if len(stamps) < 2:
        stats["drop"] = None
    return dict(stats=stats, windows=windows, fps_t=stamps, fps=rates,
                timestats_samples=samples, context=context)


def selected_frames(snap, start=None, end=None):
    return frame_report(snap["series"], snap["meta"], snap["t0"], start, end)


def selection_stats(snap, start, end):
    report = selected_frames(snap, start, end)
    return dict(report["stats"], fps_shares=fps_threshold_shares(report["fps"]),
                fps_samples=len(report["fps"]))


def relative_range(origin, bounds):
    if bounds is None:
        return None, None
    if not all(math.isfinite(x) for x in bounds) or not 0 <= bounds[0] < bounds[1]:
        raise ValueError("时间区间应为非负的起点和更大的终点，单位为秒。")
    result = tuple(origin + x * 1000 for x in bounds)
    if not all(map(math.isfinite, result)) or result[1] <= result[0]:
        raise ValueError("时间区间超出时间戳可表示的范围。")
    return result


def export_seconds(path, report, origin):
    if not report["windows"]:
        raise ValueError("没有可按上屏时间复算的逐帧数据。")
    frame_metrics.write_seconds(path, report["windows"], origin)


def per_frame_series(series, source, interval, clock=None, fps_breaks=()):
    """Match each reading to its completed FPS window, keeping the sensor timestamp."""
    stamps, rates = series.get("fps_t", []), series.get("fps", [])
    aggregate = source in ("timestats", "ios")
    durations = {s[0]: s[4] for s in series.get("timestats_samples", [])
                 if len(s) > 4 and s[4]}
    polygon_windows = dict(series.get(POLYGON_WINDOW, []))
    frames = series.get("t", [])

    def polygon_fps(t):
        # KGSL runs on its own cadence, often >250 ms off a whole second.
        # Count presentations in this actual GPU window, including after an
        # interval change. Wait for a complete segment on both edges.
        if not aggregate and t in polygon_windows and clock and clock.get("origin_ms") is not None:
            width = polygon_windows[t]
            if not width or not math.isfinite(width) or width <= 0:
                return None
            start = t - width
            if (not frames or frames[0] > start or frames[-1] < t or
                    any(start < gap <= t for gap in fps_breaks)):
                return None
            return (bisect_left(frames, t) - bisect_left(frames, start)) * 1000 / width
        # No native window boundaries (Perfetto, external feeds, older
        # recordings). Match the centre of the rate interval to an FPS bin.
        if not aggregate and clock and clock.get("origin_ms") is not None:
            midpoint = t - interval * 500
            i = bisect_right(stamps, midpoint) - 1
            if 0 <= i < len(rates) and midpoint - stamps[i] < 1000:
                return rates[i]
            return None
        return fps_at(t)

    def fps_at(t):
        if aggregate:
            # TimeStats and Core Animation timestamp the end of the measured interval.
            i = bisect_left(stamps, t)
            if i >= len(stamps) or stamps[i] - t >= 1000 * durations.get(stamps[i], interval):
                return None
        elif clock and clock.get("origin_ms") is not None and interval == 1:
            # An aligned device sample belongs to the second just ended.
            # Only join a real complete window, never borrow across a gap.
            origin = clock["origin_ms"]
            edge = origin + round((t - origin) / 1000) * 1000
            i = bisect_left(stamps, edge - 1000 - .1)
            if abs(t - edge) > 250 or i >= len(stamps) or abs(stamps[i] + 1000 - edge) > .1:
                return None
        else:
            # SurfaceFlinger latency buckets are labelled by their start second.
            i = bisect_right(stamps, t) - 1
            if i < 0 or t - stamps[i] >= 1000:
                return None
        return rates[i] if i < len(rates) else None

    result = {}
    for key, (_, _, _, raw, _) in FRAME_METRICS.items():
        points = result[key] = []
        power = raw == "power"
        column = 3 if power else 1
        for row in series.get(raw, []):
            if len(row) <= column or (power and external_power(row)):
                continue
            value = row[column]
            if value is None or not math.isfinite(value) or value < 0:
                continue
            if raw == "gpu_usage" and value > 100:
                continue
            fps = polygon_fps(row[0]) if raw == POLYGON_RATE else fps_at(row[0])
            if fps is None or not math.isfinite(fps) or fps <= 0:
                continue
            # 1% of one second = 10 ms. mW / (frames/s) = mJ/frame.
            scale = 10 if raw in ("gpu_usage", "app_cpu") else 1
            points.append([row[0], round(value * scale / fps, 4)])
    return result


def battery_power_mw(row):
    """Battery terminal power magnitude, including plugged-in samples and old recordings."""
    if len(row) < 4:
        return None
    if len(row) > 5 and row[5] in ("battery-service-plugged", "sysfs-plugged",
                                   "ios-battery-charging"):
        if row[1] is None or not row[2]:
            return None
        return round(abs(row[1]) * row[2] / 1e9, 2)
    return row[3]


def fetch_power(adb, serial, prev=None, try_sysfs=True, sample=None, sample_ms=None):
    """读取电池电流(uA)、电压(uV)、电量(%)。

    优先使用 BatteryManager CURRENT_NOW；不支持时尝试 sysfs，最后使用
    dumpsys battery 的 Charge counter 时间差分。充电状态由 dumpsys battery 判断。

    返回 (current_uA|None, voltage_uV|None, capacity|None, next_prev, source,
          battery_state)。battery_state 含充电状态，避免把充电时的电流算作游戏功耗。
    功耗 = |电流| × 电压：power_mW = cur * vol / 1e9（uA × uV → mW）。
    """
    if sample is None:
        try:
            out = adb_shell(adb, serial, ["dumpsys", "battery"], timeout=10)
        except ToolError:
            out = ""
    else:
        out = sample
    counter = voltage = level = status = None
    plugged = False
    for line in out.splitlines():
        key, sep, value = line.strip().partition(":")
        if not sep:
            continue
        value = value.strip()
        if key == "Charge counter" and value.lstrip("-").isdigit():
            counter = int(value)
        elif key == "voltage" and value.lstrip("-").isdigit():
            voltage = int(value)
        elif key == "level" and value.lstrip("-").isdigit():
            level = int(value)
        elif key == "status" and value.lstrip("-").isdigit():
            status = int(value)
        elif key in ("AC powered", "USB powered", "Wireless powered"):
            plugged = plugged or value.lower() == "true"
    state = {"status": status, "plugged": plugged} if out else None
    voltage_uv = voltage * 1000 if voltage and voltage > 0 else None
    # Some OEMs expose charge counter in mAh despite the Android API's uAh
    # contract.  Keep the heuristic only for the slow fallback estimate.
    counter_uah = (counter * 1000 if counter is not None and
                   0 < abs(counter) < 20000 else counter)
    now = time.time() if sample_ms is None else sample_ms / 1000
    nxt = (now, counter_uah) if counter_uah is not None else None

    current = (fetch_battery_current(adb, serial) if sample is None
               else parse_battery_property_parcel(sample))
    if current is not None and abs(current) > 20000000:
        current = None
    # Keep the signed instantaneous reading. The battery status can lag a
    # change in direction, especially at 100% with the USB cable connected.
    if current is not None and voltage_uv:
        return current, voltage_uv, level, nxt, "battery-service", state

    sysfs_current = None
    if try_sysfs:
        for node in POWER_NODES:
            path = "/sys/class/power_supply/%s" % node
            try:
                script = ("for f in current_now voltage_now capacity; do "
                          "v=$(cat %s/$f 2>/dev/null); echo $f=${v:-NA}; done" % path)
                out = adb_shell(adb, serial, [script], timeout=10)
                fields = dict(line.strip().split("=", 1) for line in out.splitlines()
                              if "=" in line)
                if fields.get("voltage_now", "").isdigit():
                    voltage_uv = voltage_uv or int(fields["voltage_now"]) or None
                if fields.get("current_now", "").lstrip("-").isdigit():
                    raw = int(fields["current_now"])
                    if abs(raw) <= 20000000:
                        sysfs_current = raw
                cur = current if current is not None else sysfs_current
                if cur is None:
                    continue
                cap = fields.get("capacity", "")
                cap = int(cap) if cap.isdigit() else level
                if voltage_uv:
                    src = "battery-service" if current is not None else "sysfs"
                    return cur, voltage_uv, cap, nxt, src, state
            except (ToolError, KeyError, ValueError):
                continue
    if current is not None:
        return current, voltage_uv, level, nxt, "battery-service", state
    if sysfs_current is not None:
        return sysfs_current, voltage_uv, level, nxt, "sysfs", state
    cur = None
    if nxt and prev and prev[0] is not None:
        dt = now - prev[0]
        if dt >= 0.5:
            cur = min(max((counter_uah - prev[1]) * 3600.0 / dt,
                          -20000000.0), 20000000.0)
    if nxt:
        return cur, voltage_uv, level, nxt, "dumpsys", state
    return None, voltage_uv, level, None, None, state


# ---------------------------------------------------------------- 芯片 / CPU / GPU 采集

SOC_NAMES = {
    "sdm710": "骁龙 710", "sdm710a": "骁龙 710", "sdm845": "骁龙 845",
    "sdm730": "骁龙 730", "sdm670": "骁龙 670", "sdm660": "骁龙 660",
    "sdm636": "骁龙 636", "sdm450": "骁龙 450", "sm8150": "骁龙 855",
    "sm8250": "骁龙 865", "sm8350": "骁龙 888", "sm8450": "骁龙 8 Gen 1",
    "sm8475": "骁龙 8+ Gen 1", "sm8550": "骁龙 8 Gen 2",
    "mt6765": "Helio G35", "mt6785": "Helio G90T", "mt6873": "天玑 1000",
    "mt6893": "天玑 1200", "mt6983": "天玑 9000", "tensor": "Google Tensor",
    "exynos2100": "Exynos 2100", "exynos2200": "Exynos 2200", "kirin990": "麒麟 990",
    "kirin9000": "麒麟 9000", "kona": "骁龙 865",
}

# GPU 频率 / 使用率候选节点（高通 kgsl 与 devfreq；多数零售机被 SELinux 限制，
# 非 root 读不到时返回 None，UI 显示"权限限制"提示而非阻塞采集）。
GPU_CLOCK_NODES = (
    "/sys/kernel/gpu/gpu_clock",
    "/sys/devices/platform/soc/5000000.qcom,kgsl-3d0/kgsl/kgsl-3d0/clock_mhz",
    "/sys/devices/platform/soc/3d00000.qcom,kgsl-3d0/kgsl/kgsl-3d0/clock_mhz",
    "/sys/class/kgsl/kgsl-3d0/clock_mhz",
    "/sys/class/kgsl/kgsl-3d0/gpuclk",
    "/sys/class/devfreq/5000000.qcom,kgsl-3d0/cur_freq",
    "/sys/class/devfreq/3d00000.qcom,kgsl-3d0/cur_freq",
)
GPU_BUSY_NODES = (
    "/sys/kernel/gpu/gpu_busy",
    "/sys/devices/platform/soc/5000000.qcom,kgsl-3d0/kgsl/kgsl-3d0/gpu_busy_percentage",
    "/sys/devices/platform/soc/3d00000.qcom,kgsl-3d0/kgsl/kgsl-3d0/gpu_busy_percentage",
    "/sys/class/kgsl/kgsl-3d0/gpu_busy_percentage",
    "/sys/class/kgsl/kgsl-3d0/devfreq/gpu_load",
    "/sys/class/kgsl/kgsl-3d0/gpubusy",
)


def _getprop(adb, serial, key):
    try:
        return adb_shell(adb, serial, ["getprop", key], timeout=8).strip()
    except ToolError:
        return ""


def fetch_chip_info(adb, serial, minimal=False):
    """汇总芯片信息：SoC 平台、CPU 核心数、GPU 型号、Android 版本、ABI。

    GPU 型号取自 SurfaceFlinger 的 GLES 描述行（无 root 也可读）；
    SoC 商用名由 ro.board.platform 映射（未收录时返回原始 platform）。
    一次 adb 往返完成（getprop 合并 + possible + SurfaceFlinger），
    全部字段尽力而为，缺失时为 None，不影响主采集。
    """
    props = {}
    cores = None
    gpu = None
    core_limits = []   # [(min_mhz, max_mhz), ...] 各核
    memory = {}
    root_uid = None
    su_path = ""
    gles = None
    in_meminfo = False
    script = (
        "for k in ro.board.platform ro.product.board ro.product.marketname "
        "ro.product.model ro.product.device ro.build.version.release "
        "ro.build.display.id ro.build.version.incremental ro.soc.model "
        "ro.product.cpu.abi ro.hardware ro.serialno; do "
        "v=$(getprop $k); echo $k=$v; done; "
        "echo MEMINFO; head -n 20 /proc/meminfo; "
        "echo ROOT_UID=$(id -u); echo SU_PATH=$(command -v su 2>/dev/null); "
        "p=$(cat /sys/devices/system/cpu/possible 2>/dev/null); echo POSSIBLE=$p; "
        "lo=${p%-*}; hi=${p#*-}; c=$lo; "
        "while [ $c -le $hi ]; do "
        "mx=$(cat /sys/devices/system/cpu/cpu$c/cpufreq/cpuinfo_max_freq 2>/dev/null || echo NA); "
        "mn=$(cat /sys/devices/system/cpu/cpu$c/cpufreq/cpuinfo_min_freq 2>/dev/null || echo NA); "
        "echo CORE$c=$mx,$mn; c=$((c+1)); done; "
        "echo GLES; "
        "dumpsys SurfaceFlinger | grep -m 1 'GLES:'; true")
    if minimal:
        # No renderer, memory or clock-range dump just to count CPU cores.
        script = ("for k in ro.board.platform ro.product.cpu.abi ro.build.version.release; do "
                  "echo $k=$(getprop $k); done; "
                  "read p </sys/devices/system/cpu/possible; echo POSSIBLE=$p")
    try:
        out = adb_shell(adb, serial, [script], timeout=20)
    except ToolError:
        out = ""
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        if line == "MEMINFO":
            in_meminfo = True
            continue
        if line.startswith("ROOT_UID="):
            root_uid = line.split("=", 1)[1].strip()
            in_meminfo = False
            continue
        if line.startswith("SU_PATH="):
            su_path = line.split("=", 1)[1].strip()
            continue
        if in_meminfo:
            key, sep, value = line.partition(":")
            if sep and key in ("MemTotal", "SwapTotal"):
                match = re.search(r"\d+", value)
                if match:
                    memory[key] = int(match.group())
            continue
        if "=" in line and line.split("=", 1)[0].startswith("ro."):
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()
        elif line.startswith("POSSIBLE="):
            rng = line.split("=", 1)[1].strip()
            if "-" in rng:
                lo, hi = rng.split("-", 1)
                try:
                    cores = int(hi.strip()) - int(lo.strip()) + 1
                except ValueError:
                    cores = None
        elif line.startswith("CORE"):
            body = line.split("=", 1)[1].strip()
            parts = body.split(",")
            vals = []
            for x in parts:
                x = x.strip()
                if x.lstrip("-").isdigit():
                    vals.append(round(int(x) / 1000.0, 1))
                else:
                    vals.append(None)
            if len(vals) >= 2 and vals[0] is not None and vals[1] is not None:
                core_limits.append((vals[1], vals[0]))   # (min, max) MHz
        elif "GLES:" in line:
            desc = line.split("GLES:", 1)[1].strip()
            gles = desc
            for part in desc.split(","):
                if "adreno" in part.lower() or "mali" in part.lower():
                    gpu = part.strip()
                    break
            if not gpu:
                gpu = desc.split(",")[0].strip()
    board = props.get("ro.board.platform") or props.get("ro.product.board")
    model = props.get("ro.product.marketname") or props.get("ro.product.model")
    android = props.get("ro.build.version.release")
    abi = props.get("ro.product.cpu.abi")
    hw = props.get("ro.hardware")
    soc = SOC_NAMES.get(board, board) if board else (hw or None)
    return {"soc": soc, "cores": cores, "gpu": gpu, "android": android,
            "abi": abi, "model": model, "core_limits": core_limits or None,
            "device_name": props.get("ro.product.marketname") or model,
            "device_type": props.get("ro.product.model"),
            "device_code": props.get("ro.product.device"),
            "cpu_info": props.get("ro.soc.model"),
            "rom": "/".join(x for x in (props.get("ro.build.display.id", "").replace(" test-keys", ""),
                                        props.get("ro.build.version.incremental", "")) if x),
            "serial_number": props.get("ro.serialno"), "opengl": gles,
            "ram_mb": round(memory["MemTotal"] / 1024.0) if "MemTotal" in memory else None,
            "swap_mb": round(memory["SwapTotal"] / 1024.0) if "SwapTotal" in memory else None,
            "root": "是" if root_uid == "0" else ("可能" if su_path else "否")}


def device_info_rows(info, gpu_freq=None):
    """设备详情表；频率范围来自 CPU cpufreq 节点，GPU 当前频率独立显示。"""
    info = info or {}
    limits = info.get("core_limits") or []
    groups = []
    for i, item in enumerate(limits):
        if groups and groups[-1][2] == item:
            groups[-1] = (groups[-1][0], i, item)
        else:
            groups.append((i, i, item))
    ranges = []
    clusters = []
    for start, end, (low, high) in groups:
        label = str(start) if start == end else "%d-%d" % (start, end)
        ranges.append("%s: %.0f-%.0f MHz" % (label, low, high))
        clusters.append("%s: %.0f MHz" % (label, high))
    ram = info.get("ram_mb")
    swap = info.get("swap_mb")
    return [
        ("Device Name", info.get("device_name")),
        ("Device Type", info.get("device_type")),
        ("Device Code", info.get("device_code")),
        ("OS", info.get("android")),
        ("CPU Type", info.get("soc")),
        ("CPU Info", info.get("cpu_info")),
        ("CPU Arch", info.get("abi")),
        ("CPU CoreNum", info.get("cores")),
        ("CPU Freq", "\n".join(ranges) if ranges else None),
        ("CPU Cluster", "\n".join(clusters) if clusters else None),
        ("GPU Type", info.get("gpu")),
        ("OpenGL", info.get("opengl")),
        ("GPU Freq", "%.0f MHz" % gpu_freq if gpu_freq is not None else "不可读"),
        ("Ram Size", "%.1f GiB" % (ram / 1024.0) if ram is not None else None),
        ("Swap", "%d MiB" % swap if swap is not None else None),
        ("Root", info.get("root")),
        ("SerialNum", info.get("serial_number")),
        ("Rom", info.get("rom")),
    ]


def fetch_cpu_all(adb, serial, cores, stat_prev=None, core_prev=None, fields="FK"):
    """一次 adb 往返读 CPU 各核心频率(MHz) + /proc/stat 差分使用率(%)。

    cores 来自 /sys/devices/system/cpu/possible（缺省 8）。
    scaling_cur_freq 单位 kHz，除以 1000 得 MHz；不可读的核填 None。
    使用率 = (1 - idle_inc / total_inc) x 100，首次调用只建立基线。
    返回 (freqs_mhz, stat_next, usage_pct|None, per_core_pct, core_stat_next)。
    """
    n = max(1, int(cores or 8))
    # adb shell 会把多参数按空格拼接且不保留引号，因此脚本必须作为单条命令字符串
    # 整体传递（设备端默认 shell 执行）；核心列表写死，避免依赖 seq。
    core_list = " ".join(str(i) for i in range(n))
    script = ""
    if "F" in fields:
        script += ("for c in %s; do f=/sys/devices/system/cpu/cpu$c/cpufreq/scaling_cur_freq; "
                   "if [ -r $f ] && read v < $f; then echo $v; else echo NA; fi; done; " % core_list)
    script += "echo STAT"
    if "K" in fields or "S" in fields:
        script += "; head -n %d /proc/stat" % (n + 1 if "K" in fields else 1)
    try:
        out = adb_shell(adb, serial, [script], timeout=10)
    except ToolError:
        return [], None, None, [], {}
    return parse_cpu_all(out, n, stat_prev, core_prev)


def parse_cpu_all(out, n, stat_prev=None, core_prev=None):
    freq_mhz, stat_next, usage = [], None, None
    core_next = {}
    core_usage = [None] * n
    saw_stat = False
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        if line == "STAT":
            saw_stat = True
            continue
        if not saw_stat:
            if line == "NA":
                freq_mhz.append(None)
            elif line.lstrip("-").isdigit():
                freq_mhz.append(round(int(line) / 1000.0, 1))
            else:
                freq_mhz.append(None)
        else:
            parts = line.split()
            if len(parts) >= 8 and parts[0] == "cpu":
                stat_next = [int(x) for x in parts[1:8]]
                if stat_prev is not None:
                    total = sum(stat_next) - sum(stat_prev)
                    idle = (stat_next[3] + stat_next[4]) - (stat_prev[3] + stat_prev[4])
                    if total > 0:
                        usage = min(100.0, max(0.0, (total - idle) * 100.0 / total))
            elif len(parts) >= 8 and re.fullmatch(r"cpu\d+", parts[0]):
                index = int(parts[0][3:])
                ticks = [int(x) for x in parts[1:8]]
                core_next[index] = ticks
                prev = (core_prev or {}).get(index)
                if index < n and prev:
                    total = sum(ticks) - sum(prev)
                    idle = (ticks[3] + ticks[4]) - (prev[3] + prev[4])
                    if total > 0:
                        core_usage[index] = round(min(100.0, max(
                            0.0, (total - idle) * 100.0 / total)), 1)
    return freq_mhz, stat_next, usage, core_usage, core_next


def fetch_gpu(adb, serial, gpu_type=None, frequency=True, usage=True):
    """GPU 当前频率(MHz) 与使用率(%)。

    高通节点：kgsl 的 clock_mhz / gpubusy（或 /sys/kernel/gpu/* 软链）；
    devfreq cur_freq 单位为 Hz（数值 >100000 时除以 1000）。
    KGSL gpubusy 输出 "busy elapsed"；gpu_busy_percentage 输出百分比整数。
    全部节点无权限时返回 (None, None)，调用方据此标记"系统权限限制"。
    """
    family = "mali" if "mali" in (gpu_type or "").lower() else "adreno"
    nodes = list(GPU_CLOCK_NODES if frequency else ()) + list(GPU_BUSY_NODES if usage else ())
    attributes = (["cur_freq"] if frequency else []) + (
        ["load", "gpu_load", "gpu_busy_percentage", "utilization", "busy_time", "total_time"]
        if usage else [])
    if family == "mali":
        if usage:
            nodes += ["/sys/class/misc/mali0/device/utilization", "/sys/devices/platform/gpu/utilization"]
        if frequency:
            nodes += ["/sys/class/misc/mali0/device/clock", "/sys/class/misc/mali0/device/cur_freq"]
    try:
        # cat 多个节点时，一个无权限/不存在就会返回非零，丢掉其它可读节点。
        # 逐节点标记输出，且最后保持成功状态。
        script = ("for f in %s; do [ -r \"$f\" ] || continue; "
                  "IFS= read -r v < \"$f\" 2>/dev/null; "
                  "[ -n \"$v\" ] && echo $f=$v; done; "
                  "for d in /sys/class/devfreq/*; do "
                  "case \"$d\" in *gpu*|*mali*|*kgsl*) "
                  "for n in %s; do "
                  "f=$d/$n; [ -r \"$f\" ] || continue; "
                  "IFS= read -r v < \"$f\" 2>/dev/null; "
                  "[ -n \"$v\" ] && echo $f=$v; done;; esac; done; true" %
                  (" ".join(nodes), " ".join(attributes)))
        out = adb_shell(adb, serial, [script], timeout=10)
    except ToolError:
        return None, None
    return parse_gpu_output(out, family)


def parse_gpu_output(out, family="adreno"):
    """解析带节点路径的 GPU 输出，保留部分节点可读时的指标。"""
    freq, busy = None, None
    devfreq = {}
    for line in out.splitlines():
        line = line.strip()
        if "=" not in line:
            continue
        path, value = line.split("=", 1)
        value = value.strip()
        is_devfreq = path.startswith("/sys/class/devfreq/") and any(
            tag in path.lower() for tag in ("gpu", "mali", "kgsl"))
        if is_devfreq:
            devfreq[path.rsplit("/", 1)[0], path.rsplit("/", 1)[1]] = value
        if (path in GPU_CLOCK_NODES or (is_devfreq and path.endswith("/cur_freq")) or
                (family == "mali" and path.endswith(("/clock", "/cur_freq")))) and freq is None and value.isdigit():
            v = int(value)
            # cur_freq/gpuclk 可为 Hz 或 kHz；clock_mhz 为 MHz。
            freq = round(v / 1e6 if v >= 100000000 else
                         v / 1000.0 if v >= 100000 else float(v), 1)
        busy_path = path in GPU_BUSY_NODES or (is_devfreq and path.endswith((
            "/utilization", "/load", "/gpu_load", "/gpu_busy_percentage"))) or (
                family == "mali" and path.endswith(("/utilization", "/load")) and
                ("mali0" in path or "/platform/gpu/" in path))
        if busy_path and busy is None:
            parts = value.split()
            if path.endswith(("/gpubusy", "/gpu_busy")) and len(parts) == 2 and all(p.isdigit() for p in parts):
                a, b = int(parts[0]), int(parts[1])
                # KGSL gpubusy 两列是 busy / elapsed，并非 busy / idle。
                if b > 0 and b >= a:
                    busy = round(a * 100.0 / b, 1)
            elif len(parts) == 1:
                pct_match = re.fullmatch(r"(\d+(?:\.\d+)?)%?", parts[0])
                if pct_match:
                    pct = float(pct_match.group(1))
                    if 0 <= pct <= 100:
                        busy = round(pct, 1)
    if busy is None:
        for (base, name), value in devfreq.items():
            if name != "busy_time" or not value.isdigit():
                continue
            total = devfreq.get((base, "total_time"), "")
            if total.isdigit() and int(total) >= int(value) and int(total) > 0:
                busy = round(int(value) * 100.0 / int(total), 1)
                break
    return freq, busy


def parse_proc_cpu_ticks(text, compact=False, include_start=False):
    """从 /proc/PID/stat 取 PID 与 utime+stime，兼容 comm 中的空格/括号。"""
    line = text.strip()
    end = line.rfind(")")
    if end < 0:
        return None
    try:
        pid = int(line.split("(", 1)[0].strip())
        fields = line[end + 1:].split()  # 首项是 field 3 (state)
        if compact:
            if len(fields) != 2:
                return None
            ticks, start = map(int, fields)
        else:
            ticks = int(fields[11]) + int(fields[12])
            start = int(fields[19]) if len(fields) > 19 else None
        return (pid, ticks, start) if include_start else (pid, ticks)
    except (IndexError, ValueError):
        return None


def _app_pid_shell(pkg):
    """Resolve main process, then a package subprocess if no exact name exists."""
    if not pkg or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", pkg):
        return "p=; "
    return ("p=$(pidof -s %s 2>/dev/null); set -- $p; p=$1; "
            "if [ -z \"$p\" ]; then p=$(ps -A -o PID,NAME 2>/dev/null | "
            "awk -v name='%s' '($2 == name || index($2, name \":\") == 1) "
            "{print $1; exit}'); fi; " % (pkg, pkg))


def fetch_app_pid(adb, serial, pkg, strict=False):
    if not pkg or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", pkg):
        return None
    try:
        out = adb_shell(adb, serial, [_app_pid_shell(pkg) + "echo $p; true"], timeout=10).strip()
        return int(out) if out.isdigit() else None
    except ToolError:
        if strict:
            raise
        return None


def fetch_app_cpu_ticks(adb, serial, pkg):
    """读取主进程 CPU jiffies；系统限制 /proc 时返回 None。"""
    if not pkg or not re.fullmatch(r"[A-Za-z0-9_.]+", pkg):
        return None
    script = _app_pid_shell(pkg) + "[ -n \"$p\" ] && cat /proc/$p/stat 2>/dev/null; true"
    try:
        return parse_proc_cpu_ticks(adb_shell(adb, serial, [script], timeout=10))
    except ToolError:
        return None


def parse_app_metrics_output(out, compact=False, include_start=False):
    """解析进程 stat/status 和 dumpsys battery；缺项独立返回 None。"""
    ticks, rss_mb, threads, temp_c, app_pid = None, None, None, None, None
    app_threads = {}
    section = None
    for line in out.splitlines():
        line = line.strip()
        if line in ("APP_PID", "APP_STAT", "APP_STATUS", "APP_THREADS", "BATTERY"):
            section = line
            continue
        if section == "APP_PID" and line.isdigit():
            app_pid = int(line)
        elif section == "APP_STAT" and ticks is None:
            ticks = parse_proc_cpu_ticks(line, compact, include_start)
        elif section == "APP_STATUS":
            match = re.match(r"VmRSS:\s*(\d+)\s*kB", line)
            if match:
                rss_mb = round(int(match.group(1)) / 1024.0, 1)
            match = re.match(r"Threads:\s*(\d+)", line)
            if match:
                threads = int(match.group(1))
        elif section == "APP_THREADS":
            stat = parse_proc_cpu_ticks(line, compact, include_start)
            start, end = line.find("("), line.rfind(")")
            if stat and 0 <= start < end:
                app_threads[stat[0]] = (line[start + 1:end],) + stat[1:]
        elif section == "BATTERY":
            match = re.match(r"temperature:\s*(-?\d+)", line, re.I)
            if match:
                value = int(match.group(1)) / 10.0
                if -20 <= value <= 100:
                    temp_c = round(value, 1)
    return ticks or ((app_pid, None) if app_pid is not None else None), rss_mb, threads, temp_c, app_threads


def fetch_app_metrics(adb, serial, pkg):
    """一次 ADB 往返读取应用 CPU/RSS、全部线程 CPU 基线及电池温度。"""
    script = (_app_pid_shell(pkg) + "echo APP_PID; echo $p; " +
              "if [ -n \"$p\" ]; then echo APP_STAT; cat /proc/$p/stat 2>/dev/null; "
              "echo APP_STATUS; grep -E '^(VmRSS|Threads):' /proc/$p/status 2>/dev/null; "
              "echo APP_THREADS; cat /proc/$p/task/*/stat 2>/dev/null; fi; "
              "echo BATTERY; dumpsys battery | grep -i 'temperature:'; true")
    try:
        return parse_app_metrics_output(adb_shell(adb, serial, [script], timeout=10))
    except ToolError:
        return None, None, None, None, {}


def parse_top_threads(out):
    """Fallback thread CPU percentages from Android toybox top -H output."""
    rows = []
    if "THREAD" not in out or "%CPU" not in out:
        return rows
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 12 or not parts[0].isdigit():
            continue
        state_at = next((i for i in range(7, min(len(parts) - 4, 10))
                         if parts[i] in ("R", "S", "D", "T", "Z", "I")), None)
        if state_at is None:
            continue
        try:
            cpu_pct = float(parts[state_at + 1].rstrip("%"))
            if 0 <= cpu_pct <= 800:
                rows.append([int(parts[0]), parts[-2], round(cpu_pct, 1)])
        except ValueError:
            continue
    return sorted(rows, key=lambda row: (-row[2], row[0]))


def fetch_top_threads(adb, serial, pid):
    try:
        out = adb_shell(adb, serial, ["top", "-H", "-b", "-n", "1", "-p", str(int(pid))],
                        timeout=10)
        return parse_top_threads(out)
    except (ToolError, ValueError):
        return []


def calculate_thread_cpu(prev, current, total_ticks, cores):
    """按 TID 差分计算全部应用线程 CPU；100% 表示占满一个核心。"""
    if not prev or not current or total_ticks <= 0:
        return []
    scale = float(cores or 1) * 100.0 / total_ticks
    result = []
    for tid, record in current.items():
        name, ticks = record[:2]
        previous = prev.get(tid)
        # Linux may reuse a TID and comm. Compare field 22 when available.
        if (previous and previous[0] == name and previous[2:] == record[2:]
                and ticks >= previous[1]):
            result.append([tid, name, round((ticks - previous[1]) * scale, 1)])
    return sorted(result, key=lambda item: (-item[2], item[0]))


def top_thread_series(rows, limit=5, recent_ms=15000):
    """从完整线程采样中选最近活跃的线程，保留其在当前窗口内的历史曲线。"""
    if not rows:
        return [], [], []
    latest = rows[-1][0]
    activity = {}
    names = {}
    for t_ms, samples in rows:
        if t_ms < latest - recent_ms:
            continue
        for tid, name, cpu_pct in samples:
            key = (int(tid), str(name))
            activity[key] = activity.get(key, 0.0) + float(cpu_pct)
            names[key] = "%s #%d" % (name, tid)
    chosen = sorted(activity, key=lambda key: (-activity[key], key[0]))[:limit]
    labels = [names[key] for key in chosen]
    timestamps = [row[0] for row in rows]
    columns = []
    for key in chosen:
        values = []
        for _t_ms, samples in rows:
            value = next((sample[2] for sample in samples
                          if (int(sample[0]), str(sample[1])) == key), None)
            values.append(value)
        columns.append(values)
    return timestamps, labels, columns


# Keep the original series indices for replay, including the original Swap PSS.
MEMORY_USAGE_LINES = (
    (1, "Memory (PSS)", "#e050d1"),
    (20, "SwapMemory (VmSwap)", "#4dd0e1"),
    (5, "Swap PSS", "#78b42d"),
    (10, "PrivateDirty", "#ff8c48"),
    (11, "PrivateClean", "#46c6c1"),
    (6, "VirtualMemory", "#5687e5"),
    (21, "AvailableMemory (Android)", "#f77eb6"),
    (12, "MemAvailable (整机)", "#e2ae37"),
    (13, "JavaHeap (PSS)", "#ae6de3"),
)

DEVICE_MEMORY_QUERY = "grep -E '^(MemAvailable|MemFree|Cached):' /proc/meminfo 2>/dev/null; "
THERMAL_LINES = (("电池", "#ff6b6b"), ("CPU最高", "#ff9d3d"),
                 ("GPU最高", "#c792ea"), ("CPU (cpuss-0)", "#4dd0e1"))


def parse_meminfo_summary(out):
    """解析 dumpsys meminfo 的进程内存、分类 PSS 及 /proc 补充数据。"""
    values = {}
    system_kib = {}
    in_summary = False
    table_keys = {"Native Heap": "native", "Dalvik Heap": "dalvik_heap",
                  "Dalvik Other": "dalvik_other", "Stack": "stack",
                  "Cursor": "cursor", "Ashmem": "ashmem", "Other dev": "other_dev",
                  "Gfx dev": "gfx", "EGL mtrack": "egl",
                  "GL mtrack": "gl_mtrack", "Unknown": "unknown"}
    for line in out.splitlines():
        item = line.strip()
        if not in_summary:
            match = re.match(r"(.+?)\s+(\d+)(?:\(\d+\))?\s+"
                             r"(\d+)(?:\(\d+\))?\s+(\d+)(?:\(\d+\))?\s+"
                             r"(\d+)(?:\(\d+\))?\s+(\d+)(?:\(\d+\))?(?:\s|$)", item)
            if match:
                label = match.group(1)
                if label in table_keys:
                    values[table_keys[label]] = round(int(match.group(2)) / 1024.0, 1)
                elif label == "TOTAL":
                    values["private_dirty"] = round(int(match.group(3)) / 1024.0, 1)
                    values["private_clean"] = round(int(match.group(4)) / 1024.0, 1)
        match = re.match(r"VmSize:\s*(\d+)\s*kB", item)
        if match:
            values["vss"] = round(int(match.group(1)) / 1024.0, 1)
        match = re.match(r"VmSwap:\s*(\d+)\s*kB", item)
        if match:
            values["vm_swap"] = round(int(match.group(1)) / 1024.0, 1)
        match = re.fullmatch(r"(MemAvailable|MemFree|Cached):\s*(\d+)\s*kB", item)
        if match:
            system_kib[match.group(1)] = int(match.group(2))
        if item == "App Summary":
            in_summary = True
            continue
        if item == "Objects":
            in_summary = False
        if in_summary:
            for label, key in (("Native Heap:", "native"),
                               ("Graphics:", "graphics"),
                               ("Java Heap:", "java_heap")):
                if item.startswith(label):
                    match = re.search(r"\d+", item[len(label):])
                    if match:
                        # Native Heap 的表格 PSS 与其他分类同口径，优先保留。
                        if key not in values:
                            values[key] = round(int(match.group()) / 1024.0, 1)
        match = re.search(r"TOTAL PSS:\s*(\d+)\s+TOTAL RSS:\s*(\d+)\s+"
                          r"TOTAL SWAP PSS:\s*(\d+)", item)
        if match:
            for key, raw in zip(("pss", "rss", "swap_pss"), match.groups()):
                values[key] = round(int(raw) / 1024.0, 1)
    if "egl" in values or "gl_mtrack" in values:
        values["gl"] = round(values.get("egl", 0) + values.get("gl_mtrack", 0), 1)
    if "MemAvailable" in system_kib:
        values["available_memory"] = round(system_kib["MemAvailable"] / 1024.0, 1)
    # Android 14 Process.getFreeMemory sums the raw KiB. PerfDog reports whole MiB.
    if "MemFree" in system_kib and "Cached" in system_kib:
        values["android_avail"] = (system_kib["MemFree"] + system_kib["Cached"]) // 1024
    return values


def fetch_meminfo_summary(adb, serial, pid):
    if not pid:
        return {}
    try:
        script = ("dumpsys meminfo %d; grep -E '^(VmSize|VmSwap):' /proc/%d/status 2>/dev/null; " %
                  (int(pid), int(pid))) + DEVICE_MEMORY_QUERY + "true"
        return parse_meminfo_summary(adb_shell(adb, serial, [script], timeout=10))
    except (ToolError, ValueError):
        return {}


def parse_thermal_output(out):
    """保留最高温，并单独记录按类型而非节点序号识别的 cpuss-0。"""
    groups = {"cpu": [], "gpu": [], "battery": []}
    cpuss = None
    for line in out.splitlines():
        parts = line.strip().split()
        if len(parts) != 3 or not parts[0].startswith("thermal_zone"):
            continue
        name = parts[1].lower()
        try:
            raw = float(parts[2])
        except ValueError:
            continue
        value = raw / 1000.0 if abs(raw) > 1000 else raw
        if not 10.0 <= value <= 150.0:
            continue
        if re.match(r"^cpu(?:ss)?(?:[-_0-9]|$)", name):
            groups["cpu"].append(value)
            if name == "cpuss-0":
                # Keep the whole-degree reading separate from the rounded peak.
                cpuss = int(value)
        elif name.startswith(("gpu", "gpuss")):
            groups["gpu"].append(value)
        elif name in ("battery", "batt_temp", "battery_therm"):
            groups["battery"].append(value)
    result = {key: round(max(vals), 1) for key, vals in groups.items() if vals}
    if cpuss is not None:
        result["cpuss_0"] = cpuss
    return result


def discover_thermal_nodes(adb, serial):
    """Cache only CPU/GPU/battery zones; reading all zones each second is slow."""
    script = ("for z in /sys/class/thermal/thermal_zone*; do "
              "[ -r \"$z/type\" ] || continue; "
              "IFS= read -r t < \"$z/type\"; "
              "echo \"${z##*/} $t\"; done; true")
    try:
        out = adb_shell(adb, serial, [script], timeout=10)
    except ToolError:
        return []
    nodes = []
    for line in out.splitlines():
        parts = line.strip().split()
        if len(parts) != 2 or not re.fullmatch(r"thermal_zone\d+", parts[0]):
            continue
        name = parts[1].lower()
        if (re.match(r"^cpu(?:ss)?(?:[-_0-9]|$)", name) or name.startswith("gpu") or
                name in ("battery", "batt_temp", "battery_therm")):
            nodes.append((parts[0], parts[1]))
    return nodes


def fetch_thermal(adb, serial, nodes=None):
    if nodes is None:
        nodes = discover_thermal_nodes(adb, serial)
    if not nodes:
        return {}
    script = ("for pair in %s; do "
              "z=${pair%%:*}; t=${pair#*:}; f=/sys/class/thermal/$z/temp; "
              "[ -r \"$f\" ] || continue; IFS= read -r v < \"$f\"; "
              "echo \"$z $t $v\"; done; true" %
              " ".join(shlex.quote("%s:%s" % pair) for pair in nodes))
    try:
        return parse_thermal_output(adb_shell(adb, serial, [script], timeout=10))
    except ToolError:
        return {}


# ---------------------------------------------------------------- 会话保存 / 加载

def default_session_path(pkg, layer):
    tag = pkg or layer or "session"
    tag = re.sub(r"[^0-9A-Za-z._-]", "_", tag)[:40]
    now = time.time()
    return "%s_%s_%03d.json" % (
        tag, time.strftime("%Y%m%d_%H%M%S", time.localtime(now)), int(now * 1000) % 1000)


def new_session_path(directory, pkg, layer):
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, default_session_path(pkg, layer))


def session_export_stem(save_path, pkg, layer):
    """Reuse the session name for exports, including legacy fps_ sessions."""
    name = os.path.basename(save_path or default_session_path(pkg, layer))
    stem = os.path.splitext(name)[0]
    stem = re.sub(r"(?i)^fps_", "", stem)
    return stem or os.path.splitext(default_session_path(pkg, layer))[0]


def save_session(path, meta, series):
    """保存会话 JSON（含元数据 + 帧序列 + FPS 点 + 功耗序列），支持 --load 回放。"""
    payload = {"version": 2, "meta": meta, "series": series}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    return path


def load_session(path):
    """加载会话 JSON。返回 (meta, series)。"""
    with open(path, "r", encoding="utf-8") as f:
        payload = json.load(f)
    if not isinstance(payload, dict):
        raise ToolError("不是 MobilePerfMonitor 会话文件: %s" % path)
    if payload.get("version") != 2:
        raise ToolError("会话文件版本不支持: %s" % path)
    meta, series = payload.get("meta"), payload.get("series")
    if not isinstance(meta, dict) or not isinstance(series, dict):
        raise ToolError("记录文件缺少设备信息或采样序列: %s" % path)
    return meta, series


def recent_session_files(data_dir, remembered=(), limit=12):
    """Recent JSON sessions from the data directory and explicitly opened files."""
    paths = []
    try:
        with os.scandir(data_dir) as entries:
            paths = sorted((entry.path for entry in entries
                            if entry.is_file() and entry.name.lower().endswith(".json")),
                           key=os.path.getmtime, reverse=True)
    except OSError:
        pass
    seen, result = set(), []
    for path in list(remembered) + paths:
        if not isinstance(path, str) or not os.path.isfile(path):
            continue
        key = os.path.normcase(os.path.abspath(path))
        if key not in seen:
            seen.add(key)
            result.append(path)
        if len(result) >= limit:
            break
    return result


def slice_session_series(series, t0, t1, report=None):
    """Keep samples in [lo,hi), complete FPS windows and clipped interval marks."""
    lo, hi = sorted((float(t0), float(t1)))
    result = dict(series)
    frames = [(t, value) for t, value in zip(series.get("t_ms", []),
                                               series.get("frame_ms", []))
              if lo <= t < hi]
    result["t_ms"] = [t for t, _value in frames]
    result["frame_ms"] = [value for _t, value in frames]
    if report is None:
        source = "timestats" if series.get("timestats_samples") else "latency"
        report = frame_report(series, {"source": source}, session_origin(series), lo, hi)
    result["fps_ts_ms"] = report["fps_t"]
    result["fps"] = report["fps"]
    for key, values in series.items():
        if key in ("t_ms", "frame_ms", "fps_ts_ms", "fps"):
            continue
        if key == "timestats_samples":
            result[key] = report["timestats_samples"]
        elif key in ("tags", "annotations"):
            result[key] = [tag for tag in values if lo <= float(tag["t"]) < hi]
        elif key == "interval_marks":
            clipped = []
            for mark in values:
                start = float(mark["start_ms"])
                end = float(mark["end_ms"]) if mark.get("end_ms") is not None else hi
                if start < hi and end > lo:
                    item = dict(mark)
                    item["start_ms"] = max(start, lo)
                    item["end_ms"] = min(end, hi)
                    clipped.append(item)
            result[key] = clipped
        else:
            result[key] = [row for row in values if row and lo <= float(row[0]) < hi]
    return result


def session_origin(series):
    starts = [v[0] if k in ("t_ms", "fps_ts_ms") else v[0][0] for k, v in series.items()
              if v and k not in ("frame_ms", "fps", "annotations", "tags", "interval_marks")]
    return min(starts, default=0)


def select_session(meta, series, start, end):
    """Save the original grid and detector state without exporting out-of-range frames."""
    lo, hi = sorted((start, end))
    origin = meta.get("fps_origin_ms", session_origin(series))
    report = frame_report(series, meta, origin, lo, hi)
    clipped = dict(meta, selected_range_ms=[lo, hi])
    if report["windows"]:
        clipped.update(fps_origin_ms=origin, frame_context=report["context"])
    return clipped, slice_session_series(series, lo, hi, report)


# ---------------------------------------------------------------- UI 采集中枢

THERMAL_STATUS_NAMES = ("正常", "轻微限频", "中度限频", "严重限频",
                        "临界", "紧急", "即将关机")
INTERVAL_MARK_COLORS = ("#994d62", "#3f679d", "#81619c", "#447d70",
                        "#9b6d3f", "#6b789c", "#9a5b45", "#547b49")


def parse_device_status_output(out):
    """Parse live system status, never substitute settings for actual brightness."""
    result = {"thermal_status": None, "brightness_pct": None,
              "refresh_hz": None, "battery_level": None, "cpu_limits": []}
    for line in out.splitlines():
        line = line.strip()
        match = re.search(r"Thermal Status:\s*([0-6])\b", line)
        if match:
            result["thermal_status"] = int(match.group(1))
        # Android Thermal HAL types 0/1 are CPU/GPU. Cached values are a
        # fallback on builds that restrict /sys/class/thermal to system apps.
        if "Current temperatures from HAL" in line:
            result.pop("sensor_temps", None)
        match = re.search(r"Temperature\{mValue=(-?\d+(?:\.\d+)?),\s*mType=([01])\b", line)
        if match and 10 <= float(match.group(1)) <= 150:
            sensor = ("cpu", "gpu")[int(match.group(2))]
            temps = result.setdefault("sensor_temps", {})
            temps[sensor] = max(temps.get(sensor, 0), round(float(match.group(1)), 1))
        match = re.search(r"mCachedBrightnessInfo\.brightness=([0-9.]+)", line)
        if match:
            result["brightness_pct"] = round(float(match.group(1)) * 100, 1)
        match = re.search(r"\blevel:\s*(\d+)\b", line)
        if match:
            result["battery_level"] = min(100, int(match.group(1)))
        match = re.match(r"CPU(\d+)=(\d+)$", line)
        if match:
            index = int(match.group(1))
            while len(result["cpu_limits"]) <= index:
                result["cpu_limits"].append(None)
            result["cpu_limits"][index] = round(int(match.group(2)) / 1000.0, 1)
        match = re.match(r"CPU_POLICY(\d+)=(\d+)$", line)
        if match:
            index = int(match.group(1))
            while len(result["cpu_limits"]) <= index:
                result["cpu_limits"].append(None)
            if result["cpu_limits"][index] is None:
                result["cpu_limits"][index] = round(int(match.group(2)) / 1000.0, 1)
        if "DisplayDeviceInfo{" in line:
            active = re.search(r"\bmodeId\s+(\d+)", line)
            if active:
                mode = re.search(r"\{id=%s,\s*width=\d+,\s*height=\d+,\s*fps=([0-9.]+)" %
                                 re.escape(active.group(1)), line)
                if mode:
                    result["refresh_hz"] = round(float(mode.group(1)), 1)
    return result


def device_status_script(needs, cores):
    script = ""
    if "thermal_status" in needs:
        script += ("dumpsys thermalservice | grep -E 'Thermal Status:|Current temperatures from HAL|"
                   "Temperature\\{mValue='; ")
    if needs & {"brightness", "refresh_rate"}:
        script += "dumpsys display | grep -E 'DisplayDeviceInfo\\{|mCachedBrightnessInfo.brightness='; "
    if "battery_level" in needs:
        script += "dumpsys battery | grep 'level:'; "
    if "cpu_limits" in needs:
        script += ("for c in %s; do f=/sys/devices/system/cpu/cpu$c/cpufreq/scaling_max_freq; "
                   "[ -r $f ] && read v < $f && echo CPU$c=$v; done; "
                   "for p in /sys/devices/system/cpu/cpufreq/policy*; do "
                   "f=$p/scaling_max_freq; [ -r $f ] && read v < $f || continue; "
                   "read cpus < $p/related_cpus || continue; for c in $cpus; do "
                   "echo CPU_POLICY$c=$v; done; done; " %
                   " ".join(str(i) for i in range(max(1, int(cores or 8)))))
    return script


def fetch_device_status(adb, serial, cores, needs=android_sampler.BASE):
    script = device_status_script(needs, cores) + "true"
    result = parse_device_status_output(adb_shell(adb, serial, [script], timeout=15))
    result["cpu_limits"].extend([None] * max(0, int(cores or 8) - len(result["cpu_limits"])))
    return result


def fetch_package_uid(adb, serial, pkg):
    """Return the exact installed package UID (shared UID traffic is shared)."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", pkg or ""):
        return None
    out = adb_shell(adb, serial, ["cmd", "package", "list", "packages", "-U", pkg], timeout=8)
    match = re.search(r"^package:%s\s+uid:(\d+)\s*$" % re.escape(pkg), out, re.M)
    return int(match.group(1)) if match else None


def fetch_network_bytes(adb, serial, uid, clock=None):
    """Force a netstats poll, then sum untagged UID histories into byte counters."""
    script = ("dumpsys netstats --poll >/dev/null 2>&1; "
              "dumpsys netstats detail | awk -v target=%d '"
              "/^UID stats:/{section=1;found=1;next} "
              "/^UID tag stats:/{section=0;take=0} "
              "section && /^  ident=/{take=(index($0,\"uid=\" target \" \") "
              "&& index($0,\"tag=0x0\"))} "
              "take && /st=/{for(i=1;i<=NF;i++){"
              "if($i ~ /^rb=/)rx+=substr($i,4); "
              "if($i ~ /^tb=/)tx+=substr($i,4)}} "
              "END{if(found)printf \"%%.0f %%.0f\\n\",rx,tx}'" % int(uid))
    sent = time.time() * 1000
    out = adb_shell(adb, serial, [script + ("; " + android_sampler.UPTIME if clock else "")], timeout=15)
    match = re.fullmatch(r"\s*(\d+)\s+(\d+)\s*", out.partition("MPM_BOOT=")[0])
    if match:
        values = (int(match[1]), int(match[2]))
        if clock:
            return values + (android_sampler.shell_time(out, clock, sent, time.time() * 1000),)
        return values


def network_rate_kib(prev, current):
    """Convert monotonic UID byte counters to KiB/s using actual sample time."""
    if not prev or not current or current[0] <= prev[0]:
        return None
    delta_rx, delta_tx = current[1] - prev[1], current[2] - prev[2]
    if delta_rx < 0 or delta_tx < 0:
        return None
    seconds = (current[0] - prev[0]) / 1000.0
    return round(delta_rx / seconds / 1024.0, 2), round(delta_tx / seconds / 1024.0, 2)

class CollectorHub:
    """后台采集线程 + 跨线程数据共享。

    latency 提供逐帧时间戳；timestats 提供周期聚合 FPS。
    UI 拉取/刷新粒度由 interval 控制，不等于实际系统采样率。
    """

    def __init__(self, source, layer, pkg, interval, window_s, adb, serial, power=True):
        self.source = source
        self.layer = layer
        self.pkg = pkg
        self.interval = normalize_sample_interval(interval)
        self.window_s = float(window_s)
        self.adb = adb
        self.serial = serial
        self.power_requested = power
        self.collect_power = power
        self._power_prev = None      # dumpsys 差分状态 (t, charge_counter)
        self._power_change = None    # (t, charge_counter, vol) 上次 counter 变化点
        self._last_charge = None     # 上次 counter 读数
        self._bs_prev = None         # batterystats 估算 (t, uid_sum_mah)
        self._last_bs_s = 0.0        # batterystats 采样节流（秒）
        self._last_counter_s = 0.0   # Charge counter 最后更新时间（秒）
        self._power_sysfs_failed = False  # sysfs 电池节点不可读后不再重复探测
        self._last_layer_probe_s = 0.0
        self.lock = threading.Lock()
        self._changed = threading.Condition(self.lock)
        self._pid_lock = threading.Lock()
        self._pid_time = 0.0
        self._jobs = {}
        self.required = android_sampler.BASE
        self._active = frozenset()
        self._epochs = {}
        self.sample_breaks = {}
        self._system_session = None
        self.device_clock = android_sampler.DeviceClock()
        self._frame_generation = None
        self._clock_attempted = False
        self._gpu_probe_at = self._system_retry_at = 0.0
        self._device_epochs = {}
        self._thermal_fallback = {}
        self._fps_job = self._network_job = None
        self.frames = deque()          # (t_ms, present_ns, frame_time_ms)
        self.fps_points = deque()      # (t_ms, fps)
        self.timestats_samples = deque()  # (t_ms, total, avg_fps, histogram, sampled_s)
        self.power_points = deque()    # (t_ms, current_uA, voltage_uV, discharge_mW, capacity, source)
        self.power_note = None
        self.gpu_points = {key: deque() for key in gpu_counters.METRICS}
        self.gpu_read_coverage = deque()
        self.polygon_windows = deque()
        self.gpu_selection = frozenset(gpu_counters.METRICS)
        self.gpu_breaks = {}
        self._gpu_recorded_names = {}
        self._gpu_collecting = False
        self._gpu_received = False
        self.gpu_monitor = None
        self.gpu_feed_path = ""
        self.gpu_device_id = ""
        self._gpu_thread = None
        self.started_at = time.time()
        self.total_frames = 0
        self.running = False
        self._paused = False
        self.error = None
        self.warning = None
        self.refresh_ms = REFRESH_MS_DEFAULT
        self.replay_meta = None
        self.replay_series = None
        self.last_present = None
        self.latency_col = 1          # SurfaceFlinger actualPresentTime
        self._frame_offset_ms = None
        self._sec_start = None
        self._sec_count = 0
        self._thread = None
        self._aux_thread = None
        self._memory_thread = None
        self._network_thread = None
        self.chip_info = None          # fetch_chip_info 结果（首轮采集时获取）
        self.cores = None              # CPU 核心数（来自 possible，缺省 8）
        self.cpu_freq_points = deque()   # (t_ms, [freq_mhz, ...]) 每核一条
        self.cpu_core_usage_points = deque() # (t_ms, [usage_pct, ...]) 每核一条
        self.cpu_usage_points = deque()  # (t_ms, usage_pct)
        self.app_cpu_points = deque()    # (t_ms, app_pct; 100%=one CPU core)
        self.app_rss_points = deque()    # (t_ms, resident MiB)
        self.app_thread_points = deque() # (t_ms, thread count)
        # 前 9 个内存列保持旧会话索引兼容；其余为 PerfDog 风格的 Usage/Detail 曲线。
        self.app_memory_points = deque() # (t, PSS, RSS, Native, Graphics, SwapPss, VSS, GL, Unknown, GFX, Dirty, Clean, MemAvailable, Java, Dalvik, DalvikOther, Stack, Cursor, Ashmem, OtherDev, VmSwap, Android availMem), MiB
        self.thread_cpu_points = deque() # (t_ms, [[tid, name, cpu_pct], ...])
        self.battery_temp_points = deque() # (t_ms, Celsius)
        self.thermal_points = deque()    # (t_ms, battery, CPU max, GPU max[, cpuss-0]), Celsius
        self.thermal_status_points = deque() # (t_ms, Android throttling status 0-6)
        self.brightness_points = deque() # (t_ms, actual display brightness %)
        self.refresh_points = deque() # (t_ms, active display mode Hz)
        self.battery_level_points = deque() # (t_ms, battery level %)
        self.cpu_limit_points = deque() # (t_ms, [scaling_max_freq MHz per core])
        self._thermal_nodes = None
        self._app_cpu_prev = None        # (pid, process_ticks, start_time)
        self._thread_cpu_prev = None      # (pid, {tid: (name, ticks, start_time)})
        self._latest_app_pid = None
        self.app_process_available = None
        self.app_memory_available = None
        self._latest_battery_temp = None
        self.gpu_freq_points = deque()   # (t_ms, mhz)
        self.gpu_usage_points = deque()  # (t_ms, pct)
        self.network_points = deque()    # (t_ms, rx KiB/s, tx KiB/s, rx bytes, tx bytes)
        self.network_available = None
        self._network_uid = None
        self._network_prev = None       # (t_ms, rx bytes, tx bytes)
        self.gpu_available = None        # None=未探测 True/False
        self.gpu_freq_available = None
        self.gpu_usage_available = None
        self._stat_prev = None           # /proc/stat 差分基线
        self._core_stat_prev = {}        # /proc/stat 各核心差分基线
        self._chip_fetched = self._chip_minimal = False

    # -- 生命周期

    def start(self):
        if self.replay_series is not None:
            return
        with self.lock:
            if self.running:
                return
            self.running = True
            self._update_jobs()
            self._start_gpu_counters()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._aux_thread = threading.Thread(target=self._run_aux, daemon=True)
        self._aux_thread.start()
        self._memory_thread = threading.Thread(target=self._run_memory, daemon=True)
        self._memory_thread.start()
        self._network_thread = threading.Thread(target=self._run_network, daemon=True)
        self._network_thread.start()

    def set_gpu_counters(self, metrics):
        """Apply the latest Android selection without blocking Tk on ADB shutdown."""
        selected = frozenset(metrics)
        if not selected.issubset(self.gpu_points):
            raise ValueError("unknown GPU metric")
        with self.lock:
            if (self.replay_series is not None or self.source == "ios"
                    or selected == self.gpu_selection):
                return
            self.gpu_selection = selected
            if self._gpu_collecting and self.gpu_monitor is not None:
                # collect() drains the KGSL shutdown report and releases its
                # producer before the worker starts the last requested set.
                self.gpu_monitor.stopped.set()
            elif self.running:
                self._start_gpu_counters()

    def _start_gpu_counters(self):
        selected = self.gpu_selection
        if (not selected or self.paused or self._gpu_collecting or not self.running
                or self.source == "ios" or self.replay_series is not None):
            return
        first = set(selected)
        if self.gpu_feed_path:
            monitor = gpu_feed.LiveCounters(self.gpu_feed_path, self.gpu_device_id or self.serial,
                                            metrics=selected)
        else:
            monitor = gpu_counters.GpuCounters(self.adb, self.serial, log=write_ui_log,
                                               metrics=selected,
                                               on_kgsl_restart=lambda: first.update(selected))
            if android_sampler.fields(self.required) or self.required & {"power", "current", "fps"}:
                monitor.device_clock = self.device_clock
        self.gpu_monitor = monitor
        self._gpu_collecting = True
        self._gpu_received = False

        def emit(t, values):
            with self.lock:
                if (not self.running or self.paused or self.gpu_monitor is not monitor
                        or monitor.stopped.is_set()):
                    return
                for key, value in values.items():
                    if key not in selected:
                        continue
                    if key in first:
                        first.remove(key)
                        if self.gpu_points[key]:
                            self.gpu_breaks.setdefault(key, []).append(t)
                    self.gpu_points[key].append((t, value))
                    self._gpu_received = True
                    if key in monitor.names:
                        self._gpu_recorded_names[key] = monitor.names[key]
                    if key == POLYGON_RATE and getattr(monitor, "source", None) in gpu_counters.kgsl.SOURCES:
                        width = monitor.kgsl_startup.get("timing", {}).get("polygon_window_ms")
                        if width:
                            self.polygon_windows.append((t, width))
                if (gpu_counters.kgsl.READ_RATE in selected
                        and getattr(monitor, "source", None) == gpu_counters.kgsl.SOURCE_730):
                    timing = monitor.kgsl_startup.get("timing", {})
                    if "axi_coverage_pct" in timing:
                        self.gpu_read_coverage.append((t, timing["axi_coverage_pct"]))

        def run():
            try:
                monitor.collect(lambda: self.interval, emit)
            finally:
                with self.lock:
                    self._gpu_collecting = False
                    if (self.gpu_monitor is monitor and monitor.stopped.is_set()
                            and self.running and self.gpu_selection):
                        self._start_gpu_counters()

        self._gpu_thread = threading.Thread(target=run, daemon=True)
        self._gpu_thread.start()

    def can_retry_gpu_counters(self):
        return (self.running and not self.paused and self.replay_series is None
                and bool(self.gpu_selection) and not self._gpu_collecting
                and self._gpu_thread is not None and not self._gpu_thread.is_alive()
                and not self._gpu_received)

    def retry_gpu_counters(self):
        # The previous worker must have released its producer before rediscovery.
        with self.lock:
            if not self.can_retry_gpu_counters():
                return False
            self._start_gpu_counters()
            return True

    def _join_gpu_counters(self):
        thread = self._gpu_thread
        if thread is not None:
            thread.join(timeout=3)
            if thread.is_alive():
                return False
            if self._gpu_thread is thread:
                self._gpu_thread = None
        return True

    def configure(self, **kw):
        """UI hot-switch: update params and clear old data (thread keeps running)."""
        with self.lock:
            for k, v in kw.items():
                if v is not None and hasattr(self, k):
                    setattr(self, k, v)
            self.interval = normalize_sample_interval(self.interval)
            self.frames.clear()
            self.fps_points.clear()
            self.timestats_samples.clear()
            self.power_points.clear()
            self.power_note = None
            if self.gpu_monitor:
                self.gpu_monitor.stopped.set()
                self.gpu_monitor = None
            for points in self.gpu_points.values():
                points.clear()
            self.gpu_read_coverage.clear()
            self.polygon_windows.clear()
            self.gpu_breaks.clear()
            self.sample_breaks.clear()
            self._device_epochs = {}
            self.device_clock = android_sampler.DeviceClock()
            self._frame_generation = self._frame_offset_ms = None
            self._clock_attempted = False
            self._thermal_fallback = {}
            self._gpu_probe_at = self._system_retry_at = self._pid_time = 0.0
            self._fps_job = self._network_job = None
            self._gpu_recorded_names.clear()
            self._gpu_received = False
            self._power_prev = None
            self._power_change = None
            self._last_charge = None
            self._bs_prev = None
            self._last_bs_s = 0.0
            self._last_counter_s = 0.0
            self.total_frames = 0
            self.error = None
            self.warning = None
            self.refresh_ms = REFRESH_MS_DEFAULT
            self.last_present = None
            self._sec_start = None
            self._sec_count = 0
            self._last_layer_probe_s = 0.0
            self._power_sysfs_failed = False
            self.collect_power = self.power_requested
            self.started_at = time.time()
            self.replay_series = None
            self.replay_meta = None
            self.cpu_freq_points.clear()
            self.cpu_core_usage_points.clear()
            self.cpu_usage_points.clear()
            self.app_cpu_points.clear()
            self.app_rss_points.clear()
            self.app_thread_points.clear()
            self.app_memory_points.clear()
            self.thread_cpu_points.clear()
            self.battery_temp_points.clear()
            self.thermal_points.clear()
            self.thermal_status_points.clear()
            self.brightness_points.clear()
            self.refresh_points.clear()
            self.battery_level_points.clear()
            self.cpu_limit_points.clear()
            self._thermal_nodes = None
            self._app_cpu_prev = None
            self._thread_cpu_prev = None
            self._latest_app_pid = None
            self.app_process_available = None
            self.app_memory_available = None
            self._latest_battery_temp = None
            self.gpu_freq_points.clear()
            self.gpu_usage_points.clear()
            self.network_points.clear()
            self.network_available = None
            self._network_uid = None
            self._network_prev = None
            self.chip_info = None
            self.cores = None
            self.gpu_available = None
            self.gpu_freq_available = None
            self.gpu_usage_available = None
            self._stat_prev = None
            self._core_stat_prev = {}
            self._chip_fetched = self._chip_minimal = False

    def restart(self):
        """Restart the collector thread with current params (UI start button)."""
        self.stop()
        for name in ("_thread", "_aux_thread", "_memory_thread", "_network_thread"):
            worker = getattr(self, name)
            if worker is not None:
                worker.join(timeout=3)
                if worker.is_alive():
                    raise ToolError("上一次采集尚未结束，请稍后重试")
                setattr(self, name, None)
        if not self._join_gpu_counters():
            raise ToolError("上一次 GPU 采集仍在结束中，请稍后重试")
        self.start()

    def stop(self):
        with self.lock:
            self.running = False
            self._active = frozenset()
            self._update_jobs()
            if self.gpu_monitor:
                self.gpu_monitor.stopped.set()

    def _run(self):
        try:
            # A recording can start without FPS. Defer the auto probe until
            # a frame chart actually needs it, even after a hot switch.
            while self.source == "auto":
                with self._changed:
                    self._changed.wait_for(lambda: not self.running or self._jobs["frames"])
                    if not self.running:
                        return
                    job = self._jobs["frames"]
                try:
                    if not self.layer and self.pkg:
                        self.layer, _ = pick_layer(self.adb, self.serial, self.pkg)
                    if not self._current("frames", job):
                        continue
                    _, rows = fetch_latency(self.adb, self.serial, self.layer)
                except ToolError as exc:
                    if adb_disconnected(exc):
                        raise
                    rows = []
                if self._current("frames", job):
                    self.source = "latency" if len(present_times(rows)) >= 2 else "timestats"
            if self.source == "timestats":
                self._run_timestats()
            else:
                self._run_latency()
        except Exception as exc:  # noqa: BLE001
            # Never let a worker exception disappear without reaching the UI.
            self.error = "采集线程异常: %s" % exc
            self.stop()

    def _update_jobs(self):
        """Called with the hub lock. Unchanged jobs keep their cadence and baselines."""
        active = self.required if self.running and not self.paused else frozenset()
        previous = self._active
        self._active = active
        now = time.time() * 1000
        for key in previous - active:
            self._epochs[key] = self._epochs.get(key, 0) + 1
            self.sample_breaks.setdefault(key, []).append(now)
        for name, keys in (("frames", {"fps"}), ("device", android_sampler.DEVICE),
                           ("detail", android_sampler.MEMORY | android_sampler.STATUS),
                           ("network", {"network"})):
            request = active.intersection(keys)
            if self._jobs.get(name) != request:
                self._jobs[name] = request
        if self._system_session and not (android_sampler.fields(active) or active & {"power", "current"}):
            self._system_session.transport.stopped.set()
        if "thermal_status" not in active:
            self._thermal_fallback.clear()
        self._changed.notify_all()

    def set_charts(self, keys):
        """Select actual Android inputs, including dependencies of per-frame charts."""
        if self.replay_series is not None or self.source == "ios":
            return
        selected = frozenset(keys)
        needs = android_sampler.required(selected, FRAME_METRICS)
        with self.lock:
            self.required = needs
            self._update_jobs()
        self.set_gpu_counters((selected | needs).intersection(gpu_counters.METRICS))

    @property
    def paused(self):
        return self._paused

    @paused.setter
    def paused(self, paused):
        if self.running and self._thread is not None:
            self.set_paused(paused)
        else:
            self._paused = bool(paused)

    def set_paused(self, paused):
        with self.lock:
            if self._paused == bool(paused):
                return
            self._paused = bool(paused)
            if self.source == "ios" or self.replay_series is not None:
                return
            self._update_jobs()
            if self.paused:
                if self.gpu_monitor:
                    self.gpu_monitor.stopped.set()
            elif self.running:
                self._start_gpu_counters()

    def _current(self, name, job):
        return self.running and not self.paused and self._jobs.get(name) is job

    def _scheduled(self, name, poll, idle=None):
        """Park a disabled worker without polling the phone. Reject stale in-flight results."""
        while self.running:
            with self.lock:
                job = self._jobs[name]
            if not job:
                if idle:
                    idle()
                with self._changed:
                    self._changed.wait_for(lambda: not self.running or self._jobs[name])
                continue
            period = self.interval
            delay = min(period, 1.0) if name == "frames" else period
            deadline = time.monotonic() + delay
            try:
                stamp = poll(job)
                if name == "device" and self._system_session is not None:
                    deadline = self._system_session.next_request or deadline
                elif stamp is not None and self.device_clock.origin is not None:
                    # Slow Binder queries stay on their own worker. Correct
                    # their next wake, not the time of the sample we got.
                    phase = (stamp - self.device_clock.origin) / (1000 * delay)
                    deadline += max(-.15, min(.15, (round(phase) - phase) * delay))
            except (ToolError, OSError, ValueError, subprocess.SubprocessError) as exc:
                if self._current(name, job):
                    if name == "network":
                        self.network_available = False
                        self._network_prev = None
                    else:
                        self.error = str(exc)
            with self._changed:
                while self._current(name, job) and period == self.interval:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._changed.wait(min(.2, remaining))

    def _close_system(self):
        with self.lock:
            service, self._system_session = self._system_session, None
        if service:
            service.close()

    def _run_aux(self):
        try:
            self._scheduled("device", self._poll_device, self._close_system)
        finally:
            self._close_system()

    def _run_memory(self):
        self._scheduled("detail", self._poll_memory_thermal)

    def _run_network(self):
        self._scheduled("network", self._poll_network)

    def _poll_network(self, job):
        if job is not self._network_job:
            self._network_prev = None
            self._network_job = job
        if not self.pkg:
            self.network_available = False
            self._network_prev = None
            return
        if self._network_uid is None:
            self._network_uid = fetch_package_uid(self.adb, self.serial, self.pkg)
        if self._network_uid is None:
            self.network_available = False
            self._network_prev = None
            return
        if not self._current("network", job):
            return
        counters = fetch_network_bytes(self.adb, self.serial, self._network_uid, self.device_clock)
        if not self._current("network", job):
            return
        if counters is None:
            self.network_available = False
            self._network_prev = None
            return
        now = counters[2] if len(counters) > 2 else time.time() * 1000
        current = (now, counters[0], counters[1])
        rates = network_rate_kib(self._network_prev, current)
        self._network_prev = current
        self.network_available = True
        if rates is not None:
            self.network_points.append((now, rates[0], rates[1], counters[0], counters[1]))
        return now

    # -- latency 逐帧采集

    def _run_latency(self):
        def poll(job):
            if self._fps_job is not job:
                self._prepare_frame_clock()
            if self._current("frames", job):
                self._poll_latency(job)
        self._scheduled("frames", poll)

    def _prepare_frame_clock(self):
        clock = self.device_clock
        if self._clock_attempted or clock.ready.is_set():
            return
        self._clock_attempted = True
        if android_sampler.fields(self._active) or self._active & {"power", "current"}:
            # The device worker is opening the shared service. Its first
            # calibration takes place before the first scheduled sample.
            clock.ready.wait(2)
            return
        # FPS alone needs only a one-time calibration, no resident worker.
        service = android_sampler.SystemSession(self.adb, self.serial)
        service.clock = clock
        try:
            service._open()
        except (OSError, ValueError, EOFError, subprocess.SubprocessError):
            pass  # Older/non-ARM64 phones retain the segment-local fallback.
        finally:
            service.close()

    def _poll_latency(self, job):
        if self.pkg and not self.layer:
            try:
                self.layer, _ = pick_layer(self.adb, self.serial, self.pkg)
            except ToolError as exc:
                if adb_disconnected(exc):
                    raise
                self.warning = "等待目标应用进入实际画面"
                return
            if not self._current("frames", job):
                return
        sent = self.device_clock.now()
        period, frames = fetch_latency(self.adb, self.serial, self.layer)
        if not self._current("frames", job):
            return
        if period:
            self.refresh_ms = period / 1e6
        pts = present_times(frames, col=self.latency_col)
        # Never blend two timestamp columns in the same recording.
        if not pts and self.latency_col == 1 and not self.frames and self.last_present is None:
            pts = present_times(frames, col=2)
            if pts:
                self.latency_col = 2
        clock = self.device_clock
        generation = clock.generation if clock.ready.is_set() else None
        if self._fps_job is not job or self._frame_generation != generation:
            if self._fps_job is job and self.frames:
                self.sample_breaks.setdefault("fps", []).append(sent)
            self._frame_generation = generation
            self._fps_job = job
            self._frame_offset_ms = None
            self._sec_start, self._sec_count = None, 0
            # Never import cached frames from before start, pause or re-enable.
            self.last_present = pts[-1] if pts else None
            self._last_layer_probe_s = 0
            if pts:
                return
        if not pts or pts[-1] == self.last_present:
            # A stale/empty ring is not evidence of a measured zero-FPS second.
            # A subsequent presentation will close any real idle windows.
            self._maybe_rebind_layer()
            return
        wall = time.time() * 1000
        if self.last_present is None or pts[-1] < self.last_present:
            self.last_present = pts[-1]
            self._frame_offset_ms = None
            self._sec_start, self._sec_count = None, 0
            return
        # An overwritten ring has no measured interval across its boundary.
        # Resume with the earliest available pair and mark the gap in replay.
        if self.last_present not in pts:
            self.last_present = pts[0]
            self._frame_offset_ms = None
            self._sec_start, self._sec_count = None, 0
        if self._frame_offset_ms is None:
            # Only map the two clocks once per continuous segment. Otherwise
            # WiFi jitter moves frames backwards at a batch boundary.
            self._frame_offset_ms = clock.frame_offset
            if self._frame_offset_ms is None:
                self._frame_offset_ms = (sent + wall) / 2 - pts[-1] / 1e6
            if self.frames:
                self._frame_offset_ms = max(self._frame_offset_ms,
                                            self.frames[-1][0] - self.last_present / 1e6)
        self.warning = None
        for t in pts:
            if t <= self.last_present:
                continue
            ft = (t - self.last_present) / 1e6
            self.last_present = t
            sample_wall = self._frame_offset_ms + t / 1e6
            if self._sec_start is None:
                if self.frames:
                    gaps = self.sample_breaks.setdefault("fps", [])
                    if not gaps or gaps[-1] < self.frames[-1][0]:
                        gaps.append(sample_wall)
                # The first pair may straddle an idle pre-recording frame.
                if ft > 500:
                    continue
                if clock.origin is not None:
                    # Preserve the initial partial second's real frame
                    # intervals, but do not report it as a full second.
                    self._sec_start = clock.boundary(sample_wall - ft)
            self.frames.append((sample_wall, t, ft))
            self.total_frames += 1
            self._flush_fps_second(sample_wall)
            if sample_wall >= self._sec_start:
                self._sec_count += 1

    def _maybe_rebind_layer(self):
        if not self.pkg:
            return
        now_s = time.time()
        probe_s = 2.0 if now_s - self.started_at < 30 else 10.0
        if now_s - self._last_layer_probe_s < probe_s:
            return
        self._last_layer_probe_s = now_s
        try:
            layer, _hits = pick_layer(self.adb, self.serial, self.pkg)
        except ToolError:
            self.warning = "目标应用图层已消失；请确认游戏仍在前台运行"
            return
        if layer != self.layer:
            self.layer = layer
            self.last_present = None
            self._sec_start, self._sec_count = None, 0

    def _flush_fps_second(self, wall_ms):
        """Close only complete seconds. Do not count a partial first second
        or generate synthetic FPS points across a pause or ring overrun.
        """
        if self._sec_start is None:
            self._sec_start = wall_ms
            return
        if self._sec_start < wall_ms - 300000:
            self._sec_start += math.ceil((wall_ms - self._sec_start - 300000) / 1000) * 1000
            self._sec_count = 0
        while self._sec_start + 1000 <= wall_ms:
            self.fps_points.append((self._sec_start, self._sec_count))
            self._sec_start += 1000
            self._sec_count = 0

    _POWER_WINDOW_S = 10.0   # dumpsys Charge counter 差分窗口（秒）

    def _poll_power(self, sample=None, job=None, sample_ms=None):
        cur, vol, cap, nxt, src, battery_state = fetch_power(
            self.adb, self.serial, self._power_prev,
            try_sysfs=not self._power_sysfs_failed, sample=sample, sample_ms=sample_ms)
        stamp = sample_ms if sample_ms is not None and src != "sysfs" else time.time() * 1000
        if job and not self._current("device", job):
            return
        if src not in ("sysfs", "battery-service"):
            self._power_sysfs_failed = True
        self._power_prev = nxt
        if battery_state and (battery_state["plugged"] or battery_state["status"] == 2):
            self.power_note = "外接电源 · 电池端功率不代表整机用电"
            self._power_change = None
            self._last_charge = None
            self._bs_prev = None
            if src not in ("sysfs", "battery-service"):
                cur = None  # No charge-counter estimates while plugged in.
            if cur is not None or vol:
                self.power_points.append((stamp, cur, vol, None, cap,
                                          (src or "voltage") + "-plugged"))
            return
        self.power_note = None
        # batterystats 模型估算填补：counter 更新极慢（分钟级）时，
        # 用功耗模型估算差分（15s 粒度）保持曲线流动；counter 有精确点时优先用 counter。
        now_s = time.time()
        if src == "dumpsys" and vol and now_s - self._last_bs_s >= 15:
            self._last_bs_s = now_s
            try:
                bs_sum = fetch_bs_uid_sum(self.adb, self.serial)
                if job and not self._current("device", job):
                    return
                counter_stale = (now_s - self._last_counter_s > 40.0)
                if self._bs_prev is not None:
                    b_t, b_sum = self._bs_prev
                    dt = now_s - b_t
                    d = bs_sum - b_sum
                    # counter 未在 40s 内更新（分钟级）时用估算差分填补：
                    # 每 15s 一个估算点保持曲线流动；counter 一更新即恢复精确点
                    if dt >= 8 and d > 0 and counter_stale:
                        ma = d * 3600.0 / dt          # 累计 mAh 差分 -> 平均 mA
                        mw = ma * (vol or 0) / 1e6     # mA x uV / 1e6 = mW（vol 为 uV）
                        self.power_points.append((now_s * 1000.0, -ma * 1000.0,
                                                   vol or 0, round(mw, 2), cap,
                                                   "batterystats-estimate"))
                self._bs_prev = (now_s, bs_sum)
            except Exception:
                pass
        # dumpsys 路径：Charge counter 是整数 mAh 且更新频率低（bms 节流），
        # 固定短窗口会因电荷未跳变而恒为 0。改为自适应窗口：
        #   最短 8s；窗口内攒够 ≥1mAh 放电立即出数（游戏等中高负载 ~8-15s 响应）；
        #   轻负载/待机则最多等 60s 才输出平均功耗，避免长时间 0。
        if src == "dumpsys" and nxt and nxt[1] is not None:
            t, charge = nxt
            vol_uV = vol or 0
            # counter 由 bms 周期性批量更新（可达 1-2 分钟一次）。
            # 用相邻两次 counter 变化点差分：counter 每更新一次出一个功耗点，
            # 数值为该更新周期内的平均功耗，准确且无启动虚高（首次更新只记基准）。
            if self._last_charge is not None and charge != self._last_charge:
                pc = self._power_change
                if pc is not None:
                    b_t, b_charge, b_vol = pc
                    dt = t - b_t
                    dc = b_charge - charge   # 放电时 counter 递减，放电为正（µAh）
                    if dt >= 5:
                        if dc > 0:
                            cur_uA = dc * 3600.0 / dt
                            mv = b_vol or vol_uV
                            mw = round(cur_uA * mv / 1e9, 2) if mv else None
                            self.power_points.append(
                                (t * 1000, -cur_uA, vol, mw, cap, "charge-counter-average"))
                            # 仅真正出了精确点才视为 counter 有数据，暂停估算填补
                            self._last_counter_s = time.time()
                        # dc <= 0（充电/回绕）：丢弃该段基准，不计入后续放电
                self._power_change = (t, charge, vol_uV)
            self._last_charge = charge
            if vol and (not self.power_points or self.power_points[-1][0] < t * 1000):
                self.power_points.append((t * 1000, None, vol, None, cap, "battery-voltage"))
            return
        if cur is None:
            if vol:
                self.power_points.append((stamp, None, vol, None, cap, "battery-voltage"))
                self.power_note = "仅电压可读，未取得电流"
            elif src is None:
                # 设备不支持则自动关闭，不再每轮尝试。功耗是可选的
                # 数据流：OEM 隐藏电池节点时不阻塞 FPS 采集。
                self.collect_power = False
                self.power_note = "设备不开放电池电流与电荷计，功耗不可用"
                self.warning = ("功耗采集不可用，已跳过；FPS/帧时间仍继续采集"
                                "（系统限制读取电池节点）")
            return   # 首次差分只记录基线，下一轮才有电流
        mw = round(abs(cur) * vol / 1e9, 2) if vol else None
        source = "battery-service-current" if src == "battery-service" else "battery-current"
        self.power_points.append((stamp, cur, vol, mw, cap, source))

    def _resolve_pid(self):
        # Memory and CPU workers share a validated PID. A missing proc record
        # or meminfo clears it immediately. Recheck even on PID reuse.
        if not self.pkg:
            return None
        with self._pid_lock:
            if time.monotonic() >= self._pid_time:
                self._latest_app_pid = fetch_app_pid(self.adb, self.serial, self.pkg)
                self._pid_time = time.monotonic() + (10 if self._latest_app_pid else .5)
            return self._latest_app_pid

    def _read_system(self, job, flags, pid):
        if self._system_session and self._system_session.transport.stopped.is_set():
            self._close_system()
        if not flags or time.monotonic() < self._system_retry_at:
            return {}
        minimal = not job.intersection(("gpu_usage", "gpu_freq"))
        if not self._chip_fetched or (not minimal and self._chip_minimal):
            info = fetch_chip_info(self.adb, self.serial, minimal=minimal)
            if not self._current("device", job):
                return {}
            self.chip_info = info
            self.cores = info.get("cores") or 8
            self._chip_minimal = minimal
            self._chip_fetched = True
        if self.chip_info.get("abi") != "arm64-v8a":
            return {}
        with self.lock:
            if not self._current("device", job):
                return {}
            if self._system_session is None:
                self._system_session = android_sampler.SystemSession(self.adb, self.serial)
                self._system_session.clock = self.device_clock
            service = self._system_session
            service.period = self.interval
        try:
            return service.read(flags, self.cores, pid)
        except (OSError, EOFError, ValueError, subprocess.SubprocessError) as exc:
            if not service.transport.stopped.is_set():
                self._system_retry_at = time.monotonic() + 60
                write_ui_log("系统采集服务不可用，暂用 ADB 读取 %s" % exc)
            self._close_system()
            return {}

    def _poll_device(self, job):
        # Independent epochs let a toggle discard its own old baseline without
        # dropping a valid delta for another chart sharing this request.
        changed = {k for k in job if self._device_epochs.get(k) != self._epochs.get(k, 0)}
        if changed & {"power", "current", "voltage"} and not (job - changed) & {"power", "current"}:
            self._power_prev = self._power_change = self._last_charge = self._bs_prev = None
            self._last_bs_s = self._last_counter_s = 0.0
            self._power_sysfs_failed = False
            self.collect_power = self.power_requested
        if "app_cpu" in changed:
            self._app_cpu_prev = None
        if "thread_cpu" in changed:
            self._thread_cpu_prev = None
        if "cpu_core" in changed:
            self._core_stat_prev = {}
        if changed & android_sampler.CPU and not (job & android_sampler.CPU) - changed:
            self._stat_prev = None
        self._device_epochs = {k: self._epochs.get(k, 0) for k in job}
        flags = android_sampler.fields(job)
        pid = self._resolve_pid() if job & android_sampler.APP else None
        power = job & {"power", "current", "voltage"} and self.collect_power
        txn = (battery_property_txn(self.adb, self.serial)
               if power and job & {"current", "power"} else None)
        battery_flags = ("J" if txn == 3 else "I") if txn else (
            "B" if flags and (power or job & {"temperature", "battery_level"}) else "")
        raw = self._read_system(job, flags + battery_flags, pid)
        if not self._current("device", job):
            return
        if flags:
            self._poll_cpu_gpu(job, flags, raw, pid)
        if not self._current("device", job):
            return

        # One battery dump supplies charging state, voltage, level and temperature.
        battery = ""
        if power or job & {"temperature", "battery_level"}:
            battery = raw.get("battery", "")
            stamp = raw.get("times", {}).get("power")
            if not battery.strip() or "voltage:" not in battery:
                script = "dumpsys battery"
                if txn:
                    script += "; service call batteryproperties %d i32 2 || true" % txn
                start = time.time() * 1000
                battery = adb_shell(self.adb, self.serial, [script], timeout=10)
                stamp = (start + time.time() * 1000) / 2
            if stamp is None:
                stamp = time.time() * 1000
            if not self._current("device", job):
                return
            if power and job & {"current", "power"}:
                self._poll_power(battery, job, stamp)
            elif power:
                voltage = re.search(r"(?m)^\s*voltage:\s*(\d+)", battery)
                if voltage and int(voltage[1]) > 0:
                    self.power_points.append((stamp, None, int(voltage[1]) * 1000,
                                              None, None, "battery-voltage"))
            if "battery_level" in job and self._current("device", job):
                level = parse_device_status_output(battery)["battery_level"]
                if level is not None:
                    self.battery_level_points.append((stamp, level))
        if "temperature" in job and self._current("device", job):
            self._poll_temperatures(job, raw, battery)

    def _poll_temperatures(self, job, raw, battery):
        if "thermal" in raw:
            thermal = parse_thermal_output(raw["thermal"])
        else:
            if self._thermal_nodes is None:
                self._thermal_nodes = discover_thermal_nodes(self.adb, self.serial)
            thermal = fetch_thermal(self.adb, self.serial, self._thermal_nodes)
        if "cpu" not in thermal or "gpu" not in thermal:
            if "thermal_status" in self._active:
                stamp, sensors = self._thermal_fallback.get("last", (0, {}))
                if time.monotonic() - stamp > self.interval * 1.5:
                    sensors = {}
            else:
                sensors = fetch_device_status(self.adb, self.serial, self.cores,
                                              {"thermal_status"}).get("sensor_temps", {})
            for key, value in sensors.items():
                thermal.setdefault(key, value)
        temp = parse_app_metrics_output("BATTERY\n" + battery)[3]
        if temp is None:
            temp = thermal.get("battery")
        if not self._current("device", job):
            return
        now = raw.get("times", {}).get("thermal", time.time() * 1000)
        if temp is not None:
            self.battery_temp_points.append((now, temp))
        if temp is not None or "cpu" in thermal or "gpu" in thermal:
            row = (now, temp, thermal.get("cpu"), thermal.get("gpu"))
            if "cpuss_0" in thermal:
                row += (thermal["cpuss_0"],)
            self.thermal_points.append(row)

    def _poll_cpu_gpu(self, job, flags, raw, pid):
        now = raw.get("times", {}).get("cpu", time.time() * 1000)
        n = self.cores or 8
        if job & (android_sampler.CPU | {"cpu_freq"}):
            if "cpu" in raw:
                cpu = parse_cpu_all(raw["cpu"], n, self._stat_prev, self._core_stat_prev)
            else:
                cpu = fetch_cpu_all(self.adb, self.serial, n, self._stat_prev,
                                    self._core_stat_prev, fields=flags)
            if not self._current("device", job):
                return
            freqs, stat_next, usage, core_usage, core_next = cpu
            stat_prev = self._stat_prev
            self._stat_prev, self._core_stat_prev = stat_next, core_next
            if "cpu_freq" in job and any(f is not None for f in freqs):
                self.cpu_freq_points.append((now, freqs))
            if "cpu_usage" in job and usage is not None:
                self.cpu_usage_points.append((now, round(usage, 1)))
            if "cpu_core" in job and any(v is not None for v in core_usage):
                self.cpu_core_usage_points.append((now, core_usage))
            total = sum(stat_next) - sum(stat_prev) if stat_prev and stat_next else 0
            if job & android_sampler.APP:
                self._record_app(job, raw, pid, now, total)
        if "cpu_limits" in job and self._current("device", job):
            if "limits" in raw:
                values = parse_device_status_output(raw["limits"])["cpu_limits"]
                values.extend([None] * max(0, n - len(values)))
            else:
                values = fetch_device_status(self.adb, self.serial, n, {"cpu_limits"})["cpu_limits"]
            if any(x is not None for x in values) and self._current("device", job):
                self.cpu_limit_points.append((now, values))
        if job & {"gpu_freq", "gpu_usage"} and self._current("device", job):
            now = raw.get("times", {}).get("gpu", now)
            gf, gu = parse_gpu_output(raw.get("gpu", ""))
            # Other vendors (and some Adreno devices) only expose devfreq.
            # Do not repeatedly probe an unavailable clock at the sampling rate.
            need_freq = "gpu_freq" in job and gf is None
            need_busy = "gpu_usage" in job and gu is None
            # An empty busy/elapsed interval cannot be recovered by reading
            # the same read-to-reset node twice in a single window.
            if need_busy and re.search(r"/(?:gpubusy|gpu_busy)=\s*\d+\s+\d+", raw.get("gpu", "")):
                need_busy = False
            if (need_freq or need_busy) and (need_busy or "gpu" not in raw or
                    time.monotonic() >= self._gpu_probe_at):
                freq, busy = fetch_gpu(self.adb, self.serial, (self.chip_info or {}).get("gpu"),
                                       frequency=need_freq, usage=need_busy)
                if need_freq:
                    gf = freq
                if need_busy:
                    gu = busy
                if "gpu" in raw and freq is None and busy is None and not need_busy:
                    self._gpu_probe_at = time.monotonic() + 30
            if not self._current("device", job):
                return
            if "gpu_freq" in job:
                self.gpu_freq_available = gf is not None
                if gf is not None:
                    self.gpu_freq_points.append((now, gf))
            if "gpu_usage" in job:
                self.gpu_usage_available = gu is not None
                if gu is not None:
                    self.gpu_usage_points.append((now, gu))
            self.gpu_available = gf is not None or gu is not None

    def _record_app(self, job, raw, pid, now, total):
        if "app" in raw:
            output = raw["app"]
        elif pid:
            script = ("echo APP_PID; echo %d; echo APP_STAT; cat /proc/%d/stat 2>/dev/null; "
                      "echo APP_STATUS; grep -E '^(VmRSS|Threads):' /proc/%d/status 2>/dev/null; "
                      % (pid, pid, pid))
            if "thread_cpu" in job:
                script += "echo APP_THREADS; cat /proc/%d/task/*/stat 2>/dev/null; " % pid
            output = adb_shell(self.adb, self.serial, [script + "true"], timeout=10)
        else:
            output = ""
        ticks, rss, count, _, threads = parse_app_metrics_output(
            output, compact="app" in raw, include_start=True)
        top = None
        if ticks and "thread_cpu" in job and not threads:
            top = fetch_top_threads(self.adb, self.serial, ticks[0])
        if not self._current("device", job):
            return
        self.app_process_available = bool(ticks)
        if not ticks:
            self._pid_time = 0
            self._app_cpu_prev = self._thread_cpu_prev = None
            return
        if rss is not None:
            self.app_rss_points.append((now, rss))
        if count is not None:
            self.app_thread_points.append((now, count))
        if "app_cpu" in job:
            prev = self._app_cpu_prev
            if (ticks[1] is not None and prev and prev[0] == ticks[0]
                    and prev[2:] == ticks[2:] and total > 0):
                delta = ticks[1] - prev[1]
                if delta >= 0:
                    self.app_cpu_points.append((now, round(delta * 100.0 * self.cores / total, 1)))
            if prev and prev[0] == ticks[0] and prev[2:] != ticks[2:]:
                self._pid_time = 0
            self._app_cpu_prev = ticks if ticks[1] is not None else None
        if "thread_cpu" in job:
            old = self._thread_cpu_prev
            if threads and old and old[0] == ticks[0]:
                top = calculate_thread_cpu(old[1], threads, total, self.cores)
            self._thread_cpu_prev = (ticks[0], threads)
            if top:
                self.thread_cpu_points.append((now, top))
                if count is None:
                    self.app_thread_points.append((now, len(top)))

    def _poll_memory_thermal(self, job):
        pid = self._resolve_pid() if job & android_sampler.MEMORY else None
        if not self._current("detail", job):
            return
        # A single request for all selected slow Binder services. Keep the
        # work off the frame and current threads but use the shared clock.
        script = device_status_script(job, self.cores)
        if pid:
            if job & {"memory", "memory_detail"}:
                script += "dumpsys meminfo %d; " % pid
            if "memory" in job:
                script += DEVICE_MEMORY_QUERY
                # Read both from the same process and the same ADB request.
                script += "grep -E '^(VmSize|VmSwap):' /proc/%d/status 2>/dev/null; " % pid
            elif "vss" in job:
                script += "grep '^VmSize:' /proc/%d/status 2>/dev/null; " % pid
        if not script:
            self.app_memory_available = False
            return
        start = self.device_clock.now()
        out = adb_shell(self.adb, self.serial, [script + android_sampler.UPTIME + "true"], timeout=15)
        now = android_sampler.shell_time(out, self.device_clock, start, self.device_clock.now())
        if not self._current("detail", job):
            return
        if job & android_sampler.STATUS:
            status = parse_device_status_output(out)
            if "thermal_status" in job:
                self._thermal_fallback["last"] = (time.monotonic(), status.get("sensor_temps", {}))
            for key, field, points in (("thermal_status", "thermal_status", self.thermal_status_points),
                                       ("brightness", "brightness_pct", self.brightness_points),
                                       ("refresh_rate", "refresh_hz", self.refresh_points)):
                if key in job and status[field] is not None:
                    points.append((now, status[field]))
        if job & android_sampler.MEMORY:
            mem = parse_meminfo_summary(out)
            self.app_memory_available = mem.get("pss") is not None or mem.get("vss") is not None
            if not self.app_memory_available:
                self._pid_time = 0
                return
            fields = ("pss", "rss", "native", "graphics", "swap_pss", "vss", "gl", "unknown",
                      "gfx", "private_dirty", "private_clean", "available_memory", "java_heap",
                      "dalvik_heap", "dalvik_other", "stack", "cursor", "ashmem", "other_dev", "vm_swap",
                      "android_avail")
            self.app_memory_points.append((now,) + tuple(mem.get(k) for k in fields))
        return now

    # -- timestats 周期聚合

    def _run_timestats(self):
        # Only disable TimeStats if this worker has actually enabled it.
        enabled = False
        try:
            while self.running:
                with self.lock:
                    job = self._jobs["frames"]
                if job:
                    try:
                        timestats(self.adb, self.serial, "-clear", "-enable")
                        enabled = True
                        sample_start = time.time()
                        period = self.interval
                        with self._changed:
                            self._changed.wait_for(
                                lambda: not self._current("frames", job) or period != self.interval,
                                timeout=period)
                        if not self._current("frames", job) or period != self.interval:
                            continue
                        out = timestats(self.adb, self.serial, "-dump")
                        if not self._current("frames", job):
                            continue
                        layers = parse_timestats(out)
                        key = self.layer or ""
                        if key not in layers and self.pkg:
                            for k in layers:
                                if self.pkg in k:
                                    key = k
                                    break
                        if key in layers:
                            d = layers[key]
                            self.warning = None
                            now = time.time() * 1000
                            self.fps_points.append((now, d["avg_fps"] or 0.0))
                            self.timestats_samples.append(
                                (now, d["total"], d["avg_fps"],
                                 dict(d["histogram"]), max(0.0, time.time() - sample_start)))
                            self.total_frames += int(d["total"] or 0)
                        elif not layers:
                            self.warning = ("目标应用当前没有产生可采集的渲染帧；"
                                            "请确认手机屏幕亮着并已进入游戏画面")
                        else:
                            self.warning = ("未找到目标图层的统计数据；"
                                            "请确认应用正在前台渲染")
                    except ToolError as e:
                        self.error = str(e)
                        break
                else:
                    if enabled:
                        timestats(self.adb, self.serial, "-disable")
                        enabled = False
                    with self._changed:
                        self._changed.wait_for(lambda: not self.running or self._jobs["frames"])
        finally:
            if enabled:
                try:
                    timestats(self.adb, self.serial, "-disable")
                except ToolError:
                    pass

    # -- 窗口切片与快照（内部保留全量数据，快照时按窗口切）

    def snapshot(self, all_data=False):
        """Keep sensor joins on their native clock, then build the presentation grid."""
        recorded = self.replay_series
        snap = self._live_snapshot() if recorded is None else self._replay_snapshot()
        s = snap["series"]
        meta = snap["meta"] = dict(snap["meta"], sample_breaks=snap["sample_breaks"],
                                  frame_column=snap["frame_column"])
        source = meta.get("source", snap["source"])
        meta["source"] = source
        first, last = series_bounds_ms(s)
        if first is None:
            first = last = snap["t0"]
        selected = meta.get("selected_range_ms")
        origin = selected[0] if selected else meta.get("fps_origin_ms", first)
        snap["t0"] = origin
        if recorded is None or any(key not in recorded for key in FRAME_METRICS):
            breaks = series_breaks(snap["sample_breaks"], "fps")
            for key, rows in per_frame_series(s, source, meta.get("interval") or self.interval,
                                              meta.get("device_clock"), breaks).items():
                if recorded is None or key not in recorded:
                    s[key] = rows
        cutoff = None
        if not all_data:
            now = last if recorded is not None else time.time() * 1000
            cutoff = now - self.window_s * 1000
        report = selected_frames(snap, cutoff)
        if cutoff is not None:
            i = bisect_left(s["t"], cutoff)
            s["t"], s["ft"] = s["t"][i:], s["ft"][i:]
            for key, values in s.items():
                if key not in ("t", "ft", "fps_t", "fps", "timestats_samples"):
                    s[key] = [p for p in values if p[0] >= cutoff]
            if report["context"]:
                meta["frame_context"] = report["context"]
        if report["windows"]:
            meta.setdefault("fps_origin_ms", origin)
        for key in ("fps_t", "fps", "timestats_samples"):
            s[key] = report[key]
        snap["stats"] = report["stats"]
        snap["fps_current"] = s["fps"][-1] if s["fps"] else None
        snap["elapsed_s"] = round(max(0, last - (max(cutoff, origin) if cutoff is not None else origin)) / 1000, 2)
        return snap

    def _live_snapshot(self):
        with self.lock:
            frames = list(self.frames)
            fps_points = list(self.fps_points)
            power_points = list(self.power_points)
            ts_samples = list(self.timestats_samples)
            ft = [f[2] for f in frames]
            fps_ts = [p[0] for p in fps_points]
            fps_v = [p[1] for p in fps_points]
            return {
                "source": self.source,
                "meta": {"pkg": self.pkg, "layer": self.layer,
                         "platform": getattr(self, "platform", "android"),
                         "interval": self.interval, "window_s": self.window_s,
                         "refresh_ms": self.refresh_ms, "device_clock": self.device_clock.metadata()},
                "running": self.running,
                "paused": self.paused,
                "error": self.error,
                "warning": self.warning,
                "t0": frames[0][0] if frames else (fps_ts[0] if fps_ts else self.started_at * 1000),
                "chip": self.chip_info,
                "gpu_available": self.gpu_available,
                "gpu_freq_available": self.gpu_freq_available,
                "gpu_usage_available": self.gpu_usage_available,
                "app_process_available": self.app_process_available,
                "app_memory_available": self.app_memory_available,
                "network_available": self.network_available,
                "power_note": self.power_note,
                "gpu_counter_names": {**self._gpu_recorded_names,
                                      **(self.gpu_monitor.names if self.gpu_monitor else {})},
                "gpu_counter_note": (self.gpu_monitor.note
                                     if self.gpu_monitor and self.gpu_selection else None),
                "gpu_collecting": self._gpu_collecting,
                "gpu_breaks": {key: times[:] for key, times in self.gpu_breaks.items()},
                "sample_breaks": {key: times[:] for key, times in self.sample_breaks.items()},
                "frame_column": self.latency_col if self.source == "latency" else None,
                "required": sorted(self.required) if self.source != "ios" else None,
                "kgsl_startup": getattr(self.gpu_monitor, "kgsl_startup", {}).copy(),
                "gpu_counter_source": ("local_feed" if self.gpu_feed_path else
                                       getattr(self.gpu_monitor, "source", None)),
                "series": {
                    "t": [f[0] for f in frames],
                    "ft": ft,
                    "fps_t": fps_ts,
                    "fps": fps_v,
                    "timestats_samples": [list(x) for x in ts_samples],
                    "power": [list(p) for p in power_points],
                    "cpu_freq": [list(x) for x in self.cpu_freq_points],
                    "cpu_core_usage": [list(x) for x in self.cpu_core_usage_points],
                    "cpu_usage": [list(x) for x in self.cpu_usage_points],
                    "app_cpu": [list(x) for x in self.app_cpu_points],
                    "app_rss": [list(x) for x in self.app_rss_points],
                    "app_threads": [list(x) for x in self.app_thread_points],
                    "app_memory": [list(x) for x in self.app_memory_points],
                    "thread_cpu": [list(x) for x in self.thread_cpu_points],
                    "battery_temp": [list(x) for x in self.battery_temp_points],
                    "thermal": [list(x) for x in self.thermal_points],
                    "thermal_status": [list(x) for x in self.thermal_status_points],
                    "brightness": [list(x) for x in self.brightness_points],
                    "refresh_rate": [list(x) for x in self.refresh_points],
                    "battery_level": [list(x) for x in self.battery_level_points],
                    "cpu_limits": [list(x) for x in self.cpu_limit_points],
                    "gpu_freq": [list(x) for x in self.gpu_freq_points],
                    "gpu_usage": [list(x) for x in self.gpu_usage_points],
                    **{key: [list(x) for x in points]
                       for key, points in self.gpu_points.items()},
                    POLYGON_WINDOW: [list(x) for x in self.polygon_windows],
                    gpu_counters.kgsl.READ_COVERAGE: [
                        list(x) for x in self.gpu_read_coverage],
                    "network": [list(x) for x in self.network_points],
                },
            }

    def _replay_snapshot(self):
        s = self.replay_series
        ft = s.get("frame_ms", [])
        fps_ts = s.get("fps_ts_ms", [])
        fps_v = s.get("fps", [])
        t_ms = s.get("t_ms", [])
        power = s.get("power", [])
        cpu_freq = s.get("cpu_freq", [])
        cpu_core_usage = s.get("cpu_core_usage", [])
        cpu_usage = s.get("cpu_usage", [])
        app_cpu = s.get("app_cpu", [])
        app_rss = s.get("app_rss", [])
        app_threads = s.get("app_threads", [])
        app_memory = s.get("app_memory", [])
        thread_cpu = s.get("thread_cpu", [])
        ue_threads = s.get("ue_threads", [])
        battery_temp = s.get("battery_temp", [])
        thermal = s.get("thermal", [])
        status_series = {key: s.get(key, []) for key in
                         ("thermal_status", "brightness", "refresh_rate",
                          "battery_level", "cpu_limits") + EXTRA_METRICS}
        gpu_freq = s.get("gpu_freq", [])
        gpu_usage = s.get("gpu_usage", [])
        network = s.get("network", [])
        ts_samples = s.get("timestats_samples", [])
        return {
            "source": "replay",
            "meta": self.replay_meta,
            "running": False,
            "paused": False,
            "error": None,
            "warning": None,
            "t0": 0,
            "chip": self.replay_meta.get("chip"),
            "gpu_available": self.replay_meta.get("gpu_available"),
            "gpu_freq_available": self.replay_meta.get("gpu_freq_available"),
            "gpu_usage_available": self.replay_meta.get("gpu_usage_available"),
            "app_process_available": self.replay_meta.get("app_process_available"),
            "app_memory_available": self.replay_meta.get("app_memory_available"),
            "network_available": self.replay_meta.get("network_available"),
            "power_note": self.replay_meta.get("power_note"),
            "gpu_counter_names": {k: v for k, v in (self.replay_meta.get("gpu_counter_names") or {}).items()
                                  if k in gpu_counters.METRICS},
            "gpu_counter_note": self.replay_meta.get("gpu_counter_note"),
            "gpu_breaks": self.replay_meta.get("gpu_breaks") or {},
            "sample_breaks": self.replay_meta.get("sample_breaks") or {},
            "frame_column": self.replay_meta.get("frame_column"),
            "kgsl_startup": self.replay_meta.get("kgsl_startup", {}),
            "gpu_counter_source": self.replay_meta.get("gpu_counter_source"),
            "series": {
                "t": t_ms,
                "ft": ft,
                "fps_t": fps_ts,
                "fps": fps_v,
                "timestats_samples": ts_samples,
                "power": power,
                "cpu_freq": cpu_freq,
                "cpu_core_usage": cpu_core_usage,
                "cpu_usage": cpu_usage,
                "app_cpu": app_cpu,
                "app_rss": app_rss,
                "app_threads": app_threads,
                "app_memory": app_memory,
                "thread_cpu": thread_cpu,
                "ue_threads": ue_threads,
                "battery_temp": battery_temp,
                "thermal": thermal,
                **status_series,
                "gpu_freq": gpu_freq,
                "gpu_usage": gpu_usage,
                "network": network,
            },
        }


class IOSCollectorHub(CollectorHub):
    """iOS Instruments telemetry through the bundled helper or legacy tidevice."""

    def __init__(self, bundle_id, interval, window_s, serial, tool=DEFAULT_IOS_TOOL,
                 modern_tool=None, process_id=None):
        super().__init__("ios", "", bundle_id, interval, window_s, "", serial, power=False)
        self.platform = "ios"
        self.ios_tool = tool
        self.ios_modern_tool = modern_tool
        self.ios_process_id = process_id
        self._ios_processes = []
        self._ios_last_ms = {}
        self._ios_battery_thread = None
        self._ios_system_thread = None
        self._ios_network_thread = None
        self._ios_network_process = None
        self._ios_network_stop = None
        self._ios_retry_stop = threading.Event()
        self.gpu_freq_available = False
        self.network_available = None
        self.power_note = "等待 iOS 电池电流数据"

    def start(self):
        if self.running:
            return
        self.running = True
        self._ios_retry_stop.clear()
        if self.ios_modern_tool:
            if IOS_DEVICE_TRANSPORT.get(self.serial) == "mobdev2":
                # Separate iOS 17+ tunnels evict each other's DVT streams over
                # Wi-Fi. Keep graphics, sysmon, and network on one connection.
                self._thread = threading.Thread(target=self._run_ios_wireless,
                                                daemon=True)
                self._thread.start()
                self.app_process_available = bool(self.ios_process_id)
                self._ios_battery_thread = threading.Thread(
                    target=self._run_ios_modern, args=("battery", False), daemon=True)
                self._ios_battery_thread.start()
                return
            self._thread = threading.Thread(target=self._run_ios_modern,
                                            args=("graphics", True), daemon=True)
            self._thread.start()
            self.app_process_available = bool(self.ios_process_id)
            self._aux_thread = threading.Thread(target=self._watch_ios_process, daemon=True)
            self._aux_thread.start()
            self._ios_battery_thread = threading.Thread(target=self._run_ios_modern,
                                                         args=("battery", False), daemon=True)
            self._ios_battery_thread.start()
            self._ios_system_thread = threading.Thread(target=self._run_ios_modern,
                                                        args=("system", False), daemon=True)
            self._ios_system_thread.start()
            return
        self._thread = threading.Thread(target=self._run_ios,
                                        args=("cpu,memory,fps", True), daemon=True)
        self._thread.start()
        self._aux_thread = threading.Thread(target=self._run_ios,
                                            args=("gpu", False), daemon=True)
        self._aux_thread.start()

    def stop(self):
        self.running = False
        self._ios_retry_stop.set()
        with self.lock:
            processes = list(self._ios_processes)
        for process in processes:
            try:
                if process.poll() is None:
                    process.terminate()
            except OSError:
                pass

    def _run_ios_wireless(self):
        """Keep one recording open while transient Wi-Fi failures recover."""
        while self.running and not self._ios_retry_stop.is_set():
            self._run_ios_modern("combined", False)
            if self.running:
                self.warning = "iOS 无线采集连接中断，正在自动重连…"
                self._ios_retry_stop.wait(2.0)

    def _watch_ios_process(self):
        """Attach sysmon whenever the selected app starts or gets a new PID."""
        while self.running:
            if not self.ios_process_id:
                try:
                    output = run_ios_modern(("developer", "dvt",
                                             "process-id-for-bundle-id", self.pkg),
                                            self.serial, timeout=20,
                                            tool=self.ios_modern_tool)
                    match = re.search(r"\b\d+\b", output)
                    self.ios_process_id = (match.group() if match and
                                           int(match.group()) > 0 else None)
                except ToolError as exc:
                    if self.running:
                        self.warning = "等待 iOS 应用进程: %s" % exc
            if self.ios_process_id and self.running:
                self.app_process_available = True
                self.warning = None
                self.network_available = None
                self._ios_network_stop = threading.Event()
                self._ios_network_thread = threading.Thread(
                    target=self._run_ios_modern,
                    args=("network", False, self.ios_process_id,
                          self._ios_network_stop), daemon=True)
                self._ios_network_thread.start()
                self._run_ios_modern("process", False)
                self._ios_network_stop.set()
                with self.lock:
                    network_process = self._ios_network_process
                if network_process is not None and network_process.poll() is None:
                    network_process.terminate()
                self.ios_process_id = None
                self.app_process_available = False
                self.app_memory_available = False
            elif self.running and not self.warning:
                self.app_process_available = False
                self.warning = "等待目标应用启动；启动后会自动接入 CPU 和内存"
            if self.running:
                time.sleep(1)

    def _run_ios_modern(self, kind, essential, pid=None, stop_event=None):
        if stop_event is not None and stop_event.is_set():
            return
        if kind == "combined":
            args = ("monitor-all", "--udid", self.serial,
                    "--bundle-id", self.pkg, "--pid", str(self.ios_process_id or 0),
                    "--interval", str(int(self.interval * 1000)))
        elif kind == "graphics":
            args = ("developer", "dvt", "graphics")
        elif kind == "battery":
            args = ("diagnostics", "battery", "monitor")
        elif kind == "system":
            args = ("developer", "dvt", "sysmon", "monitor-system",
                    "--interval", str(int(self.interval * 1000)))
        elif kind == "network":
            args = ("developer", "dvt", "network-statistics", str(pid),
                    "--interval", str(int(self.interval * 1000)))
        else:
            args = ("developer", "dvt", "sysmon", "process", "monitor", "process",
                    "--filter", "pid=%s" % self.ios_process_id,
                    "--choose", "last", "--interval", str(int(self.interval * 1000)),
                    "--key", "pid", "--key", "cpuUsage", "--key", "physFootprint")
        transport = IOS_DEVICE_TRANSPORT.get(self.serial, "usbmux")
        cmd = ([self.ios_modern_tool] + list(args) if kind == "combined" else
               ios_modern_command(self.ios_modern_tool, self.serial, *args,
                                  transport=transport))
        env = ios_modern_env(self.serial, transport)
        process = None
        details = []
        first_graphics_sample = kind == "graphics"
        stream_done = threading.Event()
        last_graphics = [time.monotonic()]
        try:
            process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       text=True, encoding="utf-8", bufsize=1,
                                       errors="replace", env=env,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            with self.lock:
                self._ios_processes.append(process)
                if kind == "network":
                    self._ios_network_process = process
            if not self.running and process.poll() is None:
                process.terminate()
            if kind == "combined":
                def watch_stream():
                    limit = max(25.0, self.interval * 8.0)
                    while not stream_done.wait(5.0):
                        if self.paused:
                            last_graphics[0] = time.monotonic()
                        if (self.running and not self.paused and process.poll() is None and
                                time.monotonic() - last_graphics[0] > limit):
                            self.warning = "iOS 无线采样超时，正在自动重连…"
                            try:
                                process.terminate()
                            except OSError:
                                pass
                            return
                threading.Thread(target=watch_stream, daemon=True).start()
            if stop_event is not None and stop_event.is_set() and process.poll() is None:
                process.terminate()
            for line in process.stdout:
                if not self.running:
                    break
                if kind == "combined":
                    try:
                        envelope = json.loads(line)
                        metric_kind = envelope["kind"]
                        payload = envelope["data"]
                        events = parse_ios_modern_line(json.dumps(payload),
                                                       metric_kind)
                    except (ValueError, KeyError, TypeError):
                        events = None
                else:
                    events = parse_ios_modern_line(line, kind)
                if events:
                    if kind == "combined" and metric_kind == "graphics":
                        last_graphics[0] = time.monotonic()
                        self.warning = None
                    if first_graphics_sample:
                        first_graphics_sample = False
                        continue
                    for event in events:
                        self.ingest_ios_perf(*event)
                elif line.strip():
                    details.append(line.strip())
                    details = details[-3:]
            if self.running:
                message = details[-1] if details else "性能服务已退出（%s）" % process.wait()
                if essential:
                    self.error = "iOS 采集结束: %s" % message
                else:
                    if kind == "battery":
                        self.power_note = "iOS 无线电池数据不可用" if transport == "mobdev2" else "iOS 电池数据不可用: %s" % message
                    elif kind == "combined":
                        self.warning = "iOS 无线采集连接中断，正在自动重连…"
                    elif kind == "network":
                        if not self.network_points:
                            self.network_available = False
                    elif kind == "system":
                        self.warning = "iOS 整机 CPU 不可用: %s" % message
                    else:
                        self.warning = "iOS 应用 CPU/内存不可用: %s" % message
        except (OSError, ValueError) as exc:
            if self.running:
                if essential:
                    self.error = "iOS 采集失败: %s" % exc
                else:
                    if kind == "battery":
                        self.power_note = "iOS 电池数据不可用: %s" % exc
                    elif kind == "network":
                        if not self.network_points:
                            self.network_available = False
                    elif kind == "system":
                        self.warning = "iOS 整机 CPU 不可用: %s" % exc
                    else:
                        self.warning = "iOS 应用 CPU/内存不可用: %s" % exc
        finally:
            stream_done.set()
            if process is not None:
                with self.lock:
                    if process in self._ios_processes:
                        self._ios_processes.remove(process)
                    if self._ios_network_process is process:
                        self._ios_network_process = None
            if essential:
                self.stop()

    def _run_ios(self, perfs, essential):
        cmd = [self.ios_tool, "-u", self.serial, "perf", "-B", self.pkg,
               "-o", perfs, "--json"]
        details = []
        process = None
        try:
            process = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                bufsize=1, errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            with self.lock:
                self._ios_processes.append(process)
            for line in process.stdout:
                if not self.running:
                    break
                event = parse_ios_perf_line(line, "gpu" if not essential else None)
                if event:
                    self.ingest_ios_perf(*event)
                elif line.strip():
                    details.append(line.strip())
                    details = details[-5:]
            code = process.wait(timeout=3) if process.poll() is not None else None
            if self.running:
                detail = "；".join(details[-2:]) or (
                    "tidevice 退出码 %s；请检查设备信任、开发者模式与 Instruments 服务" % code)
                if essential:
                    self.error = "iOS 采集结束: %s" % detail
                else:
                    self.warning = "iOS GPU 数据不可用: %s" % detail
        except FileNotFoundError:
            message = "未找到 tidevice。请安装可运行的 tidevice，或设置 MOBILEPERFMONITOR_TIDEVICE 路径"
            if essential:
                self.error = message
            else:
                self.warning = message
        except Exception as exc:  # noqa: BLE001
            if self.running:
                if essential:
                    self.error = "iOS 采集失败: %s" % exc
                else:
                    self.warning = "iOS GPU 数据不可用: %s" % exc
        finally:
            if process is not None:
                with self.lock:
                    if process in self._ios_processes:
                        self._ios_processes.remove(process)
            if essential:
                self.stop()

    def ingest_ios_perf(self, kind, t_ms, values):
        """Normalize available iOS samples without inventing Android metrics."""
        if self.paused:
            return
        previous = self._ios_last_ms.get(kind)
        if previous is not None and t_ms - previous < self.interval * 1000 - 50:
            return
        raw = values.get("value")
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return
        if not math.isfinite(value):
            return
        with self.lock:
            if kind == "fps":
                value = max(0.0, value)
                elapsed = max(0.1, min(5.0, (t_ms - previous) / 1000.0)) if previous else self.interval
                self.fps_points.append((t_ms, round(value, 2)))
                self.timestats_samples.append((t_ms, None, value, {}, elapsed))
            elif kind == "cpu":
                self.app_cpu_points.append((t_ms, round(max(0.0, value), 2)))
                try:
                    system = float(values.get("sys_value"))
                    if math.isfinite(system):
                        self.cpu_usage_points.append((t_ms, round(max(0.0, system), 2)))
                except (TypeError, ValueError):
                    pass
                if values.get("pid"):
                    self.app_process_available = True
            elif kind == "system_cpu":
                self.cpu_usage_points.append((t_ms, round(max(0.0, value), 2)))
            elif kind == "network":
                elapsed = max(0.1, (t_ms - previous) / 1000.0) if previous else self.interval
                rx_kib_s = max(0.0, value) / 1024.0 / elapsed
                tx_kib_s = max(0.0, float(values["tx_delta"])) / 1024.0 / elapsed
                self.network_points.append((t_ms, round(rx_kib_s, 3),
                                            round(tx_kib_s, 3),
                                            int(values["rx_total"]),
                                            int(values["tx_total"])))
                self.network_available = True
            elif kind == "memory":
                # tidevice memory.value = physFootprint MiB, not Android PSS/RSS.
                row = [None] * 20
                row[0], row[1] = t_ms, round(max(0.0, value), 2)
                self.app_memory_points.append(tuple(row))
                self.app_memory_available = True
            elif kind == "gpu":
                self.gpu_usage_points.append((t_ms, round(max(0.0, value), 2)))
                self.gpu_usage_available = True
            elif kind == "battery":
                voltage_mv = float(values["voltage_mv"])
                charging = values.get("charging") is True
                power_mw = None if charging else round(abs(value) * voltage_mv / 1000.0, 2)
                try:
                    capacity = float(values.get("capacity"))
                except (TypeError, ValueError):
                    capacity = None
                source = "ios-battery-charging" if charging else "ios-battery-current"
                self.power_points.append((t_ms, round(value * 1000.0),
                                          round(voltage_mv * 1000.0),
                                          power_mw, capacity, source))
                self.power_note = None
                if capacity is not None and 0 <= capacity <= 100:
                    self.battery_level_points.append((t_ms, round(capacity, 1)))
                try:
                    temperature = float(values.get("temperature")) / 100.0
                    if math.isfinite(temperature) and -20 <= temperature <= 100:
                        self.battery_temp_points.append((t_ms, round(temperature, 2)))
                        self.thermal_points.append((t_ms, round(temperature, 2), None, None))
                except (TypeError, ValueError):
                    pass
            else:
                return
            self._ios_last_ms[kind] = t_ms


# ---------------------------------------------------------------- 旧版 HTTP UI 兼容代码（默认入口已改为原生桌面 UI）

_app_dir = program_dir()
UI_LOG_PATH = os.path.join(_app_dir, "ui_error.log")
CONFIG_PATH = os.path.join(_app_dir, "MobilePerfMonitor_config.json")
LEGACY_CONFIG_PATH = os.path.join(_app_dir, "fps_config.json")
LOG_PATH = os.path.join(_app_dir, "MobilePerfMonitor.log")


def write_ui_log(message):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message))
    except OSError:
        pass


def load_config():
    previous = os.path.join(os.path.dirname(CONFIG_PATH), LEGACY_NAME.lower() + "_config.json")
    for path in (CONFIG_PATH, previous, LEGACY_CONFIG_PATH):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            continue
    return {}


def save_config(cfg):
    if (cfg.get("data_dir") and
            os.path.normcase(session_directory(cfg)) == os.path.normcase(session_directory({}))):
        cfg = dict(cfg, data_dir="sessions")
    try:
        os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        return True
    except OSError:
        return False


def list_packages(adb, serial):
    out = adb_shell(adb, serial, ["pm", "list", "packages", "-3"], timeout=40)
    pkgs = []
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("package:"):
            pkgs.append(line[len("package:"):])
    return sorted(pkgs)


def device_screen_asleep(adb, serial):
    """Best-effort screen check; vendors may omit this dumpsys field."""
    try:
        out = dumpsys(adb, serial, ["power"], timeout=10)
    except ToolError as exc:
        if adb_disconnected(exc):
            raise
        return False
    return bool(re.search(r"mWakefulness\s*=\s*(?:Asleep|Dozing)\b", out))


def app_is_foreground(adb, serial, pkg):
    """Check the resumed activity so Start does not restart an open game."""
    try:
        out = dumpsys(adb, serial, ["activity", "activities"], timeout=12)
    except ToolError as exc:
        if adb_disconnected(exc):
            raise
        return False
    for line in out.splitlines():
        if re.search(r"(?:topResumedActivity|mResumedActivity|ResumedActivity)\s*[:=]", line):
            return bool(re.search(r"\b%s/" % re.escape(pkg), line))
    return False


def launch_android_app(adb, serial, pkg):
    """Launch the selected package through ActivityManager, including over adb TCP."""
    component = None
    try:
        out = adb_shell(adb, serial,
                        ["cmd", "package", "resolve-activity", "--brief", "-a",
                         "android.intent.action.MAIN", "-c",
                         "android.intent.category.LAUNCHER", "-p", pkg], timeout=12)
        component = next((line.strip() for line in reversed(out.splitlines())
                          if line.strip().startswith(pkg + "/")), None)
    except ToolError as exc:
        if adb_disconnected(exc):
            raise
        # Older Android versions can resolve the launcher in am start.
    args = (["am", "start", "-W", "-n", component] if component else
            ["am", "start", "-W", "-a", "android.intent.action.MAIN", "-c",
             "android.intent.category.LAUNCHER", "-p", pkg])
    try:
        out = adb_shell(adb, serial, args, timeout=35)
    except ToolError as exc:
        raise ToolError("自动启动 %s 失败：%s" % (pkg, exc)) from exc
    if re.search(r"(?im)^\s*(?:Error|Exception|SecurityException):", out):
        raise ToolError("自动启动 %s 失败：%s" % (pkg, out.strip()[:500]))
    return out


def serve_ui(hub, port, echarts_path, save_path=None, open_browser=True):
    class UIHandler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path, _, query = self.path.partition("?")
            params = urllib.parse.parse_qs(query)
            if path == "/api/data":
                try:
                    all_data = "all=1" in query
                    self._send(200, json.dumps(hub.snapshot(all_data=all_data)).encode("utf-8"),
                               "application/json; charset=utf-8")
                except Exception as e:  # noqa: BLE001
                    self._send(500, json.dumps({"error": str(e)}).encode("utf-8"),
                               "application/json; charset=utf-8")
            elif path == "/api/selection":
                try:
                    start, end = (float(params[k][0]) for k in ("start", "end"))
                    if not (math.isfinite(start) and math.isfinite(end) and start < end):
                        raise ValueError
                    data = selection_stats(hub.snapshot(all_data=True), start, end)
                    self._send(200, json.dumps(data).encode("utf-8"), "application/json")
                except (ValueError, KeyError):
                    self._send(400, b'{"error":"invalid range"}', "application/json")
            elif path == "/api/devices":
                try:
                    self._send(200, json.dumps(get_devices(hub.adb)).encode("utf-8"),
                               "application/json; charset=utf-8")
                except Exception as e:  # noqa: BLE001
                    self._send(500, json.dumps({"error": str(e)}).encode("utf-8"),
                               "application/json; charset=utf-8")
            elif path == "/api/packages":
                serial = (params.get("serial") or [""])[0]
                if not serial:
                    self._send(400, b'{"error":"missing serial"}', "application/json; charset=utf-8")
                else:
                    try:
                        self._send(200, json.dumps(list_packages(hub.adb, serial)).encode("utf-8"),
                                   "application/json; charset=utf-8")
                    except Exception as e:  # noqa: BLE001
                        self._send(500, json.dumps({"error": str(e)}).encode("utf-8"),
                                   "application/json; charset=utf-8")
            elif path == "/api/layers":
                serial = (params.get("serial") or [""])[0]
                pkg = (params.get("pkg") or [""])[0]
                try:
                    layers = list_layers(hub.adb, serial)
                    if pkg:
                        hits = [l for l in layers if pkg in l]
                        if hits:
                            layers = hits
                    self._send(200, json.dumps(layers).encode("utf-8"),
                               "application/json; charset=utf-8")
                except Exception as e:  # noqa: BLE001
                    self._send(500, json.dumps({"error": str(e)}).encode("utf-8"),
                               "application/json; charset=utf-8")
            elif path == "/api/config":
                self._send(200, json.dumps(load_config()).encode("utf-8"),
                           "application/json; charset=utf-8")
            elif path == "/echarts.min.js":
                try:
                    with open(echarts_path, "rb") as f:
                        self._send(200, f.read(), "application/javascript; charset=utf-8")
                except OSError:
                    self._send(404, b"echarts missing", "text/plain")
            elif path == "/api/export":
                self._send(200, export_csv(hub).encode("utf-8-sig"),
                           "text/csv; charset=utf-8")
            elif path in ("/", "/index.html"):
                self._send(200, UI_HTML.encode("utf-8"), "text/html; charset=utf-8")
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self):
            path = self.path.split("?")[0]
            try:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                payload = json.loads(raw.decode("utf-8") or "{}")
            except ValueError:
                payload = {}
            if path == "/api/start":
                try:
                    serial = payload.get("serial") or hub.serial
                    pkg = payload.get("pkg") or ""
                    layer = payload.get("layer") or ""
                    source = payload.get("source") or "timestats"
                    interval = float(payload.get("interval") or hub.interval)
                    window_s = float(payload.get("window") or hub.window_s)
                    if not serial:
                        self._send(400, '{"ok":false,"error":"未选择设备"}'.encode("utf-8"),
                                   "application/json; charset=utf-8")
                        return
                    if source == "latency" and not layer:
                        self._send(400, '{"ok":false,"error":"latency 需要选择图层（先填入包名并加载图层）"}'.encode("utf-8"),
                                   "application/json; charset=utf-8")
                        return
                    hub.configure(source=source, serial=serial, pkg=pkg, layer=layer,
                                  interval=interval, window_s=window_s)
                    hub.restart()
                    save_config({"serial": serial, "pkg": pkg, "layer": layer, "source": source,
                                 "interval": interval, "window": window_s})
                    self._send(200, json.dumps({"ok": True}).encode("utf-8"),
                               "application/json; charset=utf-8")
                except Exception as e:  # noqa: BLE001
                    self._send(500, json.dumps({"ok": False, "error": str(e)}).encode("utf-8"),
                               "application/json; charset=utf-8")
            elif path == "/api/stop":
                hub.stop()
                self._send(200, b'{"ok":true}', "application/json; charset=utf-8")
            elif path == "/api/config":
                save_config(payload)
                self._send(200, b'{"ok":true}', "application/json; charset=utf-8")
            elif path == "/api/save":
                try:
                    target = save_path or new_session_path(session_directory(load_config()), hub.pkg, hub.layer)
                    meta = {"device": hub.serial, "pkg": hub.pkg, "layer": hub.layer,
                            "source": hub.source, "interval": hub.interval,
                            "window_s": hub.window_s, "started_at": time.strftime("%Y-%m-%d %H:%M:%S")}
                    snap = hub.snapshot(all_data=True)
                    meta.update(snap["meta"])
                    series = {"t_ms": snap["series"]["t"], "frame_ms": snap["series"]["ft"],
                              "fps_ts_ms": snap["series"]["fps_t"], "fps": snap["series"]["fps"],
                              "power": snap["series"]["power"],
                              "timestats_samples": snap["series"].get("timestats_samples", [])}
                    for _key in ("cpu_freq", "cpu_core_usage", "cpu_usage", "app_cpu", "app_rss",
                                 "app_threads", "app_memory", "thread_cpu", "ue_threads",
                                 "battery_temp", "thermal",
                                 "gpu_freq", "gpu_usage") + EXTRA_METRICS:
                        if snap["series"].get(_key):
                            series[_key] = snap["series"][_key]
                    meta.update({key: snap[key] for key in ("gpu_counter_names", "gpu_counter_note",
                                                            "gpu_counter_source", "kgsl_startup", "gpu_breaks", "sample_breaks", "frame_column")})
                    save_session(target, meta, series)
                    self._send(200, json.dumps({"ok": True, "path": target}).encode("utf-8"),
                               "application/json; charset=utf-8")
                except Exception as e:  # noqa: BLE001
                    self._send(500, json.dumps({"ok": False, "error": str(e)}).encode("utf-8"),
                               "application/json; charset=utf-8")
            else:
                self._send(404, b"not found", "text/plain")

    server = ThreadingHTTPServer(("127.0.0.1", port), UIHandler)
    try:
        print("UI 已启动: http://127.0.0.1:%d/  (Ctrl+C 停止)" % port)
        print("数据源: %s | 图层: %s | 窗口: %ss | 刷新间隔: %ss" %
              (hub.source, hub.layer or "-", hub.window_s, hub.interval))
        if open_browser:
            threading.Timer(0.6, lambda: webbrowser.open("http://127.0.0.1:%d/" % port)).start()
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n停止采集…")
    finally:
        hub.stop()
        server.server_close()


def export_csv(hub, tags=None, interval_marks=None):
    snap = hub.snapshot(all_data=True)
    s = snap["series"]
    ios = snap.get("meta", {}).get("platform") == "ios"
    app_cpu_column = ("cpu_app_pct_ios_normalized" if ios else
                      "cpu_app_pct_single_core_100")
    app_memory_column = "app_phys_footprint_mb" if ios else "app_pss_mb"
    max_cores = max((len(row[1]) for row in s.get("cpu_freq", [])), default=0)
    max_cores = max(max_cores, max((len(row[1]) for row in s.get("cpu_core_usage", [])), default=0))
    max_cores = max(max_cores, max((len(row[1]) for row in s.get("cpu_limits", [])), default=0))
    columns = ["t_ms", "fps", "frame_time_ms", "current_ua", "voltage_uv",
               "power_mw", "capacity", "power_source", "cpu_total_pct",
               app_cpu_column, "gpu_freq_mhz", "gpu_usage_pct",
               "network_rx_kib_s", "network_tx_kib_s",
               "network_rx_total_bytes", "network_tx_total_bytes",
               "app_rss_mb", app_memory_column, "app_native_heap_mb",
               "app_graphics_mb", "app_swap_pss_mb", "app_vss_mb", "app_gl_mb",
               "app_unknown_mb", "app_gfx_mb", "app_private_dirty_mb",
               "app_private_clean_mb", "device_available_memory_mb", "app_java_heap_mb",
               "app_dalvik_heap_pss_mb", "app_dalvik_other_pss_mb",
               "app_stack_pss_mb", "app_cursor_pss_mb", "app_ashmem_pss_mb",
               "app_other_dev_pss_mb", "app_threads", "battery_temp_c", "cpu_temp_c", "gpu_temp_c",
               "ue_game_cpu_pct", "ue_render_cpu_pct", "ue_rhi_cpu_pct",
               "ue_async_cpu_pct", "ue_taskgraph_cpu_pct",
               "thermal_status", "brightness_pct", "refresh_hz", "battery_level_pct",
               "marker", "point_annotation", "interval_label",
               "interval_start_ms", "interval_end_ms", "interval_color",
               "selected_interval_note", "selected_interval_start_ms",
               "selected_interval_end_ms"]
    columns += ["battery_power_mw"] + list(EXTRA_METRICS)
    columns += ["cpu%d_mhz" % i for i in range(max_cores)]
    columns += ["cpu%d_usage_pct" % i for i in range(max_cores)]
    columns += ["cpu%d_limit_mhz" % i for i in range(max_cores)]
    thread_ids = sorted({int(sample[0]) for row in s.get("thread_cpu", [])
                         for sample in (row[1] if len(row) > 1 else [])})
    for tid in thread_ids:
        columns.extend(("thread_%d_name" % tid, "thread_%d_cpu_pct" % tid))
    if not ios:
        columns.extend(("app_vm_swap_mb", "android_avail_mem_mb", "cpuss_0_temp_c",
                        "refresh_ms", "frame_column", "meminfo_rss_mb"))
    battery_column = "battery_temp_c"
    if s.get("battery_temp") and any(len(p) > 1 and p[1] is not None for p in s.get("thermal", [])):
        # Older sessions sampled the battery and the thermal sensors independently.
        battery_column = "battery_temp_fallback_c"
        columns.append(battery_column)
    windows = s.get("timestats_samples") or []
    if windows:
        columns.extend(("window_frames", "window_fps", "window_histogram_ms", "window_duration_s"))
    columns.extend(("fps_start_ms", "fps_end_ms", "frame_metadata"))
    rows = {}
    def put(t, key, value):
        # Preserve repeated timestamps within one series after a clock correction.
        # Different metrics still share a row at the same instant.
        group = rows.setdefault(float(t), [])
        for row in group:
            if key not in row:
                row[key] = value
                return
        group.append({key: value})
    lengths = {w[0]: w[4] * 1000 for w in windows}
    aggregate = snap["meta"].get("source") in ("timestats", "ios") or ios
    for t, fps in zip(s.get("fps_t", []), s.get("fps", [])):
        put(t, "fps", fps)
        if not aggregate or t in lengths:
            put(t, "fps_start_ms", t - lengths[t] if aggregate else t)
            put(t, "fps_end_ms", t if aggregate else t + 1000)
    for t, ft in zip(s.get("t", []), s.get("ft", [])):
        if ft:  # timestats 的占位 0 不是逐帧时间
            put(t, "frame_time_ms", ft)
    # Store the original histogram, never synthesize raw frames for aggregate sources.
    for t, count, rate, histogram, seconds in windows:
        put(t, "window_frames", count)
        put(t, "window_fps", rate)
        put(t, "window_histogram_ms", json.dumps(histogram or {}, separators=(",", ":")))
        put(t, "window_duration_s", seconds)
    for point in s.get("power", []):
        if len(point) >= 5:
            for key, value in zip(("current_ua", "voltage_uv", "power_mw", "capacity"),
                                  point[1:5]):
                put(point[0], key, value)
            put(point[0], "power_source", point[5] if len(point) >= 6 else "unknown")
            put(point[0], "battery_power_mw", battery_power_mw(point))
    for key in EXTRA_METRICS:
        for t, value in s.get(key, []):
            put(t, key, value)
    for series_key, csv_key in (("cpu_usage", "cpu_total_pct"),
                                ("app_cpu", app_cpu_column),
                                ("app_rss", "app_rss_mb"),
                                ("app_threads", "app_threads"),
                                ("battery_temp", battery_column),
                                ("gpu_freq", "gpu_freq_mhz"),
                                ("gpu_usage", "gpu_usage_pct"),
                                ("thermal_status", "thermal_status"),
                                ("brightness", "brightness_pct"),
                                ("refresh_rate", "refresh_hz"),
                                ("battery_level", "battery_level_pct")):
        for t, value in s.get(series_key, []):
            put(t, csv_key, value)
    for t, freqs in s.get("cpu_freq", []):
        for i, value in enumerate(freqs):
            put(t, "cpu%d_mhz" % i, value)
    for t, usages in s.get("cpu_core_usage", []):
        for i, value in enumerate(usages):
            if value is not None:
                put(t, "cpu%d_usage_pct" % i, value)
    for t, limits in s.get("cpu_limits", []):
        for i, value in enumerate(limits):
            if value is not None:
                put(t, "cpu%d_limit_mhz" % i, value)
    for row in s.get("app_memory", []):
        # TOTAL RSS and VmRSS can be different even at the same timestamp.
        for index, key in enumerate((app_memory_column, "meminfo_rss_mb", "app_native_heap_mb",
                                     "app_graphics_mb", "app_swap_pss_mb", "app_vss_mb",
                                     "app_gl_mb", "app_unknown_mb", "app_gfx_mb",
                                     "app_private_dirty_mb", "app_private_clean_mb",
                                     "device_available_memory_mb", "app_java_heap_mb",
                                     "app_dalvik_heap_pss_mb", "app_dalvik_other_pss_mb",
                                     "app_stack_pss_mb", "app_cursor_pss_mb",
                                     "app_ashmem_pss_mb", "app_other_dev_pss_mb",
                                     "app_vm_swap_mb", "android_avail_mem_mb"), start=1):
            if index < len(row) and row[index] is not None:
                put(row[0], key, row[index])
    for row in s.get("network", []):
        for index, key in enumerate(("network_rx_kib_s", "network_tx_kib_s",
                                     "network_rx_total_bytes", "network_tx_total_bytes"), start=1):
            if index < len(row) and row[index] is not None:
                put(row[0], key, row[index])
    for row in s.get("thermal", []):
        for index, key in enumerate(("battery_temp_c", "cpu_temp_c", "gpu_temp_c", "cpuss_0_temp_c"), start=1):
            if index < len(row) and row[index] is not None:
                put(row[0], key, row[index])
    for row in s.get("ue_threads", []):
        for index, key in enumerate(("ue_game_cpu_pct", "ue_render_cpu_pct",
                                     "ue_rhi_cpu_pct", "ue_async_cpu_pct",
                                     "ue_taskgraph_cpu_pct"), start=1):
            if index < len(row) and row[index] is not None:
                put(row[0], key, row[index])
    for row in s.get("thread_cpu", []):
        if len(row) > 1:
            for tid, name, cpu_pct in row[1]:
                put(row[0], "thread_%d_name" % int(tid), name)
                put(row[0], "thread_%d_cpu_pct" % int(tid), cpu_pct)
    for tag in tags or []:
        t, label = (tag.get("t"), tag.get("text")) if isinstance(tag, dict) else tag
        if t is not None:
            put(t, "marker", label)
            put(t, "point_annotation", label)
    for mark in interval_marks or []:
        start, end = float(mark["start_ms"]), mark.get("end_ms")
        end = float(end) if end is not None else None
        label = mark.get("text") or ""
        is_selection = mark.get("kind") == "selection"
        if is_selection:
            fields = (("selected_interval_note", label),
                      ("selected_interval_start_ms", start),
                      ("selected_interval_end_ms", end if end is not None else ""))
        else:
            fields = (("interval_label", label), ("interval_start_ms", start),
                      ("interval_end_ms", end if end is not None else ""),
                      ("interval_color", mark.get("color") or ""))
        for key, value in fields:
            put(start, key, value)
        for t, group in rows.items():
            if start <= t and (end is None or t < end):
                for row in group:
                    row.update(fields)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(columns)
    # Store continuity once. A trimmed CSV otherwise loses the preceding
    # baseline and evidence that its last second was observed through the cut.
    metadata = {k: snap["meta"][k] for k in ("fps_origin_ms", "selected_range_ms", "frame_context")
                if k in snap["meta"]}
    breaks = series_breaks(snap.get("sample_breaks"), "fps")
    if breaks:
        metadata["sample_breaks"] = {"fps": breaks}
    if rows and metadata:
        rows[min(rows)][0]["frame_metadata"] = json.dumps(metadata, separators=(",", ":"))
    # The replay budget is a session property, independent of display Hz samples.
    refresh = snap["meta"].get("refresh_ms")
    for t in sorted(rows):
        for row in rows[t]:
            if not ios and ("frame_time_ms" in row or "window_duration_s" in row):
                row["refresh_ms"] = refresh
                row["frame_column"] = snap.get("frame_column") or 0
            writer.writerow([t] + [row.get(key, "") for key in columns[1:]])
    return out.getvalue()


def summarize_interval_series(series, t0, t1):
    """对选中区间内的辅助指标按真实采样点计算平均、最小、最大。"""
    result = {}
    data = dict(series)
    data["battery_power_mw"] = [(row[0], battery_power_mw(row)) for row in series.get("power", [])]
    for key in ("cpu_usage", "app_cpu", "gpu_freq", "gpu_usage", "battery_power_mw",
                "battery_temp", "app_rss", "app_threads", "power", "thermal_status",
                "brightness", "refresh_rate", "battery_level") + EXTRA_METRICS:
        value_index = 3 if key == "power" else 1
        values = [float(row[value_index]) for row in data.get(key, [])
                  if len(row) > value_index and t0 <= row[0] <= t1
                  and row[value_index] is not None]
        if values:
            result[key] = (round(sum(values) / len(values), 2),
                           round(min(values), 2), round(max(values), 2), len(values))
    for series_key, names in (("app_memory", ("app_pss", "mem_rss", "app_native",
                                                "app_graphics", "app_swap_pss", "app_vss",
                                                "app_gl", "app_unknown", "app_gfx",
                                                "app_private_dirty", "app_private_clean",
                                                "device_available_memory", "app_java_heap",
                                                "app_dalvik_heap", "app_dalvik_other",
                                                "app_stack", "app_cursor", "app_ashmem",
                                                "app_other_dev", "app_vm_swap", "android_avail_mem")),
                              ("power", ("current_ua", "voltage_uv")),
                              ("network", ("network_rx", "network_tx")),
                              ("ue_threads", ("ue_game", "ue_render", "ue_rhi",
                                              "ue_async", "ue_taskgraph")),
                              ("thermal", ("temp_battery", "temp_cpu", "temp_gpu", "temp_cpuss_0"))):
        for index, name in enumerate(names, start=1):
            values = [float(row[index]) for row in series.get(series_key, [])
                      if len(row) > index and t0 <= row[0] <= t1 and row[index] is not None]
            if values:
                result[name] = (round(sum(values) / len(values), 2),
                                round(min(values), 2), round(max(values), 2), len(values))
    thread_values = {}
    for row in series.get("thread_cpu", []):
        if len(row) > 1 and t0 <= row[0] <= t1:
            for tid, _name, cpu_pct in row[1]:
                thread_values.setdefault(int(tid), []).append(float(cpu_pct))
    for tid, values in thread_values.items():
        result["thread_%d" % tid] = (round(sum(values) / len(values), 2),
                                     round(min(values), 2), round(max(values), 2), len(values))
    n_cores = max((len(row[1]) for row in series.get("cpu_core_usage", [])), default=0)
    n_cores = max(n_cores, max((len(row[1]) for row in series.get("cpu_limits", [])), default=0))
    for core in range(n_cores):
        values = [float(row[1][core]) for row in series.get("cpu_core_usage", [])
                  if t0 <= row[0] <= t1 and len(row[1]) > core
                  and row[1][core] is not None]
        if values:
            result["cpu%d_usage" % core] = (round(sum(values) / len(values), 2),
                                            round(min(values), 2), round(max(values), 2),
                                            len(values))
        values = [float(row[1][core]) for row in series.get("cpu_limits", [])
                  if t0 <= row[0] <= t1 and len(row[1]) > core
                  and row[1][core] is not None]
        if values:
            result["cpu%d_limit" % core] = (round(sum(values) / len(values), 2),
                                            round(min(values), 2), round(max(values), 2), len(values))
    return result


# ---------------------------------------------------------------- 原生桌面 UI

class ChartViewState(object):
    """共享图表视图状态：所有图使用同一时间轴和回看偏移。"""

    def __init__(self):
        self.span_ms = None          # 可视时间跨度；None = 跟随默认窗口
        self.offset_ms = 0.0         # 距数据右端的偏移；0 = 跟随最新
        self.default_span_ms = 300000.0
        self.min_span_ms = 2000.0
        self.data_start_ms = None
        self.data_end_ms = None
        self.origin_ms = None

    def reset(self):
        self.span_ms = None
        self.offset_ms = 0.0


CHART_HEIGHT = 210  # 与设备温度图一致；全部图表共用同一高度。
CHART_VALUE_FONT = ("Segoe UI", 8, "bold")
THREAD_CHART_COLORS = ("#00d27a", "#4e8cff", "#ff9d3d", "#c792ea", "#f06292")


class NativeChart(object):
    """Small dependency-free chart widget used by the Tk desktop UI.

    ECharts was useful for the original browser prototype, but it also made
    the tool feel like a web page.  This canvas intentionally keeps the
    visual language simple and native: axes, grid, threshold lines and a
    lightweight polyline are enough for FPS investigation and work offline.

    交互：滚轮在图上缩放时间跨度（上滚放大、下滚缩小，最小 2s）；
    底部横向滚动条回看历史数据（滚到最右回到"跟随最新"）；双击图表做单点标注。
    """

    def __init__(self, tk, master, title, unit, height=CHART_HEIGHT, color="#00d27a",
                 thresholds=None, selectable=False, view=None, ttk=None,
                 on_tag=None, tags=None, multi=None):
        self.tk = tk
        self.title = title
        self.unit = unit
        self.color = color
        self.thresholds = thresholds or []
        self.selectable = selectable
        self.view = view or ChartViewState()
        self.on_tag = on_tag
        self.tags = tags if tags is not None else []
        self.multi = multi if multi is not None else []
        self.unavailable = False        # 数据源不可用（如 GPU 被 SELinux 限制）
        self.hint = None                # 数据源状态提示（如功耗等待电池计更新）
        self.suppress_current = False    # 数据已过期/暂停时不显示为实时值
        self.sample_coverage = {}        # 硬件计数不连续时，按时间戳标记有效时长
        self.sample_breaks = ()          # 切换采集事件后，第一点从新一段开始
        self._hover_x = None
        self.t = []
        self.values = []
        self.empty_text = None
        self.multi_values = None
        self.selected_range = None
        self.selection_extra = []
        self.refresh_ms = REFRESH_MS_DEFAULT
        self.on_selected = None
        self.on_view_changed = None   # 视图（缩放/滚动/复位）变化时联动其他图表重绘
        self.on_hover_changed = None  # hover 十字线联动：携带 x 像素坐标（plot 区内）
        self._drag_start = None
        self._drag_x = None
        self.canvas = tk.Canvas(master, height=height, bg="#171a20", highlightthickness=0,
                                bd=0)
        self.canvas.pack(fill="both", expand=True, padx=2, pady=(0, 2))
        if ttk is not None:
            self.scrollbar = ttk.Scrollbar(master, orient="horizontal", command=self._on_scroll)
        else:
            self.scrollbar = tk.Scrollbar(master, orient="horizontal", command=self._on_scroll)
        self.scrollbar.pack(fill="x", padx=2, pady=(0, 4))
        self.scrollbar.set(0, 1)
        self.canvas.bind("<Configure>", lambda _e: self.redraw())
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Button-4>", self._on_wheel)
        self.canvas.bind("<Button-5>", self._on_wheel)
        self.canvas.bind("<Double-Button-1>", self._on_tag_click)
        self.canvas.bind("<Motion>", self._on_hover)
        self.canvas.bind("<Leave>", lambda _e: self._clear_hover())
        if selectable:
            self.canvas.bind("<ButtonPress-1>", self._press)
            self.canvas.bind("<B1-Motion>", self._motion)
            self.canvas.bind("<ButtonRelease-1>", self._release)

    def set_data(self, t, values, refresh_ms=REFRESH_MS_DEFAULT):
        self.t = list(t or [])
        self.values = list(values or [])
        self.refresh_ms = refresh_ms or REFRESH_MS_DEFAULT
        self.multi_values = None
        self.redraw()

    def set_multi_data(self, t, series_list, refresh_ms=REFRESH_MS_DEFAULT):
        """多系列数据：series_list 为 list[list]，与 __init__ 的 multi 标签一一对应。"""
        self.t = list(t or [])
        self.values = []
        self.multi_values = [list(col or []) for col in (series_list or [])]
        self.refresh_ms = refresh_ms or REFRESH_MS_DEFAULT
        self.redraw()

    def _plot_rect(self):
        w = max(self.canvas.winfo_width(), 240)
        h = max(self.canvas.winfo_height(), 110)
        return 54, 24, w - 22, h - 28

    def _x_for(self, value, lo, hi, left, right):
        if hi <= lo:
            return (left + right) / 2.0
        return left + (value - lo) / float(hi - lo) * (right - left)

    def _value_for(self, value, lo, hi, top, bottom):
        if hi <= lo:
            return (top + bottom) / 2.0
        return bottom - (value - lo) / float(hi - lo) * (bottom - top)

    def _short_unit(self):
        if self.title == "FPS":
            return " FPS"
        return self.unit.split("（", 1)[0] if self.unit else ""

    def _format_chart_value(self, value):
        if value is None:
            return "--"
        unit = self._short_unit()
        if 0 < abs(value) < (1 if unit == "MB/s" else 0.1):
            return "%.3g%s" % (value, unit)
        digits = 0 if unit == "MHz" or self.title == "FPS" else 1
        if unit in ("百万图元/s", "万面/帧"):
            digits = 2
        return ("%%.%df%%s" % digits) % (float(value), unit)

    def _selection_lines(self):
        if self.selected_range is None:
            return []
        if self.title == "FPS":
            # The caller already filtered whole windows, including end-labelled samples.
            return list(self.selection_extra)
        start, end = self.selected_range
        unit = "" if self.title == "系统热状态" else self._short_unit().strip()
        lines = []

        def add(name, values, value_unit):
            samples = []
            for t, value in zip(self.t, values):
                if not start <= t < end or value is None:
                    continue
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(number):
                    samples.append(number)
            if samples:
                digits = 0 if value_unit in ("MHz", "FPS", "mW", "mA", "mV", "Hz") else 1
                pattern = "%%.%df" % digits
                if value_unit in ("百万图元/s", "万面/帧"):
                    pattern = "%.2f" if min(samples) >= .01 else "%.4g"
                lines.append("%s  均%s  低%s  高%s%s" % (
                    name, pattern % (sum(samples) / len(samples)),
                    pattern % min(samples), pattern % max(samples), value_unit))

        if self.multi:
            for index, values in enumerate(self.multi_values or []):
                name = self.multi[index][0] if index < len(self.multi) else "系列%d" % (index + 1)
                add(name, values, unit)
        else:
            add(self.title, self.values, unit)
        return lines + list(self.selection_extra)

    def _draw_selection_overlay(self, canvas, left, top, right, bottom, xlo, xhi):
        if self.selected_range is None or xlo is None:
            return
        start, end = self.selected_range
        if end < xlo or start > xhi:
            return
        x0 = self._x_for(max(start, xlo), xlo, xhi, left, right)
        x1 = self._x_for(min(end, xhi), xlo, xhi, left, right)
        canvas.create_rectangle(x0, top, x1, bottom, outline="#00d27a",
                                dash=(4, 2), width=2)
        lines = self._selection_lines() or ["选区内无采样"]
        columns = 2 if len(lines) > 5 else 1
        rows = (len(lines) + columns - 1) // columns
        col_width = min(250, max(145, int((right - left - 24) / columns)))
        box_width = min(right - left - 12, col_width * columns + 12)
        box_height = 25 + rows * 16
        box_x = max(left + 6, min(x0 + 7, right - box_width - 5))
        box_y = top + 7
        canvas.create_rectangle(box_x, box_y, box_x + box_width, box_y + box_height,
                                fill="#262b34", outline="#00a86b")
        header = "选中 %.1fs · 均/低/高" % ((end - start) / 1000.0)
        if self.title == "FPS" and self.view.origin_ms is not None:
            header = "[%.3f, %.3f) s" % ((start - self.view.origin_ms) / 1000,
                                         (end - self.view.origin_ms) / 1000)
        canvas.create_text(box_x + 6, box_y + 4, anchor="nw", text=header,
                           fill="#dce4ee", font=("Segoe UI", 8, "bold"))
        for index, line in enumerate(lines):
            col, row = divmod(index, rows)
            canvas.create_text(box_x + 6 + col * col_width, box_y + 22 + row * 16,
                               anchor="nw", text=line, fill="#c6d5df",
                               font=("Segoe UI", 8))

    def _downsample(self, points, limit):
        if len(points) <= limit:
            return points
        step = float(len(points) - 1) / float(limit - 1)
        return [points[int(round(i * step))] for i in range(limit)]

    @staticmethod
    def _segments(points, gaps):
        """Never draw through a missing measurement, even after downsampling."""
        start = 0
        for t in gaps:
            end = bisect_left(points, (t,), start)
            if end > start:
                yield points[start:end]
                start = end
        if start < len(points):
            yield points[start:] if start else points

    def _view_range(self):
        """返回可视时间范围 (xlo, xhi)，未交互时跟随默认窗口/全量。"""
        extent = self._time_extent()
        if extent is None:
            return None, None
        first, last = extent
        total = max(last - first, 1.0)
        default = self.view.default_span_ms or total
        span = self.view.span_ms or min(default, total)
        span = min(max(span, self.view.min_span_ms), total)
        offset = min(max(self.view.offset_ms, 0.0), max(total - span, 0.0))
        xhi = last - offset
        xlo = xhi - span
        return xlo, xhi

    def _time_extent(self):
        if self.view.data_start_ms is not None and self.view.data_end_ms is not None:
            return self.view.data_start_ms, self.view.data_end_ms
        if self.t:
            return self.t[0], self.t[-1]
        return None

    def _sync_scrollbar(self, xlo, xhi):
        extent = self._time_extent()
        if extent is None:
            self.scrollbar.set(0, 1)
            return
        start, end = extent
        total = max(end - start, 1.0)
        first = max(0.0, (xlo - start) / total)
        last = min(1.0, (xhi - start) / total)
        self.scrollbar.set(first, last)

    def _on_scroll(self, *args):
        extent = self._time_extent()
        if extent is None:
            return
        start, end = extent
        total = max(end - start, 1.0)
        span = self.view.span_ms or min(self.view.default_span_ms, total)
        span = min(max(span, self.view.min_span_ms), total)
        if args and args[0] == "moveto":
            frac = min(1.0, max(0.0, float(args[1])))
            xlo = start + frac * total
            self.view.offset_ms = max(0.0, end - (xlo + span))
        elif args and args[0] == "scroll":
            num = int(args[1])
            step = span * 0.15 if args[2] == "units" else span * 0.9
            if num > 0:
                self.view.offset_ms = max(0.0, self.view.offset_ms - step)
            else:
                self.view.offset_ms = min(max(total - span, 0.0), self.view.offset_ms + step)
        self.redraw()
        self._notify_view_changed()

    def _notify_view_changed(self):
        if self.on_view_changed:
            self.on_view_changed()

    def _on_wheel(self, event):
        extent = self._time_extent()
        if extent is None:
            return "break"
        delta = getattr(event, "delta", 0)
        if delta:
            factor = 1.0 / 1.15 if delta > 0 else 1.15
        else:
            factor = 1.0 / 1.15 if getattr(event, "num", 0) == 4 else 1.15
        total = max(extent[1] - extent[0], 1.0)
        span = self.view.span_ms or min(self.view.default_span_ms, total)
        self.view.span_ms = min(max(span * factor, self.view.min_span_ms), total)
        self.redraw()
        self._notify_view_changed()
        return "break"

    def _on_reset_view(self, _e):
        self.view.reset()
        self.redraw()
        self._notify_view_changed()

    def _on_hover(self, event):
        left, top, right, bottom = self._plot_rect()
        new_x = event.x if (left <= event.x <= right and top <= event.y <= bottom) else None
        if new_x != self._hover_x:
            self._hover_x = new_x
            if self.on_hover_changed:
                self.on_hover_changed(new_x)   # 联动其他图同步十字线
            else:
                self.redraw()

    def _clear_hover(self):
        if self._hover_x is not None:
            self._hover_x = None
            if self.on_hover_changed:
                self.on_hover_changed(None)
            else:
                self.redraw()

    def _on_tag_click(self, event):
        # 双击图表在当前位置添加单点标注。
        if not self.t or not self.on_tag:
            return "break"
        left, top, right, bottom = self._plot_rect()
        if not (left <= event.x <= right and top <= event.y <= bottom):
            return "break"
        xlo, xhi = self._view_range()
        if xlo is None:
            xlo, xhi = self.t[0], self.t[-1]
        t_ms = xlo + (event.x - left) / float(max(1, right - left)) * (xhi - xlo)
        self.on_tag(t_ms)
        return "break"

    def _press(self, event):
        if not self.selectable or not self.t:
            return
        left, top, right, bottom = self._plot_rect()
        if left <= event.x <= right and top <= event.y <= bottom:
            self._drag_start = max(left, min(right, event.x))
            self._drag_x = self._drag_start

    def _motion(self, event):
        if self._drag_start is None:
            return
        left, _top, right, _bottom = self._plot_rect()
        self._drag_x = max(left, min(right, event.x))
        self.redraw()

    def _release(self, event):
        if self._drag_start is None:
            return
        left, _top, right, _bottom = self._plot_rect()
        end = max(left, min(right, event.x))
        start = self._drag_start
        self._drag_start = None
        self._drag_x = None
        if self.on_selected and self.t:
            xlo, xhi = self._view_range()
            if xlo is None:
                xlo, xhi = self.t[0], self.t[-1]
            x0 = min(start, end)
            x1 = max(start, end)
            t0 = xlo + (x0 - left) / float(max(1, right - left)) * (xhi - xlo)
            t1 = xlo + (x1 - left) / float(max(1, right - left)) * (xhi - xlo)
            self.on_selected(t0, t1)
        self.redraw()

    def redraw(self):
        c = self.canvas
        if not c.winfo_manager():
            return
        c.delete("all")
        left, top, right, bottom = self._plot_rect()
        if self.multi:
            self._draw_multi(left, top, right, bottom)
            return
        c.create_text(left, 8, anchor="nw", text="%s  (%s)" % (self.title, self.unit),
                      fill="#b6bdc9", font=("Segoe UI", 10, "bold"))
        if self.hint:
            c.create_text(right, 30, anchor="ne", text=self.hint, fill="#e8b23a",
                          font=("Segoe UI", 9, "bold"))
        if self.values and self.t and not self.suppress_current:
            # 右上角实时当前值（最新一个数据点）
            _lv = self.values[-1]
            if _lv is not None:
                _cur = self._format_chart_value(_lv)
                c.create_text(right, 8, anchor="ne", text=_cur,
                              fill=self.color, font=CHART_VALUE_FONT)
        if not self.values or not self.t:
            xlo, xhi = self._view_range()
            self._sync_scrollbar(xlo or 0, xhi or 0)
            empty_text = self.empty_text or ("数据不可用（系统权限限制）" if self.unavailable
                                             else "暂无数据，开始采集后显示")
            c.create_text((left + right) / 2, (top + bottom) / 2,
                          text=empty_text, fill="#687281",
                          font=("Segoe UI", 10))
            self._draw_selection_overlay(c, left, top, right, bottom, xlo, xhi)
            return

        xlo, xhi = self._view_range()
        if xlo is None:
            xlo, xhi = self.t[0], self.t[-1]
        if xhi <= xlo:
            xhi = xlo + 1.0
        # 视图状态提示（缩放或回看过才显示）
        if self.view.span_ms or self.view.offset_ms:
            span_s = (self.view.span_ms or min(self.view.default_span_ms,
                      max(xhi - xlo, 1.0))) / 1000.0
            c.create_text(right, 8, anchor="ne", text="视窗 %.0fs · 双击标注" % span_s,
                          fill="#8a94a3", font=("Segoe UI", 8))

        n = min(len(self.t), len(self.values))
        points = [(self.t[i], self.values[i]) for i in range(n)
                  if self.values[i] is not None and xlo <= self.t[i] <= xhi]
        if not points:
            self._sync_scrollbar(xlo, xhi)
            c.create_text((left + right) / 2, (top + bottom) / 2,
                          text="该视窗内暂无数据", fill="#687281",
                          font=("Segoe UI", 10))
            self._draw_selection_overlay(c, left, top, right, bottom, xlo, xhi)
            return
        numeric = [float(p[1]) for p in points]
        ymax = max(numeric + [float(x[0]) for x in self.thresholds])
        ymin = min(0.0, min(numeric))
        if ymax <= ymin:
            ymax = ymin + 1.0
        pad = max((ymax - ymin) * 0.08, 1.0)
        ymax += pad
        if self.title == "FPS":
            ymax = max(60.0, max(numeric) * 1.08)
        elif self.title == "FrameTime":
            ymax = min(max(ymax, 50.0), 250.0)

        # Grid and labels.
        for i in range(5):
            yv = ymin + (ymax - ymin) * i / 4.0
            y = self._value_for(yv, ymin, ymax, top, bottom)
            c.create_line(left, y, right, y, fill="#252b34")
            c.create_text(left - 7, y, anchor="e", text="%.0f" % yv,
                          fill="#7c8694", font=("Segoe UI", 8))
        c.create_line(left, bottom, right, bottom, fill="#46505d")
        origin = self.view.origin_ms if self.view.origin_ms is not None else self._time_extent()[0]
        c.create_text(left, bottom + 14, anchor="w", text="+%.1fs" % max(0.0, (xlo - origin) / 1000.0),
                      fill="#7c8694", font=("Segoe UI", 8))
        c.create_text(right, bottom + 14, anchor="e", text="+%.1fs" % max(0.0, (xhi - origin) / 1000.0),
                      fill="#7c8694", font=("Segoe UI", 8))
        for value, label, threshold_color in self.thresholds:
            if value < ymin or value > ymax:
                continue
            y = self._value_for(value, ymin, ymax, top, bottom)
            c.create_line(left, y, right, y, fill=threshold_color, dash=(5, 3))
            c.create_text(right - 2, y - 2, anchor="e", text=label,
                          fill=threshold_color, font=("Segoe UI", 8))

        # One pixel per sample is plenty for a monitoring chart and keeps the
        # Tk canvas responsive even after a long session.
        draw_points = self._downsample(points, max(40, int(right - left)))
        gaps = [t for t, pct in self.sample_coverage.items()
                if xlo <= t <= xhi and pct < gpu_counters.kgsl.MIN_AXI_COVERAGE_PCT]
        gaps.extend(t for t in self.sample_breaks if xlo <= t <= xhi)
        gaps.sort()
        for segment in self._segments(draw_points, gaps):
            coords = []
            for x, yv in segment:
                coords.extend((self._x_for(x, xlo, xhi, left, right),
                               self._value_for(float(yv), ymin, ymax, top, bottom)))
            if len(coords) >= 4:
                c.create_line(*coords, fill=self.color, width=2, smooth=False)
            elif len(coords) == 2:
                c.create_oval(coords[0] - 2, coords[1] - 2, coords[0] + 2, coords[1] + 2,
                              fill=self.color, outline="")
        # 采样点：密度自适应（总点数 ≤ 320，慢速采样时每个采样点清晰可见）
        pts_step = max(1, len(draw_points) // 320)
        for i in range(0, len(draw_points), pts_step):
            xp, yv = draw_points[i]
            px = self._x_for(xp, xlo, xhi, left, right)
            py = self._value_for(float(yv), ymin, ymax, top, bottom)
            c.create_oval(px - 1.6, py - 1.6, px + 1.6, py + 1.6, fill=self.color, outline="")
        if self.sample_coverage:
            for xp, yv in draw_points:
                if xp in self.sample_coverage:
                    px = self._x_for(xp, xlo, xhi, left, right)
                    py = self._value_for(float(yv), ymin, ymax, top, bottom)
                    c.create_oval(px - 3, py - 3, px + 3, py + 3, outline="#e8b23a", width=2)
        # 标签：竖虚线 + 顶部文字（可视范围内）
        if self.tags:
            for t_tag, text in self.tags:
                if xlo <= t_tag <= xhi:
                    x = self._x_for(t_tag, xlo, xhi, left, right)
                    c.create_line(x, top, x, bottom, fill="#ff9d3d", dash=(3, 2))
                    c.create_text(x, top - 1, anchor="s", text=text[:14],
                                  fill="#ff9d3d", font=("Segoe UI", 8, "bold"))
        # 鼠标悬停：十字线 + 该时间点的数值
        if self._hover_x is not None and points:
            hx = max(left, min(right, self._hover_x))
            h_t = xlo + (hx - left) / float(max(1, right - left)) * (xhi - xlo)
            hit = min(points, key=lambda p: abs(p[0] - h_t))
            c.create_line(hx, top, hx, bottom, fill="#9fb0c3", dash=(2, 2))
            gap = min(gaps, key=lambda t: abs(t - h_t), default=None)
            if gap is not None and abs(gap - h_t) < abs(hit[0] - h_t):
                hit_t, label = gap, "无有效读数"
            else:
                hit_t, label = hit[0], self._format_chart_value(hit[1])
                hy = self._value_for(float(hit[1]), ymin, ymax, top, bottom)
                c.create_oval(hx - 3, hy - 3, hx + 3, hy + 3, fill=self.color, outline="#ffffff")
            tip = "%+.1fs  %s" % (max(0.0, (hit_t - origin) / 1000.0), label)
            if self.title == "FPS" and getattr(self, "presentation_windows", False) and hit_t == hit[0]:
                second = (hit_t - origin) / 1000
                tip = "[%.3f, %.3f) s  %s" % (second, second + 1, label)
            if hit_t in self.sample_coverage:
                tip += "  覆盖 " + gpu_read_coverage_label(self.sample_coverage[hit_t])
            tip_w = 8 + sum(12 if ord(ch) > 127 else 7 for ch in tip)
            tip_x = hx + 8 if hx + 8 + tip_w <= right else hx - 8 - tip_w
            c.create_rectangle(tip_x, top + 2, tip_x + tip_w, top + 23,
                               fill="#262b34", outline="#46505d")
            c.create_text(tip_x + 4, top + 5, anchor="nw", text=tip,
                          fill="#f2f5f8", font=("Segoe UI", 8))
        if self._drag_start is not None and self._drag_x is not None:
            x0, x1 = sorted((self._drag_start, self._drag_x))
            c.create_rectangle(x0, top, x1, bottom, fill="#00b42a", stipple="gray25",
                               outline="#00b42a")
        else:
            self._draw_selection_overlay(c, left, top, right, bottom, xlo, xhi)
        self._sync_scrollbar(xlo, xhi)

    def _draw_multi(self, left, top, right, bottom):
        """多系列图表（CPU 各核心频率）：多条同轴折线 + 图例 + hover 全部数值。

        与单系列共享时间轴/缩放/滚动条/标签交互，仅数据与 y 轴合并多列。
        """
        c = self.canvas
        c.create_text(left, 8, anchor="nw", text="%s  (%s)" % (self.title, self.unit),
                      fill="#b6bdc9", font=("Segoe UI", 10, "bold"))
        if self.hint:
            c.create_text(right, 30, anchor="ne", text=self.hint, fill="#e8b23a",
                          font=("Segoe UI", 9, "bold"))
        cols = self.multi_values or []
        n = len(self.t)
        if not self.t or not cols or not any(col for col in cols):
            xlo, xhi = self._view_range()
            self._sync_scrollbar(xlo or 0, xhi or 0)
            empty_text = ("数据不可用（系统权限限制）" if self.unavailable
                          else "暂无数据，开始采集后显示")
            c.create_text((left + right) / 2, (top + bottom) / 2,
                          text=empty_text, fill="#687281",
                          font=("Segoe UI", 10))
            self._draw_selection_overlay(c, left, top, right, bottom, xlo, xhi)
            return
        xlo, xhi = self._view_range()
        if xlo is None:
            xlo, xhi = self.t[0], self.t[-1]
        if xhi <= xlo:
            xhi = xlo + 1.0
        if self.view.span_ms or self.view.offset_ms:
            span_s = (self.view.span_ms or min(self.view.default_span_ms,
                      max(xhi - xlo, 1.0))) / 1000.0
            c.create_text(right, 8, anchor="ne", text="视窗 %.0fs · 双击标注" % span_s,
                          fill="#8a94a3", font=("Segoe UI", 8))
        all_pts = []
        for col in cols:
            pts = [(self.t[i], col[i]) for i in range(min(n, len(col)))
                   if col[i] is not None and xlo <= self.t[i] <= xhi]
            all_pts.append(pts)
        if not any(pts for pts in all_pts):
            self._sync_scrollbar(xlo, xhi)
            c.create_text((left + right) / 2, (top + bottom) / 2,
                          text="该视窗内暂无数据", fill="#687281",
                          font=("Segoe UI", 10))
            self._draw_selection_overlay(c, left, top, right, bottom, xlo, xhi)
            return
        ymax = max(float(p[1]) for pts in all_pts for p in pts)
        ymin = 0.0
        if ymax <= ymin:
            ymax = ymin + 1.0
        pad = max((ymax - ymin) * 0.08, 1.0)
        ymax += pad
        for i in range(5):
            yv = ymin + (ymax - ymin) * i / 4.0
            y = self._value_for(yv, ymin, ymax, top, bottom)
            c.create_line(left, y, right, y, fill="#252b34")
            c.create_text(left - 7, y, anchor="e", text="%.0f" % yv,
                          fill="#7c8694", font=("Segoe UI", 8))
        c.create_line(left, bottom, right, bottom, fill="#46505d")
        origin = self.view.origin_ms if self.view.origin_ms is not None else self._time_extent()[0]
        c.create_text(left, bottom + 14, anchor="w", text="+%.1fs" % max(0.0, (xlo - origin) / 1000.0),
                      fill="#7c8694", font=("Segoe UI", 8))
        c.create_text(right, bottom + 14, anchor="e", text="+%.1fs" % max(0.0, (xhi - origin) / 1000.0),
                      fill="#7c8694", font=("Segoe UI", 8))
        for value, label, threshold_color in self.thresholds:
            if value < ymin or value > ymax:
                continue
            y = self._value_for(value, ymin, ymax, top, bottom)
            c.create_line(left, y, right, y, fill=threshold_color, dash=(5, 3))
            c.create_text(right - 2, y - 2, anchor="e", text=label,
                          fill=threshold_color, font=("Segoe UI", 8))
        # 多系列折线（颜色由 multi 标签给出）
        step_colors = ["#00d27a", "#4e8cff", "#ff9d3d", "#c792ea",
                       "#4dd0e1", "#ff6b6b", "#aed581", "#f06292",
                       "#ffb74d", "#81c784", "#64b5f6", "#e57373"]
        colors = []
        for idx in range(len(cols)):
            lab = self.multi[idx] if idx < len(self.multi) else None
            col = lab[1] if lab and lab[1] else step_colors[idx % len(step_colors)]
            colors.append(col)
        limit = max(40, int(right - left))
        for idx, pts in enumerate(all_pts):
            if not pts:
                continue
            draw = self._downsample(pts, limit)
            for segment in self._segments(draw, self.sample_breaks):
                coords = []
                for x, yv in segment:
                    coords.extend((self._x_for(x, xlo, xhi, left, right),
                                   self._value_for(float(yv), ymin, ymax, top, bottom)))
                if len(coords) >= 4:
                    c.create_line(*coords, fill=colors[idx], width=1.3, smooth=False)
                elif len(coords) == 2:
                    c.create_oval(coords[0] - 2, coords[1] - 2, coords[0] + 2, coords[1] + 2,
                                  fill=colors[idx], outline="")
            # 采样点（多系列每系列 ≤ 90 个，避免 8 核 × 上千点过密）
            pts_step = max(1, len(draw) // 90)
            for i in range(0, len(draw), pts_step):
                xp, yv = draw[i]
                px = self._x_for(xp, xlo, xhi, left, right)
                py = self._value_for(float(yv), ymin, ymax, top, bottom)
                c.create_oval(px - 1.3, py - 1.3, px + 1.3, py + 1.3,
                              fill=colors[idx], outline="")
        # 每条曲线的最新值带名称和颜色；空间不足时换到下一行。
        legend_x, legend_y = right - 4, top + 5
        for idx, col in enumerate(cols):
            label = self.multi[idx][0] if idx < len(self.multi) else "系列%d" % (idx + 1)
            value = col[-1] if col else None
            entry = "%s %s" % (label, self._format_chart_value(value))
            entry_w = max(65, len(entry) * 7 + 12)
            if legend_x - entry_w < left + 5:
                legend_x, legend_y = right - 4, legend_y + 16
            c.create_rectangle(legend_x - entry_w, legend_y - 2, legend_x,
                               legend_y + 13, fill="#202630", outline="")
            c.create_text(legend_x - 5, legend_y, anchor="ne", text=entry,
                          fill=colors[idx] if value is not None else "#7c8694",
                          font=CHART_VALUE_FONT)
            legend_x -= entry_w + 3
        # 标签
        if self.tags:
            for t_tag, text in self.tags:
                if xlo <= t_tag <= xhi:
                    x = self._x_for(t_tag, xlo, xhi, left, right)
                    c.create_line(x, top, x, bottom, fill="#ff9d3d", dash=(3, 2))
                    c.create_text(x, top - 1, anchor="s", text=text[:14],
                                  fill="#ff9d3d", font=("Segoe UI", 8, "bold"))
        # hover：列出鼠标位置每一条曲线的最近采样值。
        if self._hover_x is not None:
            hx = max(left, min(right, self._hover_x))
            h_t = xlo + (hx - left) / float(max(1, right - left)) * (xhi - xlo)
            c.create_line(hx, top, hx, bottom, fill="#9fb0c3", dash=(2, 2))
            values_at_cursor = []
            for idx, pts in enumerate(all_pts):
                hit = min(pts, key=lambda pp: abs(pp[0] - h_t)) if pts else None
                values_at_cursor.append(hit[1] if hit else None)
                if hit:
                    marker_y = self._value_for(float(hit[1]), ymin, ymax, top, bottom)
                    c.create_oval(hx - 3, marker_y - 3, hx + 3, marker_y + 3,
                                  fill=colors[idx], outline="#ffffff")
            if values_at_cursor:
                entries = [(self.multi[idx][0] if idx < len(self.multi) else "系列%d" % (idx + 1),
                            self._format_chart_value(value), colors[idx])
                           for idx, value in enumerate(values_at_cursor)]
                col_count = 2 if len(entries) > 5 else 1
                rows_per_col = (len(entries) + col_count - 1) // col_count
                widths = [max(len(name + " " + value) * 7 + 18
                              for name, value, _color in entries[j * rows_per_col:
                                                                  (j + 1) * rows_per_col])
                          for j in range(col_count)]
                box_w = sum(widths) + 12
                box_h = 24 + rows_per_col * 17
                box_x = hx + 8 if hx + 8 + box_w <= right else hx - 8 - box_w
                box_x = max(left + 2, box_x)
                box_y = min(top + 2, max(top, bottom - box_h))
                c.create_rectangle(box_x, box_y, box_x + box_w, box_y + box_h,
                                   fill="#262b34", outline="#46505d")
                c.create_text(box_x + 6, box_y + 4, anchor="nw",
                              text="+%.1fs" % max(0.0, (h_t - origin) / 1000.0),
                              fill="#dce4ee", font=("Segoe UI", 8, "bold"))
                for idx, (name, value, color) in enumerate(entries):
                    column, row = divmod(idx, rows_per_col)
                    text_x = box_x + 6 + sum(widths[:column])
                    c.create_text(text_x, box_y + 22 + row * 17, anchor="nw",
                                  text="%s %s" % (name, value),
                                  fill=color if value != "--" else "#7c8694",
                                  font=("Segoe UI", 8))
        if self._drag_start is not None and self._drag_x is not None:
            x0, x1 = sorted((self._drag_start, self._drag_x))
            c.create_rectangle(x0, top, x1, bottom, fill="#00b42a", stipple="gray25",
                               outline="#00b42a")
        else:
            self._draw_selection_overlay(c, left, top, right, bottom, xlo, xhi)
        self._sync_scrollbar(xlo, xhi)



class NativeFPSApp(object):
    """Windows-native Tk UI for the FPS collector."""

    def __init__(self, hub, adb, tk_module, ttk_module, filedialog, messagebox,
                 simpledialog=None, save_path=None, initial_start=False,
                 source_mode=None, initial_interval=None, ios_tool=None):
        self.hub = hub
        self.adb = adb
        self.tk = tk_module
        self.ttk = ttk_module
        self.filedialog = filedialog
        self.messagebox = messagebox
        self.simpledialog = simpledialog
        self.save_path = save_path or getattr(hub, "loaded_path", None)
        self.fixed_save_path = self.save_path is not None
        self.initial_start = initial_start
        self.initial_source_mode = source_mode
        self.explicit_layer = bool(hub.layer and not hub.pkg)
        self.initial_interval = initial_interval
        self._gpu_feed_path = hub.gpu_feed_path
        self.cfg = load_config()
        self.data_dir = session_directory(self.cfg)
        self.auto_save = True
        self.chart_tags = []        # 单点标注 [(t_ms, text), ...]
        self.interval_marks = []    # 打点/手选备注区间 [{start_ms, end_ms, text, kind}, ...]
        self.selected_range = None
        self._timeline_first = None
        self._timeline_last = None
        self._history_path = getattr(hub, "loaded_path", None)
        self._live_state = None
        self._recent_history_files = [path for path in self.cfg.get("recent_history_files", [])
                                      if isinstance(path, str)] if isinstance(
                                          self.cfg.get("recent_history_files"), list) else []
        if self.hub.replay_series is not None:
            self._load_replay_annotations(self.hub.replay_series)
        self.root = tk_module.Tk()
        self.root.title("MobilePerfMonitor · Android 性能分析")
        icon_dir = getattr(sys, "_MEIPASS", os.path.join(PROJECT_DIR, "assets"))
        icon_path = os.path.join(icon_dir, "MobilePerfMonitor.ico")
        if os.path.isfile(icon_path):
            try:
                self.root.iconbitmap(icon_path)
            except tk_module.TclError:
                pass
        self.root.geometry("1420x980")
        self.root.minsize(1050, 760)
        self.root.configure(bg="#111419")
        self._closed = False
        self._poll_after = None
        self._busy = False
        self._start_pending = False
        self._refresh_pending = False
        self._device_scan = 0
        self._ios_scanning = False
        self._adb_checking = False
        self._next_adb_check = time.monotonic() + 2
        self._retry_package_serial = None
        self._starting_ios = False
        self._device_map = {}        # combo label -> real serial
        self._device_ids = {}        # adb serial -> ro.serialno (stable across TCP ports)
        self._device_platforms = {}  # serial -> android / ios
        self.ios_tool = ios_tool or self.cfg.get("ios_tool") or DEFAULT_IOS_TOOL
        self._preferred_serial = self.cfg.get("serial") or self.hub.serial or ""
        self._preferred_device_id = (self.cfg.get("device_id") or
                                     (self._preferred_serial if ":" not in self._preferred_serial else ""))
        self._known_wifi_targets = (dict(self.cfg.get("wifi_targets"))
                                    if isinstance(self.cfg.get("wifi_targets"), dict) else {})
        self._resume_device_id = None
        self._reconnect_due = 0.0
        self._setup_style()
        self._build()
        try:
            os.makedirs(self.data_dir, exist_ok=True)
        except OSError as exc:
            self.error_var.set("无法创建录制目录，请选择可写的目录。%s" % exc)
        self._setup_history_menu()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self._tick_clock()
        self.root.after(80, self._initialise)

    def _load_replay_annotations(self, series):
        self.chart_tags.clear()
        self.interval_marks.clear()
        for tag in (series.get("annotations") or series.get("tags") or []):
            try:
                self.chart_tags.append((float(tag["t"]), str(tag.get("text") or "")))
            except (KeyError, TypeError, ValueError):
                continue
        for index, mark in enumerate(series.get("interval_marks") or []):
            try:
                color = mark.get("color")
                if not isinstance(color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
                    color = INTERVAL_MARK_COLORS[index % len(INTERVAL_MARK_COLORS)]
                self.interval_marks.append({
                    "start_ms": float(mark["start_ms"]),
                    "end_ms": (float(mark["end_ms"]) if mark.get("end_ms") is not None
                               else None),
                    "text": str(mark.get("text") or ""), "color": color,
                    "kind": "selection" if mark.get("kind") == "selection" else "marker"})
            except (KeyError, TypeError, ValueError, AttributeError):
                continue

    def _setup_history_menu(self):
        self.history_menu = self.tk.Menu(self.root, tearoff=0)

    def _show_history_menu(self):
        self._populate_history_menu()
        button = self.history_button
        try:
            self.history_menu.tk_popup(button.winfo_rootx(),
                                       button.winfo_rooty() + button.winfo_height())
        finally:
            self.history_menu.grab_release()

    def _populate_history_menu(self):
        menu = self.history_menu
        menu.delete(0, "end")
        menu.add_command(label="返回实时采集", command=self._return_live,
                         state="normal" if self.hub.replay_series is not None else "disabled")
        menu.add_separator()
        files = recent_session_files(self.data_dir, self._recent_history_files)
        if not files:
            menu.add_command(label="暂无历史文件", state="disabled")
        for path in files:
            label = os.path.basename(path)
            if len(label) > 52:
                label = label[:49] + "…"
            menu.add_command(label=label, command=lambda value=path:
                             self._open_history_file(value))

    def _choose_history_file(self):
        path = self.filedialog.askopenfilename(
            title="打开历史记录", initialdir=self.data_dir,
            filetypes=(("性能记录", "*.json *.pd"), ("PerfDog GPU 记录", "*.pd"),
                       ("所有文件", "*.*")))
        if path and path.lower().endswith(".pd"):
            self._import_perfdog_recording(path)
        elif path:
            self._open_history_file(path)

    def _import_perfdog_recording(self, path):
        if self._busy or self.hub.running:
            self.messagebox.showinfo("导入 PerfDog", "请在当前采集或设备操作结束后导入。")
            return
        self.status_var.set("正在读取 PerfDog GPU 记录…")

        def convert():
            target = new_session_path(self.data_dir, "PerfDog_GPU", "")
            return perfdog_gpu.import_recording(path, target)

        def done(target, error):
            if error:
                self.status_var.set("PerfDog 导入失败")
                self.messagebox.showerror("导入 PerfDog 失败", error)
            else:
                self._open_history_file(target)

        self._async(convert, done)

    def _select_gpu_feed(self, external):
        if self.hub.running or self.hub.replay_series is not None or self._busy:
            self.messagebox.showinfo("GPU 计数器来源", "请在实时采集开始前选择来源。")
            return
        path = ""
        if external:
            path = self.filedialog.askopenfilename(
                title="选择同一设备正在写入的 GPU 实时流", initialdir=self.data_dir,
                filetypes=(("GPU 实时流", "*.jsonl"),))
            if not path:
                return
        self._gpu_feed_path = path
        self.gpu_source_var.set("GPU 来源 · 本地流" if path else "GPU 来源 · 设备")
        self.status_var.set("GPU 实时流 · " + os.path.basename(path) if path else "GPU 计数器由设备采集")

    def _set_replay_controls(self):
        replay = self.hub.replay_series is not None
        self.device_combo.configure(state="disabled" if replay else "readonly")
        self.pkg_combo.configure(state="disabled" if replay else "normal")
        for button in (self.start_button, self.stop_button, self.pause_button):
            button.configure(state="disabled" if replay else "normal")
        self.mark_button.configure(state="disabled" if replay else
                                   "normal" if self.hub.running else "disabled")

    def _reset_session_view(self):
        self.selected_range = None
        self._timeline_first = None
        self._timeline_last = None
        self.view_state.reset()
        self.view_state.data_start_ms = None
        self.view_state.data_end_ms = None
        for chart in self.charts:
            chart.selected_range = None
            chart.selection_extra = []

    def _refresh_now(self):
        if self._poll_after is not None:
            self.root.after_cancel(self._poll_after)
            self._poll_after = None
        self._refresh_snapshot()

    def _open_history_file(self, path):
        try:
            meta, series = load_session(path)
            if not isinstance(meta, dict) or not isinstance(series, dict):
                raise ToolError("记录文件缺少设备信息或采样序列")
        except (OSError, ValueError, KeyError, ToolError) as exc:
            self.messagebox.showerror("打开历史记录失败", str(exc))
            return
        if self.hub.replay_series is None:
            if self.hub.running:
                self._stop()
            self._live_state = {
                "hub": self.hub, "save_path": self.save_path,
                "fixed_save_path": self.fixed_save_path,
                "tags": list(self.chart_tags),
                "marks": [dict(mark) for mark in self.interval_marks],
                "serial": self.serial_var.get(), "pkg": self.pkg_var.get(),
                "layer": self.layer_var.get(), "full": self.full_var.get()}
        replay = CollectorHub(meta.get("source") or "timestats", meta.get("layer") or "",
                              meta.get("pkg") or "", meta.get("interval") or 1.0,
                              meta.get("window_s") or 300.0, self.adb,
                              meta.get("device") or "", power=False)
        replay.replay_meta = meta
        replay.replay_series = series
        replay.chip_info = meta.get("chip")
        replay.loaded_path = path
        self.hub = replay
        self.save_path = path
        self.fixed_save_path = True
        self._history_path = path
        self._resume_device_id = None
        self._load_replay_annotations(series)
        self.serial_var.set(meta.get("device") or "")
        self.pkg_var.set(meta.get("pkg") or "")
        self.layer_var.set(meta.get("layer") or "")
        self.full_var.set(True)
        self._reset_session_view()
        self._set_replay_controls()
        self.root.title("MobilePerfMonitor · 历史记录 · %s" % os.path.basename(path))
        self._recent_history_files = [path] + [item for item in self._recent_history_files
                                               if os.path.normcase(os.path.abspath(item)) !=
                                               os.path.normcase(os.path.abspath(path))]
        self._recent_history_files = self._recent_history_files[:20]
        cfg = load_config()
        cfg["recent_history_files"] = self._recent_history_files
        save_config(cfg)
        self._refresh_now()

    def _return_live(self):
        if self.hub.replay_series is None:
            return
        state = self._live_state
        if state is None:
            cfg = load_config()
            state = {
                "hub": CollectorHub("timestats", "", cfg.get("pkg") or "",
                                    cfg.get("interval") or 1.0,
                                    cfg.get("window") or 300.0, self.adb,
                                    cfg.get("serial") or "", power=True),
                "save_path": None, "fixed_save_path": False,
                "tags": [], "marks": [], "serial": cfg.get("serial") or "",
                "pkg": cfg.get("pkg") or "", "layer": "", "full": False}
        self.hub = state["hub"]
        self.save_path = state["save_path"]
        self.fixed_save_path = state["fixed_save_path"]
        self.chart_tags.clear()
        self.chart_tags.extend(state["tags"])
        self.interval_marks.clear()
        self.interval_marks.extend(state["marks"])
        self.serial_var.set(state["serial"])
        self.pkg_var.set(state["pkg"])
        self.layer_var.set(state["layer"])
        self.full_var.set(state["full"])
        self._live_state = None
        self._history_path = None
        self._reset_session_view()
        self._set_replay_controls()
        self.root.title("MobilePerfMonitor · Android 性能分析")
        self._refresh_now()
        self._load_devices()

    def _setup_style(self):
        style = self.ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TFrame", background="#111419")
        style.configure("Panel.TFrame", background="#1b2028")
        style.configure("TLabel", background="#111419", foreground="#d9dee7")
        style.configure("Muted.TLabel", background="#111419", foreground="#8f9aaa",
                        font=("Segoe UI", 8))
        style.configure("SidebarTitle.TLabel", background="#111419", foreground="#f2f5f8",
                        font=("Segoe UI", 11, "bold"))
        style.configure("Sidebar.TLabel", background="#111419", foreground="#d9dee7",
                        font=("Segoe UI", 8))
        style.configure("Panel.TLabel", background="#1b2028", foreground="#d9dee7",
                        font=("Segoe UI", 8))
        style.configure("Title.TLabel", background="#111419", foreground="#f2f5f8",
                        font=("Segoe UI", 18, "bold"))
        style.configure("Card.TFrame", background="#1b2028")
        style.configure("CardKey.TLabel", background="#1b2028", foreground="#8f9aaa",
                        font=("Segoe UI", 8))
        style.configure("CardValue.TLabel", background="#1b2028", foreground="#f2f5f8",
                        font=("Segoe UI", 10, "bold"))
        style.configure("CardSmallValue.TLabel", background="#1b2028", foreground="#f2f5f8",
                        font=("Segoe UI", 9, "bold"))
        style.configure("ChipValue.TLabel", background="#1b2028", foreground="#c6cdd8",
                        font=("Segoe UI", 8))
        style.configure("TButton", padding=(10, 5))
        style.configure("Accent.TButton", background="#00a86b", foreground="white")
        style.map("Accent.TButton", background=[("active", "#00c47d")])
        style.configure("Sidebar.TButton", padding=(3, 2), font=("Segoe UI", 8))
        style.configure("Sidebar.TMenubutton", padding=(4, 2), font=("Segoe UI", 8))
        style.configure("SidebarPair.TButton", padding=(1, 1), font=("Segoe UI", 7))
        style.configure("SidebarControl.TButton", padding=(1, 4), font=("Segoe UI", 8))
        style.configure("SidebarPairAccent.TButton", padding=(1, 1), font=("Segoe UI", 7),
                        background="#00a86b", foreground="white")
        style.map("SidebarPairAccent.TButton", background=[("active", "#00c47d")])
        style.configure("SidebarControlAccent.TButton", padding=(1, 4), font=("Segoe UI", 8),
                        background="#00a86b", foreground="white")
        style.map("SidebarControlAccent.TButton", background=[("active", "#00c47d")])
        style.configure("SidebarAccent.TButton", padding=(3, 2), font=("Segoe UI", 8),
                        background="#00a86b", foreground="white")
        style.map("SidebarAccent.TButton", background=[("active", "#00c47d")])
        style.configure("Sidebar.TCheckbutton", background="#111419", font=("Segoe UI", 8))
        style.configure("TCombobox", fieldbackground="#202630", background="#202630",
                        foreground="#f2f5f8", arrowcolor="#c6cdd8")
        style.configure("Horizontal.TScrollbar", background="#3a4048", troughcolor="#1f242b",
                        bordercolor="#1f242b", arrowcolor="#8f9aaa", relief="flat")
        style.map("Horizontal.TScrollbar", background=[("active", "#4a525c")])
        style.configure("Vertical.TScrollbar", background="#3a4048", troughcolor="#1f242b",
                        bordercolor="#1f242b", arrowcolor="#8f9aaa", relief="flat")
        style.map("Vertical.TScrollbar", background=[("active", "#4a525c")])
        style.map("TCombobox", fieldbackground=[("readonly", "#262b34")],
                  foreground=[("readonly", "#f2f5f8")],
                  selectbackground=[("readonly", "#00a86b")],
                  selectforeground=[("readonly", "#ffffff")])
        # Dropdown popup list: the ttk combobox is backed by a Tk Listbox,
        # which keeps the default light theme unless styled via option_add.
        try:
            self.root.option_add("*TCombobox*Listbox.background", "#262b34")
            self.root.option_add("*TCombobox*Listbox.foreground", "#f2f5f8")
            self.root.option_add("*TCombobox*Listbox.selectBackground", "#00a86b")
            self.root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
            self.root.option_add("*TCombobox*Listbox.font", ("Segoe UI", 8))
            self.root.option_add("*TCombobox*Listbox.borderWidth", 0)
        except Exception:
            pass

    def _build(self):
        tk = self.tk
        ttk = self.ttk
        outer = ttk.Frame(self.root, padding=(6, 6, 6, 6))
        outer.pack(fill="both", expand=True)
        sidebar = ttk.Frame(outer, width=160)
        sidebar.pack(side="left", fill="y", padx=(0, 6))
        sidebar.pack_propagate(False)
        self.sidebar_scroll = tk.Canvas(sidebar, bg="#111419", highlightthickness=0,
                                        bd=0, width=145)
        self.sidebar_scroll.pack(side="left", fill="both", expand=True)
        side_vsb = ttk.Scrollbar(sidebar, orient="vertical", style="Vertical.TScrollbar",
                                 command=self.sidebar_scroll.yview)
        side_vsb.pack(side="right", fill="y")
        self.sidebar_scroll.configure(yscrollcommand=side_vsb.set)
        side_inner = ttk.Frame(self.sidebar_scroll)
        self._side_win = self.sidebar_scroll.create_window((0, 0), window=side_inner,
                                                            anchor="nw")
        side_inner.bind("<Configure>", lambda _e: self.sidebar_scroll.configure(
            scrollregion=self.sidebar_scroll.bbox("all")))
        self.sidebar_scroll.bind("<Configure>", lambda e: self.sidebar_scroll.itemconfigure(
            self._side_win, width=e.width))
        self.sidebar_scroll.bind("<MouseWheel>", self._on_sidebar_scroll)
        self.sidebar_scroll.bind("<Button-4>", self._on_sidebar_scroll)
        self.sidebar_scroll.bind("<Button-5>", self._on_sidebar_scroll)
        header = ttk.Frame(side_inner)
        header.pack(fill="x", pady=(0, 5))
        title = ttk.Label(header, text="MobilePerfMonitor", style="SidebarTitle.TLabel")
        title.pack(anchor="w")
        self._sidebar_min_width = max(160, title.winfo_reqwidth() + side_vsb.winfo_reqwidth() + 4)
        sidebar.configure(width=self._sidebar_min_width)
        self.root.bind("<Configure>", self._resize_sidebar, add="+")
        timing = ttk.Frame(header)
        timing.pack(fill="x")
        self.time_var = tk.StringVar(value=time.strftime("%H:%M:%S"))
        ttk.Label(timing, textvariable=self.time_var, style="Muted.TLabel").pack(side="right")
        self.tag_window = ttk.Label(timing, text="窗口: -", style="Muted.TLabel")
        self.tag_window.pack(side="left")
        self.status_var = tk.StringVar(value="就绪")
        self.status_label = ttk.Label(header, textvariable=self.status_var, style="Muted.TLabel")
        self.status_label.pack(anchor="w")

        controls = ttk.Frame(side_inner, style="Panel.TFrame", padding=3)
        controls.pack(fill="x", pady=(0, 5))
        self.serial_var = tk.StringVar(value=self.cfg.get("serial") or self.hub.serial or "")
        self.pkg_var = tk.StringVar(value=self.cfg.get("pkg") or self.hub.pkg or "")
        self.source_var = tk.StringVar(value=self.initial_source_mode or "auto")
        self.layer_var = tk.StringVar(value=self.hub.layer or "")
        initial_interval = (self.initial_interval if self.initial_interval is not None else
                            self.hub.interval if self.hub.replay_series is not None else
                            self.cfg.get("interval", self.hub.interval))
        self.interval_var = tk.StringVar(value="%ss" % ("%g" % normalize_sample_interval(initial_interval)))

        ttk.Label(controls, text="设备", style="Panel.TLabel").pack(anchor="w")
        self.device_combo = ttk.Combobox(controls, textvariable=self.serial_var, width=18,
                                          state="readonly", font=("Segoe UI", 8))
        self.device_combo.pack(fill="x", pady=(1, 2))
        self.device_combo.bind("<<ComboboxSelected>>", self._device_selected)
        device_buttons = ttk.Frame(controls, style="Panel.TFrame")
        device_buttons.pack(fill="x", pady=(0, 3))
        ttk.Button(device_buttons, text="刷新设备", style="SidebarPair.TButton",
                   command=self._load_devices).pack(side="left", fill="x", expand=True, padx=(0, 1))
        self.wifi_button = ttk.Button(device_buttons, text="无线连接",
                                      style="SidebarPair.TButton",
                                      command=self._adb_wifi_connect)
        self.wifi_button.pack(side="left", fill="x", expand=True)
        ttk.Label(controls, text="应用包名", style="Panel.TLabel").pack(anchor="w")
        self.pkg_combo = ttk.Combobox(controls, textvariable=self.pkg_var, width=18,
                                      font=("Segoe UI", 8))
        self.pkg_combo.pack(fill="x", pady=(1, 2))
        collection_buttons = ttk.Frame(controls, style="Panel.TFrame")
        collection_buttons.pack(fill="x")
        for col in range(3):
            collection_buttons.columnconfigure(col, weight=1, uniform="collection")
        self.pause_text = tk.StringVar(value="暂停")
        self.start_button = ttk.Button(collection_buttons, text="开始", width=4,
                                       style="SidebarControlAccent.TButton", command=self._start)
        self.start_button.grid(row=0, column=0, sticky="ew", padx=1)
        self.stop_button = ttk.Button(collection_buttons, text="停止", width=4,
                                      style="SidebarControl.TButton", command=self._stop)
        self.stop_button.grid(row=0, column=1, sticky="ew", padx=1)
        self.pause_button = ttk.Button(collection_buttons, textvariable=self.pause_text, width=4,
                                       style="SidebarControl.TButton", command=self._pause)
        self.pause_button.grid(row=0, column=2, sticky="ew", padx=1)
        self.gpu_source_var = tk.StringVar(
            value="GPU 来源 · 本地流" if self._gpu_feed_path else "GPU 来源 · 设备")
        self.gpu_source_button = ttk.Menubutton(controls, textvariable=self.gpu_source_var,
                                               style="Sidebar.TMenubutton")
        self.gpu_source_button.pack(fill="x", pady=(3, 0))
        gpu_menu = tk.Menu(self.gpu_source_button, tearoff=False, bg="#252b34", fg="#e2ebf7",
                           activebackground="#315e8d", activeforeground="white")
        gpu_menu.add_command(label="设备直接采集（KGSL / Perfetto）", command=lambda: self._select_gpu_feed(False))
        gpu_menu.add_command(label="选择本地 GPU 实时流…", command=lambda: self._select_gpu_feed(True))
        self.gpu_source_button.configure(menu=gpu_menu)

        cards = ttk.Frame(side_inner)
        cards.pack(fill="x", pady=(0, 3))
        self.chip_var = tk.StringVar(value="未采集\n开始采集后自动读取")
        chip_card = ttk.Frame(cards, style="Card.TFrame", padding=(5, 2))
        chip_card.pack(fill="x", pady=(0, 2))
        ttk.Label(chip_card, text="芯片信息", style="CardKey.TLabel").pack(anchor="w")
        ttk.Label(chip_card, textvariable=self.chip_var, style="ChipValue.TLabel",
                  wraplength=140, justify="left").pack(anchor="w")
        self.metric_vars = {}
        metrics_grid = ttk.Frame(cards)
        metrics_grid.pack(fill="x")
        metrics_grid.columnconfigure(0, weight=1, uniform="metrics")
        metrics_grid.columnconfigure(1, weight=1, uniform="metrics")
        metrics = (("fps_now", "最近窗口 FPS"), ("avg_fps", "Avg FPS"),
                   ("frames", "总帧数"), ("time", "时长"))
        for index, (key, label) in enumerate(metrics):
            card = ttk.Frame(metrics_grid, style="Card.TFrame", padding=(3, 2))
            card.grid(row=index // 2, column=index % 2, sticky="nsew", padx=1, pady=1)
            ttk.Label(card, text=label, style="CardKey.TLabel").pack(anchor="w")
            var = tk.StringVar(value="-")
            self.metric_vars[key] = var
            ttk.Label(card, textvariable=var, style="CardValue.TLabel",
                      wraplength=64,
                      justify="left").pack(anchor="w")

        aux_cards = ttk.Frame(side_inner)
        aux_cards.pack(fill="x", pady=(0, 3))
        aux_cards.columnconfigure(0, weight=1, uniform="aux")
        aux_cards.columnconfigure(1, weight=1, uniform="aux")
        self.aux_vars = {}
        self.aux_labels = {}
        for i, (key, label) in enumerate((("cpu_total", "整机 CPU"),
                                           ("gpu_usage", "GPU 使用率"),
                                           (POLYGON_RATE, "裁剪前图元/s"),
                                           (TRIANGLES_PER_FRAME, "三角面/帧(估)"),
                                           ("gpu_busy_ms_per_frame", "GPU 忙碌/帧"),
                                           ("app_cpu_ms_per_frame", "CPU 消耗/帧"),
                                           ("energy_mj_per_frame", "整机能耗/帧"),
                                           ("cpu_temp", "CPU 最高温"),
                                           ("gpu_temp", "GPU 最高温"),
                                           ("power", "电池功率"),
                                           ("battery_temp", "电池温度"),
                                           ("voltage", "电压"),
                                           ("current", "电流"),
                                           ("app_pss", "应用 PSS"),
                                           ("app_rss", "应用 RSS"),
                                           ("thread_top_cpu", "热点线程"))):
            card = ttk.Frame(aux_cards, style="Card.TFrame", padding=(3, 2))
            card.grid(row=i // 2, column=i % 2, sticky="nsew", padx=1, pady=1)
            self.aux_labels[key] = ttk.Label(card, text=label, style="CardKey.TLabel")
            self.aux_labels[key].pack(anchor="w")
            var = tk.StringVar(value="--")
            self.aux_vars[key] = var
            ttk.Label(card, textvariable=var, style="CardSmallValue.TLabel",
                      wraplength=64, justify="left").pack(anchor="w")

        chart_tools = ttk.Frame(side_inner)
        chart_tools.pack(fill="x", pady=(0, 3), before=cards)
        interval_row = ttk.Frame(chart_tools)
        interval_row.pack(fill="x", pady=(0, 2))
        ttk.Label(interval_row, text="采样周期", style="Sidebar.TLabel").pack(side="left")
        self.interval_combo = ttk.Combobox(
            interval_row, textvariable=self.interval_var, width=6, state="readonly",
            values=tuple("%gs" % value for value in SAMPLE_INTERVAL_CHOICES),
            font=("Segoe UI", 8))
        self.interval_combo.pack(side="right")
        self.interval_combo.bind("<<ComboboxSelected>>", self._interval_changed)
        ttk.Button(chart_tools, text="图表管理", style="Sidebar.TButton",
                   command=self._open_chart_manager).pack(fill="x")

        self.chart_frame = ttk.Frame(outer, style="Panel.TFrame", padding=(8, 8, 8, 2))
        self.chart_frame.pack(side="left", fill="both", expand=True)
        timeline_row = ttk.Frame(self.chart_frame, style="Panel.TFrame")
        timeline_row.pack(side="top", fill="x", pady=(0, 5))
        self.timeline = tk.Canvas(timeline_row, height=36, bg="#262b34",
                                  highlightthickness=0, bd=0, cursor="crosshair")
        self.timeline.pack(side="left", fill="x", expand=True)
        self.timeline.bind("<Configure>", lambda _e: self._draw_timeline())
        self.timeline.bind("<Double-Button-1>", self._timeline_double_click)
        self.mark_button = ttk.Button(timeline_row, text="打点", width=6, state="disabled",
                                      style="SidebarControl.TButton", command=self._mark_now)
        self.mark_button.pack(side="right", padx=(6, 0), fill="y")
        self.view_state = ChartViewState()
        self.chart_scroll = tk.Canvas(self.chart_frame, bg="#1b2028", highlightthickness=0, bd=0)
        self.chart_scroll.pack(side="left", fill="both", expand=True)
        chart_vsb = ttk.Scrollbar(self.chart_frame, orient="vertical", style="Vertical.TScrollbar",
                                  command=self.chart_scroll.yview)
        chart_vsb.pack(side="right", fill="y")
        self.chart_scroll.configure(yscrollcommand=chart_vsb.set)
        charts_inner = ttk.Frame(self.chart_scroll, style="Panel.TFrame")
        self._charts_win = self.chart_scroll.create_window((0, 0), window=charts_inner, anchor="nw")
        charts_inner.bind("<Configure>",
                          lambda _e: self.chart_scroll.configure(scrollregion=self.chart_scroll.bbox("all")))
        self.chart_scroll.bind("<Configure>",
                               lambda e: self.chart_scroll.itemconfigure(self._charts_win, width=e.width))
        self.chart_scroll.bind("<MouseWheel>", self._on_chart_scroll)
        self.chart_scroll.bind("<Button-4>", self._on_chart_scroll)
        self.chart_scroll.bind("<Button-5>", self._on_chart_scroll)
        self.fps_chart = NativeChart(tk, charts_inner, "FPS", "采样窗口",
                                     height=CHART_HEIGHT, color="#00d27a",
                                     thresholds=((60, "60", "#f53f3f"), (120, "120", "#ff9d3d")),
                                     selectable=True, view=self.view_state, ttk=ttk,
                                     on_tag=self._add_tag, tags=self.chart_tags)
        def metric_chart(title, unit, color):
            return NativeChart(tk, charts_inner, title, unit, height=CHART_HEIGHT, color=color,
                               view=self.view_state, ttk=ttk, on_tag=self._add_tag, tags=self.chart_tags)

        self.frame_charts = {
            key: metric_chart(title, unit, color)
            for key, (title, unit, color, _, _) in FRAME_METRICS.items()}
        self.power_chart = metric_chart("电池端功率", "mW", "#ff9d3d")
        self.voltage_chart = metric_chart("电池电压", "mV", "#c68bff")
        self.current_chart = metric_chart("电池电流", "mA", "#4e8cff")
        self.gpu_counter_charts = {
            key: metric_chart(title, unit, color)
            for key, (title, unit, _scale, color) in gpu_counters.METRICS.items()}
        self.cpu_chart = NativeChart(tk, charts_inner, "CPU 频率", "MHz",
                                     height=CHART_HEIGHT, color="#4e8cff",
                                     view=self.view_state, ttk=ttk,
                                     on_tag=self._add_tag, tags=self.chart_tags,
                                     multi=[("cpu%d" % i, "#%s" % c) for i, c in enumerate(
                                         ("00d27a", "4e8cff", "ff9d3d", "c792ea",
                                          "4dd0e1", "ff6b6b", "aed581", "f06292"))])
        self.cpu_limit_chart = NativeChart(
            tk, charts_inner, "CPU Frequency Limits（调度上限）", "MHz", height=CHART_HEIGHT,
            view=self.view_state, ttk=ttk, on_tag=self._add_tag, tags=self.chart_tags,
            multi=[("cpu%d" % i, "#%s" % c) for i, c in enumerate(
                ("00d27a", "4e8cff", "ff9d3d", "c792ea",
                 "4dd0e1", "ff6b6b", "aed581", "f06292"))])
        self.cpu_usage_chart = NativeChart(tk, charts_inner, "整机 CPU 使用率", "%（全部核心合计）",
                                           height=CHART_HEIGHT, color="#4dd0e1",
                                           view=self.view_state, ttk=ttk,
                                           on_tag=self._add_tag, tags=self.chart_tags)
        self.cpu_core_chart = NativeChart(
            tk, charts_inner, "CPU 各核使用率", "%", height=CHART_HEIGHT,
            view=self.view_state, ttk=ttk, on_tag=self._add_tag, tags=self.chart_tags,
            multi=[("cpu%d" % i, "#%s" % c) for i, c in enumerate(
                ("00d27a", "4e8cff", "ff9d3d", "c792ea",
                 "4dd0e1", "ff6b6b", "aed581", "f06292"))])
        self.app_cpu_chart = NativeChart(tk, charts_inner, "应用 CPU 使用率", "%（单核=100）",
                                         height=CHART_HEIGHT, color="#ffd166",
                                         view=self.view_state, ttk=ttk,
                                         on_tag=self._add_tag, tags=self.chart_tags)
        self.gpu_freq_chart = NativeChart(tk, charts_inner, "GPU 频率", "MHz",
                                          height=CHART_HEIGHT, color="#c792ea",
                                          view=self.view_state, ttk=ttk,
                                          on_tag=self._add_tag, tags=self.chart_tags)
        self.gpu_usage_chart = NativeChart(tk, charts_inner, "GPU 使用率", "%",
                                           height=CHART_HEIGHT, color="#f06292",
                                           view=self.view_state, ttk=ttk,
                                           on_tag=self._add_tag, tags=self.chart_tags)
        self.network_chart = NativeChart(
            tk, charts_inner, "Network（应用 UID）", "KiB/s", height=CHART_HEIGHT,
            view=self.view_state, ttk=ttk, on_tag=self._add_tag, tags=self.chart_tags,
            multi=[("接收", "#4dd0e1"), ("发送", "#ff9d3d")])
        self.temp_chart = NativeChart(tk, charts_inner, "设备温度", "°C",
                                      height=CHART_HEIGHT, color="#ff6b6b",
                                      view=self.view_state, ttk=ttk,
                                      on_tag=self._add_tag, tags=self.chart_tags,
                                      multi=list(THERMAL_LINES[:3]))
        self.thermal_status_chart = NativeChart(
            tk, charts_inner, "系统热状态", "级别 0–6", height=CHART_HEIGHT,
            color="#ff9d3d", view=self.view_state, ttk=ttk,
            on_tag=self._add_tag, tags=self.chart_tags)
        self.brightness_chart = NativeChart(
            tk, charts_inner, "屏幕亮度", "%", height=CHART_HEIGHT,
            color="#ffd166", view=self.view_state, ttk=ttk,
            on_tag=self._add_tag, tags=self.chart_tags)
        self.refresh_chart = NativeChart(
            tk, charts_inner, "屏幕刷新率", "Hz", height=CHART_HEIGHT,
            color="#4dd0e1", view=self.view_state, ttk=ttk,
            on_tag=self._add_tag, tags=self.chart_tags)
        self.battery_level_chart = NativeChart(
            tk, charts_inner, "电池电量", "%", height=CHART_HEIGHT,
            color="#81c784", view=self.view_state, ttk=ttk,
            on_tag=self._add_tag, tags=self.chart_tags)
        self.memory_chart = NativeChart(tk, charts_inner, "Memory Usage", "MiB",
                                        height=CHART_HEIGHT, color="#aed581",
                                        view=self.view_state, ttk=ttk,
                                        on_tag=self._add_tag, tags=self.chart_tags,
                                        multi=[(name, color) for _, name, color in MEMORY_USAGE_LINES])
        self.memory_breakdown_chart = NativeChart(
            tk, charts_inner, "Memory Detail（PSS）", "MiB", height=CHART_HEIGHT,
            view=self.view_state, ttk=ttk, on_tag=self._add_tag, tags=self.chart_tags,
            multi=[("NativePss", "#b67bf2"), ("Gfx", "#fb8581"),
                   ("GL", "#78b42d"), ("Unknown", "#daac46"),
                   ("Dalvik Heap", "#62b0e8"), ("Dalvik Other", "#5969dc"),
                   ("Stack", "#ff8c48"), ("Cursor", "#46c6c1"),
                   ("Ashmem", "#e050d1"), ("Other dev", "#e2ae37")])
        self.vss_chart = NativeChart(
            tk, charts_inner, "应用 VSS 虚拟内存", "MiB", height=CHART_HEIGHT,
            view=self.view_state, ttk=ttk, on_tag=self._add_tag, tags=self.chart_tags,
            color="#81c784")
        self.threads_chart = NativeChart(
            tk, charts_inner, "应用线程 CPU Top 5", "%（单核=100）", height=CHART_HEIGHT,
            view=self.view_state, ttk=ttk, on_tag=self._add_tag, tags=self.chart_tags,
            multi=[("线程", "#00d27a")])
        chart_items = (
            ("fps", self.fps_chart), *self.frame_charts.items(), ("power", self.power_chart),
            ("voltage", self.voltage_chart), ("current", self.current_chart),
            ("cpu_freq", self.cpu_chart), ("cpu_usage", self.cpu_usage_chart),
            ("cpu_limits", self.cpu_limit_chart),
            ("cpu_core", self.cpu_core_chart), ("app_cpu", self.app_cpu_chart),
            ("gpu_freq", self.gpu_freq_chart), ("gpu_usage", self.gpu_usage_chart),
            ("network", self.network_chart),
            ("temperature", self.temp_chart),
            ("thermal_status", self.thermal_status_chart),
            ("brightness", self.brightness_chart),
            ("refresh_rate", self.refresh_chart),
            ("battery_level", self.battery_level_chart),
            ("memory", self.memory_chart),
            ("memory_detail", self.memory_breakdown_chart), ("vss", self.vss_chart),
            ("thread_cpu", self.threads_chart),
            *self.gpu_counter_charts.items())
        self.chart_by_id = dict(chart_items)
        self.charts = charts = tuple(self.chart_by_id.values())
        defaults = [key for key, _chart in chart_items]
        saved_order = self.cfg.get("chart_order")
        self.chart_order = ([("thread_cpu" if key == "ue_threads" else key)
                             for key in saved_order
                             if ("thread_cpu" if key == "ue_threads" else key) in self.chart_by_id]
                            if isinstance(saved_order, list) else [])
        self.chart_order = list(dict.fromkeys(self.chart_order))
        if "fps" in self.chart_order:
            after_fps = self.chart_order.index("fps") + 1
            self.chart_order[after_fps:after_fps] = [
                key for key in FRAME_METRICS if key not in self.chart_order]
        self.chart_order += [key for key in defaults if key not in self.chart_order]
        saved_visible = self.cfg.get("chart_visible")
        if isinstance(saved_visible, dict) and "thread_cpu" not in saved_visible:
            saved_visible["thread_cpu"] = saved_visible.get("ue_threads", True)
        if isinstance(saved_visible, dict):
            # Upgrading must not turn on KGSL in a power-only capture, or
            # start FPS collection in a counter-only capture.
            all_counters = all(saved_visible.get(k, True) for k in gpu_counters.METRICS if k != POLYGON_RATE)
            saved_visible.setdefault(POLYGON_RATE, all_counters)
            saved_visible.setdefault(TRIANGLES_PER_FRAME, saved_visible[POLYGON_RATE] and
                                     saved_visible.get("fps", True))
        self.chart_visible = {key: saved_visible.get(key, True) is not False
                              if isinstance(saved_visible, dict) else True
                              for key in defaults}
        self._sync_chart_selection()
        self.empty_charts_label = ttk.Label(
            charts_inner, text="所有图表已隐藏。点击左侧「图表管理」重新显示。",
            style="Muted.TLabel")
        self._build_gpu_notice(charts_inner)
        self._chart_manager_win = None
        self._chart_manager_list = None
        self._apply_chart_layout()
        for ch in charts:
            ch.selectable = True
            ch.on_selected = self._select_range
            ch.canvas.bind("<ButtonPress-1>", ch._press)
            ch.canvas.bind("<B1-Motion>", ch._motion)
            ch.canvas.bind("<ButtonRelease-1>", ch._release)
            ch.canvas.bind("<Button-3>", lambda event, chart=ch:
                           self._chart_context_menu(chart, event))
        # 所有图表共享同一 view_state：任一图缩放/回看/复位后全部联动重绘
        def _sync_views():
            for _ch in charts:
                _ch.redraw()
            self._draw_timeline()
        for _ch in charts:
            _ch.on_view_changed = _sync_views
        # hover 联动：任一图移动鼠标，其余图在同一时间轴位置显示十字线
        def _sync_hover(x_px):
            for _ch in charts:
                _ch._hover_x = x_px
                _ch.redraw()
        for _ch in charts:
            _ch.on_hover_changed = _sync_hover

        actions = ttk.Frame(side_inner)
        actions.pack(fill="x", pady=(0, 4), before=cards)
        action_row1 = ttk.Frame(actions)
        action_row1.pack(fill="x", pady=(0, 2))
        ttk.Button(action_row1, text="导出 CSV", style="SidebarPair.TButton",
                   command=self._export).pack(side="left", fill="x", expand=True, padx=(0, 1))
        ttk.Button(action_row1, text="打开文件", style="SidebarPair.TButton",
                   command=self._choose_history_file).pack(side="left", fill="x", expand=True)
        action_row2 = ttk.Frame(actions)
        action_row2.pack(fill="x", pady=(0, 2))
        self.history_button = ttk.Button(action_row2, text="历史记录",
                                         style="SidebarPair.TButton",
                                         command=self._show_history_menu)
        self.history_button.pack(side="left", fill="x", expand=True, padx=(0, 1))
        ttk.Button(action_row2, text="设备信息", style="SidebarPair.TButton",
                   command=self._show_device_info).pack(side="left", fill="x", expand=True)
        self.full_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(actions, text="显示全部数据", variable=self.full_var,
                        style="Sidebar.TCheckbutton",
                        command=self._refresh_snapshot).pack(anchor="w", pady=(0, 2))
        bottom = ttk.Frame(side_inner)
        bottom.pack(fill="x", pady=(3, 2))
        ttk.Label(bottom, text="数据目录", style="Sidebar.TLabel").pack(anchor="w")
        self.data_dir_var = tk.StringVar(value=self._short_data_dir())
        dir_label = ttk.Label(bottom, textvariable=self.data_dir_var, style="Muted.TLabel",
                              wraplength=140, justify="left", cursor="hand2")
        dir_label.pack(fill="x", pady=(1, 2))
        dir_label.bind("<Button-1>", lambda _e: self.messagebox.showinfo("数据目录", self.data_dir))
        dir_buttons = ttk.Frame(bottom)
        dir_buttons.pack(fill="x", pady=(0, 2))
        ttk.Button(dir_buttons, text="选择目录", style="SidebarPair.TButton",
                   command=self._pick_data_dir).pack(side="left", fill="x", expand=True, padx=(0, 1))
        ttk.Button(dir_buttons, text="打开目录", style="SidebarPair.TButton",
                   command=self._open_data_dir).pack(side="left", fill="x", expand=True)
        self.error_var = tk.StringVar(value="")
        ttk.Label(bottom, textvariable=self.error_var, foreground="#ff6b6b",
                  wraplength=140, justify="left", style="Sidebar.TLabel").pack(fill="x")
        self._bind_sidebar_wheel(side_inner)

    def _resize_sidebar(self, event):
        if event.widget is self.root:
            # About one tenth of the window; keep forms usable at the minimum size.
            width = max(self._sidebar_min_width, min(220, int(event.width * 0.11)))
            self.sidebar_scroll.master.configure(width=width)

    def _short_data_dir(self):
        path = os.path.normpath(self.data_dir)
        name = os.path.basename(path)
        parent = os.path.basename(os.path.dirname(path))
        short = os.path.join(parent, name) if parent else (name or path)
        return "..." + short[-23:] if len(short) > 26 else short

    def _pick_ios_tool(self):
        path = self.filedialog.askopenfilename(
            title="选择 tidevice 可执行文件", filetypes=(("可执行文件", "*.exe"),
                                             ("所有文件", "*.*")))
        if path:
            self.ios_tool = path
            self._save_cfg()
            self._load_devices()

    def _on_sidebar_scroll(self, event):
        delta = getattr(event, "delta", 0)
        direction = -1 if delta > 0 or getattr(event, "num", 0) == 4 else 1
        self.sidebar_scroll.yview_scroll(direction * 3, "units")
        return "break"

    def _bind_sidebar_wheel(self, widget):
        if not isinstance(widget, (self.tk.Text, self.ttk.Combobox)):
            widget.bind("<MouseWheel>", self._on_sidebar_scroll, add="+")
            widget.bind("<Button-4>", self._on_sidebar_scroll, add="+")
            widget.bind("<Button-5>", self._on_sidebar_scroll, add="+")
        for child in widget.winfo_children():
            self._bind_sidebar_wheel(child)

    def _tick_clock(self):
        """每秒刷新 header 当前时间。"""
        if self._closed:
            return
        self.time_var.set(time.strftime("%H:%M:%S"))
        self._watch_android()
        self.root.after(1000, self._tick_clock)

    def _timeline_bounds(self):
        if hasattr(self, "charts"):
            for chart in self.charts:
                if chart.t:
                    first, last = chart.t[0], chart.t[-1]
                    self._timeline_first = (first if self._timeline_first is None else
                                            min(self._timeline_first, first))
                    self._timeline_last = (last if self._timeline_last is None else
                                           max(self._timeline_last, last))
        if self.hub.replay_series is not None:
            for key, points in self.hub.replay_series.items():
                if key in ("frame_ms", "fps", "tags", "annotations",
                           "interval_marks") or not points:
                    continue
                first = points[0] if key in ("t_ms", "fps_ts_ms") else points[0][0]
                last = points[-1] if key in ("t_ms", "fps_ts_ms") else points[-1][0]
                self._timeline_first = (first if self._timeline_first is None else
                                        min(self._timeline_first, first))
                self._timeline_last = (last if self._timeline_last is None else
                                       max(self._timeline_last, last))
        for mark in self.interval_marks:
            first = mark["start_ms"]
            last = mark["end_ms"]
            if last is None:
                last = time.time() * 1000 if self.hub.running else first
            self._timeline_first = (first if self._timeline_first is None else
                                    min(self._timeline_first, first))
            self._timeline_last = (last if self._timeline_last is None else
                                   max(self._timeline_last, last))
        if self._timeline_first is None or self._timeline_last is None:
            return None
        return float(self._timeline_first), float(self._timeline_last)

    def _draw_timeline(self):
        if not hasattr(self, "timeline"):
            return
        canvas = self.timeline
        canvas.delete("all")
        self._timeline_mark_by_tag = {}
        width = canvas.winfo_width()
        if width < 20:
            return
        canvas.create_rectangle(0, 0, width, 36, fill="#262b34", outline="")
        bounds = self._timeline_bounds()
        if bounds is None:
            canvas.create_text(8, 17, anchor="w", text="打点标记区间 · 双击图表做单点标注",
                               fill="#a6b0bd", font=("Segoe UI", 8))
            return
        first, last = bounds
        view_start, view_end = self.fps_chart._view_range()
        if view_start is None or view_end is None:
            view_start, view_end = first, last
        span = max(view_end - view_start, 1.0)
        left, right = min(54, width - 5), width - 4
        def x_for(t_ms):
            return left + (float(t_ms) - view_start) / span * max(1, right - left)
        for index, mark in enumerate(sorted(
                self.interval_marks, key=lambda item: item.get("kind") == "selection")):
            start = mark["start_ms"]
            end = mark["end_ms"] if mark["end_ms"] is not None else last
            if end < view_start or start > view_end:
                continue
            x0 = max(left, min(right - 6, x_for(start)))
            x1 = max(x0 + 6, min(right, x_for(end)))
            tag = "saved_interval_%d" % index
            self._timeline_mark_by_tag[tag] = mark
            active = (self.selected_range is not None and
                      abs(self.selected_range[0] - start) < 1 and
                      abs(self.selected_range[1] - end) < 1)
            canvas.create_rectangle(x0, 1, x1, 24, fill=mark.get("color", "#994d62"),
                                    outline="#00e29a" if active else "#d4b4bf",
                                    width=2 if active else 1, tags=(tag,))
            if x1 - x0 >= 36:
                canvas.create_text((x0 + x1) / 2, 12, text=mark["text"][:16],
                                   fill="#f4f5f7", font=("Segoe UI", 8, "bold"),
                                   tags=(tag,))
            canvas.tag_bind(tag, "<Button-1>",
                            lambda _event, item=mark: self._select_saved_interval(item))
            canvas.tag_bind(tag, "<Double-Button-1>",
                            lambda _event, item=mark: self._select_saved_interval(item))
        if not self.interval_marks:
            canvas.create_text(width / 2, 12, text="未打点 · 右上角按钮开始区间",
                               fill="#a6b0bd", font=("Segoe UI", 8))
        for t_ms, label in self.chart_tags:
            if view_start <= t_ms <= view_end:
                x = x_for(t_ms)
                canvas.create_line(x, 0, x, 25, fill="#ffb35c", width=2)
                canvas.create_text(min(width - 6, x + 4), 2, anchor="nw",
                                   text=str(label)[:10], fill="#ffcf93",
                                   font=("Segoe UI", 7, "bold"))
        if self.selected_range is None:
            caption = "视窗 %s · 拖选图表后右键保存选区" % fmt_hms(span / 1000.0)
        else:
            t0, t1 = self.selected_range
            if t1 >= view_start and t0 <= view_end:
                x0 = max(left, min(right, x_for(t0)))
                x1 = max(left, min(right, x_for(t1)))
                canvas.create_rectangle(x0, 27, x1, 35, fill="#00a86b", outline="")
            caption = "选中 +%s—+%s · %.1fs" % (
                fmt_hms(max(0, t0 - first) / 1000.0),
                fmt_hms(max(0, t1 - first) / 1000.0), (t1 - t0) / 1000.0)
        canvas.create_text(width / 2, 31, text=caption, fill="#f4f5f7",
                           font=("Segoe UI", 7))

    def _timeline_double_click(self, event):
        for item in reversed(self.timeline.find_overlapping(
                event.x, event.y, event.x, event.y)):
            for tag in self.timeline.gettags(item):
                if tag in self._timeline_mark_by_tag:
                    return self._select_saved_interval(self._timeline_mark_by_tag[tag])
        view_start, view_end = self.fps_chart._view_range()
        if view_start is None or view_end is None:
            return "break"
        width = max(20, self.timeline.winfo_width())
        left, right = min(54, width - 5), width - 4
        fraction = max(0.0, min(1.0, (event.x - left) / float(max(1, right - left))))
        self._add_tag(view_start + fraction * (view_end - view_start))
        return "break"

    def _select_saved_interval(self, mark):
        bounds = self._timeline_bounds()
        if bounds is None:
            return "break"
        t0 = float(mark["start_ms"])
        t1 = float(mark["end_ms"]) if mark.get("end_ms") is not None else bounds[1]
        if t1 <= t0:
            return "break"
        if not self.full_var.get():
            self.full_var.set(True)
            self._refresh_now()
        first = self.view_state.data_start_ms
        last = self.view_state.data_end_ms
        if first is not None and last is not None and last > first:
            pad = max(1000.0, (t1 - t0) * 0.1)
            span = min(last - first, max(self.view_state.min_span_ms,
                                         t1 - t0 + 2 * pad))
            xhi = min(last, max(first + span, t1 + pad))
            self.view_state.span_ms = span
            self.view_state.offset_ms = max(0.0, last - xhi)
        self._select_range(t0, t1)
        self.status_var.set("已选中历史区间: %s" % (mark.get("text") or "未命名"))
        return "break"

    def _on_chart_scroll(self, event):
        # 图表空白区/边框滚轮 → 整体上下滚动；图表内部的滚轮仍为时间缩放。
        delta = getattr(event, "delta", 0)
        if delta:
            self.chart_scroll.yview_scroll(-1 if delta > 0 else 1, "units")
        else:
            self.chart_scroll.yview_scroll(-1 if getattr(event, "num", 0) == 4 else 1, "units")
        return "break"

    def _build_gpu_notice(self, parent):
        self._empty_gpu_counters = set(self.gpu_counter_charts)
        self.gpu_notice = panel = self.tk.Frame(parent, bg="#171a20")
        self.gpu_retry_button = self.ttk.Button(
            panel, text="重试 GPU 采集", style="Sidebar.TButton", command=self._retry_gpu_counters)
        panel.columnconfigure(0, weight=1)
        body = self.tk.Frame(panel, bg="#171a20")
        body.grid(row=0, column=0, sticky="ew", padx=16, pady=10)
        self.gpu_notice_text = self.tk.Label(
            body, text="开始采集后自动检测 GPU 硬件计数器", bg="#171a20", fg="#d9dee7",
            font=("Segoe UI", 10, "bold"), anchor="w", justify="left")
        self.gpu_notice_metrics = self.tk.Label(
            body, bg="#171a20", fg="#a1acbd", font=("Segoe UI", 9), anchor="w", justify="left")
        self.gpu_notice_text.pack(fill="x")
        self.gpu_notice_metrics.pack(fill="x", pady=(3, 0))

        def wrap(event):
            for label in (self.gpu_notice_text, self.gpu_notice_metrics):
                label.configure(wraplength=max(200, event.width - 8))

        body.bind("<Configure>", wrap)
        for widget in (panel, body, self.gpu_notice_text, self.gpu_notice_metrics):
            for event in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                widget.bind(event, self._on_chart_scroll)

    def _retry_gpu_counters(self):
        if self.hub.retry_gpu_counters():
            self._refresh_now()

    def _apply_chart_layout(self, reset_scroll=True):
        for chart in self.charts:
            chart.canvas.pack_forget()
            chart.scrollbar.pack_forget()
        self.empty_charts_label.pack_forget()
        self.gpu_notice.pack_forget()
        missing = [key for key in self.chart_order
                   if key in self._empty_gpu_counters and self.chart_visible[key]]
        shown = 0
        for key in self.chart_order:
            if not self.chart_visible[key]:
                continue
            if key in self._empty_gpu_counters:
                if key == missing[0]:
                    titles = "  ·  ".join(self.chart_by_id[k].title for k in missing)
                    self.gpu_notice_metrics.configure(text="%d 项  |  %s" % (len(missing), titles))
                    self.gpu_notice.pack(fill="x", padx=2, pady=(0, 6))
                    shown += 1
                continue
            chart = self.chart_by_id[key]
            chart.canvas.pack(fill="both", expand=True, padx=2, pady=(0, 2))
            chart.scrollbar.pack(fill="x", padx=2, pady=(0, 4))
            chart.redraw()
            shown += 1
        if not shown:
            self.empty_charts_label.pack(anchor="w", padx=12, pady=12)
        if reset_scroll:
            self.chart_scroll.yview_moveto(0)

    def _refresh_chart_manager(self, selected=None):
        box = self._chart_manager_list
        if box is None or not box.winfo_exists():
            return
        if selected is None:
            current = box.curselection()
            selected = current[0] if current else 0
        box.delete(0, "end")
        required = (self.hub.required if self.hub.source != "ios" and self.hub.replay_series is None
                    else ())
        for key in self.chart_order:
            chart = self.chart_by_id[key]
            box.insert("end", "%s  %s" %
                       ("☑" if self.chart_visible[key] else "☐", chart.title +
                        ("（每帧指标需要）" if key in required and not self.chart_visible[key] else "")))
        if self.chart_order:
            selected = max(0, min(selected, len(self.chart_order) - 1))
            box.selection_set(selected)
            box.activate(selected)
            box.see(selected)

    def _chart_drag_press(self, event):
        box = self._chart_manager_list
        index = box.nearest(event.y)
        self._chart_drag_from = index if 0 <= index < len(self.chart_order) else None
        box.selection_clear(0, "end")
        if self._chart_drag_from is not None:
            box.selection_set(index)
            box.activate(index)
        return "break"

    def _chart_drag_motion(self, event):
        box = self._chart_manager_list
        if self._chart_drag_from is None:
            return "break"
        if event.y < 0:
            box.yview_scroll(-1, "units")
        elif event.y > box.winfo_height():
            box.yview_scroll(1, "units")
        target = box.nearest(event.y)
        box.selection_clear(0, "end")
        box.selection_set(target)
        box.activate(target)
        return "break"

    def _chart_drag_release(self, event):
        source = self._chart_drag_from
        self._chart_drag_from = None
        if source is None:
            return "break"
        target = self._chart_manager_list.nearest(event.y)
        target = max(0, min(target, len(self.chart_order) - 1))
        if source != target:
            key = self.chart_order.pop(source)
            self.chart_order.insert(target, key)
            self._apply_chart_layout()
            self._save_cfg()
        self._refresh_chart_manager(target)
        return "break"

    def _open_chart_manager(self):
        if self._chart_manager_win is not None and self._chart_manager_win.winfo_exists():
            self._chart_manager_win.lift()
            self._chart_manager_win.focus_set()
            return
        win = self.tk.Toplevel(self.root)
        self._chart_manager_win = win
        win.title("图表显示与采集")
        win.geometry("450x630")
        win.minsize(360, 430)
        win.configure(bg="#111419")
        frame = self.ttk.Frame(win, padding=12)
        frame.pack(fill="both", expand=True)
        self.ttk.Label(frame, text="拖动排序，双击启用或关闭图表。").pack(anchor="w")
        if self.hub.source != "ios" and self.hub.replay_series is None:
            presets = self.ttk.Frame(frame)
            presets.pack(fill="x", pady=(8, 4))
            for label, keys in (("功耗测试", android_sampler.POWER_PRESET),
                                ("常规性能", android_sampler.COMMON_PRESET),
                                ("全部指标", self.chart_order)):
                self.ttk.Button(presets, text=label,
                                command=lambda k=keys: self._apply_preset(k)).pack(
                                    side="left", padx=(0, 6))
        gpu = self.ttk.Frame(frame)
        gpu.pack(fill="x", pady=(8, 4))
        self.ttk.Label(gpu, text="GPU 硬件计数器").pack(side="left")
        for label, value in (("全部关闭", False), ("全部开启", True)):
            self.ttk.Button(gpu, text=label, width=9,
                            command=lambda v=value: self._set_gpu_charts(v)).pack(
                                side="right", padx=(6, 0))
        self.ttk.Label(frame, text=("Android 按勾选项采集，每帧指标会保留对应的 FPS 和原始数据。"
                                    "暂停或全部隐藏会停止手机端采集。"),
                       wraplength=385, style="Muted.TLabel").pack(anchor="w")
        list_frame = self.ttk.Frame(frame)
        list_frame.pack(fill="both", expand=True, pady=(10, 8))
        box = self.tk.Listbox(list_frame, font=("Segoe UI", 10), bg="#202630",
                              fg="#f2f5f8", selectbackground="#326b59",
                              selectforeground="white", activestyle="none", exportselection=False)
        box.pack(side="left", fill="both", expand=True)
        scroll = self.ttk.Scrollbar(list_frame, orient="vertical", command=box.yview)
        scroll.pack(side="right", fill="y")
        box.configure(yscrollcommand=scroll.set)
        self._chart_manager_list = box
        self._chart_drag_from = None
        box.bind("<ButtonPress-1>", self._chart_drag_press)
        box.bind("<B1-Motion>", self._chart_drag_motion)
        box.bind("<ButtonRelease-1>", self._chart_drag_release)
        box.bind("<Double-Button-1>", lambda _e: self._toggle_selected_chart())
        actions = self.ttk.Frame(frame)
        actions.pack(fill="x")
        for label, command in (("显示/隐藏", self._toggle_selected_chart),
                               ("上移", lambda: self._move_selected_chart(-1)),
                               ("下移", lambda: self._move_selected_chart(1))):
            self.ttk.Button(actions, text=label, command=command).pack(side="left", padx=(0, 6))
        bulk = self.ttk.Frame(frame)
        bulk.pack(fill="x", pady=(8, 0))
        self.ttk.Button(bulk, text="全部显示", command=lambda: self._set_all_charts(True)).pack(
            side="left", padx=(0, 6))
        self.ttk.Button(bulk, text="全部隐藏", command=lambda: self._set_all_charts(False)).pack(
            side="left")
        win.protocol("WM_DELETE_WINDOW", win.destroy)
        self._refresh_chart_manager()

    def _toggle_selected_chart(self):
        box = self._chart_manager_list
        selected = box.curselection() if box is not None and box.winfo_exists() else ()
        if not selected:
            return
        index = selected[0]
        key = self.chart_order[index]
        self.chart_visible[key] = not self.chart_visible[key]
        self._sync_chart_selection()
        self._apply_chart_layout()
        self._refresh_chart_manager(index)
        self._save_cfg()

    def _move_selected_chart(self, direction):
        box = self._chart_manager_list
        selected = box.curselection() if box is not None and box.winfo_exists() else ()
        if not selected:
            return
        index = selected[0]
        target = index + direction
        if not 0 <= target < len(self.chart_order):
            return
        self.chart_order[index], self.chart_order[target] = (
            self.chart_order[target], self.chart_order[index])
        self._apply_chart_layout()
        self._refresh_chart_manager(target)
        self._save_cfg()

    def _sync_chart_selection(self):
        if self.hub.replay_series is None and not isinstance(self.hub, IOSCollectorHub):
            self.hub.set_charts(key for key, visible in self.chart_visible.items() if visible)

    def _apply_preset(self, keys):
        for key in self.chart_order:
            self.chart_visible[key] = key in keys
        self._sync_chart_selection()
        self._apply_chart_layout()
        self._refresh_chart_manager()
        self._save_cfg()

    def _set_gpu_charts(self, visible):
        self._set_all_charts(visible, (*gpu_counters.METRICS, TRIANGLES_PER_FRAME))

    def _set_all_charts(self, visible, keys=None):
        for key in (self.chart_order if keys is None else keys):
            self.chart_visible[key] = visible
        self._sync_chart_selection()
        self._apply_chart_layout()
        self._refresh_chart_manager()
        self._save_cfg()

    def _show_device_info(self):
        """按 PerfDog 的字段组织设备详情，后台读取以免阻塞界面。"""
        if getattr(self, "_device_info_window", None) is not None:
            try:
                if self._device_info_window.winfo_exists():
                    self._device_info_window.lift()
                    return
            except Exception:
                pass
        win = self.tk.Toplevel(self.root)
        self._device_info_window = win
        win.title("设备信息")
        win.geometry("780x640")
        win.configure(bg="#171a20")
        body = self.tk.Text(win, bg="#171a20", fg="#e5eaf1",
                            insertbackground="#e5eaf1", relief="flat",
                            font=("Consolas", 10), wrap="word", padx=14, pady=12)
        body.pack(fill="both", expand=True)

        def show(info):
            if info.get("platform") == "ios":
                rows = [("Device Name", info.get("DeviceName")),
                        ("Device Type", info.get("ProductType")),
                        ("OS", "iOS %s" % info.get("ProductVersion", "")),
                        ("CPU Arch", info.get("CPUArchitecture")),
                        ("SerialNum", info.get("SerialNumber")),
                        ("UDID", info.get("UniqueDeviceID"))]
            else:
                freq = self.hub.snapshot().get("series", {}).get("gpu_freq") or []
                rows = device_info_rows(info, freq[-1][1] if freq else None)
            lines = []
            for key, value in rows:
                parts = str(value if value not in (None, "") else "--").splitlines()
                lines.append("%-15s %s" % (key, parts[0]))
                lines.extend("%-15s %s" % ("", part) for part in parts[1:])
            body.configure(state="normal")
            body.delete("1.0", "end")
            body.insert("1.0", "\n".join(lines))
            body.configure(state="disabled")

        serial = self._serial() or self.hub.serial
        info = (self.hub.chip_info if self.hub.serial == serial and not self.hub._chip_minimal else None)
        if info:
            show(info)
        elif serial:
            body.insert("1.0", "正在读取设备信息…")
            def done(result, error):
                if not win.winfo_exists():
                    return
                if error:
                    body.delete("1.0", "end")
                    body.insert("1.0", error)
                else:
                    show(result)
            if self._device_platforms.get(serial) == "ios":
                self._async(lambda: dict(fetch_ios_device_info(serial, self.ios_tool),
                                         platform="ios"), done)
            else:
                self._async(lambda: fetch_chip_info(self.adb, serial), done)
        else:
            body.insert("1.0", "请先选择设备。")

    def _initialise(self):
        self._set_replay_controls()
        if self.hub.replay_series is not None:
            self.status_var.set("历史会话回放")
        else:
            self._load_devices()
            if self.initial_start and self._serial() and (self.pkg_var.get() or self.layer_var.get()):
                self.root.after(250, self._start)
        self._refresh_snapshot()

    def _async(self, work, done, concurrent=False):
        if self._busy and not concurrent:
            return
        if not concurrent:
            self._busy = True
        def runner():
            try:
                result = work()
                error = None
            except Exception as exc:  # noqa: BLE001
                result = None
                error = str(exc)
                if isinstance(exc, (ToolError, OSError, subprocess.TimeoutExpired)):
                    write_ui_log("后台操作失败: %s" % error)
                else:
                    write_ui_log("后台操作失败: %s\n%s" % (error, traceback.format_exc()))
            if self._closed:
                return
            if concurrent:
                self.root.after(0, lambda: done(result, error))
            else:
                self.root.after(0, lambda: self._finish_async(done, result, error))
        threading.Thread(target=runner, daemon=True).start()

    def _finish_async(self, done, result, error):
        self._busy = False
        try:
            done(result, error)
        finally:
            if self._start_pending and not self._busy and not self._closed:
                self._start_pending = False
                self.root.after(0, self._start)
            elif self._refresh_pending and not self._busy and not self._closed:
                self._refresh_pending = False
                self.root.after(0, self._load_devices)

    def _ios_wifi_connect(self, serial):
        """Enable Apple's paired Wi-Fi transport and confirm this iPhone is visible."""
        self.status_var.set("正在检查 iOS 无线连接…")
        self.error_var.set("")

        def work():
            tool = available_ios_modern_tool()
            if not tool:
                raise ToolError("缺少 MobilePerfMonitorIOS 采集组件")
            devices = list_ios_devices(self.ios_tool)
            device = next((item for item in devices if item["udid"] == serial), None)
            if not device:
                raise ToolError("未发现这台 iPhone；请先用 USB 连接并信任电脑")
            if device.get("connection_type") == "Network":
                run_ios_modern(("lockdown", "info"), serial, timeout=20, tool=tool)
                probe_pkg = self.pkg_var.get().strip() or "com.apple.Preferences"
                run_ios_modern(("developer", "dvt", "process-id-for-bundle-id",
                                probe_pkg), serial, timeout=25, tool=tool)
                return True, "iOS 无线采集通道已验证"
            run_ios_modern(("lockdown", "wifi-connections", "on"), serial,
                           timeout=20, tool=tool, transport="usbmux")
            # Pair first: the RemotePairing broadcast may not be usable before
            # the trusted USB control channel has written its pair record.
            run_ios_modern(("lockdown", "remotepairing", "--pair"), serial,
                           timeout=30, tool=tool, transport="usbmux")
            try:
                run_ios_modern(("notification", "post",
                                "com.apple.mobile.lockdown.BonjourServiceChanged"),
                               serial, timeout=12, tool=tool, transport="usbmux")
            except ToolError:
                pass
            for _ in range(2):
                device = next((item for item in list_ios_devices(self.ios_tool)
                               if item["udid"] == serial), None)
                if device and device.get("wireless_available"):
                    break
                time.sleep(1)
            if device and device.get("wireless_available"):
                probe_pkg = self.pkg_var.get().strip() or "com.apple.Preferences"
                run_ios_modern(("developer", "dvt", "process-id-for-bundle-id",
                                probe_pkg), serial, timeout=25, tool=tool,
                               transport="mobdev2")
                return True, "iOS 无线采集通道已验证；拔下 USB 后刷新设备即可采集"
            return False, ("手机已允许无线连接，但未发现它的 Wi-Fi 广播。请确认手机与电脑处于同一局域网，"
                           "并关闭再打开 Wi-Fi 后点“刷新设备”。")

        def done(result, error):
            if error:
                self.status_var.set("iOS 无线连接失败")
                self.error_var.set(error)
                return
            ready, message = result
            self.status_var.set(message)
            self.error_var.set("" if ready else message)
            if ready:
                self._load_devices()

        self._async(work, done)

    def _adb_wifi_connect(self, manual_target=None):
        """通过 USB 或 mDNS 自动找到无线设备，无需用户填写 IP。"""

        serial = self._serial()
        ios_serial = serial or self._preferred_serial
        if (self._device_platforms.get(serial) == "ios" or
                re.fullmatch(r"[0-9a-fA-F-]{24,}", ios_serial or "")):
            self._ios_wifi_connect(ios_serial)
            return

        def _norm(raw):
            if not raw:
                return None
            ip, sep, port = raw.partition(":")
            try:
                ipaddress.IPv4Address(ip)
                if sep and not (port.isdigit() and 1 <= int(port) <= 65535):
                    return "bad"
            except ipaddress.AddressValueError:
                return "bad"
            return "%s:%s" % (ip, port if sep else "5555")

        def _host_ip(target):
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                    sock.connect((target.split(":")[0], int(target.split(":")[1])))
                    return sock.getsockname()[0]
            except (OSError, ValueError):
                return "未知"

        def _online(serial):
            try:
                return adb_shell(self.adb, serial, ["echo", "ok"], timeout=8).strip() == "ok"
            except (OSError, ToolError, subprocess.TimeoutExpired):
                return False

        def _device_ip(serial):
            try:
                out = adb_shell(self.adb, serial, ["ip", "-o", "-4", "addr", "show"], timeout=8)
                m = re.search(r"\b(?:wlan\d+|wifi\d+)\s+inet "
                              r"(\d{1,3}(?:\.\d{1,3}){3})/\d+", out)
                if m:
                    return m.group(1)
            except (OSError, ToolError, subprocess.TimeoutExpired):
                pass
            return None

        preferred_id = self._preferred_device_id
        cached_target = (self._preferred_serial if ":" in self._preferred_serial else
                         self._known_wifi_targets.get(preferred_id, ""))
        raw = (manual_target or "").strip()
        pre = _norm(raw)
        if pre == "bad":
            self.status_var.set("IP 格式无效")
            self.error_var.set("请输入有效的 IPv4 地址或 IPv4:端口")
            return
        self.status_var.set("无线连接中…")
        self.error_var.set("")

        def work():
            steps = []
            online = bool(serial and _online(serial))
            target = pre or (cached_target if not online else None)
            if not target and not online:
                found = connect_adb_mdns_devices(self.adb)
                wanted_id = preferred_id or (serial if serial and ":" not in serial else "")
                matching = next((endpoint for endpoint, identity in found
                                 if identity == wanted_id), None) if wanted_id else None
                target = matching or (found[0][0] if not wanted_id and len(found) == 1 else None)
                if target:
                    return (target, ["mDNS 自动发现并连接"], (0, "connected to %s" % target))
                if found:
                    return (None, ["发现 %d 台无线设备，但与原设备不匹配；请在设备列表选择" %
                                   len(found)], (2, ""))
                return (None, ["未发现已配对的无线调试设备；请先在手机开启无线调试，或用 USB 连接一次"],
                        (1, ""))
            if not target:
                if ":" in serial:
                    target = serial
                else:
                    ip = _device_ip(serial)
                    if not ip:
                        found = connect_adb_mdns_devices(self.adb)
                        matching = next((endpoint for endpoint, identity in found
                                         if identity == (preferred_id or serial)), None)
                        if matching:
                            return (matching, ["mDNS 自动发现并连接"],
                                    (0, "connected to %s" % matching))
                        return (None, ["未获取到该设备的 Wi-Fi 地址；请确认手机已连接 Wi-Fi 或开启无线调试"],
                                (1, ""))
                    target = "%s:5555" % ip
                steps.append("目标: %s" % target)
            if online and ":" not in serial and target.endswith(":5555"):
                try:
                    current_port = adb_shell(self.adb, serial,
                                             ["getprop", "service.adb.tcp.port"],
                                             timeout=8).strip()
                    if current_port == "5555":
                        steps.append("设备已监听 5555")
                    else:
                        r = _run_adb([self.adb, "-s", serial, "tcpip", "5555"], timeout=15)
                        output = ((r.stdout or "") + (r.stderr or "")).strip()
                        if r.returncode or "error:" in output.lower():
                            return (target, steps, (1, "开启设备 TCP 调试失败：%s" % output))
                        steps.append("已开启设备 TCP 调试")
                except Exception as e:
                    return (target, steps, (1, "开启设备 TCP 调试失败: %s" % e))
            try:
                identity = connect_adb_target(self.adb, target, timeout=20)
                if preferred_id and identity != preferred_id:
                    return (target, steps, (1, "该地址与所选手机的序列号不匹配，请刷新设备后重新选择"))
                return (target, steps, (0, "connected to %s" % target))
            except ToolError as exc:
                if not pre:
                    found = connect_adb_mdns_devices(self.adb)
                    matching = next((endpoint for endpoint, identity in found
                                     if identity == preferred_id), None)
                    if matching:
                        return (matching, steps + ["已通过 mDNS 找到新地址"],
                                (0, "connected to %s" % matching))
                source_ip = _host_ip(target)
                return (target, steps, (1, "%s；电脑出口 IP %s。请确认电脑和手机的网络互通，检查访客网络、AP 隔离或防火墙" %
                                        (exc, source_ip)))
            except subprocess.TimeoutExpired:
                return (target, steps, (1, "连接超时；电脑出口 IP %s。请确认电脑和手机的网络互通，检查访客网络、AP 隔离或防火墙" %
                                        _host_ip(target)))
            except Exception as e:
                return (target, steps, (1, str(e)))

        def done(result, error):
            if error:
                self.status_var.set("无线连接失败: %s" % error)
                self.error_var.set(error)
                return
            target, steps, (code, out) = result
            if target is None:
                self.status_var.set(steps[0] if steps else "无线连接失败")
                self.error_var.set(steps[0] if steps else "无线连接失败")
                if code == 2:
                    self._load_devices()
                return
            ok = code == 0 and "connected to" in out
            last = "已连接 %s" % target if ok else "连接 %s 失败：%s" % (target, out.strip())
            detail = " | ".join(steps) if len(steps) == 1 else "；".join(steps)
            self.status_var.set("已连接 %s" % target if ok else "无线连接失败")
            self.error_var.set("" if ok else "%s（%s）" % (last, detail))
            if ok:
                self.serial_var.set(target)
                self._load_devices()
            else:
                self.messagebox.showerror("无线连接失败", last)

        self._async(work, done)

    def _watch_android(self):
        """Check for USB changes while idle without scanning Wi-Fi or restarting ADB."""
        if (self._busy or self._adb_checking or self._starting_ios or self.hub.running or
                self.hub.replay_series is not None or self._resume_device_id or
                time.monotonic() < self._next_adb_check):
            return
        self._adb_checking = True
        generation = self._device_scan

        def checked(states, error):
            self._adb_checking = False
            self._next_adb_check = time.monotonic() + (5 if error else 2)
            if (self._closed or self._busy or self.hub.running or self.hub.replay_series is not None
                    or self._starting_ios or generation != self._device_scan or error):
                return
            online = [d for d, state in states.items() if state == "device"]
            known = {d for d, platform in self._device_platforms.items() if platform == "android"}
            if set(online) != known:
                self._load_devices(online=online)
            elif self._retry_package_serial in online and self._retry_package_serial == self._serial():
                self._load_packages(reconnect=False)
            elif not self._device_map:
                if "unauthorized" in states.values():
                    self.status_var.set("请解锁手机并允许 USB 调试")
                elif "offline" in states.values():
                    self.status_var.set("ADB 设备离线，正在等待连接")
                elif not states:
                    self.status_var.set("等待设备连接 · 已开启自动检测")

        self._async(lambda: adb_device_states(self.adb), checked, concurrent=True)

    def _scan_ios_devices(self):
        """Merge the slower Bonjour scan without blocking Android selection or package reads."""
        if self._ios_scanning:
            return
        self._ios_scanning = True

        def done(devices, error):
            self._ios_scanning = False
            if self._closed or self.hub.replay_series is not None:
                return
            if error:
                if not self._device_map and self._preferred_device_id and re.fullmatch(
                        r"[0-9a-fA-F-]{24,}", self._preferred_device_id):
                    self.error_var.set(error)
                return
            mapping = {}
            for device in devices:
                udid = str(device["udid"])
                name = device.get("name") or device.get("market_name") or "iPhone/iPad"
                version = device.get("product_version") or ""
                connection = "无线" if device.get("connection_type") == "Network" else "USB"
                label = "iOS %s · %s %s · %s" % (connection, name, version, udid[:8])
                mapping[label] = udid
            self._devices_loaded(mapping, {d: d for d in mapping.values()}, "ios")

        self._async(lambda: list_ios_devices(self.ios_tool), done, concurrent=True)

    def _load_devices(self, *, retry=None, online=None):
        """Refresh Android first. Keep USB polling independent of slower wireless scans."""
        if self._closed or self.hub.replay_series is not None:
            return
        if self._busy:
            self._refresh_pending = True
            return
        self._device_scan += 1
        self._next_adb_check = time.monotonic() + 2
        self.status_var.set("设备已断开，正在重新连接…" if retry else "正在读取设备…")
        preferred_serial = self._serial() or self._preferred_serial
        preferred_id = self._preferred_device_id
        known_wifi = dict(self._known_wifi_targets)

        def work():
            ios_preferred = bool(re.fullmatch(r"[0-9a-fA-F-]{24,}", preferred_serial or ""))
            try:
                devs = get_devices(self.adb) if online is None else online
                adb_error = None
            except (OSError, ToolError, subprocess.TimeoutExpired) as exc:
                devs, adb_error = [], str(exc)
            if (online is None and not adb_error and not ios_preferred and
                    preferred_serial not in devs and (not devs or (preferred_id and preferred_id not in devs))):
                cached = (preferred_serial if ":" in preferred_serial else
                          known_wifi.get(preferred_id, ""))
                if (cached not in devs and
                        re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}:\d{1,5}", cached or "")):
                    try:
                        connect_adb_target(self.adb, cached, timeout=7)
                    except (OSError, ToolError, subprocess.TimeoutExpired):
                        pass
                    devs = get_devices(self.adb)
                if preferred_id not in devs and cached not in devs:
                    connect_adb_mdns_devices(self.adb)
                    devs = get_devices(self.adb)
            mapping = {}
            identities = {}
            for d in devs:
                model = ""
                try:
                    identities[d] = adb_device_id(self.adb, d)
                except (ToolError, subprocess.TimeoutExpired) as exc:
                    if adb_disconnected(exc):
                        continue
                    identities[d] = d
                try:
                    model = adb_shell(self.adb, d, ["getprop", "ro.product.marketname"],
                                      timeout=8).strip()
                except (ToolError, subprocess.TimeoutExpired):
                    pass
                if not model:
                    try:
                        model = adb_shell(self.adb, d, ["getprop", "ro.product.model"],
                                          timeout=8).strip()
                    except (ToolError, subprocess.TimeoutExpired):
                        pass
                label = ("%s · %s" % (d, model)) if model else d
                mapping[label] = d
            return mapping, identities, adb_error

        def done(result, error):
            if self._closed or self.hub.replay_series is not None:
                return
            if error:
                self.status_var.set("设备读取失败")
                self.error_var.set(error)
            else:
                mapping, identities, adb_error = result
                # If the user switched phones, never replay the old launch request.
                same_device = preferred_id == self._preferred_device_id
                self._devices_loaded(mapping, identities, "android", adb_error,
                                     retry=retry if same_device else None)
            if not retry and online is None:
                self._scan_ios_devices()

        self._async(work, done)

    def _devices_loaded(self, found, ids, platform, error=None, *, retry=None):
        selected = self._serial()
        wanted_serial = selected or self._preferred_serial
        selected_platform = self._device_platforms.get(selected)
        # A late result for one platform must not replace the other platform's devices.
        others = {label: d for label, d in self._device_map.items()
                  if self._device_platforms.get(d) != platform}
        mapping = {**found, **others} if platform == "android" else {**others, **found}
        identities = {d: self._device_ids.get(d, d) for d in others.values()}
        identities.update(ids)
        platforms = {d: self._device_platforms[d] for d in others.values()}
        platforms.update({d: platform for d in found.values()})
        labels = list(mapping)
        self._device_map = mapping
        self._device_ids = identities
        self._device_platforms = platforms
        self.device_combo["values"] = labels
        if selected_platform and selected_platform != platform:
            return
        if platform == "ios" and not found and not selected_platform:
            return
        match = match_device_label(mapping, identities, wanted_serial, self._preferred_device_id)
        self.serial_var.set(match)
        self.wifi_button.configure(state="normal")
        if match:
            self._preferred_serial = mapping[match]
            self._preferred_device_id = identities.get(mapping[match], "")
            if ":" in self._preferred_serial and self._preferred_device_id:
                self._known_wifi_targets[self._preferred_device_id] = self._preferred_serial
            connection = (" · iOS 无线已连接" if platforms.get(mapping[match]) == "ios" and
                          match.startswith("iOS 无线") else "")
            self.status_var.set("就绪 · 检测到 %d 台设备%s" % (len(labels), connection))
            self.error_var.set("")
            self._save_cfg()
            if retry == "start":
                self._resume_device_id = None
                self._start(reconnect=False)
                return
            if self._resume_device_id and self._preferred_device_id == self._resume_device_id:
                self._resume_device_id = None
                self.root.after(250, self._start)
        else:
            self.status_var.set("已发现 %d 台设备，请选择" % len(labels) if labels else
                                "等待设备连接 · 已开启自动检测")
            self.error_var.set((error or "")[:220])
            self.pkg_combo["values"] = ()
            if self.hub.running:
                self.error_var.set("目标设备已断开，当前采集无法继续")
            if retry == "start":
                self._show_disconnected(wanted_serial)
        if match:
            self._load_packages(reconnect=retry != "packages")

    def _device_selected(self, _event=None):
        serial = self._serial()
        self.wifi_button.configure(state="normal")
        self._resume_device_id = None
        self._preferred_serial = serial
        self._preferred_device_id = self._device_ids.get(serial, serial)
        if ":" in serial and self._preferred_device_id:
            self._known_wifi_targets[self._preferred_device_id] = serial
        self._save_cfg()
        self._load_packages()

    def _load_packages(self, *, reconnect=True):
        serial = self._serial()
        if not serial:
            return
        if self._busy:
            self._refresh_pending = True
            return
        self.status_var.set("正在读取应用包…")
        ios = (self._device_platforms.get(serial) == "ios" or
               re.fullmatch(r"[0-9a-fA-F-]{24,}", serial))

        def done(packages, error):
            if serial != self._serial() or self.hub.replay_series is not None:
                return
            if not ios and error and adb_disconnected(error):
                self._retry_package_serial = serial
                if reconnect:
                    self._load_devices(retry="packages")
                    return
                self.status_var.set("等待手机连接恢复，将自动刷新应用列表")
                self.error_var.set("")
                self.pkg_combo["values"] = ()
                return
            self._retry_package_serial = None
            self._packages_loaded(packages, error)

        if ios:
            self._async(lambda: list_ios_packages(serial, self.ios_tool), done)
        else:
            self._async(lambda: list_packages(self.adb, serial), done)

    def _packages_loaded(self, packages, error):
        if error:
            self.status_var.set("应用包读取失败")
            self.error_var.set(error)
            return
        self.error_var.set("")
        self.pkg_combo["values"] = packages
        write_ui_log("设备已连接 · %s · 已读取 %d 个应用" %
                     (self._device_platforms.get(self._serial(), "android"), len(packages)))
        wireless_ios = (self._device_platforms.get(self._serial()) == "ios" and
                        self.serial_var.get().startswith("iOS 无线"))
        self.status_var.set("iOS 无线已连接 · 应用列表已就绪" if wireless_ios else
                            "应用列表已就绪；开始采集时自动匹配图层")

    def _serial(self):
        """Resolve the real adb serial from a combo label like 'XXX · Model'."""
        v = self.serial_var.get().strip()
        return self._device_map.get(v, v)

    def _interval_seconds(self):
        return normalize_sample_interval(self.interval_var.get().rstrip("s"))

    def _interval_changed(self, _event=None):
        self.hub.interval = self._interval_seconds()
        self._save_cfg()
        if self._poll_after is not None:
            self.root.after_cancel(self._poll_after)
            self._poll_after = None
        self._refresh_snapshot()

    def _save_cfg(self):
        save_config({"serial": self._serial() or self._preferred_serial,
                     "device_id": self._preferred_device_id,
                     "wifi_targets": self._known_wifi_targets,
                     "pkg": self.pkg_var.get().strip(),
                     "interval": self._interval_seconds(), "window": self.hub.window_s,
                     "data_dir": self.data_dir,
                     "ios_tool": self.ios_tool,
                     "recent_history_files": self._recent_history_files,
                     "chart_order": self.chart_order,
                     "chart_visible": self.chart_visible})

    def _show_disconnected(self, serial):
        message = ("未能重新连接设备 %s。请确认手机和电脑在同一局域网，"
                   "无线调试仍可用，然后点“无线连接”。如果地址已变更，可用 USB 连接手机后重试。" % serial)
        self.status_var.set("设备未连接")
        self.error_var.set(message)
        self.messagebox.showerror("无法开始采集", message)

    def _start(self, *, reconnect=True):
        if self.hub.replay_series is not None:
            return
        if self._starting_ios:
            return
        serial = self._serial()
        pkg = self.pkg_var.get().strip()
        if self._busy:
            ios_selected = (getattr(self, "_device_platforms", {}).get(serial) == "ios" or
                            (serial or "").startswith("iOS ") or
                            re.fullmatch(r"[0-9a-fA-F-]{24,}", serial or "") or
                            (not serial and re.fullmatch(
                                r"[0-9a-fA-F-]{24,}", self._preferred_serial or "")))
            ios_serial = (serial if re.fullmatch(r"[0-9a-fA-F-]{24,}", serial or "")
                          else self._preferred_serial)
            if (ios_selected and pkg and ios_serial and
                    re.fullmatch(r"[0-9a-fA-F-]{24,}", ios_serial)):
                self._start_ios(ios_serial, pkg)
                return
            self._start_pending = True
            self.status_var.set("设备信息读取中，准备开始采集…")
            return
        if ((not serial and isinstance(self.hub, IOSCollectorHub)) or
                self._device_platforms.get(serial) == "ios" or
                re.fullmatch(r"[0-9a-fA-F-]{24,}", serial)):
            self._start_ios(serial, pkg)
            return
        if hasattr(self, "chart_visible") and not any(self.chart_visible.values()):
            self._open_chart_manager()
            self.status_var.set("请选择至少一个采集指标")
            return
        layer = self.hub.layer if self.explicit_layer and not pkg else ""
        if not serial:
            if reconnect and self._preferred_serial:
                self._load_devices(retry="start")
                return
            self.messagebox.showwarning("无法开始采集", "请先选择已通过 USB 或无线调试连接的 Android 设备。")
            return
        if not pkg and not layer:
            self.messagebox.showwarning("无法开始采集", "请先选择应用包名。")
            return
        self.status_var.set("正在启动应用并查找渲染画面…")
        self.error_var.set("")
        requested_source = self.source_var.get()
        expected_id = self._device_ids.get(serial) or self._preferred_device_id
        visible = getattr(self, "chart_visible", {"fps": True})
        need_frames = visible.get("fps") or any(visible.get(k) for k in FRAME_METRICS)

        def find_target_layer():
            # 设备列表是上次刷新时的快照。ADB 服务重启后，即使界面保留
            # 原来的 IP，连接也可能已丢失，或该地址已属于另一台手机。
            identity = adb_device_id(self.adb, serial)
            if expected_id and identity != expected_id:
                raise ToolError("设备序列号已变化，已取消启动应用。请刷新设备后重新选择手机。")
            if device_screen_asleep(self.adb, serial):
                raise ToolError("设备屏幕仍熄灭。此设备不允许 adb 注入唤醒按键；请在设备上手动唤醒并解锁，然后重试采集。")
            if pkg and (not app_is_foreground(self.adb, serial, pkg) or
                        fetch_app_pid(self.adb, serial, pkg, strict=True) is None):
                launch_android_app(self.adb, serial, pkg)
            if not need_frames:
                return layer, None, requested_source, identity
            # A launcher/splash surface can precede the real game surface.
            found = layer if not pkg else None
            last_err = None
            deadline = time.time() + 60
            while pkg and time.time() < deadline:
                if fetch_app_pid(self.adb, serial, pkg, strict=True) is None:
                    last_err = ToolError("目标应用进程尚未运行；请确认游戏已进入实际画面")
                    time.sleep(1.5)
                    continue
                try:
                    found, _hits = pick_layer(self.adb, serial, pkg)
                    break
                except ToolError as exc:
                    if adb_disconnected(exc):
                        raise
                    last_err = exc
                    time.sleep(1.5)
            selected = requested_source
            if found and requested_source in ("auto", "latency"):
                try:
                    _period, frame_rows = fetch_latency(self.adb, serial, found)
                    has_frames = len(present_times(frame_rows)) >= 2
                except ToolError as exc:
                    if adb_disconnected(exc):
                        raise
                    has_frames = False
                if requested_source == "latency" and not has_frames:
                    raise ToolError("目标图层没有可用的逐帧时间戳；请选择 auto 或 timestats")
                selected = "latency" if has_frames else "timestats"
            elif requested_source == "auto":
                selected = "timestats"
            return found, last_err, selected, identity

        def layer_ready(result, error):
            if self._serial() != serial:
                return
            if error:
                if adb_disconnected(error):
                    if reconnect:
                        self._load_devices(retry="start")
                    else:
                        self._show_disconnected(serial)
                    return
                write_ui_log("自动匹配图层失败: %s" % error)
                self.status_var.set("自动匹配图层失败")
                self.error_var.set(error)
                self.messagebox.showerror(
                    "无法开始采集",
                    str(error))
                return
            found, last_err, selected, identity = result
            self._device_ids[serial] = identity
            if not found:
                write_ui_log("未找到包名图层: %s" % (last_err or "unknown"))
                self.status_var.set("未找到应用图层")
                self.error_var.set(str(last_err))
                self.messagebox.showerror(
                    "无法开始采集",
                    "未找到 %s 对应的 SurfaceFlinger 图层。\n\n"
                    "可能原因：\n"
                    "1. 游戏仍在加载或未进入实际画面（进入游戏后重试）\n"
                    "2. 设备屏幕熄灭或锁定（请在设备上手动唤醒并解锁）\n"
                    "3. 包名错误（可从应用列表下拉选择）\n\n%s" % (pkg, last_err))
                return
            self.layer_var.set(found)
            self._begin_collection(serial, pkg, found, selected)

        self._async(find_target_layer, layer_ready)

    def _start_ios(self, serial, pkg):
        if not serial or not pkg:
            self.messagebox.showwarning("无法开始采集", "请选择 iOS 设备和应用 Bundle ID。")
            return
        self.status_var.set("正在连接 iOS 性能服务…")
        self.error_var.set("")
        self._starting_ios = True

        def work():
            modern_tool = available_ios_modern_tool()
            if modern_tool:
                launch_errors = []

                def try_launch(command):
                    try:
                        return run_ios_modern(command, serial, timeout=35,
                                              tool=modern_tool)
                    except ToolError as exc:
                        if "未找到 iPhone" in str(exc) or "已锁定" in str(exc):
                            raise
                        launch_errors.append(str(exc))
                        return None

                # --no-kill-existing preserves a running process. Launching
                # first avoids delaying the game behind image mounting and a
                # separate process lookup; the launch reply usually has its PID.
                dvt_launch = ("developer", "dvt", "launch", pkg,
                              "--no-kill-existing")
                launch_output = try_launch(dvt_launch)
                if launch_output is None:
                    try:
                        run_ios_modern(("mounter", "auto-mount"), serial,
                                       tool=modern_tool)
                    except ToolError as exc:
                        if "未找到 iPhone" in str(exc) or "已锁定" in str(exc):
                            raise
                        launch_errors.append(str(exc))
                    launch_output = try_launch(dvt_launch)
                if launch_output is None:
                    launch_output = try_launch(("developer", "core-device",
                                                "launch-application", pkg,
                                                "--no-kill-existing"))
                pid_match = re.search(r"(?:pid\s*[=:]?\s*|\"pid\"\s*:\s*)(\d+)",
                                      launch_output or "", re.IGNORECASE)
                process_id = (pid_match.group(1) if pid_match and
                              int(pid_match.group(1)) > 0 else None)
                if not process_id:
                    try:
                        pid_text = run_ios_modern(("developer", "dvt",
                                                   "process-id-for-bundle-id", pkg),
                                                  serial, timeout=25, tool=modern_tool)
                        pid_match = re.search(r"\b\d+\b", pid_text)
                        if pid_match and int(pid_match.group()) > 0:
                            process_id = pid_match.group()
                    except ToolError as exc:
                        if "未找到 iPhone" in str(exc) or "已锁定" in str(exc):
                            raise
                        launch_errors.append(str(exc))
                info = fetch_ios_device_info(serial, self.ios_tool)
                launch_warning = None
                if launch_output is None:
                    launch_warning = ("自动启动应用失败，请在 iPhone 上手动打开游戏：%s" %
                                      (launch_errors[-1] if launch_errors else
                                       "启动命令已执行，但未出现应用进程"))
                return info, launch_warning, modern_tool, process_id
            info = fetch_ios_device_info(serial, self.ios_tool)
            if ios_needs_modern_backend(info):
                raise ToolError("iOS 17+ 需要随程序分发的 MobilePerfMonitorIOS 文件夹；"
                                "请保留该文件夹后重试。")
            try:
                run_ios_tool(["-u", serial, "launch", "--skip-running", pkg],
                             timeout=20, tool=self.ios_tool)
                launch_warning = None
            except ToolError as exc:
                launch_warning = "自动启动应用失败，请在 iPhone 上手动打开游戏：%s" % exc
            return info, launch_warning, None, None

        def done(result, error):
            self._starting_ios = False
            if error:
                self.status_var.set("iOS 连接失败")
                self.error_var.set(error)
                self.messagebox.showerror("无法开始 iOS 采集", error)
                return
            try:
                info, launch_warning, modern_tool, process_id = result
                was_running = self.hub.running
                self.hub.stop()
                if was_running:
                    self._finish_open_interval(time.time() * 1000)
                    self._autosave()
                old_thread = self.hub._thread
                if old_thread is not None and old_thread.is_alive():
                    old_thread.join(timeout=3)
                self.hub = IOSCollectorHub(pkg, self._interval_seconds(),
                                           self.hub.window_s, serial, self.ios_tool,
                                           modern_tool, process_id)
                self.hub.chip_info = dict(info, platform="ios")
                self.chart_tags.clear()
                self.interval_marks.clear()
                self._reset_session_view()
                self.layer_var.set("")
                if not self.fixed_save_path:
                    self.save_path = new_session_path(self.data_dir, pkg, "")
                self.hub.start()
                self._save_cfg()
                self.status_var.set("正在采集 iOS · 请保持设备解锁、应用运行")
                if launch_warning:
                    self.error_var.set(launch_warning)
                self._refresh_now()
            except Exception as exc:  # noqa: BLE001
                self.status_var.set("iOS 启动失败")
                self.error_var.set(str(exc))
                self.messagebox.showerror("无法开始 iOS 采集", str(exc))

        self._async(work, done, concurrent=True)

    def _begin_collection(self, serial, pkg, layer, source, latency_col=1):
        try:
            # 新录制保留上一次的文件和标签，避免覆盖前一场测试。
            was_running = self.hub.running
            self.hub.stop()
            if was_running:
                self._finish_open_interval(time.time() * 1000)
                self._autosave()
            old_thread = self.hub._thread
            if old_thread is not None and old_thread.is_alive():
                old_thread.join(timeout=5)
                if old_thread.is_alive():
                    raise ToolError("上一次采集仍在结束中，请稍后重试")
            self.hub._thread = None
            old_aux = self.hub._aux_thread
            if old_aux is not None and old_aux.is_alive():
                old_aux.join(timeout=5)
                if old_aux.is_alive():
                    raise ToolError("上一次设备指标采集仍在结束中，请稍后重试")
            self.hub._aux_thread = None
            old_memory = self.hub._memory_thread
            if old_memory is not None and old_memory.is_alive():
                old_memory.join(timeout=5)
                if old_memory.is_alive():
                    raise ToolError("上一次内存/温度采集仍在结束中，请稍后重试")
            self.hub._memory_thread = None
            old_network = self.hub._network_thread
            if old_network is not None and old_network.is_alive():
                old_network.join(timeout=5)
                if old_network.is_alive():
                    raise ToolError("上一次网络采集仍在结束中，请稍后重试")
            self.hub._network_thread = None
            if not self.hub._join_gpu_counters():
                raise ToolError("上一次 GPU 采集仍在结束中，请稍后重试")
            if isinstance(self.hub, IOSCollectorHub):
                self.hub = CollectorHub(source, layer, pkg, self._interval_seconds(),
                                        self.hub.window_s, self.adb, serial, power=True)
            self.chart_tags.clear()
            self.interval_marks.clear()
            self.selected_range = None
            self._timeline_first = None
            self._timeline_last = None
            self.view_state.data_start_ms = None
            self.view_state.data_end_ms = None
            for ch in self.charts:
                ch.selected_range = None
                ch.selection_extra = []
            self._draw_timeline()
            if not self.fixed_save_path:
                self.save_path = new_session_path(self.data_dir, pkg, layer)
            self.hub.paused = False
            self.pause_text.set("暂停")
            self.hub.configure(source=source, serial=serial, pkg=pkg, layer=layer,
                               gpu_feed_path=self._gpu_feed_path,
                               gpu_device_id=self._device_ids.get(serial) or serial,
                               interval=self._interval_seconds(), latency_col=latency_col)
            self._sync_chart_selection()
            self.hub.start()
        except Exception as exc:  # noqa: BLE001
            self.status_var.set("启动失败")
            self.error_var.set(str(exc))
            self.messagebox.showerror("开始采集失败", str(exc))
            return
        self._save_cfg()
        self.mark_button.configure(state="normal")
        self.status_var.set("正在采集 · 首次数据准备中")
        self.error_var.set("")

    def _stop(self):
        self._resume_device_id = None
        was_running = self.hub.running
        self.hub.stop()
        if was_running:
            self._finish_open_interval(time.time() * 1000)
        saved = self._autosave()
        self.mark_button.configure(state="disabled")
        self.status_var.set("已停止 · 已自动保存" if saved else "已停止")

    def _pause(self):
        self.hub.set_paused(not self.hub.paused)
        self.pause_text.set("继续" if self.hub.paused else "暂停")

    def _add_tag(self, t_ms, ask_text=True):
        # 双击图表/时间轴：只记录一个时间点，不改变打点区间。
        text = ""
        if ask_text and self.simpledialog is not None:
            text = self.simpledialog.askstring(
                "单点标注", "备注（留空自动编号）",
                initialvalue="", parent=self.root)
            if text is None:
                return
        text = text.strip()
        if not text:
            text = "标注%d" % (len(self.chart_tags) + 1)
        self.chart_tags.append((float(t_ms), text))
        for ch in self.charts:
            ch.redraw()
        self._draw_timeline()
        self.status_var.set("已添加单点标注: %s" % text)
        if not self.hub.running:
            self._autosave()

    def _mark_now(self):
        if not self.hub.running:
            self.status_var.set("请先开始采集，再打点标记区间")
            return
        t_ms = time.time() * 1000
        self._finish_open_interval(t_ms)
        marker_count = sum(mark.get("kind") != "selection"
                           for mark in self.interval_marks)
        label = "label%d" % (marker_count + 1)
        color = INTERVAL_MARK_COLORS[marker_count % len(INTERVAL_MARK_COLORS)]
        self.interval_marks.append({"start_ms": t_ms, "end_ms": None,
                                    "text": label, "color": color, "kind": "marker"})
        self._draw_timeline()
        self.status_var.set("已开始区间 %s；下次打点结束本段" % label)

    def _finish_open_interval(self, t_ms):
        for mark in reversed(self.interval_marks):
            if mark.get("kind") != "selection" and mark["end_ms"] is None:
                mark["end_ms"] = max(float(t_ms), mark["start_ms"])
                self._draw_timeline()
                break

    def _selected_range_note(self):
        if self.selected_range is None:
            return None
        t0, t1 = self.selected_range
        return next((mark for mark in self.interval_marks
                     if mark.get("kind") == "selection" and
                     mark.get("end_ms") is not None and
                     abs(mark["start_ms"] - t0) < 1 and
                     abs(mark["end_ms"] - t1) < 1), None)

    def _add_range_note(self):
        if self.selected_range is None or self.simpledialog is None:
            return
        existing = self._selected_range_note()
        text = self.simpledialog.askstring(
            "选中区间备注", "输入这段时间的备注：",
            initialvalue=existing["text"] if existing else "", parent=self.root)
        if text is None or not text.strip():
            return
        if existing:
            existing["text"] = text.strip()
        else:
            t0, t1 = self.selected_range
            self.interval_marks.append({"start_ms": float(t0), "end_ms": float(t1),
                                        "text": text.strip(), "color": "#37658b",
                                        "kind": "selection"})
        self._select_range(*self.selected_range)
        self.status_var.set("已保存选中区间备注: %s" % text.strip())
        if not self.hub.running:
            self._autosave()

    def _delete_range_note(self):
        note = self._selected_range_note()
        if note is None:
            return
        self.interval_marks.remove(note)
        self._select_range(*self.selected_range)
        self.status_var.set("已删除选中区间备注")
        if not self.hub.running:
            self._autosave()

    def _chart_context_menu(self, chart, event):
        menu = self.tk.Menu(self.root, tearoff=0)
        has_range = self.selected_range is not None
        menu.add_command(label="保存选中区间 JSON", state="normal" if has_range else "disabled",
                         command=lambda: self._save_selected_interval("json"))
        menu.add_command(label="导出选中区间 CSV", state="normal" if has_range else "disabled",
                         command=lambda: self._save_selected_interval("csv"))
        menu.add_command(label="复制选中区间全部数据（JSON）",
                         state="normal" if has_range else "disabled",
                         command=self._copy_selected_interval)
        note = self._selected_range_note()
        menu.add_command(label="编辑选中区间备注…" if note else "添加选中区间备注…",
                         state="normal" if has_range else "disabled",
                         command=self._add_range_note)
        menu.add_command(label="删除选中区间备注", state="normal" if note else "disabled",
                         command=self._delete_range_note)
        left, top, right, bottom = chart._plot_rect()
        if chart.t and left <= event.x <= right and top <= event.y <= bottom:
            xlo, xhi = chart._view_range()
            if xlo is None:
                xlo, xhi = chart.t[0], chart.t[-1]
            t_ms = xlo + (event.x - left) / float(max(1, right - left)) * (xhi - xlo)
            menu.add_separator()
            menu.add_command(label="在此添加单点标注", command=lambda: self._add_tag(t_ms, False))
            menu.add_command(label="在此标注并备注…", command=lambda: self._add_tag(t_ms))
            nearest = min(range(len(self.chart_tags)),
                          key=lambda i: abs(self.chart_tags[i][0] - t_ms)) if self.chart_tags else None
            if nearest is not None and abs(self.chart_tags[nearest][0] - t_ms) <= 3000:
                menu.add_command(label="删除附近单点标注", command=lambda: self._delete_tag(nearest))
        menu.add_separator()
        menu.add_command(label="复位图表视图", command=lambda: chart._on_reset_view(None))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    def _delete_tag(self, index):
        if index >= len(self.chart_tags):
            return
        del self.chart_tags[index]
        for ch in self.charts:
            ch.redraw()
        self._draw_timeline()
        if not self.hub.running:
            self._autosave()

    def _select_range(self, t0, t1):
        if t1 <= t0:
            return
        self.selected_range = (t0, t1)
        snap = self.hub.snapshot(all_data=True)
        report = selected_frames(snap, t0, t1)
        stats = report["stats"]
        fps = report["fps"]
        frame_text = str(stats["frames"]) if stats.get("frames_known", True) else "--"
        fps_details = ["帧%s · Avg %s FPS" % (frame_text, metric_text(stats["avg_fps"]))]
        if fps:
            fps_details.append("均%.1f · 低%g · 高%g FPS" % (statistics.mean(fps), min(fps), max(fps)))
        for threshold, share in zip((18, 25), fps_threshold_shares(fps) or (None, None)):
            fps_details.append("FPS≥%d %s（%d 窗）" % (
                threshold, "%.1f%%" % share if share is not None else "--", len(fps)))
        if stats.get("p95_frame_ms") is not None:
            fps_details.append("帧耗时 P95 %.1fms" % stats["p95_frame_ms"])
        if stats.get("jank") is None:
            fps_details.append("Jank / BigJank 不可用")
        else:
            fps_details.append("Jank %s · BigJank %s（估算）" % (stats["jank"], stats["big_jank"]))
            fps_details.append("Drop %s · 仅完整秒" % metric_text(stats["drop"]))
        note = self._selected_range_note()
        if note:
            fps_details.append("区间备注: %s" % note["text"][:28])
        for ch in self.charts:
            ch.selected_range = (t0, t1)
            ch.selection_extra = fps_details if ch is self.fps_chart else []
            ch.redraw()
        self._draw_timeline()

    def _configure_platform_labels(self, platform):
        ios = platform == "ios"
        self.aux_labels["app_pss"].configure(text="应用 Footprint" if ios else "应用 PSS")
        self.aux_labels["gpu_usage"].configure(text="整机 GPU" if ios else "GPU 使用率")
        self.app_cpu_chart.unit = "%（iOS 归一化）" if ios else "%（单核=100）"
        self.memory_chart.multi = ([('PhysFootprint', '#e050d1')] if ios else
                                   [(name, color) for _, name, color in MEMORY_USAGE_LINES])
        self.memory_chart.title = "iOS 应用内存" if ios else "Memory Usage"
        self.gpu_usage_chart.title = "整机 GPU 使用率" if ios else "GPU 使用率"
        self.network_chart.title = "Network（iOS 应用进程）" if ios else "Network（应用 UID）"
        self.fps_chart.hint = ("iOS Core Animation 屏幕 FPS；不是目标应用逐帧帧耗时"
                               if ios else None)

    def _refresh_battery(self, snap, powers, refresh, safe_set):
        replay = snap.get("source") == "replay"
        now = time.time() * 1000
        # A voltage-only sample must not hide a recent charge-counter average.
        for key, chart, read_value in (
                ("power", self.power_chart, battery_power_mw),
                ("voltage", self.voltage_chart, lambda p: p[2] / 1000 if p[2] else None),
                ("current", self.current_chart, lambda p: p[1] / 1000 if p[1] is not None else None)):
            points = [(p, read_value(p)) for p in powers]
            points = [(p, v) for p, v in points if v is not None]
            last, value = points[-1] if points else (None, None)
            source = last[5] if last and len(last) > 5 else None
            estimated = source in ("batterystats-estimate", "charge-counter-average")
            stale = bool(last and not replay and now - last[0] > 30000)
            if powers and last is not powers[-1] and snap.get("power_note"):
                stale = True
            chart.suppress_current = stale
            text = "--"
            if last and not stale:
                fmt = "%+.1f" if key == "current" else "%.0f"
                text = ("≈" if estimated and key != "voltage" else "") + (fmt % value) + " " + chart.unit
            self.aux_vars[key].set(text)
            hint = None
            if key != "voltage":
                hint = snap.get("power_note") or {
                    "charge-counter-average": "电荷计周期平均",
                    "batterystats-estimate": "系统模型估算",
                    "ios-battery-charging": "外接电源 · 电池端功率不代表整机用电",
                }.get(source)
                if key == "current" and source in ("battery-service-current", "battery-service-plugged"):
                    hint = "系统即时电流 · 正值流入电池，负值流出电池"
            chart.empty_text = hint if not last else None
            chart.hint = ("等待电池计更新" if stale else hint) if last else None
            safe_set(chart.title, lambda: chart.set_data(
                [p[0] for p, _ in points], [v for _, v in points], refresh))

    def _refresh_frame_metrics(self, snap, platform, refresh, safe_set):
        series = snap["series"]
        stamps = series.get("fps_t") or []
        now = stamps[-1] if stamps else 0
        if snap.get("running") and not snap.get("paused"):
            now = max(now, time.time() * 1000)
        interval = snap["meta"].get("interval") or self.hub.interval
        max_age = 1000 * (1 + 2 * interval)
        for key, chart in self.frame_charts.items():
            rows = series.get(key) or []
            _, unit, _, raw, hint = FRAME_METRICS[key]
            samples = series.get(raw) or []
            reason = None
            if raw == "power" and samples and external_power(samples[-1]):
                reason = "外接电源 · 请在电池放电时查看每帧能耗"
            elif raw == POLYGON_RATE and platform == "ios":
                reason = "iOS 当前采集接口未提供裁剪前图元数"
            elif raw == POLYGON_RATE and snap.get("running") and (
                    snap.get("paused") or POLYGON_RATE not in self.hub.gpu_selection or
                    "fps" not in self.hub.required):
                reason = "裁剪前图元或 FPS 采集已暂停或关闭"
            elif (raw == POLYGON_RATE and snap.get("running")
                  and self.gpu_counter_charts[POLYGON_RATE].suppress_current):
                reason = snap.get("gpu_counter_note") or "本窗口暂无有效的裁剪前图元读数"
            elif series.get("fps") and not series["fps"][-1]:
                reason = "当前 FPS 为 0，无法折算"
            elif not rows or now - rows[-1][0] > max_age:
                reason = {"gpu_usage": "需要整机 GPU 使用率和有效 FPS",
                          "app_cpu": "需要应用 CPU 使用率和有效 FPS",
                          "power": "需要整机放电功率和有效 FPS",
                          POLYGON_RATE: "需要裁剪前图元和同一窗口的有效帧数据"}[raw]
            if platform == "ios":
                if raw == "app_cpu":
                    hint = "应用 CPU 归一化值折算"
                hint += " · 屏幕 FPS"
            chart.empty_text = reason
            chart.hint = (reason or hint) if rows else None
            chart.suppress_current = bool(reason)
            scale = 1e4 if raw == POLYGON_RATE else 1
            current = "--"
            if not reason:
                value = rows[-1][1]
                if raw == POLYGON_RATE:
                    current = "%.0f 面" % value if value < scale else "%.2f 万面" % (value / scale)
                else:
                    current = "%.1f %s" % (value, unit.split("/")[0])
            self.aux_vars[key].set(current)
            safe_set(chart.title, lambda: chart.set_data(
                [r[0] for r in rows], [r[1] / scale for r in rows], refresh))

    def _refresh_gpu_counters(self, snap, platform, refresh, safe_set):
        names = snap.get("gpu_counter_names") or {}
        external = snap.get("gpu_counter_source") == "local_feed"
        prefix = "本地流 · " if external else "整机 · "
        native = snap.get("gpu_counter_source") in gpu_counters.kgsl.SOURCES
        native_live = native and snap.get("running") and snap.get("source") != "replay"
        last_window = None
        if native:
            prefix = "整机 · KGSL · "
            keys = (*self.gpu_counter_charts, gpu_counters.kgsl.READ_COVERAGE)
            last_window = max((snap["series"][key][-1][0] for key in keys
                               if snap["series"].get(key)), default=None)
        if (snap.get("meta") or {}).get("source") == "perfdog":
            prefix = "PerfDog · "
        missing = set()
        for key, chart in self.gpu_counter_charts.items():
            rows = snap["series"].get(key) or []
            chart.suppress_current = False
            chart.sample_coverage = {}
            chart.sample_breaks = series_breaks(snap.get("gpu_breaks"), key)
            if native and key == gpu_counters.kgsl.READ_RATE:
                coverage = snap["series"].get(gpu_counters.kgsl.READ_COVERAGE) or []
                chart.sample_coverage = {t: pct for t, pct in coverage if pct < 100}
            if not rows:
                missing.add(key)
                if key not in self._empty_gpu_counters:
                    chart.hint = None
                    safe_set(chart.title, lambda: chart.set_data([], [], refresh))
                continue
            scale = gpu_counters.METRICS[key][2]
            label = names.get(key)
            chart.hint = prefix + label if label else None
            if chart.sample_coverage:
                chart.hint = "整机 · KGSL · AXI 采样有中断，悬停查看覆盖率"
                if last_window in chart.sample_coverage:
                    pct = chart.sample_coverage[last_window]
                    chart.suppress_current = rows[-1][0] < last_window
                    chart.hint = "AXI 有效时长 %s · %s" % (
                        gpu_read_coverage_label(pct), "本窗口留空" if chart.suppress_current else "仅统计有效时段")
            if native_live:
                # Leave earlier points visible, but don't present a previous
                # sample as current after a counter reset or an empty window.
                note = snap.get("gpu_counter_note")
                chart.suppress_current = bool(note or snap.get("paused") or rows[-1][0] < last_window)
                if note:
                    chart.hint = note
                elif rows[-1][0] < last_window and last_window not in chart.sample_coverage:
                    chart.hint = "整机 · KGSL · 本窗口暂无有效读数"
            if external and snap.get("running") and self.hub.gpu_selection.issubset(names):
                chart.hint = snap.get("gpu_counter_note") or chart.hint
            safe_set(chart.title, lambda: chart.set_data(
                [r[0] for r in rows], [r[1] / scale for r in rows], refresh))

        if missing:
            note = snap.get("gpu_counter_note")
            if platform == "ios":
                note = "iOS 当前采集接口未提供 GPU 硬件计数器"
            elif native:
                note = note or ("KGSL 本窗口无有效读数或事件不可用" if missing.intersection(names)
                                else "KGSL 当前未提供以下指标")
            elif snap.get("source") == "replay":
                note = note or "此会话未记录以下 GPU 硬件计数器"
            elif not external and names and missing.isdisjoint(names):
                note = "当前驱动未提供以下 GPU 硬件计数器"
            elif not note:
                note = ("当前窗口暂无以下 GPU 计数器的样本" if names or snap.get("running")
                        else "开始采集后自动检测 GPU 硬件计数器")
            self.gpu_notice_text.configure(text=note)
            if self.hub.can_retry_gpu_counters():
                self.gpu_retry_button.grid(row=0, column=1, padx=(0, 16))
            else:
                self.gpu_retry_button.grid_remove()
        # Collapse only for this snapshot. Never overwrite the user's visibility or order.
        if self._empty_gpu_counters != missing:
            self._empty_gpu_counters = missing
            self._apply_chart_layout(reset_scroll=False)

    def _refresh_snapshot(self):
        if self._closed:
            return
        try:
            snap = self.hub.snapshot(all_data=self.full_var.get())
            self.mark_button.configure(state="normal" if snap.get("running") else "disabled")
            s = snap["series"]
            st = snap["stats"]
            self.metric_vars["fps_now"].set(metric_text(snap.get("fps_current")))
            self.metric_vars["avg_fps"].set(metric_text(st["avg_fps"]))
            self.metric_vars["frames"].set(str(st["frames"]) if st.get("frames_known", True)
                                            else "--")
            self.metric_vars["time"].set(fmt_hms(snap["elapsed_s"]))
            meta = snap.get("meta") or {}
            platform = meta.get("platform", "ios" if meta.get("source") == "ios" else
                                "ios" if snap.get("source") == "ios" else "android")
            replaying = snap.get("source") == "replay"
            locked = replaying or snap.get("running") or self._busy
            self.gpu_source_button.configure(state="disabled" if locked else "normal")
            if replaying:
                self.gpu_source_var.set("GPU 来源 · 历史记录")
            elif platform == "android" and not self.hub.gpu_selection:
                self.gpu_source_var.set("GPU 计数器 · 正在停止" if snap.get("gpu_collecting")
                                        else "GPU 计数器 · 已关闭")
            elif self._gpu_feed_path:
                self.gpu_source_var.set("GPU 来源 · 本地流")
            elif snap.get("gpu_counter_source") in gpu_counters.kgsl.SOURCES:
                self.gpu_source_var.set("GPU 来源 · KGSL")
            else:
                self.gpu_source_var.set("GPU 来源 · 设备")
            self._configure_platform_labels(platform)
            self.tag_window.configure(text="窗口: %ss" % (meta.get("window_s") or "-"))
            if snap.get("error"):
                self.error_var.set(snap["error"])
                self.status_var.set("采集错误")
                _log_ui_error("采集", snap["error"])
                if self.hub.running and platform == "android" and adb_disconnected(snap["error"]):
                    self._resume_device_id = self._preferred_device_id or self.hub.serial
                    self.hub.stop()
                    self._finish_open_interval(time.time() * 1000)
                    self._autosave()
                    self.hub.error = None
                    self.status_var.set("设备断开，正在自动查找可用连接")
                    self._reconnect_due = 0.0
            elif snap.get("warning"):
                self.error_var.set(snap["warning"])
                if snap.get("source") == "replay":
                    self.status_var.set("历史回放 · %s" % os.path.basename(self._history_path or "记录"))
                elif snap.get("running"):
                    self.status_var.set("已暂停" if snap.get("paused") else "正在采集")
            elif snap.get("source") == "replay":
                self.status_var.set("历史回放 · %s" % os.path.basename(self._history_path or "记录"))
            elif snap.get("running"):
                if platform == "android" or s.get("fps_t"):
                    self.error_var.set("")
                self.status_var.set("已暂停" if snap.get("paused") else "正在采集")
            refresh = meta.get("refresh_ms") or REFRESH_MS_DEFAULT
            self.view_state.default_span_ms = max(
                float(getattr(self.hub, "window_s", None) or 300.0) * 1000.0, 1000.0)
            # 所有图表用这份快照的同一时间边界；各指标采样时刻并不相同。
            self.view_state.data_start_ms, self.view_state.data_end_ms = series_bounds_ms(s)
            self.view_state.origin_ms = snap["t0"]

            def _safe_set(tag, fn):
                # 单个图表更新异常不影响其它图表（避免一处报错导致后面全部停更）
                try:
                    fn()
                except Exception as exc:  # noqa: BLE001
                    self.error_var.set("%s: %s" % (tag, exc))
                    _log_ui_error("图表:" + tag, exc)

            boundaries = snap.get("sample_breaks") or {}
            for key, chart in self.chart_by_id.items():
                if key in gpu_counters.METRICS:
                    continue
                sources = (("fps", FRAME_METRICS[key][3]) if key in FRAME_METRICS else (key,))
                gaps = [t for k in sources for t in series_breaks(boundaries, k)]
                if key == TRIANGLES_PER_FRAME:
                    gaps.extend(series_breaks(snap.get("gpu_breaks"), POLYGON_RATE))
                chart.sample_breaks = sorted(gaps)
            self.fps_chart.presentation_windows = bool(s.get("ft")) and meta.get("source") not in ("ios", "timestats")
            if platform != "ios" and meta.get("source") == "timestats":
                self.fps_chart.hint = "聚合窗口终点 · Jank 不可用"
            elif platform != "ios" and s.get("ft"):
                self.fps_chart.hint = ("帧就绪时间" if snap.get("frame_column") == 2 else "上屏时间") + " · [起点, 起点+1s)"
                self.fps_chart.sample_breaks = sorted(list(self.fps_chart.sample_breaks) +
                    [b for a, b in zip(s["fps_t"], s["fps_t"][1:]) if b - a > 1000])
            _safe_set("FPS", lambda: self.fps_chart.set_data(s.get("fps_t"), s.get("fps"), refresh))
            powers = s.get("power") or []
            ac = s.get("app_cpu") or []
            cu = s.get("cpu_usage") or []
            gf = s.get("gpu_freq") or []
            gu = s.get("gpu_usage") or []
            network = s.get("network") or []
            temp = s.get("battery_temp") or []
            thermal = s.get("thermal") or []
            core_usage = s.get("cpu_core_usage") or []
            rss = s.get("app_rss") or []
            memory = s.get("app_memory") or []
            thread_rows = s.get("thread_cpu") or []
            legacy_ue = s.get("ue_threads") or []
            self.aux_vars["cpu_total"].set("%.1f%%" % cu[-1][1] if cu else "--")
            self.aux_vars["gpu_usage"].set("%.1f%%" % gu[-1][1] if gu else "--")
            latest_thermal = thermal[-1] if thermal else []
            temp_values = [latest_thermal[i] if len(latest_thermal) > i else None
                           for i in range(1, 4)]
            if temp_values[0] is None and temp:
                temp_values[0] = temp[-1][1]
            has_cpuss = len(latest_thermal) > 4 and latest_thermal[4] is not None
            self.aux_labels["cpu_temp"].configure(text="CPU cpuss-0" if has_cpuss else "CPU 最高温")
            if has_cpuss:
                temp_values[1] = latest_thermal[4]
            for key, value in zip(("battery_temp", "cpu_temp", "gpu_temp"), temp_values):
                fmt = "%d °C" if key == "cpu_temp" and has_cpuss else "%.1f °C"
                self.aux_vars[key].set(fmt % value if value is not None else "--")
            chart_rss = (memory[-1][2] if memory and len(memory[-1]) > 2 else None)
            self.aux_vars["app_rss"].set("%.1f MiB" % chart_rss if chart_rss is not None
                                         else ("%.1f MiB" % rss[-1][1] if rss else "--"))
            self.aux_vars["app_pss"].set(
                "%.1f MiB" % memory[-1][1] if memory and memory[-1][1] is not None else "--")
            if thread_rows and thread_rows[-1][1]:
                active = [entry for entry in thread_rows[-1][1] if entry[2] > 0]
                top = active[0] if active else None
                self.aux_vars["thread_top_cpu"].set(
                    "%s %.0f%%" % (top[1], top[2]) if top else "空闲")
            elif legacy_ue:
                values = [(name, legacy_ue[-1][index])
                          for index, name in enumerate(
                              ("Game", "Render", "RHI", "Async", "TaskGraph"), start=1)
                          if len(legacy_ue[-1]) > index and legacy_ue[-1][index] is not None]
                top = max(values, key=lambda item: item[1]) if values else None
                self.aux_vars["thread_top_cpu"].set(
                    "%s %.0f%%" % top if top else "--")
            else:
                self.aux_vars["thread_top_cpu"].set("--")
            self._refresh_battery(snap, powers, refresh, _safe_set)
            chip = snap.get("chip")
            if chip and chip.get("platform") == "ios":
                self.chip_var.set("%s\n%s · iOS %s" % (
                    chip.get("DeviceName") or "iPhone/iPad",
                    chip.get("ProductType") or "--",
                    chip.get("ProductVersion") or "--"))
            elif chip:
                lines = []
                soc = chip.get("soc")
                cores = chip.get("cores")
                soc_bits = []
                if soc:
                    soc_bits.append("SoC: %s%s" % (soc, (" · %d 核" % cores) if cores else ""))
                if chip.get("gpu"):
                    soc_bits.append("GPU: %s" % chip["gpu"])
                if soc_bits:
                    lines.append(" · ".join(soc_bits))
                sys_bits = []
                if chip.get("android"):
                    sys_bits.append("Android %s" % chip["android"])
                if chip.get("abi"):
                    sys_bits.append(chip["abi"])
                if sys_bits:
                    lines.append("系统: " + " · ".join(sys_bits))
                ram_mb = chip.get("ram_mb")
                if ram_mb is not None and ram_mb > 0:
                    lines.append("运行内存: %.1f GiB" % (ram_mb / 1024.0))
                lims = chip.get("core_limits")
                if lims:
                    groups = OrderedDict()
                    for _i, (_mn, _mx) in enumerate(lims):
                        groups.setdefault((int(_mn), int(_mx)), []).append(_i)
                    if len(groups) == 1:
                        (_mn, _mx), _idxs = next(iter(groups.items()))
                        freq_txt = "%d-%d MHz" % (_mn, _mx)
                    else:
                        parts = []
                        for (_mn, _mx), _idxs in groups.items():
                            if len(_idxs) == 1:
                                parts.append("核%d %d-%d" % (_idxs[0], _mn, _mx))
                            else:
                                parts.append("核%d-%d %d-%d" % (_idxs[0], _idxs[-1], _mn, _mx))
                        freq_txt = " · ".join(parts) + " MHz"
                    lines.append("频率: " + freq_txt)
                self.chip_var.set("\n".join(lines))
            cf = s.get("cpu_freq") or []
            if cf:
                n_cores = len(cf[0][1])
                cols = [[row[1][k] for row in cf] for k in range(n_cores)]
                _safe_set("CPU频率", lambda: self.cpu_chart.set_multi_data(
                    [row[0] for row in cf], cols, refresh))
            else:
                _safe_set("CPU频率", lambda: self.cpu_chart.set_multi_data([], [], refresh))
            self.cpu_chart.unavailable = platform == "ios" and not cf
            self.cpu_chart.hint = ("iOS 系统未提供各核实时频率" if platform == "ios" and not cf
                                   else None)
            limits = s.get("cpu_limits") or []
            if limits:
                n_cores = max(len(row[1]) for row in limits)
                _safe_set("CPU频率上限", lambda: self.cpu_limit_chart.set_multi_data(
                    [row[0] for row in limits],
                    [[row[1][k] if len(row[1]) > k else None for row in limits]
                     for k in range(n_cores)], refresh))
            else:
                _safe_set("CPU频率上限", lambda: self.cpu_limit_chart.set_multi_data(
                    [], [], refresh))
            self.cpu_limit_chart.hint = (
                "iOS 系统未提供各核实时频率上限" if platform == "ios" and not limits else
                "部分核心的调度上限不可读；硬件上限见设备信息"
                if limits and any(v is None for row in limits for v in row[1]) else
                None if limits else "系统未开放 scaling_max_freq；硬件最大频率见设备信息")
            self.cpu_limit_chart.unavailable = platform == "ios" and not limits
            if core_usage:
                n_cores = max(len(row[1]) for row in core_usage)
                _safe_set("CPU各核使用率", lambda: self.cpu_core_chart.set_multi_data(
                    [row[0] for row in core_usage],
                    [[row[1][k] if len(row[1]) > k else None for row in core_usage]
                     for k in range(n_cores)], refresh))
            else:
                _safe_set("CPU各核使用率", lambda: self.cpu_core_chart.set_multi_data(
                    [], [], refresh))
            _safe_set("CPU使用率", lambda: self.cpu_usage_chart.set_data(
                [r[0] for r in cu], [r[1] for r in cu], refresh))
            self.app_cpu_chart.hint = (None if ac else
                                       "等待 iOS 应用进程；启动后自动接入" if platform == "ios" else
                                       "等待应用进程；设备限制 /proc 时可能无法读取")
            _safe_set("应用CPU", lambda: self.app_cpu_chart.set_data(
                [r[0] for r in ac], [r[1] for r in ac], refresh))
            _safe_set("GPU频率", lambda: self.gpu_freq_chart.set_data(
                [r[0] for r in gf], [r[1] for r in gf], refresh))
            _safe_set("GPU使用率", lambda: self.gpu_usage_chart.set_data(
                [r[0] for r in gu], [r[1] for r in gu], refresh))
            self._refresh_gpu_counters(snap, platform, refresh, _safe_set)
            self._refresh_frame_metrics(snap, platform, refresh, _safe_set)
            polygons = s.get(POLYGON_RATE) or []
            show_rate = (polygons and not self.gpu_counter_charts[POLYGON_RATE].suppress_current
                         and (not snap.get("running") or
                              (not snap.get("paused") and POLYGON_RATE in self.hub.gpu_selection)))
            rate_label = "--"
            if show_rate:
                rate = polygons[-1][1]
                rate_label = "%.0f" % rate if rate < 1e4 else "%.2f M" % (rate / 1e6)
            self.aux_vars[POLYGON_RATE].set(rate_label)
            _safe_set("Network", lambda: self.network_chart.set_multi_data(
                [r[0] for r in network],
                [[r[i] if len(r) > i else None for r in network] for i in (1, 2)], refresh))
            self.network_chart.hint = (None if network else
                                       "等待目标应用进程网络统计" if platform == "ios" else
                                       "等待应用 UID 网络计数器；首次采样仅建立基线")
            ntemps = 4 if any(len(r) > 4 and r[4] is not None for r in thermal) else 3
            self.temp_chart.multi = list(THERMAL_LINES[:ntemps])
            _safe_set("设备温度", lambda: self.temp_chart.set_multi_data(
                [r[0] for r in thermal] if thermal else [r[0] for r in temp],
                [[r[i] if len(r) > i else None for r in thermal] for i in range(1, ntemps + 1)]
                if thermal else [[r[1] for r in temp], [], []], refresh))
            for key, chart, label in (
                    ("thermal_status", self.thermal_status_chart, "热状态"),
                    ("brightness", self.brightness_chart, "亮度"),
                    ("refresh_rate", self.refresh_chart, "刷新率"),
                    ("battery_level", self.battery_level_chart, "电量")):
                points = s.get(key) or []
                _safe_set(label, lambda ch=chart, pts=points: ch.set_data(
                    [row[0] for row in pts], [row[1] for row in pts], refresh))
            status = s.get("thermal_status") or []
            self.thermal_status_chart.hint = (
                "%d = %s（Android 热限制等级）" %
                (status[-1][1], THERMAL_STATUS_NAMES[status[-1][1]])
                if status and 0 <= status[-1][1] < len(THERMAL_STATUS_NAMES)
                else "系统未开放热状态")
            self.brightness_chart.hint = (None if s.get("brightness") else
                                          "无法读取屏幕实际亮度")
            self.refresh_chart.hint = (None if s.get("refresh_rate") else
                                       "无法读取当前屏幕模式")
            usage_columns = (1,) if platform == "ios" else [line[0] for line in MEMORY_USAGE_LINES]
            _safe_set("Memory Usage", lambda: self.memory_chart.set_multi_data(
                [r[0] for r in memory],
                [[r[i] if len(r) > i else None for r in memory]
                 for i in usage_columns], refresh))
            _safe_set("内存分类", lambda: self.memory_breakdown_chart.set_multi_data(
                [r[0] for r in memory],
                [[r[i] if len(r) > i else None for r in memory]
                 for i in (3, 9, 7, 8, 14, 15, 16, 17, 18, 19)], refresh))
            vss = [(r[0], r[6]) for r in memory if len(r) > 6 and r[6] is not None]
            _safe_set("应用VSS", lambda: self.vss_chart.set_data(
                [r[0] for r in vss], [r[1] for r in vss], refresh))
            def update_thread_chart():
                if thread_rows:
                    times, labels, columns = top_thread_series(thread_rows)
                    self.threads_chart.multi = [
                        (label, THREAD_CHART_COLORS[index])
                        for index, label in enumerate(labels)] or [("线程", THREAD_CHART_COLORS[0])]
                    self.threads_chart.hint = None if labels else "等待线程 CPU 活动"
                    self.threads_chart.set_multi_data(times, columns, refresh)
                elif legacy_ue:
                    self.threads_chart.multi = list(zip(
                        ("GameThread", "RenderThread", "RHIThread", "FAsyncLoading", "TaskGraph"),
                        THREAD_CHART_COLORS))
                    self.threads_chart.hint = "旧会话：仅包含 UE 线程"
                    self.threads_chart.set_multi_data(
                        [r[0] for r in legacy_ue],
                        [[r[i] if len(r) > i else None for r in legacy_ue]
                         for i in range(1, 6)], refresh)
                else:
                    self.threads_chart.multi = [("线程", THREAD_CHART_COLORS[0])]
                    self.threads_chart.hint = "等待目标进程线程数据"
                    self.threads_chart.set_multi_data([], [[]], refresh)
            _safe_set("应用线程", update_thread_chart)
            self.temp_chart.hint = None if thermal else (
                "iOS 当前未提供温度传感器数据" if platform == "ios" else
                "仅有旧会话电池温度" if temp else "等待设备温度传感器")
            memory_hint = ("目标应用进程未运行；启动后自动接入内存采集"
                           if snap.get("app_process_available") is False else
                           "等待 iOS 应用 physFootprint 数据"
                           if platform == "ios" else
                           "已找到进程，但 dumpsys meminfo 未返回 PSS"
                           if snap.get("app_memory_available") is False else
                           "等待应用内存数据")
            self.memory_chart.hint = None if memory else memory_hint
            self.memory_breakdown_chart.hint = (
                "iOS 当前未提供 Android PSS 内存分类" if platform == "ios" else
                None if memory else memory_hint)
            self.vss_chart.hint = (None if vss else
                                   "目标进程 VmSize 不可读" if memory else memory_hint)
            if not thread_rows and not legacy_ue:
                self.threads_chart.hint = (
                    "目标应用进程未运行；请进入游戏画面"
                    if snap.get("app_process_available") is False else
                    "已找到进程，但线程 CPU 数据不可读"
                    if snap.get("app_process_available") is True else
                    "等待目标进程线程数据")
            self.gpu_freq_chart.unavailable = (snap.get("gpu_freq_available") is False)
            self.gpu_usage_chart.unavailable = False
            self.gpu_usage_chart.hint = (None if gu else
                                         "等待 iOS Instruments GPU 数据" if platform == "ios" else
                                         "等待 GPU 忙碌度；设备空闲时计时窗口可能为 0")
            self.network_chart.unavailable = (snap.get("network_available") is False)
            if platform == "ios" and self.network_chart.unavailable and not network:
                self.network_chart.hint = "iOS 进程网络统计不可用"
            if platform == "android" and snap.get("running"):
                active = set(snap.get("required") or ())
                if "fps" not in active:
                    self.metric_vars["fps_now"].set("--")
                    if not s.get("fps") and not s.get("t"):
                        self.metric_vars["avg_fps"].set("--")
                        self.metric_vars["frames"].set("--")
                for label, keys in (("cpu_total", {"cpu_usage"}), ("gpu_usage", {"gpu_usage"}),
                                    ("app_rss", {"memory", "app_cpu", "thread_cpu"}),
                                    ("app_pss", {"memory", "memory_detail"}),
                                    ("thread_top_cpu", {"thread_cpu"}),
                                    ("cpu_temp", {"temperature"}), ("gpu_temp", {"temperature"}),
                                    ("battery_temp", {"temperature"}), ("power", {"power"}),
                                    ("current", {"current", "power"}),
                                    ("voltage", {"voltage", "current", "power"})):
                    if not active & keys:
                        self.aux_vars[label].set("--")
                if not active and not self.hub.gpu_selection and not snap.get("paused"):
                    self.status_var.set("已关闭全部采集 · 可在图表管理中启用")
            self._draw_timeline()
            if self._resume_device_id and not self._busy and time.time() >= self._reconnect_due:
                self._reconnect_due = time.time() + 10.0
                self._load_devices()
        except Exception as exc:  # noqa: BLE001
            self.error_var.set(str(exc))
            _log_ui_error("UI刷新", exc)
        self._poll_after = self.root.after(max(100, int(self._interval_seconds() * 1000)),
                                           self._refresh_snapshot)

    def _session_payload(self):
        # 生成全量会话，供自动保存和区间导出复用。
        snap = self.hub.snapshot(all_data=True)
        meta = dict(snap["meta"])
        meta.update({"device": self.hub.serial or meta.get("device"),
                     "pkg": self.hub.pkg or meta.get("pkg"),
                     "layer": self.hub.layer or meta.get("layer"),
                     "platform": getattr(self.hub, "platform", None) or
                                 meta.get("platform", "android"),
                     "source": meta.get("source", self.hub.source),
                     "interval": self.hub.interval, "window_s": self.hub.window_s,
                     "started_at": meta.get("started_at") or
                                   time.strftime("%Y-%m-%d %H:%M:%S"),
                     "refresh_ms": snap["meta"].get("refresh_ms")})
        s = snap["series"]
        renamed = {"t": "t_ms", "ft": "frame_ms", "fps_t": "fps_ts_ms"}
        series = {renamed.get(key, key): values for key, values in s.items()}
        for key, value in (("device_clock", snap["meta"].get("device_clock")),
                           ("chip", self.hub.chip_info),
                           ("gpu_available", self.hub.gpu_available),
                           ("gpu_freq_available", self.hub.gpu_freq_available),
                           ("gpu_usage_available", self.hub.gpu_usage_available),
                           ("gpu_counter_names", snap.get("gpu_counter_names")),
                           ("gpu_counter_note", snap.get("gpu_counter_note")),
                           ("gpu_counter_source", snap.get("gpu_counter_source")),
                           ("gpu_breaks", snap.get("gpu_breaks") or None),
                           ("sample_breaks", snap.get("sample_breaks") or None),
                           ("frame_column", snap.get("frame_column")),
                           ("kgsl_startup", snap.get("kgsl_startup") or None),
                           ("network_available", self.hub.network_available),
                           ("app_process_available", self.hub.app_process_available),
                           ("app_memory_available", self.hub.app_memory_available),
                           ("power_note", self.hub.power_note)):
            if value is not None:
                meta[key] = value
        series["annotations"] = [{"t": int(t), "text": text}
                                 for t, text in self.chart_tags]
        series["interval_marks"] = [dict(mark) for mark in self.interval_marks]
        return meta, series

    def _write_session(self, target):
        meta, series = self._session_payload()
        save_session(target, meta, series)
        return target

    def _autosave(self):
        # 停止/关闭时自动保存当前会话（默认开启，不弹对话框）。
        if not self.auto_save:
            return False
        try:
            meta, series = self._session_payload()
            if self.save_path and any(series.values()):
                save_session(self.save_path, meta, series)
                write_ui_log("已自动保存: %s" % self.save_path)
                return True
        except Exception as exc:  # noqa: BLE001
            write_ui_log("自动保存失败: %s" % exc)
            self.error_var.set("自动保存失败: %s" % exc)
        return False

    def _selected_session_payload(self):
        if self.selected_range is None:
            return None
        t0, t1 = self.selected_range
        meta, series = self._session_payload()
        meta, selected = select_session(meta, series, t0, t1)
        if not any(selected.values()):
            return None
        return meta, selected

    def _copy_selected_interval(self):
        payload = self._selected_session_payload()
        if payload is None:
            self.messagebox.showwarning("区间无数据", "选中区间没有采样点，请重新拖选。")
            return
        meta, selected = payload
        try:
            content = json.dumps({"version": 2, "meta": meta, "series": selected},
                                 ensure_ascii=False, indent=2)
            self._clipboard_write(content)
            self.status_var.set("已复制选中区间全部数据到剪切板（JSON）")
        except Exception as exc:  # noqa: BLE001
            self.messagebox.showerror("复制区间失败", str(exc))

    def _clipboard_write(self, content):
        copy_system_clipboard(content, self.root)

    def _save_selected_interval(self, output_format):
        payload = self._selected_session_payload()
        if payload is None:
            self.messagebox.showwarning("区间无数据", "选中区间没有采样点，请重新拖选。")
            return
        meta, selected = payload
        t0, t1 = self.selected_range
        suffix = "_%s_%s" % (int(t0), int(t1))
        stem = session_export_stem(self.save_path, self.hub.pkg, self.hub.layer)
        ext = ".json" if output_format == "json" else ".csv"
        target = self.filedialog.asksaveasfilename(
            title="保存选中区间", initialdir=self.data_dir,
            initialfile=stem + suffix + ext, defaultextension=ext,
            filetypes=(("FPS 会话", "*.json"),) if output_format == "json" else
                      (("CSV 文件", "*.csv"),))
        if not target:
            return
        try:
            if output_format == "json":
                save_session(target, meta, selected)
            else:
                replay = CollectorHub(meta["source"], meta["layer"], meta["pkg"],
                                      meta["interval"], meta["window_s"],
                                      self.adb, meta["device"], power=False)
                replay.replay_meta = meta
                replay.replay_series = selected
                with open(target, "w", encoding="utf-8-sig", newline="") as f:
                    f.write(export_csv(replay, selected.get("annotations", []),
                                       selected.get("interval_marks", [])))
            self.status_var.set("已保存选中区间: %s" % target)
        except Exception as exc:  # noqa: BLE001
            self.messagebox.showerror("保存区间失败", str(exc))

    def _pick_data_dir(self):
        chosen = self.filedialog.askdirectory(title="选择数据保留目录", initialdir=self.data_dir)
        if chosen:
            self.data_dir = chosen
            self.data_dir_var.set(self._short_data_dir())
            self._save_cfg()

    def _open_data_dir(self):
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            os.startfile(self.data_dir)
        except OSError as exc:
            self.error_var.set("打开目录失败: %s" % exc)

    def _export(self):
        stem = session_export_stem(self.save_path, self.hub.pkg, self.hub.layer)
        target = self.filedialog.asksaveasfilename(
            title="导出会话 CSV", defaultextension=".csv",
            filetypes=(("CSV 文件", "*.csv"), ("所有文件", "*.*")),
            initialdir=self.data_dir, initialfile=stem + ".csv")
        if not target:
            return
        try:
            with open(target, "w", encoding="utf-8-sig", newline="") as f:
                f.write(export_csv(self.hub, self.chart_tags, self.interval_marks))
            self.status_var.set("已导出: %s" % target)
        except Exception as exc:  # noqa: BLE001
            self.messagebox.showerror("导出失败", str(exc))

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._poll_after:
            try:
                self.root.after_cancel(self._poll_after)
            except Exception:
                pass
        was_running = self.hub.running
        self.hub.stop()
        if was_running:
            self._finish_open_interval(time.time() * 1000)
        if self.hub.replay_series is None:
            self._autosave()
        self.hub._join_gpu_counters()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def launch_native_ui(hub, adb, save_path=None, initial_start=False, source_mode=None,
                     initial_interval=None, ios_tool=None):
    """Start the standalone desktop window; no local HTTP server or browser."""
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, simpledialog, ttk
    except ImportError as exc:
        raise ToolError("当前 Python 未安装 Tkinter，无法启动原生 UI: %s" % exc)
    app = NativeFPSApp(hub, adb, tk, ttk, filedialog, messagebox,
                       simpledialog=simpledialog,
                       save_path=save_path, initial_start=initial_start,
                       source_mode=source_mode, initial_interval=initial_interval,
                       ios_tool=ios_tool)
    app.run()


# ---------------------------------------------------------------- Legacy web UI (kept for backwards-compatible source references)

UI_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>MobilePerfMonitor</title>
<style>
  * { box-sizing: border-box; }
  body { margin: 0; background: #17181a; color: #e5e6eb; font-family: -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif; font-size: 14px; }
  .wrap { max-width: 1100px; margin: 0 auto; padding: 14px; }
  .head { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; margin-bottom: 12px; }
  .head h1 { font-size: 18px; margin: 0; }
  .tag { font-size: 12px; color: #a9aeb8; background: #23262b; border-radius: 4px; padding: 3px 8px; }
  .dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 5px; }
  .dot.on { background: #00b42a; } .dot.off { background: #f53f3f; } .dot.pause { background: #ff7d00; }
  .cards { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }
  .card { background: #1f2329; border: 1px solid #2e3239; border-radius: 8px; padding: 8px 12px; min-width: 86px; flex: 1 1 86px; }
  .card .k { font-size: 12px; color: #a9aeb8; }
  .card .v { font-size: 18px; font-weight: 600; margin-top: 2px; }
  .card.sel { border-color: #00b42a; }
  .panel { background: #1f2329; border: 1px solid #2e3239; border-radius: 8px; padding: 8px 10px 4px; margin-bottom: 12px; }
  .panel h2 { font-size: 13px; color: #a9aeb8; margin: 0 0 4px; font-weight: 500; }
  .chart { width: 100%; }
  .ctrl { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; padding: 10px 0; }
  .ctrl label { color: #a9aeb8; font-size: 13px; }
  .ctrl select, .ctrl button, .ctrl input { background: #23262b; color: #e5e6eb; border: 1px solid #3a3f47; border-radius: 6px; padding: 6px 10px; font-size: 13px; cursor: pointer; }
  .ctrl button:hover { background: #2e3239; }
  .err { color: #f53f3f; font-size: 13px; }
</style>
<body>
<div class="wrap">
  <div class="head">
    <h1>MobilePerfMonitor</h1>
    <span class="tag" id="tagSource">-</span>
    <span class="tag" id="tagLayer">-</span>
    <span class="tag" id="tagWindow">-</span>
    <span class="tag"><span class="dot on" id="statusDot"></span><span id="statusText">连接中</span></span>
  </div>

  <div class="ctrl">
    <label>设备</label>
    <select id="selDevice" style="max-width:210px;"><option value="">-- 选择设备 --</option></select>
    <label>应用</label>
    <input id="inPkg" list="pkgList" placeholder="包名（回车加载图层）" style="width:230px;">
    <datalist id="pkgList"></datalist>
    <label>数据源</label>
    <select id="selSource">
      <option value="timestats">timestats(release推荐)</option>
      <option value="latency">latency(逐帧曲线)</option>
      <option value="gfxinfo">gfxinfo(掉帧归因)</option>
    </select>
    <label>图层</label>
    <select id="selLayer" style="max-width:250px;"><option value="">-- 自动匹配 --</option></select>
    <button id="btnStart">开始采集</button>
    <button id="btnStop">停止</button>
  </div>

  <div class="cards">
    <div class="card"><div class="k">Avg FPS</div><div class="v" id="cAvg">-</div></div>
    <div class="card"><div class="k">P95 帧间隔</div><div class="v" id="cP95">-</div></div>
    <div class="card"><div class="k">P99 帧间隔</div><div class="v" id="cP99">-</div></div>
    <div class="card"><div class="k">Jank（估算）</div><div class="v" id="cJank">-</div></div>
    <div class="card"><div class="k">BigJank（估算）</div><div class="v" id="cBig">-</div></div>
    <div class="card"><div class="k">Drop</div><div class="v" id="cDrop">-</div></div>
    <div class="card"><div class="k">总帧数</div><div class="v" id="cFrames">-</div></div>
    <div class="card"><div class="k">时长</div><div class="v" id="cTime">-</div></div>
    <div class="card sel"><div class="k">选中区间(拖选)</div><div class="v" id="cSel" style="font-size:13px;">未选择</div></div>
  </div>

  <div class="panel"><h2>FPS（逐帧模式标记完整秒起点，聚合模式标记采样终点）</h2><div id="fpsChart" class="chart" style="height:240px;"></div></div>
  <div class="panel"><h2>FrameTime（ms）· MPM 卡顿估算还需超过前三帧均值的两倍，命中后重建基线</h2><div id="ftChart" class="chart" style="height:200px;"></div></div>
  <div class="panel"><h2>功耗 / 电流（mW 与 mA，来自系统电池节点）</h2><div id="pwChart" class="chart" style="height:220px;"></div></div>

  <div class="ctrl">
    <label>刷新间隔</label>
    <select id="intervalSel"><option value="500">0.5s</option><option value="1000" selected>1s</option><option value="2000">2s</option><option value="5000">5s</option></select>
    <button id="btnPause">暂停刷新</button>
    <button id="btnSave">保存数据</button>
    <button id="btnExport">导出 CSV</button>
    <label><input type="checkbox" id="chkFull">显示全部数据</label>
    <span class="err" id="errMsg"></span>
  </div>
</div>
<script src="/echarts.min.js"></script>
<script>
(function () {
  var all = { t: [], ft: [], fpsT: [], fps: [], pw: [] };
  var intervalMs = 1000, paused = false, fullView = false;
  var selectionId = 0, originMs = 0;
  var fpsChart = echarts.init(document.getElementById('fpsChart'));
  var ftChart = echarts.init(document.getElementById('ftChart'));
  var pwChart = echarts.init(document.getElementById('pwChart'));
  window.addEventListener('resize', function () { fpsChart.resize(); ftChart.resize(); pwChart.resize(); });

  function metric(x, unit) { return x == null ? '--' : x + (unit || ''); }

  function baseOpt(title, yName) {
    return {
      backgroundColor: 'transparent',
      tooltip: { trigger: 'axis', confine: true },
      grid: { left: 50, right: 20, top: 30, bottom: 30 },
      xAxis: { type: 'time', axisLine: { lineStyle: { color: '#3a3f47' } }, axisLabel: { color: '#a9aeb8' } },
      yAxis: { type: 'value', name: yName, nameTextStyle: { color: '#a9aeb8' }, splitLine: { lineStyle: { color: '#26292e' } }, axisLabel: { color: '#a9aeb8' } },
      animation: false
    };
  }

  function buildFpsOpt(t, v, src) {
    var o = baseOpt('FPS', 'FPS');
    if (src === 'latency') o.tooltip.formatter = function (items) {
      var point = items[0] && items[0].value;
      if (!point || point[1] == null) return '无完整窗口';
      var start = (point[0] - originMs) / 1000;
      return '[' + start.toFixed(3) + ', ' + (start + 1).toFixed(3) + ') s · ' + point[1] + ' FPS';
    };
    var data = [];
    v.forEach(function (x, i) {
      if (i && src === 'latency' && t[i] - t[i-1] > 1000) data.push([t[i-1] + 1000, null]);
      data.push([t[i], x]);
    });
    o.series = [{ name: 'FPS', type: 'line', showSymbol: false, smooth: false,
      data: data,
      lineStyle: { color: '#00d27a', width: 2 }, areaStyle: { color: 'rgba(0,210,122,0.15)' } }];
    o.series[0].markLine = {
      silent: true, symbol: 'none',
      data: [{ yAxis: 60, lineStyle: { color: 'rgba(245,63,63,0.5)', type: 'dashed' }, label: { color: '#f53f3f', formatter: '60' } },
             { yAxis: 120, lineStyle: { color: 'rgba(255,125,0,0.4)', type: 'dashed' }, label: { color: '#ff7d00', formatter: '120' } }]
    };
    // 鼠标拖选区间统计（PerfDog 风格）：配置随每次 setOption 下发，避免被 notMerge 清除
    o.brush = {
      toolbox: ['rect', 'keep', 'clear'],
      xAxisIndex: 0,
      brushType: 'rect',
      throttleType: 'debounce', throttleDelay: 300,
      inBrush: { colorAlpha: 0.1, color: '#00b42a' },
      outOfBrush: { colorAlpha: 0.4 }
    };
    o.toolbox = { feature: { brush: { type: ['rect', 'clear'] }, saveAsImage: {} }, right: 10, iconStyle: { borderColor: '#a9aeb8' } };
    return o;
  }

  function buildFtOpt(t, v) {
    var o = baseOpt('FrameTime', 'ms');
    o.series = [{ name: 'FrameTime', type: 'line', showSymbol: false,
      data: v.map(function (x, i) { return [t[i], x]; }),
      lineStyle: { color: '#4e8cff', width: 1.5 } }];
    o.series[0].markLine = {
      silent: true, symbol: 'none',
      data: [
        { yAxis: 2000/24, lineStyle: { color: '#ff7d00', type: 'dashed' }, label: { formatter: '83.33' } },
        { yAxis: 125, lineStyle: { color: '#f53f3f', type: 'dashed' }, label: { formatter: '125' } }
      ]
    };
    return o;
  }

  function buildPwOpt(t, mw, cur, cap) {
    var o = baseOpt('Power', 'mW');
    o.series = [
      { name: '功耗(mW)', type: 'line', showSymbol: false,
        data: mw.map(function (x, i) { return [t[i], x]; }),
        lineStyle: { color: '#ff7d00', width: 2 } },
      { name: '电流(mA)', type: 'line', showSymbol: false,
        data: cur.map(function (x, i) { return [t[i], x / 1000]; }),
        yAxisIndex: 1, lineStyle: { color: '#4e8cff', width: 1.5 } }
    ];
    o.yAxis = [o.yAxis, { type: 'value', name: 'mA', splitLine: { show: false }, axisLabel: { color: '#a9aeb8' }, nameTextStyle: { color: '#a9aeb8' } }];
    return o;
  }

  function render() {
    var d = all;
    fpsChart.setOption(buildFpsOpt(d.fps_t, d.fps, currentSource));
    if (d.ft.length) {
      document.getElementById('ftChart').style.display = '';
      ftChart.setOption(buildFtOpt(d.t, d.ft));
    } else {
      document.getElementById('ftChart').style.display = 'none';
    }
    if (d.power.length) {
      document.getElementById('pwChart').style.display = '';
      pwChart.setOption(buildPwOpt(
        d.power.map(function (p) { return p[0]; }),   // t
        d.power.map(function (p) { return p[3]; }),   // mW
        d.power.map(function (p) { return p[1]; }),   // current(uA)
        d.power.map(function (p) { return p[4]; }))); // capacity
    } else {
      document.getElementById('pwChart').style.display = 'none';
    }
  }

  var currentSource = 'latency';
  function fetchData() {
    fetch('/api/data' + (fullView ? '?all=1' : '')).then(function (r) { return r.json(); }).then(function (d) {
      currentSource = d.meta.source || d.source;
      originMs = d.t0;
      document.getElementById('tagSource').textContent = '源: ' + d.source;
      document.getElementById('tagLayer').textContent = '图层: ' + (d.meta.layer || d.meta.pkg || '-');
      document.getElementById('tagWindow').textContent = '窗口: ' + (d.meta.window_s || '-') + 's';
      document.getElementById('cAvg').textContent = metric(d.stats.avg_fps);
      document.getElementById('cP95').textContent = metric(d.stats.p95_frame_ms, 'ms');
      document.getElementById('cP99').textContent = metric(d.stats.p99_frame_ms, 'ms');
      document.getElementById('cJank').textContent = metric(d.stats.jank);
      document.getElementById('cBig').textContent = metric(d.stats.big_jank);
      document.getElementById('cDrop').textContent = metric(d.stats.drop);
      document.getElementById('cFrames').textContent = d.stats.frames_known === false ? '--' : d.stats.frames;
      document.getElementById('cTime').textContent = d.elapsed_s + 's';
      var dot = document.getElementById('statusDot');
      dot.className = 'dot ' + (d.running ? (d.paused ? 'pause' : 'on') : 'off');
      document.getElementById('statusText').textContent = d.error ? ('错误: ' + d.error) : (d.source === 'replay' ? '回放' : (d.running ? '采集中' : '已停止'));
      document.getElementById('errMsg').textContent = d.error || '';
      all = d.series;
      render();
    }).catch(function (e) {
      document.getElementById('statusText').textContent = '数据渲染错误: ' + (e && e.stack || e);
    });
  }

  document.getElementById('intervalSel').addEventListener('change', function (e) {
    intervalMs = parseInt(e.target.value, 10);
    if (!paused) { clearInterval(timer); timer = setInterval(fetchData, intervalMs); }
  });
  document.getElementById('btnPause').addEventListener('click', function () {
    paused = !paused;
    this.textContent = paused ? '继续刷新' : '暂停刷新';
    if (paused) clearInterval(timer); else timer = setInterval(fetchData, intervalMs);
  });
  document.getElementById('btnSave').addEventListener('click', function () {
    fetch('/api/save', { method: 'POST' }).then(function (r) { return r.json(); }).then(function (d) {
      alert(d.ok ? '已保存: ' + d.path : '保存失败: ' + d.error);
    });
  });
  document.getElementById('btnExport').addEventListener('click', function () {
    window.open('/api/export');
  });
  document.getElementById('chkFull').addEventListener('change', function (e) {
    fullView = e.target.checked;
    if (fullView) { fpsChart.clear(); ftChart.clear(); pwChart.clear(); }
    fetchData();
  });

  // 鼠标拖选区间统计（PerfDog 风格）：brush 配置随 buildFpsOpt 下发，此处只挂事件
  fpsChart.on('brushSelected', function (e) {
    var id = ++selectionId, box = document.getElementById('cSel');
    var areas = (e.batch && e.batch[0] && e.batch[0].areas) || e.areas;
    var r = areas && areas.length && areas[0].coordRange;
    if (!r) { box.textContent = '未选择'; return; }
    var x = Array.isArray(r[0]) ? r[0] : r;
    var t0 = Math.min(x[0], x[1]), t1 = Math.max(x[0], x[1]);
    fetch('/api/selection?start=' + t0 + '&end=' + t1)
      .then(function (res) { if (!res.ok) throw Error(); return res.json(); })
      .then(function (s) {
        if (id !== selectionId) return;
        var shares = s.fps_shares || [];
        box.textContent = '[' + ((t0 - originMs) / 1000).toFixed(3) + ', ' +
          ((t1 - originMs) / 1000).toFixed(3) + ') s | 帧' +
          (s.frames_known === false ? '--' : s.frames) + ' | Avg ' + metric(s.avg_fps) +
          ' | FPS≥18 ' + metric(shares[0], '%') + ' | FPS≥25 ' + metric(shares[1], '%') +
          ' | P95 ' + metric(s.p95_frame_ms, 'ms') + ' | P99 ' + metric(s.p99_frame_ms, 'ms') +
          ' | 估算 Jank ' + metric(s.jank) + ' | BigJank ' + metric(s.big_jank) +
          ' | Drop ' + metric(s.drop);
      }).catch(function () { if (id === selectionId) box.textContent = '区间统计不可用'; });
  });

  // ---- 设备/应用/数据源选择与配置记忆 ----
  function qs(o) { return Object.keys(o).map(function (k) { return k + '=' + encodeURIComponent(o[k] || ''); }).join('&'); }
  var cfg = {};
  function saveCfg() { fetch('/api/config', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(cfg) }); }
  function loadLayers() {
    var serial = document.getElementById('selDevice').value, pkg = document.getElementById('inPkg').value.trim();
    if (!serial || !pkg) return;
    fetch('/api/layers?' + qs({ serial: serial, pkg: pkg })).then(function (r) { return r.json(); }).then(function (layers) {
      var sel = document.getElementById('selLayer');
      sel.innerHTML = '<option value="">-- 自动匹配 --</option>' + layers.map(function (l) { return '<option value="' + l + '">' + l + '</option>'; }).join('');
      if (cfg.layer && layers.indexOf(cfg.layer) >= 0) sel.value = cfg.layer;
    }).catch(function () {});
  }
  function loadPackages() {
    var serial = document.getElementById('selDevice').value;
    if (!serial) return;
    fetch('/api/packages?' + qs({ serial: serial })).then(function (r) { return r.json(); }).then(function (pkgs) {
      var dl = document.getElementById('pkgList');
      dl.innerHTML = pkgs.map(function (p) { return '<option value="' + p + '">'; }).join('');
      if (cfg.pkg && pkgs.indexOf(cfg.pkg) >= 0) { document.getElementById('inPkg').value = cfg.pkg; loadLayers(); }
    }).catch(function () {});
  }
  function initControls() {
    fetch('/api/config').then(function (r) { return r.json(); }).then(function (c) {
      cfg = c || {};
      document.getElementById('selSource').value = cfg.source || 'timestats';
      document.getElementById('intervalSel').value = String((cfg.interval || 1) * 1000);
      intervalMs = parseInt(document.getElementById('intervalSel').value, 10);
      return fetch('/api/devices').then(function (r) { return r.json(); });
    }).then(function (devs) {
      var sel = document.getElementById('selDevice');
      sel.innerHTML = '<option value="">-- 选择设备 --</option>' + devs.map(function (d) { return '<option value="' + d + '">' + d + '</option>'; }).join('');
      if (cfg.serial && devs.indexOf(cfg.serial) >= 0) { sel.value = cfg.serial; loadPackages(); }
    }).catch(function () {});
  }
  document.getElementById('selDevice').addEventListener('change', function () { cfg.serial = this.value; saveCfg(); loadPackages(); });
  document.getElementById('inPkg').addEventListener('change', function () { cfg.pkg = this.value.trim(); saveCfg(); loadLayers(); });
  document.getElementById('selLayer').addEventListener('change', function () { cfg.layer = this.value; saveCfg(); });
  document.getElementById('selSource').addEventListener('change', function () { cfg.source = this.value; saveCfg(); });
  document.getElementById('btnStart').addEventListener('click', function () {
    var body = { serial: document.getElementById('selDevice').value, pkg: document.getElementById('inPkg').value.trim(),
                 layer: document.getElementById('selLayer').value, source: document.getElementById('selSource').value,
                 interval: intervalMs / 1000 };
    if (!body.serial) { alert('请先选择设备（需连接 USB 调试的 Android 设备）'); return; }
    fetch('/api/start', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      .then(function (r) { return r.json(); }).then(function (d) {
        if (d.ok) { cfg.serial = body.serial; cfg.pkg = body.pkg; cfg.layer = body.layer; cfg.source = body.source; cfg.interval = body.interval; saveCfg(); fetchData(); }
        else alert('启动失败: ' + (d.error || 'unknown'));
      }).catch(function (e) { alert('启动失败: ' + e); });
  });
  document.getElementById('btnStop').addEventListener('click', function () {
    fetch('/api/stop', { method: 'POST' }).then(function () { fetchData(); });
  });

  var timer = setInterval(fetchData, intervalMs);
  fetchData();
  initControls();
})();
</script>
"""


# ---------------------------------------------------------------- 采集流程

def presentation_report(segments, column=1):
    times, durations, breaks = [], [], []
    # Subtract while still in integer nanoseconds so epoch-size values do
    # not move an endpoint to the other side of a second boundary.
    origin = next((segment[1] for segment in segments if len(segment) >= 2), 0)
    for segment in segments:
        if len(segment) < 2:
            continue
        if times:
            breaks.append((segment[1] - origin) / 1e6)
        times.extend((t - origin) / 1e6 for t in segment[1:])
        durations.extend(frame_times_ms_from_presents(segment))
    meta = {"frame_column": column, "sample_breaks": {"fps": breaks}}
    return frame_report({"t": times, "ft": durations}, meta, 0)


def collect_latency(adb, serial, layer, duration, interval, out_path):
    """Poll the history ring. The first read is a baseline, never part of the result."""
    interval = min(normalize_sample_interval(interval), 1.0)
    print("采集图层: %s" % layer)
    print("目标时长: %ss, 采样间隔: %ss" % (duration, interval))
    period, rows = fetch_latency(adb, serial, layer)
    refresh_ms = (period / 1e6) if period else REFRESH_MS_DEFAULT
    column = 1 if present_times(rows, 1) or not present_times(rows, 2) else 2
    segments = [present_times(rows, column)[-1:]]
    print("时间\t\t最近完整秒 [起,止)\tFPS")
    deadline = time.monotonic()
    end = deadline + duration
    printed = 0
    while deadline < end:
        deadline = min(end, deadline + interval)
        time.sleep(max(0, deadline - time.monotonic()))
        _, rows = fetch_latency(adb, serial, layer)
        pts = present_times(rows, column)
        if not pts:
            continue
        segment = segments[-1]
        if segment and segment[-1] in pts:
            segment.extend(pts[bisect_right(pts, segment[-1]):])
        elif not segment or pts[-1] > segment[-1]:
            # A missing predecessor is unobserved time, even if the new ring
            # contains many valid internal pairs.
            segments.append(pts)
        report = presentation_report(segments, column)
        for t, fps in zip(report["fps_t"][printed:], report["fps"][printed:]):
            start = t / 1000
            print("%s\t[%g, %g)\t%g" % (time.strftime("%H:%M:%S"), start, start + 1, fps))
        printed = len(report["fps"])
    stats = presentation_report(segments, column)["stats"]
    print("\n===== %s汇总 =====" % ("上屏时间" if column == 1 else "帧就绪时间"))
    print_stats(stats)
    if out_path:
        write_segments(out_path, segments, refresh_ms, column)
        print("CSV 已保存: %s" % out_path)
    return stats


def collect_timestats(adb, serial, pkg, duration):
    """timestats 模式：enable → 采集时长 → dump → disable。官方 release 游戏 FPS 路径。"""
    layer = None
    if pkg:
        try:
            layer, _ = pick_layer(adb, serial, pkg)
            print("目标图层(按包名匹配): %s" % layer)
        except ToolError as e:
            print("提示: %s" % e)
    print("启用 timestats 并清空历史…")
    timestats(adb, serial, "-clear", "-enable")
    try:
        print("开始采集 %s 秒，请操作目标应用…" % duration)
        time.sleep(duration)
        out = timestats(adb, serial, "-dump")
    finally:
        timestats(adb, serial, "-disable")
        print("已禁用 timestats。")

    layers = parse_timestats(out)
    if not layers:
        print("未解析到图层统计（可能系统版本较低或采集期间无渲染）。原始输出前 60 行：")
        print("\n".join(out.splitlines()[:60]))
        return None
    print("\n===== timestats 汇总 =====")
    keys = [k for k in layers if pkg and pkg in k] or list(layers.keys())
    for k in keys[:10]:
        d = layers[k]
        total = d["total"] or 0
        avg = d["avg_fps"]
        dropped = d["dropped"] or 0
        slow = d["slow50"]
        print("图层: %s" % k)
        print("  FramesTotal=%s  FramesDropped=%s  AverageFPS=%s  慢帧(≥%sms)=%s" %
              (total, dropped, ("%.2f" % avg) if avg is not None else "N/A",
               int(SLOW_FRAME_MS), slow))
        if d["histogram"]:
            bins = sorted(d["histogram"])
            low = sum(d["histogram"][b] for b in bins if b < 34)
            mid = sum(d["histogram"][b] for b in bins if 34 <= b < 50)
            high = sum(d["histogram"][b] for b in bins if b >= 50)
            print("  直方图: <34ms=%d  34~49ms=%d  ≥50ms=%d" % (low, mid, high))
    return layers


def collect_gfxinfo(adb, serial, pkg, duration, out_path):
    """gfxinfo 模式：framestats 逐帧阶段时间戳（API 23+；非 debuggable 可能受限）。"""
    print("采集 gfxinfo framestats（%s）…" % pkg)
    rows0 = parse_gfxinfo_framestats(fetch_gfxinfo_framestats(adb, serial, pkg))
    time.sleep(duration)
    rows1 = parse_gfxinfo_framestats(fetch_gfxinfo_framestats(adb, serial, pkg))
    before = sorted({r[13] for r in rows0 if r[13] > 0})
    after = sorted({r[13] for r in rows1 if r[13] > 0})
    if before:
        after = [t for t in after if t >= before[-1]]
    if len(after) < 2:
        print("framestats 无有效的新增帧间隔。")
        return None
    stats = presentation_report([after])["stats"]
    print("\n===== gfxinfo 帧完成时间估算，非上屏时间 =====")
    print_stats(stats)
    if out_path:
        with open(out_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["frame_completed_ns", "frame_ms"])
            w.writerows(zip(after[1:], frame_times_ms_from_presents(after)))
        print("CSV 已保存: %s" % out_path)
    return stats


def metric_text(value, suffix=""):
    return "--" if value is None else str(value) + suffix


def print_stats(s):
    frames = str(s["frames"]) if s.get("frames_known", True) else "未知"
    print("  总帧数 %s    有效时长 %.2fs" % (frames, s["duration_s"]))
    print("  Avg FPS %s    P95 %s    P99 %s    最大 %s" %
          (metric_text(s["avg_fps"]), metric_text(s["p95_frame_ms"], "ms"),
           metric_text(s["p99_frame_ms"], "ms"), metric_text(s["max_frame_ms"], "ms")))
    if s.get("jank") is not None:
        print("  Jank %d    BigJank %d    Drop %s    估算 %s（前三帧均值×2，命中后重建基线）" %
              (s["jank"], s["big_jank"], metric_text(s["drop"]), s["jank_method"]))
    else:
        print("  Jank / BigJank 不可用，缺少有序逐帧间隔")
    if s["slow50"] is not None:
        print("  慢帧(≥%sms) %d (%.2f%%)" % (SLOW_FRAME_MS, s["slow50"], s["slow50_pct"]))
    if s.get("histogram_approximate") and s.get("p95_frame_ms") is not None:
        print("  帧耗时与慢帧数按毫秒直方图估算。")


def write_segments(out_path, segments, refresh_ms, column):
    with open(out_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["present_time_ns", "frame_time_ms", "refresh_ms", "frame_column", "frame_break"])
        started = False
        for presents in segments:
            if len(presents) < 2:
                continue
            w.writerow([presents[0], "", refresh_ms, column, ""])
            for i, ms in enumerate(frame_times_ms_from_presents(presents)):
                w.writerow([presents[i + 1], ms, refresh_ms, column, int(started and i == 0)])
            started = True


def write_csv(out_path, presents, refresh_ms=REFRESH_MS_DEFAULT):
    write_segments(out_path, [presents], refresh_ms, 1)


# ---------------------------------------------------------------- 诊断

def diag(adb, serial, pkg):
    print("== 环境 ==")
    try:
        dev = resolve_serial(adb, serial)
        print("设备: %s" % dev)
    except ToolError as e:
        print("! %s" % e)
        return
    serial = dev
    try:
        sdk = adb_shell(adb, serial, ["getprop", "ro.build.version.sdk"]).strip()
        rel = adb_shell(adb, serial, ["getprop", "ro.build.version.release"]).strip()
        print("Android SDK=%s (release %s)" % (sdk, rel))
    except ToolError as e:
        print("! 读取系统版本失败: %s" % e)
        sdk = "?"

    print("\n== 数据源可用性 ==")
    try:
        layers = list_layers(adb, serial)
        print("SurfaceFlinger --list : 可用 (%d 个图层)" % len(layers))
    except ToolError as e:
        layers = []
        print("SurfaceFlinger --list : 失败 - %s" % e)

    try:
        out = timestats(adb, serial, "-dump")
        print("timestats : 可用（Android 10+，release 包推荐路径）")
    except ToolError as e:
        print("timestats : 不可用 - %s（系统版本 < Android 10 时正常）" % e)

    if pkg:
        try:
            layer, hits = pick_layer(adb, serial, pkg)
            print("\n目标图层: %s" % layer)
        except ToolError as e:
            print("\n! 未匹配到图层: %s" % e)
            layer = None
        if layer:
            try:
                period, frames = fetch_latency(adb, serial, layer)
                pts = present_times(frames)
                nonzero = len(pts)
                print("latency  : 命令可用；非零 present 时间戳 %d 个%s" %
                      (nonzero, "" if nonzero else "（可能受系统对非 debuggable 应用的限制，数据为 0）"))
            except ToolError as e:
                print("latency  : 失败 - %s" % e)
            try:
                rows = parse_gfxinfo_framestats(fetch_gfxinfo_framestats(adb, serial, pkg))
                usable = any(r[13] > 0 for r in rows)
                print("gfxinfo  : framestats 行 %d 条；FrameCompleted 非零=%s%s" %
                      (len(rows), usable,
                       "" if usable else "（非 debuggable 应用在部分系统上被限制）"))
            except ToolError as e:
                print("gfxinfo  : 失败 - %s" % e)
    print("\n== CPU / GPU / 电池 ==")
    info = {}
    try:
        info = fetch_chip_info(adb, serial)
        freqs, _stat, _usage, _core_usage, _core_next = fetch_cpu_all(
            adb, serial, info.get("cores") or 8)
        print("CPU 频率: %s" % ("可读 %d 核" % sum(f is not None for f in freqs)
                                 if freqs else "不可读"))
        if pkg:
            print("应用 CPU: %s" % ("进程计数器可读" if fetch_app_cpu_ticks(adb, serial, pkg)
                                     else "应用未运行或 /proc 无权限"))
    except ToolError as e:
        print("CPU: 不可读 - %s" % e)
    gpu_type = info.get("gpu") or "未知"
    print("GPU 型号/路径: %s / %s" %
          (gpu_type, "Mali devfreq" if "mali" in gpu_type.lower() else "Adreno KGSL"))
    print("GPU 硬件计数器试读  %s" % gpu_counters.GpuCounters(adb, serial).diagnose())
    gf, gu = fetch_gpu(adb, serial, gpu_type)
    print("GPU 频率: %s" % ("%.1f MHz" % gf if gf is not None else "设备节点不可读"))
    print("GPU 忙碌度: %s" % ("%.1f%%" % gu if gu is not None else "设备节点不可读"))
    if pkg:
        _ticks, rss, threads, temp, app_thread_stats = fetch_app_metrics(adb, serial, pkg)
        print("应用 RSS 内存: %s" % ("%.1f MiB" % rss if rss is not None else "不可读"))
        mem = fetch_meminfo_summary(adb, serial, _ticks[0]) if _ticks else {}
        print("应用 PSS 内存: %s" % ("%.1f MiB" % mem["pss"] if "pss" in mem else "不可读"))
        print("线程 CPU 数据: %s" % (
            "可读取 %d 条" % len(app_thread_stats) if app_thread_stats else "不可读"))
        print("应用线程数: %s" % (threads if threads is not None else "不可读"))
        print("电池温度: %s" % ("%.1f °C" % temp if temp is not None else "不可读"))
        thermal = fetch_thermal(adb, serial)
        if "cpuss_0" in thermal:
            print("CPU (cpuss-0): %d °C" % thermal["cpuss_0"])
        print("CPU 最高温: %s" % ("%.1f °C" % thermal["cpu"] if "cpu" in thermal else "不可读"))
        print("GPU 温度: %s" % ("%.1f °C" % thermal["gpu"] if "gpu" in thermal else "不可读"))
        if _ticks:
            print("应用 VSS: %s" % ("%.1f MiB" % mem["vss"] if "vss" in mem else "不可读"))
    cur, vol, _cap, _prev, src, state = fetch_power(adb, serial)
    if src in ("sysfs", "battery-service"):
        print("电流: %+.2f mA" % (cur / 1000))
    if vol:
        print("电压: %.1f mV" % (vol / 1000))
    if src in ("sysfs", "battery-service") and vol:
        print("电池端功率: %.2f mW" % (abs(cur) * vol / 1e9))
    elif src == "dumpsys":
        print("电荷计可读，放电时可采集周期平均功耗")
    else:
        print("电池端功率不可用")
    if state and (state["plugged"] or state["status"] == 2):
        print("当前外接电源，电池端功率不代表整机用电")
    print("\n建议: 桌面 UI 可选 auto 自动探测逐帧 latency；无数据时使用 timestats。")


# ---------------------------------------------------------------- 自测

def selftest():
    from unittest.mock import patch

    # Windows 默认代码页可能是 GBK，同时验证有效中文和意外的非 UTF-8 字节。
    if not getattr(sys, "frozen", False):
        output = "SurfaceView[com.example/.Main] 测试层\n".encode("utf-8")
        child = ("import sys; sys.stdout.buffer.write(%r); "
                 "sys.stderr.buffer.write(b'bad\\xff')" % output)
        result = _run_adb([sys.executable, "-c", child], timeout=5)
        assert result.stdout == output.decode("utf-8") and result.stderr == "bad\ufffd"
    usb, wifi = "device1", "192.0.2.10:5555"
    mapping = {"USB": usb, "Wi-Fi": wifi}
    identities = {usb: usb, wifi: usb}
    assert match_device_label(mapping, identities, wifi, usb) == "Wi-Fi"
    assert match_device_label(mapping, identities, usb, usb) == "USB"
    assert match_device_label({"Wi-Fi": wifi}, identities, usb, usb) == "Wi-Fi"
    assert not match_device_label({"Wi-Fi": wifi}, {wifi: "device2"}, wifi, usb)
    assert adb_disconnected("adb: device '%s' not found" % wifi)
    assert adb_disconnected("adb: device offline")
    assert not adb_disconnected("Error: Activity not found")
    connected = subprocess.CompletedProcess([], 0, "already connected to " + wifi, "")
    with patch(__name__ + "._run_adb", return_value=connected), patch(
            __name__ + ".adb_device_id", side_effect=[ToolError("device offline"), usb]), patch(
            __name__ + ".time.sleep"):
        assert connect_adb_target("adb", wifi) == usb

    assert session_export_stem("C:/sessions/fps_com.pwrd.zx2_20261020.json",
                               "com.pwrd.zx2", "") == "com.pwrd.zx2_20261020"
    assert session_export_stem("C:/sessions/com.pwrd.zx2_20261021.json",
                               "com.pwrd.zx2", "") == "com.pwrd.zx2_20261021"
    assert parse_adb_mdns_services(
        "adb-one _adb-tls-connect._tcp. 192.168.3.31:40123\n"
        "adb-two _adb._tcp. 192.168.3.32:5555\n"
        "adb-pair _adb-tls-pairing._tcp. 192.168.3.33:4444\n") == [
            "192.168.3.31:40123", "192.168.3.32:5555"]
    device_sample = ("Thermal Status: 2\n"
                     "DisplayDeviceInfo{modeId 2, supportedModes [{id=1, width=1440, height=3200, fps=60.0}, "
                     "{id=2, width=1440, height=3200, fps=120.0}]}\n"
                     "mCachedBrightnessInfo.brightness=0.25\n"
                     "level: 82\nCPU0=1785600\n")
    status = parse_device_status_output(device_sample)
    assert status == {"thermal_status": 2, "brightness_pct": 25.0,
                      "refresh_hz": 120.0, "battery_level": 82,
                      "cpu_limits": [1785.6]}, status
    policy_status = parse_device_status_output(
        "CPU0=1600000\nCPU_POLICY0=1785600\nCPU_POLICY1=1785600\n")
    assert policy_status["cpu_limits"] == [1600.0, 1785.6], policy_status
    lat_sample = """16666666
1693000000000000000 1693000000016666666 1693000000016666666
1693000000000000000 1693000000033333332 1693000000033333332
1693000000000000000 1693000000050000000 1693000000050000000
1693000000000000000 1693000000016666666 1693000000016666666
1693000000000000000 1693000000083333332 1693000000083333332
"""
    period, frames = parse_latency(lat_sample)
    assert period == 16666666, period
    pts = present_times(frames)
    # 第 4 帧 present 与第 2 帧重复（重复显示帧），应被去重
    assert pts == [1693000000016666666, 1693000000033333332,
                   1693000000050000000, 1693000000083333332], pts
    assert present_times([(0, 0, 123), (0, 0, (1 << 63) - 1)]) == [123]
    parcel = ("Result: Parcel(\n"
              "  0x00000000: 00000000 00000000 00000001 000b8538 '............8...'\n"
              "  0x00000010: 00000000                            '....'\n)")
    assert parse_battery_property_parcel(parcel) == 755000
    times = frame_times_ms_from_presents(pts)
    assert abs(times[0] - 16.67) < 0.01, times
    gap_hub = CollectorHub("latency", "L", "com.x", 1.0, 60, "adb", "dev", power=False)
    gap_hub._sec_start = 1
    gap_hub._flush_fps_second(10_000_000)
    assert len(gap_hub.fps_points) <= 300

    ts_sample = """
LayerStats:
  Layer: SurfaceView[com.game.xxx/com.game.xxx.MainActivity]@0(BLAST)#123, 456
    FramesTotal: 274
    FramesDropped: 5
    averageFPS = 30.179
    presentToPresent histogram is as below:
      0ms=0 1ms=0 16ms=1 33ms=269 50ms=1 70ms=1 100ms=1 150ms=1
      300ms=0 1000ms=0
"""
    layers = parse_timestats(ts_sample)
    assert "SurfaceView[com.game.xxx/com.game.xxx.MainActivity]@0(BLAST)#123" in layers
    d = layers["SurfaceView[com.game.xxx/com.game.xxx.MainActivity]@0(BLAST)#123"]
    assert d["total"] == 274 and d["dropped"] == 5 and abs(d["avg_fps"] - 30.179) < 0.01
    assert d["histogram"][33] == 269 and d["histogram"][150] == 1
    assert d["slow50"] == 4, d["slow50"]   # 50/70/100/150ms 共 4 个桶 ≥ 50ms

    # ZUI / AOSP 10-11 style: layerName=... plus several histogram blocks;
    # only present2present must be counted (here 58 frames at 33/50ms).
    zui_sample = """
SurfaceFlinger TimeStats:
statsStart = 1790145816
statsEnd = 1790145818
totalFrames= 58
missedFrames= 20
clientCompositionFrames= 0
TimeStats for each layer is as below:
layerName = SurfaceView - com.pwrd.zx2/com.epicgames.ue4.GameActivity#0
packageName = com.pwrd.zx2
statsStart = 1790145816
statsEnd = 1790145818
totalFrames= 58
averageFPS = 25.163
present2present histogram is as below:
0ms=0 33ms=35 50ms=23
latch2present histogram is as below:
0ms=0 15ms=38 33ms=1
desired2present histogram is as below:
0ms=0 22ms=3 33ms=5
"""
    zl = parse_timestats(zui_sample)
    key = "SurfaceView - com.pwrd.zx2/com.epicgames.ue4.GameActivity#0"
    assert key in zl, list(zl)
    zd = zl[key]
    assert zd["total"] == 58 and zd["dropped"] in (None, 20) and abs(zd["avg_fps"] - 25.163) < 0.01  # ZUI layer block has no missedFrames
    assert zd["histogram"].get(33) == 35 and zd["histogram"].get(50) == 23, zd["histogram"]
    assert zd["slow50"] == 23, zd["slow50"]   # only 50ms bucket >= 50ms
    assert fps_threshold_shares([17, 18, 24, 25, 60]) == (80.0, 40.0)
    assert fps_threshold_shares([None, float("nan")]) is None
    summary = summarize_timestats([
        [1000, 60, 60.0, {16: 60}, 1.0],
        [2000, 30, 30.0, {33: 30}, 1.0]], fps_points=[60, 30])
    assert summary["frames"] == 90 and summary["avg_fps"] == 45.0, summary
    assert summary["p95_frame_ms"] == 33.0 and summary["jank"] is None, summary

    gf_sample = """Flags,IntendedVsync,Vsync,OldestInputEvent,NewestInputEvent,HandleInputStart,AnimationStart,PerformTraversalsStart,DrawStart,SyncQueued,SyncStart,IssueDrawCommandsStart,SwapBuffers,FrameCompleted,DequeueBufferDuration,QueueBufferDuration,GpuCompleted,DisplayPresentTime
0 1693000000000000000 1693000000000000000 0 0 1693000000000000000 1693000000000000000 1693000000000000000 1693000000000000000 1693000000000000000 1693000000000000000 1693000000000000000 1693000000000000000 1693000000016666666 1000000 2000000 1693000000016666666 1693000000016666666
0 1693000000000000000 1693000000016666666 0 0 1693000000016666666 1693000000016666666 1693000000016666666 1693000000016666666 1693000000016666666 1693000000016666666 1693000000016666666 1693000000016666666 1693000000033333332 1000000 2000000 1693000000033333332 1693000000033333332
"""
    rows = parse_gfxinfo_framestats(gf_sample)
    assert len(rows) == 2 and rows[0][13] == 1693000000016666666
    gtimes = gfxinfo_frame_times_ms(rows)
    assert abs(gtimes[0] - 16.67) < 0.01, gtimes

    s = summarize([16.7, 16.7, 16.7, 33.4, 16.7, 130.0], 0.1)
    assert s["jank"] == 1 and s["big_jank"] == 1 and s["slow50"] == 1, s
    # A baseline and a right-side witness are needed to verify a complete second.
    fp = fps_per_second([i * 16666667 for i in range(62)])
    assert fp == [60], fp

    # 功耗输出解析：三行依次为 current_now/voltage_now/capacity
    pw = parse_power_output("123456\n3900123\n87\n")
    assert pw == (123456, 3900123, 87), pw
    assert abs(123456 * 3900123 / 1e9 - 481.49) < 0.01  # ≈481.5 mW
    assert parse_power_output("Permission denied\n") is None
    pw2 = parse_power_output("-350000\n3900000\n")
    assert pw2[0] == -350000 and pw2[2] is None, pw2

    # CPU 使用率差分：第二次快照 idle+10、其余小增量 → 使用率约 36%
    st1 = [0, 0, 0, 0, 0, 0, 0, 0]
    st2 = [30, 0, 6, 60, 4, 0, 0, 0]
    total = sum(st2) - sum(st1)
    idle = (st2[3] + st2[4]) - (st1[3] + st1[4])
    assert total == 100 and idle == 64
    usage = (total - idle) * 100.0 / total
    assert 35 < usage < 37, usage

    gpu = parse_gpu_output(
        "/sys/class/kgsl/kgsl-3d0/gpubusy=59526 1003685\n")
    assert gpu == (None, 5.9), gpu  # 频率不可读，忙碌度仍可用
    gpu2 = parse_gpu_output(
        "/sys/class/kgsl/kgsl-3d0/gpuclk=587000000\n"
        "/sys/class/kgsl/kgsl-3d0/gpubusy=0 0\n")
    assert gpu2 == (587.0, None), gpu2  # 0/0 无有效计时窗口
    mali = parse_gpu_output(
        "/sys/class/devfreq/13000000.mali/cur_freq=650000000\n"
        "/sys/class/devfreq/13000000.mali/busy_time=35\n"
        "/sys/class/devfreq/13000000.mali/total_time=100\n", "mali")
    assert mali == (650.0, 35.0), mali
    assert parse_gpu_output("/sys/class/kgsl/kgsl-3d0/gpubusy=0 0\n") == (None, None)
    assert parse_gpu_output("/sys/class/kgsl/kgsl-3d0/gpu_busy_percentage=42.5%\n") == (None, 42.5)
    assert parse_gpu_output("/sys/class/devfreq/kgsl-gpu/busy_time=35\n"
                            "/sys/class/devfreq/kgsl-gpu/total_time=100\n") == (None, 35.0)
    assert network_rate_kib((1000, 1000, 2000), (2000, 2024, 3024)) == (1.0, 1.0)
    assert network_rate_kib((1000, 2024, 3024), (2000, 1000, 4000)) is None
    proc = "123 (test game) " + " ".join(["S"] + ["0"] * 10 + ["120", "30"])
    assert parse_proc_cpu_ticks(proc) == (123, 150)
    app_metrics = parse_app_metrics_output(
        "APP_STAT\n" + proc + "\nAPP_STATUS\nVmRSS:\t 1048576 kB\n"
        "Threads:\t155\nAPP_THREADS\n" + proc.replace("123 (test game)",
        "321 (GameThread)") + "\nBATTERY\n  temperature: 374\n")
    assert app_metrics == ((123, 150), 1024.0, 155, 37.4,
                           {321: ("GameThread", 150)}), app_metrics
    assert parse_app_metrics_output("APP_STATUS\nThreads:\t7\nBATTERY\n"
                                    "temperature: 9999\n") == (None, None, 7, None, {})
    assert parse_app_metrics_output("APP_PID\n321\nAPP_STAT\nPermission denied\n"
                                    "BATTERY\ntemperature: 370\n")[0] == (321, None)
    top_sample = ("TID USER PR NI VIRT RES SHR S[%CPU] %MEM TIME+ THREAD PROCESS\n"
                  "321 u0_a1 20 0 7.9G 149M 114M R 25.0 2.0 0:01.00 GameThread com.x\n")
    assert parse_top_threads(top_sample) == [[321, "GameThread", 25.0]]
    thread_cpu = calculate_thread_cpu(
        {321: ("UnityMain", 150), 322: ("UnityGfxDeviceW", 80),
         323: ("AudioThread", 20), 324: ("old", 10)},
        {321: ("UnityMain", 170), 322: ("UnityGfxDeviceW", 90),
         323: ("AudioThread", 25), 324: ("new", 20)}, 800, 8)
    assert thread_cpu == [[321, "UnityMain", 20.0],
                          [322, "UnityGfxDeviceW", 10.0],
                          [323, "AudioThread", 5.0]], thread_cpu
    times, labels, columns = top_thread_series([
        [1000, [[321, "UnityMain", 20.0], [322, "UnityGfxDeviceW", 10.0]]],
        [2000, [[321, "UnityMain", 25.0], [322, "UnityGfxDeviceW", 0.0]]]])
    assert times == [1000, 2000] and labels == ["UnityMain #321", "UnityGfxDeviceW #322"]
    assert columns == [[20.0, 25.0], [10.0, 0.0]], columns
    meminfo = parse_meminfo_summary(
        "App Summary\n Native Heap: 416952\n Graphics: 245208\n Objects\n"
        "TOTAL PSS: 1621878 TOTAL RSS: 1742756 TOTAL SWAP PSS: 198\n")
    assert meminfo == {"native": 407.2, "graphics": 239.5,
                       "pss": 1583.9, "rss": 1701.9, "swap_pss": 0.2}, meminfo
    detailed_mem = parse_meminfo_summary(
        "Gfx dev 6676 6676 0 0 6676\nEGL mtrack 30780 30780 0 0 30780\n"
        "GL mtrack 760 760 0 0 760\nUnknown 203 124 76 894 464\n"
        "App Summary\nNative Heap: 15144\nGraphics: 38216\n"
        "TOTAL PSS: 175168 TOTAL RSS: 227392 TOTAL SWAP PSS: 66945\n"
        "VmSize: 8400500 kB\n")
    assert detailed_mem["gfx"] == 6.5 and detailed_mem["gl"] == 30.8
    assert detailed_mem["unknown"] == 0.2
    assert detailed_mem["vss"] == 8203.6, detailed_mem
    perfdog_mem = parse_meminfo_summary(
        "Native Heap 15042 12096 2924 50962 15896\n"
        "Dalvik Heap 12432 6844 5348 384 14124\n"
        "Dalvik Other 2615 2064 192 629 3460\n"
        "Stack 812 612 200 1012 816\nAshmem 2 0 0 0 20\n"
        "Gfx dev 6680 6676 4 0 6684\nOther dev 9 0 8 0 296\n"
        "EGL mtrack 20460 20460 0 0 20460\n"
        "GL mtrack 660 660 0 0 660\nUnknown 624 364 256 474 884\n"
        "TOTAL 139828 53028 22992 54774 191324\n"
        "App Summary\nJava Heap: 13568 31396\nNative Heap: 12096 15896\n"
        "Graphics: 27800 27804\n"
        "TOTAL PSS: 139828 TOTAL RSS: 191324 TOTAL SWAP PSS: 54774\n"
        "VmSize: 8400500 kB\nMemAvailable: 3921700 kB\n")
    assert perfdog_mem["native"] == 14.7 and perfdog_mem["dalvik_heap"] == 12.1
    assert perfdog_mem["private_dirty"] == 51.8 and perfdog_mem["private_clean"] == 22.5
    assert perfdog_mem["java_heap"] == 13.2 and perfdog_mem["available_memory"] == 3829.8
    assert perfdog_mem["other_dev"] == 0.0 and "cursor" not in perfdog_mem
    thermal = parse_thermal_output(
        "thermal_zone27 cpu-1-0 33000\nthermal_zone28 cpu-1-1 34700\n"
        "thermal_zone36 gpuss-0 28200\nthermal_zone37 gpuss-1 28600\n"
        "thermal_zone80 battery 26600\nthermal_zone10 mmw2 -273000\n")
    assert thermal == {"cpu": 34.7, "gpu": 28.6, "battery": 26.6}, thermal
    info_rows = dict(device_info_rows({"soc": "taro", "cpu_info": "SM8450",
                                       "core_limits": [(307.2, 1785.6)] * 4 +
                                       [(633.6, 2496.0)] * 3 + [(806.4, 2995.2)],
                                       "ram_mb": 7168, "swap_mb": 6144}, None))
    assert "0-3: 307-1786 MHz" in info_rows["CPU Freq"]
    assert info_rows["GPU Freq"] == "不可读" and info_rows["Swap"] == "6144 MiB"

    # 会话保存/加载往返（含 CPU/GPU 系列）
    import tempfile
    meta = {"device": "test", "pkg": "com.x", "layer": "L", "source": "latency",
            "interval": 1.0, "window_s": 60, "started_at": "t",
            "chip": {"soc": "test", "cores": 8, "gpu": "G", "android": "9", "abi": "arm64"},
            "gpu_available": False}
    t_ms = [round(i * 16.67, 2) for i in range(61)]        # 60 个 16.7ms 间隔 ≈ 1s
    series = {"t_ms": t_ms, "frame_ms": [16.7] * 60,
              "fps_ts_ms": [t_ms[0]], "fps": [60],
              "power": [[t_ms[0], -350000, 3900000, 1365.0, 87,
                         "battery-current"]],
              "cpu_freq": [[t_ms[0], [1708.8, 1708.8, 1708.8, 1708.8,
                                       1708.8, 1708.8, 1747.2, 1747.2]]],
              "cpu_core_usage": [[t_ms[0], [10.0] * 8],
                                 [t_ms[-1], [20.0] * 8]],
              "cpu_usage": [[t_ms[0], 36.0]],
              "app_cpu": [[t_ms[0], 18.0]],
              "app_rss": [[t_ms[0], 1024.0], [t_ms[-1], 1030.0]],
              "app_threads": [[t_ms[0], 155], [t_ms[-1], 157]],
              "app_memory": [[t_ms[0], 1000.0, 1100.0, 400.0, 200.0, 1.0,
                              8000.0, 20.0, 5.0, 10.0, 300.0, 100.0, 4000.0,
                              30.0, 15.0, 5.0, 2.0, None, 1.0, 0.1],
                             [t_ms[-1], 1010.0, 1110.0, 405.0, 205.0, 2.0,
                              8010.0, 21.0, 6.0]],
              "ue_threads": [[t_ms[0], 20.0, 10.0, 5.0, 1.0, 2.0],
                             [t_ms[-1], 30.0, 15.0, 8.0, 2.0, 3.0]],
              "thread_cpu": [[t_ms[0], [[321, "UnityMain", 20.0]]],
                             [t_ms[-1], [[321, "UnityMain", 30.0],
                                           [322, "UnityGfxDeviceW", 15.0]]]],
              "battery_temp": [[t_ms[0], 37.4], [t_ms[-1], 37.6]],
              "thermal": [[t_ms[0], 37.4, 42.0, 39.0],
                          [t_ms[-1], 37.6, 43.0, 40.0]],
              "gpu_freq": [], "gpu_usage": [],
              "network": [[t_ms[0], 1.0, 2.0, 1024, 2048],
                          [t_ms[-1], 3.0, 4.0, 4096, 6144]]}
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
        tmp = f.name
    save_session(tmp, meta, series)
    m2, s2 = load_session(tmp)
    os.unlink(tmp)
    assert m2 == meta and s2 == series, (m2, s2)
    assert s2["cpu_freq"][0][1][7] == 1747.2 and s2["cpu_usage"][0][1] == 36.0

    # The packaged program must include both GPU inputs, without an SDK installation.
    with tempfile.TemporaryDirectory() as folder:
        stream_path = os.path.join(folder, "counters.jsonl")
        feed = gpu_feed.LiveCounters(stream_path, "test")
        values = {key: i for i, key in enumerate(gpu_counters.METRICS)}
        with gpu_feed.Writer(stream_path, "test") as writer:
            writer.write(values)
        with open(stream_path, "rb") as source:
            assert feed._read(source.readline(), time.time() * 1000)[1] == values
        samples = [perfdog_gpu.Sample(123, 1, "GPU", labels[0], "", values[key])
                   for key, labels in gpu_counters.NAMES.items()]
        imported = perfdog_gpu.replay(samples, "ns")
        assert set(imported["series"]) == set(values)

    # 回放快照结构
    hub = CollectorHub("latency", "L", "com.x", 1.0, 60, "adb", "dev", power=False)
    hub.replay_meta, hub.replay_series = m2, s2
    snap = hub.snapshot(all_data=True)
    assert snap["source"] == "replay" and snap["series"]["ft"][:2] == [16.7, 16.7]
    assert snap["stats"]["avg_fps"] > 59, snap["stats"]
    assert snap["series"]["power"][0][3] == 1365.0
    interval_metrics = summarize_interval_series(snap["series"], t_ms[0], t_ms[-1])
    assert interval_metrics["app_rss"] == (1027.0, 1024.0, 1030.0, 2)
    assert interval_metrics["app_threads"] == (156.0, 155.0, 157.0, 2)
    assert interval_metrics["app_pss"] == (1005.0, 1000.0, 1010.0, 2)
    assert interval_metrics["app_private_dirty"] == (300.0, 300.0, 300.0, 1)
    assert interval_metrics["device_available_memory"] == (4000.0, 4000.0, 4000.0, 1)
    assert interval_metrics["network_rx"] == (2.0, 1.0, 3.0, 2)
    assert interval_metrics["network_tx"] == (3.0, 2.0, 4.0, 2)
    assert interval_metrics["ue_game"] == (25.0, 20.0, 30.0, 2)
    assert interval_metrics["thread_321"] == (25.0, 20.0, 30.0, 2)
    assert interval_metrics["battery_temp"] == (37.5, 37.4, 37.6, 2)
    assert interval_metrics["temp_cpu"] == (42.5, 42.0, 43.0, 2)
    assert interval_metrics["app_vss"] == (8005.0, 8000.0, 8010.0, 2)
    assert interval_metrics["cpu0_usage"] == (15.0, 10.0, 20.0, 2)
    csv_text = export_csv(hub)
    assert "power_source" in csv_text and "battery-current" in csv_text
    assert "cpu_app_pct_single_core_100" in csv_text and "18.0" in csv_text
    assert "app_rss_mb" in csv_text and "battery_temp_c" in csv_text
    assert "app_pss_mb" in csv_text and "ue_game_cpu_pct" in csv_text
    assert "thread_321_name" in csv_text and "UnityMain" in csv_text
    assert "thread_322_cpu_pct" in csv_text and "15.0" in csv_text
    assert "cpu_temp_c" in csv_text and "gpu_temp_c" in csv_text
    assert "app_vss_mb" in csv_text and "cpu0_usage_pct" in csv_text
    assert "app_private_dirty_mb" in csv_text and "device_available_memory_mb" in csv_text
    assert "app_dalvik_heap_pss_mb" in csv_text and "app_cursor_pss_mb" in csv_text
    assert "300.0" in csv_text and "4000.0" in csv_text
    assert "network_rx_kib_s" in csv_text and "network_tx_total_bytes" in csv_text
    ts_hub = CollectorHub("timestats", "L", "com.x", 1.0, 60, "adb", "dev", power=False)
    ts_hub.replay_meta = dict(meta, source="timestats")
    ts_hub.replay_series = {"t_ms": [], "frame_ms": [], "fps_ts_ms": [1000, 2000],
                            "fps": [60, 30], "timestats_samples": [
                                [1000, 60, 60.0, {16: 60}, 1.0],
                                [2000, 30, 30.0, {33: 30}, 1.0]]}
    ts_snap = ts_hub.snapshot(all_data=True)
    assert ts_snap["stats"]["frames"] == 90 and ts_snap["stats"]["avg_fps"] == 45.0
    marked_series = dict(s2)
    marked_series["interval_marks"] = [
        {"start_ms": 0, "end_ms": None, "text": "label1", "kind": "marker"},
        {"start_ms": 100, "end_ms": 600, "text": "战斗阶段", "kind": "selection"}]
    clipped = slice_session_series(marked_series, 50, 500)
    assert len(clipped["interval_marks"]) == 2
    assert clipped["interval_marks"][1]["kind"] == "selection"
    assert clipped["interval_marks"][1]["start_ms"] == 100
    assert clipped["interval_marks"][1]["end_ms"] == 500
    fake = object.__new__(NativeFPSApp)
    fake.interval_marks = [dict(mark) for mark in marked_series["interval_marks"]]
    fake._draw_timeline = lambda: None
    fake._finish_open_interval(700)
    assert fake.interval_marks[0]["end_ms"] == 700
    fake.selected_range = (0, t_ms[-1])
    fake._session_payload = lambda: (dict(meta), marked_series)
    class TestClipboard:
        content = ""
        def clipboard_clear(self):
            self.content = ""
        def clipboard_append(self, value):
            self.content += value
        def update_idletasks(self):
            pass
    fake.root = TestClipboard()
    fake._clipboard_write = fake.root.clipboard_append
    fake.status_var = type("Status", (), {"set": lambda self, value: None})()
    fake._copy_selected_interval()
    copied = json.loads(fake.root.content)
    assert copied["meta"]["selected_range_ms"] == [0, t_ms[-1]]
    assert copied["series"]["cpu_freq"] and copied["series"]["app_memory"]
    assert copied["series"]["interval_marks"][1]["text"] == "战斗阶段"
    marked_hub = CollectorHub("latency", "L", "com.x", 1.0, 60, "adb", "dev", power=False)
    marked_hub.replay_meta, marked_hub.replay_series = meta, clipped
    marked_csv = export_csv(marked_hub, interval_marks=clipped["interval_marks"])
    assert "selected_interval_note" in marked_csv and "战斗阶段" in marked_csv
    ios_line = 'gpu {"timestamp": 1800000000000, "value": 47.5}'
    assert parse_ios_perf_line(ios_line) == (
        "gpu", 1800000000000.0, {"timestamp": 1800000000000, "value": 47.5})
    assert parse_ios_perf_line('{"timestamp": 1800000000000, "value": 47.5}',
                               "gpu")[0] == "gpu"
    assert parse_ios_perf_line("iOS warning") is None
    assert ios_needs_modern_backend({"ProductVersion": "17.4.1"})
    assert not ios_needs_modern_backend({"ProductVersion": "16.7"})
    modern_fps = parse_ios_modern_line(
        '{"fps": 59.5, "timestamp": "2026-10-21T03:00:00+00:00"}', "fps")
    assert modern_fps[0][0] == "fps" and modern_fps[0][2]["value"] == 59.5
    modern_graphics = parse_ios_modern_line(
        '{"CoreAnimationFramesPerSecond": 58, "Device Utilization %": 27}',
        "graphics")
    assert [event[0] for event in modern_graphics] == ["fps", "gpu"]
    modern_process = parse_ios_modern_line(
        '{"pid": 123, "cpuUsage": 21.5, "physFootprint": 536870912}', "process")
    assert [event[0] for event in modern_process] == ["cpu", "memory"]
    assert modern_process[1][2]["value"] == 512
    modern_battery = parse_ios_modern_line(
        '{"InstantAmperage": -175, "Voltage": 4327, "Temperature": 2969, '
        '"CurrentCapacity": 76, "IsCharging": false}', "battery")
    assert modern_battery[0][0] == "battery"
    assert modern_battery[0][2]["value"] == -175
    modern_system = parse_ios_modern_line(
        '{"cpu_total_load": 154.5, "enabled_cpus": 6}', "system")
    assert modern_system[0][0] == "system_cpu" and modern_system[0][2]["value"] == 154.5
    assert parse_ios_modern_line('{"cpu_total_load": "nan"}', "system") is None
    modern_network = parse_ios_modern_line(
        '{"net.rx.bytes.delta": 2048, "net.tx.bytes.delta": 1024, '
        '"net.rx.bytes": 10000, "net.tx.bytes": 5000, "pid": 123, '
        '"time": "2026-10-21T03:00:00+00:00"}', "network")
    assert modern_network[0][0] == "network"
    assert modern_network[0][2]["tx_delta"] == 1024
    assert parse_ios_modern_line('{"net.rx.bytes.delta": -1}', "network") is None
    with patch(__name__ + ".available_ios_modern_tool", return_value=None), patch(
            __name__ + ".run_ios_tool", side_effect=[
                '[{"udid":"00008030-00112233","name":"Test iPhone"}]',
                'com.example.game TestGame 1.0\ncom.example.tool Tool 2.0\n']):
        assert list_ios_devices()[0]["udid"] == "00008030-00112233"
        assert list_ios_packages("00008030-00112233") == [
            "com.example.game", "com.example.tool"]
    with patch(__name__ + ".available_ios_modern_tool", return_value="ios-helper"), patch(
            __name__ + ".run_ios_modern", side_effect=[
                '[{"UniqueDeviceID":"UDID","DeviceName":"iPhone","ProductVersion":"18.7","ConnectionType":"Network"},'
                '{"UniqueDeviceID":"UDID","DeviceName":"iPhone","ProductVersion":"18.7","ConnectionType":"USB"}]',
                '[]',
                '{"com.example.game": {}, "com.example.tool": {}}',
                '{"ProductVersion":"18.7"}']):
        ios_device = list_ios_devices()[0]
        assert ios_device["udid"] == "UDID"
        assert ios_device["connection_type"] == "USB" and ios_device["wireless_available"]
        assert list_ios_packages("UDID") == ["com.example.game", "com.example.tool"]
        assert fetch_ios_device_info("UDID")["ProductVersion"] == "18.7"
    with patch(__name__ + ".available_ios_modern_tool", return_value="ios-helper"), patch(
            __name__ + ".run_ios_modern", side_effect=[
                '[]', '[{"UniqueDeviceID":"WIFI","DeviceName":"Wi-Fi iPhone",'
                '"ProductVersion":"18.7","ip":"192.168.3.86"}]']):
        wifi_device = list_ios_devices()[0]
        assert wifi_device["transport"] == "mobdev2"
        assert IOS_DEVICE_TRANSPORT["WIFI"] == "mobdev2"
        wifi_command = ios_modern_command("helper", "WIFI", "developer",
                                          "dvt", "graphics", transport="mobdev2")
        assert wifi_command[-2:] == ["--mobdev2", "--userspace"]
        assert "--udid" not in ios_modern_command(
            "helper", "WIFI", "developer", "core-device", "launch-application",
            transport="mobdev2")
    ios = IOSCollectorHub("com.example.game", 1, 60, "00008030-00112233")
    sample_time = time.time() * 1000
    for index, fps_value in enumerate((60.0, 30.0)):
        ios.ingest_ios_perf("fps", sample_time + index * 1000,
                            {"value": fps_value})
    ios.ingest_ios_perf("cpu", sample_time, {"value": 22, "sys_value": 40,
                                             "pid": 123})
    ios.ingest_ios_perf("memory", sample_time, {"value": 512.5})
    ios.ingest_ios_perf("gpu", sample_time, {"value": 47.5})
    ios.ingest_ios_perf("battery", sample_time, modern_battery[0][2])
    ios.ingest_ios_perf("system_cpu", sample_time, modern_system[0][2])
    ios.ingest_ios_perf("network", sample_time, modern_network[0][2])
    ios_snapshot = ios.snapshot(all_data=True)
    assert ios_snapshot["stats"]["avg_fps"] == 45.0
    assert ios_snapshot["stats"]["frames_known"] is False
    assert ios_snapshot["series"]["app_memory"][-1][1] == 512.5
    assert ios_snapshot["series"]["gpu_usage"][-1][1] == 47.5
    assert ios_snapshot["series"]["power"][-1][3] == 757.23
    assert ios_snapshot["series"]["battery_temp"][-1][1] == 29.69
    assert ios_snapshot["series"]["cpu_usage"][-1][1] == 154.5
    assert ios_snapshot["series"]["network"][-1][1:3] == [2.0, 1.0]
    assert ios_snapshot["network_available"] is True
    start_ui = NativeFPSApp.__new__(NativeFPSApp)
    start_ui.ios_tool = "legacy-tool"
    start_ui.status_var = type("Status", (), {"set": lambda self, value: None})()
    start_ui.error_var = type("Status", (), {"set": lambda self, value: None})()
    start_results = []
    start_ui._async = lambda work, done, **_kwargs: start_results.append(work())
    with patch(__name__ + ".fetch_ios_device_info", return_value={"ProductVersion": "18.7"}), patch(
            __name__ + ".available_ios_modern_tool", return_value="ios-helper"), patch(
            __name__ + ".run_ios_modern",
            side_effect=["Process launched with pid 23657"]) as modern_call:
        start_ui._start_ios("UDID", "com.example.game")
        assert start_results[-1][3] == "23657"
        assert modern_call.call_args_list[0][0][0][:3] == (
            "developer", "dvt", "launch")
        assert not any(call[0][0][:2] == ("mounter", "auto-mount")
                       for call in modern_call.call_args_list)
    with patch(__name__ + ".fetch_ios_device_info", return_value={"ProductVersion": "18.7"}), patch(
            __name__ + ".available_ios_modern_tool", return_value="ios-helper"), patch(
            __name__ + ".run_ios_modern",
            side_effect=[ToolError("image not mounted"), "",
                         "Process launched with pid 23658"]) as modern_call:
        start_ui._start_ios("UDID", "com.example.game")
        assert start_results[-1][3] == "23658"
        assert modern_call.call_args_list[1][0][0] == ("mounter", "auto-mount")
    start_ui.hub = type("Hub", (), {"replay_series": None})()
    start_ui._starting_ios = False
    start_ui._start_pending = False
    start_ui._busy = True
    start_ui._closed = False
    start_ui._device_map = {}
    start_ui._device_platforms = {}
    start_ui._preferred_serial = ""
    start_ui.serial_var = type("Input", (), {"get": lambda self: ""})()
    start_ui.pkg_var = type("Input", (), {"get": lambda self: ""})()
    scheduled = []
    start_ui.root = type("Root", (), {"after": lambda self, delay, callback: scheduled.append(callback)})()
    start_ui._start()
    assert start_ui._start_pending
    start_ui._finish_async(lambda result, error: None, None, None)
    assert scheduled == [start_ui._start] and not start_ui._start_pending
    start_ui._busy = True
    test_udid = "00000000-0000000000000001"
    start_ui._preferred_serial = test_udid
    start_ui.serial_var = type("Input", (), {
        "get": lambda self: test_udid})()
    start_ui.pkg_var = type("Input", (), {
        "get": lambda self: "com.example.game"})()
    immediate_starts = []
    start_ui._start_ios = lambda serial, pkg: immediate_starts.append((serial, pkg))
    start_ui._start()
    assert immediate_starts == [(test_udid, "com.example.game")]
    late_app = IOSCollectorHub("com.example.game", 1, 60, "UDID",
                               modern_tool="ios-helper")
    late_app.running = True
    attached = []
    def record_attach(kind, essential):
        attached.append((kind, late_app.ios_process_id))
        late_app.running = False
    with patch(__name__ + ".run_ios_modern", side_effect=["0", "123"]), patch.object(
            late_app, "_run_ios_modern", side_effect=record_attach), patch(
            __name__ + ".time.sleep", return_value=None), patch(
            __name__ + ".threading.Thread"):
        late_app._watch_ios_process()
    assert attached == [("process", "123")]
    assert ios_snapshot["meta"]["platform"] == "ios"
    ios_meta = dict(ios_snapshot["meta"], source="ios")
    ios_series = {"t_ms": [], "frame_ms": [],
                  "fps_ts_ms": ios_snapshot["series"]["fps_t"],
                  "fps": ios_snapshot["series"]["fps"],
                  "timestats_samples": ios_snapshot["series"]["timestats_samples"],
                  "app_memory": ios_snapshot["series"]["app_memory"],
                  "gpu_usage": ios_snapshot["series"]["gpu_usage"]}
    ios.replay_meta, ios.replay_series = ios_meta, ios_series
    assert ios.snapshot(all_data=True)["stats"]["avg_fps"] == 45.0
    ios_csv = export_csv(ios)
    assert "app_phys_footprint_mb" in ios_csv
    assert "cpu_app_pct_ios_normalized" in ios_csv
    print("selftest: 全部通过（Android / iOS 解析、统计及会话回放）")


# ---------------------------------------------------------------- 入口

def main():
    ap = argparse.ArgumentParser(description="MobilePerfMonitor · Android / iOS 性能采集工具")
    ap.add_argument("--adb", default=default_adb(), help="adb 可执行文件路径（优先使用程序自带的 adb）")
    ap.add_argument("--ios", action="store_true", help="使用随程序提供的 iOS 采集组件（配合 --ui）")
    ap.add_argument("--ios-tool", default=None, help="旧版 tidevice 可执行文件路径（回退用途）")
    ap.add_argument("--serial", default=None, help="设备序列号（多设备时必填）")
    ap.add_argument("--source", choices=["auto", "latency", "timestats", "gfxinfo"], default="auto",
                    help="数据源（默认 auto：timestats 优先，Android 10+ release 推荐）")
    ap.add_argument("--pkg", default=None, help="应用包名，自动匹配图层")
    ap.add_argument("--layer", default=None, help="SurfaceFlinger 图层名（--list 可查）")
    ap.add_argument("--duration", type=float, default=30, help="采集时长（秒）")
    ap.add_argument("--interval", type=float, default=None,
                    help="请求采样周期（秒，0.5–5；默认使用上次设置或 1s）")
    ap.add_argument("--out", default=None, help="CLI 输出 CSV 路径，配合 --load 从历史会话新建 CSV")
    ap.add_argument("--save", default=None, help="UI 模式会话保存路径（默认自动生成）")
    ap.add_argument("--load", default=None, help="加载历史会话 JSON 回放/统计（可加 --ui 看曲线）")
    ap.add_argument("--range", nargs=2, type=float, metavar=("START", "END"),
                    help="配合 --load 选择相对录制零点的秒数 [START, END)")
    ap.add_argument("--seconds-out", help="配合 --load 新建逐秒明细 CSV，缺少连续整秒时 FPS 留空")
    ap.add_argument("--gpu-feed", help="Android UI 读取同设备的本地 GPU JSONL 实时流")
    ap.add_argument("--ui", action="store_true", help="启动原生桌面 UI（实时图表 + 鼠标框选区间统计）")
    ap.add_argument("--port", type=int, default=8765, help="兼容旧命令的保留参数（原生 UI 不使用端口）")
    ap.add_argument("--window", type=float, default=300, help="UI 曲线窗口（秒，默认 300）")
    ap.add_argument("--no-power", action="store_true", help="不采集功耗/电流")
    ap.add_argument("--list", action="store_true", help="仅列出图层")
    ap.add_argument("--diag", action="store_true", help="数据源可用性诊断")
    ap.add_argument("--selftest", action="store_true", help="内置样例自测解析器")
    ap.add_argument("--no-browser", action="store_true", help="兼容旧命令的保留参数（原生 UI 不打开浏览器）")
    args = ap.parse_args()
    if (args.range or args.seconds_out) and (not args.load or args.ui):
        ap.error("--range / --seconds-out 用于离线 --load 统计")
    if args.seconds_out and args.out:
        ap.error("请选择 --seconds-out 逐秒明细或 --out 时序 CSV")
    if args.gpu_feed and (not args.ui or args.load or args.ios):
        ap.error("--gpu-feed 仅适用于 Android --ui 实时采集")

    if args.selftest:
        selftest()
        return

    # 加载历史会话：回放 / 统计
    if args.load:
        meta, series = load_session(args.load)
        hub = CollectorHub("latency", meta.get("layer"), meta.get("pkg"),
                           meta.get("interval") or 1.0, args.window,
                           args.adb, meta.get("device"), power=False)
        hub.replay_meta = meta
        hub.replay_series = series
        hub.loaded_path = args.load
        hub.chip_info = meta.get("chip")
        hub.gpu_available = meta.get("gpu_available")
        if args.ui:
            launch_native_ui(hub, args.adb, args.save, ios_tool=args.ios_tool)
            return
        snap = hub.snapshot(all_data=True)
        try:
            lo, hi = relative_range(snap["t0"], args.range)
            if args.range:
                first, last = series_bounds_ms(snap["series"])
                if first is None or lo > last or hi <= first:
                    raise ValueError("选区与实际采样时间没有交集。")
            if args.seconds_out or args.range:
                report = selected_frames(snap, lo, hi)
                if args.seconds_out:
                    export_seconds(args.seconds_out, report, snap["t0"])
                    print("已新建逐秒明细 %s" % args.seconds_out)
        except (ValueError, OSError) as exc:
            raise ToolError(str(exc)) from exc
        if args.out:
            if args.range:
                meta, series = select_session(snap["meta"], series, lo, hi)
                hub.replay_meta, hub.replay_series = meta, series
            content = export_csv(hub, series.get("annotations") or series.get("tags"),
                                 series.get("interval_marks"))
            try:
                with open(args.out, "x", encoding="utf-8-sig", newline="") as stream:
                    stream.write(content)
            except OSError as exc:
                raise ToolError("无法新建 CSV 文件 %s" % exc) from exc
            print("CSV 已保存: %s" % args.out)
            return
        print("== 历史会话统计 ==")
        print("文件: %s" % args.load)
        if meta.get("source") == "perfdog":
            print("PerfDog GPU 计数器记录 %.2f 秒" % snap["elapsed_s"])
            for key, (title, unit, scale, _) in gpu_counters.METRICS.items():
                rows = snap["series"].get(key)
                if rows:
                    print("%s    %d 个样本，末值 %g %s" % (title, len(rows), rows[-1][1] / scale, unit))
            return
        print("设备: %s | 包: %s | 图层: %s | 源: %s" %
              (meta.get("device"), meta.get("pkg"), meta.get("layer"), meta.get("source")))
        if args.range:
            print("相对时间 [%g, %g) s" % tuple(args.range))
        current = report if args.range or args.seconds_out else snap["series"]
        print_stats(current.get("stats", snap["stats"]))
        print("FPS 窗口数 %d" % len(current["fps"]))
        return

    # UI 模式：设备/应用在界面内选择，未连接设备也能打开 UI；
    # 命令行 --serial/--pkg/--layer/--source 仅作预填，并提供时自动开始采集。
    if args.ui or (getattr(sys, "frozen", False) and len(sys.argv) == 1):
        if args.ios:
            hub = IOSCollectorHub(args.pkg or "", args.interval or 1.0,
                                  args.window, args.serial or "",
                                  args.ios_tool or DEFAULT_IOS_TOOL)
            launch_native_ui(hub, args.adb, args.save,
                             initial_start=bool(args.serial and args.pkg),
                             initial_interval=args.interval, ios_tool=args.ios_tool)
            return
        serial = None
        if args.serial or args.pkg or args.layer:
            try:
                serial = resolve_serial(args.adb, args.serial)
            except ToolError:
                serial = None
        source = args.source if args.source != "auto" else ("latency" if args.layer else "timestats")
        hub = CollectorHub(source, args.layer or "", args.pkg or "", args.interval, args.window,
                           args.adb, serial or "", power=not args.no_power)
        hub.gpu_feed_path = args.gpu_feed or ""
        if args.save:
            # 结束时自动保存：由 Ctrl+C 触发
            import atexit

            def _autosave():
                try:
                    snap = hub.snapshot(all_data=True)
                    series = {"t_ms": snap["series"]["t"], "frame_ms": snap["series"]["ft"],
                              "fps_ts_ms": snap["series"]["fps_t"], "fps": snap["series"]["fps"],
                              "power": snap["series"]["power"],
                              "timestats_samples": snap["series"].get("timestats_samples", [])}
                    for _key in ("cpu_freq", "cpu_core_usage", "cpu_usage", "app_cpu", "app_rss",
                                 "app_threads", "app_memory", "thread_cpu", "ue_threads",
                                 "battery_temp", "thermal",
                                  "gpu_freq", "gpu_usage", "network") + EXTRA_METRICS:
                        if snap["series"].get(_key):
                            series[_key] = snap["series"][_key]
                    meta = {"device": hub.serial, "pkg": hub.pkg, "layer": hub.layer,
                            "source": hub.source, "interval": hub.interval,
                            "window_s": hub.window_s,
                            "started_at": time.strftime("%Y-%m-%d %H:%M:%S")}
                    meta.update(snap["meta"])
                    meta["device_clock"] = snap["meta"].get("device_clock")
                    meta["chip"] = hub.chip_info
                    meta["gpu_available"] = hub.gpu_available
                    meta["gpu_freq_available"] = hub.gpu_freq_available
                    meta["gpu_usage_available"] = hub.gpu_usage_available
                    meta["network_available"] = hub.network_available
                    meta["app_process_available"] = hub.app_process_available
                    meta["app_memory_available"] = hub.app_memory_available
                    meta["power_note"] = hub.power_note
                    meta.update({key: snap[key] for key in ("gpu_counter_names", "gpu_counter_note",
                                                            "gpu_counter_source", "kgsl_startup", "gpu_breaks", "sample_breaks", "frame_column")})
                    save_session(args.save, meta, series)
                    print("\n已保存会话: %s" % args.save)
                except Exception as e:  # noqa: BLE001
                    print("\n自动保存失败: %s" % e)
            atexit.register(_autosave)
        launch_native_ui(hub, args.adb, args.save,
                         initial_start=bool(serial and (args.pkg or args.layer)),
                         source_mode=args.source if args.source in ("latency", "timestats") else None,
                         initial_interval=args.interval, ios_tool=args.ios_tool)
        return

    if args.ios:
        ap.error("iOS 采集请使用 --ios --ui")

    try:
        serial = resolve_serial(args.adb, args.serial)
    except ToolError as e:
        print("! %s" % e)
        return

    if args.list:
        for l in list_layers(args.adb, serial):
            print(l)
        return

    if args.diag:
        diag(args.adb, serial, args.pkg)
        return

    layer = args.layer
    if args.pkg and not layer:
        layer, hits = pick_layer(args.adb, serial, args.pkg)
        print("已匹配图层: %s" % layer)
        if len(hits) > 1:
            print("（同包名共 %d 个图层，可用 --layer 精确指定）" % len(hits))

    source = args.source
    if source == "auto":
        if layer and not args.pkg:
            # 指定了具体图层：优先逐帧 latency
            try:
                period, frames = fetch_latency(args.adb, serial, layer)
                if present_times(frames):
                    source = "latency"
                else:
                    source = "timestats"
                    print("latency 无有效数据（可能受非 debuggable 限制），自动切换 timestats")
            except ToolError:
                source = "timestats"
        else:
            source = "timestats"   # release 包官方推荐路径
        print("数据源: %s" % source)

    if source == "latency":
        if not layer:
            raise ToolError("latency 模式需要 --layer 指定图层")
        collect_latency(args.adb, serial, layer, args.duration, args.interval or 1.0, args.out)
    elif source == "timestats":
        collect_timestats(args.adb, serial, args.pkg, args.duration)
    elif source == "gfxinfo":
        if not args.pkg:
            raise ToolError("gfxinfo 模式需要 --pkg 指定包名")
        collect_gfxinfo(args.adb, serial, args.pkg, args.duration, args.out)


if __name__ == "__main__":
    try:
        main()
    except ToolError as e:
        print("! %s" % e)
        sys.exit(1)
