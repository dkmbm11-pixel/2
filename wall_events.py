# -*- coding: utf-8 -*-
"""Detect observed BTCUSDT order-book wall changes from RAM-only snapshots.

This module compares periodic Binance REST depth snapshots. It does not claim
that a disappearing wall was filled or pulled; that distinction requires
sequenced depth updates and trade-level correlation.
"""
from __future__ import annotations

from collections import deque
import statistics


MIN_WALL_NOTIONAL_USDT = 1_000_000.0
MEDIAN_MULTIPLE = 4.0
MAX_CANDIDATES_PER_SIDE = 60
SAME_WALL_TOLERANCE_BPS = 2.5
MOVED_WALL_TOLERANCE_BPS = 20.0
EVENT_HISTORY_LIMIT = 80
RELOAD_WINDOW_MS = 10 * 60 * 1000


def _float(value):
    try:
        number = float(value)
        if number != number or number in (float("inf"), float("-inf")):
            return None
        return number
    except (TypeError, ValueError, OverflowError):
        return None


def _as_level(item):
    if isinstance(item, dict):
        price = _float(item.get("price"))
        quantity = _float(item.get("quantity", item.get("qty")))
    elif isinstance(item, (tuple, list)) and len(item) >= 2:
        price, quantity = _float(item[0]), _float(item[1])
    else:
        return None
    if price is None or quantity is None or price <= 0 or quantity <= 0:
        return None
    return {"price": price, "quantity": quantity, "notional_usdt": price * quantity}


def _price_key(price):
    # BTCUSDT tick size is 0.1 USDT on Binance.
    return round(float(price), 1)


def _distance_bps(a, b):
    if not a or not b:
        return float("inf")
    return abs(a - b) / ((a + b) / 2.0) * 10_000.0


