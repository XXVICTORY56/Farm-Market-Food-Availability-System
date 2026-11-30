"""Administrator functions: user accounts, roles, farm assignments and reference data.

Administrators maintain reference data; they never edit farm or market
transactions directly (the only exception is the documented, audited
CORRECTION movement in inventory.record_correction).
"""
from __future__ import annotations

import re

from ..db import NotFound, ValidationError, query, transaction
from .common import ROLES, qty, require_role, text, to_int

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
CATEGORIES = ("VEGETABLE", "FRUIT", "LEAFY_GREEN", "HERB", "DATE_PALM")
UNIT_TYPES = ("MASS", "COUNT", "VOLUME")

# tables an administrator may activate / deactivate, and their key columns
_TOGGLE = {"Users": "user_id", "Crops": "crop_id", "Units": "unit_code", "Markets": "market_id", "Farms": "farm_id"}


def list_users() -> list[dict]:
    return query("SELECT u.*, m.market_name, (SELECT GROUP_CONCAT(f.farm_name ORDER BY f.farm_name SEPARATOR ', ') "
                 "FROM FarmAssignments fa JOIN Farms f ON f.farm_id = fa.farm_id "
                 "WHERE fa.user_id = u.user_id AND fa.is_active = TRUE) AS farms "
                 "FROM Users u LEFT JOIN Markets m ON m.market_id = u.market_id ORDER BY u.role, u.full_name")


def create_user(admin: dict, form: dict) -> int:
    require_role(admin, "ADMIN")
    name = text(form.get("full_name"), "Full name", max_len=80)
    email = text(form.get("email"), "Email", max_len=120).lower()
    role = form.get("role")
    if not EMAIL_RE.match(email):
        raise ValidationError("Please enter a valid email address.")
    if role not in ROLES:
        raise ValidationError("Choose a valid role.")
    market_id = to_int(form.get("market_id"), "Market") if role == "MARKET_BUYER" else None
    with transaction() as cur:
        cur.execute("SELECT 1 FROM Users WHERE email = %s", (email,))
        if cur.fetchone():
            raise ValidationError("A user with this email already exists.")
        cur.execute("INSERT INTO Users (full_name, email, role, market_id) VALUES (%s, %s, %s, %s)",
                    (name, email, role, market_id))
        return cur.lastrowid


def set_active(admin: dict, table: str, key, active: bool) -> None:
    """Deactivate instead of delete, so history is preserved."""
    require_role(admin, "ADMIN")
    if table not in _TOGGLE:
        raise ValidationError("This record type cannot be activated or deactivated.")
    if table == "Users" and str(key) == str(admin["user_id"]) and not active:
        raise ValidationError("You cannot deactivate your own account.")
    with transaction() as cur:
        cur.execute(f"UPDATE {table} SET is_active = %s WHERE {_TOGGLE[table]} = %s", (bool(active), key))
        if cur.rowcount == 0:
            cur.execute(f"SELECT 1 FROM {table} WHERE {_TOGGLE[table]} = %s", (key,))
            if not cur.fetchone():
                raise NotFound("Record not found.")


def assign_farm(admin: dict, user_id, farm_id, active: bool = True) -> None:
    require_role(admin, "ADMIN")
    user_id, farm_id = to_int(user_id, "User"), to_int(farm_id, "Farm")
    with transaction() as cur:
        cur.execute("SELECT role FROM Users WHERE user_id = %s", (user_id,))
        u = cur.fetchone()
        if not u or u["role"] != "FARMER":
            raise ValidationError("Farms can only be assigned to farmer accounts.")
        cur.execute("SELECT 1 FROM FarmAssignments WHERE user_id = %s AND farm_id = %s", (user_id, farm_id))
        if cur.fetchone():
            cur.execute("UPDATE FarmAssignments SET is_active = %s WHERE user_id = %s AND farm_id = %s",
                        (bool(active), user_id, farm_id))
        elif active:
            cur.execute("INSERT INTO FarmAssignments (user_id, farm_id) VALUES (%s, %s)", (user_id, farm_id))


def add_crop(admin: dict, form: dict) -> int:
    require_role(admin, "ADMIN")
    name = text(form.get("crop_name"), "Crop name", max_len=60)
    category = form.get("category")
    unit = text(form.get("default_unit"), "Default unit", max_len=10)
    if category not in CATEGORIES:
        raise ValidationError("Choose a valid crop category.")
    with transaction() as cur:
        cur.execute("SELECT 1 FROM Crops WHERE LOWER(crop_name) = LOWER(%s)", (name,))
        if cur.fetchone():
            raise ValidationError("This crop already exists.")
        cur.execute("INSERT INTO Crops (crop_name, category, default_unit) VALUES (%s, %s, %s)", (name, category, unit))
        return cur.lastrowid


def add_unit(admin: dict, form: dict) -> None:
    require_role(admin, "ADMIN")
    code = text(form.get("unit_code"), "Unit code", max_len=10)
    name = text(form.get("unit_name"), "Unit name", max_len=40)
    utype = form.get("unit_type")
    if utype not in UNIT_TYPES:
        raise ValidationError("Choose a valid unit type.")
    if not re.fullmatch(r"[A-Za-z]{1,10}", code):
        raise ValidationError("Unit codes contain letters only (max 10).")
    with transaction() as cur:
        cur.execute("INSERT INTO Units (unit_code, unit_name, unit_type) VALUES (%s, %s, %s)", (code, name, utype))


