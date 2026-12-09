"""FastAPI backend: REST API + server-sent events for the planner dashboard, simulator event listener,
event coalescing worker and auto-clock committer.  Run:  uvicorn app.main:app --port 8000  (from backend/)."""
import asyncio
import json
import queue
import re
import threading
import time
from typing import Literal, Optional

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import auth
from .config import ROOT, settings
from .history import supplier_stats
from .messages.llm import LLMUnavailable
from .service import PlanningService, diff_plans

app = FastAPI(title="Kenari Planner", docs_url="/api/docs", openapi_url="/api/openapi.json")
svc = PlanningService()
events_q: "queue.Queue" = queue.Queue()
status = dict(sim_stream="connecting", worker="idle", last_error=None, last_event=None, autopilot_running=False)
summaries = {}


# ---------------------------------------------------------------------- security headers
@app.middleware("http")
async def headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'"
    return resp


# ---------------------------------------------------------------------- background threads
def sim_listener():
    """Subscribe to the simulator's SSE stream; reconnect with backoff."""
    backoff = 1
    while True:
        try:
            with httpx.stream("GET", settings.SIM_URL + "/events/stream", timeout=httpx.Timeout(10, read=40)) as r:
                status["sim_stream"] = "connected"; backoff = 1
                ev = None
                for line in r.iter_lines():
                    if line.startswith("event:"):
                        ev = line[6:].strip()
                    elif line.startswith("data:") and ev:
                        try:
                            data = json.loads(line[5:].strip() or "{}")
                        except ValueError:
                            data = {}
                        if ev in ("day_started", "event_injected", "reset", "plan_missed"):
                            events_q.put(dict(event=ev, data=data, received_at=time.time()))
                        svc.publish("sim_" + ev, data)
                        ev = None
        except Exception as e:
            status["sim_stream"] = f"disconnected ({type(e).__name__})"
        time.sleep(backoff); backoff = min(backoff * 2, 15)


def worker():
    """Coalesce bursts of events (250 ms window) into one re-plan; nothing is lost because each re-plan re-reads the full briefing."""
    while True:
        first = events_q.get()
        time.sleep(0.25)
        batch = [first]
        while True:
            try:
                batch.append(events_q.get_nowait())
            except queue.Empty:
                break
        status["worker"] = "re-planning"; status["last_event"] = batch[-1]["event"]
        try:
            if any(b["event"] == "reset" for b in batch):
                svc.on_reset(next((b["data"].get("scenario") for b in batch if b["event"] == "reset"), None))
            reason = ", ".join(sorted({b["event"] for b in batch}))
            for b in batch:
                if b["event"] == "event_injected":
                    svc.log("event", f"Event injected: {b['data'].get('type')} ({b['data'].get('id')})")
                elif b["event"] == "plan_missed":
                    svc.log("alert", f"Day {b['data'].get('day')}: no plan reached the simulator - factory ran idle")
            svc.sync_and_replan(reason=reason, trigger=dict(events=[b["event"] for b in batch], received_at=first["received_at"]))
            status["last_error"] = None
        except Exception as e:
            status["last_error"] = f"{type(e).__name__}: {e}"
            svc.publish("error", dict(error=status["last_error"]))
        status["worker"] = "idle"


def clock_watch():
    """Poll fallback (if SSE drops) and auto-commit before the end of an auto-clock day."""
    while True:
        time.sleep(1.0)
        try:
            c = svc.sim.clock()
            if svc.day is not None and c["day"] != svc.day and events_q.empty() and status["worker"] == "idle" and not c["finished"]:
                events_q.put(dict(event="poll_day_change", data=c, received_at=time.time()))
            if c["mode"] == "auto" and not c["paused"] and not c["plan_submitted_today"] and c["seconds_left_in_day"] is not None \
                    and c["seconds_left_in_day"] <= settings.AUTO_COMMIT_SECONDS_LEFT:
                v = svc.latest()
                if v and v["day"] == c["day"] and not v["committed"] and not v["errors"]:
                    svc.commit(user="auto-deadline", force=True)
        except Exception:
            pass


