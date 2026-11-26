@echo off
REM Pushes this folder's code to https://github.com/rafeuhustle/Zippet-clipper
REM The data folder (videos, settings, tokens) is never uploaded: see .gitignore
cd /d "%~dp0"
where git >nul 2>nul || (echo Git is not installed. Get it from https://git-scm.com/download/win & pause & exit /b 1)
if not exist ".git" (
  git init -b main
  git remote add origin https://github.com/rafeuhustle/Zippet-clipper.git
)
git add -A
git commit -m "Zippet Clipper: local livestream and long-video clipper with montages" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>" -m "Claude-Session: https://claude.ai/code/session_015DHMg5DcJLkwMgbY4npMXg"
git branch -M main
git push -u origin main
echo.
echo Done. Open https://github.com/rafeuhustle/Zippet-clipper
pause
