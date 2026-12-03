"""Tests for read-only deterministic quantitative intelligence."""
import unittest

from intelligence.quant import analyse_market, analyse_timeframe
from routes.intelligence import _completed_candles


def candles(count=120, slope=0.2, start=100.0, timestamp=1_700_000_000):
    rows = []
    for index in range(count):
        close = start + slope * index
        rows.append({
            "timestamp": timestamp + index * 900,
            "open": close - 0.04,
            "high": close + 0.12,
            "low": close - 0.12,
            "close": close,
        })
    return rows


class QuantIntelligenceTests(unittest.TestCase):
    def test_trending_series_returns_metrics(self):
        report = analyse_timeframe(candles(), "15m")
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["direction"], "bullish")
        self.assertIn(report["regime"], {"trending", "transitioning"})
        self.assertIsNotNone(report["macd_histogram"])
        self.assertGreater(report["atr14"], 0)
        self.assertGreaterEqual(report["adx14"], 0)

    def test_insufficient_history_fails_closed(self):
        report = analyse_timeframe(candles(40), "1h")
        self.assertEqual(report["status"], "insufficient_history")

    def test_invalid_ohlc_rejected(self):
        bad = candles()
        bad[10]["high"] = 1
        report = analyse_timeframe(bad, "15m")
        self.assertEqual(report["status"], "invalid_data")

    def test_duplicate_timestamps_rejected(self):
        bad = candles()
        bad[10]["timestamp"] = bad[9]["timestamp"]
        report = analyse_timeframe(bad, "15m")
        self.assertEqual(report["status"], "invalid_data")

    def test_forming_candle_is_excluded(self):
        now = 1_700_000_000 + 120 * 900
        data = candles(3, timestamp=1_700_000_000)
        result = _completed_candles(data, 900, now)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[-1]['timestamp'], data[1]['timestamp'])

    def test_timeframe_agreement_is_descriptive(self):
        report = analyse_market("XAU/USD", candles(slope=0.2), candles(slope=0.3))
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["agreement"], "aligned")
        self.assertNotIn("action", report)
        self.assertNotIn("order", report)


if __name__ == "__main__":
    unittest.main()
