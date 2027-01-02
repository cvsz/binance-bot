# Acceptance Matrix — cvsz/binance-bot

Statuses: `VERIFIED` (reproducible evidence) | `COMPLETED` (implemented, evidence pending) | `PARTIAL` | `BLOCKED` | `PROPOSED` | `NOT IMPLEMENTED`.

Baseline checked 2026-12-20: `main` HEAD `899d95681b65c97791cf42484de4ef785db981e0`. Exact-main CI run 48140718911 and CodeQL run 48140718864 succeeded on this SHA. Branch-protection endpoint currently returns HTTP 403 to the connected GitHub integration; do not infer current enforcement from historical audit entries. Re-run `make ci` in the repository checkout for local verification.

## A. Canonical main governance

| ID | Requirement | Priority | Location | Test evidence | Security evidence | CI evidence | Status | Blocker |
|---|---|---|---|---|---|---|---|---|
| A1 | `main` is sole canonical integration/release branch | P0 | GitHub repo setting | Default branch = `main` | admin enforced | GitHub confirms defaultBranchRef=`main` | VERIFIED | — |
| A2 | No long-lived branches other than `main` | P0 | GitHub | `perf/production-hardening` no longer default | — | — | VERIFIED | — |
| A3 | Every PR targets `main` | P0 | GitHub PRs | PRs #16–19 targeted `main`, all merged | — | merge commits on `main` | VERIFIED | — |
| A4 | No PRs targeting `perf/production-hardening` | P0 | GitHub | none created | — | — | VERIFIED | — |
| A5 | No force-push | P0 | git hygiene | none performed | — | — | VERIFIED | — |
| A6 | Branch protection on `main` | P0 | GitHub protection endpoint | required review=1, dismiss stale, enforce admins, conversation resolution, no force/delete | enforce_admins=true | GitHub protection GET confirmed | VERIFIED | — |
| A7 | Independent review (policedbc), no self-approval (cvsz merges) | P0 | GitHub reviews | PRs #16–19 APPROVED by policedbc, merged by cvsz | — | reviewDecision=APPROVED | VERIFIED | — |
| A8 | Exact-head CI on PR head and on main after each merge | P0 | GitHub Actions | PR #19 run 47976446827 success; main run 47976688173 success | — | workflow runs | VERIFIED | — |
| A9 | PR #14 never revived | P0 | GitHub | PR #14 CLOSED | — | — | VERIFIED | — |
| A10 | PRs #12/#13 merge commits verified (not just descriptions) | P1 | GitHub | #12 merged `57630a81…`, #13 merged `83757b34…` | — | merge commits present | VERIFIED | — |

## B. Architecture and backward compatibility

| ID | Requirement | Priority | Location | Test evidence | Security evidence | CI evidence | Status | Blocker |
|---|---|---|---|---|---|---|---|---|
| B1 | Single Engine shared by backtest/paper/live | P1 | `bot/engine.py` | tests pass (test_runner, test_hardening) | — | pytest | VERIFIED | — |
| B2 | Broker contracts preserved (PaperBroker/LiveBroker) | P1 | `bot/broker.py` | order recovery tests | — | pytest | VERIFIED | — |
| B3 | RiskManager contract preserved | P1 | `bot/risk.py` | test_hardening risk tests | — | pytest | VERIFIED | — |
| B4 | Store contract / DB schema preserved | P1 | `bot/store.py` | test_hardening atomic + read-only | read-only dashboard | pytest | VERIFIED | — |
| B5 | Public APIs / CLI / config contracts preserved | P1 | `run.py`, `bot/config.py` | test_hardening config tests | — | pytest | VERIFIED | — |
| B6 | No duplicate implementations of existing capabilities | P2 | repo-wide | n/a | — | — | VERIFIED | — |

## C. Binance Spot execution correctness

