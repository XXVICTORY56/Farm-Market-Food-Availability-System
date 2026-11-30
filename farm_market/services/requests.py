"""Market requests, allocations (reservations) and delivery receipts.

Every change runs in one transaction. Rows that decide availability are locked
with SELECT ... FOR UPDATE (request first, then lots in lot_id order) so two
users can never reserve the same stock at the same time.
"""
from __future__ import annotations

from decimal import Decimal

from ..db import NotFound, PermissionDenied, ValidationError, query, query_one, transaction
from .common import (EPS, Q, active_crop, active_unit, conversion_factor, dec, parse_date, qty,
                     require_farm_access, require_market_owner, require_role, text, to_int, today)
from .inventory import _lock_lot

OPEN_STATUSES = ("OPEN", "PARTIALLY_ALLOCATED", "ALLOCATED", "PARTIALLY_FULFILLED")
FINAL_STATUSES = ("FULFILLED", "CLOSED", "CANCELLED")
OUTCOMES = ("RETURNED_TO_FARM", "LOST_IN_TRANSIT")


# ---------------------------------------------------------------- search
def search_available(crop_id=None, emirate=None, min_qty=None, unit=None, available_by=None,
                     farm_id=None, include_expired: bool = False) -> list[dict]:
    """Lots with unreserved stock. If a unit is given, quantities are converted where documented."""
    sql = ("SELECT s.*, (SELECT COUNT(*) FROM HarvestLotImages i WHERE i.lot_id = s.lot_id AND i.is_active = TRUE) "
           "AS image_count FROM v_lot_stock s WHERE s.is_active = TRUE AND s.available > 0")
    params: list = []
    if crop_id:
        sql += " AND s.crop_id = %s"
        params.append(crop_id)
    if emirate:
        sql += " AND s.emirate_code = %s"
        params.append(emirate)
    if farm_id:
        sql += " AND s.farm_id = %s"
        params.append(farm_id)
    if available_by:
        sql += " AND s.harvest_date <= %s"
        params.append(parse_date(available_by, "Available by"))
    if not include_expired:
        sql += " AND (s.sell_by_date IS NULL OR s.sell_by_date >= CURDATE())"
    rows = query(sql + " ORDER BY s.crop_name, s.sell_by_date IS NULL, s.sell_by_date, s.available DESC", params)

    if unit or min_qty:
        factors = {(r["from_unit"], r["to_unit"]): Decimal(str(r["factor"]))
                   for r in query("SELECT from_unit, to_unit, factor FROM UnitConversions")}
        target = unit
        minimum = qty(min_qty, "Minimum quantity") if min_qty else None
        kept = []
        for r in rows:
            r["available"] = dec(r["available"])
            if target:
                f = Decimal(1) if r["unit_code"] == target else factors.get((r["unit_code"], target))
                if f is None:
                    continue  # never compare quantities in different units without a conversion
                r["available_in_unit"] = (r["available"] * f).quantize(Q)
                r["display_unit"] = target
            else:
                r["available_in_unit"] = r["available"]
                r["display_unit"] = r["unit_code"]
            if minimum is not None and r["available_in_unit"] < minimum:
                continue
            kept.append(r)
        rows = kept
    return rows


# ---------------------------------------------------------------- reading requests
def list_requests(market_id=None, crop_id=None, status=None, emirate=None, open_only=False,
                  date_from=None, date_to=None) -> list[dict]:
    sql = "SELECT * FROM v_request_progress WHERE 1 = 1"
    params: list = []
    for col, val in (("market_id", market_id), ("crop_id", crop_id), ("status", status), ("emirate_code", emirate)):
        if val:
            sql += f" AND {col} = %s"
            params.append(val)
    if open_only:
        sql += " AND status IN ('OPEN', 'PARTIALLY_ALLOCATED', 'PARTIALLY_FULFILLED')"
    if date_from:
        sql += " AND needed_by_date >= %s"
        params.append(parse_date(date_from, "From date"))
    if date_to:
        sql += " AND needed_by_date <= %s"
        params.append(parse_date(date_to, "To date"))
    return query(sql + " ORDER BY needed_by_date, request_id", params)


