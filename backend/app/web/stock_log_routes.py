"""Daily closing stock log - a full checklist across every ingredient category.

This reuses the ingredients / ingredient_stock tables the order forecast
already reads from. One checklist page writes counts for all items in one save,
and /stock-log/history is the trace/audit log.
"""

import math

from fastapi import APIRouter, Request, Depends
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.clock import business_today, business_tz
from app.core.database import get_db
from app.services.stock_log_pdf import build_low_cover_stock_pdf
from app.services import home_stock, recipe_calibration, shell_pulse, stock_count, stock_reconcile
from app.web.deps import _tmpl, require_user
from app.web.reorder_routes import record_stock, _LATEST_GAS_SQL, _GAS_AVERAGE_SQL

router = APIRouter(tags=["stock-log"])

# Paper-sheet section order; anything else (e.g. Apparel) is appended after.
_CATEGORY_ORDER = [
    "Vegetables", "Dairy", "Dry Goods", "Frozen", "Spices", "Condiments",
    "Utilities", "Beverage - Resale", "Pulses",
]

_LIST_SQL = text("""
    with purchase_edits as (
        select target_id, max(repaired_at) as edited_at
          from cost_base_repair_log
         where target_table = 'purchases'
         group by target_id
    ), purchase_events as (
        select p.ingredient_id,
               max(greatest(p.created_at, coalesce(e.edited_at, p.created_at))) as event_at
          from purchases p
          left join purchase_edits e on e.target_id = p.id
         where p.deleted_at is null
         group by p.ingredient_id
    )
    select i.id as ingredient_id, i.name, i.unit, i.category, i.pack_size_g,
           s.on_hand_qty, s.stock_unit, s.counted_at, s.note, s.updated_by,
           v.daily_consumption, v.avg_interval_days,
           -- A stock count goes stale the moment a purchase lands after it --
           -- the shelf now holds more than the count says. Same rule Order
           -- Forecast uses (reorder_routes.py::_enrich) so the two pages
           -- can't disagree about whether a count is still trustworthy.
           case
             when s.on_hand_qty is not null
              and v.daily_consumption is not null
              and v.daily_consumption > 0
              and s.stock_unit = v.unit::text
              and (pe.event_at is null or s.counted_at > pe.event_at
                   or coalesce(s.note, '') like 'purchase_auto:%'
                   or coalesce(s.note, '') like 'transfer_in:%'
                   or coalesce(s.note, '') like 'transfer_out:%')
             then s.on_hand_qty / v.daily_consumption
             else null
           end as cover_days,
           (pe.event_at is not null and s.counted_at is not null
            and s.counted_at <= pe.event_at
            and coalesce(s.note, '') not like 'purchase_auto:%'
            and coalesce(s.note, '') not like 'transfer_in:%'
            and coalesce(s.note, '') not like 'transfer_out:%') as stock_stale,
           -- Order-derived qty comparison (v_stock_model_comparison, pre-existing
           -- view, not modified here). LEFT JOIN so a miss (e.g. non-'recipe'
           -- cost_role ingredients, which that view excludes) yields NULL, not 0 --
           -- the template renders NULL as "no data", never as a real zero count.
           smc.order_derived_qty, smc.order_derived_unit, smc.pct_diff
    from ingredients i
    left join lateral (
        -- Latest stock row of any kind, plus who wrote it -- shown on the
        -- Stock Log as "Updated <date> · <name>" under the on-hand figure.
        select st.on_hand_qty, st.unit::text as stock_unit, st.counted_at, st.note,
               uu.name as updated_by
        from ingredient_stock st
        left join users uu on uu.id = st.counted_by
        where st.ingredient_id = i.id
        order by st.counted_at desc, st.id desc
        limit 1
    ) s on true
    left join v_ingredient_reorder_forecast v on v.ingredient_id = i.id
    left join purchase_events pe on pe.ingredient_id = i.id
    left join v_stock_model_comparison smc on smc.ingredient_id = i.id
    where i.is_active
    order by i.category nulls last, i.name
""")

_HISTORY_SQL = text("""
    select s.id, i.name, i.category, s.on_hand_qty, s.unit, s.counted_at, s.note,
           u.name as counted_by_name
    from ingredient_stock s
    join ingredients i on i.id = s.ingredient_id
    left join users u on u.id = s.counted_by
    order by s.counted_at desc
    limit 400
""")


