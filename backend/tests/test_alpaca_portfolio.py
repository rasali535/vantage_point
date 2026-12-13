import unittest
from decimal import Decimal

from paper_trading.alpaca_portfolio import (
    build_fill_position_reconciliation, build_portfolio_snapshot,
)


class AlpacaPortfolioSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.account = {
            "status": "ACTIVE", "currency": "USD", "cash": "1000",
            "portfolio_value": "1250", "equity": "1250",
            "trading_blocked": False, "account_blocked": False,
            "trade_suspended_by_user": False, "crypto_status": "ACTIVE",
            "api_secret": "must-not-persist",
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

    def test_fill_reconciliation_includes_partial_and_cancelled_order_fills(self):
        positions = [{"symbol": "BTCUSD", "qty": "0.5", "side": "long"}]
        orders = [
            {"symbol": "BTC/USD", "side": "buy", "status": "filled", "filled_qty": "0.8",
             "filled_avg_price": "1.0", "filled_at": "2026-12-01T10:00:00Z"},
            {"symbol": "BTC/USD", "side": "sell", "status": "canceled", "filled_qty": "0.3",
             "filled_avg_price": "1.1", "updated_at": "2026-12-01T11:00:00Z"},
        ]
        report = build_fill_position_reconciliation(positions, orders)
        btc = next(item for item in report["items"] if item["pair"] == "BTC/USD")
        self.assertEqual(btc["net_filled_quantity"], "0.5")
        self.assertTrue(report["reconciled"])

    def test_open_fill_without_broker_position_is_flagged(self):
        orders = [
            {"symbol": "ETH/USD", "side": "buy", "status": "filled", "filled_qty": "2"},
        ]
        report = build_fill_position_reconciliation([], orders)
        self.assertFalse(report["reconciled"])
        self.assertTrue(any(
            item["type"] == "filled_order_quantity_mismatch" and item["pair"] == "ETH/USD"
            for item in report["discrepancies"]
        ))

    def test_broker_position_without_matching_fill_history_is_flagged(self):
        positions = [{"symbol": "XRP/USD", "qty": "10", "side": "long"}]
        report = build_fill_position_reconciliation(positions, [])
        self.assertFalse(report["reconciled"])
        self.assertTrue(any(
            item["type"] == "filled_order_quantity_mismatch" and item["pair"] == "XRP/USD"
            for item in report["discrepancies"]
        ))

    def test_fill_reconciliation_calculates_weighted_average_gross_realized_pnl(self):
        orders = [
            {"id": "b1", "symbol": "BTC/USD", "side": "buy", "filled_qty": "2",
             "filled_avg_price": "100", "filled_at": "2026-12-01T10:00:00Z"},
            {"id": "b2", "symbol": "BTC/USD", "side": "buy", "filled_qty": "1",
             "filled_avg_price": "110", "filled_at": "2026-12-01T11:00:00Z"},
            {"id": "s1", "symbol": "BTC/USD", "side": "sell", "filled_qty": "1.5",
             "filled_avg_price": "120", "filled_at": "2026-12-01T12:00:00Z"},
        ]
        report = build_fill_position_reconciliation([], orders)
        self.assertEqual(Decimal(report["gross_realized_pnl_usd"]), Decimal("25.0"))
        self.assertTrue(report["gross_realized_pnl_complete"])
        self.assertFalse(report["reconciled"])

    def test_unsupported_broker_position_is_flagged(self):
        report = build_fill_position_reconciliation(
            [{"symbol": "DOGE/USD", "qty": "10", "side": "long"}], []
        )
        self.assertFalse(report["reconciled"])
        self.assertTrue(any(
            item["type"] == "unsupported_broker_position"
            for item in report["discrepancies"]
        ))


if __name__ == "__main__":
    unittest.main()
