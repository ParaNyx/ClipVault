@echo off
title Clip Vault - Sort New Clips (fallback launcher)
setlocal
cd /d "%~dp0"
set "OCEXE=%LOCALAPPDATA%\Programs\ai.opencode.desktop\resources\opencode-cli.exe"
if not exist "%OCEXE%" set "OCEXE=opencode"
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
echo  Sorting new clips - OpenCode worker starting...
echo.
if not defined CLIPVAULT_SORTER_MODEL set "CLIPVAULT_SORTER_MODEL=opencode/muse-ember-1.1-free"
if "%CLIPVAULT_SORTER_MODEL%"=="default" goto :defaultmodel
echo Using sorter model %CLIPVAULT_SORTER_MODEL% ...
"%OCEXE%" run --model "%CLIPVAULT_SORTER_MODEL%" --auto --title "Clip Sorter Worker" "Process new clips in %LIBRARY%\_inbox by following %~dp0tools\WORKER.md exactly. Report a short summary when done."
if not errorlevel 1 goto :done
echo.
echo  Pinned sorter model failed - retrying with your OpenCode default model...
:defaultmodel
"%OCEXE%" run --standalone --auto --title "Clip Sorter Worker" "Process new clips in %LIBRARY%\_inbox by following %~dp0tools\WORKER.md exactly. Report a short summary when done."
:done
echo.
echo  Done.
echo.
pause
