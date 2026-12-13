"""Read-only synchronization of the isolated Alpaca paper portfolio.

This module never submits, cancels, replaces, or modifies broker orders. It
persists broker observations only in Alpaca-specific MongoDB collections and
never touches the local MongoDB simulator or shared trading ledger.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from paper_trading.alpaca_execution import ALLOWED_PAIRS, normalize_alpaca_symbol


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


def build_fill_position_reconciliation(positions: list, orders: list) -> dict:
    """Compare signed cumulative filled quantities with Alpaca's actual positions."""
    broker_positions = {}
    unsupported_positions = []
    for position in positions:
        if not isinstance(position, dict) or not position.get("symbol"):
            continue
        pair = normalize_alpaca_symbol(position.get("symbol"))
        if pair not in ALLOWED_PAIRS:
            unsupported_positions.append(pair)
        try:
            quantity = Decimal(str(position.get("qty") or "0"))
        except (InvalidOperation, TypeError, ValueError):
            quantity = None
        if quantity is not None and str(position.get("side", "")).lower() == "short":
            quantity = -abs(quantity)
        broker_positions[pair] = quantity

    net_fills = {pair: Decimal("0") for pair in ALLOWED_PAIRS}
    filled_order_counts = {pair: 0 for pair in ALLOWED_PAIRS}
    filled_orders = []
    discrepancies = [
        {"type": "unsupported_broker_position", "pair": pair}
        for pair in unsupported_positions
    ]
    for order in orders:
        if not isinstance(order, dict) or not order.get("symbol"):
            continue
        pair = normalize_alpaca_symbol(order.get("symbol"))
        try:
            filled = Decimal(str(order.get("filled_qty") or "0"))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if not filled.is_finite() or filled <= 0:
            continue
        if pair not in net_fills:
            discrepancies.append({"type": "unsupported_filled_order", "pair": pair})
            continue
        side = str(order.get("side") or "").lower()
        if side == "buy":
            net_fills[pair] += filled
        elif side == "sell":
            net_fills[pair] -= filled
        else:
            discrepancies.append({"type": "unknown_filled_order_side", "pair": pair})
            continue
        filled_order_counts[pair] += 1
        filled_orders.append({**order, "_normalized_pair": pair, "_filled_quantity": filled})

    # Independently calculate gross realized P&L using broker order fill prices
    # and weighted-average long cost. Fees are deliberately excluded.
    running = {
        pair: {"quantity": Decimal("0"), "average_cost": Decimal("0")}
        for pair in ALLOWED_PAIRS
    }
    realized_by_pair = {pair: Decimal("0") for pair in ALLOWED_PAIRS}
    pnl_complete = True
    filled_orders.sort(key=lambda item: str(
        item.get("filled_at") or item.get("updated_at") or item.get("submitted_at") or ""
    ))
    for order in filled_orders:
        pair = order["_normalized_pair"]
        side = str(order.get("side") or "").lower()
        quantity = order["_filled_quantity"]
        timestamp = order.get("filled_at") or order.get("updated_at") or order.get("submitted_at")
        if not timestamp:
            discrepancies.append({"type": "filled_order_missing_timestamp", "pair": pair})
            pnl_complete = False
        try:
            price = Decimal(str(order.get("filled_avg_price")))
            if not price.is_finite() or price <= 0:
                raise InvalidOperation
        except (InvalidOperation, TypeError, ValueError):
            discrepancies.append({
                "type": "filled_order_missing_average_price",
                "pair": pair,
                "order_id": str(order.get("id") or ""),
            })
            pnl_complete = False
            continue
        state = running[pair]
        if side == "buy":
            total_cost = state["quantity"] * state["average_cost"] + quantity * price
            state["quantity"] += quantity
            state["average_cost"] = total_cost / state["quantity"]
        elif side == "sell":
            if quantity > state["quantity"] + Decimal("0.00000001"):
                discrepancies.append({
                    "type": "sell_fill_exceeds_prior_buy_fills",
                    "pair": pair,
                    "sell_quantity": str(quantity),
                    "prior_buy_quantity": str(state["quantity"]),
                })
                pnl_complete = False
            matched = min(quantity, state["quantity"])
            realized_by_pair[pair] += (price - state["average_cost"]) * matched
            state["quantity"] = max(Decimal("0"), state["quantity"] - quantity)
            if state["quantity"] == 0:
                state["average_cost"] = Decimal("0")

    rows = []
    tolerance = Decimal("0.00000001")
    for pair in sorted(ALLOWED_PAIRS):
        broker_qty = broker_positions.get(pair, Decimal("0"))
        net_qty = net_fills[pair]
        difference = net_qty - broker_qty
        row = {
            "pair": pair,
            "broker_quantity": str(broker_qty) if broker_qty is not None else None,
            "net_filled_quantity": str(net_qty),
            "quantity_difference": str(difference) if broker_qty is not None else None,
            "filled_order_count": filled_order_counts[pair],
            "broker_position_present": pair in broker_positions,
        }
        rows.append(row)
        if broker_qty is None:
            discrepancies.append({"type": "invalid_broker_position_quantity", "pair": pair})
        elif abs(difference) > tolerance:
            discrepancies.append({
                "type": "filled_order_quantity_mismatch",
                "pair": pair,
                "broker_quantity": str(broker_qty),
                "net_filled_quantity": str(net_qty),
                "quantity_difference": str(difference),
            })
    return {
        "orders_examined": len(orders),
        "positions_examined": len(positions),
        "items": rows,
        "gross_realized_pnl_usd": str(sum(realized_by_pair.values(), Decimal("0"))),
        "gross_realized_pnl_by_pair": {
            pair: str(value) for pair, value in realized_by_pair.items()
        },
        "gross_realized_pnl_complete": pnl_complete,
        "discrepancies": discrepancies,
        "reconciled": not discrepancies and pnl_complete,
    }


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
            "Order history is fetched in 500-order pages and fails closed beyond the 10,000-order pagination safety limit.",
            "Filled quantities and average prices are order-level aggregates, not individual execution activity rows.",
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
    reconciliation = build_fill_position_reconciliation(positions, orders)
    active_statuses = {
        "new", "accepted", "pending_new", "partially_filled",
        "pending_cancel", "pending_replace",
    }
    active_buy_pairs = {
        normalize_alpaca_symbol(order.get("symbol"))
        for order in orders
        if str(order.get("side") or "").lower() == "buy"
        and order.get("status") in active_statuses
    }
    broker_position_pairs = {
        normalize_alpaca_symbol(position.get("symbol"))
        for position in positions if isinstance(position, dict) and position.get("symbol")
    }
    for pair in ALLOWED_PAIRS:
        control = await db.alpaca_paper_position_controls.find_one({"_id": pair})
        if control:
            present = pair in broker_position_pairs
            reconciliation_status = (
                "active" if present else
                "pending_entry" if pair in active_buy_pairs else
                "orphaned"
            )
            await db.alpaca_paper_position_controls.update_one(
                {"_id": pair},
                {"$set": {
                    "broker_position_present": present,
                    "broker_quantity": next(
                        (str(position.get("qty")) for position in positions
                         if normalize_alpaca_symbol(position.get("symbol")) == pair),
                        "0",
                    ),
                    "reconciliation_status": reconciliation_status,
                    "reconciled_at": snapshot["synced_at"],
                    "manual_review_required": reconciliation_status == "orphaned",
                }},
            )
            if reconciliation_status == "orphaned":
                reconciliation["discrepancies"].append({
                    "type": "orphaned_protection_control",
                    "pair": pair,
                })
                reconciliation["reconciled"] = False
        elif pair in broker_position_pairs:
            reconciliation["discrepancies"].append({
                "type": "missing_protection_control",
                "pair": pair,
            })
            reconciliation["reconciled"] = False

    for pair in broker_position_pairs:
        if pair not in ALLOWED_PAIRS:
            reconciliation["discrepancies"].append({
                "type": "unsupported_broker_position",
                "pair": pair,
            })
            reconciliation["reconciled"] = False

    reconciliation["_id"] = f"reconciliation:{snapshot['synced_at']}"
    reconciliation["created_at"] = snapshot["synced_at"]
    reconciliation["provider"] = "alpaca"
    reconciliation["environment"] = "paper"
    reconciliation["broker_equity"] = snapshot["account"].get("equity")
    reconciliation["broker_cash"] = snapshot["account"].get("cash")
    await db.alpaca_paper_reconciliation.insert_one(reconciliation)
    snapshot["reconciliation"] = {
        "reconciled": reconciliation["reconciled"],
        "orders_examined": reconciliation["orders_examined"],
        "positions_examined": reconciliation["positions_examined"],
        "discrepancy_count": len(reconciliation["discrepancies"]),
        "discrepancies": reconciliation["discrepancies"],
        "gross_realized_pnl_usd": reconciliation["gross_realized_pnl_usd"],
        "gross_realized_pnl_complete": reconciliation["gross_realized_pnl_complete"],
        "gross_realized_pnl_by_pair": reconciliation["gross_realized_pnl_by_pair"],
        "checked_at": snapshot["synced_at"],
    }
    await db.alpaca_paper_portfolio.update_one(
        {"_id": "current"},
        {"$set": {"reconciliation": snapshot["reconciliation"]}},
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
