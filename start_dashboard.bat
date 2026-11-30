@echo off
title Groww Intraday MIS Desk (localhost:8765)
cd /d "%~dp0"
echo Starting Groww NSE/BSE Intraday MIS Dashboard at http://127.0.0.1:8765 ...
python app.py --open
pause
