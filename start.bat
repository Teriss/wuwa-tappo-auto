@echo off
cd /d "%~dp0"
python auto_claim.py --interval 60
pause
