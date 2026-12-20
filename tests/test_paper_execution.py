"""Offline deterministic tests for order-book paper execution simulation."""

from __future__ import annotations

import sqlite3

import pytest

from bot.paper_execution import (
    BookLevel,
    MarketSnapshot,
    OrderRequest,
    PaperExecutionSimulator,
    Side,
)


def _book(ts: int, *, bid: float = 99.0, ask: float = 101.0, qty: float = 5.0):
    return MarketSnapshot(
        timestamp_ms=ts,
        bids=(BookLevel(bid, qty),),
        asks=(BookLevel(ask, qty),),
    )


def _order(
    order_id: str = "order-1",
    *,
    side: Side = "buy",
    quantity: float = 3.0,
    submitted_at_ms: int = 1_000,
    market_data_timestamp_ms: int = 1_000,
    latency_ms: int = 0,
    expires_at_ms: int | None = None,
    allow_partial: bool = True,
) -> OrderRequest:
    return OrderRequest(
        client_order_id=order_id,
        side=side,
        quantity=quantity,
        submitted_at_ms=submitted_at_ms,
        market_data_timestamp_ms=market_data_timestamp_ms,
        latency_ms=latency_ms,
        expires_at_ms=expires_at_ms,
        allow_partial=allow_partial,
    )


def test_buy_walks_ask_book_and_includes_fee():
    snapshot = MarketSnapshot(
        timestamp_ms=1_000,
        bids=(BookLevel(99.0, 10.0),),
        asks=(BookLevel(100.0, 1.0), BookLevel(101.0, 2.0)),
    )
    result = PaperExecutionSimulator(fee_bps=10).execute(_order(quantity=3.0), [snapshot], now_ms=1_000)
    assert result.status == "filled"
    assert result.filled_quantity == pytest.approx(3.0)
    assert result.gross_quote == pytest.approx(302.0)
    assert result.average_price == pytest.approx(302.0 / 3.0)
    assert result.fee_quote == pytest.approx(0.302)
    assert result.net_quote == pytest.approx(302.302)


def test_sell_walks_bid_book_and_deducts_fee():
    result = PaperExecutionSimulator(fee_bps=10).execute(
        _order(side="sell", quantity=2.0), [_book(1_000)], now_ms=1_000
    )
    assert result.status == "filled"
    assert result.gross_quote == pytest.approx(198.0)
    assert result.fee_quote == pytest.approx(0.198)
    assert result.net_quote == pytest.approx(197.802)


def test_partial_fill_and_participation_cap():
    sim = PaperExecutionSimulator(max_participation_rate=0.5)
    result = sim.execute(_order(quantity=4.0), [_book(1_000, qty=5.0)], now_ms=1_000)
    assert result.status == "partially_filled"
    assert result.filled_quantity == pytest.approx(2.5)
    assert result.remaining_quantity == pytest.approx(1.5)


def test_non_partial_order_rejects_without_consuming_depth():
    sim = PaperExecutionSimulator()
    rejected = sim.execute(_order(quantity=6.0, allow_partial=False), [_book(1_000)], now_ms=1_000)
    assert rejected.status == "rejected"
    accepted = sim.execute(_order("order-2", quantity=5.0), [_book(1_000)], now_ms=1_000)
    assert accepted.status == "filled"


def test_latency_uses_first_snapshot_after_arrival_time():
    sim = PaperExecutionSimulator()
    result = sim.execute(
        _order(quantity=1.0, latency_ms=100),
        [_book(1_050, ask=100.0), _book(1_100, ask=102.0)],
        now_ms=1_100,
    )
    assert result.status == "filled"
    assert result.execution_timestamp_ms == 1_100
    assert result.average_price == pytest.approx(102.0)


def test_stale_decision_data_is_rejected():
    sim = PaperExecutionSimulator(max_market_data_age_ms=100)
    result = sim.execute(
        _order(market_data_timestamp_ms=800),
        [_book(1_000)],
        now_ms=1_000,
    )
    assert result.status == "rejected"
    assert result.reason == "stale_market_data"


def test_order_expires_without_eligible_snapshot():
    sim = PaperExecutionSimulator()
    result = sim.execute(
        _order(latency_ms=500, expires_at_ms=1_200),
        [_book(1_100)],
        now_ms=1_200,
    )
    assert result.status == "cancelled"
    assert result.reason == "expired_before_execution"


def test_pending_order_can_advance_and_terminal_result_is_idempotent():
    sim = PaperExecutionSimulator()
    order = _order(quantity=2.0, latency_ms=200)
    pending = sim.execute(order, [_book(1_100)], now_ms=1_100)
    assert pending.status == "pending"

    filled = sim.execute(order, [_book(1_200)], now_ms=1_200)
    assert filled.status == "filled"
    repeated = sim.execute(order, [_book(1_200)], now_ms=1_200)
    assert repeated == filled


def test_client_order_id_cannot_be_reused_for_different_request():
    sim = PaperExecutionSimulator()
    sim.execute(_order(quantity=1.0, latency_ms=500), [], now_ms=1_000)
    with pytest.raises(ValueError, match="different request"):
        sim.execute(_order(quantity=2.0, latency_ms=500), [], now_ms=1_000)


