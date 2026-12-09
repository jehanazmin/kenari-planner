"""Planning service: one instance per simulator. Owns the knowledge base, processed messages, plan versions,
approvals, change log and timings. Thread-safe; events are coalesced so bursts never get lost or double-planned."""
import copy
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import history
from .config import settings
from .messages.extractor import MessageProcessor
from .messages.llm import LLMClient
from .planning.facts import KnowledgeBase, event_to_facts
from .planning.master import Master
from .planning.planner import Planner
from .planning.validator import validate_plan
from .sim_client import SimClient

STATE_FILE = settings.DATA_DIR / "state.json"


def diff_plans(a, b):
    """Before/after comparison of two plan versions."""
    if not a or not b:
        return None
    ra = {(r["order"], r["station"]): r["qty"] for r in a["plan"]["payload"]["runs"]}
    rb = {(r["order"], r["station"]): r["qty"] for r in b["plan"]["payload"]["runs"]}
    runs = []
    for k in sorted(set(ra) | set(rb), key=lambda k: (k[1], k[0])):
        if ra.get(k, 0) != rb.get(k, 0):
            runs.append(dict(order=k[0], station=k[1], before=ra.get(k, 0), after=rb.get(k, 0)))
    ota, otb = a["plan"]["payload"]["overtime"], b["plan"]["payload"]["overtime"]
    ot = [dict(station=s, before=ota.get(s, 0), after=otb.get(s, 0)) for s in sorted(set(ota) | set(otb)) if ota.get(s, 0) != otb.get(s, 0)]
    pa = {(p["material"]): p for p in a["plan"]["purchases"]}
    pb = {(p["material"]): p for p in b["plan"]["purchases"]}
    purchases = []
    for mat in sorted(set(pa) | set(pb)):
        x, y = pa.get(mat), pb.get(mat)
        if not x or not y or (x["qty"], x["supplier"], x["expedite"]) != (y["qty"], y["supplier"], y["expedite"]):
            purchases.append(dict(material=mat, before=x and f"{x['qty']} {x['supplier']}{' EXP' if x['expedite'] else ''}",
                                  after=y and f"{y['qty']} {y['supplier']}{' EXP' if y['expedite'] else ''}"))
    oa = {o["id"]: o for o in a["plan"]["orders"]}
    orders = []
    for o in b["plan"]["orders"]:
        p = oa.get(o["id"])
        if p is None:
            orders.append(dict(order=o["id"], change="new", before=None, after=o["projected_completion"], risk_before=None, risk_after=o["risk"]))
        elif p["projected_completion"] != o["projected_completion"] or p["risk"] != o["risk"] or p["qty"] != o["qty"] or p["due"] != o["due"]:
            orders.append(dict(order=o["id"], change="changed", before=p["projected_completion"], after=o["projected_completion"],
                               risk_before=p["risk"], risk_after=o["risk"], qty_before=p["qty"], qty_after=o["qty"], due_before=p["due"], due_after=o["due"]))
    for oid in set(oa) - {o["id"] for o in b["plan"]["orders"]}:
        orders.append(dict(order=oid, change="removed", before=oa[oid]["projected_completion"], after=None, risk_before=oa[oid]["risk"], risk_after=None))
    ka, kb = a["plan"]["kpis"], b["plan"]["kpis"]
    kpis = {k: dict(before=ka.get(k), after=kb.get(k)) for k in ("projected_penalty", "overtime_cost", "expedite_premium", "purchase_value", "late_orders", "open_orders")}
    return dict(a=a["version"], b=b["version"], runs=runs, overtime=ot, purchases=purchases, orders=orders, kpis=kpis)


