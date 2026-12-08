@echo off
REM Runs the updater on this PC and pushes the data to GitHub.
REM Use this only if GitHub Actions cannot reach NSE.
cd /d "%~dp0"
python update.py --push
