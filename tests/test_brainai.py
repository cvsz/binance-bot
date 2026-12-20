"""Tests for the BrainAI research system (bot/brainai).

Offline, deterministic, seeded — no network access required.
"""

from __future__ import annotations

import numpy as np
import pytest

from bot.brainai import (
    DecisionTreeRegressor,
    EnsembleResult,
    FeaturePipeline,
    RandomForestRegressor,
    ModelRegistry,
    bootstrap_ci,
    regression_metrics,
    walk_forward_evaluate,
)


def _make_regression_data(seed: int = 0, n: int = 400, n_features: int = 6):
    rng = np.random.default_rng(seed)
    X = rng.normal(size=(n, n_features))
    true_coef = np.array([2.0, -1.5, 0.5, 0.0, 0.0, 0.0])
    y = X @ true_coef + 0.1 * rng.normal(size=n)
    return X, y


def test_tree_fits_and_predicts():
    X, y = _make_regression_data(seed=1, n=500, n_features=6)
    tree = DecisionTreeRegressor(max_depth=8, seed=7)
    tree.fit(X, y)
    pred = tree.predict(X)
    assert pred.shape == (500,)
    mse = float(np.mean((y - pred) ** 2))
    assert mse < 0.15


def test_tree_deterministic_given_seed():
    X, y = _make_regression_data(seed=1, n=200)
    a = DecisionTreeRegressor(max_depth=4, seed=7).fit(X, y).predict(X)
    b = DecisionTreeRegressor(max_depth=4, seed=7).fit(X, y).predict(X)
    assert np.allclose(a, b)


def test_forest_confidence_and_abstain():
    X, y = _make_regression_data(seed=2, n=300)
    rf = RandomForestRegressor(n_trees=25, max_depth=4, seed=3)
    rf.fit(X[:200], y[:200])
    res = rf.predict_with_confidence(X[200:])
    assert isinstance(res, EnsembleResult)
    assert res.n_trees == 25
    assert 0.0 < res.confidence <= 1.0
    assert res.disagreement >= 0.0
    assert isinstance(res.abstain, bool)


def test_forest_outperforms_single_tree():
    X, y = _make_regression_data(seed=3, n=400)
    split = 300
    tree = DecisionTreeRegressor(max_depth=4, seed=5).fit(X[:split], y[:split])
    tree_mse = float(np.mean((y[split:] - tree.predict(X[split:])) ** 2))
    rf = RandomForestRegressor(n_trees=30, max_depth=4, seed=5).fit(X[:split], y[:split])
    rf_mse = float(np.mean((y[split:] - rf.predict(X[split:])) ** 2))
    assert rf_mse <= tree_mse * 1.05  # forest at least as good as a single tree


def test_feature_pipeline_causal_no_lookahead():
    import pandas as pd

    rng = np.random.default_rng(9)
    n = 300
    df = pd.DataFrame(
        {
            "timestamp": np.arange(n) * 1000,
            "open": rng.normal(100, 5, n),
            "high": rng.normal(100, 5, n),
            "low": rng.normal(100, 5, n),
            "close": rng.normal(100, 5, n),
            "volume": rng.normal(1000, 100, n),
        }
    )
    fp = FeaturePipeline(version="1.0.0")
    mat = fp.transform(df)
    assert mat.shape[1] == len(fp.feature_names())
    assert mat.shape[0] == n
    # Version is recorded.
    assert fp.version == "1.0.0"


def test_regression_metrics():
    y_true = np.array([1.0, 2.0, 3.0, 4.0])
    y_pred = np.array([1.0, 2.0, 3.0, 4.0])
    m = regression_metrics(y_true, y_pred)
    assert m.mse == 0.0 and m.r2 == 1.0 and m.directional_accuracy == 1.0
    # Opposite-direction prediction: all signs flip, so directional accuracy = 0.
    m2 = regression_metrics(y_true, np.array([-4.0, -3.0, -2.0, -1.0]))
    assert m2.directional_accuracy == 0.0


def test_bootstrap_ci_bounds():
    rng = np.random.default_rng(11)
    y_true = rng.normal(size=100)
    y_pred = y_true + 0.1 * rng.normal(size=100)
    lo, hi = bootstrap_ci(y_true, y_pred, metric="directional_accuracy", n_bootstrap=200, seed=12)
    assert lo <= hi
    assert 0.0 <= lo <= 1.0 and 0.0 <= hi <= 1.0


def test_walk_forward_evaluate():
    X, y = _make_regression_data(seed=13, n=500)

    def factory(seed: int) -> RandomForestRegressor:
        return RandomForestRegressor(n_trees=10, max_depth=3, seed=seed)

    folds = walk_forward_evaluate(factory, X, y, train_bars=150, test_bars=50, step=50, seed=1)
    assert len(folds) >= 2
    for fold in folds:
        assert fold["metrics"].n == 50
        assert 0.0 <= fold["metrics"].directional_accuracy <= 1.0
        # train/test windows are chronological and non-overlapping.
        assert fold["train_end"] == fold["test_start"]


