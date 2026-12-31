param([string]$PythonPath = "", [string]$EnvFile = "", [int]$Port = 8765, [switch]$Fast, [switch]$Stable, [switch]$Optimized)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
if ($EnvFile) { $env:MVP_ENV_FILE = (Resolve-Path -LiteralPath $EnvFile).Path }
$env:PYTHONDONTWRITEBYTECODE='1'
if (-not $PythonPath) {
  $local = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
  $installed = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python314\python.exe'
  if (Test-Path -LiteralPath $local) { $PythonPath=$local }
  elseif (Test-Path -LiteralPath $installed) { $PythonPath=$installed }
  elseif (Get-Command py -ErrorAction SilentlyContinue) { $PythonPath='py' }
  else { $PythonPath='python' }
}
if (@($Fast,$Stable,$Optimized).Where({$_}).Count -gt 1) { throw 'Choose only one of -Fast, -Stable, -Optimized.' }
$mode = @()
if ($Fast) { $mode += '--fast' }
if ($Stable) { $mode += '--stable' }
if ($Optimized) { $mode += '--optimized' }
& $PythonPath -B -X utf8 -m vektor --port $Port @mode
exit $LASTEXITCODE
