# -*- coding: utf-8 -*-
"""Offline safety and logic tests for BTC Liquidity Hunter 1.0."""
import unittest
import csv
import time
import tempfile
import json
import base64
from pathlib import Path
from unittest.mock import patch

import credential_store
import github_report
from market_data import BinanceMarketData
from btc_liquidity_hunter_1_0 import (
    build_entry_context_snapshot, build_entry_history_record,
    clear_entry_history_file, load_entry_history_file, save_entry_history_file,
)

from signal_engine import (
    analyze_market, atr, ema, _flow_direction, _live_market_quality,
    _live_trade_quality, _derivatives_trend, _score_direction, flow_display_data,
    _build_early_candidate,
)
from realtime_stream import (
    BinanceRealtimeStream, decode_stream_message,
    FUTURES_TRADE_STREAM_URL, FUTURES_BOOK_STREAM_URL,
    SPOT_DEPTH_STREAM_URL, FUTURES_DEPTH_STREAM_URL,
)


class CredentialStoreTests(unittest.TestCase):
    def test_api_key_is_saved_encrypted_and_loaded(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "binance_api_key.dpapi"
            with (
                patch.object(credential_store, "credential_file_path", return_value=path),
                patch.object(credential_store, "_protect", side_effect=lambda value, description=None: bytes(byte ^ 0xA5 for byte in value)),
                patch.object(credential_store, "_unprotect", side_effect=lambda value: bytes(byte ^ 0xA5 for byte in value)),
            ):
                credential_store.save_api_key("test-secret-api-key")
                self.assertTrue(path.exists())
                self.assertNotIn(b"test-secret-api-key", path.read_bytes())
                self.assertEqual(credential_store.load_api_key(), "test-secret-api-key")

    def test_api_key_delete_removes_encrypted_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "binance_api_key.dpapi"
            with (
                patch.object(credential_store, "credential_file_path", return_value=path),
                patch.object(credential_store, "_protect", side_effect=lambda value, description=None: bytes(byte ^ 0xA5 for byte in value)),
                patch.object(credential_store, "_unprotect", side_effect=lambda value: bytes(byte ^ 0xA5 for byte in value)),
            ):
                credential_store.save_api_key("test-secret-api-key")
                credential_store.delete_api_key()
                self.assertFalse(path.exists())
                self.assertEqual(credential_store.load_api_key(), "")


    def test_github_token_uses_separate_encrypted_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "github_upload_token.dpapi"
            with (
                patch.object(credential_store, "github_token_file_path", return_value=path),
                patch.object(credential_store, "_protect", side_effect=lambda value, description=None: bytes(byte ^ 0xA5 for byte in value)),
                patch.object(credential_store, "_unprotect", side_effect=lambda value: bytes(byte ^ 0xA5 for byte in value)),
            ):
                credential_store.save_github_token("github-test-token")
                self.assertTrue(path.exists())
                self.assertNotIn(b"github-test-token", path.read_bytes())
                self.assertEqual(credential_store.load_github_token(), "github-test-token")
                credential_store.delete_github_token()
                self.assertFalse(path.exists())


def make_bars(count=80, start=50000.0, step=5.0):
    bars = []
    close_time_ms = int(time.time() * 1000) - 30_000
    for index in range(count):
        price = start + index * step
        bars.append({
            "open": price,
            "high": price + 8.0,
            "low": price - 8.0,
            "close": price + 2.0,
            "volume": 100.0 + (index % 7),
            "close_time_ms": close_time_ms,
        })
    return bars


def make_ratio_history(field, value, count=13):
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - (count - 1) * 300_000 - 60_000
    return [
        {field: str(value + index * 0.001), "timestamp": start_ms + index * 300_000,
         "longAccount": "0.55", "shortAccount": "0.45"}
        for index in range(count)
    ]


class RealtimeStreamTests(unittest.TestCase):
    def test_trade_delta_sign_uses_aggressor_side(self):
        buy = decode_stream_message("spot", '{"data":{"e":"trade","p":"90000","q":"0.2","m":false,"T":1000}}')
        sell = decode_stream_message("spot", '{"data":{"e":"trade","p":"90000","q":"0.2","m":true,"T":1000}}')
        self.assertEqual(buy["delta_quote"], 18000.0)
        self.assertEqual(sell["delta_quote"], -18000.0)

    def test_futures_trade_book_and_depth_use_their_official_routes(self):
        self.assertIn("fstream.binance.com/market/stream?", FUTURES_TRADE_STREAM_URL)
        self.assertIn("btcusdt@aggTrade", FUTURES_TRADE_STREAM_URL)
        self.assertIn("fstream.binance.com/public/stream?", FUTURES_BOOK_STREAM_URL)
        self.assertIn("btcusdt@bookTicker", FUTURES_BOOK_STREAM_URL)
        self.assertIn("fstream.binance.com/public/stream?", FUTURES_DEPTH_STREAM_URL)
        self.assertIn("btcusdt@depth@100ms", FUTURES_DEPTH_STREAM_URL)
        self.assertIn("btcusdt@depth@100ms", SPOT_DEPTH_STREAM_URL)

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
        self.assertIsNone(market["delta_5m_quote"])
        self.assertEqual(market["delta_5m_partial_quote"], 12500.0)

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
        # Simulate a delayed trade socket while bookTicker continues updating.
        stream._state["futures"]["last_trade_received_monotonic_ms"] -= 20_000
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
        self.assertIsNone(market["delta_5m_quote"])
        self.assertEqual(market["delta_5m_partial_quote"], 12500.0)

    def test_exchange_event_time_ahead_of_local_clock_does_not_mark_trade_stale(self):
        stream = BinanceRealtimeStream()
        stream._set_connection("futures", ("trade",), True)
        event_time_ms = int(time.time() * 1000) + 3_000
        stream._ingest(
            "futures",
            '{"data":{"e":"aggTrade","p":"50000","q":"0.25","m":false,"T":%d}}' % event_time_ms,
        )
        result = stream.snapshot()
        market = result["markets"]["futures"]
        self.assertTrue(market["trade_fresh"])
        self.assertGreater(market["trade_event_time_ms"], result["as_of_ms"])
        self.assertGreaterEqual(market["trade_age_ms"], 0)
        self.assertLess(market["trade_age_ms"], 1_000)
        self.assertIsNone(market["delta_5m_quote"])
        self.assertEqual(market["delta_5m_partial_quote"], 12500.0)

    def test_futures_aggtrade_seller_initiated_is_negative(self):
        stream = BinanceRealtimeStream()
        stream._ingest(
            "futures",
            '{"data":{"e":"aggTrade","p":"50000","q":"0.25","m":true,"T":1000000}}',
        )
        market = stream.snapshot(now_ms=1000000)["markets"]["futures"]
        self.assertTrue(market["trade_fresh"])
        self.assertIsNone(market["delta_5m_quote"])
        self.assertEqual(market["delta_5m_partial_quote"], -12500.0)

    def test_depth_diff_events_decode_sequence_fields(self):
        spot = decode_stream_message(
            "spot",
            '{"data":{"e":"depthUpdate","E":1000,"U":101,"u":102,"b":[["50000","2"]],"a":[["50001","0"]]}}',
        )
        futures = decode_stream_message(
            "futures",
            '{"data":{"e":"depthUpdate","E":1000,"U":103,"u":104,"pu":102,"b":[["50000","1"]],"a":[]}}',
        )
        self.assertEqual(spot["first_update_id"], 101)
        self.assertEqual(spot["final_update_id"], 102)
        self.assertIsNone(spot["previous_update_id"])
        self.assertEqual(futures["previous_update_id"], 102)
        self.assertEqual(futures["final_update_id"], 104)

    def test_invalid_depth_levels_are_rejected(self):
        row = decode_stream_message(
            "spot",
            '{"data":{"e":"depthUpdate","E":1000,"U":1,"u":1,"b":[["NaN","2"]],"a":[]}}',
        )
        self.assertIsNone(row)

    def test_spot_local_book_applies_diff_and_resyncs_on_sequence_gap(self):
        stream = BinanceRealtimeStream()
        state = stream._state["spot"]
        state["connected_depth"] = True
        state["depth_synced"] = True
        state["depth_update_id"] = 100
        state["depth_levels"] = {"bids": {50000.0: 1.0}, "asks": {50001.0: 1.0}}

        stream._ingest(
            "spot",
            '{"data":{"e":"depthUpdate","E":1001000,"U":101,"u":101,"b":[["50000","2"]],"a":[["50001","0"]]}}',
        )
        self.assertTrue(state["depth_synced"])
        self.assertEqual(state["depth_update_id"], 101)
        self.assertEqual(state["depth_levels"]["bids"][50000.0], 2.0)
        self.assertNotIn(50001.0, state["depth_levels"]["asks"])

        with patch.object(stream, "_start_depth_sync") as resync:
            stream._ingest(
                "spot",
                '{"data":{"e":"depthUpdate","E":1002000,"U":103,"u":103,"b":[],"a":[]}}',
            )
        self.assertFalse(state["depth_synced"])
        self.assertEqual(state["depth_buffer"][-1]["final_update_id"], 103)
        resync.assert_called_once_with("spot", preserve_buffer=True)

    def test_futures_local_book_requires_previous_update_id_chain(self):
        stream = BinanceRealtimeStream()
        state = stream._state["futures"]
        state["connected_depth"] = True
        state["depth_synced"] = True
        state["depth_update_id"] = 200
        state["depth_levels"] = {"bids": {50000.0: 1.0}, "asks": {50001.0: 1.0}}

        stream._ingest(
            "futures",
            '{"data":{"e":"depthUpdate","E":1001000,"U":201,"u":202,"pu":200,"b":[["50000","3"]],"a":[]}}',
        )
        self.assertTrue(state["depth_synced"])
        self.assertEqual(state["depth_update_id"], 202)
        self.assertEqual(state["depth_levels"]["bids"][50000.0], 3.0)

        with patch.object(stream, "_start_depth_sync") as resync:
            stream._ingest(
                "futures",
                '{"data":{"e":"depthUpdate","E":1002000,"U":203,"u":204,"pu":199,"b":[],"a":[]}}',
            )
        self.assertFalse(state["depth_synced"])
        resync.assert_called_once_with("futures", preserve_buffer=True)

    def test_futures_initial_depth_snapshot_bridge_accepts_binance_pu_boundary(self):
        for first_id, final_id, previous_id in ((201, 202, 200), (199, 201, 198)):
            stream = BinanceRealtimeStream()
            state = stream._state["futures"]
            state["connected_depth"] = True
            event = decode_stream_message(
                "futures",
                '{"data":{"e":"depthUpdate","E":1001000,"U":%d,"u":%d,"pu":%d,'
                '"b":[["50000","2"]],"a":[["50001","1"]]}}'
                % (first_id, final_id, previous_id),
            )
            state["depth_buffer"].append(event)
            state["depth_event"].set()
            with patch.object(
                stream, "_fetch_depth_snapshot",
                return_value=(200, {"bids": {49999.0: 1.0}, "asks": {50002.0: 1.0}}),
            ):
                stream._sync_depth("futures")
            self.assertTrue(state["depth_synced"])
            self.assertEqual(state["depth_update_id"], final_id)
            self.assertEqual(state["depth_levels"]["bids"][50000.0], 2.0)

    def test_depth_snapshot_is_ready_only_when_synced_fresh_and_covering_half_percent(self):
        stream = BinanceRealtimeStream()
        state = stream._state["spot"]
        state["connected_trade"] = True
        state["connected_book"] = True
        state["connected_depth"] = True
        state["last_depth_ms"] = 1_000_000
        state["last_book_ms"] = 1_000_000
        now_mono = int(time.monotonic() * 1000)
        state["last_depth_received_monotonic_ms"] = now_mono
        state["last_book_received_monotonic_ms"] = now_mono
        state["depth_synced"] = True
        state["depth_update_id"] = 55
        state["depth_levels"] = {
            "bids": {49700.0: 1.0, 49900.0: 1.0, 50000.0: 1.0},
            "asks": {50001.0: 1.0, 50100.0: 1.0, 50300.0: 1.0},
        }
        # Other market must also have a valid depth book for global readiness.
        other = stream._state["futures"]
        other["connected_depth"] = True
        other["last_depth_ms"] = 1_000_000
        other["last_depth_received_monotonic_ms"] = now_mono
        other["depth_synced"] = True
        other["depth_update_id"] = 55
        other["depth_levels"] = dict(state["depth_levels"])
        result = stream.snapshot(now_ms=1_000_000)
        self.assertTrue(result["markets"]["spot"]["depth_ready"])
        self.assertTrue(result["markets"]["spot"]["depth_coverage"])
        self.assertTrue(result["depth_ready"])

    def test_trade_delta_windows_require_full_contiguous_buffer_coverage(self):
        stream = BinanceRealtimeStream()
        stream._set_connection("futures", ("trade",), True)
        state = stream._state["futures"]
        base = 1_000_000
        samples = [
            (base, base, base, 10.0),
            (base + 297_999, base + 297_999, base + 297_999, 20.0),
            (base + 298_999, base + 298_999, base + 298_999, 30.0),
            (base + 299_499, base + 299_499, base + 299_499, 40.0),
        ]
        state["trades"].clear()
        state["trades"].extend(samples)
        state["last_trade_received_ms"] = base + 299_499
        state["last_trade_received_monotonic_ms"] = base + 299_499
        state["connected_trade"] = True

        before_full_5m = stream.snapshot(
            now_ms=base + 299_999, now_monotonic_ms=base + 299_999
        )["markets"]["futures"]
        self.assertTrue(before_full_5m["trade_window_ready_1m"])
        self.assertEqual(before_full_5m["trade_window_coverage_ms_5m"], 299_999)
        self.assertFalse(before_full_5m["trade_window_ready_5m"])
        self.assertIsNone(before_full_5m["delta_5m_quote"])
        self.assertEqual(before_full_5m["delta_5m_partial_quote"], 100.0)
        self.assertFalse(before_full_5m["trade_window_ready_15m"])

        full_5m = stream.snapshot(
            now_ms=base + 300_000, now_monotonic_ms=base + 300_000
        )["markets"]["futures"]
        self.assertTrue(full_5m["trade_window_ready_5m"])
        self.assertEqual(full_5m["delta_5m_quote"], 100.0)
        self.assertEqual(full_5m["delta_5m_source"], "realtime Futures aggTrade")
        self.assertFalse(full_5m["trade_window_ready_15m"])
        self.assertIsNone(full_5m["delta_15m_quote"])

        now_15m = base + 900_000
        state["trades"].clear()
        state["trades"].extend([
            (base, base, base, 10.0),
            (base + 600_000, base + 600_000, base + 600_000, 20.0),
            (now_15m - 2_000, now_15m - 2_000, now_15m - 2_000, 30.0),
            (now_15m - 1_000, now_15m - 1_000, now_15m - 1_000, 40.0),
            (now_15m - 500, now_15m - 500, now_15m - 500, 50.0),
        ])
        state["last_trade_received_monotonic_ms"] = now_15m - 500
        state["last_trade_received_ms"] = now_15m - 500
        full_15m = stream.snapshot(
            now_ms=now_15m, now_monotonic_ms=now_15m
        )["markets"]["futures"]
        self.assertTrue(full_15m["trade_window_ready_15m"])
        self.assertEqual(full_15m["trade_window_coverage_ms_15m"], 900_000)
        self.assertEqual(full_15m["delta_15m_quote"], 150.0)
        self.assertEqual(full_15m["delta_15m_source"], "realtime Futures aggTrade")

    def test_trade_buffer_is_reset_on_disconnect_and_reconnect(self):
        stream = BinanceRealtimeStream()
        stream._set_connection("futures", ("trade",), True)
        stream._ingest(
            "futures",
            '{"data":{"e":"aggTrade","p":"50000","q":"0.25","m":false,"T":1000000}}',
        )
        self.assertEqual(len(stream._state["futures"]["trades"]), 1)
        stream._set_connection("futures", ("trade",), False)
        self.assertEqual(len(stream._state["futures"]["trades"]), 0)
        self.assertIsNone(stream._state["futures"]["last_trade_received_monotonic_ms"])
        stream._set_connection("futures", ("trade",), True)
        market = stream.snapshot()["markets"]["futures"]
        self.assertEqual(market["trade_count_5m"], 0)
        self.assertFalse(market["trade_window_ready_5m"])
        self.assertIsNone(market["delta_5m_quote"])

    def test_invalid_stream_payload_is_ignored(self):
        self.assertIsNone(decode_stream_message("spot", "not-json"))


class EngineTests(unittest.TestCase):
    def test_early_candidate_uses_fresh_1m_delta_without_waiting_for_5m(self):
        bars5 = make_bars(80, start=50000.0, step=0.0)
        bars15 = make_bars(80, start=50000.0, step=0.0)
        for index, bar in enumerate(bars15):
            bar["high"] = 50100.0
            bar["low"] = 49900.0
            bar["close"] = 50000.0
            bar["open"] = 50000.0
            bar["volume"] = 100.0
        bars5[-1]["volume"] = 130.0
        snapshot = {
            "futures_klines": {"5m": bars5, "15m": bars15, "1m": make_bars(20, 50000.0, 0.0)},
            "realtime": {"markets": {}},
        }
        for name, delta in (("spot", 120.0), ("futures", 800.0)):
            snapshot["realtime"]["markets"][name] = {
                "price": 50030.0,
                "trade_connected": True, "trade_fresh": True,
                "trade_window_ready_1m": True, "trade_count_1m": 20,
                "delta_1m_quote": delta,
                "trade_window_ready_5m": False,
            }
        long_side = {"ready": False, "score": 42, "setup": "NONE", "volume_ratio": 1.30}
        short_side = {"ready": False, "score": 20, "setup": "NONE", "volume_ratio": 1.30}
        candidate = _build_early_candidate(snapshot, "LONG", long_side, short_side)
        self.assertTrue(candidate["active"])
        self.assertEqual(candidate["direction"], "LONG")
        self.assertEqual(candidate["stage"], "EARLY CANDIDATE")
        self.assertTrue(candidate["live_1m_confirmed"])
        self.assertFalse(candidate["entry_ready"])

    def test_early_candidate_falls_back_to_structure_watch_during_1m_warmup(self):
        bars5 = make_bars(80, start=50000.0, step=0.0)
        bars15 = make_bars(80, start=50000.0, step=0.0)
        for bar in bars15:
            bar["high"] = 50100.0
            bar["low"] = 49900.0
            bar["close"] = 50000.0
            bar["open"] = 50000.0
        bars5[-1]["volume"] = 130.0
        snapshot = {
            "futures_klines": {"5m": bars5, "15m": bars15, "1m": make_bars(20)},
            "realtime": {"markets": {}},
        }
        long_side = {"ready": False, "score": 42, "setup": "NONE", "volume_ratio": 1.30}
        short_side = {"ready": False, "score": 20, "setup": "NONE", "volume_ratio": 1.30}
        candidate = _build_early_candidate(snapshot, "LONG", long_side, short_side)
        self.assertTrue(candidate["active"])
        self.assertEqual(candidate["direction"], "LONG")
        self.assertEqual(candidate["stage"], "STRUCTURE WATCH")
        self.assertFalse(candidate["live_1m_confirmed"])

    def test_early_candidate_suppresses_conflicting_directions(self):
        bars5 = make_bars(80, start=50000.0, step=0.0)
        bars15 = make_bars(80, start=50000.0, step=0.0)
        for bar in bars15:
            bar["high"] = 50030.0
            bar["low"] = 49970.0
            bar["close"] = 50000.0
            bar["open"] = 50000.0
        bars5[-1]["volume"] = 130.0
        snapshot = {
            "futures_klines": {
                "5m": bars5, "15m": bars15,
                "1m": make_bars(20, start=50000.0, step=0.0),
            },
            "realtime": {"markets": {}},
        }
        long_side = {"ready": False, "score": 42, "setup": "NONE", "volume_ratio": 1.30}
        short_side = {"ready": False, "score": 40, "setup": "NONE", "volume_ratio": 1.30}
        candidate = _build_early_candidate(snapshot, "NEUTRAL", long_side, short_side)
        self.assertEqual(candidate["direction"], "BOTH")
        self.assertEqual(candidate["stage"], "MIXED WATCH")
        self.assertFalse(candidate["entry_ready"])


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

    def test_realtime_delta_is_used_instead_of_kline_fallback(self):
        snapshot = {
            "flow": {
                "spot": {"delta_5m_quote": -1000, "current": {"delta_quote": -500}},
                "futures": {"delta_5m_quote": -2000, "current": {"delta_quote": -800}},
            },
            "realtime": {"markets": {}},
        }
        for name, delta in (("spot", 5000.0), ("futures", 8000.0)):
            snapshot["realtime"]["markets"][name] = {
                "trade_connected": True, "trade_fresh": True,
                "trade_count_1m": 6, "trade_count_5m": 20,
                "trade_window_coverage_ms_1m": 60_000,
                "trade_window_coverage_ms_5m": 300_000,
                "trade_window_ready_1m": True, "trade_window_ready_5m": True,
                "delta_1m_quote": delta / 5, "delta_5m_quote": delta,
            }
        result = _flow_direction(snapshot, "LONG")
        self.assertEqual(result["spot_delta"], 5000.0)
        self.assertEqual(result["futures_delta"], 8000.0)
        self.assertTrue(result["realtime_ready"])
        self.assertTrue(result["confirmed"])

    def test_rest_flow_is_reference_only_when_realtime_windows_are_incomplete(self):
        snapshot = {
            "flow": {
                "spot": {"delta_1m_quote": 100.0, "delta_5m_quote": 500.0,
                         "current": {"delta_quote": 100.0}},
                "futures": {"delta_1m_quote": 200.0, "delta_5m_quote": 1000.0,
                            "current": {"delta_quote": 200.0}},
            },
            "realtime": {"markets": {
                "spot": {
                    "trade_connected": True, "trade_fresh": True,
                    "trade_count_1m": 100, "trade_count_5m": 300,
                    "trade_window_ready_1m": True, "trade_window_ready_5m": False,
                    "trade_window_coverage_ms_1m": 60_000,
                    "trade_window_coverage_ms_5m": 70_000,
                    "delta_1m_quote": -150.0, "delta_5m_quote": None,
                },
                "futures": {
                    "trade_connected": True, "trade_fresh": True,
                    "trade_count_1m": 90, "trade_count_5m": 250,
                    "trade_window_ready_1m": True, "trade_window_ready_5m": False,
                    "trade_window_coverage_ms_1m": 60_000,
                    "trade_window_coverage_ms_5m": 71_000,
                    "delta_1m_quote": -250.0, "delta_5m_quote": None,
                },
            }},
        }
        result = _flow_direction(snapshot, "LONG")
        self.assertFalse(result["realtime_ready"])
        self.assertFalse(result["confirmed"])
        self.assertEqual(result["aligned_count"], 0)
        self.assertEqual(result["opposed_count"], 0)
        self.assertIsNone(result["spot_delta"])
        self.assertIsNone(result["futures_delta"])
        self.assertEqual(result["rest_spot_delta_5m_reference"], 500.0)
        self.assertEqual(result["rest_futures_delta_5m_reference"], 1000.0)
        self.assertTrue(result["rest_reference_only"])
        self.assertFalse(result["fallback_used"])
        self.assertIn("REST reference only", result["source"])

    def test_flow_display_keeps_rest_reference_and_selects_websocket_per_window(self):
        snapshot = {
            "flow": {
                "spot": {
                    "delta_1m_quote": 101.0,
                    "delta_5m_quote": 505.0,
                    "delta_15m_quote": 1515.0,
                    "source": "closed_1m_kline_taker_buy_quote",
                },
                "futures": {
                    "delta_1m_quote": -201.0,
                    "delta_5m_quote": -1005.0,
                    "delta_15m_quote": -3015.0,
                    "source": "closed_1m_kline_taker_buy_quote",
                },
            },
            "realtime": {"markets": {
                "spot": {
                    "trade_connected": True, "trade_fresh": True,
                    "trade_window_ready_1m": True,
                    "trade_window_ready_5m": False,
                    "trade_window_ready_15m": False,
                    "delta_1m_quote": 11.0, "delta_5m_quote": None,
                    "delta_15m_quote": None,
                    "delta_1m_source": "realtime Spot trade",
                },
                "futures": {
                    "trade_connected": True, "trade_fresh": True,
                    "trade_window_ready_1m": True,
                    "trade_window_ready_5m": True,
                    "trade_window_ready_15m": False,
                    "delta_1m_quote": 22.0, "delta_5m_quote": 222.0,
                    "delta_15m_quote": None,
                    "delta_1m_source": "realtime Futures aggTrade",
                    "delta_5m_source": "realtime Futures aggTrade",
                },
            }},
        }
        original_rest = json.loads(json.dumps(snapshot["flow"]))
        display = flow_display_data(snapshot)
        self.assertEqual(display["spot"]["1m"]["value"], 11.0)
        self.assertEqual(display["spot"]["1m"]["source"], "WebSocket")
        self.assertEqual(display["spot"]["5m"]["value"], 505.0)
        self.assertEqual(display["spot"]["5m"]["source"], "REST")
        self.assertEqual(display["spot"]["15m"]["value"], 1515.0)
        self.assertEqual(display["futures"]["5m"]["value"], 222.0)
        self.assertEqual(display["futures"]["5m"]["source"], "WebSocket")
        self.assertEqual(display["futures"]["15m"]["value"], -3015.0)
        self.assertEqual(snapshot["flow"], original_rest)

    def test_entry_quality_gate_rejects_stale_trade_or_unsynced_depth(self):
        snapshot = {"realtime": {"markets": {}}}
        for name in ("spot", "futures"):
            snapshot["realtime"]["markets"][name] = {
                "trade_connected": True, "trade_fresh": True,
                "trade_count_1m": 5, "trade_count_5m": 15,
                "trade_window_coverage_ms_1m": 60_000,
                "trade_window_coverage_ms_5m": 300_000,
                "trade_window_ready_1m": True, "trade_window_ready_5m": True,
                "delta_1m_quote": 10.0, "delta_5m_quote": 20.0,
                "book_connected": True, "book_fresh": True,
                "depth_connected": True, "depth_fresh": True,
                "depth_synced": False, "depth_coverage": False,
            }
        self.assertTrue(_live_trade_quality(snapshot)["ok"])
        snapshot["realtime"]["markets"]["spot"]["trade_window_ready_5m"] = False
        warmup_quality = _live_trade_quality(snapshot)
        self.assertFalse(warmup_quality["ok"])
        self.assertTrue(any("5M window warming up" in issue for issue in warmup_quality["issues"]))
        snapshot["realtime"]["markets"]["spot"]["trade_window_ready_5m"] = True
        depth_quality = _live_market_quality(snapshot)
        self.assertFalse(depth_quality["ok"])
        self.assertTrue(any("not sequence-synced" in issue for issue in depth_quality["issues"]))

        for name in ("spot", "futures"):
            snapshot["realtime"]["markets"][name]["depth_synced"] = True
            snapshot["realtime"]["markets"][name]["depth_ready"] = True
            snapshot["realtime"]["markets"][name]["depth_coverage"] = True
        self.assertTrue(_live_market_quality(snapshot)["ok"])

    def test_realtime_quality_diagnostics_distinguish_stale_from_disconnected(self):
        snapshot = {"realtime": {"markets": {}}}
        for name in ("spot", "futures"):
            snapshot["realtime"]["markets"][name] = {
                "trade_connected": True, "trade_fresh": False,
                "trade_age_ms": 3_100, "trade_count_1m": 10, "trade_count_5m": 30,
                "trade_window_coverage_ms_1m": 60_000,
                "trade_window_coverage_ms_5m": 300_000,
                "trade_window_ready_1m": True, "trade_window_ready_5m": True,
                "delta_1m_quote": 1.0, "delta_5m_quote": 2.0,
                "book_connected": True, "book_fresh": True,
                "depth_connected": True, "depth_fresh": True,
                "depth_synced": True, "depth_coverage": True, "depth_ready": True,
            }
        trade_quality = _live_trade_quality(snapshot)
        market_quality = _live_market_quality(snapshot)
        self.assertTrue(any("trade stream stale" in issue for issue in trade_quality["issues"]))
        self.assertFalse(any("trade stream disconnected" in issue for issue in trade_quality["issues"]))
        self.assertTrue(market_quality["ok"])

    def test_depth_fresh_but_not_ready_is_not_reported_as_unsynced(self):
        snapshot = {"realtime": {"markets": {}}}
        for name in ("spot", "futures"):
            snapshot["realtime"]["markets"][name] = {
                "book_connected": True, "book_fresh": True,
                "depth_connected": True, "depth_fresh": True,
                "depth_synced": True, "depth_coverage": True, "depth_ready": False,
            }
        quality = _live_market_quality(snapshot)
        self.assertFalse(quality["ok"])
        self.assertTrue(any("not ready for live use" in issue for issue in quality["issues"]))
        self.assertFalse(any("not sequence-synced" in issue for issue in quality["issues"]))

    def test_derivatives_trend_uses_oi_taker_global_top_trader_and_funding_history(self):
        snapshot = {
            "open_interest": {"change_5m_pct": 0.2, "change_15m_pct": 0.3, "change_1h_pct": 0.5},
            "taker_ratio": {"buySellRatio": "1.1", "change_15m_pct": 0.5, "change_1h_pct": 1.0},
            "global_long_short": {"longShortRatio": "1.2", "change_15m_pct": 0.3, "change_1h_pct": 0.8},
            "top_trader_account": {"longShortRatio": "1.1", "change_15m_pct": 0.2, "change_1h_pct": 0.4},
            "top_trader_position": {"longShortRatio": "1.3", "change_15m_pct": 0.4, "change_1h_pct": 0.7},
            "funding": {"rate": 0.0001, "change_since_previous": 0.00001,
                        "change_3_observations": 0.00002},
        }
        trend = _derivatives_trend(snapshot, "LONG", "BREAKOUT")
        self.assertTrue(trend["taker_aligned"])
        self.assertTrue(trend["global_aligned"])
        self.assertTrue(trend["top_account_aligned"])
        self.assertTrue(trend["top_position_aligned"])
        self.assertGreaterEqual(trend["score"], 5)

    def test_rest_delta_does_not_score_flow_alignment_or_absorption(self):
        bars = make_bars(80)
        snapshot = {
            "critical_ok": True,
            "spot_klines": {"1d": bars, "4h": bars},
            "futures_klines": {"5m": bars, "15m": bars, "1m": bars},
            "flow": {
                "spot": {"delta_1m_quote": 500.0, "delta_5m_quote": 5000.0,
                         "current": {"delta_quote": 500.0}},
                "futures": {"delta_1m_quote": 500.0, "delta_5m_quote": 5000.0,
                            "current": {"delta_quote": 500.0}},
            },
            "realtime": {"markets": {}},
            "open_interest": {"change_5m_pct": 0.0},
            "global_long_short": {"longShortRatio": 1.0},
            "depth": {},
        }
        for name in ("spot", "futures"):
            snapshot["realtime"]["markets"][name] = {
                "trade_connected": True, "trade_fresh": True,
                "trade_count_1m": 100, "trade_count_5m": 500,
                "trade_window_ready_1m": True, "trade_window_ready_5m": False,
                "trade_window_coverage_ms_1m": 60_000,
                "trade_window_coverage_ms_5m": 70_000,
                "delta_1m_quote": -300.0, "delta_5m_quote": None,
                "book_connected": True, "book_fresh": True,
                "depth_connected": True, "depth_fresh": True,
                "depth_synced": True, "depth_coverage": True, "depth_ready": True,
            }
        result = _score_direction(snapshot, "LONG", "LONG")
        self.assertEqual(result["components"]["Spot/Futures flow"], 0)
        self.assertTrue(any("REST Kline chỉ tham khảo" in reason for reason in result["reasons"]))
        self.assertFalse(any("Delta 5M đồng thuận" in reason for reason in result["reasons"]))
        self.assertNotIn("Absorption", result["components"])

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

    def test_score_components_only_use_internal_market_inputs(self):
        snapshot = {
            "critical_ok": False,
            "futures_klines": {
                "5m": make_bars(),
                "15m": make_bars(),
                "1m": make_bars(),
            },
            "flow": {"spot": {}, "futures": {}},
            "depth": {},
        }
        result = analyze_market(snapshot)
        for side in ("long", "short"):
            self.assertFalse(any("Wall Events" in str(name)
                                 for name in result[side].get("components", {})))

    def test_output_contains_both_sides_and_engine_version(self):
        result = analyze_market({"critical_ok": False, "spot_klines": {}, "futures_klines": {}, "flow": {}})
        self.assertIn("long", result)
        self.assertIn("short", result)
        self.assertEqual(result["engine_version"], "1.0.0")




class BinanceTopTraderApiTests(unittest.TestCase):
    @staticmethod
    def _mock_spot(path, params=None):
        if path == "/api/v3/depth":
            return {"bids": [["50000", "2"]], "asks": [["50001", "1"]]}
        return {"lastPrice": "50000"}

    @staticmethod
    def _mock_futures(path, params=None, require_key=False):
        if path == "/fapi/v1/depth":
            return {"bids": [["50000", "2"]], "asks": [["50001", "1"]]}
        if path == "/fapi/v1/openInterest":
            return {"openInterest": "100"}
        if path == "/futures/data/openInterestHist":
            now_ms = int(time.time() * 1000)
            start_ms = now_ms - 12 * 300_000 - 60_000
            return [
                {"sumOpenInterest": str(100 + index), "timestamp": start_ms + index * 300_000}
                for index in range(13)
            ]
        if path == "/fapi/v1/premiumIndex":
            return {
                "lastFundingRate": "0.0001",
                "markPrice": "50000",
                "indexPrice": "49990",
                "nextFundingTime": 0,
            }
        if path == "/futures/data/topLongShortAccountRatio":
            return make_ratio_history("longShortRatio", 1.2)
        if path == "/futures/data/topLongShortPositionRatio":
            return make_ratio_history("longShortRatio", 1.3)
        if path == "/futures/data/takerlongshortRatio":
            return make_ratio_history("buySellRatio", 1.0)
        if path == "/futures/data/globalLongShortAccountRatio":
            return make_ratio_history("longShortRatio", 1.0)
        if path == "/fapi/v1/fundingRate":
            now_ms = int(time.time() * 1000)
            return [
                {"fundingTime": now_ms - (5 - index) * 28_800_000,
                 "fundingRate": str(0.0001 + index * 0.00001)}
                for index in range(6)
            ]
        return []

    def _fetch_with_mocked_apis(self, api_key=None):
        collector = BinanceMarketData(api_key=api_key)
        with (
            patch.object(
                collector, "_candles",
                return_value=[
                    {**bar, "quote_volume": 100.0, "taker_buy_quote": 60.0}
                    for bar in make_bars()
                ],
            ),
            patch.object(collector, "_spot", side_effect=self._mock_spot),
            patch.object(collector, "_futures", side_effect=self._mock_futures) as futures_mock,
        ):
            snapshot = collector.fetch_snapshot()
        paths = [call.args[0] for call in futures_mock.call_args_list]
        calls = {
            call.args[0]: call
            for call in futures_mock.call_args_list
            if call.args
        }
        return snapshot, paths, calls

    def test_snapshot_exposes_panel_flow_oi_and_liquidity_metrics(self):
        snapshot, paths, _ = self._fetch_with_mocked_apis()
        self.assertEqual(snapshot["flow"]["spot"]["delta_1m_quote"], 20.0)
        self.assertEqual(snapshot["flow"]["spot"]["delta_5m_quote"], 100.0)
        self.assertEqual(snapshot["flow"]["spot"]["delta_15m_quote"], 300.0)
        self.assertEqual(snapshot["flow"]["futures"]["delta_1m_quote"], 20.0)

        oi = snapshot["open_interest"]
        self.assertAlmostEqual(oi["change_5m_pct"], (112 / 111 - 1) * 100, places=6)
        self.assertAlmostEqual(oi["change_15m_pct"], (112 / 109 - 1) * 100, places=6)
        self.assertAlmostEqual(oi["change_1h_pct"], 12.0, places=6)
        self.assertEqual(len(oi["history"]), 13)

        self.assertEqual(snapshot["funding"]["mark_price"], 50000.0)
        self.assertEqual(snapshot["funding"]["index_price"], 49990.0)
        self.assertAlmostEqual(float(snapshot["taker_ratio"]["buySellRatio"]), 1.012, places=6)
        self.assertEqual(snapshot["taker_ratio"]["sample_count"], 13)
        self.assertEqual(snapshot["depth"]["spot"]["best_bid"], 50000.0)
        self.assertEqual(snapshot["depth"]["spot"]["best_ask"], 50001.0)
        self.assertAlmostEqual(snapshot["depth"]["spot"]["imbalance"], 1 / 3, places=6)
        self.assertAlmostEqual(snapshot["depth"]["spot"]["spread_pct"], (1 / 50000.5) * 100, places=8)
        self.assertIn("/futures/data/openInterestHist", paths)
        self.assertTrue(snapshot["critical_ok"], snapshot["missing_required"])
        self.assertEqual(snapshot["taker_ratio"]["sample_count"], 13)
        self.assertEqual(snapshot["global_long_short"]["sample_count"], 13)
        self.assertAlmostEqual(snapshot["funding"]["change_3_observations"], 0.00003, places=8)
        self.assertTrue(snapshot["data_quality"]["ok"])

    def test_short_taker_history_is_optional_and_not_scored(self):
        collector = BinanceMarketData()

        def futures_with_short_taker_history(path, params=None, require_key=False):
            if path == "/futures/data/takerlongshortRatio":
                return make_ratio_history("buySellRatio", 1.0, count=2)
            return self._mock_futures(path, params, require_key)

        with (
            patch.object(
                collector, "_candles",
                return_value=[
                    {**bar, "quote_volume": 100.0, "taker_buy_quote": 60.0}
                    for bar in make_bars()
                ],
            ),
            patch.object(collector, "_spot", side_effect=self._mock_spot),
            patch.object(collector, "_futures", side_effect=futures_with_short_taker_history),
        ):
            snapshot = collector.fetch_snapshot()

        self.assertTrue(snapshot["critical_ok"], snapshot["missing_required"])
        self.assertIsNone(snapshot["taker_ratio"])
        self.assertFalse(any("taker_ratio" in item for item in snapshot["missing_required"]))
        self.assertTrue(any("taker_ratio: 2/13 samples (optional; not scored)" in item
                            for item in snapshot["optional_missing"]))

    def test_stale_or_timestamp_missing_taker_ratio_is_optional_and_not_scored(self):
        for mode in ("stale", "missing_timestamp"):
            collector = BinanceMarketData()

            def futures_with_bad_taker(path, params=None, require_key=False, _mode=mode):
                if path == "/futures/data/takerlongshortRatio":
                    rows = make_ratio_history("buySellRatio", 1.0, count=13)
                    if _mode == "stale":
                        rows[-1]["timestamp"] = int(time.time() * 1000) - 700_000
                    else:
                        rows[-1].pop("timestamp", None)
                    return rows
                return self._mock_futures(path, params, require_key)

            with (
                patch.object(
                    collector, "_candles",
                    return_value=[
                        {**bar, "quote_volume": 100.0, "taker_buy_quote": 60.0}
                        for bar in make_bars()
                    ],
                ),
                patch.object(collector, "_spot", side_effect=self._mock_spot),
                patch.object(collector, "_futures", side_effect=futures_with_bad_taker),
            ):
                snapshot = collector.fetch_snapshot()

            self.assertTrue(snapshot["critical_ok"], snapshot["missing_required"])
            self.assertIsNone(snapshot["taker_ratio"])
            self.assertFalse(any("taker_ratio" in item for item in snapshot["missing_required"]))
            self.assertTrue(any("taker_ratio:" in item for item in snapshot["optional_missing"]))

    def test_api_key_can_be_set_and_cleared_at_runtime(self):
        collector = BinanceMarketData()
        collector.set_api_key("  read-only-test-key  ")
        self.assertEqual(collector.api_key, "read-only-test-key")
        collector.set_api_key("")
        self.assertEqual(collector.api_key, "")

    def test_top_trader_endpoints_are_not_called_without_api_key(self):
        snapshot, paths, _ = self._fetch_with_mocked_apis()
        self.assertNotIn("/futures/data/topLongShortAccountRatio", paths)
        self.assertNotIn("/futures/data/topLongShortPositionRatio", paths)
        self.assertIsNone(snapshot["top_trader_account"])
        self.assertIsNone(snapshot["top_trader_position"])
        self.assertFalse(snapshot["api_key_configured"])

    def test_both_top_trader_endpoints_are_loaded_with_api_key(self):
        snapshot, paths, calls = self._fetch_with_mocked_apis(api_key="read-only-test-key")
        account_path = "/futures/data/topLongShortAccountRatio"
        position_path = "/futures/data/topLongShortPositionRatio"

        self.assertIn(account_path, paths)
        self.assertIn(position_path, paths)
        self.assertTrue(calls[account_path].kwargs.get("require_key"))
        self.assertTrue(calls[position_path].kwargs.get("require_key"))
        self.assertAlmostEqual(float(snapshot["top_trader_account"]["longShortRatio"]), 1.212, places=6)
        self.assertEqual(snapshot["top_trader_account"]["sample_count"], 13)
        self.assertAlmostEqual(float(snapshot["top_trader_position"]["longShortRatio"]), 1.312, places=6)
        self.assertEqual(snapshot["top_trader_position"]["sample_count"], 13)
        self.assertTrue(snapshot["api_key_configured"])

    def test_top_trader_api_errors_do_not_mark_core_binance_data_incomplete(self):
        collector = BinanceMarketData(api_key="read-only-test-key")

        def futures_with_top_trader_errors(path, params=None, require_key=False):
            if path in (
                "/futures/data/topLongShortAccountRatio",
                "/futures/data/topLongShortPositionRatio",
            ):
                raise RuntimeError("mock Top Trader endpoint permission error")
            return self._mock_futures(path, params, require_key)

        with (
            patch.object(
                collector, "_candles",
                return_value=[
                    {**bar, "quote_volume": 100.0, "taker_buy_quote": 60.0}
                    for bar in make_bars()
                ],
            ),
            patch.object(collector, "_spot", side_effect=self._mock_spot),
            patch.object(collector, "_futures", side_effect=futures_with_top_trader_errors),
        ):
            snapshot = collector.fetch_snapshot()

        self.assertTrue(snapshot["critical_ok"], snapshot["missing_required"])
        self.assertTrue(snapshot["data_quality"]["ok"])
        self.assertIn("top_trader_account", snapshot["errors"])
        self.assertIn("top_trader_position", snapshot["errors"])
        self.assertTrue(any("optional endpoint error" in item for item in snapshot["optional_missing"]))

    def test_partial_top_trader_history_is_optional_and_does_not_block(self):
        collector = BinanceMarketData(api_key="read-only-test-key")

        def futures_with_partial_top_trader(path, params=None, require_key=False):
            if path == "/futures/data/topLongShortAccountRatio":
                return make_ratio_history("longShortRatio", 1.2, count=4)
            if path == "/futures/data/topLongShortPositionRatio":
                return make_ratio_history("longShortRatio", 1.3, count=8)
            return self._mock_futures(path, params, require_key)

        with (
            patch.object(
                collector, "_candles",
                return_value=[
                    {**bar, "quote_volume": 100.0, "taker_buy_quote": 60.0}
                    for bar in make_bars()
                ],
            ),
            patch.object(collector, "_spot", side_effect=self._mock_spot),
            patch.object(collector, "_futures", side_effect=futures_with_partial_top_trader),
        ):
            snapshot = collector.fetch_snapshot()

        self.assertTrue(snapshot["critical_ok"], snapshot["missing_required"])
        self.assertIsNotNone(snapshot["top_trader_account"])
        self.assertIsNotNone(snapshot["top_trader_position"])
        self.assertTrue(any("4/13 samples (optional)" in item for item in snapshot["optional_missing"]))
        self.assertTrue(any("8/13 samples (optional)" in item for item in snapshot["optional_missing"]))


class GitHubReportTests(unittest.TestCase):
    def test_diagnostic_report_excludes_credentials_and_contains_missing_data(self):
        report = github_report.build_diagnostic_report(
            {
                "symbol": "BTCUSDT",
                "as_of_ms": 123456789,
                "critical_ok": False,
                "missing_required": ["taker_ratio: 2/13 samples"],
                "optional_missing": [],
                "data_quality": {"ok": False, "missing": ["taker_ratio: 2/13 samples"]},
                "errors": {},
                "spot_klines": {"1m": [{"open_time_ms": 1, "close_time_ms": 2}]},
                "futures_klines": {},
                "api_key_configured": True,
                "flow": {
                    "spot": {
                        "delta_1m_quote": 10.0, "delta_5m_quote": 50.0,
                        "delta_15m_quote": 150.0,
                        "source": "closed_1m_kline_taker_buy_quote",
                    }
                },
                "realtime": {"markets": {
                    "futures": {
                        "trade_age_ms": 45,
                        "trade_event_time_ms": 123456800,
                        "trade_received_at_ms": 123456790,
                        "trade_count_15m": 150,
                        "trade_window_coverage_ms_1m": 60000,
                        "trade_window_coverage_ms_5m": 300000,
                        "trade_window_coverage_ms_15m": 900000,
                        "trade_window_ready_1m": True,
                        "trade_window_ready_5m": True,
                        "trade_window_ready_15m": True,
                        "delta_15m_quote": 1500.0,
                        "delta_15m_source": "realtime Futures aggTrade",
                    }
                }},
            },
            {"decision": "WAIT", "bias": "NEUTRAL", "long": {}, "short": {}},
            secrets=("binance-secret-key", "github_pat_supersecret"),
        )
        encoded = json.dumps(report, ensure_ascii=False)
        self.assertIn("taker_ratio: 2/13 samples", encoded)
        self.assertIn('"trade_event_time_ms": 123456800', encoded)
        self.assertIn('"trade_received_at_ms": 123456790', encoded)
        self.assertIn('"trade_window_coverage_ms_15m": 900000', encoded)
        self.assertIn('"trade_window_ready_5m": true', encoded)
        self.assertIn('"delta_15m_quote": 1500.0', encoded)
        self.assertIn('"delta_15m_source": "realtime Futures aggTrade"', encoded)
        self.assertNotIn("binance-secret-key", encoded)
        self.assertNotIn("github_pat_supersecret", encoded)
        self.assertIn('"source_type": "REST closed 1m Kline"', encoded)
        self.assertIn('"entry_valid": false', encoded)
        self.assertIn('"rest_flow"', encoded)
        self.assertNotIn("api_key_configured", encoded)

    def test_upload_sends_report_json_not_token_in_body(self):
        report = {"report_schema": "btc-liquidity-hunter-diagnostic-v1", "value": 12}
        response = (
            b'{"content":{"html_url":"https://github.com/dkmbm11-pixel/2/blob/main/reports/example.json"},'
            b'"commit":{"sha":"abc123","html_url":"https://github.com/dkmbm11-pixel/2/commit/abc123"}}'
        )

        class FakeResponse:
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def read(self):
                return response

        with patch.object(github_report, "urlopen", return_value=FakeResponse()) as mocked:
            result = github_report.upload_diagnostic_report(report, "github-test-token")

        request = mocked.call_args.args[0]
        body = json.loads(request.data.decode("utf-8"))
        decoded = base64.b64decode(body["content"]).decode("utf-8")
        self.assertEqual(json.loads(decoded), report)
        self.assertNotIn("github-test-token", decoded)
        self.assertEqual(request.get_header("Authorization"), "Bearer github-test-token")
        self.assertTrue(result["url"].startswith("https://github.com/"))

    def test_upload_entry_snapshot_sanitizes_credentials_and_uploads_one_entry(self):
        snapshot = {
            "schema_version": 1,
            "signal": {"direction": "SHORT", "score": 79},
            "derivatives": {
                "funding": {"rate": 0.0001},
                "api_key": "binance-secret-key",
                "github_token": "hidden-token-field",
                "token": "also-secret",
            },
            "diagnostics": {
                "message": "github_pat_fakecredential",
                "auth": "Bearer github-test-token",
            },
        }
        entry = {
            "timestamp": "2026-12-29 10:00:00",
            "direction": "SHORT",
            "setup": "BREAKOUT",
            "entry": 48321.4,
            "stop_loss": 48977.05,
            "tp1": 47337.92,
            "tp2": 46682.26,
            "score": 79,
        }
        response = (
            b'{"content":{"html_url":"https://github.com/dkmbm11-pixel/2/blob/main/snapshots/example.json"},'
            b'"commit":{"sha":"snap123","html_url":"https://github.com/dkmbm11-pixel/2/commit/snap123"}}'
        )

        class FakeResponse:
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def read(self):
                return response

        with patch.object(github_report, "urlopen", return_value=FakeResponse()) as mocked:
            result = github_report.upload_entry_snapshot(
                snapshot, entry, "github-test-token",
                secrets=("binance-secret-key", "github-test-token"),
            )

        request = mocked.call_args.args[0]
        body = json.loads(request.data.decode("utf-8"))
        decoded = base64.b64decode(body["content"]).decode("utf-8")
        uploaded = json.loads(decoded)
        self.assertEqual(uploaded["entry"]["direction"], "SHORT")
        self.assertEqual(uploaded["entry"]["entry"], 48321.4)
        self.assertEqual(uploaded["snapshot"]["derivatives"]["funding"]["rate"], 0.0001)
        self.assertNotIn("api_key", decoded)
        self.assertNotIn("github_token", decoded)
        self.assertNotIn('"token"', decoded)
        self.assertNotIn("binance-secret-key", decoded)
        self.assertNotIn("github-test-token", decoded)
        self.assertNotIn("github_pat_fakecredential", decoded)
        self.assertIn("/snapshots/btc-liquidity-hunter/", request.full_url)
        self.assertEqual(request.get_header("Authorization"), "Bearer github-test-token")
        self.assertTrue(result["url"].startswith("https://github.com/"))

    def test_upload_entry_snapshot_requires_a_real_snapshot_and_github_token(self):
        with self.assertRaises(github_report.GitHubReportError):
            github_report.upload_entry_snapshot({}, {"direction": "SHORT"}, "token")
        with self.assertRaises(github_report.GitHubReportError):
            github_report.upload_entry_snapshot(
                {"signal": {"direction": "SHORT"}},
                {"direction": "SHORT"}, "",
            )

    def test_upload_requires_a_github_token(self):
        with self.assertRaises(github_report.GitHubReportError):
            github_report.upload_diagnostic_report({"report": True}, "")


class UpdaterTests(unittest.TestCase):
    def test_updater_uses_manifest_archive_staging_and_rollback(self):
        root = Path(__file__).resolve().parent
        updater = (root / "UPDATE_BTC_Liquidity_Hunter_1.0.ps1").read_text(encoding="utf-8")
        launcher = (root / "UPDATE_BTC_Liquidity_Hunter_1.0.bat").read_text(encoding="utf-8")
        readme = (root / "README.md").read_text(encoding="utf-8")
        manifest = json.loads((root / "update_manifest.json").read_text(encoding="utf-8"))

        self.assertTrue(updater.isascii(), "PowerShell updater must remain ASCII-only for Windows PowerShell 5")
        self.assertIn("BTC_LIQUIDITY_HUNTER_UPDATER_V2", updater)
        self.assertIn("Expand-Archive", updater)
        self.assertIn("update_manifest.json", updater)
        self.assertIn("py_compile", updater)
        self.assertIn("update_backups", updater)
        self.assertIn("Restoring the previous application files", updater)
        self.assertNotIn("Markers=@(", updater)
        self.assertNotIn("source validation failed:", updater.lower())
        self.assertIn('-File "%~dp0UPDATE_BTC_Liquidity_Hunter_1.0.ps1"', launcher)
        self.assertNotIn('-InstallRoot "%~dp0"', launcher)
        self.assertIn("$rootCandidates = @($InstallRoot, $env:BTC_LH_INSTALL_ROOT, $PSScriptRoot, (Get-Location).Path)", updater)
        self.assertNotIn('-Command "', launcher)
        self.assertNotIn("@runArgs", launcher)
        self.assertNotIn("codeload.github.com", launcher)

        self.assertEqual(manifest["schema_version"], 1)
        payload = set(manifest["payload_files"])
        python_files = set(manifest["python_files"])
        self.assertTrue(set(python_files).issubset(payload))
        self.assertIn(manifest["app_entry"], payload)
        self.assertIn(manifest["test_entry"], payload)
        self.assertIn("btc_liquidity_hunter_1_0.py", python_files)
        self.assertIn("signal_engine.py", python_files)

        for marker in (
            "No CoinGlass, browser automation, Chrome/CDP integration",
            "Futures uses separate public routes",
            "/market/stream",
            "/public/stream",
            "No SQLite, database, replay archive",
            "Top Trader Account Ratio and Position Ratio requests use the API key header",
            "X-MBX-APIKEY",
        ):
            self.assertIn(marker, readme)

    def test_updater_discovers_python_launcher_commands_registry_and_common_paths(self):
        root = Path(__file__).resolve().parent
        updater = (root / "UPDATE_BTC_Liquidity_Hunter_1.0.ps1").read_text(encoding="utf-8")
        launcher = (root / "UPDATE_BTC_Liquidity_Hunter_1.0.bat").read_text(encoding="utf-8")
        self.assertIn("Get-Command $commandName -All", updater)
        self.assertIn("where.exe $commandName", updater)
        self.assertIn("$environmentPython = [string]$env:BTC_LH_PYTHON_EXE", updater)
        self.assertIn("$pythonCommand = $environmentPython", updater)
        self.assertIn("Accepted launcher-verified Python:", updater)
        self.assertIn("Selected supported Python install path:", updater)
        self.assertIn("Selected Python by detected install path:", updater)
        self.assertIn("BTC_LIQUIDITY_HUNTER_UPDATER_V4", updater)
        self.assertIn("$rootCandidates = @($InstallRoot, $env:BTC_LH_INSTALL_ROOT, $PSScriptRoot, (Get-Location).Path)", updater)
        self.assertIn("$normalizedRoot = ([string]$rootCandidate).Trim()", updater)
        self.assertIn(".Trim([char]", updater)
        self.assertIn("Could not resolve the tool install folder", updater)
        self.assertIn("Python314", updater)
        self.assertIn("Python313", updater)
        self.assertIn("EnableDelayedExpansion", launcher)
        self.assertIn("set \"BTC_LH_PYTHON_EXE=!PYEXE!\"".lower(), launcher.lower())
        self.assertIn("Python313\\python.exe", launcher)
        self.assertIn("py -%%V -c", launcher)
        self.assertIn("HKCU:\\Software\\Python\\PythonCore", updater)
        self.assertIn("HKLM:\\Software\\Python\\PythonCore", updater)
        self.assertIn("Programs\\Python", updater)
        self.assertIn("No suitable Python runtime found.", updater)
        self.assertIn("Required: Python 3.11-3.14, 64-bit", updater)
        self.assertFalse(any(ord(char) > 127 for char in updater))

    def test_update_manifest_contains_only_root_level_payload_files(self):
        root = Path(__file__).resolve().parent
        manifest = json.loads((root / "update_manifest.json").read_text(encoding="utf-8"))
        payload = manifest["payload_files"]
        self.assertEqual(len(payload), len(set(payload)))
        for relative in payload:
            self.assertEqual(Path(relative).name, relative)
            self.assertNotIn("/", relative)
            self.assertNotIn("\\", relative)
            self.assertTrue((root / relative).is_file(), relative)


    def test_app_market_panel_contains_all_four_metric_groups(self):
        root = Path(__file__).resolve().parent
        app = (root / "btc_liquidity_hunter_1_0.py").read_text(encoding="utf-8")
        for marker in (
            '"PRICE"', '"FLOW"', '"DERIVATIVES"',
            '"LIQUIDITY · SPOT / FUTURES DEPTH ±0.5%"',
            '"Spot Delta 1M"', '"Futures Delta 15M"', '"Taker Buy/Sell 5M"',
            '"OI Change 1H"', '"Mark Price"', '"Index Price"', '"Futures Basis"',
            '"Top Trader Account"', '"Top Trader Position"',
            '"Spot Bid Depth"', '"Futures Ask Depth"',
            '"Spot Imbalance"', '"Futures Spread"',
        ):
            self.assertIn(marker, app)
        self.assertIn('columns=("metric_a", "value_a", "metric_b", "value_b")', app)


    def test_app_keeps_core_fixed_and_data_collapses_inside_same_dashboard(self):
        root = Path(__file__).resolve().parent
        app = (root / "btc_liquidity_hunter_1_0.py").read_text(encoding="utf-8")
        self.assertIn('self.root.geometry("720x900")', app)
        self.assertIn('self.entry_core_panel = score_panel', app)
        self.assertIn('score_panel = tk.Frame(content, bg="#172231", width=650', app)
        self.assertIn('score_panel.grid(row=0, column=0', app)
        self.assertIn('score_panel.grid_propagate(False)', app)
        self.assertIn('self.binance_data_visible = False', app)
        self.assertIn('self.content_panel = content', app)
        self.assertNotIn('self.market_window = tk.Toplevel(self.root)', app)
        self.assertNotIn('market_window', app)
        self.assertIn('market_panel = tk.Frame(content', app)
        self.assertIn('market_panel.grid(row=0, column=1', app)
        self.assertIn('def _resize_main_dashboard(self, width):', app)
        self.assertIn('def _hide_binance_data_panel(self):', app)
        self.assertIn('def _toggle_binance_data_panel(self):', app)
        self.assertIn('self.content_panel.grid_columnconfigure(1, minsize=520)', app)
        self.assertIn('self._resize_main_dashboard(1220)', app)
        self.assertIn('self._resize_main_dashboard(720)', app)
        self.assertIn('text="Ẩn BINANCE DATA"', app)
        self.assertIn('text="Hiện BINANCE DATA"', app)
        self.assertNotIn("auto_trade_button", app)
        self.assertNotIn("Auto Trade OFF", app)
        self.assertIn('api_panel = tk.Frame(market_panel', app)
        self.assertIn('market_frame = tk.Frame(market_panel', app)
        self.assertIn('width=22, show="*"', app)

    def test_app_wires_live_inputs_into_engine_and_displays_data_quality(self):
        root = Path(__file__).resolve().parent
        app = (root / "btc_liquidity_hunter_1_0.py").read_text(encoding="utf-8")
        engine = (root / "signal_engine.py").read_text(encoding="utf-8")
        stream = (root / "realtime_stream.py").read_text(encoding="utf-8")
        self.assertIn('self.last_analysis = analyze_market(snapshot)', app)
        self.assertIn('snapshot["depth"][name] = row.get("depth") if row.get("depth_ready") else None', app)
        self.assertIn("MIN_REALTIME_TRADES_1M = 3", engine)
        self.assertIn("depth book is not sequence-synced", engine)
        self.assertIn("depth@100ms", stream)
        self.assertIn("data_quality", app)
        self.assertIn("early_candidate", app)
        self.assertIn("EARLY CANDIDATE", app)
        self.assertIn("STRUCTURE WATCH", app)
        self.assertIn("CHƯA phải tín hiệu vào lệnh", app)

    def test_entry_history_csv_persists_all_rows_and_can_be_cleared(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "entry_history.csv"
            records = [
                {
                    "timestamp": "2026-12-29 09:00:%02d" % index,
                    "direction": "LONG" if index % 2 == 0 else "SHORT",
                    "setup": "Breakout",
                    "entry": 48000.0 + index,
                    "stop_loss": 47800.0 + index,
                    "tp1": 48400.0 + index,
                    "tp2": 48800.0 + index,
                    "score": 80 + (index % 15),
                    "snapshot_json": "",
                }
                for index in range(125)
            ]
            save_entry_history_file(records, path)
            self.assertTrue(path.exists())
            self.assertEqual(load_entry_history_file(path), records)
            clear_entry_history_file(path)
            self.assertFalse(path.exists())
            self.assertEqual(load_entry_history_file(path), [])

    def test_entry_history_loads_legacy_rows_and_rewrites_snapshot_column(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "entry_history.csv"
            path.write_text(
                "timestamp,direction,setup,entry,stop_loss,tp1,tp2,score\n"
                "2026-12-29 10:00:00,SHORT,BREAKOUT,48321.4,48977.05,47337.92,46682.26,79\n",
                encoding="utf-8",
            )
            records = load_entry_history_file(path)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["direction"], "SHORT")
            self.assertEqual(records[0]["snapshot_json"], "")
            save_entry_history_file(records, path)
            with path.open("r", encoding="utf-8", newline="") as handle:
                self.assertEqual(next(csv.reader(handle)), [
                    "timestamp", "direction", "setup", "entry", "stop_loss",
                    "tp1", "tp2", "score", "snapshot_json",
                ])
            self.assertEqual(load_entry_history_file(path), records)

    def test_entry_snapshot_captures_binance_market_state_and_entry_reasons(self):
        market_snapshot = {
            "symbol": "BTCUSDT", "as_of_ms": 1798500000000, "critical_ok": True,
            "ticker_24h": {"priceChangePercent": "1.25", "quoteVolume": "123456"},
            "flow": {
                "spot": {"delta_1m_quote": 101.0, "delta_5m_quote": 501.0, "delta_15m_quote": 1501.0, "source": "REST"},
                "futures": {"delta_1m_quote": -201.0, "delta_5m_quote": -601.0, "delta_15m_quote": -1601.0, "source": "REST"},
            },
            "realtime": {"markets": {
                "spot": {
                    "price": 48321.4, "trade_connected": True, "trade_fresh": True,
                    "trade_window_ready_1m": True, "trade_window_ready_5m": True,
                    "trade_window_ready_15m": False, "delta_1m_quote": 9000.0,
                    "delta_5m_quote": 18000.0, "delta_15m_quote": None,
                    "trade_count_1m": 12, "trade_count_5m": 75,
                    "depth_synced": True, "depth_ready": True, "depth_coverage": True,
                    "depth": {"mid": 48321.0, "best_bid": 48320.5, "best_ask": 48321.5,
                              "spread_pct": 0.002, "bid_qty_0_5pct": 12.0,
                              "ask_qty_0_5pct": 8.0, "imbalance": 0.2,
                              "levels_covered_0_5pct": True, "source": "WebSocket"},
                },
                "futures": {
                    "price": 48321.4, "trade_connected": True, "trade_fresh": True,
                    "trade_window_ready_1m": True, "trade_window_ready_5m": True,
                    "trade_window_ready_15m": True, "delta_1m_quote": -15000.0,
                    "delta_5m_quote": -25000.0, "delta_15m_quote": -60000.0,
                    "trade_count_1m": 18, "trade_count_5m": 91,
                    "depth_synced": True, "depth_ready": True, "depth_coverage": True,
                    "depth": {"mid": 48321.0, "best_bid": 48320.5, "best_ask": 48321.5,
                              "spread_pct": 0.002, "bid_qty_0_5pct": 20.0,
                              "ask_qty_0_5pct": 13.0, "imbalance": 0.21,
                              "levels_covered_0_5pct": True, "source": "WebSocket"},
                },
            }},
            "open_interest": {
                "current": 1000.0, "change_5m_pct": 0.5,
                "change_15m_pct": 0.8, "change_1h_pct": 1.2,
                "history": [{"timestamp": 123, "sumOpenInterest": "1000"}],
            },
            "funding": {
                "rate": 0.0001, "mark_price": 48322.0, "index_price": 48320.0,
                "change_since_previous": 0.00002, "change_3_observations": 0.00003,
                "history_count": 13, "history": [{"timestamp": 234, "fundingRate": "0.0001"}],
            },
            "taker_ratio": {"buySellRatio": 0.95, "timestamp": 345, "change_15m_pct": -2.0},
            "global_long_short": {"longShortRatio": 1.1, "longAccount": 0.52, "shortAccount": 0.48},
            "top_trader_account": {"longShortRatio": 0.8, "longAccount": 0.44, "shortAccount": 0.56},
            "top_trader_position": {"longShortRatio": 0.75, "longAccount": 0.43, "shortAccount": 0.57},
            "data_quality": {"ok": True, "missing": [], "endpoint_latency_ms": {"oi": 90}},
            "missing_required": [], "optional_missing": [],
            "spot_klines": {"1h": [{"open": 48200, "high": 48400, "low": 48100, "close": 48321.4, "volume": 20, "close_time_ms": 200}]},
            "futures_klines": {"5m": [{"open": 48300, "high": 48400, "low": 48200, "close": 48321.4, "volume": 30, "close_time_ms": 300}]},
        }
        analysis = {
            "decision": "ENTRY READY", "bias": "BEARISH", "price": 48321.4,
            "min_entry_score": 76, "entry_data_ok": True,
            "signal": {
                "direction": "SHORT", "setup": "BREAKOUT", "entry": 48321.4,
                "stop_loss": 48977.05, "tp1": 47337.92, "tp2": 46682.26,
                "score": 79, "reasons": ["Futures Delta âm"],
            },
            "long": {"score": 52, "setup": "NONE", "ready": False, "reasons": ["LONG blocked"]},
            "short": {"score": 79, "setup": "BREAKOUT", "ready": True, "reasons": ["Delta confirms"]},
        }
        record = build_entry_history_record(
            analysis, snapshot=market_snapshot, timestamp="2026-12-29 10:00:00"
        )
        self.assertIsNotNone(record)
        context = json.loads(record["snapshot_json"])
        self.assertEqual(context["signal"]["direction"], "SHORT")
        self.assertEqual(context["signal"]["score"], 79)
        self.assertEqual(context["derivatives"]["open_interest"]["change_5m_pct"], 0.5)
        self.assertEqual(context["derivatives"]["funding"]["rate"], 0.0001)
        self.assertEqual(context["derivatives"]["top_trader_position"]["longShortRatio"], 0.75)
        self.assertEqual(context["liquidity_realtime"]["futures"]["depth_0_5pct"]["imbalance"], 0.21)
        self.assertEqual(context["flow"]["spot"]["1m"]["value"], 9000.0)
        self.assertEqual(context["candles_last_2"]["futures"]["5m"][0]["close"], 48321.4)
        self.assertTrue(context["data_quality"]["critical_ok"])

    def test_entry_history_csv_rejects_malformed_rows_without_overwriting(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "entry_history.csv"
            original = "timestamp,direction,setup,entry,stop_loss,tp1,tp2,score\\ninvalid,LONG,Setup,nope,1,2,3,80\\n"
            path.write_text(original, encoding="utf-8")
            with self.assertRaises(ValueError):
                load_entry_history_file(path)
            self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_app_has_persistent_entry_history_and_confirmed_clear_button(self):
        root = Path(__file__).resolve().parent
        app = (root / "btc_liquidity_hunter_1_0.py").read_text(encoding="utf-8")
        readme = (root / "README.md").read_text(encoding="utf-8")
        for marker in (
            "def build_entry_history_record",
            "def entry_history_fingerprint",
            "def entry_history_file_path",
            "def load_entry_history_file",
            "def save_entry_history_file",
            "def clear_entry_history_file",
            "def _restore_entry_history_table",
            "def _record_entry_history",
            "def _clear_entry_history",
            'text="Xóa lịch sử"',
            'text="ENTRY HISTORY · ENTRY READY ONLY"',
            'self.entry_history_limit = 100',
            'self._record_entry_history(snapshot, analysis)',
            'analysis.get("decision") != "ENTRY READY"',
            'messagebox.askyesno(',
            'entry_history.csv',
            "snapshot_json",
            "build_entry_context_snapshot",
            "def _view_entry_snapshot(self)",
            'text="Xem snapshot"',
            'text="↑ Upload snapshot"',
            "def _upload_entry_snapshot(self)",
            "def _upload_entry_snapshot_worker(self, snapshot_data, entry_metadata, token, secrets)",
            "result = upload_entry_snapshot(",
            "snapshot_data, entry_metadata, token, secrets=secrets",
            'columns=("time", "side", "setup", "entry", "sl", "tp1", "tp2", "score", "context")',
        ):
            self.assertIn(marker, app)
        self.assertIn("entry_history.csv", readme)
        self.assertIn("full local CSV history is never uploaded automatically", readme)

    def test_app_persists_api_key_with_windows_dpapi(self):
        root = Path(__file__).resolve().parent
        app = (root / "btc_liquidity_hunter_1_0.py").read_text(encoding="utf-8")
        store = (root / "credential_store.py").read_text(encoding="utf-8")
        readme = (root / "README.md").read_text(encoding="utf-8").lower()
        self.assertIn("API KEY · TOP TRADER", app)
        self.assertIn('show="*"', app)
        self.assertIn("def _apply_api_key", app)
        self.assertIn("def _clear_api_key", app)
        self.assertIn("save_api_key(key)", app)
        self.assertIn("load_api_key()", app)
        self.assertIn("delete_api_key()", app)
        self.assertIn("CryptProtectData", store)
        self.assertIn("CryptUnprotectData", store)
        self.assertIn("binance_api_key.dpapi", store)
        self.assertIn("dpapi", readme)
        self.assertIn("localappdata", readme)

    def test_app_wires_github_report_button_and_background_upload(self):
        root = Path(__file__).resolve().parent
        app = (root / "btc_liquidity_hunter_1_0.py").read_text(encoding="utf-8")
        manifest = json.loads((root / "update_manifest.json").read_text(encoding="utf-8"))
        launcher = (root / "START_BTC_Liquidity_Hunter_1.0.bat").read_text(encoding="utf-8")
        report_module = (root / "github_report.py").read_text(encoding="utf-8")
        self.assertIn('text="↑ Up Report"', app)
        self.assertIn("def _upload_report(self)", app)
        self.assertIn("upload_diagnostic_report(report, token)", app)
        self.assertIn("save_github_token(token)", app)
        self.assertIn("def upload_diagnostic_report", report_module)
        self.assertIn("def upload_entry_snapshot", report_module)
        self.assertIn("ENTRY_SNAPSHOT_DIRECTORY", report_module)
        self.assertIn("github_report.py", manifest["payload_files"])
        self.assertIn("import github_report", launcher)

    def test_desktop_app_has_no_coinglass_ui_or_browser_launcher(self):
        root = Path(__file__).resolve().parent
        app = (root / "btc_liquidity_hunter_1_0.py").read_text(encoding="utf-8")
        launcher = (root / "START_BTC_Liquidity_Hunter_1.0.bat").read_text(encoding="utf-8").lower()

        for forbidden in (
            "coinglass",
            "coinglass.com",
            "coinglassbrowserfeed",
            "liquidationheatmap/btc",
            "webbrowser",
            "subprocess.popen",
        ):
            self.assertNotIn(forbidden, app.lower())
        self.assertNotIn("coinglass", launcher)

    def test_updater_closes_only_the_retired_coinglass_browser_profile(self):
        root = Path(__file__).resolve().parent
        updater = (root / "UPDATE_BTC_Liquidity_Hunter_1.0.ps1").read_text(encoding="utf-8")

        self.assertIn("coinglass_browser_profile", updater)
        self.assertIn("Stop-Process -Id", updater)
        self.assertIn("Target install folder:", updater)
        self.assertIn("The downloaded app contains retired integration code", updater)
        self.assertIn("coinglass_browser.py", updater)
        self.assertIn("wall_events.py", updater)


if __name__ == "__main__":
    unittest.main(verbosity=2)
