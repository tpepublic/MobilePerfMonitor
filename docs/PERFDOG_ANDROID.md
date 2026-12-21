# PerfDog 在 Android 手机上部署了哪些组件

**与七项 GPU 硬件指标关联最直接的程序是 `PerfDogServer`。** 在两台手机的主程序里都核对到了 KGSL 申请、读取、释放三种操作。APK 的 `ViewService` 会连接主程序，也能处理基础 GPU 使用率和频率请求。现有证据没有把七项计数器的读取定位到这个前台服务。

复核小米 12 Pro 留存版和桌面内置的 API 33 ARM32 版后，确认原生主程序会在申请事件前尝试启用驱动的 `perfcounter` 开关。能否写入以及当时的实际状态仍未知。详见[初始化与读取失败处理](ADRENO730.md#从初始化到第一个有效窗口)。

## 安装和运行是两件事

两台手机上各找到一个名为 `com.perfdog.app` 的普通 Android 应用。另外，桌面端还提供一批放在 `/data/local/tmp` 的独立程序。把 APK 单独解开看不到这批采集程序。

| 对象 | 小米 12 Pro，Android 13 | 红米 K30 Pro，Android 11 |
| --- | --- | --- |
| 设备与系统 | Adreno 730，MIUI V14.0.18.0.TLBCNXM | Adreno 650，MIUI V12.2.2.0.RJKCNXM |
| 应用版本 | 2.0，版本码 9236 | 2.0，版本码 9234 |
| APK 的运行情况 | 只读快照中 `ViewService` 以前台服务运行，应用身份为 `u0_a357`，未见 VPN 服务运行 | 检查时有安装记录，未见运行中的 PerfDog 应用或服务 |
| 主程序及扩展 | `PerfDogServer`、`PerfDogServerExt` 都是 `shell`，SELinux 域均为 `u:r:shell:s0` | 程序留在手机上，未见这两个进程 |
| 与电脑文件的关系 | APK 的 `classes.dex` 与桌面内置 9238 版逐字节一致，原生库有差异 | APK 完整 SHA-256 与电脑的四份缓存相同 |

小米的状态来自切换测试设备前保存的快照。此后的设备实验只使用红米。没有启动 PerfDog 录制、读取账号或业务数据、修改 GPU 设置、安装或替换 APK。运行状态只代表检查时刻。

## 谁启动谁

电脑安装目录中的 `PerfDog.jar` 包含 `android/launch.sh` 和 `android/launch_ext.sh`。红米上同名的两个脚本都与桌面副本的完整 SHA-256 匹配。结合脚本、DEX 入口和 APK 的清单，可以区分三条路径。

| 启动路径 | 代码中能确认的行为 |
| --- | --- |
| `launch.sh` → `PerfDogServer` | 直接启动原生主程序。两台手机上的文件都是 ARM32 ELF |
| `launch_ext.sh` → Android 的 `app_process` → `PerfDogConsole.dex` | 进入 `com.perfdog.cmd.Console.main`，设置进程名为 `PerfDogServerExt`，创建连接和请求处理线程。没有额外的同名 APK |
| `MainActivity` → `ViewService` | 启动普通 Android 服务，建立连接和消息处理线程，创建通知并进入前台。该服务主动连接手机本机的 PerfDog 服务，接收数据、更新悬浮窗，并按请求回传部分信息 |

主程序和扩展脚本有各自的启动入口。不能从文件存在推断每次测试都会启动所有组件，也不能从进程名推断其读取权限。Android 对 [Service 的说明](https://developer.android.com/develop/background-work/services)解释了默认的进程和生命周期行为。

## APK 内部

用 Android SDK 的 `aapt`、`dexdump` 和 NDK 工具离线检查了清单、DEX 方法分支和 ARM64 原生库。9234、9236 和桌面内置 9238 版都有一个 Activity 和两个 Service，均以 API 28 为目标。清单声明了悬浮窗相关权限、网络访问和网络状态、请求忽略电池优化、前台服务。声明权限不能证明用户授予了全部权限。

| 组件 | 可核对的功能 |
| --- | --- |
| `com.perfdog.app.MainActivity` | 在 `onCreate` 中启动 `ViewService`，还有悬浮窗设置及 VPN 授权的处理路径 |
| `com.perfdog.app.ViewService` | 创建通知及悬浮窗，更新帧率、CPU、内存、功耗等显示项和录制计时，处理弱网模板名、收发字节数、连接数等消息 |
| `ViewService` 启动的连接线程 | 9234 和 9236 的 `com.perfdog.app.b` 会主动建立回环连接。代码中有电池、电压及进程内存查询，也会把收到的消息交给显示线程。另一路负责接收客户端请求 |
| `com.perfdog.app.NativeInterface` 与 `libnativeinterface.so` | 两个实装版本均有按数据类型分派的逻辑，`GPU_USAGE` 调用返回浮点数的 `d()`，`GPU_FREQ` 调用返回整数的 `e()`。还有 CPU 温度和设备特定的帧率分支。分支存在不代表在每台设备上都能取值 |
| `com.perfdog.vpn.service.LocalVpnService` | 可通过 Android 的 [VpnService](https://developer.android.com/reference/android/net/VpnService) 创建本地虚拟网络接口。包内另有网络分析、弱网模板、延迟模拟及流量统计逻辑。两次现场检查都没有看到该 VPN 服务在运行 |
| `libnative_lib.so` | 导出 Ping、ICMP 和网络处理相关的原生函数。单看库导入了通用的 `ioctl` 不能将其归为 GPU 采集库 |
| `libpxr_api.so` | 两个手机 APK 的 ARM64 目录都有 Pico XR 库，代码还检查制造商是否为 Pico。桌面 9238 版未包含此文件 |

**基础 GPU 数据和七项硬件计数器应分开判断。** APK 的上述处理分支明确涉及 GPU 使用率与频率。未在这两个版本的 APK 中确认读回 VS、PS、着色片元、周期、两种带宽及纹理 L1 未命中率的实现。

## APK 外部

| 文件 | 证据和作用 |
| --- | --- |
| `PerfDogServer` | 两个手机版本都含 `GpuCounterMetric`、`MetricValue` 和 Perfetto 的 `GpuCounterConfig` 等类型。比对原生调用参数与[公开 KGSL 定义](https://android.googlesource.com/kernel/msm/+/12d6459848fcd3bf073765e61299d8d87ec14fdf/include/uapi/linux/msm_kgsl.h#814)，可确认两者都有直接申请、批量读取及释放事件的代码。类型和代码存在不足以确认某次录制实际选用的后端 |
| `PerfDogConsole.dex` | 可调用 Android 框架查询应用和进程信息、内存、网络、电池、亮度、温度状态和截图。小米版本还含屏幕刷新率处理分支 |
| `libPerfDogConsole32.so`、`libPerfDogConsole64.so` | 供上述 DEX 按位数加载。`asByteArray(HardwareBuffer)` 与 Android 硬件缓冲区的锁定、复制、解锁操作出现在截图处理路径 |
| `PerfDogPerf` | 两台手机上的文件都与桌面 ARM64 版本相同，内部包含 [Simpleperf](https://developer.android.com/ndk/guides/simpleperf) 的事件和采样记录帮助文字。未确认它负责这七项数据 |
| `atrace` | 红米副本与桌面 `atrace.zip` 中 API 30 的 ARM32 文件相同，可用于 [Android 跟踪事件](https://perfetto.dev/docs/data-sources/atrace) |
| `libPVRScopeDeveloper.so` | 红米上存在，导出 PVRScope 计数器函数。它属于 [PowerVR 分析接口](https://docs.imgtec.com/tools-manuals/pvrtune-manual/html/pvrscope-manual/topics/pvrscopestats.html)。大小和哈希与桌面包里的各版本均不同，无法确认是哪个工具放置的，也未确认在 Adreno 上加载过 |

两份 Console DEX 都包含 `TOGGLEGPUCOUNTERNTF` 和 `kEnableGpuCounterError`。继续追踪枚举引用可见，前者出现在公共消息分派表中，后者属于错误码。在已核对的 `com.dj` 请求处理分支中没有找到对应的硬件读取处理。仅凭这两个字符串无法把扩展进程判定为采集者。

### 本次核对的文件指纹

以下是 SHA-256 的前 16 个十六进制字符，便于复查版本。电脑列使用安装目录 `PerfDog(v12.0.260136)` 的 JAR 内文件。主程序按实际系统 API 及 ARM32 比对。

| 文件 | 小米 12 Pro | 红米 K30 Pro | 电脑安装包 |
| --- | --- | --- | --- |
| APK | `ed9515ebf0e5df06` | `887cbe94ef7794e0` | `05aaf0a2bbee9d38` |
| `PerfDogServer` | `1df810ab71eda081` | `a9b39b421c2882f2` | API 33 为 `f7e5440992b7010f`，API 30 为 `996a2b43b600bd2c` |
| `PerfDogConsole.dex` | `9c1d23ce9c5d8f7b` | `b09577f197ffeb0d` | `9c1d23ce9c5d8f7b` |
| `libPerfDogConsole32.so` | `f8a8731670f5fe4c` | `f8a8731670f5fe4c` | `2976f71701d75164` |
| `libPerfDogConsole64.so` | `91b651eed032c22a` | `91b651eed032c22a` | `9a131ecafe6db1b9` |
| `PerfDogPerf` | `62c79ce2e6eb1a45` | `62c79ce2e6eb1a45` | `62c79ce2e6eb1a45` |

## 红米上的独立对照

这一节记录最初的五项验证。后续已独立校验两个读取带宽指标，七项均接入桌面端，最新结果见[红米 K30 Pro 的 KGSL 采集服务](ADRENO650.md)。

问题是读取 GPU 事件是否要求同时运行 PerfDog 的手机服务。红米已安装 PerfDog，测试没有卸载它。在绘制之前、期间和之后核对进程，均未发现名字包含 PerfDog 或 WeTest 的进程。使用本项目的 [KGSL 探针](../tools/kgsl_probe.c) 及 [离屏 Vulkan 负载](../tools/gpu_workload.c)，以 ADB shell 身份运行。未调用 PerfDog 的任何文件或实时接口。

1. ARM32、ARM64 两种探针均成功申请和读取 `SP_BUSY_CYCLES`。对照期间 GPU 负载持续 3 秒，完成 914 次绘制。
2. 用一个独立的 ARM64 测试程序保持计数器申请，约每 250 毫秒批量读一次 12 个原始事件，连续 7 秒。先读基线，期间运行 3 秒离屏绘制，再读结束后的状态。单层和四层各运行一次。两轮各得到 29 次快照、28 个差分窗口，其中各有 11 个窗口完全位于绘制期间。计数从两个快照相减取得，避免把启动前积累的值当成当前速率。
3. 两轮均关闭 Vulkan 管线统计，避免它干扰 KGSL。单层和四层均使用 512 × 512 的全屏三角形，绘制时使用相同的着色器。已清理本次推送的测试文件，结束时没有活动跟踪。

### 读取结果

下表只取完全位于绘制期间的窗口。按 [A6xx 硬件事件表](https://git.zx2c4.com/linux-rng/tree/drivers/gpu/drm/msm/registers/adreno/a6xx.xml?id=db5d28c0bfe566908719bec8e25443aabecbb802) 定位事件，计算参考 [Mesa 的 A6xx 性能统计实现](https://chromium.googlesource.com/external/gitlab.freedesktop.org/mesa/mesa/+/d2ac94d4d39b67c454509c585644a84298dbb7d2/src/freedreno/ds/fd_pps_a6xx.cc)。本次没有拿到同一时段的 PerfDog 读数进行校准。

| 目标 | 单层 | 四层 | 解释 |
| --- | ---: | ---: | --- |
| 时钟周期参考值 | 145.42 百万周期/s | 219.98 百万周期/s | 取 CP 的 `ALWAYS_COUNT` 增量，未验证与指定图表的时钟定义是否一致 |
| VS 指令参考值 | 6,294/s | 15,750/s | 全精度 ALU 和 EFU 事件之和 |
| PS 指令参考值 | 5,104.43 百万条/s | 10,835.17 百万条/s | 全精度 ALU、半精度 ALU 的一半及 EFU 之和。与厂商统计是否包含其他指令仍需校准 |
| Fragments Shaded | 103.12 百万片元/s | 218.99 百万片元/s | HLSQ 四像素组增量乘 4 |
| GPU 读取带宽 | 未验证 | 未验证 | 未测得有可靠字节单位的总读量 |
| 贴图读取带宽 | 未验证 | 未验证 | 取得 UCHE 的 TP 读事务计数，不能据此覆盖全部纹理读流量 |
| TexL1 Cache Miss | 69.16% | 69.22% | 纹理管线 L1 未命中缓存行数除以请求缓存行数，按窗口合计值计算 |

**片元数有额外的数量核对。** 单层 1,181 次绘制，按绘制次数、层数、分辨率和全程绘制时间计算约 103.12 百万片元/s。四层 627 次绘制，约 218.91 百万片元/s。上表读取值来自绘制内部约 2.75 秒，两种口径的起止时刻有差异。整段 7 秒的计数还包含绘制之外的活动，单层及四层整段片元量分别比测试工作量多约 5.58% 和 0.04%。不能将整机计数直接归到一个应用。

这组实验能确认在这台红米当前系统上，独立原生程序可在没有运行 PerfDog 服务的情况下读取这些 GPU 事件。不能据此判断已安装的 APK 是否曾改变过环境，不能外推到小米 12 Pro，也不能据此认定 PerfDog 的七项换算公式。小米 12 Pro 上先前的读取拒绝见[独立负载验证](ADRENO_COUNTERS.md#真机独立负载验证)。
