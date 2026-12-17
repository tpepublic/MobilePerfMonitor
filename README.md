# MobilePerfMonitor

通过 USB 或 Wi-Fi 观察 Android 和 iOS 应用的帧率、CPU、GPU、内存、温度和网络流量。可在时间轴上标记测试步骤，框选区间查看统计数据，也可以回放 JSON 会话或导出 CSV。

桌面程序沿用 MyPerfdog 的窗口标题和文件名。Android 优先读取 SurfaceFlinger 逐帧时间戳，必要时使用聚合统计。iOS 的 FPS 来自屏幕级采样，无法直接计算目标应用的逐帧卡顿。

## 先试一下

使用带 Tkinter 的 Python 3.7 或更高版本，在仓库根目录运行示例。回放无需连接手机。

```powershell
python src/myperfdog.py --load examples/sample_session.json --ui
```

在 Windows 上也可运行 `start_ui.bat --demo`。双击 `start_ui.bat` 进入实时采集界面。

## 连接手机

- **Android**　将 Android SDK Platform-Tools 中的 `adb` 加入 PATH，在手机上开启 USB 调试并授权电脑。选择设备和应用后点击“开始”。要改用 Wi-Fi，先点击“无线连接”，确认设备栏显示无线地址后拔线。启动采集前程序会核对设备序列号，并在断线时尝试重连一次。
- **iOS**　在 Windows 上安装 Apple Mobile Device 驱动，连接并信任电脑，按下方步骤构建 iOS 辅助组件。首次无线配对需要 USB 连接。

详见[操作指南和指标说明](docs/USAGE.md)。

## 工程目录

| 目录 | 内容 |
| --- | --- |
| [src](src/) | 桌面主程序和 iOS 采集入口 |
| [assets](assets/) | 应用图标 |
| [scripts](scripts/) | Windows 主程序与 iOS 辅助组件的构建脚本 |
| [packaging](packaging/) | 主程序唯一的 PyInstaller 配置 |
| [tools](tools/) | 图标生成脚本与 Android KGSL 探测工具 |
| [tests](tests/) | 无需设备的无线连接回归测试 |
| [examples](examples/) | 可直接回放的模拟采集数据 |
| [docs](docs/) | 使用说明、指标口径和已知限制 |

## 测试

```powershell
python src/myperfdog.py --selftest
python -m unittest discover -s tests -v
```

## 在 Windows 上构建

在独立的 Python 构建环境中安装 PyInstaller，然后执行主程序构建脚本。

```powershell
python -m pip install pyinstaller
.\scripts\build_exe.bat
```

需要 iOS 支持时，再用 Python 3.10 或更高版本运行下列脚本。脚本会创建独立的虚拟环境，安装指定版本的依赖。也可通过 `-PythonExe` 传入解释器的完整路径。

```powershell
.\scripts\build_ios_helper.ps1
```

默认输出目录为 `%LOCALAPPDATA%\MobilePerfMonitor\dist`，主程序为 `MyPerfdog.exe`。启用 iOS 支持时，请将整个 `MyPerfdogIOS` 目录保留在主程序旁边。要更改构建位置，可在构建和运行源码前设置 `MOBILEPERFMONITOR_BUILD_DIR`，输出位于该路径下的 `dist` 子目录。

源码运行时，Windows 上的配置、日志和会话默认保存在 `%LOCALAPPDATA%\MobilePerfMonitor\data`。打包版默认保存在程序旁边。请将构建好的软件包放在版本发布页，避免将可执行文件、依赖库、个人配置或实测数据提交到 Git。
