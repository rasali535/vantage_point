"""Run an offline historical replay from 15m and 1h CSV files.

Example:
python -m scripts.run_historical_replay --pair XAU/USD --m15 data/xau_15m.csv --h1 data/xau_1h.csv --spread 0.30
"""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

from research.historical_replay import ReplayConfig, ReplayCosts, compare_variants


def read_csv(path: str) -> list[dict]:
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"CSV file not found: {file_path}")
    with file_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        required = {"timestamp", "open", "high", "low", "close"}
        if not required.issubset(set(reader.fieldnames or [])):
            raise ValueError(f"{file_path} must include columns: {', '.join(sorted(required))}")
        return [dict(row) for row in reader]


def main() -> int:
    parser = argparse.ArgumentParser(description="Offline Vantage Point historical replay (no trading).")
    parser.add_argument("--pair", required=True, choices=("XAU/USD", "EUR/USD", "GBP/USD"))
    parser.add_argument("--m15", required=True, help="15m OHLC CSV; timestamps are candle-open UTC.")
    parser.add_argument("--h1", required=True, help="1h OHLC CSV; timestamps are candle-open UTC.")
    parser.add_argument("--spread", type=float, default=None, help="Fixed full spread in price units. Prefer bid/ask OHLC or a per-row spread column.")
    parser.add_argument("--slippage-bps", type=float, default=0.5, help="Per-side slippage in basis points.")
    parser.add_argument("--fee-rate", type=float, default=0.0001, help="Fee rate charged on each side's notional.")
    parser.add_argument("--initial-balance", type=float, default=100.0)
    parser.add_argument("--risk-pct", type=float, default=2.0)
    parser.add_argument("--max-daily-loss-pct", type=float, default=6.0)
    parser.add_argument("--max-drawdown-pct", type=float, default=12.0)
    parser.add_argument("--split", type=float, default=0.70, help="Chronological in-sample fraction (0.50–0.85).")
    parser.add_argument("--output", default="-", help="JSON output path, or - for stdout.")
    args = parser.parse_args()

    costs = ReplayCosts(
        fixed_spread=args.spread,
        slippage_bps=args.slippage_bps,
        fee_rate=args.fee_rate,
    )
    config = ReplayConfig(
        initial_balance=args.initial_balance,
        risk_pct=args.risk_pct,
        max_daily_loss_pct=args.max_daily_loss_pct,
        max_drawdown_pct=args.max_drawdown_pct,
    )
    report = compare_variants(
        args.pair, read_csv(args.m15), read_csv(args.h1), costs, config, args.split
    )
    rendered = json.dumps(report, indent=2, allow_nan=False)
    if args.output == "-":
        print(rendered)
    else:
        destination = Path(args.output)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(rendered + "\n", encoding="utf-8")
        print(f"Replay report written to {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
