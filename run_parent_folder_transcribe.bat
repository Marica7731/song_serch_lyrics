@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

if "%~1"=="" (
  echo Drag one or more parent folders onto this file only when you intentionally want to process all first-level video folders under them.
  echo Example:
  echo   run_parent_folder_transcribe.bat "E:\clip\a"
  echo.
  echo This is the broad parent-folder entry. For normal selected video folders, use run_folder_transcribe.bat instead.
  pause
  exit /b 1
)

set "TARGET_ARGS="
set "TARGET_COUNT=0"

:collect_targets
if "%~1"=="" goto run_targets
set "TARGET=%~1"
if not "%TARGET%"=="" if "%TARGET:~-2%"=="\." set "TARGET=%TARGET:~0,-2%"
if not "%TARGET%"=="" if "%TARGET:~-1%"=="\" set "TARGET=%TARGET:~0,-1%"
if "%TARGET%"=="" goto next_target
set /a TARGET_COUNT+=1
set TARGET_ARGS=%TARGET_ARGS% "%TARGET%"
echo [%TARGET_COUNT%] %TARGET%

:next_target
shift
goto collect_targets

:run_targets
echo.
echo Running broad parent-folder transcription for %TARGET_COUNT% folder(s), sequentially.
echo.
echo Parent folders may expand into first-level video folders, for example E:\clip\a may process many child folders.
echo Use this only when that is intentional.
echo.

py -3.11 -m app.cli batch-transcribe-compare %TARGET_ARGS% --recursive --models whisper_transformers:ja_760m --primary-model whisper_transformers.ja_760m --device cuda --language auto --num-workers 1 --parallel-prompt-groups

echo.
echo Finished.
echo Check the parent/common root folder for web prompt txt files.
pause
