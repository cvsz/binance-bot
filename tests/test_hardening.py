"""Regression tests for the audit fixes (order recovery, dust, kill switches, persistence...)."""

import sqlite3
import textwrap
from decimal import Decimal

import ccxt
import numpy as np
import pytest

import run
from bot.broker import BrokerError, DustError, OrderStateUnknown, PaperBroker, PositionMissingError
from bot.config import AppConfig, db_path_for, load_config
from bot.data import load_csv
from bot.engine import RESUME_KEY, Engine
from bot.errors import RetryPolicy, is_fatal_error, is_retryable_error, should_retry
from bot.notify import Notifier, NullNotifier
from bot.risk import (
    Position,
    RiskConfig,
    RiskManager,
    RiskState,
)
from bot.runner import Runner
from bot.store import Store
from bot.strategies import BUY, build_strategy
from tests.test_bot import synthetic
from tests.test_runner import FakeExchange, fast_broker


class RecordingNotifier(NullNotifier):
    def __init__(self):
        super().__init__()
        self.msgs = []

    def send(self, text):
        self.msgs.append(text)


def live_engine(ex, **risk):
    risk.setdefault("cooldown_bars", 0)
    return Engine(
        "BTC/USDT", fast_broker(ex), RiskManager(RiskConfig(**risk)), Store(), RecordingNotifier(), mode="live-test"
    )


# ---- order recovery (P1) -----------------------------------------------------


def test_buy_timeout_after_fill_is_recovered_by_client_id():
    ex = FakeExchange(synthetic(600))
    ex.fail_submit_after_fill = True
    e = live_engine(ex)
    e.on_signal("2025-01-01 00:00", BUY, ex.fetch_ticker("BTC/USDT")["last"])
    assert e.position is not None, "filled order must not be lost on a submission timeout"
    assert e.position.qty == pytest.approx(ex.base)
    assert e.store.trades()[-1]["side"] == "buy"


def test_buy_timeout_before_send_is_a_clean_failure():
    ex = FakeExchange(synthetic(600))
    ex.fail_submit_before_fill = True
    e = live_engine(ex)
    e.on_signal("2025-01-01 00:00", BUY, 100.0)
    assert e.position is None and ex.base == 0
    assert e.risk.state.halted_reason is None  # known not placed -> no halt


def test_buy_unknown_state_halts_entries():
    ex = FakeExchange(synthetic(600))
    ex.fail_submit_after_fill = True
    ex.fail_lookup = True
    e = live_engine(ex)
    e.on_signal("2025-01-01 00:00", BUY, 100.0)
    assert e.position is None
    assert "unknown" in e.risk.state.halted_reason
    assert any("HALTED" in m for m in e.notifier.msgs)
    assert e.store.get("risk")["halted_reason"]  # persisted


def test_buy_fill_from_order_when_balances_unreadable():
    ex = FakeExchange(synthetic(600))
    ex.fail_balance_after_order = True
    b = fast_broker(ex)
    fill = b.buy_quote(100, 0)
    # qty = filled - base fee, i.e. what actually landed in the wallet
    assert fill.qty == pytest.approx(ex.base)
    assert fill.quote == pytest.approx(100)


# ---- sells (P1) -----------------------------------------------------------------


def test_dust_position_is_dropped_not_retried_forever():
    ex = FakeExchange(synthetic(600))
    b = fast_broker(ex)
    ex.base = 0.00001
    with pytest.raises(DustError):
        b.sell_qty(0.00001, 100.0)  # 0.001 USDT < 5 USDT minimum
    e = live_engine(ex)
    e.position = Position(qty=0.00001, entry_price=100, cost_quote=1, stop=98, take=None, peak=100, opened_at="x")
    e.on_price("t", low=50, high=50)
    assert e.position is None
    assert e.store.trades()[-1]["side"] == "abandon"


def test_sell_when_wallet_empty_raises_position_missing():
    ex = FakeExchange(synthetic(600))
    with pytest.raises(PositionMissingError):
        fast_broker(ex).sell_qty(1.0, 100.0)
    with pytest.raises(PositionMissingError):
        PaperBroker().sell_qty(1.0, 100.0)


