# -*- coding: utf-8 -*-
"""RAM-only Binance Spot and USD-M Futures WebSocket market stream."""
from __future__ import annotations
import json
import threading
import time
from collections import deque

SPOT_STREAM_URL = "wss://stream.binance.com:9443/stream?streams=btcusdt@trade/btcusdt@bookTicker"
FUTURES_STREAM_URL = "wss://fstream.binance.com/stream?streams=btcusdt@aggTrade/btcusdt@bookTicker"


def decode_stream_message(market, raw):
    """Decode one Binance combined-stream message without mutating state."""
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
            return {"kind":"trade","market":market,"price":price,"quantity":quantity,
                    "delta_quote":delta,"event_time_ms":int(data.get("T") or data.get("E") or time.time()*1000)}
        if event == "bookTicker" or ("b" in data and "a" in data):
            bid, ask = float(data.get("b", 0)), float(data.get("a", 0))
            if bid <= 0 or ask <= bid:
                return None
            return {"kind":"book","market":market,"best_bid":bid,"best_ask":ask,
                    "bid_qty":float(data.get("B",0) or 0),"ask_qty":float(data.get("A",0) or 0),
                    "event_time_ms":int(data.get("E") or time.time()*1000)}
    except (TypeError, ValueError, json.JSONDecodeError, OverflowError):
        return None
    return None


class BinanceRealtimeStream:
    """Two reconnecting public WebSocket streams; rolling data stays in RAM."""
    def __init__(self, reconnect_seconds=3):
        self.reconnect_seconds = max(1, int(reconnect_seconds))
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._threads = []
        self._apps = {}
        self._state = {m: {"connected":False,"last_message_ms":None,"last_trade_ms":None,
                           "price":None,"best_bid":None,"best_ask":None,
                           "bid_qty":None,"ask_qty":None,
                           "trades":deque(maxlen=20000),"error":None}
                       for m in ("spot","futures")}

    def start(self):
        if any(t.is_alive() for t in self._threads):
            return
        self._stop.clear()
        self._threads = [
            threading.Thread(target=self._run_market,args=("spot",SPOT_STREAM_URL),daemon=True),
            threading.Thread(target=self._run_market,args=("futures",FUTURES_STREAM_URL),daemon=True)]
        for thread in self._threads:
            thread.start()

    def _run_market(self, market, url):
        try:
            import websocket
        except ImportError:
            with self._lock:
                self._state[market]["error"] = "Missing websocket-client dependency"
            return
        while not self._stop.is_set():
            def on_open(_ws):
                with self._lock:
                    self._state[market]["connected"] = True
                    self._state[market]["error"] = None
            def on_message(_ws, message):
                self._ingest(market, message)
            def on_error(_ws, error):
                with self._lock:
                    self._state[market]["error"] = str(error)[:240]
            def on_close(_ws, _code, _message):
                with self._lock:
                    self._state[market]["connected"] = False
            app = websocket.WebSocketApp(url,on_open=on_open,on_message=on_message,
                                         on_error=on_error,on_close=on_close)
            with self._lock:
                self._apps[market] = app
            try:
                app.run_forever(ping_interval=20,ping_timeout=10)
            except Exception as exc:
                with self._lock:
                    self._state[market]["error"] = str(exc)[:240]
            with self._lock:
                self._state[market]["connected"] = False
            self._stop.wait(self.reconnect_seconds)

    def _ingest(self, market, raw):
        item = decode_stream_message(market, raw)
        if not item:
            return
        with self._lock:
            state = self._state[market]
            state["last_message_ms"] = item["event_time_ms"]
            if item["kind"] == "trade":
                # Trade freshness is tracked separately from bookTicker freshness.
                state["last_trade_ms"] = item["event_time_ms"]
                state["price"] = item["price"]
                state["trades"].append((item["event_time_ms"],item["delta_quote"]))
            else:
                state["best_bid"],state["best_ask"] = item["best_bid"],item["best_ask"]
                state["bid_qty"],state["ask_qty"] = item["bid_qty"],item["ask_qty"]

    def snapshot(self, now_ms=None):
        now_ms = int(now_ms or time.time()*1000)
        result = {"source":"Binance public WebSocket","as_of_ms":now_ms,"markets":{}}
        with self._lock:
            for market,state in self._state.items():
                trades = list(state["trades"])
                d1 = [d for ts,d in trades if now_ms-60000 <= ts <= now_ms+2000]
                d5 = [d for ts,d in trades if now_ms-300000 <= ts <= now_ms+2000]
                age = now_ms-state["last_message_ms"] if state["last_message_ms"] else None
                trade_age = now_ms-state["last_trade_ms"] if state["last_trade_ms"] else None
                trade_fresh = trade_age is not None and -2000 <= trade_age <= 10000
                result["markets"][market] = {
                    "connected":bool(state["connected"]),
                    "fresh":age is not None and -2000 <= age <= 10000,
                    "trade_fresh":trade_fresh,"trade_age_ms":trade_age,
                    "last_trade_ms":state["last_trade_ms"],
                    "age_ms":age,"price":state["price"],"best_bid":state["best_bid"],
                    "best_ask":state["best_ask"],"bid_qty":state["bid_qty"],"ask_qty":state["ask_qty"],
                    # No trade sample is unavailable, not a real zero-delta reading.
                    "delta_1m_quote":sum(d1) if d1 else None,
                    "delta_5m_quote":sum(d5) if d5 else None,
                    "trade_count_1m":len(d1),"trade_count_5m":len(d5),"error":state["error"]}
        result["connected"] = all(x["connected"] for x in result["markets"].values())
        result["fresh"] = all(x["fresh"] for x in result["markets"].values())
        return result

    def stop(self):
        self._stop.set()
        with self._lock:
            apps=list(self._apps.values())
            self._apps.clear()
        for app in apps:
            try: app.close()
            except Exception: pass
        for thread in self._threads:
            if thread.is_alive(): thread.join(timeout=1.0)
