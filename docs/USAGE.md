# MyPerfdog — Android / iOS 性能采集工具（无侵入）

Android 通过 adb 读取系统性能数据；iOS 通过随工具提供的 MyPerfdogIOS 组件读取可用指标。Android 逐帧 `latency` 可用时读取 SurfaceFlinger 上屏时间戳，否则使用 `timestats` 聚合 FPS。CPU、GPU 和电池指标按设备权限尽力采集，界面会标明不可用或估算数据。

## 功能

- **FPS 数据源**：桌面 UI 自动按应用包名匹配渲染图层、优先读取逐帧 `latency`，不可用时退回 `timestats` 聚合 FPS；命令行仍可指定数据源和图层，支持 `gfxinfo`
- **iOS 采集**：自动发现已连接且信任本机的 iPhone/iPad，按 Bundle ID 选择应用；采集 Core Animation 屏幕 FPS、应用 CPU、应用 `physFootprint` 物理内存、整机 GPU 使用率，以及设备开放时的电池电流、电压、温度和电量。可自动尝试启动应用；若应用稍后才启动，CPU 和内存会自动接入。iOS 数据沿用区间统计、打点、JSON 回放和 CSV 导出；CSV 使用 iOS 专有内存/CPU 字段名，避免与 Android PSS 和单核 CPU 口径混淆
- **CPU / GPU**：显示应用 CPU、整机 CPU、各核频率、CPU Frequency Limits（当前调度频率上限）与各核使用率；分别探测高通 KGSL 与 Mali/devfreq 的 GPU 频率、忙碌度，可读一项就显示一项。GPU 忙碌度每个采样周期重试，`gpubusy=0 0` 视为无有效采样窗口
- **Network**：按目标应用 UID 显示接收/发送速率（KiB/s），通过系统 netstats 主动刷新累计字节并按实际采样间隔差分；曲线、区间统计、JSON 和 CSV 均保存。共享 UID 的应用流量会合并统计
- **系统状态**：Android 热限制等级（0–6）、屏幕实际亮度、当前显示模式刷新率和电池电量，各有实时曲线；设备拒绝读取时该曲线显示不可用
- **温度 / 内存 / 应用线程**：显示电池、CPU、GPU 三类温度；Memory Usage 展示 PSS、Swap PSS、PrivateDirty、PrivateClean、VirtualMemory、AvailableMemory、JavaHeap，Memory Detail 展示 NativePss、Gfx、GL、Unknown、Dalvik Heap、Dalvik Other、Stack、Cursor、Ashmem、Other dev；缺失的系统分类显示 `--`。额外保留 RSS 实时值和 VSS 曲线；线程图自动展示最近 15 秒 CPU 最活跃的 5 条目标进程线程，适用于 UE、Unity 及其他引擎
- **设备信息**：设备信息按钮显示型号、系统、SoC、核心频段/簇、GPU/OpenGL、RAM、Swap、Root 状态、序列号和 ROM 信息
- **电池功耗**：优先读取 Android 系统即时电流，约每秒形成新功耗点；不可用时尝试 sysfs 电流，再退回电荷计周期平均或 batterystats 模型估算。外接电源/充电时暂停放电功耗计算
- **原生桌面 UI**：实时卡片、时间曲线、顶部区间时间轴和打点；在任一图表拖选区间，各图使用同一时间坐标，并在图内显示自身指标的均值、最低和最高值
- **历史区间与文件**：顶部时间轴与图表共用缩放、回看范围；单击已保存的打点区间或备注区间，会高亮该区间、将图表定位到相应时间，并在各图显示区间统计。左侧“打开文件”按钮可选择 JSON 记录，“历史记录”按钮可选择最近记录或返回实时采集；打开历史记录时会先停止并保存正在进行的采集
- **保存 / 读取**：停止采集时自动保存完整 JSON 会话（全部图表数据、单点标注和打点区间），默认文件名为“应用包名_时间.json”，不带 `fps_` 前缀；全量和选中区间 CSV 沿用会话名，旧会话导出时会去掉 `fps_` 前缀；`--load` 可回放曲线或 CLI 统计
- **可调采样周期**：UI 可选 0.5 / 1 / 2 / 5 秒，默认 1 秒，运行中可切换；FPS 与设备指标使用独立后台循环。选择 2 / 5 秒时，`latency` 逐帧时间戳仍每秒读取一次，防止 SurfaceFlinger 的短历史环丢帧；其他指标按所选周期尝试读取。ADB 命令耗时可能拉长实际间隔，曲线保留真实时间戳
- **左侧信息栏**：设备、应用、采集控制、实时指标及保存操作集中在窗口左侧约 10% 宽的滚动栏；按钮、字号和间距采用紧凑布局，短指标两列排列，数据目录显示简称（点击可查看完整路径），右侧用于图表
- **图表管理**：逐项显示/隐藏 19 张图表，支持全部显示、全部隐藏；在管理窗口拖动条目排序，也可用上移/下移按钮。显示状态与顺序下次启动继续使用
- **当前 FPS 实时卡片**：指标栏第一位实时显示最近 1 秒实际渲染帧数（timestats 源显示最新聚合点），与 Avg FPS 区分
- **图表交互**：图上**滚轮缩放**时间跨度（上滚放大、下滚缩小，最小 2s），底部**横向滚动条**回看历史（滚到最右=跟随最新），右键菜单可复位视图；图表联动
- **FPS 区间统计**：拖选时间区间后，在 FPS 图内显示 FPS≥18 和 FPS≥25 的采样点占比；恰好等于阈值的采样点计入，无有效 FPS 点时显示 `--`
- **曲线读数**：每张图显示最新值；CPU 各核、内存和应用线程等多曲线图按名称和颜色显示每条曲线的最新值，鼠标悬停时列出当前位置所有曲线的采样值。全部图表统一采用设备温度图的 210 像素高度和读数字号
- **FPS 图 Y 轴上限 60**：60FPS 游戏曲线更清晰，不再被 120 参考线撑高

