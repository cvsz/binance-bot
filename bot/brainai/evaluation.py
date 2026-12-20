"""BrainAI evaluation: walk-forward, out-of-sample, metrics, bootstrap CIs.

All splits are chronological (no lookahead). Results are research artifacts
and do not authorize any order; the RiskManager remains authoritative.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

__all__ = [
    "walk_forward_evaluate",
    "RegressionMetrics",
    "bootstrap_ci",
    "directional_accuracy",
    "ConformalIntervalCalibrator",
]


@dataclass
class RegressionMetrics:
    mse: float
    mae: float
    rmse: float
    r2: float
    directional_accuracy: float
    n: int


def directional_accuracy(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    """Fraction of times the sign of the prediction matches the sign of the outcome."""
    y_true = np.asarray(y_true, dtype=float).ravel()
    y_pred = np.asarray(y_pred, dtype=float).ravel()
    n = y_true.shape[0]
    if n == 0:
        return 0.0
    return float(np.mean(np.sign(y_true) == np.sign(y_pred)))


def _r2(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    y_true = np.asarray(y_true, dtype=float).ravel()
    y_pred = np.asarray(y_pred, dtype=float).ravel()
    ss_res = float(np.sum((y_true - y_pred) ** 2))
    ss_tot = float(np.sum((y_true - np.mean(y_true)) ** 2))
    if ss_tot == 0:
        return 0.0
    return 1.0 - ss_res / ss_tot


def regression_metrics(y_true: np.ndarray, y_pred: np.ndarray) -> RegressionMetrics:
    y_true = np.asarray(y_true, dtype=float).ravel()
    y_pred = np.asarray(y_pred, dtype=float).ravel()
    n = y_true.shape[0]
    if n == 0:
        return RegressionMetrics(0.0, 0.0, 0.0, 0.0, 0.0, 0)
    mse = float(np.mean((y_true - y_pred) ** 2))
    mae = float(np.mean(np.abs(y_true - y_pred)))
    return RegressionMetrics(
        mse=mse,
        mae=mae,
        rmse=float(np.sqrt(mse)),
        r2=_r2(y_true, y_pred),
        directional_accuracy=directional_accuracy(y_true, y_pred),
        n=n,
    )


def bootstrap_ci(
    y_true: np.ndarray,
    y_pred: np.ndarray,
    metric: str = "directional_accuracy",
    n_bootstrap: int = 1000,
    seed: int = 0,
    alpha: float = 0.05,
) -> tuple[float, float]:
    """Bootstrap confidence interval for a regression metric.

    Returns (lower, upper) of the (1 - alpha) interval.
    """
    y_true = np.asarray(y_true, dtype=float).ravel()
    y_pred = np.asarray(y_pred, dtype=float).ravel()
    n = y_true.shape[0]
    if n == 0:
        return (0.0, 0.0)
    rng = np.random.default_rng(seed)
    stats = np.empty(n_bootstrap, dtype=float)
    for b in range(n_bootstrap):
        idx = rng.integers(0, n, size=n)
        stats[b] = _metric_value(y_true[idx], y_pred[idx], metric)
    lower = float(np.percentile(stats, 100 * alpha / 2))
    upper = float(np.percentile(stats, 100 * (1 - alpha / 2)))
    return (lower, upper)


def _metric_value(y_true: np.ndarray, y_pred: np.ndarray, metric: str) -> float:
    if metric == "directional_accuracy":
        return directional_accuracy(y_true, y_pred)
    if metric == "mse":
        return float(np.mean((y_true - y_pred) ** 2))
    if metric == "mae":
        return float(np.mean(np.abs(y_true - y_pred)))
    if metric == "r2":
        return _r2(y_true, y_pred)
    raise ValueError(f"unknown metric: {metric}")


def walk_forward_evaluate(
    model_factory,
    X: np.ndarray,
    y: np.ndarray,
    train_bars: int,
    test_bars: int,
    step: int | None = None,
    seed: int = 0,
    purge_bars: int = 0,
    embargo_bars: int = 0,
) -> list[dict]:
    """Chronological walk-forward evaluation with optional purge/embargo gaps.

    Each fold trains on [start, train_end), excludes purge_bars observations,
    then tests on [test_start, test_end). embargo_bars leaves a gap between
    consecutive test windows. Defaults preserve historical split behavior.
    Set purge_bars at least as large as the forward-label horizon to avoid
    overlapping target information.
    """
    X = np.asarray(X, dtype=float)
    y = np.asarray(y, dtype=float).ravel()
    if X.ndim != 2 or X.shape[0] != y.shape[0]:
        raise ValueError("X and y must have matching rows and X must be two-dimensional")
    if not np.isfinite(X).all() or not np.isfinite(y).all():
        raise ValueError("X and y must be finite")
    if train_bars <= 0 or test_bars <= 0:
        raise ValueError("train_bars and test_bars must be greater than zero")
    if purge_bars < 0 or embargo_bars < 0:
        raise ValueError("purge_bars and embargo_bars must be non-negative")
    step = step if step is not None else test_bars + embargo_bars
    if step <= 0:
        raise ValueError("step must be greater than zero")
    if embargo_bars and step < test_bars + embargo_bars:
        raise ValueError("step must be at least test_bars + embargo_bars")

    n = X.shape[0]
    folds: list[dict] = []
    start = 0
    fold = 0
    while start + train_bars + purge_bars + test_bars <= n:
        train_end = start + train_bars
        test_start = train_end + purge_bars
        test_end = test_start + test_bars
        X_train = X[start:train_end]
        y_train = y[start:train_end]
        X_test = X[test_start:test_end]
        y_test = y[test_start:test_end]
        model = model_factory(seed=seed + fold)
        model.fit(X_train, y_train)
        pred = model.predict(X_test)
        metrics = regression_metrics(y_test, pred)
        folds.append(
            {
                "fold": fold,
                "train_start": start,
                "train_end": train_end,
                "purge_bars": purge_bars,
                "test_start": test_start,
                "test_end": test_end,
                "embargo_bars": embargo_bars,
                "model": model,
                "metrics": metrics,
                "y_test": y_test,
                "y_pred": pred,
            }
        )
        start += step
        fold += 1
    return folds
