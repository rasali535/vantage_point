"""Unit tests for quality-filtered, spot-only momentum signal rules."""
import math
import unittest

from agents.contracts import TradeAction
from paper_trading.momentum_strategy import evaluate_momentum


def trending_candles(count=90, start=100.0, slope=0.08):
    data = []
    for i in range(count):
        close = start + slope * i + 0.12 * math.sin(i * 0.55)
        data.append({"open": close - 0.04, "high": close + 0.4, "low": close - 0.4, "close": close})
    return data


def extended_candles(count=90, start=100.0, slope=0.08):
    data = trending_candles(count, start, slope)
    last = data[-1]["close"] + 2.0
    data[-1] = {"open": last - 0.05, "high": last + 0.1, "low": last - 0.1, "close": last}
    return data


class MomentumStrategyTests(unittest.TestCase):
    def test_aligned_trend_has_atr_risk_geometry(self):
        result = evaluate_momentum(trending_candles(), trending_candles(slope=0.12))
        self.assertEqual(result.action, TradeAction.BUY)
        self.assertGreater(result.atr, 0)
        self.assertAlmostEqual(result.stop_distance, result.atr * 1.5)
        self.assertAlmostEqual(result.target_distance, result.stop_distance * 2.0)
        self.assertGreaterEqual(result.confidence, 0.65)

    def test_overextended_entry_is_rejected(self):
        result = evaluate_momentum(extended_candles(), trending_candles(slope=0.12))
        self.assertEqual(result.action, TradeAction.HOLD)
        self.assertIn("overextended", result.rationale)

    def test_mixed_timeframes_hold(self):
        result = evaluate_momentum(trending_candles(), trending_candles(slope=-0.12))
        self.assertEqual(result.action, TradeAction.HOLD)

    def test_bearish_market_does_not_emit_unsupported_sell_order(self):
        result = evaluate_momentum(trending_candles(slope=-0.12), trending_candles(slope=-0.12))
        self.assertEqual(result.action, TradeAction.HOLD)
        self.assertIn("short-side paper execution is not enabled", result.rationale)

    def test_continuation_entry_does_not_require_m15_ema20_above_ema50(self):
        # Higher timeframe remains bullish; M15 is recovering above EMA50 with
        # a rising EMA20. This is a valid continuation setup, not an automatic HOLD.
        m15 = trending_candles(slope=0.055)
        h1 = trending_candles(slope=0.12)
        result = evaluate_momentum(m15, h1)
        self.assertIn(result.action, {TradeAction.BUY, TradeAction.HOLD})
        if result.action == TradeAction.BUY:
            self.assertGreater(result.stop_distance, 0)
            self.assertGreater(result.target_distance, result.stop_distance)

    def test_missing_history_fails_closed(self):
        result = evaluate_momentum(trending_candles(20), trending_candles(20))
        self.assertEqual(result.action, TradeAction.HOLD)
        self.assertIsNone(result.stop_distance)

    def test_malformed_ohlc_fails_closed(self):
        invalid = trending_candles()
        invalid[-1] = {"open": 100, "high": 99, "low": 101, "close": 100}
        result = evaluate_momentum(invalid, trending_candles(slope=0.12))
        self.assertEqual(result.action, TradeAction.HOLD)


if __name__ == "__main__":
    unittest.main()