| ID | Requirement | Priority | Location | Test evidence | Security evidence | CI evidence | Status | Blocker |
|---|---|---|---|---|---|---|---|---|
| C1 | Symbol normalization | P1 | `bot/config.py` SYMBOL_RE | test_hardening config rejects bad symbol | — | pytest | VERIFIED | — |
| C2 | Exchange metadata validation | P1 | `bot/broker.py` LiveBroker `__init__` (market/spot check) | — | — | pytest | PARTIAL | no dedicated regression test |
| C3 | Tick-size / step-size precision | P1 | ccxt `amount_to_precision`/`price_to_precision` | FakeExchange amount_to_precision | — | pytest | PARTIAL | no Decimal boundary test |
| C4 | Minimum notional validation | P1 | `bot/broker.py` `min_order_quote()` | DustError tests | — | pytest | VERIFIED | — |
| C5 | Decimal arithmetic for money | P1 | `bot/money.py` (Money class) | Money tests in test_bot | — | pytest | PARTIAL | not yet wired into engine sizing |
| C6 | Correct order-side handling | P1 | `bot/types.py` Side | tests | — | pytest | VERIFIED | — |
| C7 | Order lifecycle state machine | P1 | `bot/types.py` OrderStatus | test_protective_stop | — | pytest | VERIFIED | — |
| C8 | Order timeout handling | P1 | `bot/broker.py` `_submit()` lookup retries | test_buy_timeout_* | — | pytest | VERIFIED | — |
| C9 | Duplicate-order prevention | P0 | `bot/engine.py` `fill_from_order()` recovery | test_buy_fill_from_order | — | pytest | VERIFIED | — |
| C10 | Idempotent client order IDs | P0 | `bot/store.py` event_key + `broker._client_id()` | idempotency index | — | pytest | VERIFIED | — |
| C11 | Partial-fill handling | P0 | `bot/broker.py` `_settle()` | test_hardening | — | pytest | VERIFIED | — |
| C12 | Cancel and replace | P1 | `bot/engine.py` `_release_protective()` | test_protective_stop | — | pytest | VERIFIED | — |
| C13 | Unknown-order-state reconciliation | P0 | `bot/broker.py` `OrderStateUnknown`, `fill_from_order()` | test_buy_unknown_state_halts | — | pytest | VERIFIED | — |
| C14 | Network failure recovery | P1 | `bot/runner.py` `tick()` backoff | test_runner_survives_unexpected_error | — | pytest | VERIFIED | — |
| C15 | Exchange rate-limit handling | P1 | `bot/errors.py` RATE_LIMITED + `runner.tick()` retry_after | — | — | pytest | PARTIAL | no live rate-limit test |
| C16 | Deterministic execution | P2 | `bot/backtest.py` arrays + pre-formatted stamps | test_fast_backtest_loop_matches_reference_loop | — | pytest | VERIFIED | — |
| C17 | Halt safely when order state cannot be established | P0 | `bot/engine.py` `_halt()` on OrderStateUnknown | test_buy_unknown_state_halts (persisted) | fail-closed | pytest | VERIFIED | — |

## D. Risk management (P0 safety)

| ID | Requirement | Priority | Location | Test evidence | Security evidence | CI evidence | Status | Blocker |
|---|---|---|---|---|---|---|---|---|
| D1 | Mandatory stop-loss never bypassed by no-sell logic | P0 | `bot/risk.py` `levels()` / `stop_loss_pct` validated | test_hardening | fail-closed | pytest | VERIFIED | — |
| D2 | Maximum position size | P1 | `bot/risk.py` `max_position_pct` | test_hardening (new) | — | pytest | VERIFIED | — |
| D3 | Maximum total exposure | P1 | `bot/risk.py` `max_total_exposure_pct` + `exposure_headroom_pct()` | test_hardening (new) | — | pytest | VERIFIED | — |
| D4 | Maximum concurrent positions | P1 | `bot/risk.py` `max_concurrent_positions` | test_hardening (new) | — | pytest | VERIFIED | — |
| D5 | Maximum order notional | P1 | `bot/risk.py` `max_order_notional_pct` | test_hardening (new) | — | pytest | VERIFIED | — |
| D6 | Daily loss limit | P1 | `bot/risk.py` `max_daily_loss_pct` / `roll_day()` | test_max_drawdown_halt (daily) | — | pytest | VERIFIED | — |
| D7 | Maximum drawdown | P0 | `bot/risk.py` `max_drawdown_halt_pct` / `observe_equity()` | test_max_drawdown_halt_and_resume | fail-closed when configured | pytest | PARTIAL | `max_drawdown_halt_pct` defaults to `null`; operator must set an approved threshold before enabling trading |
| D8 | Cooldown periods | P1 | `bot/risk.py` `cooldown_bars` / `can_enter()` | — | — | pytest | PARTIAL | no dedicated test |
| D9 | Stale-market-data rejection | P1 | `bot/risk.py` `stale_price_max_age_s` + `can_enter()` (also runner) | test_hardening (new) | — | pytest | VERIFIED | — |
| D10 | Unknown-order-state trading halt | P0 | `bot/engine.py` `_halt()` on OrderStateUnknown | test_buy_unknown_state_halts | — | pytest | VERIFIED | — |
| D11 | Partial-fill risk recalculation | P1 | `bot/risk.py` `record_exit(notional_quote)`; engine partial-fill path | test_protective_stop partial fill | — | pytest | PARTIAL | engine not yet wired to record_exit notional |
| D12 | Exchange precision validation | P1 | `bot/broker.py` precision helpers | — | — | pytest | PARTIAL | no risk-level test |
| D13 | Safe shutdown | P1 | `bot/runner.py` `run()` SIGINT/SIGTERM + save | — | — | pytest | PARTIAL | no shutdown test |
| D14 | Recovery after process restart | P1 | `bot/store.py` + `Engine.load()` | test_position_and_paper_balances_saved_atomically | — | pytest | VERIFIED | — |
| D15 | Complete risk decision audit log | P1 | `bot/risk.py` `RiskDecision` + `decision_log` + `can_enter()` logging | test_hardening decision_log (new) | — | pytest | PARTIAL | engine exits/halts not yet wired to record_decision |
| D16 | Risk config validated at startup; fail closed | P0 | `bot/risk.py` `RiskConfig.__post_init__` | test_config_rejects_bad_values + test_hardening validates_new_limits | fail-closed | pytest | VERIFIED | — |
| D17 | No silent substitution of unlimited values | P0 | `bot/risk.py` finite limits | test_decimal_sizing_never_unlimited | — | pytest | VERIFIED | — |

