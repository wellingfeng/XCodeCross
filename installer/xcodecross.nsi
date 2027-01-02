Unicode True

!include "MUI2.nsh"
!include "FileFunc.nsh"
!include "LogicLib.nsh"

!ifndef VERSION
  !define VERSION "0.0.0"
!endif
!ifndef VI_VERSION
  !define VI_VERSION "0.0.0.0"
!endif
!ifndef ESTIMATED_KB
  !define ESTIMATED_KB 0
!endif
!ifndef HAS_SDK
  !define HAS_SDK 0
!endif
!ifndef PAYLOAD_DIR
  !define PAYLOAD_DIR "."
!endif
!ifndef OUT_FILE
  !define OUT_FILE "XCodeCross-setup.exe"
!endif
!ifndef ICON_FILE
  !define ICON_FILE "xcross-ide.ico"
!endif

Name "XCodeCross"
Caption "XCodeCross 安装程序"
OutFile "${OUT_FILE}"
InstallDir "$LOCALAPPDATA\Programs\XCodeCross"
InstallDirRegKey HKCU "Software\XCodeCross" "InstallDir"
RequestExecutionLevel user
SetOverwrite on
ShowInstDetails show
ShowUnInstDetails show
BrandingText "XCodeCross ${VERSION}"

VIProductVersion "${VI_VERSION}"
VIAddVersionKey "ProductName" "XCodeCross"
VIAddVersionKey "CompanyName" "XCodeCross"
VIAddVersionKey "FileDescription" "XCodeCross Windows Apple Cross-Compilation & IDE Toolkit"
VIAddVersionKey "FileVersion" "${VI_VERSION}"
VIAddVersionKey "ProductVersion" "${VERSION}"
VIAddVersionKey "LegalCopyright" "XCodeCross"

!define MUI_ICON "${ICON_FILE}"
!define MUI_UNICON "${ICON_FILE}"
!define MUI_ABORTWARNING
!define MUI_ABORTWARNING_TEXT "确定要取消 XCodeCross 安装吗？"

!define MUI_FINISHPAGE_RUN
!define MUI_FINISHPAGE_RUN_TEXT "启动 XCodeCross IDE"
!define MUI_FINISHPAGE_RUN_FUNCTION LaunchIDE

!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_COMPONENTS
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "SimpChinese"

!define STEP_LOG "$TEMP\xcross-install-steps.log"
!macro LogStep tag
  FileOpen $R8 "${STEP_LOG}" a
  FileSeek $R8 0 END
  FileWrite $R8 "${tag} rc=$0$\r$\n"
  FileClose $R8
!macroend

Function .onInit
  InitPluginsDir
  SetShellVarContext current
FunctionEnd

Function un.onInit
  InitPluginsDir
  SetShellVarContext current
FunctionEnd

Function LaunchIDE
  SetOutPath "$INSTDIR"
  ExecShell "open" "$INSTDIR\bin\xcross-ide.cmd"
FunctionEnd

Section "-Core" SecCore
  SetOutPath "$PLUGINSDIR\7z"
  SetCompress auto
  File "${PAYLOAD_DIR}\7zip\7z.exe"
  File "${PAYLOAD_DIR}\7zip\7z.dll"

  SetOutPath "$PLUGINSDIR\payload"
  SetCompress off
  File "${PAYLOAD_DIR}\core-payload.7z"
  SetCompress auto

  DetailPrint "正在解压 XCodeCross 核心文件与工具链..."
  nsExec::ExecToLog '"$PLUGINSDIR\7z\7z.exe" x -y -bsp0 -bso0 -o"$INSTDIR" "$PLUGINSDIR\payload\core-payload.7z"'
  Pop $0
  !insertmacro LogStep "core-7z-extract"
  ${If} $0 != 0
    MessageBox MB_ICONSTOP|MB_OK "核心文件解压失败（7z 退出码：$0），安装已中止。" /SD IDOK
    Abort
  ${EndIf}

  CreateDirectory "$INSTDIR\profiles"
  WriteRegStr HKCU "Software\XCodeCross" "InstallDir" "$INSTDIR"

  DetailPrint "正在配置当前用户 PATH..."
  nsExec::ExecToLog '"$INSTDIR\runtime\python\python.exe" -u -X utf8 "$INSTDIR\installer\post_install.py" --root "$INSTDIR" --configure-env'
  Pop $0
  !insertmacro LogStep "core-configure-env"
  ${If} $0 != 0
    MessageBox MB_ICONSTOP|MB_OK "PATH 环境变量配置失败（退出码：$0），安装已中止。" /SD IDOK
    Abort
  ${EndIf}

  WriteUninstaller "$INSTDIR\uninstall.exe"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\XCodeCross" "DisplayName" "XCodeCross"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\XCodeCross" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\XCodeCross" "Publisher" "XCodeCross"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\XCodeCross" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\XCodeCross" "DisplayIcon" "$INSTDIR\tools\xcross-ide\assets\xcross-ide.ico"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\XCodeCross" "UninstallString" '"$INSTDIR\uninstall.exe"'
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\XCodeCross" "QuietUninstallString" '"$INSTDIR\uninstall.exe" /S'
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\XCodeCross" "NoModify" 1
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\XCodeCross" "NoRepair" 1
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\XCodeCross" "EstimatedSize" ${ESTIMATED_KB}
SectionEnd

