# Builds a ClipVault release zip + SHA256SUMS.txt from the current tree,
# and optionally creates the GitHub release.
#
# Build only (default):
#   .\scripts\build-release.ps1
# Create the release (tag must be pushed by you or created here with -CreateTag):
#   .\scripts\build-release.ps1 -CreateRelease -NotesFile .\notes.md
# Replace an existing release/tag for the same version (destructive):
#   .\scripts\build-release.ps1 -CreateRelease -ReplaceExisting -NotesFile .\notes.md
#
# The zip is built from a clean staging copy of the repo files: generated
# artifacts (index.html, thumbs/, descriptions.csv, _update/, dist/) and the
# promo media under docs/ are excluded. It asserts the version inside the
# zip matches VERSION in tools/clip_common.py before writing SHA256SUMS.txt.
[CmdletBinding()]
param(
    [switch]$CreateRelease,
    [string]$NotesFile = "",
    [switch]$ReplaceExisting,
    [switch]$AllowDirty,
    [string]$Repo = "ParaNyx/ClipVault"
)
$ErrorActionPreference = "Stop"

$repoRoot = Split-Path $PSScriptRoot -Parent
Set-Location $repoRoot

$clipCommon = Get-Content (Join-Path $repoRoot "tools\clip_common.py") -Raw
if ($clipCommon -notmatch 'VERSION\s*=\s*"([^"]+)"') { throw "Could not read VERSION from tools/clip_common.py" }
$ver = $Matches[1]
$tag = "v$ver"
Write-Output "ClipVault version: $ver (tag $tag)"
Write-Output "Checking version consistency (changelog, bug template, SECURITY.md)..."
python -m unittest discover -s tests -p "test_version_consistency.py"
if ($LASTEXITCODE -ne 0) { throw "Version surfaces are out of sync with VERSION $ver - update README changelog / bug template / SECURITY.md, then re-run" }

$isGit = Test-Path (Join-Path $repoRoot ".git")
if ($isGit -and -not $AllowDirty) {
    $status = git status --porcelain
    if ($status) { throw "Working tree is dirty - commit or stash first (or pass -AllowDirty).`n$status" }
}

$dist = Join-Path $repoRoot "dist"
$stage = Join-Path $dist "stage-$ver"
$releaseDir = Join-Path $dist "release-$ver"
foreach ($d in @($stage, $releaseDir)) {
    if (Test-Path $d) { Remove-Item -Recurse -Force $d }
    New-Item -ItemType Directory -Force $d | Out-Null
}

# Stage tracked files only. Copying the live tree would also ship
# gitignored runtime state (sorter logs/runs, stray media) into the
# public zip -- git status cannot see those files, so they must be
# excluded by construction, not by a blocklist.
if (-not $isGit) { throw "Release builds must run in a git checkout (staging copies tracked files only) - clone the repo first" }
$tracked = git ls-files
if ($LASTEXITCODE -ne 0) { throw "git ls-files failed" }
foreach ($rel in $tracked) {
    $srcFile = Join-Path $repoRoot $rel
    if (-not (Test-Path $srcFile -PathType Leaf)) { continue }
    $dstFile = Join-Path $stage $rel
    New-Item -ItemType Directory -Force (Split-Path $dstFile -Parent) | Out-Null
    Copy-Item $srcFile $dstFile -Force
}
foreach ($bad in @("tools\runs", "tools\worker.log", "tools\last-sort.json", "_update", "thumbs", "index.html", "descriptions.csv")) {
    $badPath = Join-Path $stage $bad
    if (Test-Path $badPath) { Remove-Item -Recurse -Force $badPath }
}
foreach ($promo in @("docs\demo.gif", "docs\screenshots")) {
    $pp = Join-Path $stage $promo
    if (Test-Path $pp) { Remove-Item -Recurse -Force $pp }
}
Get-ChildItem $stage -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force

$zip = Join-Path $releaseDir "ClipVault-$tag.zip"
$items = Get-ChildItem $stage -Force
Compress-Archive -Path $items.FullName -DestinationPath $zip -Force

$size = (Get-Item $zip).Length
$entries = (tar -tf $zip | Measure-Object).Count
$verText = (tar -xOf $zip tools/clip_common.py | Out-String)
$expected = 'VERSION = "' + $ver + '"'
if ($size -lt 100000 -or $entries -lt 40 -or -not $verText.Contains($expected)) {
    throw "Zip assertion failed (bytes=$size entries=$entries) - refusing to continue"
}
$entryNames = tar -tf $zip
$forbidden = $entryNames | Where-Object { $_ -match '(^|/)worker\.log$|(^|/)tools/runs/|(^|/)last-sort\.json$|(^|/)descriptions\.csv$|(^|/)index\.html$|(^|/)library\.json\.bak-|\.(mp4|mov|mkv|avi|webm|m4v)$' }
if ($forbidden) { throw "Zip contains forbidden runtime/private entries: $($forbidden -join ', ')" }
$stageLib = Join-Path $stage "library.json"
if (Test-Path $stageLib) {
    $libObj = Get-Content $stageLib -Raw | ConvertFrom-Json
    if ($libObj.clips -and $libObj.clips.Count -gt 0) { throw "Staged library.json is not the empty starter (clips present) - refusing to ship it" }
}

$hash = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLower()
$sums = Join-Path $releaseDir "SHA256SUMS.txt"
[IO.File]::WriteAllText($sums, "$hash  ClipVault-$tag.zip`n", (New-Object Text.UTF8Encoding($false)))
Write-Output "Built $zip ($size bytes, $entries entries)"
Write-Output "SHA256: $hash"
Write-Output "Checksums: $sums"

if (-not $CreateRelease) {
    Write-Output "Build only. To publish: .\scripts\build-release.ps1 -CreateRelease -NotesFile <notes.md>"
    return
}

if (-not $NotesFile) { throw "-NotesFile is required with -CreateRelease" }
if (-not (Get-Command gh -ErrorAction SilentlyContinue)) { throw "gh (GitHub CLI) not found on PATH - needed to create the release" }

if ($ReplaceExisting) {
    Write-Warning "ReplaceExisting: deleting existing release and tag $tag on $Repo"
    gh release delete $tag --yes -R $Repo 2>$null
    gh api --method DELETE "repos/$Repo/git/refs/tags/$tag" 2>$null
    if ($isGit) { git tag -d $tag 2>$null }
}

$tagExists = $false
gh api "repos/$Repo/git/refs/tags/$tag" *> $null
if ($LASTEXITCODE -eq 0) { $tagExists = $true }
if (-not $tagExists) {
    if (-not $isGit) { throw "Tag $tag does not exist and this is not a git clone - create/push the tag first, then re-run" }
    Write-Output "Creating and pushing tag $tag from HEAD..."
    git tag $tag
    git push origin "refs/tags/$tag"
    if ($LASTEXITCODE -ne 0) { throw "git push of tag failed" }
}

gh release create $tag $zip $sums --title "ClipVault $tag" --notes-file $NotesFile -R $Repo
if ($LASTEXITCODE -ne 0) { throw "gh release create failed" }
Write-Output "Release created: https://github.com/$Repo/releases/tag/$tag"
Write-Output "Verify afterwards: gh release download $tag --dir <somewhere> and compare Get-FileHash against SHA256SUMS.txt"
