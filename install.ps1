# Install ytm for the current user on Windows (no admin). Run in PowerShell:  powershell -ExecutionPolicy Bypass -File install.ps1
# Puts everything under %LOCALAPPDATA%\ytm, a ytm.cmd launcher in %USERPROFILE%\.local\bin (added to your user PATH if needed).
$ErrorActionPreference = 'Stop'
$src  = Split-Path -Parent $MyInvocation.MyCommand.Path
$d    = "$env:LOCALAPPDATA\ytm"
$bin  = "$env:USERPROFILE\.local\bin"
New-Item -ItemType Directory -Force "$d\mpv", "$d\dl", $bin | Out-Null

# 1. Python venv (needs Python 3.10 or newer on PATH: https://www.python.org/downloads/)
$py = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $py) { throw "Python 3 was not found on PATH" }
if (-not (Test-Path "$d\venv\Scripts\python.exe")) { & $py -m venv "$d\venv" }
& "$d\venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r "$src\requirements.txt"

# 2. mpv: the Windows build published at https://github.com/shinchiro/mpv-winbuild-cmake (the build mpv.io links to).
#    Downloaded over HTTPS and checked against the SHA-256 digest GitHub reports for the release asset.
if (-not (Test-Path "$d\mpv\mpv.exe")) {
  $rel = Invoke-RestMethod -Uri "https://api.github.com/repos/shinchiro/mpv-winbuild-cmake/releases/latest" -Headers @{ "User-Agent" = "ytm-install" }
  $a = $rel.assets | Where-Object { $_.name -match '^mpv-x86_64-\d{8}-git-[0-9a-f]+\.7z$' } | Select-Object -First 1
  $file = "$d\dl\$($a.name)"
  Invoke-WebRequest -Uri $a.browser_download_url -OutFile $file -UseBasicParsing
  $hash = (Get-FileHash $file -Algorithm SHA256).Hash.ToLower()
  Write-Host "mpv $($a.name) sha256 $hash"
  if ($a.digest -and ($a.digest -ne "sha256:$hash")) { Remove-Item $file; throw "mpv download does not match the published digest" }
  tar -xf $file -C "$d\mpv"          # Windows 10 and later ship a tar that reads .7z
  if (-not (Test-Path "$d\mpv\mpv.exe")) { throw "could not unpack mpv (install 7-Zip and unpack $file into $d\mpv)" }
}

# 3. the program and the launcher
foreach ($f in "ytm.py", "ytm_sync.py", "ytm_external.py", "ytm_jam.py", "ytm_relay.py", "ytm_qr.py", "ytm_lyrics.py", "ytm_tunnel.py", "ytm_jam_page.html") { Copy-Item "$src\$f" "$d\$f" -Force }

# ffmpeg is only needed for the optional Background audio of public jams: say so, install nothing silently.
if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue) -and -not (Test-Path "$d\ffmpeg.exe")) { Write-Host "note: ffmpeg is not installed; only the optional Background audio of public jams needs it (winget install Gyan.FFmpeg, or put ffmpeg.exe in $d)" }

# 4. cloudflared for public jams: the official release, downloaded into %LOCALAPPDATA%\ytm (no winget, no admin, PATH untouched).
#    Checked against the SHA-256 GitHub publishes and run with --version. A failure here never stops the install.
try { & "$d\venv\Scripts\python.exe" "$d\ytm.py" update-cloudflared --if-missing; if ($LASTEXITCODE -ne 0) { throw "exit $LASTEXITCODE" } }
catch { Write-Host "note: cloudflared was not installed (public jams will say so); retry later with: ytm update-cloudflared" }
Set-Content -Path "$bin\ytm.cmd" -Encoding ascii -Value "@echo off`r`n`"%LOCALAPPDATA%\ytm\venv\Scripts\python.exe`" `"%LOCALAPPDATA%\ytm\ytm.py`" %*`r`n"
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (($userPath -split ';') -notcontains $bin) { [Environment]::SetEnvironmentVariable("Path", "$userPath;$bin", "User"); Write-Host "added $bin to your user PATH (open a new terminal)" }
Write-Host "installed: run  ytm play `"daft punk get lucky`""
