"""Offline, long-only historical replay for Vantage Point's 15m/1h strategy.

The replay is isolated from the paper account, database, broker clients and live
execution. It consumes caller-supplied historical CSV data. Candle timestamps
are UTC epoch seconds at candle OPEN.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from statistics import median
from typing import Any, Iterable

from agents.contracts import TradeAction
from intelligence.quant import analyse_timeframe
from paper_trading.momentum_strategy import evaluate_momentum

OHLC_KEYS = ("open", "high", "low", "close")
BID_ASK_KEYS = tuple(f"{side}_{field}" for side in ("bid", "ask") for field in OHLC_KEYS)
VARIANTS = ("baseline", "adx_macd_confirmation", "low_volatility_guard")


@dataclass(frozen=True)
class ReplayCosts:
    """Explicit friction assumptions. Fee rate applies to each side's notional."""
    fixed_spread: float | None = None
    slippage_bps: float = 0.5
    fee_rate: float = 0.0001

    def validate(self) -> None:
        if self.fixed_spread is not None and (
            not math.isfinite(self.fixed_spread) or self.fixed_spread < 0
        ):
            raise ValueError("fixed_spread must be finite and non-negative.")
        if not math.isfinite(self.slippage_bps) or not 0 <= self.slippage_bps <= 500:
            raise ValueError("slippage_bps must be between 0 and 500.")
        if not math.isfinite(self.fee_rate) or not 0 <= self.fee_rate < 1:
            raise ValueError("fee_rate must be between 0 (inclusive) and 1 (exclusive).")


@dataclass(frozen=True)
class ReplayConfig:
    initial_balance: float = 100.0
    risk_pct: float = 2.0
    max_daily_loss_pct: float = 6.0
    max_drawdown_pct: float = 12.0
    strategy_lookback: int = 120

    def validate(self) -> None:
        if not math.isfinite(self.initial_balance) or self.initial_balance <= 0:
            raise ValueError("initial_balance must be positive and finite.")
        if not math.isfinite(self.risk_pct) or not 0 < self.risk_pct <= 2.0:
            raise ValueError("risk_pct must be greater than 0 and no more than 2%.")
        if not math.isfinite(self.max_daily_loss_pct) or not 0 < self.max_daily_loss_pct <= 100:
            raise ValueError("max_daily_loss_pct must be between 0 and 100.")
        if not math.isfinite(self.max_drawdown_pct) or not 0 < self.max_drawdown_pct <= 100:
            raise ValueError("max_drawdown_pct must be between 0 and 100.")
        if self.strategy_lookback < 60:
            raise ValueError("strategy_lookback must be at least 60 candles.")


