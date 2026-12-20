# Expected Value and Execution-Cost Gate

## Scope

This is an offline decision-support primitive for Binance Spot research. It is not wired into Engine, Broker, or order submission and cannot bypass RiskManager. It does not estimate fair value, predict prices, or claim that an input edge is calibrated. The caller must supply a gross expected edge from a separately validated, out-of-sample fair-value model.

## Inputs and units

All costs are **round-trip basis points per filled quote notional**:

- `fee_bps`: entry plus exit fees, including the actual fee tier assumptions.
- `spread_bps`: total spread-crossing cost for entry and exit.
- `slippage_bps`: expected adverse execution slippage.
- `market_impact_bps`: liquidity/depth-dependent market impact.
- `latency_adverse_bps`: adverse price movement during data/order latency.
- `fill_probability`: probability that any intended quantity fills.
- `expected_fill_fraction`: expected fraction of requested quote notional filled.
- `executable_liquidity_quote`: optional depth cap; it limits the fill fraction.
- `cancellation_cost_quote`: unconditional cost per attempt, expressed in quote currency.

The model computes:

`net_edge_when_filled_bps = gross_edge_bps - sum(round_trip_cost_bps)`

`expected_fill_quote = requested_quote * fill_probability * effective_fill_fraction`

`expected_net_quote = expected_fill_quote * net_edge_when_filled_bps / 10000 - cancellation_cost_quote`

The decision is allowed only when expected net bps is strictly greater than `minimum_net_bps`. Zero-fill, negative-edge, invalid, or non-finite inputs fail closed. The liquidity cap is a deterministic cap, not a depth/market-impact simulator; market impact and fill probabilities must be estimated externally.

## Limitations and acceptance

- No live or paper order path calls this module yet; this PR deliberately avoids changing Binance Spot execution behavior.
- No market data, fair value, spread, fill probability, latency, or fee-tier estimates are bundled. Do not substitute synthetic estimates for observed data.
- It does not model order-book queue position, cancellation races, or exchange order-state recovery. Those belong in a separately tested simulator.
- A positive estimate is not a profitability claim and never overrides stop loss, exposure limits, daily loss, drawdown, stale-data, or order-state halts.
- Production integration requires independent calibration, walk-forward evidence, execution simulator validation, and explicit review.

## Verification

```bash
python -m pytest tests/test_expected_value.py
make ci
```

## Prediction-market boundary (separate research adapter)

Prediction-market UP/DOWN contracts, five-minute expiry, dual-side accumulation, approximately 21-second pairing and approximately 67% pair rate are **unverified hypotheses**, not Binance Spot behavior or established results.

If researched, these require a separate adapter and ledger with contract-specific settlement, expiry resolution, order states, pair matching, partial fills, fees and liquidity. They must not be represented as Binance Spot symbols or routed through the Spot Engine/Broker/RiskManager as if they were spot assets.

No prediction-market adapter, strategy, or empirical pairing dataset is implemented in this repository baseline. Do not enable accumulation or infer profitability from the stated pairing figures.
