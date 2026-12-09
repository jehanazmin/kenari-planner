# Live demo script (≈ 10–12 minutes)

Rehearsed end to end in headless Chrome on 9 Dec 2026 (scenario custom3, rule parser). Every step below worked; the "Expect" lines are
what the rehearsal showed. Screenshots of each step: `docs/screenshots/demo/`.

## Before you start (5 minutes before)
1. Terminal 1, `simulator/`: `ALLOW_RESET=1 python app/server.py` (Windows PowerShell: `$env:ALLOW_RESET=1; python app/server.py`). On the test day use the setting you are given.
2. Delete `data/state.json` (old knowledge base). Keep `data/users.json`.
3. Terminal 2, `backend/`: `uvicorn app.main:app --port 8000`
4. Open **http://127.0.0.1:8000/api/health** and check that it shows `"sim_stream":"connected"` and `"llm":true`.
5. Open **http://127.0.0.1:8000** (use 127.0.0.1, not localhost). Have a second browser tab ready for the README / docs.

## Script
| # | Do | Say / point at | Expect (from rehearsal) |
|---|---|---|---|
| 1 | Sign in as **planner** | Roles: viewer / planner / admin; passwords from `.env`, hashed, JWT session | Overview opens |
| 2 | **Overview** | 6 KPI tiles; machine status; *Orders at risk*; *Material alerts*; **Needs your attention**; *Plan briefing* (AI-written, numbers checked) | Day 1 already shows shortages and approval items |
| 3 | **Materials** → click a red row | Projected stock chart (confirmed vs forecast vs safety stock), open POs with **promised vs real arrival**, supplier comparison local / overseas / expedite | Detail panel on the right |
| 4 | **Production** → filter **Late** → click the order | Route strip = progress per station, violet outline = runs today; *Why* = limiting station / material; station schedule with setups | Order detail with station bars |
| 5 | **Explanations & approvals** → **Reject** an expedite | Costly decisions need a human; rejecting re-optimises with that constraint | Rehearsal: rejecting "Expedite 1500 DISPLAY (RM 5,625)" created a new plan version within ~1 s |
| 6 | **Plan comparison** | Before/after of that rejection: KPIs, orders, runs, purchases; version history with timings | Version list shows "rejected EXP-DISPLAY" |
| 7 | **Commit plan** (confirm dialog → recommendations of remaining items approved and logged) | Plan validated + simulator dry run before commit | Day 1 → Day 2, cost so far updates |
| 8 | **Settings → Autopilot**: 2 days | Unattended mode; everything logged | Day 2 → Day 4, new inbox messages appear |
| 9 | **Events & inbox** → click a message | Original text, extracted fields, **source badge** (AI + rules agree / rule parser), confidence, uncertainty reasons, linked planning facts | Malay message "Tester FCT rosak pagi ini…" → S5 breakdown, applied |
| 10 | **Live re-optimisation**: *Simulate an event* → **Rush order** → Send | Event arrives over the simulator's live stream → message read → re-plan | Toast "New plan…"; then go to step 11 |
| 11 | **Plan comparison** (opens on the latest diff) | Trigger, **event → plan time vs 5 s target**, new order inserted, other orders pushed, purchases changed | Rehearsal: **321 ms** event → plan; RUSH901 finishes day 14 (due 15); 5 orders shift by 1 day, 2 become *At risk*; purchases +RM 4,764; no order late |
| 12 | **Prompt-injection test** → Send → Events | Instruction-like text detected, message treated as data, facts **not applied**, shown under *Needs your attention* | Rehearsal: "Needs review · ⚠ instructions ignored", no planning fact applied |
| 13 | **Machines** | Status, return-to-service day, capacity used/free today and next days, overtime, message facts behind each loss with planning buffer | |
| 14 | Optional: **Breakdown (Malay mix)** | Shows extraction of Malay. Note: if the station has spare capacity later, only today's runs move and **no order changes** - explain that this is the correct result | Rehearsal: all S5 runs today removed, no order finish date changed |
| 15 | Close with docs | `docs/EVALUATION.md` table (−24 / −49 / −52 % vs baseline, 100 % practice-message extraction with gpt-6-luna, re-plan p95 ≤ 3.4 s incl. LLM calls), `docs/AI_VS_CODE.md`, `docs/COST.md` (≈ US$0.03 per scenario) | |

## If the examiners use the auto clock
Admin → Settings → **Auto · 20 s/day** (or their setting). The backend commits the latest valid plan ~8 s before each day ends.
Rehearsal: 5 automatic days, every plan committed with 5–7 s to spare, no idle days; pending items were auto-approved and logged
("auto-deadline committed plan v15 … (1 item(s) auto-approved)"). Switch back to **Manual** afterwards.

## If something goes wrong
| Symptom | Fix |
|---|---|
| "Offline" dot in the top bar / no live updates | Check the simulator terminal is running; the backend reconnects by itself within 15 s and also polls every second |
| Banner "Backend: simulator …" | Simulator not reachable → check `SIM_URL=http://127.0.0.1:8090` in `.env` |
| Re-plans take ~2–4 s | `localhost` used somewhere → use 127.0.0.1 (Windows IPv6 delay) |
| Sign-in fails | Delete `data/users.json`, restart the backend (accounts re-created from `.env`) |
| AI badge missing (only "Rule parser") | No/invalid key or OpenAI down → system keeps working on the rule parser; say so, it is the designed fallback |
| Commit button says "Review N & commit" | Approvals pending - decide them or confirm the dialog to accept the optimiser's recommendations |
