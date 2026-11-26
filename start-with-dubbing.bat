@echo off
cd /d "%~dp0"
echo Starting Zippet Clipper with AI dubbing (VoiceStudio). The first run downloads a few GB...
docker compose --profile dubbing up -d --build
if errorlevel 1 (
  echo.
  echo Could not start. Open Docker Desktop, wait for "Engine running", then run this again.
  pause
  exit /b 1
)
echo.
echo Zippet Clipper: http://localhost:8000
echo VoiceStudio:    http://localhost:3900  (key: zippet-local-voicestudio)
start "" http://localhost:8000
pause
