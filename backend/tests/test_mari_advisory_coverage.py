import unittest
from unittest.mock import AsyncMock, patch

import agents.ralion_mari_advisory as mari_advisory
from agents.ralion_mari_advisory import collect_market_advisory


class _Collection:
    def __init__(self):
        self.records = {}

    async def update_one(self, query, update, upsert=False):
        self.records[query["_id"]] = update["$set"]


class _Database:
    def __init__(self):
        self.mari_advisories = _Collection()


class MariAdvisoryCoverageTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_market_is_persisted_under_its_own_scan_and_pair(self):
        db = _Database()
        proposal = {"action": "HOLD", "confidence": 0.5}
        analyse = AsyncMock(side_effect=[
            '{"summary":"EUR research"}',
            '{"summary":"GBP research"}',
            '{"summary":"Gold research"}',
        ])

        with patch.object(mari_advisory.ralion_mari_client, "url", "https://example.test"), patch.object(mari_advisory.ralion_mari_client, "api_key", "test-key"), \
             patch("agents.ralion_mari_advisory.ralion_mari_client.analyse", analyse), \
             patch.dict("os.environ", {"RALION_MARI_ADVISORY_ENABLED": "true"}):
            results = await __import__("asyncio").gather(*[
                collect_market_advisory(
                    db=db,
                    scan_id="cycle-123",
                    pair=pair,
                    ticker={"last": 1.0},
                    market={"timeframes": ["15m", "1h"]},
                    technical={"action": "HOLD"},
                    risk={"authoritative": True},
                    deterministic_proposal=proposal,
                    performance={"sample_size": 0},
                )
                for pair in ("EUR/USD", "GBP/USD", "XAU/USD")
            ])

        self.assertEqual(proposal, {"action": "HOLD", "confidence": 0.5})
        self.assertEqual(analyse.await_count, 3)
        self.assertEqual({item["status"] for item in results}, {"available"})
        self.assertEqual(
            set(db.mari_advisories.records),
            {"cycle-123:EUR_USD", "cycle-123:GBP_USD", "cycle-123:XAU_USD"},
        )
        self.assertTrue(all(row["advisory_only"] for row in db.mari_advisories.records.values()))
        self.assertTrue(all(row["decision_authority"] is False for row in db.mari_advisories.records.values()))

    async def test_mari_failure_is_recorded_without_raising(self):
        db = _Database()
        with patch.object(mari_advisory.ralion_mari_client, "url", "https://example.test"), patch.object(mari_advisory.ralion_mari_client, "api_key", "test-key"), \
             patch("agents.ralion_mari_advisory.ralion_mari_client.analyse", AsyncMock(side_effect=TimeoutError())), \
             patch.dict("os.environ", {"RALION_MARI_ADVISORY_ENABLED": "true"}):
            result = await collect_market_advisory(
                db=db, scan_id="cycle-fail", pair="EUR/USD", ticker={}, market={},
                technical={}, risk={}, deterministic_proposal={}, performance={},
            )

        self.assertEqual(result["status"], "failed")
        self.assertEqual(db.mari_advisories.records["cycle-fail:EUR_USD"]["status"], "failed")

    async def test_disabled_or_unconfigured_mari_is_skipped(self):
        db = _Database()
        with patch.object(mari_advisory.ralion_mari_client, "url", ""), patch.object(mari_advisory.ralion_mari_client, "api_key", ""), \
             patch("agents.ralion_mari_advisory.ralion_mari_client.analyse", AsyncMock()) as analyse, \
             patch.dict("os.environ", {"RALION_MARI_ADVISORY_ENABLED": "true"}):
            result = await collect_market_advisory(
                db=db, scan_id="cycle-skip", pair="EUR/USD", ticker={}, market={},
                technical={}, risk={}, deterministic_proposal={}, performance={},
            )

        self.assertEqual(result["status"], "skipped")
        analyse.assert_not_awaited()
        self.assertEqual(db.mari_advisories.records, {})


if __name__ == "__main__":
    unittest.main()
