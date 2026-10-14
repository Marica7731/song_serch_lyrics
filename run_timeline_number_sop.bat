@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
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
if "%ERR%"=="9009" goto timeline_sop_terminal
set "RESUME_LATEST=1"
echo [%DATE% %TIME%] 自动恢复中：exit_code=%ERR%；保留原检查点，5秒后续跑。
>>"%CONSOLE_LOG%" echo [%DATE% %TIME%] status=automatic_resume_scheduled exit_code=%ERR% retry_after_seconds=5
timeout /t 5 /nobreak >nul
goto run_timeline_sop

:timeline_sop_complete
>>"%CONSOLE_LOG%" echo [%DATE% %TIME%] status=launcher_terminal exit_code=%ERR% timeline_spec="%~1"
echo [%DATE% %TIME%] 时间线 SOP 结束：exit_code=%ERR%；日志：%CONSOLE_LOG%
popd
exit /b %ERR%

:timeline_sop_no_checkpoint
echo [%DATE% %TIME%] 本轮尚无已保存检查点，5秒后从入口自动重试；日志：%CONSOLE_LOG%
>>"%CONSOLE_LOG%" echo [%DATE% %TIME%] status=automatic_restart_scheduled reason=no_checkpoint_for_launcher launcher_id=%LAUNCHER_ID% retry_after_seconds=5 timeline_spec="%~1"
set "RESUME_LATEST=0"
timeout /t 5 /nobreak >nul
goto run_timeline_sop

:timeline_sop_terminal
>>"%CONSOLE_LOG%" echo [%DATE% %TIME%] status=launcher_terminal exit_code=%ERR% timeline_spec="%~1"
echo [%DATE% %TIME%] 时间线 SOP 启动器无法运行：exit_code=%ERR%；日志：%CONSOLE_LOG%
popd
exit /b %ERR%
