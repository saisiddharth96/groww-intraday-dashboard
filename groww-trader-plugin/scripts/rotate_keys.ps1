<#
.SYNOPSIS
  Securely update Groww API credentials in your Windows User environment variables
  locally — without pasting keys into chat or writing them to project files.

.DESCRIPTION
  Supports both:
    1) API Key + API Secret flow (requires daily approval on Groww API portal)
    2) TOTP Token + TOTP Secret flow (recommended — auto-authenticates via pyotp)

  Run in PowerShell:
    powershell -ExecutionPolicy Bypass -File "$env:USERPROFILE\.gemini\config\plugins\groww-trader\scripts\rotate_keys.ps1"
#>

$ErrorActionPreference = "Stop"

function Read-SecretPlain([string]$Prompt) {
    $sec = Read-Host -Prompt $Prompt -AsSecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
    try {
        return [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
}

Write-Host ""
Write-Host "=== Groww API Key Rotation Helper (Local Only) ===" -ForegroundColor Cyan
Write-Host "Choose authentication mode:"
Write-Host "  [1] API Key + API Secret (standard; requires daily approval in Groww portal)"
Write-Host "  [2] TOTP Token + TOTP Secret (recommended; no daily manual approval)"
Write-Host "  [3] Toggle live order execution safety flag (GROWW_ENABLE_LIVE_ORDERS)"
$choice = Read-Host "Enter choice (1, 2, or 3)"

if ($choice -eq "1") {
    $apiKey = Read-SecretPlain "Paste NEW Groww API Key (input hidden)"
    $apiSecret = Read-SecretPlain "Paste NEW Groww API Secret (input hidden)"
    if (-not $apiKey -or -not $apiSecret) {
        Write-Error "Both API Key and API Secret are required."
    }
    [Environment]::SetEnvironmentVariable("GROWW_API_KEY", $apiKey.Trim(), "User")
    [Environment]::SetEnvironmentVariable("GROWW_API_SECRET", $apiSecret.Trim(), "User")
    # Clear TOTP vars if switching back to key+secret
    [Environment]::SetEnvironmentVariable("GROWW_AUTH_MODE", "secret", "User")
    Write-Host "Saved GROWW_API_KEY and GROWW_API_SECRET to Windows User environment variables." -ForegroundColor Green
} elseif ($choice -eq "2") {
    $totpToken = Read-SecretPlain "Paste Groww TOTP API Key / Token (input hidden)"
    $totpSecret = Read-SecretPlain "Paste Groww TOTP Secret (base32, input hidden)"
    if (-not $totpToken -or -not $totpSecret) {
        Write-Error "Both TOTP Token and TOTP Secret are required."
    }
    [Environment]::SetEnvironmentVariable("GROWW_TOTP_TOKEN", $totpToken.Trim(), "User")
    [Environment]::SetEnvironmentVariable("GROWW_TOTP_SECRET", $totpSecret.Trim(), "User")
    [Environment]::SetEnvironmentVariable("GROWW_AUTH_MODE", "totp", "User")
    Write-Host "Saved GROWW_TOTP_TOKEN and GROWW_TOTP_SECRET to Windows User environment variables." -ForegroundColor Green
    Write-Host "Testing live TOTP authentication with Groww..." -ForegroundColor Cyan
    python -c "import sys; sys.path.insert(0, r'$env:USERPROFILE\.gemini\config\plugins\groww-trader\server'); from groww_client import GrowwSession; s = GrowwSession(); p = s.call('get_user_profile', timeout=10); print('TOTP AUTH OK! UCC:', p.get('ucc'), 'NSE:', p.get('nse_enabled'), 'BSE:', p.get('bse_enabled'))"
} elseif ($choice -eq "3") {
    $current = [Environment]::GetEnvironmentVariable("GROWW_ENABLE_LIVE_ORDERS", "User")
    if (-not $current) { $current = "false" }
    Write-Host "Current GROWW_ENABLE_LIVE_ORDERS = $current"
    $val = Read-Host "Set to 'true' (enable live orders) or 'false' (dry-run/paper only)"
    if ($val -notin @("true", "false")) {
        Write-Error "Must be 'true' or 'false'."
    }
    [Environment]::SetEnvironmentVariable("GROWW_ENABLE_LIVE_ORDERS", $val, "User")
    Write-Host "Updated GROWW_ENABLE_LIVE_ORDERS=$val." -ForegroundColor Green
} else {
    Write-Host "Cancelled."
    exit 0
}

Write-Host ""
Write-Host "Next step: Restart Antigravity (or reload MCP servers) so the Groww MCP server picks up the updated environment variables." -ForegroundColor Yellow
