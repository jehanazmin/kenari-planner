"""Material requirements planning and purchase decisions (pure code - no LLM arithmetic).

Inputs: projected consumption by material/day (from the production projection), stock, expected arrivals
(supplier delays applied), quality holds, a demand forecast for orders not received yet (from history/),
supplier lead times, MOQ/multiples, price factors and historical supplier lateness."""
import math

SAFETY_DAYS = 3        # keep ~3 days of forecast usage as safety stock
COVER_DAYS = 5         # each purchase covers needs up to 5 days past the first need
FORECAST_START = 3     # unseen orders start consuming material ~3 days from now
END_GUARD = 3          # stop forecasting new-order demand this many days before the scenario ends
REVIEW_SLACK = 1       # defer a purchase if it can still be placed tomorrow with the same supplier


def supplier_buffers(supplier_history):
    """Extra days to add to a supplier's promised lead time (80th percentile of historical lateness)."""
    out = {}
    for sup, lates in supplier_history.items():
        s = sorted(lates)
        out[sup] = s[int(0.8 * (len(s) - 1))] if s else 0
    return out


def forecast_daily(master, orders_history, days_of_history=60):
    """Average daily quantity per product from history/orders_history.csv."""
    q = {}
    for r in orders_history:
        q[r["product"]] = q.get(r["product"], 0) + int(r["qty"])
    return {p: v / days_of_history for p, v in q.items()}


def round_qty(qty, opt):
    qty = max(qty, opt.moq)
    return int(math.ceil(qty / opt.order_multiple) * opt.order_multiple)


