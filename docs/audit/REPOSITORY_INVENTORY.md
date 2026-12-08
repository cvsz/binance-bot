# Repository Inventory — cvsz/binance-bot

Source of truth: live inspection of the working tree at `main` HEAD `68f0f273729b7ecba726171f770d2025e009eda6`
(also verified on GitHub). All paths are relative to the repository root.

## Repository identity

| Field | Value |
|---|---|
| Repository | github.com/cvsz/binance-bot |
| Default branch | `main` (corrected from `perf/production-hardening` on 2026-12-08) |
| main HEAD | `68f0f273729b7ecba726171f770d2025e009eda6` |
| Local main | in sync with `origin/main` |
| License | not specified in inspected files |
| Language | Python 3.12+ |
| Package | `bot/` (importable as `bot`), entry point `run.py` |

## Top-level files

| File | Purpose |
|---|---|
| `AGENTS.md` | Operating rules for AI agents and contributors (real-money trading bot; correctness/safety first) |
| `README.md` | User-facing overview in Thai: modes, strategy, risk, security, CLI, Docker |
| `README-WINDOWS.md` | Windows setup notes |
| `CHANGELOG.md` | Changelog (Keep a Changelog style, Thai) |
| `Final-Report.md` | Prior enterprise-readiness audit report |
| `config.example.yaml` | Example configuration (never committed: `config.yaml`) |
| `.env.example` | Example secrets file (never committed: `.env`) |
| `.env` | Runtime secrets — gitignored, `chmod 600`, never inspected/cat |
| `Makefile` | Dev/ops targets: setup, ci, lint, test, typecheck, docs-check, secrets-check, backtest, paper, live, backup, restore, docker, research |
| `pyproject.toml` | pytest, ruff, mypy configuration |
| `requirements.txt` | Runtime dependencies |
| `requirements-dev.txt` | Dev dependencies |
| `constraints.txt` | Pinned versions the test suite passed with |
| `docker-compose.yml` | Docker compose: bot + dashboard |
| `Dockerfile` | Container image (runs as non-root user `bot`, uid 1000) |
| `run.bat` / `setup-windows.ps1` / `autobot-dev.sh` | Windows/entrypoint scripts |
| `.gitignore` / `.dockerignore` | Exclude `.env`, `config.yaml`, `data/`, `backups/`, `logs/`, `.venv/` |

## Python package — `bot/`

| Module | Purpose | Dependencies |
|---|---|---|
| `bot/__init__.py` | Package marker | — |
| `bot/types.py` | Shared enums (`Side`, `OrderType`, `OrderStatus`, `SignalAction`, `BotState`, `TradingMode`) and type aliases | stdlib |
| `bot/money.py` | Immutable `Money` using `decimal.Decimal` for financial arithmetic | stdlib |
| `bot/venues.py` | Venue registry (`binance`, `binanceus`, `binanceth`) + `get_venue()` | stdlib |
| `bot/config.py` | `AppConfig`, YAML loading/validation, `db_path_for()`, `api_keys()`, `check_live_allowed()` | yaml, `bot/risk`, `bot/venues` |
| `bot/risk.py` | `RiskConfig`, `Position`, `RiskState`, `RiskManager` (sizing, SL/TP/trailing, kill switches, halt/resume) | stdlib |
| `bot/errors.py` | Error taxonomy (`ErrorCategory`), `RetryPolicy`, `RETRY_POLICIES`, `classify_error()`, `should_retry()` | ccxt |
| `bot/indicators.py` | Causal indicators: EMA, RSI, SMA, MACD, Bollinger Bands, ATR, Stochastic, Williams %R, VWAP, ROC | pandas, numpy |
| `bot/strategies.py` | `EmaCross`, `RsiReversion`, `STRATEGIES` registry, `build_strategy()` | `bot/indicators` |
| `bot/broker.py` | `PaperBroker`, `LiveBroker` (ccxt), `Fill`, `BrokerError`, `DustError`, `PositionMissingError`, `OrderStateUnknown`, client-order-id recovery, protective stop | ccxt, `bot/errors` |
| `bot/engine.py` | `Engine`: shared entry/exit logic, stop/TP/trailing, atomic save, halt/resume, protective-stop lifecycle | `bot/broker`, `bot/risk`, `bot/store`, `bot/notify`, `bot/strategies`, ccxt |
| `bot/backtest.py` | `run_backtest()`: bar-by-bar backtest using `Engine` + `PaperBroker`, `compute_stats()` | `bot/broker`, `bot/engine`, `bot/indicators`, `bot/risk`, `bot/store`, `bot/strategies`, pandas, numpy |
| `bot/runner.py` | `Runner`: paper/live loop, fetch candles, ticker staleness guard, heartbeat, error/backoff, signal handling, systemd watchdog | ccxt, pandas, `bot/*` |
| `bot/store.py` | `Store`: SQLite `trades`/`state`/`equity`, WAL mode, process-level lock, idempotency key, read-only mode | sqlite3, `bot/lock` |
| `bot/data.py` | `fetch_history()`, `fetch_recent()`, `drop_open_candle()`, `load_csv()` | pandas |
| `bot/dashboard.py` + `bot/dashboard.html` | Read-only HTTP dashboard (stdlib), token auth, security headers | stdlib, `bot/store` |
| `bot/notify.py` | Telegram notifier with dedup | urllib |
| `bot/lock.py` | Process-level file lock with stale detection (PID/hostname) | stdlib |
| `bot/logstore.py` | Append-only JSON-lines log with torn-tail repair | stdlib |
| `bot/semaphore.py` | Bounded concurrency semaphore with ordered handoff | stdlib |
| `bot/budget.py` | Context-window fitting / elision for rolling candle windows | stdlib |
| `bot/recovery.py` | Recovery policy (backoff/compact/regenerate/fatal) | stdlib |
| `bot/research.py` | 4 research gates: grid/plateau, MCPT, walk-forward, walk-forward MCPT, holdout | `bot/backtest`, `bot/permutation`, `bot/ledger` |
| `bot/permutation.py` | Bar permutation (log space) | numpy, pandas |
| `bot/ledger.py` | SQLite research ledger + Benjamini–Hochberg | sqlite3 |
| `bot/research_report.py` | `report.json`, `summary.md`, CSV, ledger rows from gate results | `bot/research`, `bot/ledger` |
| `bot/watchdog.py` | `SystemdNotifier` (sd_notify via `NOTIFY_SOCKET`, no-op off systemd) | socket |
| `bot/th_exchange.py` | Binance TH custom adapter (HMAC, `/api/v1`, real-money only) | stdlib |
| `bot/limits.py` | Centralized engineering bounds | stdlib |

