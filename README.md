# BTC Liquidity Hunter 1.0

A standalone Windows desktop signal dashboard for BTCUSDT using public Binance Spot and USDⓈ-M Futures market data.

## Scope
- Binance public REST and WebSocket market data only. No CoinGlass, browser automation, Chrome/CDP integration or external Wall Events collector.
- No SQLite, database, replay archive or persistent market-data snapshots. Rolling trade buffers and the latest market snapshot stay in RAM only.
- Binance Spot uses public trade/bookTicker streams plus `btcusdt@depth@100ms`.
- USDⓈ-M Futures uses separate public routes: `/market/stream` for `aggTrade` and `/public/stream` for `bookTicker` and `depth@100ms`. Trade, top-of-book and depth freshness are tracked independently.
- Spot and Futures local order books are built from REST snapshots plus diff-depth WebSocket events. The engine checks the sequence bridge and each subsequent update chain; a sequence gap invalidates the local book and triggers re-synchronization.
- Dynamic Spot/Futures Depth, Bid/Ask quantities, spread and imbalance are calculated from sequence-synchronized RAM books over the full ±0.5% price band. REST depth snapshots remain optional diagnostics; they are not used as a substitute for a stale or unsynchronized live book.
- Realtime Delta uses actual Spot `trade` and Futures `aggTrade` events. A live signal requires each market's trade stream to be connected and fresh (10-second maximum age), with at least 3 actual trade samples in the rolling 1M and 5M windows. Closed-candle Delta is display fallback only and cannot unlock ENTRY.
- Structural REST scan every 10 seconds, plus manual Refresh. Live ticks update the dashboard but do not bypass closed-candle Entry confirmation.
- EARLY WARNING is a separate preparation-only layer: it watches 5M sweep/reclaim formation, 15M breakout proximity and early absorption using fresh 1M WebSocket Delta when available. It may show `EARLY CANDIDATE`, `STRUCTURE WATCH` or `MIXED WATCH`; it never creates an Entry, never lowers the 76-point Entry threshold and never writes to the ENTRY HISTORY CSV.
- The ENTRY HISTORY table records distinct `ENTRY READY` signals (direction, setup, Entry, SL, TP1, TP2 and score), suppresses repeated rows on 500ms UI refreshes, and persists the full history in local `entry_history.csv`. Each new row also stores `snapshot_json` captured at the signal moment: UTC capture time, Spot/Futures price, 24H change, Delta 1M/5M/15M and source/readiness, OI and recent samples, Funding and recent observations, Taker/Global/Top Trader ratios, realtime depth quantities/imbalance/spread and stream freshness, data quality/API latency, last two candles for Spot/Futures across 1D/4H/1H/15M/5M/1M, LONG/SHORT scores and signal reasons. Select a history row and press `Xem snapshot` (or double-click) to inspect and copy its JSON. Press `↑ Upload snapshot` to commit only the selected row's snapshot to `snapshots/btc-liquidity-hunter/` in the repository; upload requires confirmation and uses the separately encrypted GitHub token. Credential-like fields are filtered and known secrets redacted before upload. The full local CSV history is never uploaded automatically. The table shows the latest 100 rows while CSV retains older rows. Legacy 8-column CSV files remain readable; those old rows have no snapshot and cannot be reconstructed retrospectively. The clear button requires confirmation and deletes both the table contents and CSV file. These are signals, not executed orders.
- Scans never overlap. A Refresh pressed during a scan is queued and starts when the active scan completes.
- The desktop keeps ENTRY CORE (signal, LONG/SHORT score and ENTRY HISTORY) fixed at 650px in the main dashboard. The main window opens compact at 720px with BINANCE DATA hidden; its show/hide button expands the same dashboard to 1220px and displays BINANCE DATA on the right, then collapses it again without changing CORE width.
- Signal Mode only. No trading order endpoints are called; the app never places orders.
- The optional **Up Report** button uploads a redacted diagnostic JSON to `reports/btc-liquidity-hunter/` in this repository. Each upload creates a timestamped file; reports include data quality, REST sample/timestamp summaries, realtime status and signal diagnostics, but not API keys, GitHub tokens, full local order books or full candle history.
- First upload requires a GitHub Fine-grained Personal Access Token scoped only to this repository with **Contents: Read and write** permission. The token is encrypted locally with Windows DPAPI at `%LOCALAPPDATA%\\BTC_Liquidity_Hunter\\github_upload_token.dpapi`, separately from the Binance API key. Every upload asks for confirmation because the repository may be public.
- Binance API keys entered in the desktop app are encrypted with Windows DPAPI and saved outside the repository at `%LOCALAPPDATA%\\BTC_Liquidity_Hunter\\binance_api_key.dpapi`. The encrypted file is bound to the current Windows user; it is not uploaded, committed or synced to GitHub.
- Core public market-data endpoints work without an API key. Binance's Top Trader Account Ratio and Top Trader Position Ratio endpoints use the `X-MBX-APIKEY` header; no request signature or trading permission is needed, and the key is never used for trading.

## Inputs
Spot: closed klines (including taker-buy quote volume), 24-hour ticker and order-book snapshot.

USDⓈ-M Futures: closed klines (including taker-buy quote volume), order-book snapshot, current/history open interest, funding, mark/index price, taker buy/sell ratio and global long/short account ratio.

The Binance API key is stored separately from the RAM-only market data and is encrypted locally with Windows DPAPI. The market panel is organized into Price, Flow, Derivatives and Liquidity. It shows Spot and Futures Delta at 1M/5M/15M (1M and 5M are upgraded to live trade-stream values while fresh), Taker Buy/Sell Ratio, Mark/Index/Basis, OI changes over 5M/15M/1H, Funding, Global and Top Trader ratios, plus separate Spot/Futures best bid/ask, ±0.5% depth quantities, imbalance and spread.

