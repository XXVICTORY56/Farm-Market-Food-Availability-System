"""Database design, stock calculations and business rules (Phase 1, 4 and 5 test plan)."""
from __future__ import annotations

import datetime as dt
import threading
from decimal import Decimal

import mysql.connector
import pytest

from farm_market import db as dbm
from farm_market.db import AppError, PermissionDenied, ValidationError, friendly_error
from farm_market.services import inventory, matching
from farm_market.services import requests as rq
from farm_market.services.common import dec

TODAY = dt.date.today()


def stock(lot_id):
    r = dbm.query_one("SELECT on_hand, reserved, available, lost FROM v_lot_stock WHERE lot_id = %s", (lot_id,))
    return {k: dec(v) for k, v in r.items()}


def progress(request_id):
    return dbm.query_one("SELECT * FROM v_request_progress WHERE request_id = %s", (request_id,))


# ------------------------------------------------------------------ seed data / design
def test_seed_volumes(db):
    counts = {t: dbm.query_one(f"SELECT COUNT(*) AS n FROM {t}")["n"] for t in
              ("Farms", "Markets", "Crops", "CropCycles", "HarvestLots", "StockMovements", "MarketRequests",
               "DeliveryReceipts", "HarvestLotImages")}
    minimum = {"Farms": 3, "Markets": 4, "Crops": 5, "CropCycles": 8, "HarvestLots": 12, "StockMovements": 15,
               "MarketRequests": 8, "DeliveryReceipts": 6, "HarvestLotImages": 1}
    for table, n in minimum.items():
        assert counts[table] >= n, table


def test_seed_covers_required_situations(db):
    lots = dbm.query("SELECT * FROM v_lot_stock")
    assert any(dec(l["available"]) > 0 for l in lots)                     # available stock
    assert any(dec(l["reserved"]) > 0 for l in lots)                      # reserved stock
    assert any(dec(l["lost"]) > 0 for l in lots)                          # lost stock
    statuses = {r["status"] for r in dbm.query("SELECT status FROM MarketRequests")}
    assert {"PARTIALLY_FULFILLED", "PARTIALLY_ALLOCATED", "FULFILLED", "OPEN"} <= statuses
    assert dbm.query("SELECT * FROM v_delivery_discrepancies")             # delivery discrepancies


def test_seed_statuses_match_ledger(db):
    """Every stored request status equals the status recomputed from allocations and receipts."""
    for p in dbm.query("SELECT * FROM v_request_progress"):
        if p["status"] in ("CANCELLED", "CLOSED"):
            continue
        req, res, rec = dec(p["requested_quantity"]), dec(p["reserved_quantity"]), dec(p["received_quantity"])
        expected = ("FULFILLED" if rec >= req else "PARTIALLY_FULFILLED" if rec > 0 else
                    "ALLOCATED" if res >= req else "PARTIALLY_ALLOCATED" if res > 0 else "OPEN")
        assert p["status"] == expected, p["request_id"]


def test_expected_harvest_is_never_stock(db):
    # crop cycle 4 (Liwa tomatoes, 700 kg) is a forecast with no harvest lots
    assert dbm.query("SELECT * FROM HarvestLots WHERE cycle_id = 4") == []
    assert dbm.query("SELECT * FROM v_lot_stock WHERE cycle_id = 4") == []
    assert dbm.query_one("SELECT expected_quantity FROM v_expected_harvest WHERE cycle_id = 4")
    summary = {(r["farm_name"], r["crop_name"]): r for r in inventory.farm_summary([2])}
    tomato = summary[("Liwa Sands Farm", "Tomato")]
    assert tomato["expected"] == Decimal("700") and tomato["available"] == 0 and tomato["on_hand"] == 0


