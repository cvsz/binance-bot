# Deterministic Paper Execution Simulator

## Scope and safety

This module is an offline simulator prototype. It is not wired into `PaperBroker`, `Engine`, or live order submission. It does not change existing Binance Spot behavior. The existing `PaperBroker` remains immediate all-or-nothing fill with fixed fee/slippage.

## Implemented in this prototype

- Timestamped bid/ask depth snapshots with strict price ordering.
- Deterministic latency: execution uses the first eligible snapshot at or after submission plus configured latency.
- Marketable order book walking, participation caps, fee calculation and partial fills.
- Stale decision-data rejection and order expiry/cancellation.
- Client-order idempotency and shared-depth consumption within one simulator process.
- Optional versioned SQLite ledger with WAL/FULL synchronous durability; order request/result and consumed depth are committed in one transaction. Pending orders and terminal results survive restart when the same configuration is supplied.

## Known gaps before PaperBroker integration

- Durable ledger is opt-in (`db_path`); in-memory mode remains non-durable. SQLite state is local to this simulator and is not yet reconciled with PaperBroker balances/positions.
- No atomic transaction spanning simulator ledger plus PaperBroker balances/positions; no PaperBroker/Runner restart reconciliation or exchange-style unknown-order-state recovery.
- No cancellation races, exchange rejection taxonomy, queue priority, maker orders, market impact model, or latency distribution calibration.
- No integration into PaperBroker/Runner and no 14-day paper evidence.
- Book snapshots must be supplied by a deterministic replay harness; this module does not fetch market data.

## Required next validation

1. Add persistent order/fill ledger with atomic state updates and restart replay.
2. Add failure injection around persistence, cancellation, duplicate IDs and partial fills.
3. Validate price/quantity precision, minimum notional and quote/base fee accounting.
4. Integrate behind paper-only configuration after independent review; never reuse this simulator in live mode.
5. Run deterministic replay tests, then begin a new timestamped 14-day paper evidence window.

## Tests

```bash
python -m pytest tests/test_paper_execution.py
make ci
```
