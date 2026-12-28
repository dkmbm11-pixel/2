# -*- coding: utf-8 -*-
"""RAM-only Binance Spot and USD-M Futures WebSocket market stream."""
from __future__ import annotations
import json
import threading
import time
from collections import deque

# Spot supports combined trade + bookTicker on its standard stream endpoint.
SPOT_STREAM_URL = "wss://stream.binance.com:9443/stream?streams=btcusdt@trade/btcusdt@bookTicker"

# USD-M Futures now routes trade and public order-book traffic separately.
# aggTrade belongs to /market (100 ms); bookTicker belongs to /public.
FUTURES_TRADE_STREAM_URL = "wss://fstream.binance.com/market/stream?streams=btcusdt@aggTrade"
FUTURES_BOOK_STREAM_URL = "wss://fstream.binance.com/public/stream?streams=btcusdt@bookTicker"


def decode_stream_message(market, raw):
    """Decode one Binance raw or combined-stream message without mutating state."""
    try:
        payload = json.loads(raw) if isinstance(raw, str) else raw
        data = payload.get("data", payload) if isinstance(payload, dict) else {}
        if not isinstance(data, dict):
            return None
        event = data.get("e")
        if event in ("trade", "aggTrade"):
            price, quantity = float(data.get("p", 0)), float(data.get("q", 0))
            if price <= 0 or quantity <= 0:
                return None
            delta = price * quantity * (-1.0 if data.get("m") else 1.0)
            return {
                "kind": "trade", "market": market, "price": price,
                "quantity": quantity, "delta_quote": delta,
                "event_time_ms": int(data.get("T") or data.get("E") or time.time() * 1000),
            }
        if event == "bookTicker" or ("b" in data and "a" in data):
            bid, ask = float(data.get("b", 0)), float(data.get("a", 0))
            if bid <= 0 or ask <= bid:
                return None
            return {
                "kind": "book", "market": market,
                "best_bid": bid, "best_ask": ask,
                "bid_qty": float(data.get("B", 0) or 0),
                "ask_qty": float(data.get("A", 0) or 0),
                "event_time_ms": int(data.get("E") or data.get("T") or time.time() * 1000),
            }
    except (TypeError, ValueError, json.JSONDecodeError, OverflowError):
        return None
    return None


