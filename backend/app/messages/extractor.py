"""Message understanding pipeline:
sanitize -> injection guard -> rule extraction -> LLM extraction (if available) -> reference validation
-> merge / cross-check -> confidence + review status."""
import re

from .guard import injection_hits, sanitize
from .llm import LLMUnavailable
from .rules import RuleExtractor
from .schema import ExtractedEvent

KEY_FIELDS = {
    "machine_breakdown": ["station", "start_day", "duration_days", "capacity_loss_fraction"],
    "machine_recovery": ["station"],
    "past_breakdown": ["station", "start_day"],
    "bom_change": ["product", "material_removed", "material_added", "qty_per_unit", "effective_day"],
    "supplier_delay": ["supplier", "arrival_from_day", "arrival_to_day", "delay_days"],
    "quality_hold": ["material", "quantity"],
    "yield_drop": ["station", "product", "scrap_fraction", "start_day", "end_day"],
    "new_order": ["order_id", "product", "quantity", "due_day"], "rush_order": ["order_id", "product", "quantity", "due_day"],
    "change_order": ["order_id", "quantity"], "cancel_order": ["order_id"],
}
REQUIRED = {
    "machine_breakdown": ["station"], "bom_change": ["product", "material_added", "effective_day"],
    "supplier_delay": ["supplier", "delay_days"], "quality_hold": ["material", "quantity"], "yield_drop": ["station", "scrap_fraction"],
}
CONSERVATIVE_MAX = {"duration_days", "delay_days", "capacity_loss_fraction", "scrap_fraction", "quantity", "end_day"}
CONSERVATIVE_MIN = {"arrival_from_day", "start_day", "effective_day"}


def _grounded(v, text):
    """True if a numeric value literally appears in the message text (e.g. 'Day 20', '400 pcs')."""
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return False
    nums = {float(x) for x in re.findall(r"\d+(?:\.\d+)?", text)}
    return float(v) in nums


def _close(a, b):
    if a is None or b is None:
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= max(0.51, 0.02 * abs(a))
    return str(a).upper() == str(b).upper()


