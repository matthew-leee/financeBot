---
project: financebot
wave: 4
slug: mimo-system2-router
title: "Wave 4 — Cost-Bounded OpenRouter System 2 Router (MiMo v2.6 flash/pro + benchmarked fallbacks)"
requirements: [FBOT-05, RD-05, RD-07]
status: detailed-spec
authored: 2026-10-26
baseline_commit: af8b537705d7b1fd7b0c7df46b09ea4f650ba895
depends_on: WAVE-1, WAVE-2 (causal replay/cost accounting), WAVE-3 (intel items to digest)
authority: Vision.md (repository copy)
---
<!-- acceptance-protocol-link:start -->
**Acceptance protocol — applies to every item in this file.** Central protocol:
[`specs/ACCEPTANCE-PROTOCOL.md`](ACCEPTANCE-PROTOCOL.md) · per-item coverage inventory:
[`specs/ACCEPTANCE-COVERAGE.md`](ACCEPTANCE-COVERAGE.md) · pre-dispatch template:
[`specs/ACCEPTANCE-TEMPLATE.md`](ACCEPTANCE-TEMPLATE.md). Every `SPEC-W*-NN` item is inventoried in
the coverage file with its recorded state, targeted evidence command and pre-dispatch contract. This
notice is documentation-only: it does **not** rewrite, re-score or lower any historical acceptance
(closed Wave 1 / Wave 2 / `SPEC-W3-01` history and the recorded `SPEC-W3-02` `FAIL` stand unchanged);
`Vision.md` remains the authoritative destination contract.
<!-- acceptance-protocol-link:end -->

# Wave 4 — Cost-Bounded OpenRouter System 2 Router

Final goal: production-ready **risk-adjusted, net-profitable autonomous multi-asset trading and
prediction-market platform**. Wave 4 replaces the single-model LLM configuration with a
role-separated, cache-aware router whose spend is hard-capped at **$0.50/day** by a durable ledger.
The LLM must never be the reason the system loses money, and must never silently switch to a pricier
model.

Model IDs/prices below are **owner-supplied planning inputs dated 26 Oct 2026**. They are not
verified facts. Before any model is wired as primary, the implementation must re-check availability,
exact ID, context window, `logprobs`/`structured_outputs` support and price against the OpenRouter
catalog and record the check date + response in the artifact/commit. A vendor ranking is a claim, not
our use-case quality: `SPEC-W4-08`'s own benchmark decides.

## 0. Entry gate

| # | Condition |
|---|---|
| E1 | Waves 1–3 `PASS` and committed |
| E2 | Wave 2 cost model already charges AI spend per decision (`SPEC-W2-07`) |
| E3 | No new paid service beyond the already-approved OpenRouter budget |
| E4 | Secrets only from env (`OPENROUTER_API_KEY`); never logged |

## 1. Coverage map

| Requirement | Wave 4 sub-scope | Items |
|---|---|---|
| **FBOT-05** | Role-separated router, Tier-A/Tier-B primaries, benchmarked fallbacks, cache-aware prompts, SQLite `$0.50/day` ledger with reservation/reconciliation, deterministic degradation | `SPEC-W4-01` .. `SPEC-W4-07`, `SPEC-W4-09` |
| **RD-07** | Task-specific MiMo vs fallback bake-off | `SPEC-W4-08` |
| **RD-05** (LLM half) | Best model for intel digestion at acceptable cost; no "cheap but bad" choice | `SPEC-W4-10` |
| discipline | docs/commit/reviewer | `SPEC-W4-11` |

## 2. Global invariants

1. **No un-reserved call.** A request may only be sent after a durable reservation succeeds.
2. **No silent escalation.** Falling back to a more expensive model requires an explicit, logged
   reason and must still fit inside the remaining daily budget.
3. **No silent downgrade of decision quality.** A cheap model may not be substituted for a required
   role without a benchmark artifact (`SPEC-W4-08`) naming it.
4. **Cache-aware by construction:** stable prefixes are cacheable; volatile content goes last.
5. **Deterministic degradation** when the budget is exhausted: deterministic code path + explicit
   telemetry, never "try a cheaper model and hope".
6. **Every number is measured.** Cost figures are computed from provider usage, not estimated after
   the fact.

---

## SPEC-W4-01 — Role-separated router configuration and model catalog verification

**Covers:** FBOT-05 (routing).

### Contract — `src/llm/router.py`

