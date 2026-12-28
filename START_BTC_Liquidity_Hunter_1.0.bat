@echo off
setlocal EnableExtensions
cd /d "%~dp0"
chcp 65001 >nul
title BTC Liquidity Hunter 1.0

set "APP=%~dp0btc_liquidity_hunter_1_0.py"
set "PYEXE="

if not exist "%APP%" (
  echo [ERROR] Missing btc_liquidity_hunter_1_0.py.
  pause
  exit /b 1
)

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

if not defined PYEXE (
  where python >nul 2>&1
  if not errorlevel 1 (
    python -c "import sys,struct; v=sys.version_info; raise SystemExit(0 if struct.calcsize('P')==8 and (3,11)<=v[:2]<(3,15) else 1)" >nul 2>&1
    if not errorlevel 1 (
      for /f "delims=" %%P in ('python -c "import sys;print(sys.executable)"') do set "PYEXE=%%P"
    )
  )
)

if not defined PYEXE (
  echo [ERROR] Python 3.11-3.14 64-bit was not found.
  echo Install Python from python.org with Tcl/Tk enabled.
  pause
  exit /b 1
)

echo ============================================================
echo              BTC LIQUIDITY HUNTER 1.0
echo ============================================================
echo Python: %PYEXE%
"%PYEXE%" --version || goto :fail
"%PYEXE%" -m pip install --disable-pip-version-check -r requirements.txt || goto :fail
"%PYEXE%" -c "import tkinter; import urllib.request; import coinglass_browser; import websocket; import realtime_stream; print('Tkinter, CoinGlass and realtime stream OK')" || goto :fail
"%PYEXE%" -m unittest self_test || goto :fail
echo.
echo Starting Signal Mode with Binance API + CoinGlass BTC Orderbook page...
echo CoinGlass page: https://www.coinglass.com/LiquidityHeatmap/BTC
echo Market snapshots: RAM-only   Database: NONE   Auto Trade: DISABLED
echo.
"%PYEXE%" "%APP%"
set "APP_EXIT=%ERRORLEVEL%"
if not "%APP_EXIT%"=="0" (
  echo.
  echo [WARNING] App exited with code %APP_EXIT%.
  pause
)
exit /b %APP_EXIT%

:fail
echo.
echo [ERROR] Startup checks failed.
pause
exit /b 1
