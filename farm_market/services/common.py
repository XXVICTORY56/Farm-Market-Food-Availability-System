"""Shared helpers: users/permissions, quantities, dates and unit conversion."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation

from ..db import NotFound, PermissionDenied, ValidationError, query, query_one

ROLES = ("FARMER", "MARKET_BUYER", "ADMIN")
Q = Decimal("0.001")
EPS = Decimal("0.0005")


# ---------------------------------------------------------------- values
def qty(value, field: str = "Quantity", allow_zero: bool = False, allow_negative: bool = False) -> Decimal:
    """Parse and validate a quantity from a form value."""
    if value is None or str(value).strip() == "":
        raise ValidationError(f"{field} is required.")
    try:
        d = Decimal(str(value).strip())
    except InvalidOperation:
        raise ValidationError(f"{field} must be a number.") from None
    if not d.is_finite():
        raise ValidationError(f"{field} must be a number.")
    d = d.quantize(Q)
    if not allow_negative and d < 0:
        raise ValidationError(f"{field} cannot be negative.")
    if not allow_zero and d == 0:
        raise ValidationError(f"{field} must be greater than zero.")
    if abs(d) >= Decimal("1000000000"):
        raise ValidationError(f"{field} is too large.")
    return d


def dec(value) -> Decimal:
    """Database numbers (Decimal or float, depending on the server) -> Decimal."""
    if value is None:
        return Decimal("0")
    return Decimal(str(value)).quantize(Q)


def parse_date(value, field: str = "Date", required: bool = True) -> dt.date | None:
    if isinstance(value, dt.date):
        return value
    if value is None or str(value).strip() == "":
        if required:
            raise ValidationError(f"{field} is required.")
        return None
    try:
        return dt.date.fromisoformat(str(value).strip())
    except ValueError:
        raise ValidationError(f"{field} must be a valid date (YYYY-MM-DD).") from None


def text(value, field: str, required: bool = True, max_len: int = 255) -> str | None:
    s = (value or "").strip()
    if not s:
        if required:
            raise ValidationError(f"{field} is required.")
        return None
    if len(s) > max_len:
        raise ValidationError(f"{field} must be at most {max_len} characters.")
    return s


def to_int(value, field: str) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        raise ValidationError(f"{field} must be a whole number.") from None


def fmt_qty(value) -> str:
    d = dec(value).normalize()
    return f"{d:f}"


# ---------------------------------------------------------------- users
def get_user(user_id) -> dict:
    user = query_one(
        "SELECT u.user_id, u.full_name, u.email, u.role, u.market_id, u.is_active, m.market_name "
        "FROM Users u LEFT JOIN Markets m ON m.market_id = u.market_id WHERE u.user_id = %s",
        (user_id,),
    )
    if not user:
        raise NotFound("Unknown user.")
    if not user["is_active"]:
        raise PermissionDenied("This user account is inactive.")
    return user


def demo_users() -> list[dict]:
    return query(
        "SELECT u.user_id, u.full_name, u.role, m.market_name FROM Users u "
        "LEFT JOIN Markets m ON m.market_id = u.market_id WHERE u.is_active = TRUE "
        "ORDER BY FIELD(u.role, 'FARMER', 'MARKET_BUYER', 'ADMIN'), u.user_id"
    )


def require_role(user: dict, *roles: str) -> None:
    if user["role"] not in roles:
        nice = " or ".join(r.replace("_", " ").lower() for r in roles)
        raise PermissionDenied(f"Only a {nice} can do this.")


def assigned_farm_ids(user: dict) -> list[int]:
    if user["role"] != "FARMER":
        return []
    rows = query(
        "SELECT fa.farm_id FROM FarmAssignments fa JOIN Farms f ON f.farm_id = fa.farm_id "
        "WHERE fa.user_id = %s AND fa.is_active = TRUE AND f.is_active = TRUE ORDER BY fa.farm_id",
        (user["user_id"],),
    )
    return [r["farm_id"] for r in rows]


def require_farm_access(cur, user: dict, farm_id: int) -> None:
    """Farm users may change only records for farms assigned to them."""
    require_role(user, "FARMER")
    cur.execute(
        "SELECT 1 FROM FarmAssignments fa JOIN Farms f ON f.farm_id = fa.farm_id "
        "WHERE fa.user_id = %s AND fa.farm_id = %s AND fa.is_active = TRUE AND f.is_active = TRUE",
        (user["user_id"], farm_id),
    )
    if not cur.fetchone():
        raise PermissionDenied("You can only change records for farms assigned to you.")


def require_market_owner(user: dict, market_id: int) -> None:
    """Market users may manage only their own market's requests and receipts."""
    require_role(user, "MARKET_BUYER")
    if user["market_id"] != market_id:
        raise PermissionDenied("You can only manage requests and receipts of your own market.")


# ---------------------------------------------------------------- units
def conversion_factor(cur, from_unit: str, to_unit: str) -> Decimal | None:
    """Documented conversion factor (qty_to = qty_from * factor), or None if not convertible."""
    if from_unit == to_unit:
        return Decimal(1)
    cur.execute("SELECT factor FROM UnitConversions WHERE from_unit = %s AND to_unit = %s", (from_unit, to_unit))
    row = cur.fetchone()
    return Decimal(str(row["factor"])) if row else None


def active_unit(cur, unit_code: str) -> dict:
    cur.execute("SELECT unit_code, unit_type, is_active FROM Units WHERE unit_code = %s", (unit_code,))
    row = cur.fetchone()
    if not row or not row["is_active"]:
        raise ValidationError(f"Unknown or inactive unit '{unit_code}'.")
    return row


def active_crop(cur, crop_id) -> dict:
    cur.execute("SELECT crop_id, crop_name, default_unit, is_active FROM Crops WHERE crop_id = %s", (crop_id,))
    row = cur.fetchone()
    if not row or not row["is_active"]:
        raise ValidationError("Unknown or inactive crop.")
    return row


def reference_lists() -> dict:
    """Drop-down values for forms."""
    return {
        "crops": query("SELECT crop_id, crop_name, default_unit FROM Crops WHERE is_active = TRUE ORDER BY crop_name"),
        "units": query("SELECT unit_code, unit_name, unit_type FROM Units WHERE is_active = TRUE ORDER BY unit_type, unit_code"),
        "emirates": query("SELECT emirate_code, emirate_name FROM Emirates ORDER BY emirate_name"),
        "markets": query("SELECT market_id, market_name, emirate_code FROM Markets WHERE is_active = TRUE ORDER BY market_name"),
        "farms": query("SELECT farm_id, farm_name, emirate_code FROM Farms WHERE is_active = TRUE ORDER BY farm_name"),
    }


def today() -> dt.date:
    return dt.date.today()
