# Execute in a normal Windows terminal with Internet access, not a restricted agent shell.
param(
    [Parameter(Mandatory=$true)][string]$EnvFile,
    [double]$BudgetUsd = 3.0
)
$ErrorActionPreference = 'Stop'
if (-not (Test-Path -LiteralPath $EnvFile -PathType Leaf)) { throw 'Existing private .env file not found.' }
$envPath = (Resolve-Path -LiteralPath $EnvFile).Path
$previousEnv = $env:MVP_ENV_FILE
$pythonPath = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python314\python.exe'
if (-not (Test-Path -LiteralPath $pythonPath)) { $pythonPath = 'python' }
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$repo = Split-Path -Parent $PSScriptRoot
Push-Location $repo
try {
    $env:MVP_ENV_FILE = $envPath
    $output = "evaluation/checkpoint4_http_live_$stamp.json"
    & $pythonPath -B -X utf8 -m vektor.evaluate_checkpoint4 --live --synthetic --transport http --budget-usd $BudgetUsd --output $output
    $rc = $LASTEXITCODE
    Write-Host "Saved report: $output (exit $rc)"
    exit $rc
} finally {
    $env:MVP_ENV_FILE = $previousEnv
    Pop-Location
}
