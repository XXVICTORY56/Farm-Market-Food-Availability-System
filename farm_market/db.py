"""Database access: connections, transactions and user-friendly error translation.

Every query in the application goes through these helpers and uses
parameter placeholders (%s) - values are never concatenated into SQL.
"""
from __future__ import annotations

import logging
import re
import threading
from contextlib import contextmanager
from typing import Any, Iterator, Sequence

import mysql.connector  # same connector as Lab 06 (Embedded Programming in Databases)
from mysql.connector import pooling

from .config import settings

log = logging.getLogger(__name__)


class AppError(Exception):
    """An error whose message is safe and meaningful to show in the GUI."""


class NotFound(AppError):
    pass


class PermissionDenied(AppError):
    pass


class ValidationError(AppError):
    pass


# MySQL error numbers -> friendly messages
_FRIENDLY = {
    1062: "That record already exists (duplicate value).",
    1451: "This record is still referenced by other records, so it cannot be removed. Deactivate it instead.",
    1452: "A referenced record (crop, unit, farm, market, ...) does not exist.",
    1048: "A required value is missing.",
    1406: "A value is too long for its field.",
    1264: "A number is out of the allowed range.",
    1292: "A date or number has an invalid format.",
    1366: "A value has the wrong type.",
    3819: "The values break a database rule (for example a negative quantity, an invalid status or invalid dates).",
    1205: "The database is busy (lock wait timeout). Please try again.",
    1213: "Another user changed the same records at the same time. Please try again.",
}


def friendly_error(exc: Exception) -> str:
    """Translate a database exception into a message suitable for end users."""
    if isinstance(exc, AppError):
        return str(exc)
    if isinstance(exc, mysql.connector.Error) and exc.errno in (2002, 2003, 2005, 2006, 2013, 2055, 1045, 1049):
        return "The database is unavailable right now. Check that MySQL is running and the settings in .env are correct."
    if isinstance(exc, mysql.connector.Error) and exc.errno is not None:
        code = exc.errno
        msg = str(exc.msg or "")
        if code == 1644 or "BR:" in msg:  # SIGNAL from our business-rule triggers
            return msg.split("BR:", 1)[-1].strip() or "A business rule was violated."
        m = re.search(r"check constraint\s+['\"`]?(\w+)", msg, re.IGNORECASE)
        if code == 3819 or m:
            return _CHECK_HINTS.get(m.group(1) if m else "", _FRIENDLY[3819])
        if code in _FRIENDLY:
            return _FRIENDLY[code]
    log.exception("Unexpected database error", exc_info=exc)
    return "Something went wrong while saving. No changes were made."


_CHECK_HINTS = {
    "ck_hl_qty": "Harvested quantity must be greater than zero.",
    "ck_hl_dates": "The sell-by date cannot be before the harvest date.",
    "ck_cc_dates": "The expected harvest date cannot be before the planting date.",
    "ck_cc_qty": "Expected quantity cannot be negative.",
    "ck_mr_qty": "Requested quantity must be greater than zero.",
    "ck_al_qty": "Allocated quantity must be greater than zero.",
    "ck_dr_qty": "Received quantity must be between zero and the allocated quantity.",
    "ck_dr_reason": "Please give a reason for the difference between allocated and received quantity.",
    "ck_sm_reason": "A reason is required for this stock movement.",
    "ck_sm_signs": "This stock change is not valid (quantities have the wrong sign).",
    "ck_users_market": "Market buyers must belong to a market; other roles must not.",
    "ck_hli_size": "Image is too large (maximum 5 MB).",
}


_pool = None        # connection pool, switched on by enable_pool() when the web app starts
_pool_size = 0      # 0 = no pool (tests and scripts open a new connection each time)
_pool_lock = threading.Lock()


def enable_pool(size: int = 5) -> None:
    """Reuse a few open connections instead of opening a new one for every query.

    Opening a MySQL connection can take a second or more on some Windows machines,
    and one page runs several queries, so the GUI turns this on at start-up.
    """
    global _pool_size
    _pool_size = size
    try:
        _connect().close()  # open the pool now, so the first click is fast too
    except mysql.connector.Error:
        pass  # MySQL not running yet - the pool is created on the first successful request


def _connect(user: str | None = None, password: str | None = None):
    """Open a connection exactly as in Lab 06: mysql.connector.connect(host, user, password, database)."""
    global _pool
    config = dict(
        host=settings.db_host,
        port=settings.db_port,
        user=user or settings.db_user,
        password=settings.db_password if password is None else password,
        database=settings.db_name,
        charset="utf8mb4",
        autocommit=False,
        connection_timeout=5,
    )
    if _pool_size and user is None and password is None:
        with _pool_lock:
            if _pool is None:
                _pool = pooling.MySQLConnectionPool(pool_name="farm_market", pool_size=_pool_size,
                                                    pool_reset_session=True, **config)
        try:
            conn = _pool.get_connection()  # conn.close() gives the connection back to the pool
        except mysql.connector.errors.PoolError:
            conn = None  # all pooled connections are busy - open a normal one below
        if conn is not None:
            conn.rollback()  # start clean, so the next read sees the latest committed data
            return conn
    return mysql.connector.connect(**config)


def _begin(conn, **options) -> None:
    """Explicit START TRANSACTION (never rely on the server's autocommit default)."""
    if conn.in_transaction:
        conn.rollback()
    conn.start_transaction(**options)


def _cursor(conn):
    # dictionary=True -> rows are dicts (row["lot_code"]); buffered=True -> results are fetched at once
    return conn.cursor(dictionary=True, buffered=True)


@contextmanager
def transaction() -> Iterator[Any]:
    """Run several statements atomically: commit on success, roll back on any error."""
    conn = _connect()
    cur = None
    try:
        # READ COMMITTED: each read after a row lock (SELECT ... FOR UPDATE) sees the latest committed stock.
        _begin(conn, isolation_level="READ COMMITTED")
        cur = _cursor(conn)
        yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        if cur is not None:
            cur.close()
        conn.close()


def query(sql: str, params: Sequence[Any] | None = None) -> list[dict]:
    """Run one parameterized SELECT and return all rows."""
    conn = _connect()
    try:
        cur = _cursor(conn)
        cur.execute(sql, tuple(params or ()))
        rows = list(cur.fetchall())
        cur.close()
        return rows
    finally:
        try:
            conn.rollback()  # end the read so a reused (pooled) connection never sees old data
        except mysql.connector.Error:
            pass
        conn.close()


def query_one(sql: str, params: Sequence[Any] | None = None) -> dict | None:
    rows = query(sql, params)
    return rows[0] if rows else None


@contextmanager
def readonly_cursor() -> Iterator[Any]:
    """Cursor for the assistant: least-privilege account + READ ONLY transaction.

    Falls back to the application account (still inside a READ ONLY
    transaction) if the dedicated account has not been created.
    """
    try:
        conn = _connect(settings.assistant_db_user, settings.assistant_db_password)
    except mysql.connector.Error:
        conn = _connect()
    cur = None
    try:
        _begin(conn, readonly=True)
        cur = _cursor(conn)
        try:
            cur.execute("SET SESSION max_execution_time = 5000")
        except mysql.connector.Error:
            pass  # not supported by every MySQL-compatible server
        yield cur
    finally:
        if cur is not None:
            cur.close()
        try:
            conn.rollback()  # read-only: nothing to keep
        except mysql.connector.Error:
            pass
        conn.close()


def ping() -> bool:
    try:
        query("SELECT 1 AS ok")
        return True
    except Exception:
        return False
