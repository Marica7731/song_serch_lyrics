@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "ROOT=%~1"
for %%I in ("%ROOT%") do set "ROOT_TAG=%%~nxI"
set "LOG_ROOT=%SONG_SERCH_LOG_DIR%"
if "%LOG_ROOT%"=="" set "LOG_ROOT=%~dp0run_artifacts\asr_logs"
if not exist "%LOG_ROOT%" mkdir "%LOG_ROOT%" >nul 2>&1
if not exist "%LOG_ROOT%" (
  echo Cannot create persistent log directory: "%LOG_ROOT%"
  exit /b 1
)
if "%ROOT%"=="" (
  echo Usage: run_comment_timestamp_precheck.bat ROOT_DIR [extra full-folder-identify args]
  echo        run_comment_timestamp_precheck.bat ROOT_DIR --validate-completed-log PERSISTENT_LOG [NORMALIZED_LOG]
  exit /b 2
)
shift /1
if /I "%~1"=="--validate-completed-log" goto validate_completed_log
set "EXTRA_ARGS="
:collect_extra_args
if "%~1"=="" goto after_collect_extra_args
set "EXTRA_ARGS=%EXTRA_ARGS% %1"
shift /1
goto collect_extra_args

:validate_completed_log
set "VALIDATE_LOG=%~2"
if "%VALIDATE_LOG%"=="" (
  echo --validate-completed-log requires the original persistent log path.
  exit /b 2
)
set "NORMALIZED_LOG=%~3"
if "%NORMALIZED_LOG%"=="" set "NORMALIZED_LOG=%VALIDATE_LOG%.normalized.log"

pushd "%~dp0" || exit /b 1
set "VALIDATION_OUTPUT=%LOG_ROOT%\song_serch_lyrics_asr_normalize_%ROOT_TAG%_%RANDOM%_%RANDOM%.log"
echo Strictly validating the existing completed run; no ASR or full-folder command will run.
echo Original persistent log: "%VALIDATE_LOG%"
echo Normalized persistent log: "%NORMALIZED_LOG%"
>"%VALIDATION_OUTPUT%" echo [wrapper] validate_source=%VALIDATE_LOG%
>>"%VALIDATION_OUTPUT%" echo [wrapper] normalized_log=%NORMALIZED_LOG%
py -3.11 -X utf8 scripts\validate_asr_completion.py --log-file "%VALIDATE_LOG%" --normalize-log "%NORMALIZED_LOG%" >>"%VALIDATION_OUTPUT%" 2>&1
set "ERR=%ERRORLEVEL%"
>>"%VALIDATION_OUTPUT%" echo [wrapper] exit_code=%ERR%
echo.
type "%VALIDATION_OUTPUT%"
echo.
if not "%ERR%"=="0" (
  echo Existing run is incomplete or invalid; original log was preserved.
  echo Validation output is preserved at "%VALIDATION_OUTPUT%".
  popd
  exit /b %ERR%
)
echo Existing run passed strict validation; normalized log is "%NORMALIZED_LOG%".
echo Validation output is preserved at "%VALIDATION_OUTPUT%".
popd
exit /b 0

:after_collect_extra_args
set "BILIUP_TITLE_V3_ARG=--biliup-title-v3"
if /I "%SONG_SERCH_SKIP_BILIUP_TITLE_V3%"=="1" (
  set "BILIUP_TITLE_V3_ARG="
  echo Timeline SOP defers Biliup V3 context to the GPT lane.
)
pushd "%~dp0" || exit /b 1

echo Full-folder identify mode selected by extra args.
echo ALE/EDL audio-first mode creates external WAV slices before ASR; --asr-mode all queues every valid event.
echo Windows + Mac ASR is enabled by default; unavailable Mac work falls back to Windows and exact remote task data is removed after return.
echo Raw comments: "%ROOT%\youtube_comment_raw"
echo Raw-vs-parser audit: "%ROOT%\comment_audit"
echo.

