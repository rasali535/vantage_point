"""Vantage Point chat routed securely through Ralion OS Mari AI."""
import os
from typing import List, Optional

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

router = APIRouter()
DEFAULT_MARI_URL = "https://rasalilabs.com/ralion/api/mari/v1/intelligence"


class ChatMessage(BaseModel):
    role: str
    content: str = Field(min_length=1, max_length=6000)


class ChatRequest(BaseModel):
    messages: List[ChatMessage]
    context: Optional[str] = Field(default="", max_length=6000)


@router.post("/")
async def chat_with_agent(request: ChatRequest):
    if not request.messages:
        raise HTTPException(status_code=400, detail="At least one message is required.")
    api_key = os.getenv("RALION_MARI_API_KEY", "").strip()
    url = os.getenv("RALION_MARI_BASE_URL", DEFAULT_MARI_URL).strip()
    if not api_key or not url:
        raise HTTPException(status_code=503, detail="Mari AI is not configured on the server.")
    # Only accept ordinary conversational roles and bound the forwarded history.
    history = []
    for message in request.messages[-20:]:
        role = message.role.strip().lower()
        if role not in {"user", "assistant"}:
            continue
        history.append(f"{role.upper()}: {message.content[:6000]}")
    if not history or not any(item.startswith("USER:") for item in history):
        raise HTTPException(status_code=400, detail="A user message is required.")
    prompt = (
        "You are Mari AI, the conversational research assistant embedded in Vantage Point. "
        "Help explain FX, metals and supported market research, technical signals, portfolio "
        "summaries and platform operation. Be clear about uncertainty and never invent live "
        "prices, account state or trade results. You may explain deterministic BUY/SELL/HOLD "
        "signals but you cannot authorize, submit, or promise trades; execution and risk controls "
        "remain in Vantage Point. If asked to place a trade, explain that the system's paper-only "
        "autopilot handles eligible paper entries under its risk gate.\n\n"
        f"Vantage Point context: {request.context or 'No additional context supplied.'}\n\n"
        + "\n".join(history)
        + "\nASSISTANT:"
    )
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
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
        return {"reply": reply.strip()[:6000], "provider": "Ralion OS Mari", "advisory_only": True}
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        raise HTTPException(status_code=502, detail=f"Mari AI returned HTTP {status}.") from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="Mari AI is temporarily unavailable.") from exc
