# -*- coding: utf-8 -*-
"""Offline safety and logic tests for BTC Liquidity Hunter 1.0."""
import unittest

from signal_engine import analyze_market, atr, ema
from coinglass_browser import parse_visible_summary, parse_visible_wall_events
from wall_events import WallEventMonitor


def make_bars(count=80, start=50000.0, step=5.0):
    bars = []
    for index in range(count):
        price = start + index * step
        bars.append({
            "open": price,
            "high": price + 8.0,
            "low": price - 8.0,
            "close": price + 2.0,
            "volume": 100.0 + (index % 7),
        })
    return bars


class EngineTests(unittest.TestCase):
    def test_ema_returns_numeric_value(self):
        self.assertGreater(ema([1, 2, 3, 4, 5], 3), 0)

    def test_atr_positive(self):
        self.assertGreater(atr(make_bars()), 0)

    def test_incomplete_snapshot_never_emits_entry(self):
        result = analyze_market({
            "critical_ok": False,
            "spot_klines": {},
            "futures_klines": {},
            "flow": {},
        })
        self.assertEqual(result["decision"], "WAIT")

    def test_no_entry_without_confirmed_flow(self):
        bars = make_bars()
        snapshot = {
            "critical_ok": True,
            "spot_klines": {"1d": bars, "4h": bars},
            "futures_klines": {"5m": bars, "15m": bars, "1m": bars},
            "flow": {
                "spot": {"delta_5m_quote": -1000, "current": {"delta_quote": -1000}},
                "futures": {"delta_5m_quote": -1000, "current": {"delta_quote": -1000}},
            },
            "open_interest": {"change_5m_pct": 0.0},
            "global_long_short": {"longShortRatio": 1.0},
            "depth": {},
        }
        result = analyze_market(snapshot)
        self.assertNotEqual(result["decision"], "ENTRY READY")

    def test_coinglass_visible_summary_extracts_metrics(self):
        body = """BTC Orderbook Heatmap\nLast price · Binance Perp\n91,234.50\n+0.15%\nBid depth · 0.5% below\n$123.4M\nAsk depth · 0.5% above\n$98.2M\nImbalance · ±0.5%\n-11.4%\nLargest bid wall\n90,800\n$25.0M\nLargest ask wall\n92,100\n$30.5M"""
        result = parse_visible_summary(body)
        self.assertTrue(result["available"])
        self.assertEqual(result["last_price"], 91234.5)
        self.assertEqual(result["bid_depth"], 123400000.0)
        self.assertEqual(result["ask_depth"], 98200000.0)
        self.assertEqual(result["imbalance_pct"], -11.4)
        self.assertEqual(result["largest_bid_wall_price"], 90800.0)
        self.assertEqual(result["largest_ask_wall_size"], 30500000.0)

    def test_coinglass_rejects_one_percent_when_half_percent_requested(self):
        body = """BTC Orderbook Heatmap
Last price · Binance Perp
91,234.50
Bid depth · 1% below
$123.4M
Ask depth · 1% above
$98.2M
Imbalance · ±1%
-11.4%"""
        result = parse_visible_summary(body)
        self.assertTrue(result["available"])  # Last price may still be valid.
        self.assertIsNone(result["bid_depth"])
        self.assertIsNone(result["ask_depth"])
        self.assertIsNone(result["imbalance_pct"])

    def test_coinglass_loading_page_does_not_invent_values(self):
        result = parse_visible_summary("BTC Orderbook Heatmap\\nConnecting\\nLoading…")
        self.assertFalse(result["available"])
        self.assertIsNone(result["imbalance_pct"])


    def test_coinglass_wall_events_parser_keeps_only_explicit_event_rows(self):
        payload = {
            "tab_found": True,
            "tab_selected": True,
            "rows": [
                {"cells": ["2026-12-28 10:15:00", "Placed", "Bid", "90,000", "$2.1M"],
                 "text": "2026-12-28 10:15:00 | Placed | Bid | 90,000 | $2.1M"},
                {"cells": ["2026-12-28 10:16:00", "Filled", "Bid", "90,000", "$2.1M"],
                 "text": "2026-12-28 10:16:00 | Filled | Bid | 90,000 | $2.1M"},
                {"cells": ["2026-12-28 10:17:00", "Pulled", "Ask", "91,000", "$1.8M"],
                 "text": "2026-12-28 10:17:00 | Pulled | Ask | 91,000 | $1.8M"},
                {"cells": ["No events"], "text": "No events"},
            ],
        }
        result = parse_visible_wall_events(payload)
        self.assertTrue(result["available"])
        self.assertTrue(result["tab_found"])
        self.assertTrue(result["tab_selected"])
        self.assertEqual([row["event_type"] for row in result["events"]],
                         ["PLACED", "FILLED", "PULLED"])
        self.assertEqual(result["events"][0]["time_label"], "2026-12-28 10:15:00")
        self.assertEqual(len(result["events"]), 3)

    def test_coinglass_wall_events_loading_or_missing_tab_returns_no_events(self):
        result = parse_visible_wall_events({"tab_found": False, "rows": []})
        self.assertFalse(result["available"])
        self.assertFalse(result["tab_found"])
        self.assertEqual(result["events"], [])

    def test_wall_monitor_detects_snapshot_changes_without_claiming_fill_or_pull(self):
        monitor = WallEventMonitor()

        def book(bid_wall_qty, ask_wall_qty, include_new_bid=False):
            bids = [{"price": 89900.0 - i * 0.1, "quantity": 0.01} for i in range(30)]
            asks = [{"price": 90100.0 + i * 0.1, "quantity": 0.01} for i in range(30)]
            bids.insert(0, {"price": 90000.0, "quantity": bid_wall_qty})
            if include_new_bid:
                bids.insert(1, {"price": 89800.0, "quantity": 20.0})
            if ask_wall_qty:
                asks.insert(0, {"price": 90200.0, "quantity": ask_wall_qty})
            return {
                "spot": {"levels": {"bids": bids, "asks": asks}},
                "futures": {"levels": {"bids": bids, "asks": asks}},
            }

        first = monitor.update(book(30.0, 20.0), 1_000_000)
        self.assertTrue(first["baseline_ready"])
        self.assertEqual(first["new_events"], [])

        second = monitor.update(book(50.0, 0.0, include_new_bid=True), 1_060_000)
        event_types = {event["event_type"] for event in second["new_events"]}
        self.assertIn("WALL_INCREASED", event_types)
        self.assertIn("WALL_APPEARED", event_types)
        self.assertIn("WALL_DISAPPEARED", event_types)
        self.assertFalse(any(event["event_type"] in ("WALL_FILLED", "WALL_PULLED")
                             for event in second["new_events"]))
        self.assertIn("does not prove Filled or Pulled", second["classification_note"])

    def test_wall_monitor_does_not_emit_disappearance_when_depth_is_missing(self):
        monitor = WallEventMonitor()
        levels = {
            "bids": [{"price": 90000.0, "quantity": 30.0}] +
                    [{"price": 89900.0 - i, "quantity": 0.01} for i in range(30)],
            "asks": [{"price": 90200.0, "quantity": 20.0}] +
                    [{"price": 90300.0 + i, "quantity": 0.01} for i in range(30)],
        }
        monitor.update({"spot": {"levels": levels}, "futures": {"levels": levels}}, 1_000_000)
        missing = monitor.update({"spot": None, "futures": None}, 1_060_000)
        self.assertEqual(missing["new_events"], [])
        self.assertTrue(missing["baseline_ready"])

    def test_output_contains_both_sides_and_engine_version(self):
        result = analyze_market({"critical_ok": False, "spot_klines": {}, "futures_klines": {}, "flow": {}})
        self.assertIn("long", result)
        self.assertIn("short", result)
        self.assertEqual(result["engine_version"], "1.0.0")


if __name__ == "__main__":
    unittest.main(verbosity=2)
