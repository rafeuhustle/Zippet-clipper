@echo off
cd /d "%~dp0"
echo Starting Zippet Clipper (the first run takes a few minutes to build)...
docker compose up -d --build
if errorlevel 1 (
  echo.
  echo Could not start. Open Docker Desktop, wait for "Engine running", then run this again.
  pause
  exit /b 1
)
echo.
echo Zippet Clipper is running at http://localhost:8000
start "" http://localhost:8000
pause
