"""Read-only quantitative intelligence endpoints."""
import asyncio
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException

from paper_trading.autopilot import _market
from intelligence.quant import analyse_market

router = APIRouter()
logger = logging.getLogger(__name__)
SUPPORTED_PAIRS = ("XAU/USD", "EUR/USD", "GBP/USD")


def _completed_candles(candles: list[dict], interval_seconds: int, now: int) -> list[dict]:
    """Exclude the still-forming candle; timestamps are candle-open UTC seconds."""
    completed = []
    for candle in candles:
        timestamp = candle.get("timestamp")
        if isinstance(timestamp, (int, float)) and int(timestamp) + interval_seconds <= now:
            completed.append(candle)
    return sorted(completed, key=lambda item: int(item['timestamp']))


async def _pair_report(pair: str, now: int) -> dict:
    try:
        candles_15m, candles_1h = await asyncio.gather(
            _market.get_ohlc(pair, interval=15),
            _market.get_ohlc(pair, interval=60),
        )
        return analyse_market(
            pair,
            _completed_candles(candles_15m, 15 * 60, now),
            _completed_candles(candles_1h, 60 * 60, now),
        )
    except Exception as exc:
        logger.warning("quant_intelligence_market_data_unavailable pair=%s error_type=%s", pair, type(exc).__name__)
        return {"pair": pair, "status": "unavailable", "error": "Market data is temporarily unavailable."}


@router.get("/quant")
async def get_quant_intelligence(pair: str | None = None):
    """Return descriptive quant metrics for the supported read-only market feed."""
    now = int(datetime.now(timezone.utc).timestamp())
    if pair:
        normalized = pair.strip().upper()
        if normalized not in SUPPORTED_PAIRS:
            raise HTTPException(status_code=422, detail="Quant intelligence currently supports XAU/USD, EUR/USD and GBP/USD.")
        reports = [await _pair_report(normalized, now)]
    else:
        reports = await asyncio.gather(*(_pair_report(symbol, now) for symbol in SUPPORTED_PAIRS))
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": "read_only_research",
        "execution_enabled": False,
        "strategy_impact": "none",
        "provider": type(_market).__name__,
        "reports": reports,
    }
