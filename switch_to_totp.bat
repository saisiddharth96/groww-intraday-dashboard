@echo off
title Groww TOTP & Key Rotation Helper
powershell -ExecutionPolicy Bypass -File "%USERPROFILE%\.gemini\config\plugins\groww-trader\scripts\rotate_keys.ps1"
pause
