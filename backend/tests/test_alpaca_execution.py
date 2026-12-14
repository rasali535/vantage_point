import os
import unittest
from unittest.mock import AsyncMock
from unittest.mock import patch

from paper_trading.alpaca_execution import (
    ALLOWED_PAIRS, AlpacaExecutionDisabled, AlpacaExecutionError,
    AlpacaPaperExecutionClient, _client_order_id, normalize_alpaca_symbol,
)


class AlpacaExecutionSafetyTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {
            "ALPACA_PAPER_ONLY": "true",
            "ALPACA_LIVE_ENABLED": "false",
            "ALPACA_EXECUTION_ENABLED": "true",
            "ALPACA_BASE_URL": "https://paper-api.alpaca.markets",
            "ALPACA_API_KEY": "paper-key",
            "ALPACA_API_SECRET": "paper-secret",
        }, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_execution_is_disabled_by_default(self):
        with patch.dict(os.environ, {"ALPACA_EXECUTION_ENABLED": "false"}):
            with self.assertRaises(AlpacaExecutionDisabled):
                AlpacaPaperExecutionClient()

    def test_missing_execution_flag_is_disabled(self):
        with patch.dict(os.environ):
            os.environ.pop("ALPACA_EXECUTION_ENABLED", None)
            with self.assertRaises(AlpacaExecutionDisabled):
                AlpacaPaperExecutionClient()

    def test_live_endpoint_is_rejected(self):
        with patch.dict(os.environ, {"ALPACA_BASE_URL": "https://api.alpaca.markets"}):
            with self.assertRaises(AlpacaExecutionDisabled):
                AlpacaPaperExecutionClient()

    def test_live_flag_must_be_false(self):
        with patch.dict(os.environ, {"ALPACA_LIVE_ENABLED": "true"}):
            with self.assertRaises(AlpacaExecutionDisabled):
                AlpacaPaperExecutionClient()

    def test_only_initial_crypto_allowlist_is_supported(self):
        self.assertEqual(ALLOWED_PAIRS, {"BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD"})

    def test_alpaca_broker_symbols_normalize_to_strategy_pairs(self):
        self.assertEqual(normalize_alpaca_symbol("BTCUSD"), "BTC/USD")
        self.assertEqual(normalize_alpaca_symbol("XRPUSD"), "XRP/USD")
        self.assertEqual(normalize_alpaca_symbol("BTC/USD"), "BTC/USD")
        self.assertEqual(normalize_alpaca_symbol("ETH-USD"), "ETH/USD")
        self.assertEqual(normalize_alpaca_symbol("DOGEUSD"), "DOGEUSD")

    def test_client_order_id_is_stable_and_bounded(self):
        raw = "autopilot:entry:BTC/USD:" + "x" * 80
        first = _client_order_id(raw)
        second = _client_order_id(raw)
        self.assertEqual(first, second)
        self.assertLessEqual(len(first), 48)

    def test_invalid_client_order_id_is_rejected(self):
        with self.assertRaises(AlpacaExecutionError):
            _client_order_id("")


