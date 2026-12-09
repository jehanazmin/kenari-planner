# Security, load management and AI harness

## Security
* **Access control** – sign-in with salted PBKDF2-SHA256 (200k iterations) password hashes (`data/users.json`, mode 600); short-lived HS256 JWT sessions; roles `viewer` (read) < `planner` (re-plan, approve, commit, practice injection) < `admin` (reset, clock, settings). Login rate limit: 5 failures per user per 5 minutes. Every API route checks the role server-side; the UI only hides buttons.
* **Secrets** – API keys, passwords and JWT secret only from environment / `.env` (git-ignored); never returned by the API or sent to the browser.
* **Prompt injection** – messages are treated as data: unicode-normalised, control characters stripped, length-capped; instruction-like patterns (English and Malay) flag the message; flagged messages skip the LLM, their facts are stored as *needs review* and are never applied without a human; the LLM prompt puts the message inside `<message>` tags with explicit rules; LLM output is schema-validated and references checked against master data; the LLM has no tools and cannot buy, approve or change the plan. Tested: 2/2 injection attempts flagged, 0 false positives (`eval/test_extraction.py`), and a real delay hidden in an injection message was *not* applied in `custom3`.
* **Plan validation** – every plan is checked (open order, station in routing, integer quantities, 115 % start limit, overtime 0–120, supplier offers the material, MOQ/multiples, hard sanity limit on purchase value), then dry-run on the simulator before commit. Commit is blocked if validation fails or approvals are pending (unless forced by a planner, which is logged).
* **Web hardening** – Content-Security-Policy `default-src 'self'` (no inline scripts, all dynamic text HTML-escaped), `X-Frame-Options: DENY`, `nosniff`, no referrer; generic 500 errors without stack traces; pydantic validation of every request body (incl. injected practice events). Note: the SSE stream passes the token as a query parameter (EventSource limitation) - acceptable on HTTPS behind a reverse proxy; use HTTPS in production.
* **Audit trail** – change log of messages, facts, approvals (who/what), commits, settings changes; persisted in `data/state.json`.

## Load management
* **Event coalescing** – simulator events go into a queue; a worker waits 250 ms and merges bursts into one re-plan. Nothing is lost because each re-plan re-reads the full briefing and message IDs are de-duplicated.
* **One planner state, many planners** – all mutations run under one lock; read endpoints serve the latest stored version (no recomputation per user); SSE fan-out pushes a small "plan changed" event, browsers then fetch state once (debounced).
* **Timeouts / retries** – simulator calls: 10 s timeout, exponential back-off retries for idempotent calls only (commit is never retried); LLM: 20 s timeout, 2 retries, circuit breaker opens for 60 s after repeated failures.
* **Graceful fallback** – no LLM key or LLM down → rule parser + deterministic explanations; SSE drop → reconnect with back-off and a 1 s clock poll; backend restart → facts/messages/decisions restored from `state.json`; auto-clock → plan committed before the day ends so the factory never runs idle.
* **Caching** – LLM extractions cached by (prompt version, model, day, text); plan summaries cached per version; message extraction runs in a thread pool (parallel LLM calls).
* **Speed** – re-plan mean 130–190 ms, p95 ≤ 0.6 s, worst day 1.1 s (day 1, many purchases) on practice scenarios; event-to-plan measured live at 1.4 s.

## AI harness (`backend/app/messages/llm.py`, `extractor.py`)
| Element | Implementation |
|---|---|
| Prompt | `backend/app/prompts/extract_v1.md`, versioned (`PROMPT_VERSION`), filled with today's day, calendar, stations, products, materials and the JSON schema |
| Tool call / structured output | Anthropic: forced tool call `record_extraction` with the pydantic JSON schema; OpenAI-compatible: `response_format=json_object` |
| Validation | `Extraction.model_validate` (types, enums, ranges) → reference check → cross-check with rule parser → order-book cross-check |
| Retries | on validation error the error is fed back to the model; transport errors retried with back-off |
| Guardrails | injection guard, unknown-entity removal, plausibility of days, conservative merge, review status, number check on generated summaries |
| Tracing | `data/llm_traces.jsonl`: trace id, message id, prompt version, model, status, attempt, tokens, latency, error; admin endpoint `/api/llm/traces` |
| Metrics | calls, cache hits, tokens, failures, validation retries, circuit state – Settings screen |