def request_detail(request_id) -> dict:
    req = query_one("SELECT * FROM v_request_progress WHERE request_id = %s", (request_id,))
    if not req:
        raise NotFound("Market request not found.")
    req["notes"] = (query_one("SELECT notes FROM MarketRequests WHERE request_id = %s", (request_id,)) or {}).get("notes")
    req["allocations"] = query(
        "SELECT a.*, hl.lot_code, f.farm_id, f.farm_name, u.full_name AS allocated_by_name, "
        "dr.receipt_id, dr.received_quantity, dr.discrepancy_quantity, dr.shortfall_outcome, dr.discrepancy_reason, "
        "dr.received_at FROM Allocations a JOIN HarvestLots hl ON hl.lot_id = a.lot_id "
        "JOIN CropCycles cc ON cc.cycle_id = hl.cycle_id JOIN Farms f ON f.farm_id = cc.farm_id "
        "JOIN Users u ON u.user_id = a.allocated_by LEFT JOIN DeliveryReceipts dr ON dr.allocation_id = a.allocation_id "
        "WHERE a.request_id = %s ORDER BY a.allocation_id", (request_id,))
    req["history"] = query(
        "SELECT h.*, u.full_name FROM RequestStatusHistory h JOIN Users u ON u.user_id = h.changed_by "
        "WHERE h.request_id = %s ORDER BY h.changed_at, h.history_id", (request_id,))
    return req


# ---------------------------------------------------------------- status
def _progress(cur, request_id) -> dict:
    cur.execute("SELECT * FROM v_request_progress WHERE request_id = %s", (request_id,))
    p = cur.fetchone()
    for k in ("requested_quantity", "reserved_quantity", "received_quantity", "outstanding_quantity"):
        p[k] = dec(p[k])
    return p


def _set_status(cur, request_id, old: str | None, new: str, user: dict, reason: str) -> None:
    if old == new:
        return
    cur.execute("UPDATE MarketRequests SET status = %s WHERE request_id = %s", (new, request_id))
    cur.execute("INSERT INTO RequestStatusHistory (request_id, old_status, new_status, changed_by, reason) "
                "VALUES (%s, %s, %s, %s, %s)", (request_id, old, new, user["user_id"], reason[:255]))


def _recompute_status(cur, request_id, user: dict, reason: str) -> str:
    p = _progress(cur, request_id)
    if p["status"] in ("CLOSED", "CANCELLED"):
        return p["status"]
    requested, reserved, received = p["requested_quantity"], p["reserved_quantity"], p["received_quantity"]
    if received >= requested - EPS:
        new = "FULFILLED"
    elif received > 0:
        new = "PARTIALLY_FULFILLED"
    elif reserved >= requested - EPS:
        new = "ALLOCATED"
    elif reserved > 0:
        new = "PARTIALLY_ALLOCATED"
    else:
        new = "OPEN"
    _set_status(cur, request_id, p["status"], new, user, reason)
    return new


def _lock_request(cur, request_id) -> dict:
    cur.execute("SELECT * FROM MarketRequests WHERE request_id = %s FOR UPDATE", (request_id,))
    req = cur.fetchone()
    if not req:
        raise NotFound("Market request not found.")
    return req


