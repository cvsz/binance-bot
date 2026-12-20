"""Deterministic order-book execution simulator for offline paper research.

This simulator is intentionally separate from PaperBroker until its lifecycle,
persistence and recovery contracts have been independently reviewed.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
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
    orders from reusing the same displayed depth. Idempotency is in-memory
    only; durable order journaling/recovery is intentionally not claimed.
    """

    def __init__(
        self,
        *,
        fee_bps: float = 10.0,
        max_participation_rate: float = 1.0,
        max_market_data_age_ms: int = 3_000,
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

    def execute(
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
        return result