OI 15M/1H changes are calculated from 5-minute Open Interest History samples (13 points requested for an approximately one-hour comparison). Taker Ratio, Global Long/Short and (when configured) both Top Trader ratios retain 13 five-minute samples and expose current, 15M and 1H changes. Funding is compared across actual Binance funding observations; no artificial 15M/1H funding samples are generated.

Optional context data: Taker Buy/Sell Ratio and Top Trader Account/Position Ratios. Taker Ratio is used only when its 13-sample series is complete and its latest timestamp is fresh (no older than 10 minutes); missing, partial, stale or timestamp-invalid Taker data is excluded from scoring and shown as an optional warning, never blocking otherwise valid core REST data. Top Trader endpoints are fetched only when `BINANCE_API_KEY` is configured because they use the `X-MBX-APIKEY` header; missing, partial, stale or failed Top Trader responses are also optional and do not mark core Binance data incomplete or lock ENTRY.

The engine evaluates closed candles across 1D/4H/1H/15M/5M/1M, realtime Spot/Futures taker Delta, OI trends, Funding observations, fresh and fully sampled Taker Ratio when available, Global Long/Short and Top Trader trends, plus sequence-synchronized dynamic Spot/Futures depth. ENTRY is locked unless REST required datasets meet minimum sample and timestamp checks, both realtime trade streams pass freshness/sample-count checks, and both live order books are synchronized, fresh and cover the full ±0.5% range. API errors, missing samples and stale timestamps are recorded in the data-quality report. Optional ticker, REST depth snapshots and Top Trader (including permission errors, partial history or stale Top Trader samples) are reported separately and do not masquerade as valid live inputs or block otherwise complete core Binance data.

TP1 and TP2 are model targets at 1.5R and 2.5R from the proposed structural stop. They are estimates, not guaranteed execution prices.

## Windows
1. Extract the repository contents into a dedicated folder, separate from Binance 1.0.
2. Run `START_BTC_Liquidity_Hunter_1.0.bat`.
3. To update later, close the application and run `UPDATE_BTC_Liquidity_Hunter_1.0.bat`.

The updater downloads one consistent GitHub ZIP snapshot and reads `update_manifest.json`; it does not validate dozens of hard-coded source text markers. It stages every required file, checks Python syntax, runs offline self-tests when the local dependencies are available, backs up the previous files to `update_backups`, and rolls back replacements if an install step fails. The local `entry_history.csv`, DPAPI credentials in `%LOCALAPPDATA%\BTC_Liquidity_Hunter`, and uploaded reports are not part of the update payload.

Requires Python 3.11–3.14 64-bit with Tcl/Tk enabled. The launcher installs `websocket-client` from `requirements.txt` for the public Binance WebSocket streams. No browser is required.

## Optional Top Trader API key
Press `Hiện BINANCE DATA` to expand the dashboard and display the market-data panel on the right, then enter the key in the compact `API KEY · TOP TRADER` row and press `Lưu`. Use `Hiện` to reveal the key or `Ẩn` to mask it again. The app encrypts it with Windows DPAPI and saves it to `%LOCALAPPDATA%\\BTC_Liquidity_Hunter\\binance_api_key.dpapi`; the key is automatically decrypted for the same Windows user when the app next starts. Use `Xóa key` to remove both the in-memory key and the encrypted file. If Windows is reinstalled, the Windows user profile changes, or DPAPI cannot decrypt the file, enter the key again. The optional `BINANCE_API_KEY` environment variable remains supported as a fallback when no saved key exists.

Top Trader Account Ratio and Position Ratio requests use the API key header but are not signed requests. Use a key with no trading or withdrawal permissions. All other listed public market-data endpoints continue to work without this key.

## Upload report
Press **↑ Up Report** after a successful scan. On first use, enter a GitHub Fine-grained Personal Access Token scoped to this repository with **Contents: Read and write** permission. The token is stored separately from the Binance key using Windows DPAPI. Confirm each upload; diagnostic JSON files are committed under `reports/btc-liquidity-hunter/` and can be publicly visible. The report contains diagnostic summaries only, not complete candle history, raw order-book levels, Binance API keys or GitHub credentials.

## Upload selected ENTRY snapshot
Select a row in ENTRY HISTORY and press **↑ Upload snapshot**. Only the selected ENTRY metadata and its captured market snapshot are committed to `snapshots/btc-liquidity-hunter/`; the complete local CSV history is not uploaded. Each upload creates a timestamped JSON file. Confirmation is required because repository contents may be public. The uploader strips credential-like fields and redacts the configured Binance API key and GitHub token before serialization.

To create the token, open GitHub Settings → Developer settings → Fine-grained personal access tokens. Limit repository access to `dkmbm11-pixel/2` and grant only **Contents: Read and write**.

## Validation
Run: `python -m unittest self_test`

The offline tests validate signal safety, realtime Delta thresholds, Spot/Futures diff-depth sequence handling and gap recovery, derivative history calculations, minimum sample checks, timestamp freshness and Entry locks. Binance WebSocket streams are public market-data feeds only and never place orders. Trade, bookTicker and diff-depth channels have independent connection and freshness status; each is stale after 10 seconds without its own messages. USDⓈ-M Futures `aggTrade` uses the `/market` route; `bookTicker` and `depth@100ms` use `/public`.

The app is a research/signal tool, not investment advice or an automated execution system.
