"""SECOND ADVANCED FEATURE - Data analytics and report generation (administrator dashboard).

Three SQL-based analyses, all read-only and built on the existing views:
  1. Supply versus demand per crop
       available stock (v_lot_stock) and expected harvest (v_expected_harvest, forecast)
       against the outstanding quantity of open market requests (v_request_progress).
  2. Request fulfilment and delivery discrepancies per market
       (v_request_progress, DeliveryReceipts, v_delivery_discrepancies).
  3. Produce loss and ageing
       loss per crop from LOSS / TRANSIT_LOSS stock movements, and the available
       lots grouped by days left until their sell-by date.

Units: quantities are only added after converting them to the crop's default unit with a
documented factor from UnitConversions. Rows that cannot be converted are left out and counted
in 'not_comparable' (business rule: never add quantities in different units).

Filters: crop, emirate, date from / date to. Every value is passed as a %s parameter.
"""
from __future__ import annotations

from decimal import Decimal

from ..db import ValidationError, query
from .common import dec, parse_date, to_int

AGEING_BUCKETS = ("Expired", "0-3 days", "4-7 days", "8+ days", "No sell-by date")


def _filters(crop_id=None, emirate=None, date_from=None, date_to=None) -> dict:
    f = {"crop_id": to_int(crop_id, "Crop") if crop_id else None, "emirate": emirate or None,
         "date_from": parse_date(date_from, "From date", required=False),
         "date_to": parse_date(date_to, "To date", required=False)}
    if f["date_from"] and f["date_to"] and f["date_from"] > f["date_to"]:
        raise ValidationError("The 'from' date must be on or before the 'to' date.")
    return f


def _where(f: dict, crop_col: str, emirate_col: str | None, date_col: str | None) -> tuple[str, list]:
    sql, params = "", []
    if f["crop_id"]:
        sql += f" AND {crop_col} = %s"
        params.append(f["crop_id"])
    if f["emirate"] and emirate_col:
        sql += f" AND {emirate_col} = %s"
        params.append(f["emirate"])
    if f["date_from"] and date_col:
        sql += f" AND {date_col} >= %s"
        params.append(f["date_from"])
    if f["date_to"] and date_col:
        sql += f" AND {date_col} <= %s"
        params.append(f["date_to"])
    return sql, params


# ---------------------------------------------------------------- 1. supply vs demand
def supply_vs_demand(**filters) -> dict:
    f = _filters(**filters)
    w_supply, p_supply = _where(f, "s.crop_id", "s.emirate_code", "s.harvest_date")
    supply = query(
        "SELECT c.crop_id, c.crop_name, c.default_unit AS unit, "
        "       SUM(s.available * COALESCE(uc.factor, 1)) AS available "
        "FROM v_lot_stock s JOIN Crops c ON c.crop_id = s.crop_id "
        "LEFT JOIN UnitConversions uc ON uc.from_unit = s.unit_code AND uc.to_unit = c.default_unit "
        "WHERE s.is_active = TRUE AND s.available > 0 "
        "  AND (s.sell_by_date IS NULL OR s.sell_by_date >= CURDATE()) "
        "  AND (s.unit_code = c.default_unit OR uc.factor IS NOT NULL)" + w_supply +
        " GROUP BY c.crop_id, c.crop_name, c.default_unit", p_supply)
    w_exp, p_exp = _where(f, "e.crop_id", "e.emirate_code", "e.expected_harvest_date")
    expected = query(
        "SELECT c.crop_id, c.crop_name, c.default_unit AS unit, "
        "       SUM(e.expected_quantity * COALESCE(uc.factor, 1)) AS expected "
        "FROM v_expected_harvest e JOIN Crops c ON c.crop_id = e.crop_id "
        "LEFT JOIN UnitConversions uc ON uc.from_unit = e.expected_unit AND uc.to_unit = c.default_unit "
        "WHERE (e.expected_unit = c.default_unit OR uc.factor IS NOT NULL)" + w_exp +
        " GROUP BY c.crop_id, c.crop_name, c.default_unit", p_exp)
    w_dem, p_dem = _where(f, "r.crop_id", "r.emirate_code", "r.needed_by_date")
    demand = query(
        "SELECT c.crop_id, c.crop_name, c.default_unit AS unit, COUNT(*) AS open_requests, "
        "       SUM(r.outstanding_quantity * COALESCE(uc.factor, 1)) AS demand "
        "FROM v_request_progress r JOIN Crops c ON c.crop_id = r.crop_id "
        "LEFT JOIN UnitConversions uc ON uc.from_unit = r.unit_code AND uc.to_unit = c.default_unit "
        "WHERE r.status IN ('OPEN', 'PARTIALLY_ALLOCATED', 'PARTIALLY_FULFILLED') AND r.outstanding_quantity > 0 "
        "  AND (r.unit_code = c.default_unit OR uc.factor IS NOT NULL)" + w_dem +
        " GROUP BY c.crop_id, c.crop_name, c.default_unit", p_dem)
    not_comparable = query(
        "SELECT COUNT(*) AS n FROM v_lot_stock s JOIN Crops c ON c.crop_id = s.crop_id "
        "LEFT JOIN UnitConversions uc ON uc.from_unit = s.unit_code AND uc.to_unit = c.default_unit "
        "WHERE s.available > 0 AND s.unit_code <> c.default_unit AND uc.factor IS NULL" + w_supply, p_supply)[0]["n"]

    rows: dict = {}
    for src, key in ((supply, "available"), (expected, "expected"), (demand, "demand")):
        for r in src:
            row = rows.setdefault(r["crop_id"], {"crop_name": r["crop_name"], "unit": r["unit"], "available": dec(0),
                                                 "expected": dec(0), "demand": dec(0), "open_requests": 0})
            row[key] = dec(r[key])
            if key == "demand":
                row["open_requests"] = int(r["open_requests"])
    out = []
    for row in rows.values():
        row["balance"] = row["available"] - row["demand"]
        row["position"] = ("Shortage" if row["balance"] < 0 else "Surplus" if row["available"] > 0 else "No stock")
        out.append(row)
    out.sort(key=lambda r: (r["balance"], r["crop_name"]))
    return {"rows": out, "not_comparable": int(not_comparable)}


