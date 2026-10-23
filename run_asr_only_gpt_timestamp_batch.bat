@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
pushd "%~dp0"
set "TARGETS=%~1"
set "PUBLISH_COMMENT="
if /I "%~2"=="--publish-comment" set "PUBLISH_COMMENT=--publish-comment"
if not "%~2"=="" if /I not "%~2"=="--publish-comment" (
  echo 未知批次参数：%~2
  popd
  exit /b 2
)
if not defined TARGETS set /p "TARGETS=输入一个或多个 BV 号（逗号分隔）: "
if not defined TARGETS (
  echo BV 号不能为空。
  popd
  exit /b 2
)
py -3.11 -X utf8 -u scripts\asr_only_gpt_timestamp_batch.py "%TARGETS%" %PUBLISH_COMMENT%
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" echo 批次未全部完成。清单和分项日志保留在 run_artifacts\single_video_timestamp_batches。
popd
if not "%RESULT%"=="0" pause
exit /b %RESULT%
