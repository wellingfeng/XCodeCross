# 在 Windows 调试 USB 连接的 iPhone

目标是用本机 LLDB 在 iPhone 上命中应用自己的断点，看到正确的源码和调用栈，再让应用继续运行。可以从安装好的 App、已有 IPA 或源码开始。下面的命令在仓库根目录的 PowerShell 中运行。把 `*.json` 示例复制成同目录的 `*.local.json` 再修改，Git 会忽略本地配置。

| 已有条件 | 起点 | 可以跳过 |
| --- | --- | --- |
| 手机已有可调试的 App，本地有同一构建的 Mach-O 和 dSYM | `offline → status → check → smoke` | 下载、编译、打包和重签 |
| 手机已有开发版，只修改了主程序 | [仅更新代码示例](../examples/ios-code-update.json)　`offline → code-update --dry-run → code-update → smoke` | 整包上传、资源同步和框架重签。新主程序仍要开发签名 |
| 有开发 IPA 和匹配 dSYM | [已有包示例](../examples/ios-prebuilt.json)　`extract → offline` | 编译。签名已符合条件时直接 `install` |
| 有原生 Xcode 工程 | [可运行样例](../examples/ios-native.json)　`build → symbols → offline` | 取包和替换主程序 |
| 有项目包体，想替换 UE 主程序 | [独立引擎示例](../examples/ios-ue.json)　`build → symbols → stage` | 已有匹配的新主程序和 dSYM 时跳过前两步 |

`stage` 的输出需要签装。可用 Windows 上的 Sideloadly 交互完成，也可用已有的开发证书、描述文件和 `rcodesign`。`resources` 只适用于确实需要外部资源的项目。每步独立执行，自动化调用先检查 `$LASTEXITCODE`，失败时停止后续步骤。

## 1. 最小环境和连接

- 取包、检查和处理 IPA 使用 Python 标准库。建议 Windows x64 Python 3.12，仓库的 `bin\xcross.cmd` 通过 `python` 启动。设备桥优先使用下面的虚拟环境。使用 Python 3.11 或更高版本运行调试命令。
- USB 需要 Apple 移动设备驱动及服务、数据线、解锁的手机。配对时在手机上确认信任此电脑。按手机提示启用开发者模式，重启后继续确认。应用开发者的信任是另一项设置。
- 使用带 Python 支持的 Windows `lldb.exe`。可从仓库的 `toolchain/llvm/bin`、系统 LLVM 或 PATH 找到，也可单独传 `--lldb`。仅调试现有构建无需 Rust、iOS SDK、Xcode 登录或签名工具。

```powershell
python -m venv .\tools\xcross-deploy\.venv
$py = '.\tools\xcross-deploy\.venv\Scripts\python.exe'
& $py -m pip install 'pymobiledevice3==11.84.0'
$xc = '.\bin\xcross.cmd'
& $xc device --json doctor
& $xc device --json devices
& $xc device --json prepare
& $xc debug check --json
```

`prepare` 请求显示开发者模式选项、准备开发者镜像并测试连接，按设备提示手动确认。已有可用环境可直接 `check`。`check` 只连调试服务，不启动或附加 App。多台设备连接时，设备命令写 `device --udid $id --json prepare`，调试命令写 `debug check --udid $id --json`。`debug` 要求选中唯一 USB 设备。

Windows 上 LLDB 内嵌的 Python 版本可能和设备桥不同。查看 LLVM 的 `bin/python3*.dll` 和 `lib/site-packages/lldb`，缺失时安装匹配版本的 Python 和带绑定的 LLVM。按需在本地配置填写 `python_home`（含 `Lib/encodings` 的解释器根目录）和 `python_path`（含 `lldb` 的目录）。只传给 LLDB 子进程，避免全局设置 `PYTHONHOME`。

## 2. 选择包体和本地符号

### 已有 IPA 或 CI 产物

```powershell
Copy-Item .\examples\ios-prebuilt.json .\examples\app.local.json
$cfg = '.\examples\app.local.json'
# 编辑本地配置后检查路径。此步不执行取包工具，也不访问设备。
& $xc debug plan --config $cfg --json
& $xc debug extract --config $cfg --json
& $xc debug offline --config $cfg --json
```

`ipa` 指向原包，`binary` 是本机主程序文件，`frameworks` 是本机框架缓存目录。`extract` 只写指定的输出，既有目标会被拒绝。已有主程序时只取框架可加 `--frameworks-only`。若本来就有全部调试文件，跳过提取。`dsym` 接受 `.dSYM` 目录或其中的 DWARF 文件。没有独立 dSYM 时可去掉此项，实际能否按行下断点由 `offline` 验证。

