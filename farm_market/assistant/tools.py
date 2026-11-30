"""Approved, read-only tools for the LangChain assistant.

Each tool runs fixed, parameterized SQL on the read-only connection and returns
{"summary": str, "rows": [...]} so the GUI can show the supporting records.
Names (crop, farm, market) are resolved to IDs; if a name matches several
records the tool returns {"ambiguous": [...]} so the assistant asks the user.
"""
from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal

from ..db import readonly_cursor
from .sql_guard import UnsafeQuery, validate_select

MAX_ROWS = 50
STATUSES = ("OPEN", "PARTIALLY_ALLOCATED", "ALLOCATED", "PARTIALLY_FULFILLED", "FULFILLED", "CLOSED", "CANCELLED")


def _jsonable(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()
    if isinstance(v, (bytes, bytearray)):
        return "<binary>"
    return v


def _rows(cur, sql: str, params=()) -> list[dict]:
    cur.execute(sql, params)
    out = []
    for r in cur.fetchmany(MAX_ROWS):
        out.append({k: _jsonable(v) for k, v in r.items()})
    return out


def _resolve(cur, kind: str, name: str | None):
    """Return (id, None) / (None, None) if no name given / (None, error-dict) if unknown or ambiguous."""
    if not name:
        return None, None
    table, id_col, name_col = {"crop": ("Crops", "crop_id", "crop_name"),
                               "farm": ("Farms", "farm_id", "farm_name"),
                               "market": ("Markets", "market_id", "market_name")}[kind]
    cur.execute(f"SELECT {id_col} AS id, {name_col} AS name FROM {table} WHERE LOWER({name_col}) = LOWER(%s)", (name,))
    exact = cur.fetchall()
    if len(exact) == 1:
        return exact[0]["id"], None
    cur.execute(f"SELECT {id_col} AS id, {name_col} AS name FROM {table} WHERE {name_col} LIKE %s ORDER BY {name_col}",
                (f"%{name}%",))
    found = cur.fetchall()
    if len(found) == 1:
        return found[0]["id"], None
    if not found:  # "tomatoes" -> "tomato", "dates" -> "date"
        for variant in (name[:-2] if name.lower().endswith("es") else None, name[:-1] if name.lower().endswith("s") else None):
            if variant and len(variant) > 2:
                cur.execute(f"SELECT {id_col} AS id FROM {table} WHERE {name_col} LIKE %s", (f"%{variant}%",))
                hits = cur.fetchall()
                if len(hits) == 1:
                    return hits[0]["id"], None
    if not found:
        cur.execute(f"SELECT {name_col} AS name FROM {table} ORDER BY {name_col}")
        return None, {"error": f"No {kind} named '{name}'.", "known_values": [r["name"] for r in cur.fetchall()]}
    return None, {"ambiguous": f"'{name}' matches several {kind}s. Ask the user which one.",
                  "candidates": [r["name"] for r in found]}


def _emirate(cur, value: str | None):
    if not value:
        return None, None
    cur.execute("SELECT emirate_code FROM Emirates WHERE LOWER(emirate_code) = LOWER(%s) OR LOWER(emirate_name) = LOWER(%s)",
                (value, value))
    row = cur.fetchone()
    if row:
        return row["emirate_code"], None
    cur.execute("SELECT emirate_name FROM Emirates ORDER BY emirate_name")
    return None, {"error": f"Unknown emirate '{value}'.", "known_values": [r["emirate_name"] for r in cur.fetchall()]}


# ---------------------------------------------------------------- tools
def search_available_produce(crop: str | None = None, emirate: str | None = None,
                             min_quantity: float | None = None) -> dict:
    """Find harvest lots with unreserved (available) stock that is not past its sell-by date.
    Optional filters: crop name, emirate (name or code), minimum available quantity (in the lot's unit)."""
    with readonly_cursor() as cur:
        crop_id, err = _resolve(cur, "crop", crop)
        if err:
            return err
        em, err = _emirate(cur, emirate)
        if err:
            return err
        sql = ("SELECT lot_code, crop_name, farm_name, emirate_name, available, reserved, on_hand, unit_code, "
               "harvest_date, sell_by_date, quality_grade FROM v_lot_stock WHERE is_active = TRUE AND available > 0 "
               "AND (sell_by_date IS NULL OR sell_by_date >= CURDATE())")
        params: list = []
        if crop_id:
            sql += " AND crop_id = %s"
            params.append(crop_id)
        if em:
            sql += " AND emirate_code = %s"
            params.append(em)
        if min_quantity is not None:
            sql += " AND available >= %s"
            params.append(min_quantity)
        rows = _rows(cur, sql + " ORDER BY crop_name, available DESC", params)
    totals: dict = {}
    for r in rows:
        key = (r["crop_name"], r["unit_code"])
        totals[key] = totals.get(key, 0) + r["available"]
    summary = "; ".join(f"{c}: {round(t, 3)} {u} available" for (c, u), t in totals.items()) or "No available stock found."
    return {"summary": summary, "rows": rows}


def get_request_status(request_id: int) -> dict:
    """Status and progress of one market request by its number, including its allocations and receipts.
    Quantities are in the request's unit."""
    with readonly_cursor() as cur:
        req = _rows(cur, "SELECT * FROM v_request_progress WHERE request_id = %s", (request_id,))
        if not req:
            return {"error": f"There is no market request #{request_id}."}
        allocs = _rows(cur, "SELECT a.allocation_id, hl.lot_code, a.quantity, a.unit_code, a.quantity_in_request_unit, "
                            "a.status, dr.received_quantity, dr.discrepancy_quantity, dr.discrepancy_reason "
                            "FROM Allocations a JOIN HarvestLots hl ON hl.lot_id = a.lot_id "
                            "LEFT JOIN DeliveryReceipts dr ON dr.allocation_id = a.allocation_id "
                            "WHERE a.request_id = %s ORDER BY a.allocation_id", (request_id,))
    r = req[0]
    summary = (f"Request #{request_id} ({r['market_name']}, {r['crop_name']}): status {r['status']}; requested "
               f"{r['requested_quantity']} {r['unit_code']}, reserved {r['reserved_quantity']}, received "
               f"{r['received_quantity']}, outstanding {r['outstanding_quantity']}.")
    return {"summary": summary, "rows": req + allocs}


def list_market_requests(market: str | None = None, status: str | None = None, crop: str | None = None) -> dict:
    """List market requests with progress. Optional filters: market name, status
    (OPEN, PARTIALLY_ALLOCATED, ALLOCATED, PARTIALLY_FULFILLED, FULFILLED, CLOSED, CANCELLED), crop name."""
    if status and status.upper() not in STATUSES:
        return {"error": f"Unknown status '{status}'.", "known_values": list(STATUSES)}
    with readonly_cursor() as cur:
        market_id, err = _resolve(cur, "market", market)
        if err:
            return err
        crop_id, err = _resolve(cur, "crop", crop)
        if err:
            return err
        sql = ("SELECT request_id, market_name, crop_name, requested_quantity, unit_code, reserved_quantity, "
               "received_quantity, outstanding_quantity, needed_by_date, status FROM v_request_progress WHERE 1 = 1")
        params: list = []
        for col, val in (("market_id", market_id), ("crop_id", crop_id), ("status", status.upper() if status else None)):
            if val:
                sql += f" AND {col} = %s"
                params.append(val)
        rows = _rows(cur, sql + " ORDER BY needed_by_date", params)
    return {"summary": f"{len(rows)} request(s) found.", "rows": rows}


def farm_stock_summary(farm: str | None = None, crop: str | None = None) -> dict:
    """Per farm and crop: stock on hand, reserved, available, and EXPECTED (forecast) harvest - reported separately.
    Expected harvest is a forecast and is never part of available stock."""
    with readonly_cursor() as cur:
        farm_id, err = _resolve(cur, "farm", farm)
        if err:
            return err
        crop_id, err = _resolve(cur, "crop", crop)
        if err:
            return err
        where, params = " WHERE is_active = TRUE", []
        ewhere, eparams = " WHERE 1 = 1", []
        if farm_id:
            where += " AND farm_id = %s"; params.append(farm_id)
            ewhere += " AND farm_id = %s"; eparams.append(farm_id)
        if crop_id:
            where += " AND crop_id = %s"; params.append(crop_id)
            ewhere += " AND crop_id = %s"; eparams.append(crop_id)
        stock = _rows(cur, "SELECT farm_name, crop_name, unit_code, SUM(on_hand) AS on_hand, SUM(reserved) AS reserved, "
                           f"SUM(available) AS available FROM v_lot_stock{where} GROUP BY farm_name, crop_name, unit_code "
                           "ORDER BY farm_name, crop_name", params)
        expected = _rows(cur, "SELECT farm_name, crop_name, expected_unit, SUM(expected_quantity) AS expected_quantity, "
                              f"MIN(expected_harvest_date) AS next_expected_date FROM v_expected_harvest{ewhere} "
                              "GROUP BY farm_name, crop_name, expected_unit ORDER BY farm_name, crop_name", eparams)
    return {"summary": f"{len(stock)} stock line(s), {len(expected)} expected-harvest line(s) (forecast, not stock).",
            "rows": [dict(r, kind="current stock") for r in stock] + [dict(r, kind="expected harvest (forecast)") for r in expected]}


def delivery_discrepancies(market: str | None = None) -> dict:
    """Deliveries where the received quantity differed from the allocated quantity, with reasons."""
    with readonly_cursor() as cur:
        market_id, err = _resolve(cur, "market", market)
        if err:
            return err
        sql = "SELECT * FROM v_delivery_discrepancies"
        params: list = []
        if market_id:
            cur.execute("SELECT market_name FROM Markets WHERE market_id = %s", (market_id,))
            sql += " WHERE market_name = %s"
            params.append(cur.fetchone()["market_name"])
        rows = _rows(cur, sql + " ORDER BY received_at DESC", params)
    return {"summary": f"{len(rows)} delivery discrepancy record(s).", "rows": rows}


def produce_losses(crop: str | None = None, farm: str | None = None) -> dict:
    """Recorded losses (at the farm and in transit) per lot, with reasons and dates."""
    with readonly_cursor() as cur:
        crop_id, err = _resolve(cur, "crop", crop)
        if err:
            return err
        farm_id, err = _resolve(cur, "farm", farm)
        if err:
            return err
        sql = ("SELECT hl.lot_code, c.crop_name, f.farm_name, sm.movement_type, -sm.on_hand_delta AS quantity_lost, "
               "sm.unit_code, sm.reason, sm.movement_date FROM StockMovements sm JOIN HarvestLots hl ON hl.lot_id = sm.lot_id "
               "JOIN Crops c ON c.crop_id = hl.crop_id JOIN CropCycles cc ON cc.cycle_id = hl.cycle_id "
               "JOIN Farms f ON f.farm_id = cc.farm_id WHERE sm.movement_type IN ('LOSS', 'TRANSIT_LOSS')")
        params: list = []
        if crop_id:
            sql += " AND hl.crop_id = %s"; params.append(crop_id)
        if farm_id:
            sql += " AND f.farm_id = %s"; params.append(farm_id)
        rows = _rows(cur, sql + " ORDER BY sm.movement_date DESC", params)
    return {"summary": f"{len(rows)} loss record(s).", "rows": rows}


def list_reference_data(kind: str) -> dict:
    """List reference values. kind is one of: crops, units, markets, farms, emirates, conversions."""
    sql = {"crops": "SELECT crop_name, category, default_unit FROM Crops WHERE is_active = TRUE ORDER BY crop_name",
           "units": "SELECT unit_code, unit_name, unit_type FROM Units WHERE is_active = TRUE ORDER BY unit_code",
           "markets": "SELECT market_name, emirate_code, area FROM Markets WHERE is_active = TRUE ORDER BY market_name",
           "farms": "SELECT farm_name, emirate_code, area FROM Farms WHERE is_active = TRUE ORDER BY farm_name",
           "emirates": "SELECT emirate_code, emirate_name FROM Emirates ORDER BY emirate_name",
           "conversions": "SELECT from_unit, to_unit, factor FROM UnitConversions ORDER BY from_unit"}.get((kind or "").lower())
    if not sql:
        return {"error": "kind must be one of crops, units, markets, farms, emirates, conversions."}
    with readonly_cursor() as cur:
        rows = _rows(cur, sql)
    return {"summary": f"{len(rows)} {kind}.", "rows": rows}


def run_readonly_sql(query: str) -> dict:
    """LAST RESORT for questions the other tools cannot answer. Runs ONE validated MySQL SELECT on the
    views v_lot_stock, v_request_progress, v_expected_harvest, v_delivery_discrepancies or tables Crops, Units,
    UnitConversions, Markets, Farms, Emirates, CropCycles, HarvestLots, StockMovements, MarketRequests,
    Allocations, DeliveryReceipts, RequestStatusHistory. Writes are rejected; at most 100 rows are returned."""
    try:
        safe = validate_select(query)
    except UnsafeQuery as exc:
        return {"error": f"Query rejected: {exc}"}
    try:
        with readonly_cursor() as cur:
            rows = _rows(cur, safe)
    except Exception:  # never expose raw database errors to the model or the user
        return {"error": "The query could not be run. Check table and column names."}
    return {"summary": f"{len(rows)} row(s).", "rows": rows, "sql": safe}


def draft_market_request(crop: str, quantity: float, unit: str, needed_by_date: str) -> dict:
    """Prepare a DRAFT market request for the user to review. It is NOT saved: the user must open
    the draft in the request form and press Create to confirm it."""
    with readonly_cursor() as cur:
        crop_id, err = _resolve(cur, "crop", crop)
        if err:
            return err
        cur.execute("SELECT unit_code FROM Units WHERE LOWER(unit_code) = LOWER(%s) AND is_active = TRUE", (unit,))
        u = cur.fetchone()
        if not u:
            cur.execute("SELECT unit_code FROM Units WHERE is_active = TRUE")
            return {"error": f"Unknown unit '{unit}'.", "known_values": [r["unit_code"] for r in cur.fetchall()]}
    try:
        q = float(quantity)
        d = dt.date.fromisoformat(str(needed_by_date))
    except (TypeError, ValueError):
        return {"error": "Quantity must be a number and needed_by_date must be YYYY-MM-DD."}
    if q <= 0:
        return {"error": "Quantity must be greater than zero."}
    if d < dt.date.today():
        return {"error": "The needed-by date cannot be in the past."}
    draft = {"crop_id": crop_id, "requested_quantity": q, "unit_code": u["unit_code"], "needed_by_date": d.isoformat()}
    return {"summary": "Draft prepared - NOT saved. The user must review and confirm it in the request form.",
            "draft": draft, "rows": [draft]}


TOOL_FUNCTIONS = [search_available_produce, get_request_status, list_market_requests, farm_stock_summary,
                  delivery_discrepancies, produce_losses, list_reference_data, run_readonly_sql, draft_market_request]


def tool_result_text(result: dict) -> str:
    """Compact JSON for the model (rows trimmed)."""
    trimmed = dict(result)
    if "rows" in trimmed:
        trimmed["rows"] = trimmed["rows"][:25]
    return json.dumps(trimmed, default=str)