@app.on_event("startup")
def startup():
    def boot():
        for _ in range(60):
            try:
                svc.init()
                if svc.restore():
                    svc.log("restore", "State restored after restart")
                svc.sync_and_replan(reason="startup")
                break
            except Exception as e:
                status["last_error"] = f"startup: {e}"
                time.sleep(2)
    threading.Thread(target=boot, daemon=True).start()
    for fn in (sim_listener, worker, clock_watch):
        threading.Thread(target=fn, daemon=True).start()


# ---------------------------------------------------------------------- auth
class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9_.-]+$")
    password: str = Field(min_length=1, max_length=200)


@app.post("/api/auth/login")
def do_login(body: LoginBody):
    return auth.login(body.username, body.password)


@app.get("/api/me")
def me(user=Depends(auth.current_user)):
    return user


# ---------------------------------------------------------------------- read
def version_summary(v):
    return dict(version=v["version"], day=v["day"], created=v["created"], reason=v["reason"], committed=v["committed"],
                kpis=v["plan"]["kpis"], timings=v["timings"], approvals=len(v["plan"].get("approvals", [])), new_messages=v["new_messages"])


@app.get("/api/state")
def state(user=Depends(auth.require("viewer"))):
    with svc.lock:
        v = svc.latest()
        try:
            clock = svc.sim.clock(); report = svc.sim.report()
        except Exception as e:
            clock, report = None, None
            status["last_error"] = f"simulator: {e}"
        msgs = sorted(svc.messages.values(), key=lambda m: (m["day"], m["msg_id"] or ""), reverse=True)
        return dict(user=user, day=svc.day, clock=clock, report=report, status=status, autopilot=svc.autopilot,
                    version=v, versions=[version_summary(x) for x in svc.versions[-60:]],
                    pending=svc.pending_approvals(), decisions=svc.decisions, messages=msgs[:200], facts=svc.kb.facts[-300:],
                    changes=list(reversed(svc.changes[-150:])), commits=[dict(version=c["version"], day=c["day"], user=c["user"],
                    cost_so_far=(c["result"] or {}).get("cost_so_far")) for c in svc.commits[-30:]],
                    llm=svc.llm.status(), suppliers=supplier_stats(svc.hist["supplier_lateness"]),
                    settings=dict(replan_target_s=settings.REPLAN_TARGET_S, approval_expedite_rm=settings.APPROVAL_EXPEDITE_RM,
                                  approval_overtime_rm=settings.APPROVAL_OVERTIME_RM, approval_purchase_rm=settings.APPROVAL_PURCHASE_RM,
                                  auto_commit_seconds_left=settings.AUTO_COMMIT_SECONDS_LEFT, horizon_days=settings.HORIZON_DAYS,
                                  sim_url=settings.SIM_URL, llm_provider=settings.LLM_PROVIDER))


@app.get("/api/version/{n}")
def get_version(n: int, user=Depends(auth.require("viewer"))):
    v = next((x for x in svc.versions if x["version"] == n), None)
    if not v:
        raise HTTPException(404, "no such version")
    return v


@app.get("/api/diff")
def get_diff(a: int, b: int, user=Depends(auth.require("viewer"))):
    va = next((x for x in svc.versions if x["version"] == a), None)
    vb = next((x for x in svc.versions if x["version"] == b), None)
    if not va or not vb:
        raise HTTPException(404, "no such version")
    return diff_plans(va, vb)


