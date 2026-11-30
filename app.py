"""Local Farm and Market Food Availability System - Flask GUI.

Run:  python app.py        then open http://127.0.0.1:5000
"""
from __future__ import annotations

import logging
import re
import secrets
from functools import wraps

from flask import (Flask, Response, abort, flash, g, redirect, render_template, request, session, url_for)
from markupsafe import Markup, escape

from farm_market.config import settings
from farm_market.db import AppError, enable_pool, friendly_error, ping
from farm_market.services import admin as admin_svc
from farm_market.services import analytics, charts, common, images, inventory, matching
from farm_market.services import requests as req_svc
from farm_market.services.common import fmt_qty

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
app = Flask(__name__, template_folder="farm_market/templates", static_folder="farm_market/static")
app.secret_key = settings.secret_key
app.config["MAX_CONTENT_LENGTH"] = settings.max_image_bytes + 64 * 1024
app.jinja_env.filters["q"] = fmt_qty


def simple_markdown(text: str) -> Markup:
    """Show the assistant's **bold** and '* item' lists as formatting. Text is escaped first, so it stays safe."""
    out = str(escape(text or ""))
    out = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", out)
    out = re.sub(r"(?m)^\s*[*-]\s+", "• ", out)
    return Markup(out)


app.jinja_env.filters["md"] = simple_markdown


# ---------------------------------------------------------------- session user, CSRF, errors
@app.before_request
def load_user():
    g.user = None
    g.db_ok = True
    if request.endpoint in ("static", "image"):
        return
    if not ping():
        g.db_ok = False
        if request.endpoint != "db_down":
            return redirect(url_for("db_down"))
        return
    uid = session.get("user_id")
    if uid:
        try:
            g.user = common.get_user(uid)
            g.user["farm_ids"] = common.assigned_farm_ids(g.user)
        except AppError:
            session.pop("user_id", None)
    if request.method == "POST" and request.endpoint != "switch_user":
        expected = session.get("csrf_token")
        if not expected or request.form.get("csrf_token") != expected:
            abort(400, "The form expired. Please reload the page and try again.")


def get_csrf_token() -> str:
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(16)
    return session["csrf_token"]


app.jinja_env.globals["get_csrf_token"] = get_csrf_token  # globals are visible inside imported macros


@app.context_processor
def inject():
    users = []
    if g.get("db_ok", True):
        try:
            users = common.demo_users()
        except Exception:
            users = []
    return {"me": g.get("user"), "demo_users": users, "today_date": common.today()}


def login_required(*roles):
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            if not g.user:
                flash("Choose a demonstration user first.", "warning")
                return redirect(url_for("home"))
            if roles and g.user["role"] not in roles:
                flash("Access denied: this page is not available for your role.", "error")
                return redirect(url_for("home"))
            return fn(*a, **kw)
        return wrapper
    return deco


def attempt(fn, success: str | None = None):
    """Run a service call; show a friendly message instead of a raw Python/SQL error."""
    try:
        result = fn()
        if success:
            flash(success.format(result=result), "success")
        return True, result
    except Exception as exc:  # AppError or database error -> nothing was saved (transaction rolled back)
        flash(friendly_error(exc), "error")
        return False, None


def back(default: str):
    return redirect(request.form.get("next") or request.referrer or default)


@app.errorhandler(400)
def bad_request(e):
    return render_template("error.html", title="Request problem", message=e.description), 400


@app.errorhandler(404)
def not_found(e):
    return render_template("error.html", title="Not found", message="That page or record does not exist."), 404


@app.errorhandler(413)
def too_large(e):
    flash("The uploaded file is too large (maximum 5 MB).", "error")
    return redirect(request.referrer or url_for("home"))


@app.errorhandler(Exception)
def unexpected(e):
    if hasattr(e, "code") and isinstance(getattr(e, "code"), int):
        return e
    app.logger.exception("Unhandled error")
    return render_template("error.html", title="Something went wrong", message=friendly_error(e)), 500


