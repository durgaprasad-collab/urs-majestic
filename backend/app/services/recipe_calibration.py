"""Suggest recipe-gram corrections from the gap between what stock counts say was
really used and what the recipes deducted.

Between two real counts of an item: really used = opening count + bought or moved
in - moved out - closing count; recipes say = the sales deductions in that stretch.
One stretch is noisy (deliveries land mid-stretch, counts are rounded), so a
suggestion needs several stretches that add up and lean the same way. Nothing is
changed here without the owner pressing Apply, which scales every dish line of
the item by the ratio.
"""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.clock import business_today, business_tz
from app.services.sales_stock import DELIVERY_STOCK_FROM, Sale, calculate_ingredient_usage, channel_sales
from app.web.audit import log_change, resync_derived_costs

LOOKBACK_DAYS = 45
MIN_STRETCHES = 5
OFF_BY = (0.8, 1.25)      # inside this the recipes are close enough
SANE = (0.5, 2.5)         # outside this grams are not the problem: a missing mapping or batch
LEAN = 0.6                # share of stretches that must lean the same way
BATCH = "recipe_calibration"
LIMIT = 1.5               # a dish may not be pushed beyond this many times (or below 1/this of) its original grams
COOLDOWN_DAYS = 14        # after a change, this long before the same item is suggested again

_USAGE = ("petpooja_usage", "zomato_usage", "swiggy_usage", "pace_usage")


def kind_of(note: str | None) -> str:
    """Classify a ledger row by its note: use / in / out / sys / count."""
    n = note or ""
    if n.startswith(_USAGE):
        return "use"
    if n.startswith(("purchase_auto", "transfer_in")):
        return "in"
    if n.startswith("transfer_out"):
        return "out"
    # Catering draws and manual corrections are not counts and not dish sales.
    if n.startswith(("SYSTEM", "gravy_batch", "unit_fix", "catering_usage", "CORRECTION")):
        return "sys"
    return "count"


def stretches(seq: list[tuple], since=None) -> list[dict]:
    """seq: [(balance, at, kind[, note])] oldest first. A usage row only moves the balance by
    the sales made after the latest count; the rest of that day's usage (in the note) is
    already inside the count, so it is added to the stretch that count closed. Without it
    recipes look too low and every ratio comes out too high. One stretch per pair of consecutive
    real counts; a stretch touched by a system or batch row is dropped, and so is one
    opened before `since` (the last time this item was calibrated)."""
    out = []
    anchor = None
    used = inn = outt = 0.0
    dirty = False
    prev = None
    totals: dict = {}       # (ledger, sales day) -> usage total last written in a note
    closed = None           # the stretch that ends at the current anchor, if it was kept
    awaiting = False        # no usage posted yet since the latest count
    noted = False
    for q, at, k, *rest in seq:
        absorbed = 0.0
        if k == "use" and rest:
            noted = True
            total = _noted_total(rest[0])
            if total is not None:
                key, qty = total
                full = qty - totals.get(key, 0.0)
                totals[key] = qty
                if full > 0 and prev is not None:
                    absorbed = max(full - (prev - q), 0.0)
        if k == "use":
            awaiting = False
            if closed is not None:
                closed["recipe"] += absorbed
        if k == "count":
            closed, awaiting = None, True
            if anchor is not None and not dirty and (since is None or anchor[1] >= since):
                closed = {"from": anchor[1], "to": at, "recipe": used, "real": anchor[0] + inn - outt - q}
                out.append(closed)
            anchor, used, inn, outt, dirty = (q, at), 0.0, 0.0, 0.0, False
        elif anchor is not None:
            d = prev - q
            if k == "use":
                used += d
            elif k == "in":
                inn -= d
            elif k == "out":
                outt += d
            else:
                dirty = True
        prev = q
    # The last count's own day has not been posted yet: its pre-count sales are unknown.
    if noted and awaiting and closed is not None:
        out.pop()
    return out


