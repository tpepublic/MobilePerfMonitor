# MobilePerfMonitor — Android / iOS 性能采集工具

Android 通过 adb 读取系统性能数据；iOS 通过随工具提供的 MobilePerfMonitorIOS 组件读取可用指标。Android 逐帧 `latency` 可用时读取 SurfaceFlinger 上屏时间戳，否则使用 `timestats` 聚合 FPS。CPU、GPU 和电池指标按设备权限尽力采集，界面会标明不可用或估算数据。

## 功能

- **FPS 数据源**：桌面 UI 自动按应用包名匹配渲染图层、优先读取逐帧 `latency`，不可用时退回 `timestats` 聚合 FPS；命令行仍可指定数据源和图层，支持 `gfxinfo`
- **iOS 采集**：自动发现已连接且信任本机的 iPhone/iPad，按 Bundle ID 选择应用；采集 Core Animation 屏幕 FPS、应用 CPU、应用 `physFootprint` 物理内存、整机 GPU 使用率，以及设备开放时的电池电流、电压、温度和电量。可自动尝试启动应用；若应用稍后才启动，CPU 和内存会自动接入。iOS 数据沿用区间统计、打点、JSON 回放和 CSV 导出；CSV 使用 iOS 专有内存/CPU 字段名，避免与 Android PSS 和单核 CPU 口径混淆
- **CPU / GPU**：显示应用 CPU、整机 CPU、各核频率、CPU Frequency Limits（当前调度频率上限）与各核使用率；分别探测高通 KGSL 与 Mali/devfreq 的 GPU 频率、忙碌度，可读一项就显示一项。GPU 忙碌度每个采样周期重试，`gpubusy=0 0` 视为无有效采样窗口
- **Network**：按目标应用 UID 显示接收/发送速率（KiB/s），通过系统 netstats 主动刷新累计字节并按实际采样间隔差分；曲线、区间统计、JSON 和 CSV 均保存。共享 UID 的应用流量会合并统计
- **系统状态**：Android 热限制等级（0–6）、屏幕实际亮度、当前显示模式刷新率和电池电量，各有实时曲线；设备拒绝读取时该曲线显示不可用
- **温度 / 内存 / 应用线程**：显示电池、CPU、GPU 三类温度；Memory Usage 展示 PSS、Swap PSS、PrivateDirty、PrivateClean、VirtualMemory、AvailableMemory、JavaHeap，Memory Detail 展示 NativePss、Gfx、GL、Unknown、Dalvik Heap、Dalvik Other、Stack、Cursor、Ashmem、Other dev；缺失的系统分类显示 `--`。额外保留 RSS 实时值和 VSS 曲线；线程图自动展示最近 15 秒 CPU 最活跃的 5 条目标进程线程，适用于 UE、Unity 及其他引擎
- **设备信息**：设备信息按钮显示型号、系统、SoC、核心频段/簇、GPU/OpenGL、RAM、Swap、Root 状态、序列号和 ROM 信息
- **电池数据**　电池端功率、电压和电流各有一张图。插电时仍然记录可读的电池数据，放电功耗留空。
- **每帧指标**　支持 GPU 每帧忙碌时间、应用 CPU 每帧消耗、整机每帧能耗，Android 还支持每帧三角面数估算。均可选区统计、回放 JSON 和导出 CSV。
- **GPU 硬件计数器**　Android 自动探测 GPU 时钟周期、VS 和 PS 指令数、着色片元数、GPU 读取带宽、贴图读取带宽、纹理 L1 缓存未命中率和裁剪前图元速率（Pre-clipped Polygons/Second）。可用项目由设备驱动决定。
- **原生桌面 UI**：实时卡片、时间曲线、顶部区间时间轴和打点；在任一图表拖选区间，各图使用同一时间坐标，并在图内显示自身指标的均值、最低和最高值
- **历史区间与文件**：顶部时间轴与图表共用缩放、回看范围；单击已保存的打点区间或备注区间，会高亮该区间、将图表定位到相应时间，并在各图显示区间统计。左侧“打开文件”按钮可选择 JSON 记录，“历史记录”按钮可选择最近记录或返回实时采集；打开历史记录时会先停止并保存正在进行的采集
- **保存 / 读取**：停止采集时自动保存完整 JSON 会话（全部图表数据、单点标注和打点区间），默认文件名为“应用包名_时间.json”，不带 `fps_` 前缀；全量和选中区间 CSV 沿用会话名，旧会话导出时会去掉 `fps_` 前缀；`--load` 可回放曲线或 CLI 统计
- **可调采样周期**：UI 可选 0.5 / 1 / 2 / 5 秒，默认 1 秒，运行中可切换；FPS 与设备指标使用独立后台循环。选择 2 / 5 秒时，`latency` 逐帧时间戳仍每秒读取一次，防止 SurfaceFlinger 的短历史环丢帧；其他指标按所选周期尝试读取。ADB 命令耗时可能拉长实际间隔，曲线保留真实时间戳
- **左侧信息栏**：设备、应用、采集控制、实时指标及保存操作集中在窗口左侧约 10% 宽的滚动栏；按钮、字号和间距采用紧凑布局，短指标两列排列，数据目录显示简称（点击可查看完整路径），右侧用于图表
- **图表管理**　33 张图表可以单独显示、隐藏和拖动排序。下次启动时沿用上次的选择。Android 实时录制按勾选项和必要依赖采集，支持录制中切换。历史回放仅改变显示。
- **最近窗口 FPS** 显示最新完整秒的呈现帧数。聚合模式显示最近采样值。暂无完整窗口时显示 `--`
- **图表交互**：图上**滚轮缩放**时间跨度（上滚放大、下滚缩小，最小 2s），底部**横向滚动条**回看历史（滚到最右=跟随最新），右键菜单可复位视图；图表联动
- **FPS 区间统计**：拖选时间区间后，在 FPS 图内显示 FPS≥18 和 FPS≥25 的采样点占比；恰好等于阈值的采样点计入，无有效 FPS 点时显示 `--`
- **曲线读数**　每张图显示最新值。多曲线图按名称和颜色区分，鼠标悬停可查看采样值。GPU 计数器在等待数据时以较低的高度显示，收到数据后展开。
- **FPS 纵轴** 随数据扩展，可显示超过 60 的实测值

