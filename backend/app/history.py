"""Loads the simulator's history/ CSV files (orders, supplier lead times, maintenance)."""
import csv
from pathlib import Path

from .config import ROOT

HIST = ROOT / "simulator" / "history"


def _read(name):
    p = Path(HIST) / name
    return list(csv.DictReader(open(p))) if p.exists() else []


def load():
    orders = _read("orders_history.csv")
    sup = {}
    for r in _read("supplier_history.csv"):
        sup.setdefault(r["supplier"], []).append(int(r["actual_lead_days"]) - int(r["promised_lead_days"]))
    maint = _read("maintenance_history.csv")
    return dict(orders=orders, supplier_lateness=sup, maintenance=maint)


def supplier_stats(sup):
    out = {}
    for s, v in sup.items():
        v2 = sorted(v)
        out[s] = dict(shipments=len(v), on_time_pct=round(100 * sum(1 for x in v if x <= 0) / len(v), 1), mean_late_days=round(sum(v) / len(v), 2),
                      p80_late_days=v2[int(0.8 * (len(v2) - 1))], max_late_days=max(v))
    return out
