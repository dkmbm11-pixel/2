# -*- coding: utf-8 -*-
"""RAM-only Binance Spot and USD-M Futures market data collector.

No database, file cache, heatmap, browser scraping, or trading endpoints are used.
"""
from __future__ import annotations

import os
import time
import json
import threading
from collections import deque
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
        self._cursor = {}
        self._flow_buffers = {
            "spot": deque(maxlen=30),
            "futures": deque(maxlen=30),
        }
        self._lock = threading.Lock()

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

    def _trade_window(self, market, now_ms):
        key = market
        previous = self._cursor.get(key)
        start = max(0, previous - 1500) if previous else max(0, now_ms - 5 * 60 * 1000)
        if now_ms - start > 5 * 60 * 1000:
            start = now_ms - 5 * 60 * 1000
        params = {
            "symbol": SYMBOL,
            "startTime": start,
            "endTime": now_ms,
            "limit": 1000,
        }
        rows = self._spot("/api/v3/aggTrades", params) if market == "spot" else self._futures("/fapi/v1/aggTrades", params)
        buy_quote = 0.0
        sell_quote = 0.0
        count = 0
        for row in rows:
            try:
                price = _number(row.get("p"))
                quantity = _number(row.get("q"))
                if price is None or quantity is None or price <= 0 or quantity <= 0:
                    continue
                quote = price * quantity
                # m=true means buyer was maker, so the aggressor was a seller.
                if bool(row.get("m")):
                    sell_quote += quote
                else:
                    buy_quote += quote
                count += 1
            except (AttributeError, TypeError, ValueError):
                continue
        self._cursor[key] = now_ms
        return {
            "start_time_ms": start,
            "end_time_ms": now_ms,
            "buy_quote": buy_quote,
            "sell_quote": sell_quote,
            "delta_quote": buy_quote - sell_quote,
            "buy_sell_ratio": buy_quote / sell_quote if sell_quote > 0 else (99.0 if buy_quote > 0 else 1.0),
            "trade_count": count,
            "truncated": len(rows) >= 1000,
        }

    @staticmethod
    def _depth_summary(payload):
        bids = payload.get("bids", []) if isinstance(payload, dict) else []
        asks = payload.get("asks", []) if isinstance(payload, dict) else []
        if not bids or not asks:
            raise MarketDataError("Order book returned no bid/ask levels")
        best_bid = _number(bids[0][0])
        best_ask = _number(asks[0][0])
        if not best_bid or not best_ask or best_ask <= best_bid:
            raise MarketDataError("Invalid order book spread")
        mid = (best_bid + best_ask) / 2.0
        lower = mid * 0.995
        upper = mid * 1.005
        bid_qty = sum(_number(level[1], 0.0) for level in bids if _number(level[0], 0.0) >= lower)
        ask_qty = sum(_number(level[1], 0.0) for level in asks if _number(level[0], 0.0) <= upper)
        total = bid_qty + ask_qty
        return {
            "best_bid": best_bid,
            "best_ask": best_ask,
            "mid": mid,
            "spread_pct": ((best_ask - best_bid) / mid) * 100.0,
            "bid_qty_0_5pct": bid_qty,
            "ask_qty_0_5pct": ask_qty,
            "imbalance": (bid_qty - ask_qty) / total if total else 0.0,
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
            "flow_spot": lambda: self._trade_window("spot", now_ms),
            "flow_futures": lambda: self._trade_window("futures", now_ms),
            "ticker_24h": lambda: self._spot("/api/v3/ticker/24hr", {"symbol": SYMBOL}),
            "depth_spot": lambda: self._depth_summary(self._spot("/api/v3/depth", {"symbol": SYMBOL, "limit": 100})),
            "depth_futures": lambda: self._depth_summary(self._futures("/fapi/v1/depth", {"symbol": SYMBOL, "limit": 100})),
            "open_interest": lambda: self._futures("/fapi/v1/openInterest", {"symbol": SYMBOL}),
            "open_interest_hist": lambda: self._futures("/futures/data/openInterestHist", {"symbol": SYMBOL, "period": "5m", "limit": 6}),
            "premium_index": lambda: self._futures("/fapi/v1/premiumIndex", {"symbol": SYMBOL}),
            "funding_history": lambda: self._futures("/fapi/v1/fundingRate", {"symbol": SYMBOL, "limit": 3}),
            "taker_ratio": lambda: self._futures("/futures/data/takerlongshortRatio", {"symbol": SYMBOL, "period": "5m", "limit": 3}),
            "global_long_short": lambda: self._futures("/futures/data/globalLongShortAccountRatio", {"symbol": SYMBOL, "period": "5m", "limit": 3}),
        })
        if self.api_key:
            jobs["top_trader_account"] = lambda: self._futures(
                "/futures/data/topLongShortAccountRatio",
                {"symbol": SYMBOL, "period": "5m", "limit": 3},
                require_key=True,
            )
            jobs["top_trader_position"] = lambda: self._futures(
                "/futures/data/topLongShortPositionRatio",
                {"symbol": SYMBOL, "period": "5m", "limit": 3},
                require_key=True,
            )

        values = {}
        errors = {}
        with ThreadPoolExecutor(max_workers=12) as pool:
            futures = {pool.submit(fn): name for name, fn in jobs.items()}
            for future in as_completed(futures):
                name = futures[future]
                try:
                    values[name] = future.result()
                except Exception as exc:
                    errors[name] = str(exc)

        flow = {}
        for market in ("spot", "futures"):
            current = values.get("flow_" + market)
            if current is not None:
                self._flow_buffers[market].append(current)
            samples = [
                item for item in self._flow_buffers[market]
                if item.get("end_time_ms", 0) >= now_ms - 5 * 60 * 1000
            ]
            samples15 = [
                item for item in self._flow_buffers[market]
                if item.get("end_time_ms", 0) >= now_ms - 15 * 60 * 1000
            ]
            sum5 = sum(item["delta_quote"] for item in samples)
            sum15 = sum(item["delta_quote"] for item in samples15)
            flow[market] = {
                "current": current or {},
                "delta_5m_quote": sum5,
                "delta_15m_quote": sum15,
                "buy_5m_quote": sum(item["buy_quote"] for item in samples),
                "sell_5m_quote": sum(item["sell_quote"] for item in samples),
                "sample_count_5m": len(samples),
                "truncated": any(item.get("truncated") for item in samples),
            }

        spot_klines = {tf: values.get("spot_" + tf, []) for tf in ("1d", "4h", "1h", "15m", "5m", "1m")}
        futures_klines = {tf: values.get("futures_" + tf, []) for tf in ("4h", "1h", "15m", "5m", "1m")}
        oi_hist = values.get("open_interest_hist", []) or []
        oi_now = values.get("open_interest") or {}
        oi_current = _number(oi_now.get("openInterest")) if isinstance(oi_now, dict) else None
        oi_change_pct = None
        if len(oi_hist) >= 2:
            previous = _number(oi_hist[-2].get("sumOpenInterest"))
            latest_hist = _number(oi_hist[-1].get("sumOpenInterest"))
            if previous and latest_hist is not None:
                oi_change_pct = (latest_hist / previous - 1.0) * 100.0

        premium = values.get("premium_index") or {}
        funding_rows = values.get("funding_history") or []
        funding_latest = _number(premium.get("lastFundingRate")) if isinstance(premium, dict) else None
        if funding_latest is None and funding_rows:
            funding_latest = _number(funding_rows[-1].get("fundingRate"))
        global_ls_rows = values.get("global_long_short") or []
        global_ls = self._last_row(global_ls_rows)
        taker_rows = values.get("taker_ratio") or []
        taker_latest = self._last_row(taker_rows)
        top_account_rows = values.get("top_trader_account") or []
        top_position_rows = values.get("top_trader_position") or []

        required = (
            "spot_1d", "spot_4h", "spot_15m", "spot_5m", "spot_1m",
            "futures_4h", "futures_15m", "futures_5m", "futures_1m",
            "flow_spot", "flow_futures", "open_interest", "premium_index",
        )
        missing = [name for name in required if name not in values or values[name] is None or values[name] == []]
        # A valid zero-trade response is a valid flow sample, but an endpoint failure is not.
        missing = [name for name in missing if name not in ("flow_spot", "flow_futures") or name in errors]

        return {
            "symbol": SYMBOL,
            "as_of_ms": now_ms,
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
                "change_5m_pct": oi_change_pct,
                "history": oi_hist,
            },
            "funding": {
                "rate": funding_latest,
                "mark_price": _number(premium.get("markPrice")) if isinstance(premium, dict) else None,
                "index_price": _number(premium.get("indexPrice")) if isinstance(premium, dict) else None,
                "next_funding_time": premium.get("nextFundingTime") if isinstance(premium, dict) else None,
                "history": funding_rows,
            },
            "taker_ratio": taker_latest,
            "global_long_short": global_ls,
            "top_trader_account": self._last_row(top_account_rows),
            "top_trader_position": self._last_row(top_position_rows),
            "errors": errors,
            "missing_required": missing,
            "critical_ok": len(missing) == 0,
            "api_key_configured": bool(self.api_key),
        }
