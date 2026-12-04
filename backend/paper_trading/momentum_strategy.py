"""Quality-filtered momentum signals for medium-duration paper positions.

Pure signal evaluation only: no orders, account mutation, or risk-control bypass.
The simulator remains spot/long-only; bearish conditions are explicit HOLDs.
"""
from __future__ import annotations

from dataclasses import dataclass
import math

from agents.contracts import TradeAction


@dataclass(frozen=True)
class MomentumSignal:
    action: TradeAction
    confidence: float
    rationale: str
    atr: float | None
    stop_distance: float | None
    target_distance: float | None


def _ema(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    alpha = 2.0 / (period + 1.0)
    result = sum(values[:period]) / period
    for value in values[period:]:
        result = alpha * value + (1.0 - alpha) * result
    return result


def _atr(candles: list[dict], period: int = 14) -> float | None:
    if len(candles) < period + 1:
        return None
    ranges = []
    for i in range(len(candles) - period, len(candles)):
        high = float(candles[i]["high"])
        low = float(candles[i]["low"])
        previous_close = float(candles[i - 1]["close"])
        ranges.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))
    return sum(ranges) / len(ranges)


def _directional_strength(candles: list[dict], period: int = 14) -> tuple[float, float, float] | None:
    """Return Wilder ADX, +DI and -DI using completed OHLC candles."""
    if len(candles) < (period * 2 + 1):
        return None
    true_ranges: list[float] = []
    plus_moves: list[float] = []
    minus_moves: list[float] = []
    for i in range(1, len(candles)):
        current, previous = candles[i], candles[i - 1]
        high, low = float(current["high"]), float(current["low"])
        previous_close = float(previous["close"])
        up_move = high - float(previous["high"])
        down_move = float(previous["low"]) - low
        true_ranges.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))
        plus_moves.append(up_move if up_move > down_move and up_move > 0 else 0.0)
        minus_moves.append(down_move if down_move > up_move and down_move > 0 else 0.0)

    tr_smooth = sum(true_ranges[:period])
    plus_smooth = sum(plus_moves[:period])
    minus_smooth = sum(minus_moves[:period])
    dx_values: list[float] = []

    def directional_index() -> tuple[float, float, float]:
        if tr_smooth <= 0:
            return 0.0, 0.0, 0.0
        plus_di = 100.0 * plus_smooth / tr_smooth
        minus_di = 100.0 * minus_smooth / tr_smooth
        denominator = plus_di + minus_di
        dx = 100.0 * abs(plus_di - minus_di) / denominator if denominator else 0.0
        return dx, plus_di, minus_di

    dx, _, _ = directional_index()
    dx_values.append(dx)
    for i in range(period, len(true_ranges)):
        tr_smooth = tr_smooth - tr_smooth / period + true_ranges[i]
        plus_smooth = plus_smooth - plus_smooth / period + plus_moves[i]
        minus_smooth = minus_smooth - minus_smooth / period + minus_moves[i]
        dx, _, _ = directional_index()
        dx_values.append(dx)

    if len(dx_values) < period:
        return None
    adx = sum(dx_values[:period]) / period
    for dx in dx_values[period:]:
        adx = ((adx * (period - 1)) + dx) / period
    _, plus_di, minus_di = directional_index()
    return adx, plus_di, minus_di


def _valid(candles: list[dict]) -> bool:
    try:
        for candle in candles:
            values = [float(candle[key]) for key in ("open", "high", "low", "close")]
            if any(not math.isfinite(v) or v <= 0 for v in values):
                return False
            if values[1] < values[2] or values[1] < max(values[0], values[3]) or values[2] > min(values[0], values[3]):
                return False
        return True
    except (KeyError, TypeError, ValueError):
        return False


def evaluate_momentum(candles_15m: list[dict], candles_1h: list[dict]) -> MomentumSignal:
    """Find bullish trend-continuation entries without requiring perfect EMA stacking.

    Higher-timeframe EMA20/50 alignment defines direction. On M15, price must
    hold above EMA50, EMA20 must be rising, and +DI must lead -DI. ADX >= 14
    filters weak/choppy conditions. A bounded EMA20 extension avoids chasing.
    Bearish setups remain HOLD until short-side paper accounting is separately
    implemented and tested; no synthetic SELL orders are emitted.
    """
    hold = MomentumSignal(TradeAction.HOLD, 0.0, "Insufficient or invalid candle data; no entry.", None, None, None)
    if not _valid(candles_15m) or not _valid(candles_1h):
        return hold
    c15 = [float(c["close"]) for c in candles_15m]
    c60 = [float(c["close"]) for c in candles_1h]
    if len(c15) < 50 or len(c60) < 50:
        return hold

    ema20_15, ema50_15 = _ema(c15, 20), _ema(c15, 50)
    ema20_60, ema50_60 = _ema(c60, 20), _ema(c60, 50)
    ema20_prior = _ema(c15[:-3], 20)
    atr = _atr(candles_15m)
    strength = _directional_strength(candles_15m)
    if any(v is None for v in (ema20_15, ema50_15, ema20_60, ema50_60, ema20_prior, atr)) or strength is None or atr <= 0:
        return hold

    adx, plus_di, minus_di = strength
    price = c15[-1]
    higher_timeframe_bullish = ema20_60 > ema50_60
    intraday_structure_bullish = price > ema50_15 and ema20_15 > ema20_prior
    if not higher_timeframe_bullish or not intraday_structure_bullish:
        bearish = ema20_60 < ema50_60 and price < ema50_15
        reason = "Bearish trend detected; short-side paper execution is not enabled." if bearish else "Higher-timeframe direction or M15 structure is not bullish."
        return MomentumSignal(TradeAction.HOLD, 0.0, reason, atr, None, None)
    if adx < 14.0 or plus_di <= minus_di:
        return MomentumSignal(TradeAction.HOLD, 0.0, "M15 directional strength is weak or sellers dominate (+DI/-DI filter).", atr, None, None)
    extension_atr = (price - ema20_15) / atr
    if extension_atr > 2.0:
        return MomentumSignal(TradeAction.HOLD, 0.0, "Price is overextended above M15 EMA20; wait for a controlled pullback.", atr, None, None)

    stop_distance = atr * 1.5
    target_distance = stop_distance * 2.0
    confidence = min(0.88, 0.62 + min(0.16, max(0.0, (adx - 14.0) / 100.0)) + min(0.08, max(0.0, extension_atr) / 20.0))
    rationale = (
        f"1h bullish EMA20/50 alignment; M15 price above EMA50 with rising EMA20; "
        f"ADX {adx:.1f}, +DI {plus_di:.1f} > -DI {minus_di:.1f}; "
        f"entry extension {extension_atr:.2f} ATR. ATR stop 1.5R, target 2R."
    )
    return MomentumSignal(TradeAction.BUY, round(confidence, 2), rationale, atr, stop_distance, target_distance)