@app.get("/api/summary")
def summary(user=Depends(auth.require("viewer"))):
    """Plain-language briefing. LLM-polished when available; every number must come from the deterministic plan."""
    v = svc.latest()
    if not v:
        raise HTTPException(404, "no plan yet")
    if v["version"] in summaries:
        return summaries[v["version"]]
    p = v["plan"]; k = p["kpis"]
    late = [o for o in p["orders"] if o["risk"] == "late"]
    det = (f"Day {p['day']} plan: {len(p['payload']['runs'])} runs, overtime "
           f"{', '.join(f'{s} {m} min' for s, m in p['payload']['overtime'].items()) or 'none'}, {len(p['purchases'])} purchase(s) "
           f"(expedite premium RM {k['expedite_premium']:,.0f}). {len(late)} order(s) projected late, projected penalty RM {k['projected_penalty']:,.0f}. "
           + " ".join(e["text"] for e in p["explanations"][:4]))
    out = dict(version=v["version"], text=det, source="deterministic", checked=True)
    if settings.LLM_EXPLAIN and svc.llm.enabled:
        facts = "\n".join("- " + e["text"] for e in p["explanations"][:25])
        try:
            txt = svc.llm.text("You write short, plain-English briefings for a factory production planner. Use ONLY the facts given. "
                               "Do not add numbers that are not in the facts. 5 sentences max, most urgent first, then what needs approval.",
                               f"KPIs: {json.dumps(k)}\nApprovals needed: {[a['text'] for a in p['approvals']]}\nFacts:\n{facts}")
            source_nums = set(re.findall(r"\d+(?:[.,]\d+)?", json.dumps(k) + facts + json.dumps([a['text'] for a in p['approvals']])))
            bad = [n for n in re.findall(r"\d+(?:[.,]\d+)?", txt) if n not in source_nums and n.replace(",", "") not in source_nums]
            if bad:
                out["rejected_llm"] = dict(reason=f"unsupported numbers {bad[:5]}", text=txt)
            else:
                out = dict(version=v["version"], text=txt, source="llm", checked=True)
        except LLMUnavailable as e:
            out["llm_error"] = str(e)
    summaries[v["version"]] = out
    return out


# ---------------------------------------------------------------------- actions
@app.post("/api/replan")
def replan(user=Depends(auth.require("planner"))):
    t = time.time()
    v = svc.sync_and_replan(reason=f"manual ({user['username']})", trigger=dict(events=["manual"], received_at=t))
    return version_summary(v) if v else dict(finished=True)


class Decision(BaseModel):
    decision: Literal["approved", "rejected"]


@app.post("/api/approvals/{item_id}")
def decide(item_id: str, body: Decision, user=Depends(auth.require("planner"))):
    try:
        v = svc.decide(item_id, body.decision, user=user["username"])
    except KeyError:
        raise HTTPException(404, "no such approval item")
    return dict(ok=True, version=v["version"] if v else None)


class CommitBody(BaseModel):
    force: bool = False


@app.post("/api/commit")
def commit(body: CommitBody, user=Depends(auth.require("planner"))):
    try:
        res = svc.commit(user=user["username"], force=body.force and auth.ROLES[user["role"]] >= 2)
    except PermissionError as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return dict(ok=True, result={k: res.get(k) for k in ("day", "cost_so_far", "accepted", "runs_when")}, warnings=res.get("warnings"))


class AutopilotBody(BaseModel):
    days: int = Field(1, ge=1, le=30)


@app.post("/api/autopilot")
def autopilot(body: AutopilotBody, user=Depends(auth.require("planner"))):
    """Run N days unattended (manual clock): commit the current plan, wait for the re-plan of the next day, repeat."""
    if status["autopilot_running"]:
        raise HTTPException(409, "autopilot already running")

    def run():
        status["autopilot_running"] = True
        try:
            for _ in range(body.days):
                v = svc.latest()
                if not v or v["committed"]:
                    v = svc.sync_and_replan(reason="autopilot")
                    if not v:
                        break
                day = v["day"]
                svc.commit(user=f"autopilot ({user['username']})", force=True)
                t0 = time.time()
                while time.time() - t0 < 5 and not (svc.latest() and svc.latest()["day"] > day):
                    time.sleep(0.1)
                if not (svc.latest() and svc.latest()["day"] > day):
                    if not svc.sync_and_replan(reason="autopilot"):
                        break
        except Exception as e:
            status["last_error"] = f"autopilot: {e}"
        status["autopilot_running"] = False
        svc.publish("autopilot_done")
    threading.Thread(target=run, daemon=True).start()
    return dict(ok=True, days=body.days)


