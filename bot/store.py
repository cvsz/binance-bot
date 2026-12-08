"""SQLite persistence: trade journal + bot state (survives restarts).

Schema versioning: every migration is recorded in the ``schema_versions`` table
with its forward SQL and an optional rollback SQL. Migrations run inside a single
transaction so a failed migration leaves the database unchanged. A rollback
migration can be applied to revert to an earlier version (data loss is possible
and is documented per migration).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path

from .lock import Lock

TRADE_COLS = ("ts", "mode", "symbol", "side", "qty", "price", "quote", "reason", "pnl_quote", "order_id")

# Current schema version. Bump on every breaking schema change and add a
# matching migration entry below.
SCHEMA_VERSION = "1"

# Each migration: (from_version, to_version, forward_sql, rollback_sql, description).
# rollback_sql may be None when the migration cannot be safely reversed.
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
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT, mode TEXT, symbol TEXT, side TEXT, qty REAL, price REAL,
                quote REAL, reason TEXT, pnl_quote REAL, order_id TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_trades_ts ON trades(ts);
            CREATE TABLE IF NOT EXISTS state (k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS equity (ts TEXT PRIMARY KEY, equity REAL, price REAL);
            """
        )
        # Add an idempotency key without rewriting historical rows.
        trade_columns = {row[1] for row in self.db.execute("PRAGMA table_info(trades)")}
        if "event_key" not in trade_columns:
            self.db.execute("ALTER TABLE trades ADD COLUMN event_key TEXT")
        self.db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_trades_event_key ON trades(event_key) WHERE event_key IS NOT NULL"
        )
        self._migrate()

    # ---- schema versioning / migrations -------------------------------------

    def _current_schema_version(self) -> str:
        try:
            row = self.db.execute(
                "SELECT version FROM schema_versions ORDER BY version DESC LIMIT 1"
            ).fetchone()
        except sqlite3.OperationalError:
            # schema_versions table does not exist yet: this is a fresh/older DB.
            return "0"
        return row[0] if row else "0"

    def _migrate(self) -> None:
        """Apply pending schema migrations inside one transaction.

        Runs every migration whose ``from_version`` matches the current version
        and whose ``to_version`` is newer. Each migration is applied in order;
        if any migration fails, the whole transaction is rolled back.
        """
        current = self._current_schema_version()
        # Sort migrations by to_version so they are applied in order.
        pending = [m for m in MIGRATIONS if m[1] > current]
        pending.sort(key=lambda m: m[1])
        if not pending:
            return
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S%z")
        # `now` is internally generated (ISO 8601), safe to interpolate into SQL.
        now_sql = f"'{now}'"
        with self._lock, self.db:
            for from_v, to_v, forward_sql, rollback_sql, description in pending:
                try:
                    self.db.executescript(forward_sql.replace("?", now_sql, 1))
                except sqlite3.Error as exc:
                    # The outer `with self.db` rolls back on exception.
                    raise RuntimeError(
                        f"schema migration {from_v} -> {to_v} ({description}) failed: {exc}"
                    ) from exc

    def rollback_to(self, to_version: str) -> None:
        """Roll the schema back to ``to_version`` by applying rollback SQL.

        Only migrations that declare a rollback SQL can be reversed. Raises
        ``ValueError`` when the target version is unknown or a needed rollback
        is missing. Runs inside a single transaction.
        """
        current = self._current_schema_version()
        if to_version >= current:
            raise ValueError(f"target {to_version} is not below current {current}")
        # Build the chain of migrations to undo: from current down to to_version.
        by_to = {m[1]: m for m in MIGRATIONS}
        versions: list[str] = []
        v = current
        while v > to_version:
            if v not in by_to:
                raise ValueError(f"no migration record for version {v}; cannot roll back")
            versions.append(v)
            # find the from_version of the migration that produced v
            m = by_to[v]
            v = m[0]
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S%z")
        now_sql = f"'{now}'"
        with self._lock, self.db:
            for v in versions:
                m = by_to[v]
                rollback_sql = m[3]
                if rollback_sql is None:
                    raise ValueError(
                        f"version {m[1]} ({m[4]}) has no rollback SQL; cannot roll back past it"
                    )
                self.db.executescript(rollback_sql.replace("?", now_sql, 1))
                self.db.execute("DELETE FROM schema_versions WHERE version=?", (m[1],))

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
