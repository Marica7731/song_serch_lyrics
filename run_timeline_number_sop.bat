@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "TIMELINE_COPY_SUPERVISION_PROMPT=1"
pushd "%~dp0" || exit /b 1

set "LOG_DIR=G:\codex-work\_timeline_sop_runs"
if not exist "%LOG_DIR%" mkdir "%LOG_DIR%" >nul 2>&1
set "CONSOLE_LOG=%LOG_DIR%\dopus_launcher_console.log"
>>"%CONSOLE_LOG%" echo [%DATE% %TIME%] status=launcher_started timeline_spec="%~1"
echo [%DATE% %TIME%] 时间线 SOP 已启动：%~1

if "%~1"=="" (
  echo Usage: run_timeline_number_sop.bat TIMELINE_SPEC
  echo Example: 23 or 18-21 or 18,20,23
  >>"%CONSOLE_LOG%" echo [%DATE% %TIME%] status=launcher_failed reason=missing_timeline_spec
  echo Persistent log: %CONSOLE_LOG%
  popd
  exit /b 2
)

set "RESUME_LATEST=0"
set "AUTO_RESUME_ATTEMPTS=0"
if "%TIMELINE_RESUME_LATEST%"=="1" set "RESUME_LATEST=1"
if defined TIMELINE_LAUNCHER_ID (
  set "LAUNCHER_ID=%TIMELINE_LAUNCHER_ID%"
) else (
  set "LAUNCHER_ID=%RANDOM%-%RANDOM%-%RANDOM%"
)
>>"%CONSOLE_LOG%" echo [%DATE% %TIME%] status=launcher_identity launcher_id=%LAUNCHER_ID% resume_latest=%RESUME_LATEST%
:run_timeline_sop
if "%RESUME_LATEST%"=="1" (
  >>"%CONSOLE_LOG%" echo [%DATE% %TIME%] status=automatic_resume_attempt timeline_spec="%~1"
  py -3.11 -X utf8 -u scripts\timeline_console_tee.py --log-file "%CONSOLE_LOG%" --timeline-spec "%~1" --launcher-id "%LAUNCHER_ID%" --resume-latest
) else (
  py -3.11 -X utf8 -u scripts\timeline_console_tee.py --log-file "%CONSOLE_LOG%" --timeline-spec "%~1" --launcher-id "%LAUNCHER_ID%"
)
set "ERR=%ERRORLEVEL%"
if "%ERR%"=="0" goto timeline_sop_complete
if "%ERR%"=="75" goto timeline_sop_no_checkpoint
if "%ERR%"=="76" goto timeline_sop_manual_review
if "%ERR%"=="9009" goto timeline_sop_terminal
set /a AUTO_RESUME_ATTEMPTS+=1
set "RESUME_LATEST=1"
echo [%DATE% %TIME%] 自动恢复中：exit_code=%ERR%；保留原检查点，立即续跑。
>>"%CONSOLE_LOG%" echo [%DATE% %TIME%] status=automatic_resume_scheduled exit_code=%ERR% attempt=%AUTO_RESUME_ATTEMPTS% retry_policy=immediate_unbounded_checkpoint_recovery retry_after_seconds=0
goto run_timeline_sop

:timeline_sop_complete
>>"%CONSOLE_LOG%" echo [%DATE% %TIME%] status=launcher_terminal exit_code=%ERR% timeline_spec="%~1"
echo [%DATE% %TIME%] 时间线 SOP 结束：exit_code=%ERR%；日志：%CONSOLE_LOG%
popd
exit /b %ERR%
:timeline_sop_no_checkpoint
>>"%CONSOLE_LOG%" echo [%DATE% %TIME%] status=launcher_terminal_no_checkpoint exit_code=%ERR% reason=no_matching_saved_batch timeline_spec="%~1"
echo [%DATE% %TIME%] 没有可续跑的检查点；为避免重复创建生产批次而停止。日志：%CONSOLE_LOG%
popd
exit /b %ERR%

:timeline_sop_manual_review
>>"%CONSOLE_LOG%" echo [%DATE% %TIME%] status=launcher_terminal_manual_review exit_code=%ERR% reason=terminal_ambiguous_external_action timeline_spec="%~1"
echo [%DATE% %TIME%] 存在状态不明且不可安全重试的外部动作；批次保留为未完成并停止自动重发。请核对原回执后再决定下一步。日志：%CONSOLE_LOG%
popd
exit /b %ERR%

:timeline_sop_terminal
>>"%CONSOLE_LOG%" echo [%DATE% %TIME%] status=launcher_terminal exit_code=%ERR% timeline_spec="%~1"
echo [%DATE% %TIME%] 时间线 SOP 启动器无法运行：exit_code=%ERR%；日志：%CONSOLE_LOG%
popd
exit /b %ERR%
