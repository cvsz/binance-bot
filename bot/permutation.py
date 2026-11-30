"""Bar permutation for Monte Carlo permutation tests (MCPT).

A permutation keeps the first bar, the final close, the distribution of bar-to-bar
gaps and the shape of every bar, but destroys the order in which they occur. An
optimiser that finds the same "edge" on such series as on the real one has found
noise, not a pattern.

Algorithm after T. Masters, "Testing and Tuning Market Trading Systems" (2018) and
"Permutation and Randomization Tests for Trading System Development" (2020); a public
reference implementation is github.com/neurotrader888/mcpt (MIT). This module is an
independent, vectorised implementation.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

OHLC = ["open", "high", "low", "close"]


def permute_bars(df: pd.DataFrame, rng: np.random.Generator, start: int = 0) -> pd.DataFrame:
    """Return a bar permutation of ``df`` in which bars ``0..start`` are unchanged.

    In log space every later bar is split into a gap (``open_t - close_{t-1}``) and an
    intrabar part (``high``/``low``/``close`` relative to ``open_t``, carried together
    with the bar's volume). Gaps and intrabar parts are shuffled independently and the
    series is rebuilt from bar ``start``. Their sums do not change, so the last close
    equals the original one (up to floating-point rounding) and every rebuilt bar is a
    valid OHLC bar. The index (timestamps) is kept as is.
    """
    n = len(df)
    if not 0 <= start < n:
        raise ValueError(f"start must be in [0, {n - 1}], got {start}")
    missing = [c for c in OHLC if c not in df.columns]
    if missing:
        raise ValueError(f"missing columns: {missing}")
    prices = df[OHLC].to_numpy(dtype=float)
    if not np.isfinite(prices).all() or (prices <= 0).any():
        raise ValueError("OHLC prices must be finite and > 0")
    out = df.copy()
    m = n - start - 1  # bars that get permuted
    if m < 2:
        return out
    log = np.log(prices)
    tail = log[start + 1 :]
    gaps = tail[:, 0] - log[start : n - 1, 3]
    shape = tail[:, 1:] - tail[:, :1]  # high, low, close relative to open
    bar_order, gap_order = rng.permutation(m), rng.permutation(m)
    gaps, shape = gaps[gap_order], shape[bar_order]
    closes = log[start, 3] + np.cumsum(gaps + shape[:, 2])
    opens = np.concatenate(([log[start, 3]], closes[:-1])) + gaps
    rebuilt = np.column_stack([opens, opens[:, None] + shape])
    new_prices = prices.copy()
    new_prices[start + 1 :] = np.exp(rebuilt)
    out[OHLC] = new_prices
    if "volume" in out.columns:
        volume = df["volume"].to_numpy(copy=True)
        volume[start + 1 :] = volume[start + 1 :][bar_order]
        out["volume"] = volume
    return out
