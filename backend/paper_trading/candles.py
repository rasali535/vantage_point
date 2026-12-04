"""Closed-candle filtering for time-based trading strategies."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def _timestamp_seconds(value: Any) -> float | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)):
        number = float(value)
        if number > 10_000_000_000:
            number /= 1000.0
        return number
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).timestamp()


def completed_candles(
    candles: list[dict],
    timeframe_minutes: int,
    *,
    now: datetime | None = None,
    close_grace_seconds: int = 2,
) -> list[dict]:
    """Return only candles whose full interval plus a small close grace has elapsed.

    Candle timestamps represent interval-open times. Invalid/missing timestamps
    are excluded so a malformed or incomplete bar can never create a signal.
    """
    if timeframe_minutes <= 0 or close_grace_seconds < 0:
        raise ValueError("Timeframe must be positive and close grace cannot be negative.")
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    cutoff = current.astimezone(timezone.utc).timestamp() - close_grace_seconds
    duration = timeframe_minutes * 60
    return [
        dict(candle)
        for candle in candles
        if isinstance(candle, dict)
        and (stamp := _timestamp_seconds(candle.get("timestamp"))) is not None
        and stamp + duration <= cutoff
    ]
