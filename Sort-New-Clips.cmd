@echo off
title Clip Vault - Sort New Clips (fallback launcher)
setlocal
cd /d "%~dp0"
if defined CLIPVAULT_LIBRARY (set "LIBRARY=%CLIPVAULT_LIBRARY%") else (set "LIBRARY=%~dp0..\CLIPS")
if not exist "%LIBRARY%\_inbox" mkdir "%LIBRARY%\_inbox"
set "FOUND="
for %%F in ("%LIBRARY%\_inbox\*.mkv" "%LIBRARY%\_inbox\*.mp4" "%LIBRARY%\_inbox\*.mov" "%LIBRARY%\_inbox\*.avi" "%LIBRARY%\_inbox\*.webm" "%LIBRARY%\_inbox\*.m4v") do if exist "%%F" set "FOUND=1"
if not defined FOUND (
  echo.
  echo  Inbox is empty - nothing to sort.
  echo  Record with OBS straight into %LIBRARY%\_inbox , then run this again.
  echo  Tip: the Clip Vault website has a Sort inbox button if the server is running.
  echo.
  pause
  exit /b 0
)
echo.
echo  Sorting new clips - caged OpenCode worker starting...
echo.
rem The worker is spawned by tools\sort_once.py, which writes + preflight-
rem verifies the permission cage in a dedicated worker dir and runs the
rem worker from there. This launcher never spawns the worker directly.
set "CLIPVAULT_LIBRARY=%LIBRARY%"
python "%~dp0tools\sort_once.py"
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" echo  Sorter did not finish cleanly (exit %RC%). See the message above.
echo  Done.
echo.
pause
exit /b %RC%
