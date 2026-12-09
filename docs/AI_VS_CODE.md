# AI versus conventional code

**Principle:** language is ambiguous, arithmetic is not. AI is used only where the input is unstructured human language or the output is
prose for humans. Every quantity, date, cost and decision that reaches the simulator is computed by deterministic code that can be tested,
reproduced and explained.

| Task | Done by | Why |
|---|---|---|
| Understand free-text messages (English, Malay, mixed), classify event type, extract station/days/qty/supplier/window | **LLM** (optional) **+ rule parser** | Phrasing varies ("rosak", "slip roughly a week", "back tomorrow"); the LLM generalises, the rules are exact on known patterns and act as cross-check and fallback. |
| Decide which value to use when they disagree | Code | Conservative rule (longer outage, larger delay, earlier start) + flag for review. |
| Validate extracted references (stations, materials, products, suppliers, plausible days) | Code | Stops hallucinated entities from entering the plan. |
| Detect prompt injection | Code (patterns) + LLM flag | Deterministic and auditable; flagged messages are never auto-applied. |
| Convert facts to capacity minutes per day, PO arrival shifts, BOM by day, holds, scrap | Code | Exact arithmetic. |
| Material requirements, stock projection, safety stock, MOQ rounding, supplier lead-time & reliability | Code | Critical arithmetic; must match the simulator. |
| Scheduling, sequencing, overtime, expedite cost-benefit | Code (projection + search) | Optimisation against the real cost function; LLMs are unreliable at this. |
| Plan validation and dry-run comparison | Code | Safety gate. |
| Forecast of future orders | Code (history averages) | Simple, explainable, good enough for safety stock and expedite valuation. |
| Explanations per decision | Code templates | Always available, numbers guaranteed correct. |
| Plan briefing paragraph | **LLM** (optional) | Readable summary; every number in it is checked against the plan data, otherwise the deterministic text is shown. |

The AI never: creates purchases, sets overtime, approves anything, or calls tools. It returns JSON that must pass the pydantic schema
(`messages/schema.py`), reference validation and the merge rules.
