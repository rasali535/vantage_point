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

    # Autopilot advisories are stored per pair and per scan cycle. Do not infer
    # multi-market coverage from a single latest Boardroom rationale.
    latest_market_advisory = await db.mari_advisories.find_one(
        {},
        sort=[("timestamp", -1)],
    )
    latest_run = await db.paper_autopilot_runs.find_one(
        {"mari_coverage": {"$exists": True}},
        sort=[("timestamp", -1)],
    )
    if latest_run:
        result["autopilot_coverage"] = latest_run.get("mari_coverage")

    if latest_market_advisory:
        status = latest_market_advisory.get("status", "unknown")
        result["status"] = "available" if status == "available" else (
            "advisory_failed" if status == "failed" else status
        )
        result["latest"] = {
            "pair": latest_market_advisory.get("pair"),
            "timestamp": latest_market_advisory.get("timestamp"),
            "scan_id": latest_market_advisory.get("scan_id"),
            "status": status,
            "advisory": latest_market_advisory.get("advisory"),
        }
        scan_id = latest_market_advisory.get("scan_id")
        if scan_id:
            scan_records = await db.mari_advisories.find(
                {"scan_id": scan_id}
            ).sort("pair", 1).to_list(length=25)
            result["market_advisories"] = [
                {
                    "pair": item.get("pair"),
                    "timestamp": item.get("timestamp"),
                    "status": item.get("status"),
                    "advisory": item.get("advisory"),
                }
                for item in scan_records
            ]
        return result

    # Backward-compatible fallback for manual /scan advisories created before
    # per-market autopilot persistence was introduced.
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
        "source": "manual_scan",
    }
    return result
