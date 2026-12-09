"""Regression tests for SQLite schema versioning, migrations, and atomicity."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import bot.store as store_mod
from bot.store import Store


def test_fresh_db_initializes_schema_version_and_integrity(tmp_path: Path) -> None:
    db = tmp_path / "fresh.db"
    s = Store(db)
    try:
        assert s._current_schema_version() == store_mod.SCHEMA_VERSION
        assert s.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        s.close()


def test_migration_idempotency_and_restart(tmp_path: Path) -> None:
    db = tmp_path / "idem.db"
    s1 = Store(db)
    s1.put("k", "v1")
    s1.close()

    s2 = Store(db)
    try:
        assert s2._current_schema_version() == "1"
        assert s2.get("k") == "v1"
        assert s2.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        s2.close()


def test_existing_db_upgrade_and_numeric_version_ordering(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "upgrade.db"
    s = Store(db)
    s.put("keep", 42)
    s.close()

    # Extend MIGRATIONS with 1->2 and 2->10 to verify numeric (not lexicographic) ordering.
    m2 = (
        "1",
        "2",
        """
        CREATE TABLE extra_v2 (id INTEGER PRIMARY KEY);
        INSERT INTO schema_versions (version, applied_at, description, rollback_sql)
        VALUES ('2', ?, 'add extra_v2', 'DROP TABLE IF EXISTS extra_v2;');
        """,
        "DROP TABLE IF EXISTS extra_v2;",
        "add extra_v2",
    )
    m10 = (
        "2",
        "10",
        """
        CREATE TABLE extra_v10 (id INTEGER PRIMARY KEY);
        INSERT INTO schema_versions (version, applied_at, description, rollback_sql)
        VALUES ('10', ?, 'add extra_v10', 'DROP TABLE IF EXISTS extra_v10;');
        """,
        "DROP TABLE IF EXISTS extra_v10;",
        "add extra_v10",
    )
    monkeypatch.setattr(store_mod, "MIGRATIONS", store_mod.MIGRATIONS + (m2, m10))
    monkeypatch.setattr(store_mod, "SCHEMA_VERSION", "10")

    s2 = Store(db)
    try:
        assert s2._current_schema_version() == "10"
        assert s2.get("keep") == 42
        tables = {r[0] for r in s2.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "extra_v2" in tables
        assert "extra_v10" in tables

        # Rollback from 10 to 2, then 2 to 1.
        s2.rollback_to("1")
        assert s2._current_schema_version() == "1"
        tables_after = {r[0] for r in s2.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "extra_v2" not in tables_after
        assert "extra_v10" not in tables_after
    finally:
        s2.close()


def test_migration_failure_rolls_back_intermediate_ddl_and_dml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "fail.db"
    s = Store(db)
    s.put("sentinel", "untouched")
    s.close()

    # Second statement intentionally fails after first DDL statement succeeds.
    bad_m = (
        "1",
        "2",
        """
        CREATE TABLE should_not_exist (id INTEGER PRIMARY KEY);
        INSERT INTO nonexistent_table (x) VALUES (1);
        """,
        "DROP TABLE IF EXISTS should_not_exist;",
        "failing migration",
    )
    monkeypatch.setattr(store_mod, "MIGRATIONS", store_mod.MIGRATIONS + (bad_m,))
    monkeypatch.setattr(store_mod, "SCHEMA_VERSION", "2")

    with pytest.raises(RuntimeError, match="schema migration 1 -> 2"):
        Store(db)

    # Verify DB is completely unchanged: no partial table, version still 1, data intact.
    conn = sqlite3.connect(db)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "should_not_exist" not in tables
        versions = [r[0] for r in conn.execute("SELECT version FROM schema_versions")]
        assert versions == ["1"]
        val = conn.execute("SELECT v FROM state WHERE k='sentinel'").fetchone()[0]
        assert val == '"untouched"'
    finally:
        conn.close()


def test_rollback_missing_sql_raises_value_error(tmp_path: Path) -> None:
    db = tmp_path / "norb.db"
    s = Store(db)
    try:
        with pytest.raises(ValueError, match="no rollback SQL"):
            s.rollback_to("0")
    finally:
        s.close()


def test_unknown_future_version_raises_runtime_error(tmp_path: Path) -> None:
    db = tmp_path / "future.db"
    s = Store(db)
    s.db.execute(
        "INSERT INTO schema_versions (version, applied_at, description, rollback_sql) "
        "VALUES ('99', '2026-01-01T00:00:00+0000', 'future', NULL)"
    )
    s.db.commit()
    s.close()

    with pytest.raises(RuntimeError, match="newer than supported SCHEMA_VERSION"):
        Store(db)


def test_disconnected_and_duplicate_migration_chains_rejected() -> None:
    with pytest.raises(ValueError, match="disconnected migration chain"):
        Store._validate_migrations((("0", "1", "SELECT 1;", None, "m1"), ("2", "3", "SELECT 1;", None, "gap")))

    with pytest.raises(ValueError, match="duplicate migration target version"):
        Store._validate_migrations((("0", "1", "SELECT 1;", None, "m1"), ("0", "1", "SELECT 1;", None, "dup")))
