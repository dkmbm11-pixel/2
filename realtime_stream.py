# -*- coding: utf-8 -*-
"""RAM-only Binance Spot and USD-M Futures trade and synchronized depth streams."""
from __future__ import annotations

import json
import math
import threading
import time
from collections import deque
from urllib.request import Request, urlopen

SPOT_STREAM_URL = "wss://stream.binance.com:9443/stream?streams=btcusdt@trade/btcusdt@bookTicker"
FUTURES_TRADE_STREAM_URL = "wss://fstream.binance.com/market/stream?streams=btcusdt@aggTrade"
FUTURES_BOOK_STREAM_URL = "wss://fstream.binance.com/public/stream?streams=btcusdt@bookTicker"
SPOT_DEPTH_STREAM_URL = "wss://stream.binance.com:9443/stream?streams=btcusdt@depth@100ms"
FUTURES_DEPTH_STREAM_URL = "wss://fstream.binance.com/public/stream?streams=btcusdt@depth@100ms"

SPOT_DEPTH_SNAPSHOT_URL = "https://api.binance.com/api/v3/depth?symbol=BTCUSDT&limit=5000"
SPOT_DEPTH_SNAPSHOT_FALLBACK_URL = "https://data-api.binance.vision/api/v3/depth?symbol=BTCUSDT&limit=5000"
FUTURES_DEPTH_SNAPSHOT_URL = "https://fapi.binance.com/fapi/v1/depth?symbol=BTCUSDT&limit=1000"