def trading_day(at: datetime) -> date:
    """The business day a moment belongs to: IST, with the day rolling over at 5 am."""
    return at.astimezone(timezone(timedelta(minutes=30))).date()


def without_batch_days(wins: list[dict], batch_days: set) -> list[dict]:
    """Drop stretches that touch a gravy cooking day. When a count was taken the same day,
    the automatic batch issue is skipped (the count already reflects it), so no batch row
    marks the stretch and the batch's onion would be read as extra dish usage."""
    return [w for w in wins
            if not any(trading_day(w["from"]) <= d <= trading_day(w["to"]) for d in batch_days)]


def _noted_total(note: str | None) -> tuple | None:
    """((ledger, day), total used) from `<ledger>:<day>:<qty>:<unit>`, else None."""
    parts = (note or "").split(":")[:4]
    if len(parts) != 4:
        return None
    try:
        return (parts[0], parts[1]), float(parts[2])
    except ValueError:
        return None


def decide(wins: list[dict]) -> dict | None:
    """Turn an item's stretches into a verdict, or None when there is no case to answer.
    verdict 'scale' has a ratio in the sane range; 'check' means the gap is too big to be
    a grams error (usually the dish list or a gravy batch is missing something)."""
    if len(wins) < MIN_STRETCHES:
        return None
    recipe = sum(w["recipe"] for w in wins)
    real = sum(w["real"] for w in wins)
    if recipe <= 0 or real <= 0:
        return None
    ratio = real / recipe
    if OFF_BY[0] < ratio < OFF_BY[1]:
        return None
    up = sum(1 for w in wins if w["recipe"] > 0 and w["real"] > w["recipe"])
    dn = sum(1 for w in wins if w["recipe"] > 0 and w["real"] < w["recipe"])
    if max(up, dn) / max(up + dn, 1) < LEAN:
        return None
    return {"verdict": "scale" if SANE[0] <= ratio <= SANE[1] else "check", "ratio": ratio,
            "stretches": len(wins), "recipe": recipe, "real": real}


def _ledger(db: Session) -> dict:
    rows = db.execute(text("""
        SELECT s.ingredient_id, i.name, s.unit::text AS unit, s.on_hand_qty::float AS q, s.counted_at, s.note
          FROM ingredient_stock s JOIN ingredients i ON i.id = s.ingredient_id
         WHERE i.is_active AND s.counted_at >= now() - make_interval(days => :d)
         ORDER BY s.ingredient_id, s.counted_at, s.id"""), {"d": LOOKBACK_DAYS}).all()
    seqs: dict = defaultdict(list)
    for r in rows:
        seqs[(r.ingredient_id, r.name, r.unit)].append((r.q, r.counted_at, kind_of(r.note), r.note))
    return seqs


def _last_calibrated(db: Session) -> dict:
    return {r[0]: r[1] for r in db.execute(text(
        "SELECT target_id, max(repaired_at) FROM cost_base_repair_log "
        "WHERE batch = :b AND target_table = 'ingredients' GROUP BY target_id"), {"b": BATCH})}


def beyond_limit(original: float, current: float, new: float) -> bool:
    """True when the change leaves a dish outside the limit AND moves it further from its
    original. Moving back towards the original is always allowed."""
    if original <= 0:
        return False
    if new > original * LIMIT + 0.01:
        return new > current + 0.005
    if new < original / LIMIT - 0.01:
        return new < current - 0.005
    return False


def cooling_down(last, now) -> bool:
    return last is not None and now - last < timedelta(days=COOLDOWN_DAYS)


def _originals(db: Session) -> dict[int, float]:
    """Grams each dish line had before its first calibration."""
    return {r[0]: float(r[1]) for r in db.execute(text("""
        SELECT DISTINCT ON (target_id) target_id, old_value FROM cost_base_repair_log
         WHERE batch = :b AND target_table = 'ingredient_dish_map' AND field = 'grams_override' AND old_value IS NOT NULL
         ORDER BY target_id, repaired_at, id"""), {"b": BATCH})}


