# Kenari Planner – Capstone 3

AI-assisted material supply and production planning for Kenari Electronics Sdn Bhd (fictional). It reads the simulator's briefing and
inbox every day (and whenever an event arrives), turns English/Malay messages into structured facts, re-optimises production across
the six stations plus purchasing, explains every decision and asks a human to approve the costly or uncertain ones.

| | Baseline client | Kenari Planner | Change |
|---|---|---|---|
| practice1 | RM 60,669 | **RM 45,938** | −24 % |
| practice2 | RM 63,310 | **RM 32,192** | −49 % |
| custom3 (own stress test) | RM 55,388 | **RM 26,851** | −52 % |

Re-plan time (target ≤ 5 s): p95 ≤ 0.6 s without new messages; p95 ≤ 3.4 s when new messages need a gpt-6-luna call. Details: [docs/EVALUATION.md](docs/EVALUATION.md).

## Folder layout
```
kenari-planner/
  simulator/            supplied simulator (unchanged) + scenarios/custom3.json (our extra test scenario)
  backend/app/
    main.py             FastAPI: REST API, auth, SSE to the browser, simulator event listener, worker, auto-commit
    service.py          orchestration: sync, message ingest, re-plan versions, diff, approvals, commit, persistence
    auth.py             PBKDF2 password hashes, JWT sessions, roles viewer < planner < admin
    sim_client.py       simulator HTTP client (timeouts, retries for idempotent calls only)
    messages/           guard.py (injection), rules.py (deterministic parser), llm.py (LLM harness), extractor.py (merge), schema.py
    prompts/extract_v1.md  versioned extraction prompt
    planning/           master.py, facts.py (knowledge base), engine.py (projection/scheduler), mrp.py (purchasing),
                        planner.py (overtime search, expedite valuation, views, explanations, approvals), validator.py
  frontend/             dashboard (index.html, app.js, styles.css) - no build step, no external dependencies
  eval/                 evaluate.py, run_scenario.py, test_extraction.py, results.json, extraction_results.json
  docs/                 DESIGN.md, AI_VS_CODE.md, SECURITY_LOAD_HARNESS.md, EVALUATION.md, COST.md, DEMO.md
```

## Install
Python 3.10+.
```bash
cd kenari-planner
python -m venv .venv
# Windows: .venv\Scripts\activate      macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # Windows: copy .env.example .env   - then edit the passwords (and an LLM key if you have one)
```

## Run (three terminals, all from the `kenari-planner` folder)
```bash
# 1) simulator (practice mode)
cd simulator && ALLOW_RESET=1 python app/server.py            # Windows PowerShell: $env:ALLOW_RESET=1; python app/server.py
# 2) planner backend + dashboard
cd backend && uvicorn app.main:app --port 8000
# 3) open http://localhost:8000  and sign in (accounts come from .env: admin / planner / viewer)
```
On first start the accounts are created in `data/users.json` from the passwords in `.env` (delete that file to re-create them).
Use `127.0.0.1`, not `localhost`, in `SIM_URL` and in the browser: on Windows `localhost` adds ~2 s per call (IPv6 fallback).
For the real test day the simulator runs with `ALLOW_RESET=0`; inject/reset/clock controls are then refused by the simulator.

### Optional: LLM
`.env`: `LLM_PROVIDER=anthropic` + `ANTHROPIC_API_KEY=...` (default model `claude-haiku-4-5`), or `LLM_PROVIDER=openai` + `OPENAI_API_KEY`
(+ `OPENAI_BASE_URL` for any OpenAI-compatible endpoint; default model `gpt-4o-mini`). Without a key the system runs fully on the
deterministic rule parser and deterministic explanations - see the Status table below.

## Evaluate
```bash
python eval/evaluate.py                        # baseline vs planner on practice1, practice2, custom3 (resets the simulator!)
python eval/test_extraction.py                 # message extraction accuracy + injection detection
python eval/run_scenario.py practice2.json     # one scenario with a day-by-day log
```

## Status (honest)
| Area | Status |
|---|---|
| Rule-based message extraction, fact store, MRP, scheduler, overtime, expedite valuation, validation, dry-run check | implemented and tested on 3 scenarios |
| Dashboard (8 screens), live updates over SSE, before/after comparison, approvals, practice event injection | implemented, tested in headless Chrome |
| Auth + roles, injection guard, input validation, plan validation | implemented and tested |
| Auto-clock mode (commit before day end) | implemented; lightly tested |
| LLM path (OpenAI gpt-6-luna; Anthropic adapter also included) | implemented and tested: 100 % extraction accuracy on 37 messages, 0 injection false positives (`python eval/test_extraction.py`) |
