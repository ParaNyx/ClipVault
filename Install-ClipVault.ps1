# One-click setup (double-click Install.bat, or right-click -> Run with PowerShell):
# checks/installs Python + ffmpeg via winget if missing, installs Pillow,
# creates the CLIPS library folders and the "Clip Vault" Desktop shortcut.
$ErrorActionPreference = "Continue"

function Test-Cmd($name) { return [bool](Get-Command $name -ErrorAction SilentlyContinue) }

function Refresh-PathFromRegistry {
    $env:Path = [System.Environment]::GetEnvironmentVariable("Path","Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path","User")
}

function Resolve-Python {
    # A shell opened before Python was installed never sees the new PATH
    # entry, so also try the py launcher and the standard install folders.
    # The Microsoft Store stub (%LOCALAPPDATA%\Microsoft\WindowsApps\python.exe)
    # is deliberately skipped - it is not a real interpreter.
    $found = Get-Command python -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($found -and $found.Source -notlike "*\WindowsApps\*") { return $found.Source }
    if (Test-Cmd py) { return (Get-Command py).Source }
    foreach ($candidate in @(
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python313\python.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"),
        (Join-Path $env:ProgramFiles "Python313\python.exe"),
        (Join-Path $env:ProgramFiles "Python312\python.exe")
    )) {
        if (Test-Path -LiteralPath $candidate) { return $candidate }
    }
    return $null
}

$pythonCmd = Resolve-Python
if (-not $pythonCmd) {
    Write-Output "Python not found - installing via winget..."
    winget install --id Python.Python.3.13 -e --accept-package-agreements --accept-source-agreements
    Refresh-PathFromRegistry
    $pythonCmd = Resolve-Python
    if (-not $pythonCmd) {
        Write-Warning "Python still not available after install. It may have installed to a custom location - install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH' during setup), open a fresh terminal, then re-run Install.bat."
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
# Pillow is needed by the sorter/indexer (pinned in requirements.txt).
# Always run pip so the pinned version is enforced even if an older
# Pillow happens to be importable already.
if ($pythonCmd) {
    Write-Output "Installing Python dependencies from requirements.txt..."
    & $pythonCmd -m pip install -r (Join-Path $PSScriptRoot "requirements.txt")
} else {
    Write-Warning "Skipping Pillow install - Python was not found (see warning above). Re-run Install.bat from a fresh terminal once Python is installed."
}

# OpenCode powers automatic Sort inbox sorting (everything else works without it)
# Desktop layouts: current flat (...ai.opencode.desktop\opencode-cli.exe), probe
# first; legacy nested (...resources\opencode-cli.exe) as fallback.
$ocExe = Join-Path $env:LOCALAPPDATA "Programs\ai.opencode.desktop\opencode-cli.exe"
if (-not (Test-Path -LiteralPath $ocExe)) {
    $ocExe = Join-Path $env:LOCALAPPDATA "Programs\ai.opencode.desktop\resources\opencode-cli.exe"
}
function Test-SorterModel($cmd) {
    # Keep preference list in sync with SORTER_MODEL_PREFERENCES in tools/serve_index.py
    $sorterModels = @("opencode/muse-ember-1.1-free", "opencode/deepseek-v4.1-flash-free", "opencode/subq-savant-1.4-free", "opencode/nemotron-3.5-super-vl-free", "opencode/minimax-m3-free", "opencode/mimo-v2.5-free", "opencode/qwen3.6-plus-free", "opencode/kimi-k2.5-free", "opencode/mimo-v2.6-flash-free", "opencode/hy4-flash-free")
    $available = @()
    try { $available = & $cmd models 2>$null | ForEach-Object { $_.Trim() } } catch {}
    return ($sorterModels | Where-Object { $_ -in $available } | Select-Object -First 1)
}
$ocCmd = if (Test-Cmd opencode) { (Get-Command opencode).Source } elseif (Test-Path -LiteralPath $ocExe) { $ocExe }
if (-not $ocCmd) {
    Write-Warning "OpenCode not found - installing the OpenCode CLI via winget (automatic Sort inbox sorting needs it)..."
    try { winget install -e --id Anomaly.OpenCode --accept-package-agreements --accept-source-agreements --disable-interactivity } catch {}
    $env:Path = [System.Environment]::GetEnvironmentVariable("Path","Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path","User")
    $ocCmd = if (Test-Cmd opencode) { (Get-Command opencode).Source } elseif (Test-Path -LiteralPath $ocExe) { $ocExe }
}
if ($ocCmd) {
    Write-Output "OpenCode found - checking for a vision-capable sorter model..."
    $found = Test-SorterModel $ocCmd
    if ($found) {
        Write-Output "Sorter model available: $found"
    } else {
        Write-Warning "OpenCode found, but none of ClipVault's preferred free vision models are in its catalog. Automatic sorting needs a model with image input + tool use (text-only models such as Big Pickle cannot sort clips). Open OpenCode and select a vision-capable model, or set CLIPVAULT_SORTER_MODEL to a provider/model you have configured. You may first need to sign in to OpenCode (free console account) or connect a provider there."
    }
} else {
    Write-Warning "OpenCode could not be installed automatically. Install the free OpenCode desktop app from https://opencode.ai, open it once to sign in (free console account) or configure a model provider, then re-run Install.bat. Browsing, manual Review approval, sharing and updates work without it."
}

# Fresh skeleton library database if this is a brand-new install
$libJson = Join-Path $project "library.json"
if (-not (Test-Path -LiteralPath $libJson)) {
    [System.IO.File]::WriteAllText($libJson, '{"version": 1, "clips": [], "playlists": [], "game_colors": {}, "game_order": []}', (New-Object System.Text.UTF8Encoding($false)))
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
