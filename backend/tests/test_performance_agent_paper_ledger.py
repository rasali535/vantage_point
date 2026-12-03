"""Regression tests for paper ledger performance reconciliation."""
import unittest

from agents.performance import PerformanceAgent


class PerformanceAgentPaperLedgerTests(unittest.TestCase):
    def test_counts_paper_ledger_projection_with_lowercase_sell(self):
        result = PerformanceAgent().summarize([
            {
                "status": "paper_filled",
                "execution_mode": "paper",
                "side": "sell",
                "realized_pnl_usd": "0.75",
            },
            {
                "status": "paper_filled",
                "execution_mode": "paper",
                "side": "buy",
                "realized_pnl_usd": None,
            },
            {
                "status": "filled",
                "execution_mode": "paper",
                "side": "SELL",
                "realized_pnl_usd": "-0.25",
            },
            {
                "status": "closed",
                "exchange_confirmed": False,
                "realized_pnl": "99.00",
            },
        ])

        self.assertEqual(result["sample_size"], 2)
        self.assertEqual(result["realized_pnl"], 0.5)
        self.assertEqual(result["win_rate_pct"], 50.0)
        self.assertEqual(result["status"], "computed_from_paper_and_confirmed_closed_trades")

    def test_ignores_unrealized_entries(self):
        result = PerformanceAgent().summarize([
            {
                "status": "paper_filled",
                "execution_mode": "paper",
                "side": "buy",
                "realized_pnl_usd": None,
            }
        ])

        self.assertEqual(result["sample_size"], 0)
        self.assertIsNone(result["realized_pnl"])
        self.assertEqual(result["status"], "insufficient_closed_history")


if __name__ == "__main__":
    unittest.main()
