"""Second advanced feature: data analytics and report generation (administrator dashboard)."""
from __future__ import annotations

import datetime as dt
import re

import pytest

from app import app
from farm_market import db as dbm
from farm_market.db import ValidationError
from farm_market.services import analytics as A
from farm_market.services import requests as rq
from farm_market.services.common import dec

TODAY = dt.date.today()


def by(rows, key):
    return {r[key]: r for r in rows}


def test_supply_vs_demand_matches_sql(db):
    rows = by(A.supply_vs_demand()["rows"], "crop_name")
    # tomato: available DD-TOM-02 90 + GO-TOM-02 30 + GO-TOM-03 60; DD-TOM-01 is expired and excluded
    assert rows["Tomato"]["available"] == 180
    # open demand: request #1 still needs 5 kg, request #7 needs 80 kg
    assert rows["Tomato"]["demand"] == 85 and rows["Tomato"]["open_requests"] == 2
    # capsicum demand is ordered in grams (40000 g outstanding) and converted to 40 kg
    assert rows["Capsicum"]["demand"] == 40 and rows["Capsicum"]["unit"] == "kg"
    # expected harvest is reported separately and never added to available stock
    assert rows["Tomato"]["expected"] == 1600 and rows["Mint"]["available"] == 0
    assert rows["Strawberry"]["unit"] == "box"           # count units are never added to kg


def test_shortage_is_detected(users):
    rq.create_request(users["saeed"], {"crop_id": 2, "requested_quantity": "500", "unit_code": "kg",
                                       "needed_by_date": TODAY.isoformat()})
    sd = by(A.supply_vs_demand()["rows"], "crop_name")
    assert sd["Cucumber"]["demand"] == 550 and sd["Cucumber"]["position"] == "Shortage"
    assert A.dashboard()["summary"]["shortage_crops"] == ["Cucumber"]


def test_fulfilment_and_discrepancies(db):
    data = A.fulfilment()
    m = by(data["rows"], "market_name")
    assert m["Aweer Produce Hall"]["fulfilled"] == 2 and m["Sharjah Green Souq"]["fulfilment_pct"] == 0
    assert m["Oasis City Market"]["discrepancies"] == 1
    assert sorted(dec(d["discrepancy_quantity"]) for d in data["discrepancies"]) == [-8, -5]
    s = A.dashboard()["summary"]
    assert s["deliveries"] == 6 and s["discrepancies"] == 2 and s["discrepancy_pct"] == 33.3
    assert s["requests"] == 9                            # cancelled request #9 is not counted


def test_loss_and_ageing(db):
    data = A.loss_and_ageing()
    loss = by(data["rows"], "crop_name")
    assert loss["Tomato"]["lost"] == 75 and loss["Tomato"]["loss_pct"] == 16.7   # 70 overripe + 5 in transit of 450 kg
    assert loss["Lettuce"]["lost"] == 5
    ageing = by(data["ageing"], "bucket")
    assert ageing["Expired"]["lots"] == 1 and ageing["Expired"]["lot_codes"] == "DD-TOM-01"
    assert sum(b["lots"] for b in data["ageing"]) == dbm.query_one(
        "SELECT COUNT(*) AS n FROM v_lot_stock WHERE is_active = TRUE AND available > 0")["n"]


def test_filters_change_every_analysis(db):
    rak = A.dashboard(emirate="RAK")
    assert {r["crop_name"] for r in rak["supply"]["rows"] if r["available"] > 0} == {"Tomato", "Capsicum"}
    tomato = A.dashboard(crop_id=1)
    assert {r["crop_name"] for r in tomato["supply"]["rows"]} == {"Tomato"}
    assert {r["crop_name"] for r in tomato["loss"]["rows"]} == {"Tomato"}
    future = A.dashboard(date_from=(TODAY + dt.timedelta(days=365)).isoformat())
    assert future["fulfilment"]["rows"] == [] and future["loss"]["rows"] == []      # empty result handled


def test_invalid_filters_are_rejected(db):
    with pytest.raises(ValidationError, match="'from' date"):
        A.dashboard(date_from="2026-12-01", date_to="2026-01-01")
    with pytest.raises(ValidationError, match="valid date"):
        A.dashboard(date_from="31/02/2026")
    with pytest.raises(ValidationError, match="Unknown report section"):
        A.csv_export("salaries")


def test_csv_export_uses_filters(db):
    name, text = A.csv_export("supply", emirate="RAK")
    lines = text.strip().splitlines()
    assert name == "supply_vs_demand.csv" and "emirate=RAK" in lines[0]
    assert lines[1].startswith("crop_name,unit,available")
    assert any(line.startswith("Tomato,kg,90,") for line in lines)
    for section in A.CSV_SECTIONS:
        assert A.csv_export(section)[1].count("\n") >= 2


def test_analytics_is_read_only(db):
    before = [dbm.query_one(f"SELECT COUNT(*) AS n FROM {t}")["n"] for t in ("StockMovements", "MarketRequests", "Allocations")]
    A.dashboard()
    for section in A.CSV_SECTIONS:
        A.csv_export(section)
    after = [dbm.query_one(f"SELECT COUNT(*) AS n FROM {t}")["n"] for t in ("StockMovements", "MarketRequests", "Allocations")]
    assert before == after


@pytest.fixture
def client(db):
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def test_dashboard_in_gui(client):
    client.post("/switch-user", data={"user_id": 1})
    html = client.get("/admin/analytics").get_data(as_text=True)
    assert "Supply versus demand" in html and "Request fulfilment" in html and "Produce loss and ageing" in html
    assert html.count("<svg") == 2                       # two charts
    assert "47.9%" in html                               # summary metric
    r = client.get("/admin/analytics/export/loss?crop_id=1")
    assert r.status_code == 200 and r.mimetype == "text/csv" and "Tomato" in r.get_data(as_text=True)
    bad = client.get("/admin/analytics?date_from=2026-12-01&date_to=2026-01-01").get_data(as_text=True)
    assert re.search(r"'from' date must be on or before", bad.replace("&#39;", "'"))


def test_dashboard_is_admin_only(client):
    client.post("/switch-user", data={"user_id": 6})
    r = client.get("/admin/analytics", follow_redirects=True)
    assert "Access denied" in r.get_data(as_text=True)
    assert client.get("/admin/analytics/export/supply").status_code == 302