class BinanceRealtimeStream:
    """Reconnecting public streams; trade and book states are independent and RAM-only."""
    FRESH_MAX_AGE_MS = 10_000
    FUTURE_CLOCK_TOLERANCE_MS = 2_000

    def __init__(self, reconnect_seconds=3):
        self.reconnect_seconds = max(1, int(reconnect_seconds))
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._threads = []
        self._apps = {}
        self._state = {
            market: {
                "connected_trade": False, "connected_book": False,
                "last_trade_ms": None, "last_book_ms": None,
                "price": None, "best_bid": None, "best_ask": None,
                "bid_qty": None, "ask_qty": None,
                "trades": deque(maxlen=20000),
                "trade_error": None, "book_error": None,
            }
            for market in ("spot", "futures")
        }

    def start(self):
        if any(thread.is_alive() for thread in self._threads):
            return
        self._stop.clear()
        streams = (
            ("spot", SPOT_STREAM_URL, ("trade", "book")),
            ("futures", FUTURES_TRADE_STREAM_URL, ("trade",)),
            ("futures", FUTURES_BOOK_STREAM_URL, ("book",)),
        )
        self._threads = [
            threading.Thread(
                target=self._run_market,
                args=(market, url, channels),
                name="Binance-%s-%s" % (market, "-".join(channels)),
                daemon=True,
            )
            for market, url, channels in streams
        ]
        for thread in self._threads:
            thread.start()

    def _set_connection(self, market, channels, connected, error=None):
        with self._lock:
            state = self._state[market]
            for channel in channels:
                state["connected_" + channel] = bool(connected)
                error_key = channel + "_error"
                if error is not None:
                    state[error_key] = str(error)[:240]
                elif connected:
                    state[error_key] = None

    def _run_market(self, market, url, channels):
        channel_key = market + ":" + "+".join(channels)
        try:
            import websocket
        except ImportError:
            self._set_connection(
                market, channels, False, "Missing websocket-client dependency"
            )
            return

        while not self._stop.is_set():
            def on_open(_ws):
                self._set_connection(market, channels, True)

            def on_message(_ws, message):
                self._ingest(market, message)

            def on_error(_ws, error):
                self._set_connection(market, channels, False, error)

            def on_close(_ws, _code, _message):
                self._set_connection(market, channels, False)

            app = websocket.WebSocketApp(
                url, on_open=on_open, on_message=on_message,
                on_error=on_error, on_close=on_close,
            )
            with self._lock:
                self._apps[channel_key] = app
            try:
                app.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as exc:
                self._set_connection(market, channels, False, exc)
            finally:
                self._set_connection(market, channels, False)
                with self._lock:
                    if self._apps.get(channel_key) is app:
                        self._apps.pop(channel_key, None)
            self._stop.wait(self.reconnect_seconds)

    def _ingest(self, market, raw):
        item = decode_stream_message(market, raw)
        if not item:
            return
        with self._lock:
            state = self._state[market]
            if item["kind"] == "trade":
                state["last_trade_ms"] = item["event_time_ms"]
                state["price"] = item["price"]
                state["trades"].append((item["event_time_ms"], item["delta_quote"]))
            else:
                state["last_book_ms"] = item["event_time_ms"]
                state["best_bid"], state["best_ask"] = item["best_bid"], item["best_ask"]
                state["bid_qty"], state["ask_qty"] = item["bid_qty"], item["ask_qty"]

    @classmethod
    def _is_fresh(cls, timestamp_ms, now_ms):
        if timestamp_ms is None:
            return False
        age_ms = now_ms - timestamp_ms
        return -cls.FUTURE_CLOCK_TOLERANCE_MS <= age_ms <= cls.FRESH_MAX_AGE_MS

    def snapshot(self, now_ms=None):
        now_ms = int(now_ms or time.time() * 1000)
        result = {"source": "Binance public WebSocket", "as_of_ms": now_ms, "markets": {}}
        with self._lock:
            for market, state in self._state.items():
                trades = list(state["trades"])
                d1 = [delta for stamp, delta in trades if now_ms - 60_000 <= stamp <= now_ms + self.FUTURE_CLOCK_TOLERANCE_MS]
                d5 = [delta for stamp, delta in trades if now_ms - 300_000 <= stamp <= now_ms + self.FUTURE_CLOCK_TOLERANCE_MS]
                trade_age = now_ms - state["last_trade_ms"] if state["last_trade_ms"] is not None else None
                book_age = now_ms - state["last_book_ms"] if state["last_book_ms"] is not None else None
                trade_fresh = self._is_fresh(state["last_trade_ms"], now_ms)
                book_fresh = self._is_fresh(state["last_book_ms"], now_ms)
                trade_connected = bool(state["connected_trade"])
                book_connected = bool(state["connected_book"])
                result["markets"][market] = {
                    "connected": trade_connected and book_connected,
                    "trade_connected": trade_connected,
                    "book_connected": book_connected,
                    "trade_fresh": trade_fresh,
                    "book_fresh": book_fresh,
                    "trade_age_ms": trade_age,
                    "book_age_ms": book_age,
                    "last_trade_ms": state["last_trade_ms"],
                    "last_book_ms": state["last_book_ms"],
                    "fresh": trade_fresh and book_fresh,
                    "price": state["price"],
                    "best_bid": state["best_bid"], "best_ask": state["best_ask"],
                    "bid_qty": state["bid_qty"], "ask_qty": state["ask_qty"],
                    # No trade sample is unavailable, not a true zero-delta value.
                    "delta_1m_quote": sum(d1) if d1 else None,
                    "delta_5m_quote": sum(d5) if d5 else None,
                    "trade_count_1m": len(d1), "trade_count_5m": len(d5),
                    "trade_error": state["trade_error"], "book_error": state["book_error"],
                    "error": state["trade_error"] or state["book_error"],
                }
        result["trade_connected"] = all(
            item["trade_connected"] for item in result["markets"].values()
        )
        result["book_connected"] = all(
            item["book_connected"] for item in result["markets"].values()
        )
        result["trade_fresh"] = all(
            item["trade_fresh"] for item in result["markets"].values()
        )
        result["book_fresh"] = all(
            item["book_fresh"] for item in result["markets"].values()
        )
        result["connected"] = result["trade_connected"] and result["book_connected"]
        result["fresh"] = result["trade_fresh"] and result["book_fresh"]
        return result

    def stop(self):
        self._stop.set()
        with self._lock:
            apps = list(self._apps.values())
            self._apps.clear()
        for app in apps:
            try:
                app.close()
            except Exception:
                pass
        for thread in self._threads:
            if thread.is_alive():
                thread.join(timeout=1.0)
