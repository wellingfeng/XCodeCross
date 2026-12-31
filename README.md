# XCodeCross

![XCodeCross 纯 Windows 跨引擎编译与运行实测全量画廊（17 款）](docs/images/verification-showcase-all.png)

> **17 款独立游戏与官方工程实机画廊（一游一图零重复）**：**原生 Metal × 1 + Unity 2022 × 6 + UE 5.5.1 × 6 + UE 4.27.2 × 4**，均在纯 Windows 环境交叉编译、打包并经 `rcodesign` 签名，部署至 Apple M4 Mac mini（iOS 26.5 Simulator / macOS 原生 arm64）实跑，本机 TigerVNC 实拍（[查看 17 款明细](#实测游戏明细)）。

纯原生 Windows 通用 Xcode 交叉编译与 Apple 产物交付架构，支持 **iOS `.app`/`.ipa`**、**iOS Simulator `.ipa`**、**macOS Universal `arm64+x86_64` `.app`/`.dmg` + Hardened Runtime + 公证**，以及 **Windows 本机 USB 真机 LLDB 源码级断点调试**。

---

## 核心特性

- **面向 Xcode 本身，与具体引擎/App 解耦**：OpenStep AST 解析任意 `.xcworkspace`/`.xcodeproj`（含 `PBXNativeTarget`、多目标依赖、Xcode 16 `PBXFileSystemSynchronizedRootGroup`、多级 `.xcconfig` 继承与条件设置、`.xcframework` 切片），编译前统一收敛为版本化 `BuildPlan IR` + `build.ninja`。
- **Xcode 升级零改源码**：通过 `profiles/xcode-<ver>/profile.json` 数据包隔离 SDK / `darwin-rt` / `DTXcode*` 元数据，通过 `rules/apple-flags.json` 外置 Apple 私有编译链接参数策略，配合 5 样本 Canary 自动门禁一键验收新版本 Xcode。
- **纯原生 Windows 交付闭环**：零 WSL2 / 零管理员权限 NTFS Hardlink+Junction SDK 物化；内置零依赖 Rust `xcross-lipo` 合成 Fat/Universal Mach-O 与 Fat `.a`；内置纯 Python HFS+ / Apple UDIF UDZO `.dmg` 与 `.icns` 生成；`rcodesign` 嵌套签名 + Hardened Runtime + Apple Notary API 公证装订。
- **Windows 本机 USB 真机源码级断点调试**：无需登录 Mac 上的 Xcode，用本机 LLDB 经 USB 直接附加或挂起启动 iPhone 上的 App，命中 C++/ObjC 源码断点、查看调用栈与局部变量后分离恢复运行。支持 IPA + dSYM 直接调试、原生 Xcode 工程一键构建 dSYM 调试，以及 UE 包体替换主程序（`debug stage`）调试。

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

### 本轮新增 TigerVNC 实拍原图

<p align="center">
  <img src="docs/images/apple-deferred-lighting-temple.png" alt="Apple Deferred Lighting macOS Universal 实跑" width="49%" />
  <img src="docs/images/unity-3d-game-kit-ruins.png" alt="Unity 3D Game Kit iOS Simulator 实跑" width="49%" />
</p>
<p align="center">
  <img src="docs/images/unity-boss-room-dungeon.png" alt="Unity Boss Room iOS Simulator 地牢战斗" width="49%" />
  <img src="docs/images/ue5-actionroguelike-combat.png" alt="UE5 ActionRogueLike 法术战斗实机" width="49%" />
</p>
<p align="center">
  <img src="docs/images/ue5-content-examples-showroom.png" alt="UE5 Content Examples 材质展厅" width="49%" />
</p>

---

## 目录结构

| 路径 | 分层 | 职责 |
| :--- | :--- | :--- |
| `profiles/` | 版本化资产层 (Data-Only) | `active.json` 与 `xcode-<ver>/{profile.json, iPhoneOS.sdk, iPhoneSimulator.sdk, MacOSX.sdk, darwin-rt/}`，多版本并存秒切 |
| `rules/apple-flags.json` | 外置策略层 | Apple Clang/ld64 私有 Flag 剥离/改写/平台附加规则（改配置不重编 Rust） |
| `toolchain/` | 纯净上游工具层 | 原生 Windows `LLVM 21.1.8`（零写入污染）与 `rcodesign 0.29.0` |
| `bin/` | 稳定核心驱动 | 多入口 Rust 驱动：`xcross-{driver,cc,cxx,ld,ar,libtool,lipo,strip,nm,objdump,readobj}.exe` |
| `tools/xcross_core/` | 共享核心库 | 统一版本化 `XcodeProfile` 解析器 |
| `tools/sdk-extractor/` | 资产提取器 | `pull-mac` / `extract-xip` / `extract-tar` / `create-profile` / `list-profiles` / `use-profile` / `verify` |
| `tools/xcross-cli/` | 统一 AI-First 门面 | `xcross.py` + `bin/xcross.cmd`，统一编排编译、打包、签名、安装、调试和更新 |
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