_AUDIT_SQL = text("""
    select * from (
        select s.id, i.name, s.on_hand_qty, s.unit::text as unit, s.counted_at, s.note,
               u.name as by_name,
               lag(s.on_hand_qty) over w as prev_qty, lag(s.unit::text) over w as prev_unit
          from ingredient_stock s
          join ingredients i on i.id = s.ingredient_id
          left join users u on u.id = s.counted_by
        window w as (partition by s.ingredient_id order by s.counted_at, s.id)
    ) x
    order by counted_at desc, id desc
    limit 500
""")


def _audit_source(note: str | None, by_name: str | None) -> tuple[str, str]:
    """(label, kind) for one ledger row; kind drives the badge colour."""
    n = (note or "").strip()
    low = n.lower()
    if low.startswith("system gravy_batch"):
        return "Gravy batch", "sys"
    if low.startswith("purchase_auto"):
        return "Purchase", "buy"
    for pre, label in (("petpooja_usage", "Petpooja sales"), ("zomato_usage", "Zomato sales"),
                       ("swiggy_usage", "Swiggy sales"), ("pace_usage", "Buying-pace estimate")):
        if low.startswith(pre):
            return label, "est"
    if low.startswith("transfer_in") or low.startswith("transfer_out"):
        return "Home transfer", "move"
    if low.startswith("system") or low.startswith("unit_fix"):
        return "System", "sys"
    if low == "reorder_required":
        return "Count (reorder flagged)", "count"
    return ("Count" if by_name else "Count / edit"), "count"


def audit_log(db: Session) -> list[dict]:
    rows = []
    for r in db.execute(_AUDIT_SQL).mappings().all():
        d = dict(r)
        d["counted_at"] = d["counted_at"].astimezone(business_tz())
        d["source"], d["kind"] = _audit_source(d["note"], d["by_name"])
        p = d["prev_qty"]
        d["delta"] = (float(d["on_hand_qty"]) - float(p)) if p is not None and d["prev_unit"] == d["unit"] else None
        rows.append(d)
    return rows


def _stock_rows(db: Session) -> list[dict]:
    rows = db.execute(_LIST_SQL).mappings().all()
    gas_reading = db.execute(_LATEST_GAS_SQL).mappings().first()
    gas_avg_per_day = db.execute(_GAS_AVERAGE_SQL).scalar()
    decorated: list[dict] = []
    for row in rows:
        r = dict(row)
        # counted_at is stored UTC (DB default now()); convert to IST for both
        # display and the "counted today" freshness check below.
        if r["counted_at"] is not None:
            r["counted_at"] = r["counted_at"].astimezone(business_tz())
        r["cover_qty"] = r["on_hand_qty"]
        cover = float(r["cover_days"]) if r["cover_days"] is not None else None
        if (
            r["name"] == "Cooking Gas" and gas_reading
            and gas_avg_per_day is not None and gas_avg_per_day > 0
        ):
            r["cover_qty"] = gas_reading["net_kg"]
            r["daily_consumption"] = gas_avg_per_day
            cover = float(gas_reading["net_kg"] / gas_avg_per_day)
            r["cover_source"] = "gas log"
        else:
            r["cover_source"] = "stock log"
        r["cover_days"] = cover
        r["cover_colour"] = (
            "red" if cover is not None and cover < 3
            else "orange" if cover is not None and cover < 7
            else "green" if cover is not None
            else "neutral"
        )
        pct_diff = float(r["pct_diff"]) if r["pct_diff"] is not None else None
        r["pct_diff"] = pct_diff
        r["pct_diff_colour"] = (
            None if pct_diff is None
            else "green" if pct_diff < 10
            else "yellow" if pct_diff <= 25
            else "red"
        )
        decorated.append(r)
    return decorated


