@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"

if "%~1"=="" (
  echo Drag one or more video files onto this file, or call it from Directory Opus with selected video files.
  echo Example:
  echo   run_files_transcribe.bat "E:\clip\a\song1.mp4" "E:\clip\a\song2.mp4"
  echo   run_files_transcribe.bat --targets-file "%TEMP%\music_id_file_targets.txt"
  pause
  exit /b 1
)

set "TARGET_COUNT=0"
set "TARGET_LIST_FOR_LOCK=%TEMP%\music_id_file_targets_direct_%RANDOM%_%RANDOM%.txt"
set "TARGETS_FILE_FOR_LOCK="

if /I "%~1"=="--targets-file" (
  echo Using file targets: %~2
  set "TARGETS_FILE_FOR_LOCK=%~2"
  for /f %%C in ('find /v /c "" ^< "%~2"') do set "TARGET_COUNT=%%C"
  goto run_targets
)

:collect_targets
if "%~1"=="" goto run_targets
set "TARGET=%~1"
if not "%TARGET%"=="" if "%TARGET:~-2%"=="\." set "TARGET=%TARGET:~0,-2%"
if "%TARGET%"=="" goto next_target
set /a TARGET_COUNT+=1
echo([%TARGET_COUNT%] %TARGET%
>>"%TARGET_LIST_FOR_LOCK%" echo(%TARGET%

:next_target
shift
goto collect_targets

:run_targets
if "%TARGETS_FILE_FOR_LOCK%"=="" set "TARGETS_FILE_FOR_LOCK=%TARGET_LIST_FOR_LOCK%"
if not exist "%TARGETS_FILE_FOR_LOCK%" (
  echo File targets list was not created: %TARGETS_FILE_FOR_LOCK%
  pause
  exit /b 1
)

set "LOCK_ROOT=%TEMP%\music_id_local_file_locks"
if not exist "%LOCK_ROOT%" mkdir "%LOCK_ROOT%" >nul 2>nul
set "LOCK_KEY="
for /f "usebackq delims=" %%H in (`powershell -NoProfile -ExecutionPolicy Bypass -Command "& { param([string]$p) $sha=[System.Security.Cryptography.SHA1]::Create(); $fs=[System.IO.File]::OpenRead($p); try { [BitConverter]::ToString($sha.ComputeHash($fs)).Replace('-','') } finally { $fs.Dispose() } }" "%TARGETS_FILE_FOR_LOCK%"`) do set "LOCK_KEY=%%H"
if "%LOCK_KEY%"=="" set "LOCK_KEY=unknown_%RANDOM%_%RANDOM%"
set "LOCK_DIR=%LOCK_ROOT%\%LOCK_KEY%"
set "LOCK_GUARD_STATUS="
set "LOCK_GUARD_MESSAGE="
for /f "usebackq tokens=1,* delims=|" %%A in (`powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\transcribe_lock_guard.ps1" -LockDir "%LOCK_DIR%" -TargetsFile "%TARGETS_FILE_FOR_LOCK%"`) do (
  set "LOCK_GUARD_STATUS=%%A"
  set "LOCK_GUARD_MESSAGE=%%B"
)
if "%LOCK_GUARD_STATUS%"=="DUPLICATE" (
  echo.
  echo Duplicate single-file transcription already started for the same video files.
  echo Lock: %LOCK_DIR%
  echo Reason: %LOCK_GUARD_MESSAGE%
  echo This duplicate window will close immediately.
  exit /b 0
)
if not "%LOCK_GUARD_STATUS%"=="ACQUIRED" (
  echo.
  echo Could not create single-file transcription lock.
  echo Lock: %LOCK_DIR%
  if not "%LOCK_GUARD_MESSAGE%"=="" echo Reason: %LOCK_GUARD_MESSAGE%
  pause
  exit /b 2
)

echo.
echo Running single-song transcription for %TARGET_COUNT% file(s).
echo.
echo Output prompt will be written next to the selected files' common parent folder.
echo The prompt asks web AI to return plain title - artist lines without numbering.
echo.

py -3.11 -m app.cli transcribe-files-compare %* --models whisper_transformers:ja_760m --primary-model whisper_transformers.ja_760m --device cuda --language auto --num-workers 1 --no-codex-prompts
set "EXIT_CODE=%ERRORLEVEL%"
if not "%EXIT_CODE%"=="0" (
  echo.
  echo Failed with exit code %EXIT_CODE%.
  rmdir /s /q "%LOCK_DIR%" >nul 2>nul
  if exist "%TARGET_LIST_FOR_LOCK%" del "%TARGET_LIST_FOR_LOCK%" >nul 2>nul
  pause
  exit /b %EXIT_CODE%
)

rmdir /s /q "%LOCK_DIR%" >nul 2>nul
if exist "%TARGET_LIST_FOR_LOCK%" del "%TARGET_LIST_FOR_LOCK%" >nul 2>nul
echo.
echo Finished.
echo Check the single-song prompt txt next to the selected files.
echo Internal files are under _single_song_compare.
pause
