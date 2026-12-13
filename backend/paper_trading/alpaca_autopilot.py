"""Isolated Alpaca paper momentum execution lifecycle.

All broker state and execution projections live in Alpaca-specific collections.
This module never reads or writes the MongoDB local simulator collections.
"""
from __future__ import annotations

import hashlib
import logging
import os
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN

from agents.contracts import TradeAction
from paper_trading.alpaca_execution import (
    ALLOWED_PAIRS, AlpacaExecutionDisabled, AlpacaExecutionError,
    AlpacaPaperExecutionClient, _client_order_id, is_active_alpaca_order,
    normalize_alpaca_symbol,
)
from paper_trading.alpaca_portfolio import sync_alpaca_paper_portfolio
from markets.providers.alpaca_market_data import AlpacaMarketData
from paper_trading.momentum_strategy import evaluate_momentum
from paper_trading.reentry import reentry_cooldown_remaining
from risk.engine import DeterministicRiskEngine, OrderProposal, RiskPolicy

logger = logging.getLogger(__name__)
D = Decimal
QTY_STEP = D("0.00000001")


def _dec(value, field: str) -> Decimal:
    try:
        result = D(str(value))
    except Exception as exc:
        raise AlpacaExecutionError(f"Invalid {field}.") from exc
    if not result.is_finite():
        raise AlpacaExecutionError(f"Invalid {field}.")
    return result


def _risk_policy() -> RiskPolicy:
    from paper_trading.autopilot import _active_risk_policy
    return _active_risk_policy()


def _cycle_key(pair: str, candles_15m: list) -> str:
    candle = candles_15m[-1] if candles_15m else {}
    stamp = str(candle.get("timestamp") or candle.get("time") or candle.get("t") or "")
    if not stamp:
        # Some provider adapters omit timestamps; OHLC values still provide a
        # deterministic key for this completed candle.
        stamp = hashlib.sha256(repr(sorted(candle.items())).encode("utf-8")).hexdigest()[:20]
    raw = f"vantage-point:alpaca:momentum:{pair}:{stamp}"
    return _client_order_id(raw)


async def _record_order(db, pair: str, side: str, order: dict, *, reason: str, signal=None, avg_entry_price=None):
    order_id = str(order.get("id") or "")
    if not order_id:
        raise AlpacaExecutionError("Alpaca order response did not contain an order id.")
    doc = {
        "_id": order_id,
        "provider": "alpaca",
        "environment": "paper",
        "pair": pair,
        "side": side.upper(),
        "reason": reason,
        "client_order_id": order.get("client_order_id"),
        "status": order.get("status"),
        "order": order,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "strategy": "15m_1h_momentum",
        "advisory_only": True,
    }
    await db.alpaca_paper_orders.replace_one({"_id": order_id}, doc, upsert=True)
    await db.alpaca_paper_execution_events.update_one(
        {"_id": order_id},
        {"$setOnInsert": {
            **doc,
            "event_type": "broker_order_observed",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "signal_confidence": str(signal.confidence) if signal else None,
        }},
        upsert=True,
    )
    await db.alpaca_paper_ledger.update_one(
        {"_id": order_id},
        {"$set": {
            "provider": "alpaca",
            "environment": "paper",
            "broker_order_id": order_id,
            "id": order_id,
            "idempotency_key": order.get("client_order_id"),
            "triggered_by": reason,
            "pair": pair,
            "symbol": order.get("symbol") or pair,
            "side": side.upper(),
            "quantity": order.get("qty"),
            "filled_quantity": order.get("filled_qty"),
            "fill_price": order.get("filled_avg_price"),
            "average_entry_price": str(avg_entry_price) if avg_entry_price is not None else None,
            "status": order.get("status"),
            "timestamp": order.get("filled_at") or order.get("submitted_at") or datetime.now(timezone.utc).isoformat(),
            "execution_mode": "paper",
            "exchange_confirmed": True,
            "exchange_order_submitted": True,
            "gross_realized_pnl_usd": (
                str((_dec(order.get("filled_avg_price"), "fill price") - _dec(avg_entry_price, "average entry")) * _dec(order.get("filled_qty"), "filled quantity"))
                if side.upper() == "SELL" and avg_entry_price and order.get("filled_avg_price") and order.get("filled_qty")
                else None
            ),
        }},
        upsert=True,
    )
    return doc


