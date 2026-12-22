# 对比版本或场景

```powershell
python -B $m compare '基线.json' '目标.json' --range 30 90
python -B $m compare '对局.json' '对局.json' --range 10 40 --other-range 70 100 --focus power
```

`--range` 默认作用于两边，`--other-range` 仅覆盖第二份录制。省略区间时比较整份录制。可用 `summary --marks` 定位相同场景。不同对局无法逐帧配对，不能用两局的差异判断工具测量误差。

- `diff` 每项依次为基线、目标、目标减基线。百分比的差为百分点。单侧指标见 `only_base` 和 `only_target`。
- 两侧均有逐帧记录且 `jank_method` 一致时，按有效分钟比较估算卡顿次数。其余传感器指标比较样本均值。口径见[录制分析](analysis.md)。
- 核对设备、负载、目标帧率和采样来源。比较续航时还需核对充电状态、温度、放电功耗和每帧能耗。