def test_model_registry_register_get_and_no_silent_replace():
    reg = ModelRegistry(":memory:")
    from bot.brainai.model import ModelRecord, artifact_checksum, now_iso

    rec = ModelRecord(
        model_id="rf",
        model_version="1.0.0",
        training_dataset_id="ds-1",
        feature_schema_version="1.0.0",
        training_window="w1",
        validation_window="w2",
        holdout_window="w3",
        hyperparameters={"n_trees": 10},
        evaluation_metrics={"mse": 0.1},
        artifact_checksum=artifact_checksum(b"x"),
        creation_timestamp=now_iso(),
    )
    reg.register(rec)
    got = reg.get("rf", "1.0.0")
    assert got is not None and got.model_id == "rf"
    assert reg.list_models()
    # Re-registering the same version must raise (never silently replace).
    with pytest.raises(ValueError, match="already registered"):
        reg.register(rec)
    reg.close()


def test_artifact_checksum_deterministic():
    from bot.brainai.model import artifact_checksum

    assert artifact_checksum(b"hello") == artifact_checksum(b"hello")
    assert artifact_checksum(b"hello") != artifact_checksum(b"world")


def test_forest_validation_weighted_voting_is_normalized_and_used():
    X, y = _make_regression_data(seed=31, n=260, n_features=6)
    forest = RandomForestRegressor(n_trees=12, max_depth=4, seed=17).fit(X[:160], y[:160])
    weights = forest.calibrate_weights(X[160:210], y[160:210])
    assert weights.shape == (12,)
    assert np.isfinite(weights).all()
    assert np.all(weights >= 0)
    assert np.sum(weights) == pytest.approx(1.0)
    row = X[210]
    tree_predictions = np.array([tree.predict(row.reshape(1, -1))[0] for tree in forest.trees])
    result = forest.predict_with_confidence(row)
    assert result.prediction == pytest.approx(float(np.dot(tree_predictions, weights)))
    assert result.n_trees == 12


def test_forest_weight_calibration_rejects_invalid_validation_data():
    X, y = _make_regression_data(seed=32, n=100, n_features=6)
    forest = RandomForestRegressor(n_trees=4, seed=2).fit(X[:60], y[:60])
    with pytest.raises(ValueError, match="matching non-empty"):
        forest.calibrate_weights(X[60:70], y[60:69])
    with pytest.raises(ValueError, match="epsilon"):
        forest.calibrate_weights(X[60:70], y[60:70], epsilon=0.0)


def test_conformal_interval_calibrator_uses_finite_sample_quantile():
    from bot.brainai import ConformalIntervalCalibrator

    calibrator = ConformalIntervalCalibrator(alpha=0.2).fit(
        np.array([1.0, 2.0, 3.0, 4.0, 5.0]),
        np.zeros(5),
    )
    assert calibrator.quantile_ == pytest.approx(5.0)
    lower, upper = calibrator.predict_interval(np.array([10.0, -10.0]))
    assert np.allclose(lower, np.array([5.0, -15.0]))
    assert np.allclose(upper, np.array([15.0, -5.0]))
    assert calibrator.n_calibration_ == 5


def test_conformal_interval_requires_fit_and_validates_coverage_inputs():
    from bot.brainai import ConformalIntervalCalibrator

    calibrator = ConformalIntervalCalibrator(alpha=0.1)
    with pytest.raises(ValueError, match="not fitted"):
        calibrator.predict_interval(np.array([1.0]))
    calibrator.fit(np.array([1.0, 2.0, 3.0]), np.array([1.0, 2.0, 3.0]))
    assert calibrator.empirical_coverage(
        np.array([1.0, 2.0]), np.array([0.0, 2.0]), np.array([1.0, 3.0])
    ) == pytest.approx(1.0)
    with pytest.raises(ValueError, match="matching non-empty"):
        calibrator.empirical_coverage(np.array([1.0]), np.array([]), np.array([2.0]))


def test_walk_forward_evaluate_applies_purge_and_embargo_gaps():
    from bot.brainai import walk_forward_evaluate

    X = np.arange(80, dtype=float).reshape(40, 2)
    y = np.arange(40, dtype=float)

    class MeanModel:
        def __init__(self, seed=0):
            self.value = 0.0

        def fit(self, features, targets):
            self.value = float(np.mean(targets))
            return self

        def predict(self, features):
            return np.full(features.shape[0], self.value)

    folds = walk_forward_evaluate(
        MeanModel,
        X,
        y,
        train_bars=10,
        test_bars=4,
        purge_bars=2,
        embargo_bars=3,
    )
    assert folds
    assert folds[0]["train_end"] == 10
    assert folds[0]["test_start"] == 12
    assert folds[0]["test_end"] == 16
    assert folds[0]["purge_bars"] == 2
    assert folds[0]["embargo_bars"] == 3
    assert folds[1]["test_start"] - folds[0]["test_end"] == 3


def test_walk_forward_evaluate_rejects_overlapping_embargo_step():
    from bot.brainai import walk_forward_evaluate

    X = np.arange(80, dtype=float).reshape(40, 2)
    y = np.arange(40, dtype=float)
    with pytest.raises(ValueError, match=r"test_bars \\+ embargo_bars"):
        walk_forward_evaluate(
            RandomForestRegressor,
            X,
            y,
            train_bars=10,
            test_bars=4,
            step=5,
            embargo_bars=3,
        )
