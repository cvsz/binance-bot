"""A single CART-style regression tree (numpy only, no lookahead by design).

Greedy variance-reduction splitting. The caller is responsible for feeding
causal features so no target leakage is introduced.
"""

from __future__ import annotations

import numpy as np


class DecisionTreeRegressor:
    """A single CART-style regression tree.

    Parameters
    ----------
    max_depth : int | None
        Maximum tree depth (None = unlimited).
    min_samples_split : int
        Minimum samples required to split a node.
    min_samples_leaf : int
        Minimum samples required in a leaf.
    max_features : int | None
        Number of features to randomly consider at each split (None = all).
    seed : int
        Random seed for feature subsampling.
    """

    def __init__(
        self,
        *,
        max_depth: int | None = 5,
        min_samples_split: int = 2,
        min_samples_leaf: int = 1,
        max_features: int | None = None,
        seed: int = 0,
    ):
        self.max_depth = max_depth
        self.min_samples_split = min_samples_split
        self.min_samples_leaf = min_samples_leaf
        self.max_features = max_features
        self.seed = seed
        self.tree_: dict | None = None
        self.n_features_in_: int | None = None

    # ---- fitting -----------------------------------------------------------
    def fit(self, X: np.ndarray, y: np.ndarray) -> DecisionTreeRegressor:
        X = np.asarray(X, dtype=float)
        y = np.asarray(y, dtype=float).ravel()
        self.n_features_in_ = X.shape[1]
        rng = np.random.default_rng(self.seed)
        feature_subset = self._feature_subset(X.shape[1], rng)
        self.tree_ = self._grow(X, y, feature_subset, depth=0)
        return self

    def _feature_subset(self, n_features: int, rng: np.random.Generator) -> np.ndarray:
        if self.max_features is None or self.max_features >= n_features:
            return np.arange(n_features)
        return np.sort(rng.choice(n_features, size=self.max_features, replace=False))

    def _grow(self, X: np.ndarray, y: np.ndarray, features: np.ndarray, depth: int) -> dict:
        n = y.shape[0]
        if n < self.min_samples_split or (self.max_depth is not None and depth >= self.max_depth) or np.all(y == y[0]):
            return {"leaf": True, "value": float(np.mean(y)) if n else 0.0}

        best = self._best_split(X, y, features)
        if best is None:
            return {"leaf": True, "value": float(np.mean(y))}

        feat_idx, thr, left_mask, right_mask = best
        if left_mask.sum() < self.min_samples_leaf or right_mask.sum() < self.min_samples_leaf:
            return {"leaf": True, "value": float(np.mean(y))}

        left = self._grow(X[left_mask], y[left_mask], features, depth + 1)
        right = self._grow(X[right_mask], y[right_mask], features, depth + 1)
        return {
            "leaf": False,
            "feature": int(feat_idx),
            "threshold": float(thr),
            "left": left,
            "right": right,
        }

    def _best_split(self, X: np.ndarray, y: np.ndarray, features: np.ndarray):
        n = y.shape[0]
        if n < 2:
            return None
        parent_var = float(np.var(y))
        if parent_var == 0:
            return None
        best_gain = 0.0
        best_split = None
        for feat in features:
            col = X[:, feat]
            values = np.unique(col)
            if values.size < 2:
                continue
            thresholds = (values[:-1] + values[1:]) / 2.0
            for thr in thresholds:
                left_mask = col <= thr
                right_mask = ~left_mask
                if left_mask.sum() < self.min_samples_leaf or right_mask.sum() < self.min_samples_leaf:
                    continue
                n_left = left_mask.sum()
                n_right = right_mask.sum()
                var_left = float(np.var(y[left_mask]))
                var_right = float(np.var(y[right_mask]))
                weighted_var = (n_left * var_left + n_right * var_right) / n
                gain = parent_var - weighted_var
                if gain > best_gain:
                    best_gain = gain
                    best_split = (int(feat), float(thr), left_mask, right_mask)
        return best_split

    # ---- prediction --------------------------------------------------------
    def predict(self, X: np.ndarray) -> np.ndarray:
        X = np.asarray(X, dtype=float)
        if self.tree_ is None:
            raise ValueError("tree is not fitted")
        return np.array([self._predict_row(row) for row in X], dtype=float)

    def _predict_row(self, row: np.ndarray) -> float:
        node: dict | None = self.tree_
        if node is None:
            raise ValueError("tree is not fitted")
        while True:
            if node["leaf"]:
                return float(node["value"])
            if row[node["feature"]] <= node["threshold"]:
                node = node["left"]
            else:
                node = node["right"]