def test_order_not_found_after_timeout_is_broker_error():
    ex = FakeExchange(synthetic(600))
    ex.fail_submit_before_fill = True
    with pytest.raises(BrokerError) as e:
        fast_broker(ex).buy_quote(100, 0)
    assert not isinstance(e.value, OrderStateUnknown)


# ---- persistence (P1) -----------------------------------------------------------


def test_position_and_paper_balances_saved_atomically(tmp_path):
    db = tmp_path / "s.db"
    e = Engine("BTC/USDT", PaperBroker(1000, 0, 0), RiskManager(RiskConfig()), Store(db), mode="t")
    e.on_signal("2025-01-01 00:00", BUY, 100)
    # crash here (no runner.persist) -> restart must see coins AND the position
    e2 = Engine("BTC/USDT", PaperBroker(1000, 0, 0), RiskManager(RiskConfig()), Store(db), mode="t")
    e2.load()
    assert e2.position is not None
    assert e2.broker.base == pytest.approx(e2.position.qty)
    assert e2.broker.quote < 1000


def test_trailing_stop_persisted(tmp_path):
    db = tmp_path / "s.db"
    e = Engine(
        "BTC/USDT",
        PaperBroker(1000, 0, 0),
        RiskManager(RiskConfig(take_profit_pct=None, trailing_stop_pct=1)),
        Store(db),
        mode="t",
    )
    e.on_signal("2025-01-01 00:00", BUY, 100)
    e.on_price("t", low=119, high=120)  # low above the raised stop, so the position survives
    assert Store(db).get("position")["stop"] == pytest.approx(118.8)


def test_old_risk_state_loads():
    st = RiskState.from_dict({"day": "2025-01-01", "trades_today": 2, "obsolete": 1})
    assert st.trades_today == 2 and st.peak_equity == 0


# ---- kill switch + resume (missing feature) ---------------------------------------


def test_max_drawdown_halt_and_resume(tmp_path):
    db = tmp_path / "s.db"
    rm = RiskManager(RiskConfig(max_drawdown_halt_pct=10, max_daily_loss_pct=50))
    rm.observe_equity(1000)
    rm.observe_equity(950)
    assert rm.can_enter(950, 99)[0]
    rm.observe_equity(890)
    ok, why = rm.can_enter(890, 99)
    assert not ok and "max drawdown" in why
    rm.roll_day("2099-01-01", 890)  # a new day must NOT clear it
    assert rm.state.halted_reason

    e = Engine("BTC/USDT", PaperBroker(1000, 0, 0), rm, Store(db), RecordingNotifier(), mode="t")
    e.save()
    cfg = AppConfig(db_path=str(tmp_path / "bot.db"))
    Store(db_path_for(cfg, "paper")).put("risk", rm.state_dict())
    assert run.main(["-c", str(write_cfg(tmp_path, cfg)), "resume", "--mode", "paper"]) == 0
    s = Store(db_path_for(cfg, "paper"))
    assert s.get(RESUME_KEY) is not None
    e2 = Engine("BTC/USDT", PaperBroker(1000, 0, 0), RiskManager(rm.cfg), s, RecordingNotifier(), mode="t")
    e2.load()
    e2.apply_resume_request(100.0)
    assert e2.risk.state.halted_reason is None
    assert s.get(RESUME_KEY) is None
    assert e2.risk.state.peak_equity == pytest.approx(1000)  # re-based to current equity


# ---- P0/P1 exposure caps -----------------------------------------------------


def test_max_total_exposure_cap_blocks_entries():
    rm = RiskManager(RiskConfig(max_total_exposure_pct=50, max_concurrent_positions=10))
    rm.state.open_positions = 1
    rm.state.total_exposure_quote = 500.0  # 50% of 1000 equity
    ok, why = rm.can_enter(1000.0, 0, notional_quote=100.0)
    assert not ok and "total exposure" in why