set "LOG_FILE=%LOG_ROOT%\song_serch_lyrics_comment_timestamp_%ROOT_TAG%_%RANDOM%_%RANDOM%.log"
echo Persistent log: "%LOG_FILE%"
>"%LOG_FILE%" echo [wrapper] started %DATE% %TIME%
>>"%LOG_FILE%" echo [wrapper] root=%ROOT%
>>"%LOG_FILE%" echo [wrapper] command=python -m app.cli full-folder-identify "%ROOT%" --render-output-root "E:\clip\a" --models whisper_transformers:ja_760m --primary-model whisper_transformers.ja_760m --device cuda --language ja --num-workers 1 --parallel-transcribe-workers 3 --videos-per-prompt 3 %BILIUP_TITLE_V3_ARG% --remote-asr auto --remote-asr-host daily-song-list-mac --remote-asr-share 0.333 --remote-asr-model whisper_transformers:ja_760m %EXTRA_ARGS%
python -m app.cli full-folder-identify "%ROOT%" --render-output-root "E:\clip\a" --models whisper_transformers:ja_760m --primary-model whisper_transformers.ja_760m --device cuda --language ja --num-workers 1 --parallel-transcribe-workers 3 --videos-per-prompt 3 %BILIUP_TITLE_V3_ARG% --remote-asr auto --remote-asr-host daily-song-list-mac --remote-asr-share 0.333 --remote-asr-model whisper_transformers:ja_760m %EXTRA_ARGS% >>"%LOG_FILE%" 2>&1

set "ERR=%ERRORLEVEL%"
set "ORIGINAL_ERR=%ERR%"
>>"%LOG_FILE%" echo [wrapper] exit_code=%ERR%
echo.
type "%LOG_FILE%"
echo.
if "%ERR%"=="-1073740791" goto normalize_teardown
if "%ERR%"=="3221226505" goto normalize_teardown
if not "%ERR%"=="0" (
  echo Full-folder identify failed with exit code %ERR%.
  echo The complete output is preserved at "%LOG_FILE%".
  echo Fix the reported prerequisite and rerun the same button/command to resume.
  py -3.11 -X utf8 scripts\send_feishu_notice.py --log-file "%LOG_FILE%" --exit-code %ERR%
  if not "%SONG_SERCH_NO_PAUSE%"=="1" pause
  popd
  exit /b %ERR%
)
set "CLEANUP_LOG=%LOG_FILE%.render-cleanup.log"
python -m app.cli cleanup-ignored-rendered-slices "%ROOT%" "E:\clip\a" --max-mb 5 --stable-seconds 8 >"%CLEANUP_LOG%" 2>&1
set "CLEANUP_ERR=%ERRORLEVEL%"
echo Render cleanup output: "%CLEANUP_LOG%"
type "%CLEANUP_LOG%"
type "%CLEANUP_LOG%" >>"%LOG_FILE%"
>>"%LOG_FILE%" echo [wrapper] render_cleanup_exit_code=%CLEANUP_ERR%
if not "%CLEANUP_ERR%"=="0" echo Render cleanup skipped or failed; ASR/GPT results are preserved and the workflow continues.
echo Full-folder identify completed with exit code 0.
echo The complete output is preserved at "%LOG_FILE%".
popd
exit /b 0

:normalize_teardown
py -3.11 -X utf8 scripts\send_feishu_notice.py --log-file "%LOG_FILE%" --exit-code %ORIGINAL_ERR% --event "CUDA teardown 崩溃，wrapper 自动接管"
set "NORMALIZED_LOG=%LOG_FILE%.normalized.log"
set "VALIDATION_OUTPUT=%LOG_ROOT%\song_serch_lyrics_asr_normalize_%ROOT_TAG%_%RANDOM%_%RANDOM%.log"
echo.
echo Full-folder identify returned CUDA teardown code %ORIGINAL_ERR%; running strict completion validation without rerunning ASR.
echo Original persistent log: "%LOG_FILE%"
echo Normalized persistent log: "%NORMALIZED_LOG%"
>"%VALIDATION_OUTPUT%" echo [wrapper] validate_source=%LOG_FILE%
>>"%VALIDATION_OUTPUT%" echo [wrapper] normalized_log=%NORMALIZED_LOG%
py -3.11 -X utf8 scripts\validate_asr_completion.py --log-file "%LOG_FILE%" --normalize-log "%NORMALIZED_LOG%" >>"%VALIDATION_OUTPUT%" 2>&1
set "VALIDATION_ERR=%ERRORLEVEL%"
>>"%VALIDATION_OUTPUT%" echo [wrapper] exit_code=%VALIDATION_ERR%
echo.
type "%VALIDATION_OUTPUT%"
echo.
if not "%VALIDATION_ERR%"=="0" goto auto_resume_after_teardown

echo Strict completion validation passed; normalized persistent log is "%NORMALIZED_LOG%".
echo Validation output is preserved at "%VALIDATION_OUTPUT%".
set "CLEANUP_LOG=%NORMALIZED_LOG%.render-cleanup.log"
python -m app.cli cleanup-ignored-rendered-slices "%ROOT%" "E:\clip\a" --max-mb 5 --stable-seconds 8 >"%CLEANUP_LOG%" 2>&1
set "CLEANUP_ERR=%ERRORLEVEL%"
echo Render cleanup output: "%CLEANUP_LOG%"
type "%CLEANUP_LOG%"
type "%CLEANUP_LOG%" >>"%LOG_FILE%"
>>"%LOG_FILE%" echo [wrapper] render_cleanup_exit_code=%CLEANUP_ERR%
if not "%CLEANUP_ERR%"=="0" echo Render cleanup skipped or failed; ASR/GPT results are preserved and the workflow continues.
popd
exit /b 0

