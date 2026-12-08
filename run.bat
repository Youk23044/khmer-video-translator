@echo off
title Khmer Video Translator
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo Python was not found on PATH. Install Python 3.11+ and try again.
  pause
  exit /b 1
)
python app.py
pause