# ------------------------------------------------------------------ stock calculations
def test_stock_after_harvest_reserve_release_deliver_loss_correction(users):
    khalid, saeed, admin = users["khalid"], users["saeed"], users["admin"]
    lot = inventory.record_harvest_lot(khalid, {"cycle_id": 1, "harvest_date": TODAY.isoformat(),
                                                "sell_by_date": (TODAY + dt.timedelta(days=7)).isoformat(),
                                                "harvested_quantity": "100", "unit_code": "kg", "quality_grade": "A"})
    assert stock(lot) == {"on_hand": 100, "reserved": 0, "available": 100, "lost": 0}

    req = rq.create_request(saeed, {"crop_id": 1, "requested_quantity": "90", "unit_code": "kg",
                                    "needed_by_date": (TODAY + dt.timedelta(days=2)).isoformat()})
    a1 = rq.allocate(khalid, req, lot, "60")
    assert stock(lot) == {"on_hand": 100, "reserved": 60, "available": 40, "lost": 0}
    assert progress(req)["status"] == "PARTIALLY_ALLOCATED"

    rq.release_allocation(khalid, a1, "Changed plan")
    assert stock(lot)["reserved"] == 0 and stock(lot)["available"] == 100
    assert progress(req)["status"] == "OPEN"

    a2 = rq.allocate(khalid, req, lot, "50")
    rq.confirm_receipt(saeed, a2, "46", "LOST_IN_TRANSIT", "4 kg crushed")
    assert stock(lot) == {"on_hand": 50, "reserved": 0, "available": 50, "lost": 4}
    assert progress(req)["status"] == "PARTIALLY_FULFILLED"

    a3 = rq.allocate(khalid, req, lot, "40")
    rq.confirm_receipt(saeed, a3, "35", "RETURNED_TO_FARM", "5 kg rejected at gate")
    assert stock(lot) == {"on_hand": 15, "reserved": 0, "available": 15, "lost": 4}  # 5 kg back in stock
    p = progress(req)
    assert dec(p["received_quantity"]) == 81 and dec(p["outstanding_quantity"]) == 9

    inventory.record_loss(khalid, lot, "5", "Bruised")
    assert stock(lot) == {"on_hand": 10, "reserved": 0, "available": 10, "lost": 9}
    inventory.record_correction(admin, lot, "-2", "Recount")
    assert stock(lot)["on_hand"] == 8
    types = [m["movement_type"] for m in inventory.lot_detail(lot)["movements"]]
    assert types == ["HARVEST_ADDED", "RESERVED", "RESERVATION_RELEASED", "RESERVED", "DELIVERED", "TRANSIT_LOSS",
                     "RESERVED", "DELIVERED", "RESERVATION_RELEASED", "LOSS", "CORRECTION"]


def test_every_movement_keeps_date_user_and_reason(db):
    rows = dbm.query("SELECT * FROM StockMovements")
    assert all(r["movement_date"] and r["recorded_by"] for r in rows)
    assert all(r["reason"] for r in rows if r["movement_type"] in ("LOSS", "TRANSIT_LOSS", "RESERVATION_RELEASED", "CORRECTION"))
    assert all(r["changed_by"] and r["changed_at"] for r in dbm.query("SELECT * FROM RequestStatusHistory"))


# ------------------------------------------------------------------ business rules
def test_cannot_allocate_more_than_available(users):
    with pytest.raises(ValidationError, match="only 90.000 kg is available"):
        rq.allocate(users["mariam"], 7, 13, "95")       # lot 13 has 90 kg


def test_database_trigger_blocks_overselling_even_without_the_app(db):
    with pytest.raises(mysql.connector.Error) as exc:
        with dbm.transaction() as cur:
            cur.execute("INSERT INTO StockMovements (lot_id, movement_type, on_hand_delta, reserved_delta, unit_code, "
                        "allocation_id, recorded_by, reason) VALUES (13, 'RESERVED', 0, 500, 'kg', 1, 3, 'x')")
    assert "Not enough available stock" in friendly_error(exc.value)


def test_cannot_allocate_more_than_the_request_needs(users):
    with pytest.raises(ValidationError, match="only needs"):
        rq.allocate(users["khalid"], 3, 4, "60")        # request 3 needs 50 kg more


def test_negative_and_zero_quantities_rejected(users):
    for bad in ("-5", "0", "abc", ""):
        with pytest.raises(ValidationError):
            rq.allocate(users["khalid"], 3, 4, bad)
    with pytest.raises(mysql.connector.Error) as exc:    # CHECK constraint at database level
        with dbm.transaction() as cur:
            cur.execute("INSERT INTO MarketRequests (market_id, crop_id, requested_quantity, unit_code, needed_by_date, "
                        "created_by) VALUES (1, 1, -3, 'kg', CURDATE(), 4)")
    assert "zero" in friendly_error(exc.value) or "rule" in friendly_error(exc.value)


def test_units_are_never_mixed_without_conversion(users):
    req = rq.create_request(users["fatima"], {"crop_id": 6, "requested_quantity": "5", "unit_code": "kg",
                                              "needed_by_date": TODAY.isoformat()})
    with pytest.raises(ValidationError, match="no documented conversion"):
        rq.allocate(users["mariam"], req, 9, "5")       # strawberry lot is in boxes


