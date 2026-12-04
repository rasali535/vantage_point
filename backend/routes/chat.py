"""Vantage Point chat routed securely through Ralion OS Mari AI."""
import asyncio
import os
import re
from datetime import datetime, timezone
from typing import List, Optional

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from paper_trading.autopilot import _market, configured_pairs
from agents.technical_analyst import TechnicalAnalystAgent

router = APIRouter()
DEFAULT_MARI_URL = "https://rasalilabs.com/ralion/api/mari/v1/intelligence"
_technical_agent = TechnicalAnalystAgent()
_MARKET_INTENT = re.compile(
    r"\b(market|markets|forex|fx|gold|silver|metal|metals|xau|xag|"
    r"price|prices|quote|quotes|ticker|technical|signal|signals|"
    r"trend|trends|chart|charts|analyse|analyze|analysis)\b",
    re.IGNORECASE,
)


class ChatMessage(BaseModel):
    role: str
    content: str = Field(min_length=1, max_length=6000)


class ChatRequest(BaseModel):
    messages: List[ChatMessage]
    context: Optional[str] = Field(default="", max_length=6000)


def _format_market_row(pair: str, ticker: dict) -> dict:
    """Keep only verified quote fields; never fabricate daily ranges or change."""
    row = {
        "pair": pair,
        "source": ticker.get("source", "market provider"),
        "timestamp": ticker.get("timestamp"),
    }
    for field in ("bid", "ask", "last"):
        value = ticker.get(field)
        if isinstance(value, (int, float)) and value > 0:
            row[field] = value
    if "bid" in row and "ask" in row:
        row["mid"] = round((row["bid"] + row["ask"]) / 2, 8)
    return row


async def _live_market_context() -> str:
    """Fetch a bounded, read-only snapshot from Vantage Point's active market adapter."""
    pairs = list(dict.fromkeys(str(pair).strip().upper() for pair in configured_pairs() if pair))
    pairs.sort(key=lambda pair: (pair != "XAU/USD", pair))
    supports_pair = getattr(_market, "supports_pair", None)
    supported_pairs = [pair for pair in pairs if not callable(supports_pair) or supports_pair(pair)]
    unavailable = [
        {"pair": pair, "reason": "not supported by the active market-data provider"}
        for pair in pairs if pair not in supported_pairs
    ]
    # Refresh the provider in one batch where supported, avoiding one network
    # request per instrument and ensuring the chat snapshot is timely.
    refresh = getattr(_market, "refresh_ticks", None)
    if supported_pairs and callable(refresh):
        try:
            await asyncio.wait_for(refresh(supported_pairs), timeout=15.0)
        except Exception as exc:
            unavailable.append({"pair": "provider_batch_refresh", "reason": type(exc).__name__})
    semaphore = asyncio.Semaphore(4)

    async def fetch(pair: str):
        async with semaphore:
            try:
                ticker = await asyncio.wait_for(_market.get_ticker(pair), timeout=7.0)
                row = _format_market_row(pair, ticker)
                if not any(key in row for key in ("bid", "ask", "last")):
                    return None, {"pair": pair, "reason": "provider returned no usable quote"}
                return row, None
            except Exception as exc:
                return None, {"pair": pair, "reason": type(exc).__name__}

    results = await asyncio.gather(*(fetch(pair) for pair in supported_pairs))
    quotes = [row for row, _ in results if row]
    unavailable.extend(reason for _, reason in results if reason)
    snapshot = {
        "as_of_utc": datetime.now(timezone.utc).isoformat(),
        "provider": "Vantage Point active market-data adapter",
        "requested_pairs": len(pairs),
        "provider_supported_pairs": len(supported_pairs),
        "quoted_pairs": len(quotes),
        "unavailable_pairs": unavailable,
        "quotes": quotes,
    }

    # Add genuine candle-derived technical analysis for gold, when the provider
    # supplies enough data. The quote snapshot remains useful if candles fail.
    try:
        candles = await asyncio.wait_for(_market.get_ohlc("XAU/USD", interval=15), timeout=9.0)
        if candles:
            snapshot["xau_usd_15m_technical"] = _technical_agent.analyse(candles).model_dump(mode="json")
    except Exception as exc:
        snapshot["xau_usd_15m_technical_unavailable"] = type(exc).__name__

    import json
    return json.dumps(snapshot, separators=(",", ":"), default=str)[:18000]


@router.post("/")
async def chat_with_agent(request: ChatRequest):
    if not request.messages:
        raise HTTPException(status_code=400, detail="At least one message is required.")
    api_key = os.getenv("RALION_MARI_API_KEY", "").strip()
    url = os.getenv("RALION_MARI_BASE_URL", DEFAULT_MARI_URL).strip()
    if not api_key or not url:
        raise HTTPException(status_code=503, detail="Mari AI is not configured on the server.")

    history = []
    for message in request.messages[-20:]:
        role = message.role.strip().lower()
        if role not in {"user", "assistant"}:
            continue
        history.append(f"{role.upper()}: {message.content[:6000]}")
    if not history or not any(item.startswith("USER:") for item in history):
        raise HTTPException(status_code=400, detail="A user message is required.")

    latest_user_message = next(
        (message.content for message in reversed(request.messages) if message.role.strip().lower() == "user"),
        "",
    )
    market_context = ""
    if _MARKET_INTENT.search(latest_user_message):
        market_context = await _live_market_context()

    prompt = (
        "You are Mari AI, the conversational research assistant embedded in Vantage Point. "
        "For market questions, use the LIVE MARKET SNAPSHOT supplied below. It was fetched "
        "server-side from Vantage Point's active read-only market-data adapter for this request. "
        "Do not claim that no live feed is connected when snapshot quotes are present. "
        "Prioritise XAU/USD in summaries, then cover every other quoted instrument. "
        "Clearly distinguish quoted instruments from unavailable instruments; never infer a "
        "price, daily range, percentage change, candle, or signal that is not present in the data. "
        "If the snapshot has zero usable quotes, state that the live feed returned no usable quotes "
        "and identify that as a platform/provider issue; do not ask the user to pick a pair as a "
        "substitute for the requested broad market check. Explain technical analysis only when "
        "supported by the supplied candle-derived analysis. "
        "You may explain deterministic BUY/SELL/HOLD signals but cannot authorize, submit, or "
        "promise trades. Vantage Point's deterministic strategy, risk checks and paper execution "
        "remain authoritative. Never imply that advisory text itself executes a trade.\n\n"
        f"Additional Vantage Point context: {request.context or 'None supplied.'}\n\n"
        f"LIVE MARKET SNAPSHOT (JSON; may be partial): {market_context or 'Not requested for this message.'}\n\n"
        + "\n".join(history)
        + "\nASSISTANT:"
    )
    try:
        async with httpx.AsyncClient(timeout=35.0) as client:
            response = await client.post(
                url,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={"query": prompt, "responseFormat": "json"},
            )
            response.raise_for_status()
            data = response.json()
        if not isinstance(data, dict) or data.get("success") is not True:
            raise ValueError("Mari returned an unsuccessful response.")
        reply = data.get("answer")
        if not isinstance(reply, str) or not reply.strip():
            structured = data.get("data")
            reply = str(structured) if structured is not None else ""
        if not reply.strip():
            raise ValueError("Mari returned an empty response.")
        return {
            "reply": reply.strip()[:6000],
            "provider": "Ralion OS Mari",
            "advisory_only": True,
            "market_snapshot_attached": bool(market_context),
        }
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        raise HTTPException(status_code=502, detail=f"Mari AI returned HTTP {status}.") from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="Mari AI is temporarily unavailable.") from exc