## Tests — `tests/`

| File | Purpose |
|---|---|
| `tests/__init__.py` | Package marker |
| `tests/test_bot.py` | Money, types, indicators (causality/no-lookahead), backtest, TH API key prefix/alias tests |
| `tests/test_runner.py` | `FakeExchange` (ccxt-like, failure injection), runner persistence, first-bar-not-traded, live runner |
| `tests/test_hardening.py` | Regression: order recovery, dust, kill switches, atomic persistence, trailing stops, retry/error classification, ATR trailing, config validation |
| `tests/test_protective_stop.py` | Protective-stop placement, cancellation, recovery, fees, partial fills, restart reconciliation (PR #17) |
| `tests/test_dashboard.py` | Dashboard read-only behavior |
| `tests/test_production.py` | Production smoke checks |
| `tests/test_public_data.py` | Public data download |
| `tests/test_service.py` | Service integration |
| `tests/test_th_exchange.py` | TH exchange adapter tests |

## Scripts — `scripts/`

| File | Purpose |
|---|---|
| `scripts/check_docs.py` | Verify relative links/anchors in Markdown docs |
| `scripts/check_secrets.py` | Fail if secrets/DBs tracked, `.env` not `600`, secrets in git history |
| `scripts/fetch_public_data.py` | Download Binance public klines to CSV |
| `scripts/make_release.py` | Build Windows release zip |

## Deployment — `deploy/`

| File | Purpose |
|---|---|
| `deploy/systemd/binance-bot@.service` | systemd user unit template |

## GitHub

| Item | Value |
|---|---|
| Default branch | `main` |
| Branch protection on `main` | Required PR review (1 approving review), dismiss stale reviews, enforce admins, require conversation resolution, no force pushes, no deletions |
| Rulesets | none (protection via legacy branch-protection endpoint) |
| CI workflow | `.github/workflows/ci.yml` — runs on push/PR to `main`: ruff, format, mypy, docs-check, secrets-check, pytest (`permissions: contents: read`) |
| Open PRs | none (all #16–19 merged) |
| Open issues | #11 (enterprise readiness audit blockers) |
| Closed PRs | #1–#15 (including #14 `main`→`perf/production-hardening`, which must never be revived) |
| Releases | none published |

## Data directories (never committed, never inspected contents)

- `data/` — SQLite databases (`bot.paper.db`, `bot.live.testnet.db`, `bot.live.db`), `data/research.db`
- `backups/` — SQLite backups
- `logs/` — tmux/service logs
- `reports/` — backtest/research reports

> Per AGENTS.md hard rules: never `cat` `.env`, `data/*.db`, or `backups/`; check presence with `make doctor`.

## Backward-compatibility contracts preserved

- Binance Spot Engine (`bot/engine.py`, `bot/broker.py`)
- Broker interface (`PaperBroker` / `LiveBroker`)
- `RiskManager` / `RiskConfig`
- `Store` (SQLite schema: `trades`, `state`, `equity`)
- Existing public APIs, config contracts (`config.yaml`), CLI (`run.py`)
- Database compatibility (WAL, idempotency key, state keys)