def test_market_depth_cannot_be_reused_by_multiple_orders():
    sim = PaperExecutionSimulator()
    snapshot = _book(1_000, qty=5.0)
    first = sim.execute(_order("first", quantity=3.0), [snapshot], now_ms=1_000)
    second = sim.execute(_order("second", quantity=3.0), [snapshot], now_ms=1_000)
    assert first.filled_quantity == pytest.approx(3.0)
    assert second.filled_quantity == pytest.approx(2.0)
    assert second.status == "partially_filled"


def test_market_snapshot_requires_sorted_books():
    with pytest.raises(ValueError, match="asks must be sorted"):
        MarketSnapshot(
            timestamp_ms=1_000,
            bids=(BookLevel(99.0, 1.0),),
            asks=(BookLevel(102.0, 1.0), BookLevel(101.0, 1.0)),
        )


def test_consumption_tracks_actual_level_after_an_exhausted_level():
    sim = PaperExecutionSimulator()
    snapshot = MarketSnapshot(
        timestamp_ms=1_000,
        bids=(BookLevel(99.0, 5.0),),
        asks=(BookLevel(100.0, 1.0), BookLevel(101.0, 1.0)),
    )
    first = sim.execute(_order("first", quantity=1.0), [snapshot], now_ms=1_000)
    second = sim.execute(_order("second", quantity=1.0), [snapshot], now_ms=1_000)
    third = sim.execute(_order("third", quantity=1.0), [snapshot], now_ms=1_000)
    assert first.average_price == pytest.approx(100.0)
    assert second.average_price == pytest.approx(101.0)
    assert third.status == "rejected"


def test_sqlite_ledger_restores_terminal_result_and_consumed_depth(tmp_path):
    db_path = tmp_path / "paper-ledger.db"
    snapshot = _book(1_000, qty=5.0)
    request = _order("persisted-order", quantity=3.0)

    first_sim = PaperExecutionSimulator(db_path=db_path)
    first = first_sim.execute(request, [snapshot], now_ms=1_000)
    first_sim.close()
    assert first.status == "filled"

    restarted = PaperExecutionSimulator(db_path=db_path)
    repeated = restarted.execute(request, [snapshot], now_ms=1_000)
    assert repeated == first
    second = restarted.execute(_order("after-restart", quantity=3.0), [snapshot], now_ms=1_000)
    assert second.status == "partially_filled"
    assert second.filled_quantity == pytest.approx(2.0)
    restarted.close()


def test_sqlite_ledger_restores_pending_request_for_later_execution(tmp_path):
    db_path = tmp_path / "pending-ledger.db"
    request = _order("pending-persisted", quantity=2.0, latency_ms=200)
    first_sim = PaperExecutionSimulator(db_path=db_path)
    pending = first_sim.execute(request, [_book(1_100)], now_ms=1_100)
    first_sim.close()
    assert pending.status == "pending"

    restarted = PaperExecutionSimulator(db_path=db_path)
    filled = restarted.execute(request, [_book(1_200)], now_ms=1_200)
    assert filled.status == "filled"
    restarted.close()


def test_sqlite_ledger_rejects_configuration_mismatch(tmp_path):
    db_path = tmp_path / "config-ledger.db"
    simulator = PaperExecutionSimulator(db_path=db_path, fee_bps=10)
    simulator.close()
    with pytest.raises(RuntimeError, match="corrupt or incompatible"):
        PaperExecutionSimulator(db_path=db_path, fee_bps=20)


def test_sqlite_ledger_rejects_future_schema_version(tmp_path):
    db_path = tmp_path / "future-ledger.db"
    connection = sqlite3.connect(db_path)
    connection.execute("PRAGMA user_version=99")
    connection.close()
    with pytest.raises(RuntimeError, match="newer than supported"):
        PaperExecutionSimulator(db_path=db_path)


def test_sqlite_ledger_failure_rolls_back_order_and_depth_atomically(tmp_path):
    db_path = tmp_path / "atomic-ledger.db"
    setup = PaperExecutionSimulator(db_path=db_path)
    setup.close()
    connection = sqlite3.connect(db_path)
    connection.execute(
        "CREATE TRIGGER reject_simulator_order BEFORE INSERT ON simulator_orders "
        "BEGIN SELECT RAISE(ABORT, 'injected ledger failure'); END"
    )
    connection.commit()
    connection.close()

    simulator = PaperExecutionSimulator(db_path=db_path)
    request = _order("atomic-order", quantity=2.0)
    with pytest.raises(sqlite3.IntegrityError, match="injected ledger failure"):
        simulator.execute(request, [_book(1_000)], now_ms=1_000)
    simulator.close()

    connection = sqlite3.connect(db_path)
    assert connection.execute("SELECT COUNT(*) FROM simulator_orders").fetchone()[0] == 0
    assert connection.execute("SELECT COUNT(*) FROM simulator_depth").fetchone()[0] == 0
    connection.execute("DROP TRIGGER reject_simulator_order")
    connection.commit()
    connection.close()

    retry = PaperExecutionSimulator(db_path=db_path)
    result = retry.execute(request, [_book(1_000)], now_ms=1_000)
    assert result.status == "filled"
    retry.close()
