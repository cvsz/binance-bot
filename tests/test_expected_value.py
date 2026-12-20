"""Deterministic tests for the expected-value execution research gate."""

from __future__ import annotations

import math

import pytest

from bot.expected_value import ExpectedValueInputs, evaluate_expected_value


def _inputs(**overrides: float) -> ExpectedValueInputs:
    values = {
        "requested_quote": 1_000.0,
        "gross_edge_bps": 80.0,
        "fee_bps": 20.0,
        "spread_bps": 10.0,
        "slippage_bps": 10.0,
        "market_impact_bps": 5.0,
        "latency_adverse_bps": 5.0,
    }
    values.update(overrides)
    return ExpectedValueInputs(**values)


def test_expected_value_nets_all_round_trip_costs():
    result = evaluate_expected_value(_inputs())
    assert result.round_trip_cost_bps == 50.0
    assert result.net_edge_when_filled_bps == 30.0
    assert result.expected_net_bps == pytest.approx(30.0)
    assert result.expected_net_quote == pytest.approx(3.0)
    assert result.allowed is True


def test_fill_probability_and_partial_fill_scale_expected_value():
    result = evaluate_expected_value(
        _inputs(fill_probability=0.5, expected_fill_fraction=0.4)
    )
    assert result.expected_fill_quote == pytest.approx(200.0)
    assert result.expected_net_quote == pytest.approx(0.6)
    assert result.expected_net_bps == pytest.approx(6.0)


def test_executable_liquidity_caps_partial_fill():
    result = evaluate_expected_value(
        _inputs(expected_fill_fraction=1.0, executable_liquidity_quote=250.0)
    )
    assert result.effective_fill_fraction == pytest.approx(0.25)
    assert result.expected_fill_quote == pytest.approx(250.0)
    assert result.expected_net_quote == pytest.approx(0.75)


def test_non_positive_net_edge_is_rejected_after_costs():
    result = evaluate_expected_value(_inputs(gross_edge_bps=49.0))
    assert result.allowed is False
    assert result.reason == "non_positive_net_edge_when_filled"


def test_cancellation_cost_and_minimum_edge_are_in_expected_value():
    result = evaluate_expected_value(
        _inputs(cancellation_cost_quote=1.0, minimum_net_bps=25.0)
    )
    assert result.expected_net_quote == pytest.approx(2.0)
    assert result.expected_net_bps == pytest.approx(20.0)
    assert result.allowed is False
    assert result.reason == "expected_net_edge_below_threshold"


def test_zero_fill_is_rejected_even_with_positive_gross_edge():
    result = evaluate_expected_value(_inputs(fill_probability=0.0))
    assert result.allowed is False
    assert result.expected_net_quote == 0.0
    assert result.reason == "no_expected_fill"


@pytest.mark.parametrize(
    "overrides",
    [
        {"requested_quote": 0.0},
        {"requested_quote": -1.0},
        {"fee_bps": -0.1},
        {"spread_bps": -0.1},
        {"slippage_bps": -0.1},
        {"market_impact_bps": -0.1},
        {"latency_adverse_bps": -0.1},
        {"fill_probability": 1.01},
        {"expected_fill_fraction": -0.01},
        {"executable_liquidity_quote": -1.0},
        {"cancellation_cost_quote": -0.01},
        {"minimum_net_bps": -0.01},
        {"gross_edge_bps": math.nan},
        {"latency_adverse_bps": math.inf},
    ],
)
def test_invalid_inputs_fail_closed(overrides):
    with pytest.raises(ValueError):
        evaluate_expected_value(_inputs(**overrides))
