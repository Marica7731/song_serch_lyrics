@echo off
setlocal

set "ROOT=%~1"
if "%ROOT%"=="" (
  echo Usage: run_comment_songlist_mini.bat ROOT_DIR
  exit /b 2
)

pushd "%~dp0" || exit /b 1

echo Raw comments: "%ROOT%\youtube_comment_raw"
echo Raw-vs-parser audit: "%ROOT%\comment_audit"
echo.

python -m app.cli comment-songlist-mini "%ROOT%"

set "ERR=%ERRORLEVEL%"
popd
exit /b %ERR%
