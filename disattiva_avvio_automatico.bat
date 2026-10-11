@echo off
setlocal
echo ==============================================================
echo  Rimozione Avvio Automatico - Whisper Dictation Daemon
echo ==============================================================

set "SHORTCUT_PATH=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\WhisperDictation.lnk"

if exist "%SHORTCUT_PATH%" (
    del /f /q "%SHORTCUT_PATH%"
    echo [OK] Collegamento rimosso da:
    echo      %SHORTCUT_PATH%
    echo.
    echo Whisper Dictation non si avviera' piu' automaticamente all'avvio.
) else (
    echo [INFO] Nessun avvio automatico trovato in Startup.
)
echo ==============================================================
pause
