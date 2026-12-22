# 真机采集

目标应用需已打开。使用 `devices` 核实设备，Wi-Fi 地址可能变化，可用 `--device-id` 校验硬件序列号。多设备时不要猜测目标。

```powershell
python -B $m devices
python -B $m record --serial 'ADB 地址或序列号' --pkg 'com.example.game' --seconds 60 --preset common
python -B $m devices --platform ios
python -B $m record --platform ios --serial '设备 UDID' --pkg '应用 Bundle ID' --seconds 60
```

- Android 可用 `--adb` 指定 ADB。`common` 是默认常规预设。`power` 采集帧率和供电，测放电时使用 Wi-Fi 并断开充电线。`gpu` 在常规预设上增加八项整机 GPU 计数器，有效图元和帧率数据可用于估算每帧三角面数。`detail` 增加线程、内存明细、频率、网络和热状态，未启用 GPU 硬件计数器。
- `--timestats` 会清理并启停 SurfaceFlinger 全局统计。仅在允许聚合采集且确认不干扰其他采集时使用。
- iOS 需要已信任设备、Apple 驱动、开发者通道和 MobilePerfMonitorIOS。不要传入 Android 专用参数。
- `--interval` 支持 0.5、1、2、5 秒，默认 1 秒。`--out` 指定新 JSON 文件，省略时写入会话目录。完成后检查 `warnings` 和有效样本数，用返回的 `saved` 路径运行 `summary`，避免选错并行录制。
