"""Conservative expected-value gate for execution research.

This module is deliberately not wired into order submission. It evaluates a
caller-supplied gross edge against round-trip execution costs and expected
fill quality. RiskManager remains the only authority for position/risk gates.
"""

from __future__ import annotations

from dataclasses import dataclass
import math


@dataclass(frozen=True, slots=True)
class ExpectedValueInputs:
    """Inputs are expressed per requested quote notional.

    All cost fields are round-trip basis points per filled notional. The gross
    edge must come from an independently validated fair-value model; this
    module does not estimate fair value or calibrate a prediction model.
    """

    requested_quote: float
    gross_edge_bps: float
    fee_bps: float
    spread_bps: float
    slippage_bps: float
    market_impact_bps: float
    latency_adverse_bps: float
    fill_probability: float = 1.0
    expected_fill_fraction: float = 1.0
    executable_liquidity_quote: float | None = None
    cancellation_cost_quote: float = 0.0
    minimum_net_bps: float = 0.0


@dataclass(frozen=True, slots=True)
class ExpectedValueResult:
    """Expected execution value; positive values do not imply a safe order."""

    allowed: bool
    expected_net_quote: float
    expected_net_bps: float
    expected_fill_quote: float
    effective_fill_fraction: float
    round_trip_cost_bps: float
    net_edge_when_filled_bps: float
    reason: str


def _finite(name: str, value: float) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def evaluate_expected_value(inputs: ExpectedValueInputs) -> ExpectedValueResult:
    """Evaluate expected net value after costs, fill probability and liquidity.

    Expected PnL is calculated against the full requested quote notional:
      p(fill) * effective_fill_fraction * (gross_edge - round_trip_cost)
      minus unconditional cancellation cost.

    Liquidity caps the expected fill fraction. A result is allowed only when
    expected net bps is strictly greater than minimum_net_bps. This is a
    research/decision-support primitive, not an execution or risk bypass.
    """

    requested = _finite("requested_quote", inputs.requested_quote)
    if requested <= 0:
        raise ValueError("requested_quote must be greater than zero")

    gross = _finite("gross_edge_bps", inputs.gross_edge_bps)
    costs = {
        "fee_bps": inputs.fee_bps,
        "spread_bps": inputs.spread_bps,
        "slippage_bps": inputs.slippage_bps,
        "market_impact_bps": inputs.market_impact_bps,
        "latency_adverse_bps": inputs.latency_adverse_bps,
    }
    total_cost = 0.0
    for name, raw in costs.items():
        value = _finite(name, raw)
        if value < 0:
            raise ValueError(f"{name} must be non-negative")
        total_cost += value

    probability = _finite("fill_probability", inputs.fill_probability)
    fraction = _finite("expected_fill_fraction", inputs.expected_fill_fraction)
    if not 0.0 <= probability <= 1.0:
        raise ValueError("fill_probability must be in [0, 1]")
    if not 0.0 <= fraction <= 1.0:
        raise ValueError("expected_fill_fraction must be in [0, 1]")

    if inputs.executable_liquidity_quote is not None:
        liquidity = _finite("executable_liquidity_quote", inputs.executable_liquidity_quote)
        if liquidity < 0:
            raise ValueError("executable_liquidity_quote must be non-negative")
        fraction = min(fraction, liquidity / requested)

    cancellation = _finite("cancellation_cost_quote", inputs.cancellation_cost_quote)
    if cancellation < 0:
        raise ValueError("cancellation_cost_quote must be non-negative")
    minimum = _finite("minimum_net_bps", inputs.minimum_net_bps)
    if minimum < 0:
        raise ValueError("minimum_net_bps must be non-negative")

    filled_quote = requested * probability * fraction
    net_edge_when_filled = gross - total_cost
    expected_net_quote = filled_quote * net_edge_when_filled / 10_000.0 - cancellation
    expected_net_bps = expected_net_quote / requested * 10_000.0
    allowed = expected_net_bps > minimum

    if probability == 0 or fraction == 0:
        reason = "no_expected_fill"
    elif net_edge_when_filled <= 0:
        reason = "non_positive_net_edge_when_filled"
    elif not allowed:
        reason = "expected_net_edge_below_threshold"
    else:
        reason = "positive_expected_net_edge"

    return ExpectedValueResult(
        allowed=allowed,
        expected_net_quote=expected_net_quote,
        expected_net_bps=expected_net_bps,
        expected_fill_quote=filled_quote,
        effective_fill_fraction=fraction,
        round_trip_cost_bps=total_cost,
        net_edge_when_filled_bps=net_edge_when_filled,
        reason=reason,
    )