def add_conversion(admin: dict, form: dict) -> None:
    """Add a documented conversion and its inverse. Only units of the same type can be converted."""
    require_role(admin, "ADMIN")
    src = text(form.get("from_unit"), "From unit", max_len=10)
    dst = text(form.get("to_unit"), "To unit", max_len=10)
    factor = qty(form.get("factor"), "Factor")
    note = text(form.get("note"), "Note / source", max_len=120)
    if src == dst:
        raise ValidationError("Choose two different units.")
    with transaction() as cur:
        cur.execute("SELECT unit_code, unit_type FROM Units WHERE unit_code IN (%s, %s)", (src, dst))
        types = {r["unit_code"]: r["unit_type"] for r in cur.fetchall()}
        if len(types) != 2:
            raise ValidationError("Unknown unit.")
        if types[src] != types[dst]:
            raise ValidationError("Units of different types (e.g. mass and count) cannot be converted.")
        cur.execute("SELECT 1 FROM UnitConversions WHERE from_unit = %s AND to_unit = %s", (src, dst))
        if cur.fetchone():
            raise ValidationError("This conversion already exists.")
        cur.execute("INSERT INTO UnitConversions (from_unit, to_unit, factor, note) VALUES (%s, %s, %s, %s)",
                    (src, dst, factor, note))
        cur.execute("SELECT 1 FROM UnitConversions WHERE from_unit = %s AND to_unit = %s", (dst, src))
        if not cur.fetchone():
            cur.execute("INSERT INTO UnitConversions (from_unit, to_unit, factor, note) VALUES (%s, %s, %s, %s)",
                        (dst, src, (1 / factor).quantize(factor.__class__("0.000001")), f"Inverse of {src}->{dst}"))


def add_market(admin: dict, form: dict) -> int:
    require_role(admin, "ADMIN")
    name = text(form.get("market_name"), "Market name", max_len=80)
    area = text(form.get("area"), "Area", max_len=60)
    emirate = text(form.get("emirate_code"), "Emirate", max_len=3)
    try:
        lat, lng = float(form.get("latitude")), float(form.get("longitude"))
    except (TypeError, ValueError):
        raise ValidationError("Latitude and longitude must be numbers.") from None
    if not (22 <= lat <= 27 and 51 <= lng <= 57):
        raise ValidationError("Coordinates must be inside the UAE (lat 22-27, lng 51-57).")
    with transaction() as cur:
        cur.execute("INSERT INTO Markets (market_name, emirate_code, area, latitude, longitude) "
                    "VALUES (%s, %s, %s, %s, %s)", (name, emirate, area, lat, lng))
        return cur.lastrowid


def reference_tables() -> dict:
    return {
        "crops": query("SELECT * FROM Crops ORDER BY crop_name"),
        "units": query("SELECT * FROM Units ORDER BY unit_type, unit_code"),
        "conversions": query("SELECT * FROM UnitConversions ORDER BY from_unit, to_unit"),
        "markets": query("SELECT m.*, e.emirate_name FROM Markets m JOIN Emirates e ON e.emirate_code = m.emirate_code "
                         "ORDER BY m.market_name"),
        "farms": query("SELECT f.*, e.emirate_name FROM Farms f JOIN Emirates e ON e.emirate_code = f.emirate_code "
                       "ORDER BY f.farm_name"),
        "emirates": query("SELECT * FROM Emirates ORDER BY emirate_name"),
    }


def movements(lot_id=None, movement_type=None, farm_id=None, date_from=None, date_to=None, limit: int = 300) -> list[dict]:
    sql = ("SELECT sm.*, hl.lot_code, f.farm_name, c.crop_name, u.full_name AS recorded_by_name "
           "FROM StockMovements sm JOIN HarvestLots hl ON hl.lot_id = sm.lot_id "
           "JOIN CropCycles cc ON cc.cycle_id = hl.cycle_id JOIN Farms f ON f.farm_id = cc.farm_id "
           "JOIN Crops c ON c.crop_id = hl.crop_id JOIN Users u ON u.user_id = sm.recorded_by WHERE 1 = 1")
    params: list = []
    for col, val in (("sm.lot_id", lot_id), ("sm.movement_type", movement_type), ("f.farm_id", farm_id)):
        if val:
            sql += f" AND {col} = %s"
            params.append(val)
    if date_from:
        sql += " AND sm.movement_date >= %s"
        params.append(date_from)
    if date_to:
        sql += " AND sm.movement_date < DATE_ADD(%s, INTERVAL 1 DAY)"
        params.append(date_to)
    return query(sql + f" ORDER BY sm.movement_date DESC, sm.movement_id DESC LIMIT {int(limit)}", params)


def status_history(limit: int = 200) -> list[dict]:
    return query("SELECT h.*, u.full_name, m.market_name FROM RequestStatusHistory h "
                 "JOIN Users u ON u.user_id = h.changed_by JOIN MarketRequests mr ON mr.request_id = h.request_id "
                 "JOIN Markets m ON m.market_id = mr.market_id "
                 f"ORDER BY h.changed_at DESC, h.history_id DESC LIMIT {int(limit)}")