# ---------------------------------------------------------------- 2. fulfilment and discrepancies
def fulfilment(**filters) -> dict:
    f = _filters(**filters)
    w, p = _where(f, "r.crop_id", "r.emirate_code", "r.needed_by_date")
    per_market = query(
        "SELECT r.market_name, COUNT(*) AS requests, "
        "       SUM(r.status = 'FULFILLED') AS fulfilled, "
        "       SUM(r.status IN ('PARTIALLY_FULFILLED', 'CLOSED')) AS partly_fulfilled, "
        "       SUM(r.status IN ('OPEN', 'PARTIALLY_ALLOCATED', 'ALLOCATED')) AS waiting, "
        "       ROUND(100 * AVG(LEAST(r.received_quantity / r.requested_quantity, 1)), 1) AS fulfilment_pct "
        "FROM v_request_progress r WHERE r.status <> 'CANCELLED'" + w +
        " GROUP BY r.market_name ORDER BY r.market_name", p)
    deliveries = query(
        "SELECT m.market_name, COUNT(*) AS deliveries, SUM(dr.discrepancy_quantity <> 0) AS discrepancies "
        "FROM DeliveryReceipts dr JOIN Allocations a ON a.allocation_id = dr.allocation_id "
        "JOIN MarketRequests mr ON mr.request_id = a.request_id JOIN Markets m ON m.market_id = mr.market_id "
        "WHERE 1 = 1" + _where(f, "mr.crop_id", "m.emirate_code", "DATE(dr.received_at)")[0] +
        " GROUP BY m.market_name", _where(f, "mr.crop_id", "m.emirate_code", "DATE(dr.received_at)")[1])
    by_market = {d["market_name"]: d for d in deliveries}
    for r in per_market:
        d = by_market.get(r["market_name"], {})
        r["deliveries"] = int(d.get("deliveries") or 0)
        r["discrepancies"] = int(d.get("discrepancies") or 0)
        for k in ("requests", "fulfilled", "partly_fulfilled", "waiting"):
            r[k] = int(r[k] or 0)
        r["fulfilment_pct"] = float(r["fulfilment_pct"] or 0)
    wd, pd = _where(f, "c.crop_id", "m.emirate_code", "DATE(d.received_at)")
    details = query(
        "SELECT d.receipt_id, d.request_id, d.market_name, d.lot_code, d.farm_name, d.crop_name, "
        "       d.allocated_quantity, d.received_quantity, d.discrepancy_quantity, d.unit_code, "
        "       d.shortfall_outcome, d.discrepancy_reason, d.received_at "
        "FROM v_delivery_discrepancies d JOIN Crops c ON c.crop_name = d.crop_name "
        "JOIN Markets m ON m.market_name = d.market_name WHERE 1 = 1" + wd + " ORDER BY d.received_at DESC", pd)
    return {"rows": per_market, "discrepancies": details}


