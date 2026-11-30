"""Farms, crop cycles, harvest lots and the stock-movement ledger."""
from __future__ import annotations

import re

from ..db import NotFound, ValidationError, query, transaction
from .common import (active_crop, active_unit, assigned_farm_ids, dec, parse_date, qty, require_farm_access,
                     require_role, text, to_int, today)

CYCLE_STATUSES = ("PLANNED", "GROWING", "HARVESTING", "COMPLETED", "CANCELLED")
GRADES = ("A", "B", "C")


# ---------------------------------------------------------------- farms
def list_farms(user: dict) -> list[dict]:
    sql = ("SELECT f.*, e.emirate_name FROM Farms f JOIN Emirates e ON e.emirate_code = f.emirate_code "
           "WHERE f.is_active = TRUE")
    if user["role"] == "FARMER":
        ids = assigned_farm_ids(user)
        if not ids:
            return []
        sql += " AND f.farm_id IN (" + ",".join(["%s"] * len(ids)) + ")"
        return query(sql + " ORDER BY f.farm_name", ids)
    return query(sql + " ORDER BY f.farm_name")


def add_farm(user: dict, form: dict) -> int:
    """Farmers add farms (and are assigned to them automatically)."""
    require_role(user, "FARMER")
    name = text(form.get("farm_name"), "Farm name", max_len=80)
    area = text(form.get("area"), "Area", max_len=60)
    emirate = text(form.get("emirate_code"), "Emirate", max_len=3)
    try:
        lat = float(form.get("latitude"))
        lng = float(form.get("longitude"))
    except (TypeError, ValueError):
        raise ValidationError("Latitude and longitude must be numbers.") from None
    if not (22 <= lat <= 27 and 51 <= lng <= 57):
        raise ValidationError("Coordinates must be inside the UAE (lat 22-27, lng 51-57).")
    size = form.get("size_hectares") or None
    if size is not None:
        size = qty(size, "Farm size")
    with transaction() as cur:
        cur.execute("SELECT 1 FROM Emirates WHERE emirate_code = %s", (emirate,))
        if not cur.fetchone():
            raise ValidationError("Unknown emirate.")
        cur.execute(
            "INSERT INTO Farms (farm_name, emirate_code, area, latitude, longitude, size_hectares, created_by) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (name, emirate, area, lat, lng, size, user["user_id"]),
        )
        farm_id = cur.lastrowid
        cur.execute("INSERT INTO FarmAssignments (user_id, farm_id) VALUES (%s, %s)", (user["user_id"], farm_id))
    return farm_id


# ---------------------------------------------------------------- crop cycles
def list_cycles(user: dict, farm_id: int | None = None) -> list[dict]:
    sql = ("SELECT cc.*, f.farm_name, c.crop_name FROM CropCycles cc JOIN Farms f ON f.farm_id = cc.farm_id "
           "JOIN Crops c ON c.crop_id = cc.crop_id WHERE 1 = 1")
    params: list = []
    if user["role"] == "FARMER":
        ids = assigned_farm_ids(user) or [-1]
        sql += " AND cc.farm_id IN (" + ",".join(["%s"] * len(ids)) + ")"
        params += ids
    if farm_id:
        sql += " AND cc.farm_id = %s"
        params.append(farm_id)
    return query(sql + " ORDER BY cc.expected_harvest_date DESC", params)