@app.route("/db-down")
def db_down():
    if ping():
        return redirect(url_for("home"))
    return render_template("error.html", title="Database unavailable",
                           message="The database is unavailable right now. Check that MySQL is running and the "
                                   "settings in .env are correct, then reload this page."), 503


# ---------------------------------------------------------------- home / user selection
@app.route("/")
def home():
    ctx = {}
    if g.user:
        role = g.user["role"]
        if role == "FARMER":
            ctx["summary"] = inventory.farm_summary(g.user["farm_ids"])
            ctx["open_requests"] = req_svc.list_requests(open_only=True)[:8]
        elif role == "MARKET_BUYER":
            ctx["my_requests"] = req_svc.list_requests(market_id=g.user["market_id"])
            ctx["to_confirm"] = req_svc.allocations_for_market(g.user)
        else:
            ctx["discrepancies"] = req_svc.receipts(discrepancies_only=True)
            ctx["recent"] = admin_svc.movements(limit=10)
    return render_template("home.html", **ctx)


@app.post("/switch-user")
def switch_user():
    uid = request.form.get("user_id")
    if not uid:
        session.pop("user_id", None)
        return redirect(url_for("home"))
    ok, user = attempt(lambda: common.get_user(uid))
    if ok:
        session["user_id"] = user["user_id"]
        flash(f"You are now {user['full_name']} ({user['role'].replace('_', ' ').title()}).", "success")
    return redirect(url_for("home"))


# ---------------------------------------------------------------- farmer: farms & cycles
@app.route("/farmer/farms", methods=["GET", "POST"])
@login_required("FARMER")
def farmer_farms():
    if request.method == "POST":
        ok, _ = attempt(lambda: inventory.add_farm(g.user, request.form), "Farm added and assigned to you.")
        return redirect(url_for("farmer_farms")) if ok else render_farms(request.form)
    return render_farms({})


def render_farms(form):
    return render_template("farmer_farms.html", farms=inventory.list_farms(g.user),
                           summary=inventory.farm_summary(common.assigned_farm_ids(g.user)),
                           ref=common.reference_lists(), form=form)


@app.route("/farmer/cycles", methods=["GET", "POST"])
@login_required("FARMER")
def farmer_cycles():
    form = {}
    if request.method == "POST":
        if request.form.get("action") == "status":
            attempt(lambda: inventory.update_cycle_status(g.user, request.form.get("cycle_id"), request.form.get("status")),
                    "Crop cycle status updated.")
            return redirect(url_for("farmer_cycles"))
        ok, _ = attempt(lambda: inventory.add_crop_cycle(g.user, request.form), "Crop cycle #{result} added.")
        if ok:
            return redirect(url_for("farmer_cycles"))
        form = request.form
    return render_template("farmer_cycles.html", cycles=inventory.list_cycles(g.user), farms=inventory.list_farms(g.user),
                           ref=common.reference_lists(), statuses=inventory.CYCLE_STATUSES, form=form,
                           today=common.today().isoformat())


# ---------------------------------------------------------------- farmer: harvest lots
@app.route("/farmer/lots", methods=["GET", "POST"])
@login_required("FARMER")
def farmer_lots():
    form = {}
    if request.method == "POST":
        ok, lot_id = attempt(lambda: inventory.record_harvest_lot(g.user, request.form), "Harvest lot recorded.")
        if ok:
            f = request.files.get("image")
            if f and f.filename:
                attempt(lambda: images.add_image(g.user, lot_id, f.filename, f.read()), "Image uploaded.")
            return redirect(url_for("lot_detail", lot_id=lot_id))
        form = request.form
    cycles = [c for c in inventory.list_cycles(g.user) if c["status"] not in ("COMPLETED", "CANCELLED")]
    return render_template("farmer_lots.html", lots=inventory.lot_stock(farm_ids=g.user["farm_ids"]),
                           expected=inventory.expected_harvest(g.user["farm_ids"]), cycles=cycles,
                           ref=common.reference_lists(), form=form, today=common.today().isoformat())


