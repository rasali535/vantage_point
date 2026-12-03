from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

from scripts.merge_dukascopy_exports import merge_sides, write_csv


class DukascopyExportMergeTests(unittest.TestCase):
    def _write(self, path: Path, rows: list[dict]) -> None:
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(
                handle, fieldnames=["timestamp", "open", "high", "low", "close", "volume"]
            )
            writer.writeheader()
            writer.writerows(rows)

    def test_merges_aligned_bid_ask_and_normalizes_milliseconds(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bid = root / "bid.csv"
            ask = root / "ask.csv"
            timestamp = 1_700_000_100_000  # UTC-aligned 15m candle, milliseconds
            self._write(bid, [{
                "timestamp": timestamp, "open": 100, "high": 102,
                "low": 99, "close": 101, "volume": 1,
            }])
            self._write(ask, [{
                "timestamp": timestamp, "open": 100.2, "high": 102.2,
                "low": 99.2, "close": 101.2, "volume": 1,
            }])

            rows = merge_sides(str(bid), str(ask), 900)

            self.assertEqual(rows[0]["timestamp"], timestamp // 1000)
            self.assertAlmostEqual(rows[0]["open"], 100.1)
            self.assertAlmostEqual(rows[0]["bid_open"], 100)
            self.assertAlmostEqual(rows[0]["ask_open"], 100.2)

            output = root / "merged.csv"
            write_csv(output, rows, include_quotes=True)
            with output.open(encoding="utf-8") as handle:
                header = next(csv.reader(handle))
            self.assertIn("bid_close", header)
            self.assertIn("ask_close", header)

    def test_rejects_unaligned_bid_ask_timestamps(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bid, ask = root / "bid.csv", root / "ask.csv"
            self._write(bid, [{
                "timestamp": 1_700_000_100, "open": 1, "high": 1.1,
                "low": 0.9, "close": 1, "volume": 1,
            }])
            self._write(ask, [{
                "timestamp": 1_700_000_200, "open": 1.01, "high": 1.11,
                "low": 0.91, "close": 1.01, "volume": 1,
            }])
            with self.assertRaisesRegex(ValueError, "timestamps do not match"):
                merge_sides(str(bid), str(ask), 900)

    def test_rejects_ask_below_bid(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bid, ask = root / "bid.csv", root / "ask.csv"
            timestamp = 1_700_000_100
            self._write(bid, [{
                "timestamp": timestamp, "open": 1.01, "high": 1.1,
                "low": 0.9, "close": 1, "volume": 1,
            }])
            self._write(ask, [{
                "timestamp": timestamp, "open": 1, "high": 1.09,
                "low": 0.89, "close": 0.99, "volume": 1,
            }])
            with self.assertRaisesRegex(ValueError, "below bid"):
                merge_sides(str(bid), str(ask), 900)


if __name__ == "__main__":
    unittest.main()