def add_crop_cycle(user: dict, form: dict) -> int:
    farm_id = to_int(form.get("farm_id"), "Farm")
    crop_id = to_int(form.get("crop_id"), "Crop")
    planting = parse_date(form.get("planting_date"), "Planting date")
    expected_date = parse_date(form.get("expected_harvest_date"), "Expected harvest date")
    expected_qty = qty(form.get("expected_quantity"), "Expected quantity", allow_zero=True)
    unit = text(form.get("expected_unit"), "Unit", max_len=10)
    status = form.get("status") or "PLANNED"
    notes = text(form.get("notes"), "Notes", required=False)
    if status not in CYCLE_STATUSES[:3]:
        raise ValidationError("A new crop cycle must be PLANNED, GROWING or HARVESTING.")
    if expected_date < planting:
        raise ValidationError("The expected harvest date cannot be before the planting date.")
    with transaction() as cur:
        require_farm_access(cur, user, farm_id)
        active_crop(cur, crop_id)
        active_unit(cur, unit)
        cur.execute(
            "INSERT INTO CropCycles (farm_id, crop_id, planting_date, expected_harvest_date, expected_quantity, "
            "expected_unit, status, notes, created_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (farm_id, crop_id, planting, expected_date, expected_qty, unit, status, notes, user["user_id"]),
        )
        return cur.lastrowid


def update_cycle_status(user: dict, cycle_id, status: str) -> None:
    if status not in CYCLE_STATUSES:
        raise ValidationError("Invalid crop-cycle status.")
    with transaction() as cur:
        cur.execute("SELECT farm_id FROM CropCycles WHERE cycle_id = %s FOR UPDATE", (cycle_id,))
        row = cur.fetchone()
        if not row:
            raise NotFound("Crop cycle not found.")
        require_farm_access(cur, user, row["farm_id"])
        cur.execute("UPDATE CropCycles SET status = %s WHERE cycle_id = %s", (status, cycle_id))


# ---------------------------------------------------------------- harvest lots
def record_harvest_lot(user: dict, form: dict) -> int:
    """Insert the lot and its HARVEST_ADDED movement in ONE transaction."""
    cycle_id = to_int(form.get("cycle_id"), "Crop cycle")
    harvest_date = parse_date(form.get("harvest_date"), "Harvest date")
    sell_by = parse_date(form.get("sell_by_date"), "Sell-by date", required=False)
    quantity = qty(form.get("harvested_quantity"), "Harvested quantity")
    unit = text(form.get("unit_code"), "Unit", max_len=10)
    grade = (form.get("quality_grade") or "A").upper()
    lot_code = (form.get("lot_code") or "").strip().upper()
    if grade not in GRADES:
        raise ValidationError("Quality grade must be A, B or C.")
    if harvest_date > today():
        raise ValidationError("The harvest date cannot be in the future. Use a crop cycle's expected harvest for forecasts.")
    if sell_by and sell_by < harvest_date:
        raise ValidationError("The sell-by date cannot be before the harvest date.")
    if lot_code and not re.fullmatch(r"[A-Z0-9-]{3,20}", lot_code):
        raise ValidationError("Lot code may contain only letters, digits and '-' (3-20 characters).")

    with transaction() as cur:
        cur.execute("SELECT cc.*, c.crop_name FROM CropCycles cc JOIN Crops c ON c.crop_id = cc.crop_id "
                    "WHERE cc.cycle_id = %s FOR UPDATE", (cycle_id,))
        cycle = cur.fetchone()
        if not cycle:
            raise NotFound("Crop cycle not found.")
        require_farm_access(cur, user, cycle["farm_id"])
        if cycle["status"] in ("COMPLETED", "CANCELLED"):
            raise ValidationError(f"This crop cycle is {cycle['status'].lower()}; harvests cannot be added to it.")
        if harvest_date < cycle["planting_date"]:
            raise ValidationError("The harvest date cannot be before the planting date of the crop cycle.")
        active_unit(cur, unit)
        if not lot_code:
            lot_code = _next_lot_code(cur, cycle)
        cur.execute(
            "INSERT INTO HarvestLots (lot_code, cycle_id, crop_id, harvest_date, sell_by_date, harvested_quantity, "
            "unit_code, quality_grade, created_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (lot_code, cycle_id, cycle["crop_id"], harvest_date, sell_by, quantity, unit, grade, user["user_id"]),
        )
        lot_id = cur.lastrowid
        cur.execute(
            "INSERT INTO StockMovements (lot_id, movement_type, on_hand_delta, reserved_delta, unit_code, "
            "movement_date, recorded_by, reason) VALUES (%s, 'HARVEST_ADDED', %s, 0, %s, NOW(), %s, %s)",
            (lot_id, quantity, unit, user["user_id"], "Harvest recorded"),
        )
        if cycle["status"] in ("PLANNED", "GROWING"):
            cur.execute("UPDATE CropCycles SET status = 'HARVESTING' WHERE cycle_id = %s", (cycle_id,))
    return lot_id


