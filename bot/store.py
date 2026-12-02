"""SQLite persistence: trade journal + bot state (survives restarts)."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

from .lock import Lock

TRADE_COLS = ("ts", "mode", "symbol", "side", "qty", "price", "quote", "reason", "pnl_quote", "order_id")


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
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_trades_event_key "
            "ON trades(event_key) WHERE event_key IS NOT NULL"
        )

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
