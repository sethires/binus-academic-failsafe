$ErrorActionPreference = 'Stop'
$runtime = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $runtime)) { throw 'Run .\scripts\install.ps1 first.' }
Push-Location -LiteralPath (Join-Path $PSScriptRoot 'src')
try {
    & $runtime -E -s -m binus_failsafe @args
    $result = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $result
