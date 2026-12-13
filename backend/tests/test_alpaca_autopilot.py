import unittest
from unittest.mock import patch

from decimal import Decimal

from paper_trading.alpaca_autopilot import (
    _cycle_key, _open_order_for_pair, _pending_buy_exposure, _position_cap_breach,
    _position_market_value, _protection_levels, _new_position_control_fields,
    execute_alpaca_momentum_signal,
)
from paper_trading.alpaca_execution import ALLOWED_PAIRS
from paper_trading.autopilot import _new_entries_enabled


class AlpacaMomentumRoutingTests(unittest.IsolatedAsyncioTestCase):
    def test_new_entries_require_explicit_runtime_opt_in(self):
        self.assertFalse(_new_entries_enabled(None))
        self.assertFalse(_new_entries_enabled({"enabled": True}))
        self.assertFalse(_new_entries_enabled({"new_entries_enabled": False}))
        self.assertTrue(_new_entries_enabled({"new_entries_enabled": True}))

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

    def test_new_entry_resets_all_trailing_and_partial_profit_state(self):
        entry = Decimal("48212.56")
        control = _new_position_control_fields(
            pair="BTC/USD",
            stop=Decimal("47963.45"),
            target=Decimal("48710.78"),
            stop_distance=Decimal("249.11"),
            target_distance=Decimal("498.22"),
            entry=entry,
            client_id="vp-entry-new",
            order_id="new-order-id",
            now="2026-12-13T18:00:00+00:00",
        )

        self.assertEqual(control["high_water_mark"], str(entry))
        self.assertEqual(control["last_mark"], str(entry))
        self.assertIsNone(control["trailing_stop"])
        self.assertIsNone(control["profit_lock_armed_at"])
        self.assertIsNone(control["partial_take_profit_order_id"])
        self.assertIsNone(control["partial_take_profit_client_order_id"])
        self.assertIsNone(control["partial_take_profit_status"])
        self.assertIsNone(control["partial_take_profit_submitted_at"])
        self.assertFalse(control["partial_take_profit_filled"])
        self.assertEqual(control["entry_order_id"], "new-order-id")

    def test_protection_levels_rebase_to_broker_weighted_entry_and_keep_two_r_target(self):
        levels = _protection_levels(
            Decimal("0.806926"),
            {"stop_loss": "0.792749"},
        )
        self.assertIsNotNone(levels)
        stop, target, risk = levels
        self.assertEqual(stop, Decimal("0.792749"))
        self.assertEqual(target, Decimal("0.835280"))
        self.assertEqual(target - Decimal("0.806926"), risk * Decimal("2"))

    def test_protection_levels_use_persisted_atr_distance_after_rebase(self):
        levels = _protection_levels(
            Decimal("100"),
            {"stop_distance": "2", "stop_loss": "97"},
        )
        self.assertEqual(levels, (Decimal("98"), Decimal("104"), Decimal("2")))

    def test_position_market_value_uses_broker_value_or_quantity_times_mark(self):
        self.assertEqual(_position_market_value({"market_value": "-400"}), Decimal("400"))
        self.assertEqual(
            _position_market_value({"qty": "2", "current_price": "10"}),
            Decimal("20"),
        )
        self.assertIsNone(_position_market_value({"qty": "2"}))

    def test_hard_position_cap_blocks_existing_oversized_position(self):
        breach = _position_cap_breach(
            [{"symbol": "XRPUSD", "market_value": "40000"}],
            Decimal("100000"), Decimal("20"),
        )
        self.assertEqual(breach["pair"], "XRP/USD")
        self.assertEqual(breach["value"], Decimal("40000"))
        self.assertEqual(breach["cap_value"], Decimal("20000"))
        self.assertFalse(breach["unknown"])

    def test_hard_position_cap_allows_positions_at_or_below_limit(self):
        breach = _position_cap_breach(
            [{"symbol": "BTCUSD", "market_value": "20000"}],
            Decimal("100000"), Decimal("20"),
        )
        self.assertIsNone(breach)

    def test_hard_position_cap_fails_closed_when_value_is_unknown(self):
        breach = _position_cap_breach(
            [{"symbol": "XRPUSD", "qty": "1"}],
            Decimal("100000"), Decimal("20"),
        )
        self.assertTrue(breach["unknown"])

    def test_pending_buy_exposure_includes_market_notional_and_limit_orders(self):
        snapshot = {"orders": [
            {"side": "buy", "status": "new", "notional": "250"},
            {"side": "buy", "status": "partially_filled", "qty": "2", "limit_price": "100"},
            {"side": "sell", "status": "new", "notional": "500"},
            {"side": "buy", "status": "filled", "notional": "900"},
        ]}
        self.assertEqual(_pending_buy_exposure(snapshot), Decimal("450"))

    def test_pending_market_buy_without_known_notional_fails_closed(self):
        snapshot = {"orders": [
            {"side": "buy", "status": "accepted", "qty": "0.2", "type": "market"},
        ]}
        self.assertIsNone(_pending_buy_exposure(snapshot))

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
