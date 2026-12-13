import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from markets.providers.alpaca_market_data import AlpacaMarketData, AlpacaMarketDataError


VALID_ENV = {
    "ALPACA_API_KEY": "paper-key-placeholder",
    "ALPACA_API_SECRET": "paper-secret-placeholder",
    "ALPACA_BASE_URL": "https://paper-api.alpaca.markets",
    "ALPACA_DATA_URL": "https://data.alpaca.markets",
    "ALPACA_PAPER_ONLY": "true",
    "ALPACA_LIVE_ENABLED": "false",
}


def bars(start: int, count: int) -> list[dict]:
    return [
        {"t": f"2026-12-01T{(start + i) % 24:02d}:00:00Z",
         "o": 100, "h": 102, "l": 99, "c": 101, "v": 10}
        for i in range(count)
    ]

def bars_15m(count: int) -> list[dict]:
    start = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    return [
        {
            "t": (start + timedelta(minutes=15 * i)).isoformat().replace("+00:00", "Z"),
            "o": 100, "h": 102, "l": 99, "c": 101, "v": 10,
        }
        for i in range(count)
    ]


class AlpacaMarketDataHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_requests_historical_window_and_follows_all_pages(self):
        with patch.dict(os.environ, VALID_ENV, clear=True):
            market = AlpacaMarketData()
        market._get = AsyncMock(side_effect=[
            {"bars": {"BTC/USD": bars(0, 60)}, "next_page_token": "page-2"},
            {"bars": {"BTC/USD": bars(0, 60)}, "next_page_token": None},
        ])

        candles = await market.get_ohlc("BTC/USD", interval=60)

        self.assertEqual(len(candles), 120)
        self.assertEqual(market._get.await_count, 2)
        first_params = market._get.await_args_list[0].args[1]
        second_params = market._get.await_args_list[1].args[1]
        self.assertEqual(first_params["timeframe"], "1Hour")
        self.assertEqual(first_params["limit"], 1000)
        self.assertIn("start", first_params)
        self.assertIn("end", first_params)
        self.assertEqual(second_params["page_token"], "page-2")
        self.assertEqual(first_params["sort"], "asc")

    async def test_repeated_page_token_fails_closed(self):
        with patch.dict(os.environ, VALID_ENV, clear=True):
            market = AlpacaMarketData()
        market._get = AsyncMock(return_value={
            "bars": {"BTC/USD": bars(0, 60)},
            "next_page_token": "same-token",
        })

        with self.assertRaisesRegex(AlpacaMarketDataError, "repeated a pagination token"):
            await market.get_ohlc("BTC/USD", interval=60)

    async def test_short_h1_history_falls_back_to_complete_m15_aggregation(self):
        with patch.dict(os.environ, VALID_ENV, clear=True):
            market = AlpacaMarketData()
        market._get = AsyncMock(side_effect=[
            {"bars": {"BTC/USD": bars(0, 15)}, "next_page_token": None},
            {"bars": {"BTC/USD": bars_15m(200)}, "next_page_token": None},
        ])

        candles = await market.get_ohlc("BTC/USD", interval=60)

        self.assertEqual(len(candles), 50)
        self.assertTrue(all(item["source"] == "alpaca_m15_aggregated_h1" for item in candles))
        self.assertEqual(market._get.await_count, 2)
        self.assertEqual(market._get.await_args_list[1].args[1]["timeframe"], "15Min")

    async def test_quote_requires_fresh_timestamp(self):
        with patch.dict(os.environ, VALID_ENV, clear=True):
            market = AlpacaMarketData()
        market._get = AsyncMock(return_value={
            "quotes": {"BTC/USD": {
                "bp": 100, "ap": 101,
                "t": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            }}
        })
        quote = await market.get_ticker("BTC/USD")
        self.assertEqual(quote["source"], "alpaca_read_only")

    async def test_stale_quote_is_rejected(self):
        with patch.dict(os.environ, VALID_ENV, clear=True):
            market = AlpacaMarketData()
        market._get = AsyncMock(return_value={
            "quotes": {"BTC/USD": {"bp": 100, "ap": 101, "t": "2020-01-01T00:00:00Z"}}
        })
        with self.assertRaisesRegex(AlpacaMarketDataError, "stale or future-dated"):
            await market.get_ticker("BTC/USD")

    async def test_m15_aggregation_discards_incomplete_hours(self):
        with patch.dict(os.environ, VALID_ENV, clear=True):
            market = AlpacaMarketData()
        incomplete = bars_15m(199)
        market._get = AsyncMock(side_effect=[
            {"bars": {"BTC/USD": bars(0, 15)}, "next_page_token": None},
            {"bars": {"BTC/USD": incomplete}, "next_page_token": None},
        ])

        with self.assertRaisesRegex(AlpacaMarketDataError, "complete H1 candles aggregated"):
            await market.get_ohlc("BTC/USD", interval=60)


if __name__ == "__main__":
    unittest.main()