@app.route("/lots/<int:lot_id>")
@login_required()
def lot_detail(lot_id):
    ok, lot = attempt(lambda: inventory.lot_detail(lot_id))
    if not ok:
        return redirect(url_for("home"))
    can_edit = g.user["role"] == "FARMER" and lot["farm_id"] in g.user["farm_ids"]
    return render_template("lot_detail.html", lot=lot, imgs=images.list_images(lot_id), can_edit=can_edit)


@app.post("/lots/<int:lot_id>/image")
@login_required("FARMER")
def upload_image(lot_id):
    f = request.files.get("image")
    if not f or not f.filename:
        flash("Choose a JPG or PNG file to upload.", "error")
    else:
        attempt(lambda: images.add_image(g.user, lot_id, f.filename, f.read()), "Image uploaded.")
    return redirect(url_for("lot_detail", lot_id=lot_id))


@app.post("/images/<int:image_id>/remove")
@login_required("FARMER")
def remove_image(image_id):
    attempt(lambda: images.deactivate_image(g.user, image_id), "Image removed (kept in history).")
    return back(url_for("farmer_lots"))


@app.post("/lots/<int:lot_id>/loss")
@login_required("FARMER")
def record_loss(lot_id):
    attempt(lambda: inventory.record_loss(g.user, lot_id, request.form.get("quantity"), request.form.get("reason")),
            "Loss recorded.")
    return redirect(url_for("lot_detail", lot_id=lot_id))


@app.post("/lots/<int:lot_id>/correction")
@login_required("ADMIN")
def record_correction(lot_id):
    attempt(lambda: inventory.record_correction(g.user, lot_id, request.form.get("delta"), request.form.get("reason")),
            "Approved correction recorded.")
    return redirect(url_for("lot_detail", lot_id=lot_id))


@app.route("/image/<int:image_id>")
def image(image_id):
    try:
        found = images.get_image(image_id)
    except Exception:
        found = None
    if not found:
        return Response(images.PLACEHOLDER_SVG, mimetype="image/svg+xml", headers={"Cache-Control": "no-store"})
    data, mime = found
    return Response(data, mimetype=mime, headers={"Cache-Control": "private, max-age=300"})


# ---------------------------------------------------------------- requests (shared)
@app.route("/requests/<int:request_id>")
@login_required()
def request_detail(request_id):
    ok, r = attempt(lambda: req_svc.request_detail(request_id))
    if not ok:
        return redirect(url_for("home"))
    my_lots = []
    if g.user["role"] == "FARMER" and r["status"] in req_svc.OPEN_STATUSES:
        my_lots = [lot for lot in inventory.lot_stock(farm_ids=g.user["farm_ids"], crop_id=r["crop_id"], only_available=True)
                   if not lot["sell_by_date"] or lot["sell_by_date"] >= common.today()]
    owner = g.user["role"] == "MARKET_BUYER" and g.user["market_id"] == r["market_id"]
    return render_template("request_detail.html", r=r, my_lots=my_lots, owner=owner)


@app.post("/requests/<int:request_id>/allocate")
@login_required("FARMER")
def allocate(request_id):
    attempt(lambda: req_svc.allocate(g.user, request_id, request.form.get("lot_id"), request.form.get("quantity")),
            "Allocation #{result} reserved.")
    return redirect(url_for("request_detail", request_id=request_id))


@app.post("/allocations/<int:allocation_id>/release")
@login_required("FARMER", "MARKET_BUYER")
def release(allocation_id):
    attempt(lambda: req_svc.release_allocation(g.user, allocation_id, request.form.get("reason")),
            "Reservation released.")
    return back(url_for("home"))


@app.route("/farmer/requests")
@login_required("FARMER")
def farmer_requests():
    rows = req_svc.list_requests(crop_id=request.args.get("crop_id") or None, emirate=request.args.get("emirate") or None,
                                 status=request.args.get("status") or None,
                                 open_only=not request.args.get("status"))
    return render_template("farmer_requests.html", rows=rows, ref=common.reference_lists(), args=request.args,
                           statuses=req_svc.OPEN_STATUSES + req_svc.FINAL_STATUSES)


