# 小米 12 Pro 的 GPU 计数器试读

新增的[小米 12 Pro 图元实测](XIAOMI12PRO_GEOMETRY.md)覆盖第八项 GPU 计数器和每帧三角面数估算。下文较早的七项测试保留原测量范围。

红米 K30 Pro 上独立 KGSL 服务的七项实测及带宽复测方法见[Adreno 650 采集说明](ADRENO650.md)。小米 12 Pro 的测试覆盖同一台手机的两个系统版本，以及同型号另一台手机。

## 两台小米 12 Pro 的对照

两台均为国行 2201122C（zeus），SM8450、Adreno730v2，系统为 user 构建。普通 ADB shell 的安全域均为 `u:r:shell:s0`，SELinux 均为 Enforcing。两台的 `/dev/kgsl-3d0` 权限均为 0666，`graphics.gpu.profiler.support` 均为 true，`max_gpuclk` 均不可读。

| 项目 | 第一台升级前 | 第一台升级后 | 第二台 |
| --- | --- | --- | --- |
| 系统 | Android 13，MIUI V14.0.18.0.TLBCNXM | Android 14，澎湃 OS1.0.12.0.ULBCNXM | Android 14，澎湃 OS1.0.12.0.ULBCNXM |
| 安全补丁 | 2023-11-01 | 2024-11-01 | 2024-11-01 |
| 内核与 GPU 模块 | 5.10.136，msm_kgsl | 5.10.198，msm_kgsl | 5.10.198，msm_kgsl |
| OpenGL ES 驱动 | V@0615.50 | V@0615.73 | V@0615.73 |
| 开发者选项中的 GPU 调试层 | 开 | 开 | 关 |
| 普通 shell 访问 `perfcounter` | 读、写方式打开均返回 EACCES，原值未知 | 初值 0，服务写入 1，结束恢复为 0 | 初值 1，未写入 |
| ARM64 和 ARM32 单事件试读 | 申请成功，读取均返回 EPERM | 关闭时均报 EPERM，启用后均读取成功 | 均读到 `SP_BUSY_CYCLES` |
| 同一份自有 KGSL 服务 | 18 个事件均可申请，首次读取被拒，0/7 | 18 个事件均可读，7/7，桌面每项 28 个点 | 18 个事件均可读，7/7，桌面每项 27 个点 |

