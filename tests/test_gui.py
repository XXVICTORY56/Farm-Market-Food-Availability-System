"""GUI workflows through the Flask test client (forms, CSRF, role views, friendly errors)."""
from __future__ import annotations

import datetime as dt
import io
import re

import pytest
from PIL import Image

from app import app
from farm_market import db as dbm

TODAY = dt.date.today()


@pytest.fixture
def client(db):
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def login(c, user_id):
    c.post("/switch-user", data={"user_id": user_id})


def token(c, page="/assistant"):
    """Read the CSRF token from a rendered form, exactly as a browser would submit it."""
    html = c.get(page).get_data(as_text=True)
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert m, "form has no CSRF token"
    return m.group(1)


def flashes(resp):
    return re.findall(r'class="flash (\w+)">([^<]+)', resp.get_data(as_text=True))


def test_every_page_renders_for_its_role(client):
    pages = {2: ["/", "/farmer/farms", "/farmer/cycles", "/farmer/lots", "/lots/1", "/farmer/requests", "/requests/7",
                 "/matching", "/matching/7", "/records", "/records?view=requests&status=OPEN", "/assistant"],
             6: ["/", "/market/search", "/market/search?crop_id=5&unit=g", "/market/requests", "/market/deliveries",
                 "/requests/3", "/matching", "/matching/3", "/matching/7"],
             1: ["/", "/admin/users", "/admin/reference", "/admin/records", "/records?view=lots&availability=expired"]}
    for uid, paths in pages.items():
        login(client, uid)
        for p in paths:
            r = client.get(p)
            assert r.status_code == 200, (uid, p)
            assert not [m for cat, m in flashes(r) if cat == "error"], (uid, p)


def test_role_pages_are_protected(client):
    login(client, 6)
    r = client.get("/admin/users", follow_redirects=True)
    assert ("error", "Access denied: this page is not available for your role.") in flashes(r)


def test_post_without_csrf_token_is_rejected(client):
    login(client, 6)
    r = client.post("/market/requests", data={"crop_id": 1, "requested_quantity": 5, "unit_code": "kg",
                                              "needed_by_date": TODAY.isoformat()})
    assert r.status_code == 400


def test_full_market_and_farmer_workflow(client):
    # market buyer creates a request
    login(client, 6)
    t = token(client)
    r = client.post("/market/requests", data={"csrf_token": t, "crop_id": 2, "requested_quantity": "100",
                                              "unit_code": "kg", "needed_by_date": TODAY.isoformat()},
                    follow_redirects=True)
    assert any("created" in m for _, m in flashes(r))
    req_id = dbm.query_one("SELECT MAX(request_id) AS id FROM MarketRequests")["id"]

    # farmer tries to over-allocate -> friendly message, nothing saved
    login(client, 2)
    t = token(client)
    r = client.post(f"/requests/{req_id}/allocate", data={"csrf_token": t, "lot_id": 4, "quantity": "500"},
                    follow_redirects=True)
    assert ("error", "Cannot allocate 500.000 kg: only 122.000 kg is available in lot GO-CUC-02.") in flashes(r)
    assert dbm.query("SELECT * FROM Allocations WHERE request_id = %s", (req_id,)) == []

    # valid allocation
    r = client.post(f"/requests/{req_id}/allocate", data={"csrf_token": t, "lot_id": 4, "quantity": "100"},
                    follow_redirects=True)
    assert any("reserved" in m for _, m in flashes(r))
    alloc = dbm.query_one("SELECT allocation_id FROM Allocations WHERE request_id = %s", (req_id,))["allocation_id"]

    # buyer confirms a partial delivery
    login(client, 6)
    t = token(client)
    r = client.post("/market/deliveries", data={"csrf_token": t, "allocation_id": alloc, "received_quantity": "90",
                                                "outcome": "RETURNED_TO_FARM", "reason": "10 kg not loaded"},
                    follow_redirects=True)
    assert any("receipt" in m for _, m in flashes(r))
    st = dbm.query_one("SELECT status FROM MarketRequests WHERE request_id = %s", (req_id,))["status"]
    assert st == "PARTIALLY_FULFILLED"


def test_harvest_with_image_survives_restart(client):
    login(client, 2)
    t = token(client)
    buf = io.BytesIO()
    Image.new("RGB", (60, 40), (10, 150, 20)).save(buf, format="PNG")
    r = client.post("/farmer/lots", data={"csrf_token": t, "cycle_id": "2", "harvest_date": TODAY.isoformat(),
                                          "harvested_quantity": "75", "unit_code": "kg", "quality_grade": "A",
                                          "image": (io.BytesIO(buf.getvalue()), "cucumbers.png")},
                    content_type="multipart/form-data", follow_redirects=True)
    assert any("Image uploaded" in m for _, m in flashes(r))
    image_id = dbm.query_one("SELECT MAX(image_id) AS id FROM HarvestLotImages")["id"]
    # a brand-new client (as after an application restart) still gets the image from the database
    with app.test_client() as fresh:
        img = fresh.get(f"/image/{image_id}")
        assert img.status_code == 200 and img.mimetype == "image/png" and img.data == buf.getvalue()


def test_invalid_upload_shows_friendly_message(client):
    login(client, 2)
    t = token(client)
    r = client.post("/lots/2/image", data={"csrf_token": t, "image": (io.BytesIO(b"plain text"), "evil.png")},
                    content_type="multipart/form-data", follow_redirects=True)
    assert ("error", "The file is not a valid JPG or PNG image.") in flashes(r)


def test_smart_matching_confirm_through_gui(client):
    login(client, 2)
    t = token(client)
    r = client.post("/matching/7", data={"csrf_token": t, "lot_id": ["14", "2"], "quantity": ["60", "20"],
                                         "use": ["14", "2"]}, follow_redirects=True)
    assert any("Plan confirmed" in m for _, m in flashes(r))
    assert dbm.query_one("SELECT status FROM MarketRequests WHERE request_id = 7")["status"] == "ALLOCATED"


def test_missing_image_shows_placeholder(client):
    r = client.get("/image/7")
    assert r.status_code == 200 and r.mimetype == "image/svg+xml"


def test_smart_match_is_buyer_first(client):
    """Buyers see the best supplier from all farms (view only); farmers see it as information with an optional reserve."""
    login(client, 6)
    page = client.get("/matching").get_data(as_text=True)
    assert "Best supplier" in page and "DD-TOM-02" in page          # best lot from any farm for request #7
    page = client.get("/matching/7").get_data(as_text=True)
    assert "Best match" in page and "Reserve this plan" not in page
    assert "Smart match" in client.get("/").get_data(as_text=True)   # easy to find from the buyer home page
    login(client, 2)
    page = client.get("/matching/7").get_data(as_text=True)
    assert "For your information" in page and "Reserve this plan in one click" in page
    assert "DD-TOM-02" not in page                                   # farmers only see their own lots
