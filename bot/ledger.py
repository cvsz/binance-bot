"""Append-only ledger of research tests + Benjamini-Hochberg false-discovery control.

Every gate result (and every holdout evaluation) is recorded, including failures.
Testing many ideas guarantees that some pass a p < 0.01 test by luck; the ledger is
what lets `run.py research fdr` correct for the number of tests actually run.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS research_tests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_utc TEXT NOT NULL,
    run_id TEXT NOT NULL,
    gate TEXT NOT NULL,
    test_key TEXT NOT NULL,
    strategy TEXT NOT NULL,
    symbol TEXT NOT NULL,
    timeframe TEXT,
    data_sha256 TEXT NOT NULL,
    data_first TEXT,
    data_last TEXT,
    bars INTEGER,
    holdout_from TEXT,
    objective TEXT,
    selection TEXT,
    grid TEXT,
    params TEXT,
    statistic REAL,
    n_permutations INTEGER,
    seed INTEGER,
    p_value REAL,
    alpha REAL,
    passed INTEGER NOT NULL,
    git_sha TEXT,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS research_tests_gate ON research_tests(gate);
CREATE INDEX IF NOT EXISTS research_tests_key ON research_tests(test_key);
"""

COLUMNS = (
    "created_utc",
    "run_id",
    "gate",
    "test_key",
    "strategy",
    "symbol",
    "timeframe",
    "data_sha256",
    "data_first",
    "data_last",
    "bars",
    "holdout_from",
    "objective",
    "selection",
    "grid",
    "params",
    "statistic",
    "n_permutations",
    "seed",
    "p_value",
    "alpha",
    "passed",
    "git_sha",
    "detail",
)
JSON_COLUMNS = ("grid", "params", "detail")


def json_default(obj: Any) -> Any:
    """Serialise numpy scalars as plain numbers (anything else unknown as text)."""
    item = getattr(obj, "item", None)
    if callable(item) and type(obj).__module__ == "numpy":
        return item()
    return str(obj)


def hypothesis_key(**fields: Any) -> str:
    """Stable identity of a hypothesis test: re-running the same test is not a new test."""
    return json.dumps(fields, sort_keys=True, default=json_default)


class ResearchLedger:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as con:
            con.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path)
        con.row_factory = sqlite3.Row
        return con

    def record(self, row: dict[str, Any]) -> int:
        values = dict(row)
        values.setdefault("created_utc", datetime.now(UTC).isoformat(timespec="seconds"))
        unknown = set(values) - set(COLUMNS)
        if unknown:
            raise ValueError(f"unknown ledger columns: {sorted(unknown)}")
        for col in JSON_COLUMNS:
            if values.get(col) is not None:
                values[col] = json.dumps(values[col], sort_keys=True, default=json_default)
        values["passed"] = int(bool(values.get("passed")))
        cols = [c for c in COLUMNS if c in values]
        sql = f"INSERT INTO research_tests ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})"  # noqa: S608 - fixed column whitelist
        with self._connect() as con:
            cur = con.execute(sql, [values[c] for c in cols])
            return int(cur.lastrowid or 0)

    def rows(self, gate: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as con:
            if gate:
                records = con.execute("SELECT * FROM research_tests WHERE gate = ? ORDER BY id", (gate,)).fetchall()
            else:
                records = con.execute("SELECT * FROM research_tests ORDER BY id").fetchall()
        out = []
        for record in records:
            item = dict(record)
            for col in JSON_COLUMNS:
                if item.get(col) is not None:
                    item[col] = json.loads(item[col])
            out.append(item)
        return out

    def latest_per_test(self, gate: str) -> list[dict[str, Any]]:
        """One row per distinct test (latest wins) among rows that carry a p-value."""
        latest: dict[str, dict[str, Any]] = {}
        for row in self.rows(gate):
            if row.get("p_value") is not None:
                latest[row["test_key"]] = row
        return sorted(latest.values(), key=lambda r: r["id"])


def benjamini_hochberg(p_values: Sequence[float], q: float) -> tuple[list[float], list[bool]]:
    """BH step-up procedure: adjusted p-values (q-values) and which tests are discoveries.

    Controls the expected share of false discoveries among the flagged tests at ``q``
    (valid for independent or positively dependent tests).
    """
    if not 0 < q < 1:
        raise ValueError("q must be in (0, 1)")
    m = len(p_values)
    order = sorted(range(m), key=lambda i: p_values[i])
    adjusted = [1.0] * m
    running = 1.0
    for rank in range(m, 0, -1):
        i = order[rank - 1]
        running = min(running, p_values[i] * m / rank)
        adjusted[i] = min(running, 1.0)
    return adjusted, [a <= q for a in adjusted]