class PlanningService:
    def __init__(self, sim: SimClient = None):
        self.sim = sim or SimClient()
        self.lock = threading.RLock()
        self.listeners = []
        self.hist = history.load()
        self.llm = LLMClient()
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.master = None
        self.autopilot = settings.AUTOPILOT
        self._reset_state()

    # ------------------------------------------------------------------ state
    def _reset_state(self):
        self.kb = KnowledgeBase()
        self.messages = {}        # msg key -> processed record
        self.versions = []        # plan versions (all days)
        self.decisions = {}       # approval id -> approved / rejected (per day)
        self.overrides = dict(no_expedite=[], no_buy=[], ot_cap={}, ignore_facts=[])
        self.changes = []         # change log
        self.commits = []         # committed plans + results
        self.day = None
        self.last_briefing = None
        self.scenario = None
        self.run_id = int(time.time())

    def init(self):
        m = self.sim.master()
        self.master = Master.from_api(m)
        self.planner = Planner(self.master, self.hist["orders"], self.hist["supplier_lateness"], settings)
        self.processor = MessageProcessor(self.master, self.llm)

    def publish(self, kind, data=None):
        for q in list(self.listeners):
            try:
                q.put_nowait(dict(kind=kind, data=data or {}, ts=time.time()))
            except Exception:
                pass

    def log(self, kind, text, day=None, **extra):
        self.changes.append(dict(ts=time.time(), day=day if day is not None else self.day, kind=kind, text=text, **extra))
        self.changes = self.changes[-500:]

    # ------------------------------------------------------------------ main loop pieces
    def on_reset(self, scenario=None):
        with self.lock:
            self._reset_state()
            self.scenario = scenario
            self.log("reset", f"Simulator reset ({scenario or 'scenario'}) - knowledge base cleared", day=1)

    def sync_and_replan(self, reason="sync", trigger=None):
        """Read the briefing, absorb new messages and order-book changes, then re-plan. Returns the new version."""
        with self.lock:
            t0 = time.perf_counter()
            if self.master is None:
                self.init()
            b = self.sim.briefing()
            t_fetch = time.perf_counter()
            if b.get("finished"):
                self.day = b["day"]; self.last_briefing = b
                self.publish("finished", dict(day=b["day"]))
                return None
            if self.day is not None and b["day"] < self.day:
                self.on_reset()
            new_day = self.day != b["day"]
            if new_day:
                self.decisions = {}
                self.overrides = dict(no_expedite=[], no_buy=[], ot_cap={}, ignore_facts=list(self.overrides.get("ignore_facts", [])))
            self._order_changes(b)
            new_msgs = self._ingest(b)
            t_extract = time.perf_counter()
            self.day = b["day"]; self.last_briefing = b
            plan = self.planner.plan(b, self.kb, self.overrides)
            t_plan = time.perf_counter()
            errors, warnings = validate_plan(plan["payload"], self.master, b)
            dry = None
            if not errors:
                try:
                    dry = self.sim.dry_run(plan["payload"])
                except Exception as e:
                    warnings.append(f"dry run failed: {e}")
            t_dry = time.perf_counter()
            check = self._compare_dry(plan, dry) if dry else None
            prev = next((v for v in reversed(self.versions) if v["day"] == b["day"]), None)
            v = dict(version=len(self.versions) + 1, day=b["day"], created=time.time(), reason=reason, trigger=trigger,
                     new_messages=[m["msg_id"] for m in new_msgs], plan=plan, errors=errors, warnings=warnings, dry_run=check,
                     timings=dict(fetch_ms=round((t_fetch - t0) * 1000, 1), extract_ms=round((t_extract - t_fetch) * 1000, 1),
                                  plan_ms=round((t_plan - t_extract) * 1000, 1), validate_ms=round((t_dry - t_plan) * 1000, 1),
                                  total_ms=round((t_dry - t0) * 1000, 1)),
                     committed=False)
            v["timings"]["within_target"] = v["timings"]["total_ms"] <= settings.REPLAN_TARGET_S * 1000
            if trigger and trigger.get("received_at"):
                v["timings"]["event_to_plan_ms"] = round((time.time() - trigger["received_at"]) * 1000, 1)
            v["diff"] = diff_plans(prev, v) if prev else None
            self.versions.append(v)
            if len(self.versions) > 200:
                for old in self.versions[:-200]:
                    old["plan"] = dict(payload=old["plan"]["payload"], kpis=old["plan"]["kpis"], orders=[], purchases=old["plan"]["purchases"], trimmed=True)
            self.log("replan", f"Plan v{v['version']} for day {b['day']} ({reason}): projected penalty RM {plan['kpis']['projected_penalty']:,.0f}, "
                               f"{len(plan['approvals'])} item(s) for approval, {v['timings']['total_ms']:.0f} ms", version=v["version"])
            self.save()
            self.publish("plan", dict(version=v["version"], day=v["day"]))
            return v

    def _ingest(self, b):
        """Process new inbox messages in parallel (LLM latency), then turn them into facts."""
        todo = [m for m in b["inbox"] if f"{m['day']}:{m['id']}" not in self.messages]
        if not todo:
            return []
        futs = [self.pool.submit(self.processor.process, m, b["day"], b["last_day"], b["orders"]) for m in todo]
        out = []
        for m, f in zip(todo, futs):
            rec = f.result()
            rec["facts"] = []
            for ev in rec["events"]:
                for fact in event_to_facts(ev, dict(m, day=m["day"]), self.master, b["day"]):
                    fact.update(source=rec["source"], confidence=rec["confidence"], review=rec["review"])
                    status = "needs_review" if rec["status"] == "needs_review" else ("info" if fact["kind"] in ("order_info", "past_loss") else "active")
                    f_ = self.kb.add(fact, status=status)
                    rec["facts"].append(f_["id"])
            self.messages[f"{m['day']}:{m['id']}"] = rec
            kinds = ", ".join(e["event_type"] for e in rec["events"])
            self.log("message", f"{m['id']} from {rec['sender']} ({rec['channel']}): {kinds}"
                                + (" - NEEDS REVIEW" if rec["status"] == "needs_review" else "")
                                + (" - possible prompt injection" if rec["injection"] else ""), msg_id=m["id"], day=m["day"])
            out.append(rec)
        return out

    def _order_changes(self, b):
        if not self.last_briefing:
            return
        old = {o["id"]: o for o in self.last_briefing["orders"]}
        new = {o["id"]: o for o in b["orders"]}
        for oid, o in new.items():
            p = old.get(oid)
            if p is None:
                self.log("new_order", f"{'RUSH ' if o.get('rush') else ''}order {oid}: {o['qty']} {o['product']} due day {o['due']} (RM {o['penalty_per_day']}/day late)", day=b["day"], order=oid, rush=o.get("rush"))
            elif p["qty"] != o["qty"] or p["due"] != o["due"]:
                self.log("changed_order", f"Order {oid} changed: qty {p['qty']}->{o['qty']}, due {p['due']}->{o['due']}", day=b["day"], order=oid)
        for oid, p in old.items():
            if oid not in new:
                route = self.master.products[p["product"]]["route"]
                done = p["wip"].get(route[-1], 0) >= p["qty"] or b["day"] > self.last_briefing["day"]
                self.log("closed_order", f"Order {oid} closed ({'completed or cancelled' if done else 'cancelled'})", day=b["day"], order=oid)

    def _compare_dry(self, plan, dry):
        """Check the simulator's dry run against our own projection of today (catches unknown losses / wrong facts)."""
        proj = {(r["order"], r["station"]): r["good"] for r in plan["schedule"][plan["day"]]}
        mism = []
        for r in dry.get("runs", []):
            k = (r["order"], r["station"])
            if r.get("limited_by") == "invalid":
                mism.append(dict(order=r["order"], station=r["station"], expected=proj.get(k), got=0, limited_by="invalid"))
            elif proj.get(k) is not None and r.get("done", 0) != proj[k]:
                mism.append(dict(order=r["order"], station=r["station"], expected=proj[k], got=r.get("done", 0), limited_by=r.get("limited_by")))
        return dict(ok=not mism and not dry.get("warnings"), mismatches=mism[:20], warnings=dry.get("warnings", []),
                    cost_so_far=dry.get("cost_so_far"), capacity_used=dry.get("capacity_used"))

    # ------------------------------------------------------------------ approvals & commit
    def latest(self):
        return self.versions[-1] if self.versions else None

    def pending_approvals(self):
        v = self.latest()
        if not v:
            return []
        return [a for a in v["plan"]["approvals"] if a["id"] not in self.decisions]

    def decide(self, item_id, decision, user="system"):
        with self.lock:
            v = self.latest()
            item = next((a for a in v["plan"]["approvals"] if a["id"] == item_id), None) if v else None
            if not item:
                raise KeyError(item_id)
            self.decisions[item_id] = decision
            replan = False
            if decision == "rejected":
                if item["kind"] == "expedite":
                    self.overrides["no_expedite"].append(item["material"]); replan = True
                elif item["kind"] == "purchase":
                    self.overrides.setdefault("no_buy", []).append(item["material"]); replan = True
                elif item["kind"] == "overtime":
                    self.overrides["ot_cap"] = {s: 0 for s in self.master.station_order}; replan = True
            if item["kind"] == "fact_review":
                f = next(x for x in self.kb.facts if x["id"] == item["fact"])
                f["status"] = "active" if decision == "approved" else "rejected"
                replan = True
            self.log("approval", f"{user} {decision} {item['id']}: {item['text'][:120]}")
            if replan:
                return self.sync_and_replan(reason=f"{decision} {item_id}")
            self.save()
            self.publish("approval", dict(id=item_id, decision=decision))
            return v

    def commit(self, user="system", force=False):
        with self.lock:
            v = self.latest()
            if not v or v["committed"]:
                raise ValueError("no uncommitted plan")
            pend = self.pending_approvals()
            if pend and not (force or self.autopilot):
                raise PermissionError(f"{len(pend)} decision(s) still need approval")
            if v["errors"]:
                raise ValueError("plan failed validation: " + "; ".join(v["errors"][:3]))
            for a in pend:
                self.decisions[a["id"]] = "auto-approved"
            res = self.sim.commit(v["plan"]["payload"])
            v["committed"] = True
            self.commits.append(dict(version=v["version"], day=v["day"], user=user, result=res, ts=time.time()))
            self.log("commit", f"{user} committed plan v{v['version']} for day {v['day']}" + (f" ({len(pend)} item(s) auto-approved)" if pend else ""))
            self.save()
            self.publish("commit", dict(version=v["version"]))
            return res

    # ------------------------------------------------------------------ persistence
    def save(self):
        try:
            data = dict(run_id=self.run_id, day=self.day, facts=self.kb.facts, seq=self.kb.seq, messages=self.messages, decisions=self.decisions,
                        overrides=self.overrides, changes=self.changes[-200:], commits=[dict(c, result={k: c["result"].get(k) for k in ("day", "cost_so_far")}) for c in self.commits[-60:]])
            STATE_FILE.write_text(json.dumps(data, default=str))
        except Exception:
            pass

    def restore(self):
        """Recover facts/messages after a backend restart (same simulator run)."""
        if not STATE_FILE.exists():
            return False
        try:
            d = json.loads(STATE_FILE.read_text())
            b = self.sim.briefing()
            if d.get("day") is None or b["day"] < d["day"]:
                return False
            self.kb.facts, self.kb.seq = d["facts"], d["seq"]
            self.messages, self.decisions, self.overrides = d["messages"], d["decisions"], d["overrides"]
            self.changes, self.commits = d["changes"], d["commits"]
            return True
        except Exception:
            return False