def _open_order_for_pair(snapshot: dict, pair: str) -> bool:
    return any(
        normalize_alpaca_symbol(item.get("symbol")) == normalize_alpaca_symbol(pair) and is_active_alpaca_order(item)
        for item in snapshot.get("orders", [])
    )

def _pending_buy_count(snapshot: dict) -> int:
    return sum(
        1 for item in snapshot.get("orders", [])
        if str(item.get("side", "")).lower() == "buy"
        and is_active_alpaca_order(item)
    )


def _pending_buy_exposure(snapshot: dict) -> Decimal | None:
    """Return reserved notional for active BUY orders, or None if it is unknowable."""
    total = D("0")
    for order in snapshot.get("orders", []):
        if str(order.get("side", "")).lower() != "buy" or not is_active_alpaca_order(order):
            continue
        if order.get("notional") is not None:
            total += abs(_dec(order["notional"], "pending order notional"))
            continue
        quantity = order.get("qty")
        price = order.get("limit_price") or order.get("stop_price")
        if quantity is None or price is None:
            return None
        total += abs(_dec(quantity, "pending order quantity") * _dec(price, "pending order price"))
    return total


def _protection_levels(entry: Decimal, control: dict) -> tuple[Decimal, Decimal, Decimal] | None:
    """Rebase the strategy's 1.5R/2R protection to Alpaca's weighted average fill."""
    raw_distance = control.get("stop_distance")
    if raw_distance is not None:
        risk_distance = _dec(raw_distance, "stored stop distance")
    elif control.get("stop_loss") is not None:
        # Legacy controls stored an absolute stop. Preserve its risk distance,
        # but anchor it to the broker's consolidated average entry.
        risk_distance = entry - _dec(control["stop_loss"], "legacy stored stop")
    else:
        return None
    if risk_distance <= 0 or risk_distance >= entry:
        return None
    return entry - risk_distance, entry + (risk_distance * D("2")), risk_distance


def _new_position_control_fields(
    *, pair: str, stop: Decimal, target: Decimal,
    stop_distance: Decimal, target_distance: Decimal, entry: Decimal,
    client_id: str, order_id: str | None, now: str,
) -> dict:
    """Create clean protection state for a new trade; never inherit a prior trade's trail."""
    return {
        "pair": pair,
        "stop_loss": str(stop),
        "take_profit": str(target),
        "stop_distance": str(stop_distance),
        "target_distance": str(target_distance),
        "reference_entry_price": str(entry),
        "entry_client_order_id": client_id,
        "entry_order_id": order_id,
        "updated_at": now,
        "timeframe": "15m+1h",
        "high_water_mark": str(entry),
        "last_mark": str(entry),
        "last_checked_at": now,
        "protection_rebased_at": now,
        "trailing_stop": None,
        "profit_lock_armed_at": None,
        "partial_take_profit_order_id": None,
        "partial_take_profit_client_order_id": None,
        "partial_take_profit_status": None,
        "partial_take_profit_submitted_at": None,
        "partial_take_profit_qty": None,
        "partial_take_profit_filled": False,
    }


def _position_market_value(position: dict) -> Decimal | None:
    raw_value = position.get("market_value")
    if raw_value is not None:
        return abs(_dec(raw_value, "position market value"))
    quantity, mark = position.get("qty"), position.get("current_price")
    if quantity is None or mark is None:
        return None
    return abs(_dec(quantity, "position quantity") * _dec(mark, "position mark"))


