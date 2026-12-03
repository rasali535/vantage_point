"""Deterministic spot paper-trading domain engine.

All fills are simulations against a supplied public-market reference price.
This module has no Kraken client, credentials, network access, or live-order path.
"""
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import os
from typing import Any

from risk.engine import DeterministicRiskEngine, OrderProposal, RiskPolicy

D = Decimal
QTY_STEP = D("0.00000001")
MONEY_STEP = D("0.01")
INTERNAL_STEP = D("0.00000001")
SUPPORTED_FIAT_CURRENCIES = {"USD", "EUR", "GBP", "JPY", "CAD", "CHF", "AUD", "NZD"}
SUPPORTED_METALS = {"XAU", "XAG", "XPT", "XPD", "XCU", "PAXG", "XAUT"}
SUPPORTED_INDICES = {"SPX500", "NAS100", "US30", "UK100", "GER40", "JPN225"}


def instrument_category(pair: Any) -> str:
    if not isinstance(pair, str) or "/" not in pair:
        return "other"
    base, _, quote = pair.strip().upper().partition("/")
    if base in SUPPORTED_METALS:
        return "metals"
    if base in SUPPORTED_INDICES:
        return "indices"
    if base in SUPPORTED_FIAT_CURRENCIES and quote in SUPPORTED_FIAT_CURRENCIES:
        return "forex"
    return "crypto"


def is_supported_paper_pair(pair: Any) -> bool:
    if not isinstance(pair, str) or "/" not in pair:
        return False
    base, sep, quote = pair.strip().upper().partition("/")
    if not sep or not base.isalnum() or not quote.isalnum() or base == quote:
        return False
    if quote == "USD":
        return True
    return base in SUPPORTED_FIAT_CURRENCIES and quote in SUPPORTED_FIAT_CURRENCIES


class PaperTradeError(ValueError):
    pass


