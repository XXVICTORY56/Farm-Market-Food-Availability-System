"""Create and populate the farm_market database from sql/farm_market.sql.

Equivalent to opening the script in MySQL Workbench and pressing Ctrl+Shift+Enter.
Uses the admin credentials from .env (DB_HOST, DB_PORT, DB_ADMIN_USER, DB_ADMIN_PASSWORD).

    python setup_db.py            # build the database (DROPS any existing farm_market!)
    python setup_db.py --no-user  # skip creating the read-only assistant account
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import mysql.connector

from farm_market.config import settings

SCRIPT = Path(__file__).resolve().parent / "sql" / "farm_market.sql"


def split_statements(sql: str) -> list[str]:
    """Split a MySQL script into statements, honouring DELIMITER blocks and quotes."""
    statements: list[str] = []
    delimiter = ";"
    buf: list[str] = []
    for line in sql.splitlines():
        stripped = line.strip()
        m = re.match(r"(?i)^DELIMITER\s+(\S+)\s*$", stripped)
        if m:
            delimiter = m.group(1)
            continue
        if not buf and (stripped.startswith("--") or not stripped):
            continue
        buf.append(line)
        if stripped.endswith(delimiter):
            text = "\n".join(buf).rstrip()
            text = text[: -len(delimiter)].strip()
            if text:
                statements.append(text)
            buf = []
    if "".join(buf).strip():
        statements.append("\n".join(buf).strip())
    return statements


def close_other_sessions(cur) -> None:
    """DROP DATABASE waits for every open connection that uses farm_market (MySQL metadata lock).
    Close those connections first (e.g. a running app.py or an open Workbench tab), and never wait forever."""
    try:
        cur.execute("SET SESSION lock_wait_timeout = 20")
    except mysql.connector.Error:
        pass
    try:
        cur.execute("SELECT id, user, command FROM information_schema.processlist "
                    "WHERE id <> CONNECTION_ID() AND (db = %s OR user = %s)",
                    (settings.db_name, settings.assistant_db_user))
        others = cur.fetchall()
    except mysql.connector.Error:
        return
    for sid, user, command in others:
        try:
            cur.execute(f"KILL {int(sid)}")
            print(f"Closed another connection to {settings.db_name} (id {sid}, user {user}, {command}).")
        except mysql.connector.Error:
            pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-user", action="store_true", help="skip the read-only assistant account")
    args = parser.parse_args()

    statements = split_statements(SCRIPT.read_text(encoding="utf-8"))
    if args.no_user:
        cut = next(i for i, s in enumerate(statements) if "farm_assistant" in s)
        statements = statements[:cut]

    try:
        conn = mysql.connector.connect(host=settings.db_host, port=settings.db_port,
                                       user=settings.db_admin_user, password=settings.db_admin_password,
                                       autocommit=True, charset="utf8mb4")
        print("Database connection successful.")
    except Exception as exc:
        print(f"Database connection failed ({settings.db_host}:{settings.db_port}):", exc)
        return 1
    cur = conn.cursor()
    try:
        close_other_sessions(cur)
        for i, stmt in enumerate(statements, 1):
            try:
                cur.execute(stmt)
                if cur.with_rows:
                    cur.fetchall()
            except mysql.connector.Error as exc:
                print(f"Statement {i} failed: {exc}\n{stmt[:300]}")
                return 1
    finally:
        cur.close()
        conn.close()
    print(f"farm_market database created ({len(statements)} statements).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
