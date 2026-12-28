# -*- coding: utf-8 -*-
"""Offline safety and logic tests for BTC Liquidity Hunter 1.0."""
import os
import unittest
from datetime import datetime
from unittest.mock import patch

from signal_engine import analyze_market, atr, ema
from coinglass_browser import CoinGlassBrowserFeed, parse_visible_summary, parse_visible_wall_events
from realtime_stream import (\n    BinanceRealtimeStream, decode_stream_message,\n    FUTURES_TRADE_STREAM_URL, FUTURES_BOOK_STREAM_URL,\n)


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


class BrowserDetectionTests(unittest.TestCase):
    def test_explicit_coinglass_browser_path_has_priority(self):
        selected = "/opt/test-browser/chromium"
        with patch.dict(os.environ, {"COINGLASS_BROWSER_PATH": selected}, clear=True):
            with patch("coinglass_browser.shutil.which", return_value=None):
                with patch("coinglass_browser.os.path.isfile", side_effect=lambda path: path == selected):
                    self.assertEqual(CoinGlassBrowserFeed._browser_path(), selected)

    def test_chromium_is_detected_from_windows_install_location(self):
        expected = os.path.join("/tmp/programfiles", "Chromium", "Application", "chrome.exe")
        env = {
            "PROGRAMFILES": "/tmp/programfiles",
            "PROGRAMFILES(X86)": "/tmp/programfiles-x86",
            "LOCALAPPDATA": "/tmp/localappdata",
        }
        with patch.dict(os.environ, env, clear=True):
            with patch("coinglass_browser.shutil.which", return_value=None):
                with patch("coinglass_browser.os.path.isfile", side_effect=lambda path: path == expected):
                    self.assertEqual(CoinGlassBrowserFeed._browser_path(), expected)

    def test_chromium_browser_on_path_is_detected(self):
        expected = "/usr/bin/chromium"
        with patch.dict(os.environ, {}, clear=True):
            with patch("coinglass_browser.shutil.which", side_effect=lambda name: expected if name == "chromium" else None):
                with patch("coinglass_browser.os.path.isfile", side_effect=lambda path: path == expected):
                    self.assertEqual(CoinGlassBrowserFeed._browser_path(), expected)


