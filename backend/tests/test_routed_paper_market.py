import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from markets.providers.routed_paper import RoutedPaperMarketData
from markets.providers.alpaca_market_data import AlpacaMarketDataError


class RoutedPaperMarketDataTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.exness = MagicMock()
        self.exness.supports_pair.return_value = True
        from datetime import datetime, timezone
        self.exness.get_ticker = AsyncMock(return_value={
            "source": "exness", "last": 2000,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        self.exness.get_ohlc = AsyncMock(return_value=[{"close": 2000}])
        self.alpaca = MagicMock()
        self.alpaca.supports_pair.side_effect = lambda pair: pair in {"BTC/USD", "AAPL/USD"}
        self.alpaca.get_ticker = AsyncMock(return_value={"source": "alpaca_read_only", "last": 100})
        self.alpaca.get_ohlc = AsyncMock(return_value=[{"close": 100}])
        self.twelve_data = MagicMock()
        self.twelve_data.get_ticker = AsyncMock(return_value={
            "source": "twelve_data", "last": 1999,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        self.twelve_data.get_ohlc = AsyncMock(side_effect=self._fresh_candles)
        self.router = RoutedPaperMarketData(
            exness=self.exness, alpaca=self.alpaca, twelve_data=self.twelve_data
        )

    async def _fresh_candles(self, pair, interval=15):
        now = datetime.now(timezone.utc)
        duration = interval * 60
        return [
            {
                "timestamp": int((now - timedelta(seconds=duration * (61 - index))).timestamp()),
                "open": 1998, "high": 2001, "low": 1997, "close": 1999,
            }
            for index in range(60)
        ]

    def test_allowlist_check_does_not_require_alpaca_credentials(self):
        with patch.dict(os.environ, {}, clear=True):
            router = RoutedPaperMarketData()
            self.assertTrue(router.supports_pair("XAU/USD"))
            self.assertTrue(router.supports_pair("BTC/USD"))
            self.assertFalse(router.supports_pair("EUR/USD"))
            self.assertFalse(router.supports_pair("AAPL/USD"))

    def test_equity_allowlist_is_read_without_constructing_provider(self):
        with patch.dict(os.environ, {"ALPACA_EQUITY_SYMBOLS": "AAPL,MSFT"}, clear=True):
            router = RoutedPaperMarketData()
            self.assertTrue(router.supports_pair("AAPL/USD"))
            self.assertTrue(router.supports_pair("MSFT/USD"))
            self.assertFalse(router.supports_pair("SPX500/USD"))

    async def test_gold_routes_only_to_exness(self):
        result = await self.router.get_ticker("XAU/USD")
        self.assertEqual(result["source"], "exness")
        self.exness.get_ticker.assert_awaited_once_with("XAU/USD")
        self.alpaca.get_ticker.assert_not_awaited()

    async def test_crypto_routes_only_to_alpaca(self):
        result = await self.router.get_ticker("BTC/USD")
        self.assertEqual(result["source"], "alpaca_read_only")
        self.alpaca.get_ticker.assert_awaited_once_with("BTC/USD")
        self.exness.get_ticker.assert_not_awaited()

    async def test_gold_falls_back_to_twelve_data_when_exness_fails(self):
        self.exness.get_ticker.side_effect = RuntimeError("Exness unavailable")
        result = await self.router.get_ticker("XAU/USD")
        self.assertEqual(result["source"], "twelve_data_fallback")
        self.assertEqual(result["fallback_from"], "exness")
        self.twelve_data.get_ticker.assert_awaited_once_with("XAU/USD")
        self.alpaca.get_ticker.assert_not_awaited()

    async def test_gold_falls_back_when_exness_quote_is_stale(self):
        self.exness.get_ticker.return_value["timestamp"] = "2020-01-01T00:00:00Z"
        result = await self.router.get_ticker("XAU/USD")
        self.assertEqual(result["source"], "twelve_data_fallback")
        self.twelve_data.get_ticker.assert_awaited_once_with("XAU/USD")

    async def test_gold_candle_fallback_is_read_only(self):
        self.exness.get_ohlc.side_effect = RuntimeError("Exness unavailable")
        result = await self.router.get_ohlc("XAU/USD", interval=60)
        self.assertEqual(result[0]["close"], 1999)
        self.twelve_data.get_ohlc.assert_awaited_once_with("XAU/USD", interval=60)

    async def test_crypto_does_not_fall_back_to_twelve_data_or_exness(self):
        self.alpaca.get_ticker.side_effect = AlpacaMarketDataError("feed unavailable")
        with self.assertRaises(AlpacaMarketDataError):
            await self.router.get_ticker("BTC/USD")
        self.twelve_data.get_ticker.assert_not_awaited()
        self.exness.get_ticker.assert_not_awaited()

    async def test_equity_routes_only_to_alpaca(self):
        await self.router.get_ohlc("AAPL/USD", interval=60)
        self.alpaca.get_ohlc.assert_awaited_once_with("AAPL/USD", interval=60)
        self.exness.get_ohlc.assert_not_awaited()

    async def test_unsupported_pair_fails_without_fallback(self):
        with self.assertRaises(AlpacaMarketDataError):
            await self.router.get_ticker("EUR/USD")
        self.exness.get_ticker.assert_not_awaited()
        self.alpaca.get_ticker.assert_not_awaited()

    async def test_alpaca_failure_does_not_fall_back_to_exness(self):
        self.alpaca.get_ticker.side_effect = AlpacaMarketDataError("feed unavailable")
        with self.assertRaises(AlpacaMarketDataError):
            await self.router.get_ticker("BTC/USD")
        self.exness.get_ticker.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
