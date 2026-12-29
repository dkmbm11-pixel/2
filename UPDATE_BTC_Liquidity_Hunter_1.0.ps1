$scriptMarker='BTC_LIQUIDITY_HUNTER_UPDATER_V1'
$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12
$root=(Get-Location).Path
Write-Host ('Target install folder: '+$root) -ForegroundColor Cyan
$repo='dkmbm11-pixel/2'
$files=@(
  @{Name='Binance realtime WebSocket stream';File='realtime_stream.py';Markers=@('class BinanceRealtimeStream','SPOT_STREAM_URL','def decode_stream_message')},
  @{Name='Runtime dependencies';File='requirements.txt';Markers=@('websocket-client>=1.8','<2.0')},
  @{Name='Market data collector';File='market_data.py';Markers=@('class BinanceMarketData','def fetch_snapshot','No database','taker_ratio_usable','taker_ratio: latest sample stale (optional; not scored)')},
  @{Name='Encrypted credential store';File='credential_store.py';Markers=@('def save_api_key','def save_github_token','def load_github_token','CryptProtectData','CryptUnprotectData','github_upload_token.dpapi')},
  @{Name='GitHub diagnostic report uploader';File='github_report.py';Markers=@('def build_diagnostic_report','def upload_diagnostic_report','reports/btc-liquidity-hunter','GitHub Contents API')},
  @{Name='Signal engine';File='signal_engine.py';Markers=@('ENGINE_ID = ','def analyze_market','MIN_ENTRY_SCORE = 76','def _early_live_1m_confirmation','def _build_early_candidate','EARLY CANDIDATE','MIXED WATCH')},
  @{Name='Desktop application';File='btc_liquidity_hunter_1_0.py';Markers=@('APP_ID = "BTC_LIQUIDITY_HUNTER_1_0"','from credential_store import (','from github_report import (','EARLY WARNING · NONE','early_warning_label','def _upload_report(self)','def _upload_report_worker(self, report, token)','from market_data import BinanceMarketData','from realtime_stream import BinanceRealtimeStream','def _apply_api_key(self)','def _clear_api_key(self)','def _realtime_tick(self)','def _scan_worker(self, source)','class LiquidityHunterApp','SCAN_INTERVAL_MS = 10_000','def entry_history_file_path','def load_entry_history_file','def save_entry_history_file','def clear_entry_history_file','def _restore_entry_history_table','entry_history.csv')},
  @{Name='Offline self-test';File='self_test.py';Markers=@('class RealtimeStreamTests','test_trade_delta_sign_uses_aggressor_side','class EngineTests','test_incomplete_snapshot_never_emits_entry','test_score_components_only_use_internal_market_inputs','test_output_contains_both_sides_and_engine_version')},
  @{Name='README';File='README.md';Markers=@('No CoinGlass, browser automation, Chrome/CDP integration','Futures uses separate public routes','/market/stream','/public/stream','No SQLite, database, replay archive')},
  @{Name='Start launcher';File='START_BTC_Liquidity_Hunter_1.0.bat';Markers=@('btc_liquidity_hunter_1_0.py','import realtime_stream','import credential_store','import github_report','credential store, report uploader and Binance realtime stream OK')},
  @{Name='Updater launcher';File='UPDATE_BTC_Liquidity_Hunter_1.0.bat';Markers=@('BTC_Liquidity_Hunter_1.0.ps1')},
  @{Name='Updater script';File='UPDATE_BTC_Liquidity_Hunter_1.0.ps1';Markers=@('BTC_LIQUIDITY_HUNTER_UPDATER_V1','Binance realtime WebSocket stream','realtime_stream.py','wall_events.py')}
)
$running=@(Get-CimInstance Win32_Process | Where-Object {
  $_.Name -in @('python.exe','pythonw.exe','py.exe') -and $_.CommandLine -and
  $_.CommandLine.IndexOf($root,[StringComparison]::OrdinalIgnoreCase) -ge 0 -and
  $_.CommandLine -match 'btc_liquidity_hunter_1_0\.py'
})
if($running.Count -gt 0){ throw 'BTC Liquidity Hunter is running. Close it before updating.' }