!if ${HAS_SDK} == 1
Section "Apple SDK 与 Xcode Profile（推荐）" SecSdk
  DetailPrint "正在释放 Apple SDK 与 compiler-rt 压缩包..."
  SetOutPath "$PLUGINSDIR\sdk"
  SetCompress off
  File "${PAYLOAD_DIR}\sdk\iPhoneOS.sdk.tar.gz"
  File "${PAYLOAD_DIR}\sdk\iPhoneSimulator.sdk.tar.gz"
  File "${PAYLOAD_DIR}\sdk\MacOSX.sdk.tar.gz"
  File "${PAYLOAD_DIR}\sdk\darwin-compiler-rt.tar.gz"
  File "${PAYLOAD_DIR}\sdk\profile.json"
  File "${PAYLOAD_DIR}\sdk\sdk-bundle.json"
  SetCompress auto

  DetailPrint "正在物化 Apple SDK（NTFS 硬链接/Junction）并校验..."
  nsExec::ExecToLog '"$INSTDIR\runtime\python\python.exe" -u -X utf8 "$INSTDIR\installer\post_install.py" --root "$INSTDIR" --materialize-sdks --sdk-dir "$PLUGINSDIR\sdk"'
  Pop $0
  !insertmacro LogStep "sdk-materialize"
  ${If} $0 != 0
    MessageBox MB_ICONSTOP|MB_OK "Apple SDK 物化或校验失败（退出码：$0）。可取消安装或重试。" /SD IDOK
    Abort
  ${EndIf}
SectionEnd
!endif

Section "注册文件关联与右键菜单（Register-XCodeCross.bat）" SecAssoc
  DetailPrint "正在执行 Register-XCodeCross.bat 自动注册文件关联、右键菜单与 xcross:// 协议..."
  nsExec::ExecToLog '"$SYSDIR\cmd.exe" /c ""$INSTDIR\Register-XCodeCross.bat" /quiet"'
  Pop $0
  !insertmacro LogStep "register-assoc"
  ${If} $0 != 0
    MessageBox MB_ICONSTOP|MB_OK "Register-XCodeCross.bat 执行失败（退出码：$0）。" /SD IDOK
    Abort
  ${EndIf}
SectionEnd

Section "创建桌面与开始菜单快捷方式" SecShortcuts
  StrCpy $0 0
  !insertmacro LogStep "enter-shortcuts"
  SetOutPath "$INSTDIR"
  CreateDirectory "$SMPROGRAMS\XCodeCross"
  CreateShortcut "$DESKTOP\XCodeCross IDE.lnk" "$INSTDIR\bin\xcross-ide.cmd" "" "$INSTDIR\tools\xcross-ide\assets\xcross-ide.ico" 0
  CreateShortcut "$SMPROGRAMS\XCodeCross\XCodeCross IDE.lnk" "$INSTDIR\bin\xcross-ide.cmd" "" "$INSTDIR\tools\xcross-ide\assets\xcross-ide.ico" 0
  CreateShortcut "$SMPROGRAMS\XCodeCross\XCodeCross 命令行终端.lnk" "$INSTDIR\bin\xcross-shell.cmd" "" "$INSTDIR\tools\xcross-ide\assets\xcross-ide.ico" 0
  CreateShortcut "$SMPROGRAMS\XCodeCross\卸载 XCodeCross.lnk" "$INSTDIR\uninstall.exe" "" "$INSTDIR\tools\xcross-ide\assets\xcross-ide.ico" 0
SectionEnd

Section /o "为 AI Agent 挂载 XCodeCross Skills（可选）" SecSkills
  DetailPrint "正在挂载 XCodeCross Skills 到当前用户的 AI Agent 目录..."
  nsExec::ExecToLog '"$INSTDIR\runtime\python\python.exe" -u -X utf8 "$INSTDIR\scripts\install_skills.py" install --json'
  Pop $0
  !insertmacro LogStep "skills-install"
  ${If} $0 != 0
    MessageBox MB_ICONEXCLAMATION|MB_OK "部分 Skills 挂载未完成（可能存在同名目录冲突），不影响 XCodeCross 主程序使用。退出码：$0" /SD IDOK
  ${EndIf}
