@echo off
setlocal EnableExtensions EnableDelayedExpansion
title BTC Liquidity Hunter 1.0 - Update
pushd "%~dp0"
set "BTC_LH_INSTALL_ROOT=%~dp0"

echo ============================================================
echo            BTC LIQUIDITY HUNTER 1.0 - UPDATE
echo ============================================================
echo Close BTC Liquidity Hunter before updating.
echo The updater downloads one consistent GitHub snapshot.
echo Existing app files are backed up before replacement.
echo Local API keys, GitHub tokens and ENTRY history are preserved.
echo.

rem Select Python with the same checks used by START and pass its exact path to PowerShell.
set "PYEXE="
where py >nul 2>&1
if not errorlevel 1 (
  for %%V in (3.14 3.13 3.12 3.11) do (
    if not defined PYEXE (
      py -%%V -c "import sys,struct; raise SystemExit(0 if struct.calcsize('P')==8 else 1)" >nul 2>&1
      if not errorlevel 1 (
        for /f "delims=" %%P in ('py -%%V -c "import sys;print(sys.executable)"') do set "PYEXE=%%P"
      )
    )
  )
)

rem Direct per-user Python 3.13 fallback; START already uses this install location.
if not defined PYEXE if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" (
  "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" -c "import sys,struct; v=sys.version_info; raise SystemExit(0 if struct.calcsize('P')==8 and (3,11)<=v[:2]<(3,15) else 1)" >nul 2>&1
  if not errorlevel 1 set "PYEXE=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
)

if not defined PYEXE (
  where python >nul 2>&1
  if not errorlevel 1 (
    python -c "import sys,struct; v=sys.version_info; raise SystemExit(0 if struct.calcsize('P')==8 and (3,11)<=v[:2]<(3,15) else 1)" >nul 2>&1
    if not errorlevel 1 (
      for /f "delims=" %%P in ('python -c "import sys;print(sys.executable)"') do set "PYEXE=%%P"
    )
  )
)

if defined PYEXE set "BTC_LH_PYTHON_EXE=!PYEXE!"
if defined PYEXE echo Python selected for updater: !PYEXE!
if not defined PYEXE echo [INFO] Python not found by launcher checks. PowerShell will try fallback discovery.
echo.

if not exist "%~dp0UPDATE_BTC_Liquidity_Hunter_1.0.ps1" (
  echo [ERROR] The PowerShell updater file is missing.
  goto :update_failed
)

powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0UPDATE_BTC_Liquidity_Hunter_1.0.ps1" -InstallRoot "%~dp0"
set "UPDATE_EXIT=%ERRORLEVEL%"
if not "%UPDATE_EXIT%"=="0" goto :update_failed

echo.
echo UPDATE COMPLETED. Previous files are saved under update_backups.
echo Run START_BTC_Liquidity_Hunter_1.0.bat to open the app.
pause
popd
exit /b 0

:update_failed
echo.
echo [ERROR] The updater reported a failure. Check its message above.
pause
popd
exit /b 1
