$scriptMarker='BTC_LIQUIDITY_HUNTER_UPDATER_V1'
$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12
$root=(Get-Location).Path
$repo='dkmbm11-pixel/2'
$files=@(
  @{Name='Binance realtime WebSocket stream';File='realtime_stream.py';Markers=@('class BinanceRealtimeStream','SPOT_STREAM_URL','def decode_stream_message')},
  @{Name='Runtime dependencies';File='requirements.txt';Markers=@('websocket-client>=1.8','<2.0')},
  @{Name='CoinGlass browser feed';File='coinglass_browser.py';Markers=@('class CoinGlassBrowserFeed','COINGLASS_URL =','def parse_visible_summary','def parse_visible_wall_events','def wall_events_snapshot(self)','_WALL_EVENTS_READ_SCRIPT')},
  @{Name='Market data collector';File='market_data.py';Markers=@('class BinanceMarketData','def fetch_snapshot','No database')},
  @{Name='Signal engine';File='signal_engine.py';Markers=@('ENGINE_ID = ','def analyze_market','MIN_ENTRY_SCORE = 76')},
  @{Name='Desktop application';File='btc_liquidity_hunter_1_0.py';Markers=@('APP_ID = "BTC_LIQUIDITY_HUNTER_1_0"','from coinglass_browser import CoinGlassBrowserFeed','from realtime_stream import BinanceRealtimeStream','def _realtime_tick(self)','self.cg_wall_tree = ttk.Treeview','def _render_coinglass_wall_events(self, payload)','class LiquidityHunterApp','SCAN_INTERVAL_MS = 60_000')},
  @{Name='Offline self-test';File='self_test.py';Markers=@('class RealtimeStreamTests','test_trade_delta_sign_uses_aggressor_side','class EngineTests','test_incomplete_snapshot_never_emits_entry','test_coinglass_visible_summary_extracts_metrics','test_coinglass_wall_events_parser_keeps_only_explicit_event_rows')},
  @{Name='README';File='README.md';Markers=@('LiquidityHeatmap/BTC','This is the only source used for Wall Events; the app does not derive, infer or display Wall Events from Binance REST snapshots')},
  @{Name='Start launcher';File='START_BTC_Liquidity_Hunter_1.0.bat';Markers=@('btc_liquidity_hunter_1_0.py','coinglass_browser','LiquidityHeatmap/BTC')},
  @{Name='Updater launcher';File='UPDATE_BTC_Liquidity_Hunter_1.0.bat';Markers=@('BTC_Liquidity_Hunter_1.0.ps1')},
  @{Name='Updater script';File='UPDATE_BTC_Liquidity_Hunter_1.0.ps1';Markers=@('BTC_LIQUIDITY_HUNTER_UPDATER_V1','CoinGlass browser feed','coinglass_browser.py','wall_events.py')}
)
$running=@(Get-CimInstance Win32_Process | Where-Object {
  $_.Name -in @('python.exe','pythonw.exe','py.exe') -and $_.CommandLine -and
  $_.CommandLine.IndexOf($root,[StringComparison]::OrdinalIgnoreCase) -ge 0 -and
  $_.CommandLine -match 'btc_liquidity_hunter_1_0\.py'
})
if($running.Count -gt 0){ throw 'BTC Liquidity Hunter is running. Close it before updating.' }

$headers=@{'Cache-Control'='no-cache';'Pragma'='no-cache';'User-Agent'='BTC-Liquidity-Hunter-Updater'}
$staged=New-Object System.Collections.Generic.List[object]
try {
  foreach($item in $files){
    $url='https://raw.githubusercontent.com/'+$repo+'/main/'+[Uri]::EscapeDataString($item.File)
    $temp=Join-Path $root ($item.File+'.download.tmp')
    $target=Join-Path $root $item.File
    $backup=Join-Path $root ($item.File+'.pre_update.bak')
    Write-Host ('Downloading '+$item.Name+'...')
    try {
      Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $temp -TimeoutSec 60 -Headers $headers
    } catch {
      $metaUrl='https://api.github.com/repos/'+$repo+'/contents/'+[Uri]::EscapeDataString($item.File)+'?ref=main'
      $meta=Invoke-RestMethod -Method Get -Uri $metaUrl -Headers $headers -TimeoutSec 60
      $blob=Invoke-RestMethod -Method Get -Uri ([string]$meta.git_url) -Headers $headers -TimeoutSec 60
      [IO.File]::WriteAllBytes($temp,[Convert]::FromBase64String(($blob.content -replace '\s','')))
    }
    if(-not (Test-Path -LiteralPath $temp) -or (Get-Item -LiteralPath $temp).Length -le 0){ throw ('Empty download: '+$item.File) }
    $source=[IO.File]::ReadAllText($temp)
    foreach($marker in $item.Markers){ if(-not $source.Contains($marker)){ throw ($item.File+' source validation failed: '+$marker) } }
    $staged.Add([pscustomobject]@{Item=$item;Temp=$temp;Target=$target;Backup=$backup;HadOriginal=(Test-Path -LiteralPath $target)})
    Write-Host ($item.Name+' source validation passed') -ForegroundColor Green
  }

  foreach($entry in $staged){ if($entry.HadOriginal){ Copy-Item -LiteralPath $entry.Target -Destination $entry.Backup -Force } }
  try {
    foreach($entry in $staged){ Move-Item -LiteralPath $entry.Temp -Destination $entry.Target -Force }
    foreach($entry in $staged){
      $installed=[IO.File]::ReadAllText($entry.Target)
      foreach($marker in $entry.Item.Markers){ if(-not $installed.Contains($marker)){ throw ($entry.Item.File+' installed validation failed: '+$marker) } }
    }
  } catch {
    foreach($entry in $staged){
      if(Test-Path -LiteralPath $entry.Backup){ Move-Item -LiteralPath $entry.Backup -Destination $entry.Target -Force }
      elseif((-not $entry.HadOriginal) -and (Test-Path -LiteralPath $entry.Target)){ Remove-Item -LiteralPath $entry.Target -Force }
    }
    throw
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
