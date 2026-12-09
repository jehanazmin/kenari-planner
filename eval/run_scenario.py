"""Run a full scenario end to end with the real planning service (autopilot: every plan auto-approved and committed).
Usage (simulator running with ALLOW_RESET=1):
    python eval/run_scenario.py practice1.json [practice2.json ...] [--out eval/results.json]
"""
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.service import PlanningService  # noqa: E402


def run(scenario, quiet=False):
    svc = PlanningService()
    svc.autopilot = True
    svc.init()
    svc.sim.reset(scenario)
    svc.on_reset(scenario)
    t_plan, dry_mismatch_days, val_err = [], 0, 0
    while True:
        v = svc.sync_and_replan(reason="daily")
        if v is None:
            break
        t_plan.append(v["timings"]["total_ms"])
        if v["dry_run"] and v["dry_run"]["mismatches"]:
            dry_mismatch_days += 1
        val_err += len(v["errors"])
        svc.commit(force=True)
        if not quiet:
            k = v["plan"]["kpis"]
            print(f"day {v['day']:>2}: proj.pen {k['projected_penalty']:>8.0f} OT {v['plan']['payload']['overtime']} buys {len(v['plan']['purchases'])} "
                  f"{v['timings']['total_ms']:.0f}ms dry-ok={v['dry_run'] and v['dry_run']['ok']}")
    rep = svc.sim.report()
    return dict(scenario=scenario, report=rep, replan_ms=dict(mean=round(statistics.mean(t_plan), 1), p95=round(sorted(t_plan)[int(0.95 * (len(t_plan) - 1))], 1),
                max=round(max(t_plan), 1)), dry_run_mismatch_days=dry_mismatch_days, validation_errors=val_err,
                messages=list(svc.messages.values()), facts=svc.kb.facts, llm=svc.llm.status())


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    out = None
    if "--out" in sys.argv:
        out = sys.argv[sys.argv.index("--out") + 1]; args.remove(out)
    res = []
    for sc in args or ["practice1.json", "practice2.json"]:
        r = run(sc, quiet="--quiet" in sys.argv)
        print(json.dumps(dict(scenario=sc, total_cost=r["report"]["total_cost"], cost=r["report"]["cost"], kpi=r["report"]["kpi"], replan_ms=r["replan_ms"],
                              dry_run_mismatch_days=r["dry_run_mismatch_days"]), indent=1))
        res.append(r)
    if out:
        Path(out).write_text(json.dumps(res, default=str, indent=1))