两台在澎湃 OS 上的 `/sys/class/kgsl/kgsl-3d0/perfcounter` 权限均为 0660，属主和组为 root 与 shell，标签为 `vendor_sysfs_kgsl_shell`。[第一台升级后从关闭状态开始采集](ADRENO730.md#第一台升级后的开关验证)，证明普通 shell 可独立启用和恢复计数器。升级前的 EACCES 无法证明当时开关值为 0。系统、内核和驱动一起变化，无法把差异单独归因于 OpenGL ES 驱动版本。

第二台在用户停止 PerfDog 录制后，原有的 GPU 句柄已释放，开关仍为 1。[第二台的四轮负载和一次实时采集](ADRENO730.md#澎湃-os-样机的七项实测)均通过自有服务直接读取，未写开关。无法确认第二台开关由谁启用。以下各节中的小米 12 Pro 均指第一台升级前的 MIUI 14 测试。

## 红米 K30 Pro 与小米 12 Pro 的免 root 对照

**差异可以复现到读取一个硬件事件这一步。** 2026-12-18 用相同源码、NDK 和编译参数分别通过 USB 运行[单事件程序](../tools/kgsl_probe.c)，只申请 SP 组 10 的事件 0（`SP_BUSY_CYCLES`），读取一次后释放。两台设备均以普通 ADB shell 运行。没有写入系统开关、启动 PerfDog 或运行额外绘制负载。两台设备的临时测试程序均已清理。

| 项目 | 红米 K30 Pro（lmi） | 小米 12 Pro（zeus） |
| --- | --- | --- |
| 系统 | Android 11，API 30，MIUI V12.2.2.0.RJKCNXM | Android 13，API 33，MIUI V14.0.18.0.TLBCNXM |
| 内核 | 4.19.113-perf-g9a6b89c | 5.10.136-android12-9-00021-g821df8f5bd36-ab9585204 |
| GPU 和 OpenGL ES 驱动 | Adreno650v3，V@0502.0 | Adreno730v2，V@0615.50 |
| 构建与执行身份 | user，shell，SELinux Enforcing | user，shell，SELinux Enforcing |
| KGSL 设备 | 可打开，设备文件权限 0666 | 可打开，设备文件权限 0666 |
| 读取最高频率 `max_gpuclk` | 权限拒绝 | 权限拒绝 |
| 读取 `perfcounter` 节点 | 路径不存在 | 权限拒绝，实际值未知 |
| ARM64 及 ARM32 单事件试读 | 两者均可申请并读回计数 | 两者均能申请，读数均报 Operation not permitted |
| `graphics.gpu.profiler.support` | 空 | true |
| 启用 GPU 调试层 | 未设置 | 已开启 |
| 此前离屏负载下的七项 | [7/7 有有效窗口](ADRENO650.md#真机校验) | [0/7 有效，读取被拒绝](ADRENO730.md#加入开关初始化后的两轮真机验证) |

单次读值仅验证调用能否成功，绝对数值不能用来比较两部手机的性能。两台的最高频率文件都不可读，红米仍能采到七项。小米只读一个事件仍失败，也就不需要引入 ALWAYSON、七项公式或同时申请过多事件来解释这个错误。

### 驱动差异能确定到哪一步

[小米的内核版本表](https://github.com/MiCode/Xiaomi_Kernel_OpenSource)将红米 K30 Pro Android 11 列入 `cmi-r-oss`。该分支的[读取入口](https://github.com/MiCode/Xiaomi_Kernel_OpenSource/blob/cmi-r-oss/drivers/gpu/msm/adreno_ioctl.c#L120-L128)直接调用[事件读取函数](https://github.com/MiCode/Xiaomi_Kernel_OpenSource/blob/cmi-r-oss/drivers/gpu/msm/adreno_perfcounter.c#L226-L277)，[控制节点定义](https://github.com/MiCode/Xiaomi_Kernel_OpenSource/blob/cmi-r-oss/drivers/gpu/msm/adreno_sysfs.c)里也没有找到 `perfcounter`。这与红米的实测一致。

小米 12 Pro 公开的 [zeus-s-oss 读取入口](https://github.com/MiCode/Xiaomi_Kernel_OpenSource/blob/zeus-s-oss/drivers/gpu/msm/adreno_ioctl.c#L120-L128)也直接调用事件读取函数，但这是 Android 12 分支。手上的 Android 13 手机加载了 `msm_kgsl` 模块，无法核实该模块与公开旧分支一致。[另一份公开的 Adreno 驱动](https://android.googlesource.com/kernel/msm-modules/graphics/+/refs/heads/android-msm-eos-5.15-android14-wear/adreno_ioctl.c#135)在计数器受限时会在遍历事件前返回 `EPERM`。这是吻合现象的一种机制，不能据此断定本机开关值为 0、断定由 SELinux 单独导致，或归因于所有 Android 13 或 Adreno 730 设备。

### 免 root 路径的核对结果

- **普通 ADB。** [UWA 的兼容性说明](https://blog.uwa4d.com/archives/UWA_Gears19.html)提到部分设备允许通过 ADB 启用计数器，也提到小米设备可能限制该功能。此前小米实测以写入方式打开节点即返回 `EACCES`，未取得写入句柄。红米无需这个节点。
- **开发者选项。** 对照两台手机预装“设置”的中英文资源，未发现独立的 GPU 硬件计数器开关。小米已经打开[GPU 调试层](https://developer.android.com/ndk/guides/graphics/validation-layer)，它控制调试层的加载。[HWUI 呈现模式分析](https://developer.android.com/topic/performance/rendering/inspect-gpu-rendering)展示帧耗时。两台设备的 `cmd gpu help` 都只列出 `vkjson`。
- **系统分析工具。** [Android CTS 数据源测试](https://android.googlesource.com/platform/cts/+/a81b6c5/hostsidetests/graphics/gpuprofiling/src/android/graphics/gpuprofiling/cts/CtsGpuProfilingDataTest.java#116)会在声明支持分析时检查 Perfetto 数据源注册。[AGI 的支持说明](https://developer.android.com/agi/supported-devices)还要求系统、厂商驱动和硬件共同支持。小米能注册并枚举七项，但实测未返回有效计数，不能仅凭属性为 true 判定可用。
- **应用内统计。** [图形接口枚举程序](../tools/gpu_extensions.c)确认两台手机均支持 Vulkan 管线统计和 GL 计时查询，均未列出 `VK_KHR_performance_query` 或 `GL_AMD_performance_monitor`。可以在自有渲染程序中测量着色器调用等数据，不能将其当成这七项整机计数器。

这组对照中，红米能免 root 采集七项。第一台小米的 MIUI 14.0.18.0 尚未找到普通 shell 可以使用的开启方式。没有证据表明单纯切换调试层、USB 或 Wi-Fi 能恢复读数。单事件探针本身不会打开开关，若初值为 0，还需通过服务验证启用后的读数。本机对照记录位于 `build/miui-adreno-comparison.json`。

## 停止手机端 PerfDog 后的对照

**仅停止这台手机上的 PerfDog 进程，未恢复七项读数。** 停前确认 `PerfDogServer`、`PerfDogServerExt` 和承载 `ViewService` 的 `com.perfdog.app` 正在运行。停止这三个手机进程后，复测开始、绘制期间和结束时均未见它们重启。没有关闭电脑端程序、重启手机、卸载应用或修改设备开关。

两轮使用 SHA-256 相同的 ARM32 探针、ARM64 探针和 Vulkan 测试程序。七项合并试读使用 4 秒、四层、512 × 512 离屏渲染。两轮开始时均无其他活动 Perfetto 跟踪。

| 手机端 PerfDog 状态 | 绘制次数 | GPU 忙碌度 | 返回值 | 有效指标 | 驱动读取 |
| --- | ---: | ---: | ---: | ---: | --- |
| 三个进程在运行 | 661 | 42.9% | 8 组共 56 个零值 | 0/7 | EPERM |
| 全部停止 | 642 | 42.5% | 8 组共 56 个零值 | 0/7 | EPERM |

两种架构的独立探针在停前、停后均可申请 `SP_BUSY_CYCLES`，在读取时均返回 `Operation not permitted`，空闲和绘制期间结果一致。停后单独请求 GPU 时钟周期，GPU 忙碌度 42.4%，8 次读数均为零，仍有当轮的 EPERM。随后用正式采集线程配合 6 秒离屏绘制（987 次），Adreno 730 使用 Perfetto 路径，匹配 7 项并向图表提交 0 个有效样本。

因此，当前故障不能仅用常驻进程占用计数器来解释。该对照未测 PerfDog 正在录制且出数时的行为，也没有测量重启后驱动状态，无法确定厂商控制开关的实际值。

## 真机独立负载验证

**七项整机计数器可枚举，实测 0/7 能提供有效读数。** 在同一台小米 12 Pro（2201122C、Adreno730v2）通过 USB ADB 的 shell 身份测试。使用项目内的 GPU 采集器、Android 系统提供的高通库和独立编译的离屏 Vulkan 测试程序。没有启动 PerfDog、安装 APK、解锁屏幕或修改系统设置。

验证分为两步。先在测试程序自己的渲染命令上打开 Vulkan 管线统计，再关闭管线统计，保持绘制并单独使用 Perfetto 采集整机计数器。每轮开始前确认没有其他 Perfetto 跟踪。试读保留设备启动时间戳，统计时只包含绘制期间的包。

| 项目 | 本机 ID | 单项试读期间的 GPU 忙碌度 | 单项返回的数值个数 | 非零个数 |
| --- | ---: | ---: | ---: | ---: |
| GPU 时钟周期 | 1 | 44.1% | 8 | 0 |
| VS 指令数 | 119 | 43.4% | 8 | 0 |
| PS 指令数 | 120 | 45.0% | 8 | 0 |
| Fragments Shaded | 118 | 44.3% | 6 | 0 |
| GPU 读取带宽 | 142 | 42.8% | 8 | 0 |
| 贴图读取带宽 | 144 | 44.1% | 8 | 0 |
| TexL1 Cache Miss | 109 | 45.8% | 8 | 0 |

合并试读时，GPU 忙碌度为 46.1%，返回 7 组共 49 个值。七次单项共返回 54 个值。八轮共完成 5,198 次绘制，每轮均确认当轮高通采集器的 `PERFCOUNTER_READ` 返回 `EPERM`。103 个零值只用于诊断，均未作为有效性能读数。忙碌度取自独立的 `gpubusy` 采样窗口，仅用于确认负载。ID 来自设备描述符，不应硬编码到其他机型。

另一次直接使用 MobilePerfMonitor 实时采集线程的 7 秒对照中，离屏完成 1,170 次绘制，原始流收到 9 组全零值，向图表提交的样本数为 0。ARM32、ARM64 独立 KGSL 探针在负载前和负载中均可申请事件，在读值时均被拒绝。

### Vulkan 对照读到了什么

| 512 × 512 离屏绘制 | 绘制次数 | 每次 VS 调用 | 每次片元着色器调用 |
| --- | ---: | ---: | ---: |
| 单层 | 596 | 3 | 262,144 |
| 四层 | 319 | 12 | 1,048,576 |

每轮分成 4 个约半秒的窗口，各窗口的每次绘制调用数一致。[Vulkan 管线统计](https://docs.vulkan.org/refpages/latest/refpages/source/VkQueryPipelineStatisticFlagBits.html)只覆盖测试程序标记的绘制范围，不能直接取到其他应用的整机事件。VS、PS 的目标定义为执行的标量指令数，调用次数与指令数的关系取决于实际着色器和运行路径。

两种架构下的 GLES 2/3 请求均返回 ES 3.2 上下文，暴露 `GL_EXT_disjoint_timer_query` 计时接口。Vulkan 列出 89 个设备扩展，包括 [VK_KHR_pipeline_executable_properties](https://docs.vulkan.org/refpages/latest/refpages/source/VK_KHR_pipeline_executable_properties.html)，其着色器统计属于编译期信息。没有发现 `GL_AMD_performance_monitor` 或 `VK_KHR_performance_query`。simpleperf 可见的 GPU 跟踪点只有显存总量，没有可用于这七项的 GPU PMU 事件。

### 复测方法

在项目根目录使用 [verify_adreno.py](../tools/verify_adreno.py)，以下示例使用本机的 Android NDK 28。替换设备序列号。脚本通过临时编译的 [Vulkan 工作负载](../tools/gpu_workload.c)、[扩展检查](../tools/gpu_extensions.c)和 [KGSL 探针](../tools/kgsl_probe.c)验证实际读数，自动清理设备上的测试文件。报告使用独占创建，请为每次测试选择新文件名。

```powershell
.\runtime\adb.exe devices -l
$ndk = "$env:LOCALAPPDATA\Android\Sdk\ndk\28.2.13676358"
python tools/verify_adreno.py --serial 设备序列号 --ndk $ndk --individual --report gpu-check.json
```

默认做两次 Vulkan 对照和一次合并试读，离屏负载合计约 8 秒。加 `--individual` 后，每个匹配项另加 4 秒。本次匹配全部七项，总负载约 36 秒，另有编译和准备时间。测试会主动产生 GPU 工作量，请与正式的游戏测试分开运行。脚本成功退出表示诊断已完成。查看 `trials` 中的 `kgsl_eperm`、`packets_during_draws`、`samples` 和 `nonzero` 判断可用性。缺少样本或只有零值时，都不能单凭数值断定权限受限。

## 数据在哪一步丢失

MobilePerfMonitor 通过 ADB 在手机上临时运行[启动器](../tools/gpu_counter_producer.c)，由手机的 `libgpudataproducer.so` 向 Perfetto 注册 `gpu.counters`。系统可以返回计数器的名称和编号，但高通采集进程读取数值时收到 `IOCTL_KGSL_PERFCOUNTER_READ` 的 `errno 1`。项目没有把这批零值写成性能数据。

| 检查 | 实测结果 |
| --- | --- |
| Perfetto 描述符 | 列出 45 项，目标 7 项全部匹配 |
| Wi-Fi ADB | 7 项一起试读、只请求时钟周期均被拒绝 |
| USB ADB | 同一台设备匹配 7 项，读取同样返回 EPERM |
| [独立 KGSL 探针](../tools/kgsl_probe.c) | ARM32 和 ARM64 均能申请 SP_BUSY_CYCLES，均在读取时报告 Operation not permitted。这个探针只测试读取接口 |
| 设备开关 | 对 `/sys/class/kgsl/kgsl-3d0/perfcounter` 的只读观察显示 `unknown`、`writable=no`。普通 shell 未读到实际值，文件可写性检查未通过，未尝试写入 |
| Vulkan、OpenGL ES | 离屏程序枚举到 89 个 Vulkan 设备扩展和 104 个 GL 扩展。没有列出 `VK_KHR_performance_query` 或 `GL_AMD_performance_monitor` |
| 独立的 GPU 使用率 | KGSL 的 `gpubusy` 仍有有效窗口。它只能提供忙碌度，不能推算指令数、片元、带宽、缓存未命中率或时钟周期 |

公开的 [Adreno 内核实现](https://android.googlesource.com/kernel/msm-modules/graphics/+/refs/heads/android-msm-eos-5.15-android14-wear/adreno_ioctl.c#135)展示了计数器关闭时返回 EPERM 的一种情况。无法从该示例推定这台手机的开关值或全部厂商策略。[UWA 对 Adreno 的兼容性说明](https://blog.uwa4d.com/archives/UWA_Gears19.html)也提到部分小米设备限制访问该开关。

驱动支持 Vulkan 管线统计。它能在应用自己的命令中统计[着色器调用次数](https://docs.vulkan.org/refpages/latest/refpages/source/VkQueryPipelineStatisticFlagBits.html)，不能把一次调用当作一条指令。设备未公开的 [Vulkan 性能计数器扩展](https://docs.vulkan.org/refpages/latest/refpages/source/VK_KHR_performance_query.html)是另一套接口。

## PerfDog 的手机端组件

在已有安装目录和手机上做了只读检查，未启动 PerfDog 录制或替换其组件。另见[两台手机的安装包、进程分工、文件指纹和红米独立对照](PERFDOG_ANDROID.md)。

| 组件 | 能确认的事实 |
| --- | --- |
| `com.perfdog.app` | 本地 4 个缓存 APK 哈希相同，版本码 9234，与红米 K30 Pro 的 APK 相同。小米 12 Pro 为 9236，桌面包内为 9238。APK 有悬浮窗、网络测试、GPU 使用率和频率处理逻辑，未确认七项硬件计数器在此处采集 |
| `PerfDogConsole.dex` | 桌面包与小米 12 Pro 的该文件 SHA-256 一致。它的入口会将进程改名为 `PerfDogServerExt`。两台手机的 DEX 均包含 GPU Counter 启停通知和启用错误的标识，未确认在扩展进程中进行硬件读取 |
| `PerfDogServer` 和 `PerfDogServerExt` | 小米 12 Pro 上的这两个进程以 shell 身份运行。两台手机的主程序都包含 GPU Counter 数据结构、Perfetto 配置类型和 KGSL 读取代码 |

[腾讯 WeTest 使用说明](https://www.cnblogs.com/wetest/p/14105138.html)描述了免安装测试与安装悬浮窗两种模式。独立服务与显示 APK 分工不同。仅安装 APK 没有证据能改变本项目的读取权限。

### PerfDogServer 怎样读取 Adreno 计数器

分别静态核对了手机的 `/data/local/tmp/PerfDogServer` 和电脑 `PerfDog.jar` 中 `android/server.7z` 的 Android 33 两个 ARM 版本。手机程序为 ARM32，大小 8,899,696 字节，SHA-256 前 16 位为 `1df810ab71eda081`。桌面包的 ARM32 版本为 9,610,900 字节，前 16 位为 `f7e5440992b7010f`。两份程序存在版本差异，以下结论以手机程序为准。

两份 ARM32 程序在打开 KGSL 设备后、第一次申请事件前，都会通过普通文件操作尝试启用 `perfcounter`。即使控制文件打不开，仍会进入事件申请。详见[初始化顺序](ADRENO730.md#从初始化到第一个有效窗口)和[读取失败后的处理](ADRENO730.md#读取失败后如何处理)。

另通过 ELF 导入表核对了 `ioctl` 请求参数、批量读取结构和返回值判断。三份程序中都有下列调用，与[公开的 KGSL 接口定义](https://android.googlesource.com/kernel/msm/+/12d6459848fcd3bf073765e61299d8d87ec14fdf/include/uapi/linux/msm_kgsl.h#814)和项目的[独立探针](../tools/kgsl_probe.c)一致。

| 操作 | ARM32 请求值 | ARM64 请求值 | 用途 |
| --- | --- | --- | --- |
| `KGSL_PERFCOUNTER_GET` | `0xc0140938` | `0xc0140938` | 申请硬件事件 |
| `KGSL_PERFCOUNTER_READ` | `0xc010093b` | `0xc018093b` | 批量读回事件值 |
| `KGSL_PERFCOUNTER_PUT` | `0x40100939` | `0x40100939` | 释放事件 |

手机程序把数组末地址与起始地址之差除以 16 作为读取数量。每项的大小符合 32 位组号、32 位事件号和 64 位值的布局。调用后程序检查返回值是否为零。该结构传递的是原始事件，一次读取多少项由运行时决定。进一步核对 [700 系列的事件组合与换算](ADRENO730.md#七项指标的候选事件) 可以区分图表数量和原始事件数量。

用户曾在同一台手机上看到变化的曲线。此前没有留存出数时的样本，无法确认当时使用的后端及驱动状态。没有将 PerfDog 的程序或代码打包进项目。

### 小米 12 Pro 的 PerfDog 无线录制对照

2026-12-18，用户通过 Wi-Fi 运行 PerfDog，截图中 GPU General、Shader Processing、GPU Memory Stats 可见图例，曲线为空。观察端只读取 GPU 状态，未运行自有采集器。下列时间使用电脑本地时间。

| 证据 | 实测结果 |
| --- | --- |
| 手机端 KGSL 句柄 | 14:25:27 至 14:27:26 的 119 次观察中，主进程持有 KGSL 句柄，扩展进程未见句柄。14:27:27 起未再看到主进程持有该句柄，核对至 14:27:59 |
| 系统跟踪 | 上述观察点均显示 0 个 Perfetto 会话，未见已注册的 `gpu.counters`。普通 shell 仍读不到开关值 |
| 常规采集 | 14:28:00 对 Wi-Fi 缓存及事务日志的副本进行只读检查，SQLite 完整性检查通过。`PerfData` 有 102 行，跨度 101.003 秒，101 行 FPS 非零、12 行 GPU 使用率非零。`frameTimeData` 有 2,468 行 |
| GPU 硬件计数器 | 缓存列出 11 个分组、59 个指标定义，包含当时核对的七项。`DynamicData` 为 0 行，未发现可回放的动态样本。所有目标的独立 `unit` 字段为空 |

本次验证了设备与电脑的常规数据传输，以及七项的分组和名称。指标定义存在不能证明各组都已启用。打开 KGSL 设备也不能证明读取成功。在可见的 PerfDog 进程日志中未匹配到对应的错误码。`EACCES`（13）和 `EPERM`（1）来自[自有服务实测](ADRENO730.md#加入开关初始化后的两轮真机验证)，尚无法确认 PerfDog 是否遇到同一错误。本机汇总保存在 `build/zeus-gpu-observe-04-end.json`。

### 可用的数据出口

腾讯提供的电脑端 [PerfDogService 示例](https://github.com/perfdog/perfdog-service-demo-v2/blob/master/test.py#L77-L88)支持按设备枚举和选择 `GPU_COUNTER` 组。[接口封装](https://github.com/perfdog/perfdog-service-demo-v2/blob/master/perfdog.py#L313-L367)提供实时流，也有[设备缓存流](https://github.com/perfdog/perfdog-service-demo-v2/blob/master/perfdog.py#L410-L416)。使用这些接口需要已有的授权服务环境。无法从中推定普通桌面版已经开放了同样的接口，也未找到手机原生程序单独提供给第三方的公开订阅接口。

检查本机时，Windows 没有运行独立的 PerfDogService，默认端口 23456 没有监听。桌面包内有服务相关代码，桌面界面使用的通道在 Java 进程内部。没有启动或登录 Service，也没有收到设备验证失败的响应。安装包内含相关类不代表本机已有外部可订阅的服务。腾讯的[服务说明](https://www.wetest.net/blog/common-questions-about-perfdogservice-968.html)和[授权说明](https://www.wetest.net/blog/how-to-apply-token-for-perfdogservice-966.html)适用于独立的 SDK 环境。

下表汇总小米 Wi-Fi 缓存中的计数器定义，图元项另经同机同步录制验证。其他版本仍以各自的 `category`、`key`、`unit` 和实际数值为准。固定字段来自腾讯[公开的消息定义](https://github.com/perfdog/perfdog-service-demo-v2/blob/master/perfdog_pb2.py)。

| 目标 | PerfDog 分组 | 指标名称 | 已核对的 PerfDog 字段与限制 |
| --- | --- | --- | --- |
| GPU 时钟周期 | GPU General | `Clocks / Second` | 需要动态计数器。GPU 频率不能替代周期速率 |
| VS 指令数 | Shader Processing | `Vertex Instructions / Second` | 需要动态计数器。着色顶点数不能替代指令数 |
| PS 指令数 | Shader Processing | `Fragment Instructions / Second` | 需要动态计数器。片元数不能替代指令数 |
| 着色片元数 | Shader Processing | `Fragments Shaded / Second` | 固定字段 `qcomGpuCounterShader.fragmentsShadedPerSecond` 的含义明确，也可能有动态曲线 |
| GPU 读取带宽 | GPU Memory Stats | `Read Total (Bytes/sec)` | 固定字段 `qcomGpuCounterMemory.readTotal` 没有声明单位，先保留原值。动态字段明确单位后可回放 |
| 贴图读取带宽 | GPU Memory Stats | `Texture Memory Read BW (Bytes/Second)` | 需要独立的动态计数器 |
| 纹理 L1 未命中率 | GPU Stalls | `% Texture L1 Miss` | 需要动态计数器。固定字段 `textureL2Miss` 属于 L2 |
| 裁剪前图元速率 | GPU Primitive Processing | `Pre-clipped Polygons/Second` | 支持动态曲线和 Service 回调字段 `qcomGpuCounterBasic.preClippedPolygonsPerSecond`。有同期 FPS 才能折算每帧值 |

### 读取已有记录

在 MobilePerfMonitor 中点「打开文件」，选择包含 GPU 采样的 `.pd` 记录。界面按本机桌面示例的纳秒时间轴导入，在数据目录创建一份单独的 `PerfDog_GPU_*.json` 回放文件。后续标签和区间标记只写入这份副本。不同版本如使用了其他时间单位，请用下方的命令行工具指定。没有能确认的目标数据时不会创建空白会话。

[只读工具](../tools/read_perfdog_gpu.py)不启动服务，不连接手机。支持本次检查的两种桌面格式。它只读取 `.pd` 中的 `frame.data`，或读取稳定的 SQLite `.db` 快照中的 `DynamicData` 数值和分组描述。发现非空的事务日志时会停止，避免漏读未合并的样本。不要删除事务日志。内部格式可能随版本变化。

在项目根目录运行下面的命令，将第一行路径换成已有记录。默认仅列出 GPU 分组、名称、单位和样本数。没有数值时返回 1，不创建文件。输出文件使用独占创建，已有文件不会被覆盖。

```powershell
$record = 'D:\Captures\session.pd'
python tools/read_perfdog_gpu.py $record --csv gpu-raw.csv
```

CSV 保留原始时间、分组、键、单位、数值及 `sample_count`。缺失的单位只会从相同分组的唯一描述补全。不会用样本数作除数，也不会把缺失的读数补成零。名称与单位能确认时可生成 MobilePerfMonitor v2 会话。时间单位需显式指定，支持 `ns`、`us`、`ms`、`s`。下例假设已确认时间为纳秒，与本机桌面示例的帧时间一致。其他来源需要核对实际时间间隔。

```powershell
python tools/read_perfdog_gpu.py $record --json gpu-replay.json --time-unit ns
.\MobilePerfMonitor.exe --load gpu-replay.json --ui
```

### 接收已有 PerfDogService 会话

MobilePerfMonitor 的「GPU 来源」默认使用设备上的 Perfetto。若已有经过授权的 SDK 测试脚本，可复用其回调。桌面客户端不会自行创建下例的文件。此功能不会登录、选择付费分组、启动录制或改变设备权限。

1. 把项目根目录加入 Python 导入路径。在原脚本已有的 `device` 和 `test` 创建后，按下方示例注册回调。每次使用一个新的文件名。保留脚本原来的分组选择和测试生命周期。
2. 在 MobilePerfMonitor 中选中同一台 Android 设备，打开「GPU 来源 → 选择本地 GPU 实时流」，选择正在写入的 `.jsonl` 文件，然后点「开始」。只接收打开之后追加的完整行。也可使用 `.\MobilePerfMonitor.exe --ui --gpu-feed D:\Captures\gpu-new.jsonl`。
3. 打开 GPU 图表查看样本。没有数据的项保留为空。停止后可在「GPU 来源」切回设备直接采集。每次重新打开程序默认使用设备采集。

```python
from tools.read_perfdog_gpu import live_reader

with live_reader(device, r"D:\Captures\gpu-new.jsonl") as receive:
    test.set_perf_data_callback(receive)
    # 将原有测试流程放在此处，保持 with 代码块覆盖整个接收期。
    # 离开代码块前应已停止此回调。
```

输入和回放共用指标名与单位映射。每个实时指标只保留首个成功匹配的来源，避免把同一指标的固定字段和动态组叠加。回调以电脑接收时刻对齐 FPS 和功耗曲线。回调传输延迟会影响对齐精度，原始设备时间只用于检测同一指标的重复和乱序。允许同一时间戳对应不同指标。

### 复用独立采集器

其他采集器可直接调用 [Writer](../src/gpu_feed.py)，无需安装腾讯 SDK。构造时传入新文件路径和手机实际序列号。每次调用 `writer.write(values)` 只传入本次有读数的指标，字段名见[GPU 硬件计数器对应表](USAGE.md#gpu-硬件计数器)。次数用每秒的原始计数，带宽用字节每秒，百分比为 0 到 100。不要先除以一百万。

```python
from src.gpu_feed import Writer

with Writer(output_path, android_serial) as writer:
    for values in collected_gpu_samples:
        writer.write(values)
```

本地流是 UTF-8 JSON Lines，每行包含设备序列号 `device`、电脑 Unix 毫秒时间戳 `t_ms` 和指标字典 `values`。每行最长 16 KiB，写完需换行并刷新。来源与当前设备不一致、时间早于本次开启、延迟超过 10 秒或领先电脑时钟超过 500 毫秒的数据会忽略。文件只读，不监听网络端口。实时流文件包含序列号，请按本地测试记录保管。

### 只导出原始字段

将项目根目录加入 Python 导入路径。在已有的官方 SDK 脚本中使用其授权的 `device` 和 `test` 对象。下面只枚举组并注册回调，不创建或启动测试。记录哪些分组仍由 SDK 脚本决定。

```python
from tools.read_perfdog_gpu import ServiceReader, write_csv

rows = []
reader = ServiceReader(rows.append)
for group in reader.describe(device):
    print(group.category, [(k.key, k.unit) for k in group.key])
test.set_perf_data_callback(reader)

# 放到原脚本的测试结束、回调停止之后
if rows:
    write_csv("gpu-live.csv", rows)
```

已有的缓存流可单独使用 `device.get_cache_stream(reader.on_cache)`。实时消息使用 `PerfData.androidPerfData`，缓存消息使用 `CachePerfData.AndroidPerfData`。请为两种来源分别建一个读取器并保存回调结果，避免同一批样本重复计入。这里的缓存流是官方 Service 的接口，不保证能读取普通桌面版的历史记录。

### 验证范围

升级前的 USB 缓存与桌面自带的 `demo.pd` 不含目标样本。Wi-Fi 录制已核对七项的分组与名称。升级后的新 USB 录制已有动态样本，见[PS 指令数与贴图读取带宽校准](ADRENO730.md#与-perfdog-同时采集的两项校准)。另用官方 protobuf 消息描述构造测试数据，验证实时和缓存两种回调、SQLite 数值解码以及七条曲线的回放。合成的 `.pd` 覆盖固定字段和动态分组。

## 如何区分试读与旁观

- 运行 `python src/MobilePerfMonitor.py --diag` 可验证本项目选中的数据源、匹配项数和实际读数。试读会使用临时采集进程，建议在其他性能测试结束后单独运行。
- 运行 `python tools/observe_gpu.py --seconds 30` 可只读记录手机上的 GPU 采集状态变化。多条 ADB 连接时加 `--serial 设备序列号`。省略 `--seconds` 时只读取一次。脚本不会启动 PerfDog、注册采集器、创建跟踪、写设备开关或读取游戏内容。
- 对比空闲与出现曲线时的输出。`sessions` 为系统全部 Perfetto 会话数，`registered` 为可见的 GPU Counter 数据源。`kgsl_fd` 表示相应服务是否持有可见的 KGSL 设备句柄，`libs` 只列出匹配的 GPU 库。会话或库的出现只能提供线索，不能证明读取成功。短暂的句柄也可能在两次检查之间关闭。`unknown` 表示未能确认。