def _timestamp(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("Candle timestamp is invalid.")
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            raise ValueError("Candle timestamp is invalid.")
        return int(value)
    if isinstance(value, str):
        raw = value.strip()
        if raw.isdigit():
            return int(raw)
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("Timestamp must be UTC epoch seconds or ISO-8601.") from exc
        if parsed.tzinfo is None:
            raise ValueError("ISO-8601 candle timestamps must include a timezone.")
        return int(parsed.astimezone(timezone.utc).timestamp())
    raise ValueError("Candle timestamp is missing or invalid.")


def validate_history(candles: Iterable[dict], interval_seconds: int, label: str) -> list[dict]:
    if interval_seconds not in (900, 3600):
        raise ValueError("Only 15-minute and 1-hour histories are supported.")
    if not isinstance(candles, (list, tuple)):
        raise ValueError(f"{label} history must be a list.")
    result: list[dict] = []
    previous = None
    for source in candles:
        if not isinstance(source, dict):
            raise ValueError(f"{label} history contains an invalid candle.")
        timestamp = _timestamp(source.get("timestamp"))
        if previous is not None and timestamp <= previous:
            raise ValueError(f"{label} timestamps must be strictly increasing and unique.")
        previous = timestamp
        row = dict(source)
        row["timestamp"] = timestamp
        values = {}
        for key in OHLC_KEYS:
            try:
                value = float(source[key])
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"{label} candle has an invalid {key}.") from exc
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{label} candle {key} must be positive and finite.")
            values[key] = value
        if values["high"] < max(values["open"], values["close"], values["low"]):
            raise ValueError(f"{label} candle has invalid OHLC geometry.")
        if values["low"] > min(values["open"], values["close"], values["high"]):
            raise ValueError(f"{label} candle has invalid OHLC geometry.")
        row.update(values)

        present = [key in source and source[key] not in (None, "") for key in BID_ASK_KEYS]
        if any(present) and not all(present):
            raise ValueError(f"{label} bid/ask candles must provide all bid and ask OHLC fields.")
        if all(present):
            for field in OHLC_KEYS:
                bid = float(source[f"bid_{field}"])
                ask = float(source[f"ask_{field}"])
                if not math.isfinite(bid) or not math.isfinite(ask) or bid <= 0 or ask < bid:
                    raise ValueError(f"{label} bid/ask values are invalid.")
                row[f"bid_{field}"] = bid
                row[f"ask_{field}"] = ask
            for side in ("bid", "ask"):
                side_values = [row[f"{side}_{field}"] for field in OHLC_KEYS]
                if side_values[1] < max(side_values[0], side_values[3], side_values[2]):
                    raise ValueError(f"{label} {side} candle has invalid OHLC geometry.")
                if side_values[2] > min(side_values[0], side_values[3], side_values[1]):
                    raise ValueError(f"{label} {side} candle has invalid OHLC geometry.")

        if source.get("spread") not in (None, ""):
            spread = float(source["spread"])
            if not math.isfinite(spread) or spread < 0:
                raise ValueError(f"{label} candle spread must be finite and non-negative.")
            row["spread"] = spread
        result.append(row)
    if not result:
        raise ValueError(f"{label} history is empty.")
    return result


def _spread_for(candle: dict, costs: ReplayCosts) -> float:
    if all(f"{side}_{field}" in candle for side in ("bid", "ask") for field in OHLC_KEYS):
        return max(0.0, candle["ask_open"] - candle["bid_open"])
    if "spread" in candle:
        return candle["spread"]
    if costs.fixed_spread is None:
        raise ValueError(
            "Historical spread is missing. Supply bid/ask OHLC, a per-candle spread column, "
            "or an explicit fixed_spread assumption."
        )
    return costs.fixed_spread


def _quotes(candle: dict, costs: ReplayCosts) -> dict[str, float]:
    if all(f"{side}_{field}" in candle for side in ("bid", "ask") for field in OHLC_KEYS):
        return {f"{side}_{field}": candle[f"{side}_{field}"] for side in ("bid", "ask") for field in OHLC_KEYS}
    half = _spread_for(candle, costs) / 2.0
    return {
        **{f"bid_{field}": candle[field] - half for field in OHLC_KEYS},
        **{f"ask_{field}": candle[field] + half for field in OHLC_KEYS},
    }


def _slipped(price: float, side: str, costs: ReplayCosts) -> float:
    impact = price * costs.slippage_bps / 10_000.0
    return price + impact if side == "buy" else price - impact


def _completed_hourly(history: list[dict], decision_close_timestamp: int) -> list[dict]:
    return [item for item in history if item["timestamp"] + 3600 <= decision_close_timestamp]


def _candidate_allowed(variant: str, candles_15m: list[dict], candles_1h: list[dict]) -> bool:
    if variant == "baseline":
        return True
    short = analyse_timeframe(candles_15m, "15m")
    long = analyse_timeframe(candles_1h, "1h")
    if short.get("status") != "ready" or long.get("status") != "ready":
        return False
    if variant == "adx_macd_confirmation":
        return (
            (short.get("adx14") or 0) >= 25
            and (short.get("macd_histogram") or 0) > 0
            and (long.get("macd_histogram") or 0) > 0
        )
    if variant == "low_volatility_guard":
        return short.get("volatility_regime") != "high" and long.get("volatility_regime") != "high"
    raise ValueError(f"Unsupported strategy variant: {variant}")


