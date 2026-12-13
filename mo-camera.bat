@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo.
echo  ==========================================
echo   PHAN LOAI MACH DIEN TU BANG WEBCAM
echo  ==========================================
echo  Dang khoi dong server tai http://localhost:8000 ...
echo  (Dong cua so "Camera Server" nho la tat server)
echo.

start "Camera Server" /min powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0server.ps1"
timeout /t 2 /nobreak >nul

start "" "http://localhost:8000/camera-phan-loai-mach.html"

echo  Da mo trang trong trinh duyet mac dinh.
echo  Neu chua thay gi, mo thu cong: http://localhost:8000/camera-phan-loai-mach.html
echo.
exit