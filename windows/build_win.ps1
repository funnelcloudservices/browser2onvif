<#
.SYNOPSIS
  Build Browser2ONVIF for Windows 10/11: PyInstaller app folder + Inno Setup installer + SHA-256.

.DESCRIPTION
  Output:
    dist\Browser2ONVIF\Browser2ONVIF.exe                      (the app folder, with build_info.json)
    dist\Browser2ONVIF-<ver>[-beta|-alpha]-Windows-Setup.exe   (the installer)
    dist\Browser2ONVIF-<ver>[-beta|-alpha]-Windows-Setup.exe.sha256

  Beta builds expire after 60 days and alpha builds after 30 (release builds never expire), exactly like
  build_app.sh / build_dmg.sh on macOS. The stamp lives in build_info.json next to Browser2ONVIF.exe.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File windows\build_win.ps1
  powershell -ExecutionPolicy Bypass -File windows\build_win.ps1 -Channel beta
  powershell -ExecutionPolicy Bypass -File windows\build_win.ps1 --Channel alpha --ExpiresDays 14 --Version 2.1.0
#>
[CmdletBinding()]
param(
  [ValidateSet("release", "beta", "alpha")][string]$Channel = "release",
  [string]$ExpiresDays = "",
  [string]$Version = "",
  [string]$FfmpegPath = "",
  # Pinned LGPL build (FFmpeg n8.1.4, win64, static, no libx264 / GPL / nonfree parts) from the FFmpeg-Builds autobuild
  # of 2026-12-12, with the SHA-256 that GitHub reports for that release asset. To move to a newer build:
  #   gh api repos/BtbN/FFmpeg-Builds/releases/tags/<autobuild-tag> --jq '.assets[] | select(.name | test("win64-lgpl-[0-9.]+zip$")) | [.name, .digest]'
  # then update both values below (download the zip once and compare its SHA-256 yourself).
  [string]$FfmpegUrl = "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/autobuild-2026-12-12-12-49/ffmpeg-n8.1.4-18-g22b33bc196-win64-lgpl-8.1.zip",
  [string]$FfmpegSha256 = "8b43d6bc05e0a33522d25bcb85c8ac850a4d488e129160f4db833c260fe99066",
  [switch]$SkipInstaller,
  [switch]$SkipTests,
  [Parameter(ValueFromRemainingArguments = $true)][string[]]$Rest = @()
)
$ErrorActionPreference = "Stop"

# Also accept GNU-style flags (--Channel beta, --expires-days 14, --version 2.1.0) like build_dmg.sh.
for ($i = 0; $i -lt $Rest.Count; $i++) {
  $flag = $Rest[$i].ToLowerInvariant()
  $value = if ($i + 1 -lt $Rest.Count) { $Rest[$i + 1] } else { "" }
  switch -Regex ($flag) {
    '^--channel$'         { $Channel = $value; $i++ }
    '^--expires-?days$'   { $ExpiresDays = $value; $i++ }
    '^--version$'         { $Version = $value; $i++ }
    '^--ffmpeg-?path$'    { $FfmpegPath = $value; $i++ }
    '^--ffmpeg-?sha256$'  { $FfmpegSha256 = $value; $i++ }
    '^--skip-?installer$' { $SkipInstaller = $true }
    '^--skip-?tests$'     { $SkipTests = $true }
    default { throw "build_win.ps1: unknown option $($Rest[$i])" }
  }
}

function Die($message) { Write-Error "build_win.ps1: $message"; exit 1 }

$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
$Channel = $Channel.ToLowerInvariant()
if ($Channel -notin @("release", "beta", "alpha")) { Die "--Channel must be release, beta or alpha (got: $Channel)" }

# ---- build channel (same rules as build_app.sh) ----
if ($ExpiresDays -ne "") {
  if ($ExpiresDays -notmatch '^[0-9]{1,4}$' -or [int]$ExpiresDays -gt 3650) { Die "--ExpiresDays must be a whole number of days, 0 to 3650 (got: $ExpiresDays)" }
  $Days = [int]$ExpiresDays
} else {
  $Days = switch ($Channel) { "beta" { 60 } "alpha" { 30 } default { 0 } }
}
if ($Version -eq "") {
  $match = Select-String -Path (Join-Path $Root "updater.py") -Pattern '^APP_VERSION = "([^"]+)"' | Select-Object -First 1
  $Version = if ($match) { $match.Matches[0].Groups[1].Value } else { "1.0.0" }
}
$Version = $Version.TrimStart("v", "V")
if ($Version -notmatch '^[0-9]+(\.[0-9]+){0,2}(-[0-9A-Za-z.-]+)?$') { Die "--Version is not a version number: $Version" }

