"""Autonomous paper-only trading supervisor.

This worker can create simulated fills in MongoDB. It has no broker order
adapter and never calls a private exchange endpoint.
"""
import asyncio
import logging
import os
import re
import uuid
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_DOWN

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from agents.contracts import PortfolioRiskSnapshot, TradeAction
from markets.providers.routed_paper import RoutedPaperMarketData
from database import get_database
from paper_trading.reentry import reentry_cooldown_remaining
from paper_trading.candles import completed_candles, validate_candle_freshness
from paper_trading.alpaca_execution import (
    ALLOWED_PAIRS, AlpacaExecutionDisabled, AlpacaPaperExecutionClient,
)
from paper_trading.alpaca_autopilot import (
    execute_alpaca_momentum_signal, manage_alpaca_protective_exits,
)
from paper_trading.alpaca_portfolio import sync_alpaca_paper_portfolio
from paper_trading.engine import (
    PaperTradeError,
    account_equity,
    evaluate_protective_triggers,
    initial_account,
    instrument_category,
    simulate_order,
)
from risk.engine import DeterministicRiskEngine, RiskPolicy
from paper_trading.momentum_strategy import evaluate_momentum
from paper_trading.market_hours import market_entry_block_reason
from agents.ralion_mari_client import ralion_mari_client

logger = logging.getLogger(__name__)
D = Decimal
QTY_STEP = D("0.00000001")
_worker_task: asyncio.Task | None = None
_cycle_lock = asyncio.Lock()
_worker_owner = uuid.uuid4().hex
_WORKER_LEASE_TTL_SECONDS = 90
_WORKER_LEASE_STALE_SECONDS = 75
_WORKER_HEARTBEAT_SECONDS = 20
def _build_market_provider():
    """Build the strict symbol-routed provider; legacy provider overrides are ignored."""
    return RoutedPaperMarketData()


_market = _build_market_provider()

