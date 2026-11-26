@echo off
REM Pushes this folder's code to https://github.com/rafeuhustle/Zippet-clipper
REM The data folder (videos, settings, tokens) is never uploaded: see .gitignore
cd /d "%~dp0"
where git >nul 2>nul || (echo Git is not installed. Get it from https://git-scm.com/download/win & pause & exit /b 1)
if not exist ".git" (
  git init -b main
  git remote add origin https://github.com/rafeuhustle/Zippet-clipper.git
  REM link this folder to what is already on GitHub, without touching any file here
  git fetch origin main && git update-ref refs/heads/main origin/main && git reset -q
)
git remote get-url origin >nul 2>nul || git remote add origin https://github.com/rafeuhustle/Zippet-clipper.git

REM who the commits are from (only for this project). The GitHub no-reply address keeps your real email private.
git config user.name >nul 2>nul || git config user.name "rafeuhustle"
git config user.email >nul 2>nul || git config user.email "rafeuhustle@users.noreply.github.com"

git add -A
git diff --cached --quiet || git commit -m "Update Zippet Clipper"
if errorlevel 1 (echo. & echo Commit failed - see the message above. & pause & exit /b 1)
git pull --rebase origin main
git push -u origin main
if errorlevel 1 (echo. & echo Push failed - see the message above. & pause & exit /b 1)
echo.
echo Done. Open https://github.com/rafeuhustle/Zippet-clipper
pause
