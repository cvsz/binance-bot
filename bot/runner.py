"""Long-running loop for paper and live trading."""

from __future__ import annotations

import logging
import math
import signal
import time
from datetime import UTC, datetime

import ccxt
import pandas as pd

from .broker import LiveBroker, PaperBroker
from .config import AppConfig, api_keys, check_live_allowed, db_path_for
from .data import drop_open_candle, fetch_recent, to_frame
from .engine import Engine
from .indicators import atr as atr_indicator
from .errors import FATAL_ERRORS, ErrorCategory, classify_error, retry_after
from .limits import MAX_BACKOFF_SECONDS
from .notify import Notifier
from .risk import RiskManager
from .store import Store
from .strategies import build_strategy
from .venues import get_venue
from .watchdog import SystemdNotifier

log = logging.getLogger(__name__)

MAX_BACKOFF = MAX_BACKOFF_SECONDS
NOTIFY_FLUSH_SECONDS = 10.0  # how long shutdown waits for the last alerts to be delivered
# FATAL_ERRORS is imported from bot.errors; auth-type errors stop the bot instead
# of hammering the API (kept as a module attribute for existing callers/tests).


def make_exchange(cfg: AppConfig, authenticated: bool):
    venue = get_venue(cfg.exchange_name)
    if venue.custom == "THExchange":
        from .th_exchange import THExchange

        key, secret = api_keys(cfg.testnet, cfg.exchange_name) if authenticated else (None, None)
        return THExchange(key, secret)
    exchange_class = getattr(ccxt, venue.ccxt_id, None)
    if exchange_class is None:
        raise ValueError(f"ccxt has no exchange class {venue.ccxt_id!r} for venue {venue.id!r}")
    params = {"enableRateLimit": True, "options": {"defaultType": "spot", "adjustForTimeDifference": True}}
    if authenticated:
        key, secret = api_keys(cfg.testnet, cfg.exchange_name)
        params.update(apiKey=key, secret=secret)
    ex = exchange_class(params)
    if authenticated and cfg.testnet and venue.supports_testnet:
        ex.set_sandbox_mode(True)
    return ex