# ---------------------------------------------------------------- ADVANCED FEATURE: smart demand matching
@app.route("/matching/<int:request_id>", methods=["GET", "POST"])
@login_required("FARMER", "MARKET_BUYER")
def smart_matching(request_id):
    farm_ids = g.user["farm_ids"] if g.user["role"] == "FARMER" else None
    if request.method == "POST":
        require_farmer = g.user["role"] == "FARMER"
        if not require_farmer:
            flash("Only farmers can confirm allocations.", "error")
            return redirect(url_for("smart_matching", request_id=request_id))
        lot_ids = request.form.getlist("lot_id")
        qtys = request.form.getlist("quantity")
        chosen = set(request.form.getlist("use"))
        items = [{"lot_id": lid, "quantity": q} for lid, q in zip(lot_ids, qtys) if lid in chosen]
        ok, ids = attempt(lambda: matching.execute_plan(g.user, request_id, items),
                          "Plan confirmed: all allocations reserved in one transaction.")
        if ok:
            flash(f"Allocations: {', '.join('#' + str(i) for i in ids)}", "success")
            return redirect(url_for("request_detail", request_id=request_id))
    ok, plan = attempt(lambda: matching.recommend_plan(request_id, farm_ids))
    if not ok:
        return redirect(url_for("home"))
    thumbs = {}
    for x in plan["ranked"][:3]:                      # photos for the top suppliers
        imgs = images.list_images(x["lot_id"])
        thumbs[x["lot_id"]] = imgs[0]["image_id"] if imgs else None
    return render_template("matching.html", p=plan, weights=matching.WEIGHTS, farmer=g.user["role"] == "FARMER",
                           thumbs=thumbs)


@app.route("/matching")
@login_required("FARMER", "MARKET_BUYER")
def smart_match_home():
    """Smart match start page: open requests with the best supplier found for each one."""
    if g.user["role"] == "MARKET_BUYER":
        rows = req_svc.list_requests(market_id=g.user["market_id"], open_only=True)
        farm_ids = None
    else:
        rows = req_svc.list_requests(open_only=True)
        farm_ids = g.user["farm_ids"]
    for r in rows[:15]:
        try:
            plan = matching.recommend_plan(r["request_id"], farm_ids)
            r["best"] = plan["ranked"][0] if plan["ranked"] else None
            r["covered"], r["shortfall"] = plan["covered"], plan["shortfall"]
        except AppError:
            r["best"] = None
    return render_template("matching_home.html", rows=rows[:15], weights=matching.WEIGHTS,
                           farmer=g.user["role"] == "FARMER")


# ---------------------------------------------------------------- market buyer
@app.route("/market/search")
@login_required()
def market_search():
    a = request.args
    rows, searched = [], bool(a)
    if searched:
        ok, rows = attempt(lambda: req_svc.search_available(
            crop_id=a.get("crop_id") or None, emirate=a.get("emirate") or None, min_qty=a.get("min_qty") or None,
            unit=a.get("unit") or None, available_by=a.get("available_by") or None, farm_id=a.get("farm_id") or None))
        rows = rows or []
    else:
        rows = req_svc.search_available()
    thumbs = {}
    for r in rows:
        if r.get("image_count"):
            imgs = images.list_images(r["lot_id"])
            thumbs[r["lot_id"]] = imgs[0]["image_id"] if imgs else None
    return render_template("market_search.html", rows=rows, ref=common.reference_lists(), args=a, thumbs=thumbs,
                           searched=searched)


@app.route("/market/requests", methods=["GET", "POST"])
@login_required("MARKET_BUYER")
def market_requests():
    form = dict(request.args)
    if request.method == "POST":
        action = request.form.get("action")
        if action == "update":
            attempt(lambda: req_svc.update_request(g.user, request.form.get("request_id"), request.form), "Request updated.")
            return redirect(url_for("request_detail", request_id=request.form.get("request_id")))
        if action == "close":
            attempt(lambda: req_svc.close_request(g.user, request.form.get("request_id"), request.form.get("reason")),
                    "Request {result}.")
            return redirect(url_for("request_detail", request_id=request.form.get("request_id")))
        ok, rid = attempt(lambda: req_svc.create_request(g.user, request.form), "Request #{result} created.")
        if ok:
            return redirect(url_for("request_detail", request_id=rid))
        form = request.form
    return render_template("market_requests.html", rows=req_svc.list_requests(market_id=g.user["market_id"]),
                           ref=common.reference_lists(), form=form, today=common.today().isoformat())


