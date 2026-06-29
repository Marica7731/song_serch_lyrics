@echo off
setlocal

set "ROOT=%~1"
if "%ROOT%"=="" (
  echo Usage: run_comment_timestamp_precheck.bat ROOT_DIR
  exit /b 2
)

pushd "%~dp0" || exit /b 1

python -m app.cli full-folder-identify "%ROOT%" --models openai_whisper:medium --primary-model openai_whisper.medium --device auto --language auto --num-workers 1 --parallel-transcribe-workers 2 --videos-per-prompt 3 --delete-small-direct-videos-mb 5

set "ERR=%ERRORLEVEL%"
popd
exit /b %ERR%
