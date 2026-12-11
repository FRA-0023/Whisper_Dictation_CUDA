@echo off
setlocal
echo ==============================================================
echo  Enable Windows Autostart - Whisper Dictation Daemon
echo ==============================================================

set "TARGET_VBS=%~dp0Invisible_run_dictation.vbs"
set "WORK_DIR=%~dp0"
set "SHORTCUT_PATH=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\WhisperDictation.lnk"

powershell -NoProfile -Command ^
  "$ws = New-Object -ComObject WScript.Shell; " ^
  "$s = $ws.CreateShortcut($env:SHORTCUT_PATH); " ^
  "$s.TargetPath = 'wscript.exe'; " ^
  "$s.Arguments = '\"' + $env:TARGET_VBS + '\"'; " ^
  "$s.WorkingDirectory = $env:WORK_DIR; " ^
  "$s.WindowStyle = 7; " ^
  "$s.Save();"

if exist "%SHORTCUT_PATH%" (
    echo [OK] Startup shortcut created at:
    echo      %SHORTCUT_PATH%
    echo.
    echo Whisper Dictation will start automatically on Windows login.
) else (
    echo [ERROR] Failed to create Startup shortcut.
)
echo ==============================================================
pause
