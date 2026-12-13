@echo off
title Clip Vault - Local Server
cd /d "%~dp0"
echo.
echo  Clip Vault is starting at http://127.0.0.1:8765/
echo  Keep this window open while you review clips. Ctrl+C to stop.
echo.
python "%~dp0tools\serve_index.py" --port 8765 --open
echo.
echo  Server stopped.
pause
