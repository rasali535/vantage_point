# Vantage Point historical replay

This is an **offline research tool**. It does not connect to MongoDB, the running
paper account, a broker order API, or any live execution path.

## Input data

Supply two CSV files for the same instrument:

- 15-minute candles (--m15)
- 1-hour candles (--h1)

Required columns (CSV header):

    timestamp,open,high,low,close

Timestamps must be candle-open UTC times. Unix epoch seconds or timezone-aware
ISO-8601 timestamps are accepted. Rows must be strictly chronological with no
duplicate timestamps. OHLC prices must be positive and geometrically valid.

For realistic spread modelling, prefer one of these:

1. Full bid/ask OHLC columns on the 15-minute file:
   bid_open,bid_high,bid_low,bid_close,ask_open,ask_high,ask_low,ask_close
2. A per-candle full spread column in the instrument's price units.
3. An explicit fixed full spread passed with --spread.

The tool refuses to run when no spread source or explicit spread assumption is
provided. If bid/ask OHLC is available, it is used directly. The 1-hour file is
used for strategy context and does not need spread columns.

## Run

From the backend directory:

    python -m scripts.run_historical_replay --pair XAU/USD --m15 data/xau_15m.csv --h1 data/xau_1h.csv --slippage-bps 0.5 --fee-rate 0.0001 --initial-balance 100 --risk-pct 2 --max-daily-loss-pct 6 --max-drawdown-pct 12 --split 0.70 --output reports/xau_replay.json

If the 15-minute file has bid/ask OHLC or a per-row spread column, omit
--spread. Otherwise, provide a fixed full spread in absolute price units.
Do not use a spread quoted in pips unless it has first been converted to the
instrument's price units.

## Compared variants

- baseline: the existing Vantage 15m/1h EMA20/50 momentum strategy.
- adx_macd_confirmation: baseline entries additionally require 15m ADX14
  at least 25 and positive MACD histograms on both timeframes.
- low_volatility_guard: baseline entries are skipped when either timeframe
  is classified as high volatility by its trailing volatility history.

The filters are research hypotheses, not validated trading improvements. They
are not connected to the running paper strategy.

## Execution assumptions

- Signals are calculated only after the prior 15-minute candle has closed.
- A signal can fill no earlier than the next 15-minute candle open.
- Long entries pay ask; exits use bid. Spread is sourced from bid/ask candles,
  a per-row spread column, or the explicit fixed-spread assumption.
- Slippage is applied adversely on both sides.
- Fees are charged on each side's notional.
- Position sizing risks at most the configured percentage of current cash at
  the strategy stop and is capped by available cash (1x notional ceiling).
- Entry checks apply the configured daily-loss and peak-to-trough drawdown limits
  (defaults: 6% and 12%, matching Vantage's documented fallback policy values).
- Stop/target checks use bid OHLC. If both levels are touched within a candle,
  the stop is assumed to occur first. Opening gaps through a stop fill at the
  opening bid; a target gap is conservatively filled at the target.
- Open positions are closed at the final available bid close.

## Holdout methodology and limitations

The default split is chronological: 70% in-sample and 30% out-of-sample.
Out-of-sample replay starts with a fresh simulated balance at the split; older
candles are used only to warm up indicators. No random shuffling is used.

The report also runs four expanding-history walk-forward test windows. Each
window tests a separate 10% chronological block (60–70%, 70–80%, 80–90%,
90–100%), uses all earlier candles only for indicator warm-up, and starts with
a fresh simulated balance. At least 800 15-minute bars are required for these
four test windows. Fold-level results and pooled trade statistics are reported.

The replay does not reproduce every environment-specific RiskPolicy setting,
re-entry cooldown, market-hours/holiday gate, or multi-pair portfolio limit.
Set the CLI risk assumptions to match the policy you want to evaluate. It also
does not model swap/financing, latency, partial fills,
market impact, currency conversion, broker-specific margin rules, weekend
financing, or data-source outages. The current paper simulator's fee/slippage
defaults are only starting assumptions; use verified instrument-specific
historical costs wherever possible.

A meaningful evaluation should use multiple market regimes and longer
historical coverage, and should compare XAU/USD, EUR/USD and GBP/USD separately.
Do not select a variant using the full-period result or promote it based on one
holdout window. Require positive out-of-sample expectancy after costs, a
credible trade sample, and stable results across instruments and walk-forward
windows before considering any change to paper strategy rules.