def _next_lot_code(cur, cycle: dict) -> str:
    prefix = f"F{cycle['farm_id']}-{cycle['crop_name'][:3].upper()}-"
    cur.execute("SELECT COUNT(*) AS n FROM HarvestLots WHERE lot_code LIKE %s", (prefix + "%",))
    n = cur.fetchone()["n"] + 1
    while True:
        code = f"{prefix}{n:02d}"
        cur.execute("SELECT 1 FROM HarvestLots WHERE lot_code = %s", (code,))
        if not cur.fetchone():
            return code
        n += 1


def _lock_lot(cur, lot_id) -> dict:
    """Lock the lot row so concurrent reservations are serialised, then read its stock."""
    cur.execute("SELECT hl.*, cc.farm_id FROM HarvestLots hl JOIN CropCycles cc ON cc.cycle_id = hl.cycle_id "
                "WHERE hl.lot_id = %s FOR UPDATE", (lot_id,))
    lot = cur.fetchone()
    if not lot:
        raise NotFound("Harvest lot not found.")
    cur.execute("SELECT COALESCE(SUM(on_hand_delta), 0) AS on_hand, COALESCE(SUM(reserved_delta), 0) AS reserved "
                "FROM StockMovements WHERE lot_id = %s", (lot_id,))
    s = cur.fetchone()
    lot["on_hand"], lot["reserved"] = dec(s["on_hand"]), dec(s["reserved"])
    lot["available"] = lot["on_hand"] - lot["reserved"]
    return lot


def record_loss(user: dict, lot_id, quantity, reason) -> None:
    """Record spoilage/damage at the farm. Reserved stock must be released first."""
    quantity = qty(quantity, "Lost quantity")
    reason = text(reason, "Reason")
    with transaction() as cur:
        lot = _lock_lot(cur, lot_id)
        require_farm_access(cur, user, lot["farm_id"])
        if quantity > lot["available"]:
            raise ValidationError(
                f"Only {lot['available']} {lot['unit_code']} is unreserved in this lot. "
                "Release reservations before recording a larger loss.")
        cur.execute(
            "INSERT INTO StockMovements (lot_id, movement_type, on_hand_delta, reserved_delta, unit_code, "
            "recorded_by, reason) VALUES (%s, 'LOSS', %s, 0, %s, %s, %s)",
            (lot_id, -quantity, lot["unit_code"], user["user_id"], reason),
        )


def record_correction(admin: dict, lot_id, delta, reason) -> None:
    """Documented correction procedure: only an administrator records approved corrections."""
    require_role(admin, "ADMIN")
    delta = qty(delta, "Correction", allow_negative=True)
    reason = text(reason, "Reason")
    with transaction() as cur:
        lot = _lock_lot(cur, lot_id)
        if lot["on_hand"] + delta < lot["reserved"]:
            raise ValidationError("A correction cannot reduce stock below the quantity already reserved.")
        cur.execute(
            "INSERT INTO StockMovements (lot_id, movement_type, on_hand_delta, reserved_delta, unit_code, "
            "recorded_by, approved_by, reason) VALUES (%s, 'CORRECTION', %s, 0, %s, %s, %s, %s)",
            (lot_id, delta, lot["unit_code"], admin["user_id"], admin["user_id"], reason),
        )


