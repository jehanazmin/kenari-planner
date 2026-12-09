"""Daily planner: briefing + knowledge base -> validated plan, projections, explanations and approval items.
All quantities, dates and costs here are computed by code."""
import copy
import time

from . import engine, mrp
from .engine import Ctx, project

OT_LEVELS = (0, 60, 120)


class Planner:
    def __init__(self, master, orders_history=None, supplier_history=None, settings=None):
        self.m = master
        self.settings = settings
        self.fc_daily = mrp.forecast_daily(master, orders_history or [])
        self.buffers = mrp.supplier_buffers(supplier_history or {})
        # risk adjustment for open POs in projections: historical mean lateness per supplier (rounded)
        self.risk_days = {s: int(round(sum(v) / len(v))) for s, v in (supplier_history or {}).items() if v}

    # ------------------------------------------------------------------ context
    def build_ctx(self, b, kb, overrides=None):
        m = self.m
        overrides = overrides or {}
        ign = set(overrides.get("ignore_facts", []))
        today = b["day"]
        orders = []
        for o in b["orders"]:
            route = m.products[o["product"]]["route"]
            orders.append(dict(id=o["id"], product=o["product"], qty=o["qty"], due=o["due"], penalty=o["penalty_per_day"], rush=o.get("rush", False),
                               received_day=o.get("received_day"), done={s: int(o["wip"].get(s, 0)) for s in route}))
        arrivals, pos = {}, []
        for p in b["purchase_orders"]:
            exp, applied = kb.expected_arrival(p, ign)
            risk = self.risk_days.get(p["supplier"], 0) if exp > today else 0
            d = max(exp + risk, today)
            arrivals.setdefault(d, {}); arrivals[d][p["material"]] = arrivals[d].get(p["material"], 0) + p["qty"]
            pos.append(dict(p, expected_arrival=exp, planning_arrival=d, delay_days=exp - p["promised_arrival"], delay_facts=applied, overdue=exp < today))
        loss = kb.loss_map(ign)
        notes = []
        for st, status in b["station_status"].items():
            cap = m.stations[st]["cap"]
            cur = loss.get((st, today), 0)
            if status == "UP" and cur:
                notes.append(f"{st}: messages suggest a loss today but the briefing shows UP - trusting the briefing for today")
                loss.pop((st, today), None)
            elif status == "DOWN" and cur < cap:
                loss[(st, today)] = cap
                if not cur:
                    notes.append(f"{st}: DOWN in the briefing with no matching message - assuming the full day is lost")
            elif status == "DEGRADED" and not (0 < cur < cap):
                loss[(st, today)] = cap // 2
                notes.append(f"{st}: DEGRADED in the briefing, loss size unknown - assuming 50%")
        holds = {d: v for d, v in kb.holds(ign).items() if d >= today}
        ctx = Ctx(master=m, today=today, last_day=b["last_day"], orders=orders, stock={k: float(v) for k, v in b["stock"].items()},
                  arrivals=arrivals, loss=loss, ecns=kb.ecns(ign), yields=kb.yields(ign), holds=holds,
                  last_product=dict(b["last_product_on_station"]))
        return ctx, pos, notes

    # ------------------------------------------------------------------ plan
    def plan(self, b, kb, overrides=None):
        t0 = time.perf_counter()
        m = self.m
        overrides = overrides or {}
        ctx, pos, notes = self.build_ctx(b, kb, overrides)
        today = ctx.today
        free_from = today + m.expedite_lead       # for finding needs: anything from day+2 could still be expedited
        real_free = {mt: today + 1 + min(o.lead_days for o in info["options"]) for mt, info in m.materials.items()}  # realistic
        ot_cap = {s: int(v) for s, v in (overrides.get("ot_cap") or {}).items()}

        # 1) material needs from an uncapped-material projection -> purchases
        proj_a = project(ctx, {}, free_material_from=free_from)
        purchases, _, alerts = mrp.plan_purchases(ctx, proj_a, self.fc_daily, self.buffers, overrides)
        purchases = self._check_expedites(ctx, purchases, real_free)
        ctx2 = self._with_purchases(ctx, purchases)

        # 2) overtime: coordinate search, priced against projected late penalties
        ot = {s: 0 for s in m.station_order}
        base = project(ctx2, {}, free_material_from=real_free)
        cands = [s for s in m.station_order
                 if base.days[today]["cap"][s]["capacity"] > 0 and base.days[today]["cap"][s]["used"] >= 0.85 * base.days[today]["cap"][s]["capacity"]]
        best = base.objective
        evals = 1
        for _ in range(2):
            improved = False
            for s in cands:
                for lv in OT_LEVELS:
                    if lv == ot[s] or lv > ot_cap.get(s, m.ot_max):
                        continue
                    trial = dict(ot, **{s: lv})
                    obj = project(ctx2, {today: trial}, free_material_from=real_free, record=False).objective
                    evals += 1
                    if obj < best - 1.0:
                        best, ot, improved = obj, trial, True
            if not improved:
                break
        ot = {s: v for s, v in ot.items() if v}
        final = project(ctx2, {today: ot}, free_material_from=real_free)

        # 3) second MRP pass on requirements with the chosen overtime (overtime can pull material demand forward)
        req = project(ctx2, {today: ot}, free_material_from=free_from)
        extra, table, alerts2 = mrp.plan_purchases(ctx2, req, self.fc_daily, self.buffers, overrides)
        if extra:
            purchases += self._check_expedites(ctx, extra, real_free, base=purchases)
            ctx2 = self._with_purchases(ctx, purchases)
            final = project(ctx2, {today: ot}, free_material_from=real_free)
            req = project(ctx2, {today: ot}, free_material_from=free_from)
            _, table, alerts2 = mrp.plan_purchases(ctx2, req, self.fc_daily, self.buffers, overrides)
        for mat, row in table.items():
            row["purchases_today"] = [p for p in purchases if p["material"] == mat]
        alerts = alerts + [a for a in alerts2 if a not in alerts]

        runs = [dict(order=r["order"], station=r["station"], qty=r["qty"]) for r in final.days[today]["runs"]]
        payload = dict(day=today, runs=runs, overtime=ot,
                       purchases=[dict(material=p["material"], supplier=p["supplier"], qty=p["qty"], expedite=p["expedite"]) for p in purchases])
        out = dict(day=today, last_day=ctx.last_day, calendar=m.calendar.get(today), payload=payload, purchases=purchases,
                   orders=self._orders_view(ctx, final), stations=self._stations_view(ctx, final, ot),
                   materials=self._materials_view(table, pos, ctx), purchase_orders=pos, alerts=alerts, notes=notes,
                   schedule={d: v["runs"] for d, v in final.days.items() if d <= today + 2},
                   capacity={d: v["cap"] for d, v in final.days.items() if d <= today + 4},
                   kpis=dict(projected_penalty=round(final.penalty, 2), overtime_cost=round(sum(ot.values()) * m.ot_cost, 2),
                             expedite_premium=round(sum(p["premium"] for p in purchases), 2),
                             purchase_value=round(sum(p["value"] for p in purchases), 2),
                             late_orders=sum(1 for o in ctx.orders if (final.completion[o["id"]] or 10 ** 6) > o["due"] and o["due"] <= ctx.last_day),
                             open_orders=len(ctx.orders), projections_evaluated=evals + 3,
                             compute_ms=round((time.perf_counter() - t0) * 1000, 1)))
        out["approvals"] = self._approvals(out, kb, overrides)
        out["explanations"] = self._explain(out, ctx, kb, base, final, ot)
        return out

    PHANTOM_EVERY = 3      # forecast orders are lumped every 3 days per product
    PHANTOM_LEAD = 7       # typical requested lead time (history median)
    PHANTOM_PENALTY = 225  # typical penalty per day

    def _phantoms(self, ctx):
        """Expected (not yet received) orders from history, used only to value expedites."""
        out = []
        for p, rate in self.fc_daily.items():
            for d in range(ctx.today + 1, ctx.last_day - self.PHANTOM_LEAD + 1, self.PHANTOM_EVERY):
                q = int(round(rate * self.PHANTOM_EVERY))
                if q > 0:
                    out.append(dict(id=f"FC-{p}-{d}", product=p, qty=q, due=d + self.PHANTOM_LEAD, penalty=self.PHANTOM_PENALTY, rush=False,
                                    received_day=d, release=d, done={s: 0 for s in self.m.products[p]["route"]}))
        return out

    def _check_expedites(self, ctx, purchases, free_from, base=()):
        """Keep an expedite only if projected late penalties (known + forecast orders) fall by more than the premium."""
        out = []
        ctx = copy.copy(ctx)
        ctx.orders = ctx.orders + self._phantoms(ctx)
        for i, p in enumerate(purchases):
            if not p["expedite"]:
                out.append(p); continue
            others = list(base) + [q for j, q in enumerate(purchases) if j != i]
            mat = p["material"]
            pen_without = project(self._with_purchases(ctx, others), {}, free_material_from=free_from, record=False).penalty
            pen_with = project(self._with_purchases(ctx, others + [p]), {}, free_material_from=free_from, record=False).penalty
            benefit = pen_without - pen_with
            p = dict(p, benefit=round(benefit, 2))
            if benefit > p["premium"]:
                p["note"] = f"{p['note']}; premium RM {p['premium']:,.0f} < penalty avoided RM {benefit:,.0f}"
                out.append(p)
            else:
                p["rejected_note"] = f"expedite not worth it: premium RM {p['premium']:,.0f} vs penalty avoided RM {benefit:,.0f}"
        return out

    def _with_purchases(self, ctx, purchases):
        c = copy.copy(ctx)
        c.arrivals = {d: dict(v) for d, v in ctx.arrivals.items()}
        for p in purchases:
            c.arrivals.setdefault(p["arrival_day"], {})
            c.arrivals[p["arrival_day"]][p["material"]] = c.arrivals[p["arrival_day"]].get(p["material"], 0) + p["qty"]
        return c

    # ------------------------------------------------------------------ views
    def _orders_view(self, ctx, P):
        m, rows = self.m, []
        for o in ctx.orders:
            route = m.products[o["product"]]["route"]
            comp = P.completion[o["id"]]
            late = (comp - o["due"]) if comp else (ctx.last_day + 1 - o["due"])
            reasons = []
            for k, v in sorted(P.limits[o["id"]].items(), key=lambda x: -x[1])[:3]:
                if k.startswith("capacity@"):
                    st = k.split("@")[1]
                    lost = [d for (s, d) in ctx.loss if s == st and ctx.today <= d <= (comp or ctx.last_day)]
                    reasons.append(f"{st} capacity" + (f" (breakdown days {min(lost)}-{max(lost)})" if lost else ""))
                elif k.startswith("material:"):
                    reasons.append(f"material {k.split(':')[1]}")
            if comp is None:
                risk = "late" if o["due"] <= ctx.last_day else "beyond_horizon"
            elif comp > o["due"]:
                risk = "late"
            elif comp >= o["due"] - 1:
                risk = "at_risk"
            else:
                risk = "on_track"
            rows.append(dict(id=o["id"], product=o["product"], qty=o["qty"], due=o["due"], penalty=o["penalty"], rush=o["rush"],
                             received_day=o["received_day"], route=route, done=o["done"], progress=round(100 * o["done"][route[-1]] / o["qty"], 1),
                             projected_completion=comp, projected_late_days=max(0, late) if o["due"] <= ctx.last_day else 0,
                             projected_penalty=max(0, late) * o["penalty"] if o["due"] <= ctx.last_day else 0, risk=risk, reasons=reasons,
                             today_runs=[r for r in P.days[ctx.today]["runs"] if r["order"] == o["id"]]))
        rows.sort(key=lambda r: ({"late": 0, "at_risk": 1, "on_track": 2, "beyond_horizon": 3}[r["risk"]], r["due"], -r["penalty"]))
        return rows

    def _stations_view(self, ctx, P, ot):
        m, rows = self.m, []
        for s in m.station_order:
            cap = m.stations[s]["cap"]
            today_loss = ctx.loss.get((s, ctx.today), 0)
            status = "DOWN" if today_loss >= cap else ("DEGRADED" if today_loss else "UP")
            ret = None
            if today_loss:
                d = ctx.today
                while ctx.loss.get((s, d), 0) and d <= ctx.last_day + 5:
                    d += 1
                ret = d
            nxt = []
            for d in range(ctx.today, min(ctx.last_day, ctx.today + 4) + 1):
                c = P.days.get(d, {}).get("cap", {}).get(s, {})
                nxt.append(dict(day=d, capacity=c.get("capacity", ctx.cap(s, d)), used=c.get("used", 0), loss=ctx.loss.get((s, d), 0), ot=c.get("ot", 0)))
            c0 = P.days[ctx.today]["cap"][s]
            rows.append(dict(station=s, name=m.stations[s]["name"], status=status, nominal=cap, loss_today=today_loss, return_day=ret,
                             capacity_today=c0["capacity"], used_today=c0["used"], left_today=round(c0["capacity"] - c0["used"], 1),
                             utilisation=round(100 * c0["used"] / c0["capacity"], 1) if c0["capacity"] else 0, overtime=ot.get(s, 0),
                             next_days=nxt, upcoming_loss={d: v for (st, d), v in ctx.loss.items() if st == s and d >= ctx.today}))
        return rows

    def _materials_view(self, table, pos, ctx):
        rows = []
        for mat, r in table.items():
            s = r["series"]
            d7 = [d for d in sorted(s) if d < ctx.today + 7]
            rows.append(dict(material=mat, name=r["name"], unit_cost=r["unit_cost"], stock=r["stock"], safety_stock=r["safety_stock"],
                             need_7d=round(sum(s[d]["consumption"] for d in d7), 1), forecast_7d=round(sum(s[d]["forecast"] for d in d7), 1),
                             on_order=[dict(po=p["id"], supplier=p["supplier"], qty=p["qty"], promised=p["promised_arrival"], expected=p["expected_arrival"],
                                            delay=p["delay_days"], delay_facts=p["delay_facts"]) for p in pos if p["material"] == mat],
                             hard_shortage_day=r["hard_shortage_day"], soft_shortage_day=r["soft_shortage_day"],
                             purchases_today=r.get("purchases_today", []),
                             used_by=[p for p, v in self.m.products.items() if any(b[0] == mat for b in ctx.bom(p, ctx.today))],
                             series=[dict(day=d, **s[d]) for d in sorted(s) if d < ctx.today + 10]))
        rows.sort(key=lambda r: (r["hard_shortage_day"] or 999, r["soft_shortage_day"] or 999, r["material"]))
        return rows

    # ------------------------------------------------------------------ approvals and explanations
    def _approvals(self, out, kb, overrides):
        S = self.settings
        items = []
        for p in out["purchases"]:
            if p["expedite"] and p["premium"] > S.APPROVAL_EXPEDITE_RM:
                items.append(dict(id=f"EXP-{p['material']}", kind="expedite", material=p["material"], cost=p["premium"],
                                  text=f"Expedite {p['qty']} {p['material']} from {p['supplier']} (premium RM {p['premium']:,.0f}). {p['note']}",
                                  reject_effect="buy without expedite"))
            if p["value"] > S.APPROVAL_PURCHASE_RM:
                items.append(dict(id=f"BUY-{p['material']}", kind="purchase", material=p["material"], cost=p["value"],
                                  text=f"Large purchase: {p['qty']} {p['material']} worth RM {p['value']:,.0f} from {p['supplier']}",
                                  reject_effect="defer this purchase today"))
        otc = out["kpis"]["overtime_cost"]
        if otc > S.APPROVAL_OVERTIME_RM:
            items.append(dict(id="OT", kind="overtime", cost=otc, text=f"Overtime today costs RM {otc:,.0f}: " +
                              ", ".join(f"{s} {v} min" for s, v in out["payload"]["overtime"].items()), reject_effect="plan without overtime"))
        for f in kb.facts:
            if f["status"] == "needs_review":
                items.append(dict(id=f"FACT-{f['id']}", kind="fact_review", fact=f["id"], cost=0,
                                  text=f"Check extracted message {f['msg_id']}: {f['summary']} ({'; '.join(f['reasons']) or 'low confidence'})",
                                  reject_effect="ignore this fact"))
        for o in out["orders"]:
            if o["rush"] and o["risk"] == "late":
                items.append(dict(id=f"RUSH-{o['id']}", kind="rush_late", order=o["id"], cost=o["projected_penalty"],
                                  text=f"Rush order {o['id']} ({o['qty']} {o['product']}, due day {o['due']}) is projected {o['projected_late_days']} day(s) late "
                                       f"even with priority. Tell the customer / agree a split delivery.", reject_effect="acknowledge only"))
        for a in out["alerts"]:
            if a["level"] == "critical":
                items.append(dict(id=f"SHORT-{a['material']}", kind="shortage", material=a["material"], cost=0, text=a["text"], reject_effect="acknowledge only"))
        return items

    def _explain(self, out, ctx, kb, base, final, ot):
        m, ex = self.m, []
        today = ctx.today
        for s in out["stations"]:
            if s["loss_today"] or s["upcoming_loss"]:
                days = sorted(s["upcoming_loss"])
                users = [o["id"] for o in out["orders"] if s["station"] in o["route"] and o["risk"] in ("late", "at_risk")]
                ex.append(dict(kind="capacity", text=f"{s['station']} ({s['name']}) loses capacity on day(s) {', '.join(map(str, days))}"
                               f"{'; expected back on day ' + str(s['return_day']) if s['return_day'] else ''}. "
                               + (f"Orders exposed: {', '.join(users[:6])}." if users else "No order is projected late because of it.")))
        for o in out["orders"]:
            if o["risk"] == "late" and o["due"] <= ctx.last_day:
                comp = f"finish on day {o['projected_completion']}" if o["projected_completion"] else "not finish within the scenario"
                why = ", ".join(o["reasons"]) or "the order was received too close to its due date for the remaining work"
                ex.append(dict(kind="late_order", order=o["id"], text=f"{o['id']} ({o['qty']} {o['product']}, due day {o['due']}{', RUSH' if o['rush'] else ''}) is projected to {comp}: "
                               f"{o['projected_late_days']} day(s) late, about RM {o['projected_penalty']:,.0f}. Main limits: {why}."))
        for s, v in ot.items():
            ex.append(dict(kind="overtime", text=f"Overtime {v} min on {s} (RM {v * m.ot_cost:,.0f}) because it lowers projected late penalties "
                                                 f"(projection without overtime RM {base.penalty:,.0f}, with overtime RM {final.penalty:,.0f})."))
        for p in out["purchases"]:
            ex.append(dict(kind="purchase", material=p["material"], text=f"Buy {p['qty']} {p['material']} from {p['supplier']}{' (EXPEDITED)' if p['expedite'] else ''}, arriving day {p['arrival_day']}: "
                           f"{'stock runs out' if p['shortage_type'] == 'hard' else 'stock falls below safety level'} on day {p['need_day']} "
                           f"(gap {p['gap']:,.0f}){'; used by ' + ', '.join(p['orders'][:5]) if p['orders'] else ''}. {p['note']}".strip()))
        for po in out["purchase_orders"]:
            if po["delay_days"]:
                ex.append(dict(kind="delay", text=f"{po['id']} ({po['qty']} {po['material']} from {po['supplier']}) promised day {po['promised_arrival']} but now expected day {po['expected_arrival']} after announced supplier delays."))
        for e in ctx.ecns:
            if e["effective_day"] >= today - 1:
                ex.append(dict(kind="ecn", text=f"ECN for {e['product']}: {e['remove']} -> {e['add']} (x{e['qty']:g}) from day {e['effective_day']}. "
                                                f"Requirements switch to {e['add']} from that day; remaining {e['remove']} stock is used first."))
        for n in out["notes"]:
            ex.append(dict(kind="note", text=n))
        return ex
