@echo off
cd /d "%~dp0"
title Whisper Dictation Daemon
echo ======================================================
echo  Avvio Whisper Dictation Daemon (Push-to-Talk)
echo ======================================================
.\.venv\Scripts\python.exe whisper_dictation.py
pause
