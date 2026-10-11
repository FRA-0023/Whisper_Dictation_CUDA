@echo off
setlocal
echo ==============================================================
echo  Configurazione Avvio Automatico - Whisper Dictation Daemon
echo ==============================================================

set "TARGET_VBS=%~dp0Invisible_run_dictation.vbs"
set "SHORTCUT_PATH=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\WhisperDictation.lnk"

powershell -NoProfile -Command ^
  "$ws = New-Object -ComObject WScript.Shell; " ^
  "$s = $ws.CreateShortcut('%SHORTCUT_PATH%'); " ^
  "$s.TargetPath = 'wscript.exe'; " ^
  "$s.Arguments = '\"%TARGET_VBS%\"'; " ^
  "$s.WorkingDirectory = '%~dp0'; " ^
  "$s.WindowStyle = 7; " ^
  "$s.Save();"

if exist "%SHORTCUT_PATH%" (
    echo [OK] Collegamento creato con successo in:
    echo      %SHORTCUT_PATH%
    echo.
    echo Whisper Dictation si avviera' automaticamente ad ogni avvio di Windows.
) else (
    echo [ERRORE] Impossibile creare il collegamento in Startup.
)
echo ==============================================================
pause
