"""Bagged decision-tree ensemble with confidence and abstention (numpy only).

A RandomForestRegressor fits ``n_trees`` trees on bootstrap samples with
random feature subsampling. Prediction aggregates per-tree outputs and
reports a confidence score derived from inter-tree agreement; high
disagreement triggers abstention. The ensemble does not authorize an order
by itself — the RiskManager remains authoritative.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .tree import DecisionTreeRegressor


@dataclass
class EnsembleResult:
    """Aggregate prediction from the ensemble."""

    prediction: float  # mean of tree predictions
    tree_predictions: np.ndarray  # per-tree predictions
    confidence: float  # 1 - normalized disagreement (higher = more agreement)
    disagreement: float  # mean std of tree predictions
    abstain: bool  # True when disagreement exceeds the threshold
    n_trees: int


class RandomForestRegressor:
    """Bagged decision-tree ensemble.

    Parameters
    ----------
    n_trees : int
        Number of trees in the ensemble.
    max_depth, min_samples_split, min_samples_leaf, max_features : passed
        to each tree.
    seed : int
        Master seed; each tree is seeded deterministically from it.
    abstention_std_multiple : float
        Abstain when prediction std >= abstention_std_multiple * (|prediction| + eps).
    """

    def __init__(
        self,
        *,
        n_trees: int = 100,
        max_depth: int | None = 5,
        min_samples_split: int = 2,
        min_samples_leaf: int = 1,
        max_features: int | None = None,
        seed: int = 0,
        abstention_std_multiple: float = 0.5,
    ):
        if n_trees < 1:
            raise ValueError("n_trees must be >= 1")
        self.n_trees = n_trees
        self.max_depth = max_depth
        self.min_samples_split = min_samples_split
        self.min_samples_leaf = min_samples_leaf
        self.max_features = max_features
        self.seed = seed
        self.abstention_std_multiple = abstention_std_multiple
        self.trees: list[DecisionTreeRegressor] = []
        self.n_features_in_: int | None = None
        self._fitted = False

    def fit(self, X: np.ndarray, y: np.ndarray) -> RandomForestRegressor:
        X = np.asarray(X, dtype=float)
        y = np.asarray(y, dtype=float).ravel()
        self.n_features_in_ = X.shape[1]
        n = X.shape[0]
        self.trees = []
        for i in range(self.n_trees):
            tree_seed = int(np.random.default_rng(self.seed + i).integers(0, 2**31 - 1))
            tree = DecisionTreeRegressor(
                max_depth=self.max_depth,
                min_samples_split=self.min_samples_split,
                min_samples_leaf=self.min_samples_leaf,
                max_features=self.max_features,
                seed=tree_seed,
            )
            rng = np.random.default_rng(tree_seed)
            idx = rng.integers(0, n, size=n)
            tree.fit(X[idx], y[idx])
            self.trees.append(tree)
        self._fitted = True
        return self

    def predict_with_confidence(self, X: np.ndarray) -> EnsembleResult:
        X = np.asarray(X, dtype=float)
        if not self._fitted:
            raise ValueError("ensemble is not fitted")
        if X.ndim == 1:
            X = X.reshape(1, -1)
        single = X.shape[0] == 1
        preds = np.column_stack([tree.predict(X) for tree in self.trees])  # (n_samples, n_trees)
        means = np.mean(preds, axis=1)  # (n_samples,)
        stds = np.std(preds, axis=1)
        scale = np.abs(means) + 1e-8
        normalized_disagreement = stds / scale
        confidences = 1.0 / (1.0 + normalized_disagreement)
        disagreement = float(stds.mean())
        threshold = self.abstention_std_multiple * (float(np.mean(np.abs(means))) + 1e-8)
        abstain = bool(disagreement >= threshold)
        result = EnsembleResult(
            prediction=float(np.mean(means)),
            tree_predictions=preds.ravel(),
            confidence=float(np.mean(confidences)),
            disagreement=disagreement,
            abstain=abstain,
            n_trees=self.n_trees,
        )
        if single:
            result.prediction = float(means[0])
            result.confidence = float(confidences[0])
        return result

    def predict(self, X: np.ndarray) -> np.ndarray:
        X = np.asarray(X, dtype=float)
        if X.ndim == 1:
            X = X.reshape(1, -1)
        return np.array([self.predict_with_confidence(row).prediction for row in X])
