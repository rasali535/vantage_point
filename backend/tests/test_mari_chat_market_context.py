import json
import unittest
from unittest.mock import AsyncMock, patch

from routes import chat


class MariChatMarketContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_market_context_fetches_all_configured_pairs_and_prioritises_gold(self):
        class FakeMarket:
            async def get_ticker(self, pair):
                if pair == "EUR/USD":
                    raise RuntimeError("provider unavailable")
                return {
                    "bid": 4200.0,
                    "ask": 4200.5,
                    "last": 4200.25,
                    "source": "test_feed",
                    "timestamp": "2026-12-04T10:00:00Z",
                    # Deliberately misleading fields must not be forwarded.
                    "high_24h": 99999,
                    "change_percent": 88,
                }

            async def get_ohlc(self, pair, interval):
                raise RuntimeError("candles unavailable")

        with patch.object(chat, "configured_pairs", return_value=["EUR/USD", "XAU/USD"]), patch.object(
            chat, "_market", FakeMarket()
        ):
            snapshot = json.loads(await chat._live_market_context())

        self.assertEqual(snapshot["quotes"][0]["pair"], "XAU/USD")
        self.assertEqual(snapshot["quotes"][0]["mid"], 4200.25)
        self.assertEqual(snapshot["quoted_pairs"], 1)
        self.assertEqual(snapshot["unavailable_pairs"][0]["pair"], "EUR/USD")
        self.assertNotIn("high_24h", snapshot["quotes"][0])
        self.assertNotIn("change_percent", snapshot["quotes"][0])

    async def test_market_context_reports_zero_quotes_without_fabricating_data(self):
        class EmptyMarket:
            async def get_ticker(self, pair):
                raise RuntimeError("no feed")

            async def get_ohlc(self, pair, interval):
                raise RuntimeError("no candles")

        with patch.object(chat, "configured_pairs", return_value=["XAU/USD"]), patch.object(
            chat, "_market", EmptyMarket()
        ):
            snapshot = json.loads(await chat._live_market_context())

        self.assertEqual(snapshot["quoted_pairs"], 0)
        self.assertEqual(snapshot["quotes"], [])
        self.assertEqual(snapshot["unavailable_pairs"][0]["pair"], "XAU/USD")


if __name__ == "__main__":
    unittest.main()
