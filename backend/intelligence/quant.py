"""Deterministic, read-only market regime and momentum diagnostics.

All calculations use completed OHLC candles only. This module never emits
trade instructions and has no dependency on the paper account or broker APIs.
"""
from __future__ import annotations

import math
from statistics import pstdev
from typing import Any

from paper_trading.momentum_strategy import _atr as momentum_atr, _ema as momentum_ema


def _finite(value: Any) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Candle values must be finite.")
    return number


def _ema(values: list[float], period: int) -> list[float]:
    if period < 1 or len(values) < period:
        return []
    alpha = 2.0 / (period + 1.0)
    seed = sum(values[:period]) / period
    output = [float("nan")] * (period - 1) + [seed]
    for value in values[period:]:
        output.append(alpha * value + (1.0 - alpha) * output[-1])
    return output


def _adx(candles: list[dict], period: int = 14) -> float | None:
    if len(candles) < period * 2 + 1:
        return None
    plus_dm: list[float] = []
    minus_dm: list[float] = []
    tr: list[float] = []
    for i in range(1, len(candles)):
        up = _finite(candles[i]["high"]) - _finite(candles[i - 1]["high"])
        down = _finite(candles[i - 1]["low"]) - _finite(candles[i]["low"])
        plus_dm.append(up if up > down and up > 0 else 0.0)
        minus_dm.append(down if down > up and down > 0 else 0.0)
        tr.append(max(
            _finite(candles[i]["high"]) - _finite(candles[i]["low"]),
            abs(_finite(candles[i]["high"]) - _finite(candles[i - 1]["close"])),
            abs(_finite(candles[i]["low"]) - _finite(candles[i - 1]["close"])),
        ))
    # Wilder smoothing, seeded from the first complete period.
    tr_sum = sum(tr[:period])
    plus_sum = sum(plus_dm[:period])
    minus_sum = sum(minus_dm[:period])
    dx_values: list[float] = []
    for i in range(period, len(tr)):
        tr_sum = tr_sum - tr_sum / period + tr[i]
        plus_sum = plus_sum - plus_sum / period + plus_dm[i]
        minus_sum = minus_sum - minus_sum / period + minus_dm[i]
        if tr_sum <= 0:
            dx_values.append(0.0)
            continue
        plus_di = 100.0 * plus_sum / tr_sum
        minus_di = 100.0 * minus_sum / tr_sum
        denominator = plus_di + minus_di
        dx_values.append(100.0 * abs(plus_di - minus_di) / denominator if denominator else 0.0)
    if len(dx_values) < period:
        return None
    adx = sum(dx_values[:period]) / period
    for value in dx_values[period:]:
        adx = ((period - 1) * adx + value) / period
    return adx


def _validate_candles(candles: list[dict]) -> list[dict]:
    if not isinstance(candles, list):
        raise ValueError("Candle history must be a list.")
    cleaned: list[dict] = []
    previous_timestamp = None
    for candle in candles:
        if not isinstance(candle, dict):
            raise ValueError("Invalid candle record.")
        values = {key: _finite(candle[key]) for key in ("open", "high", "low", "close")}
        if min(values.values()) <= 0 or values["high"] < max(values["open"], values["close"], values["low"]):
            raise ValueError("Invalid OHLC geometry.")
        if values["low"] > min(values["open"], values["close"], values["high"]):
            raise ValueError("Invalid OHLC geometry.")
        timestamp = candle.get("timestamp")
        if timestamp is not None:
            timestamp = int(timestamp)
            if previous_timestamp is not None and timestamp <= previous_timestamp:
                raise ValueError("Candles must be strictly time ordered.")
            previous_timestamp = timestamp
        cleaned.append({**candle, **values})
    return cleaned