```python
ROUTER_VERSION = "1.0.0"

Role = Literal["digestor", "strategist", "sentiment", "curator", "verifier"]

@dataclass(frozen=True)
class ModelSpec:
    model_id: str
    tier: Literal["A", "B"]
    price_in_per_m: Decimal
    price_out_per_m: Decimal
    price_cache_read_per_m: Decimal
    context_window: int
    supports_logprobs: bool
    supports_structured_outputs: bool
    verified_at: datetime
    source: str                      # catalog URL / response hash

@dataclass(frozen=True)
class RoleRoute:
    role: Role
    primary: ModelSpec
    fallbacks: tuple[ModelSpec, ...]
    max_output_tokens: int
    temperature: float
    require_structured: bool
    require_logprobs: bool

def route_for(role: Role) -> RoleRoute: ...
def resolve_route(role: Role, *, reason: str | None = None) -> "ResolvedCall": ...
```

Seed routes (planning inputs; verify before use):

| Role | Primary | Fallbacks | Notes |
|---|---|---|---|
| `digestor` (Tier-A, high volume) | `xiaomi/mimo-v2.6-flash` ($0.14 in / $0.28 out / $0.003 cache read) | `qwen/qwen3.8-flash` ($0.15/$0.47), `z-ai/glm-5.3-flash` ($0.15/$0.50) | structured output + logprobs |
| `strategist` (Tier-B, low volume) | `xiaomi/mimo-v2.6-pro` ($0.435/$0.87/$0.004) | `z-ai/glm-5.3` ($0.07/$1.40), `qwen/qwen3-235b-a22b-2507` ($0.09/$0.55) | structured output, cache-aware |
| `sentiment` / `curator` | existing `z-ai/glm-5.3-flash` (`config.py:150`) until `SPEC-W4-09` benchmark passes | — | migration is gated |

Invariants:

- `I1` Every `ModelSpec` carries a `verified_at`; a route with any spec older than
  `MODEL_VERIFICATION_MAX_AGE_DAYS` (e.g. 30) refuses to start (fail closed, not "assume").
- `I2` A role's `primary` and `fallbacks` must all satisfy the role's required capabilities
  (`structured`/`logprobs`); an incapable fallback is rejected at config load.
- `I3` Prices are `Decimal`, never float, in any calculation.
- `I4` Unknown role/model ⇒ error; no default route.
- `I5` The resolved route is logged (model id, tier, reason) on every call.

### Required tests

`tests/llm/test_router.py`: role resolution; capability mismatch rejected; stale verification
rejected; unknown role rejected; fallback order preserved; deterministic resolution for the same
input; prices are Decimal.

---

## SPEC-W4-02 — OpenRouter client: strict transport, retries, error taxonomy

**Covers:** FBOT-05 (transport).

### Contract — `src/llm/client.py`

```python
class OpenRouterError(RuntimeError): ...
class RateLimitedError(OpenRouterError): ...          # HTTP 429 + Retry-After
class BudgetExceededError(OpenRouterError): ...
class ProviderError(OpenRouterError): ...             # 5xx / model unavailable

@dataclass(frozen=True)
class ChatRequest:
    model_id: str
    messages: tuple[dict, ...]
    max_tokens: int
    temperature: float
    response_format: dict | None       # JSON schema for structured_outputs
    logprobs: bool
    cache_control: tuple[int, ...]     # message indices carrying cache breakpoints
    idempotency_key: str

@dataclass(frozen=True)
class ChatResponse:
    model_id: str
    content: str
    usage: Usage                       # prompt/cached/completion/reasoning tokens
    logprobs: tuple | None
    latency_ms: int
    raw: dict

class OpenRouterClient:
    def __init__(self, *, transport=..., clock=..., sleeper=..., base_url=...) -> None: ...
    def chat(self, req: ChatRequest) -> ChatResponse: ...
```

Rules:

- Timeouts: connect/read configured; total deadline per call with `Retry-After` honored for 429.
- Retries: bounded (max 2) with jitter; **never retry a 400/401/403/402**; 402 ⇒ budget error.
- Non-2xx raises the typed error; no silent empty string.
- Response validation: `content` non-empty; usage present; `model` echoed matches requested model
  (a provider may route to a different model — treat as `ProviderError` unless it is a declared
  fallback).
- `idempotency_key` = hash of route + canonical messages + params, so a retry cannot double-charge a
  reconciled success.