:auto_resume_after_teardown
echo Strict completion validation failed; automatically resuming once to fill gaps without waiting for a human.
echo Validation output is preserved at "%VALIDATION_OUTPUT%".
set "RESUME_LOG=%LOG_FILE%.auto_resume.log"
>"%RESUME_LOG%" echo [wrapper] auto_resume after teardown validation failure
>>"%RESUME_LOG%" echo [wrapper] command=python -m app.cli full-folder-identify "%ROOT%" --render-output-root "E:\clip\a" --models whisper_transformers:ja_760m --primary-model whisper_transformers.ja_760m --device cuda --language ja --num-workers 1 --parallel-transcribe-workers 3 --videos-per-prompt 3 %BILIUP_TITLE_V3_ARG% --remote-asr auto --remote-asr-host daily-song-list-mac --remote-asr-share 0.333 --remote-asr-model whisper_transformers:ja_760m --asr-mode all --asr-source audio_first --asr-audio-format wav
python -m app.cli full-folder-identify "%ROOT%" --render-output-root "E:\clip\a" --models whisper_transformers:ja_760m --primary-model whisper_transformers.ja_760m --device cuda --language ja --num-workers 1 --parallel-transcribe-workers 3 --videos-per-prompt 3 %BILIUP_TITLE_V3_ARG% --remote-asr auto --remote-asr-host daily-song-list-mac --remote-asr-share 0.333 --remote-asr-model whisper_transformers:ja_760m --asr-mode all --asr-source audio_first --asr-audio-format wav %EXTRA_ARGS% >>"%RESUME_LOG%" 2>&1
set "RESUME_ERR=%ERRORLEVEL%"
>>"%RESUME_LOG%" echo [wrapper] exit_code=%RESUME_ERR%
echo Auto-resume persistent log: "%RESUME_LOG%"
if "%RESUME_ERR%"=="0" goto auto_resume_ok
if "%RESUME_ERR%"=="-1073740791" goto auto_resume_validate
echo Auto-resume failed with exit code %RESUME_ERR%; notifying and keeping nonzero.
py -3.11 -X utf8 scripts\send_feishu_notice.py --log-file "%RESUME_LOG%" --exit-code %RESUME_ERR% --event "识别续跑失败"
if not "%SONG_SERCH_NO_PAUSE%"=="1" pause
popd
exit /b %RESUME_ERR%

:auto_resume_validate
echo Auto-resume also hit CUDA teardown; validating the resumed log.
set "RESUME_VALIDATE=%LOG_ROOT%\song_serch_lyrics_asr_normalize_%ROOT_TAG%_%RANDOM%_%RANDOM%.log"
py -3.11 -X utf8 scripts\validate_asr_completion.py --log-file "%RESUME_LOG%" >>"%RESUME_VALIDATE%" 2>&1
set "RESUME_VALIDATE_ERR=%ERRORLEVEL%"
if "%RESUME_VALIDATE_ERR%"=="0" goto auto_resume_ok
echo Auto-resume validation failed; notifying and keeping nonzero.
py -3.11 -X utf8 scripts\send_feishu_notice.py --log-file "%RESUME_LOG%" --exit-code %RESUME_ERR% --event "识别续跑严格校验失败"
if not "%SONG_SERCH_NO_PAUSE%"=="1" pause
popd
exit /b %RESUME_ERR%

:auto_resume_ok
set "CLEANUP_LOG=%RESUME_LOG%.render-cleanup.log"
python -m app.cli cleanup-ignored-rendered-slices "%ROOT%" "E:\clip\a" --max-mb 5 --stable-seconds 8 >"%CLEANUP_LOG%" 2>&1
set "CLEANUP_ERR=%ERRORLEVEL%"
echo Render cleanup output: "%CLEANUP_LOG%"
type "%CLEANUP_LOG%"
type "%CLEANUP_LOG%" >>"%RESUME_LOG%"
>>"%RESUME_LOG%" echo [wrapper] render_cleanup_exit_code=%CLEANUP_ERR%
if not "%CLEANUP_ERR%"=="0" echo Render cleanup skipped or failed; ASR/GPT results are preserved and the workflow continues.
echo Auto-resume succeeded; full-folder flow completed.
popd
exit /b 0