SectionEnd

!insertmacro MUI_FUNCTION_DESCRIPTION_BEGIN
!if ${HAS_SDK} == 1
!insertmacro MUI_DESCRIPTION_TEXT ${SecSdk} "从安装包物化 iPhoneOS / iPhoneSimulator / MacOSX SDK 与 darwin compiler-rt，并建立激活的 Xcode Profile。"
!endif
!insertmacro MUI_DESCRIPTION_TEXT ${SecAssoc} "自动执行 Register-XCodeCross.bat，注册 Xcode 工程、源码、Profiler 文件关联、资源管理器右键菜单与 xcross:// 协议。"
!insertmacro MUI_DESCRIPTION_TEXT ${SecShortcuts} "在桌面与开始菜单创建 XCodeCross IDE、命令行终端和卸载入口。"
!insertmacro MUI_DESCRIPTION_TEXT ${SecSkills} "通过 NTFS Junction 将 .agents/skills 下的 XCodeCross 技能挂载到已安装的 AI Agent 目录。"
!insertmacro MUI_FUNCTION_DESCRIPTION_END

Section "Uninstall"
  SetShellVarContext current

  DetailPrint "正在停止本安装目录下的后台进程..."
  nsExec::ExecToLog '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "$INSTDIR\installer\stop_installed_procs.ps1" -Root "$INSTDIR"'
  Pop $0

  DetailPrint "正在注销文件关联、右键菜单与 xcross:// 协议..."
  nsExec::ExecToLog '"$SYSDIR\cmd.exe" /c ""$INSTDIR\Register-XCodeCross.bat" /uninstall /quiet"'
  Pop $0
  nsExec::ExecToLog '"$SYSDIR\cmd.exe" /c ""$INSTDIR\scripts\unregister-xcross-associations.bat" /quiet"'
  Pop $0

  DetailPrint "正在清理用户 PATH 与已挂载的 Skills..."
  nsExec::ExecToLog '"$INSTDIR\runtime\python\python.exe" -u -X utf8 "$INSTDIR\installer\post_install.py" --root "$INSTDIR" --uninstall'
  Pop $0

  StrCpy $R2 1
  ${un.GetParameters} $R0
  ${un.GetOptions} $R0 "/KEEP-SDKS" $R1
  IfErrors keep_check_prompt
  StrCpy $R2 0
  Goto keep_done

keep_check_prompt:
  IfSilent keep_done
  MessageBox MB_YESNO|MB_ICONQUESTION "是否同时删除已安装的 Apple SDK 与 Xcode Profile？$\r$\n$\r$\n选择“否”可保留 SDK 供后续版本安装使用（支持 /KEEP-SDKS 参数）。" /SD IDYES IDNO keep_sdks
  Goto keep_done
keep_sdks:
  StrCpy $R2 0
keep_done:

  RMDir /r "$INSTDIR\bin"
  RMDir /r "$INSTDIR\runtime"
  RMDir /r "$INSTDIR\toolchain"
  RMDir /r "$INSTDIR\tools"
  RMDir /r "$INSTDIR\scripts"
  RMDir /r "$INSTDIR\rules"
  RMDir /r "$INSTDIR\templates"
  RMDir /r "$INSTDIR\examples"
  RMDir /r "$INSTDIR\docs"
  RMDir /r "$INSTDIR\adapters"
  RMDir /r "$INSTDIR\ue5-patch"
  RMDir /r "$INSTDIR\.agents"
  RMDir /r "$INSTDIR\installer"
  RMDir /r "$INSTDIR\.ultragamestudio\logs"
  RMDir /r "$INSTDIR\.ultragamestudio\temp"
  RMDir "$INSTDIR\.ultragamestudio"
  Delete "$INSTDIR\Register-XCodeCross.bat"
  Delete "$INSTDIR\README.md"

  ${If} $R2 == 1
    RMDir /r "$INSTDIR\sdks"
    RMDir /r "$INSTDIR\profiles"
  ${EndIf}

  Delete "$INSTDIR\uninstall.exe"
  RMDir "$INSTDIR"

  RMDir /r "$SMPROGRAMS\XCodeCross"
  Delete "$DESKTOP\XCodeCross IDE.lnk"

  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\XCodeCross"
  DeleteRegKey HKCU "Software\XCodeCross"
SectionEnd
