# Claude Code launcher for the Instinct bridge.
# Reads the ANTHROPIC_* values from .env in this folder, sets them for this window only,
# then starts Claude Code. Run it from this folder:  .\claude.ps1
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$envFile = Join-Path $PSScriptRoot ".env"
if (Test-Path $envFile) {
    foreach ($line in Get-Content $envFile) {
        $trim = $line.Trim()
        if (-not $trim) { continue }
        if ($trim.StartsWith("#")) { continue }
        $i = $trim.IndexOf("=")
        if ($i -lt 1) { continue }
        $key = $trim.Substring(0, $i).Trim()
        $value = $trim.Substring($i + 1).Trim()
        if ($key.StartsWith("ANTHROPIC_")) {
            Set-Item -Path ("Env:" + $key) -Value $value
        }
    }
}

if (-not $env:ANTHROPIC_BASE_URL) { $env:ANTHROPIC_BASE_URL = "http://127.0.0.1:8787" }
if (-not $env:ANTHROPIC_AUTH_TOKEN) { $env:ANTHROPIC_AUTH_TOKEN = "instinct" }
if (-not $env:ANTHROPIC_MODEL) { $env:ANTHROPIC_MODEL = "instinct-telegram" }

Write-Host ("Bridge: " + $env:ANTHROPIC_BASE_URL + "   model: " + $env:ANTHROPIC_MODEL) -ForegroundColor Green
claude @args
