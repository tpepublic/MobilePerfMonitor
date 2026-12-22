# 按要求采集真机

仅在用户要检测连接或新录制时运行相应命令。打开已有文件、浏览目录和比较记录均不需要手机。脚本复用项目的 CollectorHub、Android 服务与 iOS 辅助程序。手机已授权，应用需已打开。默认不会启动游戏、重启 ADB、操作其他录制或使用 PerfDog。

```powershell
python -B $m devices
python -B $m record --serial '已连接的地址或序列号' --pkg 'com.example.game' --seconds 60 --preset common
python -B $m devices --platform ios
python -B $m record --platform ios --serial '设备UDID' --pkg '应用BundleID' --seconds 60
```

- 如果设备和目标已知，直接使用。多设备时先匹配用户指定设备，Wi-Fi 优先使用设备列表给出的硬件序列号配合 `--device-id` 核验。若无法确定目标再询问，不要凭旧 IP 猜测。ADB 路径可通过 `--adb` 指定。
- Android 默认 common 使用工具常规性能预设。power 用于低开销放电与帧率测试，gpu 在常规性能上增加八项整机 GPU 计数器，具备有效帧数据时自动计算每帧三角面数估算，detail 增加线程、内存明细、频率、网络和热状态等基础图表。只按任务所需开启，避免影响对照。GPU 驱动、计数器权限和其他采集器会影响可用性。测放电选择 Wi-Fi 并断开充电线。
- 逐帧时间戳不可用时先检查场景。只有允许使用聚合模式并确认不会干扰其他采集时才使用 `--timestats`，它会清理并启停 SurfaceFlinger 的全局 TimeStats 统计。iOS 要求已信任的设备、Apple 驱动、已就绪的开发者通道和 MobilePerfMonitorIOS。iOS 不传 Android 专用参数。
- 时长遵循用户要求。默认 1 秒采样，`--interval` 支持 0.5、1、2、5。给录制进程预留连接和清理时间。可用 `--out '新文件.json'` 指定未占用路径。未指定时保存到工具的会话目录。
- 完成后检查 `warnings` 和有效样本数，用返回的 `saved` 原路径运行 `summary`，不要从其他并行测试中取最新文件代替。异常停止只报告已取得的数据和缺项。
