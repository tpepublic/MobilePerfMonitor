# MobilePerfMonitor

通过 USB 或 Wi-Fi 观察 Android 和 iOS 应用的帧率、CPU、GPU、内存、温度和网络流量。可在时间轴上标记测试步骤，框选区间查看统计数据，也可以回放 JSON 会话或导出 CSV。

桌面程序沿用 MyPerfdog 的窗口标题和文件名。Android 优先读取 SurfaceFlinger 逐帧时间戳，必要时使用聚合统计。iOS 的 FPS 来自屏幕级采样，无法直接计算目标应用的逐帧卡顿。

## Windows x64 快速开始

**只想使用**　从 [Releases](https://github.com/tpepublic/MobilePerfMonitor/releases/latest) 下载名称以 `windows-x64.zip` 结尾的成品包，完整解压到可写目录，双击 `MyPerfdog.exe`。保留同目录的 DLL、ADB 和 `MyPerfdogIOS` 文件夹。

**想改代码**　用 Git 克隆仓库，或者用 GitHub 的 **Code → Download ZIP** 下载并解压源码。在根目录选择一个入口。

| 入口 | 用途 |
| --- | --- |
| 双击 [start_ui.bat](start_ui.bat) | 直接运行当前源码。改完 `src/myperfdog.py`，关掉窗口再双击就能看效果 |
| 双击 [build_and_run.bat](build_and_run.bat) | 构建并启动新 exe。构建前请先关闭正在运行的同目录旧版 |
| 运行 `.\scripts\build_exe.bat` | 只构建。成品在 `%LOCALAPPDATA%\MobilePerfMonitor\dist`，复制到别处时请复制整个目录 |

首次运行需要联网。脚本优先使用带 Tkinter 的 Python 3.7+，缺少时自动下载并校验独立的 [Windows Python](https://github.com/astral-sh/python-build-standalone/releases/tag/20261215)。ADB、配套 DLL 和 iOS 组件会自动备好。构建时如果缺少 PyInstaller，脚本会在独立虚拟环境中安装。无需修改系统 PATH。

没有手机时可以运行 `.\start_ui.bat --demo` 回放示例，这一步只需要 Python 和 Tkinter。

## 连接手机

- **Android**　在手机上开启 USB 调试并授权电脑。选择设备和应用后点击“开始”。要改用 Wi-Fi，先点击“无线连接”，确认设备栏显示无线地址后拔线。程序优先使用随包的 ADB，也可以用 `--adb` 指定其他路径。
- **iOS**　在 Windows 上安装 Apple Mobile Device 驱动，解锁手机并信任电脑。首次无线配对需要 USB 连接。

详见[操作指南和指标说明](docs/USAGE.md)。

## 工程目录

| 目录 | 内容 |
| --- | --- |
| [src](src/) | 桌面主程序和 iOS 采集入口 |
| [assets](assets/) | 应用图标 |
| [scripts](scripts/) | Windows 主程序与 iOS 辅助组件的构建脚本 |
| [packaging](packaging/) | 主程序唯一的 PyInstaller 配置 |
| [tools](tools/) | 图标生成脚本与 Android KGSL 探测工具 |
| [tests](tests/) | 无需设备的连接与构建测试 |
| [examples](examples/) | 可直接回放的模拟采集数据 |
| [docs](docs/) | 使用说明、指标口径和已知限制 |

## 测试

```powershell
python src/myperfdog.py --selftest
python -m unittest discover -s tests -v
```

## 本地构建与缓存

默认工作目录是 `%LOCALAPPDATA%\MobilePerfMonitor`。也可在启动或构建前设置 `MOBILEPERFMONITOR_BUILD_DIR`。首次准备设备组件时，脚本从 [v1.0.0 Windows x64 包](https://github.com/tpepublic/MobilePerfMonitor/releases/download/v1.0.0/MobilePerfMonitor-v1.0.0-windows-x64.zip) 校验 SHA-256 后提取 ADB、iOS 组件和许可文件。下载受限时可把同名 ZIP 原样放到工作目录。主程序始终由当前源码生成。

只改主程序时，后续构建复用本地组件，保留配置和会话。修改 `src/ios_helper.py` 后，脚本会调用 [build_ios_helper.ps1](scripts/build_ios_helper.ps1) 重新构建 iOS 组件，首次需要联网安装依赖。手动指定 Python 3.10+ 时可设置 `IOS_BUILD_PYTHON`。

源码运行时，配置、日志和会话默认保存在 `%LOCALAPPDATA%\MobilePerfMonitor\data`。打包版默认保存在程序旁边。向他人分享软件前请移除个人配置、日志和实测数据。