`source_map` 的键是 DWARF 记录的编译路径前缀，值是本机已有的对应目录。源码应与二进制同版本。无需映射时删除该项。`breakpoint` 可填 `Game.cpp:42`、`Game::Tick` 或地址。`expect_function` 是命中函数必须包含的字符串，按需设置。

取包工具由项目选择。已有文件直接填写 `ipa` 即可。下面的 `fetch_command` 是可选接入示意，需替换为项目自己的程序和参数。

```json
{
  "ipa": "E:/Artifacts/Development.ipa",
  "cwd": "F:/My Project",
  "fetch_command": ["D:/Tools/artifact-client.exe", "get", "BUILD_ID", "--out", "{ipa}"]
}
```

显式执行 `& $xc debug fetch --config $cfg --json` 才会调用它。`fetch_command` 和 `build_command` 都是参数数组，直接启动进程。不要拼接 shell 命令，不要把令牌或密码放入参数、日志或示例。只执行可信的本地配置。占位符可用 `{root}`（仓库根目录）、`{python}`（当前解释器）及已配置的路径，如 `{engine_root}`、`{project}`、`{binary}`。单个参数中的空格无需嵌套引号。

`fetch_command`、`build_command`、`build_args` 和 `launch_args` 都支持 `{{name}}` 转义。比如 `["--source={ipa}", "--template={{ipa}}", "{{word}}"]` 会展开第一个参数中的包路径，后两个参数分别保留 `--template={ipa}` 和 `{word}`。普通 JSON 对象的花括号无需改写。未配置的单层路径占位符仍会报错。

### 从原生工程在 Windows 生成调试包

另备 Rust/Cargo 与 Windows MSVC 链接环境、LLVM 的 `clang`、`ld64.lld`、`llvm-ar` 等主机工具，以及自行取得的 Apple SDK 和对应的 Darwin compiler-rt。SDK 和签名材料不随仓库分发。使用已有 SDK profile，或从自己的 Xcode XIP 中提取。

```powershell
.\scripts\build-driver.ps1
$env:XCROSS_LLVM_BIN = 'D:\Tools\LLVM\bin'
python .\tools\sdk-extractor\xcross_sdk_extract.py extract-xip --xip 'E:\SDK\Xcode.xip' --dest '.\profiles\xcode-local' --platforms ios
$env:XCROSS_PROFILE = (Resolve-Path -LiteralPath '.\profiles\xcode-local\profile.json').Path
```

已有 `sdks/iPhoneOS.sdk` 和 `sdks/darwin-rt` 可直接使用 `--profile legacy-sdks`。也可给 `profile` 指定任意盘符上的 profile.json。SDK profile 选择编译环境，手机的 `.mobileprovision` 决定签名授权，二者用途不同。

以下命令生成仓库自带的 iOS Metal 样例。`samples` 和 `out` 是本地生成目录。首次运行从空输出目录开始，已有样例若有手改请先保留。

```powershell
python -c "import sys; sys.path.insert(0,'scripts/canary-suite'); import init_canaries as c; print(c.create_canary1_ios())"
$cfg = '.\examples\ios-native.json'
& $xc debug build --config $cfg --json
& $xc debug symbols --config $cfg --json
& $xc debug offline --config $cfg --json
```

如果已经提供外部 `ipa` 且没填 `build_ipa`，原生入口只编译和链接，保留外部包体。原生构建默认选 `Debug / iphoneos / arm64`，启用调试信息并生成待签 IPA。`build_ipa` 单独指定构建输出，`ipa` 留给外部包体。`binary` 指向实际的链接产物。示例以 `main.mm:141` 验证 `main`，样例源码变化后按实际行号调整。入口断点只在启动时执行，已运行的进程应选择会再次执行的位置。