def test_max_order_notional_cap_blocks_large_order():
    rm = RiskManager(RiskConfig(max_order_notional_pct=10))
    ok, why = rm.can_enter(1000.0, 0, notional_quote=200.0)  # 20% > 10% cap
    assert not ok and "order notional" in why
    ok, why = rm.can_enter(1000.0, 0, notional_quote=50.0)  # 5% <= 10% cap
    assert ok and why == "ok"


def test_max_concurrent_positions_cap():
    rm = RiskManager(RiskConfig(max_concurrent_positions=1))
    rm.state.open_positions = 1
    ok, why = rm.can_enter(1000.0, 0, notional_quote=10.0)
    assert not ok and "max concurrent positions" in why


def test_stale_price_rejection():
    rm = RiskManager(RiskConfig(stale_price_max_age_s=90))
    ok, why = rm.can_enter(1000.0, 0, notional_quote=10.0, price_age_s=120.0)
    assert not ok and "stale" in why
    ok, why = rm.can_enter(1000.0, 0, notional_quote=10.0, price_age_s=30.0)
    assert ok and why == "ok"


def test_decision_log_records_entries():
    rm = RiskManager(RiskConfig())
    rm.can_enter(1000.0, 0, notional_quote=50.0)
    assert len(rm.decision_log) == 1
    d = rm.decision_log[0]
    assert d.decision == "entry" and d.allowed is True and d.reason == "ok"
    assert d.notional_quote == 50.0


# ---- fee-aware Decimal position sizing ---------------------------------------


def test_decimal_sizing_respects_risk_budget():
    rm = RiskManager(RiskConfig(risk_per_trade_pct=1.0, stop_loss_pct=2.0, max_position_pct=100))
    # risk_budget = 10, cost_pct = 2 (stop only, no fee/slippage) -> max_notional = 500
    size = rm.position_size_quote_decimal(1000.0, 1000.0, 100.0)
    assert size == Decimal("500.00")


def test_decimal_sizing_accounts_for_fees_and_slippage():
    rm = RiskManager(RiskConfig(risk_per_trade_pct=1.0, stop_loss_pct=2.0, max_position_pct=100))
    # cost_pct = 2 + 2*0.1 + 2*0.05 = 2.3 -> max_notional = 10/0.023 = 434.78
    size = rm.position_size_quote_decimal(1000.0, 1000.0, 100.0, fee_pct=0.1, slippage_pct=0.05)
    assert size == Decimal("434.78")


def test_decimal_sizing_capped_by_min_notional_returns_zero_when_unaffordable():
    rm = RiskManager(RiskConfig(risk_per_trade_pct=0.001, stop_loss_pct=2.0, max_position_pct=100))
    # risk_budget = 0.01, cost_pct = 2 -> max_notional = 0.5, below min_notional 5.0 -> 0
    size = rm.position_size_quote_decimal(1000.0, 1000.0, 100.0, min_notional=5.0)
    assert size == Decimal("0")


def test_decimal_sizing_never_unlimited():
    rm = RiskManager(RiskConfig(risk_per_trade_pct=5.0, stop_loss_pct=0.0001))
    size = rm.position_size_quote_decimal(1000.0, 1000.0, 100.0)
    assert size.is_finite() and size > 0


def test_risk_config_validates_new_limits():
    with pytest.raises(ValueError, match="max_total_exposure_pct"):
        RiskConfig(max_total_exposure_pct=0)
    with pytest.raises(ValueError, match="max_order_notional_pct"):
        RiskConfig(max_order_notional_pct=0)
    with pytest.raises(ValueError, match="max_concurrent_positions"):
        RiskConfig(max_concurrent_positions=0)
    with pytest.raises(ValueError, match="stale_price_max_age_s"):
        RiskConfig(stale_price_max_age_s=0)


# ---- runner resilience (P1) ------------------------------------------------------


def test_runner_survives_unexpected_error_and_stops_on_auth_error():
    ex = FakeExchange(synthetic(600))
    note = RecordingNotifier()
    r = Runner(AppConfig(), "paper", exchange=ex, store=Store(), notifier=note)

    def boom():
        raise KeyError("weird")

    r.step = boom
    assert r.tick(30) == 60 and not r._stop
    assert any("unexpected error" in m for m in note.msgs)

    def auth():
        raise ccxt.AuthenticationError("invalid api key")

    r.step = auth
    r.tick(30)
    assert r._stop and r.exit_code == 3


