@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"

if "%~1"=="" (
  echo Drag one or more video folders onto this file, or call it from Directory Opus with selected folders.
  echo Example:
  echo   run_folder_transcribe.bat "E:\clip\a\some_folder"
  echo   run_folder_transcribe.bat "E:\clip\a\folder1" "E:\clip\a\folder2"
  echo   run_folder_transcribe.bat --targets-file "%TEMP%\music_id_targets.txt"
  echo.
  echo This selected-folder entry refuses parent folders and folders that contain video subfolders.
  echo Use run_parent_folder_transcribe.bat only when you intentionally want to process a whole parent folder.
  echo.
  echo Directory Opus selected-folders command is installed as a VBScript button.
  echo It writes selected or dropped folders to a UTF-8 targets file to avoid path escaping issues.
  pause
  exit /b 1
)

set "TARGET_COUNT=0"
set "TARGET_LIST_FOR_LOCK=%TEMP%\music_id_targets_direct_%RANDOM%_%RANDOM%.txt"
set "TARGETS_FILE_FOR_LOCK="

if /I "%~1"=="--targets-file" (
  echo Using targets file: %~2
  set "TARGETS_FILE_FOR_LOCK=%~2"
  for /f %%C in ('find /v /c "" ^< "%~2"') do set "TARGET_COUNT=%%C"
  goto run_targets
)

:collect_targets
if "%~1"=="" goto run_targets
set "TARGET=%~1"
if not "%TARGET%"=="" if "%TARGET:~-2%"=="\." set "TARGET=%TARGET:~0,-2%"
if not "%TARGET%"=="" if "%TARGET:~-1%"=="\" set "TARGET=%TARGET:~0,-1%"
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
  echo Targets file was not created: %TARGETS_FILE_FOR_LOCK%
  pause
  exit /b 1
)
set "LOCK_ROOT=%TEMP%\music_id_local_locks"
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
  echo Duplicate batch transcription already started for the same target folders.
  echo Lock: %LOCK_DIR%
  echo Reason: %LOCK_GUARD_MESSAGE%
  echo This duplicate window will close immediately.
  exit /b 0
)
if not "%LOCK_GUARD_STATUS%"=="ACQUIRED" (
  echo.
  echo Could not create transcription lock.
  echo Lock: %LOCK_DIR%
  if not "%LOCK_GUARD_MESSAGE%"=="" echo Reason: %LOCK_GUARD_MESSAGE%
  pause
  exit /b 2
)
echo.
echo Running batch transcription for %TARGET_COUNT% folder(s), sequentially.
echo.
echo The _lyrics_compare files will be refreshed progressively while processing.
echo Each folder runs after the previous folder finishes, so GPU memory will not be used by all folders at once.
echo Inside one folder, videos run in a hidden single-video queue while this window reports progress.
echo Default hidden transcription concurrency is capped by config songfind.parallel_transcribe_workers.
echo This entry only processes videos directly under the selected folders; it refuses parent folders such as E:\clip\a.
echo.

py -3.11 -m app.cli batch-transcribe-compare %* --direct-only --no-expand-parent-folders --require-direct-videos --models whisper_transformers:ja_760m --primary-model whisper_transformers.ja_760m --device cuda --language auto --num-workers 1 --parallel-prompt-groups --no-codex-prompts --delete-small-direct-videos-mb 5 --merged-md-folders-per-file 3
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
echo Check the selected root/common parent folder for web prompt txt files.
echo Check each folder's _lyrics_compare directory for srt, screenshots, cache, and merged lyrics.
pause
