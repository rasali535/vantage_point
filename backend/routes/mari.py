"""Read-only per-market status for the Ralion OS Mari integration."""
import os
from fastapi import APIRouter
from agents.ralion_mari_client import ralion_mari_client
from database import get_database

router = APIRouter()


@router.get("/status")
async def get_mari_status():
    enabled = os.getenv("RALION_MARI_ADVISORY_ENABLED", "false").lower() == "true"
    configured = ralion_mari_client.configured
    result = {
        "provider": "Ralion OS Mari",
        "enabled": enabled,
        "configured": configured,
        "status": "disabled" if not enabled else (
            "missing_configuration" if not configured else "awaiting_advisory"
        ),
        "advisory_only": True,
        "decision_authority": False,
        "autopilot_coverage": None,
        "market_advisories": [],
        "latest": None,
    }
    if not enabled or not configured:
        return result

    db = await get_database()
    run = await db.paper_autopilot_runs.find_one(
        {"mari_coverage": {"$exists": True}},
        sort=[("timestamp", -1)],
    )
    if not run:
        return result
    coverage = run.get("mari_coverage") or {}
    result["autopilot_coverage"] = coverage
    scan_id = coverage.get("scan_id")
    if scan_id:
        advisories = await db.mari_advisories.find({"scan_id": scan_id}).sort("pair", 1).to_list(length=30)
        result["market_advisories"] = [
            {k: v for k, v in item.items() if k != "_id"} for item in advisories
        ]
    counts = [item.get("status") for item in result["market_advisories"]]
    if coverage.get("failed", 0):
        result["status"] = "advisory_failed" if not coverage.get("available") else "partial"
    elif coverage.get("available", 0):
        result["status"] = "available"
    elif coverage.get("attempted", 0):
        result["status"] = "advisory_failed"
    elif coverage.get("eligible", 0):
        result["status"] = "awaiting_advisory"
    else:
        result["status"] = "no_eligible_markets"
    if result["market_advisories"]:
        latest = result["market_advisories"][0]
        result["latest"] = {
            "pair": latest.get("pair"),
            "timestamp": latest.get("timestamp"),
            "advisory": latest.get("advisory"),
        }
    return result
