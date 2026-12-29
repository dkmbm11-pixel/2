@echo off
setlocal EnableExtensions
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

powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; $root=$env:BTC_LH_INSTALL_ROOT; if([string]::IsNullOrWhiteSpace($root)){throw 'Install folder is missing'}; $work=Join-Path $env:TEMP ('BTC_LH_Bootstrap_'+[guid]::NewGuid().ToString('N')); New-Item -ItemType Directory -Path $work -Force | Out-Null; $dest=Join-Path $work 'UPDATE_BTC_Liquidity_Hunter_1.0.ps1'; $archive=Join-Path $work 'repository.zip'; $headers=@{'Cache-Control'='no-cache';'Pragma'='no-cache';'User-Agent'='BTC-Liquidity-Hunter-Updater'}; $nonce=[guid]::NewGuid().ToString('N'); $archiveArg=@(); try { try { $url='https://raw.githubusercontent.com/dkmbm11-pixel/2/main/UPDATE_BTC_Liquidity_Hunter_1.0.ps1?nocache='+$nonce; Invoke-WebRequest -UseBasicParsing -Uri $url -Headers $headers -OutFile $dest -TimeoutSec 60; $script=[IO.File]::ReadAllText($dest); if(-not $script.Contains('BTC_LIQUIDITY_HUNTER_UPDATER_V2')){throw 'Bootstrap script version check failed'} } catch { if(Test-Path -LiteralPath $dest){Remove-Item -LiteralPath $dest -Force}; $zipUrl='https://codeload.github.com/dkmbm11-pixel/2/zip/refs/heads/main?nocache='+$nonce; Invoke-WebRequest -UseBasicParsing -Uri $zipUrl -Headers $headers -OutFile $archive -TimeoutSec 120; $extract=Join-Path $work 'bootstrap_extract'; Expand-Archive -LiteralPath $archive -DestinationPath $extract -Force; $folder=Get-ChildItem -LiteralPath $extract -Directory | Select-Object -First 1; if(-not $folder){throw 'Could not extract updater bootstrap'}; Copy-Item -LiteralPath (Join-Path $folder.FullName 'UPDATE_BTC_Liquidity_Hunter_1.0.ps1') -Destination $dest -Force; $archiveArg=@('-ArchivePath',$archive) }; $runArgs=@('-NoLogo','-NoProfile','-ExecutionPolicy','Bypass','-File',$dest,'-InstallRoot',$root); $runArgs+=$archiveArg; & powershell.exe @runArgs; $code=$LASTEXITCODE } finally { if(Test-Path -LiteralPath $work){Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue} }; exit $code"
if errorlevel 1 (
  echo.
  echo [ERROR] Update failed. The previous application files have been kept or restored.
  echo Read the error above, then send the full error message.
  pause
  popd
  exit /b 1
)

echo.
echo UPDATE COMPLETED. Previous files are saved under update_backups.
echo Run START_BTC_Liquidity_Hunter_1.0.bat to open the app.
pause
popd
exit /b 0
