"""Trading engine shared by backtest, paper and live modes (long-only spot)."""

from __future__ import annotations

import logging
import time
from dataclasses import asdict

import ccxt

from .broker import BrokerError, DustError, OrderStateUnknown, PositionMissingError
from .errors import FATAL_ERRORS
from .notify import NullNotifier
from .risk import Position, RiskManager, RiskState
from .store import Store
from .strategies import BUY, SELL

log = logging.getLogger(__name__)

RESUME_KEY = "resume_requested"
# keep a little quote back so a market buy plus its fee never exceeds the free balance
LIVE_FEE_HEADROOM = 0.01
# move the exchange-side protective stop only when the bot's stop rose at least this much
PROTECTIVE_REPLACE_STEP = 0.0025
PROTECTIVE_RETRY_SECONDS = 300  # after a failed placement, try again at most this often


class Engine:
    def __init__(
        self,
        symbol: str,
        broker,
        risk: RiskManager,
        store: Store | None = None,
        notifier=None,
        mode: str = "paper",
        batch_mode: bool = False,
        protective_stop_buffer_pct: float | None = None,
    ):
        self.symbol = symbol
        self.broker = broker
        self.risk = risk
        self.store = store or Store()
        self.notifier = notifier or NullNotifier()
        self.mode = mode
        self.position: Position | None = None
        self.bar_index = 0
        self._dirty: bool = False
        self._batch_mode: bool = batch_mode
        # live only: rest a sell stop on the exchange this % below the bot's stop, so the
        # position stays protected while the bot is down (None = off)
        self.protective_buffer = protective_stop_buffer_pct
        self._next_protective_attempt = 0.0
        self._protective_alerted = False  # one alert per run of failed placements, not one per retry

    def _mark_dirty(self) -> None:
        self._dirty = True

    # ---- persistence -----------------------------------------------------
    def save(self, force: bool = False, trade: dict | None = None) -> None:
        """Persist position, risk state and (paper) balances in ONE transaction, so a
        crash can never leave a recorded position without the matching balances.

        When force=False (default), the write is skipped unless state has changed
        since the last successful save, avoiding redundant SQLite writes.

        In batch_mode (backtest), per-bar saves are skipped entirely; call save(force=True)
        once at the end to persist the final state.
        """
        if self._batch_mode and not force and trade is None:
            return
        if not self._dirty and not force:
            return
        items = {
            "position": asdict(self.position) if self.position else None,
            "risk": self.risk.state_dict(),
            "bar_index": self.bar_index,
        }
        if hasattr(self.broker, "snapshot"):
            items["paper_balances"] = self.broker.snapshot()
        if trade is None:
            self.store.put_many(items)
        elif not self.store.commit_state_and_trade(items, trade):
            self.load()
        self._dirty = False

    def load(self) -> None:
        pos = self.store.get("position")
        unmanaged: dict[str, object] = {}
        if pos:
            self.position, unmanaged = Position.from_state(pos)
        else:
            self.position = None
        self.risk.state = RiskState.from_dict(self.store.get("risk"))
        self.bar_index = self.store.get("bar_index", 0)
        snap = self.store.get("paper_balances")
        if snap and hasattr(self.broker, "restore"):
            self.broker.restore(snap)
        if unmanaged:
            # e.g. an exchange-side order id from another version: that order may lock
            # the position's coins, so a bot-side sell could fail. Keep managing the
            # position, but block new entries until a human reconciles the account.
            self._halt(
                f"stored position references state this version does not manage {unmanaged} - "
                "check open orders on the exchange, cancel any the bot does not track, then resume"
            )

    def apply_resume_request(self, price: float | None = None) -> None:
        """Clear a halt if `run.py resume` asked for it (works while the bot is running)."""
        if self.store.get(RESUME_KEY) is None:
            return
        prev = self.risk.resume(self.equity(price) if price else None)
        self._mark_dirty()
        self.save()
        # delete only AFTER the new state is durable: a crash in between must not
        # silently lose the operator's resume request
        self.store.delete(RESUME_KEY)
        log.warning("trading resumed by operator (was: %s)", prev)
        self.notifier.send(f"[{self.mode}] ▶️ resumed by operator (was halted: {prev})")

    # ---- helpers ---------------------------------------------------------
    def equity(self, price: float) -> float:
        base, quote = self.broker.balances()
        return base * price + quote  # type: ignore[no-any-return]

    def _halt(self, reason: str) -> None:
        self.risk.halt(reason)
        self.risk.record_decision(
            decision="halt",
            allowed=False,
            reason=reason,
            symbol=self.symbol,
        )
        log.error("HALTED: %s", reason)
        self.notifier.send(
            f"[{self.mode}] ⛔ HALTED {self.symbol}: {reason}\n"
            f"Fix the account, then run: python run.py resume --mode <mode>"
        )
        # A halt can be raised outside on_signal (e.g. during restore), when nothing
        # else has marked the state dirty: persist it now, not at the next new bar.
        self._mark_dirty()
        self.save()

    def _enter(self, ts: str, price: float) -> None:
        base, quote = self.broker.balances()
        equity = base * price + quote
        ok, reason = self.risk.can_enter(equity, self.bar_index)
        if not ok:
            log.info("%s entry skipped: %s", ts, reason)
            return
        available = quote * (1 - LIVE_FEE_HEADROOM) if self.broker.live else quote
        size = self.risk.position_size_quote(equity, available)
        if size < self.broker.min_order_quote():
            log.info("%s entry skipped: size %.2f below minimum order", ts, size)
            return
        try:
            fill = self.broker.buy_quote(size, price)
        except OrderStateUnknown as exc:
            # coins may be in the wallet without a stop: block new entries until a human checks
            return self._halt(f"buy order state unknown: {exc}")
        except BrokerError as exc:
            log.warning("%s buy failed: %s", ts, exc)
            return
        stop, take = self.risk.levels(fill.price)
        self.position = Position(
            qty=fill.qty,
            entry_price=fill.price,
            cost_quote=fill.quote,
            stop=stop,
            take=take,
            peak=fill.price,
            opened_at=ts,
            pending_order_id=None,
        )
        self.risk.record_entry()
        self._mark_dirty()
        self.save(
            trade={
                "ts": ts,
                "mode": self.mode,
                "symbol": self.symbol,
                "side": "buy",
                "qty": fill.qty,
                "price": fill.price,
                "quote": fill.quote,
                "reason": "signal",
                "pnl_quote": None,
                "order_id": fill.order_id,
            }
        )
        self.notifier.send(
            f"[{self.mode}] BUY {self.symbol} qty={fill.qty:.6f} @ {fill.price:.4f} "
            f"SL={stop:.4f} TP={take if take is None else round(take, 4)}"
        )
        self._place_protective(ts)

    def _drop_position(self, ts: str, reason: str, detail: str) -> None:
        pos = self.position
        if pos is None:
            return
        self.position = None
        self.risk.record_exit(self.bar_index, notional_quote=0.0)
        self.risk.record_decision(
            decision="exit",
            allowed=False,
            reason=f"{reason}: {detail}",
            symbol=self.symbol,
        )
        self._mark_dirty()
        self.save(
            trade={
                "ts": ts,
                "mode": self.mode,
                "symbol": self.symbol,
                "side": "abandon",
                "qty": pos.qty,
                "price": None,
                "quote": None,
                "reason": reason,
                "pnl_quote": None,
                "order_id": "",
            }
        )
        log.error("%s position dropped (%s): %s", ts, reason, detail)
        self.notifier.send(f"[{self.mode}] ⚠️ position {self.symbol} dropped ({reason}): {detail}")

    def _record_exit(self, ts: str, fill, pos: Position, reason: str) -> None:
        """Book a completed sell exactly once (called from the normal and recovered paths)."""
        pnl = fill.quote - pos.cost_quote * (fill.qty / pos.qty if pos.qty else 1)
        self.position = None
        self.risk.record_exit(self.bar_index, notional_quote=fill.quote)
        self.risk.record_decision(
            decision="exit",
            allowed=True,
            reason=reason,
            symbol=self.symbol,
            price=fill.price,
            notional_quote=fill.quote,
            risk_amount_quote=pnl,
        )
        self._mark_dirty()
        self.save(
            trade={
                "ts": ts,
                "mode": self.mode,
                "symbol": self.symbol,
                "side": "sell",
                "qty": fill.qty,
                "price": fill.price,
                "quote": fill.quote,
                "reason": reason,
                "pnl_quote": pnl,
                "order_id": fill.order_id,
            }
        )
        self.notifier.send(f"[{self.mode}] SELL {self.symbol} ({reason}) @ {fill.price:.4f} PnL={pnl:+.2f}")

    def _record_partial_exit(self, ts: str, fill, pos: Position, reason: str) -> None:
        """Book part of the position sold (by a protective stop that then stopped); keep the rest."""
        share = fill.qty / pos.qty if pos.qty else 1.0
        cost = pos.cost_quote * share
        pos.qty -= fill.qty
        pos.cost_quote -= cost
        self.risk.record_exit(self.bar_index, notional_quote=fill.quote)
        self.risk.record_decision(
            decision="exit",
            allowed=True,
            reason=reason,
            symbol=self.symbol,
            price=fill.price,
            notional_quote=fill.quote,
            risk_amount_quote=fill.quote - cost,
        )
        self._mark_dirty()
        self.save(
            trade={
                "ts": ts,
                "mode": self.mode,
                "symbol": self.symbol,
                "side": "sell",
                "qty": fill.qty,
                "price": fill.price,
                "quote": fill.quote,
                "reason": reason,
                "pnl_quote": fill.quote - cost,
                "order_id": fill.order_id,
            }
        )
        self.notifier.send(
            f"[{self.mode}] PARTIAL SELL {self.symbol} ({reason}) {fill.qty:.6f} @ {fill.price:.4f}; {pos.qty:.6f} left"
        )

    def _book_protective_fill(self, ts: str, state: dict | None) -> bool:
        """Book whatever the exchange-side stop sold. True when that closed the position."""
        pos = self.position
        if pos is None or state is None:
            return False
        fill = self.broker.protective_fill(state)
        if fill is None:
            return False
        # Clear the old stop reference in memory only. The updated position and its
        # trade event must be committed together by _record_exit/_record_partial_exit.
        pos.protective_order_id = None
        pos.protective_stop_price = None
        self._mark_dirty()
        rest_value = (pos.qty - fill.qty) * fill.price
        try:
            if fill.qty >= pos.qty * 0.999999 or rest_value < self.broker.min_order_quote():
                self._record_exit(ts, fill, pos, "exchange_stop")
                return True
            self._record_partial_exit(ts, fill, pos, "exchange_stop")
            return False
        except Exception:
            # A failed transaction must not leave the running process with a cleared
            # order reference or a position different from the durable SQLite state.
            self.load()
            raise

    def _clear_protective(self, pos: Position) -> None:
        pos.protective_order_id = None
        pos.protective_stop_price = None
        self._mark_dirty()
        self.save()

    def _release_protective(self, ts: str) -> bool:
        """Cancel the exchange-side stop before the bot sells (it locks the coins).

        True when the position is gone: the stop had already sold it all. Raises
        BrokerError when the stop is still open after the cancel; a network error
        propagates. Either way nothing changes and the next tick tries again.
        """
        pos = self.position
        if pos is None or not pos.protective_order_id:
            return False
        state = self.broker.cancel_protective_stop(pos.protective_order_id)
        if state is not None and state.get("status") == "open":
            raise BrokerError(f"protective stop {pos.protective_order_id} is still open after cancelling it")
        if self._book_protective_fill(ts, state):
            return True
        # No fill was booked (including an empty/unknown order response): persist the
        # cancellation. A partial fill already committed its reduced position + event.
        if pos.protective_order_id:
            self._clear_protective(pos)
        return False

    def _place_protective(self, ts: str) -> None:
        """Rest the protective stop for the current position (live, when enabled)."""
        pos = self.position
        if pos is None or pos.protective_order_id or self.protective_buffer is None or not self.broker.live:
            return
        self._next_protective_attempt = time.monotonic() + PROTECTIVE_RETRY_SECONDS
        trigger = pos.stop * (1 - self.protective_buffer / 100)
        # persist the client id BEFORE submitting: after a crash mid-submission the restart
        # looks the stop up by this id instead of mistaking its locked coins for a missing position
        pos.protective_order_id = self.broker.new_client_id("protect")
        pos.protective_stop_price = trigger
        self._mark_dirty()
        self.save()
        try:
            pos.protective_stop_price = self.broker.place_protective_stop(pos.qty, trigger, pos.protective_order_id)
        except OrderStateUnknown as exc:
            log.warning("%s protective stop state unknown (checked next tick): %s", ts, exc)
        except FATAL_ERRORS:
            raise
        except (BrokerError, ccxt.BaseError) as exc:
            self._clear_protective(pos)
            log.error("%s protective stop not placed: %s", ts, exc)
            if not self._protective_alerted:
                self._protective_alerted = True
                self.notifier.send(
                    f"[{self.mode}] ⚠️ protective stop NOT placed on the exchange ({exc}); retrying every "
                    f"{PROTECTIVE_RETRY_SECONDS // 60} min - the bot-side stop still works while the bot runs"
                )
            return
        else:
            self._protective_alerted = False
        self._mark_dirty()
        self.save()

    def sync_protective(self, ts: str) -> None:
        """Reconcile the exchange-side stop: book what it sold, re-place it when it is gone.

        The runner calls this once per live tick, before anything reads the balances (a
        stop that filled since the last tick no longer locks coins). Exchange trouble only
        skips it: the bot-side stop, which runs next, must never depend on it.
        """
        pos = self.position
        if pos is None or self.protective_buffer is None or not self.broker.live:
            return
        if not pos.protective_order_id:
            if time.monotonic() >= self._next_protective_attempt:
                self._place_protective(ts)
            return
        try:
            state = self.broker.protective_stop_status(pos.protective_order_id)
        except FATAL_ERRORS:
            raise
        except ccxt.BaseError as exc:
            log.warning("%s protective stop status unavailable: %s", ts, exc)
            return
        self._settle_protective(ts, state, place=True)

    def _settle_protective(self, ts: str, state: dict | None, place: bool) -> None:
        """Act on the stop's state: nothing while open, else book its fill and re-place it."""
        pos = self.position
        if pos is None:
            return
        status = state.get("status") if state else None
        cid = pos.protective_order_id
        if status == "open":
            if state is None:
                return
            # A partially filled stop still locks its remainder. Cancel it so the
            # cumulative fill can be booked once and the remaining position re-protected.
            if float(state.get("filled") or 0) <= 0:
                return
            state = self.broker.cancel_protective_stop(cid) if cid else state
            if state is not None and state.get("status") == "open":
                log.warning("%s partially filled protective stop %s is still open after cancelling", ts, cid)
                return
            status = state.get("status") if state else None
        if self._book_protective_fill(ts, state) or self.position is None:
            return
        # A partial fill already atomically cleared the old reference. Otherwise this
        # order ended without a fill, so persist the cleared reference before retrying.
        if pos.protective_order_id == cid:
            self._clear_protective(pos)
        log.warning("%s protective stop %s is %s", ts, cid, status or "unknown to the exchange")
        self.notifier.send(
            f"[{self.mode}] ⚠️ protective stop {status or 'missing on the exchange'} - "
            + ("placing it again" if place else "placing it again on the first tick")
        )
        if place:
            self._place_protective(ts)

    def reconcile_protective(self, ts: str) -> None:
        """At startup, before the wallet check: settle a stop left on the exchange.

        Books what it sold while the bot was down, and takes it down when the feature has
        been switched off since. Errors propagate: without the stop's state, the wallet
        check would mistake its locked coins for a missing position. Placing a missing
        stop waits for the first tick, after that check.
        """
        pos = self.position
        if pos is None or not pos.protective_order_id or not self.broker.live:
            return
        if self.protective_buffer is None:
            log.warning("%s exchange.protective_stop is off: cancelling stop %s", ts, pos.protective_order_id)
            try:
                self._release_protective(ts)
            except BrokerError as exc:
                log.error("%s %s", ts, exc)
                self.notifier.send(f"[{self.mode}] ⚠️ could not take the protective stop down: {exc}")
            return
        self._settle_protective(ts, self.broker.protective_stop_status(pos.protective_order_id), place=False)

    def _follow_trailing(self, ts: str) -> None:
        """Move the exchange-side stop up with the bot's trailing stop (in steps)."""
        pos = self.position
        if pos is None or not pos.protective_order_id or self.protective_buffer is None:
            return
        trigger = pos.stop * (1 - self.protective_buffer / 100)
        if pos.protective_stop_price and trigger < pos.protective_stop_price * (1 + PROTECTIVE_REPLACE_STEP):
            return
        try:
            if self._release_protective(ts):
                return
        except BrokerError as exc:
            log.warning("%s protective stop not moved: %s", ts, exc)
            return
        self._place_protective(ts)

    def _exit(self, ts: str, price: float, reason: str) -> None:
        pos = self.position
        if pos is None:
            return
        try:
            if self._release_protective(ts):
                return  # the exchange-side stop had already sold it: booked, nothing left to sell
        except BrokerError as exc:
            log.error("%s sell postponed (%s): %s", ts, reason, exc)
            self.notifier.send(f"[{self.mode}] ⚠️ SELL postponed {self.symbol} ({reason}): {exc}")
            return
        pos = self.position
        if pos is None:
            return
        # A previous sell may have filled while its result was lost. Reconcile by
        # client order id BEFORE retrying, so the wallet looks empty but the PnL is
        # still recorded instead of the position being dropped as "missing".
        if pos.pending_order_id and hasattr(self.broker, "fill_from_order"):
            recovered = self.broker.fill_from_order(pos.pending_order_id, "sell")
            if recovered is not None:
                log.warning("%s recovered sell %s by client order id", ts, pos.pending_order_id)
                return self._record_exit(ts, recovered, pos, reason)
        try:
            fill = self.broker.sell_qty(pos.qty, price)
        except DustError as exc:
            return self._drop_position(ts, "dust", f"{exc}; left in wallet")
        except PositionMissingError as exc:
            return self._drop_position(ts, "missing", str(exc))
        except OrderStateUnknown as exc:
            # keep the position: the next tick retries; if it did sell, the retry
            # reconciles via the client id and books the real fill. Block entries
            # until a human checks.
            pos.pending_order_id = exc.client_order_id
            self._mark_dirty()
            self.save()
            return self._halt(f"sell order state unknown ({reason}): {exc}")
        except BrokerError as exc:
            log.error("%s sell failed (%s): %s", ts, reason, exc)
            self.notifier.send(f"[{self.mode}] ⚠️ SELL FAILED {self.symbol}: {exc}")
            return
        self._record_exit(ts, fill, pos, reason)

    # ---- event handlers --------------------------------------------------
    def on_price(self, ts: str, low: float, high: float, open_: float | None = None, atr: float | None = None) -> None:
        """Manage stop / take-profit / trailing for an open position.

        Backtest passes bar open/low/high; live passes the last price for low/high
        and NO open (otherwise every live stop would be mislabeled as a gap).
        If a bar touches both stop and target, the stop is assumed first (conservative).
        """
        pos = self.position
        if not pos:
            return
        if open_ is not None and open_ <= pos.stop:
            return self._exit(ts, open_, "stop_gap")
        if low <= pos.stop:
            return self._exit(ts, pos.stop, "trailing_stop" if pos.stop > pos.entry_price else "stop_loss")
        if pos.take is not None:
            if open_ is not None and open_ >= pos.take:
                return self._exit(ts, open_, "take_profit")
            if high >= pos.take:
                return self._exit(ts, pos.take, "take_profit")
        old_stop = pos.stop
        self.risk.update_trailing(pos, high, atr_value=atr)
        if pos.stop != old_stop:
            self._mark_dirty()
            self.save()  # a raised trailing stop must survive a restart
            # the new stop may already have been breached by this very bar's low
            if low <= pos.stop:
                return self._exit(ts, pos.stop, "trailing_stop")
            self._follow_trailing(ts)

    def on_signal(self, ts: str, signal: int, price: float, mark_price: float | None = None) -> None:
        """Called once per closed bar with that bar's strategy signal.

        `price` is the execution price; `mark_price` (when given) is used only for
        risk/equity checks so the backtest's kill switches and equity curve agree.
        """
        self.bar_index += 1
        self._mark_dirty()
        equity = self.equity(mark_price if mark_price is not None else price)
        self.risk.roll_day(ts[:10], equity)
        was_halted = self.risk.state.halted_reason
        self.risk.observe_equity(equity)
        if not was_halted and self.risk.state.halted_reason:
            self.notifier.send(
                f"[{self.mode}] ⛔ {self.risk.state.halted_reason} - no new entries until `python run.py resume`"
            )
        if signal == SELL and self.position:
            self._exit(ts, price, "signal")
        elif signal == BUY and not self.position:
            self._enter(ts, price)
        self.save()