def analyse_timeframe(candles: list[dict], timeframe: str) -> dict:
    """Summarise one timeframe without predicting or proposing an order."""
    try:
        data = _validate_candles(candles)
    except (KeyError, TypeError, ValueError, OverflowError):
        return {"timeframe": timeframe, "status": "invalid_data"}
    closes = [item["close"] for item in data]
    if len(data) < 60:
        return {
            "timeframe": timeframe, "status": "insufficient_history",
            "candles": len(data), "required": 60,
        }

    ema20 = momentum_ema(closes, 20)
    ema50 = momentum_ema(closes, 50)
    macd_fast, macd_slow = _ema(closes, 12), _ema(closes, 26)
    macd_line = macd_fast[-1] - macd_slow[-1]
    macd_series = [a - b for a, b in zip(macd_fast, macd_slow) if math.isfinite(a) and math.isfinite(b)]
    signal_series = _ema(macd_series, 9)
    macd_signal = signal_series[-1] if signal_series else None
    macd_histogram = macd_line - macd_signal if macd_signal is not None else None

    window = closes[-20:]
    mean = sum(window) / len(window)
    variance = sum((value - mean) ** 2 for value in window) / len(window)
    deviation = math.sqrt(variance)
    bollinger_width_pct = ((4.0 * deviation) / mean * 100.0) if mean else None

    all_returns = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
    volatility_windows = [
        pstdev(all_returns[end - 20:end]) * 100.0
        for end in range(20, len(all_returns) + 1)
    ][-100:]
    realised_vol_pct = volatility_windows[-1] if volatility_windows else 0.0
    sorted_volatility = sorted(volatility_windows)
    median_volatility = sorted_volatility[len(sorted_volatility) // 2] if sorted_volatility else 0.0
    upper_volatility = sorted_volatility[min(len(sorted_volatility) - 1, int(len(sorted_volatility) * 0.75))] if sorted_volatility else 0.0
    volatility = "high" if realised_vol_pct >= upper_volatility and realised_vol_pct > median_volatility else (
        "low" if realised_vol_pct < median_volatility else "normal"
    )
    atr = momentum_atr(data, 14)
    adx = _adx(data)

    direction = "bullish" if ema20 > ema50 and closes[-1] > ema20 else (
        "bearish" if ema20 < ema50 and closes[-1] < ema20 else "mixed"
    )
    strength = "strong" if adx is not None and adx >= 25 else (
        "weak" if adx is not None and adx < 18 else "developing"
    )
    regime = "trending" if strength == "strong" and direction != "mixed" else (
        "ranging" if strength == "weak" else "transitioning"
    )
    return {
        "timeframe": timeframe, "status": "ready", "candles": len(data),
        "last_candle_timestamp": data[-1].get("timestamp"),
        "last_close": round(closes[-1], 6),
        "direction": direction, "regime": regime, "trend_strength": strength,
        "ema20": round(ema20, 6), "ema50": round(ema50, 6),
        "macd": round(macd_line, 8),
        "macd_signal": round(macd_signal, 8) if macd_signal is not None else None,
        "macd_histogram": round(macd_histogram, 8) if macd_histogram is not None else None,
        "adx14": round(adx, 2) if adx is not None else None,
        "bollinger_width_pct": round(bollinger_width_pct, 4) if bollinger_width_pct is not None else None,
        "atr14": round(atr, 6),
        "atr_pct": round(atr / closes[-1] * 100.0, 4),
        "realised_volatility_pct": round(realised_vol_pct, 4),
        "volatility_regime": volatility,
    }


def analyse_market(pair: str, candles_15m: list[dict], candles_1h: list[dict]) -> dict:
    """Combine 15m and 1h context; this is descriptive, never an entry signal."""
    short = analyse_timeframe(candles_15m, "15m")
    long = analyse_timeframe(candles_1h, "1h")
    if short["status"] != "ready" or long["status"] != "ready":
        status = "insufficient_data" if "invalid_data" not in (short["status"], long["status"]) else "invalid_data"
        return {"pair": pair, "status": status, "15m": short, "1h": long, "agreement": "unavailable"}
    directions = {short["direction"], long["direction"]}
    agreement = "aligned" if len(directions) == 1 and "mixed" not in directions else "divergent"
    return {
        "pair": pair, "status": "ready", "15m": short, "1h": long,
        "agreement": agreement,
        "research_note": (
            "Timeframes agree on direction; this is context only, not a trade recommendation."
            if agreement == "aligned" else
            "Timeframes are mixed or divergent; no inference about trade direction is made."
        ),
    }
