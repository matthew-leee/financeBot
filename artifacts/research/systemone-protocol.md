# OpenRouter Native System 1 Decisions Protocol — Live Verification Record

- **Verified at (UTC):** `2026-12-06T03:50:41Z`
- **Protocol version pin:** `2026-12-06-verified`
- **Governance:** `Decisions.md` `D-034` (Lean Wave 5, `FBOT-06`)
- **Redacted fixture:** [`tests/system1/fixtures/systemone_protocol_verified.json`](../../tests/system1/fixtures/systemone_protocol_verified.json)
- **Raw response SHA-256:** `c8f970a0c6aab7062192d9c32f0b7947bdb1c55d23b12dbe4cb8973f75305229`
- **Canonical JSON SHA-256:** `2a0ba47cd293556bada8ce618939da4858d5c04a87ff10402d5ca9a6b67b0ad2`

## 1. Verified Endpoint & Model

| Field | Verified Value | Notes |
|---|---|---|
| Method & URL | `POST https://openrouter.ai/api/alpha/decisions` | Strict allow-list in `src/system1/client.py` (supersedes the 26 Oct 2026 `/api/v1/systemone` planning URL, which returned `HTTP 400` for bare `perplexity/pplx-decider-latest`) |
| Requested model | `~perplexity/pplx-decider-latest` | Leading `~` is OpenRouter's Decisions alias prefix |
| Echoed resolved model | `perplexity/pplx-decider-v1.2-20261016` | Client validates prefix `perplexity/pplx-decider-` (rejects cross-model substitution and `D-033` banned models) |
| Upstream provider | `Perplexity` | Returned in top-level `provider` |
| HTTP status / latency | `200 OK` / `460 ms` | Measured from local VPS (`cf-ray` HEL); latency is local-network observation |
| Verified pricing | `$0.020 / 1M input tokens`, `$0.00 / 1M output tokens` | Observed: `300 input_tokens` → `$0.000006` (`300 * 0.020 / 1e6`), `1 output_tokens` → `$0.00` |

## 2. Verified Request Wire Shape

Headers:
- `Authorization: Bearer <OPENROUTER_API_KEY or OPENAI_API_KEY>` (never logged or persisted)
- `Content-Type: application/json`
- `HTTP-Referer`, `X-OpenRouter-Title` (optional attribution headers)

Body:
```json
{
  "model": "~perplexity/pplx-decider-latest",
  "state": [
    "<canonical JSON string or text block describing the event/state>"
  ],
  "questions": {
    "catalyst_authenticity": {
      "type": "choice",
      "instructions": "Is the claimed catalyst a real, material, entity-correct event that is new within its causal horizon?",
      "criteria": {
        "authentic": "Verified primary source, correct entity, material economic impact, new within causal horizon.",
        "not_authentic": "Unverified rumor, wrong entity, immaterial noise, or stale/already-priced event.",
        "abstain": "Insufficient or contradictory evidence to classify reliably."
      }
    }
  }
}
```

## 3. Verified Response Wire Shape (Redacted Capture)

```json
{
  "model": "perplexity/pplx-decider-v1.2-20261016",
  "answers": {
    "catalyst_authenticity": {
      "type": "choice",
      "choice": "authentic",
      "probabilities": {
        "authentic": 0.5259706704107296,
        "not_authentic": 0.13866867231557947,
        "abstain": 0.33536065727369085
      },
      "confidence": 0.28895600561609447
    }
  },
  "usage": {
    "input_tokens": 300,
    "output_tokens": 1,
    "cost": 0.000006,
    "is_byok": false,
    "cost_details": {
      "upstream_inference_cost": 0.000006,
      "upstream_inference_prompt_cost": 0.000006,
      "upstream_inference_completions_cost": 0
    }
  },
  "id": "gen-dec-1796529041-5clETiMWrWlPvSKvYoVs",
  "provider": "Perplexity"
}
```

## 4. Adapter Validation & Protocol-Drift Rules

1. **Strict 3-way `choice` contract:** `answers[<question_key>]` must exist, carry `type == "choice"`, echo the exact 3 requested labels as keys in `probabilities`, satisfy `choice in choices`, have finite floats in `[0.0, 1.0]` whose sum lies in `[0.99, 1.01]`.
2. **Protocol drift fails closed:** If `answers` is missing, `type != "choice"`, or a non-choice payload is returned, `SystemOneClient` raises `SystemOneUnavailableError` and immediately trips the System 1 kill switch (`models/system1_kill` + in-memory latch), falling back to the deterministic execution path without ever fabricating probabilities.
3. **Billing reconciliation:** `usage` uses `input_tokens` and `output_tokens` (not chat-completion `prompt_tokens`/`completion_tokens`) plus `usage.cost`. `SystemOneBudgetLedger` reconciles conservatively with `max(computed_cost_usd, provider_cost_usd)` in `Decimal` against the dedicated `$0.10/day` ledger (`models/system1_budget_ledger.db`).
4. **Initial planning-URL observation:** Prior to this capture (`2026-12-06T03:45:46Z`), a single probe to the 26 Oct 2026 planning URL `POST https://openrouter.ai/api/v1/systemone` with bare `perplexity/pplx-decider-latest` returned `HTTP 400` (`Model perplexity/pplx-decider-latest does not exist`). All Wave 5 runtime code targets the live-verified `POST https://openrouter.ai/api/alpha/decisions` endpoint and `~perplexity/pplx-decider-latest` alias exclusively.
