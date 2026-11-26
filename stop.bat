@echo off
cd /d "%~dp0"
docker compose --profile dubbing down
echo Zippet Clipper stopped.
pause
