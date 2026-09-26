# Puts `clickup` on PATH for PowerShell/cmd (clickup.cmd) and Git Bash/WSL (clickup, a sh launcher)
# by writing both launchers into %USERPROFILE%\.local\bin, which must be on the user PATH.
# Usage: powershell -ExecutionPolicy Bypass -File install.ps1 [-BinDir DIR]
param([string]$BinDir = (Join-Path $env:USERPROFILE '.local\bin'))
$ErrorActionPreference = 'Stop'

$repo = $PSScriptRoot
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
$BinDir = (Resolve-Path $BinDir).Path
$utf8 = New-Object System.Text.UTF8Encoding($false)

$cmd = "@python `"$repo\clickup.py`" %*`r`n"
[System.IO.File]::WriteAllText((Join-Path $BinDir 'clickup.cmd'), $cmd, $utf8)
Write-Output "wrote $BinDir\clickup.cmd"

# A relative path lets the one launcher work from Git Bash (/c/...) and WSL (/mnt/c/...).
Push-Location $BinDir
try { $rel = (Resolve-Path -Relative (Join-Path $repo 'clickup.py')) -replace '\\', '/' -replace '^\./', '' }
finally { Pop-Location }
$sh = "#!/bin/sh`nhere=`$(cd `"`$(dirname `"`$0`")`" && pwd)`nexec python3 `"`$here/$rel`" `"`$@`"`n"
[System.IO.File]::WriteAllText((Join-Path $BinDir 'clickup'), $sh, $utf8)
Write-Output "wrote $BinDir\clickup"

$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if (-not (($userPath -split ';') -contains $BinDir)) {
    Write-Warning "$BinDir is not on the user PATH"
}
Write-Output "In WSL, run install.sh once to share the token file."
