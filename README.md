# MobilePerfMonitor

通过 USB 或 Wi-Fi 观察 Android 和 iOS 应用的帧率、CPU、GPU、内存、温度和网络流量。可在时间轴上标记测试步骤，框选区间查看统计数据，也可以回放 JSON 会话或导出 CSV。

Android 优先读取 SurfaceFlinger 逐帧时间戳，必要时使用聚合统计。iOS 的 FPS 来自屏幕级采样，无法直接计算目标应用的逐帧卡顿。

## Windows x64 快速开始

**只想使用**　从 [Releases](https://github.com/tpepublic/MobilePerfMonitor/releases/latest) 下载名称以 `windows-x64.zip` 结尾的成品包，完整解压到可写目录，双击根目录的主程序。当前源码生成 `MobilePerfMonitor.exe`，v1.0.0 发行包仍使用旧文件名。请保留随包提供的运行组件。

**想改代码**　用 Git 克隆仓库，或者用 GitHub 的 **Code → Download ZIP** 下载并解压源码。在根目录选择一个入口。

| 入口 | 用途 |
| --- | --- |
| 双击 [start_ui.bat](start_ui.bat) | 直接运行当前源码。改完 `src/MobilePerfMonitor.py`，关掉窗口再双击就能看效果 |
| 双击 [build_and_run.bat](build_and_run.bat) | 构建并启动新 exe。构建前请先关闭正在运行的同目录旧版 |
| 运行 `.\scripts\build_exe.bat` | 只构建。生成的 `MobilePerfMonitor.exe` 直接放在工程根目录 |

首次运行需要联网。脚本优先使用带 Tkinter 的 Python 3.7+，缺少时自动下载并校验独立的 [Windows Python](https://github.com/astral-sh/python-build-standalone/releases/tag/20261215)。ADB、配套 DLL 和 iOS 组件会自动备好。构建时如果缺少 PyInstaller，脚本会在独立虚拟环境中安装。无需修改系统 PATH。

**录制文件**　点击「停止」后，完整会话会自动保存到 `MobilePerfMonitor.exe` 同级的 `sessions` 文件夹。点击「打开目录」可直接查看。源码版与构建版共用这个目录，重新构建会保留已有记录。

没有手机时可以运行 `.\start_ui.bat --demo`，用模拟会话查看三项每帧指标。演示只需要 Python 和 Tkinter。

**用 Codex 分析录制**　将 [mobile-perf-monitor](skills/mobile-perf-monitor/) 目录复制到 `~/.codex/skills/`，将 `MPM_HOME` 指向本项目源码根目录。用 `$mobile-perf-monitor 分析最近一次录制` 显式调用技能。分析已有 JSON 或 CSV 时无需连接手机。也可直接运行 `python -B skills/mobile-perf-monitor/scripts/mpm.py summary examples/sample_session.json`。

## 连接手机

- **Android**　在手机上开启 USB 调试并授权电脑。选择设备和应用后点击“开始”。要改用 Wi-Fi，先点击“无线连接”，确认设备栏显示无线地址后拔线。程序优先使用随包的 ADB，也可以用 `--adb` 指定其他路径。
- **iOS**　在 Windows 上安装 Apple Mobile Device 驱动，解锁手机并信任电脑。首次无线配对需要 USB 连接。

左侧可查看 GPU 每帧忙碌时间、应用 CPU 每帧消耗和整机每帧能耗。Android 还可显示裁剪前图元速率（Pre-clipped Polygons/Second）和每帧三角面数估算。只勾选「每帧三角面数（估算）」也会自动采集图元和 FPS。查看能耗时请使用无线连接并拔掉电源。详见[每帧指标](docs/USAGE.md#每帧指标)和[小米 12 Pro 与 PerfDog 图元同步实测](docs/XIAOMI12PRO_GEOMETRY.md)。

Android 实时录制按「图表管理」的勾选项[按需采集](docs/USAGE.md#android-按需采集)。测游戏耗电选「功耗测试」，观察 CPU、GPU、温度和内存选「常规性能」，定位渲染问题可单独加开 [GPU 硬件计数器](docs/USAGE.md#gpu-硬件计数器)。暂停或全部隐藏会停止手机端采集。[小米 12 Pro 的 WiFi 对照](docs/XIAOMI12PRO_WIFI_PHASE2.md)记录了各档位的功耗和帧时间。

[小米 12 Pro 与 PerfDog 同步实测](docs/PERFDOG_MATCHED_XIAOMI12PRO.md)对比了电池放电功耗、逐帧时间和 7 项 GPU 计数器，并说明了两种 Swap 读数的差异。[后续温度与内存校准](docs/XIAOMI12PRO_CPU_MEMORY.md)记录了 CPU 传感器选择、可用内存公式及逐点验证结果。

Android 逐帧 FPS 曲线按录制零点的完整秒统计。用 `python -B src/MobilePerfMonitor.py --load 对局.json --range 0 770 --seconds-out 逐秒.csv` 离线复算并另存。Jank / BigJank 根据前三帧耗时估算，命中后重新积累三帧。详见[逐秒窗口、卡顿口径和回放复核](docs/FRAME_METRICS.md)。

设备时钟仍用于电流与功耗等指标的时间匹配。[小米 12 Pro 采样时间实测](docs/XIAOMI12PRO_CLOCK.md)记录了校时、独立 ADB 查询次数、与 PerfDog 同期记录的帧时间及整段能耗。

在红米 K30 Pro（Adreno 650）上，内置的 [KGSL 采集服务](docs/ADRENO650.md) 已验证七项整机实时曲线，包括 GPU 总读取带宽和纹理通路读取带宽。无需安装 APK 或启动 PerfDog。

同一服务支持 [Adreno 730 和 ALWAYSON 计时](docs/ADRENO730.md)。[同一台小米 12 Pro](docs/ADRENO_COUNTERS.md#两台小米-12-pro-的对照)在 MIUI 14.0.18.0 上拒绝访问 `perfcounter`，升级到澎湃 OS1.0.12.0 后，普通 ADB shell 可临时开启计数器、采集七项并在正常退出时恢复原值。另一台同版本手机的开关已开启，服务保持原值。

## 工程目录

| 目录 | 内容 |
| --- | --- |
| [src](src/) | 桌面主程序和 iOS 采集入口 |
| [assets](assets/) | 应用图标和 Android ARM64 采集启动器 |
| [scripts](scripts/) | Windows 主程序与 iOS 辅助组件的构建脚本 |
| [packaging](packaging/) | 主程序唯一的 PyInstaller 配置 |
| [tools](tools/) | 图标脚本、Android KGSL 探测工具和 GPU 启动器源码 |
| [tests](tests/) | 离线单元测试 |
| [examples](examples/) | 可回放的模拟会话 |
| [docs](docs/) | 使用说明、指标口径和已知限制 |

## 测试

```powershell
python src/MobilePerfMonitor.py --selftest
python -m unittest discover -s tests -v
```

## 本地构建与缓存

默认使用工程根目录，运行组件放在 `runtime`，构建中间文件放在 `build`。如需自定义输出位置，可在启动或构建前设置 `MOBILEPERFMONITOR_BUILD_DIR`。首次准备设备组件时，脚本从 [v1.0.0 Windows x64 包](https://github.com/tpepublic/MobilePerfMonitor/releases/download/v1.0.0/MobilePerfMonitor-v1.0.0-windows-x64.zip) 校验 SHA-256 后提取 ADB、iOS 组件和许可文件。下载受限时可把同名 ZIP 原样放到工程根目录或自定义输出目录。脚本也能复用旧版已下载的安装包。主程序始终由当前源码生成。

只改主程序时，后续构建复用本地组件，保留配置和会话。修改 `src/ios_helper.py` 后，脚本会调用 [build_ios_helper.ps1](scripts/build_ios_helper.ps1) 重新构建 iOS 组件，首次需要联网安装依赖。手动指定 Python 3.10+ 时可设置 `IOS_BUILD_PYTHON`。

把构建好的程序复制到别处时，请同时复制 `MobilePerfMonitor.exe` 和 `runtime` 文件夹，如需演示可带上 `examples`。默认录制目录随程序移动。分享程序时请排除 `sessions`、个人配置和日志。