def test_runner_run_enforces_live_gates(monkeypatch):
    for k in ("BINANCE_API_KEY", "BINANCE_API_SECRET"):
        monkeypatch.delenv(k, raising=False)
    ex = FakeExchange(synthetic(600))
    r = Runner(
        AppConfig(testnet=False), "live", exchange=ex, broker=fast_broker(ex), store=Store(), notifier=NullNotifier()
    )
    with pytest.raises(PermissionError):
        r.run()


# ---- notifier throttle (P2) ---------------------------------------------------------


def test_notifier_dedupes_repeated_messages():
    n = Notifier(token="t", chat_id="c", dedupe_seconds=60)
    assert not n._suppressed("exchange error")
    assert n._suppressed("exchange error")
    assert not n._suppressed("other")


# ---- dashboard store is read-only (P2) ---------------------------------------------


def test_read_only_store_cannot_write(tmp_path):
    db = tmp_path / "x.db"
    Store(db).put("a", 1)
    ro = Store(db, read_only=True)
    assert ro.get("a") == 1
    with pytest.raises(sqlite3.OperationalError):
        ro.put("a", 2)
    with pytest.raises(FileNotFoundError):
        Store(tmp_path / "missing.db", read_only=True)


def test_trade_columns_whitelisted():
    with pytest.raises(ValueError):
        Store().log_trade(ts="x", evil="1")


# ---- config / input validation (P3) -------------------------------------------------


def write_cfg(tmp_path, cfg=None, body=None):
    p = tmp_path / "config.yaml"
    p.write_text(body if body is not None else f"db_path: {cfg.db_path}\n", encoding="utf-8")
    return p


def test_config_empty_sections_ok(tmp_path):
    p = write_cfg(tmp_path, body="exchange:\nrisk:\nstrategy:\npaper:\nloop:\n")
    cfg = load_config(p)
    assert cfg.testnet is True and cfg.risk.stop_loss_pct == 2.0


@pytest.mark.parametrize(
    "body,msg",
    [
        ("timeframe: 15x\n", "timeframe"),
        ("symbol: BTCUSDT\n", "symbol"),
        ("risk:\n  stop_los_pct: 2\n", "unknown risk"),
        ("risk:\n  max_trades_per_day: 0\n", "max_trades_per_day"),
        ("paper:\n  fee_pct: -1\n", "fee_pct"),
    ],
)
def test_config_rejects_bad_values(tmp_path, body, msg):
    with pytest.raises(ValueError, match=msg):
        load_config(write_cfg(tmp_path, body=body))


def test_cli_reports_config_errors(tmp_path, capsys):
    assert run.main(["-c", str(tmp_path / "nope.yaml"), "status"]) == 2
    assert "config error" in capsys.readouterr().err


def test_strategy_bad_params_are_value_errors():
    with pytest.raises(ValueError, match="invalid params"):
        build_strategy("ema_cross", {"fsat": 9})


def test_load_csv_dedupes_and_drops_nan(tmp_path):
    p = tmp_path / "d.csv"
    p.write_text(
        textwrap.dedent("""\
        timestamp,open,high,low,close,volume
        1700000000000,1,2,0.5,1.5,10
        1700000000000,1,2,0.5,1.6,10
        1700000900000,1,2,0.5,,10
        1700001800000,1,2,0.5,1.7,10
        """)
    )
    df = load_csv(str(p))
    assert len(df) == 2 and df["close"].iloc[0] == pytest.approx(1.6)


# ---- health command (missing feature) -------------------------------------------------