def decode_stream_message(market, raw):
    """Decode trade, top-of-book and diff-depth events without mutating state."""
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
        if event == "depthUpdate":
            first_id = int(data.get("U"))
            final_id = int(data.get("u"))
            bids = data.get("b", [])
            asks = data.get("a", [])
            if final_id < first_id or not isinstance(bids, list) or not isinstance(asks, list):
                return None

            def validate_levels(rows):
                checked = []
                for row in rows:
                    if not isinstance(row, (list, tuple)) or len(row) < 2:
                        return None
                    price, quantity = float(row[0]), float(row[1])
                    if not math.isfinite(price) or not math.isfinite(quantity):
                        return None
                    if price <= 0 or quantity < 0:
                        return None
                    checked.append([price, quantity])
                return checked

            bids = validate_levels(bids)
            asks = validate_levels(asks)
            if bids is None or asks is None:
                return None
            return {
                "kind": "depth", "market": market,
                "first_update_id": first_id, "final_update_id": final_id,
                "previous_update_id": int(data["pu"]) if data.get("pu") is not None else None,
                "bids": bids, "asks": asks,
                "event_time_ms": int(data.get("E") or data.get("T") or time.time() * 1000),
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
    except (TypeError, ValueError, KeyError, json.JSONDecodeError, OverflowError):
        return None
    return None


class BinanceRealtimeStream:
    """Reconnecting public streams with sequence-checked, RAM-only local order books."""
    FRESH_MAX_AGE_MS = 10_000
    MIN_TRADES_1M = 3
    MAX_BOOK_LEVELS = 2500
    TRADE_BUFFER_MAXLEN = 100000

    def __init__(self, reconnect_seconds=3):
        self.reconnect_seconds = max(1, int(reconnect_seconds))
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._threads = []
        self._apps = {}
        self._state = {
            market: {
                "connected_trade": False, "connected_book": False, "connected_depth": False,
                "last_trade_ms": None, "last_book_ms": None, "last_depth_ms": None,
                "last_trade_received_ms": None, "last_book_received_ms": None,
                "last_depth_received_ms": None,
                "last_trade_received_monotonic_ms": None,
                "last_book_received_monotonic_ms": None,
                "last_depth_received_monotonic_ms": None,
                "price": None, "best_bid": None, "best_ask": None,
                "bid_qty": None, "ask_qty": None,
                "trades": deque(maxlen=self.TRADE_BUFFER_MAXLEN),
                "depth_buffer": deque(maxlen=5000),
                "depth_levels": {"bids": {}, "asks": {}},
                "depth_update_id": None, "depth_synced": False,
                "depth_sync_running": False, "depth_event": threading.Event(),
                "trade_error": None, "book_error": None, "depth_error": None,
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
            ("spot", SPOT_DEPTH_STREAM_URL, ("depth",)),
            ("futures", FUTURES_DEPTH_STREAM_URL, ("depth",)),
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
                was_connected = bool(state.get("connected_" + channel))
                state["connected_" + channel] = bool(connected)
                error_key = channel + "_error"
                if error is not None:
                    state[error_key] = str(error)[:240]
                elif connected:
                    state[error_key] = None

                # A trade window must never bridge a WebSocket outage. Reset
                # the rolling sample buffer at both sides of a connection change.
                if channel == "trade":
                    if connected and not was_connected:
                        state["trades"].clear()
                        state["last_trade_ms"] = None
                        state["last_trade_received_ms"] = None
                        state["last_trade_received_monotonic_ms"] = None
                    elif not connected and was_connected:
                        state["trades"].clear()
                        state["last_trade_ms"] = None
                        state["last_trade_received_ms"] = None
                        state["last_trade_received_monotonic_ms"] = None

    def _run_market(self, market, url, channels):
        channel_key = market + ":" + "+".join(channels)
        try:
            import websocket
        except ImportError:
            self._set_connection(market, channels, False, "Missing websocket-client dependency")
            return

        while not self._stop.is_set():
            def on_open(_ws):
                self._set_connection(market, channels, True)
                if "depth" in channels:
                    self._start_depth_sync(market)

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

    @staticmethod
    def _book_side(rows):
        result = {}
        for row in rows or []:
            if not isinstance(row, (list, tuple)) or len(row) < 2:
                continue
            try:
                price, quantity = float(row[0]), float(row[1])
            except (TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(price) or not math.isfinite(quantity) or price <= 0 or quantity < 0:
                continue
            if quantity == 0:
                result.pop(price, None)
            else:
                result[price] = quantity
        return result

    @classmethod
    def _apply_levels(cls, levels, event):
        for side, field in (("bids", "bids"), ("asks", "asks")):
            target = levels[side]
            for row in event.get(field, []):
                if not isinstance(row, (list, tuple)) or len(row) < 2:
                    continue
                try:
                    price, quantity = float(row[0]), float(row[1])
                except (TypeError, ValueError, OverflowError):
                    continue
                if not math.isfinite(price) or not math.isfinite(quantity) or price <= 0 or quantity < 0:
                    continue
                if quantity == 0:
                    target.pop(price, None)
                else:
                    target[price] = quantity
            if len(target) > cls.MAX_BOOK_LEVELS:
                ordered = sorted(target, reverse=(side == "bids"))
                keep = set(ordered[:cls.MAX_BOOK_LEVELS])
                for price in tuple(target):
                    if price not in keep:
                        target.pop(price, None)

    def _fetch_depth_snapshot(self, market):
        urls = (
            (SPOT_DEPTH_SNAPSHOT_URL, SPOT_DEPTH_SNAPSHOT_FALLBACK_URL)
            if market == "spot"
            else (FUTURES_DEPTH_SNAPSHOT_URL,)
        )
        errors = []
        for url in urls:
            try:
                request = Request(
                    url,
                    headers={"User-Agent": "BTC-Liquidity-Hunter-1.0"},
                    method="GET",
                )
                with urlopen(request, timeout=12) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                if not isinstance(payload, dict) or "lastUpdateId" not in payload:
                    raise ValueError("Invalid %s depth snapshot" % market)
                bids = self._book_side(payload.get("bids", []))
                asks = self._book_side(payload.get("asks", []))
                if not bids or not asks:
                    raise ValueError("Empty %s depth snapshot" % market)
                return int(payload["lastUpdateId"]), {"bids": bids, "asks": asks}
            except Exception as exc:
                errors.append("%s: %s" % (url.split("/")[2], str(exc)[:180]))
        raise RuntimeError("%s depth snapshot unavailable: %s" % (market, " | ".join(errors)))

    def _start_depth_sync(self, market, preserve_buffer=False):
        with self._lock:
            state = self._state[market]
            if state["depth_sync_running"] or self._stop.is_set():
                return
            state["depth_sync_running"] = True
            state["depth_synced"] = False
            state["depth_update_id"] = None
            state["depth_levels"] = {"bids": {}, "asks": {}}
            if not preserve_buffer:
                state["depth_buffer"].clear()
            state["depth_event"].clear()
            state["depth_error"] = None
        thread = threading.Thread(
            target=self._sync_depth, args=(market,),
            name="Binance-%s-depth-sync" % market, daemon=True,
        )
        thread.start()

    def _sync_depth(self, market):
        """Bridge buffered diffs to a REST snapshot and reject any sequence gap."""
        state = self._state[market]
        try:
            while not self._stop.is_set() and state["connected_depth"]:
                try:
                    snapshot_id, levels = self._fetch_depth_snapshot(market)
                except Exception as exc:
                    with self._lock:
                        state["depth_error"] = ("Snapshot: " + str(exc))[:240]
                    self._stop.wait(3)
                    continue

                need_new_snapshot = False
                while not self._stop.is_set() and state["connected_depth"]:
                    state["depth_event"].wait(1.0)
                    state["depth_event"].clear()
                    with self._lock:
                        events = list(state["depth_buffer"])
                        if not events:
                            continue
                        def bridges_snapshot(event):
                            if market == "futures":
                                # USD-M Futures uses lastUpdateId (not lastUpdateId + 1)
                                # for the first diff event, and may bridge directly by pu.
                                return (
                                    event["final_update_id"] >= snapshot_id
                                    and event["first_update_id"] <= snapshot_id
                                ) or event.get("previous_update_id") == snapshot_id
                            return (
                                event["final_update_id"] > snapshot_id
                                and event["first_update_id"] <= snapshot_id + 1
                                <= event["final_update_id"]
                            )

                        bridge_index = next((
                            index for index, event in enumerate(events)
                            if bridges_snapshot(event)
                        ), None)
                        if bridge_index is None:
                            if market == "futures":
                                later = [
                                    event for event in events
                                    if event["final_update_id"] >= snapshot_id
                                ]
                                sequence_gap = bool(later)
                            else:
                                later = [
                                    event for event in events
                                    if event["final_update_id"] > snapshot_id
                                ]
                                sequence_gap = bool(
                                    later and min(event["first_update_id"] for event in later)
                                    > snapshot_id + 1
                                )
                            if sequence_gap:
                                state["depth_buffer"].clear()
                                need_new_snapshot = True
                                state["depth_error"] = "Depth snapshot bridge gap; resynchronizing"
                                break
                            state["depth_buffer"] = deque(
                                (event for event in events if event["final_update_id"] > snapshot_id),
                                maxlen=5000,
                            )
                            continue

                        local = {"bids": dict(levels["bids"]), "asks": dict(levels["asks"])}
                        local_id = snapshot_id
                        gap = False
                        for index, event in enumerate(events[bridge_index:]):
                            final_id = event["final_update_id"]
                            if final_id <= local_id:
                                continue
                            if index == 0:
                                if market == "futures":
                                    valid_first = (
                                        event["first_update_id"] <= local_id <= final_id
                                        or event.get("previous_update_id") == local_id
                                    )
                                else:
                                    valid_first = event["first_update_id"] <= local_id + 1 <= final_id
                                if not valid_first:
                                    gap = True
                                    break
                            elif market == "futures":
                                if event.get("previous_update_id") != local_id:
                                    gap = True
                                    break
                            elif event["first_update_id"] > local_id + 1:
                                gap = True
                                break
                            self._apply_levels(local, event)
                            local_id = final_id

                        if gap:
                            state["depth_buffer"].clear()
                            need_new_snapshot = True
                            state["depth_error"] = "Depth update sequence gap; resynchronizing"
                            break

                        state["depth_levels"] = local
                        state["depth_update_id"] = local_id
                        state["depth_synced"] = True
                        latest_depth_event = events[-1]
                        state["last_depth_ms"] = latest_depth_event["event_time_ms"]
                        state["last_depth_received_ms"] = latest_depth_event.get(
                            "received_at_ms", int(time.time() * 1000)
                        )
                        state["last_depth_received_monotonic_ms"] = latest_depth_event.get(
                            "received_monotonic_ms", int(time.monotonic() * 1000)
                        )
                        state["depth_buffer"].clear()
                        state["depth_error"] = None
                        return
                if not need_new_snapshot:
                    break
        finally:
            with self._lock:
                state["depth_sync_running"] = False
                if not state["depth_synced"] and state["connected_depth"] and not self._stop.is_set():
                    state["depth_error"] = state["depth_error"] or "Waiting for a continuous depth sequence"

    def _ingest(self, market, raw):
        item = decode_stream_message(market, raw)
        if not item:
            return
        received_at_ms = int(time.time() * 1000)
        received_monotonic_ms = int(time.monotonic() * 1000)
        item["received_at_ms"] = received_at_ms
        item["received_monotonic_ms"] = received_monotonic_ms
        restart_depth_sync = False
        with self._lock:
            state = self._state[market]
            if item["kind"] == "trade":
                state["last_trade_ms"] = item["event_time_ms"]
                state["last_trade_received_ms"] = received_at_ms
                state["last_trade_received_monotonic_ms"] = received_monotonic_ms
                state["price"] = item["price"]
                state["trades"].append((
                    item["event_time_ms"], received_at_ms,
                    received_monotonic_ms, item["delta_quote"],
                ))
            elif item["kind"] == "book":
                state["last_book_ms"] = item["event_time_ms"]
                state["last_book_received_ms"] = received_at_ms
                state["last_book_received_monotonic_ms"] = received_monotonic_ms
                state["best_bid"], state["best_ask"] = item["best_bid"], item["best_ask"]
                state["bid_qty"], state["ask_qty"] = item["bid_qty"], item["ask_qty"]
            else:
                if not state["depth_synced"]:
                    state["depth_buffer"].append(item)
                    state["depth_event"].set()
                    restart_depth_sync = not state["depth_sync_running"]
                else:
                    current_id = state["depth_update_id"]
                    final_id = item["final_update_id"]
                    if final_id <= current_id:
                        return
                    sequence_gap = (
                        item.get("previous_update_id") != current_id
                        if market == "futures"
                        else item["first_update_id"] > current_id + 1
                    )
                    if sequence_gap:
                        state["depth_synced"] = False
                        state["depth_update_id"] = None
                        state["depth_levels"] = {"bids": {}, "asks": {}}
                        state["depth_buffer"].clear()
                        state["depth_buffer"].append(item)
                        state["depth_event"].set()
                        state["depth_error"] = "Depth update sequence gap; resynchronizing"
                        restart_depth_sync = True
                    else:
                        self._apply_levels(state["depth_levels"], item)
                        state["depth_update_id"] = final_id
                        state["last_depth_ms"] = item["event_time_ms"]
                        state["last_depth_received_ms"] = received_at_ms
                        state["last_depth_received_monotonic_ms"] = received_monotonic_ms
        if restart_depth_sync:
            self._start_depth_sync(market, preserve_buffer=True)

    @classmethod
    def _is_fresh(cls, received_monotonic_ms, now_monotonic_ms):
        """Freshness is measured from local receipt time, never exchange event time."""
        if received_monotonic_ms is None:
            return False
        age_ms = now_monotonic_ms - received_monotonic_ms
        return 0 <= age_ms <= cls.FRESH_MAX_AGE_MS

    @staticmethod
    def _depth_summary(levels):
        bids, asks = levels.get("bids", {}), levels.get("asks", {})
        if not bids or not asks:
            return None
        best_bid = max(bids)
        best_ask = min(asks)
        if best_bid <= 0 or best_ask <= best_bid:
            return None
        mid = (best_bid + best_ask) / 2.0
        lower, upper = mid * 0.995, mid * 1.005
        bid_qty = sum(qty for price, qty in bids.items() if price >= lower)
        ask_qty = sum(qty for price, qty in asks.items() if price <= upper)
        total = bid_qty + ask_qty
        coverage = min(bids) <= lower and max(asks) >= upper
        return {
            "best_bid": best_bid, "best_ask": best_ask, "mid": mid,
            "spread_pct": ((best_ask - best_bid) / mid) * 100.0,
            "bid_qty_0_5pct": bid_qty, "ask_qty_0_5pct": ask_qty,
            "imbalance": (bid_qty - ask_qty) / total if total else 0.0,
            "levels_covered_0_5pct": coverage,
            "source": "sequence-synced websocket depth",
        }

    def snapshot(self, now_ms=None, now_monotonic_ms=None):
        now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
        now_monotonic_ms = (
            int(time.monotonic() * 1000)
            if now_monotonic_ms is None else int(now_monotonic_ms)
        )
        result = {"source": "Binance public WebSocket", "as_of_ms": now_ms, "markets": {}}
        window_specs = (("1m", 60_000), ("5m", 300_000), ("15m", 900_000))
        with self._lock:
            for market, state in self._state.items():
                trades = list(state["trades"])
                buffer_oldest_ms = trades[0][2] if trades else None
                buffer_span_ms = (
                    max(0, now_monotonic_ms - buffer_oldest_ms)
                    if buffer_oldest_ms is not None else 0
                )
                windows = {}
                for label, window_ms in window_specs:
                    cutoff_ms = now_monotonic_ms - window_ms
                    samples = [
                        trade for trade in trades
                        if cutoff_ms <= trade[2] <= now_monotonic_ms
                    ]
                    count = len(samples)
                    partial_delta = (
                        sum(trade[3] for trade in samples) if samples else None
                    )
                    coverage_ms = min(window_ms, buffer_span_ms)
                    duration_ready = coverage_ms >= window_ms
                    window_ready = duration_ready and count >= self.MIN_TRADES_1M
                    windows[label] = {
                        "count": count,
                        "partial_delta": partial_delta,
                        "coverage_ms": coverage_ms,
                        "duration_ready": duration_ready,
                        "ready": window_ready,
                    }

                trade_received_mono = state["last_trade_received_monotonic_ms"]
                book_received_mono = state["last_book_received_monotonic_ms"]
                depth_received_mono = state["last_depth_received_monotonic_ms"]
                trade_age_ms = (now_monotonic_ms - trade_received_mono
                                if trade_received_mono is not None else None)
                book_age_ms = (now_monotonic_ms - book_received_mono
                               if book_received_mono is not None else None)
                depth_age_ms = (now_monotonic_ms - depth_received_mono
                                if depth_received_mono is not None else None)
                trade_fresh = self._is_fresh(trade_received_mono, now_monotonic_ms)
                book_fresh = self._is_fresh(book_received_mono, now_monotonic_ms)
                depth_fresh = self._is_fresh(depth_received_mono, now_monotonic_ms)
                depth = self._depth_summary(state["depth_levels"]) if state["depth_synced"] else None
                depth_coverage = bool(depth and depth.get("levels_covered_0_5pct"))
                delta_source = (
                    "realtime Spot trade" if market == "spot"
                    else "realtime Futures aggTrade"
                )
                row = {
                    "connected": bool(state["connected_trade"] and state["connected_book"] and state["connected_depth"]),
                    "trade_connected": bool(state["connected_trade"]),
                    "book_connected": bool(state["connected_book"]),
                    "depth_connected": bool(state["connected_depth"]),
                    "trade_fresh": trade_fresh, "book_fresh": book_fresh,
                    "depth_fresh": depth_fresh,
                    "trade_age_ms": trade_age_ms,
                    "book_age_ms": book_age_ms,
                    "depth_age_ms": depth_age_ms,
                    "trade_event_time_ms": state["last_trade_ms"],
                    "book_event_time_ms": state["last_book_ms"],
                    "depth_event_time_ms": state["last_depth_ms"],
                    "trade_received_at_ms": state["last_trade_received_ms"],
                    "book_received_at_ms": state["last_book_received_ms"],
                    "depth_received_at_ms": state["last_depth_received_ms"],
                    "trade_buffer_span_ms": buffer_span_ms,
                    "trade_buffer_samples": len(trades),
                    "depth_synced": bool(state["depth_synced"]),
                    "depth_update_id": state["depth_update_id"],
                    "depth_coverage": depth_coverage,
                    "depth_ready": bool(state["connected_depth"] and depth_fresh
                                        and state["depth_synced"] and depth_coverage),
                    "price": state["price"],
                    "best_bid": state["best_bid"], "best_ask": state["best_ask"],
                    "bid_qty": state["bid_qty"], "ask_qty": state["ask_qty"],
                    "depth": depth,
                    "trade_error": state["trade_error"], "book_error": state["book_error"],
                    "depth_error": state["depth_error"],
                    "error": state["trade_error"] or state["book_error"] or state["depth_error"],
                    "trade_delta_source": delta_source,
                }
                for label, window in windows.items():
                    row["trade_count_" + label] = window["count"]
                    row["trade_window_coverage_ms_" + label] = window["coverage_ms"]
                    row["trade_window_duration_ready_" + label] = window["duration_ready"]
                    row["trade_window_ready_" + label] = window["ready"]
                    row["delta_" + label + "_partial_quote"] = window["partial_delta"]
                    row["delta_" + label + "_quote"] = (
                        window["partial_delta"] if window["ready"] else None
                    )
                    row["delta_" + label + "_source"] = (
                        delta_source if window["ready"] else "warming up / insufficient window"
                    )
                result["markets"][market] = row

        for channel in ("trade", "book", "depth"):
            result[channel + "_connected"] = all(
                item[channel + "_connected"] for item in result["markets"].values()
            )
            result[channel + "_fresh"] = all(
                item[channel + "_fresh"] for item in result["markets"].values()
            )
        result["depth_ready"] = all(
            item["depth_ready"] for item in result["markets"].values()
        )
        result["connected"] = (
            result["trade_connected"] and result["book_connected"] and result["depth_connected"]
        )
        result["fresh"] = (
            result["trade_fresh"] and result["book_fresh"] and result["depth_fresh"]
        )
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
        for state in self._state.values():
            state["depth_event"].set()
        for thread in self._threads:
            if thread.is_alive():
                thread.join(timeout=1.0)
