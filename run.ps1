# Starts the XAU/USD Telegram signal bot.
# Fill .env first, or set TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID in this shell.

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (Test-Path ".env") {
    Get-Content ".env" | ForEach-Object {
        $line = $_.Trim()
        if (-not $line -or $line.StartsWith("#")) { return }
        $parts = $line.Split("=", 2)
        if ($parts.Length -eq 2) {
            [Environment]::SetEnvironmentVariable($parts[0].Trim(), $parts[1].Trim(), "Process")
        }
    }
}

if (-not $env:TELEGRAM_BOT_TOKEN -or -not $env:TELEGRAM_CHAT_ID) {
    Write-Error "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID (in .env or this shell) before running."
}

$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    $python = "python"
}

if (-not (Test-Path (Join-Path $PSScriptRoot "Kronos"))) {
    Write-Error "Clone Kronos first: git clone --depth 1 https://github.com/shiyu-coder/Kronos.git"
}

& $python (Join-Path $PSScriptRoot "xauusd_signal_bot.py")
