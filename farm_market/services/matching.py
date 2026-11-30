"""ADVANCED FEATURE - Smart demand matching.

For a market request, rank the harvest lots that can supply it and recommend a
(multi-lot) allocation plan. The farmer reviews the plan in the GUI and confirms;
the plan is then executed in ONE transaction with row locks, re-checking every
rule, so it can never oversell.

Eligibility (hard rules, applied in SQL)
  * same crop as the request, lot active, unreserved quantity > 0
  * harvested on or before the needed-by date (available in time)
  * sell-by date is empty or not before max(today, needed-by date)
  * lot unit equals the request unit or a documented conversion exists

Ranking criteria (each scored 0..1 in SQL, then weighted)
  1. Quantity coverage  35%  min(available / outstanding, 1)
  2. Distance           30%  1 - min(km / 300, 1)   (haversine, farm -> market)
  3. Freshness          20%  1 - min(days since harvest / 21, 1)
  4. Quality grade      15%  A = 1.0, B = 0.6, C = 0.2
"""
from __future__ import annotations

from decimal import ROUND_DOWN, Decimal

from ..db import NotFound, ValidationError, query, query_one, transaction
from .common import EPS, Q, dec, require_role, to_int, qty
from .requests import FINAL_STATUSES, _allocate

WEIGHTS = {"coverage": Decimal("0.35"), "distance": Decimal("0.30"),
           "freshness": Decimal("0.20"), "quality": Decimal("0.15")}
MAX_KM, FRESH_DAYS, MAX_LOTS = 300, 21, 5

_RANK_SQL = f"""
SELECT x.*,
       ROUND(0.35 * x.coverage_score + 0.30 * x.distance_score + 0.20 * x.freshness_score
             + 0.15 * x.quality_score, 4) AS total_score
FROM (
  SELECT s.lot_id, s.lot_code, s.farm_id, s.farm_name, s.emirate_code AS farm_emirate, s.crop_name,
         s.unit_code AS lot_unit, s.available, s.quality_grade, s.harvest_date, s.sell_by_date,
         mr.unit_code AS request_unit, mr.needed_by_date, m.emirate_code AS market_emirate,
         COALESCE(uc.factor, 1) AS factor,
         s.available * COALESCE(uc.factor, 1) AS available_in_request_unit,
         DATEDIFF(CURDATE(), s.harvest_date) AS days_since_harvest,
         6371 * 2 * ASIN(SQRT(POWER(SIN(RADIANS(f.latitude - m.latitude) / 2), 2)
             + COS(RADIANS(m.latitude)) * COS(RADIANS(f.latitude))
             * POWER(SIN(RADIANS(f.longitude - m.longitude) / 2), 2))) AS distance_km,
         LEAST(s.available * COALESCE(uc.factor, 1) / %s, 1) AS coverage_score,
         1 - LEAST(6371 * 2 * ASIN(SQRT(POWER(SIN(RADIANS(f.latitude - m.latitude) / 2), 2)
             + COS(RADIANS(m.latitude)) * COS(RADIANS(f.latitude))
             * POWER(SIN(RADIANS(f.longitude - m.longitude) / 2), 2))) / {MAX_KM}, 1) AS distance_score,
         1 - LEAST(GREATEST(DATEDIFF(CURDATE(), s.harvest_date), 0) / {FRESH_DAYS}, 1) AS freshness_score,
         CASE s.quality_grade WHEN 'A' THEN 1.0 WHEN 'B' THEN 0.6 ELSE 0.2 END AS quality_score
    FROM MarketRequests mr
    JOIN Markets m      ON m.market_id = mr.market_id
    JOIN v_lot_stock s  ON s.crop_id = mr.crop_id
    JOIN Farms f        ON f.farm_id = s.farm_id
    LEFT JOIN UnitConversions uc ON uc.from_unit = s.unit_code AND uc.to_unit = mr.unit_code
   WHERE mr.request_id = %s
     AND s.is_active = TRUE AND f.is_active = TRUE
     AND s.available > 0
     AND s.harvest_date <= mr.needed_by_date
     AND (s.sell_by_date IS NULL OR s.sell_by_date >= GREATEST(CURDATE(), mr.needed_by_date))
     AND (s.unit_code = mr.unit_code OR uc.factor IS NOT NULL)
     {{farm_filter}}
) x
ORDER BY total_score DESC, x.lot_id
"""