def _position_cap_breach(positions: list, equity: Decimal, cap_pct: Decimal) -> dict | None:
    cap_value = equity * cap_pct / D("100")
    for position in positions:
        if not isinstance(position, dict):
            return {"pair": "UNKNOWN", "value": None, "cap_value": cap_value, "unknown": True}
        value = _position_market_value(position)
        if value is None:
            return {"pair": normalize_alpaca_symbol(position.get("symbol")), "value": None, "cap_value": cap_value, "unknown": True}
        if value > cap_value + D("0.01"):
            return {
                "pair": normalize_alpaca_symbol(position.get("symbol")),
                "value": value, "cap_value": cap_value, "unknown": False,
            }
    return None


async def manage_alpaca_protective_exits(db) -> dict:
    """Manage broker-held positions: hard exits, profit-lock trailing stops and one partial take-profit."""
    try:
        client = AlpacaPaperExecutionClient()
    except AlpacaExecutionDisabled:
        return {"status": "disabled", "checked": 0, "submitted": 0}
    positions = await client.get_positions()
    if not positions:
        return {"status": "ok", "checked": 0, "submitted": 0}
    orders = await client.get_open_orders()
    # Protective decisions must use the same Alpaca quote feed as the broker
    # position, never the unrelated Exness primary feed used for XAU/USD.
    market = AlpacaMarketData()
    checked = 0
    submitted = 0
    now = datetime.now(timezone.utc)
    bucket = int(now.timestamp() // 30)
    snapshot = {"orders": orders}
    for position in positions:
        if not isinstance(position, dict):
            continue
        pair = normalize_alpaca_symbol(position.get("symbol"))
        if pair not in ALLOWED_PAIRS or _open_order_for_pair(snapshot, pair):
            continue
        control = await db.alpaca_paper_position_controls.find_one({"_id": pair}) or {}
        if not control.get("stop_loss") and not control.get("stop_distance"):
            continue
        checked += 1
        try:
            ticker = await market.get_ticker(pair)
            mark = _dec(ticker.get("last") or ticker.get("bid") or ticker.get("ask"), "protective mark")
            entry = _dec(position.get("avg_entry_price"), "average entry price")
            quantity = _dec(position.get("qty_available") or position.get("qty"), "available position quantity")
            if quantity <= 0 or entry <= 0:
                continue
            levels = _protection_levels(entry, control)
            if levels is None:
                logger.error("alpaca_protection_invalid pair=%s; refusing unprotected management", pair)
                continue
            stop, target, risk_distance = levels
            await db.alpaca_paper_position_controls.update_one(
                {"_id": pair},
                {"$set": {
                    "stop_loss": str(stop), "take_profit": str(target),
                    "stop_distance": str(risk_distance),
                    "target_distance": str(risk_distance * D("2")),
                    "reference_entry_price": str(entry),
                    "protection_rebased_at": now.isoformat(),
                }},
                upsert=True,
            )

            # Persist a high-water mark and ratchet a trailing stop only upward.
            high_water = max(
                mark,
                _dec(control.get("high_water_mark", entry), "high-water mark"),
            )
            control_updates = {
                "high_water_mark": str(high_water),
                "last_mark": str(mark),
                "last_checked_at": now.isoformat(),
            }
            trailing = _dec(control["trailing_stop"], "trailing stop") if control.get("trailing_stop") else None
            if risk_distance is not None and risk_distance > 0 and mark >= entry + risk_distance:
                candidate = max(entry, high_water - risk_distance)
                if trailing is None or candidate > trailing:
                    trailing = candidate
                    control_updates["trailing_stop"] = str(trailing)
                    control_updates["profit_lock_armed_at"] = now.isoformat()
            await db.alpaca_paper_position_controls.update_one(
                {"_id": pair}, {"$set": control_updates}, upsert=True,
            )

            effective_stop = max(v for v in (stop, trailing) if v is not None) if stop is not None or trailing is not None else None
            reason = (
                "trailing_stop" if trailing is not None and mark <= trailing else
                "stop_loss" if effective_stop is not None and mark <= effective_stop else
                "take_profit" if target is not None and mark >= target else None
            )
            if reason:
                logger.warning(
                    "alpaca_protective_trigger pair=%s reason=%s mark=%s entry=%s hard_stop=%s trailing_stop=%s high_water=%s",
                    pair, reason, mark, entry, stop, trailing, high_water,
                )
                client_id = _client_order_id(
                    f"vp-protect:{pair}:{reason}:{control.get('entry_order_id') or control.get('entry_client_order_id')}:{bucket}"
                )
                order = await client.submit_market_order(
                    pair=pair, side="sell", quantity=quantity, client_order_id=client_id,
                )
                await _record_order(db, pair, "SELL", order, reason=reason, avg_entry_price=entry)
                await sync_alpaca_paper_portfolio(db, client)
                submitted += 1
                continue

            # Take 50% off once at +1.5R, leaving the remainder for the 2R target
            # or the ratcheting stop. Stable client ID makes retries idempotent.
            partial_done = bool(control.get("partial_take_profit_order_id"))
            if (
                risk_distance is not None and risk_distance > 0
                and mark >= entry + (risk_distance * D("1.5"))
                and not partial_done
            ):
                partial_qty = (quantity * D("0.5")).quantize(QTY_STEP, rounding=ROUND_DOWN)
                if partial_qty > 0 and partial_qty < quantity:
                    entry_key = control.get("entry_order_id") or control.get("entry_client_order_id") or pair
                    client_id = _client_order_id(f"vp-partial-profit:{pair}:{entry_key}")
                    order = await client.submit_market_order(
                        pair=pair, side="sell", quantity=partial_qty, client_order_id=client_id,
                    )
                    await _record_order(db, pair, "SELL", order, reason="partial_take_profit_1_5R", avg_entry_price=entry)
                    await db.alpaca_paper_position_controls.update_one(
                        {"_id": pair},
                        {"$set": {
                            "partial_take_profit_order_id": order.get("id"),
                            "partial_take_profit_client_order_id": client_id,
                            "partial_take_profit_status": order.get("status"),
                            "partial_take_profit_submitted_at": now.isoformat(),
                        }},
                        upsert=True,
                    )
                    await sync_alpaca_paper_portfolio(db, client)
                    submitted += 1
        except Exception as exc:
            logger.warning(
                "alpaca_protective_exit_failed pair=%s error_type=%s",
                pair, type(exc).__name__,
            )
    return {"status": "ok", "checked": checked, "submitted": submitted}


async def execute_alpaca_momentum_signal(
    db, pair: str, ticker: dict, candles_15m: list, candles_1h: list,
    *, portfolio_snapshot: dict | None = None,
) -> dict:
    """Reconcile and manage one allowlisted crypto symbol using Alpaca paper only."""
    pair = str(pair).strip().upper()
    if pair not in ALLOWED_PAIRS:
        return {"pair": pair, "decision": "UNSUPPORTED", "reason": "Pair is not in the Alpaca execution allowlist."}

    try:
        client = AlpacaPaperExecutionClient()
    except AlpacaExecutionDisabled as exc:
        return {"pair": pair, "decision": "DISABLED", "reason": str(exc)}
    # The worker supplies one fully reconciled snapshot per cycle to avoid
    # repeatedly paging the full order/fill/fee history for each market.
    snapshot = portfolio_snapshot or await sync_alpaca_paper_portfolio(db, client)
    account = snapshot.get("account") or {}
    positions = snapshot.get("positions") or []
    orders = snapshot.get("orders") or []
    if not isinstance(positions, list) or not isinstance(orders, list):
        raise AlpacaExecutionError("Alpaca position/order reconciliation response was invalid.")
    reconciliation = snapshot.get("reconciliation") or {}
    broker_position = next(
        (p for p in positions if isinstance(p, dict) and normalize_alpaca_symbol(p.get("symbol")) == pair),
        None,
    )
    if _open_order_for_pair(snapshot, pair):
        return {"pair": pair, "decision": "RECONCILING", "reason": "An Alpaca order is still open; no duplicate order will be submitted."}

    signal = evaluate_momentum(candles_15m, candles_1h)
    bid = _dec(ticker.get("bid") or ticker.get("last"), "bid")
    ask = _dec(ticker.get("ask") or ticker.get("last"), "ask")
    mark = _dec(ticker.get("last") or ticker.get("bid") or ticker.get("ask"), "last")
    if min(bid, ask, mark) <= 0 or ask < bid:
        raise AlpacaExecutionError("Alpaca execution refused an invalid or crossed market quote.")

    if broker_position:
        qty = _dec(broker_position.get("qty_available") or broker_position.get("qty"), "available position quantity")
        if qty <= 0:
            return {"pair": pair, "decision": "HOLD", "reason": "Broker position has no available quantity to close."}
        control = await db.alpaca_paper_position_controls.find_one({"_id": pair}) or {}
        levels = _protection_levels(
            _dec(broker_position.get("avg_entry_price"), "average entry price"), control,
        )
        if levels is None:
            return {"pair": pair, "decision": "BLOCKED", "reason": "Existing Alpaca position has no valid protective stop; manual review required."}
        stop, target, _risk_distance = levels
        exit_reason = (
            "stop_loss" if stop is not None and mark <= stop else
            "take_profit" if target is not None and mark >= target else
            "momentum_reversal" if "Bearish trend detected" in str(signal.rationale) else None
        )
        if not exit_reason:
            return {"pair": pair, "decision": "HOLD", "reason": "Alpaca position reconciled; 15m/1h momentum remains constructive."}
        candle_key = _cycle_key(pair, candles_15m)
        client_id = _client_order_id(f"vp-exit:{pair}:{exit_reason}:{candle_key}")
        order = await client.submit_market_order(
            pair=pair, side="sell", quantity=qty, client_order_id=client_id,
        )
        await _record_order(db, pair, "SELL", order, reason=exit_reason, signal=signal, avg_entry_price=broker_position.get("avg_entry_price"))
        await sync_alpaca_paper_portfolio(db, client)
        status = str(order.get("status", "")).lower()
        decision = "SELL_NOT_FILLED" if status in {"rejected", "canceled", "expired"} else "SELL_SUBMITTED"
        return {"pair": pair, "decision": decision, "reason": exit_reason, "broker_order_id": order.get("id"), "broker_status": order.get("status"), "quantity": str(qty)}

    if signal.action != TradeAction.BUY:
        return {"pair": pair, "decision": "HOLD", "reason": signal.rationale, "timeframe": "15m+1h"}
    if reconciliation.get("reconciled") is not True:
        return {
            "pair": pair, "decision": "BLOCKED",
            "reason": "Alpaca broker/fill reconciliation has discrepancies; new entries remain blocked.",
            "reconciliation_discrepancies": reconciliation.get("discrepancy_count"),
        }

    # This check is deliberately after the existing-position exit path above:
    # recovery mode blocks new BUYs without disabling SELL/protective management.
    runtime_state = await db.paper_runtime.find_one({"_id": "autopilot"}) or {}
    if runtime_state.get("new_entries_enabled") is not True:
        return {
            "pair": pair, "decision": "PAUSED",
            "reason": "New Alpaca paper entries are paused for controlled recovery; existing positions remain eligible for exits.",
            "timeframe": "15m+1h",
        }

    last_exit = await db.alpaca_paper_ledger.find_one(
        {"pair": pair, "side": "SELL", "status": "filled"},
        sort=[("timestamp", -1)],
    )
    cooldown = reentry_cooldown_remaining([last_exit] if last_exit else [], pair)
    if cooldown > 0:
        return {"pair": pair, "decision": "HOLD", "reason": f"Alpaca re-entry cooldown active for {cooldown}s.", "cooldown_remaining_seconds": cooldown}
    floor = _dec(os.getenv("PAPER_AUTOTRADING_MIN_CONFIDENCE", "0.60"), "minimum confidence")
    confidence = _dec(signal.confidence, "signal confidence")
    if floor < D("0.5") or floor > 1 or confidence < floor:
        return {"pair": pair, "decision": "HOLD", "reason": "Momentum confidence threshold not met."}
    if signal.stop_distance is None or signal.target_distance is None:
        return {"pair": pair, "decision": "HOLD", "reason": "ATR stop/target unavailable."}

    equity = _dec(account.get("equity") or account.get("portfolio_value"), "Alpaca equity")
    cash = _dec(account.get("cash"), "Alpaca cash")
    last_equity = _dec(account.get("last_equity") or equity, "Alpaca previous equity")
    if equity <= 0 or cash <= 0:
        return {"pair": pair, "decision": "BLOCKED", "reason": "Alpaca paper account has no positive equity or cash."}
    configured_position_cap_pct = _dec(
        os.getenv("PAPER_AUTOTRADING_MAX_POSITION_PCT", "20"),
        "position limit",
    )
    if configured_position_cap_pct <= 0:
        return {"pair": pair, "decision": "BLOCKED", "reason": "Configured per-position limit must be positive."}
    position_cap_pct = min(D("20"), configured_position_cap_pct)
    position_cap_value = equity * position_cap_pct / 100
    # Fail closed when any broker position is already above the per-position
    # allocation limit. Existing positions are never force-sold by this gate;
    # normal protective exits continue to manage them.
    breach = _position_cap_breach(positions, equity, position_cap_pct)
    if breach is not None:
        if breach["unknown"]:
            return {"pair": pair, "decision": "BLOCKED", "reason": "Cannot verify existing position exposure; new entries are paused."}
        return {
            "pair": pair, "decision": "BLOCKED",
            "reason": f"Existing {breach['pair']} exposure exceeds the hard {position_cap_pct}% per-position cap; new entries paused until within limit.",
            "position_value": str(breach["value"]), "position_cap_value": str(breach["cap_value"]),
        }

    policy = _risk_policy()
    pending_buys = _pending_buy_count(snapshot)
    effective_open_positions = len([p for p in positions if isinstance(p, dict) and _dec(p.get("qty", "0"), "position qty") > 0]) + pending_buys
    max_positions = min(3, max(1, int(os.getenv("PAPER_AUTOTRADING_MAX_OPEN_POSITIONS", "3"))))
    if effective_open_positions >= max_positions:
        return {"pair": pair, "decision": "BLOCKED", "reason": f"Alpaca open-position limit reached ({max_positions})."}
    daily_loss = max(D("0"), (last_equity - equity) / last_equity * 100) if last_equity > 0 else D("0")
    peak_doc = await db.alpaca_paper_risk_state.find_one({"_id": "peak_equity"}) or {}
    peak = max(equity, _dec(peak_doc.get("value", equity), "Alpaca peak equity"))
    await db.alpaca_paper_risk_state.update_one(
        {"_id": "peak_equity"},
        {"$set": {"value": str(peak), "updated_at": datetime.now(timezone.utc).isoformat()}},
        upsert=True,
    )
    drawdown = max(D("0"), (peak - equity) / peak * 100) if peak > 0 else D("0")
    portfolio_gate = DeterministicRiskEngine(policy).evaluate_portfolio_state(
        daily_loss_pct=daily_loss, drawdown_pct=drawdown,
        open_positions=effective_open_positions, leverage=D("1"),
    )
    if not portfolio_gate.get("approved"):
        return {"pair": pair, "decision": "BLOCKED", "reason": "Alpaca portfolio risk gate rejected entry."}

    stop_distance = _dec(signal.stop_distance, "ATR stop distance")
    target_distance = _dec(signal.target_distance, "ATR target distance")
    entry = ask
    stop, target = entry - stop_distance, entry + target_distance
    if stop <= 0 or target <= entry:
        return {"pair": pair, "decision": "HOLD", "reason": "Invalid ATR stop/target geometry."}
    position_values = [_position_market_value(p) for p in positions if isinstance(p, dict)]
    if any(value is None for value in position_values):
        return {"pair": pair, "decision": "BLOCKED", "reason": "Existing broker exposure is incomplete; new entries are paused."}
    exposure = sum((value for value in position_values if value is not None), D("0"))
    pending_exposure = _pending_buy_exposure(snapshot)
    if pending_exposure is None:
        return {"pair": pair, "decision": "BLOCKED", "reason": "Pending BUY exposure cannot be valued safely; new entries are paused."}
    configured_gross_exposure_pct = _dec(
        os.getenv("PAPER_AUTOTRADING_MAX_GROSS_EXPOSURE_PCT", "60"),
        "exposure limit",
    )
    if configured_gross_exposure_pct <= 0:
        return {"pair": pair, "decision": "BLOCKED", "reason": "Configured gross exposure limit must be positive."}
    exposure_cap = equity * min(D("60"), configured_gross_exposure_pct) / 100
    position_cap = position_cap_value
    headroom = exposure_cap - exposure - pending_exposure
    budget = min(cash * D("0.995"), position_cap, headroom)
    risk_budget = equity * policy.max_trade_risk_pct / 100
    risk_qty = risk_budget / stop_distance
    budget_qty = budget / entry
    quantity = min(risk_qty, budget_qty).quantize(QTY_STEP, rounding=ROUND_DOWN)
    if budget < 5 or quantity <= 0 or quantity * entry < 2:
        return {"pair": pair, "decision": "HOLD", "reason": "Alpaca cash, exposure headroom or risk-sized notional is below minimum."}
    proposal = OrderProposal(
        pair=pair, side="BUY", quantity=quantity, entry_price=entry,
        equity=equity, stop_loss_price=stop, daily_loss_pct=daily_loss,
        drawdown_pct=drawdown, open_positions=effective_open_positions, leverage=D("1"),
    )
    risk = DeterministicRiskEngine(policy).evaluate(proposal)
    if not risk.get("approved"):
        return {"pair": pair, "decision": "BLOCKED", "reason": "Alpaca order risk gate rejected entry: " + "; ".join(risk.get("reasons", []))}

    candle_key = _cycle_key(pair, candles_15m)
    client_id = _client_order_id(f"vp-entry:{pair}:{candle_key}")
    order = await client.submit_market_order(
        pair=pair, side="buy", quantity=quantity, client_order_id=client_id,
    )
    await _record_order(db, pair, "BUY", order, reason="15m_1h_momentum_entry", signal=signal)
    if str(order.get("status", "")).lower() not in {"rejected", "canceled", "expired"}:
        # Persist protection metadata for accepted/partially-filled orders too;
        # the next broker reconciliation will manage the position once filled.
        control_timestamp = datetime.now(timezone.utc).isoformat()
        new_control = _new_position_control_fields(
            pair=pair, stop=stop, target=target,
            stop_distance=stop_distance, target_distance=target_distance,
            entry=entry, client_id=client_id, order_id=order.get("id"),
            now=control_timestamp,
        )
        await db.alpaca_paper_position_controls.update_one(
            {"_id": pair}, {"$set": new_control}, upsert=True,
        )
    await sync_alpaca_paper_portfolio(db, client)
    status = str(order.get("status", "")).lower()
    decision = "BUY_NOT_FILLED" if status in {"rejected", "canceled", "expired"} else "BUY_SUBMITTED"
    return {
        "pair": pair, "decision": decision,
        "broker_order_id": order.get("id"), "broker_status": order.get("status"),
        "client_order_id": client_id, "quantity": str(quantity),
        "timeframe": "15m+1h", "confidence": str(confidence),
        "stop_loss": str(stop), "take_profit": str(target),
    }
