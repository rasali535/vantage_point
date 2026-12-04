"""Read-only status and latest advisory for the Ralion OS Mari integration."""
import os

from fastapi import APIRouter

from agents.ralion_mari_client import ralion_mari_client
from database import get_database

router = APIRouter()
_MARKER = "Ralion OS Mari research (advisory only; no decision authority): "


@router.get("/status")
async def get_mari_status():
    enabled = os.getenv("RALION_MARI_ADVISORY_ENABLED", "false").lower() == "true"
    configured = ralion_mari_client.configured
    result = {
        "provider": "Ralion OS Mari",
        "enabled": enabled,
        "configured": configured,
        "status": "disabled" if not enabled else ("missing_configuration" if not configured else "awaiting_advisory"),
        "advisory_only": True,
        "decision_authority": False,
        "latest": None,
    }
    if not enabled or not configured:
        return result

    db = await get_database()
    latest = await db.boardroom_history.find_one(
        {"strategy.rationale": {"$regex": "Ralion OS Mari research"}},
        sort=[("timestamp", -1)],
    )
    if not latest:
        return result

    rationale = ((latest.get("strategy") or {}).get("rationale") or "")
    marker_index = rationale.find(_MARKER)
    if marker_index < 0:
        return result

    advisory = rationale[marker_index + len(_MARKER):].strip()[:1600]
    result["status"] = "available"
    result["latest"] = {
        "pair": latest.get("pair"),
        "timestamp": latest.get("timestamp"),
        "advisory": advisory,
    }
    return result
