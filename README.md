# BTC Liquidity Hunter 1.0

A standalone Windows desktop signal dashboard for BTCUSDT using public Binance Spot and USD-M Futures data, with live context from the selected CoinGlass BTC order-book page.

## Scope
- The browser opens the exact page: https://www.coinglass.com/LiquidityHeatmap/BTC
- CoinGlass values are read from the visible Last price, Bid depth, Ask depth, Imbalance and largest-wall cards through local Chromium-based browser DevTools (Chrome/Edge/Chromium) and shown in a dedicated compact table in the desktop UI.
- The compact desktop layout separates the CoinGlass order-book metrics table from the official Wall Events table. The app selects the official CoinGlass **Wall events** tab and reads only visible rows explicitly marked Placed, Filled or Pulled. This is the only source used for Wall Events; the app does not derive, infer or display Wall Events from Binance REST snapshots. If the CoinGlass tab or rows are unavailable, the app reports that state rather than inventing events.
- No SQLite, database, replay archive, or persistent market-data snapshots.
- Binance market metrics, CoinGlass page metrics, visible CoinGlass Wall Events and short rolling Spot/Futures flow buffers stay in RAM only. Binance order-book depth is used only for ordinary depth metrics, never to create Wall Events. Browser cookies/settings are retained in a dedicated local browser profile so CoinGlass login can persist; no market-data snapshots are written there.
- Binance Spot uses its public combined trade/bookTicker WebSocket. USD-M Futures uses separate routed connections: `/market/stream` for `aggTrade` (100 ms) and `/public/stream` for `bookTicker`. Trade and book freshness are tracked independently; Futures Delta updates only from real aggregate trades. Rolling data stays in RAM.
- REST structural scan every 60 seconds, plus manual Refresh. Live ticks update the dashboard but do not bypass closed-candle Entry confirmation.
- Scans never overlap. A Refresh pressed during a scan is queued and starts as soon as the active scan completes.
- Signal Mode only. Auto Trade is disabled and no order endpoints are called.
- Public endpoints work without an API key. An optional BINANCE_API_KEY enables Top Trader account/position ratio endpoints; it is not used for trading.

## Inputs
CoinGlass BTC Orderbook page (Binance Perp by default): last price, bid/ask depth within ±0.5%, orderbook imbalance, visible largest bid/ask wall cards and official Placed/Filled/Pulled Wall Events. CoinGlass Wall Events are the only Wall Events source and remain context-only; Binance REST snapshots are never converted into Wall Events.

Spot: closed klines (including taker-buy quote volume), 24h ticker, 500-level order book snapshot.
USD-M Futures: closed klines (including taker-buy quote volume), 500-level order book snapshot, current/history open interest, funding, mark/index price, taker buy/sell ratio, global long/short account ratio.
Optional: Top Trader account and position ratios with an API key.

The engine uses closed candles across 1D/4H/1H/15M/5M/1M, multi-market taker delta/CVD calculated from closed 1M candles, OI, funding, positioning and depth context. Official CoinGlass Filled/Pulled events are a small, price-proximity confirmation layer, not standalone signals. It requires a structural event, 1M confirmation, flow confirmation, complete critical data and a minimum score before displaying ENTRY READY. Otherwise it displays WAIT.

TP1 and TP2 are model targets at 1.5R and 2.5R from the proposed structural stop. They are estimates, not guaranteed execution prices.

## Windows
1. Extract the repository contents into a dedicated folder, separate from Binance 1.0.
2. Run START_BTC_Liquidity_Hunter_1.0.bat; The app auto-detects Chrome, Edge or Chromium and opens the CoinGlass BTC page automatically.
3. On first launch, complete any CoinGlass login/cookie prompt in that browser window.
4. To update later, close the application and run UPDATE_BTC_Liquidity_Hunter_1.0.bat.

Requires Python 3.11-3.14 64-bit with Tcl/Tk enabled, plus a Chromium-based browser (Google Chrome, Microsoft Edge or Chromium) for CoinGlass context. The launcher installs `websocket-client` from `requirements.txt` for the live Binance WebSocket streams.

Chromium is auto-detected from PATH and common Windows install locations. To select a specific or portable build, set `COINGLASS_BROWSER_PATH` to its executable before starting the app. Example PowerShell command:

```powershell
[Environment]::SetEnvironmentVariable('COINGLASS_BROWSER_PATH', 'C:\\Chromium\\Application\\chrome.exe', 'User')
```

Restart the app after changing this setting. The app uses a dedicated profile under `%LOCALAPPDATA%\\BTC_Liquidity_Hunter\\coinglass_browser_profile` so CoinGlass login cookies stay separate from your everyday browser profile.

## Optional API key
Set BINANCE_API_KEY in the Windows environment before launching. Use a market-data/read-only key only. Do not enable trading or withdrawal permissions. The application never persists the key.

## Validation
Run: python -m unittest self_test

CoinGlass browser access is verified on the user's Windows machine at runtime. Only Placed/Filled/Pulled rows read from the visible official CoinGlass tab are treated as Wall Events, and they remain context-only. Binance REST snapshots are not used to infer Wall Events. The app does not call hidden/private endpoints or claim complete historical coverage. Binance WebSocket streams are public market-data feeds only and never place orders. Spot and Futures trade/book channels have independent connection and freshness status; a channel is stale after 10 seconds without its own messages. USD-M Futures `aggTrade` uses the `/market` route and `bookTicker` uses `/public`.

The app is a research/signal tool, not investment advice or an automated execution system.
