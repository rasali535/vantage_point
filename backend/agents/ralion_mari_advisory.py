"""Per-market Ralion OS Mari advisory collection for the paper autopilot.

Advisories are persisted independently from trading decisions. This module
never mutates a strategy signal, risk decision, sizing input, or execution state.
"""
import logging
import os
from datetime import datetime, timezone

from agents.ralion_mari_client import ralion_mari_client

logger = logging.getLogger(__name__)


async def collect_market_advisory(*, db, scan_id: str, pair: str, ticker: dict,
                                  market: dict, technical: dict, risk: dict,
                                  deterministic_proposal: dict, performance: dict) -> dict:
    enabled = os.getenv("RALION_MARI_ADVISORY_ENABLED", "false").lower() == "true"
    if not enabled or not ralion_mari_client.configured:
        return {"pair": pair, "attempted": False, "status": "skipped"}

    timestamp = datetime.now(timezone.utc).isoformat()
    record_id = f"{scan_id}:{pair.replace('/', '_')}"
    try:
        advisory = await ralion_mari_client.analyse(
            pair=pair,
            ticker=ticker,
            market=market,
            technical=technical,
            risk=risk,
            deterministic_proposal=deterministic_proposal,
            performance=performance,
        )
        record = {
            "scan_id": scan_id,
            "pair": pair,
            "timestamp": timestamp,
            "status": "available",
            "advisory": advisory[:1600],
            "advisory_only": True,
            "decision_authority": False,
        }
        await db.mari_advisories.update_one({"_id": record_id}, {"$set": record}, upsert=True)
        return {"pair": pair, "attempted": True, "status": "available"}
    except Exception as exc:
        logger.warning(
            "ralion_mari_market_advisory_failed scan_id=%s pair=%s error=%s status_code=%s error_code=%s retry_after_seconds=%s",
            scan_id, pair, type(exc).__name__, getattr(exc, "status_code", None),
            getattr(exc, "error_code", None), getattr(exc, "retry_after_seconds", None),
        )
        try:
            await db.mari_advisories.update_one(
                {"_id": record_id},
                {"$set": {
                    "scan_id": scan_id,
                    "pair": pair,
                    "timestamp": timestamp,
                    "status": "failed",
                    "error_type": type(exc).__name__,
                    "error_status_code": getattr(exc, "status_code", None),
                    "advisory_only": True,
                    "decision_authority": False,
                }},
                upsert=True,
            )
        except Exception as persist_exc:
            logger.warning(
                "ralion_mari_failure_record_persist_failed scan_id=%s pair=%s error=%s",
                scan_id, pair, type(persist_exc).__name__,
            )
        return {"pair": pair, "attempted": True, "status": "failed"}
