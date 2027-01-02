@echo off
setlocal EnableExtensions EnableDelayedExpansion

REM ============================================================================
REM XCodeCross IDE - Windows File & Bundle Association Installer (One-Click Open)
REM Registers Xcode project files, Apple source/shader files, Profiler/Instruments
REM trace & crash files, macOS folder bundles (.xcodeproj/.xcworkspace/.trace/
REM .gputrace/.xcresult/.xcassets/.dSYM), and xcross:// protocol under HKCU.
REM No Administrator UAC required; reversible via unregister-xcross-associations.bat
REM ============================================================================

if /I "%~1"=="/uninstall" goto :DO_UNINSTALL
if /I "%~1"=="--uninstall" goto :DO_UNINSTALL

set "SCRIPT_DIR=%~dp0"
for %%I in ("%SCRIPT_DIR%..") do set "XCROSS_ROOT=%%~fI"
set "IDE_CMD=%XCROSS_ROOT%\bin\xcross-ide.cmd"
set "IDE_ICO=%XCROSS_ROOT%\tools\xcross-ide\assets\xcross-ide.ico"
set "OPEN_CMD=\"%IDE_CMD%\" \"%%1\""

if not exist "%IDE_CMD%" (
    echo [ERROR] Missing launcher: %IDE_CMD%
    exit /b 1
)

echo.
echo ============================================================================
echo   XCodeCross IDE - Windows System File ^& Profiler Association Registration
echo   Root : %XCROSS_ROOT%
echo   Scope: Current User ^(HKCU\Software\Classes, no Admin required^)
echo ============================================================================
echo.

REM --- 1. Register ProgIDs ---
call :REG_PROGID "XCodeCross.Project"  "Xcode Project / Configuration (XCodeCross IDE)"
call :REG_PROGID "XCodeCross.Source"   "Apple Source / Metal Shader (XCodeCross IDE)"
call :REG_PROGID "XCodeCross.Profiler" "Apple Instruments / Profiler Trace (XCodeCross IDE)"
call :REG_PROGID "XCodeCross.Bundle"   "Apple Bundle Package (XCodeCross IDE)"

REM --- 2. Xcode Project, Workspace & Config File Extensions (Double-Click Open) ---
echo [1/5] Registering Xcode project ^& config file extensions...
for %%E in (.pbxproj .xcworkspacedata .xcscheme .xcconfig .storyboard .xib .entitlements .mobileprovision .xcfilelist .xcstrings .plist .ipa .metallib .xcross-proj) do (
    call :REG_EXT "%%E" "XCodeCross.Project"
)

REM --- 3. Apple Source & Metal Shader Extensions (Double-Click + OpenWith) ---
echo [2/5] Registering Apple source ^& Metal shader extensions...
for %%E in (.metal .m .mm .swift .modulemap) do (
    call :REG_EXT "%%E" "XCodeCross.Source"
)

REM --- 4. Profiler, Instruments, Trace & Crash File Extensions (Double-Click Open) ---
echo [3/5] Registering Profiler / Instruments / Crash extensions...
for %%E in (.ips .crash .wpaProfile .ktrace .speedscope .xcross-profile .perfetto .folded) do (
    call :REG_EXT "%%E" "XCodeCross.Profiler"
)

REM --- 5. macOS / Xcode Directory Bundles (Windows Explorer Context Menu + AppliesTo + File Fallback) ---
echo [4/5] Registering macOS / Xcode directory bundles (.xcodeproj, .xcworkspace, .trace, .gputrace, .xcresult, .xcassets, .dSYM)...
for %%E in (.xcodeproj .xcworkspace .xcassets .dSYM .trace .gputrace .xcresult .xcframework) do (
    call :REG_EXT "%%E" "XCodeCross.Bundle"
)

reg add "HKCU\Software\Classes\Directory\shell\XCodeCrossIDE" /ve /t REG_SZ /d "Open in XCodeCross IDE" /f >nul
reg add "HKCU\Software\Classes\Directory\shell\XCodeCrossIDE" /v "Icon" /t REG_SZ /d "%IDE_ICO%" /f >nul
reg add "HKCU\Software\Classes\Directory\shell\XCodeCrossIDE" /v "AppliesTo" /t REG_SZ /d "System.FileName:~=\".xcodeproj\" OR System.FileName:~=\".xcworkspace\" OR System.FileName:~=\".trace\" OR System.FileName:~=\".gputrace\" OR System.FileName:~=\".xcresult\" OR System.FileName:~=\".xcassets\" OR System.FileName:~=\".dSYM\" OR System.FileName:~=\".xcframework\" OR System.FileName:~=\".app\"" /f >nul
reg add "HKCU\Software\Classes\Directory\shell\XCodeCrossIDE\command" /ve /t REG_SZ /d "\"%IDE_CMD%\" \"%%1\"" /f >nul

