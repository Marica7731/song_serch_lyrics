@echo off
setlocal

set "ROOT=%~1"
if "%ROOT%"=="" (
  echo Usage: run_comment_timestamp_precheck.bat ROOT_DIR [extra full-folder-identify args]
  exit /b 2
)
shift /1

pushd "%~dp0" || exit /b 1

echo Full-folder identify will wait for render outputs to stabilize.
echo Put ALE/EDL in the root first; each video folder starts ASR once its direct video slice count matches EDL and file sizes stop changing.
echo.

python -m app.cli full-folder-identify "%ROOT%" --models openai_whisper:medium --primary-model openai_whisper.medium --device auto --language auto --num-workers 1 --parallel-transcribe-workers 2 --videos-per-prompt 3 --delete-small-direct-videos-mb 5 %*

set "ERR=%ERRORLEVEL%"
popd
exit /b %ERR%
