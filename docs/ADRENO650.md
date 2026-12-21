# 红米 K30 Pro 的 KGSL 采集服务

在红米 K30 Pro（`lmi`、Android 11、MIUI V12.2.2.0.RJKCNXM、Adreno650v3）上实测，七项硬件指标均已进入实时图表、JSON 会话回放和 CSV 导出。测试采用离屏 Vulkan 绘制，未运行 PerfDog。所有指标均为**整机 GPU** 范围，未与 PerfDog 的内部统计口径做逐帧校准。

## 使用

在 MobilePerfMonitor 选择红米 K30 Pro 和待测应用，保留「GPU 来源 → 设备直接采集（KGSL / Perfetto）」，在「图表管理」勾选所需计数器，点击「开始」。来源显示「GPU 来源 · KGSL」后即可查看曲线。取消全部七项或停止录制会结束本次采集服务。回放从「打开文件」选择记录的 JSON。

随包提供的 [ARM64 采集程序](../tools/kgsl_service.c) 以 ADB shell 身份临时运行，不需要安装 APK、开放网络端口或修改系统开关。首个快照返回后删除手机上的临时可执行文件，进程继续使用已打开的驱动句柄。控制流收到停止字节或 EOF 时释放已申请的事件并退出。ARM64 Adreno 650 和 [Adreno 730](ADRENO730.md) 按各自的事件表采集，其他硬件沿用 Perfetto。首次采样失败时可以回退，开始出数后不会在同一条曲线内自动混合不同来源。

## 数值的含义

手机约每 250 ms 批量读取勾选项所需的事件，七项全开时共 14 个原始事件。桌面端按设备启动时钟计算实际时间差，在整数域对 64 位计数做差，按选定的周期汇总。[换算代码](../src/kgsl.py)使用下表中的事件组和编号。速率按窗口内增量除以窗口秒数，百分比使用整个窗口的请求总量。

| 指标 | 硬件事件 | 窗口内的计算量 |
| --- | --- | --- |
| GPU 时钟周期 | CP 0 | ALWAYS_COUNT 增量，与当前频率采样分别显示 |
| VS 指令数 | SP 35、34 | 全精度 ALU 加 EFU |
| PS 指令数 | SP 40、41、39 | 全精度 ALU 加半精度 ALU 的一半，再加 EFU |
| Fragments Shaded | HLSQ 8 | 四像素组数乘 4 |
| GPU 读取带宽 | GBIF 34、35 | AXI0 与 AXI1 读取传输数相加，乘 32 字节 |
| 贴图读取带宽 | UCHE 4，CMP 30、31 | TP 读取传输数加两个 UCHE 解压读取通道，乘 32 字节 |
| TexL1 Cache Miss | TP 7、6 | 未命中缓存行数除以请求缓存行数，乘 100% |

组号及事件名可查 [KGSL 接口](https://android.googlesource.com/kernel/msm/+/6924181218ba76985a950421a1a7ae4210b20ecf/include/uapi/linux/msm_kgsl.h)、[A6xx 事件表](https://git.zx2c4.com/linux-rng/tree/drivers/gpu/drm/msm/registers/adreno/a6xx.xml?id=db5d28c0bfe566908719bec8e25443aabecbb802)和[高通 A6xx 总线事件定义](https://android.googlesource.com/kernel/msm/+/1f626a61841c7474c4baa02e5e6f4260c0622bdd/drivers/gpu/msm/a6xx_reg.h)。前四项及 L1 参考 [Mesa Freedreno A6xx](https://chromium.googlesource.com/external/gitlab.freedesktop.org/mesa/mesa/+/d2ac94d4d39b67c454509c585644a84298dbb7d2/src/freedreno/ds/fd_pps_a6xx.cc) 的计算方式。两项带宽另用本机实测核对。

**纹理通路也可能承载其他缓冲区读取。** 测试中，片元着色器读取存储缓冲区也会增加 TP 计数。贴图带宽反映硬件通路的传输量，不能据此推算游戏贴图资源文件大小或分摊到单个应用。只用 TP 会漏掉压缩纹理流量，加入 CMP 总读事件 7 又会误计颜色缓冲回读。对照测试中该总事件的增量与 UCHE 两个通道加 CCU 读取的增量一致，因此采集器只纳入 CMP 30、31。

无有效分母、未命中数大于请求数、计数器复位或缺少事件时，跳过受影响的指标。其余指标继续更新。有效的零读数会保留。若整个快照的时间倒退、相邻间隔超过 2 秒或可用事件改变，丢弃跨越该变化的窗口，重新建立基线。JSON 元数据 `gpu_counter_source` 为 `kgsl_a650`，数值单位和列名见[导出说明](USAGE.md#gpu-硬件计数器)。

## 真机校验

使用随包二进制和 [Vulkan 程序](../tools/gpu_workload.c)，每轮约 3 秒。下表为完全落在绘制期间的 5 个半秒窗口的中位数。参照量使用全程绘制次数、单张图像的像素数及每像素 4 字节计算，和区间中位数的时间范围略有不同。压缩时逻辑大小不能作为实际总线字节数。

| 对照 | 绘制次数 | GPU 总读取 MB/s | 纹理通路读取 MB/s |
| --- | ---: | ---: | ---: |
| 2048 × 2048 随机纹理，每像素取一个纹素 | 387 | 2,169.41 | 2,145.95 |
| 2048 × 2048 颜色缓冲回读，片元着色器不采样贴图 | 329 | 1,857.38 | 0.00 |
| 2048 × 2048 可压缩纹理 | 487 | 1,048.98 | 1,018.83 |

随机纹理理论读取约 2,162.03 MB/s，颜色缓冲回读约 1,836.78 MB/s。另一次 512 × 512 四层着色对照中，624 次绘制对应约 218.05 百万片元/s，计数器中位数为 218.27 百万片元/s。

桌面端另做了一轮连续采集，用实际 Tk 图表刷新并逐点核对 JSON 和 CSV。五条曲线各有 31 个值，GPU 总读取有 25 个，L1 未命中率有 26 个。实际采样数随空闲、复位和纹理请求变化。另用打包进 EXE 的程序验证两种采样周期、暂停恢复、重复启停和控制流关闭。

## 复测与构建

日常使用只需要桌面程序和已有的 ADB 运行环境。下列命令用于开发复测，需 Android NDK。替换设备序列号，报告文件使用新名称。复测会主动产生约 12 秒 GPU 负载，应与正式游戏录制分开。

```powershell
$ndk = Join-Path $env:LOCALAPPDATA 'Android\Sdk\ndk\28.2.13676358'
python tools/verify_adreno.py --serial 红米设备序列号 --ndk $ndk --kgsl --report redmi-kgsl-check.json
```

修改原生服务后，在工程根目录重新编译并打包。

```powershell
$clang = Join-Path $ndk 'toolchains\llvm\prebuilt\windows-x86_64\bin\clang.exe'
& $clang --target=aarch64-linux-android26 -Oz '-Wl,-s' '-Wl,--build-id=none' -Wall -Wextra -Werror tools/kgsl_service.c -o assets/android/mpm-kgsl-arm64
python -m unittest discover -s tests -q
.\scripts\build_exe.bat
```