@app.route("/market/deliveries", methods=["GET", "POST"])
@login_required("MARKET_BUYER")
def market_deliveries():
    if request.method == "POST":
        f = request.form
        attempt(lambda: req_svc.confirm_receipt(g.user, f.get("allocation_id"), f.get("received_quantity"),
                                                f.get("outcome") or None, f.get("reason")),
                "Delivery receipt #{result} recorded.")
        return redirect(url_for("market_deliveries"))
    return render_template("market_deliveries.html", pending=req_svc.allocations_for_market(g.user),
                           done=req_svc.receipts(market_id=g.user["market_id"]))


# ---------------------------------------------------------------- administrator
@app.route("/admin/users", methods=["GET", "POST"])
@login_required("ADMIN")
def admin_users():
    form = {}
    if request.method == "POST":
        f = request.form
        action = f.get("action")
        if action == "toggle":
            attempt(lambda: admin_svc.set_active(g.user, "Users", f.get("key"), f.get("active") == "1"), "User updated.")
        elif action == "assign":
            attempt(lambda: admin_svc.assign_farm(g.user, f.get("user_id"), f.get("farm_id"), f.get("active") == "1"),
                    "Farm assignment updated.")
        else:
            ok, _ = attempt(lambda: admin_svc.create_user(g.user, f), "User #{result} created.")
            if not ok:
                form = f
        if not form:
            return redirect(url_for("admin_users"))
    return render_template("admin_users.html", users=admin_svc.list_users(), ref=common.reference_lists(),
                           roles=common.ROLES, form=form)


@app.route("/admin/reference", methods=["GET", "POST"])
@login_required("ADMIN")
def admin_reference():
    if request.method == "POST":
        f = request.form
        action = f.get("action")
        handlers = {
            "crop": (lambda: admin_svc.add_crop(g.user, f), "Crop added."),
            "unit": (lambda: admin_svc.add_unit(g.user, f), "Unit added."),
            "conversion": (lambda: admin_svc.add_conversion(g.user, f), "Conversion (and inverse) added."),
            "market": (lambda: admin_svc.add_market(g.user, f), "Market added."),
            "toggle": (lambda: admin_svc.set_active(g.user, f.get("table"), f.get("key"), f.get("active") == "1"),
                       "Record updated."),
        }
        if action in handlers:
            attempt(*handlers[action])
        return redirect(url_for("admin_reference") + (f"#{action}" if action != "toggle" else ""))
    return render_template("admin_reference.html", t=admin_svc.reference_tables(), categories=admin_svc.CATEGORIES,
                           unit_types=admin_svc.UNIT_TYPES)


@app.route("/admin/records")
@login_required("ADMIN")
def admin_records():
    a = request.args
    ok, moves = attempt(lambda: admin_svc.movements(lot_id=a.get("lot_id") or None, movement_type=a.get("type") or None,
                                                    farm_id=a.get("farm_id") or None, date_from=a.get("from") or None,
                                                    date_to=a.get("to") or None))
    return render_template("admin_records.html", moves=moves or [], history=admin_svc.status_history(),
                           receipts=req_svc.receipts(), ref=common.reference_lists(), args=a,
                           types=("HARVEST_ADDED", "RESERVED", "RESERVATION_RELEASED", "DELIVERED", "TRANSIT_LOSS",
                                  "LOSS", "CORRECTION"))


# ---------------------------------------------------------------- SECOND ADVANCED FEATURE: analytics and reports
ANALYTICS_FILTERS = ("crop_id", "emirate", "date_from", "date_to")


def _analytics_args() -> dict:
    return {k: request.args.get(k) for k in ANALYTICS_FILTERS if request.args.get(k)}


