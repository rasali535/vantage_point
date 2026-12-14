"""Read-only synchronization of the isolated Alpaca paper portfolio.

This module never submits, cancels, replaces, or modifies broker orders. It
persists broker observations only in Alpaca-specific MongoDB collections and
never touches the local MongoDB simulator or shared trading ledger.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from paper_trading.alpaca_execution import (
    ALLOWED_PAIRS, is_active_alpaca_order, normalize_alpaca_symbol,
)


ACCOUNT_FIELDS = (
    # Persist the broker account identity with every snapshot. This lets the
    # reconciler detect a paper-key/account switch instead of mixing histories.
    "id", "status", "currency", "cash", "portfolio_value", "equity",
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


def summarize_portfolio_history(history: dict | None) -> dict:
    """Extract broker-authoritative account equity, P&L and cash-flow totals."""
    history = history if isinstance(history, dict) else {}

    def last_decimal(key: str):
        values = history.get(key)
        if not isinstance(values, list) or not values:
            return None
        try:
            value = Decimal(str(values[-1]))
            return str(value) if value.is_finite() else None
        except (InvalidOperation, TypeError, ValueError):
            return None

    timestamps = history.get("timestamp")
    latest_timestamp = None
    if isinstance(timestamps, list) and timestamps:
        try:
            latest_timestamp = datetime.fromtimestamp(
                float(timestamps[-1]), tz=timezone.utc
            ).isoformat()
        except (TypeError, ValueError, OverflowError):
            latest_timestamp = None

    cashflow_by_type = {}
    cashflow = history.get("cashflow")
    if isinstance(cashflow, dict):
        for activity_type, values in cashflow.items():
            if not isinstance(values, list):
                continue
            total = Decimal("0")
            for value in values:
                try:
                    amount = Decimal(str(value or "0"))
                    if amount.is_finite():
                        total += amount
                except (InvalidOperation, TypeError, ValueError):
                    continue
            cashflow_by_type[str(activity_type)] = str(total.quantize(Decimal("0.00000001")))

    net_cashflow = sum(
        (Decimal(value) for value in cashflow_by_type.values()), Decimal("0")
    )
    return {
        "base_value": str(history.get("base_value")) if history.get("base_value") is not None else None,
        "latest_equity": last_decimal("equity"),
        "latest_profit_loss": last_decimal("profit_loss"),
        "latest_profit_loss_pct": last_decimal("profit_loss_pct"),
        "latest_timestamp": latest_timestamp,
        "timeframe": history.get("timeframe"),
        "history_points": len(history.get("equity") or []),
        "cashflow_by_type": cashflow_by_type,
        "net_cashflow_usd": str(net_cashflow.quantize(Decimal("0.00000001"))),
    }


def build_fill_position_reconciliation(
    positions: list, orders: list, activities: dict | None = None
) -> dict:
    """Reconcile broker positions using fills and credited-asset crypto fees."""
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
    gross_fills = {pair: Decimal("0") for pair in ALLOWED_PAIRS}
    fill_counts = {pair: 0 for pair in ALLOWED_PAIRS}
    discrepancies = [
        {"type": "unsupported_broker_position", "pair": pair}
        for pair in unsupported_positions
    ]
    activity_errors = (activities or {}).get("errors", {}) if activities is not None else {}
    fill_activities = (activities or {}).get("fills") if activities is not None else None
    crypto_fees = (activities or {}).get("crypto_fees", []) if activities is not None else []
    usd_fees = (activities or {}).get("fees", []) if activities is not None else []
    transfers = (activities or {}).get("transfers", []) if activities is not None else []
    miscellaneous = (activities or {}).get("miscellaneous", []) if activities is not None else []
    use_activity_fills = fill_activities is not None and "FILL" not in activity_errors
    if "FILL" in activity_errors:
        discrepancies.append({
            "type": "account_activity_fetch_failed",
            "activity_type": "FILL",
            "error_type": activity_errors["FILL"],
        })

    filled_trades = []
    if use_activity_fills:
        for activity in fill_activities:
            if not isinstance(activity, dict) or not activity.get("symbol"):
                continue
            pair = normalize_alpaca_symbol(activity.get("symbol"))
            try:
                quantity = abs(Decimal(str(activity.get("qty") or "0")))
                price = Decimal(str(activity.get("price")))
            except (InvalidOperation, TypeError, ValueError):
                discrepancies.append({"type": "invalid_fill_activity", "pair": pair})
                continue
            if not quantity.is_finite() or quantity <= 0:
                continue
            if pair not in net_fills:
                discrepancies.append({"type": "unsupported_filled_order", "pair": pair})
                continue
            side = str(activity.get("side") or "").lower()
            if side == "buy":
                net_fills[pair] += quantity
                gross_fills[pair] += quantity
            elif side == "sell":
                net_fills[pair] -= quantity
                gross_fills[pair] -= quantity
            else:
                discrepancies.append({"type": "unknown_filled_order_side", "pair": pair})
                continue
            fill_counts[pair] += 1
            filled_trades.append({
                "_normalized_pair": pair,
                "_filled_quantity": quantity,
                "_fill_price": price,
                "_fill_side": side,
                "_fill_timestamp": activity.get("transaction_time"),
                "_order_id": str(activity.get("order_id") or ""),
            })
        if orders and not fill_activities:
            discrepancies.append({"type": "missing_fill_activity_history"})
    else:
        # Backward-compatible fallback for unit tests and diagnostic callers.
        for order in orders:
            if not isinstance(order, dict) or not order.get("symbol"):
                continue
            pair = normalize_alpaca_symbol(order.get("symbol"))
            try:
                quantity = Decimal(str(order.get("filled_qty") or "0"))
            except (InvalidOperation, TypeError, ValueError):
                continue
            if not quantity.is_finite() or quantity <= 0:
                continue
            if pair not in net_fills:
                discrepancies.append({"type": "unsupported_filled_order", "pair": pair})
                continue
            side = str(order.get("side") or "").lower()
            if side == "buy":
                net_fills[pair] += quantity
                gross_fills[pair] += quantity
            elif side == "sell":
                net_fills[pair] -= quantity
                gross_fills[pair] -= quantity
            else:
                discrepancies.append({"type": "unknown_filled_order_side", "pair": pair})
                continue
            fill_counts[pair] += 1
            filled_trades.append({
                "_normalized_pair": pair,
                "_filled_quantity": quantity,
                "_fill_price": order.get("filled_avg_price"),
                "_fill_side": side,
                "_fill_timestamp": (
                    order.get("filled_at") or order.get("updated_at") or order.get("submitted_at")
                ),
                "_order_id": str(order.get("id") or ""),
            })

    crypto_fee_base_quantity = {pair: Decimal("0") for pair in ALLOWED_PAIRS}
    total_fees_usd = Decimal("0")
    fee_data_complete = activities is None or not filled_trades
    if activities is not None and filled_trades and (crypto_fees or usd_fees):
        fee_data_complete = not any(
            fee_type in activity_errors for fee_type in ("CFEE", "FEE")
        )
    for fee_type in ("CFEE", "FEE"):
        if fee_type in activity_errors:
            fee_data_complete = False
            discrepancies.append({
                "type": "account_activity_fetch_failed",
                "activity_type": fee_type,
                "error_type": activity_errors[fee_type],
            })
    for activity_type in ("TRANS", "MISC"):
        if activity_type in activity_errors:
            discrepancies.append({
                "type": "account_activity_fetch_failed",
                "activity_type": activity_type,
                "error_type": activity_errors[activity_type],
            })
    if activities is not None and filled_trades and not (crypto_fees or usd_fees):
        fee_data_complete = False
        discrepancies.append({"type": "missing_fee_activity_history"})

    for fee in crypto_fees:
        if not isinstance(fee, dict):
            fee_data_complete = False
            continue
        pair = normalize_alpaca_symbol(fee.get("symbol") or "")
        description = str(fee.get("description") or "").lower()
        try:
            fee_quantity = Decimal(str(fee.get("qty") or "0"))
        except (InvalidOperation, TypeError, ValueError):
            fee_data_complete = False
            discrepancies.append({"type": "invalid_crypto_fee_quantity", "pair": pair})
            continue
        if "non usd" in description or "non-usd" in description:
            if pair not in net_fills:
                fee_data_complete = False
                discrepancies.append({"type": "unsupported_base_asset_fee", "pair": pair})
                continue
            net_fills[pair] += fee_quantity
            crypto_fee_base_quantity[pair] += fee_quantity
            try:
                fee_price = Decimal(str(fee.get("price")))
                if fee_price <= 0:
                    raise InvalidOperation
                total_fees_usd += abs(fee_quantity) * fee_price
            except (InvalidOperation, TypeError, ValueError):
                fee_data_complete = False
                discrepancies.append({"type": "base_asset_fee_missing_price", "pair": pair})
        elif "usd" in description:
            try:
                fee_amount = abs(Decimal(str(fee.get("qty") or fee.get("net_amount") or "0")))
                total_fees_usd += fee_amount
            except (InvalidOperation, TypeError, ValueError):
                fee_data_complete = False
                discrepancies.append({"type": "invalid_usd_crypto_fee", "pair": pair})
        else:
            fee_data_complete = False
            discrepancies.append({"type": "unknown_crypto_fee_denomination", "pair": pair})

    for fee in usd_fees:
        if not isinstance(fee, dict):
            fee_data_complete = False
            continue
        try:
            # Negative net_amount is a fee; positive values are rebates.
            total_fees_usd -= Decimal(str(fee.get("net_amount") or "0"))
        except (InvalidOperation, TypeError, ValueError):
            fee_data_complete = False
            discrepancies.append({"type": "invalid_usd_fee_activity"})

    running = {
        pair: {"quantity": Decimal("0"), "average_cost": Decimal("0")}
        for pair in ALLOWED_PAIRS
    }
    realized_by_pair = {pair: Decimal("0") for pair in ALLOWED_PAIRS}
    pnl_complete = True
    filled_trades.sort(key=lambda item: str(item.get("_fill_timestamp") or ""))
    for fill in filled_trades:
        pair = fill["_normalized_pair"]
        side = fill["_fill_side"]
        quantity = fill["_filled_quantity"]
        timestamp = fill.get("_fill_timestamp")
        if not timestamp:
            discrepancies.append({"type": "filled_order_missing_timestamp", "pair": pair})
            pnl_complete = False
        try:
            price = Decimal(str(fill.get("_fill_price")))
            if not price.is_finite() or price <= 0:
                raise InvalidOperation
        except (InvalidOperation, TypeError, ValueError):
            discrepancies.append({
                "type": "filled_order_missing_average_price",
                "pair": pair,
                "order_id": fill.get("_order_id", ""),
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
        rows.append({
            "pair": pair,
            "broker_quantity": str(broker_qty) if broker_qty is not None else None,
            "gross_filled_quantity": str(gross_fills[pair]),
            "base_asset_fee_quantity": str(crypto_fee_base_quantity[pair]),
            "net_filled_quantity": str(net_qty),
            "quantity_difference": str(difference) if broker_qty is not None else None,
            "fill_count": fill_counts[pair],
            "broker_position_present": pair in broker_positions,
        })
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

    non_trade_cashflow_by_type = {}
    non_trade_asset_activities = []
    for activity in transfers + miscellaneous:
        if not isinstance(activity, dict):
            continue
        activity_type = str(activity.get("activity_type") or "OTHER").upper()
        # MISC is a broad Alpaca alias and can include CFEE/FEE records already
        # accounted for above. Do not double-count those fees as cash transfers.
        if activity_type in {"CFEE", "FEE"}:
            continue
        try:
            net_amount = Decimal(str(activity.get("net_amount") or "0"))
            non_trade_cashflow_by_type[activity_type] = (
                non_trade_cashflow_by_type.get(activity_type, Decimal("0")) + net_amount
            )
        except (InvalidOperation, TypeError, ValueError):
            discrepancies.append({"type": "invalid_non_trade_cashflow", "activity_type": activity_type})
        try:
            activity_quantity = Decimal(str(activity.get("qty") or "0"))
        except (InvalidOperation, TypeError, ValueError):
            activity_quantity = Decimal("0")
        if activity.get("symbol") and activity_quantity != 0:
            non_trade_asset_activities.append({
                "activity_type": activity_type,
                "symbol": str(activity.get("symbol")),
                "qty": str(activity_quantity),
                "description": str(activity.get("description") or ""),
            })
    if non_trade_asset_activities:
        discrepancies.append({
            "type": "non_trade_asset_activity_requires_review",
            "count": len(non_trade_asset_activities),
        })

    gross_realized = sum(realized_by_pair.values(), Decimal("0"))
    net_realized = gross_realized - total_fees_usd
    fee_activity_count = len(crypto_fees) + len(usd_fees)
    net_pnl_complete = pnl_complete and fee_data_complete
    return {
        "orders_examined": len(orders),
        "positions_examined": len(positions),
        "fill_activity_count": len(fill_activities or []) if use_activity_fills else 0,
        "crypto_fee_activity_count": len(crypto_fees),
        "usd_fee_activity_count": len(usd_fees),
        "fee_activity_count": fee_activity_count,
        "transfer_activity_count": len(transfers),
        "misc_activity_count": len(miscellaneous),
        "non_trade_cashflow_by_type": {
            key: str(value.quantize(Decimal("0.00000001")))
            for key, value in non_trade_cashflow_by_type.items()
        },
        "non_trade_cashflow_usd": str(
            sum(non_trade_cashflow_by_type.values(), Decimal("0")).quantize(Decimal("0.00000001"))
        ),
        "non_trade_asset_activities": non_trade_asset_activities,
        "crypto_fee_base_quantity_by_pair": {
            pair: str(value) for pair, value in crypto_fee_base_quantity.items()
        },
        "total_fees_usd": str(total_fees_usd.quantize(Decimal("0.00000001"))),
        "gross_realized_pnl_usd": str(gross_realized.quantize(Decimal("0.00000001"))),
        "gross_realized_pnl_by_pair": {
            pair: str(value.quantize(Decimal("0.00000001")))
            for pair, value in realized_by_pair.items()
        },
        "net_realized_pnl_usd": str(net_realized.quantize(Decimal("0.00000001"))),
        "gross_realized_pnl_complete": pnl_complete,
        "net_realized_pnl_complete": net_pnl_complete,
        "fee_data_complete": fee_data_complete,
        "items": rows,
        "discrepancies": discrepancies,
        "reconciled": not discrepancies and net_pnl_complete,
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
    """Fetch broker state, fills and fees; persist a complete audit snapshot."""
    prior_snapshot = await db.alpaca_paper_portfolio.find_one({"_id": "current"}) or {}
    prior_account_id = (prior_snapshot.get("account") or {}).get("id")
    account = await client.get_account()
    current_account_id = account.get("id")
    positions = await client.get_positions()
    orders = await client.get_orders()
    activities = {
        "fills": [], "crypto_fees": [], "fees": [],
        "transfers": [], "miscellaneous": [], "errors": {},
    }
    for activity_type, key in (
        ("FILL", "fills"), ("CFEE", "crypto_fees"), ("FEE", "fees"),
        ("TRANS", "transfers"), ("MISC", "miscellaneous"),
    ):
        try:
            activities[key] = await client.get_account_activities(activity_type)
        except Exception as exc:
            activities["errors"][activity_type] = type(exc).__name__

    # Cross-check fill-derived holdings omitted by the collection endpoint
    # through Alpaca's individual-position endpoint. This is read-only.
    position_lookup_results = {}
    if hasattr(client, "get_position"):
        preliminary = build_fill_position_reconciliation([], orders, activities)
        known_position_pairs = {
            normalize_alpaca_symbol(position.get("symbol"))
            for position in positions if isinstance(position, dict) and position.get("symbol")
        }
        for item in preliminary.get("items", []):
            pair = item.get("pair")
            if not pair or pair in known_position_pairs:
                continue
            try:
                net_quantity = Decimal(str(item.get("net_filled_quantity") or "0"))
            except (InvalidOperation, TypeError, ValueError):
                continue
            if abs(net_quantity) <= Decimal("0.00000001"):
                continue
            try:
                individual_position = await client.get_position(pair)
            except Exception as exc:
                position_lookup_results[pair] = {
                    "status": "error",
                    "error_type": type(exc).__name__,
                }
            else:
                if individual_position:
                    positions.append(individual_position)
                    known_position_pairs.add(pair)
                    position_lookup_results[pair] = {"status": "found"}
                else:
                    position_lookup_results[pair] = {"status": "confirmed_absent"}

    portfolio_history = None
    portfolio_history_error = None
    try:
        portfolio_history = await client.get_portfolio_history()
    except Exception as exc:
        portfolio_history_error = type(exc).__name__
    portfolio_history_summary = summarize_portfolio_history(portfolio_history)
    snapshot = build_portfolio_snapshot(
        account, positions, orders, synced_at=synced_at
    )
    snapshot["portfolio_history_summary"] = portfolio_history_summary

    # These collections are intentionally isolated from paper_accounts,
    # trading_ledger, paper_autopilot_events and boardroom_history.
    await db.alpaca_paper_portfolio.replace_one(
        {"_id": "current"}, snapshot, upsert=True
    )
    reconciliation = build_fill_position_reconciliation(positions, orders, activities)
    if position_lookup_results:
        reconciliation["individual_position_lookup"] = position_lookup_results
        for pair, result in position_lookup_results.items():
            if result.get("status") == "error":
                reconciliation["discrepancies"].append({
                    "type": "individual_position_lookup_failed",
                    "pair": pair,
                    "error_type": result.get("error_type"),
                })
                reconciliation["reconciled"] = False
    reconciliation["account_id"] = current_account_id
    if prior_account_id and current_account_id and str(prior_account_id) != str(current_account_id):
        reconciliation["discrepancies"].append({
            "type": "alpaca_account_identity_changed",
            "previous_account_id": str(prior_account_id),
            "current_account_id": str(current_account_id),
        })
        reconciliation["reconciled"] = False
    reconciliation["portfolio_history"] = portfolio_history_summary
    reconciliation["portfolio_history_error"] = portfolio_history_error
    if portfolio_history_error:
        reconciliation["discrepancies"].append({
            "type": "portfolio_history_fetch_failed",
            "error_type": portfolio_history_error,
        })
        reconciliation["reconciled"] = False
    else:
        try:
            broker_equity = Decimal(str(account.get("equity") or "0"))
            history_equity = Decimal(str(portfolio_history_summary.get("latest_equity")))
            equity_difference = broker_equity - history_equity
            reconciliation["current_vs_last_history_equity_change_usd"] = str(
                equity_difference.quantize(Decimal("0.00000001"))
            )
            history_timestamp_value = portfolio_history_summary.get("latest_timestamp")
            history_age_seconds = None
            history_is_stale = True
            if history_timestamp_value:
                history_timestamp = datetime.fromisoformat(history_timestamp_value)
                if history_timestamp.tzinfo is None:
                    history_timestamp = history_timestamp.replace(tzinfo=timezone.utc)
                history_age_seconds = max(
                    0.0, (datetime.now(timezone.utc) - history_timestamp).total_seconds()
                )
                history_is_stale = history_age_seconds > 36 * 60 * 60
            reconciliation["portfolio_history_stale"] = history_is_stale
            reconciliation["portfolio_history_age_seconds"] = history_age_seconds
            if history_is_stale:
                reconciliation["discrepancies"].append({
                    "type": "portfolio_history_stale",
                    "latest_timestamp": history_timestamp_value,
                    "age_seconds": history_age_seconds,
                    "current_vs_last_history_equity_change_usd": str(equity_difference),
                })
                reconciliation["reconciled"] = False
            elif abs(equity_difference) > Decimal("1.00"):
                reconciliation["discrepancies"].append({
                    "type": "portfolio_history_equity_mismatch",
                    "broker_equity": str(broker_equity),
                    "history_equity": str(history_equity),
                    "difference_usd": str(equity_difference),
                })
                reconciliation["reconciled"] = False

            if not history_is_stale:
                cashflow_errors = [
                    activity_type for activity_type in ("TRANS", "MISC")
                    if activity_type in activities["errors"]
                ]
                if cashflow_errors:
                    reconciliation["account_pnl_comparison_skipped"] = (
                        "cashflow_activity_fetch_incomplete"
                    )
                else:
                    # Compare fill-derived P&L with the fresh portfolio-history
                    # equity series. Alpaca's 1D base_value is a daily opening
                    # value, while the account endpoint's equity is checked
                    # separately against the latest history equity above.
                    external_cashflow = Decimal(str(
                        reconciliation.get("non_trade_cashflow_usd") or "0"
                    ))
                    history_total_pnl = history_equity - external_cashflow
                    fill_net_pnl = Decimal(str(reconciliation.get("net_realized_pnl_usd") or "0"))
                    pnl_difference = history_total_pnl - fill_net_pnl
                    reconciliation["portfolio_history_total_pnl_usd"] = str(
                        history_total_pnl.quantize(Decimal("0.00000001"))
                    )
                    reconciliation["portfolio_history_vs_fill_net_pnl_difference_usd"] = str(
                        pnl_difference.quantize(Decimal("0.00000001"))
                    )
                    # Preserve legacy fields for existing readers, but source
                    # them from the history-vs-fills comparison, not account equity.
                    reconciliation["account_total_pnl_vs_base_usd"] = (
                        reconciliation["portfolio_history_total_pnl_usd"]
                    )
                    reconciliation["account_vs_fill_net_pnl_difference_usd"] = (
                        reconciliation["portfolio_history_vs_fill_net_pnl_difference_usd"]
                    )
                    if abs(pnl_difference) > Decimal("1.00"):
                        reconciliation["discrepancies"].append({
                            "type": "portfolio_history_vs_fill_net_pnl_mismatch",
                            "portfolio_history_total_pnl_usd": str(history_total_pnl),
                            "fill_net_realized_pnl_usd": str(fill_net_pnl),
                            "difference_usd": str(pnl_difference),
                        })
                        reconciliation["reconciled"] = False
            else:
                # A stale history sample cannot be compared to current broker
                # equity. Keep the stale-history discrepancy, but don't create
                # a second P&L mismatch from the same stale sample.
                reconciliation["account_pnl_comparison_skipped"] = "portfolio_history_stale"
        except (InvalidOperation, TypeError, ValueError, OverflowError):
            reconciliation["discrepancies"].append({
                "type": "portfolio_history_equity_unavailable",
            })
            reconciliation["reconciled"] = False
    active_buy_pairs = {
        normalize_alpaca_symbol(order.get("symbol"))
        for order in orders
        if str(order.get("side") or "").lower() == "buy"
        and is_active_alpaca_order(order)
    }
    broker_position_pairs = {
        normalize_alpaca_symbol(position.get("symbol"))
        for position in positions if isinstance(position, dict) and position.get("symbol")
    }
    for pair in ALLOWED_PAIRS:
        control = await db.alpaca_paper_position_controls.find_one({"_id": pair})
        if control:
            present = pair in broker_position_pairs
            pair_fill = next(
                (item for item in reconciliation.get("items", [])
                 if item.get("pair") == pair),
                None,
            )
            flat_fill_history = False
            if pair_fill is not None:
                try:
                    net_fill_quantity = Decimal(str(
                        pair_fill.get("net_filled_quantity") or "0"
                    ))
                    flat_fill_history = abs(net_fill_quantity) <= Decimal("0.00000001")
                except (InvalidOperation, TypeError, ValueError):
                    flat_fill_history = False
            reconciliation_status = (
                "active" if present else
                "pending_entry" if pair in active_buy_pairs else
                "closed_no_position" if flat_fill_history else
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
                    "archived_at": (
                        snapshot["synced_at"]
                        if reconciliation_status == "closed_no_position"
                        else control.get("archived_at")
                    ),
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

    reconciliation["activity_fetch_errors"] = activities["errors"]
    reconciliation["_id"] = f"reconciliation:{snapshot['synced_at']}"
    reconciliation["created_at"] = snapshot["synced_at"]
    reconciliation["account_id"] = current_account_id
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
        "net_realized_pnl_usd": reconciliation["net_realized_pnl_usd"],
        "net_realized_pnl_complete": reconciliation["net_realized_pnl_complete"],
        "total_fees_usd": reconciliation["total_fees_usd"],
        "fee_data_complete": reconciliation["fee_data_complete"],
        "fill_activity_count": reconciliation["fill_activity_count"],
        "fee_activity_count": reconciliation["fee_activity_count"],
        "activity_fetch_errors": activities["errors"],
        "portfolio_history": portfolio_history_summary,
        "portfolio_history_error": portfolio_history_error,
        "current_vs_last_history_equity_change_usd": reconciliation.get(
            "current_vs_last_history_equity_change_usd"
        ),
        "portfolio_history_stale": reconciliation.get("portfolio_history_stale"),
        "account_total_pnl_vs_base_usd": reconciliation.get("account_total_pnl_vs_base_usd"),
        "account_vs_fill_net_pnl_difference_usd": reconciliation.get(
            "account_vs_fill_net_pnl_difference_usd"
        ),
        "portfolio_history_total_pnl_usd": reconciliation.get(
            "portfolio_history_total_pnl_usd"
        ),
        "portfolio_history_vs_fill_net_pnl_difference_usd": reconciliation.get(
            "portfolio_history_vs_fill_net_pnl_difference_usd"
        ),
        "account_pnl_comparison_skipped": reconciliation.get(
            "account_pnl_comparison_skipped"
        ),
        "account_id": current_account_id,
        "individual_position_lookup": reconciliation.get("individual_position_lookup", {}),
        "checked_at": snapshot["synced_at"],
    }
    await db.alpaca_paper_portfolio.update_one(
        {"_id": "current"},
        {"$set": {"reconciliation": snapshot["reconciliation"]}},
    )

    for activity_type, key in (
        ("FILL", "fills"), ("CFEE", "crypto_fees"), ("FEE", "fees"),
        ("TRANS", "transfers"), ("MISC", "miscellaneous"),
    ):
        for activity in activities[key]:
            actual_activity_type = str(
                activity.get("activity_type") or activity_type
            ).upper()
            # MISC is an alias that can include CFEE/FEE entries already stored
            # from their dedicated endpoints. Avoid overwriting those records.
            if activity_type == "MISC" and actual_activity_type in {"CFEE", "FEE"}:
                continue
            activity_id = activity.get("id")
            if not activity_id:
                continue
            activity_doc = {
                "_id": str(activity_id),
                "provider": "alpaca",
                "environment": "paper",
                "activity_type": activity_type,
                "observed_at": snapshot["synced_at"],
                "activity": activity,
            }
            await db.alpaca_paper_activities.replace_one(
                {"_id": activity_doc["_id"]}, activity_doc, upsert=True
            )

    if portfolio_history is not None:
        await db.alpaca_paper_portfolio_history.replace_one(
            {"_id": "current"},
            {
                "_id": "current",
                "provider": "alpaca",
                "environment": "paper",
                "observed_at": snapshot["synced_at"],
                "summary": portfolio_history_summary,
                "history": portfolio_history,
            },
            upsert=True,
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
            realized = (
                (Decimal(str(order["filled_avg_price"])) - Decimal(str(average_entry)))
                * Decimal(str(order["filled_qty"]))
            )
            ledger_fields["gross_realized_pnl_usd"] = str(realized)
        await db.alpaca_paper_ledger.update_one(
            {"_id": order_doc["_id"]}, {"$set": ledger_fields}, upsert=True
        )
    return snapshot
