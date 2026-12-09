"""Deterministic production projection.

`project()` simulates the factory day by day from today to the end of the horizon, using exactly the same
mechanics as the simulator (station order, WIP flow, setup on product change, capacity, material at the
consuming station, scrap with rounding, 115% start limit). Day 0 of the projection *is* today's plan.

Sequencing rule per station: an apparent-tardiness-cost (ATC) style priority index
    index = penalty_per_day / remaining_work_hours * exp(-max(0, slack_days) / K)
(rush/high-penalty and nearly-late orders first), then orders of the same product are pulled together
when their priority is close, to save changeovers.
"""
import copy
import math
from dataclasses import dataclass, field

K_SLACK = 2.0          # days; how fast priority grows as slack shrinks
GROUP_RATIO = 0.55     # pull same-product orders forward if their index >= this share of the leader's


@dataclass
class Ctx:
    master: object
    today: int
    last_day: int
    orders: list            # [{id, product, qty, due, penalty, rush, received_day, done:{st:int}}]
    stock: dict             # material -> qty (start of today, before today's arrivals)
    arrivals: dict          # day -> {material: qty}  (expected, delays applied; days <= today land today)
    loss: dict              # (station, day) -> minutes lost
    ecns: list              # [{product, effective_day, remove, add, qty, station}]
    yields: list            # [{station, product|None, scrap, days:[..]}]
    holds: dict             # day -> {material: qty}
    last_product: dict      # station -> product|None

    def bom(self, product, day):
        lines = [list(x) for x in self.master.products[product]["bom"]]
        for e in sorted(self.ecns, key=lambda x: x["effective_day"]):
            if e["product"] == product and day >= e["effective_day"]:
                lines = [l for l in lines if l[0] != e["remove"]]
                lines.append([e["add"], e["qty"], e["station"]])
        return [tuple(l) for l in lines]

    def scrap(self, st, product, day):
        base = 0.01 if st == "S5" else 0.005
        for y in self.yields:
            if y["station"] == st and day in y["days"] and y.get("product") in (None, product):
                base = max(base, y["scrap"])
        return base

    def cap(self, st, day, ot=0):
        return max(0, self.master.stations[st]["cap"] + ot - self.loss.get((st, day), 0))


@dataclass
class Projection:
    days: dict = field(default_factory=dict)            # day -> {"runs": [...], "cap": {st: {used, capacity, ot}}}
    completion: dict = field(default_factory=dict)      # order -> day completed (None = not within horizon)
    penalty: float = 0.0
    ot_cost: float = 0.0
    consumption: dict = field(default_factory=dict)     # material -> {day: qty}
    cons_by_order: dict = field(default_factory=dict)   # material -> {day: {order: qty}}
    deficits: dict = field(default_factory=dict)        # material -> {day: qty short (free-material mode)}
    limits: dict = field(default_factory=dict)          # order -> {reason: count}
    final_done: dict = field(default_factory=dict)
    stock_end: dict = field(default_factory=dict)

    @property
    def objective(self):
        return self.penalty + self.ot_cost


def targets(ctx, o, day):
    """Units each station must still deliver so the last station reaches the order qty (scrap-aware)."""
    route = ctx.master.products[o["product"]]["route"]
    t = {}
    need = o["qty"]
    for st in reversed(route):
        t[st] = need
        sc = max(ctx.scrap(st, o["product"], d) for d in range(day, day + 3))
        need = math.ceil(need / (1 - sc)) + 1
    first = route[0]
    t[first] = min(t[first], math.ceil(o["qty"] * 1.15))
    return t


def priority_index(ctx, o, day, tgt):
    m = ctx.master
    route = m.products[o["product"]]["route"]
    work_min, est_days = 0.0, 0.0
    for st in route:
        rem = max(0, tgt[st] - o["done"][st])
        w = rem * m.products[o["product"]]["routing"][st]
        work_min += w
        est_days += w / m.stations[st]["cap"]
    est_days *= 0.6  # stations overlap (same-day flow)
    slack = o["due"] - day - est_days
    if o["due"] > ctx.last_day:
        return 1e-6 / (1 + o["due"]), slack, est_days
    w = o["penalty"] * (1.5 if o.get("rush") else 1.0)
    idx = w / max(work_min / 60.0, 0.25) * math.exp(-max(0.0, slack) / K_SLACK)
    return idx, slack, est_days


def sequence(ctx, orders, day, st, last_prod, prio):
    """Order list for one station: priority first, then pull same-product orders together."""
    cands = sorted(orders, key=lambda o: -prio[o["id"]])
    seq = []
    if cands and last_prod:
        lead = prio[cands[0]["id"]]
        same = [o for o in cands if o["product"] == last_prod and prio[o["id"]] >= lead * GROUP_RATIO]
        for o in same:
            cands.remove(o); seq.append(o)
    while cands:
        o = cands.pop(0); seq.append(o)
        same = [x for x in cands if x["product"] == o["product"] and prio[x["id"]] >= prio[o["id"]] * GROUP_RATIO]
        for x in same:
            cands.remove(x); seq.append(x)
    return seq


