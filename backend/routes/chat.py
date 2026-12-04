"""Legacy chat endpoint retired after removing the Hugging Face provider.

Market research and intelligence are surfaced through the Ralion Mari advisory
integration. This endpoint intentionally does not provide a model fallback.
"""
from typing import List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

router = APIRouter()


class ChatMessage(BaseModel):
    role: str
    content: str = Field(min_length=1, max_length=6000)


class ChatRequest(BaseModel):
    messages: List[ChatMessage]
    context: Optional[str] = ""


@router.post("/")
async def chat_with_agent(request: ChatRequest):
    if not request.messages:
        raise HTTPException(status_code=400, detail="At least one message is required.")
    raise HTTPException(
        status_code=410,
        detail=(
            "The legacy Vantage Point chat assistant has been retired. "
            "Use the Ralion Mari Intelligence workspace for advisory research. "
            "Mari is advisory-only and cannot authorize or execute trades."
        ),
    )