- Secrets never appear in logs or exception text.

Invariants:

- `I1` Every exception path releases the budget reservation (`SPEC-W4-04`).
- `I2` No untyped exceptions escape the client.
- `I3` Tests use an injected transport; no real network in the suite.
- `I4` Response `usage` is mandatory; a response without usage is a `ProviderError` (cannot reconcile).

### Required tests

`tests/llm/test_client.py`: 429 with Retry-After; retry cap; 402; 401 no retry; schema validation;
model echo mismatch; missing usage; timeout; idempotency key stability; error taxonomy.

---

## SPEC-W4-03 — Prompt-cache optimization and hit-rate reporting

**Covers:** FBOT-05 (cache).

### Contract

- Every request is split into **stable prefix** (system prompt, rubric, ontology snapshot version,
  tool/schema definitions) + **volatile suffix** (today's events, candidate list, prices).
- Cache breakpoints mark the end of the stable prefix (provider-specific `cache_control` shape hidden
  in the adapter).
- Stable prefixes are content-addressed (`prefix_hash`) and only change on a version bump
  (`ONTOLOGY_VERSION`, `FILTER_VERSION`, rubric version).
- Volatile data goes **after** the last breakpoint and is deterministically ordered.

Formulas:

```
cache_hit_rate = cached_tokens / prompt_tokens                     (per call and per day)
effective_input_cost_usd =
    (prompt_tokens - cached_tokens) * price_in/1e6
  + cached_tokens * price_cache_read/1e6
savings_usd = cached_tokens * (price_in - price_cache_read)/1e6
```

Invariants:

- `I1` The stable prefix is byte-identical across calls with the same versions (hash-compared in a
  test).
- `I2` Volatile content never precedes a cache breakpoint.
- `I3` `cache_hit_rate` and `savings_usd` are persisted per call and reported daily.
- `I4` A prefix change without a version bump is a test failure (prevents accidental cache-busting).
- `I5` Caching never changes model output semantics (same inputs/versions ⇒ same prompt content).

### Required tests

`tests/llm/test_prompt_cache.py`: prefix hash stability; volatile-last ordering; version bump changes
hash; hit-rate math; savings math; breakpoint placement; no cache markers on unstable content.

---

## SPEC-W4-04 — Durable SQLite daily budget ledger: reserve → call → reconcile

**Covers:** FBOT-05 (hard budget).

### Contract — `src/llm/ledger.py`

```python
LEDGER_SCHEMA_VERSION = 1
DAILY_LIMIT_USD = Decimal("0.50")

class BudgetLedger:
    def __init__(self, path: str | Path, *, daily_limit_usd: Decimal = DAILY_LIMIT_USD,
                 clock=...) -> None: ...
    def reserve(self, *, call_id: str, role: str, model_id: str,
                max_cost_usd: Decimal, day: date | None = None) -> "Reservation": ...
    def reconcile(self, reservation: "Reservation", *, usage: Usage,
                  model: ModelSpec) -> "ReconciledCall": ...
    def release(self, reservation: "Reservation", *, reason: str) -> None: ...
    def day_totals(self, day: date) -> DayTotals: ...     # spent, reserved_open, remaining, calls
    def expire_orphans(self, *, older_than: timedelta) -> int: ...
```

Schema:

```sql
CREATE TABLE budget_days (
  day TEXT PRIMARY KEY,                 -- UTC ISO date
  limit_usd TEXT NOT NULL,              -- Decimal text
  spent_usd TEXT NOT NULL,
  reserved_usd TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE calls (
  call_id TEXT PRIMARY KEY,
  day TEXT NOT NULL,
  role TEXT NOT NULL,
  model_id TEXT NOT NULL,
  reserved_usd TEXT NOT NULL,
  max_cost_usd TEXT NOT NULL,
  prompt_tokens INTEGER, cached_tokens INTEGER, completion_tokens INTEGER,
  reasoning_tokens INTEGER,
  cost_usd TEXT,
  status TEXT NOT NULL,                 -- reserved|reconciled|released|failed
  reason TEXT,
  created_at TEXT NOT NULL, reconciled_at TEXT
);
```

Formulas:

```
max_cost_usd  = ((estimated_prompt_tokens * price_in)
               + (max_tokens * price_out)) / 1e6 * RESERVATION_SAFETY (1.10)

reconciled_cost_usd =
    ((prompt_tokens - cached_tokens) * price_in
     + cached_tokens * price_cache_read
     + (completion_tokens + reasoning_tokens) * price_out) / 1e6

admit call iff  spent_usd + reserved_usd + max_cost_usd <= limit_usd
```

Rules:

- Reservation is a single `BEGIN IMMEDIATE` transaction (no read-modify-write race).
- `reconcile` replaces the reservation with the actual cost; `reserved_usd` decreases, `spent_usd`
  increases by actual. The difference is released.
- `release` (error/timeout) returns the full reservation.
- `expire_orphans` returns reservations older than the deadline (configurable 10 min) so a crashed
  process cannot permanently consume the day's budget.
- Day boundary: UTC midnight; a call at 23:59 reserves on its start day.
- `reason` is mandatory on release/failure.

Invariants:

- `I1` `day_totals.remaining_usd >= 0` after any sequence of operations (property test).
- `I2` A simulated day of calls can never exceed `$0.50` (including concurrency).
- `I3` Crash between reserve and reconcile leaves a reservation that is only recoverable via
  `expire_orphans`, never a permanent leak beyond the configured timeout.
- `I4` Actual cost is computed from provider usage, never from the reservation.
- `I5` `limit_usd` is persisted per day (historical budget changes are auditable).
- `I6` Ledger is the only source of truth; the client cannot bypass it.

### Required tests

`tests/llm/test_budget_ledger.py`:

| Test | Asserts |
|---|---|
| `test_reserve_reduces_remaining` | exact Decimal math |
| `test_reconcile_releases_difference` | reserved 0.02, actual 0.005 ⇒ spent 0.005 |
| `test_day_cannot_exceed_limit` | loop of calls ⇒ `remaining >= 0`, last call refused |
| `test_concurrent_reservations_serialize` | threads/processes ⇒ no overspend |
| `test_release_on_error` | full refund |
| `test_orphan_expiry` | stale reservation released after timeout |
| `test_day_boundary_utc` | 23:59 local vs UTC |
| `test_usage_missing_is_rejected` | cannot reconcile without usage |
| `test_historical_limit_is_auditable` | limit persisted |

---

## SPEC-W4-05 — Deterministic degradation when the budget is exhausted

**Covers:** FBOT-05 (degradation).

### Contract

```python
class DegradationMode(str, Enum):
    NORMAL = "normal"
    CACHED_ONLY = "cached_only"        # serve last known good deterministic summary
    DETERMINISTIC = "deterministic"    # no LLM: rule-based path
    HALT_INTEL = "halt_intel"          # stop intel generation, keep trading on existing signals
```

Rules:

1. `remaining_usd < reservation` ⇒ try declared **cheaper fallback within budget** (explicit log).
2. No affordable fallback ⇒ `DETERMINISTIC`: rule-based summarization from stored intel records
   (gate-filtered, entity-resolved) with `llm_used=false`.
3. Repeated exhaustion (e.g. 3 calls) ⇒ `HALT_INTEL` for the rest of the day; trading continues only
   on already-computed signals; a `[budget]` telemetry line and an alert flag are emitted.
4. Never: silently skip the call and pretend success; never escalate above budget.

Invariants:

- `I1` Budget exhaustion produces a deterministic, tested output — not an empty string and not an
  exception into the trading loop.
- `I2` The mode is persisted per day and visible in telemetry/`dashboard`.
- `I3` Downgrade decisions are logged with `role`, `model`, `remaining_usd`, `reason`.
- `I4` No call is attempted after `HALT_INTEL` until the next UTC day.
- `I5` Rule-based output is labelled (`source="deterministic"`) so downstream consumers can weight it.

### Required tests

`tests/llm/test_degradation.py`: affordability check; fallback within budget; deterministic output
shape; halt after N; no calls after halt; telemetry fields; next-day reset.

---

## SPEC-W4-06 — Fallback chain semantics (no silent escalation/downgrade)

**Covers:** FBOT-05 (fallback).

### Contract

Fallback order per role (from `SPEC-W4-01`). A fallback is attempted only for retryable provider
failures (`429` after Retry-After budget, `5xx`, model-unavailable) — never for `400`/schema errors
(a bad prompt must not burn four models) and never for budget errors (downgrade path instead).

```
attempt(primary)
  -> success: done (model_id recorded)
  -> provider_error: attempt(fallback[i])  with reason="provider_error:<code>"
  -> schema_invalid: attempt(primary) once with a repair prompt (same model), then fail
     (no silent switch: a different model is a benchmarked decision, not a retry)
```

Invariants:

- `I1` Every fallback attempt logs `role`, `from_model`, `to_model`, `reason`, `tier`,
  `price_delta`.
- `I2` Falling back from Tier-B primary to a Tier-A fallback changes the output schema/quality claim:
  the response records `served_model` and `degraded=true`; consumers that require Tier-B reject it.
- `I3` Falling back to a **more expensive** model is allowed only within the remaining budget and is
  logged as `escalated=true`; it can never exceed the daily cap.
- `I4` Exhausted chain ⇒ typed error + deterministic degradation (`SPEC-W4-05`), never a fabricated
  response.
- `I5` Capability requirements are re-checked on the fallback (structured/logprobs/context length).

### Required tests

`tests/llm/test_fallback.py`: retryable vs non-retryable matrix; schema error does not switch model;
escalation logged; degraded flag; chain exhaustion; capability re-check; budget interaction.

---

## SPEC-W4-07 — Versioned prompt templates & structured output contracts

**Covers:** FBOT-05 (quality control).

### Contract

```
src/llm/prompts/<role>/<template_id>@<version>.md
src/llm/schemas/<role>/<schema_id>@<version>.json      # JSON Schema (structured_outputs)
```

- Templates are rendered by a pure function; no hidden global state; the rendered prompt hash is
  recorded with every call.
- Outputs validate against the JSON Schema; invalid ⇒ one repair attempt, then failure.
- Rubrics/criteria live in the template/schema files (versioned), not in code strings.
- Every stored intel summary records `template_id@version` + `schema_id@version` + `prompt_hash`.

Invariants:

- `I1` A rendered prompt is reproducible from (template version, inputs).
- `I2` Schema validation is strict (`additionalProperties: false` where safe; required fields).
- `I3` Version bumps are explicit; no template edit without a version change (hash check in CI).
- `I4` Model output cannot introduce unbounded free text where a structured field is required.

### Required tests

`tests/llm/test_prompts.py`: render determinism; prompt hash; schema strictness; repair path;
version-hash CI check; required-field validation.

---

## SPEC-W4-08 — RD-07: task-specific MiMo vs fallback bake-off

**Covers:** `RD-07`; artifact `artifacts/research/RD-07-model-bakeoff.md` + JSON.

Benchmark matrix (identical prompts/temperatures, offline fixture intel corpus of ≥100 items):

| Metric | Definition |
|---|---|
| JSON validity | schema-valid outputs / attempts |
| Entity precision/recall | vs the labeled fixture set (`SPEC-W3-12`) |
| Causal-horizon accuracy | correct tag / total |
| Grounding | cited `event_id` present and correct |
| Calibration | logprobs vs correctness (Brier on bucketed confidence) where supported |
| Latency p50/p95 | measured locally, labelled as local-network measurement |
| Cache behaviour | cache read tokens / prompt tokens on repeated stable prefix |
| Cost per successful decision | total cost / valid outputs |

Candidates: Tier-A (`mimo-v2.6-flash`, `qwen3.8-flash`, `glm-5.3-flash`), Tier-B (`mimo-v2.6-pro`,
`glm-5.3`, `qwen3-235b-a22b-2507`). A model may be primary only if it passes the role's minimum
quality bar (`MIN_JSON_VALIDITY=0.98`, `MIN_ENTITY_PRECISION=0.95`) and is not dominated on
cost-per-successful-decision.

Invariants:

- `I1` Benchmark runs against fixtures only (no live API in the test suite); a separately labelled
  live smoke script may exist but is not part of CI.
- `I2` No cherry-picked prompts: the exact production templates are used.
- `I3` Results are recorded with date, model IDs, prices and prompt/template versions.
- `I4` A failing candidate is documented as failing; the recommendation cannot ignore it.

### Required tests

`tests/llm/test_bakeoff.py`: metric computation on a synthetic fixture with known answers; dominance
rule; minimum-bar rejection; artifact schema.

---

## SPEC-W4-09 — Migrate sentiment/curator/strategist roles only after benchmarks

**Covers:** FBOT-05 (migration discipline).

### Anchors

| File:line | Change |
|---|---|
| `config.py:150` (`LLM_MODEL = "z-ai/glm-5.3-flash"`) | Remains the default until `SPEC-W4-08` passes; then routing is by role, not a single global model |
| `generate_sentiment.py` | Calls the router via `role="sentiment"`; on budget degradation, keeps yesterday's report (existing fail-closed behavior) |
| `curate_universe.py` | `role="curator"` with structured output |
| `src/sentiment.py` | No LLM calls added; consumes stored sentiment |
| `src/strategist.py` | `role="strategist"` for deep verdicts only (event-driven, not per-symbol polling) |

Invariants:

- `I1` Migrating a role requires its bake-off artifact to exist and name the role.
- `I2` A role without a benchmark keeps the current model (documented in the report).
- `I3` Budget exhaustion in sentiment/curator cannot crash the timer units (oneshot exits non-zero,
  previous artifacts preserved).
- `I4` The strategist's LLM verdict path is invoked on a bounded schedule/trigger, not every loop;
  a test counts calls for a simulated day (`<= MAX_STRATEGIST_CALLS_PER_DAY`).

### Required tests

`tests/llm/test_role_migration.py`: role without benchmark stays put; migrated role routes correctly;
sentiment failure preserves prior file; curator structured output; strategist call-count cap.

---

## SPEC-W4-10 — RD-05: best LLM for intel digestion at acceptable cost

**Covers:** `RD-05` (LLM half; the Polymarket half is Wave 6); artifact
`artifacts/research/RD-05-intel-llm.md`.

Content requirements:

- Digest-quality benchmark per candidate on the Wave 3 fixture corpus: entity precision, material
  event extraction, causal horizon, hallucination/grounding failures (unsupported claims / total).
- Cost per 1,000 digested items at the **measured** token profile (prompt/completion/cache), not the
  sticker price alone.
- Explicit statement: a model that is cheap but degrades decision quality is rejected; the quality
  floor is `SPEC-W4-08`'s bar.
- Recommendation for Tier-A/Tier-B with fallbacks, dated and sourced; what would change it.

### Required checks/tests

`tests/llm/test_rd05_artifact.py`: cost-per-1k math recomputed from usage; quality floor enforced;
artifact cites dated sources; recommendation consistent with `SPEC-W4-08`.

---

## SPEC-W4-11 — Docs, changelog, commit, reviewer gate

**Covers:** discipline.

### Steps

1. `README.md`: router architecture, role table, budget ledger schema, degradation modes, env vars
   (`OPENROUTER_API_KEY`, `LLM_DAILY_BUDGET_USD` bounded to ≤ 0.50), how to inspect spend.
2. `README_SIMPLE.md`: "$0.50/day hard cap, the bot switches to its own rules when the budget runs
   out — it never borrows more".
3. `CHANGELOG.md` `[Unreleased]`: Added router/ledger/bake-off; Changed sentiment/curator/strategist
   routing (if migrated); Removed single-model global config usage in those paths.
4. `OPERATIONS.md`: budget inspection command, alert on `HALT_INTEL`, key handling.
5. `Projects/financebot/Sources.md` (vault): catalog verification dates + benchmark sources.
6. Commit in reviewable units; no secrets, no `*.db` ledger with real spend (use a fixture DB).

### Reviewer gate

All `SPEC-W4-01..11` `PASS`/`FAIL` with `file:line`/test-id. Reviewer additionally verifies:

- a simulated day cannot exceed `$0.50` (run the test, not the claim);
- no code path calls a model without a reservation;
- no silent model substitution;
- model IDs/prices are dated and were re-verified (or explicitly marked unverified with fallback
  behavior);
- no real API key or spend data in the diff.

### PASS evidence

```bash
.venv/bin/python -m pytest tests/llm -q
.venv/bin/python -m pytest -q
grep -rn "OPENROUTER_API_KEY" --include=*.py . | grep -v tests   # env only, no literal
```

---

## 3. Exit criteria

1. All 11 items `PASS`; full suite green; earlier waves still green.
2. Budget ledger proves a simulated day ≤ `$0.50`, including concurrency and orphan recovery.
3. Cache prefix stable and hit-rate/savings reported.
4. Degradation deterministic and tested; no un-reserved call path.
5. `RD-07` (and `RD-05` LLM half) artifacts exist, with the quality floor enforced.
6. Only benchmarked roles are migrated; unbenchmarked roles keep the previous model.

## 4. Non-goals

- System 1 primary/escalation models (Wave 5).
- Polymarket/venue paper trading (Wave 6).
- Any spend above `$0.50/day`.
- Claiming model quality from vendor benchmarks.
