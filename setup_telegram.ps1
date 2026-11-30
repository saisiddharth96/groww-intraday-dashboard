<#
.SYNOPSIS
  Securely configure TELEGRAM_BOT_TOKEN & TELEGRAM_CHAT_ID in Windows User env vars
  locally (hidden input) and send live test messages immediately.
#>
$ErrorActionPreference = "Stop"

$sec = Read-Host -Prompt "Paste Telegram Bot Token from @BotFather (input hidden)" -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
$token = [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr).Trim()
[Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)

[Environment]::SetEnvironmentVariable("TELEGRAM_BOT_TOKEN", $token, "User")
$env:TELEGRAM_BOT_TOKEN = $token

Write-Host ""
Write-Host "Now open Telegram, send 'hi' to your new bot, then press Enter to auto-detect your Chat ID..." -ForegroundColor Cyan
Read-Host

$found = python "$PSScriptRoot\telegram_bot.py" --discover-chat-id
Write-Host $found -ForegroundColor Yellow
$chatId = Read-Host "Enter your numeric chat_id from above"
[Environment]::SetEnvironmentVariable("TELEGRAM_CHAT_ID", $chatId.Trim(), "User")
$env:TELEGRAM_CHAT_ID = $chatId.Trim()

Write-Host "Sending live test messages (Welcome + Status + Market News) to Telegram..." -ForegroundColor Green
python "$PSScriptRoot\telegram_bot.py" --test