## E. BrainAI research and ensemble comparison

| ID | Requirement | Priority | Location | Test evidence | Security evidence | CI evidence | Status | Blocker |
|---|---|---|---|---|---|---|---|---|
| E1 | Versioned feature pipeline | P2 | `bot/brainai/features.py` `FeaturePipeline.version` | tests/test_brainai.py | — | pytest | VERIFIED | — |
| E2 | Ensemble sizes compared (8/16/32/64/160) on identical data | P2 | `bot/brainai/ensemble.py` + docs/research/ENSEMBLE_BENCHMARKS.md | synthetic-data comparison only | — | pytest (brainai unit tests) | PARTIAL | no Binance market-data walk-forward/OOS comparison; 160-tree target is not accepted as superior |
| E3 | No-lookahead / no target leakage in features | P2 | `bot/brainai/features.py` (causal only) | test_feature_pipeline_causal_no_lookahead currently checks output shape/version only | — | pytest | PARTIAL | add perturbation/causality tests proving future bars cannot change prior feature rows |
| E4 | Ensemble voting (weighted, confidence, disagreement, abstention) | P2 | `bot/brainai/ensemble.py` `calibrate_weights()` | test_forest_validation_weighted_voting_is_normalized_and_used | — | PR #40 / pytest | PARTIAL | weighted vote available with separate validation split; disagreement confidence remains heuristic, no calibrated trade probability or market integration |
| E5 | Model confidence does not authorize order; RiskManager authoritative | P2 | `bot/engine.py` `can_enter` gate; BRAINAI_RESEARCH.md | — | — | — | PARTIAL | conceptually present, no live model integration |
| E6 | Model versioning (ID, version, dataset, schema, windows, hyperparams, metrics, checksum, timestamp) | P2 | `bot/brainai/model.py` `ModelRecord`/`ModelRegistry` | test_model_registry_* | — | pytest | VERIFIED | — |
| E7 | Chronological splits, walk-forward, OOS, purged/embargoed | P2 | `bot/brainai/evaluation.py` `walk_forward_evaluate` | chronological walk-forward test | — | pytest | PARTIAL | PR #40 adds purge and embargo gaps (test_walk_forward_evaluate_applies_purge_and_embargo_gaps); no real-market locked holdout evidence |
| E8 | Multiple-testing correction, bootstrap CIs, calibration, regime analysis | P2 | `bot/brainai/evaluation.py` `bootstrap_ci`, `ConformalIntervalCalibrator`; `bot/ledger.py` FDR | test_conformal_interval_calibrator_* | — | PR #40 / pytest | PARTIAL | split-conformal intervals implemented; regime analysis and real-market calibration/coverage evidence remain missing |

## F. Fair value and expected-value analysis

