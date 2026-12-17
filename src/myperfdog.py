#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
myperfdog.py —— MyPerfdog Android 性能采集工具（无侵入）

原理：通过 adb + 系统接口读取 SurfaceFlinger 数据。
latency 有权限时使用逐帧上屏时间戳；否则用 timestats 聚合 FPS。
各机型可用性不同，不能直接等同 PerfDog 的所有指标口径。

三种数据源（按 shipping/release 版本可用性自动选择）：
  timestats  : dumpsys SurfaceFlinger --timestats  官方为生产(release)游戏 FPS 测量设计，Android 10+，聚合统计+直方图
  latency    : dumpsys SurfaceFlinger --latency <Layer>  逐帧时间戳，实时曲线；部分新系统对非 debuggable 应用有限制（需实测）
  gfxinfo    : dumpsys gfxinfo <pkg> framestats   逐帧阶段时间戳；对非 debuggable 应用在部分版本受限

用法示例：
  python src/myperfdog.py --diag --pkg com.game.xxx        # 数据源可用性诊断（先跑这个）
  python src/myperfdog.py --list                            # 列出 SurfaceFlinger 全部图层
  python src/myperfdog.py --pkg com.game.xxx --duration 60  # 自动选源采集 60 秒
  python src/myperfdog.py --layer "SurfaceView[...]@0(BLAST)#123" --duration 30 --out metrics.csv
  python src/myperfdog.py --source timestats --pkg com.game.xxx --duration 60
  python src/myperfdog.py --selftest                        # 内置样例验证解析器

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
from collections import OrderedDict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Tkinter is part of the standard Python distribution on Windows.  It is
# imported lazily by the desktop UI below as well, so the command-line
# collector remains usable on machines without a graphical environment.

DEFAULT_IOS_TOOL = os.environ.get("MYPERFDOG_TIDEVICE", "tidevice")
IOS_DEVICE_TRANSPORT = {}  # UDID -> usbmux / mobdev2, refreshed by discovery
REFRESH_MS_DEFAULT = 16.7          # 默认 60Hz 帧预算
JANK_MULT = 2.0                    # 帧间隔 > 2 个 VSYNC 预算 → jank 帧
BIG_JANK_MS = 125.0                # PerfDog BigJank 口径
DROP_DELTA = 8.0                   # PerfDog Drop 口径：相邻 1s FPS 点下降 > 8 帧
SLOW_FRAME_MS = 50.0               # 官方慢帧定义（比前一帧慢 50ms 以上）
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
BUILD_DIR = os.environ.get("MOBILEPERFMONITOR_BUILD_DIR") or LOCAL_DATA_DIR


def runtime_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.join(BUILD_DIR, "dist")


def default_adb():
    bundled = os.path.join(runtime_dir(), "adb.exe")
    return bundled if os.path.isfile(bundled) else "adb"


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
        raise ToolError("未找到 tidevice。请安装可运行的 tidevice，或设置 MYPERFDOG_TIDEVICE 路径")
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
    explicit = os.environ.get("MYPERFDOG_PYMOBILEDEVICE3")
    if explicit:
        return explicit
    base = runtime_dir()
    candidates = (os.path.join(base, "MyPerfdogIOS", "MyPerfdogIOS.exe"),
                  os.path.join(base, "MyPerfdogIOS.exe"),
                  os.path.join(base, "dist", "MyPerfdogIOS", "MyPerfdogIOS.exe"),
                  os.path.join(base, "dist", "MyPerfdogIOS.exe"))
    for candidate in candidates:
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


def run_ios_modern(args, serial, timeout=180, tool=None, transport=None):
    tool = tool or available_ios_modern_tool()
    if not tool or not (os.path.isfile(tool) or shutil.which(tool)):
        raise ToolError("未找到随 MyPerfdog 分发的 iOS 采集组件；"
                        "请保留 MyPerfdog.exe 旁边的 MyPerfdogIOS 文件夹。")
    try:
        transport = transport or IOS_DEVICE_TRANSPORT.get(serial, "usbmux")
        env = None
        if transport == "mobdev2" or args[:2] == ("developer", "core-device"):
            env = os.environ.copy()
            if transport == "mobdev2":
                env["MYPERFDOG_IOS_TRANSPORT"] = "mobdev2"
            if serial:
                env["PYMOBILEDEVICE3_UDID"] = serial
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
                                      "charging": data.get("IsCharging") is True})]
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


def get_devices(adb):
    out = run_cmd([adb, "devices"])
    devs = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            devs.append(parts[0])
    return devs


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


def present_times(frames, col=2):
    """取真实上屏时间戳序列（col=2 为 present 列）。

    同一 buffer 被重复显示时 present 时间戳相同，且记录可能乱序；
    真实上屏时间必然严格递增，因此只保留严格递增序列。
    """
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

def summarize(frame_times_ms, duration_s, refresh_ms=REFRESH_MS_DEFAULT, fps_points=None):
    """根据帧间隔序列汇总指标。口径与 PerfDog 对齐：
      avg FPS = 总帧数 / 时长；jank = 帧间隔 > 2×帧预算；big_jank = >125ms；
      drop = 相邻 1s FPS 点下降 > 8；slow50 = 官方慢帧（≥50ms 间隔）占比。
    """
    n = len(frame_times_ms)
    frames = n + 1 if n else 0           # 无帧间隔时不能凭空计入首帧
    avg_fps = (frames / duration_s) if duration_s else 0.0
    jank = sum(1 for t in frame_times_ms if t > JANK_MULT * refresh_ms)
    big_jank = sum(1 for t in frame_times_ms if t > BIG_JANK_MS)
    slow = sum(1 for t in frame_times_ms if t >= SLOW_FRAME_MS)
    fps_points = fps_points or []
    drop = sum(1 for i in range(1, len(fps_points)) if fps_points[i - 1] - fps_points[i] > DROP_DELTA)
    return {
        "frames": frames,
        "duration_s": round(duration_s, 2),
        "avg_fps": round(avg_fps, 2),
        "p95_frame_ms": round(percentile(frame_times_ms, 95), 2),
        "p99_frame_ms": round(percentile(frame_times_ms, 99), 2),
        "max_frame_ms": round(max(frame_times_ms), 2) if frame_times_ms else 0.0,
        "jank": jank,
        "big_jank": big_jank,
        "slow50": slow,
        "slow50_pct": round(slow / n * 100, 2) if n else 0.0,
        "drop": drop,
    }


def summarize_timestats(samples, refresh_ms=REFRESH_MS_DEFAULT, fps_points=None):
    """汇总 SurfaceFlinger 周期统计，不把每次 dump 误当作一帧。"""
    fps_points = fps_points or []
    duration = sum(max(0.0, float(s[4])) for s in samples)
    frames = sum(max(0, int(s[1] or 0)) for s in samples)
    weighted = sum(float(s[2] or 0.0) * max(0.0, float(s[4])) for s in samples)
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
    has_reported_fps = any(s[2] is not None for s in samples)
    avg = (weighted / duration if has_reported_fps and duration else
           frames / duration if duration else
           statistics.mean(fps_points) if fps_points else 0.0)
    jank = sum(c for ms, c in hist.items() if ms > JANK_MULT * refresh_ms)
    big = sum(c for ms, c in hist.items() if ms > BIG_JANK_MS)
    slow = sum(c for ms, c in hist.items() if ms >= SLOW_FRAME_MS)
    return {
        "frames": frames, "duration_s": round(duration, 2),
        "avg_fps": round(avg, 2),
        "p95_frame_ms": hist_percentile(95),
        "p99_frame_ms": hist_percentile(99),
        "max_frame_ms": float(max(hist)) if hist else 0.0,
        "jank": jank, "big_jank": big, "slow50": slow,
        "slow50_pct": round(slow / hist_count * 100, 2) if hist_count else 0.0,
        "drop": sum(1 for a, b in zip(fps_points, fps_points[1:]) if a - b > DROP_DELTA),
        "histogram_approximate": True,
        "frames_known": any(s[1] is not None or s[3] for s in samples),
    }


def summarize_ios_fps(samples, fps_points=None):
    """Core Animation reports sampled FPS; it does not expose frame/Jank counts."""
    fps_points = fps_points or []
    values = [float(s[2]) for s in samples if s[2] is not None]
    duration = sum(max(0.0, float(s[4])) for s in samples)
    avg = (sum(float(s[2]) * max(0.0, float(s[4])) for s in samples
               if s[2] is not None) / duration if duration else
           statistics.mean(values) if values else 0.0)
    return {"frames": 0, "frames_known": False, "duration_s": round(duration, 2),
            "avg_fps": round(avg, 2), "p95_frame_ms": None,
            "p99_frame_ms": None, "max_frame_ms": None,
            "jank": 0, "big_jank": 0, "slow50": 0, "slow50_pct": 0,
            "drop": sum(1 for a, b in zip(fps_points, fps_points[1:])
                        if a - b > DROP_DELTA)}


def fps_per_second(presents):
    """按 1 秒窗口聚合 FPS 点（PerfDog 采样口径）。presents 单位 ns。"""
    if not presents:
        return []
    t0 = presents[0]
    buckets = {}
    for t in presents:
        sec = int((t - t0) / 1e9)
        buckets[sec] = buckets.get(sec, 0) + 1
    return [buckets[i] for i in range(max(buckets) + 1)]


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


def fetch_battery_current(adb, serial):
    """BatteryManager CURRENT_NOW (uA) through the read-only Binder property."""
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


def fetch_power(adb, serial, prev=None, try_sysfs=True):
    """读取电池电流(uA)、电压(uV)、电量(%)。

    优先使用 BatteryManager CURRENT_NOW；不支持时尝试 sysfs，最后使用
    dumpsys battery 的 Charge counter 时间差分。充电状态由 dumpsys battery 判断。

    返回 (current_uA|None, voltage_uV|None, capacity|None, next_prev, source,
          battery_state)。battery_state 含充电状态，避免把充电时的电流算作游戏功耗。
    功耗 = |电流| × 电压：power_mW = cur * vol / 1e9（uA × uV → mW）。
    """
    try:
        out = adb_shell(adb, serial, ["dumpsys", "battery"], timeout=10)
    except ToolError:
        out = ""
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
    voltage_uv = voltage * 1000 if voltage is not None else None
    # Some OEMs expose charge counter in mAh despite the Android API's uAh
    # contract.  Keep the heuristic only for the slow fallback estimate.
    counter_uah = (counter * 1000 if counter is not None and
                   0 < abs(counter) < 20000 else counter)
    now = time.time()
    nxt = (now, counter_uah) if counter_uah is not None else None

    current = fetch_battery_current(adb, serial)
    if current is not None and voltage_uv:
        if status == 3:
            current = -abs(current)
        elif status == 2:
            current = abs(current)
        return current, voltage_uv, level, nxt, "battery-service", state

    if try_sysfs:
        for node in POWER_NODES:
            path = "/sys/class/power_supply/%s" % node
            try:
                script = ("for f in current_now voltage_now capacity; do "
                          "v=$(cat %s/$f 2>/dev/null); echo $f=${v:-NA}; done" % path)
                out = adb_shell(adb, serial, [script], timeout=10)
                fields = dict(line.strip().split("=", 1) for line in out.splitlines()
                              if "=" in line)
                cur = int(fields["current_now"])
                vol = int(fields["voltage_now"])
                cap = fields.get("capacity", "")
                cap = int(cap) if cap.lstrip("-").isdigit() else None
                if cur != 0 and vol != 0:
                    if status == 3:
                        cur = -abs(cur)
                    elif status == 2:
                        cur = abs(cur)
                    return cur, vol, cap, nxt, "sysfs", state
            except (ToolError, KeyError, ValueError):
                continue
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


def fetch_chip_info(adb, serial):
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
        "dumpsys SurfaceFlinger")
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