## 前置条件

- Windows x64 用户可以直接解压[完整发行包](https://github.com/tpepublic/MobilePerfMonitor/releases/latest)运行。下载源码后，双击根目录的 `start_ui.bat` 自动准备环境并启动源码，或双击 `build_and_run.bat` 构建并启动 exe。首次准备组件需要联网，详见[项目首页](../README.md)。
- Android 设备需要开启 USB 调试并授权。直接运行 Python 命令时，需要带 Tkinter 的 Python 3.7+，程序优先使用已准备好的 ADB，也可以通过 PATH 或 `--adb` 指定。
- 源码构建的 iOS 采集组件位于 `runtime\MobilePerfMonitorIOS`，旧版成品包的组件可与 `MobilePerfMonitor.exe` 同级。直接运行主程序，不需要用户安装 Python、tidevice 或 pymobiledevice3。手机需已解锁并信任本机，电脑需有 Apple Mobile Device 驱动。启动采集时工具自动准备开发者镜像，再采集屏幕 FPS、整机 GPU 使用率、应用 CPU/物理内存及可用的电池数据；具体指标以设备返回的数据为准。iOS 17.0–17.3.1 在 Windows 上的隧道仍受系统权限和驱动限制，详见上游[连接说明](https://github.com/doronz88/pymobiledevice3/blob/master/docs/guides/ios17-tunnels.md)。
- iOS 无线首次使用先通过 USB 信任电脑，手机和电脑接入同一局域网，在工具中选中 iPhone 并点击「无线连接」。工具会启用 Wi-Fi 连接并通过 USB 建立 iOS 17+ 开发者服务所需的 RemotePairing 记录；拔下 USB 后点击「刷新设备」，列表应显示「iOS 无线」。无线发现无需输入 IP。无线 FPS、GPU、CPU、内存和网络共用一条开发者连接，避免多个采样流互相断开。「无线连接」会先建立配对并验证开发者采集通道；若电脑 Wi-Fi 断开，即使手机保留 192.168.x.x 地址也无法无线采集。Windows 若始终发现不到无线设备，请检查 Apple Mobile Device 服务；Microsoft Store 的 Apple Devices 服务可能不向 usbmux 暴露无线设备，参见上游[安装说明](https://github.com/doronz88/pymobiledevice3/blob/master/docs/installation.md)。

## 快速开始

以下命令均在仓库根目录执行。Windows 构建步骤见[项目首页](../README.md)。

```bash
# 0) 先诊断（shipping 版必做）：看哪些数据源可用
python src/MobilePerfMonitor.py --diag --pkg com.game.xxx

# 1) 原生桌面 UI 实时监控 —— 双击根目录的 start_ui.bat，或在命令行执行
python src/MobilePerfMonitor.py --ui
#    打开后选择设备和应用，点「开始」；渲染图层和 FPS 数据源自动匹配。
#    上次的选项会自动记住（MobilePerfMonitor_config.json），下次启动自动填好。
#    （未连接设备也能打开 UI；连接后点设备下拉旁的刷新即可。）
#    命令行预填（可选）：--pkg / --layer / --serial 会直接自动开始采集
python src/MobilePerfMonitor.py --pkg com.game.xxx --ui --window 300
python src/MobilePerfMonitor.py --layer "SurfaceView[...]#123" --ui --source latency   # 逐帧实时曲线
python src/MobilePerfMonitor.py --load examples/sample_session.json --ui                       # 演示回放（--demo）

# iOS：也可直接打开界面，从设备下拉列表中选择 iOS 设备与应用
python src/MobilePerfMonitor.py --ios --ui --serial YOUR_UDID --pkg com.example.game

# 2) 命令行采集 + 汇总
python src/MobilePerfMonitor.py --pkg com.game.xxx --duration 60 --out metrics.csv

# 3) 停止采集后自动保存会话（JSON）→ 之后随时回放
#    默认存于程序旁的 sessions 文件夹，也可以用 --save xxx.json 指定文件
python src/MobilePerfMonitor.py --load xxx.json --ui                       # 回放曲线（无需真机）
python src/MobilePerfMonitor.py --load xxx.json                            # 只看统计

# 4) 自测
python src/MobilePerfMonitor.py --selftest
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

### Android 采样时间

支持内置系统采集服务时，工具会在启动时校准手机启动时钟和桌面时间。Android 逐帧曲线从录制最早的采样点起按 `[n, n+1)` 秒统计。恰在窗口末端上屏的帧属于下一秒。启动、暂停恢复或上屏历史被覆盖后，未满整秒的片段只保留观测到的帧。首个完整 FPS 点可能比电流读数晚出现。

选择 1 秒采样周期时，手机尽量在设备整秒末端读取电流。时间戳取自电流查询的中点，电压和充电状态来自同批查询。设备整秒仍用于计算每帧能耗等指标。逐帧 JSON 的 `fps_ts_ms` 标记窗口起点。旧文件可能以手机整秒为起点，回放时用 `t_ms` 重算显示窗口。跨工具比较要核对窗口两端，详见[逐秒复核](FRAME_METRICS.md)与[小米 12 Pro 同机复核](XIAOMI12PRO_CLOCK.md)。

## 每帧指标

图表保留原始采样时间。以下时间匹配规则适用于 GPU 忙碌时间、应用 CPU 消耗和整机能耗。Android 逐帧模式使用手机时钟且采样周期为 1 秒时，读数与最近的完整一秒窗口末端匹配，允许相差 250 ms。缺少该窗口时留空。其他周期和旧逐帧会话使用采样时刻所在窗口的 FPS。`timestats` 和 iOS 按每次采样结束时间和持续时长匹配。FPS 为零或缺少原始读数时，该项留空。旧会话具备原始数据时，回放会自动计算。

| 图表 | 计算方法 | JSON 序列和 CSV 列 |
| --- | --- | --- |
| GPU 每帧忙碌时间 | 整机 GPU 忙碌度百分数 × 10 ÷ FPS，单位 ms/帧 | `gpu_busy_ms_per_frame` |
| 应用 CPU 每帧消耗 | 应用 CPU 使用率百分数 × 10 ÷ FPS，单位 ms/帧 | `app_cpu_ms_per_frame` |
| 整机每帧能耗 | 放电功率（mW）÷ FPS，单位 mJ/帧 | `energy_mj_per_frame` |
| 每帧三角面数（估算） | 整机裁剪前图元速率 ÷ 同期应用 FPS，显示为万面/帧，导出为面/帧 | `gpu_triangles_per_frame` |

例如在 60 FPS 下，整机 GPU 忙碌度 60%、应用 CPU 使用率 300%、放电功率 3,000 mW，对应 10 ms/帧、50 ms/帧和 50 mJ/帧。

- GPU 忙碌度可以独立于 GPU 硬件计数器读取。该指标包含其他进程和系统合成开销，适合比较相同设备和场景下的负载变化，无法给出某一帧的精确渲染耗时。
- Android 按单核 100% 累加应用各线程的 CPU 时间，多线程并行时可以超过一帧的实际用时。iOS 沿用应用 CPU 的归一化口径，三项都以 Core Animation 屏幕 FPS 折算。
- 能耗包括屏幕、网络和后台进程等整机开销。外接电源时留空。使用电荷计周期平均或系统模型估算时，电池数据更新较慢，短时间内的数值只宜参考。
- **每帧三角面数**按输入图元均为三角形估算。Android 的 KGSL 与逐帧上屏时间共用设备时钟时，在每个实际 GPU 窗口内数应用帧，左端计入、右端不计。帧时间未覆盖完整窗口、采集暂停或帧数为零时留空。没有原生窗口的设备时钟数据按采样区间中点匹配 FPS，聚合模式与旧会话使用对应的 FPS 窗口。只有 GPU 数据的导入文件只显示图元速率。
- 例如每秒 1,560 万个裁剪前图元、同期 30 FPS，对应约 52 万面/帧。计数包含整机其他进程、阴影和多次绘制，不能直接当作屏幕可见面数或游戏资源的去重面数。详见[小米 12 Pro 同机双录](XIAOMI12PRO_GEOMETRY.md)。

## Android 按需采集

打开左侧「图表管理」，选择预设，再按需要双击增减单项。工具沿用上次的勾选状态，不会自动改成低功耗档。

| 预设 | 采集内容 | 建议用途 |
| --- | --- | --- |
| 功耗测试 | FPS、功率、电流、电压、整机每帧能耗 | 用 WiFi ADB 测游戏放电，系统采集服务只处理校时和电池，关闭 GPU 硬件计数器 |
| 常规性能 | 在功耗测试基础上加整机和应用 CPU、GPU 使用率与频率、温度、Memory Usage、应用 CPU 每帧消耗与 GPU 每帧忙碌时间 | 常规定位，不扫描每个线程，不采集网络和八项 GPU 硬件计数器 |
| 全部指标 | 打开全部 33 张图表，实际出数受设备支持范围限制 | 短时综合诊断 |

- 每帧指标依赖 FPS 以及对应的应用 CPU、GPU 使用率、放电功率或裁剪前图元速率。隐藏原始图表后，图表管理中仍会标记必要的数据源。要彻底关闭该来源，需同时关闭相关每帧指标。多个图表可共享同一条原始记录，例如 Memory Usage 包含 VSS，功率包含电流和电压。
- 暂停或全部隐藏后停止周期查询，结束本工具启动的系统采集和 GPU 计数器进程。恢复时重建差分基线，之前的数据保留，停采区间留空。新启动时如已全部隐藏，先选至少一项。
- 支持的 ARM64 手机复用内置可执行文件的 `--system` 模式。桌面按需请求电池、CPU、进程或线程、普通 GPU 指标及温度。这个模式不申请 KGSL 硬件计数器。只采逐帧 FPS 时，系统服务校时后即退出。服务不可用时，使用 ADB 读取对应项目。电池查询共享一次返回，内存和已选的显示、热状态查询合并发送。网络流量与帧时间独立采样。
- 新录制的 `latency` 会话优先使用实际上屏时间。设备只提供帧就绪时间时会提示，并在 JSON 的 `frame_column` 中记为 2，实际上屏时间记为 1。首次读取的历史帧只用于建立基线。平均 FPS 用有效帧间隔总数除以这些间隔的总时长，暂停和历史环覆盖造成的空档不参与平均。每秒 FPS 等完整窗口结束后显示。

新版的[小米 12 Pro 四档 Wi-Fi 实测](XIAOMI12PRO_FOUR_MODES.md)对比不开采集、功耗测试、常规性能和常规加七项 GPU 计数器的功耗、CPU 和帧时间。早期全图表配置的结果见[第二阶段 WiFi 测试](XIAOMI12PRO_WIFI_PHASE2.md)。

## 温度、功率、电压和电流

左侧 CPU 卡片优先显示 `cpuss-0` 的整度读数，缺失时明确显示“CPU 最高温”。“设备温度”图保留 CPU 最高温、GPU 最高温和电池温度，并在有数据时单列 `CPU (cpuss-0)`。新增 CSV 列 `cpuss_0_temp_c`。原来的 `cpu_temp_c`、`gpu_temp_c`、`battery_temp_c` 保持原义。旧会话缺少新列时不会用最高温冒充该传感器的值。

电池电流、电压和功率分别用 mA、mV 和 mW 显示。Android 优先读取 [BatteryManager CURRENT_NOW](https://developer.android.com/reference/android/os/BatteryManager#BATTERY_PROPERTY_CURRENT_NOW) 和 `dumpsys battery` 电压，再尝试 sysfs。系统即时电流保留原始符号，按 Android 约定，正值流入电池，负值流出电池。部分厂商的 sysfs 符号可能不同。仅能读取其中一项时，另一项和功率留空。放电时还可使用电荷计周期平均或系统模型估算，来源记录在 `power_source`。

- `current_ua`、`voltage_uv` 保留微安和微伏。即时电池端功率 `battery_power_mw` 等于电流绝对值乘以电压再除以 10⁹。
- 外接电源时，系统可能同时给手机和电池供电。此时仍可观察电池端功率，但无法由此得出整机耗电，放电功耗 `power_mw` 留空。要观察整机放电，建议用无线 ADB 并拔掉电源。
- JSON 沿用原有 `power` 数组，回放时从电流、电压和来源计算插电时的电池端功率。命令行 `--no-power` 可关闭电池功率采集。

## GPU 硬件计数器

**测量游戏功耗时**，建议使用「功耗测试」。如果只想停用八项 GPU 硬件计数器和每帧三角面数估算，在「图表管理」的「GPU 硬件计数器」一栏点「全部关闭」。录制前全关会跳过硬件计数器探测，录制中全关会结束手机端计数器服务。已勾选的普通 GPU 使用率、GPU 频率、FPS 和电池等指标仍会采集。

**排查渲染开销时**，在「图表管理」中双击需要的计数器，或点「GPU 硬件计数器」旁的「全部开启」。单独勾选「每帧三角面数（估算）」会自动保留裁剪前图元速率与 FPS 两项采集。KGSL 只申请已勾选项目依赖的硬件事件和所需计时器。仅开启 PS 指令数时，Adreno 730 申请 4 个事件。取消「GPU 读取带宽」会释放 AXI0、AXI1，停止 62.5 ms 高频读取，仍可单独测量贴图读取带宽。Perfetto 也只请求已勾选且匹配的[计数器 ID](https://perfetto.dev/docs/data-sources/gpu)。

录制中更改组合时，旧服务先释放计数器，新服务再建立基线。这一小段时间内 GPU 计数器曲线可能断开，已记录的数据保留，其他指标继续录制。快速连续勾选以最后一次选择为准。录制结束或全关后，KGSL 服务仅撤销本次对开关的修改。若设备原先的 `perfcounter` 为 1，退出后仍为 1。历史回放时显示图表不会启动手机服务。使用外部实时流时，全关会停止本工具的文件读取，外部采集程序由其自身管理。

默认从设备采集。在「GPU 来源」中选择本地实时流，可读取[已授权的 PerfDogService 回调或独立采集器写入的 JSONL](ADRENO_COUNTERS.md#接收已有-perfdogservice-会话)。此时只有八项 GPU 计数器使用外部来源，FPS、CPU、GPU 频率和使用率等仍由原采集器记录。

「打开文件」支持[导入 PerfDog 导出的 .pd 记录](ADRENO_COUNTERS.md#读取已有记录)，以纳秒为原始时间单位，另存 JSON 后回放。离线 `.db` 快照与其他时间单位可用命令行工具读取。MobilePerfMonitor 不启动 PerfDog 测试。

勾选至少一项，选择「GPU 来源 → 设备直接采集（KGSL / Perfetto）」后点击「开始」。ARM64 [Adreno 650](ADRENO650.md) 和 [Adreno 730](ADRENO730.md) 优先启动内置 KGSL 采集服务，分别使用对应的事件表。连接成功后，来源显示为「GPU 来源 · KGSL」。手机端服务无需另装 APK。其他设备及 KGSL 首次出数前失败的会话继续探测 [Perfetto GPU 计数器](https://perfetto.dev/docs/data-sources/gpu)，按驱动公开的名称和单位匹配。

计数器覆盖整机 GPU，选定测试应用不会过滤这些硬件事件。次数类指标为每秒速率，带宽按十进制 MB/s 显示。KGSL 的贴图读取带宽反映硬件纹理通路的流量，包括共享这条通路的缓冲区访问。

Adreno 730 通过 KGSL 取得两路 AXI 和 ALWAYSON 时，手机约每 250 ms 读取全部事件，中间每 62.5 ms 只读两路 AXI 和计时器。首个基线立即发出，之后每 500 ms 合并发送，桌面端按手机时间和界面所选周期汇总。两路 AXI 可用但缺少 ALWAYSON 时，每 62.5 ms 读取全部可用事件。其他 KGSL 配置和 Perfetto 的底层采样周期仍约为 250 ms。详见[小米 12 Pro 游戏中的功耗对照](ADRENO730.md#游戏中的功耗与采集开销)。

在小米 12 Pro 的 [Adreno 730 同机校准](ADRENO730.md#与-perfdog-同时采集的两项校准)中，PS 指令数和贴图读取带宽与 PerfDog 对齐窗口后的平均绝对百分比误差均约 0.12%。贴图读取带宽已含 UBWC 读取，查看或汇总时请勿重复相加。

| 图表 | 图表单位 | JSON 序列和 CSV 列 |
| --- | --- | --- |
| GPU 时钟周期 | 百万周期/s | `gpu_cycles_per_s` |
| VS 指令数 | 百万条/s | `gpu_vs_instructions_per_s` |
| PS 指令数 | 百万条/s | `gpu_ps_instructions_per_s` |
| Fragments Shaded | 百万片元/s | `gpu_fragments_shaded_per_s` |
| GPU 读取带宽 | MB/s | `gpu_read_bytes_per_s` |
| 贴图读取带宽 | MB/s | `gpu_texture_read_bytes_per_s` |
| TexL1 Cache Miss | % | `gpu_tex_l1_miss_pct` |
| 裁剪前图元 · Pre-clipped Polygons/Second | 百万图元/s | `gpu_preclipped_polygons_per_s` |

导出使用未缩放的每秒数量、字节/秒和百分比。JSON 的 `gpu_counter_source`、`gpu_counter_names` 和 `gpu_counter_note` 保存来源、名称和状态。驱动未提供的指标留空。KGSL 只使用同一窗口内有效的硬件增量，无纹理请求时不计算未命中率。Perfetto 启动时遇到全零会等待有效读数，收到过非零值后正常记录空闲时的零值。 KGSL 的 `gpu_polygon_window_ms` 保存图元窗口在手机 BOOTTIME 时间轴上的实际毫秒数，可与上屏时间共同核算图表读数。

**Adreno 730 的 GPU 读取带宽**使用 AXI0 和 AXI1 同时有效的时段。JSON 和 CSV 中的 `gpu_read_coverage_pct` 表示这些时段占整个窗口的百分比。没有这一列的旧会话无法判断覆盖率。

- 覆盖率 100% 表示整个窗口具有连续的两路读数。
- 覆盖率达到 90% 且低于 100% 时，图上显示黄圈，悬停可查看比例。带宽只代表有效时段的平均值。统计完整窗口流量或做严格对比时，请筛选覆盖率为 100% 的记录。
- 覆盖率低于 90% 时，带宽留空、折线断开，其他计数器照常计算。阈值按实际时间判断，显示的 `<90%` 表示四舍五入后可能看似达标的临界值。

频繁读取可能改变 GPU 的空闲状态和功耗。实测空闲时仍能读到少量整机访问，程序保留原值。详见[小米 12 Pro 的 AXI 复位实测](ADRENO730.md#axi-复位与读取带宽)。

当多个不同名称的 Perfetto 数据源都能匹配指标时，工具按匹配数量从多到少试读，优先选取有非零样本的来源。检测到已有跟踪或无法确认状态时跳过额外试读。若没有检测到非零值，保留匹配最多的数据源等待有效样本。不同来源的计数器 ID 独立解析。

实时图和历史回放会把当前窗口没有样本的 GPU 硬件计数器合并为一条提示，只列出在图表管理中勾选的项目。有数据的图表仍单独显示。录制期间，如果计数器采集已退出且尚无任何计数器样本，点击「重试 GPU 采集」会重新探测数据源。其余指标和时间轴保持不变。

KGSL 已返回有效数据后若采集流中断，工具会在 0.5 秒后尝试重连，必要时再等 1 秒尝试一次。重连成功后从新的计数器基线开始，图中保留缺口。暂停、停止或关闭计数器会取消等待。驱动明确拒绝读取时不会触发这两次重连。

**检查读取状态**

在工程目录执行 `python src/MobilePerfMonitor.py --diag --serial 设备序列号`。KGSL 会报告试读窗口内返回的指标数。Adreno 730 还会报告硬件事件申请情况，八项全开时共 19 个事件，包括 1 个 ALWAYSON 计时事件和 18 个图表依赖。申请成功后仍需连续读到有效快照才能计算速率。Perfetto 在没有其他跟踪会话时试读 1.5 秒。试读期间保持画面更新，有助于区分空闲和读取失败。

**Adreno 730 的直接采集和试读会尝试启用设备级 `perfcounter` 开关。** 如果开关原来关闭且写入成功，服务退出时会尝试恢复原值。原值已启用或无法确定时不改动开关。请避免与其他 GPU 分析工具同时采集。Adreno 650 和外部数据源不执行这一步。

Adreno 730 的 ALWAYSON 计时器发生复位或停滞时，工具自动使用手机启动时钟计算当前窗口的速率，硬件计时恢复后自动切回。除上述 AXI 处理外，业务事件复位时跳过依赖它的窗口读数。详见[计时复位的真机复测](ADRENO730.md#计时复位的真机复测)。

在 `MobilePerfMonitor.log` 或保存会话的 `kgsl_startup.perfcounter` 中查看初值、写入时的打开结果、写入返回值、关闭结果和回读值。各阶段单独保留错误码。写入结果为 1 表示写入一个字节，0 表示短写，-1 表示写入调用失败，`null` 表示未执行。写入成功后仍要对照回读值和硬件读数。恢复操作另记为 `perfcounter_restore`，强制终止进程时不保证执行。

如果本工具临时启动的高通采集进程报告 `IOCTL_KGSL_PERFCOUNTER_READ` 返回 `EPERM`，诊断会提示“高通驱动拒绝读取 GPU 硬件计数器”，优先显示开关操作的实际错误码。实时采集遇到连续全零且确认本次进程被拒绝时，会结束本次 Perfetto GPU 采样，其余指标继续工作。单凭全零无法判定权限被拒，工具会继续等待。

[两台小米 12 Pro 的实测](ADRENO_COUNTERS.md#两台小米-12-pro-的对照)中，澎湃 OS1.0.12.0 在开关初值为 0 和 1 时均采到当时的七项，会话来源为 `kgsl_a730`。初值为 0 的手机由服务自动启用并恢复，无需手动操作。该机此前在 MIUI 14.0.18.0 上无法访问开关，批量读数被拒。判断设备是否可用时，请同时查看实际采样数和来源。事件全部申请成功后，还需核对实际读数。新增图元计数器已在 [Adreno 730 上独立验证](XIAOMI12PRO_GEOMETRY.md)。

**Perfetto 采集组件**

工具优先使用系统已注册的 GPU 数据源或系统启动器。在支持 GPU 分析的 ARM64 Android 手机上，如果缺少系统启动器，工具会经 ADB 临时运行随包的 [启动器](../tools/gpu_counter_producer.c)，调用手机自带的厂商库。启动后删除临时文件，停止采集时结束本次会话的进程。无需安装 APK、获取 root 或在电脑上安装 NDK。启动接口参考 [Android 系统源码](https://android.googlesource.com/platform/frameworks/base/+/aml_wif_351410040/cmds/gpu_counter_producer/main.cpp)。

只有修改启动器源码才需要用 NDK 重新编译。仓库内的 ARM64 文件用 NDK 28.2 在工程根目录构建。

```powershell
$clang = Join-Path $env:ANDROID_SDK_ROOT 'ndk\28.2.13676358\toolchains\llvm\prebuilt\windows-x86_64\bin\clang.exe'
& $clang --target=aarch64-linux-android26 -Oz '-Wl,-s' '-Wl,--build-id=none' -Wall -Werror tools/gpu_counter_producer.c -ldl -o assets/android/mpm-gpu-arm64
```

## UI 功能

- **设备 / 应用选择**：左侧下拉列出 adb 设备和设备上的三方应用（也可手动输入包名）；点击「开始」时，若应用不在前台则通过 adb ActivityManager 启动，再自动排除启动页图层并选择渲染图层及 FPS 数据源
- **无线连接**：选中 USB 设备后点「无线连接」，工具从手机 Wi-Fi 接口自动获取地址并按需开启 adb TCP 5555；USB 与无线同时在线时优先使用选中的连接。启动采集前会核对设备序列号，断线后会重试一次。没有 USB 时先尝试上次无线地址，再通过 ADB mDNS 自动发现已配对设备，无需输入 IP。自动连接会核对硬件序列号，避免误切换到另一台手机；首次无线调试仍需手机完成系统配对。采集中 USB 断开时自动保存，并每 10 秒尝试发现同一设备、恢复采集。mDNS 不可用且没有可用的历史无线地址时，需要先接一次 USB
- **自动进入游戏**：选择包名后点击「开始」，工具会在 USB 或已连接的无线 adb 设备上自动启动未处于前台的游戏，并最多等待 60 秒寻找实际渲染图层及进程；仅有残留启动页图层、没有目标进程时不开始空采集。若屏幕熄灭或锁定，需先在设备上手动唤醒并解锁
- **录制目录**　默认构建在工程根目录生成 `MobilePerfMonitor.exe`。停止采集后，完整 JSON 会话自动写入同级的 `sessions`，不受启动时工作目录的影响。左侧「打开目录」可查看文件，导出 CSV 和选中区间时也默认打开这里。手动选择的其他数据目录仍会保留。
- **记住上次选项**　源码版和构建版共用程序目录的 `MobilePerfMonitor_config.json`。首次升级时，如果新配置不存在，程序会读取旧配置，保留设备、应用、采样周期和图表布局。后续保存使用新文件名。图层与数据源每次重新检测。
- **运行日志**　程序目录中的 `MobilePerfMonitor.log` 记录运行情况，`ui_error.log` 记录界面异常。
- 每次点击「开始」生成独立会话文件；点击「停止」或切换录制时自动保存已有数据
- 启动后直接显示**原生桌面窗口**，不启动浏览器；`--port`/`--no-browser` 仅为兼容旧脚本保留
- 左侧可查看 FPS、裁剪前图元速率、四项每帧指标、整机 CPU、GPU 使用率、电池功率、电压、电流、三类温度、应用 PSS/RSS 和热点线程。区间统计在对应图表内显示。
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

## 从历史录制导出 CSV

在工程根目录运行以下命令即可离线导出。请使用新的输出文件名，已有文件会保留。

```powershell
.\MobilePerfMonitor.exe --load .\examples\sample_session.json --out .\sessions\sample-export.csv
```

Android 逐帧 CSV 保存原始帧间隔、刷新周期 `refresh_ms` 和时间来源 `frame_column`。桌面时序 CSV 用 `fps_start_ms` 与 `fps_end_ms` 标明已知窗口，`frame_metadata` 保存复算所需的零点、断点和选区上下文。TimeStats 保留原始窗口时长和直方图。

旧 CSV 可能缺少断点、刷新周期或独立的 RSS 列。精确复核优先用原始 JSON。下面的命令分别导出选区时序和逐秒明细。只有连续覆盖的完整秒才填 FPS。时间相对录制零点，选区左闭右开。

```powershell
python -B src/MobilePerfMonitor.py --load 对局.json --range 0 770 --out 选区时序.csv
python -B src/MobilePerfMonitor.py --load 对局.json --range 0 770 --seconds-out 逐秒.csv
```

## 指标口径

| 指标 | 定义 |
| --- | --- |
| Avg FPS | 新版 latency 用有效帧间隔数 × 1000 ÷ 这些间隔的毫秒数之和，按结束时刻入选 |
| FrameTime | 相邻真实上屏时间戳间隔（ms） |
| Jank（估算） | 帧间隔同时严格大于前三帧均值的 2 倍和 `2000 / 24` ms。命中或计时中断后重新积累三帧 |
| BigJank（估算） | Jank 中严格超过 125 ms 的事件，已计入 Jank |
| Slow | 帧间隔 ≥ 50 ms，单独计数 |
| Drop | 同一连续段内，前后相邻的完整秒 FPS 下降超过 8 |
| 应用 CPU | 应用主进程的 CPU 时间增量，单核占满约 100%，多线程可超过 100% |
| 整机 CPU | 所有核心总 CPU 时间中非空闲的比例，范围 0–100% |
| GPU 使用率 | 高通 KGSL `gpubusy` 用 `busy / elapsed × 100%`，`0 0` 不作为 0%；另尝试 KGSL/devfreq 百分比与 `busy_time / total_time`，Mali 尝试 utilization/load。部分设备不开放节点；与 PerfDog 的采集通道可能不同 |
| CPU Frequency Limits | `/sys/devices/system/cpu/cpuN/cpufreq/scaling_max_freq`，不可读时尝试共享策略的 `policy*/scaling_max_freq`；拒绝访问的核心留空，不用硬件 `cpuinfo_max_freq` 冒充调度上限 |
| Network | `dumpsys netstats --poll` 后按目标 UID 汇总 `tag=0x0` 历史计数，再以真实采样时间差计算收发 KiB/s；仅在设备允许 shell 刷新时可用。属于 UID 流量，多个包共享 UID 时无法分开 |
| 电池温度 | `dumpsys battery` 的 temperature，单位为 0.1°C；该值不可读时尝试 thermal_zone 的 battery |
| CPU / GPU 温度 | 按 `/sys/class/thermal/thermal_zone*/type` 匹配 `cpuss-0`，读取同目录的 `temp`，换算摄氏度后取整数部分。另行保留 CPU 和 GPU 最高有效温度，最高温缺失时尝试 `dumpsys thermalservice`，仍缺失时显示 `--`。见[小米 12 Pro 温度与内存实测](XIAOMI12PRO_CPU_MEMORY.md) |
| CPU 各核使用率 | `/proc/stat` 各 `cpuN` 行非空闲时间增量 / 总时间增量；每核心 0–100%，未经频率归一化 |
| 应用 PSS 内存 | `dumpsys meminfo PID` 的 TOTAL PSS，按共享页比例分摊的应用内存；PID 独立于 `/proc/PID/stat` 获取，进程 CPU 读取受限时仍尝试采集内存 |
| 应用 RSS 内存 | 卡片优先显示 `dumpsys meminfo PID` 的 TOTAL RSS（`meminfo_rss_mb`），不可读时显示 `/proc/PID/status` 的 VmRSS（`app_rss_mb`）。两者分别以 MiB 统计，时间戳重合时各保留一份 |
| Memory Usage | Memory 为 `dumpsys meminfo PID` 的 TOTAL PSS。PrivateDirty / PrivateClean 取 TOTAL 表对应列。VirtualMemory 和 SwapMemory 同时读取 `/proc/PID/status` 的 VmSize 与 VmSwap。JavaHeap 取 App Summary 的 Java Heap PSS。全部换算为 MiB |
| 整机可用内存 | `AvailableMemory (Android)` 将同一次 `/proc/meminfo` 的 MemFree 和 Cached 先求和再整除 1024，CSV 为 `android_avail_mem_mb`。原始内核 `MemAvailable (整机)` 对应 `device_available_memory_mb`。缺少任一求和项时 Android 读数留空 |
| Memory Detail | NativePss、Gfx、EGL mtrack + GL mtrack（GL）、Unknown、Dalvik Heap、Dalvik Other、Stack、Cursor、Ashmem、Other dev 均取 `dumpsys meminfo PID` 明细表的 Pss Total 列；某设备没有对应行时保留空值。App Summary Graphics 总量另存于 JSON/CSV |
| SwapMemory 与 Swap PSS | VmSwap 为进程状态里的交换量，Swap PSS 为 `dumpsys meminfo PID` 的 TOTAL SWAP PSS。内存图和区间统计分别显示。CSV 对应 `app_vm_swap_mb` 与 `app_swap_pss_mb`。旧会话缺少 VmSwap 时该列留空。见[同机实测](PERFDOG_MATCHED_XIAOMI12PRO.md) |
| VSS | `/proc/PID/status` 的 VmSize（MiB），为虚拟地址空间大小，不等于实际占用内存 |
| 应用线程 CPU | 优先从目标进程的 `/proc/PID/task/*/stat` 读取全部线程并按 TID 差分；不可读时尝试 `top -H` 给出的线程 CPU 百分比。图表按最近 15 秒 CPU 累计占用量选择 Top 5，图例显示线程名与 TID。JSON 会话保存所有可读线程采样，CSV 按 TID 保存名称和 CPU 百分比；这不是每帧线程耗时。旧会话的 UE 专用数据仍可回放 |
| 应用线程数 | `/proc/PID/status` 的 `Threads`，即目标主进程线程数 |
| 电池功率 | 电池端功率，插电时仍显示。放电时可使用电荷计周期平均或系统模型估算 |

`timestats` 总帧数优先使用系统每次 `dump` 的 `totalFrames`，平均 FPS 按有效采样窗口加权，P95/P99 和慢帧数由毫秒直方图近似计算。TimeStats 和 iOS 屏幕 FPS 都缺少有序帧间隔，Jank / BigJank 不可用。算法依据、跨选区历史和实测偏差见[逐秒窗口和卡顿复核](FRAME_METRICS.md)。

## REA 对照

此前使用 [REA](https://github.com/morluto/rea) 只读检查本机 PerfDog 缓存数据库的表结构和少量指标列。此次再依据 [PerfDog 的 Android 指标说明](https://www.cnblogs.com/wetest/p/14105138.html)核对：MobilePerfMonitor 已覆盖 FPS/帧时间、应用与整机 CPU、各核频率/使用率、PSS/Swap PSS/VSS/内存分类、GPU 使用率/频率、电池电流/电压/功耗和 CPU/GPU/电池温度；运行时不依赖 PerfDog 或 REA。采集源与窗口不同，数值不保证一致。

小米 12 Pro 的 `dumpsys netstats` 默认是较粗的历史桶；主动 `--poll` 后同一桶的累计字节会更新，因此可按前后两次累计值计算应用 UID 的秒级速率。设备不开放 UID 统计时，Network 显示不可用。GPU 频率等受系统权限限制时也会显示不可读。

这次按高通图表清单增加了 CPU 调度频率上限、系统热状态、屏幕实际亮度、动态刷新率和电池电量；这些值也进入 CSV、会话回放和选区统计。小米 12 Pro 上 CPU0–3 的调度上限节点不可读，CPU4–7 可读，因此曲线会留空缺失核心。屏幕亮度取 `dumpsys display` 当前亮度比例，不用用户设置的亮度值冒充实际值；刷新率取显示设备当前模式。

仍未直接等同 PerfDog 的项目：CPU Usage (Normalized) 的归一化定义/进程跨核归因未核实，不能用普通 CPU 使用率重命名；应用每秒 Recv/Send 缺少可靠的 UID 秒级计数器；Battery 的应用独占能耗不能由整机电池电流推导。GPU Counter 的 General、Stalls、Texture、Shader、Memory、Preemption 等属于 GPU 硬件计数器，与普通 GPU 忙碌度不同。Android 官方 [AGI GPU 性能计数器](https://developer.android.com/agi/sys-trace/counters)支持 Mali、PowerVR 和 Adreno，但具体计数器由设备驱动决定。

小米 12 Pro（Adreno 730、Android 13、MIUI 14.0.18、驱动 V@0615.50）启动系统自带的高通采集库后列出 45 个计数器，其中 7 个匹配当时的指标表。实测计数器持续返回零值，高通采集进程同时报告 KGSL 读取被拒。该结果只适用于本次测试的系统和驱动版本。普通 GPU 忙碌度仍可通过系统节点单独读取。

可用[真机独立负载验证](ADRENO_COUNTERS.md#真机独立负载验证)复测。脚本会运行短时离屏 Vulkan 绘制，并把全部计数器一起读取和逐项读取的结果分开报告，不会用着色器调用次数替代指令数。 验证裁剪前图元数时可使用 [`--geometry` 三档已知提交量测试](XIAOMI12PRO_GEOMETRY.md#离屏绘制验证)。

## 已知限制

- timestats 为聚合统计（enable→dump），无逐帧曲线；逐帧曲线需设备允许 `--latency`，桌面 UI 的 `auto` 模式会探测并选择
- GPU 频率和忙碌度可能只开放其中之一。小米 12 Pro（Android 13）普通 ADB shell 可以读取 GPU 忙碌度，但 GPU 频率节点受权限限制；Perfetto 的 KGSL 频率事件也不可用，因此该设备会显示“不可读”。Mali 的 Tiler/Render 利用率需要厂商开放硬件计数器，普通 sysfs 忙碌度不能替代这些值。电池充电或外接电源时不显示放电功耗
- PerfDog 指标的定义、采集权限和采样窗口可能不同；尤其 UE 每帧 Game/Render/RHI 耗时需要引擎埋点或 trace，本工具仅显示系统可读的线程 CPU 占用率。请在同一设备和测试场景下对比，不能直接认为数值一致
- timestats 输出格式已兼容 AOSP 10/11 与联想 ZUI（`layerName =` 风格）；`--latency`/`gfxinfo` 在部分新系统对 release 包受限，属系统隐私限制
- iOS 17+ 使用随软件打包的 `pymobiledevice3` 组件读取 Core Animation 屏幕 FPS、整机 CPU/GPU 使用率、目标进程 CPU/内存/网络及设备可提供的电池数据；这些不是目标游戏的逐帧渲染事件，无法推导目标应用的真实 Jank/BigJank。点击「开始」时先发送带 `--no-kill-existing` 的启动命令，已有进程会保留，未运行的游戏会立即启动；仅当开发者镜像尚未就绪时才先挂载再重试。已在 iOS 18.7.8 上通过 USB 验证 `com.xjl.zx2.HMS32826FK` 自动启动；拔线后无线实测 FPS、GPU、应用和整机 CPU、应用内存及网络均持续返回数据。该机型的无线电池服务在连接时断开，因而无线电流和功耗不可用。部分应用（实测 `com.jayyum.zx2`）可能拒绝自动启动；这时在手机上打开应用，采集器会继续等待并自动接入进程数据。采样前手机须解锁，否则开发者镜像挂载会返回 `DeviceLocked`。