def test_health_command(tmp_path):
    cfg = AppConfig(db_path=str(tmp_path / "bot.db"))
    cpath = write_cfg(tmp_path, cfg)
    assert run.main(["-c", str(cpath), "health"]) == 1  # no db yet
    ex = FakeExchange(synthetic(600))
    r = Runner(cfg, "paper", exchange=ex, notifier=NullNotifier())
    r.restore()
    r.step()
    assert run.main(["-c", str(cpath), "health"]) == 0
    hb = r.store.get("heartbeat")
    hb["ts"] = "2000-01-01T00:00:00+00:00"
    r.store.put("heartbeat", hb)
    assert run.main(["-c", str(cpath), "health"]) == 1


# ---- backup command ---------------------------------------------------------------------


def test_backup_command(tmp_path):
    cfg = AppConfig(db_path=str(tmp_path / "data" / "bot.db"))
    cpath = write_cfg(tmp_path, cfg)
    out = tmp_path / "bk"
    assert run.main(["-c", str(cpath), "backup", "--dir", str(out)]) == 1  # nothing to back up
    live = Store(db_path_for(cfg, "paper"))
    live.put("position", {"qty": 1})
    live.log_trade(ts="t", side="buy", qty=1.0)
    assert run.main(["-c", str(cpath), "backup", "--dir", str(out)]) == 0
    files = list(out.glob("bot.paper.*.db"))
    assert len(files) == 1
    copy = Store(files[0], read_only=True)
    assert copy.get("position") == {"qty": 1} and len(copy.trades()) == 1


# ---- trailing stop types (percentage / atr / fixed + activation price) ----


def test_trailing_stop_percentage_type():
    rm = RiskManager(
        RiskConfig(
            trailing_stop_pct=1.0,
            trailing_stop_type="percentage",
            cooldown_bars=0,
        )
    )
    pos = Position(
        qty=1.0,
        entry_price=100.0,
        cost_quote=100.0,
        stop=98.0,
        take=None,
        peak=100.0,
        opened_at="2025-01-01",
    )
    # price goes up to 110 -> stop should trail to 110 * 0.99 = 108.9
    rm.update_trailing(pos, 110.0)
    assert pos.stop == pytest.approx(108.9)
    # price dips to 105 -> stop stays at 108.9 (only moves up)
    rm.update_trailing(pos, 105.0)
    assert pos.stop == pytest.approx(108.9)


def test_trailing_stop_atr_type():
    rm = RiskManager(
        RiskConfig(
            trailing_stop_pct=None,
            trailing_stop_type="atr",
            trailing_stop_atr_multiplier=2.0,
            cooldown_bars=0,
        )
    )
    pos = Position(
        qty=1.0,
        entry_price=100.0,
        cost_quote=100.0,
        stop=98.0,
        take=None,
        peak=100.0,
        opened_at="2025-01-01",
    )
    # peak 110, ATR 2.0 -> stop = 110 - 2*2.0 = 106.0
    rm.update_trailing(pos, 110.0, atr_value=2.0)
    assert pos.stop == pytest.approx(106.0)


def test_trailing_stop_fixed_type():
    rm = RiskManager(
        RiskConfig(
            trailing_stop_pct=None,
            trailing_stop_type="fixed",
            trailing_stop_fixed_amount=5.0,
            cooldown_bars=0,
        )
    )
    pos = Position(
        qty=1.0,
        entry_price=100.0,
        cost_quote=100.0,
        stop=98.0,
        take=None,
        peak=100.0,
        opened_at="2025-01-01",
    )
    # peak 110, fixed 5.0 -> stop = 110 - 5 = 105.0
    rm.update_trailing(pos, 110.0)
    assert pos.stop == pytest.approx(105.0)


def test_trailing_stop_activation_price_gates():
    rm = RiskManager(
        RiskConfig(
            trailing_stop_pct=1.0,
            trailing_stop_type="percentage",
            trailing_stop_activation_price=105.0,
            cooldown_bars=0,
        )
    )
    pos = Position(
        qty=1.0,
        entry_price=100.0,
        cost_quote=100.0,
        stop=98.0,
        take=None,
        peak=100.0,
        opened_at="2025-01-01",
    )
    # price 104 < activation 105 -> trailing not activated, stop stays
    rm.update_trailing(pos, 104.0)
    assert pos.stop == pytest.approx(98.0)
    # price 106 >= activation -> trailing activates
    rm.update_trailing(pos, 106.0)
    assert pos.stop == pytest.approx(106.0 * 0.99)