def _exit_reason(position: dict, quotes: dict) -> tuple[str, float] | None:
    """Conservative long-position intrabar resolution; stop wins if both hit."""
    stop, target = position["stop_price"], position["target_price"]
    bid_open, bid_high, bid_low = quotes["bid_open"], quotes["bid_high"], quotes["bid_low"]
    if bid_open <= stop:
        return "stop_loss_gap", bid_open
    if bid_open >= target:
        return "take_profit", target
    if bid_low <= stop:
        return "stop_loss", stop
    if bid_high >= target:
        return "take_profit", target
    return None


def _close_position(position: dict, reference_bid: float, reason: str, timestamp: int,
                    cash: float, costs: ReplayCosts) -> tuple[float, dict]:
    exit_price = _slipped(reference_bid, "sell", costs)
    gross = position["quantity"] * (exit_price - position["entry_price"])
    exit_fee = position["quantity"] * exit_price * costs.fee_rate
    net = gross - position["entry_fee"] - exit_fee
    cash += position["quantity"] * exit_price - exit_fee
    trade = {
        "entry_timestamp": position["entry_timestamp"],
        "exit_timestamp": timestamp,
        "entry_price": round(position["entry_price"], 8),
        "exit_price": round(exit_price, 8),
        "quantity": round(position["quantity"], 8),
        "stop_price": round(position["stop_price"], 8),
        "target_price": round(position["target_price"], 8),
        "exit_reason": reason,
        "gross_pnl": round(gross, 8),
        "fees": round(position["entry_fee"] + exit_fee, 8),
        "net_pnl": round(net, 8),
        "holding_bars": max(1, position["holding_bars"]),
    }
    return cash, trade


def _metrics(trades: list[dict], equity_curve: list[float], initial_balance: float,
             open_position: dict | None) -> dict:
    wins = [item["net_pnl"] for item in trades if item["net_pnl"] > 0]
    losses = [item["net_pnl"] for item in trades if item["net_pnl"] < 0]
    net = sum(item["net_pnl"] for item in trades)
    gross_profit, gross_loss = sum(wins), abs(sum(losses))
    peak, max_drawdown = initial_balance, 0.0
    for equity in equity_curve:
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - equity) / peak * 100.0)
    consecutive = current = 0
    for item in trades:
        if item["net_pnl"] < 0:
            current += 1
            consecutive = max(consecutive, current)
        else:
            current = 0
    ending_equity = equity_curve[-1] if equity_curve else initial_balance
    return {
        "trade_count": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(len(wins) / len(trades) * 100.0, 2) if trades else 0.0,
        "net_profit": round(net, 8),
        "total_return_pct": round((ending_equity / initial_balance - 1.0) * 100.0, 4),
        "ending_equity": round(ending_equity, 8),
        "gross_profit": round(gross_profit, 8),
        "gross_loss": round(gross_loss, 8),
        "profit_factor": round(gross_profit / gross_loss, 4) if gross_loss > 0 else None,
        "expectancy_per_trade": round(net / len(trades), 8) if trades else 0.0,
        "average_win": round(gross_profit / len(wins), 8) if wins else 0.0,
        "average_loss": round(-gross_loss / len(losses), 8) if losses else 0.0,
        "max_drawdown_pct": round(max_drawdown, 4),
        "max_consecutive_losses": consecutive,
        "open_position_at_end": open_position is not None,
    }


