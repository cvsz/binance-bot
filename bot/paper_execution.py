"""Deterministic order-book execution simulator for offline paper research.

This simulator is intentionally separate from PaperBroker until its lifecycle,
persistence and recovery contracts have been independently reviewed.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
import sqlite3
import threading
from typing import Literal


Side = Literal["buy", "sell"]
Status = Literal["pending", "filled", "partially_filled", "cancelled", "rejected"]


def _positive_finite(name: str, value: float) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{name} must be finite and greater than zero")
    return number


@dataclass(frozen=True, slots=True)
class BookLevel:
    price: float
    quantity: float

    def __post_init__(self) -> None:
        _positive_finite("price", self.price)
        _positive_finite("quantity", self.quantity)


@dataclass(frozen=True, slots=True)
class MarketSnapshot:
    timestamp_ms: int
    bids: tuple[BookLevel, ...]
    asks: tuple[BookLevel, ...]

    def __post_init__(self) -> None:
        if self.timestamp_ms < 0:
            raise ValueError("snapshot timestamp_ms must be non-negative")
        if not self.bids or not self.asks:
            raise ValueError("both bid and ask books must be non-empty")
        if any(self.bids[i].price < self.bids[i + 1].price for i in range(len(self.bids) - 1)):
            raise ValueError("bids must be sorted by descending price")
        if any(self.asks[i].price > self.asks[i + 1].price for i in range(len(self.asks) - 1)):
            raise ValueError("asks must be sorted by ascending price")


@dataclass(frozen=True, slots=True)
class OrderRequest:
    client_order_id: str
    side: Side
    quantity: float
    submitted_at_ms: int
    market_data_timestamp_ms: int
    latency_ms: int = 0
    expires_at_ms: int | None = None
    allow_partial: bool = True

    def __post_init__(self) -> None:
        if not self.client_order_id.strip():
            raise ValueError("client_order_id must not be empty")
        if self.side not in ("buy", "sell"):
            raise ValueError("side must be 'buy' or 'sell'")
        _positive_finite("quantity", self.quantity)
        if self.submitted_at_ms < 0 or self.market_data_timestamp_ms < 0:
            raise ValueError("timestamps must be non-negative")
        if self.market_data_timestamp_ms > self.submitted_at_ms:
            raise ValueError("market data timestamp cannot be after order submission")
        if self.latency_ms < 0:
            raise ValueError("latency_ms must be non-negative")
        if self.expires_at_ms is not None and self.expires_at_ms < self.submitted_at_ms:
            raise ValueError("expires_at_ms cannot be before submission")


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    client_order_id: str
    status: Status
    filled_quantity: float
    remaining_quantity: float
    average_price: float | None
    gross_quote: float
    fee_quote: float
    net_quote: float
    execution_timestamp_ms: int | None
    reason: str


class PaperExecutionSimulator:
    """Replay marketable orders against timestamped books with deterministic fills.

    Liquidity is consumed within this simulator instance to prevent multiple
    orders from reusing the same displayed depth. When db_path is provided,
    request/result/depth state is committed atomically to a versioned SQLite
    ledger so terminal results and pending requests survive process restart.
    """

    def __init__(
        self,
        *,
        fee_bps: float = 10.0,
        max_participation_rate: float = 1.0,
        max_market_data_age_ms: int = 3_000,
        db_path: str | Path | None = None,
    ) -> None:
        fee = float(fee_bps)
        participation = float(max_participation_rate)
        if not math.isfinite(fee) or fee < 0:
            raise ValueError("fee_bps must be finite and non-negative")
        if not math.isfinite(participation) or not 0 < participation <= 1:
            raise ValueError("max_participation_rate must be in (0, 1]")
        if max_market_data_age_ms < 0:
            raise ValueError("max_market_data_age_ms must be non-negative")
        self.fee_bps = fee
        self.max_participation_rate = participation
        self.max_market_data_age_ms = max_market_data_age_ms
        self._requests: dict[str, OrderRequest] = {}
        self._results: dict[str, ExecutionResult] = {}
        self._consumed: dict[tuple[int, Side, int, float, float], float] = {}
        self._lock = threading.RLock()
        self._db: sqlite3.Connection | None = None
        if db_path is not None:
            self._open_ledger(db_path)


    def _open_ledger(self, db_path: str | Path) -> None:
        path = str(db_path)
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path, timeout=30.0, isolation_level=None, check_same_thread=False)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA foreign_keys=ON")
            version = int(db.execute("PRAGMA user_version").fetchone()[0])
            if version > 1:
                raise RuntimeError(f"paper execution ledger schema {version} is newer than supported schema 1")
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS simulator_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS simulator_orders ("
                "client_order_id TEXT PRIMARY KEY, request_json TEXT NOT NULL, "
                "result_json TEXT NOT NULL, status TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS simulator_depth ("
                "snapshot_ts INTEGER NOT NULL, side TEXT NOT NULL, level_index INTEGER NOT NULL, "
                "price REAL NOT NULL, quantity REAL NOT NULL, consumed REAL NOT NULL, "
                "PRIMARY KEY(snapshot_ts, side, level_index, price, quantity))"
            )
            db.execute("PRAGMA user_version=1")
            db.commit()
            self._db = db
            self._load_ledger()
        except Exception:
            if db.in_transaction:
                db.rollback()
            db.close()
            self._db = None
            raise

    def _config_json(self) -> str:
        return json.dumps(
            {
                "fee_bps": self.fee_bps,
                "max_participation_rate": self.max_participation_rate,
                "max_market_data_age_ms": self.max_market_data_age_ms,
            },
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )

    def _load_ledger(self) -> None:
        if self._db is None:
            return
        try:
            row = self._db.execute("SELECT value FROM simulator_meta WHERE key='config'").fetchone()
            config = self._config_json()
            if row is not None and row[0] != config:
                raise RuntimeError("paper execution ledger configuration does not match this simulator")
            if row is None:
                self._db.execute("INSERT INTO simulator_meta(key, value) VALUES('config', ?)", (config,))
            for order_id, request_json, result_json in self._db.execute(
                "SELECT client_order_id, request_json, result_json FROM simulator_orders"
            ):
                request = OrderRequest(**json.loads(request_json))
                result = ExecutionResult(**json.loads(result_json))
                if request.client_order_id != order_id or result.client_order_id != order_id:
                    raise ValueError("order ledger key mismatch")
                self._requests[order_id] = request
                self._results[order_id] = result
            for ts, side, index, price, quantity, consumed in self._db.execute(
                "SELECT snapshot_ts, side, level_index, price, quantity, consumed FROM simulator_depth"
            ):
                if side not in ("buy", "sell"):
                    raise ValueError("invalid side in depth ledger")
                self._consumed[(int(ts), side, int(index), float(price), float(quantity))] = float(consumed)
        except Exception as exc:
            raise RuntimeError("paper execution ledger is corrupt or incompatible") from exc

    def _persist_ledger(self, order_id: str) -> None:
        if self._db is None:
            return
        request = self._requests[order_id]
        result = self._results[order_id]
        request_json = json.dumps(asdict(request), sort_keys=True, separators=(",", ":"), allow_nan=False)
        result_json = json.dumps(asdict(result), sort_keys=True, separators=(",", ":"), allow_nan=False)
        db = self._db
        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute(
                "INSERT INTO simulator_orders(client_order_id, request_json, result_json, status) "
                "VALUES(?, ?, ?, ?) ON CONFLICT(client_order_id) DO UPDATE SET "
                "request_json=excluded.request_json, result_json=excluded.result_json, status=excluded.status",
                (order_id, request_json, result_json, result.status),
            )
            db.execute("DELETE FROM simulator_depth")
            db.executemany(
                "INSERT INTO simulator_depth(snapshot_ts, side, level_index, price, quantity, consumed) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                [
                    (ts, side, index, price, quantity, consumed)
                    for (ts, side, index, price, quantity), consumed in self._consumed.items()
                ],
            )
            db.commit()
        except Exception:
            db.rollback()
            raise

    def close(self) -> None:
        """Close the optional SQLite ledger after all calls have completed."""
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    def execute(
        self,
        request: OrderRequest,
        snapshots: tuple[MarketSnapshot, ...] | list[MarketSnapshot],
        *,
        now_ms: int,
    ) -> ExecutionResult:
        """Serialize execution and roll back in-memory state if ledger commit fails."""
        with self._lock:
            requests_before = self._requests.copy()
            results_before = self._results.copy()
            consumed_before = self._consumed.copy()
            try:
                return self._execute_unlocked(request, snapshots, now_ms=now_ms)
            except Exception:
                self._requests = requests_before
                self._results = results_before
                self._consumed = consumed_before
                raise

    def _execute_unlocked(
        self,
        request: OrderRequest,
        snapshots: tuple[MarketSnapshot, ...] | list[MarketSnapshot],
        *,
        now_ms: int,
    ) -> ExecutionResult:
        """Advance one request using snapshots available by now_ms.

        A pending request may be called again with later snapshots. Terminal
        results are idempotently returned; reusing an ID for a different
        request raises ValueError.
        """
        if now_ms < request.submitted_at_ms:
            raise ValueError("now_ms cannot be before order submission")
        previous = self._requests.get(request.client_order_id)
        if previous is not None and previous != request:
            raise ValueError("client_order_id was already used for a different request")
        self._requests[request.client_order_id] = request

        cached = self._results.get(request.client_order_id)
        if cached is not None and cached.status != "pending":
            return cached

        if request.submitted_at_ms - request.market_data_timestamp_ms > self.max_market_data_age_ms:
            return self._store(
                ExecutionResult(
                    request.client_order_id,
                    "rejected",
                    0.0,
                    request.quantity,
                    None,
                    0.0,
                    0.0,
                    0.0,
                    None,
                    "stale_market_data",
                )
            )

        ordered = tuple(snapshots)
        if any(ordered[i].timestamp_ms >= ordered[i + 1].timestamp_ms for i in range(len(ordered) - 1)):
            raise ValueError("market snapshots must be strictly increasing by timestamp")

        eligible_at = request.submitted_at_ms + request.latency_ms
        eligible = [
            snapshot
            for snapshot in ordered
            if eligible_at <= snapshot.timestamp_ms <= now_ms
            and (request.expires_at_ms is None or snapshot.timestamp_ms <= request.expires_at_ms)
        ]
        if not eligible:
            if request.expires_at_ms is not None and now_ms >= request.expires_at_ms:
                status: Status = "cancelled"
                reason = "expired_before_execution"
            else:
                status = "pending"
                reason = "waiting_for_latency_or_market_snapshot"
            return self._store(
                ExecutionResult(
                    request.client_order_id,
                    status,
                    0.0,
                    request.quantity,
                    None,
                    0.0,
                    0.0,
                    0.0,
                    None,
                    reason,
                )
            )

        snapshot = eligible[0]
        levels = snapshot.asks if request.side == "buy" else snapshot.bids
        remaining = request.quantity
        fills: list[tuple[int, float, float]] = []
        for index, level in enumerate(levels):
            key = (snapshot.timestamp_ms, request.side, index, level.price, level.quantity)
            capacity = level.quantity * self.max_participation_rate
            available = max(0.0, capacity - self._consumed.get(key, 0.0))
            take = min(remaining, available)
            if take > 0:
                fills.append((index, take, level.price))
                remaining -= take
            if remaining <= 1e-12:
                break

        filled = request.quantity - remaining
        if filled <= 1e-12 or (remaining > 1e-12 and not request.allow_partial):
            reason = "insufficient_executable_liquidity"
            return self._store(
                ExecutionResult(
                    request.client_order_id,
                    "rejected",
                    0.0,
                    request.quantity,
                    None,
                    0.0,
                    0.0,
                    0.0,
                    snapshot.timestamp_ms,
                    reason,
                )
            )

        gross_quote = sum(quantity * price for _index, quantity, price in fills)
        fee_quote = gross_quote * self.fee_bps / 10_000.0
        average_price = gross_quote / filled
        net_quote = gross_quote + fee_quote if request.side == "buy" else gross_quote - fee_quote
        for index, quantity, _price in fills:
            level = levels[index]
            key = (snapshot.timestamp_ms, request.side, index, level.price, level.quantity)
            self._consumed[key] = self._consumed.get(key, 0.0) + quantity

        status = "filled" if remaining <= 1e-12 else "partially_filled"
        reason = "filled" if status == "filled" else "partial_fill_remaining_cancelled"
        return self._store(
            ExecutionResult(
                request.client_order_id,
                status,
                filled,
                max(0.0, remaining),
                average_price,
                gross_quote,
                fee_quote,
                net_quote,
                snapshot.timestamp_ms,
                reason,
            )
        )

    def _store(self, result: ExecutionResult) -> ExecutionResult:
        self._results[result.client_order_id] = result
        self._persist_ledger(result.client_order_id)
        return result