def test_trailing_stop_type_validation():
    with pytest.raises(ValueError, match="trailing_stop_type"):
        RiskConfig(trailing_stop_type="invalid")


# ---- RetryPolicy / error classification helpers ---------------------------


def test_retry_policy_get_delay():
    p = RetryPolicy(max_attempts=3, base_delay=1.0, max_delay=30.0, exponential_base=2.0, jitter=False)
    assert p.get_delay(0) == pytest.approx(1.0)
    assert p.get_delay(1) == pytest.approx(2.0)
    assert p.get_delay(2) == pytest.approx(4.0)
    assert p.get_delay(3) == 0.0  # beyond max_attempts


def test_retry_policy_max_attempts_zero():
    p = RetryPolicy(max_attempts=0)
    assert p.get_delay(0) == 0.0


def test_is_retryable_error_true():
    assert is_retryable_error(ccxt.NetworkError("timeout"))
    assert is_retryable_error(ccxt.RateLimitExceeded("rate limit"))


def test_is_retryable_error_false():
    assert not is_retryable_error(ccxt.AuthenticationError("bad key"))
    assert not is_retryable_error(ccxt.InsufficientFunds("no balance"))


def test_is_fatal_error_true():
    assert is_fatal_error(ccxt.AuthenticationError("bad key"))
    assert is_fatal_error(ccxt.InsufficientFunds("no balance"))


def test_is_fatal_error_false():
    assert not is_fatal_error(ccxt.NetworkError("timeout"))


def test_should_retry_transient_max_attempts():
    # Transient errors: max_attempts=3, so attempts 0,1,2 retry; attempt 3 does not.
    assert should_retry(ccxt.NetworkError("timeout"), 0)[0] is True
    assert should_retry(ccxt.NetworkError("timeout"), 1)[0] is True
    assert should_retry(ccxt.NetworkError("timeout"), 2)[0] is True
    assert should_retry(ccxt.NetworkError("timeout"), 3)[0] is False


# ---- live entries must not depend on exchange-side orders the engine cannot manage ----


class CcxtSignatureExchange(FakeExchange):
    """FakeExchange plus ccxt's generic order entry points, with ccxt's real signatures.

    Records every generic call so a test can assert that the engine never leaves
    exchange-side orders behind that it does not track.
    """

    def __init__(self, df):
        super().__init__(df)
        self.generic_calls: list[tuple] = []

    def create_order(self, symbol, type, side, amount, price=None, params=None):
        self.generic_calls.append(("create_order", symbol, type, side, amount, price, dict(params or {})))
        return {"id": f"g{len(self.generic_calls)}", "status": "open", "clientOrderId": (params or {}).get("x")}

    def cancel_order(self, id, symbol=None, params=None):
        self.generic_calls.append(("cancel_order", id, symbol, dict(params or {})))
        return {"id": id, "status": "canceled"}


def test_live_entry_books_the_buy_and_leaves_no_unmanaged_orders():
    # Regression: 889271e called ex.create_order(**{"quantity": ...}) after every market
    # buy, which ccxt rejects with TypeError -> the buy was never logged and the loop
    # reported an "unexpected error" on every entry.
    ex = CcxtSignatureExchange(synthetic(600))
    e = live_engine(ex)
    e.on_signal("2025-01-01 00:00", BUY, ex.fetch_ticker("BTC/USDT")["last"])
    assert e.position is not None
    assert [t["side"] for t in e.store.trades()] == ["buy"]
    assert any(m.startswith("[live-test] BUY") for m in e.notifier.msgs)
    assert ex.generic_calls == [], "no exchange-side orders that would lock the position's coins"


POSITION_STATE = {
    "qty": 0.01,
    "entry_price": 100.0,
    "cost_quote": 1.0,
    "stop": 98.0,
    "take": None,
    "peak": 100.0,
    "opened_at": "2025-01-01 00:00",
    "pending_order_id": None,
}


