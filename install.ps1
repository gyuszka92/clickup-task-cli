# Puts `clickup` on PATH for PowerShell/cmd (clickup.cmd) and Git Bash/WSL (clickup, a sh launcher)
# by writing both launchers into %USERPROFILE%\.local\bin, which must be on the user PATH.
# Usage: powershell -ExecutionPolicy Bypass -File install.ps1 [-BinDir DIR]
param([string]$BinDir = (Join-Path $env:USERPROFILE '.local\bin'))
$ErrorActionPreference = 'Stop'

# Returns the first candidate that actually runs Python 3.7+. Being on PATH is not enough:
# Windows ships python/python3 stubs that only point to the Microsoft Store.
function Find-Python([string[]]$Candidates) {
    # Under 'Stop', any stderr line from a native command throws, even from a working Python.
    $ErrorActionPreference = 'Continue'
    foreach ($candidate in $Candidates) {
        $exe, $rest = $candidate -split ' '
        try { $out = & $exe @rest -c 'import sys; print(sys.version_info >= (3, 7))' 2>$null }
        catch { continue }
        if ($LASTEXITCODE -eq 0 -and "$out".Trim() -eq 'True') { return $candidate }
    }
    return $null
}

$cmdPython = Find-Python @('python', 'py -3')
# Probed from here, but these are the same executables Git Bash finds on PATH.
$shPython = Find-Python @('python3', 'python', 'py -3')
if (-not $cmdPython -or -not $shPython) {
    [Console]::Error.WriteLine('error: no working Python 3.7 or newer found (tried: python3, python, py -3); install it and run install.ps1 again')
    exit 1
}

$repo = $PSScriptRoot
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
$BinDir = (Resolve-Path $BinDir).Path
$utf8 = New-Object System.Text.UTF8Encoding($false)

$cmd = "@$cmdPython `"$repo\clickup.py`" %*`r`n"
[System.IO.File]::WriteAllText((Join-Path $BinDir 'clickup.cmd'), $cmd, $utf8)
Write-Output "wrote $BinDir\clickup.cmd (runs $cmdPython)"

# A relative path lets the one launcher work from Git Bash (/c/...) and WSL (/mnt/c/...),
# where python3 is the usual name.
Push-Location $BinDir
try { $rel = (Resolve-Path -Relative (Join-Path $repo 'clickup.py')) -replace '\\', '/' -replace '^\./', '' }
finally { Pop-Location }
$sh = "#!/bin/sh`nhere=`$(cd `"`$(dirname `"`$0`")`" && pwd)`n" +
      "case `"`$(uname -s)`" in`n" +
      "    MINGW*|MSYS*|CYGWIN*) exec $shPython `"`$here/$rel`" `"`$@`" ;;`n" +
      "esac`n" +
      "exec python3 `"`$here/$rel`" `"`$@`"`n"
[System.IO.File]::WriteAllText((Join-Path $BinDir 'clickup'), $sh, $utf8)
Write-Output "wrote $BinDir\clickup (runs $shPython in Git Bash, python3 in WSL)"

$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if (-not (($userPath -split ';') -contains $BinDir)) {
    Write-Warning "$BinDir is not on the user PATH. Add it with this command, then open a new terminal:"
    Write-Output "  [Environment]::SetEnvironmentVariable('Path', [Environment]::GetEnvironmentVariable('Path', 'User') + ';$BinDir', 'User')"
}
Write-Output "In WSL, run install.sh once to share the token file."
