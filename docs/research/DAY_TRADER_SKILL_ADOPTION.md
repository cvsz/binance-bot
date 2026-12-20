# Day Trader Skill Adoption Assessment

**Date:** 2026-12-20  
**Target:** `cvsz/binance-bot`  
**Canonical integration branch:** `main`  
**External project:** [Jakeschincariol/day-trader-skill](https://github.com/Jakeschincariol/day-trader-skill)  
**External commit reviewed:** `3d0f4ef6986f4984b7c6bd46f7ff4f87744c3abd` (main)  
**License:** MIT (Copyright 2026 Jake Schincariol)

## Decision

**Do not vendor or merge the external project wholesale.** Adopt selected design patterns only after Binance-specific adaptation and regression testing. The external project is a US-equities/NYSE/Alpaca-oriented Claude skill pack, while this repository is a long-only Binance Spot engine built around `Engine`, `RiskManager`, `Broker`, `Store`, CCXT and SQLite. The external order schema, market calendar, asset validation, price feeds, execution assumptions and broker workflow are not drop-in compatible.

This document is an architecture/research deliverable. It does not authorize live trading, add an execution path, change public contracts, or alter the existing risk gates.

## External project inventory reviewed

The upstream repository contains eleven skill directories and standard-library Python tools:

| Skill | Main responsibility | Relevance to Binance Spot |
|---|---|---|
| trader-scanner | US equity universe, daily setups, opening-range breakout scan | Strategy research pattern only; universe and feed are incompatible |
| trader-news | Yahoo RSS and SEC filing monitor | Optional research input; not an execution signal |
| trader-entry | Closed-bar trigger and watch loop | Useful causal-bar discipline; adapt to Binance OHLCV |
| trader-exit | Stop/target plan, ATR and opening-range stops | Stop planning pattern; existing RiskManager remains authoritative |
| trader-timemachine | Intraday Monte Carlo and historical setup replay | Research idea only; current model omits exchange microstructure and execution costs |
| trader-risk | Pre-trade order validation, exposure, stop, daily limits, duplicate checks | Useful checklist; incompatible Alpaca schema and file-backed state |
| trader-budget | Position sizing against loss, cash and position caps | Concept overlaps existing RiskManager; do not introduce a second authority |
| trader-broker | Human approval ticket and broker handoff | Approval UX pattern only; Alpaca connector must not be imported |
| trader-alerts | Price/stop/time alerts | Useful read-only notification pattern |
| trader-analyst | SEC XBRL earnings facts | US equity-specific; not applicable to spot crypto valuation |
| trader-pelosi | US Congress trading disclosures | Not applicable to Binance Spot |

The external README documents Yahoo Finance chart endpoints, Nasdaq Trader symbol directories, SEC EDGAR and House Clerk sources. These are not authoritative Binance market data. Yahoo chart data is explicitly described upstream as unofficial and potentially delayed.

## Source-level findings

### Reusable design ideas

1. **Explicit pre-trade gate:** a proposed order is validated before it is presented for approval.
2. **Exact-order binding:** a risk verdict is fingerprinted against the exact order; edits invalidate the old verdict.
3. **Exit availability:** risk checks distinguish risk-increasing entries from position-reducing exits so a daily entry limit cannot trap an existing position.
4. **Conservative entry reference:** risk is calculated from a fresh price rather than trusting a stale plan price.
5. **Deterministic simulation:** Monte Carlo uses a fixed seed and records the sampling window and replay parameters.
6. **Human-readable audit trail:** PASS/BLOCK reasons and user decisions are recorded separately.
7. **Offline fixtures:** tests use saved fixtures rather than network calls.

These are patterns to compare against the target's existing controls, not evidence that the upstream implementation is safer or more accurate.

### Non-portable assumptions and risks

- `trader-risk/check.py` validates US stock/ETF tickers, OCC options symbols, Alpaca order fields, NYSE trading hours and US-specific day-trading controls. It rejects crypto assets. Its order model cannot validate Binance symbol filters, base/quote precision, LOT_SIZE, MARKET_LOT_SIZE, MIN_NOTIONAL/NOTIONAL, exchange order types, or Binance client order IDs.
- `trader-broker/ticket.py` prepares Alpaca-shaped order payloads and an approval log. The skill instructions rely on a separate Alpaca MCP server for actual broker submission. Do not connect that flow to Binance or bypass `LiveBroker`.
- Risk and broker state are JSON files under a shared `trader/` directory. This is not a replacement for the target's SQLite transaction model, process lock, idempotent trade event key, or order recovery.
- The upstream entry/exit logic is long-only US equity intraday logic and hardcodes NYSE hours/holidays. Binance Spot is continuously traded; NYSE session gates must not be transplanted.
- The Time Machine resamples intraday OHLC ratios by time-of-day from a limited historical window. Its own documentation warns that it is not a prediction. It does not model Binance order-book depth, spread, queue priority, fees by account/tier, latency, partial fills, exchange filters, outages, gaps in market data, or actual order-state recovery. Its output must not be used as an expected-value or profitability claim.
- Scanner/news/analyst data providers and SEC-specific user-agent requirements do not belong in the Binance execution path.
- The upstream scripts perform outbound HTTP requests to third-party endpoints and read/write local JSON. Any later reuse requires explicit timeouts, bounded response sizes, input validation, atomic writes, safe path handling, source freshness checks, and offline tests.
- The upstream approval sequence (risk PASS + typed yes + connector permission) is a useful UX pattern but does not replace the target's own live-money gates and explicit operator authorization.

## Target architecture compatibility

The target already centralizes trading decisions in `bot/engine.py`, risk decisions in `bot/risk.py`, execution in `bot/broker.py`, and persistence in `bot/store.py`. Backtest, paper and live share the Engine. The dashboard is documented as read-only. Research already has in-sample optimization, permutation testing, walk-forward evaluation, walk-forward MCPT, holdout and an experiment ledger.

Therefore:

- Keep `RiskManager` as the sole risk authority.
- Keep `LiveBroker` as the sole Binance execution adapter.
- Keep `Store` / SQLite as the source of truth for order/trade state.
- Do not add a parallel JSON risk engine, Alpaca broker, or second order state machine.
- Preserve existing public CLI/config/API contracts unless a separately reviewed backward-compatible ADR justifies a change.
- Do not change Spot Engine semantics to emulate US equity opening-range or five-minute expiry assumptions.

## Recommended adoption plan

### Phase 0 — documentation and design (this PR)

- Record source provenance, MIT license, compatibility analysis and non-portable assumptions.
- Map reusable patterns to existing Binance modules.
- Define acceptance gates before any code is copied or adapted.

### Phase 1 — targeted Binance-native improvements (separate PRs)

1. **Decision/entry audit record:** add or improve deterministic decision snapshots using existing Store contracts; record source candle timestamp, closed-candle boundary, strategy/model version, signal, risk verdict, and reason. No new order route.
2. **Exact decision/order fingerprint:** ensure any material change in symbol, side, quantity, order type, price, stop, or strategy context forces a fresh risk evaluation. Use existing SQLite state, not JSON sidecars.
3. **Risk entry/exit invariants:** test that mandatory stop-loss and emergency risk exits cannot be bypassed by no-sell/hold logic; preserve exit paths while preventing exposure-increasing orders after halt.
4. **Freshness and market constraints:** validate exchange timestamp, stale OHLCV, bid/ask spread, precision and notional filters before entry; fail closed on unknown or missing data.
5. **Cost-aware research:** report gross and net results separately; model fees, spread, slippage, liquidity, latency and partial fills. Do not use the upstream Monte Carlo as a substitute for the target's walk-forward research gates.
6. **Read-only alerts:** use the existing notifier/observability path. Alerts must never mutate positions or submit orders.
7. **Paper-trading evidence:** record reproducible run IDs, data source/time range, config hash, code SHA, simulated fills, fees, slippage, restarts and daily summaries. The 14-day requirement remains a time-based acceptance gate.

Each item requires a focused PR targeting `main`, regression tests, CI/security checks on the exact PR HEAD, independent review by `policedbc`, resolved review threads and verified repository merge rules.

### Phase 2 — empirical validation

- Compare baseline and each adapted feature using identical chronological data splits.
- Preserve a final untouched holdout; do not tune on reported holdout results.
- Include net PnL, max drawdown, Sharpe, Sortino, profit factor, expectancy, turnover, fill ratio, rejected/partial orders and exposure time.
- Use multiple market regimes and symbols; disclose sample size and confidence intervals.
- Keep the 14-day paper run independent of strategy tuning.
- No real-money trading or live-mode enablement is authorized by this assessment.

## Acceptance criteria for future implementation

- [ ] No upstream US-equity/NYSE/Alpaca code is copied into the Binance execution path.
- [ ] RiskManager remains the single risk authority; mandatory stop-loss is never bypassed.
- [ ] Binance Spot symbol filters, precision, fees and client-order-ID semantics are tested using fixtures/FakeExchange.
- [ ] Exact decision/order fingerprint invalidates stale approvals or risk verdicts.
- [ ] Exit/halt/unknown-order-state behavior is covered by regression tests.
- [ ] All external data has freshness, timeout, bounded-size and offline-fixture tests.
- [ ] Research is chronological, leak-free, cost-aware and reproducible.
- [ ] Paper trading has at least 14 complete days of recorded evidence.
- [ ] CI, CodeQL/security, dependency checks and documentation checks pass on one exact PR HEAD.
- [ ] Independent `policedbc` approval, resolved threads and repository governance are verified before merge.
- [ ] Main remains the only canonical integration/release branch.

## Provenance and license

Reviewed upstream commit: `3d0f4ef6986f4984b7c6bd46f7ff4f87744c3abd` (tree `100eb4c32bd61365a822c40a77861a121ec8aa74`). GitHub commit verification reports `verified: false`; treat the upstream source as unsigned/unverified provenance and independently inspect all imported code. Upstream license file is MIT, copyright Jake Schincariol (2026). This assessment contains analysis and newly authored recommendations; no upstream source files have been copied. If source code is later adapted, retain the upstream copyright and MIT license notice in the distribution and record the exact upstream commit and modified files.

## Verification limitations

This was a remote GitHub source/document review. No local checkout, Python test execution, exchange account, API key, WSL runtime, live market feed, or paper-trading process was accessed. Upstream tests were inspected but not executed in this environment. No claims are made about profitability or live-trading safety.
