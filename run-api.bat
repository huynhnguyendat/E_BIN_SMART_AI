@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo Smart E-Bin image analysis API
echo Installing/verifying API dependencies...
python -m pip install -r requirements.txt
if errorlevel 1 (
  echo Dependency installation failed.
  pause
  exit /b 1
)

set "CAMERA_API_HOST=0.0.0.0"
echo Starting API on port 5000 (LAN accessible)
python api.py
pause
