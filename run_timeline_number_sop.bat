@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
pushd "%~dp0" || exit /b 1

if "%~1"=="" (
  echo Usage: run_timeline_number_sop.bat TIMELINE_SPEC
  echo Example: 23 or 18-21 or 18,20,23
  popd
  exit /b 2
)

py -3.11 -X utf8 scripts\timeline_number_sop.py --timeline-spec "%~1"
set "ERR=%ERRORLEVEL%"
popd
exit /b %ERR%