$epoch = if ($env:SOURCE_DATE_EPOCH) { [int64]$env:SOURCE_DATE_EPOCH } else { [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() }
$buildDate = [DateTimeOffset]::FromUnixTimeSeconds($epoch).UtcDateTime.ToString("yyyy-MM-ddTHH:mm:ssZ")
$expiresAt = $null
if ($Days -gt 0) { $expiresAt = [DateTimeOffset]::FromUnixTimeSeconds($epoch + $Days * 86400).UtcDateTime.ToString("yyyy-MM-ddTHH:mm:ssZ") }
$suffix = if ($Channel -eq "release") { "" } else { "-$Channel" }
$SetupName = "Browser2ONVIF-$Version$suffix-Windows-Setup"
Write-Host "==> Browser2ONVIF $Version ($Channel, expires: $(if ($expiresAt) { $expiresAt } else { 'never' }))"

# ---- tools ----
if (-not (Get-Command python -ErrorAction SilentlyContinue)) { Die "Python 3.10+ is required (winget install Python.Python.3.12)" }
& python -m pip install --quiet --upgrade pyinstaller pillow pyyaml
if ($LASTEXITCODE -ne 0) { Die "pip install pyinstaller pillow pyyaml failed" }

if (-not $SkipTests) {
  Write-Host "==> Windows port tests"
  & python tests\test_windows_port.py
  if ($LASTEXITCODE -ne 0) { Die "tests\test_windows_port.py failed" }
}

# ---- icon ----
& python scripts\generate_win_icon.py
if ($LASTEXITCODE -ne 0) { Die "could not generate assets\AppIcon.ico" }

# ---- ffmpeg.exe (LGPL build, pinned + SHA-256 verified) ----
New-Item -ItemType Directory -Force -Path (Join-Path $Root "vendor") | Out-Null
$Ffmpeg = Join-Path $Root "vendor\ffmpeg.exe"
$FfmpegLicense = Join-Path $Root "vendor\FFMPEG-LICENSE.txt"
if ($FfmpegPath -ne "") { Copy-Item $FfmpegPath $Ffmpeg -Force }
if (-not (Test-Path $Ffmpeg)) {
  Write-Host "==> Downloading ffmpeg ($FfmpegUrl)"
  $zip = Join-Path $env:TEMP "b2o-ffmpeg.zip"
  $unz = Join-Path $env:TEMP "b2o-ffmpeg"
  if (Test-Path $zip) { Remove-Item $zip -Force }
  Invoke-WebRequest -Uri $FfmpegUrl -OutFile $zip -UseBasicParsing
  $actual = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLowerInvariant()
  if ($actual -ne $FfmpegSha256.ToLowerInvariant()) {
    Remove-Item $zip -Force
    Die "ffmpeg download SHA-256 mismatch (expected $FfmpegSha256, got $actual); refusing to bundle it"
  }
  Write-Host "    SHA-256 verified: $actual"
  if (Test-Path $unz) { Remove-Item $unz -Recurse -Force }
  Expand-Archive $zip -DestinationPath $unz
  $found = Get-ChildItem $unz -Recurse -Filter ffmpeg.exe | Select-Object -First 1
  if (-not $found) { Die "ffmpeg.exe not found in $FfmpegUrl" }
  Copy-Item $found.FullName $Ffmpeg -Force
  $lic = Get-ChildItem $unz -Recurse -Filter LICENSE.txt | Select-Object -First 1
  if ($lic) { Copy-Item $lic.FullName $FfmpegLicense -Force }
}
# Whatever ffmpeg.exe ends up here (download, cache or -FfmpegPath) must be an LGPL build: no GPL / nonfree parts.
$ffInfo = & $Ffmpeg -hide_banner -version 2>$null | Out-String
if ($ffInfo -match '--enable-gpl|--enable-nonfree') {
  if ($env:B2O_ALLOW_UNVERIFIED_FFMPEG -eq "1") { Write-Warning "ffmpeg is a GPL/nonfree build (B2O_ALLOW_UNVERIFIED_FFMPEG=1): do not distribute this installer." }
  else { Die "vendor\ffmpeg.exe is a GPL/nonfree build; use the pinned LGPL build (delete vendor\ffmpeg.exe and re-run)" }
}
$encoders = & $Ffmpeg -hide_banner -encoders 2>$null | Out-String
foreach ($enc in @("h264_nvenc", "h264_qsv", "h264_amf", "libopenh264", "libx264")) {
  Write-Host ("    ffmpeg {0}: {1}" -f $enc, $(if ($encoders -match " $enc ") { "yes" } else { "no" }))
}
if ($encoders -notmatch " libx264 " -and $encoders -notmatch " libopenh264 ") { Die "ffmpeg has no software H.264 encoder (libopenh264 expected in the LGPL build)" }
if ($encoders -notmatch " h264_nvenc " -or $encoders -notmatch " h264_qsv " -or $encoders -notmatch " h264_amf ") { Die "ffmpeg is missing a GPU H.264 encoder (h264_nvenc, h264_qsv and h264_amf are expected)" }

# ---- build_info.json (Windows counterpart of the Info.plist stamp) ----
$info = [ordered]@{ version = $Version; channel = $Channel; build_date = $buildDate; expires_at = $expiresAt }
$infoPath = Join-Path $Root "build_info.json"
[System.IO.File]::WriteAllText($infoPath, ($info | ConvertTo-Json), (New-Object System.Text.UTF8Encoding($false)))

# ---- PyInstaller (one folder, windowed) ----
Write-Host "==> PyInstaller"
$dist = Join-Path $Root "dist"
$work = Join-Path $Root "build\pyinstaller"
if (Test-Path (Join-Path $dist "Browser2ONVIF")) { Remove-Item (Join-Path $dist "Browser2ONVIF") -Recurse -Force }
$hidden = @("app_core","alerts","crop","page_actions","config_backup","alias_watchdog","auto_refresh","build_expiry","camera","cdp","diagnostics","discovery","netutil","nvr_integrations","onvif_credentials",
            "onvif_server","overlays","audio","platform_compat","platform_win","process_guard","rtsp_server","ui_server","unifi","updater","PIL.Image","PIL.ImageDraw","PIL.ImageFont")
$pyiArgs = @("--noconfirm", "--clean", "--windowed", "--name", "Browser2ONVIF", "--icon", "$Root\assets\AppIcon.ico",
             "--distpath", $dist, "--workpath", $work, "--specpath", $work, "--paths", $Root,
             "--add-data", "$Root\ui;ui", "--add-data", "$Root\assets\AppIcon.png;assets",
             "--add-data", "$infoPath;.", "--add-binary", "$Ffmpeg;vendor",
             "--add-data", "$Root\THIRD_PARTY_NOTICES.md;licenses", "--add-data", "$Root\LICENSE;licenses")
if (Test-Path $FfmpegLicense) { $pyiArgs += @("--add-data", "$FfmpegLicense;licenses") }
foreach ($h in $hidden) { $pyiArgs += @("--hidden-import", $h) }
& python -m PyInstaller @pyiArgs windows\launcher.py
if ($LASTEXITCODE -ne 0) { Die "PyInstaller failed" }
$AppDir = Join-Path $dist "Browser2ONVIF"
Copy-Item $infoPath (Join-Path $AppDir "build_info.json") -Force
if (-not (Test-Path (Join-Path $AppDir "Browser2ONVIF.exe"))) { Die "PyInstaller did not produce Browser2ONVIF.exe" }

if ($SkipInstaller) { Write-Host "==> Skipping the installer ($AppDir)"; exit 0 }

# ---- Inno Setup ----
$pf86 = [Environment]::GetFolderPath("ProgramFilesX86")
$isccCandidates = @("$pf86\Inno Setup 6\ISCC.exe", "$env:ProgramFiles\Inno Setup 6\ISCC.exe", "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe")
$iscc = Get-Command iscc -ErrorAction SilentlyContinue
$isccPath = if ($iscc) { $iscc.Source } else { $isccCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1 }
if (-not $isccPath) {
  Write-Host "==> Installing Inno Setup (winget)"
  if (Get-Command winget -ErrorAction SilentlyContinue) {
    winget install --id JRSoftware.InnoSetup -e --silent --accept-package-agreements --accept-source-agreements | Out-Null
  }
  $isccPath = $isccCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
  if (-not $isccPath -and (Get-Command choco -ErrorAction SilentlyContinue)) {
    Write-Host "==> Installing Inno Setup (Chocolatey)"
    choco install innosetup -y --no-progress | Out-Null
    $isccPath = $isccCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
  }
}
if (-not $isccPath) { Die "Inno Setup 6 (ISCC.exe) is required: winget install JRSoftware.InnoSetup" }
$numeric = ($Version -split '-')[0]
$repoMatch = Select-String -Path (Join-Path $Root "updater.py") -Pattern '^REPO = "([^"]+)"' | Select-Object -First 1
$RepoUrl = if ($repoMatch) { "https://github.com/" + $repoMatch.Matches[0].Groups[1].Value } else { "" }
Write-Host "==> Inno Setup ($isccPath)"
$isccArgs = @("/DAppVersion=$Version", "/DAppNumericVersion=$numeric", "/DChannel=$Channel", "/DSourceDir=$AppDir",
              "/DOutputDir=$dist", "/DOutputBaseName=$SetupName", "/DIconFile=$Root\assets\AppIcon.ico", "/DRepoUrl=$RepoUrl", "windows\installer.iss")
& $isccPath @isccArgs
if ($LASTEXITCODE -ne 0) { Die "Inno Setup failed" }

$setup = Join-Path $dist "$SetupName.exe"
if (-not (Test-Path $setup)) { Die "installer missing: $setup" }
$hash = (Get-FileHash $setup -Algorithm SHA256).Hash.ToLowerInvariant()
[System.IO.File]::WriteAllText("$setup.sha256", "$hash  $SetupName.exe" + [Environment]::NewLine, (New-Object System.Text.UTF8Encoding($false)))
Write-Host "==> $setup"
Write-Host "    SHA-256 $hash"
