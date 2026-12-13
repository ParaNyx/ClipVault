@echo off
title Clip Vault - One-click Setup
cd /d "%~dp0"
echo.
echo  Clip Vault setup: checking Python, ffmpeg and Pillow, creating your
echo  CLIPS library folders and the Desktop shortcut...
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0Install-ClipVault.ps1"
echo.
pause