def fetch_cpu_all(adb, serial, cores, stat_prev=None, core_prev=None):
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
    script = (
        "for c in %s; do f=/sys/devices/system/cpu/cpu$c/cpufreq/scaling_cur_freq; "
        "[ -r $f ] && cat $f || echo NA; done; echo STAT; head -n %d /proc/stat" %
        (core_list, n + 1))
    try:
        out = adb_shell(adb, serial, [script], timeout=10)
    except ToolError:
        return [], stat_prev, None, [], core_prev or {}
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


def fetch_gpu(adb, serial, gpu_type=None):
    """GPU 当前频率(MHz) 与使用率(%)。

    高通节点：kgsl 的 clock_mhz / gpubusy（或 /sys/kernel/gpu/* 软链）；
    devfreq cur_freq 单位为 Hz（数值 >100000 时除以 1000）。
    KGSL gpubusy 输出 "busy elapsed"；gpu_busy_percentage 输出百分比整数。
    全部节点无权限时返回 (None, None)，调用方据此标记"系统权限限制"。
    """
    family = "mali" if "mali" in (gpu_type or "").lower() else "adreno"
    nodes = list(GPU_CLOCK_NODES) + list(GPU_BUSY_NODES)
    if family == "mali":
        nodes += ["/sys/class/misc/mali0/device/utilization",
                  "/sys/devices/platform/gpu/utilization",
                  "/sys/class/misc/mali0/device/clock",
                  "/sys/class/misc/mali0/device/cur_freq"]
    try:
        # cat 多个节点时，一个无权限/不存在就会返回非零，丢掉其它可读节点。
        # 逐节点标记输出，且最后保持成功状态。
        script = ("for f in %s; do [ -r \"$f\" ] || continue; "
                  "IFS= read -r v < \"$f\" 2>/dev/null; "
                  "[ -n \"$v\" ] && echo $f=$v; done; "
                  "for d in /sys/class/devfreq/*; do "
                  "case \"$d\" in *gpu*|*mali*|*kgsl*) "
                  "for n in cur_freq load gpu_load gpu_busy_percentage utilization busy_time total_time; do "
                  "f=$d/$n; [ -r \"$f\" ] || continue; "
                  "IFS= read -r v < \"$f\" 2>/dev/null; "
                  "[ -n \"$v\" ] && echo $f=$v; done;; esac; done; true" % " ".join(nodes))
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


def parse_proc_cpu_ticks(text):
    """从 /proc/PID/stat 取 PID 与 utime+stime，兼容 comm 中的空格/括号。"""
    line = text.strip()
    end = line.rfind(")")
    if end < 0:
        return None
    try:
        pid = int(line.split("(", 1)[0].strip())
        fields = line[end + 1:].split()  # 首项是 field 3 (state)
        return pid, int(fields[11]) + int(fields[12])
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


def parse_app_metrics_output(out):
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
            ticks = parse_proc_cpu_ticks(line)
        elif section == "APP_STATUS":
            match = re.match(r"VmRSS:\s*(\d+)\s*kB", line)
            if match:
                rss_mb = round(int(match.group(1)) / 1024.0, 1)
            match = re.match(r"Threads:\s*(\d+)", line)
            if match:
                threads = int(match.group(1))
        elif section == "APP_THREADS":
            stat = parse_proc_cpu_ticks(line)
            start, end = line.find("("), line.rfind(")")
            if stat and 0 <= start < end:
                app_threads[stat[0]] = (line[start + 1:end], stat[1])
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
    for tid, (name, ticks) in current.items():
        previous = prev.get(tid)
        if previous and previous[0] == name and ticks >= previous[1]:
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


def parse_meminfo_summary(out):
    """解析 dumpsys meminfo 的进程内存、分类 PSS 及 /proc 补充数据。"""
    values = {}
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
        match = re.match(r"MemAvailable:\s*(\d+)\s*kB", item)
        if match:
            values["available_memory"] = round(int(match.group(1)) / 1024.0, 1)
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
    return values


def fetch_meminfo_summary(adb, serial, pid):
    if not pid:
        return {}
    try:
        script = ("dumpsys meminfo %d; grep '^VmSize:' /proc/%d/status 2>/dev/null; "
                  "grep '^MemAvailable:' /proc/meminfo 2>/dev/null; true" %
                  (int(pid), int(pid)))
        return parse_meminfo_summary(adb_shell(adb, serial, [script], timeout=10))
    except (ToolError, ValueError):
        return {}


def parse_thermal_output(out):
    """读取 thermal_zone 的 CPU/GPU/电池传感器；同类多个节点取最高实测值。"""
    groups = {"cpu": [], "gpu": [], "battery": []}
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
        if re.match(r"^cpu(?:[-_0-9]|$)", name):
            groups["cpu"].append(value)
        elif name.startswith(("gpu", "gpuss")):
            groups["gpu"].append(value)
        elif name in ("battery", "batt_temp", "battery_therm"):
            groups["battery"].append(value)
    return {key: round(max(vals), 1) for key, vals in groups.items() if vals}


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
        if (re.match(r"^cpu(?:[-_0-9]|$)", name) or name.startswith(("gpu", "gpuss")) or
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
              " ".join("%s:%s" % pair for pair in nodes))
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
        raise ToolError("不是 MyPerfdog 会话文件: %s" % path)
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


def slice_session_series(series, t0, t1):
    """Keep samples and clipped interval marks inside a selected range."""
    lo, hi = sorted((float(t0), float(t1)))
    result = dict(series)
    frames = [(t, value) for t, value in zip(series.get("t_ms", []),
                                               series.get("frame_ms", []))
              if lo <= t <= hi]
    result["t_ms"] = [t for t, _value in frames]
    result["frame_ms"] = [value for _t, value in frames]
    fps = [(t, value) for t, value in zip(series.get("fps_ts_ms", []),
                                          series.get("fps", [])) if lo <= t <= hi]
    result["fps_ts_ms"] = [t for t, _value in fps]
    result["fps"] = [value for _t, value in fps]
    for key, values in series.items():
        if key in ("t_ms", "frame_ms", "fps_ts_ms", "fps"):
            continue
        if key in ("tags", "annotations"):
            result[key] = [tag for tag in values if lo <= float(tag["t"]) <= hi]
        elif key == "interval_marks":
            clipped = []
            for mark in values:
                start = float(mark["start_ms"])
                end = float(mark["end_ms"]) if mark.get("end_ms") is not None else hi
                if start <= hi and end >= lo:
                    item = dict(mark)
                    item["start_ms"] = max(start, lo)
                    item["end_ms"] = min(end, hi)
                    clipped.append(item)
            result[key] = clipped
        else:
            result[key] = [row for row in values if row and lo <= float(row[0]) <= hi]
    return result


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


def fetch_device_status(adb, serial, cores):
    """One ADB round trip for four system indicators and readable CPU limits."""
    script = ("dumpsys thermalservice | grep 'Thermal Status:'; "
              "dumpsys display | grep -E 'DisplayDeviceInfo\\{|mCachedBrightnessInfo.brightness='; "
              "dumpsys battery | grep 'level:'; "
              "for c in %s; do f=/sys/devices/system/cpu/cpu$c/cpufreq/scaling_max_freq; "
              "[ -r $f ] && echo CPU$c=$(cat $f 2>/dev/null); done; "
              "for p in /sys/devices/system/cpu/cpufreq/policy*; do "
              "f=$p/scaling_max_freq; [ -r $f ] || continue; "
              "v=$(cat $f 2>/dev/null); [ -n \"$v\" ] || continue; "
              "for c in $(cat $p/related_cpus 2>/dev/null); do "
              "echo CPU_POLICY$c=$v; done; done; true" %
              " ".join(str(i) for i in range(max(1, int(cores or 8)))))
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


