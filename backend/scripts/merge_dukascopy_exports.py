"""Merge Dukascopy bid/ask candle exports into Vantage replay CSVs.

Dukascopy-node exports one price side per CSV. This script aligns bid and ask
candles by UTC candle-open timestamp and writes the schema consumed by
research.historical_replay. It performs no network access and cannot trade.
"""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
from pathlib import Path

FIELDS = ("open", "high", "low", "close")


def normalize_timestamp(value: str) -> int:
    raw = value.strip()
    if not raw:
        raise ValueError("Empty timestamp in Dukascopy CSV.")
    if raw.isdigit():
        stamp = int(raw)
        # dukascopy-node emits Unix milliseconds; accept seconds too.
        return stamp // 1000 if stamp > 100_000_000_000 else stamp
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("ISO timestamps must include a timezone.")
    return int(parsed.astimezone(timezone.utc).timestamp())


def read_side(path: str) -> dict[int, dict[str, float]]:
    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError(f"Input CSV not found: {source}")
    candles: dict[int, dict[str, float]] = {}
    with source.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        required = {"timestamp", *FIELDS}
        if not required.issubset(set(reader.fieldnames or [])):
            raise ValueError(f"{source} must contain columns {sorted(required)}")
        for row_number, row in enumerate(reader, start=2):
            timestamp = normalize_timestamp(row["timestamp"])
            if timestamp in candles:
                raise ValueError(f"{source}:{row_number}: duplicate timestamp {timestamp}")
            values = {field: float(row[field]) for field in FIELDS}
            if any(value <= 0 for value in values.values()):
                raise ValueError(f"{source}:{row_number}: prices must be positive")
            if values["high"] < max(values["open"], values["close"], values["low"]):
                raise ValueError(f"{source}:{row_number}: invalid OHLC high")
            if values["low"] > min(values["open"], values["close"], values["high"]):
                raise ValueError(f"{source}:{row_number}: invalid OHLC low")
            candles[timestamp] = values
    if not candles:
        raise ValueError(f"{source} contains no candle rows")
    return candles


def merge_sides(bid_path: str, ask_path: str, interval_seconds: int) -> list[dict]:
    bid = read_side(bid_path)
    ask = read_side(ask_path)
    if bid.keys() != ask.keys():
        missing_ask = sorted(bid.keys() - ask.keys())[:5]
        missing_bid = sorted(ask.keys() - bid.keys())[:5]
        raise ValueError(
            "Bid/ask timestamps do not match. "
            f"Missing ask timestamps (first 5): {missing_ask}; "
            f"missing bid timestamps (first 5): {missing_bid}"
        )
    rows = []
    for timestamp in sorted(bid):
        if timestamp % interval_seconds != 0:
            raise ValueError(
                f"Timestamp {timestamp} is not aligned to a {interval_seconds}s UTC candle boundary"
            )
        row = {"timestamp": timestamp}
        for field in FIELDS:
            bid_price, ask_price = bid[timestamp][field], ask[timestamp][field]
            if ask_price < bid_price:
                raise ValueError(
                    f"Ask {field} {ask_price} is below bid {field} {bid_price} at {timestamp}"
                )
            row[f"bid_{field}"] = bid_price
            row[f"ask_{field}"] = ask_price
            row[field] = (bid_price + ask_price) / 2.0
        rows.append(row)
    return rows


def write_csv(path: Path, rows: list[dict], include_quotes: bool) -> None:
    columns = ["timestamp", *FIELDS]
    if include_quotes:
        columns += [f"{side}_{field}" for side in ("bid", "ask") for field in FIELDS]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Merge Dukascopy bid/ask exports for offline Vantage historical replay."
    )
    parser.add_argument("--symbol", required=True, choices=("XAUUSD", "EURUSD", "GBPUSD"))
    parser.add_argument("--m15-bid", required=True)
    parser.add_argument("--m15-ask", required=True)
    parser.add_argument("--h1-bid", required=True)
    parser.add_argument("--h1-ask", required=True)
    parser.add_argument("--output-dir", default="data/dukascopy")
    args = parser.parse_args()

    output = Path(args.output_dir)
    m15 = merge_sides(args.m15_bid, args.m15_ask, 900)
    h1 = merge_sides(args.h1_bid, args.h1_ask, 3600)
    m15_path = output / f"{args.symbol.lower()}_15m_bidask.csv"
    h1_path = output / f"{args.symbol.lower()}_1h_mid.csv"
    write_csv(m15_path, m15, include_quotes=True)
    write_csv(h1_path, h1, include_quotes=False)

    print(f"{args.symbol}: {len(m15)} aligned 15m candles -> {m15_path}")
    print(f"{args.symbol}: {len(h1)} aligned 1h candles -> {h1_path}")
    print(f"15m UTC range: {datetime.fromtimestamp(m15[0]['timestamp'], timezone.utc)} "
          f"to {datetime.fromtimestamp(m15[-1]['timestamp'], timezone.utc)}")
    print(f"1h UTC range: {datetime.fromtimestamp(h1[0]['timestamp'], timezone.utc)} "
          f"to {datetime.fromtimestamp(h1[-1]['timestamp'], timezone.utc)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
