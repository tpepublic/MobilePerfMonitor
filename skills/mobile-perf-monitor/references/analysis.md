# 分析录制

使用 Python 3.7+ 和 MobilePerfMonitor 源码。源码查找顺序为 `--root`、`MPM_HOME`、技能所在工程、`D:\Codes\MobilePerfMonitor`。显式路径无效时需更正路径。优先使用 v2 JSON，也支持桌面时序 CSV 和 CLI 逐帧 CSV。逐秒表仅供复核，重新选区要读原录制。

```powershell
python -B $m list --limit 4
python -B $m summary '对局.json' --range 30 45 --focus frames --seconds-out '逐秒.csv'
python -B $m --root '项目根目录' summary '对局.json' --focus gpu --marks
```

`list` 和 `latest` 按修改时间查找会话目录的有效 JSON，目录可用 `--sessions` 指定。缺少指标时说明缺项，勿换用其他场次或补零。`--focus` 默认 overview，按需选择 frames、cpu、gpu、power、thermal、memory、network 或 all。`--marks` 最多显示 12 条标注或区间。

## FPS 与卡顿

- `--range` 为相对首个样本的左闭右开秒区间。另存选区以选区左边界为零点，保留原录制的整秒分界。
- `--seconds-out` 要求逐帧数据和新文件路径。按呈现时刻落入 `[start_s,end_s)` 的帧数统计。只有 `full` 填 FPS，可为 0 或超过 60。`partial` 和 `gap` 留空。旧 `fps_ts_ms` 可能与相对整秒错位，勿取整拼接。新版 latency 平均 FPS 为有效帧间隔数 × 1000 ÷ 帧间隔总毫秒数。
- `worst_frames_s_ms` 给出各窗最长帧的呈现秒数和帧时毫秒数，`lowest_fps_windows_s` 给出完整秒窗的起点、终点和 FPS。`--top` 控制条数，范围 0 到 10。
- Jank 和 BigJank 均为 **MPM 估算**（`mpm_prev3_reset_v1`）。帧时同时严格超过前三帧均值的两倍和 `2000/24` ms 计一次 Jank，其中超过 125 ms 的也计 BigJank。命中或计时中断后重新积累三帧，跨秒和选区起点继承历史。阈值参考 [WeTest 历史说明](https://www.cnblogs.com/wetest/p/12654840.html)，重建规则是回放推断，未经现行 PerfDog 确认。慢帧按 ≥50 ms 独立统计。
- TimeStats 和 iOS 按采样终点与持续时长筛选完整窗口，`lowest_fps_s_value` 返回原采样时刻和 FPS。无逐帧数据时无法计算 Jank 或 BigJank。

## 其他指标

- Android 应用 CPU 单核为 100%。GPU 利用率、硬件计数器和放电功耗为整机口径。功耗取有效放电点均值，排除明确的外接电源点。
- GPU 带宽用十进制 MB/s，检查 AXI 覆盖率和采样空档。`gpu_triangles_per_frame` 用整机裁剪前图元速率和同期应用 FPS 估算面数，无法区分可见面数或应用独占面数。
- 进程 VmRSS（`app_rss_MiB`）与 meminfo TOTAL RSS（`meminfo_rss_MiB`）分别统计。桌面优先显示后者。旧 CSV 可能混用两者或缺少断点，优先核对 JSON。iOS 内存看 physFootprint。
