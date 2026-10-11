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

py -3.11 -X utf8 -u scripts\timeline_console_tee.py --log-file "%CONSOLE_LOG%" --timeline-spec "%~1"
set "ERR=%ERRORLEVEL%"
>>"%CONSOLE_LOG%" echo [%DATE% %TIME%] status=launcher_terminal exit_code=%ERR% timeline_spec="%~1"
echo [%DATE% %TIME%] 时间线 SOP 结束：exit_code=%ERR%；日志：%CONSOLE_LOG%
popd
exit /b %ERR%