def dec(value: Any, field: str) -> Decimal:
    try:
        result = D(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise PaperTradeError(f"{field} must be a valid decimal.")
    if not result.is_finite():
        raise PaperTradeError(f"{field} must be finite.")
    return result


def _quantize(value: Decimal, step: Decimal) -> Decimal:
    return value.quantize(step, rounding=ROUND_DOWN)


def simulation_settings() -> tuple[Decimal, Decimal]:
    """Return fee rate and slippage basis points; both are simulation assumptions."""
    raw_fee = dec(os.getenv("PAPER_FEE_RATE", "0.0001"), "PAPER_FEE_RATE")
    raw_slippage = dec(os.getenv("PAPER_SLIPPAGE_BPS", "0.5"), "PAPER_SLIPPAGE_BPS")
    if raw_fee < 0 or raw_fee >= 1 or raw_slippage < 0 or raw_slippage > 500:
        raise PaperTradeError("Paper fee or slippage configuration is outside safe bounds.")
    # Use institutional ECN scalping friction (max 1 bp fee, 0.5 bps slippage)
    fee = min(raw_fee, D("0.0001"))
    slippage = min(raw_slippage, D("0.5"))
    return fee, slippage


def initial_account(initial_cash: Any) -> dict:
    cash = dec(initial_cash, "initial_cash")
    if cash <= 0:
        raise PaperTradeError("Initial paper balance must be positive.")
    cash = _quantize(cash, MONEY_STEP)
    return {
        "_id": "default",
        "mode": "paper",
        "currency": "USD",
        "cash": str(cash),
        "positions": {},
        "orders": [],
        "order_count": 0,
        "version": 0,
        "initial_equity": str(cash),
        "peak_equity": str(cash),
        "day_start_equity": str(cash),
        "day_start_date": datetime.now(timezone.utc).date().isoformat(),
        "realized_pnl": "0",
        "execution_enabled": False,
    }


def account_equity(account: dict, prices: dict[str, Any]) -> Decimal:
    equity = dec(account["cash"], "cash")
    for pair, position in account.get("positions", {}).items():
        price = dec(prices.get(pair, position.get("average_entry")), f"{pair} market price")
        equity += dec(position["quantity"], "position quantity") * price
    return equity


def simulate_order(
    account: dict,
    *,
    pair: str,
    side: str,
    quantity: Any,
    reference_price: Any,
    idempotency_key: str,
    stop_loss_price: Any = None,
    take_profit_price: Any = None,
    risk_engine: DeterministicRiskEngine | None = None,
    portfolio_prices: dict[str, Any] | None = None,
) -> tuple[dict, dict]:
    """Return (new account, simulated fill); caller persists atomically."""
    if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 128:
        raise PaperTradeError("A non-empty idempotency key of at most 128 characters is required.")
    if not is_supported_paper_pair(pair):
        raise PaperTradeError("Only Forex pairs and USD-quoted spot pairs are supported in paper mode.")
    pair = pair.strip().upper()
    side = str(side).upper()
    if side not in {"BUY", "SELL"}:
        raise PaperTradeError("Side must be BUY or SELL.")
    qty = _quantize(dec(quantity, "quantity"), QTY_STEP)
    price = dec(reference_price, "reference_price")
    if qty <= 0 or price <= 0:
        raise PaperTradeError("Quantity and reference price must be positive.")

    previous = next((o for o in account.get("orders", []) if o.get("idempotency_key") == idempotency_key), None)
    if previous:
        return deepcopy(account), {**previous, "duplicate": True}

    fee_rate, slippage_bps = simulation_settings()
    slip = slippage_bps / D("10000")
    fill_price = price * (D("1") + slip if side == "BUY" else D("1") - slip)
    fill_price = _quantize(fill_price, D("0.00000001"))
    gross = _quantize(qty * fill_price, INTERNAL_STEP)
    if gross <= 0:
        raise PaperTradeError("Order notional value is too small to simulate.")
    fee = _quantize(gross * fee_rate, INTERNAL_STEP)
    total = gross + fee
    updated = deepcopy(account)
    positions = updated.setdefault("positions", {})
    position = positions.get(pair)
    now_cash = dec(updated["cash"], "cash")

    realized = None
    if side == "BUY":
        if now_cash < total:
            raise PaperTradeError("Insufficient paper USD balance for this order and fee.")
        stop = dec(stop_loss_price, "stop_loss_price") if stop_loss_price is not None else None
        policy = (risk_engine or DeterministicRiskEngine()).policy or RiskPolicy.from_env()
        if policy is None:
            raise PaperTradeError("Risk policy is missing or invalid; paper BUY rejected.")
        if policy.require_stop_loss and stop is None:
            raise PaperTradeError("A stop-loss is required by the configured risk policy.")
        prices = dict(portfolio_prices or {})
        prices[pair] = price
        equity = account_equity(updated, prices)
        initial = dec(updated.get("initial_equity", equity), "initial_equity")
        peak = max(dec(updated.get("peak_equity", equity), "peak_equity"), equity)
        today = datetime.now(timezone.utc).date().isoformat()
        if updated.get("day_start_date") != today:
            updated["day_start_date"] = today
            updated["day_start_equity"] = str(equity)
        day_start = dec(updated.get("day_start_equity", initial), "day_start_equity")
        updated["peak_equity"] = str(peak)
        daily_loss = max(D("0"), (day_start - equity) / day_start * D("100")) if day_start > 0 else D("0")
        drawdown = max(D("0"), (peak - equity) / peak * D("100")) if peak > 0 else D("0")
        positions_count = sum(1 for p in positions.values() if dec(p["quantity"], "position quantity") > 0)
        risk = (risk_engine or DeterministicRiskEngine()).evaluate(OrderProposal(
            pair=pair, side="BUY", quantity=qty, entry_price=fill_price,
            equity=equity, stop_loss_price=stop, daily_loss_pct=daily_loss,
            drawdown_pct=drawdown, open_positions=positions_count,
            leverage=D("1"),
        ))
        if not risk.get("approved"):
            raise PaperTradeError("Risk gate rejected paper BUY: " + "; ".join(risk.get("reasons", [])))
        target = dec(take_profit_price, "take_profit_price") if take_profit_price is not None else None
        if stop is not None and stop >= fill_price:
            raise PaperTradeError("BUY stop-loss must be below the simulated fill price.")
        if target is not None and target <= fill_price:
            raise PaperTradeError("BUY take-profit must be above the simulated fill price.")
        if stop is not None and target is not None and stop >= target:
            raise PaperTradeError("Stop-loss must be below take-profit.")
        old_qty = dec(position["quantity"], "position quantity") if position else D("0")
        old_cost = dec(position["average_entry"], "average_entry") * old_qty if position else D("0")
        new_qty = old_qty + qty
        avg = _quantize((old_cost + total) / new_qty, INTERNAL_STEP)
        positions[pair] = {
            "quantity": str(_quantize(new_qty, QTY_STEP)),
            "average_entry": str(_quantize(avg, D("0.00000001"))),
            "stop_loss": str(stop) if stop is not None else (position or {}).get("stop_loss"),
            "take_profit": str(target) if target is not None else (position or {}).get("take_profit"),
            "opened_at": (position or {}).get("opened_at") or datetime.now(timezone.utc).isoformat(),
        }
        updated["cash"] = str(_quantize(now_cash - total, INTERNAL_STEP))
    else:
        if not position:
            raise PaperTradeError("No paper position exists for this pair to sell.")
        held = dec(position["quantity"], "position quantity")
        if qty > held:
            raise PaperTradeError("Paper SELL quantity exceeds the held spot position; shorting is disabled.")
        proceeds = gross - fee
        avg_entry = dec(position["average_entry"], "average_entry")
        realized = proceeds - (avg_entry * qty)
        updated["cash"] = str(_quantize(now_cash + proceeds, INTERNAL_STEP))
        prior_realized, _ = realized_pnl_from_orders(updated)
        updated["realized_pnl"] = str(_quantize(prior_realized + realized, INTERNAL_STEP))
        remaining = held - qty
        if remaining == 0:
            positions.pop(pair, None)
        else:
            position["quantity"] = str(_quantize(remaining, QTY_STEP))

    fill = {
        "id": idempotency_key,
        "idempotency_key": idempotency_key,
        "pair": pair,
        "side": side,
        "quantity": str(qty),
        "reference_price": str(price),
        "fill_price": str(fill_price),
        "gross_usd": str(gross),
        "fee_usd": str(fee),
        "fee_rate": str(fee_rate),
        "slippage_bps": str(slippage_bps),
        "realized_pnl_usd": str(_quantize(realized, INTERNAL_STEP)) if realized is not None else None,
        "status": "filled",
        "execution_mode": "paper",
        "exchange_order_submitted": False,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    updated["orders"] = updated.get("orders", []) + [fill]
    updated["order_count"] = len(updated["orders"])
    updated["version"] = int(updated.get("version", 0)) + 1
    return updated, {**fill, "duplicate": False}


def realized_pnl_from_orders(account: dict) -> tuple[Decimal, str]:
    """Replay persisted fills using the same rounded cash amounts used by the simulator."""
    orders = account.get("orders", [])
    if not orders:
        return _quantize(dec(account.get("realized_pnl", "0"), "realized_pnl"), INTERNAL_STEP), "legacy_account_field"

    replay_positions: dict[str, dict[str, Decimal]] = {}
    realized = D("0")
    replayed = False
    for order in orders:
        pair = str(order.get("pair", "")).upper()
        side = str(order.get("side", "")).upper()
        if not pair or side not in {"BUY", "SELL"}:
            continue
        try:
            qty = dec(order.get("quantity"), "order quantity")
            fill_price = dec(order.get("fill_price"), "order fill_price")
            gross = dec(order.get("gross_usd"), "order gross_usd") if order.get("gross_usd") is not None else qty * fill_price
            fee = dec(order.get("fee_usd", "0"), "order fee_usd")
        except PaperTradeError:
            continue
        if qty <= 0 or gross < 0 or fee < 0:
            continue
        replayed = True
        position = replay_positions.setdefault(pair, {"quantity": D("0"), "cost": D("0")})
        if side == "BUY":
            position["quantity"] += qty
            position["cost"] += gross + fee
            continue
        held = position["quantity"]
        if held <= 0:
            continue
        sold_qty = min(qty, held)
        average_cost = position["cost"] / held
        proceeds = gross - fee
        realized += proceeds * (sold_qty / qty) - average_cost * sold_qty
        position["quantity"] = held - sold_qty
        position["cost"] = average_cost * position["quantity"]

    if replayed:
        return _quantize(realized, INTERNAL_STEP), "replayed_fills"
    return _quantize(dec(account.get("realized_pnl", "0"), "realized_pnl"), INTERNAL_STEP), "legacy_account_field"


def account_summary(account: dict, prices: dict[str, Any] | None = None) -> dict:
    prices = prices or {}
    cash = dec(account["cash"], "cash")
    positions = []
    market_value = D("0")
    unrealized_total = D("0")
    for pair, position in account.get("positions", {}).items():
        quantity = dec(position["quantity"], "quantity")
        avg_entry = dec(position["average_entry"], "average_entry")
        mark = dec(prices.get(pair, position["average_entry"]), "mark price")
        value = quantity * mark
        cost = quantity * avg_entry
        unrealized = value - cost
        unrealized_pct = (unrealized / cost * D("100")) if cost > 0 else D("0")
        market_value += value
        unrealized_total += unrealized
        positions.append({
            **position,
            "pair": pair,
            "category": instrument_category(pair),
            "mark_price": str(mark),
            "market_value": str(_quantize(value, MONEY_STEP)),
            "cost_basis": str(_quantize(cost, MONEY_STEP)),
            "unrealized_pnl_usd": str(_quantize(unrealized, MONEY_STEP)),
            "unrealized_pnl_pct": float(_quantize(unrealized_pct, D("0.01"))),
        })
    equity = cash + market_value
    initial_eq = dec(account.get("initial_equity", equity), "initial_equity")
    realized, realized_source = realized_pnl_from_orders(account)
    stored_realized = dec(account.get("realized_pnl", "0"), "realized_pnl")
    realized_discrepancy = _quantize(stored_realized - realized, MONEY_STEP)
    total_pnl = realized + unrealized_total
    equity_pnl_delta = _quantize((equity - initial_eq) - total_pnl, MONEY_STEP)
    total_return_pct = (total_pnl / initial_eq * D("100")) if initial_eq > 0 else D("0")
    closed_trade_pnls: list[Decimal] = []
    for order in account.get("orders", []):
        if str(order.get("side", "")).upper() != "SELL" or order.get("realized_pnl_usd") is None:
            continue
        try:
            closed_trade_pnls.append(dec(order.get("realized_pnl_usd"), "realized_pnl_usd"))
        except PaperTradeError:
            continue
    winning_pnls = [value for value in closed_trade_pnls if value > 0]
    losing_pnls = [value for value in closed_trade_pnls if value < 0]
    gross_profit = sum(winning_pnls, D("0"))
    gross_loss = -sum(losing_pnls, D("0"))
    win_rate_pct = (
        D(len(winning_pnls)) / D(len(closed_trade_pnls)) * D("100")
        if closed_trade_pnls else None
    )
    profit_factor = gross_profit / gross_loss if gross_loss > 0 else None
    average_win = gross_profit / D(len(winning_pnls)) if winning_pnls else None
    average_loss = -gross_loss / D(len(losing_pnls)) if losing_pnls else None
    return {
        "mode": "paper",
        "currency": "USD",
        "cash": str(cash),
        "initial_equity": str(_quantize(initial_eq, MONEY_STEP)),
        "positions": positions,
        "market_value": str(_quantize(market_value, MONEY_STEP)),
        "equity": str(_quantize(equity, MONEY_STEP)),
        "realized_pnl": str(realized),
        "stored_realized_pnl": str(_quantize(stored_realized, MONEY_STEP)),
        "realized_pnl_source": realized_source,
        "realized_pnl_discrepancy": str(realized_discrepancy),
        "realized_pnl_reconciliation_status": "consistent" if realized_discrepancy == 0 else "mismatch",
        "equity_pnl_delta": str(equity_pnl_delta),
        "pnl_reconciliation_status": "consistent" if abs(equity_pnl_delta) <= D("0.02") else "mismatch",
        "unrealized_pnl": str(_quantize(unrealized_total, MONEY_STEP)),
        "total_pnl": str(_quantize(total_pnl, MONEY_STEP)),
        "total_return_pct": float(_quantize(total_return_pct, D("0.01"))),
        "closed_trade_count": len(closed_trade_pnls),
        "win_rate_pct": float(_quantize(win_rate_pct, D("0.01"))) if win_rate_pct is not None else None,
        "gross_profit": str(_quantize(gross_profit, MONEY_STEP)),
        "gross_loss": str(_quantize(gross_loss, MONEY_STEP)),
        "profit_factor": float(_quantize(profit_factor, D("0.0001"))) if profit_factor is not None else None,
        "average_win": str(_quantize(average_win, MONEY_STEP)) if average_win is not None else None,
        "average_loss": str(_quantize(average_loss, MONEY_STEP)) if average_loss is not None else None,
        "order_count": len(account.get("orders", [])),
        "execution_enabled": False,
        "exchange_order_submitted": False,
    }



def evaluate_protective_triggers(
    account: dict,
    prices: dict[str, Any],
) -> tuple[dict, list[dict]]:
    """Simulate full-position exits when a public mark crosses a stored stop/target."""
    updated = deepcopy(account)
    triggered = []
    for pair, position in list(updated.get("positions", {}).items()):
        if pair not in prices:
            continue
        mark = dec(prices[pair], f"{pair} market price")
        if mark <= 0:
            continue
        stop = dec(position["stop_loss"], "stop_loss") if position.get("stop_loss") is not None else None
        target = dec(position["take_profit"], "take_profit") if position.get("take_profit") is not None else None
        reason = "stop_loss" if stop is not None and mark <= stop else (
            "take_profit" if target is not None and mark >= target else None
        )
        if reason is None:
            continue
        key = f"protective:{pair}:{reason}:{position.get('opened_at') or position.get('quantity')}"
        updated, fill = simulate_order(
            updated,
            pair=pair,
            side="SELL",
            quantity=position["quantity"],
            reference_price=mark,
            idempotency_key=key,
        )
        fill["triggered_by"] = reason
        fill["trigger_price"] = str(stop if reason == "stop_loss" else target)
        # Carry immutable entry provenance into the close so alerts never invent
        # technical indicators or confidence for a protective exit.
        for field in ("entry_id", "strategy_confidence", "strategy_rationale", "technical_analysis", "timeframe"):
            if position.get(field) is not None:
                fill[field] = deepcopy(position[field])
        fill["event_type"] = "protective_exit"
        # Replace the just-created order with the enriched protective-trigger record.
        updated["orders"][-1] = {k: v for k, v in fill.items() if k != "duplicate"}
        triggered.append(fill)
    return updated, triggered