## 前置条件

- Windows x64 用户可以直接解压[完整发行包](https://github.com/tpepublic/MobilePerfMonitor/releases/latest)运行。下载源码后，双击根目录的 `start_ui.bat` 自动准备环境并启动源码，或双击 `build_and_run.bat` 构建并启动 exe。首次准备组件需要联网，详见[项目首页](../README.md)。
- Android 设备需要开启 USB 调试并授权。直接运行 Python 命令时，需要带 Tkinter 的 Python 3.7+，程序优先使用已准备好的 ADB，也可以通过 PATH 或 `--adb` 指定。
- iOS 交付物包含 `MyPerfdog.exe` 和同目录的 `MyPerfdogIOS` 文件夹。直接运行主程序，不需要用户安装 Python、tidevice 或 pymobiledevice3。手机需已解锁并信任本机，电脑需有 Apple Mobile Device 驱动。启动采集时工具自动准备开发者镜像，再采集屏幕 FPS、整机 GPU 使用率、应用 CPU/物理内存及可用的电池数据；具体指标以设备返回的数据为准。iOS 17.0–17.3.1 在 Windows 上的隧道仍受系统权限和驱动限制，详见上游[连接说明](https://github.com/doronz88/pymobiledevice3/blob/master/docs/guides/ios17-tunnels.md)。
- iOS 无线首次使用先通过 USB 信任电脑，手机和电脑接入同一局域网，在工具中选中 iPhone 并点击「无线连接」。工具会启用 Wi-Fi 连接并通过 USB 建立 iOS 17+ 开发者服务所需的 RemotePairing 记录；拔下 USB 后点击「刷新设备」，列表应显示「iOS 无线」。无线发现无需输入 IP。无线 FPS、GPU、CPU、内存和网络共用一条开发者连接，避免多个采样流互相断开。「无线连接」会先建立配对并验证开发者采集通道；若电脑 Wi-Fi 断开，即使手机保留 192.168.x.x 地址也无法无线采集。Windows 若始终发现不到无线设备，请检查 Apple Mobile Device 服务；Microsoft Store 的 Apple Devices 服务可能不向 usbmux 暴露无线设备，参见上游[安装说明](https://github.com/doronz88/pymobiledevice3/blob/master/docs/installation.md)。

## 快速开始

以下命令均在仓库根目录执行。Windows 构建步骤见[项目首页](../README.md)。

```bash
# 0) 先诊断（shipping 版必做）：看哪些数据源可用
python src/myperfdog.py --diag --pkg com.game.xxx

# 1) 原生桌面 UI 实时监控 —— 双击根目录的 start_ui.bat，或在命令行执行
python src/myperfdog.py --ui
#    打开后选择设备和应用，点「开始」；渲染图层和 FPS 数据源自动匹配。
#    上次的选项会自动记住（myperfdog_config.json），下次启动自动填好。
#    （未连接设备也能打开 UI；连接后点设备下拉旁的刷新即可。）
#    命令行预填（可选）：--pkg / --layer / --serial 会直接自动开始采集
python src/myperfdog.py --pkg com.game.xxx --ui --window 300
python src/myperfdog.py --layer "SurfaceView[...]#123" --ui --source latency   # 逐帧实时曲线
python src/myperfdog.py --load examples/sample_session.json --ui                       # 演示回放（--demo）

# iOS：也可直接打开界面，从设备下拉列表中选择 iOS 设备与应用
python src/myperfdog.py --ios --ui --serial YOUR_UDID --pkg com.example.game

# 2) 命令行采集 + 汇总
python src/myperfdog.py --pkg com.game.xxx --duration 60 --out metrics.csv

# 3) 停止采集后自动保存会话（JSON）→ 之后随时回放
#    默认存于左侧显示的数据目录；--save xxx.json 可指定文件
python src/myperfdog.py --load xxx.json --ui                       # 回放曲线（无需真机）
python src/myperfdog.py --load xxx.json                            # 只看统计

# 4) 自测
python src/myperfdog.py --selftest
```

iOS 当前提供屏幕 FPS 采样，不能据此推导目标应用逐帧 Jank、BigJank 或精确总帧数；GPU 使用率是整机口径，内存是应用 `physFootprint`，与 Android PSS/RSS 不同。iOS 整机 CPU 使用率来自 Instruments `SystemCPUUsage.CPU_TotalLoad`，为全部核心合计百分比，可能超过 100%；应用 CPU 来自目标进程 `cpuUsage`。Network 来自 Instruments 按目标 PID 采集的收发字节增量，以实际采样间隔换算 KiB/s，网络空闲时显示 0。电池电流使用系统 `InstantAmperage`（mA），电压使用 `Voltage`（mV），放电功耗由两者相乘换算为 mW；这是整机电池口径，充电时不当作放电功耗。电池服务每秒可读，但硬件值可能更久才变化，曲线在此期间会保持平直。iOS 各核实时 CPU 频率、GPU 频率及线程 CPU 未从当前设备的 Instruments 数据源获取，图表会显示不可用说明。

## shipping（release）版本能否用？

| 数据源 | debug 包 | release/shipping 包 | 最低系统 | 说明 |
| --- | --- | --- | --- | --- |
| `surfaceflinger timestats` | 视设备而定 | 视设备而定 | Android 10 | 可输出聚合 FPS 和 presentToPresent 直方图；先用 `--diag` 检查目标设备 |
| `SurfaceFlinger --latency` | ✅ | ⚠️ 部分系统受限 | Android 4.2+ | 逐帧时间戳、实时曲线；新系统对非 debuggable 应用可能返回 0/空 |
| `gfxinfo framestats` | ✅ | ⚠️ 部分系统受限 | Android 6.0+ | 逐帧阶段耗时；非 debuggable 应用在部分版本受限 |

实际可用性取决于系统版本、厂商实现、应用是否在前台和设备权限。用 `--diag` 在目标机上检查。

## 采样口径

- `latency` 返回系统逐帧时间戳时，可计算相邻上屏帧间隔；设备拒绝返回时不可推算逐帧 Jank
- `timestats` 只返回周期汇总及直方图，FPS 曲线为聚合值；时间戳单位是纳秒，并不表示本工具以 1000Hz 连续采样
- 桌面 UI 可选择请求采样周期（0.5 / 1 / 2 / 5 秒），默认读取上次设置，未设置时为 1 秒；`--interval` 可覆盖 UI 初始值。命令行 `latency` 采集也接受该参数，但逐帧读取间隔上限为 1 秒；命令行 `timestats` 模式只在 `--duration` 结束时输出一次汇总。`--window` 控制曲线窗口（默认 300s）
- 实际数据点间隔仍受 adb 往返和设备处理时间影响，导出保留真实时间戳

## 功耗 / 电流

- 数据源：优先经 `batteryproperties` 读取 Android `CURRENT_NOW` 即时电流，并用 `dumpsys battery` 电压计算功耗；若不可用，尝试 `/sys/class/power_supply/.../current_now`，最后使用 `dumpsys battery` 电荷计差分或 batterystats 模型估算。界面和 CSV 标记数据来源
- 功耗(mW) = |电流(uA)| × 电压(uV) / 1e9；电流方向按设备充放电状态归一化（负=放电，正=充电），UI 双轴显示
- 这些值是**整机电池功耗**，不等于游戏应用独占功耗；与 PerfDog 的采样窗口和功耗定义也可能不同。部分设备属性不可读；插电时暂停放电功耗显示，建议拔线后测试
- `--no-power` 可关闭

## UI 功能

- **设备 / 应用选择**：左侧下拉列出 adb 设备和设备上的三方应用（也可手动输入包名）；点击「开始」时，若应用不在前台则通过 adb ActivityManager 启动，再自动排除启动页图层并选择渲染图层及 FPS 数据源
- **无线连接**：选中 USB 设备后点「无线连接」，工具从手机 Wi-Fi 接口自动获取地址并按需开启 adb TCP 5555；USB 与无线同时在线时优先使用选中的连接。启动采集前会核对设备序列号，断线后会重试一次。没有 USB 时先尝试上次无线地址，再通过 ADB mDNS 自动发现已配对设备，无需输入 IP。自动连接会核对硬件序列号，避免误切换到另一台手机；首次无线调试仍需手机完成系统配对。采集中 USB 断开时自动保存，并每 10 秒尝试发现同一设备、恢复采集。mDNS 不可用且没有可用的历史无线地址时，需要先接一次 USB
- **自动进入游戏**：选择包名后点击「开始」，工具会在 USB 或已连接的无线 adb 设备上自动启动未处于前台的游戏，并最多等待 60 秒寻找实际渲染图层及进程；仅有残留启动页图层、没有目标进程时不开始空采集。若屏幕熄灭或锁定，需先在设备上手动唤醒并解锁
- **记住上次选项**：设备、应用、采样周期和图表布局保存在 `myperfdog_config.json`，源码模式使用 `%LOCALAPPDATA%\MobilePerfMonitor\data`，打包版默认使用程序所在目录，下次启动自动回填；图层与数据源每次重新检测
- 每次点击「开始」生成独立会话文件；点击「停止」或切换录制时自动保存已有数据
- 启动后直接显示**原生桌面窗口**，不启动浏览器；`--port`/`--no-browser` 仅为兼容旧脚本保留
- 实时卡片与曲线：左侧保留 FPS、整机 CPU、GPU 使用率、整机功耗、温度、应用 PSS/RSS 和最活跃线程等摘要；应用 CPU、GPU 频率及线程总数不占用左侧卡片空间。区间统计在对应图表内显示；不可读的 GPU 指标显示数据源状态提示
- **鼠标在任一图表拖选时间区间** → 各图使用统一时间轴显示对齐的选区边框，并在图内显示该图曲线的均值/最低/最高值；FPS 图另显示帧数、Avg FPS、P95、Jank、BigJank 和 Drop
- 图表上方的时间轴以自动轮换的颜色显示连续打点区间，以细线显示单点标注；下方显示当前拖选区间的起止时间和时长
- 拖选后**右键图表**可保存该区间的 JSON 会话或导出 CSV；区间内的实际采样点、单点标注和相交的打点区间一并导出，跨越选区边界的打点区间会裁剪到选区内；JSON 可直接用 `--load` 回放
- **单点标注**：双击图表或顶部时间轴，在指定时间点添加文字备注；右键图表也可添加或删除附近的单点标注。它只标记该时间点，不改变区间
- **打点区间**：采集时点右上角「打点」，从点击时刻开始 `label1` 区间；下次点击结束本段并开始不同颜色的 `label2`，依次类推。停止或关闭采集时结束最后一段。JSON 分别用 `annotations`、`interval_marks` 保存两类记录、区间颜色和所有图表的原始采样序列；CSV 用 `point_annotation`、`interval_label`、`interval_start_ms`、`interval_end_ms`、`interval_color` 区分两类记录
- **选区复制与备注**：拖选时间区间后，右键可将该区间所有图表的原始采样、设备元信息与标注复制为完整会话 JSON 到系统剪切板；也可添加、编辑或删除选区备注。备注显示在顶部时间轴，随会话和区间导出保存；CSV 用 `selected_interval_note` 等列与打点区间区分
- CSV 导出保留各指标的实际时间戳和功耗来源，不把较早的功耗值伪装成逐帧实测
- **滚轮缩放 + 滚动条**：滚轮缩放时间跨度（图表联动），底部滚动条回看历史，右键菜单复位视图
- 控制：左侧信息栏可切换采样周期、打开图表管理；开始、停止、暂停/继续是同一行的等宽按钮，另有导出 CSV、显示全部数据
- 在 Windows 上双击仓库根目录的 `start_ui.bat` 可以从源码启动。运行 `start_ui.bat --demo` 可以查看示例，其他参数将传给 Python 入口。

## 指标口径

| 指标 | 定义 |
| --- | --- |
| Avg FPS | 总上屏帧数 ÷ 时长 |
| FrameTime | 相邻真实上屏时间戳间隔（ms） |
| Jank | 帧间隔 > 2×帧预算（默认 16.7ms → 33.4ms） |
| BigJank | 帧间隔 > 125ms |
| Slow | 帧间隔 ≥ 50ms（官方慢帧定义） |
| Drop | 相邻 1s FPS 点下降 > 8 |
| 应用 CPU | 应用主进程的 CPU 时间增量，单核占满约 100%，多线程可超过 100% |
| 整机 CPU | 所有核心总 CPU 时间中非空闲的比例，范围 0–100% |
| GPU 使用率 | 高通 KGSL `gpubusy` 用 `busy / elapsed × 100%`，`0 0` 不作为 0%；另尝试 KGSL/devfreq 百分比与 `busy_time / total_time`，Mali 尝试 utilization/load。部分设备不开放节点；与 PerfDog 的采集通道可能不同 |
| CPU Frequency Limits | `/sys/devices/system/cpu/cpuN/cpufreq/scaling_max_freq`，不可读时尝试共享策略的 `policy*/scaling_max_freq`；拒绝访问的核心留空，不用硬件 `cpuinfo_max_freq` 冒充调度上限 |
| Network | `dumpsys netstats --poll` 后按目标 UID 汇总 `tag=0x0` 历史计数，再以真实采样时间差计算收发 KiB/s；仅在设备允许 shell 刷新时可用。属于 UID 流量，多个包共享 UID 时无法分开 |
| 电池温度 | `dumpsys battery` 的 temperature，单位为 0.1°C；该值不可读时尝试 thermal_zone 的 battery |
| CPU / GPU 温度 | `/sys/class/thermal/thermal_zone*/{type,temp}` 中对应的 CPU/GPU 传感器；每类多个节点取最高有效温度（°C）。与 PerfDog 的传感器选择可能不同；不可读时显示 `--` |
| CPU 各核使用率 | `/proc/stat` 各 `cpuN` 行非空闲时间增量 / 总时间增量；每核心 0–100%，未经频率归一化 |
| 应用 PSS 内存 | `dumpsys meminfo PID` 的 TOTAL PSS，按共享页比例分摊的应用内存；PID 独立于 `/proc/PID/stat` 获取，进程 CPU 读取受限时仍尝试采集内存 |
| 应用 RSS 内存 | 优先显示 `dumpsys meminfo PID` 的 TOTAL RSS；该值不可读时卡片退回 `/proc/PID/status` 的 `VmRSS`，两者来源不同，可能有差异 |
| Memory Usage | Memory 为 `dumpsys meminfo PID` 的 TOTAL PSS，SwapMemory 为 TOTAL SWAP PSS；PrivateDirty / PrivateClean 取 TOTAL 表的对应列；VirtualMemory 取 `/proc/PID/status` 的 VmSize；AvailableMemory 取 `/proc/meminfo` 的 MemAvailable（**整机**可用内存）；JavaHeap 取 App Summary 的 Java Heap PSS。全部换算为 MiB |
| Memory Detail | NativePss、Gfx、EGL mtrack + GL mtrack（GL）、Unknown、Dalvik Heap、Dalvik Other、Stack、Cursor、Ashmem、Other dev 均取 `dumpsys meminfo PID` 明细表的 Pss Total 列；某设备没有对应行时保留空值。App Summary Graphics 总量另存于 JSON/CSV |
| Swap PSS | `dumpsys meminfo PID` 的 TOTAL SWAP PSS；在内存图、区间统计和 CSV 中显示 |
| VSS | `/proc/PID/status` 的 VmSize（MiB），为虚拟地址空间大小，不等于实际占用内存 |
| 应用线程 CPU | 优先从目标进程的 `/proc/PID/task/*/stat` 读取全部线程并按 TID 差分；不可读时尝试 `top -H` 给出的线程 CPU 百分比。图表按最近 15 秒 CPU 累计占用量选择 Top 5，图例显示线程名与 TID。JSON 会话保存所有可读线程采样，CSV 按 TID 保存名称和 CPU 百分比；这不是每帧线程耗时。旧会话的 UE 专用数据仍可回放 |
| 应用线程数 | `/proc/PID/status` 的 `Threads`，即目标主进程线程数 |
| 电池功耗 | 整机电池放电功耗；曲线标记实测、周期平均或系统模型估算 |

`timestats` 模式的总帧数来自系统每次 `dump` 的 `totalFrames`，平均 FPS 按有效采样窗口加权；P95/P99/Jank 若显示，则来自毫秒直方图桶的近似统计。旧会话未保存这些桶时，总帧数显示为未知。

## REA 对照

此前使用 [REA](https://github.com/morluto/rea) 只读检查本机 PerfDog 缓存数据库的表结构和少量指标列。此次再依据 [PerfDog 的 Android 指标说明](https://www.cnblogs.com/wetest/p/14105138.html)核对：MyPerfdog 已覆盖 FPS/帧时间、应用与整机 CPU、各核频率/使用率、PSS/Swap PSS/VSS/内存分类、GPU 使用率/频率、电池电流/电压/功耗和 CPU/GPU/电池温度；运行时不依赖 PerfDog 或 REA。采集源与窗口不同，数值不保证一致。

小米 12 Pro 的 `dumpsys netstats` 默认是较粗的历史桶；主动 `--poll` 后同一桶的累计字节会更新，因此可按前后两次累计值计算应用 UID 的秒级速率。设备不开放 UID 统计时，Network 显示不可用。GPU 频率等受系统权限限制时也会显示不可读。

这次按高通图表清单增加了 CPU 调度频率上限、系统热状态、屏幕实际亮度、动态刷新率和电池电量；这些值也进入 CSV、会话回放和选区统计。小米 12 Pro 上 CPU0–3 的调度上限节点不可读，CPU4–7 可读，因此曲线会留空缺失核心。屏幕亮度取 `dumpsys display` 当前亮度比例，不用用户设置的亮度值冒充实际值；刷新率取显示设备当前模式。

仍未直接等同 PerfDog 的项目：CPU Usage (Normalized) 的归一化定义/进程跨核归因未核实，不能用普通 CPU 使用率重命名；应用每秒 Recv/Send 缺少可靠的 UID 秒级计数器；Battery 的应用独占能耗不能由整机电池电流推导。GPU Counter 的 General、Stalls、Primitive、Texture、Shader、Memory、Preemption 等属于 GPU 硬件计数器，与普通 GPU 忙碌度不同。Android 官方 [AGI GPU 性能计数器](https://developer.android.com/agi/sys-trace/counters)支持 Mali、PowerVR 和 Adreno，但具体计数器由设备驱动决定。

2026-10-20 对小米 12 Pro（Adreno 730、Android 13）的实机探测：`perfetto --query` 未列出 GPU counter 数据源。[`kgsl_probe.c`](../tools/kgsl_probe.c) 用公开的 KGSL `PERFCOUNTER_GET/READ/PUT` 接口读取 SP 组计数器，注册成功，读取返回 `Operation not permitted`；普通 ADB shell 也无法读取 `/sys/class/kgsl/kgsl-3d0/perfcounter`。高通[内核变更](https://android.googlesource.com/kernel/msm.git/+/4c9d42b9ad46c6ca85ab345279715aaecc24648a%5E%21/)说明该接口默认关闭全局计数器读取，关闭时 `READ` 返回 `EPERM`。REA 已拉取设备上的 PerfDog APK；本机 REA 缺少分析其 Java/原生实现所需的 JADX/Ghidra 后端，因此尚未确认 PerfDog 在该机型上的取数通道。用户复查后确认当前 PerfDog 在这台手机上也采不到这些 GPU Counter；此前可能可用的原因尚未核实。不能用 GPU 使用率等近似量冒充 Shader、Stalls、Texture 曲线。若系统或驱动以后重新开放计数器，再据实测数据接入。

## 已知限制

- timestats 为聚合统计（enable→dump），无逐帧曲线；逐帧曲线需设备允许 `--latency`，桌面 UI 的 `auto` 模式会探测并选择
- GPU 频率和忙碌度可能只开放其中之一。小米 12 Pro（Android 13）普通 ADB shell 可以读取 GPU 忙碌度，但 GPU 频率节点受权限限制；Perfetto 的 KGSL 频率事件也不可用，因此该设备会显示“不可读”。Mali 的 Tiler/Render 利用率需要厂商开放硬件计数器，普通 sysfs 忙碌度不能替代这些值。电池充电或外接电源时不显示放电功耗
- PerfDog 指标的定义、采集权限和采样窗口可能不同；尤其 UE 每帧 Game/Render/RHI 耗时需要引擎埋点或 trace，本工具仅显示系统可读的线程 CPU 占用率。请在同一设备和测试场景下对比，不能直接认为数值一致
- timestats 输出格式已兼容 AOSP 10/11 与联想 ZUI（`layerName =` 风格）；`--latency`/`gfxinfo` 在部分新系统对 release 包受限，属系统隐私限制
- iOS 17+ 使用随软件打包的 `pymobiledevice3` 组件读取 Core Animation 屏幕 FPS、整机 CPU/GPU 使用率、目标进程 CPU/内存/网络及设备可提供的电池数据；这些不是目标游戏的逐帧渲染事件，无法推导目标应用的真实 Jank/BigJank。点击「开始」时先发送带 `--no-kill-existing` 的启动命令，已有进程会保留，未运行的游戏会立即启动；仅当开发者镜像尚未就绪时才先挂载再重试。已在 iOS 18.7.8 上通过 USB 验证 `com.xjl.zx2.HMS32826FK` 自动启动；拔线后无线实测 FPS、GPU、应用和整机 CPU、应用内存及网络均持续返回数据。该机型的无线电池服务在连接时断开，因而无线电流和功耗不可用。部分应用（实测 `com.jayyum.zx2`）可能拒绝自动启动；这时在手机上打开应用，采集器会继续等待并自动接入进程数据。采样前手机须解锁，否则开发者镜像挂载会返回 `DeviceLocked`。
