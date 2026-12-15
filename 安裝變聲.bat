@echo off
rem Double-click to install the voice changer (runs install_voice.ps1)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_voice.ps1" %*
pause