# ---------------------------------------------------------------- reading stock
def lot_stock(user: dict | None = None, farm_ids: list[int] | None = None, crop_id=None, emirate=None,
              only_available: bool = False, include_inactive: bool = False) -> list[dict]:
    sql = "SELECT * FROM v_lot_stock WHERE 1 = 1"
    params: list = []
    if not include_inactive:
        sql += " AND is_active = TRUE"
    if farm_ids is not None:
        ids = farm_ids or [-1]
        sql += " AND farm_id IN (" + ",".join(["%s"] * len(ids)) + ")"
        params += ids
    if crop_id:
        sql += " AND crop_id = %s"
        params.append(crop_id)
    if emirate:
        sql += " AND emirate_code = %s"
        params.append(emirate)
    if only_available:
        sql += " AND available > 0"
    return query(sql + " ORDER BY harvest_date DESC, lot_id DESC", params)


def lot_detail(lot_id) -> dict:
    rows = query("SELECT * FROM v_lot_stock WHERE lot_id = %s", (lot_id,))
    if not rows:
        raise NotFound("Harvest lot not found.")
    lot = rows[0]
    lot["movements"] = query(
        "SELECT sm.*, u.full_name AS recorded_by_name, ap.full_name AS approved_by_name FROM StockMovements sm "
        "JOIN Users u ON u.user_id = sm.recorded_by LEFT JOIN Users ap ON ap.user_id = sm.approved_by "
        "WHERE sm.lot_id = %s ORDER BY sm.movement_date, sm.movement_id", (lot_id,))
    lot["allocations"] = query(
        "SELECT a.*, m.market_name FROM Allocations a JOIN MarketRequests mr ON mr.request_id = a.request_id "
        "JOIN Markets m ON m.market_id = mr.market_id WHERE a.lot_id = %s ORDER BY a.allocated_at", (lot_id,))
    return lot


def farm_summary(farm_ids: list[int] | None = None) -> list[dict]:
    """Available, reserved and EXPECTED quantities per farm/crop/unit, kept in separate columns."""
    ids = farm_ids if farm_ids is not None else [r["farm_id"] for r in query("SELECT farm_id FROM Farms")]
    if not ids:
        return []
    marks = ",".join(["%s"] * len(ids))
    stock = query(
        f"SELECT farm_id, farm_name, crop_name, unit_code, SUM(on_hand) AS on_hand, SUM(reserved) AS reserved, "
        f"SUM(available) AS available FROM v_lot_stock WHERE is_active = TRUE AND farm_id IN ({marks}) "
        f"GROUP BY farm_id, farm_name, crop_name, unit_code", ids)
    expected = query(
        f"SELECT farm_id, farm_name, crop_name, expected_unit AS unit_code, SUM(expected_quantity) AS expected "
        f"FROM v_expected_harvest WHERE farm_id IN ({marks}) GROUP BY farm_id, farm_name, crop_name, expected_unit", ids)
    out: dict = {}
    for r in stock:
        key = (r["farm_name"], r["crop_name"], r["unit_code"])
        out[key] = {"farm_name": key[0], "crop_name": key[1], "unit_code": key[2], "on_hand": dec(r["on_hand"]),
                    "reserved": dec(r["reserved"]), "available": dec(r["available"]), "expected": dec(0)}
    for r in expected:
        key = (r["farm_name"], r["crop_name"], r["unit_code"])
        row = out.setdefault(key, {"farm_name": key[0], "crop_name": key[1], "unit_code": key[2],
                                   "on_hand": dec(0), "reserved": dec(0), "available": dec(0), "expected": dec(0)})
        row["expected"] = dec(r["expected"])
    return sorted(out.values(), key=lambda r: (r["farm_name"], r["crop_name"]))


def expected_harvest(farm_ids: list[int] | None = None) -> list[dict]:
    sql = "SELECT * FROM v_expected_harvest"
    params: list = []
    if farm_ids is not None:
        ids = farm_ids or [-1]
        sql += " WHERE farm_id IN (" + ",".join(["%s"] * len(ids)) + ")"
        params = ids
    return query(sql + " ORDER BY expected_harvest_date", params)