def fetch_network_bytes(adb, serial, uid):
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
    out = adb_shell(adb, serial, [script], timeout=15)
    match = re.fullmatch(r"\s*(\d+)\s+(\d+)\s*", out)
    return (int(match.group(1)), int(match.group(2))) if match else None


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
        self.frames = deque()          # (t_ms, present_ns, frame_time_ms)
        self.fps_points = deque()      # (t_ms, fps)
        self.timestats_samples = deque()  # (t_ms, total, avg_fps, histogram, sampled_s)
        self.power_points = deque()    # (t_ms, current_uA, voltage_uV, power_mW, capacity, source)
        self.power_note = None
        self.started_at = time.time()
        self.total_frames = 0
        self.running = False
        self.paused = False
        self.error = None
        self.warning = None
        self.refresh_ms = REFRESH_MS_DEFAULT
        self.replay_meta = None
        self.replay_series = None
        self.last_present = None
        self.latency_col = 2          # layer latency uses present-time column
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
        self.app_memory_points = deque() # (t, PSS, RSS, Native, Graphics, Swap, VSS, GL, Unknown, GFX, Dirty, Clean, Available, Java, Dalvik, DalvikOther, Stack, Cursor, Ashmem, OtherDev), MiB
        self.thread_cpu_points = deque() # (t_ms, [[tid, name, cpu_pct], ...])
        self.battery_temp_points = deque() # (t_ms, Celsius)
        self.thermal_points = deque()    # (t_ms, Battery, CPU max sensor, GPU max sensor), Celsius
        self.thermal_status_points = deque() # (t_ms, Android throttling status 0-6)
        self.brightness_points = deque() # (t_ms, actual display brightness %)
        self.refresh_points = deque() # (t_ms, active display mode Hz)
        self.battery_level_points = deque() # (t_ms, battery level %)
        self.cpu_limit_points = deque() # (t_ms, [scaling_max_freq MHz per core])
        self._thermal_nodes = None
        self._app_cpu_prev = None        # (pid, process_ticks)
        self._thread_cpu_prev = None      # (pid, {tid: (name, ticks)})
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
        self._chip_fetched = False

    # -- 生命周期

    def start(self):
        if self.replay_series is not None:
            return
        self.running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._aux_thread = threading.Thread(target=self._run_aux, daemon=True)
        self._aux_thread.start()
        self._memory_thread = threading.Thread(target=self._run_memory, daemon=True)
        self._memory_thread.start()
        self._network_thread = threading.Thread(target=self._run_network, daemon=True)
        self._network_thread.start()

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
            self._chip_fetched = False

    def restart(self):
        """Restart the collector thread with current params (UI start button)."""
        self.stop()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
        if self._aux_thread is not None:
            self._aux_thread.join(timeout=3)
            self._aux_thread = None
        if self._memory_thread is not None:
            self._memory_thread.join(timeout=3)
            self._memory_thread = None
        if self._network_thread is not None:
            self._network_thread.join(timeout=3)
            self._network_thread = None
        self.running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._aux_thread = threading.Thread(target=self._run_aux, daemon=True)
        self._aux_thread.start()
        self._memory_thread = threading.Thread(target=self._run_memory, daemon=True)
        self._memory_thread.start()
        self._network_thread = threading.Thread(target=self._run_network, daemon=True)
        self._network_thread.start()

    def stop(self):
        self.running = False

    def _run(self):
        try:
            if self.source == "timestats":
                self._run_timestats()
            else:
                self._run_latency()
        except Exception as exc:  # noqa: BLE001
            # Never let a worker exception disappear without reaching the UI.
            self.error = "采集线程异常: %s" % exc
            self.running = False

    def _wait_sample(self, deadline, period):
        """Wait for a sampling deadline, waking promptly on a period change."""
        while self.running and not self.paused and self.interval == period:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            time.sleep(min(0.1, remaining))
        return False

    def _run_aux(self):
        """Poll device metrics independently of FPS reads."""
        deadline = time.monotonic()
        while self.running:
            if self.paused:
                deadline = time.monotonic()
                time.sleep(0.1)
                continue
            period = self.interval
            try:
                if self.collect_power:
                    self._poll_power()
                self._poll_cpu_gpu()
            except ToolError as exc:
                self.error = "设备指标采集失败: %s" % exc
            deadline += period
            if not self._wait_sample(deadline, period):
                deadline = time.monotonic()
            elif deadline < time.monotonic():
                deadline = time.monotonic()

    def _run_memory(self):
        """Keep meminfo and thermal ADB reads off the CPU/GPU clock."""
        deadline = time.monotonic()
        while self.running:
            if self.paused:
                deadline = time.monotonic()
                time.sleep(0.1)
                continue
            period = self.interval
            try:
                self._poll_memory_thermal()
            except Exception as exc:  # noqa: BLE001
                self.error = "内存/温度采集线程异常: %s" % exc
            deadline += period
            if not self._wait_sample(deadline, period):
                deadline = time.monotonic()
            elif deadline < time.monotonic():
                deadline = time.monotonic()

    def _run_network(self):
        """Poll app UID traffic independently so netstats never stalls frame/CPU reads."""
        deadline = time.monotonic()
        while self.running:
            if self.paused:
                self._network_prev = None
                deadline = time.monotonic()
                time.sleep(0.1)
                continue
            period = self.interval
            try:
                self._poll_network()
            except (ToolError, ValueError):
                self.network_available = False
                self._network_prev = None
            deadline += period
            if not self._wait_sample(deadline, period):
                deadline = time.monotonic()
            elif deadline < time.monotonic():
                deadline = time.monotonic()

    def _poll_network(self):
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
        counters = fetch_network_bytes(self.adb, self.serial, self._network_uid)
        if counters is None:
            self.network_available = False
            self._network_prev = None
            return
        now = time.time() * 1000
        current = (now, counters[0], counters[1])
        rates = network_rate_kib(self._network_prev, current)
        self._network_prev = current
        self.network_available = True
        if rates is not None:
            self.network_points.append((now, rates[0], rates[1], counters[0], counters[1]))

    # -- latency 逐帧采集

    def _run_latency(self):
        try:
            period, _ = fetch_latency(self.adb, self.serial, self.layer)
            if period:
                self.refresh_ms = period / 1e6
            deadline = time.monotonic()
            while self.running:
                if self.paused:
                    deadline = time.monotonic()
                    time.sleep(0.1)
                    continue
                try:
                    self._poll_latency()
                    self._maybe_rebind_layer()
                    # SurfaceFlinger latency keeps a short frame ring. Poll it
                    # at least once a second even when slower metrics are chosen.
                    requested = self.interval
                    period = min(requested, 1.0)
                    deadline += period
                    if not self._wait_sample(deadline, requested):
                        deadline = time.monotonic()
                    elif deadline < time.monotonic():
                        deadline = time.monotonic()
                except ToolError as e:
                    self.error = str(e)
                    break
        except ToolError as e:
            self.error = str(e)

    def _poll_latency(self):
        _, frames = fetch_latency(self.adb, self.serial, self.layer)
        pts = present_times(frames, col=self.latency_col)
        wall = time.time() * 1000
        new_pts = [t for t in pts if self.last_present is None or t > self.last_present]
        newest = new_pts[-1] if new_pts else None
        if newest is not None:
            # The ring sometimes mixes old and new timestamps during an
            # Activity/layer transition.  Only the recent ten-second tail
            # belongs to the current live sample.
            new_pts = [t for t in new_pts if newest - t <= 10_000_000_000]
        if new_pts:
            self.warning = None
        for t in new_pts:
            if self.last_present is None:
                self.last_present = t
                continue
            if t > self.last_present:
                ft = (t - self.last_present) / 1e6
                # A wrapped/stale SurfaceFlinger ring can contain a large
                # discontinuity.  It is not a real frame time and would
                # poison P99/Avg FPS for the whole session.
                if ft > 500.0:
                    self.last_present = t
                    continue
                # --latency returns a short history ring.  Preserve the
                # timestamps' spacing instead of assigning the whole ring to
                # the instant at which adb happened to read it.
                sample_wall = wall - ((newest - t) / 1e6 if newest else 0)
                self.frames.append((sample_wall, t, ft))
                self.last_present = t
                self.total_frames += 1
                self._bump_fps_second(sample_wall)
        self._flush_fps_second(wall)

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

    def _bump_fps_second(self, wall_ms):
        sec = int(wall_ms / 1000)
        if self._sec_start is None:
            self._sec_start = sec
            self._sec_count = 1
            return
        if sec == self._sec_start:
            self._sec_count += 1
        else:
            self.fps_points.append((self._sec_start * 1000, self._sec_count))
            self._sec_start = sec
            self._sec_count = 1

    def _flush_fps_second(self, wall_ms):
        """Close elapsed FPS buckets even when the display repeats a buffer.

        A static login screen can enter panel self-refresh, causing
        SurfaceFlinger latency timestamps to stop.  Continuous zero-valued
        buckets accurately communicate that no new frame was presented and
        keep the live chart moving instead of appearing frozen.
        """
        sec = int(wall_ms / 1000)
        if self._sec_start is None:
            self._sec_start = sec
            self._sec_count = 0
            return
        # A corrupt/stale timestamp or a long PC sleep must not enqueue an
        # unbounded number of zero buckets on the UI thread's data path.
        if self._sec_start < sec - 300:
            self._sec_start = sec - 300
            self._sec_count = 0
        while self._sec_start < sec:
            self.fps_points.append((self._sec_start * 1000, self._sec_count))
            self._sec_start += 1
            self._sec_count = 0

    _POWER_WINDOW_S = 10.0   # dumpsys Charge counter 差分窗口（秒）

    def _poll_power(self):
        cur, vol, cap, nxt, src, battery_state = fetch_power(
            self.adb, self.serial, self._power_prev,
            try_sysfs=not self._power_sysfs_failed)
        if src not in ("sysfs", "battery-service"):
            self._power_sysfs_failed = True
        self._power_prev = nxt
        if battery_state and (battery_state["plugged"] or battery_state["status"] == 2):
            self.power_note = "设备正在充电/外接电源，暂停放电功耗计算；拔线后自动恢复"
            self._power_change = None
            self._last_charge = None
            self._bs_prev = None
            return
        self.power_note = None
        # batterystats 模型估算填补：counter 更新极慢（分钟级）时，
        # 用功耗模型估算差分（15s 粒度）保持曲线流动；counter 有精确点时优先用 counter。
        now_s = time.time()
        if src == "dumpsys" and vol and now_s - self._last_bs_s >= 15:
            self._last_bs_s = now_s
            try:
                bs_sum = fetch_bs_uid_sum(self.adb, self.serial)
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
                        self.power_points.append((now_s * 1000.0, ma * 1000.0,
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
                            mw = cur_uA * (b_vol or vol_uV) / 1e9
                            self.power_points.append(
                                (t * 1000, cur_uA, vol_uV, round(mw, 2), cap,
                                 "charge-counter-average"))
                            # 仅真正出了精确点才视为 counter 有数据，暂停估算填补
                            self._last_counter_s = time.time()
                        # dc <= 0（充电/回绕）：丢弃该段基准，不计入后续放电
                self._power_change = (t, charge, vol_uV)
            self._last_charge = charge
            return
        if cur is None:
            if src is None:
                # 设备不支持则自动关闭，不再每轮尝试。功耗是可选的
                # 数据流：OEM 隐藏电池节点时不阻塞 FPS 采集。
                self.collect_power = False
                self.power_note = "设备不开放电池电流与电荷计，功耗不可用"
                self.warning = ("功耗采集不可用，已跳过；FPS/帧时间仍继续采集"
                                "（系统限制读取电池节点）")
            return   # 首次差分只记录基线，下一轮才有电流
        mw = abs(cur) * (vol or 0) / 1e9
        source = "battery-service-current" if src == "battery-service" else "battery-current"
        self.power_points.append((time.time() * 1000, cur, vol or 0,
                                  round(mw, 2), cap, source))

    def _poll_cpu_gpu(self):
        """CPU 各核频率 / CPU 使用率 / GPU 频率与使用率，与帧采集同轮执行。

        GPU 频率与忙碌度分别标记可用性；不可用时定期重试。
        """
        try:
            if not self._chip_fetched:
                self.chip_info = fetch_chip_info(self.adb, self.serial)
                self.cores = (self.chip_info or {}).get("cores") or 8
                self._chip_fetched = True
            freqs, stat_next, usage, core_usage, core_next = fetch_cpu_all(
                self.adb, self.serial, self.cores, self._stat_prev, self._core_stat_prev)
            stat_prev = self._stat_prev
            self._stat_prev = stat_next
            self._core_stat_prev = core_next
            now = time.time() * 1000
            if freqs and any(f is not None for f in freqs):
                self.cpu_freq_points.append((now, freqs))
            if usage is not None:
                self.cpu_usage_points.append((now, round(usage, 1)))
            if any(value is not None for value in core_usage):
                self.cpu_core_usage_points.append((now, core_usage))
            app_next, rss_mb, threads, temp_c, app_threads = fetch_app_metrics(
                self.adb, self.serial, self.pkg)
            self._latest_app_pid = app_next[0] if app_next else None
            self.app_process_available = bool(app_next)
            self._latest_battery_temp = temp_c
            if rss_mb is not None:
                self.app_rss_points.append((now, rss_mb))
            if threads is not None:
                self.app_thread_points.append((now, threads))
            if temp_c is not None:
                self.battery_temp_points.append((now, temp_c))
            total_ticks = sum(stat_next) - sum(stat_prev) if stat_prev and stat_next else 0
            if app_next and app_next[1] is not None and self._app_cpu_prev and self._app_cpu_prev[1] is not None and total_ticks > 0:
                prev_pid, prev_ticks = self._app_cpu_prev
                delta = app_next[1] - prev_ticks
                if app_next[0] == prev_pid and total_ticks > 0 and delta >= 0:
                    pct = delta * 100.0 * self.cores / total_ticks
                    self.app_cpu_points.append((now, round(pct, 1)))
            self._app_cpu_prev = app_next
            if app_next:
                if self._thread_cpu_prev and self._thread_cpu_prev[0] == app_next[0]:
                    thread_cpu = calculate_thread_cpu(
                        self._thread_cpu_prev[1], app_threads, total_ticks, self.cores)
                    if thread_cpu:
                        self.thread_cpu_points.append((now, thread_cpu))
                self._thread_cpu_prev = (app_next[0], app_threads)
                if not app_threads:
                    top_threads = fetch_top_threads(self.adb, self.serial, app_next[0])
                    if top_threads:
                        self.thread_cpu_points.append((now, top_threads))
                        if threads is None:
                            self.app_thread_points.append((now, len(top_threads)))
            else:
                self._thread_cpu_prev = None
            gf, gu = fetch_gpu(self.adb, self.serial,
                               (self.chip_info or {}).get("gpu"))
            self.gpu_freq_available = gf is not None
            self.gpu_usage_available = gu is not None
            self.gpu_available = (gf is not None or gu is not None)
            if gf is not None:
                self.gpu_freq_points.append((now, gf))
            if gu is not None:
                self.gpu_usage_points.append((now, gu))
        except ToolError as exc:
            self.error = "CPU/GPU 采集失败: %s" % exc

    def _poll_memory_thermal(self):
        try:
            try:
                status = fetch_device_status(self.adb, self.serial, self.cores)
                status_t = time.time() * 1000
                for field, points in (("thermal_status", self.thermal_status_points),
                                      ("brightness_pct", self.brightness_points),
                                      ("refresh_hz", self.refresh_points),
                                      ("battery_level", self.battery_level_points)):
                    if status[field] is not None:
                        points.append((status_t, status[field]))
                if any(v is not None for v in status["cpu_limits"]):
                    self.cpu_limit_points.append((status_t, status["cpu_limits"]))
            except ToolError:
                pass  # status is optional; keep memory and temperatures running
            if self._thermal_nodes is None:
                self._thermal_nodes = discover_thermal_nodes(self.adb, self.serial)
            thermal = fetch_thermal(self.adb, self.serial, self._thermal_nodes)
            battery = self._latest_battery_temp
            if battery is None:
                battery = thermal.get("battery")
            if battery is not None or thermal.get("cpu") is not None or thermal.get("gpu") is not None:
                self.thermal_points.append((time.time() * 1000, battery,
                                            thermal.get("cpu"), thermal.get("gpu")))
            # /proc/<pid>/stat 在部分 ROM 上对 shell 不可读；内存仍可由
            # dumpsys meminfo 采集，不能把 CPU ticks 解析成功当作前提。
            pid = self._latest_app_pid or fetch_app_pid(self.adb, self.serial, self.pkg)
            self.app_process_available = bool(pid)
            if pid:
                mem = fetch_meminfo_summary(self.adb, self.serial, pid)
                self.app_memory_available = mem.get("pss") is not None
                if mem.get("pss") is not None:
                    self.app_memory_points.append((time.time() * 1000, mem["pss"],
                                                   mem.get("rss"), mem.get("native"),
                                                   mem.get("graphics"), mem.get("swap_pss"),
                                                   mem.get("vss"), mem.get("gl"),
                                                   mem.get("unknown"), mem.get("gfx"),
                                                   mem.get("private_dirty"), mem.get("private_clean"),
                                                   mem.get("available_memory"), mem.get("java_heap"),
                                                   mem.get("dalvik_heap"), mem.get("dalvik_other"),
                                                   mem.get("stack"), mem.get("cursor"),
                                                   mem.get("ashmem"), mem.get("other_dev")))
            else:
                self.app_memory_available = False
        except ToolError as exc:
            self.error = "内存/温度采集失败: %s" % exc

    # -- timestats 周期聚合

    def _run_timestats(self):
        # Clear once per selected sampling window.
        try:
            deadline = time.monotonic()
            while self.running:
                if not self.paused:
                    try:
                        timestats(self.adb, self.serial, "-clear", "-enable")
                        sample_start = time.time()
                        period = self.interval
                        deadline += period
                        if not self._wait_sample(deadline, period):
                            deadline = time.monotonic()
                            continue
                        out = timestats(self.adb, self.serial, "-dump")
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
                        if deadline < time.monotonic():
                            deadline = time.monotonic()
                    except ToolError as e:
                        self.error = str(e)
                        break
                else:
                    deadline = time.monotonic()
                    time.sleep(0.1)
        finally:
            try:
                timestats(self.adb, self.serial, "-disable")
            except ToolError:
                pass

    # -- 窗口切片与快照（内部保留全量数据，快照时按窗口切）

    def _slice(self, seq, cutoff, all_data):
        items = list(seq)
        if all_data or not cutoff:
            return items
        out = []
        for item in items:
            if item[0] >= cutoff:
                out.append(item)
        return out

    def snapshot(self, all_data=False):
        """组装 /api/data 响应。all_data=True 返回全量（回放/显示全部）。"""
        if self.replay_series is not None:
            return self._replay_snapshot(all_data)
        with self.lock:
            cutoff = (time.time() * 1000 - self.window_s * 1000) if not all_data else 0
            frames = self._slice(self.frames, cutoff, all_data)
            fps_points = self._slice(self.fps_points, cutoff, all_data)
            power_points = self._slice(self.power_points, cutoff, all_data)
            ts_samples = self._slice(self.timestats_samples, cutoff, all_data)
            ft = [f[2] for f in frames]
            fps_ts = [p[0] for p in fps_points]
            fps_v = [p[1] for p in fps_points]
            if len(frames) >= 2:
                elapsed = (frames[-1][0] - frames[0][0]) / 1000
            else:
                elapsed = 0.0
            if self.source in ("timestats", "ios"):
                stats = (summarize_ios_fps(ts_samples, fps_v) if self.source == "ios" else
                         summarize_timestats(ts_samples, self.refresh_ms, fps_v))
                elapsed = max(0.0, ((fps_ts[-1] if fps_ts else time.time() * 1000)
                                     - self.started_at * 1000) / 1000.0)
            else:
                stats = summarize(ft, elapsed, self.refresh_ms, fps_v)
            # 当前 FPS：latency 用最近 1 秒实际呈现帧数（滚动窗口），
            # timestats 用最新一次 dump 的 avg FPS 聚合点。
            if self.source in ("timestats", "ios"):
                fps_current = fps_v[-1] if fps_v else 0.0
            else:
                t_now = time.time() * 1000
                fps_current = round(sum(1 for f in self.frames if f[0] >= t_now - 1000), 1)
            return {
                "source": self.source,
                "meta": {"pkg": self.pkg, "layer": self.layer,
                         "platform": getattr(self, "platform", "android"),
                         "interval": self.interval, "window_s": self.window_s,
                         "refresh_ms": self.refresh_ms},
                "running": self.running,
                "paused": self.paused,
                "error": self.error,
                "warning": self.warning,
                "t0": frames[0][0] if frames else (fps_ts[0] if fps_ts else self.started_at * 1000),
                "elapsed_s": round(elapsed, 2),
                "fps_current": fps_current,
                "chip": self.chip_info,
                "gpu_available": self.gpu_available,
                "gpu_freq_available": self.gpu_freq_available,
                "gpu_usage_available": self.gpu_usage_available,
                "app_process_available": self.app_process_available,
                "app_memory_available": self.app_memory_available,
                "network_available": self.network_available,
                "power_note": self.power_note,
                "series": {
                    "t": [f[0] for f in frames],
                    "ft": ft,
                    "fps_t": fps_ts,
                    "fps": fps_v,
                    "timestats_samples": [list(x) for x in ts_samples],
                    "power": [list(p) for p in power_points],
                    "cpu_freq": [list(x) for x in self._slice(self.cpu_freq_points, cutoff, all_data)],
                    "cpu_core_usage": [list(x) for x in self._slice(self.cpu_core_usage_points, cutoff, all_data)],
                    "cpu_usage": [list(x) for x in self._slice(self.cpu_usage_points, cutoff, all_data)],
                    "app_cpu": [list(x) for x in self._slice(self.app_cpu_points, cutoff, all_data)],
                    "app_rss": [list(x) for x in self._slice(self.app_rss_points, cutoff, all_data)],
                    "app_threads": [list(x) for x in self._slice(self.app_thread_points, cutoff, all_data)],
                    "app_memory": [list(x) for x in self._slice(self.app_memory_points, cutoff, all_data)],
                    "thread_cpu": [list(x) for x in self._slice(self.thread_cpu_points, cutoff, all_data)],
                    "battery_temp": [list(x) for x in self._slice(self.battery_temp_points, cutoff, all_data)],
                    "thermal": [list(x) for x in self._slice(self.thermal_points, cutoff, all_data)],
                    "thermal_status": [list(x) for x in self._slice(self.thermal_status_points, cutoff, all_data)],
                    "brightness": [list(x) for x in self._slice(self.brightness_points, cutoff, all_data)],
                    "refresh_rate": [list(x) for x in self._slice(self.refresh_points, cutoff, all_data)],
                    "battery_level": [list(x) for x in self._slice(self.battery_level_points, cutoff, all_data)],
                    "cpu_limits": [list(x) for x in self._slice(self.cpu_limit_points, cutoff, all_data)],
                    "gpu_freq": [list(x) for x in self._slice(self.gpu_freq_points, cutoff, all_data)],
                    "gpu_usage": [list(x) for x in self._slice(self.gpu_usage_points, cutoff, all_data)],
                    "network": [list(x) for x in self._slice(self.network_points, cutoff, all_data)],
                },
                "stats": stats,
            }

    def _replay_snapshot(self, all_data=False):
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
                          "battery_level", "cpu_limits")}
        gpu_freq = s.get("gpu_freq", [])
        gpu_usage = s.get("gpu_usage", [])
        network = s.get("network", [])
        ts_samples = s.get("timestats_samples", [])
        if not all_data:
            latest = max([seq[-1][0] if seq and isinstance(seq[-1], (list, tuple))
                          else seq[-1] if seq else 0
                          for seq in (t_ms, fps_ts, power, cpu_freq, cpu_core_usage, cpu_usage,
                                      app_cpu, app_rss, app_threads, app_memory, thread_cpu,
                                      ue_threads,
                                      battery_temp, thermal,
                                       gpu_freq, gpu_usage, network, ts_samples) +
                          tuple(status_series.values())])
            cutoff = latest - self.window_s * 1000
            frame_pairs = [(t, value) for t, value in zip(t_ms, ft) if t >= cutoff]
            t_ms = [x[0] for x in frame_pairs]
            ft = [x[1] for x in frame_pairs]
            fps_pairs = [(t, value) for t, value in zip(fps_ts, fps_v) if t >= cutoff]
            fps_ts = [x[0] for x in fps_pairs]
            fps_v = [x[1] for x in fps_pairs]
            power = [p for p in power if p[0] >= cutoff]
            cpu_freq = [p for p in cpu_freq if p[0] >= cutoff]
            cpu_core_usage = [p for p in cpu_core_usage if p[0] >= cutoff]
            cpu_usage = [p for p in cpu_usage if p[0] >= cutoff]
            app_cpu = [p for p in app_cpu if p[0] >= cutoff]
            app_rss = [p for p in app_rss if p[0] >= cutoff]
            app_threads = [p for p in app_threads if p[0] >= cutoff]
            app_memory = [p for p in app_memory if p[0] >= cutoff]
            thread_cpu = [p for p in thread_cpu if p[0] >= cutoff]
            ue_threads = [p for p in ue_threads if p[0] >= cutoff]
            battery_temp = [p for p in battery_temp if p[0] >= cutoff]
            thermal = [p for p in thermal if p[0] >= cutoff]
            status_series = {key: [p for p in seq if p[0] >= cutoff]
                             for key, seq in status_series.items()}
            gpu_freq = [p for p in gpu_freq if p[0] >= cutoff]
            gpu_usage = [p for p in gpu_usage if p[0] >= cutoff]
            network = [p for p in network if p[0] >= cutoff]
            ts_samples = [p for p in ts_samples if p[0] >= cutoff]
        timeline = t_ms or fps_ts
        t0 = timeline[0] if timeline else 0
        elapsed = (timeline[-1] - t0) / 1000 if len(timeline) >= 2 else 0.0
        if self.replay_meta.get("source") == "ios":
            stats = summarize_ios_fps(ts_samples, fps_v)
        elif self.replay_meta.get("source") == "timestats":
            stats = summarize_timestats(ts_samples,
                                        self.replay_meta.get("refresh_ms") or REFRESH_MS_DEFAULT,
                                        fps_v)
        else:
            stats = summarize(ft, elapsed,
                              self.replay_meta.get("refresh_ms") or REFRESH_MS_DEFAULT,
                              fps_v)
        return {
            "source": "replay",
            "meta": self.replay_meta,
            "running": False,
            "paused": False,
            "error": None,
            "warning": None,
            "t0": t0,
            "elapsed_s": round(elapsed, 2),
            "fps_current": fps_v[-1] if fps_v else 0.0,
            "chip": self.replay_meta.get("chip"),
            "gpu_available": self.replay_meta.get("gpu_available"),
            "gpu_freq_available": self.replay_meta.get("gpu_freq_available"),
            "gpu_usage_available": self.replay_meta.get("gpu_usage_available"),
            "app_process_available": self.replay_meta.get("app_process_available"),
            "app_memory_available": self.replay_meta.get("app_memory_available"),
            "network_available": self.replay_meta.get("network_available"),
            "power_note": self.replay_meta.get("power_note"),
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
            "stats": stats,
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
        env = (dict(os.environ, MYPERFDOG_IOS_TRANSPORT="mobdev2")
               if transport == "mobdev2" else None)
        if env is not None:
            env["PYMOBILEDEVICE3_UDID"] = self.serial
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
            message = "未找到 tidevice。请安装可运行的 tidevice，或设置 MYPERFDOG_TIDEVICE 路径"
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
                power_mw = (0.0 if charging else
                            abs(value) * voltage_mv / 1000.0)
                try:
                    capacity = float(values.get("capacity"))
                except (TypeError, ValueError):
                    capacity = None
                source = "ios-battery-charging" if charging else "ios-battery-current"
                self.power_points.append((t_ms, round(value * 1000.0),
                                          round(voltage_mv * 1000.0),
                                          round(power_mw, 2), capacity, source))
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

if getattr(sys, "frozen", False):
    _app_dir = os.path.dirname(os.path.abspath(sys.executable))
    _source_dir = os.path.dirname(_app_dir)
    if (os.path.basename(_app_dir).lower() == "dist" and
            os.path.isfile(os.path.join(_source_dir, "myperfdog_config.json"))):
        _app_dir = _source_dir
else:
    _app_dir = os.path.join(LOCAL_DATA_DIR, "data")
UI_LOG_PATH = os.path.join(_app_dir, "ui_error.log")
CONFIG_PATH = os.path.join(_app_dir, "myperfdog_config.json")
LEGACY_CONFIG_PATH = os.path.join(_app_dir, "fps_config.json")
LOG_PATH = os.path.join(_app_dir, "myperfdog.log")


def write_ui_log(message):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message))
    except OSError:
        pass


