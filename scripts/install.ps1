[CmdletBinding()]
param([string]$Python)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$venv = Join-Path $root '.venv'
$runtime = Join-Path $venv 'Scripts\python.exe'
if (-not (Test-Path -LiteralPath $runtime)) {
    if ($Python) {
        & $Python -m venv $venv
    } elseif (Get-Command py -ErrorAction SilentlyContinue) {
        & py -3.14 -m venv $venv
    } else {
        & python -m venv $venv
    }
    if ($LASTEXITCODE) { throw 'Could not create the Python virtual environment.' }
}
& $runtime -c "import sys; sys.exit(0 if sys.version_info[:2] == (3, 14) and sys.prefix != sys.base_prefix else 1)"
if ($LASTEXITCODE) { throw 'Use 64-bit Python 3.14 and a dedicated project virtual environment.' }
& $runtime -m pip install --disable-pip-version-check --only-binary=:all: 'pip>=26.2'
if ($LASTEXITCODE) { throw 'Could not install the patched package installer.' }
& $runtime -m pip install --disable-pip-version-check --only-binary=:all: -r (Join-Path $root 'requirements.txt')
if ($LASTEXITCODE) { throw 'Dependency installation failed.' }
& $runtime -m pip check
if ($LASTEXITCODE) { throw 'Dependency verification failed.' }
foreach ($folder in @('data\materials', 'data\database', 'logs')) {
    [void][System.IO.Directory]::CreateDirectory((Join-Path $root $folder))
}
& (Join-Path $root 'binus.ps1') doctor
exit $LASTEXITCODE