class MessageProcessor:
    def __init__(self, master, llm):
        self.m = master
        self.rules = RuleExtractor(master)
        self.llm = llm

    def _check_refs(self, ev: ExtractedEvent, today, last_day, problems):
        """Drop references to things that do not exist (hallucination guard)."""
        d = ev.model_dump()
        for f in ("product",):
            if d.get(f) and d[f] not in self.m.products:
                problems.append(f"unknown product {d[f]}"); d[f] = None
        for f in ("material", "material_removed", "material_added"):
            if d.get(f) and d[f] not in self.m.materials:
                problems.append(f"unknown material {d[f]}"); d[f] = None
        if d.get("supplier") and d["supplier"] not in ("KLTRADE", "PACIFIC-ASIA"):
            problems.append(f"unknown supplier {d['supplier']}"); d["supplier"] = None
        for f in ("start_day", "end_day", "due_day", "effective_day", "arrival_from_day", "arrival_to_day"):
            if d.get(f) is not None and not (today - 10 <= d[f] <= last_day + 40):
                problems.append(f"implausible {f}={d[f]}"); d[f] = None
        return ExtractedEvent.model_validate(d)

    def process(self, msg: dict, today: int, last_day: int, briefing_orders=None):
        text = sanitize(msg.get("text", ""))
        hits = injection_hits(text)
        rule_evs = self.rules.extract(text, msg.get("day", today))
        llm_evs, llm_err, problems, llm_flag = None, None, [], False
        if not hits:
            try:
                res = self.llm.extract(text, msg.get("day", today), self.m, msg.get("id", "?"))
                llm_evs = list(res.events)
                llm_flag = bool(res.suspicious_instructions)
            except LLMUnavailable as e:
                llm_err = str(e)
        rule_evs = [self._check_refs(e, today, last_day, problems) for e in rule_evs]
        if llm_evs is not None:
            llm_evs = [self._check_refs(e, today, last_day, problems) for e in llm_evs] or [ExtractedEvent(event_type="other")]

        merged, source, disagreements = [], "rules", []
        if llm_evs is None:
            merged = rule_evs
        else:
            source = "llm"
            specific_rules = [r for r in rule_evs if r.event_type != "other"]
            if all(le.event_type == "other" for le in llm_evs) and specific_rules:
                # the LLM recognised nothing but the rules found a concrete event: keep the rule event, flag for verification
                disagreements.append(f"type: llm=other rules={specific_rules[0].event_type} (rule result used)")
                llm_evs = specific_rules
                source = "rules"
            for le in llm_evs:
                re_ = next((r for r in rule_evs if r.event_type == le.event_type), None)
                if re_ is None:
                    if specific_rules:
                        disagreements.append(f"type: llm={le.event_type} rules={specific_rules[0].event_type}")
                    merged.append(le); continue
                if le is re_:
                    merged.append(le); continue
                source = "llm+rules"
                d = le.model_dump()
                rd = re_.model_dump()
                for f in KEY_FIELDS.get(le.event_type, []):
                    a, b = d.get(f), rd.get(f)
                    if a is None and b is not None:
                        d[f] = b
                    elif a is not None and b is not None and not _close(a, b):
                        disagreements.append(f"{f}: llm={a} rules={b}")
                        ga, gb = _grounded(a, text), _grounded(b, text)
                        if ga != gb:
                            d[f] = a if ga else b   # prefer the value that literally appears in the message
                        elif f in CONSERVATIVE_MAX and isinstance(a, (int, float)):
                            d[f] = max(a, b)
                        elif f in CONSERVATIVE_MIN and isinstance(a, (int, float)):
                            d[f] = min(a, b)
                d["uncertain"] = le.uncertain or re_.uncertain
                d["uncertainty_reasons"] = sorted(set(le.uncertainty_reasons) | set(re_.uncertainty_reasons))
                merged.append(ExtractedEvent.model_validate(d))
        # order cross-check against the structured order book (it is updated automatically by the simulator)
        book = {o["id"]: o for o in (briefing_orders or [])}
        for ev in merged:
            if ev.event_type in ("new_order", "rush_order", "change_order") and ev.order_id:
                o = book.get(ev.order_id)
                if o is None and ev.event_type != "cancel_order":
                    problems.append(f"order {ev.order_id} not in order book")
                elif o is not None:
                    if ev.quantity and abs(o["qty"] - ev.quantity) > 0.5:
                        problems.append(f"qty {ev.quantity} != order book {o['qty']}")
                    if ev.due_day and ev.due_day != o["due"]:
                        problems.append(f"due {ev.due_day} != order book {o['due']}")
        # an AI-only injection flag (no pattern hit) is a warning, not a block: the LLM over-flags urgent business wording
        if llm_flag and not hits:
            problems.append("AI flagged possible instruction-like wording - verify")
        # status decision
        missing = []
        for ev in merged:
            for f in REQUIRED.get(ev.event_type, []):
                if getattr(ev, f) is None:
                    missing.append(f"{ev.event_type}.{f}")
        if hits:
            status = "needs_review"
        elif missing or all(e.event_type == "other" for e in merged):
            status = "needs_review" if missing else "info"
        else:
            status = "active"
        conf = 0.95 if source == "llm+rules" and not disagreements else 0.8 if source in ("llm", "rules") else 0.65
        if disagreements:
            conf = 0.6
        if any(e.uncertain for e in merged):
            conf -= 0.15
        if missing or hits:
            conf = min(conf, 0.4)
        return dict(msg_id=msg.get("id"), day=msg.get("day", today), sender=msg.get("from_") or msg.get("from"), channel=msg.get("channel"),
                    text=text, events=[e.model_dump() for e in merged], rule_events=[e.model_dump() for e in rule_evs],
                    llm_events=[e.model_dump() for e in llm_evs] if llm_evs is not None else None, llm_error=llm_err,
                    source=source, confidence=round(max(0.05, conf), 2), status=status, injection=hits, missing=missing,
                    disagreements=disagreements, problems=problems, review=bool(disagreements or problems))
