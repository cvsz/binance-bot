# Architecture Audit — cvsz/binance-bot

Audited against the live source tree at `main` HEAD `68f0f273729b7ecba726171f770d2025e009eda6`.
Evidence: actual file locations and line ranges referenced below.

## 1. Application entry points

| Entry | Location | Role |
|---|---|---|
| `run.py` | repo root | CLI: `backtest`, `paper`, `live`, `status`, `health`, `resume`, `backup`, `dashboard`, `research (gates/fdr/holdout)`. Loads `.env` via `python-dotenv`, loads/validates config, dispatches commands. Returns exit codes (0 OK, 2 config/refusal, 3 fatal). |
| `bot/runner.py` | `bot/runner.py:1` | `Runner`: long-running paper/live loop. `run()`, `tick()`, `step()`, `restore()`. Owns exchange, strategy, broker, store, engine. |

## 2. Execution engine

`bot/engine.py` — `Engine` class, shared by backtest, paper, and live modes (single decision code path).

- `on_signal(ts, signal, price, mark_price)` — risk check (`can_enter`), entry (`_enter`), exit (`_exit`), per-bar save.
- `on_price(ts, low, high, open_, atr)` — intrabar stop/TP/trailing check. Conservative: stop assumed first when both touched.
- `_enter()` — buy via broker, record position, place protective stop (live).
- `_exit()` — sell via broker, dust/missing handling, `OrderStateUnknown` → halt + pending_order_id reconciliation via `fill_from_order()`.
- `_book_protective_fill()` / `_release_protective()` / `_settle_protective()` — exchange-side protective stop lifecycle (atomic fill booking, PR #17).
- `save(force, trade)` — atomic SQLite state+trade write (`Store.commit_state_and_trade`). `batch_mode` skips per-bar saves (backtest).
- `load()` — rebuilds position/risk from store; unmanaged fields → halt (fail closed).
- `_halt(reason)` — persists halt immediately (marks dirty before save).

## 3. Exchange adapters / broker abstraction

`bot/broker.py`:

- `PaperBroker` — simulated spot account with fee/slippage, `buy_quote()`/`sell_qty()`, `min_order_quote()`.
- `LiveBroker` — ccxt Binance spot. Market orders to enter/exit. Every order carries a client order id (`bb<side><ms><hex>`).
  - `_submit()` — on network/exchange error: look up by client order id (`lookup_attempts`×`lookup_delay`). `OrderNotFound` → `BrokerError` (not placed). Still unknown after lookups → `OrderStateUnknown` (fail closed, client id attached). Never retries blindly.
  - `_settle()` — waits for wallet delta to match reported fill (not first balance change), guarding against partial fills / unrelated transfers.
  - `place_protective_stop()` — `STOP_LOSS` market only (never `STOP_LOSS_LIMIT`), client id persisted before submission.
  - `protective_fill()` — fill from order + fees from `fetch_my_trades` trade list.

`bot/venues.py` — venue registry: `binance`, `binanceus`, `binanceth` (custom TH adapter, HMAC-only, real-money, no testnet).

`bot/th_exchange.py` — Binance TH signed REST adapter (`https://api.binance.th/api/v1`, HMAC).

## 4. Order lifecycle

States (`bot/types.py` `OrderStatus`): PENDING, ACCEPTED, REJECTED, CANCELLED, PARTIALLY_FILLED, FILLED, NEEDS_RECONCILIATION.

Lifecycle guarantees (from `bot/broker.py` + `bot/engine.py` + AGENTS.md hard rules):
- Timed-out exchange request is NOT assumed rejected → lookup by client order id → `OrderStateUnknown` → halt.
- No duplicate order without reconciliation → `fill_from_order()` before any resell.
- Partial fills → `_settle` waits for full expected delta; `OrderStateUnknown` if unconfirmed.
- Cancel/replace → `_release_protective()` cancels exchange stop before bot-side sell; partial fill booked, remainder re-protected.
- Unknown-order-state reconciliation → `pending_order_id` on position, `fill_from_order()` recovery, halt if unconfirmed.

## 5. Risk management

`bot/risk.py` — `RiskManager`, `RiskConfig`, `Position`, `RiskState`.

Enforced independently of strategy (engine calls `can_enter` before every entry):
- Mandatory stop-loss (`stop_loss_pct`, validated `(0, 100)`).
- `position_size_quote()` = min(risk-based, `max_position_pct` of equity, free quote).
- Daily loss limit (`max_daily_loss_pct`), halts new entries (resets UTC day).
- Max drawdown halt (`max_drawdown_halt_pct`), manual resume required.
- Max trades per day (`max_trades_per_day`).
- Cooldown (`cooldown_bars`).
- Trailing stop (percentage / ATR / fixed, activation price).
- `observe_equity()` / `roll_day()` / `halt()` / `resume()`.

**Gap vs P0 requirements (Section 3 of mission):** no explicit `max_total_exposure`, `max_order_notional`, `max_concurrent_positions`, stale-market-data rejection in RiskManager (staleness is handled in `Runner.step`), partial-fill risk recalculation, exchange precision validation in risk, complete risk decision audit log. These are tracked in the acceptance matrix.

Critical invariant from AGENTS.md: mandatory stop-loss must never be bypassed by no-sell logic. The codebase enforces stop-loss on every position (`levels()` always returns a stop; `stop_loss_pct` is mandatory and validated).

## 6. Strategy interface

`bot/strategies.py`:

- `Strategy` base: `signals(df) -> pd.Series` of BUY(1)/SELL(-1)/HOLD(0), causal (bars <= i only).
- `EmaCross(fast, slow, rsi_period, rsi_max_entry)` — trend + RSI filter.
- `RsiReversion(rsi_period, oversold, overbought, trend_ema)` — mean reversion in uptrend.
- `STRATEGIES` registry, `build_strategy(name, params)` rejects unknown/misspelled params.

## 7. Market data pipeline

`bot/data.py`: `fetch_history()` (paginated ccxt OHLCV), `fetch_recent()`, `drop_open_candle()` (removes still-forming candle — no lookahead), `load_csv()`.

`Runner._fetch_candles()` — incremental closed-candle fetch, rolling window, staleness guard (`max(3*poll_seconds, 90)`).

## 8. Research pipeline

`bot/research.py` — 4 gates: (1) optimize grid plateau/maximin, (2) in-sample Monte Carlo permutation test, (3) walk-forward, (4) walk-forward permutation test; locked holdout; `bot/ledger.py` + Benjamini–Hochberg FDR; `bot/research_report.py` reports.

## 9. Backtesting engine

`bot/backtest.py` — `run_backtest(df, strategy, risk_cfg)`: bar-by-bar, signal at close of bar i executed at open of bar i+1 (no lookahead), stops/TP intrabar, `PaperBroker` with fees/slippage, `compute_stats()` (net/gross PnL, drawdown, Sharpe, Sortino, profit factor, win rate, expectancy, turnover, fee ratio, exposure, fill ratio, slippage, trade count). Deterministic replay (pre-formatted timestamps, arrays).

## 10. Paper trading

`Runner` with `PaperBroker` (mode `paper`). Simulated fills, fees, slippage. Persisted in `paper_balances` + `position` + `risk` in one SQLite transaction. Survives restart (`load()` restores broker balances). No real orders/funds.

## 11. Persistence / recovery

`bot/store.py` — SQLite `trades`/`state`/`equity`, WAL mode, process-level `Lock`, idempotency key (`event_key`), unique partial index, `read_only=True` for dashboard, `log_trade()` / `commit_state_and_trade()` atomic writes, `log_equity()`/`equity_series()`.

`bot/lock.py` — file lock with stale detection (PID/hostname).

Backup/restore via `run.py backup` / `run.py restore` + `make backup` / `make restore` / `make reset-paper`.

## 12. Dashboard

`bot/dashboard.py` + `bot/dashboard.html` — read-only (SQLite `mode=ro`), token auth (`X-Dashboard-Token` header or `?token=`, `hmac.compare_digest`), security headers (CSP, X-Frame-Options: DENY, etc.), no HTTPS in production, `/healthz` token-free.

## 13. Configuration

`bot/config.py` — `AppConfig` with strict validation (unknown keys rejected, strict bool, symbol/timeframe regex, db_path no `..`). `check_live_allowed()` 4-layer real-money gate. `api_keys()` per-venue prefixes/aliases.

## 14. Logging and observability

`run.py` `JsonFormatter` (JSON logs), `LOG_FORMAT=json` option. Heartbeat persisted each tick. `bot/notify.py` Telegram. `bot/watchdog.py` systemd sd_notify. No structured correlation IDs, decision IDs, or metrics endpoints yet (gap vs Section 12).

## 15. Backward compatibility

All existing public APIs, config contracts, CLI interfaces, and DB schema preserved across audited changes. No duplicate implementations of existing capabilities created.