def load_config():
    for path in (CONFIG_PATH, LEGACY_CONFIG_PATH):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            continue
    return {}


def save_config(cfg):
    try:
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
                target = save_path or default_session_path(hub.pkg, hub.layer)
                try:
                    meta = {"device": hub.serial, "pkg": hub.pkg, "layer": hub.layer,
                            "source": hub.source, "interval": hub.interval,
                            "window_s": hub.window_s, "started_at": time.strftime("%Y-%m-%d %H:%M:%S")}
                    snap = hub.snapshot()
                    series = {"t_ms": snap["series"]["t"], "frame_ms": snap["series"]["ft"],
                              "fps_ts_ms": snap["series"]["fps_t"], "fps": snap["series"]["fps"],
                              "power": snap["series"]["power"],
                              "timestats_samples": snap["series"].get("timestats_samples", [])}
                    for _key in ("cpu_freq", "cpu_core_usage", "cpu_usage", "app_cpu", "app_rss",
                                 "app_threads", "app_memory", "thread_cpu", "ue_threads",
                                 "battery_temp", "thermal",
                                 "gpu_freq", "gpu_usage"):
                        if snap["series"].get(_key):
                            series[_key] = snap["series"][_key]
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
    columns += ["cpu%d_mhz" % i for i in range(max_cores)]
    columns += ["cpu%d_usage_pct" % i for i in range(max_cores)]
    columns += ["cpu%d_limit_mhz" % i for i in range(max_cores)]
    thread_ids = sorted({int(sample[0]) for row in s.get("thread_cpu", [])
                         for sample in (row[1] if len(row) > 1 else [])})
    for tid in thread_ids:
        columns.extend(("thread_%d_name" % tid, "thread_%d_cpu_pct" % tid))
    rows = {}
    def put(t, key, value):
        rows.setdefault(float(t), {})[key] = value
    for t, fps in zip(s.get("fps_t", []), s.get("fps", [])):
        put(t, "fps", fps)
    for t, ft in zip(s.get("t", []), s.get("ft", [])):
        if ft:  # timestats 的占位 0 不是逐帧时间
            put(t, "frame_time_ms", ft)
    for point in s.get("power", []):
        if len(point) >= 5:
            for key, value in zip(("current_ua", "voltage_uv", "power_mw", "capacity"),
                                  point[1:5]):
                put(point[0], key, value)
            put(point[0], "power_source", point[5] if len(point) >= 6 else "unknown")
    for series_key, csv_key in (("cpu_usage", "cpu_total_pct"),
                                ("app_cpu", app_cpu_column),
                                ("app_rss", "app_rss_mb"),
                                ("app_threads", "app_threads"),
                                ("battery_temp", "battery_temp_c"),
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
        for index, key in enumerate((app_memory_column, "app_rss_mb", "app_native_heap_mb",
                                     "app_graphics_mb", "app_swap_pss_mb", "app_vss_mb",
                                     "app_gl_mb", "app_unknown_mb", "app_gfx_mb",
                                     "app_private_dirty_mb", "app_private_clean_mb",
                                     "device_available_memory_mb", "app_java_heap_mb",
                                     "app_dalvik_heap_pss_mb", "app_dalvik_other_pss_mb",
                                     "app_stack_pss_mb", "app_cursor_pss_mb",
                                     "app_ashmem_pss_mb", "app_other_dev_pss_mb"), start=1):
            if index < len(row) and row[index] is not None:
                put(row[0], key, row[index])
    for row in s.get("network", []):
        for index, key in enumerate(("network_rx_kib_s", "network_tx_kib_s",
                                     "network_rx_total_bytes", "network_tx_total_bytes"), start=1):
            if index < len(row) and row[index] is not None:
                put(row[0], key, row[index])
    for row in s.get("thermal", []):
        for index, key in enumerate(("battery_temp_c", "cpu_temp_c", "gpu_temp_c"), start=1):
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
        for t, row in rows.items():
            if start <= t and (end is None or t < end):
                for key, value in fields:
                    row[key] = value
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(columns)
    for t in sorted(rows):
        writer.writerow([t] + [rows[t].get(key, "") for key in columns[1:]])
    return out.getvalue()


def summarize_interval_series(series, t0, t1):
    """对选中区间内的辅助指标按真实采样点计算平均、最小、最大。"""
    result = {}
    for key in ("cpu_usage", "app_cpu", "gpu_freq", "gpu_usage",
                "battery_temp", "app_rss", "app_threads", "power",
                "thermal_status", "brightness", "refresh_rate", "battery_level"):
        value_index = 3 if key == "power" else 1
        values = [float(row[value_index]) for row in series.get(key, [])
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
                                                "app_other_dev")),
                              ("network", ("network_rx", "network_tx")),
                              ("ue_threads", ("ue_game", "ue_render", "ue_rhi",
                                              "ue_async", "ue_taskgraph")),
                              ("thermal", ("temp_battery", "temp_cpu", "temp_gpu"))):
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
        self._hover_x = None
        self.t = []
        self.values = []
        self.series2 = None
        self.series3 = None    # 第三数据列（功耗图电压 mV）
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

    def set_data(self, t, values, refresh_ms=REFRESH_MS_DEFAULT, series2=None, series3=None):
        self.t = list(t or [])
        self.values = list(values or [])
        self.refresh_ms = refresh_ms or REFRESH_MS_DEFAULT
        self.series2 = series2
        self.series3 = series3
        self.multi_values = None
        self.redraw()

    def set_multi_data(self, t, series_list, refresh_ms=REFRESH_MS_DEFAULT):
        """多系列数据：series_list 为 list[list]，与 __init__ 的 multi 标签一一对应。"""
        self.t = list(t or [])
        self.values = []
        self.series2 = None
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
        digits = 0 if unit == "MHz" or self.title == "FPS" else 1
        return ("%%.%df%%s" % digits) % (float(value), unit)

    def _selection_lines(self):
        if self.selected_range is None:
            return []
        start, end = self.selected_range
        unit = "" if self.title == "系统热状态" else self._short_unit().strip()
        lines = []

        def add(name, values, value_unit):
            samples = []
            for t, value in zip(self.t, values):
                if not start <= t <= end or value is None:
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
                lines.append("%s  均%s  低%s  高%s%s" % (
                    name, pattern % (sum(samples) / len(samples)),
                    pattern % min(samples), pattern % max(samples), value_unit))

        if self.multi:
            for index, values in enumerate(self.multi_values or []):
                name = self.multi[index][0] if index < len(self.multi) else "系列%d" % (index + 1)
                add(name, values, unit)
        else:
            add(self.title if self.title != "功耗 / 电流" else "功耗", self.values, unit)
            if self.title == "功耗 / 电流":
                add("电流", self.series2 or [], "mA")
                add("电压", self.series3 or [], "mV")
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
        canvas.create_text(box_x + 6, box_y + 4, anchor="nw",
                           text="选中 %.1fs · 均/低/高" % ((end - start) / 1000.0),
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
                if self.title == "功耗 / 电流":
                    _ma = 0.0
                    if self.series2 and len(self.series2) > len(self.values) - 1:
                        _last2 = self.series2[len(self.values) - 1]
                        if _last2 is not None:
                            _ma = float(_last2)
                    _mv = 0.0
                    if self.series3 and len(self.series3) > len(self.values) - 1:
                        _last3 = self.series3[len(self.values) - 1]
                        if _last3 is not None:
                            _mv = float(_last3)
                    _cur = "%.0fmW · %.0fmA · %.0fmV" % (float(_lv), _ma, _mv)
                else:
                    _cur = self._format_chart_value(_lv)
                c.create_text(right, 8, anchor="ne", text=_cur,
                              fill=self.color, font=CHART_VALUE_FONT)
        if not self.values or not self.t:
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
            ymax = min(max(ymax, 5.0), 60.0)   # Y 轴封顶 60（60FPS 游戏曲线更清晰）
        elif self.title == "FrameTime":
            ymax = min(max(ymax, 50.0), 250.0)
        elif self.title == "功耗 / 电流":
            ymax = max(ymax, 5000.0)   # mW 固定合理上限（PerfDog 风格刻度）

        # Grid and labels.
        for i in range(5):
            yv = ymin + (ymax - ymin) * i / 4.0
            y = self._value_for(yv, ymin, ymax, top, bottom)
            c.create_line(left, y, right, y, fill="#252b34")
            c.create_text(left - 7, y, anchor="e", text="%.0f" % yv,
                          fill="#7c8694", font=("Segoe UI", 8))
        c.create_line(left, bottom, right, bottom, fill="#46505d")
        origin = self._time_extent()[0]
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
        coords = []
        for x, yv in draw_points:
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
        # 功耗全 0（满电插电无电流信号）时给出原因提示
        if (self.title == "功耗 / 电流" and max(numeric) < 1.0 and
                "充电" not in (self.hint or "")):
            c.create_text((left + right) / 2, (top + bottom) / 2,
                          text="无有效功耗信号（满电插电时电流为 0）", fill="#8a94a3",
                          font=("Segoe UI", 9))
        # 功耗/电流第二轴（mA）
        if self.series2 and self.title == "功耗 / 电流":
            second = [(self.t[i], self.series2[i]) for i in range(min(len(self.t), len(self.series2)))
                      if self.t[i] is not None and xlo <= self.t[i] <= xhi]
            if second:
                svals = [float(p[1]) for p in second]
                slo, shi = min(0.0, min(svals)), max(svals)
                if shi <= slo:
                    shi = slo + 1.0
                coords2 = []
                for x, yv in self._downsample(second, max(40, int(right - left))):
                    coords2.extend((self._x_for(x, xlo, xhi, left, right),
                                    self._value_for(float(yv), slo, shi, top, bottom)))
                if len(coords2) >= 4:
                    c.create_line(*coords2, fill="#4e8cff", width=1.5, dash=(4, 2))
                c.create_text(right, top - 1, anchor="ne", text="电流 mA",
                              fill="#4e8cff", font=("Segoe UI", 8))
        # 功耗/电流电压曲线（mV，画在主轴上，左上角图例）
        if self.series3 and self.title == "功耗 / 电流":
            third = [(self.t[i], self.series3[i]) for i in range(min(len(self.t), len(self.series3)))
                     if self.t[i] is not None and xlo <= self.t[i] <= xhi]
            if third:
                coords3 = []
                for x, yv in self._downsample(third, max(40, int(right - left))):
                    coords3.extend((self._x_for(x, xlo, xhi, left, right),
                                    self._value_for(float(yv), ymin, ymax, top, bottom)))
                if len(coords3) >= 4:
                    c.create_line(*coords3, fill="#c68bff", width=1.2)
                c.create_text(left, top - 1, anchor="nw", text="电压 mV",
                              fill="#c68bff", font=("Segoe UI", 8))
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
            c.create_oval(hx - 3, self._value_for(float(hit[1]), ymin, ymax, top, bottom) - 3,
                          hx + 3, self._value_for(float(hit[1]), ymin, ymax, top, bottom) + 3,
                          fill=self.color, outline="#ffffff")
            tip = "%+.1fs  %s" % (max(0.0, (hit[0] - origin) / 1000.0),
                                    self._format_chart_value(hit[1]))
            if self.title == "功耗 / 电流":
                i2 = next((i for i in range(min(len(self.t), len(self.series2 or [])))
                           if self.t[i] == hit[0]), None)
                if i2 is not None:
                    _ma = float(self.series2[i2]) if i2 < len(self.series2 or []) else 0.0
                    _mv = (float(self.series3[i2]) if self.series3 and i2 < len(self.series3) else 0.0)
                    tip = "%+.1fs  %.0fmA · %.0fmV · %.1fmW" % (
                        max(0.0, (hit[0] - origin) / 1000.0), _ma, _mv, float(hit[1]))
            tip_w = 8 + len(tip) * 7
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
        origin = self._time_extent()[0]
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
            coords = []
            for x, yv in draw:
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
        self.cfg = load_config()
        _base_dir = os.path.dirname(os.path.abspath(CONFIG_PATH))
        self.data_dir = self.cfg.get("data_dir") or os.path.join(_base_dir, "sessions")
        old_default = os.path.join(os.path.dirname(_base_dir), "FPSMonitor", "sessions")
        if os.path.normcase(os.path.normpath(self.data_dir)) == os.path.normcase(os.path.normpath(old_default)):
            self.data_dir = os.path.join(_base_dir, "sessions")
        try:
            os.makedirs(self.data_dir, exist_ok=True)
        except OSError:
            self.data_dir = _base_dir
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
        self.root.title("MyPerfdog · Android 性能分析")
        icon_dir = getattr(sys, "_MEIPASS", os.path.join(PROJECT_DIR, "assets"))
        icon_path = os.path.join(icon_dir, "myperfdog.ico")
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
            filetypes=(("MyPerfdog 会话", "*.json"), ("所有文件", "*.*")))
        if path:
            self._open_history_file(path)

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
        self.root.title("MyPerfdog · 历史记录 · %s" % os.path.basename(path))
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
        self.root.title("MyPerfdog · Android 性能分析")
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
        self.root.bind("<Configure>", self._resize_sidebar, add="+")

        header = ttk.Frame(side_inner)
        header.pack(fill="x", pady=(0, 5))
        header_top = ttk.Frame(header)
        header_top.pack(fill="x")
        ttk.Label(header_top, text="MyPerfdog", style="SidebarTitle.TLabel").pack(side="left")
        self.time_var = tk.StringVar(value=time.strftime("%H:%M:%S"))
        ttk.Label(header_top, textvariable=self.time_var, style="Muted.TLabel").pack(side="right")
        self.tag_window = ttk.Label(header, text="窗口: -", style="Muted.TLabel")
        self.tag_window.pack(anchor="w")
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
        metrics = (("fps_now", "当前 FPS"), ("avg_fps", "Avg FPS"),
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
                                           ("power", "整机功耗"),
                                           ("battery_temp", "温度 B/C/G"),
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
        self.power_chart = NativeChart(tk, charts_inner, "功耗 / 电流", "mW",
                                       height=CHART_HEIGHT, color="#ff9d3d",
                                       view=self.view_state, ttk=ttk,
                                       on_tag=self._add_tag, tags=self.chart_tags)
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
                                      multi=[("电池", "#ff6b6b"), ("CPU最高", "#ff9d3d"),
                                             ("GPU最高", "#c792ea")])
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
                                        multi=[("Memory (PSS)", "#e050d1"),
                                               ("SwapMemory (PSS)", "#78b42d"),
                                               ("PrivateDirty", "#ff8c48"),
                                               ("PrivateClean", "#46c6c1"),
                                               ("VirtualMemory", "#5687e5"),
                                               ("AvailableMemory (整机)", "#e2ae37"),
                                               ("JavaHeap (PSS)", "#ae6de3")])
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
        charts = (self.fps_chart, self.power_chart, self.cpu_chart, self.cpu_limit_chart,
                  self.cpu_usage_chart, self.cpu_core_chart, self.app_cpu_chart,
                  self.gpu_freq_chart, self.gpu_usage_chart, self.network_chart,
                  self.temp_chart, self.thermal_status_chart,
                  self.brightness_chart, self.refresh_chart, self.battery_level_chart,
                  self.memory_chart,
                  self.memory_breakdown_chart, self.vss_chart, self.threads_chart)
        self.charts = charts
        chart_items = (
            ("fps", self.fps_chart), ("power", self.power_chart),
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
            ("thread_cpu", self.threads_chart))
        self.chart_by_id = dict(chart_items)
        defaults = [key for key, _chart in chart_items]
        saved_order = self.cfg.get("chart_order")
        self.chart_order = ([("thread_cpu" if key == "ue_threads" else key)
                             for key in saved_order
                             if ("thread_cpu" if key == "ue_threads" else key) in self.chart_by_id]
                            if isinstance(saved_order, list) else [])
        self.chart_order = list(dict.fromkeys(self.chart_order))
        self.chart_order += [key for key in defaults if key not in self.chart_order]
        saved_visible = self.cfg.get("chart_visible")
        if isinstance(saved_visible, dict) and "thread_cpu" not in saved_visible:
            saved_visible["thread_cpu"] = saved_visible.get("ue_threads", True)
        self.chart_visible = {key: saved_visible.get(key, True) is not False
                              if isinstance(saved_visible, dict) else True
                              for key in defaults}
        self.empty_charts_label = ttk.Label(
            charts_inner, text="所有图表已隐藏。点击左侧「图表管理」重新显示。",
            style="Muted.TLabel")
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
            self.sidebar_scroll.master.configure(width=max(160, min(220, int(event.width * 0.11))))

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

    def _apply_chart_layout(self):
        for chart in self.charts:
            chart.canvas.pack_forget()
            chart.scrollbar.pack_forget()
        self.empty_charts_label.pack_forget()
        shown = 0
        for key in self.chart_order:
            if not self.chart_visible[key]:
                continue
            chart = self.chart_by_id[key]
            chart.canvas.pack(fill="both", expand=True, padx=2, pady=(0, 2))
            chart.scrollbar.pack(fill="x", padx=2, pady=(0, 4))
            chart.redraw()
            shown += 1
        if not shown:
            self.empty_charts_label.pack(anchor="w", padx=12, pady=12)
        self.chart_scroll.yview_moveto(0)

    def _refresh_chart_manager(self, selected=None):
        box = self._chart_manager_list
        if box is None or not box.winfo_exists():
            return
        if selected is None:
            current = box.curselection()
            selected = current[0] if current else 0
        box.delete(0, "end")
        for key in self.chart_order:
            chart = self.chart_by_id[key]
            box.insert("end", "%s  %s" %
                       ("☑" if self.chart_visible[key] else "☐", chart.title))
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
        win.title("图表显示与排序")
        win.geometry("390x515")
        win.minsize(330, 390)
        win.configure(bg="#111419")
        frame = self.ttk.Frame(win, padding=12)
        frame.pack(fill="both", expand=True)
        self.ttk.Label(frame, text="拖动图表排序；双击切换显示。").pack(anchor="w")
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

    def _set_all_charts(self, visible):
        for key in self.chart_order:
            self.chart_visible[key] = visible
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
        info = (self.hub.chip_info if self.hub.serial == serial else None)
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

    def _ios_wifi_connect(self, serial):
        """Enable Apple's paired Wi-Fi transport and confirm this iPhone is visible."""
        self.status_var.set("正在检查 iOS 无线连接…")
        self.error_var.set("")

        def work():
            tool = available_ios_modern_tool()
            if not tool:
                raise ToolError("缺少 MyPerfdogIOS 采集组件")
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

    def _load_devices(self, *, retry=None):
        """刷新设备，Android 断线时可指定要重试一次的操作（start 或 packages）。"""
        self.status_var.set("设备已断开，正在重新连接…" if retry else "正在读取设备…")
        preferred_serial = self._serial() or self._preferred_serial
        preferred_id = self._preferred_device_id
        known_wifi = dict(self._known_wifi_targets)
        # Android 断线重试时保留已有的 iOS 选项，避免再等一次 Bonjour 扫描。
        existing_ios = {label: serial for label, serial in self._device_map.items()
                        if self._device_platforms.get(serial) == "ios"}

        def work():
            ios_preferred = bool(re.fullmatch(r"[0-9a-fA-F-]{24,}", preferred_serial or ""))
            try:
                devs = get_devices(self.adb)
                adb_error = None
            except (OSError, ToolError) as exc:
                devs, adb_error = [], str(exc)
            if not adb_error and not ios_preferred and preferred_serial not in devs:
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
            labels = []
            mapping = {}
            identities = {}
            platforms = {}
            for d in devs:
                model = ""
                try:
                    identities[d] = adb_device_id(self.adb, d)
                except ToolError as exc:
                    if adb_disconnected(exc):
                        continue
                    identities[d] = d
                try:
                    model = adb_shell(self.adb, d, ["getprop", "ro.product.marketname"],
                                      timeout=8).strip()
                except ToolError:
                    pass
                if not model:
                    try:
                        model = adb_shell(self.adb, d, ["getprop", "ro.product.model"],
                                          timeout=8).strip()
                    except ToolError:
                        pass
                label = ("%s · %s" % (d, model)) if model else d
                mapping[label] = d
                platforms[d] = "android"
                labels.append(label)
            ios_error = None
            ios_labels = existing_ios
            if not retry:
                ios_labels = {}
                try:
                    ios_devices = list_ios_devices(self.ios_tool)
                except (ToolError, ValueError, OSError) as exc:
                    ios_devices, ios_error = [], str(exc)
                for device in ios_devices:
                    udid = str(device["udid"])
                    name = device.get("name") or device.get("market_name") or "iPhone/iPad"
                    version = device.get("product_version") or ""
                    connection = ("无线" if device.get("connection_type") == "Network"
                                  else "USB")
                    label = "iOS %s · %s %s · %s" % (connection, name, version, udid[:8])
                    ios_labels[label] = udid
            for label, udid in ios_labels.items():
                labels.append(label)
                mapping[label] = udid
                identities[udid] = udid
                platforms[udid] = "ios"
            return labels, mapping, identities, platforms, adb_error, ios_error
        def done(result, error):
            # 等待连接期间若用户已切换手机，不在新手机上执行原来的启动请求。
            same_device = preferred_id == self._preferred_device_id
            self._devices_loaded(result, error, retry=retry if same_device else None)
        self._async(work, done)

    def _devices_loaded(self, result, error, *, retry=None):
        if error:
            self.status_var.set("设备读取失败")
            self.error_var.set(error)
            return
        labels, mapping, identities, platforms, adb_error, ios_error = result
        wanted_serial = self._serial() or self._preferred_serial
        match = match_device_label(mapping, identities, wanted_serial, self._preferred_device_id)
        self._device_map = mapping
        self._device_ids = identities
        self._device_platforms = platforms
        self.device_combo["values"] = labels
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
            self.status_var.set("原设备未连接；已发现 %d 台设备，请选择" % len(labels))
            if not labels:
                self.error_var.set("；".join(x for x in (adb_error, ios_error) if x)[:220])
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
        self.status_var.set("正在读取应用包…")
        if (self._device_platforms.get(serial) == "ios" or
                re.fullmatch(r"[0-9a-fA-F-]{24,}", serial)):
            self._async(lambda: list_ios_packages(serial, self.ios_tool), self._packages_loaded)
        else:
            def done(packages, error):
                if serial != self._serial():
                    return
                if reconnect and error and adb_disconnected(error):
                    self._load_devices(retry="packages")
                    return
                self._packages_loaded(packages, error)
            self._async(lambda: list_packages(self.adb, serial), done)

    def _packages_loaded(self, packages, error):
        if error:
            self.status_var.set("应用包读取失败")
            self.error_var.set(error)
            return
        self.pkg_combo["values"] = packages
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
        layer = self.hub.layer if self.explicit_layer and not pkg else ""
        if not serial:
            if reconnect and self._preferred_serial and (
                    ":" in self._preferred_serial or self._preferred_device_id in self._known_wifi_targets):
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
            return found, last_err, selected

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
            found, last_err, selected = result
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
                raise ToolError("iOS 17+ 需要随程序分发的 MyPerfdogIOS 文件夹；"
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
                    self.save_path = os.path.join(self.data_dir, default_session_path(pkg, ""))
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

    def _begin_collection(self, serial, pkg, layer, source, latency_col=2):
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
                self.save_path = os.path.join(self.data_dir, default_session_path(pkg, layer))
            self.hub.paused = False
            self.pause_text.set("暂停")
            self.hub.configure(source=source, serial=serial, pkg=pkg, layer=layer,
                               interval=self._interval_seconds(), latency_col=latency_col)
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
        self.hub.paused = not self.hub.paused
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
        snap = self.hub.snapshot(all_data=self.full_var.get())
        series = snap["series"]
        ft = [series["ft"][i] for i, t in enumerate(series["t"])
              if t0 <= t <= t1 and i < len(series["ft"])]
        fps = [series["fps"][i] for i, t in enumerate(series["fps_t"])
               if t0 <= t <= t1 and i < len(series["fps"])]
        refresh = snap["meta"].get("refresh_ms") or REFRESH_MS_DEFAULT
        source = snap["meta"].get("source") if snap["source"] == "replay" else snap["source"]
        if source == "ios":
            samples = [p for p in series.get("timestats_samples", []) if t0 <= p[0] <= t1]
            stats = summarize_ios_fps(samples, fps)
        elif source == "timestats":
            samples = [p for p in series.get("timestats_samples", []) if t0 <= p[0] <= t1]
            stats = summarize_timestats(samples, refresh, fps)
        else:
            stats = summarize(ft, max((t1 - t0) / 1000.0, 0.0), refresh, fps)
        frame_text = str(stats["frames"]) if stats.get("frames_known", True) else "未知"
        fps_details = ["帧%s · Avg %.1f FPS" % (frame_text, stats["avg_fps"])]
        shares = fps_threshold_shares(fps)
        for threshold, share in zip((18, 25), shares or (None, None)):
            fps_details.append("FPS≥%d %s（采样点）" % (
                threshold, "%.1f%%" % share if share is not None else "--"))
        if stats.get("p95_frame_ms") is not None:
            fps_details.append("帧耗时 P95 %.1fms" % stats["p95_frame_ms"])
        if source == "ios":
            fps_details.append("iOS Core Animation 采样；逐帧 Jank 不可用")
        else:
            fps_details.append("Jank %s · BigJank %s · Drop %s" % (
                stats.get("jank", 0), stats.get("big_jank", 0), stats.get("drop", 0)))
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
                                   [("Memory (PSS)", "#e050d1"),
                                    ("SwapMemory (PSS)", "#78b42d"),
                                    ("PrivateDirty", "#ff8c48"),
                                    ("PrivateClean", "#46c6c1"),
                                    ("VirtualMemory", "#5687e5"),
                                    ("AvailableMemory (整机)", "#e2ae37"),
                                    ("JavaHeap (PSS)", "#ae6de3")])
        self.memory_chart.title = "iOS 应用内存" if ios else "Memory Usage"
        self.gpu_usage_chart.title = "整机 GPU 使用率" if ios else "GPU 使用率"
        self.network_chart.title = "Network（iOS 应用进程）" if ios else "Network（应用 UID）"
        self.fps_chart.hint = ("iOS Core Animation 屏幕 FPS；不是目标应用逐帧帧耗时"
                               if ios else None)

    def _refresh_snapshot(self):
        if self._closed:
            return
        try:
            snap = self.hub.snapshot(all_data=self.full_var.get())
            self.mark_button.configure(state="normal" if snap.get("running") else "disabled")
            s = snap["series"]
            st = snap["stats"]
            self.metric_vars["fps_now"].set(str(snap.get("fps_current", "-")))
            self.metric_vars["avg_fps"].set(str(st["avg_fps"]))
            self.metric_vars["frames"].set(str(st["frames"]) if st.get("frames_known", True)
                                            else "--")
            self.metric_vars["time"].set(fmt_hms(snap["elapsed_s"]))
            meta = snap.get("meta") or {}
            platform = meta.get("platform", "ios" if meta.get("source") == "ios" else
                                "ios" if snap.get("source") == "ios" else "android")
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
                    self.status_var.set("设备断开，正在自动查找无线连接")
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
                if platform == "ios" and s.get("fps_t"):
                    self.error_var.set("")
                self.status_var.set("已暂停" if snap.get("paused") else "正在采集")
            else:
                self.status_var.set("已停止")
            refresh = meta.get("refresh_ms") or REFRESH_MS_DEFAULT
            self.view_state.default_span_ms = max(
                float(getattr(self.hub, "window_s", None) or 300.0) * 1000.0, 1000.0)
            # 所有图表用这份快照的同一时间边界；各指标采样时刻并不相同。
            time_bounds = []
            for key, points in s.items():
                if key in ("ft", "fps") or not points:
                    continue
                if key in ("t", "fps_t"):
                    time_bounds.append((points[0], points[-1]))
                elif isinstance(points[0], (list, tuple)):
                    time_bounds.append((points[0][0], points[-1][0]))
            self.view_state.data_start_ms = (min(first for first, _last in time_bounds)
                                             if time_bounds else None)
            self.view_state.data_end_ms = (max(last for _first, last in time_bounds)
                                           if time_bounds else None)

            def _safe_set(tag, fn):
                # 单个图表更新异常不影响其它图表（避免一处报错导致后面全部停更）
                try:
                    fn()
                except Exception as exc:  # noqa: BLE001
                    self.error_var.set("%s: %s" % (tag, exc))
                    _log_ui_error("图表:" + tag, exc)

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
            self.aux_vars["battery_temp"].set(
                " · ".join("%s %s" % (label, "%.1f" % value if value is not None else "--")
                           for label, value in zip(("B", "C", "G"), temp_values)) + " °C"
                if any(value is not None for value in temp_values) else "--")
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
            power_fresh = (snap.get("source") == "replay" or
                           (powers and time.time() * 1000.0 - powers[-1][0] <= 30000))
            if powers and power_fresh and not snap.get("power_note"):
                suffix = {"batterystats-estimate": " 估算",
                          "charge-counter-average": " 平均"}.get(
                              powers[-1][5] if len(powers[-1]) >= 6 else None, "")
                self.aux_vars["power"].set("%.0f mW%s" % (powers[-1][3], suffix))
            else:
                self.aux_vars["power"].set("--")
            if powers:
                last_t = powers[-1][0]
                stale = (time.time() * 1000.0 - last_t) / 1000.0 if snap.get("source") != "replay" else 0
                self.power_chart.suppress_current = bool(snap.get("power_note") or stale > 30)
                source = powers[-1][5] if len(powers[-1]) >= 6 else None
                source_text = {
                    "battery-current": "电池电流实测（整机）",
                    "battery-service-current": "系统即时电流（整机）",
                    "charge-counter-average": "电荷计周期平均（整机）",
                    "batterystats-estimate": "系统模型估算（整机）",
                    "ios-battery-current": "iOS 电池电流（整机）；传感器更新可能慢于采样周期",
                    "ios-battery-charging": "iPhone 正在充电；电流有值，放电功耗不适用",
                }.get(source, "历史数据来源未标记")
                if snap.get("power_note"):
                    self.power_chart.hint = snap["power_note"]
                elif stale > 30:
                    self.power_chart.hint = ("电池计更新中 · 距上次更新 %.0fs（低负载时更新间隔可达 1-2 分钟）" % stale)
                else:
                    self.power_chart.hint = source_text
                _safe_set("功耗", lambda: self.power_chart.set_data(
                    [p[0] for p in powers], [p[3] for p in powers],
                    refresh, [p[1] / 1000.0 for p in powers],
                    [p[2] / 1000.0 for p in powers]))
            else:
                self.power_chart.suppress_current = True
                self.power_chart.hint = (snap.get("power_note") or
                                         "等待电池计首次更新（低负载时可达 1-2 分钟）")
                _safe_set("功耗", lambda: self.power_chart.set_data([], [], refresh))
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
            _safe_set("Network", lambda: self.network_chart.set_multi_data(
                [r[0] for r in network],
                [[r[i] if len(r) > i else None for r in network] for i in (1, 2)], refresh))
            self.network_chart.hint = (None if network else
                                       "等待目标应用进程网络统计" if platform == "ios" else
                                       "等待应用 UID 网络计数器；首次采样仅建立基线")
            _safe_set("设备温度", lambda: self.temp_chart.set_multi_data(
                [r[0] for r in thermal] if thermal else [r[0] for r in temp],
                [[r[i] if len(r) > i else None for r in thermal] for i in range(1, 4)]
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
            usage_columns = (1,) if platform == "ios" else (1, 5, 10, 11, 6, 12, 13)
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
        meta = dict(self.hub.replay_meta or {})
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
        for key, value in (("chip", self.hub.chip_info),
                           ("gpu_available", self.hub.gpu_available),
                           ("gpu_freq_available", self.hub.gpu_freq_available),
                           ("gpu_usage_available", self.hub.gpu_usage_available),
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
        selected = slice_session_series(series, t0, t1)
        if not any(selected.values()):
            return None
        meta["selected_range_ms"] = [t0, t1]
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
<title>MyPerfdog</title>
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
    <h1>MyPerfdog</h1>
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
    <div class="card"><div class="k">Jank</div><div class="v" id="cJank">-</div></div>
    <div class="card"><div class="k">BigJank</div><div class="v" id="cBig">-</div></div>
    <div class="card"><div class="k">Drop</div><div class="v" id="cDrop">-</div></div>
    <div class="card"><div class="k">总帧数</div><div class="v" id="cFrames">-</div></div>
    <div class="card"><div class="k">时长</div><div class="v" id="cTime">-</div></div>
    <div class="card sel"><div class="k">选中区间(拖选)</div><div class="v" id="cSel" style="font-size:13px;">未选择</div></div>
  </div>

  <div class="panel"><h2>FPS（1s 聚合点，同 PerfDog 口径；蓝色区间为鼠标拖选区域）</h2><div id="fpsChart" class="chart" style="height:240px;"></div></div>
  <div class="panel"><h2>FrameTime（逐帧上屏间隔 ms，红线=帧预算，橙线=2×预算）</h2><div id="ftChart" class="chart" style="height:200px;"></div></div>
  <div class="panel"><h2>功耗 / 电流（mW 与 mA，来自系统电池节点）</h2><div id="pwChart" class="chart" style="height:220px;"></div></div>

  <div class="ctrl">
    <label>刷新间隔</label>
    <select id="intervalSel"><option value="500">0.5s</option><option value="1000" selected>1s</option><option value="2000">2s</option><option value="5000">5s</option></select>
    <button id="btnPause">暂停</button>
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
  var refreshMs = 16.7;
  var fpsChart = echarts.init(document.getElementById('fpsChart'));
  var ftChart = echarts.init(document.getElementById('ftChart'));
  var pwChart = echarts.init(document.getElementById('pwChart'));
  window.addEventListener('resize', function () { fpsChart.resize(); ftChart.resize(); pwChart.resize(); });

  function pct(arr, p) {
    if (!arr.length) return 0;
    var s = arr.slice().sort(function (a, b) { return a - b; });
    return s[Math.min(s.length - 1, Math.round(p / 100 * (s.length - 1)))];
  }
  function intervalStats(ft) {
    var jank = 0, big = 0, slow = 0;
    ft.forEach(function (t) {
      if (t > 2 * refreshMs) jank++;
      if (t > 125) big++;
      if (t >= 50) slow++;
    });
    return {
      n: ft.length,
      avg: ft.length ? (1000 * ft.length / ft.reduce(function (a, b) { return a + b; }, 0)) : 0,
      p95: pct(ft, 95), p99: pct(ft, 99),
      jank: jank, big: big, slow: slow
    };
  }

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
    o.series = [{ name: 'FPS', type: 'line', showSymbol: false, smooth: true,
      data: v.map(function (x, i) { return [t[i], x]; }),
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
        { yAxis: 16.7, lineStyle: { color: 'rgba(245,63,63,0.55)', type: 'dashed' }, label: { color: '#f53f3f', formatter: '16.7' } },
        { yAxis: 33.4, lineStyle: { color: 'rgba(255,125,0,0.55)', type: 'dashed' }, label: { color: '#ff7d00', formatter: '33.4' } }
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
      currentSource = d.source;
      document.getElementById('tagSource').textContent = '源: ' + d.source;
      document.getElementById('tagLayer').textContent = '图层: ' + (d.meta.layer || d.meta.pkg || '-');
      document.getElementById('tagWindow').textContent = '窗口: ' + (d.meta.window_s || '-') + 's';
      document.getElementById('cAvg').textContent = d.stats.avg_fps;
      document.getElementById('cP95').textContent = d.stats.p95_frame_ms + 'ms';
      document.getElementById('cP99').textContent = d.stats.p99_frame_ms + 'ms';
      document.getElementById('cJank').textContent = d.stats.jank;
      document.getElementById('cBig').textContent = d.stats.big_jank;
      document.getElementById('cDrop').textContent = d.stats.drop;
      document.getElementById('cFrames').textContent = d.stats.frames;
      document.getElementById('cTime').textContent = d.elapsed_s + 's';
      refreshMs = d.meta.refresh_ms || 16.7;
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
    this.textContent = paused ? '继续' : '暂停';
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
    var areas = (e.batch && e.batch[0] && e.batch[0].areas) || e.areas;
    if (!areas || !areas.length || !areas[0].coordRange) { document.getElementById('cSel').textContent = '未选择'; return; }
    var r = areas[0].coordRange, t0 = Math.min(r[0], r[1]), t1 = Math.max(r[0], r[1]);
    var ft = [], fpsN = 0, fps18 = 0, fps25 = 0;
    for (var i = 0; i < all.t.length; i++) {
      if (all.t[i] >= t0 && all.t[i] <= t1) ft.push(all.ft[i]);
    }
    for (var j = 0; j < all.fps_t.length; j++) {
      if (all.fps_t[j] >= t0 && all.fps_t[j] <= t1 && Number.isFinite(all.fps[j])) {
        fpsN++;
        if (all.fps[j] >= 18) fps18++;
        if (all.fps[j] >= 25) fps25++;
      }
    }
    var s = intervalStats(ft);
    var sec = (t1 - t0) / 1000;
    document.getElementById('cSel').innerHTML =
      (sec > 0 ? sec.toFixed(1) + 's | ' : '') +
      '帧' + s.n + ' | Avg ' + s.avg.toFixed(1) +
      ' | FPS≥18 ' + (fpsN ? (fps18 * 100 / fpsN).toFixed(1) + '%' : '--') +
      ' | FPS≥25 ' + (fpsN ? (fps25 * 100 / fpsN).toFixed(1) + '%' : '--') +
      ' | P95 ' + s.p95.toFixed(1) + 'ms | P99 ' + s.p99.toFixed(1) + 'ms' +
      ' | Jank ' + s.jank + ' | Big ' + s.big;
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

def collect_latency(adb, serial, layer, duration, interval, out_path):
    """latency 模式：周期采样 --latency，差分出新帧，输出实时 FPS 曲线 + 汇总。"""
    interval = min(normalize_sample_interval(interval), 1.0)
    print("采集图层: %s" % layer)
    print("目标时长: %ss, 采样间隔: %ss" % (duration, interval))
    period, _ = fetch_latency(adb, serial, layer)
    refresh_ms = (period / 1e6) if period else REFRESH_MS_DEFAULT
    print("refresh period: %.2f ms" % refresh_ms)

    presents_all = []
    last_max = 0
    t_end = time.time() + duration
    print("time\t\tfps(1s)\tframe_ms(avg)\tframes")
    deadline = time.monotonic()
    while time.time() < t_end:
        _, frames = fetch_latency(adb, serial, layer)
        pts = present_times(frames)
        new = [t for t in pts if t > last_max]
        last_max = pts[-1] if pts else last_max
        presents_all.extend(new)
        if len(presents_all) >= 2:
            span_s = (presents_all[-1] - presents_all[0]) / 1e9
            fps = (len(presents_all) - 1) / span_s if span_s > 0 else 0
        else:
            fps = 0.0
        times = frame_times_ms_from_presents(presents_all)
        avg_ms = statistics.mean(times) if times else 0.0
        print("%s\t%.2f\t%.2f\t\t%d" % (
            time.strftime("%H:%M:%S"), fps, avg_ms, len(presents_all)))
        deadline += interval
        time.sleep(max(0.0, deadline - time.monotonic()))
        if deadline < time.monotonic():
            deadline = time.monotonic()

    times = frame_times_ms_from_presents(presents_all)
    fps_pts = fps_per_second(presents_all)
    duration_s = max((presents_all[-1] - presents_all[0]) / 1e9, 1e-6) if len(presents_all) >= 2 else duration
    s = summarize(times, duration_s, refresh_ms, fps_pts)
    print("\n===== 汇总（口径: present 上屏时间戳） =====")
    print_stats(s)
    if out_path:
        write_csv(out_path, presents_all)
        print("CSV 已保存: %s" % out_path)
    return s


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
    all_rows = rows0 + rows1
    if not all_rows:
        print("framestats 无数据：该版本/设备对非 debuggable 应用可能不开放，建议改用 timestats 源。")
        return None
    times = gfxinfo_frame_times_ms(all_rows)
    if not times:
        print("framestats 时间戳全为 0：该应用非 debuggable，数据被系统限制，建议改用 timestats 源。")
        return None
    duration_s = duration
    fps_pts = fps_per_second([r[13] for r in all_rows if r[13] > 0])
    s = summarize(times, duration_s, REFRESH_MS_DEFAULT, fps_pts)
    print("\n===== gfxinfo framestats 汇总 =====")
    print_stats(s)
    if out_path:
        with open(out_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["frame_completed_ns", "frame_ms"])
            ts = [r[13] for r in all_rows if r[13] > 0]
            for i in range(1, len(ts)):
                w.writerow([ts[i], round((ts[i] - ts[i - 1]) / 1e6, 3)])
        print("CSV 已保存: %s" % out_path)
    return s


def print_stats(s):
    frames = str(s["frames"]) if s.get("frames_known", True) else "未知"
    print("  总帧数: %s    采集时长: %.2fs" % (frames, s["duration_s"]))
    print("  Avg FPS: %.2f    P95 帧间隔: %.2fms    P99: %.2fms    最大: %.2fms" %
          (s["avg_fps"], s["p95_frame_ms"], s["p99_frame_ms"], s["max_frame_ms"]))
    print("  Jank(>2×帧预算): %d    BigJank(>125ms): %d    Drop(相邻FPS降>8): %d" %
          (s["jank"], s["big_jank"], s["drop"]))
    print("  慢帧(≥%sms): %d (%.2f%%)" % (SLOW_FRAME_MS, s["slow50"], s["slow50_pct"]))
    if s.get("histogram_approximate"):
        print("  注：帧耗时百分位和卡顿数来自毫秒直方图桶，为近似值。")


def write_csv(out_path, presents):
    times = frame_times_ms_from_presents(presents)
    with open(out_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["present_time_ns", "frame_time_ms"])
        for i in range(1, len(presents)):
            w.writerow([presents[i], round(times[i - 1], 3)])
        if presents:
            w.writerow([presents[0], ""])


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
        print("CPU 温度: %s" % ("%.1f °C" % thermal["cpu"] if "cpu" in thermal else "不可读"))
        print("GPU 温度: %s" % ("%.1f °C" % thermal["gpu"] if "gpu" in thermal else "不可读"))
        if _ticks:
            print("应用 VSS: %s" % ("%.1f MiB" % mem["vss"] if "vss" in mem else "不可读"))
    cur, vol, _cap, _prev, src, state = fetch_power(adb, serial)
    if state and (state["plugged"] or state["status"] == 2):
        print("电池功耗: 外接电源/充电中；无法计算放电功耗")
    elif src in ("sysfs", "battery-service"):
        print("电池功耗: %s（整机，%s uA / %s uV）" %
              ("系统即时电流可读" if src == "battery-service" else "电流节点可读", cur, vol))
    elif src == "dumpsys":
        print("电池功耗: 电荷计可读；需要较长采样窗口，结果为周期平均（整机）")
    else:
        print("电池功耗: 设备节点不可读")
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
    assert summary["p95_frame_ms"] == 33.0 and summary["drop"] == 1, summary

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
    # 60 帧 × 16.67ms ≈ 1 秒，应聚合为 1 个 FPS 点且值 = 60
    fp = fps_per_second([i * 16666666 for i in range(60)])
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
    ap = argparse.ArgumentParser(description="Android FPS 采集工具（无侵入）")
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
    ap.add_argument("--out", default=None, help="CLI 模式输出 CSV 路径")
    ap.add_argument("--save", default=None, help="UI 模式会话保存路径（默认自动生成）")
    ap.add_argument("--load", default=None, help="加载历史会话 JSON 回放/统计（可加 --ui 看曲线）")
    ap.add_argument("--ui", action="store_true", help="启动原生桌面 UI（实时图表 + 鼠标框选区间统计）")
    ap.add_argument("--port", type=int, default=8765, help="兼容旧命令的保留参数（原生 UI 不使用端口）")
    ap.add_argument("--window", type=float, default=300, help="UI 曲线窗口（秒，默认 300）")
    ap.add_argument("--no-power", action="store_true", help="不采集功耗/电流")
    ap.add_argument("--list", action="store_true", help="仅列出图层")
    ap.add_argument("--diag", action="store_true", help="数据源可用性诊断")
    ap.add_argument("--selftest", action="store_true", help="内置样例自测解析器")
    ap.add_argument("--no-browser", action="store_true", help="兼容旧命令的保留参数（原生 UI 不打开浏览器）")
    args = ap.parse_args()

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
        print("== 历史会话统计 ==")
        print("文件: %s" % args.load)
        print("设备: %s | 包: %s | 图层: %s | 源: %s" %
              (meta.get("device"), meta.get("pkg"), meta.get("layer"), meta.get("source")))
        print_stats(snap["stats"])
        print("FPS 点: %d | 帧数据: %d | 功耗点: %d" %
              (len(snap["series"]["fps"]), len(snap["series"]["t"]), len(snap["series"]["power"])))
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
                                  "gpu_freq", "gpu_usage", "network"):
                        if snap["series"].get(_key):
                            series[_key] = snap["series"][_key]
                    meta = {"device": hub.serial, "pkg": hub.pkg, "layer": hub.layer,
                            "source": hub.source, "interval": hub.interval,
                            "window_s": hub.window_s,
                            "started_at": time.strftime("%Y-%m-%d %H:%M:%S")}
                    meta["chip"] = hub.chip_info
                    meta["gpu_available"] = hub.gpu_available
                    meta["gpu_freq_available"] = hub.gpu_freq_available
                    meta["gpu_usage_available"] = hub.gpu_usage_available
                    meta["network_available"] = hub.network_available
                    meta["app_process_available"] = hub.app_process_available
                    meta["app_memory_available"] = hub.app_memory_available
                    meta["power_note"] = hub.power_note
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
