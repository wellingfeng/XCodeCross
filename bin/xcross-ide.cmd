@echo off
setlocal
set "PYTHONUTF8=1"
for %%I in ("%~dp0..") do set "XCROSS_ROOT=%%~fI"
set "PATH=%XCROSS_ROOT%\bin;%XCROSS_ROOT%\runtime\python;%XCROSS_ROOT%\toolchain\llvm\bin;%XCROSS_ROOT%\toolchain\7zip;%PATH%"
set "PYTHONPATH=%XCROSS_ROOT%\toolchain\llvm\lib\site-packages;%PYTHONPATH%"
if exist "%XCROSS_ROOT%\runtime\python\python.exe" (
    "%XCROSS_ROOT%\runtime\python\python.exe" -X utf8 "%XCROSS_ROOT%\tools\xcross-ide\launch_ide.py" %*
) else (
    python -X utf8 "%XCROSS_ROOT%\tools\xcross-ide\launch_ide.py" %*
)
exit /b %ERRORLEVEL%
