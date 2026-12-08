import unittest

from paper_trading.alpaca_portfolio import build_portfolio_snapshot


class AlpacaPortfolioSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.account = {
            "status": "ACTIVE", "currency": "USD", "cash": "1000",
            "portfolio_value": "1250", "equity": "1250",
            "trading_blocked": False, "account_blocked": False,
            "trade_suspended_by_user": False, "crypto_status": "ACTIVE",\n            "api_secret": "must-not-persist",
        }

    def test_snapshot_is_paper_only_and_excludes_unapproved_fields(self):
        result = build_portfolio_snapshot(
            self.account,
            [{"symbol": "BTC/USD", "asset_class": "crypto", "qty": "0.01",
              "market_value": "500", "private_field": "omit"}],
            [{"id": "order-1", "symbol": "BTC/USD", "status": "filled",
              "client_order_id": "cycle-1", "secret": "omit"}],
            synced_at="2026-12-08T00:00:00+00:00",
        )
        self.assertEqual(result["environment"], "paper")
        self.assertTrue(result["read_only_sync"])
        self.assertNotIn("api_secret", result["account"])
        self.assertNotIn("private_field", result["positions"][0])
        self.assertNotIn("secret", result["orders"][0])
        self.assertEqual(result["counts"]["positions"], 1)

    def test_rejects_non_active_account(self):
        account = {**self.account, "status": "INACTIVE"}
        with self.assertRaisesRegex(ValueError, "not ACTIVE"):
            build_portfolio_snapshot(account, [], [])

    def test_rejects_non_usd_account(self):
        account = {**self.account, "currency": "BWP"}
        with self.assertRaisesRegex(ValueError, "currency"):
            build_portfolio_snapshot(account, [], [])

    def test_rejects_blocked_account(self):
        account = {**self.account, "trading_blocked": True}
        with self.assertRaisesRegex(ValueError, "blocked"):
            build_portfolio_snapshot(account, [], [])

    def test_counts_open_orders_without_mutating_them(self):
        orders = [
            {"id": "1", "status": "new", "symbol": "BTC/USD"},
            {"id": "2", "status": "filled", "symbol": "ETH/USD"},
            {"id": "3", "status": "partially_filled", "symbol": "SOL/USD"},
        ]
        result = build_portfolio_snapshot(self.account, [], orders)
        self.assertEqual(result["counts"]["open_orders"], 2)


if __name__ == "__main__":
    unittest.main()
