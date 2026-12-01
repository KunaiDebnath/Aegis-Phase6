# AEGIS - Voice Agent Runner Script
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$venvPython = Join-Path $scriptDir "venv\Scripts\python.exe"

if (-not (Test-Path $venvPython)) {
    Write-Error "Virtual environment not found at $venvPython. Run 'py -3.12 -m venv venv' and install requirements.txt first."
    exit 1
}

Write-Host "==========================================" -ForegroundColor Cyan
Write-Host " Starting AEGIS LiveKit AI Voice Agent    " -ForegroundColor Cyan
Write-Host " Script Dir: $scriptDir" -ForegroundColor Cyan
Write-Host " Python:     $venvPython" -ForegroundColor Green
Write-Host " Port:       8080" -ForegroundColor Green
Write-Host " Press Ctrl+C to stop" -ForegroundColor Yellow
Write-Host "==========================================" -ForegroundColor Cyan

Set-Location $scriptDir
& $venvPython agent.py --server
