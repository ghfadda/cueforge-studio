@echo off
setlocal
for /f "usebackq delims=" %%I in (`wsl.exe wslpath -a "%~dp0"`) do set "APP_DIR=%%I"
if not defined APP_DIR (
  echo WSL is required. Install WSL2, then run this launcher again.
  pause
  exit /b 1
)

start "Stable Audio 3 Studio" /min wsl.exe -- bash -lc "cd '%APP_DIR%' && ./scripts/start.sh"
timeout /t 3 /nobreak >nul
start "" "http://127.0.0.1:7860/"