$headers=@{'Cache-Control'='no-cache';'Pragma'='no-cache';'User-Agent'='BTC-Liquidity-Hunter-Updater'}
$cacheNonce=[guid]::NewGuid().ToString('N')
$staged=New-Object System.Collections.Generic.List[object]
try {
  foreach($item in $files){
    $url='https://raw.githubusercontent.com/'+$repo+'/main/'+[Uri]::EscapeDataString($item.File)+'?nocache='+$cacheNonce
    $temp=Join-Path $root ($item.File+'.download.tmp')
    $target=Join-Path $root $item.File
    $backup=Join-Path $root ($item.File+'.pre_update.bak')
    Write-Host ('Downloading '+$item.Name+'...')
    try {
      Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $temp -TimeoutSec 60 -Headers $headers
    } catch {
      $metaUrl='https://api.github.com/repos/'+$repo+'/contents/'+[Uri]::EscapeDataString($item.File)+'?ref=main&nocache='+$cacheNonce
      $meta=Invoke-RestMethod -Method Get -Uri $metaUrl -Headers $headers -TimeoutSec 60
      $blob=Invoke-RestMethod -Method Get -Uri ([string]$meta.git_url) -Headers $headers -TimeoutSec 60
      [IO.File]::WriteAllBytes($temp,[Convert]::FromBase64String(($blob.content -replace '\s','')))
    }
    if(-not (Test-Path -LiteralPath $temp) -or (Get-Item -LiteralPath $temp).Length -le 0){ throw ('Empty download: '+$item.File) }
    $source=[IO.File]::ReadAllText($temp)
    foreach($marker in $item.Markers){ if(-not $source.Contains($marker)){ throw ($item.File+' source validation failed: '+$marker) } }
    if($item.File -eq 'btc_liquidity_hunter_1_0.py'){
      foreach($forbidden in @('coinglass','coinglass.com','CoinGlassBrowserFeed','webbrowser','subprocess.Popen','LiquidityHeatmap/BTC')){
        if($source.IndexOf($forbidden,[StringComparison]::OrdinalIgnoreCase) -ge 0){
          throw ('Desktop application still contains retired CoinGlass/browser code: '+$forbidden)
        }
      }
    }
    $staged.Add([pscustomobject]@{Item=$item;Temp=$temp;Target=$target;Backup=$backup;HadOriginal=(Test-Path -LiteralPath $target)})
    Write-Host ($item.Name+' source validation passed') -ForegroundColor Green
  }

  foreach($entry in $staged){ if($entry.HadOriginal){ Copy-Item -LiteralPath $entry.Target -Destination $entry.Backup -Force } }
  try {
    foreach($entry in $staged){ Move-Item -LiteralPath $entry.Temp -Destination $entry.Target -Force }
    foreach($entry in $staged){
      $installed=[IO.File]::ReadAllText($entry.Target)
      foreach($marker in $entry.Item.Markers){ if(-not $installed.Contains($marker)){ throw ($entry.Item.File+' installed validation failed: '+$marker) } }
      if($entry.Item.File -eq 'btc_liquidity_hunter_1_0.py'){
        foreach($forbidden in @('coinglass','coinglass.com','CoinGlassBrowserFeed','webbrowser','subprocess.Popen','LiquidityHeatmap/BTC')){
          if($installed.IndexOf($forbidden,[StringComparison]::OrdinalIgnoreCase) -ge 0){
            throw ('Installed desktop application still contains retired CoinGlass/browser code: '+$forbidden)
          }
        }
      }
    }
  } catch {
    foreach($entry in $staged){
      if(Test-Path -LiteralPath $entry.Backup){ Move-Item -LiteralPath $entry.Backup -Destination $entry.Target -Force }
      elseif((-not $entry.HadOriginal) -and (Test-Path -LiteralPath $entry.Target)){ Remove-Item -LiteralPath $entry.Target -Force }
    }
    throw
  }
  # Stop only Chromium processes launched with the retired dedicated CoinGlass profile.
  # Do not close the user's normal Chrome/Edge windows or unrelated browser sessions.
  $legacyBrowserProcesses=@(Get-CimInstance Win32_Process | Where-Object {
    $_.Name -in @('chrome.exe','msedge.exe','chromium.exe') -and
    $_.CommandLine -and
    $_.CommandLine.IndexOf('coinglass_browser_profile',[StringComparison]::OrdinalIgnoreCase) -ge 0
  })
  foreach($browserProcess in $legacyBrowserProcesses){
    try {
      Stop-Process -Id $browserProcess.ProcessId -Force -ErrorAction Stop
      Write-Host ('Closed obsolete CoinGlass browser process PID '+$browserProcess.ProcessId) -ForegroundColor Green
    } catch {
      Write-Warning ('Could not close old CoinGlass browser PID '+$browserProcess.ProcessId+': '+$_.Exception.Message)
    }
  }
  if($legacyBrowserProcesses.Count -gt 0){ Start-Sleep -Milliseconds 700 }

  # Remove obsolete CoinGlass browser integration and its dedicated local browser profile.
    $obsoletePath=Join-Path $root 'coinglass_browser.py'
  if(Test-Path -LiteralPath $obsoletePath){
    Remove-Item -LiteralPath $obsoletePath -Force
    Write-Host 'Removed obsolete CoinGlass browser integration.' -ForegroundColor Green
  }
  $profileRoot=$env:LOCALAPPDATA
  if($profileRoot){
    $profilePath=Join-Path $profileRoot 'BTC_Liquidity_Hunter\coinglass_browser_profile'
    if(Test-Path -LiteralPath $profilePath){
      Remove-Item -LiteralPath $profilePath -Recurse -Force
      Write-Host 'Removed dedicated CoinGlass browser profile.' -ForegroundColor Green
    }
  }

  # Remove the retired Binance REST-derived Wall Events module from existing local folders.
  $obsoletePath=Join-Path $root 'wall_events.py'
  if(Test-Path -LiteralPath $obsoletePath){
    try {
      Remove-Item -LiteralPath $obsoletePath -Force
      Write-Host 'Removed obsolete wall_events.py (Binance REST-derived Wall Events disabled).' -ForegroundColor Green
    } catch {
      Write-Warning ('Could not remove obsolete wall_events.py: '+$_.Exception.Message)
    }
  }
  Write-Host 'UPDATE COMPLETED SUCCESSFULLY' -ForegroundColor Green
} catch {
  foreach($entry in $staged){ if(Test-Path -LiteralPath $entry.Temp){ Remove-Item -LiteralPath $entry.Temp -Force } }
  Write-Host ('UPDATE FAILED: '+$_.Exception.Message) -ForegroundColor Red
  exit 1
}
