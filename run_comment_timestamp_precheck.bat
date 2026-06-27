@echo off
setlocal

set "ROOT=%~1"
if "%ROOT%"=="" (
  echo Usage: run_comment_timestamp_precheck.bat ROOT_DIR [OUTPUT_FILE]
  exit /b 2
)

set "OUT=%~2"
pushd "%~dp0" || exit /b 1

if "%OUT%"=="" (
  python -m app.cli comment-timestamp-precheck "%ROOT%"
) else (
  python -m app.cli comment-timestamp-precheck "%ROOT%" --output "%OUT%"
)

set "ERR=%ERRORLEVEL%"
popd
exit /b %ERR%