@router.get("/stock-log", response_class=HTMLResponse)
def stock_log(request: Request, db: Session = Depends(get_db)):
    user, redir = require_user(request, db)
    if redir:
        return redir

    items = stock_count.stock_view(db)
    stock = [i for i in items if i["stockable"]]
    by_cat: dict[str, list] = {}
    for i in sorted(stock, key=lambda i: (stock_count.category_sort_key(i["category"]), i["name"].lower())):
        by_cat.setdefault(i["category"], []).append(i)
    kind, tonight = stock_count.tonights_list(items)
    return _tmpl(request, "stock_log.html", {
        "user": user,
        "summary": stock_count.summary(db, items),
        "categories": list(by_cat.items()),
        "tonight_kind": kind,
        "tonight_ids": [i["id"] for i in tonight],
        "first": stock_count.first_list(items),
        "disabled": stock_count.disabled_items(db),
        "shortfalls": stock_count.shortfalls(db),
        "calibration": recipe_calibration.suggestions(db),
        "ingested": stock_count.last_ingestion(db),
        "audit": audit_log(db),
    })


@router.get("/stock-reconcile", response_class=HTMLResponse)
def stock_reconcile_page(request: Request, db: Session = Depends(get_db)):
    user, redir = require_user(request, db)
    if redir:
        return redir
    return _tmpl(request, "stock_reconcile.html", {"user": user, **stock_reconcile.reconcile(db)})


@router.post("/stock-log/item/{ingredient_id}/count")
async def save_one_count(ingredient_id: int, request: Request, db: Session = Depends(get_db)):
    """One-step correction from the Stock Log: the quantity box saves on Enter
    or blur. Recorded as a real count by the signed-in owner."""
    user, redir = require_user(request, db)
    if redir:
        return JSONResponse({"error": "Sign in again"}, status_code=401)
    qty, body, bad = await _qty_body(request)   # rejects junk / nan / negative instead of failing with a 500
    if bad:
        return bad
    if qty >= 1e7:
        return JSONResponse({"error": "That quantity is too large"}, status_code=400)
    unit = db.execute(text("SELECT unit::text FROM ingredients WHERE id = :i AND is_active"),
                      {"i": ingredient_id}).scalar()
    if unit is None:
        return JSONResponse({"error": "Item not found"}, status_code=404)
    record_stock(db, ingredient_id, qty, unit, body.get("count_unit") or unit, user.id, "admin_edit")
    db.commit()
    shell_pulse.invalidate()
    return JSONResponse({"ok": True, "qty": qty, "unit": unit, "by": user.name})


async def _qty_body(request: Request):
    try:
        body = await request.json()
        qty = float(body.get("qty"))
    except (TypeError, ValueError, AttributeError):
        return None, None, JSONResponse({"error": "Enter a number"}, status_code=400)
    if not math.isfinite(qty) or qty < 0:
        return None, None, JSONResponse({"error": "Enter a quantity of zero or more"}, status_code=400)
    return qty, body, None


@router.post("/stock-log/item/{ingredient_id}/move")
async def move_to_restaurant(ingredient_id: int, request: Request, db: Session = Depends(get_db)):
    """Home -> restaurant: debits the home balance and credits the kitchen's in one
    transaction. Not a purchase: no cost, no expense."""
    user, redir = require_user(request, db)
    if redir:
        return JSONResponse({"error": "Sign in again"}, status_code=401)
    qty, body, err = await _qty_body(request)
    if err:
        return err
    if qty <= 0:
        return JSONResponse({"error": "Enter a quantity above zero"}, status_code=400)
    # "to" says where the quantity goes; it defaults to the restaurant (the original behaviour).
    move = home_stock.move_to_home if body.get("to") == "home" else home_stock.move_to_restaurant
    try:
        result = move(db, ingredient_id, qty, user.id, (body.get("note") or "")[:200])
    except home_stock.StockMoveError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    shell_pulse.invalidate()
    return JSONResponse({"ok": True, "by": user.name, **result})


@router.post("/stock-log/item/{ingredient_id}/home-count")
async def save_home_count(ingredient_id: int, request: Request, db: Session = Depends(get_db)):
    """Physical count of what is stored at home (also how opening home stock is set)."""
    user, redir = require_user(request, db)
    if redir:
        return JSONResponse({"error": "Sign in again"}, status_code=401)
    qty, _, err = await _qty_body(request)
    if err:
        return err
    try:
        result = home_stock.set_home_count(db, ingredient_id, qty, user.id)
    except home_stock.StockMoveError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "by": user.name, **result})