def _dish_lines(db: Session, ingredient_id: int) -> list[dict]:
    rows = db.execute(text("""
        SELECT m.id, m.menu_item_id, mi.name, coalesce(m.grams_override, m.portion_override_g)::float AS grams
          FROM ingredient_dish_map m JOIN menu_items mi ON mi.id = m.menu_item_id
         WHERE m.ingredient_id = :i AND mi.is_active AND NOT coalesce(m.stock_from_batch, false)
           AND coalesce(m.grams_override, m.portion_override_g) > 0
         ORDER BY mi.name"""), {"i": ingredient_id}).mappings().all()
    originals = _originals(db)
    return [{**r, "original": originals.get(r["id"], r["grams"])} for r in rows]


def _batch_evidence(db: Session) -> tuple[set, set]:
    """(ingredient ids that go into the gravy batch, days a batch was cooked)."""
    ids = set(db.execute(text("SELECT DISTINCT ingredient_id FROM ingredient_dish_map WHERE stock_from_batch")).scalars())
    days = set(db.execute(text("SELECT batch_date FROM gravy_batches")).scalars())
    return ids, days


def suggestions(db: Session) -> dict:
    """{'scale': [...], 'check': [...]} for the Stock Log."""
    last = _last_calibrated(db)
    batch_ids, batch_days = _batch_evidence(db)
    scale, check = [], []
    now = datetime.now(timezone.utc)
    for (iid, name, unit), seq in _ledger(db).items():
        if cooling_down(last.get(iid), now):
            continue
        wins = stretches(seq, last.get(iid))
        if iid in batch_ids:
            wins = without_batch_days(wins, batch_days)
        v = decide(wins)
        if not v:
            continue
        row = {"id": iid, "name": name, "unit": unit, **v}
        if v["verdict"] == "scale":
            ratio = round(v["ratio"], 2)
            row["ratio"] = ratio
            row["dishes"] = [{**d, "new": round(min(d["grams"] * ratio, 5000), 2)} for d in _dish_lines(db, iid)]
            if not row["dishes"]:
                continue
            row["multiple"] = sum(d["new"] for d in row["dishes"]) / sum(d["original"] for d in row["dishes"])
            scale.append(row)
        else:
            check.append(row)
    scale.sort(key=lambda r: -abs(r["ratio"] - 1))
    check.sort(key=lambda r: -abs(r["ratio"] - 1))
    return {"scale": scale, "check": check}


def chosen_lines(dishes: list[dict], picked: list[dict] | None) -> list[dict]:
    """The dish lines to change. None means all, at the suggested grams. Otherwise only the
    picked lines, at the grams the owner typed; a line that isn't one of the item's dishes,
    or a figure outside 0-5000, is refused rather than guessed at."""
    if picked is None:
        return [dict(d) for d in dishes]
    by_id = {d["id"]: d for d in dishes}
    out = []
    for p in picked:
        try:
            line_id, g = int(p["id"]), Decimal(str(p["grams"]))
        except (KeyError, TypeError, ValueError, ArithmeticError):
            raise ValueError("Grams must be numbers")
        if line_id not in by_id:
            raise ValueError("A dish in that list isn't one of this item's dishes; reload the page")
        if not (Decimal(0) < g <= Decimal(5000)):
            raise ValueError("Grams must be above 0 and at most 5000")
        out.append({**by_id[line_id], "new": float(round(g, 2))})
    if not out:
        raise ValueError("Tick at least one dish")
    return out


def counted_use(seq: list[tuple], start) -> dict | None:
    """What the counts say was used between the first and last real count on or after
    business day `start`: opening + in - out +/- logged adjustments (gravy batch,
    catering, corrections) - closing."""
    def day(at):
        return (at.astimezone(business_tz()) - timedelta(hours=5)).date()
    counts = [n for n, r in enumerate(seq) if r[2] == "count" and day(r[1]) >= start]
    if len(counts) < 2:
        return None
    a, z = counts[0], counts[-1]
    moved = sum(seq[n][0] - seq[n - 1][0] for n in range(a + 1, z) if seq[n][2] in ("in", "out", "sys"))
    return {"from": day(seq[a][1]), "to": day(seq[z][1]), "real": seq[a][0] + moved - seq[z][0]}


