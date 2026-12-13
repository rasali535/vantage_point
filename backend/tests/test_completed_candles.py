import unittest
from datetime import datetime, timezone

from paper_trading.candles import completed_candles, validate_candle_freshness


class CompletedCandlesTests(unittest.TestCase):
    def test_excludes_current_open_candle(self):
        now = datetime(2026, 12, 4, 9, 7, tzinfo=timezone.utc)
        candles = [
            {"timestamp": now.timestamp() - 902, "close": 1.1},
            {"timestamp": now.timestamp(), "close": 1.2},
        ]
        result = completed_candles(candles, 15, now=now)
        self.assertEqual([item["close"] for item in result], [1.1])

    def test_waits_for_close_grace(self):
        now = datetime(2026, 12, 4, 9, 15, 1, tzinfo=timezone.utc)
        candle = [{"timestamp": datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc).timestamp()}]
        self.assertEqual(completed_candles(candle, 15, now=now), [])
        now = datetime(2026, 12, 4, 9, 15, 3, tzinfo=timezone.utc)
        self.assertEqual(len(completed_candles(candle, 15, now=now)), 1)

    def test_accepts_iso_and_millisecond_timestamps(self):
        now = datetime(2026, 12, 4, 10, 1, tzinfo=timezone.utc)
        candles = [
            {"timestamp": "2026-12-04T09:00:00Z"},
            {"timestamp": int(datetime(2026, 12, 4, 9, 15, tzinfo=timezone.utc).timestamp() * 1000)},
        ]
        self.assertEqual(len(completed_candles(candles, 15, now=now)), 2)

    def test_invalid_timestamps_are_excluded(self):
        now = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)
        candles = [{"close": 1.0}, {"timestamp": "not-a-time"}]
        self.assertEqual(completed_candles(candles, 15, now=now), [])

    def test_invalid_timeframe_is_rejected(self):
        with self.assertRaises(ValueError):
            completed_candles([], 0)

    def test_rejects_stale_completed_candle_series(self):
        now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
        candles = [{"timestamp": datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc).timestamp()}]
        with self.assertRaisesRegex(ValueError, "stale"):
            validate_candle_freshness(candles, 15, now=now)

    def test_rejects_duplicate_or_out_of_order_candles(self):
        now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
        candles = [
            {"timestamp": datetime(2026, 12, 4, 11, 15, tzinfo=timezone.utc).timestamp()},
            {"timestamp": datetime(2026, 12, 4, 11, 15, tzinfo=timezone.utc).timestamp()},
        ]
        with self.assertRaisesRegex(ValueError, "duplicated or out of order"):
            validate_candle_freshness(candles, 15, now=now)

    def test_accepts_recent_ordered_completed_candles(self):
        now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
        candles = [
            {"timestamp": datetime(2026, 12, 4, 11, 15, tzinfo=timezone.utc).timestamp()},
            {"timestamp": datetime(2026, 12, 4, 11, 30, tzinfo=timezone.utc).timestamp()},
        ]
        self.assertTrue(validate_candle_freshness(candles, 15, now=now))


if __name__ == "__main__":
    unittest.main()