@router.post("/stock-log/item/{ingredient_id}/calibrate-preview")
async def calibrate_preview(ingredient_id: int, request: Request, db: Session = Depends(get_db)):
    """Usage now vs after the change, shown before the owner confirms. Saves nothing."""
    user, redir = require_user(request, db)
    if redir:
        return JSONResponse({"error": "Sign in again"}, status_code=401)
    try:
        body = await request.json()
        picked = body.get("lines")
        if picked is not None and not isinstance(picked, list):
            raise ValueError("Bad request")
        return JSONResponse(recipe_calibration.preview(db, ingredient_id, picked))
    except (ValueError, AttributeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)


@router.post("/stock-log/item/{ingredient_id}/calibrate")
async def calibrate_recipes(ingredient_id: int, request: Request, db: Session = Depends(get_db)):
    """Apply the suggestion to this item's dish lines (owner presses Apply). JSON {"lines": [{id, grams}]}
    changes only those lines at those grams; no body changes every line at the suggested grams."""
    user, redir = require_user(request, db)
    if redir:
        return JSONResponse({"error": "Sign in again"}, status_code=401)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    picked = body.get("lines") if isinstance(body, dict) else None
    if picked is not None and not isinstance(picked, list):
        return JSONResponse({"error": "Bad request"}, status_code=400)
    try:
        result = recipe_calibration.apply(db, ingredient_id, user.id, picked)
    except ValueError as exc:
        db.rollback()
        return JSONResponse({"error": str(exc)}, status_code=409)
    shell_pulse.invalidate()
    return JSONResponse({"ok": True, **result})


@router.post("/stock-log/item/{ingredient_id}/disable")
async def disable_item(ingredient_id: int, request: Request, db: Session = Depends(get_db)):
    user, redir = require_user(request, db)  # owner-only: the admin panel is owner-only
    if redir:
        return redir
    form = await request.form()
    stock_count.set_active(db, ingredient_id, False, (form.get("reason") or "").strip()[:200], user.id)
    return RedirectResponse("/stock-log?disabled=1", status_code=303)


@router.post("/stock-log/item/{ingredient_id}/enable")
def enable_item(ingredient_id: int, request: Request, db: Session = Depends(get_db)):
    user, redir = require_user(request, db)
    if redir:
        return redir
    stock_count.set_active(db, ingredient_id, True, "Re-enabled", user.id)
    return RedirectResponse("/stock-log?enabled=1", status_code=303)


@router.get("/stock-log/low-cover.pdf")
def stock_log_low_cover_pdf(request: Request, db: Session = Depends(get_db)):
    user, redir = require_user(request, db)
    if redir:
        return redir

    rows = _stock_rows(db)
    payload = build_low_cover_stock_pdf(rows)
    filename = f"URS-Majestic-stock-log-low-cover-{business_today().isoformat()}.pdf"
    return StreamingResponse(
        iter([payload]),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/stock-log/count")
async def save_stock_log(request: Request, db: Session = Depends(get_db)):
    user, redir = require_user(request, db)
    if redir:
        return redir

    form = await request.form()
    saved = 0
    for key, value in form.multi_items():
        if not key.startswith("qty_") or value in (None, ""):
            continue
        try:
            ingredient_id = int(key.removeprefix("qty_"))
            qty = float(value)
        except ValueError:
            continue
        if qty < 0:
            continue
        unit = form.get(f"unit_{ingredient_id}")
        if not unit:
            continue
        count_unit = form.get(f"count_unit_{ingredient_id}") or unit
        note = "reorder_required" if form.get(f"reorder_{ingredient_id}") == "1" else None
        record_stock(db, ingredient_id, qty, unit, count_unit, getattr(user, "id", None), note)
        saved += 1

    db.commit()
    return RedirectResponse(url=f"/stock-log?saved={saved}", status_code=303)


@router.get("/stock-log/history", response_class=HTMLResponse)
def stock_log_history(request: Request, db: Session = Depends(get_db)):
    user, redir = require_user(request, db)
    if redir:
        return redir

    rows = [dict(r) for r in db.execute(_HISTORY_SQL).mappings().all()]
    for r in rows:
        r["counted_at"] = r["counted_at"].astimezone(business_tz())
    return _tmpl(request, "stock_log_history.html", {"user": user, "rows": rows})
