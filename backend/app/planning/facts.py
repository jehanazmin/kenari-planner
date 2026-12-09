"""Knowledge base of facts extracted from inbox messages.

The simulator clears the inbox every day and never shows repair estimates, ECNs, supplier delays or holds as data,
so the planner must remember them. Each fact keeps a link to the original message, the extraction source
(llm / rules / llm+rules / briefing / planner) and a review status."""
import math
from typing import Dict, List

UNCERTAIN_BUFFER_DAYS = 0.5   # vague repair estimates ("about 2 days") are planned with half a day extra


def event_to_facts(ev: dict, msg: dict, master, today: int) -> List[dict]:
    """Convert one validated ExtractedEvent (as dict) into planning facts. Returns [] for informational events."""
    t = ev["event_type"]
    base = dict(msg_id=msg["id"], day=msg.get("day", today), uncertain=ev.get("uncertain", False),
                reasons=list(ev.get("uncertainty_reasons") or []), summary=ev.get("summary", ""))
    out = []
    if t == "machine_breakdown" and ev.get("station"):
        st = ev["station"]; cap = master.stations[st]["cap"]
        frac = ev.get("capacity_loss_fraction")
        if frac is None:
            frac = min(1.0, (ev.get("lost_minutes") or cap) / cap)
        start = ev.get("start_day") or today
        dur = ev.get("duration_days")
        if dur is None:
            dur = max(1, (ev.get("end_day") or start) - start + 1)
        buffer = UNCERTAIN_BUFFER_DAYS if ev.get("uncertain") else 0.0
        plan_dur = dur + buffer
        loss = {}
        full = int(math.floor(plan_dur)); rem = plan_dur - full
        for i in range(full):
            loss[start + i] = round(frac * cap)
        if rem > 1e-9:
            loss[start + full] = round(frac * cap * rem)
        out.append(dict(base, kind="capacity_loss", station=st, loss=loss, start_day=start, frac=frac, est_days=dur, buffer_days=buffer))
    elif t == "machine_recovery" and ev.get("station"):
        out.append(dict(base, kind="recovery", station=ev["station"], start_day=ev.get("start_day") or today))
    elif t == "past_breakdown" and ev.get("station"):
        out.append(dict(base, kind="past_loss", station=ev["station"], start_day=ev.get("start_day"), lost_minutes=ev.get("lost_minutes")))
    elif t == "supplier_delay" and ev.get("supplier") and ev.get("delay_days"):
        out.append(dict(base, kind="supplier_delay", supplier=ev["supplier"], arr_from=ev.get("arrival_from_day") or today,
                        arr_to=ev.get("arrival_to_day"), delay_days=int(math.ceil(ev["delay_days"])), material=ev.get("material")))
    elif t == "bom_change" and ev.get("product") and ev.get("material_added") and ev.get("effective_day"):
        prod = ev["product"]
        bom = {b[0]: b for b in master.products[prod]["bom"]}
        removed = ev.get("material_removed") or ev["material_added"]
        station = (bom.get(removed) or bom.get(ev["material_added"]) or (None, None, None))[2]
        if station is None:
            station = master.products[prod]["route"][0]
        out.append(dict(base, kind="ecn", ecn_id=ev.get("ecn_id"), product=prod, effective_day=int(ev["effective_day"]),
                        remove=removed, add=ev["material_added"], qty=float(ev.get("qty_per_unit") or bom.get(removed, (0, 1.0))[1]),
                        station=station))
    elif t == "quality_hold" and ev.get("material") and ev.get("quantity"):
        out.append(dict(base, kind="quality_hold", material=ev["material"], qty=float(ev["quantity"]), hold_day=ev.get("start_day") or today))
    elif t == "yield_drop" and ev.get("station") and ev.get("scrap_fraction") is not None:
        s = ev.get("start_day") or today; e = ev.get("end_day") or s
        out.append(dict(base, kind="yield_drop", station=ev["station"], product=ev.get("product"), scrap=float(ev["scrap_fraction"]),
                        days=list(range(s, e + 1))))
    elif t in ("new_order", "rush_order", "change_order", "cancel_order"):
        out.append(dict(base, kind="order_info", event_type=t, order_id=ev.get("order_id"), product=ev.get("product"),
                        qty=ev.get("quantity"), due=ev.get("due_day")))
    return out


class KnowledgeBase:
    def __init__(self):
        self.facts: List[dict] = []
        self.seq = 0

    def add(self, fact: dict, status="active") -> dict:
        self.seq += 1
        f = dict(fact, id=f"F{self.seq:04d}", status=fact.get("status", status))
        self.facts.append(f)
        return f

    def active(self, kind=None, ignore=()):
        return [f for f in self.facts if f["status"] == "active" and f["id"] not in ignore and (kind is None or f["kind"] == kind)]

    # ---------------------------------------------------------------- derived planning inputs
    def loss_map(self, ignore=()) -> Dict[tuple, float]:
        """(station, day) -> minutes lost. Later messages about a station override earlier ones from their start day."""
        loss = {}
        evs = sorted(self.active("capacity_loss", ignore) + self.active("recovery", ignore), key=lambda f: (f["day"], f["id"]))
        for f in evs:
            st = f["station"]
            for k in [k for k in loss if k[0] == st and k[1] >= f["start_day"]]:
                del loss[k]
            if f["kind"] == "capacity_loss":
                for d, mins in f["loss"].items():
                    loss[(st, int(d))] = mins
        return loss

    def expected_arrival(self, po: dict, ignore=()):
        """Promised date plus every announced delay that matched the PO at the time it was announced."""
        actual = po["promised_arrival"]
        applied = []
        for f in sorted(self.active("supplier_delay", ignore), key=lambda f: (f["day"], f["id"])):
            if f["supplier"] != po["supplier"] or po.get("ordered_day", 0) >= f["day"]:
                continue
            if f.get("material") and f["material"] != po["material"]:
                continue
            hi = f["arr_to"] if f["arr_to"] is not None else 10 ** 6
            if f["arr_from"] <= actual <= hi:
                actual += f["delay_days"]; applied.append(f["id"])
        return actual, applied

    def ecns(self, ignore=()):
        return [dict(product=f["product"], effective_day=f["effective_day"], remove=f["remove"], add=f["add"], qty=f["qty"], station=f["station"],
                     fact=f["id"]) for f in self.active("ecn", ignore)]

    def yields(self, ignore=()):
        return [dict(station=f["station"], product=f["product"], scrap=f["scrap"], days=f["days"]) for f in self.active("yield_drop", ignore)]

    def holds(self, ignore=()):
        h = {}
        for f in self.active("quality_hold", ignore):
            h.setdefault(f["hold_day"], {}); h[f["hold_day"]][f["material"]] = h[f["hold_day"]].get(f["material"], 0) + f["qty"]
        return h
