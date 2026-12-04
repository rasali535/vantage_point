import unittest
from datetime import datetime, timezone

from paper_trading.market_hours import market_entry_block_reason


class TwelveDataPriceProxyFreshnessTests(unittest.TestCase):
    def test_twelve_data_candle_price_proxy_uses_candle_freshness_window(self):
        now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
        ticker = {
            "timestamp": (now.timestamp() - 5 * 60),
            "source": "twelve_data_m15_close",
            "last": 2000,
        }
        m15 = [{"timestamp": now.timestamp() - 15 * 60}]
        h1 = [{"timestamp": now.timestamp() - 60 * 60}]
        self.assertIsNone(market_entry_block_reason("XAU/USD", ticker, m15, h1, now=now))

    def test_real_tick_still_requires_two_minute_freshness(self):
        now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
        ticker = {"timestamp": now.timestamp() - 5 * 60, "source": "exness_read_only", "last": 2000}
        m15 = [{"timestamp": now.timestamp() - 15 * 60}]
        h1 = [{"timestamp": now.timestamp() - 60 * 60}]
        reason = market_entry_block_reason("XAU/USD", ticker, m15, h1, now=now)
        self.assertIn("Live quote is stale", reason)


if __name__ == "__main__":
    unittest.main()
