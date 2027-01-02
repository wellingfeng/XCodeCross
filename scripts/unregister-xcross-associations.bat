@echo off
setlocal EnableExtensions

echo [XCodeCross IDE] Unregistering Windows HKCU file and bundle associations...

for %%P in (XCodeCross.Project XCodeCross.Source XCodeCross.Profiler XCodeCross.Bundle xcross Applications\xcross-ide.cmd) do (
    reg delete "HKCU\Software\Classes\%%P" /f >nul 2>&1
)

for %%E in (.pbxproj .xcworkspacedata .xcscheme .xcconfig .storyboard .xib .entitlements .mobileprovision .xcfilelist .xcstrings .plist .ipa .metallib .xcross-proj .metal .m .mm .swift .modulemap .ips .crash .wpaProfile .ktrace .speedscope .xcross-profile .perfetto .folded .xcodeproj .xcworkspace .xcassets .dSYM .trace .gputrace .xcresult .xcframework) do (
    reg delete "HKCU\Software\Classes\%%E\OpenWithProgids" /v "XCodeCross.Project" /f >nul 2>&1
    reg delete "HKCU\Software\Classes\%%E\OpenWithProgids" /v "XCodeCross.Source" /f >nul 2>&1
    reg delete "HKCU\Software\Classes\%%E\OpenWithProgids" /v "XCodeCross.Profiler" /f >nul 2>&1
    reg delete "HKCU\Software\Classes\%%E\OpenWithProgids" /v "XCodeCross.Bundle" /f >nul 2>&1
    for /f "tokens=3" %%V in ('reg query "HKCU\Software\Classes\%%E" /ve 2^>nul ^| findstr /I "XCodeCross."') do (
        reg delete "HKCU\Software\Classes\%%E" /ve /f >nul 2>&1
    )
)

reg delete "HKCU\Software\Classes\Directory\shell\XCodeCrossIDE" /f >nul 2>&1
reg delete "HKCU\Software\Classes\Directory\shell\XCodeCrossIDEAny" /f >nul 2>&1
reg delete "HKCU\Software\Classes\Directory\Background\shell\XCodeCrossIDE" /f >nul 2>&1

powershell -NoProfile -Command "Add-Type -Namespace Win32 -Name Shell -MemberDefinition '[DllImport(\"shell32.dll\")] public static extern void SHChangeNotify(int wEventId, int uFlags, IntPtr dwItem1, IntPtr dwItem2);'; [Win32.Shell]::SHChangeNotify(0x08000000, 0x0000, [IntPtr]::Zero, [IntPtr]::Zero)" >nul 2>&1

echo [OK] XCodeCross IDE associations removed.
if /I not "%~1"=="/quiet" if /I not "%~1"=="--quiet" pause
exit /b 0
