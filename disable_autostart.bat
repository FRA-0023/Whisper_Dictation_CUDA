@echo off
setlocal
echo ==============================================================
echo  Disable Windows Autostart - Whisper Dictation Daemon
echo ==============================================================

set "SHORTCUT_PATH=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\WhisperDictation.lnk"

if exist "%SHORTCUT_PATH%" (
    del /f /q "%SHORTCUT_PATH%"
    echo [OK] Startup shortcut removed from:
    echo      %SHORTCUT_PATH%
    echo.
    echo Whisper Dictation will no longer start automatically on login.
) else (
    echo [INFO] No autostart shortcut found in Startup.
)
echo ==============================================================
pause
