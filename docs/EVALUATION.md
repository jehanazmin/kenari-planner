# Evaluation report

All numbers produced by `eval/evaluate.py` and `eval/test_extraction.py` (raw data in `eval/results.json`, `eval/extraction_results.json`).
Runs are fully automatic (autopilot: every plan committed with the optimiser's recommendations). Cost runs in section 1 used the rule parser;
section 2 shows extraction with and without the LLM (gpt-6-luna, prompt extract_v2).

## 1. Total cost and KPIs (25-day scenarios)
| Scenario | Policy | Total | Late penalty | Expedite | Overtime | Holding | On-time | Shortage events |
|---|---|---|---|---|---|---|---|---|
| practice1 | baseline | 60,669 | 59,050 | 0 | 0 | 1,619 | 32.8 % | 18 |
| practice1 | **ours** | **45,938** | 36,000 | 6,451 | 720 | 2,767 | **60.9 %** | **0** |
| practice2 | baseline | 63,310 | 62,250 | 0 | 0 | 1,060 | 61.3 % | 2 |
| practice2 | **ours** | **32,192** | 4,300 | 25,769 | 180 | 1,943 | **87.1 %** | **0** |
| practice2 | **ours + LLM (gpt-6-luna)** | **32,192** | 4,300 | 25,769 | 180 | 1,943 | **87.1 %** | **0** |
| custom3 (ours, unseen during tuning) | baseline | 55,388 | 54,400 | 0 | 0 | 988 | 53.2 % | 8 |
| custom3 | **ours** | **26,851** | 6,300 | 18,078 | 180 | 2,293 | **83.9 %** | 8 |

**Final run (9 Dec 2026, user's Windows laptop, final code, gpt-6-luna enabled):** practice1 45,938, practice2 32,192, custom3 26,851, the same as the
rule-parser runs (custom3 differs by RM 13 of holding). The LLM and the rules extract the practice messages identically (all `llm+rules`, 0 needing review);
in custom3 the one message needing review is the prompt-injection message (rule parser only, never sent to the LLM).

`custom3` = practice2's order book with 10 new disruptions written by us: Malay-mixed breakdown, local truck delay, order cancellation, quality hold, rush order, ECN quantity change, S1 crash, an overseas delay hidden inside a prompt-injection message, a yield drop and a partial S6 loss.

### Policy ablations (hindsight check of the expedite logic)
| Expedite policy | practice1 | practice2 |
|---|---|---|
| never expedite | 46,239 | 52,316 |
| expedite every candidate | 84,476 | 71,414 |
| **value by projection incl. forecast orders (ours)** | **45,938** | **32,192** |

Parameter sweep (priority slack constant 1/2/4 days, grouping ratio 0.35/0.55/0.8, safety stock 2/3 days): combined cost 77.1k–83.3k, i.e. the
scheduler is not fragile; defaults (2 days, 0.55, 3 days) were kept to avoid over-fitting two scenarios.

## 2. Message extraction
| Set | Messages | Rule parser (before fix) | LLM (gpt-6-luna) + rules, run 1 | LLM + rules, run 2 (final code) | Rule parser after fix |
|---|---|---|---|---|---|
| A – all practice messages vs. scenario ground truth | 23 | 23/23 types, 106/106 fields | 23/23, 106/106 | 23/23, 106/106 | 23/23, 106/106 |
| B – hand-written hard set (Malay, vague, new phrasing, injection, noise) | 14 | 13/14, 44/48 | **14/14, 48/48** | 13/14, 47/48 | 14/14, 48/48* |

"From Day 20" (open window) is scored equal to "until day 25".

**LLM non-determinism (finding):** H09 ("S3 … two operators MC today, running at 50% capacity") was classified correctly by gpt-6-luna in run 1
but as `other` in run 2, with the same prompt. The rule parser had no wording for reduced-capacity messages. **Fix:** reduced-capacity phrasing
("running at N %", "N % capacity", "reduced capacity", "short of operators", Malay "kurang operator") added to the rule parser, so the rule path no longer
depends on the LLM for this message type. *H09 was used to find this fix, so the last column is no longer a blind test for that message.
Lesson: the rule cross-check is a safety net for model variance, not only an offline fallback.
A second fix was needed in the merge: when the types disagreed, the LLM's type always won, even when it was `other` (and that answer was cached).
Now, if the LLM recognises nothing but the rules found a concrete event, the rule event is used and marked *verify* for the planner;
if both find different concrete events, the LLM's is used and marked *verify*.

**Injection:** 2/2 hostile messages blocked, 0 false positives over all 37 messages. Blocked messages skip the LLM and are never applied automatically.

**Prompt iteration (v1 → v2)**, an error found and fixed by this evaluation:
| Problem with prompt v1 | Fix in v2 + merge logic |
|---|---|
| The LLM flagged normal urgent business text as instructions (ECN-041, two "URGENT … need N pcs", "tolong batalkan"): 4 false positives, which would have blocked real orders | The prompt separates business requests from attempts to control the AI. An AI-only flag is now a "verify" warning; blocking needs a pattern match |
| The LLM shifted supplier delay windows by the delay ("Day 14-20 slip 5 days" → to day 25); the merge took the larger value | The prompt defines the window as the original arrival window. On disagreement the merge prefers the value that **literally appears in the message** (number grounding) |

**Capacity accuracy:** planned lost minutes vs the true loss table. S2: exact (2.5 days thanks to the +0.5 day buffer on vague estimates). S4 "maybe": 120 min pessimistic. S1 "back tomorrow": exact with rules; with the LLM it is marked as an estimate and gets the +0.5 day buffer (240 min pessimistic). This is deliberate, cautious behaviour.

**Hallucinations:** 0 unknown station, material or supplier references reached the knowledge base (reference validation drops them). LLM numbers that conflict with numbers written in the message are overridden. Generated summaries are rejected if they contain a number not in the plan data.

## 3. Re-planning time (target ≤ 5 s from event to new plan)
| Scenario | mean | p95 | max |
|---|---|---|---|
| practice1 | 187 ms | 319 ms | ~1.1 s (day 1) |
| practice2 | 138 ms | 212 ms | – |
| custom3 | 133 ms | 554 ms | – |

Final run with **gpt-6-luna enabled** (user's Windows laptop, 127.0.0.1): the LLM call is part of the re-plan whenever new messages arrive.
| Scenario | mean | p95 | new LLM calls |
|---|---|---|---|
| practice1 | 622 ms | 2,460 ms | 4 (10 cached) |
| practice2 | 224 ms | 279 ms | 0 (19 cached) |
| custom3 | 1,269 ms | **3,418 ms** | 9 (4 cached) |
All within the 5 s target. Message extraction runs in parallel threads, so several messages on one day cost about one LLM round-trip.

Windows test machine (user's laptop), practice2 with the LLM enabled: first run **mean 4,419 ms, p95 5,355 ms (over target)**. Cause: `SIM_URL=http://localhost:8090`. On
Windows `localhost` resolves to IPv6 `::1` first, the simulator listens on IPv4 only, and each HTTP call waited ~2 s for the fallback (2 calls per re-plan).
After switching to `127.0.0.1`: **mean 236 ms, p95 300 ms**. The default is now `127.0.0.1` and the README warns about it.

Live test through the dashboard: injected breakdown → simulator SSE → new plan stored: **1.38 s** (incl. 250 ms coalescing window). With an
LLM add ~1–3 s per new message (parallel), still inside the 5 s target.

## 4. Plan validity
0 validation errors in 75 daily plans. The simulator dry run matched our day-0 projection exactly on 24/25 days in practice1 and practice2
and 22/25 in custom3; the few mismatches come from losses or holds the simulator applies that our facts did not (yet) contain
(e.g. the delay hidden in the unapplied injection message) - they are shown to the planner on the Explanations screen.

## 5. Error analysis and improvements
1. **practice1 is dominated by IC-WIFI** (overseas only, 15-day lead, PO delayed by port congestion, ECN to IC-WIFI2 with 15-day lead). The
   day-1 valuation underestimates future GW300/SM900 demand; forcing an IC-WIFI expedite on day 1 gave 38.5k (−16 %). Improvement: value
   expedites with a probabilistic supplier-delay model and a demand forecast per customer, or let the planner approve "strategic" expedites.
2. **Large expedite spend in practice2/custom3** (RM 18–26k) buys ~RM 45–50k of penalty reduction; part of it is MOQ-driven (overseas MOQ 500–1000
   on expensive parts). Improvement: compare local vs overseas expedite including leftover value, and allow partial bridging by prioritising rush orders.
3. **custom3 shortage events (8)**: the overseas delay was inside a prompt-injection message and was therefore *not applied* without a human (correct
   security behaviour, but the factory then planned with a too-early arrival). In assisted mode the planner sees it in "Needs your attention" and can apply it.
4. **Rule parser coverage / LLM variance**: H09 ("running at 50% capacity") was missed by the rules and only sometimes caught by the LLM (see section 2); rules extended; the
   briefing's DEGRADED status is still used as a fallback for today.
5. **Environment issue found by measurement**: the Windows `localhost` delay above made re-planning 19× slower. It was only visible
   because every plan version records its timing breakdown (fetch / extract / plan / validate).
6. **Holding cost is ~2× baseline** because we keep safety stock; it is 4–7 % of total cost and buys 0 shortage events in practice scenarios.
7. Not done (time): no unit tests beyond the evaluation scripts; the scheduler is a strong heuristic, not a MILP.
