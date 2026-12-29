@echo off
setlocal EnableExtensions
title BTC Liquidity Hunter 1.0 - Update
pushd "%~dp0"

echo ============================================================
echo            BTC LIQUIDITY HUNTER 1.0 - UPDATE
echo ============================================================
echo This updates only the separate BTC Liquidity Hunter folder.
echo Close BTC Liquidity Hunter before updating.
echo No database will be created or downloaded.
echo.

powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; $nonce=[guid]::NewGuid().ToString('N'); $url='https://raw.githubusercontent.com/dkmbm11-pixel/2/main/UPDATE_BTC_Liquidity_Hunter_1.0.ps1?nocache='+$nonce; $dest=Join-Path $env:TEMP 'BTC_Liquidity_Hunter_Update.bootstrap.ps1'; $headers=@{'Cache-Control'='no-cache';'Pragma'='no-cache';'User-Agent'='BTC-Liquidity-Hunter-Updater'}; Invoke-WebRequest -UseBasicParsing -Uri $url -Headers $headers -OutFile $dest -TimeoutSec 60; $script=[IO.File]::ReadAllText($dest); if(-not $script.Contains('BTC_LIQUIDITY_HUNTER_UPDATER_V1')){throw 'Updater marker validation failed'}; & powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File $dest; exit $LASTEXITCODE"
if errorlevel 1 (
  echo.
  echo [ERROR] Update failed. Read the error above.
  pause
  popd
  exit /b 1
)

echo.
echo UPDATE COMPLETED. Run START_BTC_Liquidity_Hunter_1.0.bat to open the app.
pause
popd
exit /b 0