def _request(request_id) -> dict:
    req = query_one("SELECT * FROM v_request_progress WHERE request_id = %s", (request_id,))
    if not req:
        raise NotFound("Market request not found.")
    req["outstanding_quantity"] = dec(req["outstanding_quantity"])
    return req


def rank_lots(request_id, farm_ids: list[int] | None = None) -> tuple[dict, list[dict]]:
    request_id = to_int(request_id, "Request")
    req = _request(request_id)
    outstanding = req["outstanding_quantity"]
    if req["status"] in FINAL_STATUSES or outstanding <= EPS:
        return req, []
    params: list = [outstanding, request_id]
    farm_filter = ""
    if farm_ids is not None:
        ids = farm_ids or [-1]
        farm_filter = "AND s.farm_id IN (" + ",".join(["%s"] * len(ids)) + ")"
        params += ids
    rows = query(_RANK_SQL.replace("{farm_filter}", farm_filter), params)
    for r in rows:
        for k in ("available", "available_in_request_unit"):
            r[k] = dec(r[k])
        r["factor"] = Decimal(str(r["factor"]))
        r["distance_km"] = round(float(r["distance_km"]), 1)
        r["total_score"] = round(float(r["total_score"]), 3)
        r["explanation"] = _explain(r, outstanding, req["unit_code"])
    return req, rows


def _explain(r: dict, outstanding: Decimal, unit: str) -> str:
    cover = min(r["available_in_request_unit"] / outstanding, Decimal(1)) if outstanding else Decimal(1)
    parts = [
        f"covers {cover * 100:.0f}% of the {outstanding} {unit} still needed",
        f"{r['distance_km']} km from the market" + (" (same emirate)" if r["farm_emirate"] == r["market_emirate"] else ""),
        f"harvested {r['days_since_harvest']} day(s) ago",
        f"grade {r['quality_grade']}",
    ]
    if r["lot_unit"] != unit:
        parts.append(f"converted {r['lot_unit']} -> {unit} (x{r['factor'].normalize()})")
    return "; ".join(parts)


def recommend_plan(request_id, farm_ids: list[int] | None = None) -> dict:
    """Greedy multi-lot plan over the ranked lots until the outstanding quantity is covered."""
    req, ranked = rank_lots(request_id, farm_ids)
    remaining = req["outstanding_quantity"]
    plan = []
    for r in ranked:
        if remaining <= EPS or len(plan) >= MAX_LOTS:
            break
        take_req = min(r["available_in_request_unit"], remaining)
        take_lot = (take_req / r["factor"]).quantize(Q, rounding=ROUND_DOWN)
        take_lot = min(take_lot, r["available"])
        if take_lot <= 0:
            continue
        take_req = (take_lot * r["factor"]).quantize(Q)
        plan.append({"lot_id": r["lot_id"], "lot_code": r["lot_code"], "farm_name": r["farm_name"],
                     "quantity": take_lot, "lot_unit": r["lot_unit"], "quantity_in_request_unit": take_req,
                     "score": r["total_score"], "explanation": r["explanation"]})
        remaining -= take_req
    covered = req["outstanding_quantity"] - max(remaining, Decimal(0))
    return {"request": req, "ranked": ranked, "plan": plan, "covered": covered.quantize(Q),
            "shortfall": max(remaining, Decimal(0)).quantize(Q), "unit": req["unit_code"]}


def execute_plan(user: dict, request_id, items: list[dict]) -> list[int]:
    """Execute a user-confirmed plan atomically. Any failure rolls back every allocation."""
    require_role(user, "FARMER")
    request_id = to_int(request_id, "Request")
    clean = []
    for it in items:
        q = qty(it.get("quantity"), "Planned quantity", allow_zero=True)
        if q > 0:
            clean.append((to_int(it.get("lot_id"), "Lot"), q))
    if not clean:
        raise ValidationError("The plan is empty. Select at least one lot with a quantity.")
    if len({lot for lot, _ in clean}) != len(clean):
        raise ValidationError("Each lot may appear only once in a plan.")
    clean.sort()  # lock lots in a fixed order to avoid deadlocks
    ids = []
    with transaction() as cur:
        for lot_id, q in clean:
            ids.append(_allocate(cur, user, request_id, lot_id, q, note="smart matching plan"))
    return ids
