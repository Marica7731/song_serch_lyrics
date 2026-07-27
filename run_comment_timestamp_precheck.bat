@echo off
setlocal

set "ROOT=%~1"
if "%ROOT%"=="" (
  echo Usage: run_comment_timestamp_precheck.bat ROOT_DIR [extra full-folder-identify args]
  exit /b 2
)
shift /1
set "EXTRA_ARGS="
:collect_extra_args
if "%~1"=="" goto after_collect_extra_args
set "EXTRA_ARGS=%EXTRA_ARGS% %1"
shift /1
goto collect_extra_args

:after_collect_extra_args
pushd "%~dp0" || exit /b 1

echo Full-folder identify mode selected by extra args.
echo ALE/EDL audio-first mode creates external WAV slices before ASR; --asr-mode all queues every valid event.
echo Raw comments: "%ROOT%\youtube_comment_raw"
echo Raw-vs-parser audit: "%ROOT%\comment_audit"
echo.

python -m app.cli full-folder-identify "%ROOT%" --models faster_whisper:small --primary-model faster_whisper.small --device cuda --language auto --num-workers 1 --parallel-transcribe-workers 3 --videos-per-prompt 3 --delete-small-direct-videos-mb 5 %EXTRA_ARGS%

set "ERR=%ERRORLEVEL%"
popd
exit /b %ERR%