class Runner:
    def __init__(
        self,
        cfg: AppConfig,
        mode: str,
        exchange=None,
        broker=None,
        store: Store | None = None,
        notifier=None,
        real_money: bool = False,
        systemd: SystemdNotifier | None = None,
    ):
        if mode not in ("paper", "live"):
            raise ValueError(f"mode must be 'paper' or 'live', got {mode!r}")
        self.cfg, self.mode, self.real_money = cfg, mode, real_money
        self.ex = exchange or make_exchange(cfg, authenticated=(mode == "live"))
        self.strategy = build_strategy(cfg.strategy, cfg.strategy_params)
        self._owns_store = store is None  # a store we opened holds the DB lock: release it on exit
        self.store = store or Store(db_path_for(cfg, mode))
        self.systemd = systemd or SystemdNotifier()
        if broker is None:
            broker = (
                LiveBroker(self.ex, cfg.symbol)
                if mode == "live"
                else PaperBroker(cfg.paper_starting_quote, cfg.fee_pct, cfg.slippage_pct)
            )
        self.broker = broker
        self.engine = Engine(
            cfg.symbol,
            broker,
            RiskManager(cfg.risk),
            self.store,
            notifier or Notifier(),
            mode=mode + ("-testnet" if mode == "live" and cfg.testnet else ""),
            protective_stop_buffer_pct=cfg.protective_stop_buffer_pct
            if mode == "live" and cfg.protective_stop
            else None,
        )
        self._stop = False
        self.exit_code = 0
        # Rolling window of closed candles for signal computation. Avoids re-fetching
        # warmup+100 candles every poll; only new closed candles are fetched incrementally.
        self._candle_df: pd.DataFrame | None = None
        self._candle_buffer = 10  # extra closed candles beyond warmup for indicator headroom
        # an ATR trailing stop needs ~3 periods of history for Wilder's smoothing to settle
        self._atr_period = int(cfg.risk.trailing_stop_atr_period) if cfg.risk.trailing_stop_type == "atr" else 0
        self._history = max(self.strategy.warmup, 3 * self._atr_period)

    # ---- startup ---------------------------------------------------------
    def restore(self) -> None:
        self.engine.load()  # also restores paper balances
        if not self.broker.live:
            return
        now = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d %H:%M")
        if self.engine.protective_buffer is not None and not self.broker.supports_protective_stop():
            self.engine.protective_buffer = None
            self.engine._halt(
                f"exchange.protective_stop is on but {self.cfg.symbol} does not support STOP_LOSS market orders "
                f"on {self.ex.id}; STOP_LOSS_LIMIT is intentionally disabled - set it to false, then resume"
            )
        # before the wallet check: a stop resting on the exchange locks the position's coins
        self.engine.reconcile_protective(now)
        base, _ = self.broker.balances()
        if self.engine.position:
            if base < self.engine.position.qty * 0.5:
                log.warning("stored position not found in wallet (sold manually?) - clearing it")
                self.engine.notifier.send(f"[{self.mode}] position {self.cfg.symbol} missing from wallet; cleared")
                self.engine.position = None
                self.engine.save()
            elif abs(base - self.engine.position.qty) > max(self.engine.position.qty * 0.01, 1e-8):
                # Partial/manual changes leave a position with no reliable stop
                # size: fail closed rather than trading on a wrong assumption.
                self.engine._halt(
                    f"position quantity mismatch {self.cfg.symbol}: wallet {base:.8f} vs tracked "
                    f"{self.engine.position.qty:.8f} - check Binance, then resume"
                )
        elif base > 0:
            # A buy may have filled without being persisted (crash or unconfirmed
            # order). Coins with no tracked stop are unacceptable: block new
            # entries until a human reconciles the wallet.
            try:
                price = float(self.ex.fetch_ticker(self.cfg.symbol)["last"])
                worth = base * price
            except ccxt.NetworkError:
                worth = 0.0  # cannot price it; be conservative and halt anyway
            if worth >= self.broker.min_order_quote() or worth == 0.0:
                log.error("untracked %s in wallet with no position - halting entries", self.cfg.symbol)
                self.engine._halt(
                    f"untracked {base:.8f} {self.cfg.symbol} in wallet (no position/stop); "
                    f"check Binance, fix, then resume"
                )

    @staticmethod
    def _price_age(ticker: dict) -> float | None:
        """Age in seconds of the exchange's last-price timestamp, if it provides one."""
        ts = ticker.get("timestamp")
        if ts is not None:
            try:
                return max(0.0, (time.time() * 1000 - float(ts)) / 1000)
            except (TypeError, ValueError):
                return None
        raw = ticker.get("datetime")
        if raw:
            try:
                stamp = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                return max(0.0, (datetime.now(UTC) - stamp).total_seconds())
            except ValueError:
                return None
        return None

    def _fetch_candles(self) -> pd.DataFrame:
        """Fetch closed candles incrementally.

        On the first run, fetches warmup + buffer candles. On subsequent polls,
        fetches only candles closed since ``last_bar``. Returns a DataFrame with
        the last ``(warmup + buffer)`` closed candles, ready for signal
        computation. Indicators are causal so the last-bar signal is identical
        whether computed from the full history or this rolling window.
        """
        warmup = self._history
        keep = warmup + self._candle_buffer
        tf_ms = self.ex.parse_timeframe(self.cfg.timeframe) * 1000
        now_ms = self.ex.milliseconds()

        last_bar = self.store.get("last_bar")

        if self._candle_df is None or last_bar is None:
            # First run: full fetch of warmup + buffer candles.
            df = fetch_recent(self.ex, self.cfg.symbol, self.cfg.timeframe, limit=warmup + self._candle_buffer + 10)
            if len(df) <= warmup:
                log.warning("not enough candles yet (%d)", len(df))
                return df
            self._candle_df = df
            return df

        # Incremental: fetch only candles closed since last_bar.
        last_bar_ms = pd.Timestamp(last_bar).value // 1_000_000
        since_ms = last_bar_ms + tf_ms
        try:
            new_rows = self.ex.fetch_ohlcv(self.cfg.symbol, self.cfg.timeframe, since=since_ms, limit=50)
        except ccxt.NetworkError:
            log.warning("network error fetching incremental candles; using cached df")
            return self._candle_df

        if not new_rows:
            return self._candle_df

        new_df = to_frame(new_rows)
        new_df = drop_open_candle(new_df, tf_ms, now_ms)

        # If we hit the fetch limit, we may have missed candles; fall back to full fetch.
        if len(new_rows) >= 50:
            log.warning("incremental fetch hit limit; falling back to full fetch")
            df = fetch_recent(self.ex, self.cfg.symbol, self.cfg.timeframe, limit=warmup + self._candle_buffer + 10)
            self._candle_df = df
            return df

        if new_df.empty:
            return self._candle_df

        # Append new closed candles, dedupe, trim to rolling window.
        combined = pd.concat([self._candle_df, new_df])
        combined = combined[~combined.index.duplicated(keep="last")]
        combined = combined.sort_index()
        combined = drop_open_candle(combined, tf_ms, now_ms)

        if len(combined) > keep:
            combined = combined.iloc[-keep:]

        self._candle_df = combined
        return combined

    # ---- loop ------------------------------------------------------------
    def step(self) -> None:
        df = self._fetch_candles()
        if len(df) <= self.strategy.warmup:
            log.warning("not enough candles yet (%d)", len(df))
            return
        ticker = self.ex.fetch_ticker(self.cfg.symbol)
        price = float(ticker["last"])
        price_age = self._price_age(ticker)
        max_age = max(3 * self.cfg.poll_seconds, 90)
        stale = price_age is not None and price_age > max_age
        now = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d %H:%M")
        self.engine.sync_protective(now)  # first: a stop that filled since the last tick changes the balances
        self.engine.apply_resume_request(price)
        bar_key = df.index[-1].isoformat()
        last = self.store.get("last_bar")
        new_bar = False
        if stale:
            # Fail closed on execution: a stale last price must not open a new
            # position. Do not consume the bar either — re-evaluate it once the
            # feed is fresh. Stops still run with the last available price.
            log.warning("stale last price (age %.0fs > %.0fs) - skipping new entries", price_age, max_age)
            self.engine.notifier.send(f"[{self.mode}] ⚠️ stale price ({price_age:.0f}s) - no new entries")
        elif last is None:
            log.info("first run: syncing to bar %s without trading on it", bar_key)
            self.store.put("last_bar", bar_key)
            new_bar = True  # record a starting equity point
        elif bar_key != last:
            sig = int(self.strategy.signals(df).iloc[-1])
            log.info("bar %s closed  close=%.4f  signal=%s", bar_key, df["close"].iloc[-1], sig)
            self.engine.on_signal(now, sig, price)
            self.store.put("last_bar", bar_key)
            new_bar = True
        # live has a single last price: no bar open, so stops keep their real reason
        self.engine.on_price(now, price, price, open_=None, atr=self._closed_bar_atr(df))
        self.engine.save(force=new_bar)
        base, quote = self.broker.balances()
        equity = base * price + quote
        if new_bar:
            self.store.log_equity(bar_key, equity, price)
        start_equity = self.store.get("start_equity")
        if start_equity is None:
            start_equity = equity
            self.store.put("start_equity", equity)
        self.store.put(
            "heartbeat",
            {
                "ts": pd.Timestamp.now(tz="UTC").isoformat(),
                "price": price,
                "equity": equity,
                "base": base,
                "quote": quote,
                "symbol": self.cfg.symbol,
                "timeframe": self.cfg.timeframe,
                "strategy": self.cfg.strategy,
                "mode": self.engine.mode,
                "poll_seconds": self.cfg.poll_seconds,
                "start_equity": start_equity,
                "halted": self.engine.risk.state.halted_reason,
                "price_age_s": round(price_age, 1) if price_age is not None else None,
                "price_stale": stale,
            },
        )

    def _closed_bar_atr(self, df: pd.DataFrame) -> float | None:
        """ATR of the last closed candle for an ATR trailing stop (None when not used/ready)."""
        if not self._atr_period or len(df) < self._atr_period:
            return None
        value = float(atr_indicator(df["high"], df["low"], df["close"], self._atr_period).iloc[-1])
        return value if math.isfinite(value) else None

    def run(self) -> int:
        try:
            if self.mode == "live":
                check_live_allowed(self.cfg, self.real_money)  # defense in depth: CLI checks too
            signal.signal(signal.SIGINT, self._handle_stop)
            signal.signal(signal.SIGTERM, self._handle_stop)
            self.restore()
            self.engine.notifier.send(
                f"[{self.engine.mode}] bot started {self.cfg.symbol} {self.cfg.timeframe} strategy={self.cfg.strategy}"
            )
            self.systemd.ready(f"{self.engine.mode} {self.cfg.symbol} {self.cfg.timeframe}")
            backoff: float = float(self.cfg.poll_seconds)
            while not self._stop:
                backoff = self.tick(backoff)
                self.systemd.ping()
                if self._stop:
                    break
                self._sleep(backoff)
            self.engine.save()
            self.engine.notifier.send(
                f"[{self.engine.mode}] bot stopped" + (f" (exit code {self.exit_code})" if self.exit_code else "")
            )
            return self.exit_code
        finally:
            self.systemd.stopping()
            flush = getattr(self.engine.notifier, "flush", None)
            if callable(flush) and not flush(NOTIFY_FLUSH_SECONDS):
                log.warning("some notifications were still being sent at shutdown")
            if self._owns_store:
                self.store.close()

    def tick(self, backoff: float) -> float:
        """One guarded step. Returns the delay before the next one."""
        try:
            self.step()
            return self.cfg.poll_seconds
        except FATAL_ERRORS as exc:
            log.critical("fatal exchange error, stopping: %s", exc)
            pos = self.engine.position
            note = ""
            if pos is not None:
                note = (
                    " (open position: only the stop resting on the exchange protects it)"
                    if pos.protective_order_id
                    else " (open position is NOT protected!)"
                )
            self.engine.notifier.send(f"[{self.engine.mode}] ⛔ STOPPED - fatal error: {exc}{note}")
            self.exit_code = 3
            self._stop = True
        except ccxt.NetworkError as exc:
            delay = min(backoff * 2, MAX_BACKOFF)
            if classify_error(exc) == ErrorCategory.RATE_LIMITED and (hint := retry_after(exc)):
                delay = min(max(delay, hint), MAX_BACKOFF)
            log.warning("network error, retry in %ss: %s", delay, exc)
            return delay
        except ccxt.ExchangeError as exc:
            category = classify_error(exc)
            log.error("exchange error (%s): %s", category.value, exc)
            self.engine.notifier.send(f"[{self.engine.mode}] ⚠️ exchange error: {exc}")
            # A rejected or malformed order will not fix itself on its own —
            # keep polling at the normal cadence instead of escalating backoff.
            if category in (ErrorCategory.INVALID_ORDER, ErrorCategory.REJECTED):
                return self.cfg.poll_seconds
        except Exception as exc:  # keep managing stops even if something unexpected breaks
            log.exception("unexpected error in trading loop")
            self.engine.notifier.send(f"[{self.engine.mode}] ⚠️ unexpected error: {type(exc).__name__}: {exc}")
        return min(backoff * 2, MAX_BACKOFF)

    def _sleep(self, seconds: float) -> None:
        end = time.time() + seconds
        while not self._stop and time.time() < end:
            self.systemd.ping()  # an idle loop is a live loop; only a stuck step() misses pings
            time.sleep(0.5)

    def _handle_stop(self, *_):
        log.info("stop requested")
        self._stop = True
