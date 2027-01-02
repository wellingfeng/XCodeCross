# XCodeCross

![XCodeCross 纯 Windows 跨引擎编译与运行实测全量画廊（17 款）](docs/images/verification-showcase-all.png)

> **17 款独立游戏与官方工程实机画廊（一游一图零重复）**：**原生 Metal × 1 + Unity 2022 × 6 + UE 5.5.1 × 6 + UE 4.27.2 × 4**，均在纯 Windows 环境交叉编译、打包并经 `rcodesign` 签名，部署至 Apple M4 Mac mini（iOS 26.5 Simulator / macOS 原生 arm64）实跑，本机 TigerVNC 实拍（[查看 17 款明细](#实测游戏明细)）。

纯原生 Windows 通用 Xcode 交叉编译与 Apple 产物交付架构，支持 **iOS `.app`/`.ipa`**、**iOS Simulator `.ipa`**、**macOS Universal `arm64+x86_64` `.app`/`.dmg` + Hardened Runtime + 公证**，以及 **Windows 本机 USB 真机 LLDB 源码级断点调试**。 近期新增 **XCodeCross IDE 桌面开发环境**、**Metal GPU 抓帧解析 / RDG 依赖图 / TBDR 洞察 / 实时 GPU 计数器**、**模拟器工作台 CLI（`xcross sim`）**、**Instruments 模板与硬件计数器采集** 和 **NSIS 一键安装包与 GitHub Actions 自动发布**。

**Windows 安装包下载**：[GitHub Releases](https://github.com/wellingfeng/XCodeCross/releases) 直接获取 NSIS 安装程序，默认安装到 `%LOCALAPPDATA%\Programs\XCodeCross`，免管理员权限自动完成文件关联、右键菜单、`xcross://` 协议、用户 `PATH` 与快捷方式注册。

---

## 核心特性

- **面向 Xcode 本身，与具体引擎/App 解耦**：OpenStep AST 解析任意 `.xcworkspace`/`.xcodeproj`（含 `PBXNativeTarget`、多目标依赖、Xcode 16 `PBXFileSystemSynchronizedRootGroup`、多级 `.xcconfig` 继承与条件设置、`.xcframework` 切片），编译前统一收敛为版本化 `BuildPlan IR` + `build.ninja`。
- **Xcode 升级零改源码**：通过 `profiles/xcode-<ver>/profile.json` 数据包隔离 SDK / `darwin-rt` / `DTXcode*` 元数据，通过 `rules/apple-flags.json` 外置 Apple 私有编译链接参数策略，配合 5 样本 Canary 自动门禁一键验收新版本 Xcode。
- **纯原生 Windows 交付闭环**：零 WSL2 / 零管理员权限 NTFS Hardlink+Junction SDK 物化；内置零依赖 Rust `xcross-lipo` 合成 Fat/Universal Mach-O 与 Fat `.a`；内置纯 Python HFS+ / Apple UDIF UDZO `.dmg` 与 `.icns` 生成；`rcodesign` 嵌套签名 + Hardened Runtime + Apple Notary API 公证装订。
- **Windows 本机 USB 真机源码级断点调试**：无需登录 Mac 上的 Xcode，用本机 LLDB 经 USB 直接附加或挂起启动 iPhone 上的 App，命中 C++/ObjC 源码断点、查看调用栈与局部变量后分离恢复运行。支持 IPA + dSYM 直接调试、原生 Xcode 工程一键构建 dSYM 调试，以及 UE 包体替换主程序（`debug stage`）调试。
- **XCodeCross IDE（Windows 桌面开发环境）**：内嵌离线 Monaco + `clangd` LSP + Rust/WebView2 桌面宿主，支持 ObjC/C/C++/Metal 补全、悬停、跳转、诊断、格式化与跨文件重命名，Build Settings / Build Phases / Info.plist 可视化编辑并回写工程，交叉编译 Build/Clean/Run、LLDB 图形化断点调试、Git 操作、`clang-tidy` 静态分析、AppIcon 生成，以及 `.ips` 崩溃栈符号化与性能数据查看。
- **USB 真机设备管理与签名闭环**：自动识别 USB 连接的 iPhone/iPad（型号、系统版本、UDID）并设为 Run Destination，支持 USB 截屏与设备准备；签名支持免费 Apple ID（`plumesign`，交互式 2FA / 短信验证码、设备 UDID 注册、7 天证书管理与续签）或自备 P12 + 描述文件（自动重编码 OpenSSL 3 AES P12 为 `rcodesign` 兼容的 3DES/SHA1）。
- **Metal GPU 抓帧解析、RDG 与实时 GPU 计数器**：纯 Python 在 Windows 离线解析 `.gputrace` 目录或 `.zip`，生成统一帧图 IR `xc_rdg_v1`、拓扑分层 RDG 依赖图、TBDR 带宽拆解、优化洞察与真实 RT 纹理预览；实时 GPU 面板支持本机 Windows GPU（NVML + PDH，含按进程占用）和 USB iPhone/iPad `DTGPUService` APS 硬件计数器。
- **远端模拟器工作台 CLI（`xcross sim`）**：独立于 IDE 本地后端，通过 SSH 隧道连接 Mac 上的原生 Objective-C 守护进程 `XCrossSimAgent`，提供 39 个子命令覆盖装机、启动、IOSurface 截图与黑屏检测、触控/中文输入/硬件按键、Accessibility 树与按 label 点击、日志/崩溃/录屏、定位/推送/Face ID/权限模拟、`xctrace` 采样等；受保护 UDID 在连接隧道前硬拦截。
- **Instruments 模板预设与硬件计数器**：`xcross instruments record` 内置 13 套模板预设（`--template`），支持 `DTGPUService` GPU 硬件计数器（`--gpu-counters`）、CPU PMU 计数与 Recount（`--cpu-counters` / `--cpu-counter-mode`）以及硬件 PMI 中断采样（`--cpu-pmi`），动态读取设备 `kpepDatabase` 与 `GPUConfigurationVariables`，缺失硬件计数保持空值不伪造。
- **NSIS 一键安装包与系统关联**：`Register-XCodeCross.bat` 在 HKCU 注册源码/工程/崩溃扩展名、`.xcodeproj` 等目录包右键菜单与 `xcross://` 协议（免管理员权限、可逆卸载）；NSIS 安装包内置独立 Python 3.10 运行时并自动配置 `PATH`，GitHub Actions 自动构建并执行安装/验证/卸载端到端测试。

## XCodeCross IDE（Windows 桌面集成开发环境）

XCodeCross IDE 是随仓库提供的 Windows 桌面 IDE（前端 `tools/xcross-ide/ui/`，本地后端 `tools/xcross-ide/server.py`，Rust/WebView2 桌面宿主 `tools/xcross-ide/host/`）。它直接复用 XCodeCross 的 AST BuildPlan 交叉编译链与本机 LLVM 工具链（`clangd`、`clang-format`、`clang-tidy`、`lldb`），Monaco 编辑器已离线内嵌在 `tools/xcross-ide/ui/vendor/monaco/` 中，无需联网加载前端依赖。

![XCodeCross IDE 工作区：工程导航、Metal 代码编辑与 clangd 悬停、真机目标与 Inspector](docs/images/ide-workspace.png)

上图是 IDE 直接打开 Apple Deferred Lighting 工程的真实运行界面：左侧 Project Navigator 按工程分组列出源码与资源；中间 Monaco 打开 Metal 渲染代码并触发 `clangd` 悬停类型提示（卡片显示 `field _GBufferPipelineState`、`Type: __strong id` 等真实语义信息），编辑器带语义级高亮；顶部 Scheme 为 `iOS - DeferredLighting`、Run Destination 为 USB 连接的 iPad 真机，底部状态栏显示 `clangd: 就绪`，右侧为当前选中项 Inspector。（文中 IDE 截图里的真机名称与 UDID 均已脱敏。）

### 启动与文件关联

源码环境先用 `.\scripts\build-driver.ps1` 构建驱动，并在 `tools/xcross-ide/host/` 执行 `cargo build --release --locked` 编译桌面宿主；或者直接使用 Releases 里的 NSIS 安装包（已内置 `xcross-ide-host.exe` 与独立 Python 3.10 运行时）。

```powershell
# 启动桌面 IDE（默认端口 18765，可用 --port 覆盖）
.\bin\xcross-ide.cmd

# 直接打开 Xcode 工程、源码文件、崩溃报告或性能数据
.\bin\xcross-ide.cmd D:\path\to\YourApp.xcodeproj
.\bin\xcross-ide.cmd D:\path\to\crash.ips

# 只启动本地服务不弹桌面窗口 / 改用 Edge App 窗口代替原生 WebView2 宿主
.\bin\xcross-ide.cmd --no-browser --port 18801
.\bin\xcross-ide.cmd --edge
```

在源码仓库根目录运行 `.\Register-XCodeCross.bat` 即可注册 Windows 文件关联（NSIS 安装时会自动执行 `Register-XCodeCross.bat /quiet`）：

- 双击打开：`.pbxproj`、`.xcscheme`、`.xcconfig`、`.plist`、`.entitlements`、`.metal`、`.m`、`.mm`、`.swift`、`.ips`、`.crash`、`.wpaProfile`、`.ktrace`、`.speedscope` 等。
- 目录包右键 **Open in XCodeCross IDE**：`.xcodeproj`、`.xcworkspace`、`.xcassets`、`.dSYM`、`.trace`、`.gputrace`、`.xcresult`、`.xcframework`；普通目录及目录空白处右键提供 **Open Folder in XCodeCross IDE**。
- 同时注册 `xcross://` 协议与右键「打开方式」。所有键值写在 `HKCU\Software\Classes` 下，不需要管理员权限；卸载运行 `scripts\unregister-xcross-associations.bat`。

### 核心能力

- **代码编辑与 `clangd` LSP**：代码补全、悬停文档、定义/声明/引用跳转、实时诊断与 Quick Fix、参数提示、`clang-format` 格式化、跨文件 Rename、符号/文件快速搜索与分栏编辑；文件读写保留原有 CRLF/LF 行尾（`/api/ext/lsp/*`）。
- **工程可视化配置**：读取并修改 Build Settings、添加/移除源文件、增删 Shell Script Build Phase、编辑 `Info.plist` 并写回 `project.pbxproj`（`/api/ext/project/*`）；顶部 Scheme 与 Run Destination 支持切换 SDK 和已连接的 USB 真机。
- **交叉编译 Build / Clean / Run**：在本机调用 XCodeCross 构建链执行 Build / Clean / Rebuild / Run，实时回显构建日志并支持诊断跳转，产物可部署到 USB iOS 真机。
- **LLDB 图形化调试**：源码断点、条件断点、断点启停，单步 Over / Into / Out、继续、暂停，调用栈、变量树展开（`/api/ext/debug/expand`）、Watch 与表达式求值（`/api/ext/debug/eval`，支持 `p` / `po`）。
- **Git、静态分析与资源工具**：`git status` / `diff` / `stage` / `unstage` / `discard` / `commit` / 分支列表与切换（`/api/ext/git/*`）、`clang-tidy` 静态分析（`/api/ext/analyze`）与 AppIcon 多尺寸图标生成（`/api/ext/appicon`）。
- **Xcode 同输入对照验证**：围绕工程概览、LSP 编辑、LLDB 调试、工程配置等 30 个场景与 Mac Xcode 26.6（Apple M4）做过同输入对照，已保存的对照记录中 30 项均为 `PASS_EQUIV`。
- **当前运行模式**：`server.py` 默认运行在纯 Windows 本地模式，不连接远端 Mac 模拟器（`/api/sim/*` 返回 HTTP 410 或 `disabled: true`，Run Destination 聚焦交叉编译目标与 USB 真机）。控制 Mac 上的 iOS 模拟器请使用下文独立的 `xcross sim` CLI。

### 崩溃栈符号化与性能数据查看

IDE 可扫描本地 `.ips` / `.crash` 崩溃报告，也可直接拖入或双击打开单个报告。符号化链路使用本机 `llvm-symbolizer`，结合崩溃报告内的镜像基址/`imageOffset`、可选的 `.dSYM`/二进制/符号目录（`symbol_paths`）以及工程源码索引还原调用栈，并统计已符号化帧数与源码行还原帧数。

![IDE 崩溃报告符号化：异常信息、关键元数据与崩溃线程调用栈](docs/images/ide-crash-symbolication.png)

上图是一份 Unity iOS 崩溃报告 `u3d02_crash.ips` 的实际解析结果：顶部给出异常类型/终止原因与 `BUNDLE_ID` 等元数据卡片，下方按帧号列出模块、符号与偏移，完整调用链从 `MTLDebugValidateMTLPixelFormat` 像素格式校验断言一路追到 Unity 纹理上传入口，可以直接判断崩溃落在 Metal 像素格式参数校验阶段。

除 `.ips` / `.crash` 外，性能面板（`profiler_parser.py`）还支持直接解析 Instruments 录制目录（含 `capture.json` / `report.html` / CSV）、`capture.json`、`perfetto.json`、`*.speedscope.json`、`time-profile.xml`、`cpu.folded`；当录制目录带有 `report.html` 时可直接在 IDE 内嵌查看完整报告。

## USB 真机设备管理与签名配置

在 IDE 的设备弹窗中会自动枚举通过 USB 连接的 iPhone/iPad，显示设备名称、型号标识、iOS 版本与 UDID，支持一键设为当前 Run Destination、执行设备准备或发起 USB 截屏。签名区支持两条路线：使用 `plumesign` 通过免费/付费 Apple ID 登录签名（支持设备 2FA 与短信验证码、会话缓存与 7 天证书管理），或选择本地 P12 证书 + `.mobileprovision` 描述文件签名；遇到 OpenSSL 3 生成的 AES 加密 P12 时，会自动调用 OpenSSL 重编码为 `rcodesign` 0.29 可读取的传统 3DES/SHA1 格式。

![USB 真机设备面板与 iOS 签名配置](docs/images/ide-devices-signing.png)

## Metal GPU 抓帧解析、RDG 与实时 GPU 计数器

### 离线 `.gputrace` 解析与 RDG 依赖图

IDE 内置纯 Python 的 `.gputrace` 离线解析器（`tools/xcross-ide/gputrace_parser.py`），在 Windows 上不需要 macOS 或 Xcode 即可直接解析 `.gputrace` 目录或 `.gputrace.zip`：解码 Apple `cidx` 索引与 `store0` zlib 对象池，按紧凑类型签名还原 `MTSP` 命令流与资源绑定，命令映射规则外置在 [`rules/gputrace-mtsp.json`](rules/gputrace-mtsp.json)。解析结果统一收敛为帧图 IR `xc_rdg_v1`（编码器节点、依赖边、附件与像素格式、资源绑定与 RT 缩略图），无需额外 sidecar JSON 即可从 MTSP 原始流重建帧图。

把 `.gputrace` 或 `.zip` 交给 IDE 打开后，RDG 窗口提供 RDG 依赖图、绑定资源与 RT 预览、TBDR 洞察等视图；依赖图支持缩放、平移与自动分层布局切换，点击左侧列表或节点即可在右侧查看详情。

![Metal RDG 依赖图：拓扑分层、RAW 依赖边、节点 RT 缩略图与右侧 TBDR 洞察](docs/images/gpu-rdg-dependencies.png)

上图由基准工程 `metalrdgbench` 的 `.gputrace` 离线解析生成：图中按数据依赖把各 Render/Compute Pass 分层排布，节点卡片内直接嵌入该 Pass 的真实 RenderTarget 缩略图，边上标注 `RAW` 等依赖类型；右侧面板同步给出 TBDR 带宽占用与可优化的 store/load 建议（点击洞察条目可定位对应 Pass）。

### 绑定资源与 RT 纹理预览

`绑定资源 & RT` 视图把选中 Pass 的纹理/缓冲绑定槽位、资源名、像素格式与尺寸列成表，同时从抓帧里直接解码出附件纹理的真实像素预览。

![绑定资源表与离线解码的真实 RT 纹理预览（HDRColor、Normal、Depth、ShadowMap）](docs/images/gpu-rdg-resources.png)

上图是延迟渲染帧（Deferred Lighting `.gputrace`）的实际解析结果：左侧列出该 Pass 的颜色/深度附件绑定与像素格式明细，右侧直接展示从抓帧二进制里离线解码出的 `HDRColor`、`Normal`、`Depth`、`ShadowMap` 四张渲染目标缩略图，不需要在设备上重跑 App 就能看到中间渲染结果。

### 实时 GPU 计数器（本机 Windows GPU / USB iPhone·iPad）

实时 GPU 面板（`gpu_bandwidth_live.py`）提供两种真实硬件采集源，硬件测得的指标标记 `hwMeasured: true`，设备不支持的计数器保持 `None` 而不填假值：

- **本机 Windows GPU（`windows`）**：通过 `nvidia-smi` 流式 NVML 读数与 Windows PDH（`typeperf` 流式 GPU Engine / GPU Process Memory / GPU Adapter Memory 计数器）采集 GPU 核心、3D/Copy/Video 引擎占用、显存、功耗、温度和频率，以及按进程 GPU 占用与显存明细。
- **USB iPhone / iPad（`usb`）**：通过 `DTGPUService` 从 USB 直连的 iPhone/iPad 拉取 Apple Silicon GPU APS USC 硬件计数器流。

![实时 GPU 计数器面板：NVIDIA 显卡指标卡、实时曲线与底部明细表](docs/images/gpu-live-counters.png)

上图是本机 NVIDIA GPU 实时采样截图：顶部 8 张指标卡与中部多条实时曲线分别显示核心利用率、显存占用、功耗、温度与频率变化，底部明细表给出当前进程的显存占用与 PDH 计数读数。

## 远端模拟器工作台 CLI（xcross sim）

IDE 本地后端保持纯 Windows 模式，控制远端 Mac 模拟器统一走独立的 `xcross sim` CLI（`tools/xcross-cli/xcross_sim_cli.py`）。它通过 SSH 隧道调用 Mac 侧原生 Objective-C 守护进程 `XCrossSimAgent`（源码位于 `tools/xcross-sim-agent/`，由 `deploy_agent.py` 自动编译部署），共 39 个业务子命令，支持在末尾加 `--json` 输出结构化结果。列表中标记为受保护的模拟器 UDID 会在触碰 SSH 隧道前直接拒绝执行。

```powershell
$xc = '.\bin\xcross.cmd'

# 部署/启动 Mac 端 Agent 与 SSH 隧道（--no-deploy 可禁止自动部署）
& $xc sim ensure --deploy-if-missing --json
& $xc sim devices --json

# 指定模拟器 UDID 做装机、启动、截图与黑屏检测
& $xc sim boot -u <SIM_UDID> --json
& $xc sim install -u <SIM_UDID> D:\out\MyApp.ipa --json
& $xc sim launch -u <SIM_UDID> com.example.app --json
& $xc sim screenshot -u <SIM_UDID> --out D:\out\shot.png --fail-on-black --json

# 触控、中文输入、UI 树与按 Accessibility label 点击
& $xc sim tap -u <SIM_UDID> --x 0.5 --y 0.8 --json
& $xc sim type -u <SIM_UDID> "你好世界" --json
& $xc sim tap-label -u <SIM_UDID> "登录" --json
& $xc sim ui-tree -u <SIM_UDID> --json

# 日志、崩溃、录屏、推送/定位/Face ID 与性能采样（完整列表见 --help）
& $xc sim --help
& $xc sim logs --help
& $xc sim profile --help
```

---

## Windows 本机断点调试 iPhone（USB 真机 LLDB）

在 Windows 上用本机 `lldb.exe` 通过 USB 对 iPhone 上的 App 下源码断点、命中断点并恢复运行，无需 Mac 远程桌面或 Xcode 在线调试会话。已有可调试 App 和匹配 dSYM 时连编译、SDK、签名工具都可以跳过；仅在本机编译或生成 dSYM 时才需要准备 SDK、LLVM 和构建工具。

- **断点与源码映射**：`breakpoint`（或 `--break`）支持 `Game.cpp:42`、`Game::Tick` 或十六进制地址；`--expect-function` 校验实际命中函数名；`source_map` / `--source-map` 把编译机路径前缀映射到本机源码目录。
- **三级验证链路**：`debug offline` 不连手机离线核对断点行号、函数与主程序/dSYM UUID → `debug check` 验证 USB 调试服务（不启动、不附加 App）→ `debug smoke` 在真机上自动附加并命中真实断点，核对断点编号、PID、UUID、行号与函数后输出调用栈并自动分离（仅把首次附加的 `SIGSTOP` 与真正命中严格区分）。
- **交互式调试**：`debug attach` 把终端交给交互式 LLDB；有 `breakpoint` 时继续运行到断点，未填则停在附加位置。

### 按已有条件选择入口

| 起点 | 示例配置 | 常用命令 | 可跳过步骤 |
| --- | --- | --- | --- |
| 手机已装可调试 App，本地有同构建 Mach-O + dSYM | 任意配置填 `binary`/`dsym` | `offline → status → check → smoke` | 取包、编译、打包、重签 |
| 拿到开发 IPA 和匹配 dSYM | [ios-prebuilt.json](examples/ios-prebuilt.json) | `extract → offline`（签名合规可直接 `install`） | 编译、生成符号 |
| 从源码构建原生 Xcode 工程 | [ios-native.json](examples/ios-native.json) | `build → symbols → offline` | 取包、替换主程序 |
| 游戏包体与引擎分开（UE 等），替换主程序调试 | [ios-ue.json](examples/ios-ue.json) | `build → symbols → extract --frameworks-only → stage` | 已有同构建二进制和 dSYM 时跳过前两步 |

### 四步在真机上跑通断点（以仓库自带 iOS Metal 样例为例）

```powershell
# 1. 生成样例工程并在 Windows 编译 arm64 Debug IPA + 生成 dSYM
python -c "import sys; sys.path.insert(0,'scripts/canary-suite'); import init_canaries as c; print(c.create_canary1_ios())"
$xc = '.\bin\xcross.cmd'
$cfg = '.\examples\ios-native.json'
& $xc debug plan --config $cfg --json       # 先预览配置，不取包、不构建、不访问设备
& $xc debug build --config $cfg --json
& $xc debug symbols --config $cfg --json
& $xc debug offline --config $cfg --json    # 离线确认断点行号、函数与 UUID 匹配

# 2. 签名并安装到 iPhone（二选一）：
#    A. Sideloadly 个人账号交互授权（不接收 Apple 密码，界面确认后回读状态）
& $xc debug sideloadly --config $cfg --sideloadly 'C:\Tools\Sideloadly\Sideloadly.exe' --json
& $xc debug status --config $cfg --json
#    B. 自备 P12 + 覆盖本机 UDID 且带 get-task-allow 的开发描述文件（见 docs/windows-ios-debug.md#3-签装和续签）

# 3. 校验 USB 调试服务并自动验证真实断点（命中后打印调用栈并分离，App 继续运行）
& $xc device --json prepare                 # 首次使用准备开发者模式与开发者镜像
& $xc debug check --json
& $xc debug smoke --config $cfg --log ".\out\smoke.log" --json

# 4. 进入交互式 LLDB 手动下断点、看变量与堆栈
& $xc debug attach --config $cfg
```

进入 `debug attach` 后的常用 LLDB 命令与命令行覆盖方式：

```text
(lldb) breakpoint set -n Game::Tick      # 按函数名下断点（也可在 JSON/命令行直接给 breakpoint）
(lldb) thread backtrace                 # 查看当前线程调用栈
(lldb) frame variable                   # 查看当前帧局部变量
(lldb) register read                    # 查看寄存器
(lldb) continue                         # 继续运行
(lldb) process detach                   # 分离调试器，让 App 脱离 LLDB 独立运行
(lldb) quit
```

```powershell
# 不修改 JSON 直接覆盖断点、期望函数名与源码映射（--break 改了函数时同步改 --expect-function）
& $xc debug smoke --config $cfg --break 'Renderer.cpp:120' --expect-function 'Renderer::Draw' `
  --source-map '/ci/engine' 'D:\UE' --source-map '/ci/game' 'F:\Game' --timeout 600 --json
```

### 实测结论与边界说明

- **真机断点已实测命中**：Windows LLDB 22.1.5 配合 iOS 26.0.1 设备，无论是否配置 `device_support`（设备符号缓存）均命中同一 C++ 源码断点（LLDB 日志计时：有缓存约 27s、首次无缓存约 92s）。另一份已授权大型 UE 开发包验证了 Windows 替换主程序、18 个框架处理、个人签装状态读取、USB 连接，以及游戏线程和渲染线程断点命中与分离（该 UE 二进制与 dSYM 来自已有构建，不代表所有 UE 分支都能直接在 Windows 编译）。
- **UE 工具链要求**：`debug build` 内置入口调用 UBT 的 iOS arm64 `-ForceDebugInfo` 构建，要求引擎本身已支持 Windows 本地 iOS 工具链（普通 UBT 默认请求远程 Mac 构建）；也可用 `build_command` 接入项目自己的构建脚本。`stage` 会校验 arm64、加密标记、内嵌库、dSYM UUID 与资源 CRC。
- **签装与数据安全**：签装支持 Sideloadly 交互授权或 `rcodesign` 自备证书签装。`debug install` 默认不主动卸载，会核对签名与描述文件的 `get-task-allow` 调试授权及主程序 UUID；显式传 `--clean` 会卸载并删除 App 沙盒数据，需要保留存档时请勿添加。`debug resources` 可通过 House Arrest 增量同步 `.pak` 等外部资源到 App 沙盒（先写 `.xcross.part` 校验后改名，不删除沙盒内其他文件）。

完整环境准备、P12/`rcodesign` 签装与 7 天续签、资源同步与报错排查见 **[Windows 真机调试指南](docs/windows-ios-debug.md)**（离线回归测试：`python -m unittest discover -s tests`）。

## Windows 录制 iPhone 性能

已有开发版和对应符号时，复制[性能配置](examples/ios-instruments.json)为 `examples/app.local.json` 并填写已安装的完整 Bundle ID、构建号和本地路径。无需重装应用。运行中的 App 可以直接采样。

```powershell
.\bin\xcross.cmd instruments record --config .\examples\app.local.json --seconds 15 --schedule --gauges
```

用浏览器打开输出目录的 `report.html`，或在 Windows Performance Analyzer、Perfetto、Speedscope 中分析。没有符号时加 `--counters-only`。VM 快照、泄漏扫描、堆分配、逐帧 HUD 和 Metal 文件操作见[Windows 性能采集指南](docs/windows-ios-instruments.md)。

除单次自由组合参数外，`record` 还支持按 Xcode Instruments 模板一键开启对应功能分类（`--template`，共 13 套）：`activity-monitor`、`all`、`animation-hitches`、`cpu-counters`、`cpu-profiler`、`game-performance`、`gpu-counters`、`hangs`、`metal-system-trace`、`network`、`power-profiler`、`system-trace`、`time-profiler`。

硬件级 GPU / CPU 计数器采集示例：

```powershell
# GPU：DTGPUService 硬件元数据、原始计数器与 13 类 Instruments 派生指标（G13..G20+ 及传统 RDE GPU）
.\bin\xcross.cmd instruments record --config .\examples\app.local.json --gpu-counters --gpu-profile auto --seconds 15

# CPU PMU：IPC / CPI / Cache / Recount（无需 --binary/--dsym，支持整机或 --pid 单进程）
.\bin\xcross.cmd instruments record --config .\examples\app.local.json --cpu-counters --cpu-counter-mode bottlenecks --seconds 15

# 硬件 PMI 中断采样：按周期触发性能中断做调用栈采样
.\bin\xcross.cmd instruments record --config .\examples\app.local.json --cpu-pmi 1000000 --seconds 15
```

GPU 配置可按设备 `GPUConfigurationVariables` 动态适配；CPU 事件与 Recount 模式按当前设备 `kpepDatabase` 与 `allAnalysisModes` 动态读取，硬件不支持的计数项保留为空值。更多参数见 `python tools/xcross-deploy/xcross_device/instruments/__init__.py` 或 `docs/windows-ios-instruments.md`。

## 实测游戏明细

| # | 工程（一游一图零重复） | 引擎 / 渲染管线 | Windows 交叉编译与打包链路 | 运行平台与实机验收 |
| :---: | :--- | :--- | :--- | :--- |
| 1 | **Apple Deferred Lighting**（官方 3D 圣殿） | 原生 Metal（ObjC，延迟渲染 + 动态阴影） | XCodeCross AST BuildPlan 直编 ObjC + `xcross-lipo` Universal + 签名¹ | **macOS Universal**（M4 原生 arm64 实跑，另产出 iOS Sim `.ipa`） |
| 2 | **3D Game Kit** | Unity 2022.1 Built-in RP | Unity 导出（`--burst-disable-compilation`）+ Route B 交叉编译打包 | iOS Sim `arm64` · `Level1` 外星遗迹主关卡实机 |
| 3 | **Boss Room** | Unity 2022.1 URP 13.1.8 | Unity 导出（URP 13.1.8 对齐）+ Route B 交叉编译打包 | iOS Sim `arm64` · 地牢实时战斗与技能特效 |
| 4 | **ActionRogueLike** | UE 5.5.1（C++ 第三人称动作） | Windows UBT 交叉编译 `arm64` + XCodeCross 打包链路² | iOS Sim `arm64` · Gideon 法术战斗特效实机场景 |
| 5 | **Content Examples**（`Reflections`） | UE 5.5.1（MobileHDR PBR 材质展厅） | Windows UBT 交叉编译 `arm64` + XCodeCross 打包链路 | iOS Sim `arm64` · 金属度/粗糙度材质展厅 |
| 6 | **BoatAttack** | Unity URP 3D 水面竞速 | Unity 导出 + Route B 交叉编译与打包 | iOS Sim `arm64` · 海湾彩烟竞速 · **3600s Soak PASS** |
| 7 | **UE5 Chaos Vehicle** | UE 5.5.1（Chaos 物理跑车） | Windows UBT 交叉编译 + XCodeCross 打包 | iOS Sim `arm64` · 金属烤漆车身 · **3600s Soak PASS** |
| 8 | **Lyra Starter Game** | UE 5.5.1 官方旗舰示例 | Windows UBT 交叉编译 + 双源混合 Shader 库修复打包 | iOS Sim `arm64` · 科幻全息大厅 · **3600s PASS** |
| 9 | **UE5 StarterContent PBR** | UE 5.5.1（MobileHDR PBR） | Windows UBT 交叉编译 + XCodeCross 打包 | iOS Sim `arm64` · 折射与材质展厅 · **2700s PASS** |
| 10 | **UE5 ThirdPerson (Manny)** | UE 5.5.1 第三人称模板 | Windows UBT 交叉编译 + XCodeCross 打包 | iOS Sim `arm64` · Manny 骨骼网格 · **1800s PASS** |
| 11 | **UE4 Mobile StarterContent** | UE 4.27.2（移动 PBR） | UE 4.27.2 Windows 交叉编译链 + 打包签名 | iOS Sim `arm64` · 立体云海阳光 · **3600s Soak PASS** |
| 12 | **Trash Dash** | Unity 2022 URP 3D 跑酷 | Unity 导出 + Route B 交叉编译与打包 | iOS Sim `arm64` · 3D 街区跑酷 · **3600s Soak PASS** |
| 13 | **Chop Chop**（open-project-1） | Unity 2022 URP 动作冒险 | Unity 导出 + Route B 交叉编译与打包 | iOS Sim `arm64` · URP 卡通奇幻美术 · **3600s Soak PASS** |
| 14 | **2D Lights**（URP 2D Renderer 示例） | Unity URP 2D 光影 | Unity 导出 + Route B 交叉编译与打包 | iOS Sim `arm64` · 法线与多色光锥 · **2700s PASS** |
| 15 | **UE4 Paper2D**（2D Side Scroller） | UE 4.27.2 横版 2D 卷轴 | UE 4.27.2 Windows 交叉编译链 + 打包签名 | iOS Sim `arm64` · 悬浮平台卷轴 · **1800s PASS** |
| 16 | **UE4 C++ ThirdPerson** | UE 4.27.2 C++ 第三人称 | UE 4.27.2 C++ 源码交叉编译 + 打包签名 | iOS Sim `arm64` · 角色场景渲染 · **2700s PASS** |
| 17 | **UE4 TopDown** | UE 4.27.2 俯视角模板 | UE 4.27.2 Windows 交叉编译链 + 打包签名 | iOS Sim `arm64` · 迷宫实时阴影 · **2700s PASS** |

此外，Canary 1–5 已完成 macOS Universal（`arm64 + x86_64`）Native / Rosetta 2 双架构、Hardened Runtime、UDZO `.dmg` 与 Apple 公证验收。

¹ Deferred Lighting 的 Objective-C 编译、双架构链接、Universal Mach-O 合成、`.app` 组装与签名由 XCodeCross 在 Windows 完成；Apple 闭源容器资源（`.metallib`、`Assets.car`、`.storyboardc`）由 Mac 原生 `metal`/`actool`/`ibtool` 预编译后随包打入。为此 XCodeCross 通用前端新增了 `metal_library` target 类型识别、工程头文件目录自动搜索与 `CLANG_ENABLE_MODULES`（`-fmodules`）支持，无示例特判。
² ActionRogueLike 原 `TestLevel` 为灰盒教学关，图中为其原生 Gideon 角色、法术投射物、宝箱与火盆资产在隔离副本中搭建的特效展示场景（部分小兵使用金属替代材质），本地原工程未改动。画廊生成脚本见 [`scripts/build_readme_showcase.py`](scripts/build_readme_showcase.py)。

---
## 目录结构

| 路径 | 分层 | 职责 |
| :--- | :--- | :--- |
| `profiles/` | 版本化资产层 (Data-Only) | `active.json` 与 `xcode-<ver>/{profile.json, iPhoneOS.sdk, iPhoneSimulator.sdk, MacOSX.sdk, darwin-rt/}`，多版本并存秒切 |
| `rules/apple-flags.json` | 外置策略层 | Apple Clang/ld64 私有 Flag 剥离/改写/平台附加规则（改配置不重编 Rust） |
| `rules/gputrace-mtsp.json` | GPU 抓帧规则层 | `.gputrace` MTSP 命令枚举、类型签名与资源语义映射（外置规则不改解析器代码） |
| `toolchain/` | 纯净上游工具层 | 原生 Windows `LLVM 21.1.8`（零写入污染）与 `rcodesign 0.29.0` |
| `bin/` | 稳定核心驱动 | 多入口 Rust 驱动：`xcross-{driver,cc,cxx,ld,ar,libtool,lipo,strip,nm,objdump,readobj}.exe` |
| `tools/xcross_core/` | 共享核心库 | 统一版本化 `XcodeProfile` 解析器 |
| `tools/sdk-extractor/` | 资产提取器 | `pull-mac` / `extract-xip` / `extract-tar` / `create-profile` / `list-profiles` / `use-profile` / `verify` |
| `tools/xcross-cli/` | 统一 AI-First 门面 | `xcross.py` + `bin/xcross.cmd`，统一编排编译、打包、签名、安装、调试和更新 |
| `tools/xcross-cli/xcross_sim_cli.py` | 模拟器工作台 CLI | `xcross sim` 39 个子命令：SSH 隧道 + Mac `XCrossSimAgent` 远程控制与受保护 UDID 拦截 |
| `tools/xcross-ide/` | 桌面 IDE 与 GPU 分析 | Monaco + `clangd` + LLDB 前端/后端、Rust WebView2 宿主、`.ips` 符号化、`.gputrace` RDG/TBDR 解析与实时 GPU 计数器 |
| `tools/xcross-sim-agent/` | Mac 模拟器守护进程 | Objective-C `XCrossSimAgent`（HID/Accessibility/IOSurface 抓屏/日志/性能工具）与部署脚本 |
| `installer/`、`.github/workflows/` | 安装包与 CI | NSIS 脚本、隔离 Python 3.10 运行时组装、端到端安装验证与 GitHub Actions 自动打包发布 |
| `.agents/skills/` | AI Skill 套件 | 6 个模块化 Skill（`xcodecross`、`xcodecross-build`、`xcodecross-pack`、`xcodecross-sign`、`xcodecross-install`、`xcodecross-update`），通过 `scripts/install_skills.py` 跨 Agent 零复制挂载 |
| `tools/xcross-proj/` | 通用 Xcode 前端 | `openstep_plist.py` + `xcconfig.py` + `pbxproj_loader.py` → `BuildPlan IR` → `build_executor.py` (`build.ninja` + 并行增量 DAG) |
| `tools/xcross-xcodebuild/` | 统一编译入口 | 通用 `xcodebuild` 兼容驱动（`-project`/`-workspace`/`-scheme`/`-target`/`-sdk`/`-arch`/`KEY=VALUE`） |
| `tools/xcross-pack/` | 统一打包签名 | iOS `.app`/`.ipa` + macOS `.app`/Hardened Runtime/`.icns`/UDZO `.dmg`/Notary 公证 |
| `tools/xcross-deploy/` | 部署、调试与模拟器 | `xcross_parallel_sim.py` 多 lane 模拟器测试、`xcross_deploy.py` 真机部署，以及 `xcross_device/debug_*.py` USB 真机 LLDB 断点调试链 |
| `adapters/ue5/` | 引擎薄适配层 | UE5 `PBXLegacyTarget` 独立适配（与核心链路隔离） |
| `samples/canaries/` | 金丝雀工程 | 4 个通用原生 `.xcodeproj`（iOS Metal / macOS Universal / XCFramework+@rpath / Xcode 16 Sync Folder） |
| `scripts/canary-suite/` | 升级回归门禁 | `run_canary.py`（5 样本自动化编译 + Mac 真机/真 Xcode 对照验收） |
| `scripts/mac-baseline-diff/` | 黄金对照 | 与真 Mac Xcode 做 `file`/`vtool`/`otool`/`nm`/`codesign`/`plutil` 结构比对 |

---

## 快速开始

### 1. 检查当前激活的 Xcode Profile 与工具链
首次从源码构建时，先运行 `.\scripts\build-driver.ps1` 生成仓库未分发的驱动入口，再[准备本地 SDK](docs/windows-ios-debug.md#从原生工程在-windows-生成调试包)。

```powershell
.\bin\xcross-driver.exe doctor
python .\tools\sdk-extractor\xcross_sdk_extract.py list-profiles
```

### 2. 编译任意标准 Xcode 工程（自动出 `.app` / `.ipa` / `.dmg`）
- **macOS Universal (`arm64 + x86_64`) `.app` + Hardened Runtime + UDZO `.dmg`**：
  ```powershell
  python .\tools\xcross-xcodebuild\xcross_xcodebuild.py `
    -project .\samples\canaries\Canary2_MacUniversalApp\Canary2_MacUniversalApp.xcodeproj `
    -configuration Release -arch arm64 -arch x86_64 --dmg
  ```
- **iOS 真机 / 模拟器 `.ipa`**：
  ```powershell
  python .\tools\xcross-xcodebuild\xcross_xcodebuild.py `
    -project .\samples\canaries\Canary1_iOSMetalApp\Canary1_iOSMetalApp.xcodeproj `
    -sdk iphoneos -configuration Release
  ```
- **仅导出 `BuildPlan IR` JSON 排查配置**：
  ```powershell
  python .\tools\xcross-xcodebuild\xcross_xcodebuild.py -project MyApp.xcodeproj --plan-only
  ```

### 3. 跟进新版本 Xcode 的 4 步 SOP（零代码修改）
1. 提取新版本 Xcode 到独立 Profile 目录（从 Mac 拉取或离线 `extract-xip`）：
   ```powershell
   python .\tools\sdk-extractor\xcross_sdk_extract.py pull-mac --host macmini --xcode-path /Applications/Xcode.app
   ```
2. 校验新 Profile：
   ```powershell
   .\bin\xcross-driver.exe doctor --profile xcode-<新版本>
   ```
3. 运行 5 样本金丝雀自动回归门禁：
   ```powershell
   python .\scripts\canary-suite\run_canary.py --profile xcode-<新版本> --host macmini
   ```
4. 全绿后一键切换默认版本：
   ```powershell
   python .\tools\sdk-extractor\xcross_sdk_extract.py use-profile --name xcode-<新版本>
   ```

### 4. AI Skill 封装与统一 CLI (`bin\xcross.cmd`)
面向 AI Agent 提供统一结构化入口（批处理使用 `--json`，交互式 LLDB 直接使用终端）及 6 个按职责拆分的渐进披露 Skill。
- `xcodecross`（总控路由 & `doctor`）
- `xcodecross-build`（编译任意 `.xcodeproj`/`.xcworkspace` + Universal `xcross-lipo`）
- `xcodecross-pack`（打包 `.app`/`.ipa`/`.icns`/UDZO `.dmg`）
- `xcodecross-sign`（独立嵌套签名、`.ipa` 一键重签、校验与 Apple 公证）
- `xcodecross-install`（USB 真机 / Mac 模拟器 / Mac `.dmg`/`.app` 启动 / TigerVNC 抓屏）
- `xcodecross-update`（新版 Xcode 4 步零改码升级 SOP & 规则表管理）

将仓库内的 Skill 零复制（NTFS Junction）同步挂载到本机全部 AI Agent 全局目录（Antigravity / Claude Code / Codex / Gemini CLI）：
```powershell
python .\scripts\install_skills.py install
python .\scripts\install_skills.py status --json
```

## Windows 安装程序（NSIS）与 GitHub Actions

直接到 **[GitHub Releases](https://github.com/wellingfeng/XCodeCross/releases)** 下载最新安装包；仓库同时提供打包工作流（`.github/workflows/build-installer.yml`）与本地构建脚本（`installer/build_installer.py`）。安装包内容包含：
- Rust 原生工具链入口：`xcross-driver`（含 `cc`/`cxx`/`ld`/`lipo` 等 11 个入口）、`xcross-device`、IDE 桌面宿主 `xcross-ide-host.exe`。
- LLVM 21.1.8（clang / lld / lldb 等）、rcodesign 0.29.0、plumesign、7-Zip。
- 内置隔离 Python 3.10 运行时（`runtime/python`），预装 `pymobiledevice3`、`pykdebugparser`、`paramiko`、`cryptography`、`pillow`、`pywin32`，并接入 LLVM 的 Python 3.10 `lldb` 绑定；`bin\xcross.cmd` 与 `bin\xcross-ide.cmd` 默认优先使用它。
- 可选打包 Apple SDK：在 macOS runner 上由 `installer/scripts/export_macos_sdks.py` 导出 `iPhoneOS` / `iPhoneSimulator` / `MacOSX` SDK 与 darwin compiler-rt，安装时物化 NTFS 硬链接/Junction 并生成激活的 `profiles/xcode-<ver>`。

安装程序特性：
- 默认安装到 `%LOCALAPPDATA%\Programs\XCodeCross`（无需管理员权限）。
- 安装时自动执行 `Register-XCodeCross.bat /quiet`，完成 HKCU 文件关联、资源管理器右键菜单、`xcross://` 协议注册；同时写入用户 `PATH`（`bin`、`toolchain\llvm\bin`、`runtime\python`），并创建桌面与开始菜单快捷方式。
- 卸载程序自动停止安装目录下的后台进程，调用注销脚本还原关联、清理用户 `PATH` 与已挂载的 Skills，并删除程序文件；可选保留 SDK（`/KEEP-SDKS`）。

### 1. 触发 GitHub Actions

每次运行都会先过 `preflight`（`--strict-git-tracked` 检查必需源码已被 Git 跟踪 + 安装器单测），再在 `windows-latest` 上下载并校验 LLVM / rcodesign / plumesign 官方哈希、编译 3 个 Rust 组件、组装内嵌 Python 3.10 与依赖 wheel、生成 NSIS 安装包，最后运行 `verify_installer.py` 做真实静默安装、注册表与 PATH 检查、工具链冒烟、IDE `/api/health` 检查、静默卸载与注册表快照还原。

产物始终上传到 workflow Artifacts（`XCodeCross-Windows-x64-Installer`，含 `.exe`、`.sha256`、`build-manifest.json`），并按触发方式决定是否发布 Release：

- **手动运行**（Actions → `Build Windows Installer` → `Run workflow`）：
  - `include_sdk`（默认 `true`，**公开仓库手动发布建议显式设为 `false`**）：为 `false` 时跳过 macOS job，直接产出核心包（无 Apple SDK 再分发顾虑）。
  - `publish_release`（设 `true` 才会发布到 GitHub Release）与 `release_tag`（如 `v0.1.0`）：手动发布时安装包版本号优先取 `release_tag` 去掉前导 `v`，留空则取 `v<版本>`；tag 指向触发时的提交。
  - `prerelease`（默认 `false`）：为 `true` 时把手动创建的 Release 标为 Pre-release。
  - `macos_runner`（默认 `macos-latest`）与 `xcode_path`（默认 `/Applications/Xcode.app`）：仅在 `include_sdk=true` 时生效。
  - `llvm_version`（默认 `21.1.8`）与 `llvm_sha256`：修改 LLVM 版本时必须同步修改 SHA256。
- **推送 tag**（`v*`）：`push` 标签事件默认走 `include_sdk=true` 路径（在 macOS runner 导出 Apple SDK 后连同 SDK 一起打包），并自动创建/更新对应 tag 的 Release。公开仓库注意 Apple SDK 分发条款；对外发布建议使用上面的手动 `include_sdk=false` 核心包方式。

**不内置 SDK 的核心包安装后如何配置 SDK**：安装包自带完整交叉编译工具链、签名工具与运行时，但没有 Apple 闭源 SDK。在本机从 Mac 拉取或用 `.xip` 提取 SDK 后即可交叉编译 iOS/macOS 目标：

```powershell
# 方式一：从局域网 Mac 拉取指定 Xcode 版本并生成 Profile
xcross xcode pull --host <Mac主机> --xcode-path /Applications/Xcode.app --profile-name xcode-<版本> --activate
# 方式二：本地离线解包 Xcode.xip 并直接激活
xcross xcode extract-xip --xip D:\Xcode.xip --profile-name xcode-<版本> --activate

xcross xcode list
xcross xcode use --name xcode-<版本>
xcross doctor --json
```

### 2. 命令行静默安装与卸载

```powershell
# 默认路径静默安装（自动注册关联与 PATH）
.\XCodeCross-<版本>-windows-x64-setup.exe /S

# 自定义目录静默安装：/D= 必须是最后一个参数且不要加引号
.\XCodeCross-<版本>-windows-x64-setup.exe /S /D=D:\Tools\XCodeCross

# 静默卸载（同时清理 SDK）；加 /KEEP-SDKS 则保留 SDK
& "$env:LOCALAPPDATA\Programs\XCodeCross\uninstall.exe" /S
```

### 3. 本地构建与端到端验证

```powershell
# 本机工具链模式（复用 toolchain/ 下的 LLVM、rcodesign、plumesign，离线 wheel 目录可选）
python installer/build_installer.py --toolchain-mode local --include-sdk --sdk-export-dir <SDK导出目录> --version 0.1.0

# 纯本机工具链 + 不内置 SDK 的核心包
python installer/build_installer.py --toolchain-mode local --no-include-sdk --version 0.1.0-local

# 端到端安装验证（安装到带空格临时目录、校验自动注册与编译冒烟、静默卸载并还原本机 HKCU/PATH 快照）
python installer/verify_installer.py --installer dist/installer/XCodeCross-0.1.0-windows-x64-setup.exe --expect-sdk

# 单元测试
python -m unittest discover -s tests -p "test_installer.py" -v
```

