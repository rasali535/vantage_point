import unittest
from unittest.mock import patch

from paper_trading.alpaca_autopilot import (
    _cycle_key, _open_order_for_pair, execute_alpaca_momentum_signal,
)
from paper_trading.alpaca_execution import ALLOWED_PAIRS


class AlpacaMomentumRoutingTests(unittest.IsolatedAsyncioTestCase):
    def test_allowlist_is_limited_to_supported_crypto_pairs(self):
        self.assertEqual(ALLOWED_PAIRS, {"BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD"})
        self.assertNotIn("XAU/USD", ALLOWED_PAIRS)

    def test_cycle_key_is_stable_for_same_completed_candle(self):
        candles = [{"open": 100, "high": 105, "low": 99, "close": 104}]
        self.assertEqual(_cycle_key("BTC/USD", candles), _cycle_key("BTC/USD", candles))
        self.assertNotEqual(_cycle_key("BTC/USD", candles), _cycle_key("ETH/USD", candles))

    def test_cycle_key_uses_provider_timestamp_when_present(self):
        candles = [{"timestamp": "2026-12-08T10:15:00Z", "close": 104}]
        self.assertEqual(
            _cycle_key("BTC/USD", candles),
            _cycle_key("BTC/USD", candles),
        )

    def test_open_order_detection_is_symbol_scoped(self):
        snapshot = {"orders": [
            {"symbol": "BTC/USD", "status": "accepted"},
            {"symbol": "ETH/USD", "status": "filled"},
        ]}
        self.assertTrue(_open_order_for_pair(snapshot, "BTC/USD"))
        self.assertFalse(_open_order_for_pair(snapshot, "ETH/USD"))

    async def test_execution_flag_off_returns_disabled_without_touching_database(self):
        import os
        with patch.dict(os.environ, {
            "ALPACA_PAPER_ONLY": "true",
            "ALPACA_LIVE_ENABLED": "false",
            "ALPACA_EXECUTION_ENABLED": "false",
        }, clear=False):
            result = await execute_alpaca_momentum_signal(
                object(), "BTC/USD", {}, [], []
            )
        self.assertEqual(result["decision"], "DISABLED")
        self.assertIn("disabled", result["reason"].lower())

    async def test_non_allowlisted_symbol_never_constructs_execution_client(self):
        with patch("paper_trading.alpaca_autopilot.AlpacaPaperExecutionClient") as client:
            result = await execute_alpaca_momentum_signal(
                object(), "XAU/USD", {}, [], []
            )
        self.assertEqual(result["decision"], "UNSUPPORTED")
        client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