# ---------------------------------------------------------------------- practice controls (the simulator refuses them when ALLOW_RESET=0)
class Inject(BaseModel):
    type: Literal["new_order", "change_order", "breakdown", "supplier_delay", "bom_change", "yield_drop", "quality_hold"]
    model_config = {"extra": "allow"}


@app.post("/api/sim/inject")
def inject(body: Inject, user=Depends(auth.require("planner"))):
    e = body.model_dump()
    if "message" in e and e["message"]:
        txt = str(e["message"].get("text", ""))[:1000]
        e["message"] = dict(text=txt, **{"from": str(e["message"].get("from", "Planner test"))[:60], "channel": str(e["message"].get("channel", "Email"))[:30]})
    try:
        return svc.sim.inject(e)
    except Exception as ex:
        raise HTTPException(400, str(ex))


class ResetBody(BaseModel):
    scenario: str = Field(pattern=r"^[A-Za-z0-9_.-]+\.json$")


@app.post("/api/sim/reset")
def reset(body: ResetBody, user=Depends(auth.require("admin"))):
    r = svc.sim.reset(body.scenario)
    return r


class ClockBody(BaseModel):
    mode: Optional[Literal["manual", "auto"]] = None
    day_seconds: Optional[float] = Field(None, ge=2, le=86400)
    paused: Optional[bool] = None


@app.post("/api/sim/clock")
def clock(body: ClockBody, user=Depends(auth.require("admin"))):
    return svc.sim.set_clock({k: v for k, v in body.model_dump().items() if v is not None})


@app.post("/api/sim/skip")
def skip(user=Depends(auth.require("admin"))):
    return svc.sim.skip()


class SettingsBody(BaseModel):
    approval_expedite_rm: Optional[float] = Field(None, ge=0, le=1e6)
    approval_overtime_rm: Optional[float] = Field(None, ge=0, le=1e5)
    approval_purchase_rm: Optional[float] = Field(None, ge=0, le=1e7)
    auto_commit_seconds_left: Optional[float] = Field(None, ge=1, le=3600)
    autopilot: Optional[bool] = None


@app.post("/api/settings")
def update_settings(body: SettingsBody, user=Depends(auth.require("admin"))):
    d = body.model_dump()
    for k in ("approval_expedite_rm", "approval_overtime_rm", "approval_purchase_rm", "auto_commit_seconds_left"):
        if d[k] is not None:
            setattr(settings, k.upper(), d[k])
    if d["autopilot"] is not None:
        svc.autopilot = d["autopilot"]
    svc.log("settings", f"{user['username']} changed settings: {({k: v for k, v in d.items() if v is not None})}")
    return dict(ok=True)


@app.get("/api/llm/traces")
def traces(user=Depends(auth.require("admin"))):
    from .messages.llm import TRACE_FILE
    if not TRACE_FILE.exists():
        return []
    return [json.loads(l) for l in TRACE_FILE.read_text().splitlines()[-200:]]


# ---------------------------------------------------------------------- live updates for the browser
@app.get("/api/stream")
async def stream(request: Request, user=Depends(auth.require("viewer"))):
    q: "queue.Queue" = queue.Queue(maxsize=200)
    svc.listeners.append(q)

    async def gen():
        try:
            yield "event: hello\ndata: {}\n\n"
            while not await request.is_disconnected():
                try:
                    m = q.get_nowait()
                    yield f"event: {m['kind']}\ndata: {json.dumps(m['data'], default=str)}\n\n"
                except queue.Empty:
                    await asyncio.sleep(0.3)
                    yield ": keepalive\n\n"
        finally:
            svc.listeners.remove(q)
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/health")
def health():
    return dict(ok=True, sim_stream=status["sim_stream"], worker=status["worker"], day=svc.day, llm=svc.llm.enabled)


FRONT = ROOT / "frontend"
app.mount("/static", StaticFiles(directory=str(FRONT)), name="static")


@app.get("/")
def index():
    return FileResponse(str(FRONT / "index.html"))


@app.exception_handler(Exception)
async def errors(request: Request, exc: Exception):
    return JSONResponse(status_code=500, content=dict(error="internal error", detail=type(exc).__name__))