def run_replay(
    pair: str,
    candles_15m: list[dict],
    candles_1h: list[dict],
    costs: ReplayCosts,
    config: ReplayConfig = ReplayConfig(),
    variant: str = "baseline",
    entry_start_timestamp: int | None = None,
    entry_end_timestamp: int | None = None,
) -> dict:
    """Signals at a 15m close can fill no earlier than the next bar open."""
    normalized_pair = pair.strip().upper()
    if not normalized_pair or len(normalized_pair) > 32:
        raise ValueError("pair is invalid.")
    if variant not in VARIANTS:
        raise ValueError(f"variant must be one of: {', '.join(VARIANTS)}.")
    costs.validate()
    config.validate()
    m15 = validate_history(candles_15m, 900, "15m")
    h1 = validate_history(candles_1h, 3600, "1h")
    for candle in m15:
        _spread_for(candle, costs)

    cash = config.initial_balance
    position = None
    trades: list[dict] = []
    equity_curve = [cash]
    last_quotes = None
    peak_equity = config.initial_balance
    day_start_equity = config.initial_balance
    current_utc_day = None
    risk_gate_blocks = {"daily_loss": 0, "drawdown": 0}

    for index, candle in enumerate(m15):
        quotes = _quotes(candle, costs)
        last_quotes = quotes
        timestamp = candle["timestamp"]
        utc_day = datetime.fromtimestamp(timestamp, timezone.utc).date().isoformat()
        if utc_day != current_utc_day:
            if position is None:
                day_start_equity = cash
            else:
                day_mark = _slipped(quotes["bid_open"], "sell", costs)
                day_start_equity = cash + position["quantity"] * day_mark * (1.0 - costs.fee_rate)
            current_utc_day = utc_day

        if position is not None:
            position["holding_bars"] += 1
            hit = _exit_reason(position, quotes)
            if hit:
                reason, reference_bid = hit
                cash, trade = _close_position(position, reference_bid, reason, timestamp, cash, costs)
                trades.append(trade)
                position = None
                equity_curve.append(cash)
                peak_equity = max(peak_equity, cash)
                continue

        if position is None and index >= 1:
            previous = m15[index - 1]
            decision_timestamp = previous["timestamp"] + 900
            entry_allowed = (
                (entry_start_timestamp is None or timestamp >= entry_start_timestamp)
                and (entry_end_timestamp is None or timestamp < entry_end_timestamp)
            )
            if entry_allowed:
                history_15m = m15[max(0, index - config.strategy_lookback):index]
                history_1h = _completed_hourly(h1, decision_timestamp)[-config.strategy_lookback:]
                signal = evaluate_momentum(history_15m, history_1h)
                research_allowed = (
                    signal.action == TradeAction.BUY
                    and _candidate_allowed(variant, history_15m, history_1h)
                )
                if research_allowed:
                    daily_loss_pct = max(
                        0.0, (day_start_equity - cash) / day_start_equity * 100.0
                    ) if day_start_equity > 0 else 0.0
                    drawdown_pct = max(
                        0.0, (peak_equity - cash) / peak_equity * 100.0
                    ) if peak_equity > 0 else 0.0
                    if daily_loss_pct >= config.max_daily_loss_pct:
                        risk_gate_blocks["daily_loss"] += 1
                        research_allowed = False
                    if drawdown_pct >= config.max_drawdown_pct:
                        risk_gate_blocks["drawdown"] += 1
                        research_allowed = False
                if research_allowed:
                    entry_price = _slipped(quotes["ask_open"], "buy", costs)
                    stop_distance = float(signal.stop_distance or 0.0)
                    target_distance = float(signal.target_distance or 0.0)
                    if stop_distance > 0 and target_distance > 0:
                        risk_quantity = (cash * config.risk_pct / 100.0) / stop_distance
                        cash_quantity = cash / (entry_price * (1.0 + costs.fee_rate))
                        quantity = min(risk_quantity, cash_quantity)
                        if quantity > 0:
                            entry_fee = quantity * entry_price * costs.fee_rate
                            cash -= quantity * entry_price + entry_fee
                            position = {
                                "entry_timestamp": timestamp,
                                "entry_price": entry_price,
                                "quantity": quantity,
                                "entry_fee": entry_fee,
                                "stop_price": entry_price - stop_distance,
                                "target_price": entry_price + target_distance,
                                "holding_bars": 0,
                            }
                            hit = _exit_reason(position, quotes)
                            if hit:
                                reason, reference_bid = hit
                                cash, trade = _close_position(position, reference_bid, reason, timestamp, cash, costs)
                                trades.append(trade)
                                position = None
                                equity_curve.append(cash)
                                peak_equity = max(peak_equity, cash)
                                continue

        if position is not None:
            estimated_exit = _slipped(quotes["bid_close"], "sell", costs)
            estimated_fee = position["quantity"] * estimated_exit * costs.fee_rate
            mark_equity = cash + position["quantity"] * estimated_exit - estimated_fee
        else:
            mark_equity = cash
        equity_curve.append(mark_equity)
        peak_equity = max(peak_equity, mark_equity)

    if position is not None and last_quotes is not None:
        cash, trade = _close_position(
            position, last_quotes["bid_close"], "end_of_data",
            m15[-1]["timestamp"] + 900, cash, costs,
        )
        trades.append(trade)
        position = None
        equity_curve.append(cash)
        peak_equity = max(peak_equity, cash)

    metrics = _metrics(trades, equity_curve, config.initial_balance, position)
    return {
        "pair": normalized_pair,
        "variant": variant,
        "timeframe": "15m/1h",
        "mode": "offline_historical_replay",
        "execution_enabled": False,
        "paper_account_accessed": False,
        "trade_execution": False,
        "cost_assumptions": asdict(costs),
        "risk_pct_per_trade": config.risk_pct,
        "risk_policy_assumptions": {
            "max_daily_loss_pct": config.max_daily_loss_pct,
            "max_drawdown_pct": config.max_drawdown_pct,
            "max_notional_multiple": 1.0,
            "risk_gate_entry_blocks": risk_gate_blocks,
        },
        "initial_balance": config.initial_balance,
        "bars": {"15m": len(m15), "1h": len(h1)},
        "metrics": metrics,
        "trades": trades,
    }


