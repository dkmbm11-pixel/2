# -*- coding: utf-8 -*-
"""Offline safety and logic tests for BTC Liquidity Hunter 1.0."""
import unittest
from pathlib import Path
from unittest.mock import patch

from market_data import BinanceMarketData

from signal_engine import analyze_market, atr, ema
from realtime_stream import (
    BinanceRealtimeStream, decode_stream_message,
    FUTURES_TRADE_STREAM_URL, FUTURES_BOOK_STREAM_URL,
)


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
            return [
                {"sumOpenInterest": str(100 + index), "timestamp": index * 300000}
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
            return [{"longShortRatio": "1.2", "longAccount": "0.55", "shortAccount": "0.45"}]
        if path == "/futures/data/topLongShortPositionRatio":
            return [{"longShortRatio": "1.3", "longAccount": "0.57", "shortAccount": "0.43"}]
        if path in (
            "/fapi/v1/fundingRate",
            "/futures/data/takerlongshortRatio",
            "/futures/data/globalLongShortAccountRatio",
        ):
            return [{"fundingRate": "0.0001", "buySellRatio": "1.0", "longShortRatio": "1.0"}]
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
        self.assertEqual(snapshot["taker_ratio"]["buySellRatio"], "1.0")
        self.assertEqual(snapshot["depth"]["spot"]["best_bid"], 50000.0)
        self.assertEqual(snapshot["depth"]["spot"]["best_ask"], 50001.0)
        self.assertAlmostEqual(snapshot["depth"]["spot"]["imbalance"], 1 / 3, places=6)
        self.assertAlmostEqual(snapshot["depth"]["spot"]["spread_pct"], (1 / 50000.5) * 100, places=8)
        self.assertIn("/futures/data/openInterestHist", paths)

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
        self.assertEqual(snapshot["top_trader_account"]["longShortRatio"], "1.2")
        self.assertEqual(snapshot["top_trader_position"]["longShortRatio"], "1.3")
        self.assertTrue(snapshot["api_key_configured"])


class UpdaterTests(unittest.TestCase):
    def test_updater_script_and_readme_markers_are_encoding_safe(self):
        root = Path(__file__).resolve().parent
        updater = (root / "UPDATE_BTC_Liquidity_Hunter_1.0.ps1").read_text(encoding="utf-8")
        readme = (root / "README.md").read_text(encoding="utf-8")

        self.assertTrue(updater.isascii(), "PowerShell updater must remain ASCII-only for Windows PowerShell 5")
        readme_marker_line = next(
            (line for line in updater.splitlines() if "@{Name='README';File='README.md';" in line),
            None,
        )
        self.assertIsNotNone(readme_marker_line)
        for marker in (
            "No CoinGlass, browser automation, Chrome/CDP integration",
            "Futures uses separate public routes",
            "/market/stream",
            "/public/stream",
            "No SQLite, database, replay archive",
            "Top Trader Account Ratio and Top Trader Position Ratio endpoints specifically require",
            "X-MBX-APIKEY",
        ):
            self.assertIn(marker, readme)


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

    def test_app_contains_masked_runtime_api_key_controls(self):
        root = Path(__file__).resolve().parent
        app = (root / "btc_liquidity_hunter_1_0.py").read_text(encoding="utf-8")
        readme = (root / "README.md").read_text(encoding="utf-8").lower()
        self.assertIn("BINANCE API KEY", app)
        self.assertIn('show="*"', app)
        self.assertIn("def _apply_api_key", app)
        self.assertIn("def _clear_api_key", app)
        self.assertIn("set_api_key(key)", app)
        self.assertIn("held in ram only", readme)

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
        self.assertIn("Desktop application still contains retired CoinGlass/browser code", updater)


if __name__ == "__main__":
    unittest.main(verbosity=2)
