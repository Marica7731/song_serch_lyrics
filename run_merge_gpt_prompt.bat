@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"

if "%~1"=="" (
  echo Drag prompt/timeline files onto this file, or call it from Directory Opus with selected files.
  echo Supported: .md .txt .edl .ale
  echo Example:
  echo   run_merge_gpt_prompt.bat --targets-file "%TEMP%\music_id_prompt_targets.txt"
  pause
  exit /b 1
)

echo.
echo Merging prompt/timeline files into one web GPT prompt.
echo.

py -3.11 -m app.cli merge-gpt-prompt %*
set "EXIT_CODE=%ERRORLEVEL%"
if not "%EXIT_CODE%"=="0" (
  echo.
  echo Failed with exit code %EXIT_CODE%.
  pause
  exit /b %EXIT_CODE%
)

echo.
echo Finished. Check the output path printed above.
pause
