"""Versioned, causal feature pipeline (no lookahead by design).

All features are computed from information available at decision time
(past bars only) to prevent lookahead bias and target leakage. The caller
must pass only closed/complete bars.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import cast

import numpy as np
import pandas as pd


@dataclass
class FeaturePipeline:
    """Versioned feature schema.

    Attributes:
        version: feature schema version string.
    """

    version: str = "1.0.0"

    def transform(self, df: pd.DataFrame) -> np.ndarray:
        """Build a feature matrix from an OHLCV DataFrame of closed bars.

        Returns (n_bars, n_features). Warmup rows contain NaN; callers drop
        them before training or prediction.
        """
        close = df["close"].astype(float)
        high = df["high"].astype(float)
        low = df["low"].astype(float)
        volume = df["volume"].astype(float)

        features: dict[str, np.ndarray] = {
            "ret_1": _returns(close, 1),
            "ret_5": _returns(close, 5),
            "volatility_20": _rolling_std(close, 20),
            "momentum_10": _momentum(close, 10),
            "trend_strength": _trend_strength(close, 20),
            "volume_imbalance": _volume_imbalance(volume, close, 10),
            "spread_proxy": _spread_proxy(high, low, close),
            "liquidity_proxy": _liquidity_proxy(volume, 20),
        }
        names = list(features.keys())
        return np.column_stack([features[n] for n in names]).astype(float)

    def feature_names(self) -> list[str]:
        return [
            "ret_1",
            "ret_5",
            "volatility_20",
            "momentum_10",
            "trend_strength",
            "volume_imbalance",
            "spread_proxy",
            "liquidity_proxy",
        ]


# ---- feature helpers (all causal / no lookahead) ----------------------------


def _returns(close: pd.Series, period: int) -> np.ndarray:
    return cast(np.ndarray, close.pct_change(period).to_numpy(dtype=float))


def _rolling_std(close: pd.Series, period: int) -> np.ndarray:
    return cast(np.ndarray, close.rolling(period, min_periods=1).std().to_numpy(dtype=float))


def _momentum(close: pd.Series, period: int) -> np.ndarray:
    return cast(np.ndarray, (close / close.shift(period) - 1.0).to_numpy(dtype=float))


def _trend_strength(close: pd.Series, period: int) -> np.ndarray:
    sma = close.rolling(period, min_periods=1).mean()
    return cast(np.ndarray, (close / sma - 1.0).to_numpy(dtype=float))


def _volume_imbalance(volume: pd.Series, close: pd.Series, period: int) -> np.ndarray:
    ret = close.pct_change().fillna(0.0)
    up_vol = volume.where(ret > 0, 0.0)
    down_vol = volume.where(ret < 0, 0.0)
    num = up_vol.rolling(period, min_periods=1).sum() - down_vol.rolling(period, min_periods=1).sum()
    den = volume.rolling(period, min_periods=1).sum() + 1e-9
    return cast(np.ndarray, (num / den).to_numpy(dtype=float))


def _spread_proxy(high: pd.Series, low: pd.Series, close: pd.Series) -> np.ndarray:
    return cast(np.ndarray, ((high - low) / (close + 1e-9)).to_numpy(dtype=float))


def _liquidity_proxy(volume: pd.Series, period: int) -> np.ndarray:
    return cast(np.ndarray, (volume / (volume.rolling(period, min_periods=1).mean() + 1e-9)).to_numpy(dtype=float))
