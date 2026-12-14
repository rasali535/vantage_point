import unittest
from decimal import Decimal
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from paper_trading.alpaca_portfolio import (
    build_fill_position_reconciliation, build_portfolio_snapshot,
    sync_alpaca_paper_portfolio,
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

    def test_base_asset_crypto_fee_reconciles_gross_buy_to_net_broker_position(self):
        positions = [{"symbol": "BTC/USD", "qty": "0.9975", "side": "long"}]
        orders = [{
            "symbol": "BTC/USD", "side": "buy", "status": "filled",
            "filled_qty": "1", "filled_avg_price": "100",
        }]
        activities = {
            "fills": [{
                "symbol": "BTCUSD", "side": "buy", "qty": "1",
                "price": "100", "transaction_time": "2026-12-10T10:00:00Z",
            }],
            "crypto_fees": [{
                "symbol": "BTCUSD", "qty": "-0.0025", "price": "100",
                "description": "Coin Pair Transaction Fee (Non USD)",
            }],
            "fees": [],
            "errors": {},
        }

        report = build_fill_position_reconciliation(positions, orders, activities)

        btc = next(item for item in report["items"] if item["pair"] == "BTC/USD")
        self.assertEqual(btc["gross_filled_quantity"], "1")
        self.assertEqual(btc["base_asset_fee_quantity"], "-0.0025")
        self.assertEqual(btc["net_filled_quantity"], "0.9975")
        self.assertEqual(report["total_fees_usd"], "0.25000000")
        self.assertTrue(report["fee_data_complete"])
        self.assertTrue(report["reconciled"])

    def test_portfolio_history_summary_reports_latest_equity_pnl_and_cashflows(self):
        from paper_trading.alpaca_portfolio import summarize_portfolio_history

        summary = summarize_portfolio_history({
            "base_value": "100000",
            "equity": [100000, 97198.37],
            "profit_loss": [0, -2801.63],
            "profit_loss_pct": [0, -2.80163],
            "timestamp": [1796860800, 1796947200],
            "cashflow": {"CSD": [1000, 0], "CSW": [0, -700]},
            "timeframe": "1D",
        })

        self.assertEqual(summary["base_value"], "100000")
        self.assertEqual(summary["latest_equity"], "97198.37")
        self.assertEqual(summary["latest_profit_loss"], "-2801.63")
        self.assertEqual(summary["net_cashflow_usd"], "300.00000000")
        self.assertEqual(summary["cashflow_by_type"]["CSD"], "1000.00000000")
        self.assertEqual(summary["cashflow_by_type"]["CSW"], "-700.00000000")
        self.assertEqual(summary["history_points"], 2)

    def test_non_trade_activities_are_reported_without_double_counting_fees(self):
        activities = {
            "fills": [], "crypto_fees": [], "fees": [],
            "transfers": [{"activity_type": "CSD", "net_amount": "500"}],
            "miscellaneous": [
                {"activity_type": "CFEE", "net_amount": "0", "symbol": "BTCUSD", "qty": "-0.01"},
                {"activity_type": "JNL", "net_amount": "0", "symbol": "ETHUSD", "qty": "-0.02"},
            ],
            "errors": {},
        }
        report = build_fill_position_reconciliation([], [], activities)
        self.assertEqual(report["non_trade_cashflow_usd"], "500.00000000")
        self.assertEqual(len(report["non_trade_asset_activities"]), 1)
        self.assertEqual(
            report["non_trade_asset_activities"][0]["activity_type"], "JNL"
        )
        self.assertFalse(report["reconciled"])

    def test_missing_crypto_fee_activities_keep_reconciliation_blocked(self):
        orders = [{
            "symbol": "BTC/USD", "side": "buy", "status": "filled",
            "filled_qty": "1", "filled_avg_price": "100",
        }]
        activities = {
            "fills": [{
                "symbol": "BTCUSD", "side": "buy", "qty": "1",
                "price": "100", "transaction_time": "2026-12-10T10:00:00Z",
            }],
            "crypto_fees": [],
            "fees": [],
            "errors": {},
        }
        report = build_fill_position_reconciliation([], orders, activities)
        self.assertFalse(report["fee_data_complete"])
        self.assertFalse(report["net_realized_pnl_complete"])
        self.assertFalse(report["reconciled"])
        self.assertIn("missing_fee_activity_history", {
            item["type"] for item in report["discrepancies"]
        })

    def test_usd_crypto_fee_and_usd_fee_are_included_in_net_realized_pnl(self):
        positions = []
        orders = [
            {"symbol": "ETH/USD", "side": "buy", "status": "filled",
             "filled_qty": "1", "filled_avg_price": "100"},
            {"symbol": "ETH/USD", "side": "sell", "status": "filled",
             "filled_qty": "1", "filled_avg_price": "110"},
        ]
        activities = {
            "fills": [
                {"symbol": "ETHUSD", "side": "buy", "qty": "1", "price": "100",
                 "transaction_time": "2026-12-10T10:00:00Z"},
                {"symbol": "ETHUSD", "side": "sell", "qty": "1", "price": "110",
                 "transaction_time": "2026-12-10T11:00:00Z"},
            ],
            "crypto_fees": [{
                "symbol": "ETHUSD", "qty": "-0.275", "price": "110",
                "description": "Coin Pair Transaction Fee (USD)",
            }],
            "fees": [{"net_amount": "-0.10"}],
            "errors": {},
        }

        report = build_fill_position_reconciliation(positions, orders, activities)

        self.assertEqual(report["gross_realized_pnl_usd"], "10.00000000")
        self.assertEqual(report["total_fees_usd"], "0.37500000")
        self.assertEqual(report["net_realized_pnl_usd"], "9.62500000")
        self.assertTrue(report["net_realized_pnl_complete"])
        self.assertTrue(report["reconciled"])


if __name__ == "__main__":
    unittest.main()



class AlpacaPortfolioSyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_stale_portfolio_history_does_not_create_a_second_pnl_mismatch(self):
        def collection():
            return SimpleNamespace(
                replace_one=AsyncMock(),
                update_one=AsyncMock(),
                insert_one=AsyncMock(),
                find_one=AsyncMock(return_value=None),
            )

        db = SimpleNamespace(
            alpaca_paper_portfolio=collection(),
            alpaca_paper_reconciliation=collection(),
            alpaca_paper_position_controls=collection(),
            alpaca_paper_activities=collection(),
            alpaca_paper_portfolio_history=collection(),
            alpaca_paper_orders=collection(),
            alpaca_paper_ledger=collection(),
        )

        class FakeClient:
            async def get_account(self):
                return {
                    "status": "ACTIVE", "currency": "USD",
                    "cash": "900", "equity": "900",
                    "crypto_status": "ACTIVE",
                }

            async def get_positions(self):
                return []

            async def get_orders(self):
                return []

            async def get_account_activities(self, activity_type):
                return []

            async def get_portfolio_history(self):
                old_timestamp = datetime.now(timezone.utc).timestamp() - (48 * 60 * 60)
                return {
                    "base_value": "1000",
                    "equity": ["1000"],
                    "profit_loss": ["0"],
                    "profit_loss_pct": ["0"],
                    "timestamp": [old_timestamp],
                    "cashflow": {},
                }

        snapshot = await sync_alpaca_paper_portfolio(
            db, FakeClient(), synced_at=datetime.now(timezone.utc).isoformat()
        )

        reconciliation = snapshot["reconciliation"]
        self.assertFalse(reconciliation["reconciled"])
        self.assertTrue(reconciliation["portfolio_history_stale"])
        self.assertEqual(
            reconciliation["account_pnl_comparison_skipped"],
            "portfolio_history_stale",
        )
        self.assertNotIn("account_equity_vs_fill_net_pnl_mismatch", {
            item["type"] for item in reconciliation["discrepancies"]
        })

    async def test_fill_pnl_compares_to_history_equity_not_daily_account_cash(self):
        def collection():
            return SimpleNamespace(
                replace_one=AsyncMock(),
                update_one=AsyncMock(),
                insert_one=AsyncMock(),
                find_one=AsyncMock(return_value=None),
            )

        db = SimpleNamespace(
            alpaca_paper_portfolio=collection(),
            alpaca_paper_reconciliation=collection(),
            alpaca_paper_position_controls=collection(),
            alpaca_paper_activities=collection(),
            alpaca_paper_portfolio_history=collection(),
            alpaca_paper_orders=collection(),
            alpaca_paper_ledger=collection(),
        )

        class FakeClient:
            async def get_account(self):
                return {
                    "status": "ACTIVE", "currency": "USD",
                    "cash": "900", "equity": "900",
                    "crypto_status": "ACTIVE",
                }

            async def get_positions(self):
                return []

            async def get_orders(self):
                return []

            async def get_account_activities(self, activity_type):
                if activity_type == "MISC":
                    return [{
                        "activity_type": "JNLC",
                        "net_amount": "1000",
                        "currency": "USD",
                    }]
                return []

            async def get_portfolio_history(self):
                return {
                    "base_value": "1000",
                    "equity": ["1000"],
                    "profit_loss": ["0"],
                    "profit_loss_pct": ["0"],
                    "timestamp": [datetime.now(timezone.utc).timestamp()],
                    "cashflow": {},
                }

        snapshot = await sync_alpaca_paper_portfolio(
            db, FakeClient(), synced_at=datetime.now(timezone.utc).isoformat()
        )

        reconciliation = snapshot["reconciliation"]
        self.assertFalse(reconciliation["reconciled"])
        self.assertEqual(reconciliation["portfolio_history_total_pnl_usd"], "0E-8")
        self.assertEqual(
            reconciliation["portfolio_history_vs_fill_net_pnl_difference_usd"],
            "0E-8",
        )
        self.assertIn("portfolio_history_equity_mismatch", {
            item["type"] for item in reconciliation["discrepancies"]
        })
        self.assertNotIn("portfolio_history_vs_fill_net_pnl_mismatch", {
            item["type"] for item in reconciliation["discrepancies"]
        })

    async def test_flat_filled_history_archives_control_but_unmatched_fill_stays_orphaned(self):
        def collection(find_side_effect=None):
            return SimpleNamespace(
                replace_one=AsyncMock(),
                update_one=AsyncMock(),
                insert_one=AsyncMock(),
                find_one=AsyncMock(side_effect=find_side_effect) if find_side_effect else AsyncMock(return_value=None),
            )

        def find_control(query):
            return {"_id": query["_id"]} if query["_id"] in {"XRP/USD", "BTC/USD"} else None

        db = SimpleNamespace(
            alpaca_paper_portfolio=collection(),
            alpaca_paper_reconciliation=collection(),
            alpaca_paper_position_controls=collection(find_control),
            alpaca_paper_activities=collection(),
            alpaca_paper_portfolio_history=collection(),
            alpaca_paper_orders=collection(),
            alpaca_paper_ledger=collection(),
        )

        class FakeClient:
            async def get_account(self):
                return {
                    "status": "ACTIVE", "currency": "USD",
                    "cash": "1000", "equity": "1000",
                    "crypto_status": "ACTIVE",
                }

            async def get_positions(self):
                return []

            async def get_orders(self):
                return []

            async def get_account_activities(self, activity_type):
                if activity_type == "FILL":
                    return [
                        {
                            "symbol": "XRPUSD", "side": "buy", "qty": "10",
                            "price": "1", "transaction_time": "2026-12-10T10:00:00Z",
                        },
                        {
                            "symbol": "XRPUSD", "side": "sell", "qty": "10",
                            "price": "1", "transaction_time": "2026-12-10T11:00:00Z",
                        },
                        {
                            "symbol": "BTCUSD", "side": "buy", "qty": "0.1",
                            "price": "100", "transaction_time": "2026-12-10T12:00:00Z",
                        },
                    ]
                if activity_type == "MISC":
                    return [{
                        "activity_type": "JNLC", "net_amount": "1000",
                        "currency": "USD",
                    }]
                return []

            async def get_portfolio_history(self):
                return {
                    "base_value": "1000",
                    "equity": ["1000"],
                    "profit_loss": ["0"],
                    "profit_loss_pct": ["0"],
                    "timestamp": [datetime.now(timezone.utc).timestamp()],
                    "cashflow": {},
                }

        await sync_alpaca_paper_portfolio(
            db, FakeClient(), synced_at=datetime.now(timezone.utc).isoformat()
        )

        updates = {
            call.args[0]["_id"]: call.args[1]["$set"]
            for call in db.alpaca_paper_position_controls.update_one.await_args_list
        }
        self.assertEqual(updates["XRP/USD"]["reconciliation_status"], "closed_no_position")
        self.assertFalse(updates["XRP/USD"]["manual_review_required"])
        self.assertIn("archived_at", updates["XRP/USD"])
        self.assertEqual(updates["BTC/USD"]["reconciliation_status"], "orphaned")
        self.assertTrue(updates["BTC/USD"]["manual_review_required"])

    async def test_sync_uses_individual_position_lookup_when_list_omits_filled_pair(self):
        def collection(find_side_effect=None):
            return SimpleNamespace(
                replace_one=AsyncMock(),
                update_one=AsyncMock(),
                insert_one=AsyncMock(),
                find_one=AsyncMock(side_effect=find_side_effect) if find_side_effect else AsyncMock(return_value=None),
            )

        db = SimpleNamespace(
            alpaca_paper_portfolio=collection(),
            alpaca_paper_reconciliation=collection(),
            alpaca_paper_position_controls=collection(
                lambda query: {"_id": query["_id"]} if query["_id"] == "BTC/USD" else None
            ),
            alpaca_paper_activities=collection(),
            alpaca_paper_portfolio_history=collection(),
            alpaca_paper_orders=collection(),
            alpaca_paper_ledger=collection(),
        )

        class FakeClient:
            async def get_account(self):
                return {
                    "status": "ACTIVE", "currency": "USD",
                    "cash": "900", "equity": "1000",
                    "crypto_status": "ACTIVE",
                }

            async def get_positions(self):
                return []

            async def get_position(self, pair):
                self.looked_up_pair = pair
                return {"symbol": "BTC/USD", "qty": "0.1", "side": "long"}

            async def get_orders(self):
                return []

            async def get_account_activities(self, activity_type):
                if activity_type == "FILL":
                    return [{
                        "symbol": "BTCUSD", "side": "buy", "qty": "0.1",
                        "price": "100", "transaction_time": "2026-12-14T13:00:00Z",
                        "order_id": "btc-buy-1",
                    }]
                if activity_type == "CFEE":
                    return [{
                        "description": "Coin Pair Transaction Fee (USD)",
                        "net_amount": "0",
                    }]
                if activity_type == "MISC":
                    return [{
                        "activity_type": "JNLC", "net_amount": "1000",
                        "currency": "USD",
                    }]
                return []

            async def get_portfolio_history(self):
                return {
                    "base_value": "1000",
                    "equity": ["1000"],
                    "profit_loss": ["0"],
                    "profit_loss_pct": ["0"],
                    "timestamp": [datetime.now(timezone.utc).timestamp()],
                    "cashflow": {},
                }

        client = FakeClient()
        snapshot = await sync_alpaca_paper_portfolio(
            db, client, synced_at=datetime.now(timezone.utc).isoformat()
        )

        self.assertEqual(client.looked_up_pair, "BTC/USD")
        self.assertEqual(snapshot["counts"]["positions"], 1)
        self.assertEqual(
            snapshot["reconciliation"]["individual_position_lookup"]["BTC/USD"]["status"],
            "found",
        )
        self.assertNotIn("filled_order_quantity_mismatch", {
            item["type"] for item in snapshot["reconciliation"]["discrepancies"]
        })

    async def test_sync_uses_module_decimal_without_local_scope_error(self):
        def collection():
            return SimpleNamespace(
                replace_one=AsyncMock(),
                update_one=AsyncMock(),
                insert_one=AsyncMock(),
                find_one=AsyncMock(return_value=None),
            )

        db = SimpleNamespace(
            alpaca_paper_portfolio=collection(),
            alpaca_paper_reconciliation=collection(),
            alpaca_paper_position_controls=collection(),
            alpaca_paper_activities=collection(),
            alpaca_paper_portfolio_history=collection(),
            alpaca_paper_orders=collection(),
            alpaca_paper_ledger=collection(),
        )

        class FakeClient:
            async def get_account(self):
                return {
                    "status": "ACTIVE", "currency": "USD",
                    "cash": "1000", "equity": "1000",
                    "crypto_status": "ACTIVE",
                }

            async def get_positions(self):
                return []

            async def get_orders(self):
                return []

            async def get_account_activities(self, activity_type):
                if activity_type == "MISC":
                    return [{
                        "activity_type": "JNLC",
                        "net_amount": "1000",
                        "currency": "USD",
                    }]
                return []

            async def get_portfolio_history(self):
                return {
                    "base_value": "1000",
                    "equity": ["1000"],
                    "profit_loss": ["0"],
                    "profit_loss_pct": ["0"],
                    "timestamp": [datetime.now(timezone.utc).timestamp()],
                    "cashflow": {},
                }

        snapshot = await sync_alpaca_paper_portfolio(
            db, FakeClient(), synced_at=datetime.now(timezone.utc).isoformat()
        )

        self.assertEqual(snapshot["account"]["equity"], "1000")
        self.assertTrue(snapshot["reconciliation"]["reconciled"])
        db.alpaca_paper_reconciliation.insert_one.assert_awaited_once()
        db.alpaca_paper_portfolio_history.replace_one.assert_awaited_once()
