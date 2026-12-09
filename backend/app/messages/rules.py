"""Deterministic (rule-based) message extractor for English + common Malay factory phrasing.
Used (a) as the fallback when the LLM is unavailable and (b) as an independent cross-check of the LLM output."""
import re
from typing import List, Optional

from .schema import ExtractedEvent

WORDNUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
           "satu": 1, "dua": 2, "tiga": 3, "empat": 4, "lima": 5, "enam": 6, "tujuh": 7, "lapan": 8, "sembilan": 9, "sepuluh": 10,
           "half a": 0.5, "a half": 0.5, "setengah": 0.5, "a": 1, "an": 1, "sehari": 1}

STATION_KEYWORDS = [  # (regex, station) - order matters: more specific first
    (r"\bS([1-6])\b", None),
    (r"\b(ict|fct|tester|test(ing)? (station|line|rig)|ujian)\b", "S5"),
    (r"\bwave( solder(ing)?)?\b|\bsolder pot\b", "S4"),
    (r"\breflow\b|\baoi\b|\boven\b", "S2"),
    (r"\bsmt\b|\bprinter\b|\bstencil\b|pick[- ]and[- ]place|\bplacement\b|\bmounter\b", "S1"),
    (r"manual insertion|\binsertion\b|\bth[t]? line\b|\bhand insert", "S3"),
    (r"final assembly|\bpack(ing)?\b|\bassembly line\b|\bpembungkusan\b", "S6"),
]
SUPPLIER_KEYWORDS = [(r"pacific[ -]?asia", "PACIFIC-ASIA"), (r"\bkl ?trade\b", "KLTRADE")]

UNCERTAIN_WORDS = r"\b(about|around|approx(imately)?|roughly|maybe|might|may|perhaps|think|thinks|estimate[sd]?|expect(ed)?|likely|possibly|not sure|will update|tbc|unknown|~|kira-kira|lebih kurang|mungkin|agak|anggaran)\b|~"
DELAY_WORDS = r"\b(delay(ed)?|slip(s|ped)?|push(ed)?|postpone(d)?|late|later|hold|held|lewat|tangguh|tertunda|lambat)\b|\+\s*\d"
BREAK_WORDS = (r"\b(down|fault|fail(ed|ure)?|broke( down)?|broken|breakdown|offline|stopped|stop|weak|jam(med)?|trip(ped)?|rosak|berhenti|tak jalan|lost|kerosakan|half capacity|separuh)\b"
               r"|\b(running|operating|jalan) at \d+\s*%|\d+\s*%\s*(capacity|kapasiti)|reduced (capacity|speed)|short of (operators|staff)|kurang (operator|pekerja)")
RECOVER_WORDS = r"\b(fixed|repaired|back (up|online|to normal)|running (again|normal)|restored|resumed|ok now|dah ok|sudah baik|pulih)\b"


def _num(s: str) -> Optional[float]:
    s = s.strip().lower()
    try:
        return float(s)
    except ValueError:
        return WORDNUM.get(s)


NUM = r"(\d+(?:\.\d+)?|one|two|three|four|five|six|seven|eight|nine|ten|satu|dua|tiga|empat|lima|enam|tujuh|lapan|sembilan|sepuluh|half a|a half|setengah)"