def preview(db: Session, ingredient_id: int, picked: list[dict] | None = None) -> dict:
    """What the change would do, before anything is saved: the item's use over the lookback
    window at today's grams and at the new grams, against what the counts show."""
    found = next((s for s in suggestions(db)["scale"] if s["id"] == ingredient_id), None)
    if not found:
        raise ValueError("That item is no longer suggested; reload the page")
    lines = chosen_lines(found["dishes"], picked)
    new = {d["id"]: Decimal(str(d["new"])) for d in lines}
    today = business_today()
    start = today - timedelta(days=LOOKBACK_DAYS)
    sales = [Sale(r.item_name, r.qty, r.sale_date) for r in db.execute(text(
        "SELECT item_name, sale_date, sum(qty) AS qty FROM item_sales WHERE sale_date >= :d GROUP BY 1, 2"), {"d": start})]
    days = [start + timedelta(days=n) for n in range(LOOKBACK_DAYS + 1)]
    for channel in ("zomato", "swiggy"):
        sales += channel_sales(db, channel, [d for d in days if d >= DELIVERY_STOCK_FROM])

    def by_day(grams):
        usage, _ = calculate_ingredient_usage(db, sales, grams)
        return {d: float(q) for (d, i), (q, _u) in usage.items() if i == ingredient_id}

    now_use, new_use = by_day(None), by_day(new)
    seq = next((s for (iid, _n, unit), s in _ledger(db).items() if iid == ingredient_id and unit == found["unit"]), [])
    counted = counted_use(seq, start)
    if counted:
        between = lambda u: sum(q for d, q in u.items() if counted["from"] < d <= counted["to"])
        counted = {"from": f"{counted['from']:%d %b}", "to": f"{counted['to']:%d %b}", "real": counted["real"],
                   "now": between(now_use), "after": between(new_use)}
    dishes = [{"name": d["name"], "original": d["original"], "grams": d["grams"], "new": d["new"],
               "blocked": beyond_limit(d["original"], d["grams"], d["new"])} for d in lines]
    return {"name": found["name"], "unit": found["unit"], "days": len(days), "from": f"{start:%d %b}", "to": f"{today:%d %b}",
            "now": sum(now_use.values()), "after": sum(new_use.values()), "counted": counted,
            "dishes": dishes, "blocked": [d["name"] for d in dishes if d["blocked"]], "limit": LIMIT}


def counted_use(seq: list[tuple], start) -> dict | None:
    """What the counts say was used between the first and last real count on or after
    business day `start`: opening + in - out +/- logged adjustments (gravy batch,
    catering, corrections) - closing."""
    def day(at):
        return (at.astimezone(business_tz()) - timedelta(hours=5)).date()
    counts = [n for n, r in enumerate(seq) if r[2] == "count" and day(r[1]) >= start]
    if len(counts) < 2:
        return None
    a, z = counts[0], counts[-1]
    moved = sum(seq[n][0] - seq[n - 1][0] for n in range(a + 1, z) if seq[n][2] in ("in", "out", "sys"))
    return {"from": day(seq[a][1]), "to": day(seq[z][1]), "real": seq[a][0] + moved - seq[z][0]}


