"""SQLite persistence: trade journal + bot state (survives restarts)."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

from .lock import Lock

TRADE_COLS = ("ts", "mode", "symbol", "side", "qty", "price", "quote", "reason", "pnl_quote", "order_id")

SCHEMA_VERSION = "1"

MIGRATIONS = (
    (
        "0",
        "1",
        """
        CREATE TABLE IF NOT EXISTS schema_versions (
            version TEXT PRIMARY KEY,
            applied_at TEXT NOT NULL,
            description TEXT NOT NULL,
            rollback_sql TEXT
        );
        INSERT INTO schema_versions (version, applied_at, description, rollback_sql)
        VALUES ('1', ?, 'initial schema: trades, state, equity, event_key index', NULL);
        """,
        None,
        "initial schema",
    ),
)


class Store:
    """Trade journal and key/value state.

    read_only=True opens an existing database without ever writing to it (used by the
    dashboard); write methods then raise sqlite3.OperationalError.
    """

    def __init__(self, path: str | Path = ":memory:", read_only: bool = False):
        self._lock = threading.RLock()
        self.read_only = read_only
        self._file_lock: Lock | None = None
        if read_only:
            p = Path(path).resolve()
            if not p.exists():
                raise FileNotFoundError(p)
            self.db = sqlite3.connect(p.as_uri() + "?mode=ro", uri=True, check_same_thread=False, timeout=10)
            return
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            # Process-level lock: prevents two bot instances from writing the same DB.
            lock_path = str(path) + ".lock"
            self._file_lock = Lock.acquire(lock_path)
        self.db = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        if path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")  # dashboard can read while the bot writes
        try:
            if path != ":memory:":
                self.db.execute("PRAGMA journal_mode=WAL")
            self._migrate()
        except BaseException:
            # A failed constructor must not leak the connection or process lock.
            from contextlib import suppress

            with suppress(sqlite3.Error):
                self.db.rollback()
            with suppress(sqlite3.Error):
                self.db.close()
            if self._file_lock is not None:
                with suppress(Exception):
                    self._file_lock.release()
                self._file_lock = None
            raise

    def _ensure_base_schema(self) -> None:
        """Create or upgrade the base tables inside the active migration transaction."""
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT, mode TEXT, symbol TEXT, side TEXT, qty REAL, price REAL,
                quote REAL, reason TEXT, pnl_quote REAL, order_id TEXT
            )
            """
        )
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_trades_ts ON trades(ts)")
        self.db.execute("CREATE TABLE IF NOT EXISTS state (k TEXT PRIMARY KEY, v TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS equity (ts TEXT PRIMARY KEY, equity REAL, price REAL)")

        trade_columns = {row[1] for row in self.db.execute("PRAGMA table_info(trades)")}
        if "event_key" not in trade_columns:
            self.db.execute("ALTER TABLE trades ADD COLUMN event_key TEXT")

        self.db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_trades_event_key ON trades(event_key) WHERE event_key IS NOT NULL"
        )

    @staticmethod
    def _parse_version(version: str) -> int:
        try:
            v = int(version)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid schema version {version!r}: must be an integer string") from exc
        if v < 0:
            raise ValueError(f"invalid schema version {version!r}: must be non-negative")
        return v

    @staticmethod
    def _split_sql(sql: str) -> list[str]:
        """Split a SQL script into individual non-empty statements."""
        stmts: list[str] = []
        buf: list[str] = []
        for line in sql.splitlines(keepends=True):
            buf.append(line)
            candidate = "".join(buf).strip()
            if candidate and sqlite3.complete_statement(candidate):
                stmts.append(candidate)
                buf.clear()
        trailing = "".join(buf).strip()
        if trailing:
            stmts.append(trailing)
        return stmts

    @classmethod
    def _validate_migrations(cls, migrations: tuple[tuple[str, str, str, str | None, str], ...]) -> None:
        """Validate migration chain continuity, uniqueness, and numeric ordering."""
        seen_to: set[int] = set()
        expected_from = 0
        for from_v, to_v, _fwd, _rb, desc in migrations:
            fv = cls._parse_version(from_v)
            tv = cls._parse_version(to_v)
            if tv <= fv:
                raise ValueError(f"migration {from_v} -> {to_v} ({desc}) must advance version")
            if tv in seen_to:
                raise ValueError(f"duplicate migration target version {to_v}")
            if fv != expected_from:
                raise ValueError(f"disconnected migration chain: expected from_version {expected_from}, got {from_v}")
            seen_to.add(tv)
            expected_from = tv

    def _current_schema_version(self) -> str:
        try:
            rows = self.db.execute("SELECT version FROM schema_versions").fetchall()
        except sqlite3.OperationalError:
            # schema_versions table does not exist yet: this is a fresh/older DB.
            return "0"
        if not rows:
            return "0"
        return str(max(self._parse_version(r[0]) for r in rows))

    def _exec_migration_sql(self, sql: str, now: str) -> None:
        for stmt in self._split_sql(sql):
            if "?" in stmt:
                self.db.execute(stmt, (now,))
            else:
                self.db.execute(stmt)

    def _migrate(self) -> None:
        """Apply pending schema migrations inside one explicit transaction.

        Validates migration chain continuity and SCHEMA_VERSION, then runs
        every pending migration in numeric order. If any statement fails,
        the entire transaction is rolled back.
        """
        self._validate_migrations(MIGRATIONS)
        target_v = self._parse_version(SCHEMA_VERSION)
        current_str = self._current_schema_version()
        current_v = self._parse_version(current_str)
        if current_v > target_v:
            raise RuntimeError(
                f"database schema version {current_str} is newer than supported SCHEMA_VERSION {SCHEMA_VERSION}"
            )
        if current_v == target_v:
            return
        pending = sorted(
            (m for m in MIGRATIONS if current_v < self._parse_version(m[1]) <= target_v),
            key=lambda m: self._parse_version(m[1]),
        )
        if not pending or self._parse_version(pending[0][0]) != current_v:
            raise RuntimeError(f"no contiguous migration path from {current_str} to {SCHEMA_VERSION}")
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S%z")
        with self._lock:
            self.db.execute("BEGIN")
            try:
                self._ensure_base_schema()
                for from_v, to_v, forward_sql, _rollback_sql, description in pending:
                    try:
                        self._exec_migration_sql(forward_sql, now)
                    except sqlite3.Error as exc:
                        raise RuntimeError(
                            f"schema migration {from_v} -> {to_v} ({description}) failed: {exc}"
                        ) from exc
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise

    def rollback_to(self, to_version: str) -> None:
        """Roll the schema back to ``to_version`` by applying rollback SQL.

        Only migrations that declare a rollback SQL can be reversed. Raises
        ``ValueError`` when the target version is unknown or a needed rollback
        is missing. Runs inside a single explicit transaction.
        """
        self._validate_migrations(MIGRATIONS)
        target_v = self._parse_version(to_version)
        current_str = self._current_schema_version()
        current_v = self._parse_version(current_str)
        if target_v >= current_v:
            raise ValueError(f"target {to_version} is not below current {current_str}")
        by_to = {self._parse_version(m[1]): m for m in MIGRATIONS}
        versions: list[int] = []
        v = current_v
        while v > target_v:
            if v not in by_to:
                raise ValueError(f"no migration record for version {v}; cannot roll back")
            versions.append(v)
            v = self._parse_version(by_to[v][0])
        if v != target_v:
            raise ValueError(f"cannot roll back cleanly to {to_version}; chain lands on {v}")
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S%z")
        with self._lock:
            self.db.execute("BEGIN")
            try:
                for ver in versions:
                    m = by_to[ver]
                    rollback_sql = m[3]
                    if rollback_sql is None:
                        raise ValueError(f"version {m[1]} ({m[4]}) has no rollback SQL; cannot roll back past it")
                    self._exec_migration_sql(rollback_sql, now)
                    self.db.execute("DELETE FROM schema_versions WHERE version=?", (m[1],))
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise

    def close(self) -> None:
        """Release the process-level lock and close the database."""
        with self._lock:
            if self._file_lock is not None:
                self._file_lock.release()
                self._file_lock = None
            self.db.close()

    @staticmethod
    def _trade_event_key(row: dict) -> str | None:
        order_id = row.get("order_id")
        if not order_id:
            return None
        return ":".join(str(row.get(key, "")) for key in ("mode", "symbol", "side", "order_id"))

    def log_trade(self, **row) -> None:
        unknown = set(row) - set(TRADE_COLS)
        if unknown:
            raise ValueError(f"unknown trade columns: {sorted(unknown)}")
        cols = [c for c in TRADE_COLS if c in row]
        values = [row[c] for c in cols]
        event_key = self._trade_event_key(row)
        if event_key is not None:
            cols.append("event_key")
            values.append(event_key)
        sql = f"INSERT OR IGNORE INTO trades ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})"  # noqa: S608 - whitelisted
        with self._lock, self.db:
            self.db.execute(sql, tuple(values))

    def commit_state_and_trade(self, items: dict, trade: dict) -> bool:
        """Atomically persist engine state and one idempotent exchange trade event."""
        unknown = set(trade) - set(TRADE_COLS)
        if unknown:
            raise ValueError(f"unknown trade columns: {sorted(unknown)}")
        cols = [c for c in TRADE_COLS if c in trade]
        values = [trade[c] for c in cols]
        event_key = self._trade_event_key(trade)
        if event_key is not None:
            cols.append("event_key")
            values.append(event_key)
        sql = f"INSERT OR IGNORE INTO trades ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})"  # noqa: S608 - whitelisted
        with self._lock, self.db:
            cur = self.db.execute(sql, tuple(values))
            if cur.rowcount == 0:
                return False
            self.db.executemany(
                "INSERT OR REPLACE INTO state (k, v) VALUES (?, ?)",
                [(key, json.dumps(value)) for key, value in items.items()],
            )
        return True

    def trades(self, limit: int | None = None) -> list[dict]:
        with self._lock:
            if limit:
                cur = self.db.execute(
                    "SELECT * FROM (SELECT * FROM trades ORDER BY id DESC LIMIT ?) ORDER BY id", (limit,)
                )
            else:
                cur = self.db.execute("SELECT * FROM trades ORDER BY id")
            names = [d[0] for d in cur.description]
            return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]

    def get(self, key: str, default=None):
        with self._lock:
            row = self.db.execute("SELECT v FROM state WHERE k=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key: str, value) -> None:
        self.put_many({key: value})

    def put_many(self, items: dict) -> None:
        """Write several keys in ONE transaction (all or nothing)."""
        with self._lock, self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO state (k, v) VALUES (?, ?)", [(k, json.dumps(v)) for k, v in items.items()]
            )

    def delete(self, key: str) -> None:
        with self._lock, self.db:
            self.db.execute("DELETE FROM state WHERE k=?", (key,))

    def log_equity(self, ts: str, equity: float, price: float) -> None:
        with self._lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO equity (ts, equity, price) VALUES (?, ?, ?)", (ts, equity, price))

    def equity_series(self, limit: int = 2000) -> list[dict]:
        with self._lock:
            rows = self.db.execute(
                "SELECT ts, equity, price FROM (SELECT * FROM equity ORDER BY ts DESC LIMIT ?) ORDER BY ts",
                (limit,),
            ).fetchall()
        return [{"ts": t, "equity": e, "price": p} for t, e, p in rows]
