# Start the bridge server on Windows: right click -> Run with PowerShell, or:  .\start.ps1
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not $env:TELEGRAM_API_ID -or -not $env:TELEGRAM_API_HASH) {
    Write-Host "Set TELEGRAM_API_ID and TELEGRAM_API_HASH first." -ForegroundColor Red
    Write-Host 'Example:  $env:TELEGRAM_API_ID="1234567"; $env:TELEGRAM_API_HASH="0123456789abcdef0123456789abcdef"' -ForegroundColor Yellow
    exit 1
}

python -c "import telethon" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Installing telethon..." -ForegroundColor Yellow
    pip install -r requirements.txt
}

$port = $env:BRIDGE_PORT
if (-not $port) { $port = "8787" }
Write-Host "Bridge running on http://127.0.0.1:$port/v1  (Ctrl+C to stop)" -ForegroundColor Green
python bridge.py --serve @args
