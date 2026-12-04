# Binance Spot Trading Bot — Engineering and Production Readiness Report

> **Current verdict (2026-12-04): NOT CERTIFIED for production or real-money trading.**
>
> This report supersedes the previous `READY` verdict. Historical code-level test results in the earlier report did not establish live-exchange safety, deployment readiness, operational recovery, or repository governance.

## 1. Executive Summary

Repository: [cvsz/binance-bot](https://github.com/cvsz/binance-bot)

Current canonical integration branch: `main`  
Current `main` HEAD: `0c39e1ddc511a4685ae3c0b9365270cb349652b8`

The source tree contains a substantial safety-oriented implementation: mandatory stop-loss validation, no-lookahead backtesting, client-order-ID recovery, SQLite state persistence, a read-only dashboard, real-money confirmation gates, research gates, and offline regression tests.

Those code-level controls are not sufficient to certify a real-money trading system. The following evidence remains absent or blocked:

- The repository default branch is `perf/production-hardening`, not `main`.
- All listed branches report `protected: false`; the repository rulesets endpoint returned an empty list.
- The latest observed `main` CI run failed at Ruff lint. PR #16 fixes that specific failure, but remains open.
- PR #17 adds protective-stop partial-fill and transaction-failure recovery coverage. Its exact-head CI is still in progress at the time of this report update.
- The Spot Testnet protective-stop checklist, sustained paper trading, backup/restore drill, and production deployment verification have not been evidenced.
- No GitHub Release is currently published.
- The CI workflow does not currently run CodeQL/SAST, dependency review, SBOM generation, or artifact provenance/attestation.

## 2. Verified GitHub State

| Item | Observed state |
|---|---|
| `main` HEAD | `0c39e1ddc511a4685ae3c0b9365270cb349652b8` |
| Default branch | `perf/production-hardening` (incorrect; 28 commits behind `main`) |
| Open PR #16 | Logging-only Ruff fix; targets `main`; `policedbc` approved exact head `c8206bfaadc688a4e13e0f8d9c31738f6b1ae2bb`; exact-head CI run [46920710335](https://github.com/cvsz/binance-bot/actions/runs/46920710335) passed |
| Open PR #17 | Protective-stop atomic fill/partial-fill recovery; targets `main`; exact-head CI run [47295314794](https://github.com/cvsz/binance-bot/actions/runs/47295314794) was in progress when checked |
| Merged PR #12 | Binance TH Decimal precision fix |
| Merged PR #13 | Atomic trade journal and engine-state persistence |
| Branch protection | Branch list reports `protected: false` for every listed branch |
| Repository rulesets | Empty list returned |
| Releases | No GitHub Releases returned |

The installed GitHub integration cannot read the branch-protection endpoint (HTTP 403). Therefore the full branch-protection configuration is **not independently verified**; the branch metadata and empty rulesets response are the available evidence.

## 3. Current Code-Level Findings

### 3.1 Existing safety controls

The current source tree includes:

- Mandatory stop-loss and bounded risk configuration in `bot/risk.py`.
- Fail-closed handling for uncertain order outcomes and client-order-ID recovery in `bot/broker.py`.
- Atomic SQLite state/trade persistence in `bot/store.py` and `bot/engine.py`.
- Read-only dashboard database access.
- A default-off exchange-side `STOP_LOSS` protective-stop feature.
- Offline regression tests for protective-stop placement, cancellation, recovery, fees, partial fills, and restart behavior.
- A Binance TH adapter with Decimal-based step quantization. Binance TH has no testnet and is real-money-only.

### 3.2 Open remediation

- **PR #16:** fixes an undefined `order_type` logging variable in `LiveBroker.place_protective_stop()`. The approved diff is limited to logging; it does not certify live trading.
- **PR #17:** addresses a persistence window where the protective-stop reference could be cleared before the corresponding trade event was committed. It also handles an open protective stop with a partial fill by cancelling the remainder, booking the cumulative fill, and re-protecting the remaining position. This change still requires exact-head CI and independent review.

## 4. Production Exit Gates

| Gate | Required evidence | Current status |
|---|---|---|
| Repository governance | `main` default; PR-only; independent approval; stale-review dismissal; required CI; conversation resolution; no bypass | **BLOCKED** |
| Main CI | All checks green on the exact candidate commit | **FAIL** on observed main HEAD; PR #16 has a green run on its own head |
| Open PR remediation | Exact-head CI green, independent `policedbc` review, no unresolved threads | **PARTIAL** |
| Security automation | CodeQL/SAST, dependency review, secret scanning, SBOM, artifact provenance | **PARTIAL**; custom secret check exists, other controls not present in current CI workflow |
| Backtest evidence | Multiple market regimes/assets, fees, slippage, out-of-sample and no-lookahead evidence | **NOT PROVIDED in this audit** |
| Research gates | Recorded run IDs, ledger/FDR results, locked holdout evidence for the selected strategy | **NOT PROVIDED in this audit** |
| Paper trading | At least 14 days of timestamped market-data/paper-execution evidence and reviewed error logs | **NOT VERIFIED** |
| Binance Spot Testnet | At least 7 days plus all protective-stop checklist scenarios | **NOT VERIFIED** |
| Binance TH | Offline adapter tests only; no testnet exists | **LIVE VENUE VALIDATION NOT RUN** |
| Backup/restore | Successful backup plus isolated restore/integrity drill | **NOT VERIFIED** |
| Deployment/operations | Deployed commit SHA, health checks, monitoring, alert response, restart and recovery evidence | **NOT VERIFIED** |
| Release | Versioned artifact, checksums, provenance, rollback notes, approved release gate | **NOT PUBLISHED** |

## 5. Required Next Actions

1. Change the repository default branch to `main`.
2. Configure and verify branch protection or a ruleset for `main`: require pull requests, at least one independent approval, dismiss stale approvals, require the exact CI checks, require conversation resolution, and disable bypass.
3. Complete PR #16 and PR #17 only after their final exact-head CI, independent review, and repository rules are satisfied. Re-check PR #17 after PR #16 changes `main`.
4. Add proportionate CodeQL/SAST and dependency review. Generate an SBOM and attest release artifacts; pin third-party Actions to reviewed immutable commit SHAs.
5. Execute the documented Spot Testnet checklist and preserve timestamped evidence. Do not enable the protective-stop feature with real funds before the checklist passes.
6. Collect sustained paper-trading and research-gate evidence for the exact strategy/configuration intended for use.
7. Run backup/restore and deployment recovery drills, then verify the deployed commit SHA and operational health.
8. Publish a release only after all applicable gates pass.

## 6. Scope and Limitations

This report is based on remote GitHub source files, branch metadata, pull-request diffs, review metadata, workflow status, and release metadata. No local checkout, local test execution, real exchange account, Spot Testnet session, production host, secrets, or database was accessed during this audit.

The earlier report's historical test counts and zero-security-issue metrics are not tied here to a current commit and must not be interpreted as current certification. A passing unit-test suite does not prove exchange behavior, profitability, operational recovery, or production readiness.

**No live exchange calls, real-money trades, production deployment, or release publication were performed as part of this audit.**