def plan_purchases(ctx, proj, fc_daily, buffers, overrides=None, settings=None):
    """Returns (purchases, material_table, alerts). Expedites are only candidates here; the planner values them by projection."""
    m = ctx.master
    overrides = overrides or {}
    no_exp = set(overrides.get("no_expedite", []))
    no_buy = set(overrides.get("no_buy", []))
    today, end = ctx.today, ctx.last_day
    days = list(range(today, end + 1))
    purchases, table, alerts = [], {}, []
    for mat, info in m.materials.items():
        if mat in no_buy:
            no_exp.add(mat)
        # forecast usage of this material per day (orders not received yet), using the BOM valid on that day
        fc = {}
        for d in days:
            if d < today + FORECAST_START or d > end - END_GUARD:
                continue
            u = sum(rate * q for p, rate in fc_daily.items() for mt, q, _ in ctx.bom(p, d) if mt == mat)
            if u:
                fc[d] = u
        ss = SAFETY_DAYS * (sum(fc.values()) / max(1, len(fc))) if fc else 0.0
        bal = firm_bal = ctx.stock.get(mat, 0)
        cons = proj.consumption.get(mat, {})
        series, hard_day, soft_day = {}, None, None
        for d in days:
            arr = ctx.arrivals.get(d, {}).get(mat, 0)
            hold = ctx.holds.get(d, {}).get(mat, 0)
            bal += arr - hold - cons.get(d, 0) - fc.get(d, 0)
            firm_bal += arr - hold - cons.get(d, 0)
            series[d] = dict(balance=round(bal, 2), firm=round(firm_bal, 2), consumption=round(cons.get(d, 0), 2),
                             forecast=round(fc.get(d, 0), 2), arrivals=arr, hold=hold)
            if hard_day is None and firm_bal < -1e-9:
                hard_day = d
            if soft_day is None and bal < ss - 1e-9:
                soft_day = d
        row = dict(material=mat, name=info["name"], unit_cost=info["unit_cost"], stock=ctx.stock.get(mat, 0), safety_stock=round(ss, 1),
                   series=series, hard_shortage_day=hard_day, soft_shortage_day=soft_day, purchase=None)
        table[mat] = row
        need_day = hard_day if hard_day is not None else soft_day
        if need_day is None:
            continue
        lead_slack = need_day - today
        hard = hard_day is not None and hard_day == need_day

        def gap_from(start):
            """Quantity that keeps the balance >= safety stock (and never negative) from `start` for COVER_DAYS."""
            g = 0.0
            for d in days:
                if start <= d <= start + COVER_DAYS:
                    g = max(g, ss - series[d]["balance"], -series[d]["firm"])
            return g

        opts = sorted(info["options"], key=lambda o: (o.price_factor, o.lead_days))
        if not opts:
            continue
        choice, note = None, ""
        # 1) cheapest supplier that reliably arrives in time (promised lead + historical lateness)
        g = gap_from(need_day)
        for o in opts:
            eff = o.lead_days + buffers.get(o.supplier, 0)
            overbuy = round_qty(g, o) > max(3 * g, g + 500) and len(opts) > 1
            if lead_slack >= eff and not overbuy:
                choice = o
                break
        if choice is not None:
            if lead_slack > choice.lead_days + buffers.get(choice.supplier, 0) + REVIEW_SLACK:
                continue  # not urgent yet: decide tomorrow with fresher information
            gap = g
            note = "cheapest supplier that still arrives in time (incl. historical lateness)"
        else:
            fast = sorted(opts, key=lambda o: (o.lead_days, o.price_factor))[0]
            arrival = today + fast.lead_days
            if hard and need_day < arrival:
                # firm shortage before any normal delivery can arrive -> expedite candidate for the bridge quantity
                bridge = max([-series[d]["firm"] for d in days if need_day <= d < arrival] + [0.0])
                if bridge > 0 and lead_slack >= m.expedite_lead and mat not in no_exp:
                    best = min(opts, key=lambda o: round_qty(bridge, o) * info["unit_cost"] * o.price_factor)
                    bq = round_qty(bridge, best)
                    value = bq * info["unit_cost"] * best.price_factor
                    users = sorted({oid for d, by in proj.cons_by_order.get(mat, {}).items() if need_day <= d < arrival for oid in by})
                    purchases.append(dict(material=mat, supplier=best.supplier, qty=bq, expedite=True, arrival_day=today + m.expedite_lead,
                                          need_day=need_day, shortage_type="hard", gap=round(bridge, 1), value=round(value, 2),
                                          premium=round(value * (m.expedite_factor - 1), 2),
                                          note=f"expedite bridge until a normal delivery could arrive (day {arrival})", orders=users[:8], alternatives=[]))
                elif bridge > 0:
                    why = "the need is sooner than the 2-day expedite lead time" if lead_slack < m.expedite_lead else "expedite blocked by planner"
                    alerts.append(dict(level="critical", material=mat, day=need_day,
                                       text=f"{mat}: projected shortage of {bridge:,.0f} from day {need_day} cannot be covered before day {arrival} ({why})."))
            choice, gap = fast, gap_from(arrival)
            note = ("fastest normal supplier; earlier shortage handled by expedite/flagged" if need_day < arrival
                    else "tight lead time - arrival at risk if the supplier is late")
            if gap <= 0:
                continue
        qty = round_qty(gap, choice)
        value = qty * info["unit_cost"] * choice.price_factor
        users = sorted({oid for d, by in proj.cons_by_order.get(mat, {}).items() if d >= need_day for oid in by})
        alt = [dict(supplier=o.supplier, lead_days=o.lead_days, reliable_lead=o.lead_days + buffers.get(o.supplier, 0), moq=o.moq,
                    price_factor=o.price_factor, qty=round_qty(gap, o), value=round(round_qty(gap, o) * info["unit_cost"] * o.price_factor, 2),
                    arrival_day=today + o.lead_days) for o in info["options"]]
        p = dict(material=mat, supplier=choice.supplier, qty=qty, expedite=False, arrival_day=today + choice.lead_days, need_day=need_day,
                 shortage_type="hard" if hard else "safety", gap=round(gap, 1), value=round(value, 2), premium=0.0,
                 note=note, orders=users[:8], alternatives=alt)
        if mat in no_buy:
            alerts.append(dict(level="warning", material=mat, day=need_day, text=f"{mat}: purchase of {qty} deferred by planner; shortage from day {need_day} not covered."))
            continue
        purchases.append(p)
        row["purchase"] = p
    return purchases, table, alerts
