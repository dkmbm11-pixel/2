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
- Structural REST scan every 60 seconds, plus manual Refresh. Live ticks update the dashboard but do not bypass closed-candle Entry confirmation.
- Scans never overlap. A Refresh pressed during a scan is queued and starts when the active scan completes.
- Signal Mode only. Auto Trade is disabled and no order endpoints are called.
- Core public market-data endpoints work without an API key. Binance's Top Trader Account Ratio and Top Trader Position Ratio endpoints specifically require the `X-MBX-APIKEY` header; set `BINANCE_API_KEY` only when these two optional datasets are needed. No request signature or trading permission is required, and the key is never used for trading.

## Inputs
Spot: closed klines (including taker-buy quote volume), 24-hour ticker and order-book snapshot.

USDⓈ-M Futures: closed klines (including taker-buy quote volume), order-book snapshot, current/history open interest, funding, mark/index price, taker buy/sell ratio and global long/short account ratio.

The market panel is organized into Price, Flow, Derivatives and Liquidity. It shows Spot and Futures Delta at 1M/5M/15M (1M and 5M are upgraded to live trade-stream values while fresh), Taker Buy/Sell Ratio, Mark/Index/Basis, OI changes over 5M/15M/1H, Funding, Global and Top Trader ratios, plus separate Spot/Futures best bid/ask, ±0.5% depth quantities, imbalance and spread.

OI 15M/1H changes are calculated from 5-minute Open Interest History samples (13 points requested for an approximately one-hour comparison). Taker Ratio, Global Long/Short and (when configured) both Top Trader ratios retain 13 five-minute samples and expose current, 15M and 1H changes. Funding is compared across actual Binance funding observations; no artificial 15M/1H funding samples are generated.

Optional Top Trader data: Account Ratio and Position Ratio, fetched only when `BINANCE_API_KEY` is configured because Binance requires the `X-MBX-APIKEY` header for these two endpoints.

The engine evaluates closed candles across 1D/4H/1H/15M/5M/1M, realtime Spot/Futures taker Delta, OI trends, Funding observations, Taker Ratio, Global Long/Short and Top Trader trends, plus sequence-synchronized dynamic Spot/Futures depth. ENTRY is locked unless REST required datasets meet minimum sample and timestamp checks, both realtime trade streams pass freshness/sample-count checks, and both live order books are synchronized, fresh and cover the full ±0.5% range. API errors, missing samples and stale timestamps are recorded in the data-quality report. Optional ticker, REST depth snapshots and Top Trader (when no key is configured) are reported separately and do not masquerade as valid live inputs.

TP1 and TP2 are model targets at 1.5R and 2.5R from the proposed structural stop. They are estimates, not guaranteed execution prices.

## Windows
1. Extract the repository contents into a dedicated folder, separate from Binance 1.0.
2. Run `START_BTC_Liquidity_Hunter_1.0.bat`.
3. To update later, close the application and run `UPDATE_BTC_Liquidity_Hunter_1.0.bat`.

Requires Python 3.11–3.14 64-bit with Tcl/Tk enabled. The launcher installs `websocket-client` from `requirements.txt` for the public Binance WebSocket streams. No browser is required.

## Optional Top Trader API key
Enter the Binance API key in the `BINANCE API KEY · TOP TRADER` field in the application and press `Áp dụng`. Use `Xóa key` to remove it from the running app. The key is held in RAM only and is not written to a file, database, or log; it is cleared when the app closes. The optional `BINANCE_API_KEY` Windows environment variable is also supported as an initial value.

Binance requires the API key header for the Top Trader Account Ratio and Top Trader Position Ratio MARKET_DATA endpoints, but these endpoints do not require a signed request. Use a key with no trading or withdrawal permissions. All other listed public market-data endpoints continue to work without this key.

## Validation
Run: `python -m unittest self_test`

The offline tests validate signal safety, realtime Delta thresholds, Spot/Futures diff-depth sequence handling and gap recovery, derivative history calculations, minimum sample checks, timestamp freshness and Entry locks. Binance WebSocket streams are public market-data feeds only and never place orders. Trade, bookTicker and diff-depth channels have independent connection and freshness status; each is stale after 10 seconds without its own messages. USDⓈ-M Futures `aggTrade` uses the `/market` route; `bookTicker` and `depth@100ms` use `/public`.

The app is a research/signal tool, not investment advice or an automated execution system.
