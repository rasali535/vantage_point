"""Read-only synchronization of the isolated Alpaca paper portfolio.

This module never submits, cancels, replaces, or modifies broker orders. It
persists broker observations only in Alpaca-specific MongoDB collections and
never touches the local MongoDB simulator or shared trading ledger.
"""
from __future__ import annotations

from datetime import datetime, timezone

from paper_trading.alpaca_execution import normalize_alpaca_symbol


ACCOUNT_FIELDS = (
    "status", "currency", "cash", "portfolio_value", "equity",
    "last_equity", "buying_power", "regt_buying_power",
    "daytrading_buying_power", "non_marginable_buying_power",
    "initial_margin", "maintenance_margin", "long_market_value",
    "short_market_value", "multiplier", "pattern_day_trader",
    "trading_blocked", "account_blocked", "trade_suspended_by_user",
    "crypto_status",
)
POSITION_FIELDS = (
    "asset_id", "symbol", "exchange", "asset_class", "avg_entry_price",
    "qty", "qty_available", "side", "market_value", "cost_basis",
    "unrealized_pl", "unrealized_plpc", "current_price", "lastday_price",
    "change_today",
)
ORDER_FIELDS = (
    "id", "client_order_id", "symbol", "asset_class", "qty", "filled_qty",
    "filled_avg_price", "side", "type", "time_in_force", "status",
    "submitted_at", "updated_at", "filled_at", "expired_at", "canceled_at",
    "failed_at", "replaced_at", "limit_price", "stop_price", "notional",
    "order_class", "extended_hours",
)


def _pick(source: dict, fields: tuple[str, ...]) -> dict:
    return {key: source.get(key) for key in fields if key in source}


def build_portfolio_snapshot(
    account: dict, positions: list, orders: list, *, synced_at: str | None = None
) -> dict:
    """Build a credential-free, JSON/Mongo-safe snapshot from Alpaca GET data."""
    if not isinstance(account, dict) or account.get("status") != "ACTIVE":
        raise ValueError("Alpaca paper account is not ACTIVE.")
    if account.get("currency") != "USD":
        raise ValueError("Alpaca paper account currency must be USD.")
    if account.get("crypto_status") != "ACTIVE":
        raise ValueError("Alpaca crypto trading is not ACTIVE.")
    if any(account.get(flag) is True for flag in (
        "trading_blocked", "account_blocked", "trade_suspended_by_user"
    )):
        raise ValueError("Alpaca paper account trading is blocked.")
    if not isinstance(positions, list) or not isinstance(orders, list):
        raise ValueError("Alpaca positions or orders response is invalid.")

    clean_positions = [
        _pick(item, POSITION_FIELDS)
        for item in positions if isinstance(item, dict) and item.get("symbol")
    ]
    clean_orders = [
        _pick(item, ORDER_FIELDS)
        for item in orders if isinstance(item, dict) and item.get("id")
    ]
    timestamp = synced_at or datetime.now(timezone.utc).isoformat()
    return {
        "_id": "current",
        "provider": "alpaca",
        "environment": "paper",
        "read_only_sync": True,
        "synced_at": timestamp,
        "account": _pick(account, ACCOUNT_FIELDS),
        "positions": clean_positions,
        "orders": clean_orders,
        "counts": {
            "positions": len(clean_positions),
            "orders_sampled": len(clean_orders),
            "open_orders": sum(1 for item in clean_orders if item.get("status") in {
                "new", "accepted", "pending_new", "partially_filled",
                "pending_cancel", "pending_replace",
            }),
        },
        "limitations": [
            "Orders are the most recent API sample, not a complete historical ledger.",
            "This snapshot is read-only and does not represent a strategy execution cycle.",
        ],
    }


async def sync_alpaca_paper_portfolio(db, client, *, synced_at: str | None = None) -> dict:
    """Fetch broker state and persist it in collections dedicated to Alpaca."""
    account = await client.get_account()
    positions = await client.get_positions()
    orders = await client.get_orders()
    snapshot = build_portfolio_snapshot(
        account, positions, orders, synced_at=synced_at
    )

    # These collections are intentionally isolated from paper_accounts,
    # trading_ledger, paper_autopilot_events and boardroom_history.
    await db.alpaca_paper_portfolio.replace_one(
        {"_id": "current"}, snapshot, upsert=True
    )
    for order in snapshot["orders"]:
        order_doc = {
            "_id": str(order["id"]),
            "provider": "alpaca",
            "environment": "paper",
            "observed_at": snapshot["synced_at"],
            "order": order,
        }
        await db.alpaca_paper_orders.replace_one(
            {"_id": order_doc["_id"]}, order_doc, upsert=True
        )
        prior_ledger = await db.alpaca_paper_ledger.find_one({"_id": order_doc["_id"]}) or {}
        ledger_fields = {
            "provider": "alpaca",
            "environment": "paper",
            "broker_order_id": str(order["id"]),
            "id": str(order["id"]),
            "idempotency_key": order.get("client_order_id"),
            "triggered_by": prior_ledger.get("triggered_by"),
            "pair": normalize_alpaca_symbol(order.get("symbol")),
            "symbol": order.get("symbol"),
            "side": str(order.get("side") or "").upper(),
            "quantity": order.get("qty"),
            "filled_quantity": order.get("filled_qty"),
            "fill_price": order.get("filled_avg_price"),
            "status": order.get("status"),
            "timestamp": order.get("filled_at") or order.get("submitted_at") or snapshot["synced_at"],
            "execution_mode": "paper",
            "exchange_confirmed": True,
            "exchange_order_submitted": True,
        }
        average_entry = prior_ledger.get("average_entry_price")
        if (
            str(order.get("side", "")).lower() == "sell"
            and average_entry
            and order.get("filled_avg_price")
            and order.get("filled_qty")
        ):
            from decimal import Decimal
            realized = (
                (Decimal(str(order["filled_avg_price"])) - Decimal(str(average_entry)))
                * Decimal(str(order["filled_qty"]))
            )
            ledger_fields["gross_realized_pnl_usd"] = str(realized)
        await db.alpaca_paper_ledger.update_one(
            {"_id": order_doc["_id"]}, {"$set": ledger_fields}, upsert=True
        )
    return snapshot
