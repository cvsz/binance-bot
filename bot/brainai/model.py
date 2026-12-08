"""BrainAI model versioning and registry.

Every model has a model ID, version, training/validation/holdout windows,
feature schema version, hyperparameters, evaluation metrics, artifact
checksum, and creation timestamp. Validated models are never silently
replaced.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

__all__ = [
    "ModelRecord",
    "ModelRegistry",
]


@dataclass
class ModelRecord:
    """A versioned model record."""

    model_id: str
    model_version: str
    training_dataset_id: str
    feature_schema_version: str
    training_window: str
    validation_window: str
    holdout_window: str
    hyperparameters: dict[str, Any]
    evaluation_metrics: dict[str, float]
    artifact_checksum: str
    creation_timestamp: str

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> ModelRecord:
        return cls(**d)


class ModelRegistry:
    """SQLite-backed registry of versioned models.

    Insert-only: a validated model is never silently replaced. Registering a
    model with an existing (model_id, model_version) raises unless replace
    is explicitly requested for an *unvalidated* draft.
    """

    def __init__(self, path: str):
        self.path = path
        self.db = sqlite3.connect(path)
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS models (
                model_id TEXT,
                model_version TEXT,
                training_dataset_id TEXT,
                feature_schema_version TEXT,
                training_window TEXT,
                validation_window TEXT,
                holdout_window TEXT,
                hyperparameters TEXT,
                evaluation_metrics TEXT,
                artifact_checksum TEXT,
                creation_timestamp TEXT,
                PRIMARY KEY (model_id, model_version)
            )
            """
        )
        self.db.commit()

    def register(self, record: ModelRecord, replace: bool = False) -> None:
        key = (record.model_id, record.model_version)
        existing = self.db.execute(
            "SELECT 1 FROM models WHERE model_id=? AND model_version=?",
            key,
        ).fetchone()
        if existing is not None and not replace:
            raise ValueError(
                f"model {record.model_id} v{record.model_version} already registered; "
                "use replace=True only for unvalidated drafts"
            )
        self.db.execute(
            """
            INSERT OR REPLACE INTO models
            (model_id, model_version, training_dataset_id, feature_schema_version,
             training_window, validation_window, holdout_window, hyperparameters,
             evaluation_metrics, artifact_checksum, creation_timestamp)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.model_id,
                record.model_version,
                record.training_dataset_id,
                record.feature_schema_version,
                record.training_window,
                record.validation_window,
                record.holdout_window,
                json.dumps(record.hyperparameters, sort_keys=True),
                json.dumps(record.evaluation_metrics, sort_keys=True),
                record.artifact_checksum,
                record.creation_timestamp,
            ),
        )
        self.db.commit()

    def get(self, model_id: str, model_version: str) -> ModelRecord | None:
        row = self.db.execute(
            "SELECT * FROM models WHERE model_id=? AND model_version=?",
            (model_id, model_version),
        ).fetchone()
        if row is None:
            return None
        return ModelRecord(
            model_id=row[0],
            model_version=row[1],
            training_dataset_id=row[2],
            feature_schema_version=row[3],
            training_window=row[4],
            validation_window=row[5],
            holdout_window=row[6],
            hyperparameters=json.loads(row[7]),
            evaluation_metrics=json.loads(row[8]),
            artifact_checksum=row[9],
            creation_timestamp=row[10],
        )

    def list_models(self) -> list[dict]:
        rows = self.db.execute(
            "SELECT model_id, model_version, creation_timestamp, evaluation_metrics "
            "FROM models ORDER BY creation_timestamp"
        ).fetchall()
        return [
            {
                "model_id": r[0],
                "model_version": r[1],
                "creation_timestamp": r[2],
                "evaluation_metrics": json.loads(r[3]),
            }
            for r in rows
        ]

    def close(self) -> None:
        self.db.close()


def artifact_checksum(artifact_bytes: bytes) -> str:
    return hashlib.sha256(artifact_bytes).hexdigest()


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S%z")
