@echo off
title Clip Vault - Local Server
cd /d "%~dp0"
set "PYTHON="
for %%D in ("%LOCALAPPDATA%\Programs\Python\Python313" "%ProgramFiles%\Python313" "%LOCALAPPDATA%\Programs\Python\Python312" "%ProgramFiles%\Python312") do if not defined PYTHON if exist "%%~D\python.exe" set "PYTHON=%%~D\python.exe"
if not defined PYTHON where py >nul 2>&1 && set "PYTHON=py"
if not defined PYTHON where python >nul 2>&1 && set "PYTHON=python"
if not defined PYTHON (
    echo.
    echo  Python was not found. Run Install.bat from a fresh terminal first,
    echo  or install Python from https://www.python.org/downloads/ and tick
    echo  'Add python.exe to PATH' during setup, then try again.
    echo.
    pause
    exit /b 1
)
echo.
echo  Clip Vault is starting at http://127.0.0.1:8765/
echo  Keep this window open while you review clips. Ctrl+C to stop.
echo.
"%PYTHON%" "%~dp0tools\serve_index.py" --port 8765 --open
echo.
echo  Server stopped.
pause