def test_documented_conversion_is_applied(users):
    # request 8 is in grams; lot 11 is in kg
    a = rq.allocate(users["mariam"], 8, 11, "10")
    row = dbm.query_one("SELECT quantity, unit_code, quantity_in_request_unit FROM Allocations WHERE allocation_id = %s", (a,))
    assert dec(row["quantity"]) == 10 and row["unit_code"] == "kg" and dec(row["quantity_in_request_unit"]) == 10000


def test_expired_lot_cannot_be_allocated(users):
    with pytest.raises(ValidationError, match="past its sell-by"):
        rq.allocate(users["mariam"], 7, 12, "10")       # lot 12 sell-by was 2 days ago


def test_ownership_rules(users):
    with pytest.raises(PermissionDenied):
        rq.allocate(users["khalid"], 7, 13, "10")       # lot 13 belongs to Mariam's farm
    with pytest.raises(PermissionDenied):
        rq.update_request(users["omar"], 3, {"requested_quantity": "300", "needed_by_date": TODAY.isoformat()})
    with pytest.raises(PermissionDenied):
        rq.confirm_receipt(users["omar"], 4, "150")     # allocation 4 belongs to Saeed's market
    with pytest.raises(PermissionDenied):
        rq.release_allocation(users["admin"], 4, "admin may not touch transactions")
    with pytest.raises(PermissionDenied):
        inventory.record_correction(users["khalid"], 4, "5", "farmers cannot self-correct")
    with pytest.raises(PermissionDenied):
        inventory.record_loss(users["mariam"], 1, "1", "not my farm")


def test_ledger_is_append_only(db):
    for sql in ("UPDATE StockMovements SET on_hand_delta = 999 WHERE movement_id = 1",
                "DELETE FROM StockMovements WHERE movement_id = 1"):
        with pytest.raises(mysql.connector.Error) as exc:
            with dbm.transaction() as cur:
                cur.execute(sql)
        assert "correction" in friendly_error(exc.value)


def test_harvested_quantity_cannot_be_edited(db):
    with pytest.raises(mysql.connector.Error):
        with dbm.transaction() as cur:
            cur.execute("UPDATE HarvestLots SET harvested_quantity = 5000 WHERE lot_id = 1")


def test_receipt_rules(users):
    saeed = users["saeed"]
    with pytest.raises(ValidationError, match="cannot exceed"):
        rq.confirm_receipt(saeed, 4, "151")
    with pytest.raises(ValidationError, match="missing quantity"):
        rq.confirm_receipt(saeed, 4, "140")             # short without outcome
    with pytest.raises(ValidationError, match="reason"):
        rq.confirm_receipt(saeed, 4, "140", "RETURNED_TO_FARM", "")
    rq.confirm_receipt(saeed, 4, "150")
    with pytest.raises(ValidationError, match="already been delivered"):
        rq.confirm_receipt(saeed, 4, "150")             # repeated confirmation


def test_failed_operation_leaves_nothing_behind(users, innodb):
    before = dbm.query_one("SELECT COUNT(*) AS n FROM StockMovements")["n"]
    allocs = dbm.query_one("SELECT COUNT(*) AS n FROM Allocations")["n"]
    with pytest.raises(AppError):
        # first lot is fine, second lot does not exist -> whole plan must roll back
        matching.execute_plan(users["khalid"], 7, [{"lot_id": 14, "quantity": "10"}, {"lot_id": 999, "quantity": "5"}])
    assert dbm.query_one("SELECT COUNT(*) AS n FROM StockMovements")["n"] == before
    assert dbm.query_one("SELECT COUNT(*) AS n FROM Allocations")["n"] == allocs
    assert progress(7)["status"] == "OPEN"


