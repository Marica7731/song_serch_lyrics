@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
pushd "%~dp0" || exit /b 1

if "%~1"=="" (
  echo Usage: run_timeline_number_sop.bat TIMELINE_NUMBER
  popd
  exit /b 2
)

py -3.11 -X utf8 scripts\timeline_number_sop.py --timeline-number "%~1"
set "ERR=%ERRORLEVEL%"
popd
exit /b %ERR%
