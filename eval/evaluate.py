"""Full evaluation: baseline client vs Kenari planner on each scenario. Writes eval/results.json and prints a table.
Usage: python eval/evaluate.py [--sim http://127.0.0.1:8091] [scenarios...]   (simulator with ALLOW_RESET=1)"""
import json, statistics, subprocess, sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.service import PlanningService  # noqa
from app.sim_client import SimClient  # noqa

args = sys.argv[1:]
from app.config import settings  # noqa
SIM = settings.SIM_URL
if "--sim" in args:
    SIM = args[args.index("--sim") + 1]; args = [a for a in args if a not in ("--sim", SIM)]
scens = args or ["practice1.json", "practice2.json", "custom3.json"]
out = []
for sc in scens:
    sim = SimClient(SIM)
    sim.reset(sc)
    t = time.time()
    subprocess.run([sys.executable, str(ROOT / "simulator" / "baseline_client.py"), SIM], capture_output=True, timeout=600)
    base = sim.report()
    svc = PlanningService(sim=SimClient(SIM)); svc.autopilot = True; svc.init(); svc.sim.reset(sc); svc.on_reset(sc)
    times, mism, verr, appr = [], 0, 0, 0
    while True:
        v = svc.sync_and_replan(reason="daily")
        if v is None:
            break
        times.append(v["timings"]["total_ms"]); mism += bool(v["dry_run"] and v["dry_run"]["mismatches"]); verr += len(v["errors"]); appr += len(v["plan"]["approvals"])
        svc.commit(force=True)
    ours = svc.sim.report()
    msgs = list(svc.messages.values())
    res = dict(scenario=sc, baseline=base, ours=ours, replan_ms=dict(mean=round(statistics.mean(times)), p95=round(sorted(times)[int(.95 * (len(times) - 1))]), max=round(max(times))),
               dry_run_mismatch_days=mism, validation_errors=verr, approvals_raised=appr,
               messages=dict(total=len(msgs), needs_review=sum(m["status"] == "needs_review" for m in msgs), injection_flagged=sum(bool(m["injection"]) for m in msgs),
                             unknown_reference_drops=sum(len(m["problems"]) for m in msgs if any("unknown" in p for p in m["problems"])), source=sorted({m["source"] for m in msgs})),
               llm=svc.llm.status())
    out.append(res)
    b, o = base, ours
    print(f"{sc:16} baseline {b['total_cost']:>9,.0f}  ours {o['total_cost']:>9,.0f}  ({100 * (o['total_cost'] / b['total_cost'] - 1):+.0f}%) | on-time {b['kpi']['on_time_pct']}% -> {o['kpi']['on_time_pct']}% "
          f"| shortage events {b['kpi']['shortage_events']} -> {o['kpi']['shortage_events']} | replan mean {res['replan_ms']['mean']} ms p95 {res['replan_ms']['p95']} ms", flush=True)
    print("   ours cost:", o["cost"], "| baseline:", b["cost"], flush=True)
    L = res["llm"]
    print(f"   messages: {res['messages']['total']} (sources {res['messages']['source']}, review {res['messages']['needs_review']}) | LLM {L['provider']}/{L['model']}: "
          f"{L['calls']} calls, {L['cache_hits']} cache hits, {L['input_tokens']:,} in / {L['output_tokens']:,} out tokens", flush=True)
(ROOT / "eval" / "results.json").write_text(json.dumps(out, indent=1))
