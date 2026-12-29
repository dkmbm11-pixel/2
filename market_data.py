# -*- coding: utf-8 -*-
"""RAM-only Binance Spot and USD-M Futures market data collector.

No database, file cache, heatmap, browser scraping, or trading endpoints are used.
"""
from __future__ import annotations

import os
import time
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


SPOT_BASES = ("https://api.binance.com", "https://data-api.binance.vision")
FUTURES_BASE = "https://fapi.binance.com"
SYMBOL = "BTCUSDT"
USER_AGENT = "BTC-Liquidity-Hunter-1.0"


class MarketDataError(RuntimeError):
    pass


def _number(value, default=None):
    try:
        result = float(value)
        if result != result or result in (float("inf"), float("-inf")):
            return default
        return result
    except (TypeError, ValueError, OverflowError):
        return default


def _now_ms():
    return int(time.time() * 1000)


class BinanceMarketData:
    """Fetch public market data and retain only a short rolling buffer in RAM."""

    def __init__(self, api_key=None):
        self.api_key = (api_key or os.environ.get("BINANCE_API_KEY", "")).strip()

    def set_api_key(self, api_key):
        """Set or clear the optional Binance key in RAM; never persist it."""
        self.api_key = (api_key or "").strip()

    def _request_json(self, base, path, params=None, api_key=False):
        query = urlencode(params or {})
        url = base.rstrip("/") + path
        if query:
            url += "?" + query
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if api_key and self.api_key:
            headers["X-MBX-APIKEY"] = self.api_key
        request = Request(url, headers=headers, method="GET")
        last_error = None
        for attempt in range(3):
            try:
                with urlopen(request, timeout=14) as response:
                    payload = response.read()
                if not payload:
                    raise MarketDataError("Empty API response")
                return json.loads(payload.decode("utf-8"))
            except HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", errors="replace")[:500]
                except Exception:
                    pass
                last_error = MarketDataError("HTTP %s %s: %s" % (exc.code, path, detail))
                if exc.code not in (418, 429, 500, 502, 503, 504):
                    break
            except (URLError, TimeoutError, OSError, ValueError) as exc:
                last_error = MarketDataError("%s %s: %s" % (base, path, exc))
            if attempt < 2:
                time.sleep(0.4 * (attempt + 1))
        raise last_error or MarketDataError("Unknown API error")

    def _spot(self, path, params=None):
        errors = []
        for base in SPOT_BASES:
            try:
                return self._request_json(base, path, params)
            except Exception as exc:
                errors.append(str(exc))
        raise MarketDataError("Spot API unavailable: " + " | ".join(errors))

    def _futures(self, path, params=None, require_key=False):
        return self._request_json(
            FUTURES_BASE, path, params, api_key=(require_key and bool(self.api_key))
        )

    def _candles(self, market, interval, now_ms):
        params = {"symbol": SYMBOL, "interval": interval, "limit": 260}
        rows = self._spot("/api/v3/klines", params) if market == "spot" else self._futures("/fapi/v1/klines", params)
        result = []
        for row in rows:
            if not isinstance(row, list) or len(row) < 11:
                continue
            try:
                opened = int(row[0])
                closed = int(row[6])
                candle = {
                    "open_time_ms": opened,
                    "close_time_ms": closed,
                    "open": _number(row[1]),
                    "high": _number(row[2]),
                    "low": _number(row[3]),
                    "close": _number(row[4]),
                    "volume": _number(row[5], 0.0),
                    "quote_volume": _number(row[7], 0.0),
                    "trades": int(row[8] or 0),
                    "taker_buy_base": _number(row[9], 0.0),
                    "taker_buy_quote": _number(row[10], 0.0),
                }
                if closed > now_ms - 1200:
                    continue
                if (
                    candle["open"] is None or candle["high"] is None
                    or candle["low"] is None or candle["close"] is None
                    or candle["low"] <= 0 or candle["high"] < max(candle["open"], candle["close"])
                    or candle["low"] > min(candle["open"], candle["close"])
                    or candle["volume"] is None or candle["volume"] < 0
                ):
                    continue
                result.append(candle)
            except (TypeError, ValueError, IndexError):
                continue
        result.sort(key=lambda item: item["open_time_ms"])
        return result

    @staticmethod
    def _depth_summary(payload):
        bids = payload.get("bids", []) if isinstance(payload, dict) else []
        asks = payload.get("asks", []) if isinstance(payload, dict) else []
        if not bids or not asks:
            raise MarketDataError("Order book returned no bid/ask levels")
        bid_levels = []
        ask_levels = []
        for source, target in ((bids, bid_levels), (asks, ask_levels)):
            for level in source:
                if not isinstance(level, (list, tuple)) or len(level) < 2:
                    continue
                price = _number(level[0])
                quantity = _number(level[1])
                if price and quantity and price > 0 and quantity > 0:
                    target.append({"price": price, "quantity": quantity})
        if not bid_levels or not ask_levels:
            raise MarketDataError("Order book contains no valid bid/ask levels")
        best_bid = bid_levels[0]["price"]
        best_ask = ask_levels[0]["price"]
        if best_ask <= best_bid:
            raise MarketDataError("Invalid order book spread")
        mid = (best_bid + best_ask) / 2.0
        lower = mid * 0.995
        upper = mid * 1.005
        bid_qty = sum(level["quantity"] for level in bid_levels if level["price"] >= lower)
        ask_qty = sum(level["quantity"] for level in ask_levels if level["price"] <= upper)
        total = bid_qty + ask_qty
        return {
            "best_bid": best_bid,
            "best_ask": best_ask,
            "mid": mid,
            "spread_pct": ((best_ask - best_bid) / mid) * 100.0,
            "bid_qty_0_5pct": bid_qty,
            "ask_qty_0_5pct": ask_qty,
            "imbalance": (bid_qty - ask_qty) / total if total else 0.0,
            "levels": {"bids": bid_levels, "asks": ask_levels},
        }

    @staticmethod
    def _last_row(rows):
        return rows[-1] if isinstance(rows, list) and rows else None

    def fetch_snapshot(self):
        """Collect a synchronized snapshot. Individual endpoint errors are surfaced."""
        now_ms = _now_ms()
        jobs = {}
        for market in ("spot", "futures"):
            intervals = ("1d", "4h", "1h", "15m", "5m", "1m") if market == "spot" else ("4h", "1h", "15m", "5m", "1m")
            for interval in intervals:
                jobs[f"{market}_{interval}"] = (
                    lambda market=market, interval=interval: self._candles(market, interval, now_ms)
                )
        jobs.update({
            "ticker_24h": lambda: self._spot("/api/v3/ticker/24hr", {"symbol": SYMBOL}),
            "depth_spot": lambda: self._depth_summary(self._spot("/api/v3/depth", {"symbol": SYMBOL, "limit": 500})),
            "depth_futures": lambda: self._depth_summary(self._futures("/fapi/v1/depth", {"symbol": SYMBOL, "limit": 500})),
            "open_interest": lambda: self._futures("/fapi/v1/openInterest", {"symbol": SYMBOL}),
            "open_interest_hist": lambda: self._futures("/futures/data/openInterestHist", {"symbol": SYMBOL, "period": "5m", "limit": 13}),
            "premium_index": lambda: self._futures("/fapi/v1/premiumIndex", {"symbol": SYMBOL}),
            "funding_history": lambda: self._futures("/fapi/v1/fundingRate", {"symbol": SYMBOL, "limit": 6}),
            "taker_ratio": lambda: self._futures("/futures/data/takerlongshortRatio", {"symbol": SYMBOL, "period": "5m", "limit": 13}),
            "global_long_short": lambda: self._futures("/futures/data/globalLongShortAccountRatio", {"symbol": SYMBOL, "period": "5m", "limit": 13}),
        })
        # Binance documents both Top Trader endpoints as requiring the
        # X-MBX-APIKEY header (MARKET_DATA access; no request signature).
        # They are optional, while the remaining public market data works
        # without any API key.
        if self.api_key:
            jobs["top_trader_account"] = lambda: self._futures(
                "/futures/data/topLongShortAccountRatio",
                {"symbol": SYMBOL, "period": "5m", "limit": 13},
                require_key=True,
            )
            jobs["top_trader_position"] = lambda: self._futures(
                "/futures/data/topLongShortPositionRatio",
                {"symbol": SYMBOL, "period": "5m", "limit": 13},
                require_key=True,
            )

        values = {}
        errors = {}
        endpoint_received_ms = {}
        endpoint_latency_ms = {}

        def run_job(name, fn):
            started_ms = _now_ms()
            value = fn()
            endpoint_received_ms[name] = _now_ms()
            endpoint_latency_ms[name] = endpoint_received_ms[name] - started_ms
            return value

        with ThreadPoolExecutor(max_workers=16) as pool:
            futures = {pool.submit(run_job, name, fn): name for name, fn in jobs.items()}
            for future in as_completed(futures):
                name = futures[future]
                try:
                    values[name] = future.result()
                except Exception as exc:
                    errors[name] = str(exc)
        completed_ms = _now_ms()

        def flow_from_closed_1m(bars):
            def summarize(sample):
                total_quote = sum(_number(bar.get("quote_volume"), 0.0) for bar in sample)
                buy_quote = sum(_number(bar.get("taker_buy_quote"), 0.0) for bar in sample)
                sell_quote = max(0.0, total_quote - buy_quote)
                return {
                    "buy_quote": buy_quote,
                    "sell_quote": sell_quote,
                    "delta_quote": buy_quote - sell_quote,
                    "buy_sell_ratio": buy_quote / sell_quote if sell_quote > 0 else (99.0 if buy_quote > 0 else 1.0),
                }
            bars = bars or []
            current = summarize(bars[-1:]) if bars else {}
            last5 = summarize(bars[-5:])
            last15 = summarize(bars[-15:])
            return {
                "current": current,
                "delta_1m_quote": current.get("delta_quote"),
                "delta_5m_quote": last5["delta_quote"],
                "delta_15m_quote": last15["delta_quote"],
                "buy_5m_quote": last5["buy_quote"],
                "sell_5m_quote": last5["sell_quote"],
                "sample_count_5m": min(5, len(bars)),
                "sample_count_15m": min(15, len(bars)),
                "truncated": False,
                "source": "closed_1m_kline_taker_buy_quote",
            }

        flow = {
            "spot": flow_from_closed_1m(values.get("spot_1m", [])),
            "futures": flow_from_closed_1m(values.get("futures_1m", [])),
        }

        spot_klines = {tf: values.get("spot_" + tf, []) for tf in ("1d", "4h", "1h", "15m", "5m", "1m")}
        futures_klines = {tf: values.get("futures_" + tf, []) for tf in ("4h", "1h", "15m", "5m", "1m")}
        oi_hist = values.get("open_interest_hist", []) or []
        oi_now = values.get("open_interest") or {}
        oi_current = _number(oi_now.get("openInterest")) if isinstance(oi_now, dict) else None
        def oi_change_pct(samples_back):
            if len(oi_hist) <= samples_back:
                return None
            previous = _number(oi_hist[-(samples_back + 1)].get("sumOpenInterest"))
            latest_hist = _number(oi_hist[-1].get("sumOpenInterest"))
            if previous is None or previous == 0 or latest_hist is None:
                return None
            return (latest_hist / previous - 1.0) * 100.0

        oi_change_5m = oi_change_pct(1)
        oi_change_15m = oi_change_pct(3)
        oi_change_1h = oi_change_pct(12)

        premium = values.get("premium_index") or {}
        funding_rows = values.get("funding_history") or []
        funding_latest = _number(premium.get("lastFundingRate")) if isinstance(premium, dict) else None
        if funding_latest is None and funding_rows:
            funding_latest = _number(funding_rows[-1].get("fundingRate"))
        def enrich_ratio_series(rows, field):
            rows = list(rows or [])
            rows.sort(key=lambda row: _number(row.get("timestamp"), 0.0))
            latest = dict(self._last_row(rows) or {})
            current_ratio = _number(latest.get(field))

            def change_from(samples_back):
                if current_ratio is None or len(rows) <= samples_back:
                    return None
                base = _number(rows[-(samples_back + 1)].get(field))
                if base is None or base == 0:
                    return None
                return (current_ratio / base - 1.0) * 100.0

            latest["history"] = rows
            latest["sample_count"] = len(rows)
            latest["change_15m_pct"] = change_from(3)
            latest["change_1h_pct"] = change_from(12)
            latest["last_timestamp_ms"] = _number(latest.get("timestamp"))
            return latest if rows else None

        global_ls_rows = values.get("global_long_short") or []
        global_ls = enrich_ratio_series(global_ls_rows, "longShortRatio")
        taker_rows = values.get("taker_ratio") or []
        taker_latest = enrich_ratio_series(taker_rows, "buySellRatio")
        taker_timestamps = [
            _number(row.get("timestamp"))
            for row in taker_rows if isinstance(row, dict)
        ]
        taker_timestamps_complete = (
            len(taker_timestamps) == len(taker_rows)
            and bool(taker_timestamps)
            and all(stamp is not None for stamp in taker_timestamps)
        )
        # Binance returns this series chronologically; require the response's
        # last row to be the newest timestamp, not merely a recent earlier row.
        taker_stamp = (
            _number(taker_rows[-1].get("timestamp"))
            if taker_rows and isinstance(taker_rows[-1], dict) else None
        )
        taker_age_ms = completed_ms - taker_stamp if taker_stamp is not None else None
        taker_timestamp_ordered = (
            taker_stamp is not None
            and taker_timestamps_complete
            and taker_stamp >= max(taker_timestamps)
        )
        taker_ratio_fresh = (
            taker_timestamp_ordered
            and taker_age_ms is not None
            and -5_000 <= taker_age_ms <= 600_000
        )
        # Taker Ratio is supplemental context, not a core REST dependency.
        # Ignore stale, timestamp-less, out-of-order or incomplete samples.
        taker_ratio_usable = len(taker_rows) >= 13 and taker_ratio_fresh
        if not taker_ratio_usable:
            taker_latest = None
        top_account_rows = values.get("top_trader_account") or []
        top_position_rows = values.get("top_trader_position") or []
        top_account = enrich_ratio_series(top_account_rows, "longShortRatio")
        top_position = enrich_ratio_series(top_position_rows, "longShortRatio")

        funding_rows = sorted(
            funding_rows,
            key=lambda row: _number(row.get("fundingTime"), 0.0),
        )
        funding_change_last = None
        funding_change_3_observations = None
        if len(funding_rows) >= 2:
            previous_rate = _number(funding_rows[-2].get("fundingRate"))
            latest_rate = _number(funding_rows[-1].get("fundingRate"))
            if previous_rate is not None and latest_rate is not None:
                funding_change_last = latest_rate - previous_rate
        if len(funding_rows) >= 4:
            base_rate = _number(funding_rows[-4].get("fundingRate"))
            latest_rate = _number(funding_rows[-1].get("fundingRate"))
            if base_rate is not None and latest_rate is not None:
                funding_change_3_observations = latest_rate - base_rate

        required_minimums = {
            "spot_1d": 55, "spot_4h": 55, "spot_1h": 24,
            "spot_15m": 22, "spot_5m": 22, "spot_1m": 15,
            "futures_4h": 55, "futures_1h": 24, "futures_15m": 22,
            "futures_5m": 22, "futures_1m": 15,
            "open_interest_hist": 13, "funding_history": 2,
            "global_long_short": 13,
        }
        missing = []
        for name in (
            "spot_1d", "spot_4h", "spot_1h", "spot_15m", "spot_5m", "spot_1m",
            "futures_4h", "futures_1h", "futures_15m", "futures_5m", "futures_1m",
            "open_interest", "open_interest_hist", "premium_index", "funding_history",
            "global_long_short",
        ):
            value = values.get(name)
            if value is None or value == [] or value == {}:
                missing.append(name + ": unavailable")
                continue
            minimum = required_minimums.get(name)
            if minimum and (not isinstance(value, list) or len(value) < minimum):
                missing.append("%s: %s/%s samples" % (
                    name, len(value) if isinstance(value, list) else 0, minimum
                ))

        if oi_current is None:
            missing.append("open_interest: invalid value")

        interval_ms = {
            "1d": 86_400_000, "4h": 14_400_000, "1h": 3_600_000,
            "15m": 900_000, "5m": 300_000, "1m": 60_000,
        }
        for market, intervals in (
            ("spot", ("1d", "4h", "1h", "15m", "5m", "1m")),
            ("futures", ("4h", "1h", "15m", "5m", "1m")),
        ):
            for interval in intervals:
                name = market + "_" + interval
                rows = values.get(name) or []
                if rows:
                    close_ms = _number(rows[-1].get("close_time_ms"))
                    age = completed_ms - close_ms if close_ms is not None else None
                    if age is None or age < -5_000 or age > interval_ms[interval] * 1.75 + 30_000:
                        missing.append(name + ": stale or invalid candle timestamp")

        for name in ("open_interest_hist", "global_long_short"):
            rows = values.get(name) or []
            if rows:
                stamp = _number(rows[-1].get("timestamp"))
                if stamp is None or completed_ms - stamp > 600_000 or stamp > completed_ms + 5_000:
                    missing.append(name + ": latest sample stale or timestamp missing")

        # Top Trader is contextual/optional: an endpoint permission issue,
        # partial history, or stale sample must not mark the core Binance
        # market-data snapshot as incomplete or block ENTRY by itself.
        for name, received_ms in endpoint_received_ms.items():
            if completed_ms - received_ms > 30_000:
                missing.append(name + ": API response arrived too late")

        data_quality = {
            "ok": len(missing) == 0,
            "missing": missing,
            "errors": dict(errors),
            "endpoint_received_ms": dict(endpoint_received_ms),
            "endpoint_latency_ms": dict(endpoint_latency_ms),
            "checked_at_ms": completed_ms,
        }
        optional_missing = []
        if not values.get("ticker_24h"):
            optional_missing.append("ticker_24h: unavailable")
        if not values.get("depth_spot"):
            optional_missing.append("depth_spot: REST snapshot unavailable; websocket depth must be synced")
        if not values.get("depth_futures"):
            optional_missing.append("depth_futures: REST snapshot unavailable; websocket depth must be synced")
        if "taker_ratio" in errors:
            optional_missing.append("taker_ratio: optional endpoint error: " + errors["taker_ratio"])
        elif not taker_rows:
            optional_missing.append("taker_ratio: unavailable (optional)")
        else:
            if len(taker_rows) < 13:
                optional_missing.append(
                    "taker_ratio: %s/13 samples (optional; not scored)" % len(taker_rows)
                )
            if not taker_timestamps_complete:
                optional_missing.append("taker_ratio: timestamp missing (optional; not scored)")
            elif taker_stamp is None or taker_stamp < max(taker_timestamps):
                optional_missing.append("taker_ratio: latest sample timestamp out of order (optional; not scored)")
            elif taker_age_ms < -5_000:
                optional_missing.append("taker_ratio: future timestamp (optional; not scored)")
            elif taker_age_ms > 600_000:
                optional_missing.append("taker_ratio: latest sample stale (optional; not scored)")
        if not self.api_key:
            optional_missing.extend([
                "top_trader_account: API key not configured",
                "top_trader_position: API key not configured",
            ])
        else:
            for name, rows in (
                ("top_trader_account", top_account_rows),
                ("top_trader_position", top_position_rows),
            ):
                if name in errors:
                    optional_missing.append("%s: optional endpoint error: %s" % (name, errors[name]))
                elif not rows:
                    optional_missing.append(name + ": unavailable (optional)")
                elif len(rows) < 13:
                    optional_missing.append("%s: %s/13 samples (optional)" % (name, len(rows)))
                else:
                    stamp = _number(rows[-1].get("timestamp"))
                    if stamp is None or completed_ms - stamp > 600_000 or stamp > completed_ms + 5_000:
                        optional_missing.append(name + ": latest sample stale (optional)")

        return {
            "symbol": SYMBOL,
            "as_of_ms": completed_ms,
            "spot_klines": spot_klines,
            "futures_klines": futures_klines,
            "flow": flow,
            "ticker_24h": values.get("ticker_24h") or {},
            "depth": {
                "spot": values.get("depth_spot"),
                "futures": values.get("depth_futures"),
            },
            "open_interest": {
                "current": oi_current,
                "change_5m_pct": oi_change_5m,
                "change_15m_pct": oi_change_15m,
                "change_1h_pct": oi_change_1h,
                "history": oi_hist,
            },
            "funding": {
                "rate": funding_latest,
                "mark_price": _number(premium.get("markPrice")) if isinstance(premium, dict) else None,
                "index_price": _number(premium.get("indexPrice")) if isinstance(premium, dict) else None,
                "next_funding_time": premium.get("nextFundingTime") if isinstance(premium, dict) else None,
                "history": funding_rows,
                "change_since_previous": funding_change_last,
                "change_3_observations": funding_change_3_observations,
                "history_count": len(funding_rows),
            },
            "taker_ratio": taker_latest,
            "global_long_short": global_ls,
            "top_trader_account": top_account,
            "top_trader_position": top_position,
            "errors": errors,
            "missing_required": missing,
            "optional_missing": optional_missing,
            "endpoint_received_ms": endpoint_received_ms,
            "endpoint_latency_ms": endpoint_latency_ms,
            "data_quality": data_quality,
            "critical_ok": data_quality["ok"],
            "api_key_configured": bool(self.api_key),
        }
