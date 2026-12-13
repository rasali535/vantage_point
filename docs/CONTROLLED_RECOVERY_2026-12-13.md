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
8. **Mari's API key exhausted its monthly request quota.** The connected Ralion Supabase records show 1,003 monthly requests against a 1,000-request limit, with 591 of 1,000 credits used. The Ralion endpoint maps `MARI_API_REQUEST_LIMIT_REACHED` to HTTP 429. This is not a burst-rate or authentication failure. A separate active `MARI AI` key is unused and has the required scopes, but switching keys requires operator approval; its 1,000-request limit would also be exhausted quickly at the current five-markets-per-15-minute cadence.
9. **The account-history sync exposed a Python local-import scoping bug.** A redundant `from decimal import Decimal` inside the sync function shadowed the module import, causing `UnboundLocalError` when the new history reconciliation referenced `Decimal` earlier in the function.
10. **Protective state was carried across separate trades.** New-entry updates replaced stop/target and entry IDs but did not clear the prior trade's `trailing_stop`, `high_water_mark`, `profit_lock_armed_at` or partial-take-profit IDs. The protective manager then reused an old trail that could sit above the new entry and trigger an immediate exit.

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
- Records Mari HTTP status and allowlisted error codes without response bodies or secrets.
- Serializes Mari advisory requests, spaces calls, honors HTTP 429 `Retry-After`, and opens a circuit breaker until the next UTC month when the API key's monthly request or credit quota is exhausted.
- Adds broker portfolio-history and TRANS/MISC activity capture to investigate account equity, cash-flow and non-trade asset movements.
- Removes the local `Decimal` import that shadowed the module import; adds traceback diagnostics and a sync regression test.
- Resets high-water mark, last mark, trailing stop, profit-lock timestamp and partial-take-profit state on every new entry; adds regression coverage.

## Production runtime action already taken

The MongoDB `paper_runtime` document for `_id=autopilot` now has:

- `enabled=true`
- `mode=paper`
- `exchange_order_submitted=false`
- `new_entries_enabled=false`
- `new_entries_pause_reason=controlled_recovery`

PR #107 is deployed. The entry pause is enforced by the production worker; position monitoring, broker reads and protective-exit management remain enabled.

## Production findings after fee-aware reconciliation

- Current Alpaca paper equity/cash: approximately $97,198.37.
- Broker-reported open positions and exposure: zero.
- No new orders were submitted during recovery.
- The fee-aware FILL/CFEE reconciliation cleared XRP's residual quantity.
- BTC and ETH's short-duration exits were traced to stale protective state carried into subsequent trades; PR #118 resets that state for future entries.
- BTC still has an unexplained net quantity of approximately 0.005378033; ETH approximately 0.323428884.
- Three stale protective-control records remain preserved and flagged for manual review.
- Gross realized P&L on matched fills: approximately -$855.64 (incomplete while BTC/ETH quantities remain unmatched).
- Recorded fees: approximately $477.75, split into $245.73 charged in crypto assets and $232.02 charged in USD.
- Matched-fill net P&L is incomplete until all broker quantities reconcile; crypto-denominated fees are not subtracted again from fill cashflow P&L.
- Fill cashflow P&L after USD fees: approximately -$2,068.86.
- Broker account P&L versus $100,000 base value: approximately -$2,801.63.
- The remaining $732.77 account-to-fill-cashflow gap is close to the approximately $735.07 cost basis of unmatched BTC/ETH quantities. This is a diagnostic correlation, not proof of the disposal mechanism.
- The last portfolio-history point is stale (12 Dec 2026 01:00 UTC); current equity is approximately $1,707.61 below that point. The difference between account equity versus base value and fill-derived net P&L remains unexplained and must be reconciled.
- Mari advisory is blocked by the exhausted monthly request quota. The circuit breaker prevents repeated HTTP requests until the UTC month resets; no API key or quota was changed.

## Validation and release gates

PR #107, #113, #114, #115, #116 and #117 have passed CI and were deployed. PR #118 contains the new-entry protection-state reset and regression test; it must pass CI and deploy before any future paper entries are considered.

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
- Safe Mari HTTP status and quota-code diagnostics.
- Alpaca activity pagination and fee-aware reconciliation.
- Portfolio-history and cash-flow summaries.
- Non-trade asset activity detection.
- Portfolio sync regression coverage for Decimal scoping.

Release remains blocked until PR #117 passes CI, Render deploys the merged commit, and a live read-only broker sync produces a durable reconciliation report with no unexplained BTC/ETH quantities or stale protective controls.

## Manual review required

Orphaned protective controls are preserved and flagged for manual review. They must be reconciled against the broker position and order history before being acknowledged. No control document is silently deleted.

## Restart criteria

New entries must remain disabled until:
- Broker positions and signed filled quantities reconcile after all CFEE base-asset adjustments.
- Every open broker position has a valid protective control.
- No orphaned protective controls remain unreviewed.
- Broker cash/equity and portfolio history reconcile; all external cash flows and account-level P&L differences are explained.
- Gross and fee-adjusted net realized P&L are independently computed from individual fill activities.
- Risk limits and pending-order exposure tests pass.
- M15/H1 data passes freshness and ordering checks.
- Mari HTTP status is understood and advisory-only behavior is preserved.
- Paper-only endpoint guards are verified.
- The operator explicitly approves re-enabling entries.

No account reset, funding, forced liquidation, order cancellation, live trading, or strategy conversion to scalping is part of this recovery.
