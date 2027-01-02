"""BrainAI package: modular decision-tree ensemble research system.

Implementation note: no third-party ML dependency is required. Trees and the
ensemble are built on numpy only, so the research system can run offline and
deterministically (seeded). Results are research artifacts only — they do not
authorize any order; the RiskManager remains authoritative.
"""

from .ensemble import EnsembleResult, RandomForestRegressor
from .evaluation import (
    ConformalIntervalCalibrator,
    RegressionMetrics,
    bootstrap_ci,
    directional_accuracy,
    regression_metrics,
    walk_forward_evaluate,
)
from .features import FeaturePipeline
from .model import ModelRecord, ModelRegistry, artifact_checksum, now_iso
from .tree import DecisionTreeRegressor

__all__ = [
    "DecisionTreeRegressor",
    "RandomForestRegressor",
    "EnsembleResult",
    "FeaturePipeline",
    "RegressionMetrics",
    "ConformalIntervalCalibrator",
    "regression_metrics",
    "bootstrap_ci",
    "directional_accuracy",
    "walk_forward_evaluate",
    "ModelRecord",
    "ModelRegistry",
    "artifact_checksum",
    "now_iso",
]
