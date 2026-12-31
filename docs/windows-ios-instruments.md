# 在 Windows 上录制 iPhone 性能

`xcross instruments` 可直接在 Windows 上连接已配对的 iOS 17+ iPhone/iPad（USB 或已配对的无线 RemotePairing RSD 隧道），支持**零配置整机/单进程指标录制**、硬件能力探测、本地 Mach-O 符号化调用栈和 Metal 跟踪取回。采集器输出 HTML、CSV、Perfetto、Speedscope 和 WPA 可读文件。它不生成 Apple 原生的 `.trace`，也不包含 Xcode 的 GPU 回放器。

## 快速开始（Windows 零配置）

使用已配对、解锁、开启开发者模式的 iOS 17 及以上设备。先按照[真机调试环境](windows-ios-debug.md#1-最小环境和连接)准备 Windows 设备桥（`pymobiledevice3==11.84.0`）和开发者镜像。以下命令在仓库根目录的 PowerShell 中直接运行，**无需先编写 `--config` JSON**：

```powershell
$xc = '.\bin\xcross.cmd'

# 1. 只读探测设备支持的 Instruments 服务、GPU 硬件/Profile 与 CPU PMU/KPEP 目录
& $xc instruments probe

# 1b. 发现当前连接 iPhone/iPad 的 CPU PMU 事件、Recount 模式、GPU 13 类派生计数器与 Instruments 模板
& $xc instruments counters
& $xc instruments counters --category templates   # 完全离线查看 13 套 Instruments 模板

# 2. 列出已安装应用的 Bundle ID，或正在运行的应用 PID
& $xc instruments apps
& $xc instruments processes --apps-only

# 3. 按 Xcode Instruments 模板预设一键整机或单进程采集（跨任意 iPhone/iPad 零硬编码）
& $xc instruments record --system --template gpu-counters --seconds 8
& $xc instruments record --system --template cpu-counters --cpu-counter-mode bottlenecks --seconds 8
& $xc instruments record --system --template all --seconds 12

# 4. 直接按运行中的 PID 或 Bundle ID 采集（无需 --config，自动以指标+扩展遥测模式运行）
& $xc instruments record --pid <PID> --template game-performance --seconds 12
& $xc instruments record --bundle-id <BUNDLE_ID> --seconds 12 --all-telemetry

# 5. 物理拔掉 USB 后，通过已配对的无线 RemotePairing RSD 隧道采集正式 Power Profiler 功耗
& $xc instruments probe --wireless
& $xc instruments record --system --wireless --seconds 15 --power-profiler --thermal --hitches --metal-trace
# 如 Bonjour 发现受限，也可显式指定已配对地址（隐含 --wireless）：
# & $xc instruments record --system --remote-address '[fe80::...]:<PORT>' --seconds 15 --power-profiler
```

## 带 `--config` 的开发版符号化录制

需要绑定具体开发版构建并符号化 CPU 调用栈时，可继续使用 `xcross debug` 配置文件（也可在 `--bundle-id` / `--pid` 模式下直接传入 `--binary`、`--dsym` 和 `--device-support`）：

```powershell
$xc = '.\bin\xcross.cmd'
$cfg = '.\examples\performance.local.json'
Copy-Item .\examples\ios-instruments.json $cfg
# 编辑刚复制的文件，打开目标应用，然后执行以下命令
& $xc instruments record --config $cfg --seconds 15 --schedule --gauges
```

配置文件内相对路径以该文件所在目录为准。命令行 `--out` 相对于当前工作目录。默认在当前目录的 `xcross-runs` 下新建时间戳目录，已有目录不会被覆盖。

| 条件 | 配置方式 |
| --- | --- |
| 不需要调用栈，想直接采样整机或任意运行中 App | 直接使用 `--system`、`--pid <PID>` 或 `--bundle-id <ID>`，无需 `--config`；多台设备时加 `--udid`，拔线测功耗加 `--wireless`（或 `--remote-address`） |
| 手机已有开发版且希望校验构建 | `--config` 中的 `installed_bundle_id` 必须是签装后的完整 ID，`executable` 对应 CFBundleExecutable，`build_number` 是字符串形式的 CFBundleVersion。不会猜测团队后缀。多台 USB 设备时加 `udid` |
| 仅看进程、调度和设备指标 | 使用 `--bundle-id` / `--pid`（默认无栈），或在 `--config` 下加 `--counters-only`。默认不启动应用，`--foreground` 请求已有进程回到前台。仅在明确指定 `--launch` 且目标未运行时启动 |
| 还需要调用栈与源码行 | `binary`（或 `--binary`）指向 arm64 主程序，`dsym`（或 `--dsym`）指向匹配的 dSYM。采样前校验主程序、符号和运行中映像的 UUID。`--symbolizer` 可直接指定 llvm-symbolizer.exe，也可填写 `llvm_bin` 或设置 `XCROSS_LLVM_BIN` |
| 项目和引擎分离 | `source_map` 按最长前缀映射编译机到 Windows 的源码目录。`frameworks` 可提供随包框架，`device_support`（或 `--device-support`）可指向以当前系统构建号命名且包含 Symbols 的 DeviceSupport 目录。未匹配的映像保留未知帧 |

录制不会使用配置中的取包、编译、签名或安装命令。`--seconds` 支持 3 到 60 秒。`--sample-ms` 可取 1、2、5、10，默认 5。建议从 10 到 15 秒开始，频率越高或打开调度后，采集开销越大。若缓冲达到 96 MiB，缩短录制或降低栈采样频率。

## 怎样读结果

直接打开 `report.html`。在任一曲线上拖动选择时间段，切换指标分组，展开线程调度，或按线程查看函数。主程序热点取每条栈中最靠近栈顶的主程序函数。自身采样只计栈顶，包含子调用按模块和函数归并，同一条栈里递归出现多次只计一次。调用树以根到叶的顺序逐层展开。线程状态和 QoS 只代表初始快照。

| Instruments 里的问题 | Windows 可用的数据及限制 |
| --- | --- |
| Time Profiler | 定时采样运行中线程，显示栈、函数、线程和源位置。采样数乘周期是估算权重。与 [CPU Profiler 的硬件周期采样](https://developer.apple.com/videos/play/wwdc2025/308/)有区别 |
| System Trace | `--schedule` 配对开始快照中属于目标 PID 的线程在同一 CPU 的调入、调出，保留 CPU 编号。只对能配对的可运行事件计算就绪到调入的时延。起止不完整、丢包和冲突的区间不推算，超过 25 万段标记截断。新建线程可能不在初始集合内 |
| Activity Monitor、内存和磁盘 | 约 500 ms 一次。单核满载按 100% 计。驻留、物理占用、匿名和压缩内存口径有重叠。读写、缺页和切换按相邻进程计数与设备时间求差，缺基线或计数重置时留空。没有逐文件路径 |
| Network、Energy | `--gauges` 只记录目标 PID 的收发速率、包速率和设备返回的能耗评分。网络按设备上报时间对齐，能耗按接收时间标记。无 HTTP 内容或目标地址。评分不换算为瓦数，不等同于电源轨测量 |
| Core Animation、GPU | 约每秒一次的整机屏幕帧率和 GPU、Tiler、Renderer 利用率。游戏逐帧耗时需要 Metal HUD。不能由整机 FPS 推断某个 App 的卡顿率或 GPU 命令 |
| VM Tracker、Leaks、Allocations | 单独运行下节的命令，避免把堆扫描或分配跟踪的额外开销混进常规录制 |

调度使用 [XNU 的调度事件](https://github.com/apple-oss-distributions/xnu/blob/main/osfmk/kern/sched_prim.c)。ARM64 的 [kperf 用户栈](https://github.com/apple-oss-distributions/xnu/blob/main/osfmk/kperf/callstack.c#L327-L374)末尾带有供修正使用的 LR。采集器丢弃这项，保留当前 PC，其他返回地址回退一条指令。旧版原型录制缺少原始事件，离线导出会提醒重新录制。

- `capture.json` 保留过滤后的数据。`counters.csv` 的 `scope` 区分进程和设备。`schedule.csv` 采用微秒，空的就绪时长表示没有可靠配对。
- `perfetto.json` 是 Chrome Trace Event 格式。CPU 样本是瞬时事件，调度运行段和就绪段有持续时间。`cpu.speedscope.json` 和 `cpu.folded` 用于火焰图。`time-profile.xml` 供微软的 WPA 插件读取。
- `& $xc instruments export .\xcross-runs\<录制目录>\capture.json --out .\xcross-runs\reexport` 可离线重建报告。不会连接手机。
- 只把目标进程的栈与线程、已筛选的计数器和请求的诊断结果写入文件。报告仍可能包含项目符号、文件路径、线程名或类名，请放在本地。不要提交录制文件、设备标识或可识别个人的配置。

## 诊断内存

```powershell
& $xc instruments vm --config $cfg --interval 5
& $xc instruments leaks --config $cfg
# 仅在应用已退出且需要从启动时跟踪堆分配时执行
& $xc instruments allocations --config $cfg --launch --seconds 5
```

`vm` 默认取一份快照。`--interval 5` 在第一份完成后等待 5 秒，再对同一 PID 取完整快照。`vm.json` 保留设备报告的总量、区间并集和重叠量。`vm.csv` 按段名和 VM 标签列出最后一份统计与变化量，单位为字节。重叠地址单列。含重叠的区域不参与驻留、脏页、换出页的小计，无法可靠比较的页增量留空。映射页可能共享物理内存，不能把小计当作物理占用。参看 [Apple 的 VM Tracker 说明](https://developer.apple.com/documentation/xcode/analyzing-the-memory-usage-of-your-metal-app)。

`leaks` 只保留设备返回的疑似泄漏分配数和耗时，不保存内存图或地址。缺失计数会报错。单次计数无法证明持续增长，也无法推导独立缺陷数。[堆扫描可能暂停应用](https://developer.apple.com/videos/play/wwdc2024/10173/)，请避开性能录制和需要实时操作的时段。

`allocations` 由设备提供跟踪环境，必须显式冷启动。若已有运行实例就退出。仅汇总本次观测到的分配、释放和仍存活的类别及大小。存活分配可能仍在正常使用。单次最多 100 万个事件，达到上限会标明截断。工具不会代为结束进程。

## Metal 逐帧日志与抓帧

```powershell
# 已有进程只监听现有 HUD 日志。应用已退出时，--launch 带入本次启动的 HUD 环境变量
& $xc instruments record --config $cfg --metal-hud --launch --seconds 20
& $xc instruments metal list --config $cfg --project ExampleGame
& $xc instruments metal pull --config $cfg --project ExampleGame --name 'frame.gputrace'
# 自定义输出目录，使用目标应用沙盒内的相对路径
& $xc instruments metal list --config $cfg --directory Documents/Captures
# 实验性 UE 启动抓帧，要求应用已退出、包体支持捕获和 r.CaptureMetal
& $xc instruments metal capture --config $cfg --project ExampleGame
```

[Metal Performance HUD](https://developer.apple.com/documentation/xcode/monitoring-your-metal-apps-graphics-performance/) 需要 `MTL_HUD_ENABLED=1` 和 `MTL_HUD_LOG_ENABLED=1`。只读取目标 PID 的标准 HUD 数值记录。没有数据时报告显示缺失，绝不拿整机 FPS 补齐。`hud-frames.csv` 按原始帧号列出呈现间隔和 GPU 时间，单位为毫秒。批次接收时间有延迟，HUD 统计独立于曲线时间选区。超预算帧数和 [Apple 的 Hitches](https://developer.apple.com/documentation/xcode/understanding-hitches-in-your-app) 口径不同。

`metal list/pull` 通过开发应用获准的沙盒访问读取现有 `.gputrace` 文件或目录包。默认用可执行文件名查找常见 UE Saved/Profiling/MetalCapture 目录。可用 `--project` 指定独立项目名，或用 `--directory` 指向 Documents、Library、tmp 下的自定义目录。拒绝链接、同名冲突和目录穿越。传输后复查清单与文件哈希，未通过校验时不会发布最终文件。

`metal capture` 要求设备元数据确认 `MetalCaptureEnabled=true`。此开关本身不能证明 [运行时允许写入 GPU Trace](https://developer.apple.com/documentation/xcode/capturing-a-metal-workload-programmatically)。仅对已退出的 UE 开发版传入 `-ExecCmds="r.CaptureMetal 1"`，等待唯一且稳定的新文件。要抓指定场景，请在应用内触发捕获后用 `list/pull`。Windows 端只负责发起请求和取回文件。[回放与逐 draw 检查](https://developer.apple.com/documentation/xcode/replaying-a-gpu-trace-file)仍需兼容的 Xcode 和 GPU。

## 复用 Windows Performance Analyzer

[微软的 Apple 性能插件](https://github.com/microsoft/Microsoft-Performance-Tools-Apple) 可读取 `time-profile.xml` 的 CPU 采样表。每条样本包含线程、进程、栈顶、完整调用栈和采样权重，缺失的 CPU 编号不推测。WPAExporter 旧版 CSV 可能丢掉非 ASCII 名称，XML 中这类字符以转义形式保留。查看原始名称可用 HTML 或 Speedscope。已有原生 `.trace` 可以另用[官方 1.4.0 插件](https://github.com/microsoft/Microsoft-Performance-Tools-Apple/releases/tag/v1.4.0)打开受支持的表。

```powershell
# 使用 Microsoft-Performance-Tools-Apple.zip 解压得到的目录
$plugins = 'D:\Tools\Apple\MicrosoftPerfToolkitAddins'
$xml = 'D:\Recordings\example\time-profile.xml'
$preset = (Resolve-Path .\examples\ios-cpu.wpaProfile).Path
wpaexporter.exe -nodefault -addsearchdir $plugins -listplugins
wpa.exe -i $xml -nodefault -addsearchdir $plugins -profile $preset

# 可选的命令行验证
$csv = (New-Item -ItemType Directory -Path .\xcross-runs\wpa-export).FullName
wpaexporter.exe -i $xml -nodefault -addsearchdir $plugins -profile $preset -outputfolder $csv
```

如果 `-listplugins` 看不到 `iOS Trace Processor`，先核对 Windows Performance Toolkit 的 SDK 版本。微软 1.4.0 插件引用 Performance SDK 1.3。**仅对自带 SDK 1.2 的旧 WPA**，可在独立目录构建 CPU 采样表。需要 Git、PowerShell 7、.NET SDK 8 或以上、PATH 中的 wpaexporter，以及[官方发布包](https://github.com/microsoft/Microsoft-Performance-Tools-Apple/releases/tag/v1.4.0)中的 ZIP 文件。脚本校验发布包摘要、读取指定 Git 提交、使用旧版层级列接口，不会安装插件或覆盖 Windows 文件。

```powershell
git clone --depth 1 --branch v1.4.0 https://github.com/microsoft/Microsoft-Performance-Tools-Apple.git .\out\apple-src
$plugins = .\tools\xcross-deploy\build-wpa-apple-cpu.ps1 -AppleSource .\out\apple-src -AppleZip "$HOME\Downloads\Microsoft-Performance-Tools-Apple.zip" -OutDir .\out\wpa-cpu
wpaexporter.exe -nodefault -addsearchdir $plugins -listplugins
```

兼容构建只包含 CPU Usage (Sampled) 表，使用普通层级栈列。其他分析表需使用官方兼容版本。常规录制、HTML、Perfetto 和 Speedscope 均不依赖 WPA。

## Instruments 等价功能分类、模板预设与硬件计数器（设备无关）

`xcross instruments` 按连接设备运行期真实暴露的接口动态发现能力（不针对特定机型、芯片、刷新率或系统版本硬编码），可在任意已配对的 iOS 17–26+ iPhone / iPad（A12–A19+、M1–M4 iPad、ProMotion 10–120 Hz、APS 与传统 RDE GPU）上按 Xcode Instruments 功能分类采集指标：

```powershell
# 发现当前设备可用的 CPU PMU / Recount / GPU 13 类计数器与模板预设
& $xc instruments counters

# GPU Counters：切换档位（auto / one-pass / ray-tracing / shader-timeline / legacy-rde / shader-profiler）
& $xc instruments record --system --template gpu-counters --gpu-profile one-pass --seconds 10

# CPU Counters：自动读取当前设备的 kpepDatabase + allAnalysisModes，无需 --binary/--dsym
& $xc instruments record --system --template cpu-counters --cpu-counter-mode bottlenecks --seconds 10
& $xc instruments record --system --cpu-counters --pmc-events CORE_ACTIVE_CYCLE,INST_ALL,BRANCH_MISPRED_NONSPEC --seconds 10

# System Trace / App Hangs / Network / Game Performance / 全量采集
& $xc instruments record --pid <PID> --template system-trace --seconds 12
& $xc instruments record --pid <PID> --template hangs --seconds 12
& $xc instruments record --pid <PID> --template network --seconds 12
& $xc instruments record --system --template all --seconds 12

# 使用硬件周期中断（CPU Profiler / PMI, tk=2）替代定时采样（需 --config 或 --binary/--dsym）
& $xc instruments record --config $cfg --seconds 12 --cpu-pmi 1000000 --pmc-event CORE_ACTIVE_CYCLE
```

| 选项 / 模板 | 数据来源（DTX / kdebug / Signpost） | 输出文件与说明 |
| --- | --- | --- |
| `counters` / `probe` | `DeviceInfo`（`kpepDatabase`、`allAnalysisModes`、`hardwareInformation`）+ `DTGPUService.requestDeviceGPUInfo` + DTX `supported_identifiers` + 内置 13 类 GPU 派生目录 | 动态列出当前连接设备的 CPU PMU 固定/可配置计数器数、KPEP 事件与别名、原生 Recount 子模式、GPU 档位、13 类 Instruments GPU 计数器分类与 `--template` 预设 |
| `--template <name>` | 13 套 Instruments 模板预设：`time-profiler`、`cpu-profiler`、`cpu-counters`、`activity-monitor`、`system-trace`、`metal-system-trace`、`gpu-counters`、`animation-hitches`、`power-profiler`、`game-performance`、`network`、`hangs`、`all` | 自动展开对应的设备级与进程级开关（`--system` 模式下自动跳过单进程独占项） |
| `--gpu-counters` / `--gpu-profile` / `--aps-config` | `com.apple.instruments.server.services.gpu`（`DTGPUService`，含 `configureAPS:`、`setAPSCounterConfig:`、多源 `msgType=8/9` 流与 `enableShaderProfiler`） | 始终采集 `gpuInfo`（含 `pixel-width`/`pixel-height`、核心数、L2 bank 数、AGX tracecode、支持的 Profile）。支持 `--gpu-profile auto\|one-pass\|ray-tracing\|shader-timeline\|legacy-rde\|shader-profiler`。对 Apple Silicon G15–G19 解码 APS USC 比特流（G15–G17 `tok=10`、G18–G19 `tok=10`+`tok=18`）与 `src=0` RDE 原始列，实时解包硬件原始位域并结合当前设备的 `GPUConfigurationVariables` 求值已验证的 Xcode 27.2 GPU 派生计数器公式（仅在全部依赖原始计数器与硬件变量均真实观测到时输出，绝不伪造），按 Xcode Instruments **13 个 GPU 功能分类**（GPU, Geometry, Fragment, Compute, Memory, Bandwidth, Cache, Limiter, Occupancy, Utilization, Ray Tracing, Shader, Performance）写入 `gpu-derived-counters.csv`、`gpu-aps-timeline.csv`、`gpu-counters.csv`、Perfetto 与 HTML。未知未来芯片保留 `aps_config_required` 诚实降级或支持 `--aps-config` 覆盖 |
| `--cpu-counters` / `--pmc-events` / `--cpu-counter-mode` | `coreprofilesessiontap` 硬件 PMC 触发器（`tk=1` 定时或 `tk=2` PMI，下发 `ta=[[0],[2],[4, ev, "", 0], ...]`）+ 内联解码 `PERF_KPC_Data`（`0x2506000c` `flags=1/2` 最多 8 槽） | 动态读取连接设备自身的 `kpepDatabase` 与 `allAnalysisModes`，解析别名与可配置计数器上限（不硬编码 A18 8 槽或固定事件名），计算按核单调增量、通用架构指标（IPC、CPI、分支误预测率/MPKI、L1D/L1I MPKI、聚合活跃主频）并用安全 AST 求值器计算设备原生 Recount 模式（支持标量及 `efficiency`/`performance` 集群常量）。写入 `cpu-counters.csv`、`cpu-recount.csv`、Perfetto `cpu-counters` 轨与 HTML；无需 `--binary`/`--dsym` |
| `--syscalls` / `--vm-faults` / `--hangs` / `--ane` / `--gcd` / `--dyld` | `coreprofilesessiontap` 内联 kdebug 跟踪器：BSD/Mach 系统调用（`0x04,0x0c` / `0x01,0x0c`）、VM 缺页（`0x01,0x30`）、CFRunLoop 卡顿（`0x21,0x11`，按 Xcode 阈值 Microhang >=250ms / Hang >=500ms / Severe Hang >=2000ms）、ANE/GCD/dyld | 写入 `syscalls.csv`、`vm-faults.csv`、`hangs.csv`、Perfetto 持续区间与 HTML 面板，不落盘整机原始 `kd_buf` |
| `--http-trace` | `activitytracetap`（`enableHTTPArchiveLogging=True`）订阅 `com.apple.CFNetwork.Instruments` (`HTTP Transactions`) | 仅提取结构化数值指标写入 `http-transactions.csv` 与 Perfetto，**严格丢弃 URL、Host、Header、Cookie 与正文** |
| `--power-profiler` | `activitytracetap`（`enablePowerlogLogging=True` + 全表解码 `os-signpost` / `os-signpost-arg`）订阅 `com.apple.PerfPowerMetricMonitor` 与 `com.apple.StateReporting.*` | 写入 `power-metrics.csv` 与 `perfetto.json` Power 计数器轨。**注意：当 `Charging_State=1`（USB/充电连接）时，`System_Power_Usage` 通常为 0 %/hr，报告会显式标记为 USB 诊断遥测，不可当作物理拔线后的正式功耗 A/B** |
| `--thermal` | `coreprofilesessiontap` kdebug `0x2b, 0x65, 0x3`（并与 `--power-profiler` 的 `Thermal_State` 合并） | 写入 `thermal.csv` 与 Perfetto 瞬时事件，按 `0=Nominal / 10=Fair / 20=Serious / 30..50=Critical / 100=Unknown` 映射 |
| `--hitches` | `coreprofilesessiontap` kdebug `0x31, 0xca`（VSync `0x0`、Server Render `0x2`、Server Decode `0x3`、Frame Stall `0x78` / `0x91`） | 写入 `hitches.csv` 与 Perfetto 区间轨；原生支持 ProMotion 10–120 Hz 动态刷新率（按滑动 VSync 周期自适应分类掉帧与 `Low / Moderate / High` 严重度，输出 `minRefreshHz`/`maxRefreshHz`/`variableRefresh`） |
| `--metal-trace` | `coreprofilesessiontap` kdebug `0x85, *`（Client CmdBuffer/Encoder、IOGPU、AGX `0x90` Vertex/Fragment/Compute Kick & `0x93` Submit、MetalFX `0xC2`）与 CA Present | 写入 `metal-trace.csv`、Perfetto `Metal/AGX` 区间轨及 HTML 分阶段 P50/P95/Max 统计 |
| `--frame-pacing` | `activitytracetap` 订阅 `com.apple.FramePacing` / `CAMetalLayer` / `AGXSignposts`；配合 `--launch` 冷启动注入 `METAL_PERFORMANCE_PER_FRAME_SIGNPOSTS=1` 等环境变量 | 写入 `capture.json` 的 `framePacing` 数组 |
| `--raw-ktrace` | 主录制结束并释放 kperf 后，打开短时 `curkt=True` 会话读取 `.ktrace` v3（`0x55aa0300`）TLV 块（`0x8013`、`0x8006`、`0x8008`、`0x8002`） | 写入 `capture.json` 的 `ktraceInfo`；仅在设备真实发出 CLPC 分轨块时记录 mW 字段，缺失时显式标记 `clpcPowerRailsPresent=false`，绝不推算 |
| `--cpu-pmi` / `--pmc-event` / `--recount-mode` | `coreprofilesessiontap` 硬件 PMI 触发器（`tk=2`、`pmiem`、`pmiet`）与 `kpepDatabase` / `allAnalysisModes` | 替代定时采样采集硬件周期中断调用栈（可同时附加 `--cpu-counters`）；Speedscope 与 WPA 自动按 PMI 周期权重输出，不误标为毫秒定时器 |

## 验证边界

- **真机实测记录（iPhone 16 Plus / `iPhone17,4` / A18 `t8140` / G17A / iOS 26.0.1 `23A355`）**：上述单机实测仅代表该设备的验证证据，并非工具前提。已实测覆盖 `probe`、`counters`、`--template` 预设、`--power-profiler`、`--thermal`、`--hitches`、`--metal-trace`、`--raw-ktrace`、`--gpu-counters`（自动 APS Profile 13/14 握手、5 核 APS USC 比特流零错误解码、硬件位域解包与 13 类派生 GPU 指标求值）、`--cpu-counters`（实机 `PERF_KPC_Data` 硬件 PMU 采样、IPC 与原生 Recount 模式求值）、`--syscalls`/`--vm-faults`/`--hangs`/`--http-trace`、`CORE_ACTIVE_CYCLE` 硬件 PMI（`tk=2`）、定时运行栈、设备图形指标、调度与就绪配对、网络计数、能耗评分、VM 快照、泄漏计数与 Metal 清单。
- **多机型离线夹具验证**：覆盖跨代 GPU（G15A/B/C、G16、G17A、G17G、G17SCD、G18 `tok=10`+`tok=18`、G19 `tok=10`+`tok=18`、传统非 APS RDE GPU、未来未收录芯片 G25 诚实降级）、跨代 CPU SoC（6-PMC `t8101`、8-PMC `t8140`、未来未知 SoC `t8160` 动态别名回退与 Recount E/P 集群常量求值）、ProMotion 10–120 Hz 动态刷新率卡顿分级、App Hangs 250/500/2000 ms 分级、BSD/Mach 系统调用与 VM 缺页跟踪、CFNetwork HTTP 隐私过滤（确保不留存 URL/Header）、13 套 `--template` 展开、以及可选 DTX 通道缺失时的优雅降级。
- **已知边界**：G18/G19 的 APS USC 位域解包基于 Xcode 27.2 `GPUPlugin` 二进制静态/模拟验证与离线夹具验证，尚未在物理 G18/G19 真机实测；USB 连接下 `Power Profiler` 仅能作为连通性/能力诊断；不生成 Apple 原生 `.trace` 打包或回放 `.gputrace`。不同 iOS 版本或芯片缺失个别可选通道时会记录告警并继续采集其余可用通道。
