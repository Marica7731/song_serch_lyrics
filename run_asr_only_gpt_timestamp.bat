@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"
set /p "BVID=输入 Bilibili BV 号: "
if not defined BVID (
  echo BV 号不能为空。
  pause
  exit /b 2
)
py -3.11 "%~dp0scripts\asr_only_gpt_timestamp.py" "%BVID%"
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" echo 流程未完成。请使用同一 BV 号重跑以续跑已完成检查点。
pause
exit /b %RESULT%