def test_position_state_written_by_889271e_still_loads():
    store = Store()
    store.put("position", {**POSITION_STATE, "stop_order_id": None, "take_order_id": None})
    e = Engine("BTC/USDT", PaperBroker(), RiskManager(RiskConfig()), store, RecordingNotifier(), mode="t")
    e.load()
    assert e.position is not None and e.position.stop == pytest.approx(98.0)
    assert e.risk.state.halted_reason is None


def test_position_state_with_unmanaged_order_reference_halts_entries():
    # A stored reference to an exchange-side order this version does not manage means
    # coins may be locked by that order: fail closed and ask a human to reconcile.
    store = Store()
    store.put("position", {**POSITION_STATE, "stop_order_id": "123456"})
    e = Engine("BTC/USDT", PaperBroker(), RiskManager(RiskConfig()), store, RecordingNotifier(), mode="t")
    e.load()
    assert e.position is not None, "the position (and its bot-side stop) must stay managed"
    assert "stop_order_id" in (e.risk.state.halted_reason or "")
    assert any("HALTED" in m for m in e.notifier.msgs)
    assert store.get("risk")["halted_reason"], "the halt must be persisted"


def test_restore_time_halt_is_persisted_immediately():
    # Regression: Engine._halt() saved without marking state dirty, so a halt raised
    # outside on_signal (e.g. during restore) was only written at the next new bar and
    # was lost if the process died before that.
    ex = FakeExchange(synthetic(600))
    ex.base = 0.5  # coins in the wallet with no tracked position
    store = Store()
    r = Runner(AppConfig(), "live", exchange=ex, broker=fast_broker(ex), store=store, notifier=RecordingNotifier())
    r.restore()
    assert "untracked" in (r.engine.risk.state.halted_reason or "")
    assert "untracked" in (store.get("risk") or {}).get("halted_reason", "")


# ---- ATR trailing stop -------------------------------------------------------------------


def atr_risk(**overrides):
    params = {
        "take_profit_pct": None,
        "trailing_stop_type": "atr",
        "trailing_stop_atr_multiplier": 1.5,
        "trailing_stop_atr_period": 14,
        "cooldown_bars": 0,
    }
    params.update(overrides)
    return RiskConfig(**params)


def test_atr_trailing_stop_trails_in_backtest():
    # Regression: Engine.on_price never passed an ATR value to update_trailing, so
    # trailing_stop_type: atr was accepted by the config but the stop never moved.
    from bot.backtest import run_backtest
    from bot.strategies import EmaCross

    res = run_backtest(synthetic(3000), EmaCross(), atr_risk())
    assert res.stats["exit_reasons"].get("trailing_stop", 0) > 0


def test_atr_for_bar_i_uses_only_earlier_bars():
    from bot.backtest import trailing_atr
    from bot.indicators import atr

    df = synthetic(400)
    values = trailing_atr(df, atr_risk())
    assert values is not None and np.isnan(values[0])
    for i in (30, 150, 399):
        prefix = df.iloc[:i]  # bars strictly before bar i
        assert values[i] == pytest.approx(atr(prefix["high"], prefix["low"], prefix["close"], 14).iloc[-1])
    assert trailing_atr(df, RiskConfig()) is None, "no ATR work unless the trailing stop needs it"


def test_runner_feeds_the_last_closed_bar_atr_to_the_engine():
    from bot.indicators import atr

    ex = FakeExchange(synthetic(600))
    cfg = AppConfig(risk=atr_risk())
    r = Runner(cfg, "paper", exchange=ex, store=Store(), notifier=NullNotifier())
    seen: list = []
    original = r.engine.on_price

    def spy(ts, low, high, open_=None, atr=None):
        seen.append(atr)
        return original(ts, low, high, open_=open_, atr=atr)

    r.engine.on_price = spy
    r.restore()
    r.step()
    closed = r._candle_df
    assert closed is not None and len(closed) >= 3 * 14
    expected = atr(closed["high"], closed["low"], closed["close"], 14).iloc[-1]
    assert seen and seen[-1] == pytest.approx(expected)