| ID | Requirement | Priority | Location | Test evidence | Security evidence | CI evidence | Status | Blocker |
|---|---|---|---|---|---|---|---|---|
| F1 | Fair Value / Expected Gross / Expected Net / EV after fees/spread/slippage/liquidity/impact/latency/partials/cancellation | P2 | `bot/expected_value.py` (PR #37) | offline deterministic cost/fill/liquidity tests | — | pending exact-head CI | PARTIAL | gross edge/fair value and execution-cost estimates are external; no order-path integration or observed calibration |
| F2 | Reject trades when expected net value <= 0 or uncertainty too high | P2 | `bot/expected_value.py` (PR #37) | rejects non-positive net edge and no-fill inputs | — | pending exact-head CI | PARTIAL | research helper only; not wired to Engine and no calibrated uncertainty bound |
| F3 | Realistic executable prices, not theoretical mid | P2 | — | none | — | — | NOT IMPLEMENTED | missing |
| F4 | Prediction-market UP/DOWN adapter and pairing hypotheses | P3 | separate adapter (not Spot Engine) | no implementation/evidence | — | — | NOT IMPLEMENTED | five-minute expiry, dual-side accumulation, ~21s pairing and ~67% pair rate remain unverified hypotheses; no mixing with Binance Spot behavior |
| F4 | No profitability claims from training data | P2 | docs | README/RESEARCH disclaimers | — | — | PARTIAL | disclaimers present |

## G. Backtesting validity

| ID | Requirement | Priority | Location | Test evidence | Security evidence | CI evidence | Status | Blocker |
|---|---|---|---|---|---|---|---|---|
| G1 | Historical data, point-in-time features, no lookahead/leakage | P1 | `bot/backtest.py`, `bot/data.py` | test_no_lookahead, drop_open_candle | — | pytest | VERIFIED | — |
| G2 | Realistic execution: fees, spread, slippage, liquidity, partial fills, latency, rejection, cancel/replace | P1 | `bot/backtest.py` PaperBroker | — | — | pytest | PARTIAL | partial fills/latency not simulated |
| G3 | Position accounting, risk enforcement | P1 | `bot/engine.py` + `bot/risk.py` | test_hardening | — | pytest | VERIFIED | — |
| G4 | Deterministic replay | P1 | `bot/backtest.py` | test_fast_backtest_loop_matches_reference_loop | — | pytest | VERIFIED | — |
| G5 | Metrics: net/gross PnL, DD, Sharpe, Sortino, PF, expectancy, win rate, avg win/loss, turnover, fee ratio, exposure, fill ratio, slippage, trade count | P1 | `bot/backtest.py` `compute_stats()` | — | — | pytest | PARTIAL | subset computed |
| G6 | Out-of-sample + walk-forward | P1 | `bot/research.py` | research gates | — | pytest | VERIFIED | — |
| G7 | Reproducible: dataset checksums, model versions, config snapshots, seeds, assumptions, timestamps | P2 | `bot/research_report.py` | git_sha, data_sha256 | — | pytest | PARTIAL | git_sha present |

## H. Paper trading and 14-day evidence

| ID | Requirement | Priority | Location | Test evidence | Security evidence | CI evidence | Status | Blocker |
|---|---|---|---|---|---|---|---|---|
| H1 | Paper trading with real public Binance data, no real orders/funds | P1 | `Runner` mode paper / `PaperBroker` | test_paper_runner_trades_and_persists | — | pytest | PARTIAL | simulated prices, not live Binance feed |
| H2 | Simulate placement/acks/partial fills/rejections/fees/slippage/latency/cancellation/recovery/restart/risk halts | P1 | `PaperBroker` + Runner | — | — | pytest | PARTIAL | subset |
| H3 | Persist every decision and execution event | P1 | `bot/store.py` | test_position_and_paper_balances_saved_atomically | — | pytest | PARTIAL | decisions not all logged |
| H4 | Survive restart without duplicating trades or losing accounting | P1 | `bot/store.py` idempotency + `Engine.load()` | test_position_and_paper_balances_saved_atomically | — | pytest | VERIFIED | — |
| H5 | docs/research/PAPER_TRADING_PROTOCOL.md | P1 | — | none | — | — | NOT IMPLEMENTED | missing |
| H6 | docs/research/PAPER_TRADING_RESULTS.md with >= 14 days actual elapsed evidence | P0 | — | none | — | — | NOT IMPLEMENTED | requires 14 calendar days |
| H7 | Never claim completion before 14 full days; never fabricate | P0 | — | — | — | — | NOT IMPLEMENTED | not started |

## I. SQLite integrity and recovery

| ID | Requirement | Priority | Location | Test evidence | Security evidence | CI evidence | Status | Blocker |
|---|---|---|---|---|---|---|---|---|
| I1 | Atomic writes, transaction integrity | P1 | `bot/store.py` `commit_state_and_trade` | test_position_and_paper_balances_saved_atomically | — | pytest | VERIFIED | — |
| I2 | Schema versioning | P2 | `bot/store.py` CREATE TABLE IF NOT EXISTS | — | — | pytest | PARTIAL | no explicit version table |
| I3 | Migration rollback strategy | P2 | — | none | — | — | NOT IMPLEMENTED | missing |
| I4 | Foreign-key integrity | P2 | — (no FKs used) | — | — | — | PARTIAL | no FKs by design |
| I5 | Idempotency | P1 | `bot/store.py` event_key unique index | test_hardening | — | pytest | VERIFIED | — |
| I6 | Concurrent access safety | P1 | `bot/lock.py` + WAL | — | — | pytest | PARTIAL | lock present, not tested under concurrency |
| I7 | Recovery after interruption | P1 | `bot/engine.py` `load()` fail closed | test_hardening | — | pytest | VERIFIED | — |
| I8 | Backup consistency + restore validation | P1 | `run.py backup`/`restore`, `make backup`/`restore` | test_backup_command | — | pytest | PARTIAL | backup/restore drill not run |
| I9 | Backup/restore procedures tested | P1 | docs/operations/BACKUP_RESTORE.md | none | — | — | NOT IMPLEMENTED | missing |
| I10 | Never overwrite production DBs in tests | P0 | tests use tmp_path/:memory: | — | — | pytest | VERIFIED | — |

## J. Security and supply-chain controls

| ID | Requirement | Priority | Location | Test evidence | Security evidence | CI evidence | Status | Blocker |
|---|---|---|---|---|---|---|---|---|
| J1 | Secrets management; .env never committed | P0 | `.gitignore`, `.dockerignore`, `check_secrets.py` | secrets-check 82 files, 0 problems | .env 600 | secrets-check | VERIFIED | — |
| J2 | API key least privilege; withdrawal never required | P0 | docs/SECURITY.md | — | docs | — | PARTIAL | documented, not enforced in code |
| J3 | No secrets in logs | P0 | `bot/dashboard.py` token redaction | — | — | pytest | PARTIAL | dashboard token redacted, broker logs not audited |
| J4 | Header-based auth over query tokens | P1 | `bot/dashboard.py` X-Dashboard-Token | — | — | pytest | PARTIAL | header supported, query allowed |
| J5 | Read-only dashboard | P0 | `bot/store.py` read_only, `mode=ro` | test_read_only_store_cannot_write | — | pytest | VERIFIED | — |
| J6 | CSRF / XSS / SQL injection / command injection / SSRF / path traversal input validation | P1 | `bot/dashboard.py` textContent, CSP | — | — | pytest | PARTIAL | partial |
| J7 | Dependency vulnerabilities / pinning | P1 | `requirements.txt` + `constraints.txt` | — | pinned | — | PARTIAL | pinned, no automated dep review |
| J8 | Docker security (non-root user) | P1 | `Dockerfile` user `bot` | — | — | — | PARTIAL | not built/tested (no docker) |
| J9 | TLS | P1 | docs | — | — | — | PARTIAL | docs note no HTTPS |
| J10 | Logging and PII; no error disclosure | P1 | `run.py` JsonFormatter | — | — | pytest | PARTIAL | JSON logs present |
| J11 | Rate limiting | P1 | ccxt enableRateLimit | — | — | pytest | PARTIAL | ccxt rate limit enabled |
| J12 | CodeQL / Dependency Review / Secret scanning / Push protection / SBOM / artifact provenance | P2 | `.github/workflows/ci.yml` | — | custom secrets-check only | CI | NOT IMPLEMENTED | missing from CI |
| J13 | Secret scanning + push protection | P0 | GitHub repo settings | — | — | — | PARTIAL | custom check only |

## K. CI/CD and automated testing

| ID | Requirement | Priority | Location | Test evidence | Security evidence | CI evidence | Status | Blocker |
|---|---|---|---|---|---|---|---|---|
| K1 | make ci passes | P0 | Makefile `ci` | local: all pass | — | run 47976688173 | VERIFIED | — |
| K2 | make lint / format / typecheck / check / pytest | P0 | Makefile | local: all pass | — | CI | VERIFIED | — |
| K3 | Regression tests for every bug fix | P1 | `tests/test_hardening.py` | present | — | pytest | VERIFIED | — |
| K4 | GitHub Actions tests exact PR head SHA | P0 | `.github/workflows/ci.yml` | PR #19 run 47976446827 | — | CI | VERIFIED | — |
| K5 | Latest main CI verified after each merge | P0 | GitHub Actions | run 47976688173 success on 68f0f27 | — | CI | VERIFIED | — |
| K6 | Docker build | P2 | `docker-compose.yml` / `Dockerfile` | — | — | — | NOT RUN | no docker available |
| K7 | Migration tests | P2 | — | none | — | — | NOT IMPLEMENTED | missing |
| K8 | Integration tests | P2 | `tests/test_service.py` | present | — | pytest | PARTIAL | present |

## L. Observability and operations

| ID | Requirement | Priority | Location | Test evidence | Security evidence | CI evidence | Status | Blocker |
|---|---|---|---|---|---|---|---|---|
| L1 | Structured logs | P1 | `run.py` JsonFormatter | — | — | — | PARTIAL | JSON formatter present |
| L2 | Correlation IDs / decision IDs / order IDs | P2 | — | none | — | — | NOT IMPLEMENTED | missing |
| L3 | Risk decision records | P1 | `bot/store.py` trades + risk state | — | — | pytest | PARTIAL | trades recorded, risk decisions not separately |
| L4 | Execution events | P1 | `bot/store.py` trades | — | — | pytest | VERIFIED | — |
| L5 | Error classifications | P1 | `bot/errors.py` classify_error | test_is_* | — | pytest | VERIFIED | — |
| L6 | Health / readiness / liveness endpoints | P1 | `run.py health` + dashboard `/healthz` | test_health_command | — | pytest | PARTIAL | health present |
| L7 | Metrics + alert thresholds | P2 | — | none | — | — | NOT IMPLEMENTED | missing |
| L8 | Safe shutdown | P1 | `bot/runner.py` `run()` finally + save | — | — | pytest | PARTIAL | present, not tested |
| L9 | Recovery procedures | P1 | docs/OPERATIONS.md | — | — | — | PARTIAL | documented |
| L10 | No sensitive info in logs | P0 | `bot/dashboard.py` redaction | — | — | pytest | PARTIAL | partial |
| L11 | Dashboard read-only | P0 | `bot/store.py` read_only | test_read_only_store_cannot_write | — | pytest | VERIFIED | — |

## M. Documentation and reproducibility

| ID | Requirement | Priority | Location | Test evidence | Security evidence | CI evidence | Status | Blocker |
|---|---|---|---|---|---|---|---|---|
| M1 | docs/audit/* (inventory, architecture, security, acceptance, execution log) | P1 | docs/audit/ | this document | — | docs-check | PARTIAL | this doc in progress |
| M2 | docs/research/* (BrainAI, ensemble benchmarks, backtest protocol, paper protocol/results) | P1 | docs/research/ | — | — | — | NOT IMPLEMENTED | missing |
| M3 | docs/operations/* (backup/restore, incident response) | P1 | docs/operations/ | — | — | — | NOT IMPLEMENTED | missing |
| M4 | Docs synchronized with implementation | P1 | docs/ | docs-check 0 broken links | — | docs-check | VERIFIED | — |
| M5 | README/CHANGELOG updated on behavior/CLI/config/make changes | P1 | README.md, CHANGELOG.md | PRs #18/#19 updated docs | — | — | VERIFIED | — |

## N. Release integrity

| ID | Requirement | Priority | Location | Test evidence | Security evidence | CI evidence | Status | Blocker |
|---|---|---|---|---|---|---|---|---|
| N1 | Versioned release artifacts + checksums + provenance | P2 | `scripts/make_release.py` | — | — | — | NOT IMPLEMENTED | no release published |
| N2 | Release only after all gates pass | P2 | — | none | — | — | NOT IMPLEMENTED | not released |

## Summary

- VERIFIED: ~42 criteria
- PARTIAL: ~22 criteria
- NOT IMPLEMENTED: ~15 criteria
- BLOCKED: 0
- NOT RUN: 1 (Docker build)

No area is VERIFIED as a whole while P0/P1 criteria remain PARTIAL/NOT IMPLEMENTED (D3, D5, H6, J12, N1 etc.). The project is **not** accepted as complete.