def test_concurrent_allocations_never_oversell(users, innodb):
    """Two farmers' sessions race for the same 90 kg lot; only one 70 kg reservation can succeed."""
    mariam, saeed = users["mariam"], users["saeed"]
    r1 = rq.create_request(saeed, {"crop_id": 1, "requested_quantity": "70", "unit_code": "kg",
                                   "needed_by_date": TODAY.isoformat()})
    r2 = rq.create_request(users["layla"], {"crop_id": 1, "requested_quantity": "70", "unit_code": "kg",
                                            "needed_by_date": TODAY.isoformat()})
    results = []

    def worker(req):
        try:
            rq.allocate(mariam, req, 13, "70")
            results.append("ok")
        except Exception as exc:
            results.append(friendly_error(exc))

    threads = [threading.Thread(target=worker, args=(r,)) for r in (r1, r2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == 1, results
    assert stock(13)["reserved"] == 70 and stock(13)["available"] == 20


def test_update_and_close_request(users):
    saeed = users["saeed"]
    with pytest.raises(ValidationError, match="already allocated"):
        rq.update_request(saeed, 3, {"requested_quantity": "100", "needed_by_date": progress(3)["needed_by_date"]})
    rq.update_request(saeed, 3, {"requested_quantity": "150", "needed_by_date": progress(3)["needed_by_date"]})
    assert progress(3)["status"] == "ALLOCATED"
    assert rq.close_request(saeed, 3, "No longer needed") == "CANCELLED"
    assert stock(3)["reserved"] == 0                    # reservation released
    with pytest.raises(ValidationError):
        rq.allocate(users["khalid"], 3, 4, "10")
    assert rq.close_request(users["omar"], 1, "Accept partial delivery") == "CLOSED"


def test_input_validation(users):
    khalid = users["khalid"]
    base = {"cycle_id": 1, "harvest_date": TODAY.isoformat(), "harvested_quantity": "10", "unit_code": "kg"}
    cases = [({"harvest_date": (TODAY + dt.timedelta(days=1)).isoformat()}, "future"),
             ({"sell_by_date": (TODAY - dt.timedelta(days=30)).isoformat()}, "sell-by"),
             ({"harvest_date": "31/02/2026"}, "valid date"),
             ({"unit_code": "barrel"}, "Unknown or inactive unit"),
             ({"lot_code": "GO-TOM-01"}, "already exists")]
    for change, msg in cases:
        with pytest.raises(Exception) as exc:
            inventory.record_harvest_lot(khalid, {**base, **change})
        assert msg.lower() in friendly_error(exc.value).lower(), (change, friendly_error(exc.value))
    inventory.update_cycle_status(khalid, 2, "COMPLETED")
    with pytest.raises(ValidationError, match="completed"):
        inventory.record_harvest_lot(khalid, {**base, "cycle_id": 2})
    with pytest.raises(ValidationError, match="planting"):
        inventory.add_crop_cycle(khalid, {"farm_id": 1, "crop_id": 1, "planting_date": "2026-05-01",
                                          "expected_harvest_date": "2026-04-01", "expected_quantity": "5",
                                          "expected_unit": "kg"})
    with pytest.raises(ValidationError, match="past"):
        rq.create_request(users["omar"], {"crop_id": 1, "requested_quantity": "5", "unit_code": "kg",
                                          "needed_by_date": "2020-01-01"})


def test_search_filters_and_unit_conversion(db):
    rows = rq.search_available(crop_id=5, unit="g", min_qty="100000")
    assert [r["lot_code"] for r in rows] == ["DD-CAP-02"]  # 110 kg = 110000 g; DD-CAP-01 has 80 kg
    assert rq.search_available(crop_id=6, unit="kg") == []   # boxes cannot be shown in kg
    assert all(r["emirate_code"] == "FUJ" for r in rq.search_available(emirate="FUJ"))
    assert "DD-TOM-01" not in [r["lot_code"] for r in rq.search_available(crop_id=1)]  # expired lot hidden


# ------------------------------------------------------------------ advanced feature: smart matching
def test_matching_ranks_and_plans_without_overselling(users):
    khalid = users["khalid"]
    plan = matching.recommend_plan(7, [1, 2])
    assert [p["lot_code"] for p in plan["plan"]] == ["GO-TOM-03", "GO-TOM-02"]  # multi-lot plan
    assert plan["shortfall"] == 0 and plan["covered"] == 80
    scores = [r["total_score"] for r in plan["ranked"]]
    assert scores == sorted(scores, reverse=True)
    ids = matching.execute_plan(khalid, 7, [{"lot_id": p["lot_id"], "quantity": p["quantity"]} for p in plan["plan"]])
    assert len(ids) == 2 and progress(7)["status"] == "ALLOCATED"
    assert matching.recommend_plan(7)["plan"] == []     # nothing outstanding any more


def test_matching_excludes_ineligible_lots(db):
    _, ranked = matching.rank_lots(7)
    codes = {r["lot_code"] for r in ranked}
    assert "DD-TOM-01" not in codes                     # expired
    assert "GO-TOM-01" not in codes                     # nothing available
    _, ranked = matching.rank_lots(6)                   # fulfilled request
    assert ranked == []


def test_matching_rejects_stale_plan(users):
    """If stock changes after the plan was shown, confirming it fails safely."""
    plan = matching.recommend_plan(7, [3, 4])
    inventory.record_loss(users["mariam"], 13, "50", "Spoiled before confirmation")
    with pytest.raises(ValidationError, match="available"):
        matching.execute_plan(users["mariam"], 7, [{"lot_id": p["lot_id"], "quantity": p["quantity"]} for p in plan["plan"]])
    assert stock(13)["reserved"] == 0
