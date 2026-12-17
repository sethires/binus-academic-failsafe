$ErrorActionPreference = 'Stop'
& (Join-Path (Split-Path $PSScriptRoot -Parent) 'binus.ps1') schedule-remove
exit $LASTEXITCODE
