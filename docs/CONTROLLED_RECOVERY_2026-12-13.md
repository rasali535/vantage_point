# Vantage Point Controlled Recovery — 13 December 2026

Repository: `rasali535/vantage_point`  
Production service: Render `vantage_point`  
MongoDB database: `action_point`  
Broker: Alpaca paper trading only  
Recovery branch: `fix/controlled-recovery-final-20261213`  
Pull request: #107

## Root-cause findings

1. **New-entry permission was coupled to the autopilot worker.** Disabling the worker/execution flag could also disable protective management. There was no separate, explicit new-entry permission.
2. **Broker order history was truncated and crypto fees were omitted.** The prior adapter requested only the newest 100 orders. It also compared gross filled quantities with broker net holdings without applying Alpaca's credited-asset crypto fees, which can reduce the crypto quantity credited on buys.
3. **Position controls were not reconciled against broker positions.** Closed broker positions could leave stale protective-control documents in MongoDB.
4. **Gross exposure omitted pending BUY notional.** The risk gate counted pending BUY orders for position count, but did not reserve their notional when calculating gross-exposure headroom.
5. **Protective exit telemetry was insufficient.** Trailing-stop decisions did not log enough trigger context to diagnose rapid exits. The recovery uses the Alpaca quote provider for Alpaca positions and records the trigger inputs; the momentum/trailing-stop strategy itself is not changed.
6. **Candle validation checked completion and minimum count, but not freshness or ordering.** The Alpaca H1 endpoint could return fewer than 50 candles even when M15 history was available.
7. **XAU/USD had no provider fallback.** The router used Exness only, even though a read-only Twelve Data adapter already exists for XAU/USD.
8. **Mari requests were sent in a burst and failure records omitted HTTP status codes.** The live recovery deployment exposed HTTP 429 responses across all five market requests. The cause is rate limiting, not an authentication or route failure.

## Changes in PR #107

- Adds `paper_runtime.autopilot.new_entries_enabled`; only explicit `true` permits new entries. Missing or false means paused.
- Keeps the worker, Alpaca position reads, and protective-exit manager enabled while entry permission is false.
- Fetches Alpaca orders in 500-order pages using `before_order_id`; the protective monitor uses the lightweight `status=open` query.
- Fetches paginated Alpaca FILL, CFEE, FEE, TRANS and MISC account activities, plus the broker's account-level portfolio history.
- Reconciles signed individual fill quantities, including partial fills, against broker positions after applying base-asset crypto fees.
- Computes gross and fee-adjusted net realized P&L using individual fill prices and timestamps; missing fill/fee activities fail closed.
- Compares broker equity against Alpaca portfolio history and reports external cash flows or non-trade asset adjustments that need review.
- Records every reconciliation in `alpaca_paper_reconciliation`.
- Marks stale position-control documents as orphaned/manual-review-required; does not delete or fabricate records.
- Blocks new BUYs when reconciliation is incomplete or discrepancies remain.
- Includes pending BUY notional in gross-exposure headroom and blocks if an active market BUY cannot be valued.
- Adds M15/H1 freshness and ordering checks.
- Aggregates H1 from four complete, contiguous M15 bars when the Alpaca H1 history is insufficient.
- Adds a read-only Twelve Data fallback for XAU/USD only; crypto remains Alpaca-only.
- Uses Alpaca market quotes for Alpaca protective exit decisions and logs the stop trigger inputs.
- Records Mari HTTP status codes without response bodies or secrets.
- Serializes Mari advisory requests, spaces calls by a configurable interval, and honors HTTP 429 `Retry-After` cooldowns so one scan does not burst five requests at once.

## Production runtime action already taken

The MongoDB `paper_runtime` document for `_id=autopilot` now has:

- `enabled=true`
- `mode=paper`
- `exchange_order_submitted=false`
- `new_entries_enabled=false`
- `new_entries_pause_reason=controlled_recovery`

This field is not enforced by the currently deployed build until PR #107 is deployed. The current production code must not be described as paused until deployment is verified.

## Validation and release gates

PR #107 adds tests for:
- Explicit opt-in entry permission.
- Pending BUY exposure reservations.
- Partial/cancelled fill reconciliation.
- Broker positions with unmatched fills and unsupported assets.
- Weighted-average gross realized P&L.
- Alpaca order pagination.
- Stale, future-dated, duplicate and out-of-order candles.
- H1 aggregation from complete M15 candles.
- XAU/USD read-only fallback.
- Safe Mari HTTP status diagnostics.

Release remains blocked until CI passes, Render deploys the merged commit, and a live read-only broker sync produces a durable reconciliation report.

## Manual review required

Orphaned protective controls are preserved and flagged for manual review. They must be reconciled against the broker position and order history before being acknowledged. No control document is silently deleted.

## Restart criteria

New entries must remain disabled until:
- Broker positions and signed filled quantities reconcile.
- Every open broker position has a valid protective control.
- No orphaned active protective controls remain unreviewed.
- Broker cash/equity are read from Alpaca and gross realized P&L is independently computed from order fills.
- Risk limits and pending-order exposure tests pass.
- M15/H1 data passes freshness and ordering checks.
- Mari HTTP status is understood and advisory-only behavior is preserved.
- Paper-only endpoint guards are verified.
- The operator explicitly approves re-enabling entries.

No account reset, funding, forced liquidation, order cancellation, live trading, or strategy conversion to scalping is part of this recovery.
