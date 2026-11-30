@echo off
title Groww TOTP & Key Rotation Helper
set "SCRIPT=%USERPROFILE%\.gemini\config\plugins\groww-trader\scripts\rotate_keys.ps1"
if not exist "%SCRIPT%" set "SCRIPT=%~dp0groww-trader-plugin\scripts\rotate_keys.ps1"
powershell -ExecutionPolicy Bypass -File "%SCRIPT%"
pause
