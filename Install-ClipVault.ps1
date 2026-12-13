# One-click setup (double-click Install.bat, or right-click -> Run with PowerShell):
# checks/installs Python + ffmpeg via winget if missing, installs Pillow,
# creates the CLIPS library folders and the "Clip Vault" Desktop shortcut.
$ErrorActionPreference = "Continue"

function Test-Cmd($name) { return [bool](Get-Command $name -ErrorAction SilentlyContinue) }

if (-not (Test-Cmd python)) {
    Write-Output "Python not found - installing via winget..."
    winget install --id Python.Python.3.13 -e --accept-package-agreements --accept-source-agreements
    if (-not (Test-Cmd python)) {
        Write-Warning "Python still not available in this shell. Install it from https://www.python.org/downloads/ then re-run Install.bat (a fresh shell usually picks it up)."
    }
}
if (-not (Test-Cmd ffmpeg)) {
    $capcut = Get-ChildItem "$env:LOCALAPPDATA\CapCut\Apps\*\ffmpeg.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $capcut) {
        Write-Output "ffmpeg not found - installing via winget (needed for posters, sorting frames and sharing)..."
        winget install --id Gyan.FFmpeg -e --accept-package-agreements --accept-source-agreements
        if (-not (Test-Cmd ffmpeg)) {
            Write-Warning "ffmpeg not on PATH yet - Clip Vault also looks inside CapCut's install. If posters/sharing fail, install ffmpeg from https://ffmpeg.org/download.html and re-run."
        }
    } else {
        Write-Output "ffmpeg found inside CapCut - good."
    }
}

$project = $PSScriptRoot
$target = Join-Path $project "Open-Clip-Vault.cmd"
$icon = Join-Path $project "assets\cv-logo.ico"

# Create the sibling media library folders if missing (override with CLIPVAULT_LIBRARY)
$libraryRoot = $env:CLIPVAULT_LIBRARY
if (-not $libraryRoot) { $libraryRoot = Join-Path (Split-Path $PSScriptRoot -Parent) "CLIPS" }
foreach ($sub in @("_inbox", "_review", "_trash")) {
    $p = Join-Path $libraryRoot $sub
    if (-not (Test-Path -LiteralPath $p)) {
        New-Item -ItemType Directory -Force -Path $p | Out-Null
        Write-Output "Created $p"
    }
}
# Pillow is needed by the sorter/indexer
if (Test-Cmd python) {
    try {
        python -c "import PIL" 2>$null
        if ($LASTEXITCODE -ne 0) { throw "missing" }
    } catch {
        Write-Output "Installing Pillow (python -m pip install Pillow)..."
        python -m pip install Pillow
    }
}

# OpenCode powers automatic Sort inbox sorting (everything else works without it)
$ocExe = Join-Path $env:LOCALAPPDATA "Programs\ai.opencode.desktop\resources\opencode-cli.exe"
if ((Test-Cmd opencode) -or (Test-Path -LiteralPath $ocExe)) {
    Write-Output "OpenCode found - automatic Sort inbox is available."
} else {
    Write-Warning "OpenCode not found - automatic Sort inbox sorting needs the free OpenCode desktop app (https://opencode.ai). Install it there, open it once to configure a model provider, then re-run Install.bat. Browsing, manual Review approval, sharing and updates work without it."
}

# Fresh skeleton library database if this is a brand-new install
$libJson = Join-Path $project "library.json"
if (-not (Test-Path -LiteralPath $libJson)) {
    '{"version": 1, "clips": [], "playlists": [], "game_colors": {}, "game_order": []}' |
        Set-Content -LiteralPath $libJson -Encoding UTF8
    Write-Output "Created empty library.json (your database - back this file up!)"
}

$desktops = @(
    [Environment]::GetFolderPath("Desktop"),
    (Join-Path $env:USERPROFILE "Desktop")
) | Select-Object -Unique

$ws = New-Object -ComObject WScript.Shell
foreach ($d in $desktops) {
    if (-not (Test-Path -LiteralPath $d)) {
        New-Item -ItemType Directory -Force -Path $d | Out-Null
    }
    $lnkPath = Join-Path $d "Clip Vault.lnk"
    $lnk = $ws.CreateShortcut($lnkPath)
    $lnk.TargetPath = $target
    $lnk.WorkingDirectory = $project
    if (Test-Path -LiteralPath $icon) {
        $lnk.IconLocation = "$icon,0"
    }
    $lnk.Description = "Open the Clip Vault website (local server: browse, review, sort inbox)"
    $lnk.Save()
    Write-Output "Shortcut created: $lnkPath"
}

Write-Output ""
Write-Output "Done. Double-click 'Clip Vault' on your Desktop to start."
Write-Output "Tip: point OBS recording path at <library>\_inbox (sibling CLIPS folder)."