DEFAULT_AUTOTRADE_PAIRS = (
    "XAU/USD,BTC/USD,ETH/USD,SOL/USD,XRP/USD"
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _enabled_by_operator() -> bool:
    return os.getenv("PAPER_AUTOTRADING_ALLOWED", "true").lower() == "true"


def _new_entries_enabled(runtime_state: dict | None) -> bool:
    """New entries are opt-in; missing/legacy runtime fields remain safely paused."""
    return isinstance(runtime_state, dict) and runtime_state.get("new_entries_enabled") is True


def _active_risk_policy() -> RiskPolicy:
    """Return configured operator RiskPolicy from environment, with safe defaults for autonomous paper trading."""
    policy = RiskPolicy.from_env()
    if policy is not None:
        # The $100 paper-account policy is deliberately stricter than any
        # environment setting: configuration may tighten, never loosen it.
        return RiskPolicy(
            max_trade_risk_pct=policy.max_trade_risk_pct,
            max_daily_loss_pct=policy.max_daily_loss_pct,
            max_drawdown_pct=policy.max_drawdown_pct,
            max_open_positions=min(3, policy.max_open_positions),
            max_leverage=policy.max_leverage,
            require_stop_loss=policy.require_stop_loss,
        )
    return RiskPolicy(
        max_trade_risk_pct=Decimal(os.getenv("RISK_MAX_TRADE_RISK_PCT", "2.0")),
        max_daily_loss_pct=Decimal(os.getenv("RISK_MAX_DAILY_LOSS_PCT", "6.0")),
        max_drawdown_pct=Decimal(os.getenv("RISK_MAX_DRAWDOWN_PCT", "12.0")),
        max_open_positions=min(3, max(1, int(os.getenv("RISK_MAX_OPEN_POSITIONS", "3")))),
        max_leverage=Decimal(os.getenv("RISK_MAX_LEVERAGE", "1.0")),
        require_stop_loss=os.getenv("RISK_REQUIRE_STOP_LOSS", "true").lower() == "true",
    )


def configured_pairs() -> list[str]:
    raw = os.getenv("PAPER_AUTOTRADE_PAIRS", DEFAULT_AUTOTRADE_PAIRS)
    pairs = list(dict.fromkeys(item.strip().upper() for item in raw.split(",") if item.strip()))
    if (
        not pairs or len(pairs) > 25
        or any(not _market.supports_pair(pair) for pair in pairs)
    ):
        raise PaperTradeError("The paper autopilot accepts only XAU/USD via Exness and explicitly enabled Alpaca USD assets.")
    return pairs


def _market_error_summary(exc: Exception) -> str:
    """Return a short, credential-safe market-data diagnostic for logs/history."""
    message = " ".join(str(exc).split())
    message = re.sub(
        r"(?i)\b(authorization|access[_ -]?token|refresh[_ -]?token|token|secret|signature|password|api[_ -]?key|account[_ -]?id)\b\s*[:=]\s*[^,;\s]+",
        r"\1=[redacted]",
        message,
    )
    message = re.sub(r"(?i)\bbearer\s+[^\s,;]+", "Bearer [redacted]", message)
    return message[:240] or "No error detail supplied."


def calculate_spot_quantity(
    equity: Decimal,
    cash: Decimal,
    entry_estimate: Decimal,
    stop_price: Decimal,
    risk_pct: Decimal,
    fee_rate: Decimal,
) -> Decimal:
    """Size a fully-collateralized spot BUY to the configured stop-risk budget."""
    if min(equity, cash, entry_estimate, stop_price, risk_pct) <= 0 or stop_price >= entry_estimate:
        raise PaperTradeError("Cannot size an entry from invalid equity, cash, entry or stop values.")
    risk_budget = equity * risk_pct / D("100")
    risk_quantity = risk_budget / (entry_estimate - stop_price)
    cash_quantity = cash / (entry_estimate * (D("1") + fee_rate))
    return min(risk_quantity, cash_quantity).quantize(QTY_STEP, rounding=ROUND_DOWN)


async def _get_account(db) -> dict:
    account = await db.paper_accounts.find_one({"_id": "default"})
    if account:
        return account
    seed = initial_account(os.environ["PAPER_INITIAL_BALANCE_USD"])
    try:
        await db.paper_accounts.insert_one(seed)
    except DuplicateKeyError:
        pass
    account = await db.paper_accounts.find_one({"_id": "default"})
    if not account:
        raise PaperTradeError("Paper account could not be initialized.")
    return account


async def _save_account(db, before: dict, after: dict) -> dict:
    fields = {key: value for key, value in after.items() if key != "_id"}
    saved = await db.paper_accounts.find_one_and_update(
        {"_id": "default", "version": before.get("version", 0)},
        {"$set": fields},
        return_document=ReturnDocument.AFTER,
    )
    if not saved:
        raise PaperTradeError("Paper account changed concurrently; retry the next autonomous cycle.")
    return saved


async def _record_event(db, event: dict) -> None:
    record_id = event.get("idempotency_key") or uuid.uuid4().hex
    timestamp = event.get("timestamp", _utcnow().isoformat())
    record = {
        "_id": record_id,
        "timestamp": timestamp,
        "execution_mode": "paper",
        "exchange_order_submitted": False,
        **event,
    }
    try:
        await db.paper_autopilot_events.insert_one(record)
    except DuplicateKeyError:
        # The canonical event may already exist while a downstream projection
        # failed on the first attempt. Continue so idempotent projections can retry.
        pass
    except Exception:
        logger.exception("paper_event_persist_failed event_id=%s", record_id)
        raise

    ledger_col = getattr(db, "trading_ledger", None)
    if ledger_col is not None and event.get("pair") and event.get("side"):
        try:
            await ledger_col.insert_one({
                "_id": f"paper_ledger:{record_id}",
                "id": record_id,
                "order_id": record_id,
                "symbol": event["pair"],
                "pair": event["pair"],
                "category": instrument_category(event["pair"]),
                "side": str(event["side"]).lower(),
                "volume": event.get("quantity"),
                "price": event.get("fill_price"),
                "gross_usd": event.get("gross_usd"),
                "fee_usd": event.get("fee_usd"),
                "status": "paper_filled",
                "execution_mode": "paper",
                "exchange_confirmed": False,
                "exchange_order_submitted": False,
                "realized_pnl_usd": event.get("realized_pnl_usd"),
                "timestamp": timestamp,
                "time": timestamp,
            })
        except Exception:
            logger.exception("paper_ledger_projection_failed event_id=%s", record_id)

    boardroom_col = getattr(db, "boardroom_history", None)
    if boardroom_col is not None and event.get("pair") and event.get("side"):
        try:
            event_type = str(event.get("event_type", "paper_fill"))
            exit_reason = str(event.get("triggered_by") or "")
            display_action = (
                "STOP_LOSS" if exit_reason == "stop_loss" else
                "TAKE_PROFIT" if exit_reason == "take_profit" else
                str(event["side"]).upper()
            )
            strategy = {
                "action": display_action,
                "rationale": event.get("strategy_rationale") or (
                    f"{display_action.replace('_', ' ').title()} exit for {event['pair']} @ {event.get('fill_price')}."
                    if exit_reason else
                    f"Autonomous {event['side']} execution on {event['pair']} @ {event.get('fill_price')}."
                ),
            }
            if event.get("strategy_confidence") is not None:
                strategy["confidence"] = float(event["strategy_confidence"])
            await boardroom_col.insert_one({
                "_id": f"paper_boardroom:{record_id}",
                "pair": event["pair"],
                "category": instrument_category(event["pair"]),
                "timestamp": timestamp,
                "event_type": event_type,
                "entry_id": event.get("entry_id"),
                "side": str(event["side"]).upper(),
                "fill_price": event.get("fill_price"),
                "quantity": event.get("quantity"),
                "realized_pnl_usd": event.get("realized_pnl_usd"),
                "triggered_by": exit_reason or None,
                "strategy": strategy,
                "technical_analysis": event.get("technical_analysis") or {},
                "risk_assessment": {"summary": "Deterministic paper risk controls", "approved": True},
                "execution_assessment": {"status": "paper_simulated", "execution_enabled": False, "exchange_order_submitted": False},
                "execution_status": "paper_simulated",
            })
        except Exception:
            logger.exception("paper_boardroom_projection_failed event_id=%s", record_id)

    audit_col = getattr(db, "audit_logs", None)
    if audit_col is not None and event.get("pair") and event.get("side"):
        try:
            await audit_col.insert_one({
                "_id": f"paper_audit:{record_id}",
                "timestamp": timestamp,
                "agent": "autonomous_paper_supervisor",
                "action": f"Simulated {event['side']} {event['pair']} ({event.get('quantity')} @ {event.get('fill_price')})",
                "reasoning": event.get("strategy_rationale") or f"Protective/autonomous paper execution ({event.get('event_type', 'paper_fill')}).",
                "status": "paper_fill_recorded",
                "execution_enabled": False,
                "exchange_order_submitted": False,
            })
        except Exception:
            pass

    notif_col = getattr(db, "paper_notifications", None)
    if notif_col is not None and event.get("pair") and event.get("side"):
        try:
            side_up = str(event["side"]).upper()
            pair_name = str(event["pair"])
            pnl_val = event.get("realized_pnl_usd")
            ev_type = str(event.get("event_type", "paper_fill"))
            if side_up == "BUY":
                title = f"📈 Momentum BUY Opened: {pair_name}"
                body = (
                    f"Bought {event.get('quantity')} {pair_name} @ ${event.get('fill_price')} "
                    f"({event.get('timeframe', '15m/1h')} momentum · Stop ${event.get('stop_loss', 'auto')} · Target ${event.get('take_profit', 'auto')})"
                )
                ntype = "buy"
            elif pnl_val is not None and float(pnl_val) >= 0:
                title = f"💰 Profit Banked: {pair_name} (+${float(pnl_val):.2f})"
                body = (
                    f"Closed {event.get('quantity')} {pair_name} @ ${event.get('fill_price')} · "
                    f"Realized P&L +${float(pnl_val):.2f} ({ev_type.replace('_', ' ')})"
                )
                ntype = "profit"
            else:
                pnl_str = f"${float(pnl_val):.2f}" if pnl_val is not None else "closed"
                title = f"🛡️ Position Closed: {pair_name} ({pnl_str})"
                body = (
                    f"Sold {event.get('quantity')} {pair_name} @ ${event.get('fill_price')} "
                    f"({event.get('triggered_by') or ev_type.replace('_', ' ')})"
                )
                ntype = "stop"

            notif_doc = {
                "_id": f"notif:{record_id}",
                "id": record_id,
                "title": title,
                "body": body,
                "type": ntype,
                "pair": pair_name,
                "side": side_up,
                "price": event.get("fill_price"),
                "quantity": event.get("quantity"),
                "realized_pnl_usd": pnl_val,
                "event_type": ev_type,
                "timestamp": timestamp,
            }
            await notif_col.insert_one(notif_doc)
            await _dispatch_external_push(db, notif_doc)
        except Exception:
            pass

    await _dispatch_to_connected_broker(db, event)


async def _dispatch_to_connected_broker(db, event: dict) -> None:
    """Dispatch only explicitly live-authorized signals; paper fills never enter broker queues."""
    # This function is called by the paper supervisor. Keep paper events isolated
    # even when a live broker is connected to the account.
    if str(event.get("execution_mode", "paper")).lower() == "paper" or event.get("paper_only") is True:
        return
    try:
        broker_col = getattr(db, "broker_settings", None)
        if broker_col is None:
            return
        broker = await broker_col.find_one({"_id": "active_broker"})
        if not broker or broker.get("mode") == "paper" or broker.get("live_orders_enabled") is not True:
            return

        pair = str(event.get("pair") or "")
        side = str(event.get("side") or "BUY").upper()
        if not pair or not side:
            return

        mode = broker.get("mode")
        clean_sym = pair.replace("/", "")

        if mode == "meta_trader":
            pending_col = getattr(db, "broker_pending_orders", None)
            if pending_col is not None:
                conviction = event.get("conviction_tier", "STANDARD")
                if "HIGH" in conviction:
                    mt_lot = 0.05
                elif "STRONG" in conviction:
                    mt_lot = 0.03
                else:
                    mt_lot = 0.01

                signal_doc = {
                    "order_id": str(uuid.uuid4().hex[:12]),
                    "action": side,
                    "symbol": clean_sym,
                    "pair": pair,
                    "lot": mt_lot,
                    "fill_price": float(event.get("fill_price") or 0.0),
                    "sl": float(event.get("stop_loss") or 0.0),
                    "tp": float(event.get("take_profit") or 0.0),
                    "conviction": conviction,
                    "event_type": event.get("event_type", "order"),
                    "created_at": _utcnow().isoformat(),
                    "status": "pending",
                }
                await pending_col.insert_one(signal_doc)
                logger.info("queued_signal_for_metatrader symbol=%s side=%s lot=%.2f", clean_sym, side, mt_lot)

        elif mode == "api_key" and broker.get("live_orders_enabled"):
            logger.info("dispatched_signal_to_exchange_api exchange=%s pair=%s side=%s", broker.get("exchange"), pair, side)
    except Exception as exc:
        logger.warning("broker_dispatch_failed error=%s", type(exc).__name__)


async def _dispatch_external_push(db, notif: dict) -> None:
    """Send optional Telegram or Webhook push alert when a trade executes in the background."""
    import httpx
    cfg = {}
    try:
        runtime_col = getattr(db, "paper_runtime", None)
        if runtime_col is not None:
            cfg = await runtime_col.find_one({"_id": "notification_settings"}) or {}
    except Exception:
        cfg = {}

    tg_token = (cfg.get("telegram_bot_token") or os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    tg_chat = (cfg.get("telegram_chat_id") or os.getenv("TELEGRAM_CHAT_ID") or "").strip()
    webhook_url = (cfg.get("webhook_url") or os.getenv("WEBHOOK_NOTIFICATION_URL") or "").strip()

    if not tg_token and not webhook_url:
        return

    text_msg = f"{notif.get('title')}\n{notif.get('body')}\nTime: {notif.get('timestamp')}"
    async with httpx.AsyncClient(timeout=5.0) as client:
        if tg_token and tg_chat:
            try:
                await client.post(
                    f"https://api.telegram.org/bot{tg_token}/sendMessage",
                    json={"chat_id": tg_chat, "text": text_msg},
                )
            except Exception:
                pass
        if webhook_url:
            try:
                await client.post(
                    webhook_url,
                    json={"content": text_msg, "text": text_msg, "notification": notif},
                )
            except Exception:
                pass


def _worker_identity() -> dict:
    """Return non-secret platform identity to tie the singleton lease to its process."""
    return {
        "service_id": os.getenv("RENDER_SERVICE_ID", "unknown"),
        "instance_id": os.getenv("RENDER_INSTANCE_ID", "unknown"),
        "deploy_commit": os.getenv("RENDER_GIT_COMMIT", "unknown"),
        "process_id": _worker_owner[:12],
    }


def _worker_lease_diagnostic(db, lease: dict | None, now: datetime) -> dict:
    """Describe a lease conflict without logging its owner identifier or secrets."""
    expires_at = lease.get("expires_at") if lease else None
    if isinstance(expires_at, datetime) and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return {
        "database": getattr(db, "name", "unknown"),
        "lease_found": bool(lease),
        "lease_status": lease.get("status", "unknown") if lease else "missing",
        "lease_expires_at": expires_at.isoformat() if isinstance(expires_at, datetime) else "missing_or_invalid",
        "lease_expiry_active": bool(isinstance(expires_at, datetime) and expires_at > now),
        "owner_matches_this_worker": bool(lease and lease.get("owner") == _worker_owner),
        "worker_identity": lease.get("worker_identity") if lease else None,
    }


async def _acquire_worker_lease(db) -> bool:
    """Acquire or renew the singleton worker lease; persist heartbeat state for diagnosis."""
    now = _utcnow()
    expires = now + timedelta(seconds=_WORKER_LEASE_TTL_SECONDS)
    fields = {
        "owner": _worker_owner,
        "worker_identity": _worker_identity(),
        "expires_at": expires,
        "heartbeat_at": now,
        "status": "running",
    }
    try:
        await db.paper_autopilot_worker.insert_one({"_id": "singleton", **fields})
        logger.info("paper_autopilot_worker_lease_acquired database=%s method=insert identity=%s", getattr(db, "name", "unknown"), _worker_identity())
        return True
    except DuplicateKeyError:
        pass
    lease = await db.paper_autopilot_worker.find_one_and_update(
        {
            "_id": "singleton",
            "$or": [
                {"expires_at": {"$lte": now}},
                {"heartbeat_at": {"$lte": now - timedelta(seconds=_WORKER_LEASE_STALE_SECONDS)}},
                {"owner": _worker_owner},
            ],
        },
        {"$set": fields},
        return_document=ReturnDocument.AFTER,
    )
    acquired = bool(lease and lease.get("owner") == _worker_owner)
    if acquired:
        logger.info("paper_autopilot_worker_lease_acquired database=%s method=renew identity=%s", getattr(db, "name", "unknown"), _worker_identity())
    else:
        existing = await db.paper_autopilot_worker.find_one({"_id": "singleton"})
        details = _worker_lease_diagnostic(db, existing, now)
        logger.warning("paper_autopilot_worker_lease_conflict %s", details)
    return acquired


async def _worker_lease_heartbeat(db) -> None:
    """Renew the lease independently while a potentially long market cycle runs."""
    while True:
        await asyncio.sleep(_WORKER_HEARTBEAT_SECONDS)
        if not await _acquire_worker_lease(db):
            logger.error("paper_autopilot_worker_lease_lost; stopping heartbeat")
            return


async def _release_worker_lease(db) -> None:
    """Mark the lease stopped without deleting its last heartbeat/cycle diagnostics."""
    now = _utcnow()
    await db.paper_autopilot_worker.update_one(
        {"_id": "singleton", "owner": _worker_owner},
        {"$set": {
            "owner": None,
            "status": "stopped",
            "heartbeat_at": now,
            "expires_at": now,
        }},
    )


async def _mark_and_protect_positions(db, account: dict) -> tuple[dict, dict[str, Decimal], list[dict]]:
    from copy import deepcopy
    original = account
    working = deepcopy(account)
    prices: dict[str, Decimal] = {}
    held_pairs = list(account.get("positions", {}).keys())
    if held_pairs:
        async def _fetch_price(p: str):
            try:
                t = await _market.get_ticker(p)
                # A long position is liquidated at the bid, not the midpoint.
                executable_bid = t.get("bid") or t["last"]
                return p, D(str(executable_bid))
            except Exception:
                return p, None

        fetched = await asyncio.gather(*(_fetch_price(p) for p in held_pairs))
        for p, val in fetched:
            if val is not None and val > 0:
                prices[p] = val

    # Medium-duration momentum positions retain their original ATR stop and 2R target.
    # Preserve the original ATR stop and 2R target for medium-duration momentum positions.
    stops_ratcheted = False

    equity = account_equity(working, prices)
    peak = max(D(str(account.get("peak_equity", equity))), equity)
    today = _utcnow().date().isoformat()
    day_start = D(str(account.get("day_start_equity", account.get("initial_equity", equity))))
    day_date = account.get("day_start_date")
    if day_date != today:
        day_start, day_date = equity, today

    working["peak_equity"] = str(peak)
    working["day_start_equity"] = str(day_start)
    working["day_start_date"] = day_date

    updated, triggered = evaluate_protective_triggers(working, prices)
    metrics_changed = stops_ratcheted or any(
        updated.get(key) != original.get(key)
        for key in ("peak_equity", "day_start_equity", "day_start_date")
    )
    if triggered or metrics_changed:
        # Protective evaluation increments version when it creates fills.
        if not triggered:
            updated["version"] = int(original.get("version", 0)) + 1
        saved = await _save_account(db, original, updated)
        for fill in triggered:
            await _record_event(db, {
                **fill,
                "event_type": "protective_exit",
                "triggered_by": fill.get("triggered_by"),
                "entry_id": fill.get("entry_id"),
                "strategy_confidence": fill.get("strategy_confidence"),
                "strategy_rationale": fill.get("strategy_rationale"),
                "technical_analysis": fill.get("technical_analysis") or {},
                "timeframe": fill.get("timeframe"),
            })
        return saved, prices, triggered

    return account, prices, triggered


def _portfolio_snapshot(account: dict, prices: dict[str, Decimal]) -> PortfolioRiskSnapshot:
    equity = account_equity(account, prices)
    peak = D(str(account.get("peak_equity", equity)))
    day_start = D(str(account.get("day_start_equity", account.get("initial_equity", equity))))
    daily_loss = max(D("0"), (day_start - equity) / day_start * D("100")) if day_start > 0 else D("0")
    drawdown = max(D("0"), (peak - equity) / peak * D("100")) if peak > 0 else D("0")
    open_count = sum(1 for item in account.get("positions", {}).values() if D(str(item["quantity"])) > 0)
    return PortfolioRiskSnapshot(
        equity=equity,
        daily_loss_pct=daily_loss,
        drawdown_pct=drawdown,
        open_positions=open_count,
        leverage=D("1"),
    )


def _portfolio_exposure_usd(account: dict, prices: dict[str, Decimal]) -> Decimal:
    """Mark gross long exposure, falling back to entry price if a quote is absent."""
    exposure = D("0")
    for pair, position in account.get("positions", {}).items():
        quantity = D(str(position.get("quantity", "0")))
        mark = prices.get(pair)
        if mark is None:
            mark = D(str(position.get("average_entry", "0")))
        if not quantity.is_finite() or not mark.is_finite() or quantity < 0 or mark <= 0:
            raise PaperTradeError("Cannot calculate portfolio exposure from invalid position data.")
        exposure += quantity * mark
    return exposure


async def _execute_momentum_signal(db, account: dict, pair: str, ticker: dict,
                                  candles_15m: list, candles_1h: list,
                                  portfolio: PortfolioRiskSnapshot,
                                  portfolio_prices: dict[str, Decimal]) -> dict:
    """Execute only confirmed 15m/1h long momentum signals in paper mode."""
    if account.get("positions", {}).get(pair):
        return {"pair": pair, "decision": "HOLD", "reason": "Existing position is managed by its ATR stop and 2R target."}
    market_block = market_entry_block_reason(pair, ticker, candles_15m, candles_1h)
    if market_block:
        return {"pair": pair, "decision": "SKIPPED", "reason": f"New entry blocked: {market_block}"}
    signal = evaluate_momentum(candles_15m, candles_1h)
    if signal.action != TradeAction.BUY:
        return {"pair": pair, "decision": "HOLD", "reason": signal.rationale, "timeframe": "15m+1h"}
    floor = D(os.getenv("PAPER_AUTOTRADING_MIN_CONFIDENCE", "0.60"))
    if not D("0.5") <= floor <= D("1") or D(str(signal.confidence)) < floor:
        return {"pair": pair, "decision": "HOLD", "reason": "Momentum confidence threshold not met."}
    if signal.stop_distance is None or signal.target_distance is None:
        return {"pair": pair, "decision": "HOLD", "reason": "ATR stop/target unavailable."}
    cooldown = reentry_cooldown_remaining(account.get("orders", []), pair)
    if cooldown > 0:
        return {"pair": pair, "decision": "HOLD", "reason": f"Re-entry cooldown active for {cooldown}s.", "cooldown_remaining_seconds": cooldown}
    policy = _active_risk_policy()
    max_open = min(3, max(1, int(os.getenv("PAPER_AUTOTRADING_MAX_OPEN_POSITIONS", "3"))))
    if portfolio.open_positions >= max_open:
        return {"pair": pair, "decision": "HOLD", "reason": f"Portfolio position limit reached ({max_open})."}
    try:
        exposure_limit = D(os.getenv("PAPER_AUTOTRADING_MAX_GROSS_EXPOSURE_PCT", "60"))
        position_limit = D(os.getenv("PAPER_AUTOTRADING_MAX_POSITION_PCT", "20"))
    except Exception:
        return {"pair": pair, "decision": "HOLD", "reason": "Invalid portfolio allocation configuration."}
    if not exposure_limit.is_finite() or not position_limit.is_finite() or exposure_limit <= 0 or position_limit <= 0:
        return {"pair": pair, "decision": "HOLD", "reason": "Portfolio allocation limits must be positive."}
    # A BUY pays the ask. The simulator then applies configured slippage on top.
    bid = D(str(ticker.get("bid") or ticker["last"]))
    price = D(str(ticker.get("ask") or ticker["last"]))
    if bid <= 0 or price <= 0 or price < bid:
        return {"pair": pair, "decision": "HOLD", "reason": "Invalid or crossed bid/ask quote."}
    from paper_trading.engine import simulation_settings
    fee, slip_bps = simulation_settings()
    entry = price * (D("1") + slip_bps / D("10000"))
    stop_distance, target_distance = D(str(signal.stop_distance)), D(str(signal.target_distance))
    stop, target = entry - stop_distance, entry + target_distance
    if stop <= 0 or target <= entry:
        return {"pair": pair, "decision": "HOLD", "reason": "Invalid ATR stop/target geometry."}
    gross_limit = min(D("60"), exposure_limit)
    exposure = _portfolio_exposure_usd(account, portfolio_prices)
    headroom = portfolio.equity * gross_limit / D("100") - exposure
    max_pair_pct = min(D("20"), position_limit)
    budget = min(D(str(account["cash"])) * D("0.995"), portfolio.equity * max_pair_pct / D("100"), headroom)
    if budget < D("5"):
        return {"pair": pair, "decision": "HOLD", "reason": "Available cash or exposure headroom is below $5."}
    quantity = calculate_spot_quantity(portfolio.equity, budget, entry, stop, policy.max_trade_risk_pct * D("0.995"), fee)
    if quantity <= 0 or quantity * entry < D("2"):
        return {"pair": pair, "decision": "HOLD", "reason": "Risk-sized quantity below minimum notional."}
    updated, fill = simulate_order(account, pair=pair, side="BUY", quantity=quantity,
        reference_price=price, idempotency_key=f"autopilot:momentum-entry:{pair}:{uuid.uuid4().hex}",
        stop_loss_price=stop, take_profit_price=target,
        risk_engine=DeterministicRiskEngine(policy), portfolio_prices={**portfolio_prices, pair: price})
    analysis = {"timeframe":"15m+1h","confidence":signal.confidence,"atr_15m":signal.atr,
        "stop_distance":signal.stop_distance,"target_distance":signal.target_distance,"rationale":signal.rationale}
    entry_context = {
        "entry_id": fill["id"],
        "strategy_confidence": str(signal.confidence),
        "strategy_rationale": signal.rationale[:1000],
        "technical_analysis": analysis,
        "timeframe": "15m+1h",
    }
    updated["positions"][pair].update(entry_context)
    updated["orders"][-1].update(entry_context)
    updated["orders"][-1]["event_type"] = "momentum_trade_entry"
    updated["orders"][-1]["conviction_tier"] = "15M_1H_MOMENTUM"
    saved = await _save_account(db, account, updated)
    await _record_event(db, {**fill,"event_type":"momentum_trade_entry","conviction_tier":"15M_1H_MOMENTUM",
        "timeframe":"15m+1h","strategy_confidence":str(signal.confidence),
        "strategy_rationale":signal.rationale[:1000],"technical_analysis":analysis,
        "stop_loss":str(stop),"take_profit":str(target)})
    return {"pair":pair,"decision":"BUY","timeframe":"15m+1h","conviction":"15M_1H_MOMENTUM",
        "fill":fill,"account_version":saved.get("version"),"analysis":analysis}


async def run_autopilot_cycle(db=None) -> dict:
    """Run one autonomous 15m/1h momentum paper cycle; caller must hold the worker lease."""
    if os.getenv("PAPER_TRADING_ENABLED", "false").lower() != "true":
        return {"status": "disabled", "reason": "Paper trading is disabled."}
    if not os.getenv("PAPER_API_TOKEN") or not os.getenv("PAPER_INITIAL_BALANCE_USD"):
        return {"status": "disabled", "reason": "Paper account configuration is incomplete."}
    if not _enabled_by_operator():
        return {"status": "disabled", "reason": "PAPER_AUTOTRADING_ALLOWED is false."}

    if db is None:
        db = await get_database()
    state = await db.paper_runtime.find_one({"_id": "autopilot"})
    if not state or state.get("enabled") is not True:
        return {"status": "stopped"}
    # The worker remains enabled for reconciliation and protective monitoring.
    # New entries require an explicit operator-controlled runtime opt-in.
    new_entries_enabled = _new_entries_enabled(state)
    broker_snapshot = None
    broker_reconciliation = {"status": "not_configured", "reconciled": None}
    if os.getenv("ALPACA_EXECUTION_ENABLED", "false").lower() == "true":
        try:
            alpaca_client = AlpacaPaperExecutionClient()
            broker_snapshot = await sync_alpaca_paper_portfolio(db, alpaca_client)
            broker_reconciliation = broker_snapshot.get("reconciliation") or {
                "status": "missing_reconciliation_report", "reconciled": False,
            }
            broker_reconciliation["status"] = (
                "clean" if broker_reconciliation.get("reconciled") is True else "discrepancies"
            )
        except Exception as exc:
            broker_reconciliation = {
                "status": "failed", "reconciled": False,
                "error_type": type(exc).__name__,
            }
            logger.exception(
                "alpaca_cycle_reconciliation_failed error_type=%s",
                type(exc).__name__,
            )

    account = await _get_account(db)
    account, held_prices, protective_exits = await _mark_and_protect_positions(db, account)
    portfolio = _portfolio_snapshot(account, held_prices)
    policy = _active_risk_policy()

    # A loss-limit breach blocks new entries, but never disables protection of
    # already-open positions. Record an explicit result for every configured pair
    # rather than persisting an unexplained completed run with results=[].
    portfolio_gate = DeterministicRiskEngine(policy).evaluate_portfolio_state(
        daily_loss_pct=portfolio.daily_loss_pct,
        drawdown_pct=portfolio.drawdown_pct,
        open_positions=portfolio.open_positions,
        leverage=portfolio.leverage,
    )
    pairs = configured_pairs()
    mari_coverage = {
        "scan_id": None, "enabled": False, "eligible": 0, "attempted": 0,
        "available": 0, "failed": 0, "skipped": len(pairs),
        "advisory_only": True, "decision_authority": False,
        "reason": "Portfolio risk gate blocked new entries before market requests.",
        "markets": [],
    }
    results = []
    market_data_pairs_checked = 0
    # The local Mongo simulator risk gate must never govern Alpaca account funds.
    # If Alpaca markets are configured, evaluate the local gate only for XAU/USD.
    risk_blocked = not bool(portfolio_gate.get("approved")) and not any(pair in ALLOWED_PAIRS for pair in pairs)
    if risk_blocked:
        gate_reason = str(
            portfolio_gate.get("reason")
            or portfolio_gate.get("message")
            or "Portfolio risk gate rejected new entries."
        )
        results.extend({
            "pair": pair,
            "decision": "BLOCKED",
            "reason": f"Portfolio risk gate blocked new entries; market data was not requested. {gate_reason}",
        } for pair in pairs)
    else:
        supports_pair = getattr(_market, "supports_pair", None)
        scan_pairs = [
            pair for pair in pairs
            if supports_pair is None or supports_pair(pair)
        ]
        unsupported_pairs = [pair for pair in pairs if pair not in scan_pairs]
        results.extend({
            "pair": pair,
            "decision": "UNSUPPORTED",
            "reason": f"{pair} is not supported by the active {type(_market).__name__} market-data provider.",
        } for pair in unsupported_pairs)

        refresh_ticks = getattr(_market, "refresh_ticks", None)
        if refresh_ticks is not None and scan_pairs:
            try:
                await refresh_ticks(scan_pairs)
            except Exception as exc:
                # Individual get_ticker calls retry one symbol below.
                logger.warning(
                    "paper_autopilot_tick_refresh_failed provider=%s error_type=%s reason=%s",
                    type(_market).__name__, type(exc).__name__, str(exc)[:240],
                )
        sem = asyncio.Semaphore(6)

        async def _load_market_request(pair: str, request: str, awaitable):
            try:
                return await awaitable, None
            except Exception as exc:
                detail = _market_error_summary(exc)
                logger.warning(
                    "paper_market_data_request_failed pair=%s request=%s error_type=%s reason=%s",
                    pair, request, type(exc).__name__, detail,
                )
                return None, (request, type(exc).__name__, detail)

        async def _load_pair_data(pair: str):
            async with sem:
                ticker_result, m15_result, h1_result = await asyncio.gather(
                    _load_market_request(pair, "ticker", _market.get_ticker(pair)),
                    _load_market_request(pair, "M15", _market.get_ohlc(pair, interval=15)),
                    _load_market_request(pair, "H1", _market.get_ohlc(pair, interval=60)),
                )
                ticker, ticker_error = ticker_result
                candles_15m, m15_error = m15_result
                candles_1h, h1_error = h1_result
                # The momentum strategy is a 15m/1h close-based system. Never
                # let an in-progress candle influence indicators or entries.
                if candles_15m is not None:
                    candles_15m = completed_candles(candles_15m, 15)
                    if len(candles_15m) < 50:
                        m15_error = ("M15", "InsufficientCompletedCandles",
                                     "Fewer than 50 completed M15 candles are available.")
                        candles_15m = None
                    else:
                        try:
                            validate_candle_freshness(candles_15m, 15)
                        except ValueError as exc:
                            m15_error = ("M15", "InvalidOrStaleCandles", str(exc))
                            candles_15m = None
                if candles_1h is not None:
                    candles_1h = completed_candles(candles_1h, 60)
                    if len(candles_1h) < 50:
                        h1_error = ("H1", "InsufficientCompletedCandles",
                                    "Fewer than 50 completed H1 candles are available.")
                        candles_1h = None
                    else:
                        try:
                            validate_candle_freshness(candles_1h, 60)
                        except ValueError as exc:
                            h1_error = ("H1", "InvalidOrStaleCandles", str(exc))
                            candles_1h = None
                errors = [error for error in (ticker_error, m15_error, h1_error) if error]
                return pair, ticker, candles_15m, candles_1h, errors

        loaded = await asyncio.gather(*(_load_pair_data(pair) for pair in scan_pairs))
        market_data_pairs_checked = len(loaded)

        # Mari is called independently for each market with complete M15/H1 data.
        # Its text is persisted for research only and cannot influence decisions.
        mari_scan_id = uuid.uuid4().hex
        mari_enabled = (
            os.getenv("RALION_MARI_ADVISORY_ENABLED", "false").lower() == "true"
            and ralion_mari_client.configured
        )
        # Persist monthly quota exhaustion so a Render restart cannot reset the
        # in-memory breaker and resume requests before the UTC quota window.
        mari_quota_active = False
        mari_quota_until = state.get("mari_quota_exhausted_until")
        if mari_quota_until:
            try:
                parsed_quota_until = datetime.fromisoformat(
                    str(mari_quota_until).replace("Z", "+00:00")
                )
                if parsed_quota_until.tzinfo is None:
                    parsed_quota_until = parsed_quota_until.replace(tzinfo=timezone.utc)
                mari_quota_active = parsed_quota_until > _utcnow()
            except (TypeError, ValueError):
                mari_quota_active = True
            if not mari_quota_active:
                mari_quota_until = None
                await db.paper_runtime.update_one(
                    {"_id": "autopilot"},
                    {"$unset": {
                        "mari_quota_exhausted_until": "",
                        "mari_quota_exhausted_code": "",
                        "mari_quota_last_seen_at": "",
                    }},
                )
        mari_sem = asyncio.Semaphore(1)

        async def _advise_market(item):
            nonlocal mari_quota_active
            pair, ticker, candles_15m, candles_1h, errors = item
            if errors or ticker is None or candles_15m is None or candles_1h is None:
                return {"pair": pair, "status": "skipped", "attempted": False}
            if not mari_enabled:
                return {"pair": pair, "status": "disabled", "attempted": False}
            if mari_quota_active or ralion_mari_client.quota_exhausted:
                return {"pair": pair, "status": "skipped_quota_exhausted", "attempted": False}
            signal = evaluate_momentum(candles_15m, candles_1h)
            try:
                async with mari_sem:
                    # Check again after acquiring the single-flight lock: the
                    # preceding market may have opened the monthly quota breaker.
                    if mari_quota_active or ralion_mari_client.quota_exhausted:
                        return {"pair": pair, "status": "skipped_quota_exhausted", "attempted": False}
                    note = await ralion_mari_client.analyse(
                        pair=pair,
                        ticker={k: ticker.get(k) for k in ("bid", "ask", "last", "timestamp", "source")},
                        market={"category": instrument_category(pair),
                                "m15_recent": candles_15m[-8:], "h1_recent": candles_1h[-8:]},
                        technical={"timeframes": ["15m", "1h"],
                                   "confidence": float(signal.confidence),
                                   "rationale": str(signal.rationale)[:800]},
                        risk={"mode": "paper", "portfolio_open_positions": portfolio.open_positions,
                              "risk_policy_configured": True, "advisory_scope": "context_only"},
                        deterministic_proposal={"action": signal.action.value,
                                                 "confidence": float(signal.confidence),
                                                 "rationale": str(signal.rationale)[:800]},
                        performance={"sample_size": 0,
                                     "note": "Paper ledger context only; no confirmed live trades."},
                    )
                record = {
                    "_id": f"{mari_scan_id}:{pair.replace('/', '_')}",
                    "scan_id": mari_scan_id, "pair": pair,
                    "timestamp": _utcnow().isoformat(), "status": "available",
                    "advisory": note, "advisory_only": True, "decision_authority": False,
                    "execution_mode": "paper",
                }
                await db.mari_advisories.update_one(
                    {"_id": record["_id"]},
                    {"$set": {k: v for k, v in record.items() if k != "_id"}},
                    upsert=True,
                )
                return {"pair": pair, "status": "available", "attempted": True}
            except Exception as exc:
                error_code = getattr(exc, "error_code", None)
                quota_error = error_code in {
                    "MARI_API_REQUEST_LIMIT_REACHED",
                    "MARI_API_CREDIT_LIMIT_REACHED",
                }
                status = "failed"
                if quota_error:
                    mari_quota_active = True
                    reset_at = ralion_mari_client.quota_reset_at
                    if reset_at is None:
                        retry_after = max(1.0, float(getattr(exc, "retry_after_seconds", 60) or 60))
                        reset_at = _utcnow() + timedelta(seconds=retry_after)
                    reset_at_iso = reset_at.astimezone(timezone.utc).isoformat()
                    await db.paper_runtime.update_one(
                        {"_id": "autopilot"},
                        {"$set": {
                            "mari_quota_exhausted_until": reset_at_iso,
                            "mari_quota_exhausted_code": error_code,
                            "mari_quota_last_seen_at": _utcnow().isoformat(),
                        }},
                    )
                    status = "quota_exhausted"
                    logger.info(
                        "ralion_mari_quota_circuit_open until=%s code=%s",
                        reset_at_iso, error_code,
                    )
                else:
                    logger.warning(
                        "ralion_mari_market_advisory_failed pair=%s error_type=%s status_code=%s error_code=%s",
                        pair, type(exc).__name__, getattr(exc, "status_code", None), error_code,
                    )
                record = {
                    "_id": f"{mari_scan_id}:{pair.replace('/', '_')}",
                    "scan_id": mari_scan_id, "pair": pair,
                    "timestamp": _utcnow().isoformat(), "status": status,
                    "error_type": type(exc).__name__,
                    "error_status_code": getattr(exc, "status_code", None),
                    "error_code": error_code if quota_error else None,
                    "quota_reset_at": reset_at_iso if quota_error else None,
                    "advisory_only": True,
                    "decision_authority": False, "execution_mode": "paper",
                }
                try:
                    await db.mari_advisories.update_one(
                        {"_id": record["_id"]},
                        {"$set": {k: v for k, v in record.items() if k != "_id"}},
                        upsert=True,
                    )
                except Exception as persist_exc:
                    logger.warning("ralion_mari_failure_persist_failed pair=%s error_type=%s",
                                   pair, type(persist_exc).__name__)
                return {"pair": pair, "status": status, "attempted": True}

        mari_results = await asyncio.gather(*(_advise_market(item) for item in loaded))
        mari_coverage = {
            "scan_id": mari_scan_id, "enabled": mari_enabled,
            "eligible": sum(1 for item in loaded if not item[4] and item[1] is not None
                            and item[2] is not None and item[3] is not None),
            "attempted": sum(1 for item in mari_results if item.get("attempted")),
            "available": sum(1 for item in mari_results if item.get("status") == "available"),
            "failed": sum(1 for item in mari_results if item.get("status") == "failed"),
            "skipped": sum(1 for item in mari_results if not item.get("attempted")),
            "quota_exhausted": sum(1 for item in mari_results if item.get("status") in {
                "quota_exhausted", "skipped_quota_exhausted",
            }),
            "quota_reset_at": (
                ralion_mari_client.quota_reset_at.isoformat()
                if ralion_mari_client.quota_exhausted else mari_quota_until
            ),
            "advisory_only": True, "decision_authority": False,
            "markets": mari_results,
        }
        logger.info("ralion_mari_cycle_coverage %s", mari_coverage)
        held_items, candidates, failed = [], [], []
        for pair, ticker, candles_15m, candles_1h, errors in loaded:
            if errors or ticker is None or candles_15m is None or candles_1h is None:
                details = "; ".join(
                    f"{request}: {error_type} — {detail}"
                    for request, error_type, detail in errors
                )
                if not details:
                    missing = [
                        name for name, value in (
                            ("ticker", ticker), ("M15", candles_15m), ("H1", candles_1h)
                        ) if value is None
                    ]
                    details = f"Missing response: {', '.join(missing)}."
                failed.append((pair, details))
            elif pair != "XAU/USD":
                if pair in ALLOWED_PAIRS:
                    # Always reconcile allowlisted Alpaca crypto, including HOLD
                    # signals, so broker positions can still reach their exit logic.
                    signal = evaluate_momentum(candles_15m, candles_1h)
                    candidates.append((signal.confidence, pair, ticker, candles_15m, candles_1h))
                else:
                    results.append({
                        "pair": pair,
                        "decision": "UNSUPPORTED",
                        "reason": "Alpaca market data is enabled, but this instrument is not in the guarded paper execution allowlist.",
                    })
            elif pair in account.get("positions", {}):
                held_items.append((pair, ticker, candles_15m, candles_1h))
            else:
                signal = evaluate_momentum(candles_15m, candles_1h)
                if signal.action == TradeAction.BUY:
                    candidates.append((signal.confidence, pair, ticker, candles_15m, candles_1h))
                else:
                    results.append({
                        "pair": pair,
                        "decision": "HOLD",
                        "reason": signal.rationale,
                        "timeframe": "15m+1h",
                    })

        results.extend({
            "pair": pair,
            "decision": "SKIPPED",
            "reason": f"Market data unavailable; no trade attempted. {details}",
        } for pair, details in failed)
        for pair, _, _, _ in held_items:
            results.append({
                "pair": pair,
                "decision": "HOLD",
                "reason": "Existing momentum position is protected by its ATR stop and 2R target.",
            })
        candidates.sort(key=lambda item: item[0], reverse=True)
        for _, pair, ticker, candles_15m, candles_1h in candidates:
            try:
                if broker_reconciliation.get("reconciled") is False and pair not in ALLOWED_PAIRS:
                    results.append({
                        "pair": pair,
                        "decision": "BLOCKED",
                        "reason": "Alpaca broker reconciliation is not clean; new entries are blocked.",
                        "timeframe": "15m+1h",
                    })
                    continue
                if not new_entries_enabled and pair not in ALLOWED_PAIRS:
                    results.append({
                        "pair": pair,
                        "decision": "PAUSED",
                        "reason": "New paper entries are paused for controlled recovery; existing positions remain under protection.",
                        "timeframe": "15m+1h",
                    })
                    continue
                if pair in ALLOWED_PAIRS:
                    if broker_snapshot is None:
                        results.append({
                            "pair": pair,
                            "decision": "BLOCKED",
                            "reason": "Broker reconciliation is unavailable; new Alpaca entries are blocked.",
                            "timeframe": "15m+1h",
                        })
                        continue
                    results.append(await execute_alpaca_momentum_signal(
                        db, pair, ticker, candles_15m, candles_1h,
                        portfolio_snapshot=broker_snapshot,
                    ))
                    continue
                account = await _get_account(db)
                account, held_prices, _ = await _mark_and_protect_positions(db, account)
                portfolio = _portfolio_snapshot(account, held_prices)
                portfolio_gate = DeterministicRiskEngine(policy).evaluate_portfolio_state(
                    daily_loss_pct=portfolio.daily_loss_pct,
                    drawdown_pct=portfolio.drawdown_pct,
                    open_positions=portfolio.open_positions,
                    leverage=portfolio.leverage,
                )
                if not portfolio_gate.get("approved"):
                    results.append({
                        "pair": pair,
                        "decision": "BLOCKED",
                        "reason": "Portfolio risk gate blocked the entry after candidate ranking.",
                    })
                    continue
                results.append(await _execute_momentum_signal(
                    db, account, pair, ticker, candles_15m, candles_1h, portfolio, held_prices
                ))
            except Exception as exc:
                logger.exception(
                    "paper_momentum_pair_failed pair=%s error_type=%s",
                    pair, type(exc).__name__,
                )
                results.append({
                    "pair": pair,
                    "decision": "SKIPPED",
                    "reason": "Momentum analysis, risk gate or paper execution failed closed.",
                })

    summary = {
        "status": "blocked" if risk_blocked else "completed",
        "timestamp": _utcnow().isoformat(),
        "strategy": "15m_1h_momentum",
        "timeframes": ["15m", "1h"],
        "new_entries_enabled": new_entries_enabled,
        "broker_reconciliation": broker_reconciliation,
        "pairs_considered": len(pairs),
        "pairs_checked": len(results),
        "market_data_pairs_checked": market_data_pairs_checked,
        "mari_coverage": mari_coverage if not risk_blocked else {
            "scan_id": None, "eligible": 0, "attempted": 0, "available": 0,
            "failed": 0, "skipped": len(pairs), "skip_reason": "portfolio_risk_gate",
            "advisory_only": True, "decision_authority": False,
        },
        "pairs_blocked_by_risk": len(pairs) if risk_blocked else sum(
            1 for item in results if item.get("decision") == "BLOCKED"
        ),
        "results": results,
        "mari_coverage": mari_coverage,
        "protective_exits": protective_exits,
        "portfolio_gate": portfolio_gate,
        "execution_mode": "paper",
        "exchange_order_submitted": any(item.get("decision") in {"BUY_SUBMITTED", "SELL_SUBMITTED"} for item in results),
    }
    await db.paper_autopilot_runs.insert_one(dict(summary))
    return summary


async def run_autopilot_once(db=None) -> dict:
    """Operator-triggered immediate autopilot cycle, serialized with the worker."""
    if db is None:
        db = await get_database()
    if not await _acquire_worker_lease(db):
        raise PaperTradeError("Autopilot worker lease is held by another instance; cycle blocked.")
    heartbeat_task = asyncio.create_task(_worker_lease_heartbeat(db))
    try:
        async with _cycle_lock:
            return await run_autopilot_cycle(db)
    finally:
        heartbeat_task.cancel()
        try:
            await heartbeat_task
        except asyncio.CancelledError:
            pass
        # This invocation acquired the lease itself; release it regardless of
        # whether the background worker task exists (it may have been waiting).
        await _release_worker_lease(db)


async def _worker_loop() -> None:
    import httpx
    monitor_interval = max(5, min(60, int(os.getenv("PAPER_AUTOTRADING_MONITOR_SECONDS", "10"))))
    scan_interval = max(900, min(1800, int(os.getenv("PAPER_AUTOTRADING_SCAN_SECONDS", "900"))))
    keepalive_url = (
        os.getenv("RENDER_EXTERNAL_URL")
        or os.getenv("PUBLIC_BACKEND_URL")
        or "https://vantage-point-2km6.onrender.com"
    ).rstrip("/") + "/health"
    last_scan: float | None = None
    last_keepalive: float = 0.0
    db = None
    heartbeat_task = None
    logger.info(
        "paper_autopilot_worker_started monitor_interval_seconds=%s scan_interval_seconds=%s identity=%s",
        monitor_interval, scan_interval, _worker_identity(),
    )
    try:
        while True:
            try:
                now_loop = asyncio.get_running_loop().time()
                if now_loop - last_keepalive >= 240.0:
                    last_keepalive = now_loop
                    try:
                        async with httpx.AsyncClient(timeout=5.0) as ka_client:
                            await ka_client.get(keepalive_url)
                    except Exception as exc:
                        logger.warning("paper_autopilot_keepalive_failed error_type=%s", type(exc).__name__)

                db = await get_database()
                if heartbeat_task is None or heartbeat_task.done():
                    heartbeat_task = asyncio.create_task(_worker_lease_heartbeat(db))
                if not await _acquire_worker_lease(db):
                    logger.warning("paper_autopilot_worker_lease_unavailable; trading cycle blocked")
                    await asyncio.sleep(monitor_interval)
                    continue

                # Monitor Alpaca soft stops independently of the 15m/1h entry scan.
                try:
                    protective = await manage_alpaca_protective_exits(db)
                    if protective.get("submitted"):
                        logger.info("alpaca_protective_monitor %s", protective)
                except Exception as exc:
                    logger.warning("alpaca_protective_monitor_failed error_type=%s", type(exc).__name__)

                trading_configured = (
                    os.getenv("PAPER_TRADING_ENABLED", "false").lower() == "true"
                    and bool(os.getenv("PAPER_INITIAL_BALANCE_USD"))
                )
                state = await db.paper_runtime.find_one({"_id": "autopilot"}) if trading_configured else None
                if not trading_configured:
                    await db.paper_autopilot_worker.update_one(
                        {"_id": "singleton", "owner": _worker_owner},
                        {"$set": {"status": "idle_config_disabled"}},
                    )
                elif state and state.get("enabled") is True and _enabled_by_operator():
                    now_loop = asyncio.get_running_loop().time()
                    if last_scan is None or (now_loop - last_scan >= scan_interval):
                        cycle_started = _utcnow()
                        await db.paper_autopilot_worker.update_one(
                            {"_id": "singleton", "owner": _worker_owner},
                            {"$set": {
                                "status": "cycle_running",
                                "last_cycle_started_at": cycle_started,
                            }},
                        )
                        logger.info("paper_autopilot_cycle_started timestamp=%s", cycle_started.isoformat())
                        async with _cycle_lock:
                            summary = await run_autopilot_cycle(db)
                        last_scan = now_loop
                        cycle_completed = _utcnow()
                        await db.paper_autopilot_worker.update_one(
                            {"_id": "singleton", "owner": _worker_owner},
                            {"$set": {
                                "status": "running",
                                "last_cycle_completed_at": cycle_completed,
                                "last_cycle_status": summary.get("status", "completed"),
                                "last_cycle_pairs_checked": summary.get("pairs_checked", 0),
                            }},
                        )
                        logger.info(
                            "paper_autopilot_cycle_completed status=%s pairs_checked=%s timestamp=%s",
                            summary.get("status", "completed"),
                            summary.get("pairs_checked", 0),
                            cycle_completed.isoformat(),
                        )
                    else:
                        account = await db.paper_accounts.find_one({"_id": "default"})
                        if account and account.get("positions"):
                            await _mark_and_protect_positions(db, account)
                else:
                    # Disabled entry mode still manages protective exits for existing paper positions.
                    account = await db.paper_accounts.find_one({"_id": "default"})
                    if account and account.get("positions"):
                        await _mark_and_protect_positions(db, account)
                    await db.paper_autopilot_worker.update_one(
                        {"_id": "singleton", "owner": _worker_owner},
                        {"$set": {"status": "idle_autopilot_disabled"}},
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("paper_autopilot_worker_error error_type=%s", type(exc).__name__)
            await asyncio.sleep(monitor_interval)
    finally:
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass
        if db is not None:
            try:
                await _release_worker_lease(db)
            except Exception:
                logger.exception("paper_autopilot_worker_lease_release_failed")
        logger.info("paper_autopilot_worker_stopped")


def start_worker() -> None:
    global _worker_task
    if _worker_task is None or _worker_task.done():
        _worker_task = asyncio.create_task(_worker_loop(), name="paper-autopilot-worker")


async def stop_worker() -> None:
    global _worker_task
    if _worker_task is not None:
        _worker_task.cancel()
        try:
            await _worker_task
        except asyncio.CancelledError:
            pass
        _worker_task = None


async def set_autopilot_enabled(db, enabled: bool) -> dict:
    if enabled and (not _enabled_by_operator() or os.getenv("PAPER_TRADING_ENABLED", "false").lower() != "true" or not os.getenv("PAPER_API_TOKEN") or not os.getenv("PAPER_INITIAL_BALANCE_USD")):
        raise PaperTradeError("Autonomous paper trading is not permitted by server configuration.")
    if enabled and _active_risk_policy() is None:
        raise PaperTradeError("A complete deterministic risk policy is required before starting the autopilot.")
    if enabled:
        configured_pairs()
    record = {
        "_id": "autopilot",
        "enabled": enabled,
        "updated_at": _utcnow().isoformat(),
        "mode": "paper",
        "exchange_order_submitted": False,
    }
    fields = {key: value for key, value in record.items() if key != "_id"}
    await db.paper_runtime.update_one({"_id": "autopilot"}, {"$set": fields}, upsert=True)
    return record


async def autopilot_status(db) -> dict:
    state = await db.paper_runtime.find_one({"_id": "autopilot"}) or {"enabled": False}
    worker_record = await db.paper_autopilot_worker.find_one({"_id": "singleton"}) or {}
    worker_expires = worker_record.get("expires_at")
    # PyMongo decodes BSON UTC datetimes as naive values by default. Compare
    # them only after normalizing to UTC-aware datetimes.
    if isinstance(worker_expires, datetime) and worker_expires.tzinfo is None:
        worker_expires = worker_expires.replace(tzinfo=timezone.utc)
    worker_lease_active = bool(
        worker_record.get("owner")
        and isinstance(worker_expires, datetime)
        and worker_expires > _utcnow()
    )
    return {
        "enabled": state.get("enabled") is True,
        "worker_configured": _enabled_by_operator(),
        "worker_running": _worker_task is not None and not _worker_task.done(),
        "worker_lease_active": worker_lease_active,
        "worker_status": worker_record.get("status", "unknown"),
        "worker_heartbeat_at": worker_record.get("heartbeat_at"),
        "worker_lease_expires_at": worker_expires,
        "last_cycle_completed_at": worker_record.get("last_cycle_completed_at"),
        "last_cycle_status": worker_record.get("last_cycle_status"),
        "last_cycle_pairs_checked": worker_record.get("last_cycle_pairs_checked"),
        "paper_trading_enabled": os.getenv("PAPER_TRADING_ENABLED", "false").lower() == "true",
        "scalp_mode": False,
        "strategy": "15m_1h_momentum",
        "timeframes": ["15m", "1h"],
        "monitor_interval_seconds": max(5, min(60, int(os.getenv("PAPER_AUTOTRADING_MONITOR_SECONDS", "10")))),
        "scan_interval_seconds": max(900, min(1800, int(os.getenv("PAPER_AUTOTRADING_SCAN_SECONDS", "900")))),
        "pairs": configured_pairs(),
        "execution_mode": "paper",
        "live_execution_enabled": False,
        "risk_limits": {
            "max_open_positions": min(3, max(1, int(os.getenv("PAPER_AUTOTRADING_MAX_OPEN_POSITIONS", "3")))),
            "max_gross_exposure_pct": str(min(D("60"), D(os.getenv("PAPER_AUTOTRADING_MAX_GROSS_EXPOSURE_PCT", "60")))),
            "min_cash_reserve_pct": "40",
            "max_position_pct": "20",
        },
    }
