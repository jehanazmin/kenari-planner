# Design document – Kenari Planner

## 1. Users and their jobs
| User | Role in the app | What they need |
|---|---|---|
| Production planner (main user) | `planner` | Every morning and after every disruption: see what changed, check the re-optimised plan, approve costly/uncertain decisions, commit. |
| Purchasing officer | `planner` / `viewer` | Material shortages, what to buy from whom, real PO arrival dates after supplier delays. |
| Production / maintenance supervisor | `viewer` | Station status, tomorrow's runs per station, overtime. |
| Planning manager / admin | `admin` | Approval thresholds, simulator/practice controls, AI service status, audit trail. |

## 2. Daily workflow
1. **Day starts** (simulator `day_started` event) → backend reads `/briefing`.
2. **New inbox messages** → injection guard → rule parser (+ LLM if configured) → validated structured events → **facts** in the knowledge base (they persist; the simulator clears the inbox daily).
3. **Planner engine** (pure code) projects the factory day by day to the end of the scenario with the simulator's own rules, decides purchases (MRP), values expedites by projection, searches overtime, and produces today's runs.
4. **Validation**: rule checks, then `POST /plan?dry_run=1`; the dry-run result is compared with our projection of today (mismatches reveal unknown losses or wrong facts).
5. **Dashboard** shows the plan, the before/after diff and the **approval items** (large expedite, large overtime, large purchase, uncertain/suspicious message, rush order that will be late, unavoidable shortage).
6. Planner approves/rejects (rejections re-plan with the constraint, e.g. "no expedite for X") and **commits**.
7. **Mid-day event** (`event_injected`, or a new message on the next briefing) → the same pipeline runs again within ~0.2–1.5 s, a new plan version is stored and the dashboard shows before vs after.

