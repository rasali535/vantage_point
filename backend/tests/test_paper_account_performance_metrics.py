"""Tests for the paper account's realized-trade performance metrics."""
import unittest

from paper_trading.engine import account_summary


class PaperAccountPerformanceMetricsTests(unittest.TestCase):
    def test_reports_win_rate_and_profit_factor_from_closed_fills(self):
        account = {
            "cash": "100.50",
            "initial_equity": "100.00",
            "realized_pnl": "0.50",
            "positions": {},
            "orders": [
                {
                    "pair": "EUR/USD", "side": "BUY", "quantity": "1",
                    "fill_price": "1.00", "gross_usd": "1.00", "fee_usd": "0",
                    "status": "filled",
                },
                {
                    "pair": "EUR/USD", "side": "SELL", "quantity": "1",
                    "fill_price": "1.75", "gross_usd": "1.75", "fee_usd": "0",
                    "realized_pnl_usd": "0.75", "status": "filled",
                },
                {
                    "pair": "GBP/USD", "side": "BUY", "quantity": "1",
                    "fill_price": "1.00", "gross_usd": "1.00", "fee_usd": "0",
                    "status": "filled",
                },
                {
                    "pair": "GBP/USD", "side": "SELL", "quantity": "1",
                    "fill_price": "0.75", "gross_usd": "0.75", "fee_usd": "0",
                    "realized_pnl_usd": "-0.25", "status": "filled",
                },
            ],
        }

        summary = account_summary(account)

        self.assertEqual(summary["closed_trade_count"], 2)
        self.assertEqual(summary["win_rate_pct"], 50.0)
        self.assertEqual(summary["gross_profit"], "0.75")
        self.assertEqual(summary["gross_loss"], "0.25")
        self.assertEqual(summary["profit_factor"], 3.0)
        self.assertEqual(summary["average_win"], "0.75")
        self.assertEqual(summary["average_loss"], "-0.25")

    def test_empty_history_has_no_win_rate_or_profit_factor(self):
        summary = account_summary({
            "cash": "100",
            "initial_equity": "100",
            "positions": {},
            "orders": [],
        })

        self.assertEqual(summary["closed_trade_count"], 0)
        self.assertIsNone(summary["win_rate_pct"])
        self.assertIsNone(summary["profit_factor"])


if __name__ == "__main__":
    unittest.main()
