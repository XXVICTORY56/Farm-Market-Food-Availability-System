"""Validation for the assistant's optional read-only SQL tool.

Defence in depth - a query is executed only if ALL of these hold:
  1. a single SELECT / WITH statement (no ';', no comments)
  2. no write / DDL / locking / file / sleep keywords outside string literals
  3. every table it reads is on the allow-list (views + non-personal tables)
  4. a LIMIT (max 100 rows) is enforced
and it then runs on the least-privilege farm_assistant account inside a
READ ONLY transaction (see db.readonly_cursor).
"""
from __future__ import annotations

import re

ALLOWED_TABLES = {
    "v_lot_stock", "v_expected_harvest", "v_request_progress", "v_delivery_discrepancies",
    "emirates", "units", "unitconversions", "crops", "markets", "farms", "cropcycles", "harvestlots",
    "stockmovements", "marketrequests", "allocations", "deliveryreceipts", "requeststatushistory",
}
MAX_ROWS = 100

_FORBIDDEN = re.compile(
    r"\b(insert|update|delete|replace|merge|drop|alter|create|truncate|rename|grant|revoke|call|do|handler|"
    r"load|outfile|dumpfile|into|set|lock|unlock|execute|prepare|deallocate|shutdown|kill|sleep|benchmark|"
    r"get_lock|release_lock|load_file|sys_exec|information_schema|mysql|performance_schema|sys)\b",
    re.IGNORECASE,
)
_STRING = re.compile(r"'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.)*\"")
_TABLE_REF = re.compile(r"\b(?:from|join)\s+(`?[\w.]+`?)", re.IGNORECASE)
_CTE_NAME = re.compile(r"(?:\bwith\b|,)\s*(\w+)\s+as\s*\(", re.IGNORECASE)
_LIMIT = re.compile(r"\blimit\s+(\d+)(\s*,\s*(\d+))?\s*$", re.IGNORECASE)


class UnsafeQuery(ValueError):
    pass


def validate_select(sql: str) -> str:
    """Return a safe, LIMITed version of the query, or raise UnsafeQuery with a reason."""
    if not sql or not sql.strip():
        raise UnsafeQuery("Empty query.")
    q = sql.strip().rstrip(";").strip()
    if len(q) > 2000:
        raise UnsafeQuery("Query is too long.")
    no_strings = _STRING.sub("''", q)
    if ";" in no_strings:
        raise UnsafeQuery("Only one statement is allowed.")
    if "--" in no_strings or "/*" in no_strings or "#" in no_strings:
        raise UnsafeQuery("SQL comments are not allowed.")
    if not re.match(r"(?is)^\s*(select|with)\b", no_strings):
        raise UnsafeQuery("Only SELECT queries are allowed.")
    bad = _FORBIDDEN.search(no_strings)
    if bad:
        raise UnsafeQuery(f"Keyword '{bad.group(1).upper()}' is not allowed in assistant queries.")
    if re.search(r"\bfor\s+(update|share)\b|\block\s+in\s+share\s+mode\b", no_strings, re.IGNORECASE):
        raise UnsafeQuery("Locking reads are not allowed.")

    ctes = {m.group(1).lower() for m in _CTE_NAME.finditer(no_strings)}
    tables = [t.strip("`").lower() for t in _TABLE_REF.findall(no_strings)]
    if not tables:
        raise UnsafeQuery("The query must read from an allowed table or view.")
    for t in tables:
        name = t.split(".")[-1]
        if "." in t and t.split(".")[0] != "farm_market":
            raise UnsafeQuery(f"Table '{t}' is not allowed.")
        if name not in ALLOWED_TABLES and name not in ctes:
            raise UnsafeQuery(f"Table '{t}' is not available to the assistant.")

    m = _LIMIT.search(q)
    if m:
        n = int(m.group(3) or m.group(1))
        if n > MAX_ROWS:
            q = q[: m.start()] + f"LIMIT {MAX_ROWS}"
    else:
        q = f"{q} LIMIT {MAX_ROWS}"
    return q
