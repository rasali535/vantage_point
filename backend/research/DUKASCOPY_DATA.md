# Dukascopy historical data acquisition

This workflow obtains **offline research data only**. It does not connect to the
Vantage runtime, MongoDB, paper account, broker account, or order execution.

Dukascopy is the selected initial research source because its public historical
data tooling supports XAU/USD, EUR/USD and GBP/USD, 15-minute and hourly bars,
and separate bid and ask price exports. The feed is a Dukascopy quote source;
it is not an Exness execution-price archive. Results must therefore be treated
as cross-provider research, not proof of Exness fill quality.

## 1. Download the four files per instrument

Install/use Node.js and run the documented `dukascopy-node` CLI. Download a
multi-year range where available; the example below uses 2023-01-01 through
2026-12-01. The end date is a boundary, so adjust it to the desired completed
history window.

Run each command from `backend/` (or change the output paths accordingly):

```bash
npx dukascopy-node -i xauusd -from 2023-01-01 -to 2026-12-01 -t m15 -f csv -p bid
npx dukascopy-node -i xauusd -from 2023-01-01 -to 2026-12-01 -t m15 -f csv -p ask
npx dukascopy-node -i xauusd -from 2023-01-01 -to 2026-12-01 -t h1 -f csv -p bid
npx dukascopy-node -i xauusd -from 2023-01-01 -to 2026-12-01 -t h1 -f csv -p ask
```

Repeat with `eurusd` and `gbpusd`. The CLI writes CSV files under its
download directory; use the exact generated filenames as the merger inputs.
The expected source schema is `timestamp,open,high,low,close,volume`.
Timestamps emitted by dukascopy-node are Unix milliseconds.

For repeatable downloads, keep the same date range and preserve the raw files.
Do not silently fill missing candles or substitute one side's data for the
other. Missing intervals can occur around market closures; bid and ask files
must still align exactly for every candle that is present.

## 2. Merge bid and ask into replay-ready files

From `backend/`, run:

```bash
python -m scripts.merge_dukascopy_exports \
  --symbol XAUUSD \
  --m15-bid download/xauusd-m15-bid.csv \
  --m15-ask download/xauusd-m15-ask.csv \
  --h1-bid download/xauusd-h1-bid.csv \
  --h1-ask download/xauusd-h1-ask.csv \
  --output-dir data/dukascopy
```

Repeat for `EURUSD` and `GBPUSD`, changing the symbol and input paths.
The merger:

- validates required columns, positive prices, OHLC geometry and unique timestamps;
- normalizes Unix milliseconds to UTC epoch seconds;
- requires exact bid/ask timestamp alignment and valid ask >= bid prices;
- checks 15m and 1h UTC candle-boundary alignment;
- writes 15m mid OHLC plus all bid/ask OHLC fields, and 1h mid OHLC;
- does not interpolate missing intervals or contact any external service.

Output filenames:

- `data/dukascopy/xauusd_15m_bidask.csv`
- `data/dukascopy/xauusd_1h_mid.csv`

## 3. Run the offline replay

From `backend/`:

```bash
python -m scripts.run_historical_replay \
  --pair XAU/USD \
  --m15 data/dukascopy/xauusd_15m_bidask.csv \
  --h1 data/dukascopy/xauusd_1h_mid.csv \
  --initial-balance 100 \
  --risk-pct 2 \
  --slippage-bps 0.5 \
  --fee-rate 0.0001 \
  --output reports/xauusd_replay.json
```

The 15m output carries bid/ask OHLC, so no fixed `--spread` is needed.
Repeat for EUR/USD and GBP/USD. Review the actual Dukascopy spread distribution
and replace generic fee/slippage assumptions with verified, instrument-specific
costs before interpreting performance.

## 4. Data-quality gates before interpreting results

- Use the same UTC date range across instruments where data is available.
- Prefer at least 800 15m candles for the current four walk-forward windows;
  several months or more is preferable.
- Inspect first/last timestamps, candle counts, duplicate timestamps, missing
  intervals and bid/ask spread percentiles for every instrument.
- Keep the original raw bid and ask exports with the generated merged files.
- Record provider, download date, instrument, date range, timeframe and cost
  assumptions with the research report.
- Do not select a strategy from full-period results alone. Evaluate chronological
  holdout and each walk-forward fold, including trade counts and drawdown.
- Dukascopy bid/ask quotes may differ from the eventual broker's quotes,
  spreads, commissions, swaps, execution and slippage. Do not treat the replay
  as broker-specific execution validation.

No research filter is connected to the running paper strategy by this workflow.
Any later paper-only strategy change requires separate test evidence and the
user's explicit approval.