Unattended operation: in auto-clock mode the backend commits the latest valid plan `AUTO_COMMIT_SECONDS_LEFT` seconds before the day ends (pending items take the optimiser's recommendation and are logged as auto-approved; facts that need review stay unapplied). `AUTOPILOT=1` is for evaluation runs.

## 3. Architecture
```mermaid
flowchart LR
  subgraph SIM[Factory simulator :8090]
    API[/master /briefing /plan /report/]
    SSE[(events/stream)]
  end
  subgraph BE[Kenari backend - FastAPI :8000]
    L[SSE listener + poll fallback] --> Q[event queue<br/>250 ms coalescing worker]
    Q --> SVC[PlanningService<br/>lock, versions, approvals, audit log, state.json]
    SVC --> MP[Message pipeline<br/>guard - rules - LLM - validate - merge]
    MP --> KB[(Knowledge base<br/>facts with source/confidence/status)]
    SVC --> PL[Planner - deterministic<br/>projection, MRP, expedite valuation,<br/>overtime search, explanations]
    KB --> PL
    PL --> VAL[Validator + simulator dry run]
    VAL --> SVC
    AUTH[Auth: PBKDF2 + JWT + roles]
    LLM[LLM harness<br/>Anthropic / OpenAI-compatible<br/>schema, retries, cache, traces] -.optional.-> MP
    LLM -.optional, numbers checked.-> SUM[Plan briefing text]
  end
  API <--> SVC
  SSE --> L
  UI[Dashboard SPA<br/>8 screens] <-- REST + SSE --> BE
  HIST[(history/ CSV)] --> PL
```

## 4. Planning method (code, not AI)
* **Projection engine** (`engine.py`) – replicates the simulator exactly: station order, same-day WIP flow, setup on product change, capacity incl. overtime and known losses, material checked at the consuming station with the BOM valid on that day (ECNs), scrap with rounding, 115 % start limit. Day 0 of the projection *is* the plan; the dry run confirms it (only 1 mismatch day per scenario, caused by unannounced events).
* **Sequencing** – per station, an apparent-tardiness-cost priority: `penalty / remaining work × exp(−slack / 2 days)`, rush ×1.5; orders of the same product with similar priority are grouped to save setups. Start quantities are scrap-aware so orders finish without a costly extra run.
* **Material planning** (`mrp.py`) – time-phased balance per material: stock + expected arrivals (promised date + announced delays from messages) − quality holds − projected consumption − forecast demand from `history/orders_history.csv`. Purchases: cheapest supplier that still arrives in time *including historical lateness* (80th percentile from `supplier_history.csv`), MOQ / multiples, defer if it can still be ordered tomorrow, cover 5 days + 3 days safety stock.
* **Expedite valuation** – an expedite is only a candidate for the *bridge* quantity until a normal delivery could arrive; it is kept only if the projection (known orders **plus** forecast orders from history) shows the late penalty avoided exceeds the premium. Hindsight test: no expedites = RM 46.2k / 52.3k, expedite everything = RM 84.5k / 71.4k, our valuation = RM 45.9k / 32.2k (practice1 / practice2).
* **Overtime** – coordinate search over 0/60/120 min on capacity-bound stations, accepted only if projected penalties fall by more than the overtime cost.
* **Risk-aware realism** – the final projection only lets a material become available when it can still be bought (`today + 1 + fastest lead`), and open POs are shifted by the supplier's mean historical lateness; vague repair estimates ("about 2 days", "maybe") get +0.5 day buffer.
* **Score awareness** – the simulator's score counts late penalties, overtime, expedite premium, holding (0.05 %/day), waste and obsolete stock, but not purchase price. The optimiser therefore weighs penalties heavily, but still prefers the cheaper supplier when it is reliably in time (real business cost).

## 5. Human approval
| Trigger | Default threshold (Settings) | Reject effect |
|---|---|---|
| Expedite premium | > RM 1,500 | re-plan without expediting that material |
| Overtime cost per day | > RM 1,080 | re-plan without overtime |
| Single purchase value | > RM 40,000 | defer that purchase today |
| Message needs review (injection suspected, missing key field) | always | fact stays unapplied unless approved |
| Rush order projected late | always | acknowledge (customer communication) |
| Shortage no purchase can prevent | always | acknowledge |

## 6. Planner visibility (why each element exists)
* **Overview** – six KPI tiles (cost so far, on-time, projected penalty, late/at-risk orders, shortages, impaired stations) answer "is today OK?" in five seconds; *Needs your attention* puts approvals and critical alerts first; *Plan briefing* gives the narrative.
* **Production** – job queue sorted by risk then due date; the route strip shows progress per station and which stations run the order today (violet outline); *Why* explains lateness (capacity at a station, breakdown days, a missing material). Station schedule for the plan day and the tentative next day, with setups and utilisation.
* **Materials** – purchases recommended today with reason and the orders they serve; table with stock, 7-day need, forecast, open POs with **promised vs real arrival** (struck-through promised date), shortage day; detail panel with projected stock chart (confirmed vs incl. forecast vs safety stock) and supplier comparison (local / overseas / expedite cost and arrival).
* **Machines** – up/degraded/down, return-to-service day, minutes used/free today, next five days of capacity, overtime, and the message facts behind each loss (with AI/rule source and planning buffer).
* **Events & inbox** – each message with extracted fields, source (rule parser / AI / both agree), confidence, uncertainty reasons, disagreements, linked facts and Apply/Ignore buttons; order-book change log; practice event injector (incl. a prompt-injection test).
* **Plan comparison** – any two versions: trigger, new messages, re-plan time vs target, KPI deltas, orders whose projected finish/risk changed, run/overtime/purchase changes, version history.
* **Explanations & approvals** – grouped explanations, approval queue, decisions taken, validation and dry-run status, timing breakdown.
* **Settings** – thresholds, AI service status and token usage, simulator controls, autopilot.

Design system: light lavender-white background, white cards with soft borders, charcoal text, violet only for primary actions/selection, green/amber/red strictly for status; AI-extracted information is shown with a dashed violet "AI" badge, confirmed data in green.
