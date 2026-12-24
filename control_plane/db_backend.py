"""
Unified database backend abstraction for Fereld.

Supports:
- PostgreSQL via psycopg_pool.ConnectionPool (production / HA mode)
- SQLite via sqlite3 with WAL mode (lightweight / local trusted mode)

Both backends expose a consistent cursor/row interface where rows support
dict-style key lookup (`row["col"]`) and `.keys()`, and `?` parameter
placeholders are safely translated to `%s` for PostgreSQL outside string literals.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Iterator, Optional, Sequence, Tuple

from . import config

try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    HAS_PSYCOPG = True
except ImportError:  # pragma: no cover - optional dependency in minimal installs
    psycopg = None  # type: ignore
    dict_row = None  # type: ignore
    ConnectionPool = None  # type: ignore
    HAS_PSYCOPG = False


_POOL_LOCK = threading.Lock()
_PG_POOLS: dict[str, Any] = {}


def get_database_url() -> str:
    return (getattr(config, "DATABASE_URL", "") or os.getenv("FERELD_DATABASE_URL", "")).strip()


def is_postgres(db_url: Optional[str] = None) -> bool:
    url = (db_url if db_url is not None else get_database_url()).lower()
    return url.startswith("postgresql://") or url.startswith("postgres://")


def _translate_qmarks_to_pg(sql: str) -> str:
    """Replaces SQLite `?` placeholders with PostgreSQL `%s` outside string literals."""
    out: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'" and not in_double:
            if in_single and i + 1 < n and sql[i + 1] == "'":
                out.append("''")
                i += 2
                continue
            in_single = not in_single
            out.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            out.append(ch)
        elif ch == "?" and not in_single and not in_double:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _get_pg_pool(dsn: str) -> Any:
    if not HAS_PSYCOPG:
        raise RuntimeError(
            "PostgreSQL backend requested via FERELD_DATABASE_URL, "
            "but psycopg[binary,pool] is not installed."
        )
    with _POOL_LOCK:
        pool = _PG_POOLS.get(dsn)
        if pool is None or getattr(pool, "closed", False):
            min_size = int(os.getenv("FERELD_PG_POOL_MIN", "2"))
            max_size = int(os.getenv("FERELD_PG_POOL_MAX", "20"))
            timeout = float(os.getenv("FERELD_PG_POOL_TIMEOUT", "15.0"))
            pool = ConnectionPool(
                conninfo=dsn,
                min_size=min_size,
                max_size=max_size,
                timeout=timeout,
                check=ConnectionPool.check_connection,
                kwargs={"row_factory": dict_row},
                open=True,
            )
            _PG_POOLS[dsn] = pool
        return pool


def close_all_pools() -> None:
    with _POOL_LOCK:
        for pool in list(_PG_POOLS.values()):
            try:
                pool.close()
            except Exception:
                pass
        _PG_POOLS.clear()


class UnifiedCursor:
    """Wraps sqlite3.Cursor or psycopg.Cursor with uniform execute semantics."""

    def __init__(self, raw_cursor: Any, pg: bool):
        self._cur = raw_cursor
        self._pg = pg

    def execute(self, sql: str, params: Optional[Sequence[Any]] = None) -> "UnifiedCursor":
        query = _translate_qmarks_to_pg(sql) if (self._pg and isinstance(sql, str)) else sql
        if params is None:
            self._cur.execute(query)
        else:
            self._cur.execute(query, tuple(params))
        return self

    def executemany(self, sql: str, seq_of_params: Sequence[Sequence[Any]]) -> "UnifiedCursor":
        query = _translate_qmarks_to_pg(sql) if (self._pg and isinstance(sql, str)) else sql
        self._cur.executemany(query, seq_of_params)
        return self

    def fetchone(self) -> Any:
        return self._cur.fetchone()

    def fetchall(self) -> list[Any]:
        return self._cur.fetchall()

    @property
    def rowcount(self) -> int:
        return self._cur.rowcount

    @property
    def lastrowid(self) -> Optional[int]:
        return getattr(self._cur, "lastrowid", None)

    def __iter__(self):
        return iter(self._cur)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def close(self) -> None:
        try:
            self._cur.close()
        except Exception:
            pass


class UnifiedConnection:
    """Wraps a SQLite connection or a pooled PostgreSQL connection."""

    def __init__(self, raw_conn: Any, pg: bool, pool: Any = None):
        self._conn = raw_conn
        self.is_postgres = pg
        self._pool = pool
        self._closed = False

    def cursor(self) -> UnifiedCursor:
        return UnifiedCursor(self._conn.cursor(), self.is_postgres)

    def execute(self, sql: str, params: Optional[Sequence[Any]] = None) -> UnifiedCursor:
        cur = self.cursor()
        return cur.execute(sql, params)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._pool is not None:
            try:
                if not self._conn.closed:
                    try:
                        self._conn.rollback()
                    except Exception:
                        pass
            finally:
                self._pool.putconn(self._conn)
        else:
            self._conn.close()

    def __enter__(self) -> "UnifiedConnection":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if exc_type is not None:
                try:
                    self.rollback()
                except Exception:
                    pass
            else:
                try:
                    self.commit()
                except Exception:
                    try:
                        self.rollback()
                    except Exception:
                        pass
                    raise
        finally:
            self.close()


def get_db() -> UnifiedConnection:
    """Returns a UnifiedConnection for PostgreSQL (pooled) or SQLite."""
    db_url = get_database_url()
    if is_postgres(db_url):
        pool = _get_pg_pool(db_url)
        raw_conn = pool.getconn()
        return UnifiedConnection(raw_conn, pg=True, pool=pool)

    conn = sqlite3.connect(str(config.DB_PATH), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=15000;")
    except sqlite3.Error:
        conn.close()
        raise
    return UnifiedConnection(conn, pg=False, pool=None)


@contextmanager
def db_transaction(immediate: bool = False) -> Iterator[Tuple[UnifiedConnection, UnifiedCursor]]:
    """
    Context manager providing an atomic transaction on either PostgreSQL or SQLite.
    When `immediate=True` on SQLite, acquires a RESERVED write lock upfront (`BEGIN IMMEDIATE`)
    so concurrent workers/threads serialize cleanly without SQLITE_BUSY write-upgrade deadlocks.
    """
    conn = get_db()
    cur = conn.cursor()
    try:
        if not conn.is_postgres and immediate:
            cur.execute("BEGIN IMMEDIATE")
        yield conn, cur
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        cur.close()
        conn.close()


def get_pool_stats() -> dict[str, Any]:
    """Returns live pool metrics for PostgreSQL or SQLite backend info."""
    db_url = get_database_url()
    if is_postgres(db_url):
        pool = _PG_POOLS.get(db_url)
        if pool is not None:
            try:
                return {"backend": "postgres", **pool.get_stats()}
            except Exception:
                pass
        return {"backend": "postgres", "status": "uninitialized"}
    return {"backend": "sqlite", "db_path": str(config.DB_PATH)}