class WallEventMonitor:
    """Compare consecutive Spot/Futures books; all state remains in RAM."""

    def __init__(self):
        self._previous = {}
        self._reload_watch = {}
        self._history = deque(maxlen=EVENT_HISTORY_LIMIT)
        self._baseline_ready = False

    @staticmethod
    def _candidates(levels):
        rows = []
        for item in levels or []:
            parsed = _as_level(item)
            if parsed:
                rows.append(parsed)
        if not rows:
            return []
        median_notional = statistics.median(row["notional_usdt"] for row in rows)
        threshold = max(MIN_WALL_NOTIONAL_USDT, median_notional * MEDIAN_MULTIPLE)
        selected = [row for row in rows if row["notional_usdt"] >= threshold]
        selected.sort(key=lambda row: row["notional_usdt"], reverse=True)
        return selected[:MAX_CANDIDATES_PER_SIDE]

    @staticmethod
    def _event(event_type, market, side, current, previous, timestamp_ms, certainty):
        current = current or {}
        previous = previous or {}
        current_notional = current.get("notional_usdt")
        previous_notional = previous.get("notional_usdt")
        change_pct = None
        if current_notional is not None and previous_notional:
            change_pct = (current_notional / previous_notional - 1.0) * 100.0
        return {
            "event_type": event_type,
            "market": market,
            "side": side,
            "price": current.get("price", previous.get("price")),
            "previous_price": previous.get("price"),
            "notional_usdt": current_notional,
            "previous_notional_usdt": previous_notional,
            "change_pct": change_pct,
            "timestamp_ms": int(timestamp_ms),
            "certainty": certainty,
            "source": "Binance REST order-book snapshots",
        }

    def _process_side(self, market, side, levels, timestamp_ms):
        key = (market, side)
        current = self._candidates(levels)
        previous = self._previous.get(key)
        self._previous[key] = current
        if previous is None:
            return []

        unmatched_previous = set(range(len(previous)))
        unmatched_current = set(range(len(current)))
        pairs = []

        # First match the same visible price level.
        for old_index, old in enumerate(previous):
            if not unmatched_previous:
                break
            candidates = [
                (new_index, new)
                for new_index, new in enumerate(current)
                if new_index in unmatched_current
                and _distance_bps(old["price"], new["price"]) <= SAME_WALL_TOLERANCE_BPS
            ]
            if candidates:
                new_index, new = min(
                    candidates,
                    key=lambda pair: _distance_bps(old["price"], pair[1]["price"]),
                )
                pairs.append((old, new, "same_price"))
                unmatched_previous.discard(old_index)
                unmatched_current.discard(new_index)

        # A similar-sized wall close by is treated as a possible move, not a fill.
        move_candidates = []
        for old_index in unmatched_previous:
            old = previous[old_index]
            for new_index in unmatched_current:
                new = current[new_index]
                distance = _distance_bps(old["price"], new["price"])
                ratio = new["notional_usdt"] / max(old["notional_usdt"], 1.0)
                if distance <= MOVED_WALL_TOLERANCE_BPS and 0.55 <= ratio <= 1.80:
                    move_candidates.append((distance, old_index, new_index))
        for distance, old_index, new_index in sorted(move_candidates):
            if old_index not in unmatched_previous or new_index not in unmatched_current:
                continue
            old, new = previous[old_index], current[new_index]
            pairs.append((old, new, "moved"))
            unmatched_previous.discard(old_index)
            unmatched_current.discard(new_index)

        events = []
        for old, new, match_type in pairs:
            watch_key = (market, side, _price_key(new["price"]))
            watch = self._reload_watch.get(watch_key)
            if match_type == "moved":
                events.append(self._event(
                    "WALL_MOVED", market, side, new, old, timestamp_ms,
                    "price_match_inferred",
                ))
                continue

            old_value = old["notional_usdt"]
            new_value = new["notional_usdt"]
            if watch and timestamp_ms - watch["timestamp_ms"] <= RELOAD_WINDOW_MS:
                recovered_from = max(watch["previous_notional"] * 0.80,
                                      watch["low_notional"] * 1.35)
                if new_value >= recovered_from and new_value >= MIN_WALL_NOTIONAL_USDT:
                    events.append(self._event(
                        "WALL_RELOADED", market, side, new, old, timestamp_ms,
                        "recovery_inferred_from_snapshots",
                    ))
                    self._reload_watch.pop(watch_key, None)
                    continue

            if new_value >= old_value * 1.50 and new_value - old_value >= 500_000:
                events.append(self._event(
                    "WALL_INCREASED", market, side, new, old, timestamp_ms,
                    "snapshot_observed",
                ))
            elif new_value <= old_value * 0.65 and old_value - new_value >= 500_000:
                events.append(self._event(
                    "WALL_REDUCED", market, side, new, old, timestamp_ms,
                    "snapshot_observed",
                ))
                self._reload_watch[watch_key] = {
                    "previous_notional": old_value,
                    "low_notional": new_value,
                    "timestamp_ms": int(timestamp_ms),
                }

        for old_index in sorted(unmatched_previous):
            old = previous[old_index]
            watch_key = (market, side, _price_key(old["price"]))
            self._reload_watch[watch_key] = {
                "previous_notional": old["notional_usdt"],
                "low_notional": 0.0,
                "timestamp_ms": int(timestamp_ms),
            }
            events.append(self._event(
                "WALL_DISAPPEARED", market, side, None, old, timestamp_ms,
                "snapshot_observed_fill_or_pull_unverified",
            ))

        for new_index in sorted(unmatched_current):
            new = current[new_index]
            watch_key = (market, side, _price_key(new["price"]))
            watch = self._reload_watch.get(watch_key)
            if watch and timestamp_ms - watch["timestamp_ms"] <= RELOAD_WINDOW_MS:
                events.append(self._event(
                    "WALL_RELOADED", market, side, new, None, timestamp_ms,
                    "reappearance_inferred_from_snapshots",
                ))
                self._reload_watch.pop(watch_key, None)
            else:
                events.append(self._event(
                    "WALL_APPEARED", market, side, new, None, timestamp_ms,
                    "snapshot_observed",
                ))

        # Expire old recovery candidates so stale walls cannot be labelled reloaded.
        for watch_key, watch in list(self._reload_watch.items()):
            if timestamp_ms - watch["timestamp_ms"] > RELOAD_WINDOW_MS:
                self._reload_watch.pop(watch_key, None)
        return events

    def update(self, depth, timestamp_ms=None):
        """Process one paired Spot/Futures depth snapshot and return recent events."""
        timestamp_ms = int(timestamp_ms or 0)
        if timestamp_ms <= 0:
            import time
            timestamp_ms = int(time.time() * 1000)
        depth = depth if isinstance(depth, dict) else {}
        new_events = []
        tracked = {}
        valid_book_seen = False
        for market in ("spot", "futures"):
            book = depth.get(market)
            if not isinstance(book, dict) or not isinstance(book.get("levels"), dict):
                for side in ("bid", "ask"):
                    tracked[market + "_" + side] = len(self._previous.get((market, side.upper()), []))
                continue
            levels = book["levels"]
            for side, level_key in (("BID", "bids"), ("ASK", "asks")):
                side_levels = levels.get(level_key)
                # An absent/empty side is treated as missing data, never as a wall removal.
                if not isinstance(side_levels, list) or not side_levels:
                    tracked[market + "_" + side.lower()] = len(self._previous.get((market, side), []))
                    continue
                valid_book_seen = True
                tracked[market + "_" + side.lower()] = len(self._candidates(side_levels))
                new_events.extend(self._process_side(market, side, side_levels, timestamp_ms))
        self._baseline_ready = self._baseline_ready or valid_book_seen
        self._history.extend(new_events)
        return {
            "available": self._baseline_ready,
            "baseline_ready": self._baseline_ready,
            "source": "Binance REST order-book snapshots (top 500 levels)",
            "tracked_wall_count": tracked,
            "new_events": new_events,
            "recent_events": list(self._history),
            "history_limit": EVENT_HISTORY_LIMIT,
            "interval_note": "Observed between scans; normally about 60 seconds, not a sequenced live depth stream.",
            "classification_note": "WALL_DISAPPEARED does not prove Filled or Pulled. Fill/cancel classification is not enabled.",
        }