def preview(db: Session, ingredient_id: int, picked: list[dict] | None = None) -> dict:
    """What the change would do, before anything is saved: the item's use over the lookback
    window at today's grams and at the new grams, against what the counts show."""
    found = next((s for s in suggestions(db)["scale"] if s["id"] == ingredient_id), None)
    if not found:
        raise ValueError("That item is no longer suggested; reload the page")
    lines = chosen_lines(found["dishes"], picked)
    new = {d["id"]: Decimal(str(d["new"])) for d in lines}
    today = business_today()
    start = today - timedelta(days=LOOKBACK_DAYS)
    sales = [Sale(r.item_name, r.qty, r.sale_date) for r in db.execute(text(
        "SELECT item_name, sale_date, sum(qty) AS qty FROM item_sales WHERE sale_date >= :d GROUP BY 1, 2"), {"d": start})]
    days = [start + timedelta(days=n) for n in range(LOOKBACK_DAYS + 1)]
    for channel in ("zomato", "swiggy"):
        sales += channel_sales(db, channel, [d for d in days if d >= DELIVERY_STOCK_FROM])

    def by_day(grams):
        usage, _ = calculate_ingredient_usage(db, sales, grams)
        return {d: float(q) for (d, i), (q, _u) in usage.items() if i == ingredient_id}

    now_use, new_use = by_day(None), by_day(new)
    seq = next((s for (iid, _n, unit), s in _ledger(db).items() if iid == ingredient_id and unit == found["unit"]), [])
    counted = counted_use(seq, start)
    if counted:
        between = lambda u: sum(q for d, q in u.items() if counted["from"] < d <= counted["to"])
        counted = {"from": f"{counted['from']:%d %b}", "to": f"{counted['to']:%d %b}", "real": counted["real"],
                   "now": between(now_use), "after": between(new_use)}
    dishes = [{"name": d["name"], "original": d["original"], "grams": d["grams"], "new": d["new"],
               "blocked": beyond_limit(d["original"], d["grams"], d["new"])} for d in lines]
    return {"name": found["name"], "unit": found["unit"], "days": len(days), "from": f"{start:%d %b}", "to": f"{today:%d %b}",
            "now": sum(now_use.values()), "after": sum(new_use.values()), "counted": counted,
            "dishes": dishes, "blocked": [d["name"] for d in dishes if d["blocked"]], "limit": LIMIT}


def apply(db: Session, ingredient_id: int, user_id: int, picked: list[dict] | None = None) -> dict:
    """Change the item's dish lines: all of them at the suggested ratio, or only the picked ones at
    the grams typed. The suggestion is recomputed here, so a stale page cannot apply a ratio the
    data no longer supports."""
    found = next((s for s in suggestions(db)["scale"] if s["id"] == ingredient_id), None)
    if not found:
        raise ValueError("That item is no longer suggested; reload the page")
    ratio = found["ratio"]
    lines = chosen_lines(found["dishes"], picked)
    left_out = len(found["dishes"]) - len(lines)
    over = [d["name"] for d in lines if beyond_limit(d["original"], d["grams"], d["new"])]
    if over:
        raise ValueError(f"Too far from the original grams (limit {LIMIT}x): {', '.join(over)}")
    over = [d["name"] for d in lines if beyond_limit(d["original"], d["grams"], d["new"])]
    if over:
        raise ValueError(f"Too far from the original grams (limit {LIMIT}x): {', '.join(over)}")
    reason = f"Calibrated from {found['stretches']} counts: really used {found['real']:.3g} vs recipes {found['recipe']:.3g} {found['unit']} (x{ratio})"
    if left_out:
        reason += f"; {left_out} dish{'es' if left_out != 1 else ''} left unchanged"
    for d in lines:
        db.execute(text("""UPDATE ingredient_dish_map SET grams_override = :g, portion_override_g = NULL, grams_source = 'calibrated'
                            WHERE id = :id"""), {"g": Decimal(str(d["new"])), "id": d["id"]})
        log_change(db, batch=BATCH, target_table="ingredient_dish_map", target_id=d["id"], field="grams_override",
                   old_value=Decimal(str(round(d["grams"], 2))), new_value=Decimal(str(d["new"])), reason=reason, actor_user_id=user_id)
    # The marker row that restarts evidence for this item: only later counts count.
    log_change(db, batch=BATCH, target_table="ingredients", target_id=ingredient_id, field="ratio",
               old_value=None, new_value=Decimal(str(ratio)), reason=reason, actor_user_id=user_id)
    resync_derived_costs(db)
    db.commit()
    return {"ratio": ratio, "dishes": len(lines), "left_out": left_out}