@app.route("/admin/analytics")
@login_required("ADMIN")
def admin_analytics():
    args = _analytics_args()
    ok, d = attempt(lambda: analytics.dashboard(**args))
    if not ok:
        args = {}
        d = analytics.dashboard()
    kg_rows = [r for r in d["supply"]["rows"] if r["unit"] == "kg" and (r["available"] > 0 or r["demand"] > 0)]
    chart_supply = charts.grouped_bars(kg_rows, "crop_name", "available", "demand", "Available supply", "Open demand", "kg")
    chart_ageing = charts.column_bars(d["loss"]["ageing"], "bucket", "lots", "available lots", "lot_codes")
    return render_template("admin_analytics.html", d=d, args=args, ref=common.reference_lists(),
                           chart_supply=chart_supply, chart_ageing=chart_ageing)


@app.route("/admin/analytics/export/<section>")
@login_required("ADMIN")
def analytics_export(section):
    ok, result = attempt(lambda: analytics.csv_export(section, **_analytics_args()))
    if not ok:
        return redirect(url_for("admin_analytics", **_analytics_args()))
    name, text = result
    return Response(text, mimetype="text/csv", headers={"Content-Disposition": f'attachment; filename="{name}"'})


# ---------------------------------------------------------------- search & status views (all roles)
@app.route("/records")
@login_required()
def records():
    a = request.args
    view = a.get("view", "lots")
    rows: list = []
    if view == "lots":
        ok, rows = attempt(lambda: _filter_lots(a))
    else:
        ok, rows = attempt(lambda: req_svc.list_requests(
            market_id=a.get("market_id") or None, crop_id=a.get("crop_id") or None, status=a.get("status") or None,
            emirate=a.get("emirate") or None, date_from=a.get("from") or None, date_to=a.get("to") or None))
    return render_template("records.html", rows=rows or [], view=view, args=a, ref=common.reference_lists(),
                           statuses=req_svc.OPEN_STATUSES + req_svc.FINAL_STATUSES)


def _filter_lots(a):
    rows = inventory.lot_stock(farm_ids=[int(a["farm_id"])] if a.get("farm_id") else None,
                               crop_id=a.get("crop_id") or None, emirate=a.get("emirate") or None,
                               only_available=a.get("availability") == "available")
    d_from = common.parse_date(a.get("from"), "From", required=False)
    d_to = common.parse_date(a.get("to"), "To", required=False)
    avail = a.get("availability")
    out = []
    for r in rows:
        if d_from and r["harvest_date"] < d_from or d_to and r["harvest_date"] > d_to:
            continue
        if avail == "reserved" and common.dec(r["reserved"]) <= 0:
            continue
        if avail == "sold_out" and common.dec(r["on_hand"]) > 0:
            continue
        if avail == "expired" and not (r["sell_by_date"] and r["sell_by_date"] < common.today()):
            continue
        out.append(r)
    return out


# ---------------------------------------------------------------- LangChain assistant
@app.route("/assistant", methods=["GET", "POST"])
@login_required()
def assistant():
    from farm_market.assistant import agent

    chat = session.get("chat", [])
    reply = None
    if request.method == "POST":
        if request.form.get("action") == "clear":
            session["chat"] = []
            return redirect(url_for("assistant"))
        question = request.form.get("question", "")
        user = dict(g.user)
        if user["role"] == "FARMER":
            user["farm_names"] = [f["farm_name"] for f in inventory.list_farms(g.user)]
        reply = agent.ask(question, user, history=[(m["role"], m["text"]) for m in chat])
        chat = (chat + [{"role": "user", "text": question}, {"role": "assistant", "text": reply.answer}])[-12:]
        session["chat"] = chat
    return render_template("assistant.html", chat=chat, reply=reply, ref=common.reference_lists())


if __name__ == "__main__":
    import os
    enable_pool()  # reuse open MySQL connections so pages load quickly
    # Default: this computer only. Set APP_HOST=0.0.0.0 to allow other devices on the same network.
    app.run(host=os.getenv("APP_HOST", "127.0.0.1"), port=5000, debug=False)