class RuleExtractor:
    def __init__(self, master):
        self.m = master
        self.materials = sorted(master.materials, key=len, reverse=True)
        self.products = list(master.products)
        self.product_names = {v["name"].lower(): k for k, v in master.products.items()}
        # calendar label "Mon 14 Dec 2026" -> day
        self.date_to_day = {}
        for d, lab in master.calendar.items():
            parts = lab.split()
            if len(parts) >= 3:
                self.date_to_day[f"{int(parts[1])} {parts[2].lower()}"] = d

    # ------------------------------------------------------------- helpers
    def find_station(self, t):
        for pat, st in STATION_KEYWORDS:
            m = re.search(pat, t, re.I)
            if m:
                return f"S{m.group(1)}" if st is None else st
        return None

    def find_supplier(self, t):
        for pat, s in SUPPLIER_KEYWORDS:
            if re.search(pat, t, re.I):
                return s
        return None

    def find_materials(self, t):
        found, tt = [], t.upper()
        for m in self.materials:
            for mm in re.finditer(r"(?<![A-Z0-9-])" + re.escape(m) + r"(?![A-Z0-9-])", tt):
                if not any(mm.start() >= a and mm.end() <= b for _, a, b in found):
                    found.append((m, mm.start(), mm.end()))
        found.sort(key=lambda x: x[1])
        return [f[0] for f in found]

    def find_product(self, t):
        for p in self.products:
            if re.search(r"\b" + p + r"\b", t, re.I):
                return p
        tl = t.lower()
        for name, p in self.product_names.items():
            if name in tl:
                return p
        return None

    def find_order(self, t):
        m = re.search(r"\b(O\d{4})\b", t)
        return m.group(1) if m else None

    def day_refs(self, t):
        """All absolute day numbers mentioned (Day N, or calendar dates like 24 Dec)."""
        days = [int(x) for x in re.findall(r"\b(?:day|hari)\s*(\d{1,2})\b", t, re.I)]
        for m in re.finditer(r"\b(\d{1,2})\s*(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\b", t, re.I):
            d = self.date_to_day.get(f"{int(m.group(1))} {m.group(2).lower()}")
            if d:
                days.append(d)
        return days

    def day_range(self, t):
        m = re.search(r"\b(?:day|hari)\s*(\d{1,2})\s*(?:\([^)]*\))?\s*(?:-|–|to|until|till|hingga|sampai|and)\s*(?:day|hari)?\s*(\d{1,2})\b", t, re.I)
        if m:
            return int(m.group(1)), int(m.group(2))
        return None

    def relative_day(self, t, today):
        tl = t.lower()
        if re.search(r"\b(yesterday|semalam)\b", tl):
            return today - 1
        if re.search(r"\b(tomorrow|esok)\b", tl) and not re.search(r"back (up )?tomorrow|ok tomorrow|esok (ok|baik)|back .*tomorrow", tl):
            return today + 1
        return None

    def duration(self, t):
        """(days, minutes) found in text."""
        tl = t.lower()
        mins = None
        m = re.search(NUM + r"\s*(hours?|hrs?|jam)\b", tl)
        if m and _num(m.group(1)) is not None:
            mins = _num(m.group(1)) * 60
        m = re.search(NUM + r"\s*(minutes?|mins?|minit)\b", tl)
        if m and _num(m.group(1)) is not None:
            mins = (mins or 0) + _num(m.group(1))
        days = None
        m = re.search(r"(?:next|for|about|around|another|lagi|~)?\s*" + NUM + r"\s*(?:more\s*)?(?:working\s*)?(days?|hari)\b", tl)
        if m and _num(m.group(1)) is not None:
            days = _num(m.group(1))
        elif re.search(r"\b(a|one|1|satu|se)\s*(week|minggu)\b|\bseminggu\b", tl):
            days = 5
        elif re.search(r"\bhalf (a )?day\b|\bsetengah hari\b", tl):
            days = 0.5
        return days, mins

    # ------------------------------------------------------------- main
    def extract(self, text: str, today: int) -> List[ExtractedEvent]:
        t = text
        tl = t.lower()
        uncertain_hits = re.findall(UNCERTAIN_WORDS, tl)
        uncertain = bool(uncertain_hits)
        reasons = ["vague wording: " + ", ".join(sorted({(h[0] if isinstance(h, tuple) else h) or "~" for h in uncertain_hits}))] if uncertain else []
        mats = self.find_materials(t)
        prod = self.find_product(t)
        order = self.find_order(t)
        sup = self.find_supplier(t)
        st = self.find_station(t)
        rng = self.day_range(t)
        days = self.day_refs(t)
        ev = None

        # ---- quality hold
        if re.search(r"quarantin|failed inspection|quality hold|\breject(ed)?\b|\bqa hold\b|\bon hold\b|\bkuarantin|\bgagal\b", tl) and mats:
            q = re.search(r"(\d[\d,]*)\s*(?:pcs|pieces|units?|unit|nos)", tl)
            ev = ExtractedEvent(event_type="quality_hold", material=mats[0], quantity=float(q.group(1).replace(",", "")) if q else None,
                                start_day=(days[0] if days else today), uncertain=uncertain, uncertainty_reasons=list(reasons))
            if ev.quantity is None:
                ev.uncertain = True; ev.uncertainty_reasons.append("quantity not stated")
            ev.summary = f"Quality hold: {ev.quantity} {ev.material} removed from stock"
            return [ev]

        # ---- BOM change / ECN
        if re.search(r"\becn\b|\bbom\b|\breplace\b|\bnow needs\b|\bswitch to\b|\bganti\b|\bper unit\b", tl) and (mats or prod):
            ev = ExtractedEvent(event_type="bom_change", product=prod, uncertain=uncertain, uncertainty_reasons=list(reasons))
            m = re.search(r"\b(ECN[- ]?\d+)\b", t, re.I)
            ev.ecn_id = m.group(1).upper() if m else None
            bom = {b[0]: b for b in self.m.products.get(prod, {}).get("bom", [])} if prod else {}
            m = re.search(r"replace\s+([A-Z0-9-]+)\s+(?:with|by|dengan)\s+([A-Z0-9-]+)", t, re.I)
            if m and m.group(1).upper() in self.m.materials and m.group(2).upper() in self.m.materials:
                ev.material_removed, ev.material_added = m.group(1).upper(), m.group(2).upper()
                ev.qty_per_unit = bom.get(ev.material_removed, (None, 1.0))[1] or 1.0
            else:
                qm = re.search(r"(?:needs?|perlu|use)\s+(\d+(?:\.\d+)?)\s*(?:x|pcs|units?)?\s*([A-Z0-9-]+)", t, re.I)
                if qm and qm.group(2).upper() in self.m.materials:
                    mat = qm.group(2).upper()
                    ev.material_removed, ev.material_added, ev.qty_per_unit = mat, mat, float(qm.group(1))
                elif mats:
                    in_bom = [x for x in mats if x in bom]
                    new = [x for x in mats if x not in bom]
                    if new and in_bom:
                        ev.material_removed, ev.material_added = in_bom[0], new[0]
                    elif new and bom:  # "switch to ENCL-M": find same family in BOM
                        fam = new[0].split("-")[0]
                        cand = [b for b in bom if b.split("-")[0] == fam]
                        ev.material_added = new[0]
                        if len(cand) == 1:
                            ev.material_removed = cand[0]
                        else:
                            ev.uncertain = True; ev.uncertainty_reasons.append("cannot tell which material is replaced")
                    ev.qty_per_unit = bom.get(ev.material_removed, (None, 1.0))[1] if ev.material_removed else 1.0
            ev.effective_day = days[0] if days else (self.relative_day(t, today) or None)
            if ev.effective_day is None:
                ev.uncertain = True; ev.uncertainty_reasons.append("no effective day stated")
            if not prod:
                ev.uncertain = True; ev.uncertainty_reasons.append("product not identified")
            ev.summary = f"ECN {ev.ecn_id or ''}: {prod} {ev.material_removed} -> {ev.material_added} x{ev.qty_per_unit} from day {ev.effective_day}"
            return [ev]

        # ---- supplier delay
        if sup and re.search(DELAY_WORDS, tl):
            ev = ExtractedEvent(event_type="supplier_delay", supplier=sup, uncertain=uncertain, uncertainty_reasons=list(reasons))
            if rng:
                ev.arrival_from_day, ev.arrival_to_day = rng
            elif days:
                if re.search(r"\b(from|after|since|mulai|dari)\s*(?:day|hari)", tl):
                    ev.arrival_from_day, ev.arrival_to_day = days[0], None
                else:
                    ev.arrival_from_day = ev.arrival_to_day = days[0]
            else:
                ev.arrival_from_day = today
                ev.uncertain = True; ev.uncertainty_reasons.append("arrival window not stated; assume all open shipments")
            # delay amount: prefer explicit "(5 working days)", "+4 days", "by 3 days", "N days"
            dm = (re.search(r"\(\s*(\d+(?:\.\d+)?)\s*(?:working\s*)?days?\s*\)", tl) or re.search(r"\+\s*(\d+(?:\.\d+)?)\s*(?:working\s*)?days?", tl)
                  or re.search(r"(?:by|about|around|roughly|~)\s*(\d+(?:\.\d+)?)\s*(?:working\s*)?(?:days?|hari)", tl)
                  or re.search(r"(?:pushed|delayed|slip\w*|lewat|tangguh)\D{0,20}?(\d+(?:\.\d+)?)\s*(?:working\s*)?(?:days?|hari)", tl)
                  or re.search(r"(\d+(?:\.\d+)?)\s*(?:working\s*)?(?:days?|hari)", re.sub(r"(day|hari)\s*\d+", "", tl)))
            if dm:
                ev.delay_days = float(dm.group(1))
            elif re.search(r"\b(a|one|1)\s*week\b|\bseminggu\b", tl):
                ev.delay_days = 5
            else:
                ev.uncertain = True; ev.uncertainty_reasons.append("delay length not stated")
            if mats:
                ev.material = mats[0]
            ev.summary = (f"{sup} shipments arriving day {ev.arrival_from_day}-{ev.arrival_to_day or 'end'} delayed "
                          + (f"{ev.delay_days:g} days" if ev.delay_days is not None else "by an unknown number of days"))
            return [ev]

        # ---- yield drop
        if re.search(r"\byield\b|\bscrap\b|\breject rate\b|\bdefect", tl):
            ev = ExtractedEvent(event_type="yield_drop", station=st, product=prod, uncertain=uncertain, uncertainty_reasons=list(reasons))
            ym = re.search(r"yield\D{0,30}?(\d+(?:\.\d+)?)\s*%", tl)
            sm = re.search(r"(?:scrap|reject|defect)\D{0,30}?(\d+(?:\.\d+)?)\s*%", tl)
            if ym:
                ev.scrap_fraction = round(1 - float(ym.group(1)) / 100, 4)
            elif sm:
                ev.scrap_fraction = float(sm.group(1)) / 100
            if rng:
                ev.start_day, ev.end_day = rng
            else:
                dd, _ = self.duration(t)
                ev.start_day = days[0] if days else today
                ev.end_day = ev.start_day + max(1, int(round(dd or 1))) - 1
                if dd is None and not days:
                    ev.uncertain = True; ev.uncertainty_reasons.append("duration not stated")
            if not st:
                ev.uncertain = True; ev.uncertainty_reasons.append("station not identified")
            ev.summary = f"Yield drop at {st}{' for ' + prod if prod else ' (all products)'}: scrap {ev.scrap_fraction} days {ev.start_day}-{ev.end_day}"
            return [ev]

        # ---- orders (book is updated automatically; we extract to cross-check)
        if order or re.search(r"\burgent\b|\brush\b|must ship|\bpesanan\b|\border\b", tl) and prod:
            q_from_to = re.search(r"from\s*(\d[\d,]*)\s*(?:pcs)?\s*(?:to|kepada|ke)\s*(\d[\d,]*)", tl)
            qty = re.search(r"(\d[\d,]*)\s*(?:pcs|pieces|units?|nos)?\s*(?:of\s*)?(?:" + "|".join(self.products) + r")\b", t, re.I) or re.search(r"(\d[\d,]*)\s*(?:pcs|pieces|units)", tl)
            if re.search(r"\bcancel|\bbatal", tl):
                et = "cancel_order"
            elif q_from_to or re.search(r"\b(reduce|increase|change|amend|revise|kurangkan|tambah|tukar|pindah|move)\b", tl):
                et = "change_order"
            elif re.search(r"\b(urgent|rush|priority high|must ship|asap|segera|line down)\b", tl):
                et = "rush_order"
            else:
                et = "new_order"
            ev = ExtractedEvent(event_type=et, order_id=order, product=prod, uncertain=uncertain, uncertainty_reasons=list(reasons))
            if q_from_to:
                ev.previous_quantity = float(q_from_to.group(1).replace(",", "")); ev.quantity = float(q_from_to.group(2).replace(",", ""))
            elif qty:
                ev.quantity = float(qty.group(1).replace(",", ""))
            if days:
                ev.due_day = days[-1] if et == "change_order" and len(days) > 1 else days[0]
            ev.summary = f"{et.replace('_', ' ')} {order or ''} {prod or ''} qty {ev.quantity} due {ev.due_day}"
            return [ev]

        # ---- breakdown / recovery
        if st and (re.search(BREAK_WORDS, tl) or re.search(RECOVER_WORDS, tl)):
            dd, mins = self.duration(t)
            rel = self.relative_day(t, today)
            recovered = re.search(RECOVER_WORDS, tl)
            if rel is not None and rel < today:
                # reported late: loss already happened
                ev = ExtractedEvent(event_type="past_breakdown", station=st, start_day=rel, end_day=rel, lost_minutes=mins,
                                    uncertain=uncertain, uncertainty_reasons=list(reasons))
                ev.summary = f"{st} lost ~{mins or '?'} min on day {rel} (reported late){'; already fixed' if recovered else ''}"
                if not recovered:
                    ev.uncertain = True; ev.uncertainty_reasons.append("no confirmation the station is fixed")
                return [ev]
            if recovered and not re.search(r"\b(down|weak|half|separuh|stopped)\b", tl):
                return [ExtractedEvent(event_type="machine_recovery", station=st, start_day=today, summary=f"{st} back to normal from day {today}")]
            frac = 0.5 if re.search(r"\bhalf capacity\b|\bhalf speed\b|\bseparuh\b|50\s*%|only half", tl) else None
            pm = re.search(r"(\d+(?:\.\d+)?)\s*%\s*(?:capacity|speed|kapasiti)", tl)
            if pm and frac is None:
                frac = 1 - float(pm.group(1)) / 100 if re.search(r"(only|at|running at|cuma|hanya)\s*\d", tl) else float(pm.group(1)) / 100
            if frac is None:
                frac = 1.0 if re.search(r"\b(down|stopped|stop|broke|broken|offline|rosak|berhenti|line stop)\b", tl) else 0.5
                if not re.search(r"\b(down|stopped|stop|broke|broken|offline|rosak|berhenti)\b", tl):
                    uncertain = True; reasons.append("severity unclear, assumed 50% loss")
            start = rel if rel is not None else today
            now_words = re.search(r"\b(today|hari ini|this morning|now|sekarang|overnight|pagi ini)\b", tl)
            tmr = re.search(r"\b(tomorrow|esok)\b", tl)
            if now_words:
                start = today
                if tmr and not re.search(r"back (up |online )?tomorrow|ok tomorrow|esok (ok|baik)", tl):
                    dd = 1.5 if re.search(r"half|separuh|setengah", tl) else 2  # down today and (part of) tomorrow
            if re.search(r"back (up |online )?tomorrow|ok tomorrow|esok (ok|baik)|until tomorrow", tl):
                dd = 1
            if rng:
                start, end = rng
                dd = end - start + 1
            if dd is None and mins:
                dd = 1
                frac = min(1.0, mins / self.m.stations[st]["cap"])
            if dd is None:
                dd = 1
                uncertain = True; reasons.append("repair time not stated, assumed 1 day")
            ev = ExtractedEvent(event_type="machine_breakdown", station=st, capacity_loss_fraction=round(frac, 3), start_day=start,
                                duration_days=dd, end_day=start + max(1, int(-(-dd // 1))) - 1, lost_minutes=mins,
                                uncertain=uncertain, uncertainty_reasons=list(reasons))
            ev.summary = f"{st} {'DOWN' if frac >= 1 else f'at {int((1 - frac) * 100)}% capacity'} for ~{dd} day(s) from day {start}"
            return [ev]

        return [ExtractedEvent(event_type="other", uncertain=True, uncertainty_reasons=["message not recognised by rules"], summary=t[:120])]