def project(ctx: Ctx, ot_plan=None, horizon_end=None, free_material_from=None, record=True, constrained=()) -> Projection:
    """Simulate from ctx.today to horizon_end. ot_plan: {day: {st: minutes}}.
    free_material_from: from this day on, material shortages are recorded as deficits instead of limiting runs."""
    m = ctx.master
    ot_plan = ot_plan or {}
    end = min(ctx.last_day, horizon_end or ctx.last_day)
    orders = [dict(o, done=dict(o["done"])) for o in ctx.orders]
    stock = dict(ctx.stock)
    last = dict(ctx.last_product)
    P = Projection()
    open_ids = {o["id"] for o in orders}
    for o in orders:
        P.completion[o["id"]] = None
        P.limits[o["id"]] = {}
    for d in range(ctx.today, end + 1):
        for mat, q in ctx.arrivals.get(d, {}).items():
            stock[mat] = stock.get(mat, 0) + q
        for mat, q in ctx.holds.get(d, {}).items():
            stock[mat] = stock.get(mat, 0) - min(q, max(0, stock.get(mat, 0)))
        fm = free_material_from
        if fm is None:
            free_set = None
        elif isinstance(fm, dict):      # per-material day from which it can still be bought in time
            free_set = {mt for mt, fd in fm.items() if d >= fd and mt not in constrained}
        else:
            free_set = None if d < fm else "ALL"
        ot = {s: min(max(0, int(v)), m.ot_max) for s, v in (ot_plan.get(d) or {}).items()}
        P.ot_cost += sum(ot.values()) * m.ot_cost
        cap = {s: ctx.cap(s, d, ot.get(s, 0)) for s in m.station_order}
        used = {s: 0.0 for s in m.station_order}
        live = [o for o in orders if o["id"] in open_ids and o.get("release", 0) <= d]
        tg = {o["id"]: targets(ctx, o, d) for o in live}
        prio = {o["id"]: priority_index(ctx, o, d, tg[o["id"]])[0] for o in live}
        runs = []
        for st in m.station_order:
            users = [o for o in live if st in m.products[o["product"]]["routing"]]
            for o in sequence(ctx, users, d, st, last[st], prio):
                prod = o["product"]; route = m.products[prod]["route"]; i = route.index(st)
                ct = m.products[prod]["routing"][st]
                want = tg[o["id"]][st] - o["done"][st]
                if want <= 0:
                    continue
                avail = (math.ceil(o["qty"] * 1.15) - o["done"][st]) if i == 0 else (o["done"][route[i - 1]] - o["done"][st])
                if avail <= 0:
                    continue
                want = min(want, avail)
                setup = 0 if last[st] == prod else m.stations[st]["setup"]
                cap_left = cap[st] - used[st]
                cap_qty = int((cap_left - setup) // ct) if cap_left > setup else 0
                bom = [l for l in ctx.bom(prod, d) if l[2] == st]
                is_free = (lambda mt: False) if free_set is None else ((lambda mt: mt not in constrained) if free_set == "ALL" else (lambda mt: mt in free_set))
                mat_qty = min([int(stock.get(mt, 0) // q) for mt, q, _ in bom if not is_free(mt)] or [10 ** 9])
                qty = min(want, cap_qty, mat_qty)
                if qty < want:
                    reason = min([("capacity@" + st, cap_qty), ("material@" + st, mat_qty)], key=lambda x: x[1])[0]
                    if reason.startswith("material"):
                        short = [mt for mt, q, _ in bom if int(stock.get(mt, 0) // q) == mat_qty]
                        reason = "material:" + (short[0] if short else "?")
                    P.limits[o["id"]][reason] = P.limits[o["id"]].get(reason, 0) + 1
                if qty <= 0:
                    continue
                used[st] += setup + qty * ct
                last[st] = prod
                for mt, q, _ in bom:
                    need = q * qty
                    if is_free(mt) and stock.get(mt, 0) < need:
                        short = need - max(0.0, stock.get(mt, 0))
                        P.deficits.setdefault(mt, {})
                        P.deficits[mt][d] = P.deficits[mt].get(d, 0) + short
                    stock[mt] = stock.get(mt, 0) - need
                    if record:
                        P.consumption.setdefault(mt, {}); P.consumption[mt][d] = P.consumption[mt].get(d, 0) + need
                        P.cons_by_order.setdefault(mt, {}).setdefault(d, {})
                        P.cons_by_order[mt][d][o["id"]] = P.cons_by_order[mt][d].get(o["id"], 0) + need
                good = int(round(qty * (1 - ctx.scrap(st, prod, d))))
                o["done"][st] += good
                if record:
                    runs.append(dict(order=o["id"], product=prod, station=st, qty=int(qty), good=good, setup=setup))
        for o in live:
            if o["done"][m.products[o["product"]]["route"][-1]] >= o["qty"]:
                open_ids.discard(o["id"]); P.completion[o["id"]] = d
        for o in orders:
            if o["id"] in open_ids and d >= o["due"] and o.get("release", 0) <= d:
                P.penalty += o["penalty"]
        if record:
            P.days[d] = dict(runs=runs, cap={s: dict(used=round(used[s], 1), capacity=cap[s], ot=ot.get(s, 0),
                                                     loss=ctx.loss.get((s, d), 0)) for s in m.station_order})
    # orders still open at horizon end that are due before scenario end keep paying (rough tail estimate)
    if end < ctx.last_day:
        for o in orders:
            if o["id"] in open_ids and o["due"] <= ctx.last_day:
                P.penalty += o["penalty"] * (ctx.last_day - max(end, o["due"] - 1))
    P.final_done = {o["id"]: o["done"] for o in orders}
    P.stock_end = stock
    return P