# ---------------------------------------------------------------- market buyer actions
def create_request(user: dict, form: dict) -> int:
    require_role(user, "MARKET_BUYER")
    crop_id = to_int(form.get("crop_id"), "Crop")
    quantity = qty(form.get("requested_quantity"), "Requested quantity")
    unit = text(form.get("unit_code"), "Unit", max_len=10)
    needed_by = parse_date(form.get("needed_by_date"), "Needed-by date")
    notes = text(form.get("notes"), "Notes", required=False)
    if needed_by < today():
        raise ValidationError("The needed-by date cannot be in the past.")
    with transaction() as cur:
        active_crop(cur, crop_id)
        active_unit(cur, unit)
        cur.execute(
            "INSERT INTO MarketRequests (market_id, crop_id, requested_quantity, unit_code, needed_by_date, notes, "
            "created_by) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (user["market_id"], crop_id, quantity, unit, needed_by, notes, user["user_id"]))
        request_id = cur.lastrowid
        _set_status(cur, request_id, None, "OPEN", user, "Request created")
    return request_id


def update_request(user: dict, request_id, form: dict) -> None:
    quantity = qty(form.get("requested_quantity"), "Requested quantity")
    needed_by = parse_date(form.get("needed_by_date"), "Needed-by date")
    notes = text(form.get("notes"), "Notes", required=False)
    with transaction() as cur:
        req = _lock_request(cur, request_id)
        require_market_owner(user, req["market_id"])
        if req["status"] in FINAL_STATUSES:
            raise ValidationError(f"A {req['status'].lower()} request cannot be changed.")
        if needed_by < today() and needed_by != req["needed_by_date"]:
            raise ValidationError("The needed-by date cannot be moved into the past.")
        p = _progress(cur, request_id)
        committed = p["reserved_quantity"] + p["received_quantity"]
        if quantity < committed - EPS:
            raise ValidationError(
                f"{committed} {req['unit_code']} is already allocated or delivered; the quantity cannot be lower. "
                "Release allocations first.")
        cur.execute("UPDATE MarketRequests SET requested_quantity = %s, needed_by_date = %s, notes = %s "
                    "WHERE request_id = %s", (quantity, needed_by, notes, request_id))
        _recompute_status(cur, request_id, user, "Request updated by market buyer")


def close_request(user: dict, request_id, reason) -> str:
    """Cancel (nothing delivered) or close (partially delivered) a request; outstanding reservations are released."""
    reason = text(reason, "Reason")
    with transaction() as cur:
        req = _lock_request(cur, request_id)
        require_market_owner(user, req["market_id"])
        if req["status"] in FINAL_STATUSES:
            raise ValidationError(f"This request is already {req['status'].lower()}.")
        cur.execute("SELECT allocation_id, lot_id FROM Allocations WHERE request_id = %s AND status = 'RESERVED' "
                    "ORDER BY lot_id", (request_id,))
        for a in cur.fetchall():
            _lock_lot(cur, a["lot_id"])
            _release(cur, a["allocation_id"], user, f"Request #{request_id} closed: {reason}")
        p = _progress(cur, request_id)
        new = "CLOSED" if p["received_quantity"] > 0 else "CANCELLED"
        _set_status(cur, request_id, req["status"], new, user, reason)
        return new


def confirm_receipt(user: dict, allocation_id, received, outcome=None, reason=None) -> int:
    """Record what actually arrived. Stock on hand and reserved both fall by the delivered amount;
    any shortfall is either returned to farm stock or written off as lost in transit."""
    received = qty(received, "Received quantity", allow_zero=True)
    with transaction() as cur:
        cur.execute("SELECT a.*, mr.market_id FROM Allocations a JOIN MarketRequests mr ON mr.request_id = a.request_id "
                    "WHERE a.allocation_id = %s", (allocation_id,))
        alloc = cur.fetchone()
        if not alloc:
            raise NotFound("Allocation not found.")
        require_market_owner(user, alloc["market_id"])
        _lock_request(cur, alloc["request_id"])
        _lock_lot(cur, alloc["lot_id"])
        cur.execute("SELECT * FROM Allocations WHERE allocation_id = %s FOR UPDATE", (allocation_id,))
        alloc.update(cur.fetchone())
        if alloc["status"] != "RESERVED":
            raise ValidationError("This allocation has already been delivered or released.")
        allocated = dec(alloc["quantity"])
        if received > allocated:
            raise ValidationError(f"Received quantity cannot exceed the allocated {allocated} {alloc['unit_code']}.")
        shortfall = allocated - received
        if shortfall > 0:
            if outcome not in OUTCOMES:
                raise ValidationError("Choose what happened to the missing quantity (returned to farm or lost in transit).")
            reason = text(reason, "Discrepancy reason")
        else:
            outcome, reason = None, None
        cur.execute(
            "INSERT INTO DeliveryReceipts (allocation_id, allocated_quantity, received_quantity, shortfall_outcome, "
            "discrepancy_reason, received_by) VALUES (%s, %s, %s, %s, %s, %s)",
            (allocation_id, allocated, received, outcome, reason, user["user_id"]))
        receipt_id = cur.lastrowid
        unit, lot_id, uid = alloc["unit_code"], alloc["lot_id"], user["user_id"]
        if received > 0:
            cur.execute("INSERT INTO StockMovements (lot_id, movement_type, on_hand_delta, reserved_delta, unit_code, "
                        "allocation_id, recorded_by, reason) VALUES (%s, 'DELIVERED', %s, %s, %s, %s, %s, %s)",
                        (lot_id, -received, -received, unit, allocation_id, uid, f"Delivery receipt #{receipt_id}"))
        if shortfall > 0:
            mtype, on_hand = ("TRANSIT_LOSS", -shortfall) if outcome == "LOST_IN_TRANSIT" else ("RESERVATION_RELEASED", 0)
            cur.execute("INSERT INTO StockMovements (lot_id, movement_type, on_hand_delta, reserved_delta, unit_code, "
                        "allocation_id, recorded_by, reason) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                        (lot_id, mtype, on_hand, -shortfall, unit, allocation_id, uid,
                         f"Shortfall on receipt #{receipt_id}: {reason}"[:255]))
        cur.execute("UPDATE Allocations SET status = 'DELIVERED' WHERE allocation_id = %s", (allocation_id,))
        _recompute_status(cur, alloc["request_id"], user, f"Receipt #{receipt_id} confirmed"
                          + (f" with {shortfall} {unit} shortfall" if shortfall > 0 else ""))
    return receipt_id


