"""Validate every plan before it is sent to the simulator (hard errors block the submission)."""
import math


def validate_plan(payload: dict, master, briefing: dict):
    errors, warnings = [], []
    day = briefing["day"]
    if payload.get("day") != day:
        errors.append(f"plan day {payload.get('day')} != current day {day}")
    orders = {o["id"]: o for o in briefing["orders"]}
    started = {}
    for i, r in enumerate(payload.get("runs", [])):
        o = orders.get(r.get("order"))
        st = r.get("station")
        q = r.get("qty")
        if o is None:
            errors.append(f"run {i}: order {r.get('order')} is not open"); continue
        if st not in master.stations:
            errors.append(f"run {i}: unknown station {st}"); continue
        if st not in master.products[o["product"]]["routing"]:
            errors.append(f"run {i}: {o['product']} does not use {st}"); continue
        if not isinstance(q, int) or q <= 0 or q > 100000:
            errors.append(f"run {i}: invalid qty {q}"); continue
        if st == master.products[o["product"]]["route"][0]:
            started[o["id"]] = started.get(o["id"], 0) + q
    for oid, q in started.items():
        o = orders[oid]
        first = master.products[o["product"]]["route"][0]
        limit = math.ceil(o["qty"] * 1.15) - o["wip"].get(first, 0)
        if q > limit:
            errors.append(f"{oid}: starts {q} > 115% limit ({limit} left)")
    for st, v in (payload.get("overtime") or {}).items():
        if st not in master.stations:
            errors.append(f"overtime: unknown station {st}")
        elif not isinstance(v, int) or v < 0 or v > master.ot_max:
            errors.append(f"overtime {st}: {v} outside 0..{master.ot_max}")
    for i, p in enumerate(payload.get("purchases", [])):
        opt = master.option(p.get("material"), p.get("supplier"))
        if opt is None:
            errors.append(f"purchase {i}: {p.get('supplier')} does not supply {p.get('material')}"); continue
        q = p.get("qty")
        if not isinstance(q, int) or q <= 0:
            errors.append(f"purchase {i}: invalid qty {q}"); continue
        if q < opt.moq or q % opt.order_multiple:
            warnings.append(f"purchase {i}: qty {q} will be rounded to MOQ {opt.moq} / multiple {opt.order_multiple}")
        if not isinstance(p.get("expedite"), bool):
            errors.append(f"purchase {i}: expedite must be true/false")
        val = q * master.materials[p["material"]]["unit_cost"] * opt.price_factor
        if val > 200000:
            errors.append(f"purchase {i}: value RM {val:,.0f} exceeds hard sanity limit RM 200,000")
    return errors, warnings