class RealtimeStreamTests(unittest.TestCase):
    def test_trade_delta_sign_uses_aggressor_side(self):
        buy = decode_stream_message("spot", '{"data":{"e":"trade","p":"90000","q":"0.2","m":false,"T":1000}}')
        sell = decode_stream_message("spot", '{"data":{"e":"trade","p":"90000","q":"0.2","m":true,"T":1000}}')
        self.assertEqual(buy["delta_quote"], 18000.0)
        self.assertEqual(sell["delta_quote"], -18000.0)

    def test_futures_trade_and_book_use_their_official_routed_endpoints(self):
        self.assertIn("fstream.binance.com/market/stream?", FUTURES_TRADE_STREAM_URL)
        self.assertIn("btcusdt@aggTrade", FUTURES_TRADE_STREAM_URL)
        self.assertIn("fstream.binance.com/public/stream?", FUTURES_BOOK_STREAM_URL)
        self.assertIn("btcusdt@bookTicker", FUTURES_BOOK_STREAM_URL)

    def test_futures_book_and_trade_freshness_are_independent(self):
        stream = BinanceRealtimeStream()
        stream._set_connection("futures", ("book",), True)
        stream._ingest(
            "futures",
            '{"data":{"e":"bookTicker","b":"90000","B":"1.0","a":"90001","A":"0.8","E":1000000}}',
        )
        market = stream.snapshot(now_ms=1000000)["markets"]["futures"]
        self.assertTrue(market["book_connected"])
        self.assertTrue(market["book_fresh"])
        self.assertFalse(market["trade_connected"])
        self.assertFalse(market["trade_fresh"])
        self.assertIsNone(market["delta_5m_quote"])

        stream._set_connection("futures", ("trade",), True)
        stream._ingest(
            "futures",
            '{"data":{"e":"aggTrade","p":"50000","q":"0.25","m":false,"T":1000000}}',
        )
        market = stream.snapshot(now_ms=1000000)["markets"]["futures"]
        self.assertTrue(market["trade_connected"])
        self.assertTrue(market["trade_fresh"])
        self.assertEqual(market["trade_count_5m"], 1)
        self.assertEqual(market["delta_5m_quote"], 12500.0)

    def test_futures_trade_stale_status_not_hidden_by_fresh_book(self):
        stream = BinanceRealtimeStream()
        stream._set_connection("futures", ("trade", "book"), True)
        stream._ingest(
            "futures",
            '{"data":{"e":"aggTrade","p":"50000","q":"0.25","m":false,"T":1000000}}',
        )
        stream._ingest(
            "futures",
            '{"data":{"e":"bookTicker","b":"90000","B":"1.0","a":"90001","A":"0.8","E":1020000}}',
        )
        market = stream.snapshot(now_ms=1020000)["markets"]["futures"]
        self.assertTrue(market["book_fresh"])
        self.assertFalse(market["trade_fresh"])

    def test_book_ticker_decode(self):
        row = decode_stream_message("futures", '{"data":{"e":"bookTicker","b":"90000","B":"1.2","a":"90001","A":"0.8"}}')
        self.assertEqual(row["best_bid"], 90000.0)
        self.assertEqual(row["best_ask"], 90001.0)
        self.assertEqual(row["bid_qty"], 1.2)

    def test_book_ticker_does_not_make_futures_delta_fresh_without_trades(self):
        stream = BinanceRealtimeStream()
        stream._ingest(
            "futures",
            '{"data":{"e":"bookTicker","b":"90000","B":"1.0","a":"90001","A":"0.8","E":1000000}}',
        )
        market = stream.snapshot(now_ms=1000000)["markets"]["futures"]
        self.assertTrue(market["book_fresh"])  # The book feed is active.
        self.assertFalse(market["trade_fresh"])  # No aggTrade has arrived.
        self.assertIsNone(market["delta_5m_quote"])
        self.assertEqual(market["trade_count_5m"], 0)

    def test_futures_aggtrade_produces_a_real_signed_delta(self):
        stream = BinanceRealtimeStream()
        stream._ingest(
            "futures",
            '{"data":{"e":"aggTrade","p":"50000","q":"0.25","m":false,"T":1000000}}',
        )
        market = stream.snapshot(now_ms=1000000)["markets"]["futures"]
        self.assertTrue(market["trade_fresh"])
        self.assertEqual(market["trade_count_5m"], 1)
        self.assertEqual(market["delta_5m_quote"], 12500.0)

    def test_futures_aggtrade_seller_initiated_is_negative(self):
        stream = BinanceRealtimeStream()
        stream._ingest(
            "futures",
            '{"data":{"e":"aggTrade","p":"50000","q":"0.25","m":true,"T":1000000}}',
        )
        market = stream.snapshot(now_ms=1000000)["markets"]["futures"]
        self.assertTrue(market["trade_fresh"])
        self.assertEqual(market["delta_5m_quote"], -12500.0)

    def test_invalid_stream_payload_is_ignored(self):
        self.assertIsNone(decode_stream_message("spot", "not-json"))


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
                {"cells": ["—", "PLACED", "Placed"], "text": "— | PLACED | Placed"},
                {"cells": ["—", "PULLED", "Pulled"], "text": "— | PULLED | Pulled"},
                {"cells": ["—", "FILLED", "Filled"], "text": "— | FILLED | Filled"},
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

    def test_wall_event_parser_requires_explicit_event_types_and_keeps_diagnostics(self):
        payload = {
            "tab_found": True,
            "tab_selected": True,
            "rows": [
                {"cells": ["2026-12-28 10:15:00", "Bid wall placed", "89,900", "$1.8M"],
                 "text": "2026-12-28 10:15:00 | Bid wall placed | 89,900 | $1.8M"},
                {"cells": ["2026-12-28 10:16:00", "Bid wall pulled", "89,900", "$1.8M"],
                 "text": "2026-12-28 10:16:00 | Bid wall pulled | 89,900 | $1.8M"},
            ],
            "error": None,
        }
        result = parse_visible_wall_events(payload)
        self.assertTrue(result["available"])
        self.assertEqual([x["event_type"] for x in result["events"]], ["PLACED", "PULLED"])

    def test_wall_event_parser_keeps_newest_first_source_order(self):
        rows = []
        for minute in range(59, 7, -1):
            stamp = f"2026-12-28 23:{minute:02d}:00"
            rows.append({
                "cells": [stamp, "Filled", "Bid", str(90000 - minute), "$2.0M"],
                "text": f"{stamp} | Filled | Bid | {90000 - minute} | $2.0M",
            })
        result = parse_visible_wall_events({
            "tab_found": True, "tab_selected": True, "rows": rows,
        })
        self.assertEqual(len(result["events"]), 50)
        self.assertEqual(result["events"][0]["time_label"], "2026-12-28 23:59:00")
        self.assertEqual(result["events"][-1]["time_label"], "2026-12-28 23:10:00")

    def test_wall_event_parser_ignores_three_status_legend_lines(self):
        payload = {
            "tab_found": True,
            "tab_selected": True,
            "rows": [
                {"cells": ["—", "PLACED", "Placed"], "text": "— | PLACED | Placed"},
                {"cells": ["—", "PULLED", "Pulled"], "text": "— | PULLED | Pulled"},
                {"cells": ["—", "FILLED", "Filled"], "text": "— | FILLED | Filled"},
            ],
        }
        result = parse_visible_wall_events(payload)
        self.assertFalse(result["available"])
        self.assertEqual(result["events"], [])

    def test_coinglass_wall_events_loading_or_missing_tab_returns_no_events(self):
        result = parse_visible_wall_events({"tab_found": False, "rows": []})
        self.assertFalse(result["available"])
        self.assertFalse(result["tab_found"])
        self.assertEqual(result["events"], [])

    def test_coinglass_wall_events_support_and_conflict_scoring(self):
        from signal_engine import _coinglass_wall_confirmation
        now_ms = datetime.now().timestamp() * 1000.0
        event_time = datetime.fromtimestamp(now_ms / 1000.0).strftime("%Y-%m-%d %H:%M:%S")
        payload = {
            "available": True, "tab_found": True, "tab_selected": True,
            "as_of_ms": now_ms,
            "events": [{"event_type": "FILLED", "time_label": event_time, "cells": [
                event_time, "Filled", "Bid", "90,000", "$2.1M"
            ], "row_text": "Filled Bid 90,000 $2.1M"}],
        }
        result = _coinglass_wall_confirmation({"coinglass_wall_events": payload}, "LONG", 90010)
        self.assertEqual(result["points"], 4)
        opposed = _coinglass_wall_confirmation({"coinglass_wall_events": payload}, "SHORT", 90010)
        self.assertEqual(opposed["points"], -5)
        far = _coinglass_wall_confirmation({"coinglass_wall_events": payload}, "LONG", 94000)
        self.assertEqual(far["points"], 0)
        unavailable = _coinglass_wall_confirmation({}, "LONG", 90000)
        self.assertEqual(unavailable["points"], 0)

    def test_coinglass_wall_events_ignore_old_or_unparseable_timestamps(self):
        from signal_engine import _coinglass_wall_confirmation
        now_ms = datetime.now().timestamp() * 1000.0
        old_payload = {
            "available": True, "tab_found": True, "tab_selected": True,
            "as_of_ms": now_ms,
            "events": [{"event_type": "FILLED", "time_label": "2020-01-01 00:00:00",
                        "cells": ["2020-01-01 00:00:00", "Filled", "Bid", "90,000"],
                        "row_text": "Filled Bid 90,000"}],
        }
        unknown_payload = {
            "available": True, "tab_found": True, "tab_selected": True,
            "as_of_ms": now_ms,
            "events": [{"event_type": "FILLED", "time_label": "just now",
                        "cells": ["just now", "Filled", "Bid", "90,000"],
                        "row_text": "Filled Bid 90,000"}],
        }
        self.assertEqual(_coinglass_wall_confirmation({"coinglass_wall_events": old_payload}, "LONG", 90000)["points"], 0)
        self.assertEqual(_coinglass_wall_confirmation({"coinglass_wall_events": unknown_payload}, "LONG", 90000)["points"], 0)

    def test_output_contains_both_sides_and_engine_version(self):
        result = analyze_market({"critical_ok": False, "spot_klines": {}, "futures_klines": {}, "flow": {}})
        self.assertIn("long", result)
        self.assertIn("short", result)
        self.assertEqual(result["engine_version"], "1.0.0")


if __name__ == "__main__":
    unittest.main(verbosity=2)