# ---------------------------------------------------------------- farmer actions
def allocate(user: dict, request_id, lot_id, quantity) -> int:
    """Reserve quantity (in the LOT unit) from one of the farmer's lots for a market request."""
    quantity = qty(quantity, "Allocation quantity")
    with transaction() as cur:
        allocation_id = _allocate(cur, user, to_int(request_id, "Request"), to_int(lot_id, "Lot"), quantity)
    return allocation_id


def _allocate(cur, user: dict, request_id: int, lot_id: int, quantity: Decimal, note: str = "") -> int:
    req = _lock_request(cur, request_id)
    if req["status"] in FINAL_STATUSES:
        raise ValidationError(f"Request #{request_id} is {req['status'].lower()} and cannot receive allocations.")
    lot = _lock_lot(cur, lot_id)
    require_farm_access(cur, user, lot["farm_id"])
    if not lot["is_active"]:
        raise ValidationError(f"Lot {lot['lot_code']} is inactive.")
    if lot["crop_id"] != req["crop_id"]:
        raise ValidationError(f"Lot {lot['lot_code']} is a different crop from the request.")
    if lot["sell_by_date"] and lot["sell_by_date"] < today():
        raise ValidationError(f"Lot {lot['lot_code']} is past its sell-by date and cannot be allocated.")
    factor = conversion_factor(cur, lot["unit_code"], req["unit_code"])
    if factor is None:
        raise ValidationError(
            f"Lot {lot['lot_code']} is measured in {lot['unit_code']} but the request is in {req['unit_code']}, "
            "and no documented conversion exists.")
    if quantity > lot["available"]:
        raise ValidationError(
            f"Cannot allocate {quantity} {lot['unit_code']}: only {lot['available']} {lot['unit_code']} "
            f"is available in lot {lot['lot_code']}.")
    p = _progress(cur, request_id)
    in_request_unit = (quantity * factor).quantize(Q)
    if in_request_unit > p["outstanding_quantity"] + EPS:
        raise ValidationError(
            f"Request #{request_id} only needs {p['outstanding_quantity']} {req['unit_code']} more "
            f"(you tried {in_request_unit} {req['unit_code']}).")
    cur.execute(
        "INSERT INTO Allocations (request_id, lot_id, quantity, unit_code, quantity_in_request_unit, allocated_by) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (request_id, lot_id, quantity, lot["unit_code"], in_request_unit, user["user_id"]))
    allocation_id = cur.lastrowid
    if not allocation_id:  # some MySQL-compatible servers report 0 for tables with triggers
        cur.execute("SELECT MAX(allocation_id) AS id FROM Allocations WHERE request_id = %s AND lot_id = %s "
                    "AND allocated_by = %s", (request_id, lot_id, user["user_id"]))
        allocation_id = cur.fetchone()["id"]
    cur.execute(
        "INSERT INTO StockMovements (lot_id, movement_type, on_hand_delta, reserved_delta, unit_code, allocation_id, "
        "recorded_by, reason) VALUES (%s, 'RESERVED', 0, %s, %s, %s, %s, %s)",
        (lot_id, quantity, lot["unit_code"], allocation_id, user["user_id"],
         (f"Allocated to request #{request_id}" + (f" ({note})" if note else ""))[:255]))
    _recompute_status(cur, request_id, user,
                      f"Allocation #{allocation_id} ({quantity} {lot['unit_code']} from {lot['lot_code']})")
    return allocation_id


def release_allocation(user: dict, allocation_id, reason) -> None:
    """Farmer (lot owner) or market buyer (request owner) gives a reservation back."""
    reason = text(reason, "Reason")
    with transaction() as cur:
        cur.execute("SELECT a.*, mr.market_id, cc.farm_id FROM Allocations a "
                    "JOIN MarketRequests mr ON mr.request_id = a.request_id "
                    "JOIN HarvestLots hl ON hl.lot_id = a.lot_id JOIN CropCycles cc ON cc.cycle_id = hl.cycle_id "
                    "WHERE a.allocation_id = %s", (allocation_id,))
        a = cur.fetchone()
        if not a:
            raise NotFound("Allocation not found.")
        if user["role"] == "FARMER":
            require_farm_access(cur, user, a["farm_id"])
        elif user["role"] == "MARKET_BUYER":
            require_market_owner(user, a["market_id"])
        else:
            raise PermissionDenied("Administrators do not change market transactions.")
        _lock_request(cur, a["request_id"])
        _lock_lot(cur, a["lot_id"])
        _release(cur, allocation_id, user, reason)
        _recompute_status(cur, a["request_id"], user, f"Allocation #{allocation_id} released: {reason}")


def _release(cur, allocation_id, user: dict, reason: str) -> None:
    cur.execute("SELECT * FROM Allocations WHERE allocation_id = %s FOR UPDATE", (allocation_id,))
    a = cur.fetchone()
    if a["status"] != "RESERVED":
        raise ValidationError("Only reserved (not yet delivered) allocations can be released.")
    cur.execute("INSERT INTO StockMovements (lot_id, movement_type, on_hand_delta, reserved_delta, unit_code, "
                "allocation_id, recorded_by, reason) VALUES (%s, 'RESERVATION_RELEASED', 0, %s, %s, %s, %s, %s)",
                (a["lot_id"], -dec(a["quantity"]), a["unit_code"], allocation_id, user["user_id"], reason[:255]))
    cur.execute("UPDATE Allocations SET status = 'RELEASED', released_reason = %s WHERE allocation_id = %s",
                (reason[:255], allocation_id))


def allocations_for_market(user: dict, status: str | None = "RESERVED") -> list[dict]:
    require_role(user, "MARKET_BUYER")
    sql = ("SELECT a.*, mr.needed_by_date, c.crop_name, hl.lot_code, f.farm_name FROM Allocations a "
           "JOIN MarketRequests mr ON mr.request_id = a.request_id JOIN Crops c ON c.crop_id = mr.crop_id "
           "JOIN HarvestLots hl ON hl.lot_id = a.lot_id JOIN CropCycles cc ON cc.cycle_id = hl.cycle_id "
           "JOIN Farms f ON f.farm_id = cc.farm_id WHERE mr.market_id = %s")
    params: list = [user["market_id"]]
    if status:
        sql += " AND a.status = %s"
        params.append(status)
    return query(sql + " ORDER BY mr.needed_by_date, a.allocation_id", params)


def receipts(market_id=None, discrepancies_only=False) -> list[dict]:
    sql = ("SELECT dr.*, a.request_id, a.unit_code, hl.lot_code, f.farm_name, m.market_name, c.crop_name, "
           "u.full_name AS received_by_name FROM DeliveryReceipts dr JOIN Allocations a ON a.allocation_id = dr.allocation_id "
           "JOIN MarketRequests mr ON mr.request_id = a.request_id JOIN Markets m ON m.market_id = mr.market_id "
           "JOIN HarvestLots hl ON hl.lot_id = a.lot_id JOIN CropCycles cc ON cc.cycle_id = hl.cycle_id "
           "JOIN Farms f ON f.farm_id = cc.farm_id JOIN Crops c ON c.crop_id = hl.crop_id "
           "JOIN Users u ON u.user_id = dr.received_by WHERE 1 = 1")
    params: list = []
    if market_id:
        sql += " AND mr.market_id = %s"
        params.append(market_id)
    if discrepancies_only:
        sql += " AND dr.discrepancy_quantity <> 0"
    return query(sql + " ORDER BY dr.received_at DESC", params)