REM Also register general Directory & Background menu for opening any folder/run dir (e.g. xcross-runs/)
reg add "HKCU\Software\Classes\Directory\shell\XCodeCrossIDEAny" /ve /t REG_SZ /d "Open Folder in XCodeCross IDE" /f >nul
reg add "HKCU\Software\Classes\Directory\shell\XCodeCrossIDEAny" /v "Icon" /t REG_SZ /d "%IDE_ICO%" /f >nul
reg add "HKCU\Software\Classes\Directory\shell\XCodeCrossIDEAny\command" /ve /t REG_SZ /d "\"%IDE_CMD%\" \"%%1\"" /f >nul

reg add "HKCU\Software\Classes\Directory\Background\shell\XCodeCrossIDE" /ve /t REG_SZ /d "Open Folder in XCodeCross IDE" /f >nul
reg add "HKCU\Software\Classes\Directory\Background\shell\XCodeCrossIDE" /v "Icon" /t REG_SZ /d "%IDE_ICO%" /f >nul
reg add "HKCU\Software\Classes\Directory\Background\shell\XCodeCrossIDE\command" /ve /t REG_SZ /d "\"%IDE_CMD%\" \"%%V\"" /f >nul

REM --- 6. Register xcross:// custom URI protocol + Windows App Path ---
echo [5/5] Registering xcross:// URL protocol and refreshing Windows Explorer shell cache...
reg add "HKCU\Software\Classes\xcross" /ve /t REG_SZ /d "URL:XCodeCross IDE Protocol" /f >nul
reg add "HKCU\Software\Classes\xcross" /v "URL Protocol" /t REG_SZ /d "" /f >nul
reg add "HKCU\Software\Classes\xcross\DefaultIcon" /ve /t REG_SZ /d "%IDE_ICO%,0" /f >nul
reg add "HKCU\Software\Classes\xcross\shell\open\command" /ve /t REG_SZ /d "\"%IDE_CMD%\" \"%%1\"" /f >nul

reg add "HKCU\Software\Classes\Applications\xcross-ide.cmd\shell\open\command" /ve /t REG_SZ /d "\"%IDE_CMD%\" \"%%1\"" /f >nul
reg add "HKCU\Software\Classes\Applications\xcross-ide.cmd\DefaultIcon" /ve /t REG_SZ /d "%IDE_ICO%,0" /f >nul

REM Notify Windows Shell immediately (no reboot required)
powershell -NoProfile -Command "Add-Type -Namespace Win32 -Name Shell -MemberDefinition '[DllImport(\"shell32.dll\")] public static extern void SHChangeNotify(int wEventId, int uFlags, IntPtr dwItem1, IntPtr dwItem2);'; [Win32.Shell]::SHChangeNotify(0x08000000, 0x0000, [IntPtr]::Zero, [IntPtr]::Zero)" >nul 2>&1

echo.
echo [OK] Registration complete!
echo   - Double-click .pbxproj / .xcscheme / .xcconfig / .metal / .m / .mm / .plist / .ips / .crash / .wpaProfile / .ktrace / .speedscope to open directly in XCodeCross IDE.
echo   - Right-click any .xcodeproj / .xcworkspace / .trace / .gputrace / .xcresult / .xcassets / .dSYM folder -^> "Open in XCodeCross IDE".
echo   - Or run: "%IDE_CMD%" ^<path^>
echo.
if /I not "%~1"=="/quiet" if /I not "%~1"=="--quiet" pause
exit /b 0

:REG_PROGID
set "PID=%~1"
set "DESC=%~2"
reg add "HKCU\Software\Classes\%PID%" /ve /t REG_SZ /d "%DESC%" /f >nul
reg add "HKCU\Software\Classes\%PID%\DefaultIcon" /ve /t REG_SZ /d "%IDE_ICO%,0" /f >nul
reg add "HKCU\Software\Classes\%PID%\shell\open" /ve /t REG_SZ /d "Open with XCodeCross IDE" /f >nul
reg add "HKCU\Software\Classes\%PID%\shell\open" /v "Icon" /t REG_SZ /d "%IDE_ICO%" /f >nul
reg add "HKCU\Software\Classes\%PID%\shell\open\command" /ve /t REG_SZ /d "\"%IDE_CMD%\" \"%%1\"" /f >nul
goto :eof

:REG_EXT
set "EXT=%~1"
set "PID=%~2"
reg add "HKCU\Software\Classes\%EXT%" /ve /t REG_SZ /d "%PID%" /f >nul
reg add "HKCU\Software\Classes\%EXT%\OpenWithProgids" /v "%PID%" /t REG_NONE /f >nul
goto :eof

:DO_UNINSTALL
call "%~dp0unregister-xcross-associations.bat" %2
exit /b %ERRORLEVEL%
