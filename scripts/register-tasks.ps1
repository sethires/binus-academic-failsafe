$ErrorActionPreference = 'Stop'
& (Join-Path (Split-Path $PSScriptRoot -Parent) 'binus.ps1') schedule-install
exit $LASTEXITCODE