class AlpacaExecutionAsyncSafetyTests(unittest.IsolatedAsyncioTestCase):
    def test_unknown_and_pending_broker_statuses_are_treated_as_active(self):
        from paper_trading.alpaca_execution import is_active_alpaca_order
        for status in ("pending_review", "accepted_for_bidding", "held", "done_for_day", "unknown_future_status"):
            self.assertTrue(is_active_alpaca_order({"status": status}))
        for status in ("filled", "canceled", "expired", "rejected", "replaced"):
            self.assertFalse(is_active_alpaca_order({"status": status}))

    async def test_account_activities_paginate_with_activity_id(self):
        with patch.dict(os.environ, {
            "ALPACA_PAPER_ONLY": "true",
            "ALPACA_LIVE_ENABLED": "false",
            "ALPACA_EXECUTION_ENABLED": "true",
            "ALPACA_BASE_URL": "https://paper-api.alpaca.markets",
            "ALPACA_API_KEY": "paper-key",
            "ALPACA_API_SECRET": "paper-secret",
        }):
            client = AlpacaPaperExecutionClient()
        first_page = [{"id": f"activity-{index}"} for index in range(100)]
        second_page = [{"id": "older-activity"}]
        client._request = AsyncMock(side_effect=[first_page, second_page])

        activities = await client.get_account_activities("CFEE")

        self.assertEqual(len(activities), 101)
        first_call = client._request.await_args_list[0]
        second_call = client._request.await_args_list[1]
        self.assertEqual(first_call.args[1], "/v2/account/activities/CFEE")
        self.assertEqual(first_call.kwargs["params"], {"page_size": 100, "direction": "asc"})
        self.assertEqual(second_call.kwargs["params"]["page_token"], "activity-99")

    async def test_portfolio_history_uses_continuous_no_reset_parameters(self):
        with patch.dict(os.environ, {
            "ALPACA_PAPER_ONLY": "true",
            "ALPACA_LIVE_ENABLED": "false",
            "ALPACA_EXECUTION_ENABLED": "true",
            "ALPACA_BASE_URL": "https://paper-api.alpaca.markets",
            "ALPACA_API_KEY": "paper-key",
            "ALPACA_API_SECRET": "paper-secret",
        }):
            client = AlpacaPaperExecutionClient()
        expected = {"base_value": "100000", "equity": [100000]}
        client._request = AsyncMock(return_value=expected)

        result = await client.get_portfolio_history()

        self.assertEqual(result, expected)
        call = client._request.await_args
        self.assertEqual(call.args[1], "/v2/account/portfolio/history")
        self.assertEqual(call.kwargs["params"], {
            "period": "1D",
            "timeframe": "1Min",
            "intraday_reporting": "continuous",
            "pnl_reset": "no_reset",
        })

    async def test_individual_crypto_position_lookup_encodes_symbol(self):
        with patch.dict(os.environ, {
            "ALPACA_PAPER_ONLY": "true",
            "ALPACA_LIVE_ENABLED": "false",
            "ALPACA_EXECUTION_ENABLED": "true",
            "ALPACA_BASE_URL": "https://paper-api.alpaca.markets",
            "ALPACA_API_KEY": "paper-key",
            "ALPACA_API_SECRET": "paper-secret",
        }):
            client = AlpacaPaperExecutionClient()
        expected = {"symbol": "BTC/USD", "qty": "0.1"}
        client._request = AsyncMock(return_value=expected)

        result = await client.get_position("BTC/USD")

        self.assertEqual(result, expected)
        self.assertEqual(
            client._request.await_args.args[1],
            "/v2/positions/BTC%2FUSD",
        )

    async def test_individual_crypto_position_404_is_confirmed_absent(self):
        with patch.dict(os.environ, {
            "ALPACA_PAPER_ONLY": "true",
            "ALPACA_LIVE_ENABLED": "false",
            "ALPACA_EXECUTION_ENABLED": "true",
            "ALPACA_BASE_URL": "https://paper-api.alpaca.markets",
            "ALPACA_API_KEY": "paper-key",
            "ALPACA_API_SECRET": "paper-secret",
        }):
            client = AlpacaPaperExecutionClient()
        client._request = AsyncMock(
            side_effect=AlpacaExecutionError("Alpaca paper API returned HTTP 404.")
        )

        self.assertIsNone(await client.get_position("BTC/USD"))

    async def test_account_activities_reject_unsupported_type(self):
        with patch.dict(os.environ, {
            "ALPACA_PAPER_ONLY": "true",
            "ALPACA_LIVE_ENABLED": "false",
            "ALPACA_EXECUTION_ENABLED": "true",
            "ALPACA_BASE_URL": "https://paper-api.alpaca.markets",
            "ALPACA_API_KEY": "paper-key",
            "ALPACA_API_SECRET": "paper-secret",
        }):
            client = AlpacaPaperExecutionClient()
        with self.assertRaisesRegex(AlpacaExecutionError, "Unsupported"):
            await client.get_account_activities("ORDER")

    async def test_get_open_orders_uses_active_order_filter_without_history_paging(self):
        with patch.dict(os.environ, {
            "ALPACA_PAPER_ONLY": "true",
            "ALPACA_LIVE_ENABLED": "false",
            "ALPACA_EXECUTION_ENABLED": "true",
            "ALPACA_BASE_URL": "https://paper-api.alpaca.markets",
            "ALPACA_API_KEY": "paper-key",
            "ALPACA_API_SECRET": "paper-secret",
        }):
            client = AlpacaPaperExecutionClient()
        client._request = AsyncMock(return_value=[{"id": "open-1", "status": "new"}])
        result = await client.get_open_orders()
        self.assertEqual(result[0]["id"], "open-1")
        params = client._request.await_args.kwargs["params"]
        self.assertEqual(params, {"status": "open", "limit": 500, "direction": "desc"})

    async def test_get_orders_paginates_with_before_order_id(self):
        with patch.dict(os.environ, {
            "ALPACA_PAPER_ONLY": "true",
            "ALPACA_LIVE_ENABLED": "false",
            "ALPACA_EXECUTION_ENABLED": "true",
            "ALPACA_BASE_URL": "https://paper-api.alpaca.markets",
            "ALPACA_API_KEY": "paper-key",
            "ALPACA_API_SECRET": "paper-secret",
        }):
            client = AlpacaPaperExecutionClient()
        first_page = [{"id": f"order-{index}"} for index in range(500)]
        second_page = [{"id": "older-order"}]
        client._request = AsyncMock(side_effect=[first_page, second_page])

        orders = await client.get_orders()

        self.assertEqual(len(orders), 501)
        first_params = client._request.await_args_list[0].kwargs["params"]
        second_params = client._request.await_args_list[1].kwargs["params"]
        self.assertEqual(first_params["limit"], 500)
        self.assertNotIn("before_order_id", first_params)
        self.assertEqual(second_params["before_order_id"], "order-499")
        self.assertNotIn("page_token", second_params)

    async def test_disallowed_pair_never_submits(self):
        with patch.dict(os.environ, {
            "ALPACA_PAPER_ONLY": "true",
            "ALPACA_LIVE_ENABLED": "false",
            "ALPACA_EXECUTION_ENABLED": "true",
            "ALPACA_BASE_URL": "https://paper-api.alpaca.markets",
            "ALPACA_API_KEY": "paper-key",
            "ALPACA_API_SECRET": "paper-secret",
        }):
            client = AlpacaPaperExecutionClient()
            with self.assertRaisesRegex(AlpacaExecutionError, "allowlist"):
                await client.submit_market_order(
                    pair="XAU/USD", side="buy", quantity="0.01",
                    client_order_id="gold-entry-1",
                )


if __name__ == "__main__":
    unittest.main()
