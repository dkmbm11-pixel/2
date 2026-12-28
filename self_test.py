# -*- coding: utf-8 -*-
"""Offline safety and logic tests for BTC Liquidity Hunter 1.0."""
import unittest

from signal_engine import analyze_market, atr, ema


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

    def test_output_contains_both_sides_and_engine_version(self):
        result = analyze_market({"critical_ok": False, "spot_klines": {}, "futures_klines": {}, "flow": {}})
        self.assertIn("long", result)
        self.assertIn("short", result)
        self.assertEqual(result["engine_version"], "1.0.0")


if __name__ == "__main__":
    unittest.main(verbosity=2)
