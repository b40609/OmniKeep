[CmdletBinding()]
param([string]$Version)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Missing installation. Run scripts/install.ps1 first.'
}
Push-Location $root
try {
    $arguments = @('scripts/update.py')
    if ($Version) { $arguments += $Version }
    & $python @arguments
    if ($LASTEXITCODE -ne 0) { throw "Upgrade failed (exit $LASTEXITCODE)." }
} finally {
    Pop-Location
}