# ---------------------------------------------------------------- 3. loss and ageing
def loss_and_ageing(**filters) -> dict:
    f = _filters(**filters)
    w, p = _where(f, "s.crop_id", "s.emirate_code", "s.harvest_date")
    loss = query(
        "SELECT c.crop_name, c.default_unit AS unit, "
        "       SUM(s.harvested_quantity * COALESCE(uc.factor, 1)) AS harvested, "
        "       SUM(s.lost * COALESCE(uc.factor, 1)) AS lost, "
        "       SUM(s.delivered * COALESCE(uc.factor, 1)) AS delivered "
        "FROM v_lot_stock s JOIN Crops c ON c.crop_id = s.crop_id "
        "LEFT JOIN UnitConversions uc ON uc.from_unit = s.unit_code AND uc.to_unit = c.default_unit "
        "WHERE (s.unit_code = c.default_unit OR uc.factor IS NOT NULL)" + w +
        " GROUP BY c.crop_name, c.default_unit ORDER BY c.crop_name", p)
    for r in loss:
        r["harvested"], r["lost"], r["delivered"] = dec(r["harvested"]), dec(r["lost"]), dec(r["delivered"])
        r["loss_pct"] = float(round(r["lost"] * 100 / r["harvested"], 1)) if r["harvested"] else 0.0
    ageing = query(
        "SELECT CASE WHEN s.sell_by_date IS NULL THEN 'No sell-by date' "
        "            WHEN s.sell_by_date < CURDATE() THEN 'Expired' "
        "            WHEN DATEDIFF(s.sell_by_date, CURDATE()) <= 3 THEN '0-3 days' "
        "            WHEN DATEDIFF(s.sell_by_date, CURDATE()) <= 7 THEN '4-7 days' "
        "            ELSE '8+ days' END AS bucket, "
        "       COUNT(*) AS lots, GROUP_CONCAT(s.lot_code ORDER BY s.sell_by_date SEPARATOR ', ') AS lot_codes "
        "FROM v_lot_stock s WHERE s.is_active = TRUE AND s.available > 0" + w +
        " GROUP BY bucket", p)
    found = {r["bucket"]: r for r in ageing}
    buckets = [{"bucket": b, "lots": int(found[b]["lots"]) if b in found else 0,
                "lot_codes": found[b]["lot_codes"] if b in found else ""} for b in AGEING_BUCKETS]
    return {"rows": loss, "ageing": buckets}


# ---------------------------------------------------------------- dashboard
def dashboard(**filters) -> dict:
    sd = supply_vs_demand(**filters)
    fu = fulfilment(**filters)
    la = loss_and_ageing(**filters)
    requests = sum(r["requests"] for r in fu["rows"])
    weighted = sum(r["fulfilment_pct"] * r["requests"] for r in fu["rows"])
    deliveries = sum(r["deliveries"] for r in fu["rows"])
    disc = sum(r["discrepancies"] for r in fu["rows"])
    ageing = {b["bucket"]: b["lots"] for b in la["ageing"]}
    summary = {
        "fulfilment_pct": round(weighted / requests, 1) if requests else 0.0,
        "requests": requests,
        "discrepancy_pct": round(100 * disc / deliveries, 1) if deliveries else 0.0,
        "discrepancies": disc,
        "deliveries": deliveries,
        "shortage_crops": [r["crop_name"] for r in sd["rows"] if r["position"] == "Shortage"],
        "near_expiry_lots": ageing.get("0-3 days", 0),
        "expired_lots": ageing.get("Expired", 0),
    }
    return {"summary": summary, "supply": sd, "fulfilment": fu, "loss": la}


# ---------------------------------------------------------------- CSV export
CSV_SECTIONS = {
    "supply": ("supply_vs_demand", ["crop_name", "unit", "available", "expected", "demand", "open_requests", "balance", "position"]),
    "fulfilment": ("fulfilment_by_market", ["market_name", "requests", "fulfilled", "partly_fulfilled", "waiting",
                                            "fulfilment_pct", "deliveries", "discrepancies"]),
    "discrepancies": ("delivery_discrepancies", ["receipt_id", "request_id", "market_name", "lot_code", "farm_name", "crop_name",
                                                 "allocated_quantity", "received_quantity", "discrepancy_quantity", "unit_code",
                                                 "shortfall_outcome", "discrepancy_reason", "received_at"]),
    "loss": ("loss_by_crop", ["crop_name", "unit", "harvested", "delivered", "lost", "loss_pct"]),
    "ageing": ("stock_ageing", ["bucket", "lots", "lot_codes"]),
}


def csv_export(section: str, **filters) -> tuple[str, str]:
    """Return (file name, CSV text) for one section of the dashboard, with the current filters applied."""
    import csv
    import io

    if section not in CSV_SECTIONS:
        raise ValidationError("Unknown report section.")
    name, columns = CSV_SECTIONS[section]
    if section == "supply":
        rows = supply_vs_demand(**filters)["rows"]
    elif section in ("fulfilment", "discrepancies"):
        data = fulfilment(**filters)
        rows = data["rows"] if section == "fulfilment" else data["discrepancies"]
    else:
        data = loss_and_ageing(**filters)
        rows = data["rows"] if section == "loss" else data["ageing"]
    buf = io.StringIO()
    writer = csv.writer(buf)
    applied = {k: v for k, v in _filters(**filters).items() if v}
    writer.writerow([f"# {name} - filters: " + (", ".join(f"{k}={v}" for k, v in applied.items()) or "none")])
    writer.writerow(columns)
    for r in rows:
        writer.writerow(["" if r.get(c) is None else (f"{dec(r[c]).normalize():f}" if isinstance(r.get(c), Decimal) else r.get(c))
                         for c in columns])
    return f"{name}.csv", buf.getvalue()
