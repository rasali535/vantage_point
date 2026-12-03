"""Tests for the offline historical replay engine."""
import unittest
from unittest.mock import patch

from agents.contracts import TradeAction
from paper_trading.momentum_strategy import MomentumSignal
from research.historical_replay import (
    ReplayConfig, ReplayCosts, compare_variants, run_replay, validate_history,
)


def make_candles(count, interval, start=1_700_000_000, slope=0.2, spread=0.02):
    rows = []
    for i in range(count):
        close = 100.0 + slope * i
        rows.append({
            "timestamp": start + i * interval,
            "open": close - 0.05,
            "high": close + 0.12,
            "low": close - 0.12,
            "close": close,
            "spread": spread,
        })
    return rows


def buy_signal():
    return MomentumSignal(TradeAction.BUY, 0.8, "test signal", 0.24, 0.36, 0.72)


def signal_after_hourly_warmup(history_15m, history_1h):
    if len(history_1h) >= 50:
        return buy_signal()
    return MomentumSignal(TradeAction.HOLD, 0.0, "hourly warmup", None, None, None)


class HistoricalReplayTests(unittest.TestCase):
    def test_entry_uses_next_bar_open_not_signal_close(self):
        m15 = make_candles(500, 900)
        h1 = make_candles(150, 3600)
        with patch("research.historical_replay.evaluate_momentum", side_effect=signal_after_hourly_warmup):
            report = run_replay("XAU/USD", m15, h1, ReplayCosts(), ReplayConfig())
        self.assertGreater(report["metrics"]["trade_count"], 0)
        first = report["trades"][0]
        expected_ask_open = m15[200]["open"] + m15[200]["spread"] / 2
        self.assertAlmostEqual(first["entry_price"], expected_ask_open * 1.00005, places=6)

    def test_intrabar_both_hit_resolves_stop_first(self):
        m15 = make_candles(500, 900)
        h1 = make_candles(150, 3600)
        m15[201]["low"] = m15[201]["open"] - 0.7
        m15[201]["high"] = m15[201]["close"] + 1.0
        with patch("research.historical_replay.evaluate_momentum", side_effect=signal_after_hourly_warmup):
            report = run_replay("EUR/USD", m15, h1, ReplayCosts(), ReplayConfig())
        self.assertEqual(report["trades"][0]["exit_reason"], "stop_loss")

    def test_missing_spread_assumption_is_rejected(self):
        m15 = make_candles(70, 900)
        h1 = make_candles(70, 3600)
        for candle in m15:
            candle.pop("spread")
        with self.assertRaisesRegex(ValueError, "spread is missing"):
            run_replay("GBP/USD", m15, h1, ReplayCosts(), ReplayConfig())

    def test_duplicate_timestamps_are_rejected(self):
        data = make_candles(70, 900)
        data[5]["timestamp"] = data[4]["timestamp"]
        with self.assertRaisesRegex(ValueError, "strictly increasing"):
            validate_history(data, 900, "15m")

    def test_entry_signal_never_uses_current_or_future_15m_bar(self):
        m15 = make_candles(80, 900)
        h1 = make_candles(80, 3600)
        seen_lengths = []
        def signal(history_15m, history_1h):
            seen_lengths.append(len(history_15m))
            return MomentumSignal(TradeAction.HOLD, 0.0, "test hold", None, None, None)
        with patch("research.historical_replay.evaluate_momentum", side_effect=signal):
            run_replay("XAU/USD", m15, h1, ReplayCosts(), ReplayConfig())
        self.assertTrue(seen_lengths)
        self.assertEqual(seen_lengths, list(range(1, 80)))

    def test_hourly_bars_are_only_visible_after_close(self):
        from research.historical_replay import _completed_hourly
        h1 = make_candles(3, 3600)
        visible = _completed_hourly(h1, h1[1]["timestamp"] + 3599)
        self.assertEqual(len(visible), 1)
        visible = _completed_hourly(h1, h1[1]["timestamp"] + 3600)
        self.assertEqual(len(visible), 2)

    def test_comparison_has_separate_chronological_holdout(self):
        m15 = make_candles(800, 900)
        h1 = make_candles(220, 3600)
        with patch("research.historical_replay.evaluate_momentum", return_value=buy_signal()):
            report = compare_variants("XAU/USD", m15, h1, ReplayCosts(), ReplayConfig())
        self.assertEqual(report["split"]["method"], "chronological_holdout")
        self.assertEqual(set(report["variants"]), {
            "baseline", "adx_macd_confirmation", "low_volatility_guard"
        })
        for variant in report["variants"].values():
            self.assertIn("out_of_sample", variant)
            self.assertIn("in_sample", variant)
            self.assertEqual(variant["walk_forward"]["aggregate"]["fold_count"], 4)
            self.assertEqual(len(variant["walk_forward"]["test_windows"]), 4)


if __name__ == "__main__":
    unittest.main()
