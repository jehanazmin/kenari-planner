# Cost estimate (LLM)

The optimiser, MRP and validation run locally (no token cost). LLM calls: (1) one extraction per **new** inbox message (cached), and
(2) optionally one briefing paragraph per plan version that a user opens (cached per version).

## Token sizes (measured / assumed)
| Call | Input tokens | Output tokens | Basis |
|---|---|---|---|
| Message extraction | ~2,000 system prompt (measured: 7,784 chars incl. schema, lists, calendar) + ~80 message = **~2,100** | **~250** | JSON for 1 event |
| Plan briefing | **~1,500** (KPIs + 25 explanation lines + approvals) | **~200** | 5 sentences |
| Validation retry | +10 % on extraction calls | | assumption |

## Volume
| | Messages / day | Briefings / day | Source |
|---|---|---|---|
| Practice scenario | ~1 (14–23 per 25 days) | ~2 (daily plan + 1 event re-plan) | measured from scenarios |
| Production (assumed busier plant) | 20 | 15 (several planners, many re-plans) | assumption |

## Prices (USD per million tokens, OpenAI published price for the model used)
| Model | Input | Cached input | Output |
|---|---|---|---|
| **gpt-6-luna (used in this project)** | **0.10** | 0.01 | **0.50** |
| claude-haiku-4-5 (alternative adapter) | 1.00 | – | 5.00 |

## Measured (dashboard session, gpt-6-luna, prompt extract_v2)
| Measure | Value |
|---|---|
| LLM calls (extraction + plan briefings) | 18 (+ 6 served from cache, no cost) |
| Tokens in / out | 44,385 / 4,047 |
| **Average per call** | **2,466 in / 225 out** |
| Failures / validation retries | 0 / 0 |
| Cost of the whole session | 44,385 × 0.10/1M + 4,047 × 0.50/1M = **US$0.0065** |

So there is no significant hidden reasoning-token overhead. Measured cost per call = 2,466 × 0.10/1M + 225 × 0.50/1M = **US$0.00036**.

## Result with gpt-6-luna (based on the measured per-call average)
| | Calls | Calculation | Cost |
|---|---|---|---|
| Per daily planning run (practice: ~1 message + ~2 briefings) | 3 | 3 × 0.00036 | **US$0.0011** |
| Per 25-day scenario | 75 | 75 × 0.00036 | **US$0.027** (≈ RM 0.12) |
| Production day (20 messages + 15 briefings) | 35 | 35 × 0.00036 | **US$0.013** |
| Per month in production (22 working days) | 770 | 770 × 0.00036 | **≈ US$0.28** (≈ RM 1.25) |
| Stress case: 10× production volume | 7,700 | | ≈ US$2.80 / month |

Notes:
* Cache hits cost nothing (6 of 24 requests in the measured session = 25 %). OpenAI's automatic prompt caching of the repeated ~2,000-token system prompt ($0.01/1M) would reduce input cost further.
* For comparison, the same volume on claude-haiku-4-5 ($1/$5 per 1M) ≈ US$2.80 per month.
* LLM cost is negligible next to the operating cost it influences (one avoided late day = RM 150–1,500). Running without an LLM costs nothing and falls back to the rule parser (91.7 % vs 100 % field accuracy on the hard message set).