- `ld64.lld` 报 `unknown architecture arm64e.x1-ios` 时优先检查 SDK 和 LLVM 的组合。实测 iPhoneOS 27.2 的 .tbd 在 LLVM 22.1.5 失败，换用 [LLVM 23.1.7 Windows x64 完整工具包](https://github.com/llvm/llvm-project/releases/tag/llvmorg-23.1.7) 通过。[LLVM 对应修复](https://github.com/llvm/llvm-project/pull/224185)
- `symbols` 需要未 strip 的程序、链接所用的对象文件和可用的 `dsymutil.exe`。可指定 `--dsymutil`，也会查找 LLVM 和已有 Android NDK 的 Windows 主机工具。`llvm_bin`、`dsymutil`、`lldb` 可以来自各自的目录。
- 已有 dSYM 直接使用。生成命令拒绝覆盖。UUID 相同但 `__debug_info` 或 `__debug_line` 为空同样会报错。重签无法还原被裁掉的调试信息。

在 `.xcconfig` 里，搜索路径可以引用数组或多路径变量。引用数组后用 `$(inherited)` 或 `${inherited}` 追加的目录仍是独立项。`$(MY_INCS)` 可展开成多个目录，`"$(VENDOR)"` 保留为一个目录。自定义根变量里的 `D:/SDK Relative` 默认按一个带空格的绝对路径处理。如果要表示两个路径，请写成 `"D:/SDK" Relative` 或在工程里使用数组。含空格的路径建议逐项加引号。

### UE 项目和引擎在不同位置

```powershell
Copy-Item .\examples\ios-ue.json .\examples\game.local.json
$cfg = '.\examples\game.local.json'
# 先改为项目的实际目录、Target、程序名与签装 ID。
& $xc debug plan --config $cfg --json
& $xc debug build --config $cfg --json
& $xc debug symbols --config $cfg --json
& $xc debug extract --config $cfg --frameworks-only --json
& $xc debug stage --config $cfg --json
```

`project` 指向实际 `.uproject`，`engine_root` 可以是包含 `Engine` 的根目录或 `Engine` 自身。两者可在不同仓库、worktree 或磁盘。`target` 取自项目的构建目标，`executable` 取自 App 的 `CFBundleExecutable`，两者不必相同。`configuration` 默认 `Development`，可加 `build_args` 数组。`binary` 和 `dsym` 独立指向本次构建实际产物，不能根据版本号推断 UUID。

复用外部 IPA 时先看随包构建记录，逐项核对项目和引擎版本、Target、地区、可选 SDK、脚本运行时、插件和 AOT 配置。有的工程默认启用发行 SDK，测试包却没有打入对应的动态框架。即使 Windows 链接成功，这种程序也可能无法启动。按原包调整项目已有的构建参数，重新检查主程序实际加载的框架。个人团队不具备某些内存权限时，还要检查运行时是否支持对应的地址空间配置。修改涉及 ABI 的选项时，要配套切换头文件、宏和静态库。

在 Windows 原生 Clang 工具链中，响应文件若丢失反斜杠，可用 `--rsp-quoting=windows` 验证路径解析。LLD 从第三方静态库挑出额外的 `main` 时，优先把应用对象文件列表放到静态库前面。遇到 Swift 兼容库缺失，检查对应版本的 [Swift 工具链](https://www.swift.org/install/macos/) 中 `usr/lib/swift/iphoneos` 的归档，确认包含目标 arm64 符号，再添加库搜索路径。只复制 iPhoneOS SDK 可能缺少这些文件。

使用 AOT 框架或运行时动态查找符号时，还要核对主程序的导出表。Windows 的 LLD 23 实测中，同一个静态库先按普通路径传入，再用 `-Wl,-force_load,<库路径>` 传入，部分运行时入口没有被保留。只传强制加载项，或将它放在普通库之前，均能保留测试入口。可用 `llvm-objdump --macho --exports-trie` 分别读取原开发版和候选程序，逐项比较项目要求的导出名称。只看链接退出码和框架数量会漏掉这种差异。

大型 UE 工程生成 dSYM 时可能占用大量内存。可先用 `dsymutil --linker classic -j 1`，或用 `--dump-debug-map` 导出链接记录，保留原二进制路径、架构和所需模块的完整对象条目，再用 `dsymutil -y --linker classic -j 1 --verify-dwarf=output` 生成部分符号。记录选取的模块，在本机验证实际要用的断点。UUID 相同不能保证每个模块都有源码行号。

同时保留手机原版和本机新构建时，给每个 UUID 分开保存主程序、dSYM 和调试配置。可以在一个独立的 C++ 函数里做一次可观察的改动，增量构建后检查反汇编、主程序 UUID、导出表和加载库列表。新符号通过 `offline` 后再切换本机的构建记录。若链接输出已改变而 dSYM 尚未就绪，暂停使用旧记录。即使版本号相同，同一函数的首个可断行也可能随编译器和优化选项变化。

内置 UE 入口选择 UBT 的 `.exe` 或 `dotnet + .dll`，传入 iOS arm64、`-ForceDebugInfo` 和子进程 SDK 环境。可用 `ubt`、`dotnet` 覆盖自动发现。**要求引擎已有 Windows 本地 iOS 工具链支持**，普通 UBT 可能仍请求远程构建。XCodeCross 不会自动修改引擎、同步项目、烘焙资源或推断项目私有参数。未适配时使用构建系统提供的产物，或显式接入项目已有的 Windows 构建程序。

```json
{
  "project": "F:/Work/Project/Game.uproject",
  "engine_root": "D:/Engines/Custom UE",
  "binary": "E:/Build/Game",
  "build_command": [
    "pwsh.exe", "-NoProfile", "-File", "F:/Tools/BuildDevice.ps1",
    "-Project", "{project}", "-Engine", "{engine_root}", "-Output", "{binary}"
  ]
}
```

自定义 `build_command` 接管完整构建参数，不再附加 `build_args`。`build` 和 `fetch` 检查声明的输出文件存在。`unchanged_outputs` 列出文件标识、大小和修改时间均未变的产物，可能来自增量构建或取包缓存。核对日志、UUID 和源码版本后再使用。已有同一构建的游戏二进制及符号时，可以直接使用原包资源和框架，跳过 UBT。

`stage` 从原 IPA 流式生成新文件，保留资源和嵌套框架，按配置替换主程序和 Bundle ID，移除主 App 原签名目录及旧描述文件。它检查 iPhoneOS arm64、加密标记、主程序的必需内嵌库、dSYM UUID 及资源 CRC，不能验证全部运行时依赖或游戏资源版本。出现扩展时，改 ID 需要另行处理扩展 ID 与描述文件。只用获授权的未加密开发产物。没有原包时从项目自己的打包流程取得，不能只拿一个游戏可执行文件推断完整包体。

## 3. 签装和续签

**命令行指定的包优先于 JSON 配置。** 下表的顺序只用于同一来源内有多个候选项的情况。指定文件不存在时直接报错，不会打开另一个旧包。

| 命令 | 先查命令行 | 没有显式指定时再查 JSON |
| --- | --- | --- |
| `debug extract`、`debug stage` | `--ipa` → `--build-ipa` | `ipa` → `build_ipa` |
| `debug sideloadly` | `--output` → `--ipa` → `--build-ipa` | `output` → `ipa` → `build_ipa` |
| `debug install` | `--signed-ipa` → `--ipa` | `signed_ipa` → `ipa` |

### Windows 个人账号

```powershell
# 若要替换主程序或改 ID，先运行一次 stage。已有待签包可直接传 --ipa。
& $xc debug sideloadly --config $cfg --sideloadly 'C:\Tools\Sideloadly\Sideloadly.exe' --json
# 手动完成后回读设备
& $xc debug status --config $cfg --json
```

1. `sideloadly` 返回 `waiting_for_user` 只表示已调用桌面程序。对照返回的 `ipa` 路径检查窗口里的 IPA 和设备，必要时手动选同一个文件。在 Sideloadly 内登录和验证，开启自动刷新，再执行签装。命令不接收 Apple 密码、验证码，不代点重试。
2. `bundle_id` 是目标基础 ID。部分签装工具会追加团队后缀，可用 `allow_team_suffix: true` 允许受限匹配，或填 `installed_bundle_id` 精确指定手机上的 ID。可选 `build_number`（字符串）和 `executable` 能防止连错版本。存在歧义时直接指定完整 ID。
3. `status` 成功表示查询完成，核对 `installed=true`、`is_placeholder=false`、`get_task_allow=true` 以及可取得的 `profile.expired` 和 `profile.target_udid_matched`。`profile_validated=true` 仍不能证明首次启动已获信任。首次安装后保持 iPhone 联网，按系统提示在「设置 → 通用 → VPN 与设备管理」核对并信任自己的开发者身份。
4. [Apple Personal Team 限制](https://developer.apple.com/help/account/basics/about-your-developer-account/)包括单台设备最多 3 个免费开发 App、描述文件有效期 7 天。[Sideloadly 自动刷新](https://sideloadly.io/faq.html)需要电脑上的守护进程能通过 USB 或已配置的 Wi-Fi 检测到手机。保留缓存，更新时使用同一账号和 Bundle ID。再次读取 `profile.expiration_date` 验证到期时间是否延后。自动刷新仍需重新签发。

### 已有开发证书和匹配描述文件

使用自己有权使用的 P12 和覆盖目标 UDID、App ID、开发证书并允许 `get-task-allow` 的描述文件。`XCROSS_RCODESIGN` 可指向已安装的 `rcodesign.exe`。以下示例沿用已有包示例的 `output`。

**XCodeCross IDE 自动识别真机**：IDE 服务启动后会在后台轮询 USB 设备并在新设备接入时自动执行配对/DDI/RSD 隧道准备，真机会自动出现在 Run Destination 的 `iOS Devices` 分组和 Devices and Simulators 面板中。选择真机作为运行目标后，Build/Run 会编译 iphoneos 产物、签名、安装、启动并抓取日志/截屏。把 `developer.p12`、密码文件（`developer.pass` 或 `signing.json` 中的 `p12_password_file`）和包含目标设备 UDID 的 `development.mobileprovision` 放入 `.ultragamestudio/signing/`，或通过 Devices and Simulators 的「iOS 签名配置…」上传即可；也可用环境变量 `XCROSS_SIGNING_DIR` 指定其他目录。IDE 会把 OpenSSL 3 默认的 AES/PBES2 P12 自动重编码为 rcodesign 0.29 支持的 3DES/SHA1 格式再签名。

```powershell
& $xc sign resign-ipa --ipa '.\out\debug\ForSigning.ipa' --out '.\out\debug\Signed.ipa' --p12-file 'E:\Signing\developer.p12' --p12-password-file 'E:\Signing\developer.pass' --mobileprovision 'E:\Signing\development.mobileprovision' --json
& $xc sign verify --target '.\out\debug\Signed.ipa' --json
& $xc debug install --config $cfg --signed-ipa '.\out\debug\Signed.ipa' --json
```

原包已具备调试签名时直接 `debug install`。命令会按所选设备检查签名权限和描述文件，配置了 `binary` 时会比对 iPhoneOS arm64 主程序的 UUID。权限数据损坏或截断时无法确认调试授权，安装会停止。若包中缺少构建号，只有显式要求 `build_number` 时才因缺少该字段而拒绝安装。

`debug install` 不主动卸载。安装相同 ID 仍可能更新现有 App，请先备份重要数据。

> **注意，`--clean` 会删除目标应用及沙盒。** 如果旧脚本同时传了 `--no-verify --clean`，升级后会真正执行卸载。要保留数据，请移除 `--clean`。Rust 设备桥在上传前卸载，Python 设备桥在 IPA 上传校验后卸载。后续安装失败无法自动恢复原数据。

低层命令 `device install` 和 `device redeploy` 仅在显式清装时卸载。`--no-verify` 跳过签名预检，仍需直接提供一个 `.ipa` 文件或 `.app` 目录来确定唯一目标。`redeploy` 在停止进程前核对显式 Bundle ID，安装前再次确认包内 ID 一致。设备查询或卸载失败时停止。首次安装返回 `clean_reinstall=false`，成功卸载再安装才为 `true`。

静态预检无法代替系统最终验签。`--allow-adhoc` 只适用于本地结构检查。若 `rcodesign` 报 PFX 密码错误，先在本机核对密码文件和 P12 导出工具的兼容性。不要把密码或证书发到聊天或仓库。

仅保留描述文件允许且项目需要的能力。改 ID 或移除推送、App Groups、钥匙串共享等能力会影响对应功能。内嵌 framework 和 dylib 需要与主 App 一起重签。Ad hoc 本地签名不能为普通 iPhone 提供开发授权。

### 只更新已安装开发版的主程序（实验性）

适用于已经装好、允许调试的开发版。只改 C++ 时，保留同一应用身份、内嵌框架、资源和有效描述文件，重新链接主程序并生成配套 dSYM。新主程序仍须使用该描述文件授权的开发证书签名。若 QA 分发版与个人开发版的 `application-identifier` 不同，不能用这个操作跨团队覆盖。[Apple 的升级身份要求](https://developer.apple.com/library/archive/technotes/tn2319/_index.html)

保留**实际安装版本签名后**的 `Info.plist`、`embedded.mobileprovision` 和 `_CodeSignature/CodeResources`，按相对路径放进独立的 `baseline_app` 目录。签装工具可能改写包名或重新签名嵌套框架，签名前的 IPA 不能当作这份基线。续签或其他工具覆盖安装后重新核对它。

复制 [ios-code-update.json](../examples/ios-code-update.json) 为 `examples/ios-code-update.local.json`。配置 `signed_app` 指向已签名的 `.app` 目录，`binary` 和 `dsym` 指向本轮构建产物，`installed_bundle_id` 填手机上的完整 ID。两份目录中的 `Info.plist` 必须逐字节一致。默认也要求描述文件完全相同。把开发签名后的主程序和这三份元数据按包内相对路径放入 `signed_app` 即可，无需再复制资源或框架。

`CodeResources` 允许 plist 编码不同。部分签名工具会把同一文件的 SHA-1 同时写入 `files` 和 `files2`。新清单只可省去 `files2` 中这份重复值，且原值必须与 `files` 中保留的 SHA-1 一致。相应 SHA-256、条目集合、签名规则和其他字段必须保持不变。框架被重新签名导致摘要变化时，停止更新，先恢复与安装版一致的框架副本。

#### 可选，在 Windows 单独签主程序

已有签名产物时跳过。以下示例使用 `rcodesign 0.29.0` 的单文件模式。按自己的项目替换可执行文件名、完整 ID、路径和签名输入。准备同一开发描述文件授权的 P12，以及该应用实际使用且获授权的 XML 权限文件。保持原有的 `application-identifier`、团队和 `get-task-allow`。保管好本地签名文件，避免把口令写进命令行。对整个包使用 `sign resign-ipa` 会重签框架，可能改变基线。

```powershell
$base = '.\out\installed'
$app = '.\out\update\Example.app'
if (Test-Path -LiteralPath $app) { throw '请使用新的输出目录' }
New-Item -ItemType Directory -Path "$app\_CodeSignature" -ErrorAction Stop | Out-Null
foreach ($item in @('Info.plist','embedded.mobileprovision','_CodeSignature\CodeResources')) {
    Copy-Item -LiteralPath "$base\$item" -Destination "$app\$item" -ErrorAction Stop
}
& $env:XCROSS_RCODESIGN -C /dev/null sign --timestamp-url none `
    --p12-file 'E:\Signing\developer.p12' --p12-password-file 'E:\Signing\developer.pass' `
    --binary-identifier 'org.example.app.debug' --entitlements-xml-file '.\out\debug.plist' `
    --info-plist-file "$app\Info.plist" --code-resources-file "$app\_CodeSignature\CodeResources" `
    '.\out\build\Example' "$app\Example"
if ($LASTEXITCODE -ne 0) { throw '主程序签名失败' }
```

`-C /dev/null` 是该版工具的空配置选项。请从仓库根目录运行，并把本次权限文件放在 `out/debug.plist`。`--entitlements-xml-file`、`--info-plist-file` 和 `--code-resources-file` 要使用不带盘符的相对路径。该版本会将盘符后的冒号当成签名范围分隔符，可能在程序返回成功时漏掉权限。签名后务必运行预检。

单文件模式直接读取原版清单。已有当前用户证书库中的匹配身份时，可把示例中两项 P12 参数换成 `--windows-store-name user --windows-store-sha1-fingerprint $thumbprint`。该证书必须关联可签名的私钥，并由开发描述文件授权。IPA 中的证书和描述文件只能用来核对授权。不会从其他工具的账号缓存读取签名材料。已在 Windows 用无证书样本验证元数据摘要与清单保留，开发证书签名和设备接受情况需要单独验证。

#### 同一开发身份续签

已获授权的新开发描述文件与安装版不同时，先准备使用新描述文件签好的应用副本。保留原版基线，单独保存新签名对应的 `CodeResources`。两份描述文件都应指定同一明确的 App ID、同一团队，且授权范围一致。新证书必须在新描述文件中获授权。检查新描述文件覆盖目标设备且仍有效。登录免费账号、续签证书和更新手机上的代码是不同的操作。

显式传 `--renew-profile` 才会允许更换描述文件。清单中需有可验证的旧、新描述文件 SHA-1 和 SHA-256，其他资源、内嵌代码和签名规则必须保持一致。设备核对还要求钥匙串访问组与已安装版本相同。该参数不会登录 Apple、申请证书或延长描述文件的期限。

#### 预检和真机验证

```powershell
$cfg = '.\examples\ios-code-update.local.json'
& $xc debug offline --config $cfg --json
if ($LASTEXITCODE -ne 0) { throw '符号或断点不匹配' }
& $xc debug code-update --config $cfg --dry-run --json
if ($LASTEXITCODE -ne 0) { throw '预检未通过' }
```

若本次同时更换描述文件，请在上面的 `code-update --dry-run` 和下面的 `code-update` 两处都加上 `--renew-profile`。确认清单只有预期文件、`resource_bytes=0`、`full_install_fallback=false`，并保留原版备份。下面的命令会更新手机上的开发版，成功后立即由调试器启动。

```powershell
& $xc debug code-update --config $cfg --json
if ($LASTEXITCODE -ne 0) { throw '更新未确认，请核对设备状态' }
& $xc debug smoke --config $cfg --break 'MyChangedFunction' --expect-function 'MyChangedFunction' --json
```

离线预检比对本地主程序与 dSYM 的 UUID，检查开发授权和 CMS 数据，核对 XML 和 DER 中的应用标识、团队与调试权限。所有 CodeDirectory 都要匹配应用与团队标识，并按 [Apple TN3126](https://developer.apple.com/documentation/technotes/tn3126-inside-code-signing-hashes) 比对包信息、资源清单和权限摘要。预检不验证 CMS 信任链或全部代码页，系统安装服务负责最终验签。

离线预检也会按主程序的加载路径解析必需的内嵌库，并和原版资源清单比对。提示 `Missing required embedded library` 时先核对构建开关和原安装的 `Frameworks`。仅在 Windows 链接目录补齐依赖无法解决设备缺库。

实机操作会再核对设备、签名身份、可调试权限和版本。按 [Sidelight 记录的增量安装格式](https://github.com/second-light/Sidelight/blob/main/docs/fast-update.md) 发送主程序、原样的 `Info.plist` 和安装清单。仅当资源清单字节发生上述允许的变化时才附带新的 `_CodeSignature/CodeResources`。显式续签时还会发送新 `embedded.mobileprovision`。该格式没有公开的 Apple 兼容性保证，请先在独立的小型开发应用上验证设备支持。失败时不自动卸载、传整包或同步资源。系统仍可能回收缓存。

`install_acknowledged` 表示安装服务已完成请求。`installation_record_changed` 仅报告设备记录变化。要确认实际执行的代码，请用 `debug smoke` 验证新版本的模块 UUID 和断点。如果断点只在 `StartupModule()` 中执行一次，请先确保应用已退出，再让调试器冷启动它。直接附加到已启动的进程可能错过这个断点。随后在读取资源后的主循环或渲染函数再验证一次，检查应用数据和资源确实保留。

## 4. 可选的资源同步

先核对包体自身是否已能进入目标场景。只有项目确实依赖外部资源时才填 `resources`，目标路径以该 App 的沙盒根目录为起点，使用正斜杠和项目自己的目录约定。

```json
{
  "resources": [
    {"source": "E:/Content/*.pak", "destination": "Documents/Content/Paks/"},
    {"source": "F:/Data/Extra", "destination": "Documents/Extra"},
    {"source": "E:/Content/version.json", "destination": "Documents/version.json"}
  ]
}
```

```powershell
& $xc debug resources --config $cfg --dry-run --json
& $xc debug resources --config $cfg --json
```

预览只清点本地文件。单文件需包含目标文件名，目录递归复制内容，通配符只支持最后一层文件名。实际写入走 House Arrest，需设备允许访问此 App 容器。按数组顺序传输，先写 `.xcross.part`，校验后改名。相同内容跳过，已验证前缀可续传，已有不同文件拒绝覆盖。不会删除沙盒里的其他文件。涉及启动开关或版本清单时放在资源后面。

## 5. 验证源码断点

```powershell
& $xc debug offline --config $cfg --json
& $xc debug status --config $cfg --json
& $xc debug check --json
& $xc debug smoke --config $cfg --log ".\out\smoke-$(Get-Date -Format yyyyMMdd-HHmmss).log" --json
& $xc debug attach --config $cfg
```

- `offline` 不连手机。核对断点位置、主模块 UUID、函数名和行号。优化或内联可能让 LLDB 把断点移动到相邻行。精确行校验失败时，检查源码版本或选择可执行行。
- `smoke` 优先附加正在运行的进程。未运行时用 DVT 挂起启动，再按 PID 附加。`launch_args` 只用于新启动。测试自动继续，命中后输出调用栈并分离。要求实际断点停止、断点编号、PID、主程序 UUID 以及指定的行号和函数都匹配。仅第一次附加产生的 `SIGSTOP` 不算命中。把 App 放到前台，执行能到达断点的操作。
- `attach` 把终端交给交互式 LLDB。有 `breakpoint` 时继续到断点，不填时停在附加位置。可用 `thread backtrace`、`frame variable`、`register read`、`continue`，结束用 `process detach` 后 `quit`。交互模式不支持 `--json`。
- 已有可调试进程在后台时，游戏可能暂停执行帧循环。可用 `& $xc debug smoke --config $cfg --foreground --json`，交互调试用 `& $xc debug attach --config $cfg --foreground`。该命令行选项让 DVT 请求切回前台，保留原进程，不重传启动参数。返回的 PID 必须与原 PID 相同。若 App 尚未运行，仍按原流程挂起启动。设备锁屏时请先解锁。切回前台无法重新触发已执行过的启动代码。
- 已有适配的设备符号可将 `device_support` 指向包含 `Symbols/usr/lib` 与 `Symbols/System/Library` 的目录，按设备和系统构建号区分。没有时省略该项。本次 Windows LLDB 22.1.5 与 iOS 26.0.1 实测，两种方式都能命中同一 C++ 源码断点。一次有缓存约 27 秒，一次无缓存约 92 秒，均为 LLDB 日志记录的时间范围。设备和应用不同，耗时会变化。没有缓存时系统库符号、Objective-C 单步可能受限。系统符号不能替代 App 的 dSYM。

### 路径和覆盖规则

相对路径以 JSON 所在目录为准，命令行覆盖路径以当前工作目录为准。JSON 推荐用 `/`，可使用环境变量。`--source-map 编译前缀 本机目录` 可重复，同一编译前缀以最后一个为准。`--break` 改了函数时同步改 `--expect-function`。批处理默认超时 300 秒，可用 `--timeout 600` 调整。`--log` 只写新文件。不要把包含本机路径、设备和账号信息的日志或 `verify-ipa` 原始 JSON 直接公开。

```powershell
& $xc debug smoke --config $cfg --break 'Renderer.cpp:120' --expect-function 'Renderer::Draw' --source-map '/ci/engine' 'D:\UE' --source-map '/ci/game' 'F:\Game' --timeout 600 --json
& $xc debug --help
```

## 6. 复用同一配置录制性能

在配置里明确填写 `installed_bundle_id`、`executable` 和字符串 `build_number`。结束断点调试、让应用继续运行后，用 `& $xc instruments record --config $cfg --schedule --gauges` 录制。采样不会执行配置中的下载、编译、签装或资源同步命令。详见[Windows 性能采集指南](windows-ios-instruments.md)。

## 故障定位

例如，`FBSOpenApplicationServiceErrorDomain(1) RequestDenied` 和 `FBSOpenApplicationErrorDomain(3) Security` 只说明系统拒绝了启动。若 SpringBoard 同时显示 `Profile Needs Network Validation`，先验证设备信任，再重试原 App。该组合曾在已具备调试签名的应用上出现，完成信任后无需重新编译或重签。

| 现象 | 下一项检查 |
| --- | --- |
| 设备未配对或已锁屏 | 解锁并确认「信任此电脑」，重新运行 `device --json devices` 和 `device --json prepare` |
| 开发者模式或镜像未准备好 | 检查 `prepare` 返回的各步骤，按系统提示重启和确认，再跑 `debug check` |
| `0xe8008021`，`maximum number of installed apps` | 免费 App 名额已满。先确认可删除的旧 App 和沙盒备份，释放一个名额后再 Retry。切勿自动删除 |
| `0xe8008026`、`Profile Needs Network Validation` 或启动被 `Security` 拒绝 | 先检查开发者信任、联网及 [Apple 首次启动验证](https://developer.apple.com/help/account/provisioning-profiles/provisioning-profile-updates/)。若仍失败，保留底层错误，核对签名和授权 |
| `No Accounts`、`No profiles` | 检查正在走哪条签装路径。Windows 个人账号可在 Sideloadly 内授权，无需在 Mac 的 Xcode 登录 |
| 描述文件有权限，仍无法附加 | 对照主程序签名中的 `binary_get_task_allow` 与描述文件权限，再确认设备实际安装的 ID、构建号和可执行名 |
| `process attach` 慢或无行号 | 分别运行 `check` 和 `offline`。确认 `frameworks`、`source_map`、设备符号目录以及 dSYM 属于正确构建。最后一条命令若是 `process continue`，检查断点是否会再次执行 |

## 复现边界

本仓库的原生 Metal 样例已在 Windows 上验证编译、链接、生成 IPA、生成 dSYM 与离线断点。Metal 样例没有安装到已满额的手机。

大型 UE 项目分两路验证。已有个人开发版使用配套主程序和 dSYM，在 Windows 上验证了 18 个框架处理、签装后状态、USB 连接、同 PID 切回前台、游戏线程和渲染线程断点及分离。另一份使用已适配的 UBT 在 Windows 本地编译并链接。改动一个 C++ 文件后实测只执行编译、链接、写入目标元数据三个动作。为十个模块生成部分 dSYM，验证了函数及文件行断点。该新程序尚未完成真机签装，无法据此确认增量安装或新代码的运行结果。

离线回归使用 `python -m unittest discover -s tests`。测试用合成 Mach-O、临时目录和模拟设备，不需要签名证书或手机。