def compare_variants(
    pair: str,
    candles_15m: list[dict],
    candles_1h: list[dict],
    costs: ReplayCosts,
    config: ReplayConfig = ReplayConfig(),
    split_fraction: float = 0.70,
) -> dict:
    """Compare fixed variants on full, chronological in-sample and holdout periods."""
    if not math.isfinite(split_fraction) or not 0.5 <= split_fraction <= 0.85:
        raise ValueError("split_fraction must be between 0.50 and 0.85.")
    m15 = validate_history(candles_15m, 900, "15m")
    h1 = validate_history(candles_1h, 3600, "1h")
    if len(m15) < 800:
        raise ValueError("Walk-forward comparison requires at least 800 15m bars (four 80-bar test windows plus warm-up).")
    split_index = int(len(m15) * split_fraction)
    if split_index < 240 or len(m15) - split_index < 80:
        raise ValueError("Replay needs at least 240 in-sample and 80 holdout 15m bars.")
    split_timestamp = m15[split_index]["timestamp"]
    in_sample_m15 = m15[:split_index]
    in_sample_h1 = [
        item for item in h1
        if item["timestamp"] + 3600 <= in_sample_m15[-1]["timestamp"] + 900
    ]
    variants = {}
    for variant in VARIANTS:
        full = run_replay(pair, m15, h1, costs, config, variant)
        in_sample = run_replay(pair, in_sample_m15, in_sample_h1, costs, config, variant)
        out_of_sample = run_replay(
            pair, m15, h1, costs, config, variant,
            entry_start_timestamp=split_timestamp,
        )
        walk_forward_folds = []
        fold_trade_sets = []
        fold_returns = []
        for fold_index in range(4):
            test_start_index = int(len(m15) * (0.60 + fold_index * 0.10))
            test_end_index = len(m15) if fold_index == 3 else int(len(m15) * (0.70 + fold_index * 0.10))
            fold_m15 = m15[:test_end_index]
            fold_h1 = [
                item for item in h1
                if item["timestamp"] + 3600 <= fold_m15[-1]["timestamp"] + 900
            ]
            fold_start = m15[test_start_index]["timestamp"]
            fold_report = run_replay(
                pair, fold_m15, fold_h1, costs, config, variant,
                entry_start_timestamp=fold_start,
            )
            fold_trade_sets.extend(fold_report["trades"])
            fold_returns.append(fold_report["metrics"]["total_return_pct"])
            walk_forward_folds.append({
                "fold": fold_index + 1,
                "test_start_utc": datetime.fromtimestamp(fold_start, timezone.utc).isoformat(),
                "test_end_utc": datetime.fromtimestamp(fold_m15[-1]["timestamp"] + 900, timezone.utc).isoformat(),
                "metrics": fold_report["metrics"],
                "risk_gate_entry_blocks": fold_report["risk_policy_assumptions"]["risk_gate_entry_blocks"],
            })
        wf_wins = [item["net_pnl"] for item in fold_trade_sets if item["net_pnl"] > 0]
        wf_losses = [item["net_pnl"] for item in fold_trade_sets if item["net_pnl"] < 0]
        wf_gross_profit, wf_gross_loss = sum(wf_wins), abs(sum(wf_losses))
        wf_net = sum(item["net_pnl"] for item in fold_trade_sets)
        walk_forward_summary = {
            "fold_count": len(walk_forward_folds),
            "profitable_folds": sum(1 for value in fold_returns if value > 0),
            "trade_count": len(fold_trade_sets),
            "win_rate_pct": round(len(wf_wins) / len(fold_trade_sets) * 100.0, 2) if fold_trade_sets else 0.0,
            "net_profit_sum": round(wf_net, 8),
            "profit_factor": round(wf_gross_profit / wf_gross_loss, 4) if wf_gross_loss > 0 else None,
            "expectancy_per_trade": round(wf_net / len(fold_trade_sets), 8) if fold_trade_sets else 0.0,
            "mean_fold_return_pct": round(sum(fold_returns) / len(fold_returns), 4),
            "median_fold_return_pct": round(median(fold_returns), 4),
            "worst_fold_return_pct": round(min(fold_returns), 4),
        }
        variants[variant] = {
            "full_period": {
                "metrics": full["metrics"],
                "risk_gate_entry_blocks": full["risk_policy_assumptions"]["risk_gate_entry_blocks"],
            },
            "in_sample": {
                "metrics": in_sample["metrics"],
                "risk_gate_entry_blocks": in_sample["risk_policy_assumptions"]["risk_gate_entry_blocks"],
            },
            "out_of_sample": {
                "metrics": out_of_sample["metrics"],
                "risk_gate_entry_blocks": out_of_sample["risk_policy_assumptions"]["risk_gate_entry_blocks"],
            },
            "out_of_sample_trades": out_of_sample["trades"],
            "walk_forward": {
                "method": "four_expanding_warmup_windows",
                "test_windows": walk_forward_folds,
                "aggregate": walk_forward_summary,
            },
        }
    return {
        "pair": pair.strip().upper(),
        "mode": "offline_historical_replay",
        "execution_enabled": False,
        "paper_account_accessed": False,
        "cost_assumptions": asdict(costs),
        "risk_policy_assumptions": asdict(config),
        "data_bars": {"15m": len(m15), "1h": len(h1)},
        "split": {
            "method": "chronological_holdout",
            "fraction_in_sample": split_fraction,
            "timestamp_utc": datetime.fromtimestamp(split_timestamp, timezone.utc).isoformat(),
            "in_sample_15m_bars": split_index,
            "out_of_sample_15m_bars": len(m15) - split_index,
            "note": "Holdout starts with a fresh simulated balance; pre-split candles are used only as indicator warm-up.",
        },
        "walk_forward_method": {
            "fold_count": 4,
            "initial_warmup_fraction": 0.60,
            "test_window_fraction": 0.10,
            "note": "Four non-overlapping 10% test windows; each fold uses prior history only for indicator warm-up and resets its simulated balance.",
        },
        "variants": variants,
        "warnings": [
            "Research variants are experimental filters, not validated improvements.",
            "Results depend on the supplied historical data and explicit spread, slippage and fee assumptions.",
            "Swap/financing, latency, partial fills, market impact, currency conversion and broker-specific margin rules are not modelled.",
            "Do not promote a variant based on one instrument or one holdout window.",
        ],
    }
