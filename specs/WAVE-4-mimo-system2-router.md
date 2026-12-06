---
project: financebot
wave: 4
slug: mimo-system2-router
title: "Lean Wave 4 — Cost-Bounded Hybrid System 2 Router (OpenRouter DeepSeek V4.1 Flash / Muse Ember + AGY Gemini 4 Carbon High)"
requirements: [FBOT-05, RD-05, RD-07]
status: active-lean-spec
authored: 2026-10-26
amended: 2026-12-05
amendment_decision: D-031
baseline_commit: 05ec15f
depends_on: WAVE-1, WAVE-2 (causal replay/cost accounting), WAVE-3 (intel items to digest)
authority: Vision.md (repository copy)
---
<!-- acceptance-protocol-link:start -->
**Acceptance protocol — applies to every item in this file.** Central protocol:
[`specs/ACCEPTANCE-PROTOCOL.md`](ACCEPTANCE-PROTOCOL.md) · per-item coverage inventory:
[`specs/ACCEPTANCE-COVERAGE.md`](ACCEPTANCE-COVERAGE.md) · pre-dispatch template:
[`specs/ACCEPTANCE-TEMPLATE.md`](ACCEPTANCE-TEMPLATE.md). Every `SPEC-W4-01..05` item in this
amended lean spec carries explicit contracts, mathematical invariants, pinned test IDs, and
targeted PASS evidence commands. **Vision-precedence closure (`ACCEPTANCE-COVERAGE.md` §3):**
the former `SPEC-W4-11` "explicitly marked unverified with fallback behavior" allowance is
**permanently voided**. Every runnable model spec (primary and fallback alike) MUST be backed
by a live-verified catalog capture (`tests/llm/fixtures/openrouter_catalog_verified.json`)
before wiring; unverified specs are non-runnable planning/test material only.
<!-- acceptance-protocol-link:end -->

# Lean Wave 4 — Cost-Bounded Hybrid System 2 Router

Final goal: production-ready **risk-adjusted, net-profitable autonomous multi-asset trading and
prediction-market platform**. Lean Wave 4 (`Decisions.md` `D-031`, owner-approved 2026-12-05, as amended by `D-033` 2026-12-06 permanently banning `z-ai/glm-5.3-flash` everywhere)
replaces the single-model LLM configuration (`config.py:292`) with a role-separated, cache-aware
**2-tier hybrid System 2 router (`src/llm/`)** protected by a durable SQLite **$0.50/day** hard
OpenRouter budget ledger and per-role daily AGY call caps. The LLM must never be the reason the
system loses money, and must never silently switch to an undeclared or unbudgeted model.

## 0. Entry gate

| # | Condition | Status |
|---|---|---|
| E1 | Waves 1–3 `PASS` and committed | Verified (`05ec15f`, 2,163/2,163 tests green) |
| E2 | Wave 2 cost model charges AI spend per decision (`SPEC-W2-07`) | Verified (`config.py:645`) |
| E3 | No new paid service beyond the already-approved OpenRouter `$0.50/day` budget + existing host AGY quota | Verified (`D-031`) |
| E4 | Secrets from env only (`OPENROUTER_API_KEY` → fallback `config.LLM_API_KEY_ENV` = `OPENAI_API_KEY`); never logged or committed | Enforced by `SPEC-W4-01` & `SPEC-W4-05` |
| E5 | All runnable primary and fallback models verified against live OpenRouter `/api/v1/models/<id>/endpoints` & `agy models` before wiring (`ACCEPTANCE-COVERAGE.md` §3 closed) | Verified (`tests/llm/fixtures/openrouter_catalog_verified.json`, 2026-12-05) |

## 1. Coverage map & traceability (`D-031` 11→5 consolidation)

| Requirement | Lean Wave 4 sub-scope | Spec ID | Replaces former IDs |
|---|---|---|---|
| **FBOT-05** | 2-tier hybrid router, live-verified catalog, strict OpenRouter client, headless read-only `agy` CLI client, versioned cache-aware prompts & strict JSON schemas | `SPEC-W4-01` | former W4-01, W4-02, W4-03, W4-07 |
| **FBOT-05** | Durable SQLite `$0.50/day` budget ledger (reserve → call → reconcile), AGY daily call caps, fallback chain semantics, deterministic degradation & `HALT_INTEL` | `SPEC-W4-02` | former W4-04, W4-05, W4-06 |
| **RD-07**, **RD-05** (LLM half) | Unified real capped (`≤$0.35`) bake-off snapshot + offline evaluator + quality-floor artifacts (`RD-07-model-bakeoff.md`, `RD-05-intel-llm.md`) | `SPEC-W4-03` | former W4-08, W4-10 |
| **FBOT-05** | Wave 3 Intel Digestor (`src/llm/digestor.py`) + benchmark-gated migration of `generate_sentiment.py`, `curate_universe.py`, `src/execution.py:3501,3581` (`src/strategist.py` remains pure math) | `SPEC-W4-04` | former W4-09 |
| Discipline | `README.md`, `README_SIMPLE.md`, `CHANGELOG.md`, `OPERATIONS.md`, secrets scan, independent Wave 4 closure gate | `SPEC-W4-05` | former W4-11 |

## 2. Approved 2-Tier Hybrid Routing (`D-031`)

| Tier | Roles | Primary (Verified 2026-12-05) | Fallback Chain (Ordered, Logged, Budget-Capped) | Daily Call Cap / Budget |
|---|---|---|---|---|
| **Tier-A (`fast`)** | `digestor`, `sentiment` | OpenRouter `deepseek/deepseek-v4.1-flash-1017` | OpenRouter `meta/muse-ember` | Hard `$0.50/day` shared OpenRouter SQLite cap |
| **Tier-B (`deep`)** | `curator`, `strategist` | Antigravity CLI `agy/gemini-4-carbon-high` (`$0.00` OpenRouter spend) | 1. OpenRouter `google/gemini-4-carbon` (`reasoning_effort="high"`)<br>2. OpenRouter `meta/muse-ember`<br>3. OpenRouter `deepseek/deepseek-v4.1-flash-1017` | AGY primary: `MAX_CURATOR_CALLS_PER_DAY=2`, `MAX_STRATEGIST_CALLS_PER_DAY=10`; OpenRouter fallbacks inside `$0.50/day` SQLite cap |

- `z-ai/glm-5.3-flash` is permanently banned everywhere per `D-033` (catalog, router, bake-off, `config.LLM_MODEL`, and all active/fallback paths); `config.LLM_MODEL` defaults to `deepseek/deepseek-v4.1-flash-1017` and setting a banned model fails closed.
- **Trust boundary (`D-029`/`D-030`/`D-031`):** strict fail-closed validation at external HTTP/CLI/SQLite/JSON/config boundaries; in-process Python callers are trusted; no in-process DRM (`ContextVar` mints or `weakref` registries).

## 3. Global invariants

1. **No un-reserved call.** Every OpenRouter and AGY call through `LLMService` must obtain a durable SQLite reservation before invoking any transport/CLI.
2. **No silent escalation or substitution.** Every fallback transition logs `role`, `from_model`, `to_model`, `reason`, `tier`, `escalated`, `degraded`, and `price_delta`. Cross-model provider echo substitution (outside declared canonical aliases) raises `ProviderError`.
3. **Hard `$0.50/day` OpenRouter ceiling.** Under any single-threaded or concurrent execution, OpenRouter spend is strictly bounded by `DAILY_LIMIT_USD = Decimal("0.50")` (and any unexpected provider-billed overrun clamps `remaining_usd` to `Decimal("0")`, logs `[budget] OVERRUN`, and trips `HALT_INTEL` immediately).
4. **No unverified runnable models (`ACCEPTANCE-COVERAGE.md` §3).** Every runnable `ModelSpec` (primary and fallback) must carry a live-verified `verified_at` and `source` matching `tests/llm/fixtures/openrouter_catalog_verified.json`. Runtime catalog age > `MODEL_VERIFICATION_MAX_AGE_DAYS` (30 days) logs a loud warning and degrades cleanly instead of crashing `financebot.service`; missing/unverified specs are refused at config load.
5. **Cache-aware by construction.** Stable prefix + rubric/schema precede volatile inputs on every role prompt; `prefix_hash` and `prompt_hash` are deterministic and recorded; `cache_control` breakpoints attach only to stable prefix messages.
6. **Deterministic degradation & quality floors.** Exhausted budget degrades deterministically (`NORMAL` → `CACHED_ONLY`/`DETERMINISTIC` → `HALT_INTEL` after 3 refusals) — never an empty string, never an unhandled crash into the trading loop, and never migrating a role whose bake-off fails `MIN_JSON_VALIDITY=0.98` or `MIN_ENTITY_PRECISION=0.95`.
7. **Zero live calls in `pytest`.** All unit/integration tests inject mock transports/runners; `ops/run_w4_bakeoff.py` is manual-only and hard-capped at `≤$0.35`.

---

## SPEC-W4-01 — Hybrid Router, Verified Catalog, OpenRouter & AGY Clients, Versioned Prompts

**Covers:** `FBOT-05` (routing, transport, cache-aware prompts, strict JSON schemas).

### Files
- `src/llm/models.py`
- `src/llm/router.py`
- `src/llm/client.py`
- `src/llm/agy_client.py`
- `src/llm/prompts.py`
- `tests/llm/test_router_and_clients.py`

### Contract

1. **`src/llm/models.py`:**
   - `Role = Literal["digestor", "sentiment", "curator", "strategist"]`
   - `Provider = Literal["openrouter", "antigravity"]`
   - `Tier = Literal["A", "B"]`
   - Typed exception hierarchy: `LLMError(RuntimeError)` → `OpenRouterError`, `AgyClientError`, `RateLimitedError(OpenRouterError)` (carries `retry_after_seconds: float | None`), `BudgetExceededError(LLMError)`, `ProviderError(LLMError)` (carries `status_code: int | None`, `retryable: bool`), `SchemaValidationError(LLMError)`, `RouteConfigError(ValueError)`.
   - Frozen dataclasses (all monetary rates are `Decimal`, never `float`; all datetimes timezone-aware UTC):
     - `ModelSpec(model_id: str, provider: Provider, tier: Tier, price_in_per_m: Decimal, price_out_per_m: Decimal, price_cache_read_per_m: Decimal, price_cache_write_per_m: Decimal, context_window: int, supports_structured_outputs: bool, supports_logprobs: bool, supports_reasoning_effort: bool, verified_at: datetime, source: str, canonical_aliases: tuple[str, ...] = (), cli_model_arg: str | None = None)`
     - `RoleRoute(role: Role, tier: Tier, primary: ModelSpec, fallbacks: tuple[ModelSpec, ...], max_output_tokens: int, temperature: float, require_structured: bool = True, require_logprobs: bool = False, reasoning_effort: str | None = None, daily_call_cap: int | None = None)`
     - `Usage(prompt_tokens: int, completion_tokens: int, cached_tokens: int = 0, cache_write_tokens: int = 0, reasoning_tokens: int = 0, provider_cost_usd: Decimal | None = None)` — validates non-negative ints and `cached_tokens <= prompt_tokens`; rejects missing/negative values.
     - `ChatRequest(model_id: str, messages: tuple[dict, ...], max_tokens: int, temperature: float, response_format: dict | None, json_schema: dict | None, logprobs: bool, cache_control: tuple[int, ...], idempotency_key: str, reasoning_effort: str | None = None, timeout_seconds: float = 90.0)`
     - `ChatResponse(model_id: str, requested_model_id: str, provider: Provider, content: str, usage: Usage, latency_ms: int, raw: dict, logprobs: tuple | None = None)`
     - `RenderedPrompt(role: Role, template_id: str, template_version: str, schema_id: str, schema_version: str, messages: tuple[dict, ...], json_schema: dict, response_format: dict, cache_control: tuple[int, ...], prefix_hash: str, prompt_hash: str)`

2. **`src/llm/router.py`:**
   - `ROUTER_VERSION = "2.0.0"`, `MODEL_VERIFICATION_MAX_AGE_DAYS = 30`.
   - Default verified catalog matches `tests/llm/fixtures/openrouter_catalog_verified.json` (checked by unit test).
   - `Router(catalog: Mapping[str, ModelSpec] | None = None, routes: Mapping[Role, RoleRoute] | None = None, *, clock=..., max_verification_age_days: int = MODEL_VERIFICATION_MAX_AGE_DAYS)`
   - Methods: `route_for(role: Role) -> RoleRoute`, `check_catalog_freshness(now: datetime | None = None) -> tuple[bool, list[str]]` (returns `(is_fresh, warnings)` — does NOT crash running service when a verified snapshot ages past 30 days; logs loud warning and exposes stale flag for clean degradation; unverified / missing `verified_at` or empty `source` fails closed at construction with `RouteConfigError`).
   - Enforces:
     - `I1` Every `ModelSpec` has timezone-aware `verified_at` and non-empty `source` (no unverified models in any runnable primary or fallback slot).
     - `I2` Primary and all fallbacks satisfy `route.require_structured` / `route.require_logprobs`; incapable spec raises `RouteConfigError`.
     - `I3` All prices are `Decimal >= 0`; `float` prices raise `RouteConfigError`.
     - `I4` Unknown role raises `RouteConfigError`; no silent default route.
     - `I5` Default routes implement `D-031` verbatim as amended by `D-033`: Tier-A (`digestor`, `sentiment`) = `deepseek/deepseek-v4.1-flash-1017` → `meta/muse-ember` (`z-ai/glm-5.3-flash` permanently banned everywhere); Tier-B (`curator` cap 2/day, `strategist` cap 10/day) = `agy/gemini-4-carbon-high` → `google/gemini-4-carbon` (`reasoning_effort="high"`) → `meta/muse-ember` → `deepseek/deepseek-v4.1-flash-1017`.

3. **`src/llm/client.py` (`OpenRouterClient`):**
   - `resolve_openrouter_api_key(env: Mapping[str, str] | None = None) -> str`: checks `OPENROUTER_API_KEY` first, then `config.LLM_API_KEY_ENV` (`OPENAI_API_KEY`); fails closed (`OpenRouterError`) if neither is non-empty; never includes key value in errors or logs.
   - `compute_idempotency_key(role: str, req_payload: Mapping[str, Any]) -> str`: deterministic SHA-256 hex digest.
   - `OpenRouterClient(*, api_key: str | None = None, base_url: str | None = None, transport=..., clock=..., sleeper=..., max_retries: int = 2, timeout_seconds: float = 90.0)`
   - `chat(req: ChatRequest, *, allowed_model_aliases: tuple[str, ...] = ()) -> ChatResponse`:
     - Injects `cache_control: {"type": "ephemeral"}` onto multipart content blocks for indices in `req.cache_control` without mutating caller dicts.
     - Retries up to `max_retries` (2) on HTTP `429` (honoring numeric `Retry-After` bounded by remaining deadline), `5xx`, or transient network/timeout errors with deterministic/bounded jitter.
     - **Never retries** HTTP `400`, `401`, `402`, `403`. HTTP `402` raises `BudgetExceededError`; `401`/`403`/`400` raise non-retryable `ProviderError`.
     - Validates non-empty `content`, mandatory `usage` (parses `prompt_tokens`, `completion_tokens`, `prompt_tokens_details.cached_tokens`, `prompt_tokens_details.cache_write_tokens`, `completion_tokens_details.reasoning_tokens`, and optional `usage.cost` as `Decimal`; missing `usage` raises `ProviderError`), and alias-safe model echo (`response.model == req.model_id` or in `allowed_model_aliases`; cross-model echo raises `ProviderError`).
     - No untyped exceptions escape; secrets never appear in logs or exception messages.

4. **`src/llm/agy_client.py` (`AgyClient`):**
   - Invokes unmodified headless CLI directly (NEVER an HTTP/socket proxy; NEVER reads/extracts credentials):
     ```
     <agy_bin> -p <prompt> --model <cli_model_arg> --mode plan --output-format json --json-schema <tmpfile> --disable-slash-commands --print-timeout <sec>s
     ```
   - `AgyClient(*, agy_bin: str | None = None, runner=..., clock=..., timeout_seconds: int = 180)`
   - Writes `req.json_schema` to a temporary file inside `tempfile.TemporaryDirectory()` (cleaned up in `finally`), passes `--mode plan` and `--disable-slash-commands` unconditionally.
   - Parses `agy --output-format json` wrapper (extracting structured result/content string cleanly; rejects empty/non-JSON output), returns `ChatResponse` with `provider="antigravity"`, `usage=Usage(prompt_tokens=..., completion_tokens=..., provider_cost_usd=Decimal("0"))`.
   - Missing binary (`FileNotFoundError`), permission denied (`PermissionError`), timeout (`subprocess.TimeoutExpired`), non-zero exit code, or quota error all raise typed retryable `AgyClientError(ProviderError)` so `LLMService` cleanly falls back to OpenRouter!

5. **`src/llm/prompts.py`:**
   - Pure deterministic builders for all 4 roles (`digestor@1.0.0`, `sentiment@1.0.0`, `curator@1.0.0`, `strategist@1.0.0`) with strict JSON Schemas (`additionalProperties: false`, explicit `required` fields).
   - Stable system prefix + rubric/schema placed FIRST (`messages[0]`, marked in `cache_control = (0,)` for cacheable roles like `digestor`), volatile payload placed LAST (`messages[1]`, deterministically serialized with `sort_keys=True`).
   - Computes `prefix_hash` (SHA-256 of stable prefix) and `prompt_hash` (SHA-256 of full canonical messages + template/schema versions).
   - `validate_json_output(raw_text: str, schema: dict) -> dict`: parses JSON (stripping optional markdown fence only if strict parse fails? No — strict JSON object parse first, fail closed with `SchemaValidationError` on missing required keys, extra keys under `additionalProperties: false`, wrong types, or out-of-range numeric bounds).
   - `build_repair_messages(rendered: RenderedPrompt, invalid_output: str, error: SchemaValidationError) -> tuple[dict, ...]`: constructs single repair turn on the **same model**.
   - Cache math helpers: `cache_hit_rate(usage: Usage) -> Decimal`, `cache_savings_usd(usage: Usage, model: ModelSpec) -> Decimal`.

### Pinned Required Tests (`tests/llm/test_router_and_clients.py`)
- `test_default_routes_match_d031_and_no_glm_fallback`
- `test_catalog_matches_verified_fixture_verbatim`
- `test_capability_mismatch_and_unknown_role_rejected`
- `test_unverified_spec_rejected_and_aged_spec_warns_without_crashing`
- `test_prices_require_decimal`
- `test_api_key_resolution_openrouter_then_openai_fail_closed`
- `test_openrouter_429_retry_after_and_retry_cap`
- `test_openrouter_no_retry_on_400_401_402_403`
- `test_openrouter_alias_safe_model_echo_and_cross_model_rejection`
- `test_openrouter_missing_usage_raises_and_parses_cache_and_provider_cost`
- `test_openrouter_secret_never_leaks_in_errors`
- `test_agy_client_invokes_readonly_plan_mode_and_parses_json`
- `test_agy_client_missing_binary_permission_timeout_raise_retryable_error`
- `test_prompt_prefix_hash_stable_volatile_last_and_schema_strict`
- `test_cache_hit_rate_and_savings_math`

### PASS evidence
```bash
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/llm/test_router_and_clients.py -q -p no:cacheprovider
```

---

## SPEC-W4-02 — Durable `$0.50/day` SQLite Budget Ledger & Fallback/Degradation Service

**Covers:** `FBOT-05` (hard daily budget, concurrency, orphan recovery, fallback semantics, deterministic degradation).

### Files
- `src/llm/ledger.py`
- `src/llm/service.py`
- `tests/llm/test_budget_and_service.py`

### Contract

1. **`src/llm/ledger.py` (`BudgetLedger`):**
   - `LEDGER_SCHEMA_VERSION = 1`
   - `DAILY_LIMIT_USD = Decimal("0.50")` (hard ceiling; constructor rejects `daily_limit_usd <= 0` or `daily_limit_usd > DAILY_LIMIT_USD`).
   - `RESERVATION_SAFETY_MULTIPLIER = Decimal("1.10")`
   - `HALT_REFUSAL_THRESHOLD = 3`
   - SQLite tables (`budget_days`, `calls`, `day_state`) with WAL mode + busy timeout; every reservation executes in a single `BEGIN IMMEDIATE` transaction (serialized across threads and processes).
   - **Conservative prompt token estimation (`D-031` #3):**
     ```
     estimated_prompt_tokens = ceil(len(canonical_messages_utf8_bytes) / 2) + 128
     max_cost_usd = ((estimated_prompt_tokens * price_in_per_m + max_tokens * price_out_per_m) / 1_000_000) * 1.10
     ```
     (For `provider == "antigravity"`, `max_cost_usd = Decimal("0")`; admission checks the role's `daily_call_cap` instead of OpenRouter USD.)
   - **Accurate OpenRouter billing (`D-031` #2):**
     ```
     uncached_in = prompt_tokens - cached_tokens
     computed_cost_usd = (
         uncached_in * price_in_per_m
         + cached_tokens * price_cache_read_per_m
         + cache_write_tokens * price_cache_write_per_m
         + completion_tokens * price_out_per_m
     ) / Decimal("1000000")
     actual_cost_usd = max(computed_cost_usd, usage.provider_cost_usd) if usage.provider_cost_usd is not None else computed_cost_usd
     ```
     Note: `reasoning_tokens` is recorded in `calls.reasoning_tokens` for observability and is NOT added again to `completion_tokens`.
   - **Overrun protection (`D-031` #3):** if `actual_cost_usd > reservation.reserved_usd` and causes `spent_usd > limit_usd`, book exact `actual_cost_usd`, clamp `DayTotals.remaining_usd` at `Decimal("0")`, log `[budget] OVERRUN`, and immediately persist `DegradationMode.HALT_INTEL` for that UTC day.
   - **AGY daily call caps:** `reserve(...)` enforces `daily_call_cap` per `(day, role, provider="antigravity")` atomically inside `BEGIN IMMEDIATE`, counting `reserved` + `reconciled` calls; released calls free the slot.
   - Methods: `reserve(...) -> Reservation`, `reconcile(reservation, *, usage, model) -> ReconciledCall`, `release(reservation, *, reason: str) -> None`, `day_totals(day: date) -> DayTotals`, `expire_orphans(*, older_than: timedelta) -> int`, `get_mode(day: date) -> DegradationMode`, `record_budget_refusal(day: date, *, role: str, reason: str) -> DegradationMode`, `daily_report(day: date) -> dict` (spent, remaining, calls by role/provider, cache_hit_rate, savings_usd, mode).
   - Day boundary is strictly UTC date (`reservation.day` is stamped at reserve time and reconciled/released against that same UTC day).

2. **`src/llm/service.py` (`LLMService`):**
   - `class DegradationMode(str, Enum): NORMAL = "normal"; CACHED_ONLY = "cached_only"; DETERMINISTIC = "deterministic"; HALT_INTEL = "halt_intel"`
   - `ServiceResult` dataclass: `ok: bool`, `role: Role`, `data: dict | None`, `served_model: str | None`, `provider: Provider | None`, `source: Literal["llm", "cached_only", "deterministic", "halt_intel"]`, `mode: DegradationMode`, `degraded: bool`, `escalated: bool`, `cost_usd: Decimal`, `cache_hit_rate: Decimal`, `savings_usd: Decimal`, `template_id: str`, `template_version: str`, `schema_id: str`, `schema_version: str`, `prefix_hash: str`, `prompt_hash: str`, `fallback_events: tuple[dict, ...]`, `reason: str | None`.
   - Execution flow for `LLMService.call(role, rendered_prompt, *, deterministic_fallback=None, cached_fallback=None, require_tier_b: bool = False) -> ServiceResult`:
     1. Check UTC day mode; if `HALT_INTEL`, make **zero** provider/CLI calls and return deterministic/halt result (`source="halt_intel"`, `degraded=True`).
     2. Build ordered candidate chain `[route.primary, *route.fallbacks]`. If `require_tier_b=True`, refuse Tier-A fallback candidates (or mark `degraded=True` and reject per `I2`).
     3. For each candidate:
        - Check `ledger.reserve(...)` BEFORE calling any client (invariant 1: no un-reserved call).
        - If budget refused on OpenRouter (or AGY daily call cap reached): try the next **cheaper/affordable** declared fallback candidate with explicit logged reason; never escalate to a pricier model on budget refusal.
        - Dispatch to `AgyClient` (`provider == "antigravity"`) or `OpenRouterClient` (`provider == "openrouter"`).
        - Always `ledger.release(reservation, reason=...)` on ANY transport/CLI exception; `ledger.reconcile(reservation, usage=..., model=...)` immediately on provider response (even if JSON validation later fails, because tokens were billed!).
        - Validate JSON against `rendered_prompt.json_schema`. On `SchemaValidationError`: perform **at most ONE repair retry on the SAME model** (with its own reservation!). Never switch models on a schema/400 error.
        - On retryable `ProviderError`/`RateLimitedError`/`AgyClientError`: log structured fallback event (`role`, `from_model`, `to_model`, `reason`, `tier`, `escalated`, `degraded`, `price_delta`) and advance to next fallback candidate.
     4. If all candidates fail due to budget exhaustion: call `ledger.record_budget_refusal(...)` (3 refusals ⇒ `HALT_INTEL` + `[budget]` telemetry/alert log) and return deterministic fallback output (`source="deterministic"` or `"cached_only"`, `degraded=True`) — never an unhandled exception into the trading loop.
     5. If all candidates fail due to provider outages: return deterministic fallback if supplied (`degraded=True`) or typed `ProviderError`.

### Pinned Required Tests (`tests/llm/test_budget_and_service.py`)
- `test_reserve_reduces_remaining_exact_decimal`
- `test_reconcile_releases_difference_and_respects_provider_cost`
- `test_reasoning_tokens_not_double_counted_and_cache_write_billed`
- `test_day_cannot_exceed_fifty_cent_limit_property`
- `test_concurrent_threads_and_processes_never_overspend`
- `test_overrun_clamps_remaining_and_trips_halt_intel`
- `test_release_on_error_and_orphan_expiry`
- `test_day_boundary_utc_and_historical_limit_auditable`
- `test_agy_daily_call_caps_enforced_and_zero_openrouter_spend`
- `test_agy_unavailable_falls_back_to_carbon_then_ember_then_deepseek`
- `test_schema_error_repairs_once_on_same_model_never_switches_model`
- `test_budget_exhaustion_degrades_deterministically_and_halts_after_three`
- `test_no_calls_attempted_after_halt_intel_until_next_utc_day`
- `test_escalation_and_tier_downgrade_logged_explicitly`

### PASS evidence
```bash
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/llm/test_budget_and_service.py -q -p no:cacheprovider
```

---

## SPEC-W4-03 — Unified Real Capped Bake-Off (`RD-07` & `RD-05` LLM Half)

**Covers:** `RD-07`, `RD-05` (LLM half; Polymarket half is Wave 6).

### Files
- `src/llm/bakeoff.py`
- `ops/run_w4_bakeoff.py` (manual-only capture script; NEVER run by `pytest`)
- `tests/llm/fixtures/w4_bakeoff_snapshot.json` (dated real capture, `≤$0.35` cap, zero secrets)
- `artifacts/research/RD-07-model-bakeoff.md`
- `artifacts/research/RD-05-intel-llm.md`
- `tests/llm/test_bakeoff.py`

### Contract
- Quality floors (non-negotiable):
  - `MIN_JSON_VALIDITY = 0.98`
  - `MIN_ENTITY_PRECISION = 0.95`
  - Any model below either floor is explicitly marked `FAIL` and **blocked from role migration** (no "cheap but bad" promotion).
- Evaluated candidates on production templates (`src/llm/prompts.py`) over the checked-in Wave 3 labeled corpus (`tests/intel/fixtures/rd01_sample_corpus.json` + `rd08_adversarial_corpus.json` passed events):
  - Tier-A candidates: `deepseek/deepseek-v4.1-flash-1017`, `meta/muse-ember` (`z-ai/glm-5.3-flash` permanently banned everywhere per `D-033`; not a candidate or baseline).
  - Tier-B sample: `agy/gemini-4-carbon-high` (on representative curator/strategist scenarios, `$0.00` OpenRouter spend) + OpenRouter fallback economics table.
- Metrics computed deterministically from snapshot (`src/llm/bakeoff.py`):
  - `json_validity`, `entity_precision`, `entity_recall`, `causal_horizon_accuracy`, `grounding_rate` (cited `event_id`s present in input batch), `hallucination_rate` (`1 - grounding_rate`), `latency_p50_ms`, `latency_p95_ms` (labelled as local-network measurement), `cache_hit_rate`, `cost_per_successful_decision_usd`, `cost_per_1k_items_usd` (recomputed from measured token profiles, never sticker price alone).
- Hard capture cap: `ops/run_w4_bakeoff.py` enforces `MAX_BAKEOFF_BUDGET_USD = Decimal("0.35")` via `BudgetLedger` before every OpenRouter call.
- Artifacts record capture date, model IDs, verified prices, template/schema versions, exact metrics, failing candidates documented as failing, and clear per-role migration eligibility (`ELIGIBLE` / `BLOCKED`).

### Pinned Required Tests (`tests/llm/test_bakeoff.py`)
- `test_metric_recomputation_on_synthetic_known_answers`
- `test_quality_floor_rejects_cheap_bad_model`
- `test_cost_per_1k_items_recomputed_from_measured_usage`
- `test_committed_bakeoff_snapshot_schema_and_recomputation`
- `test_rd07_and_rd05_artifacts_exist_and_match_snapshot`
- `test_bakeoff_suite_makes_zero_network_calls`

### PASS evidence
```bash
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/llm/test_bakeoff.py -q -p no:cacheprovider
```

---

## SPEC-W4-04 — Wave 3 Intel Digestor & Benchmark-Gated Caller Migration

**Covers:** `FBOT-05` (intel digestion & earned migration).

### Files
- `src/llm/digestor.py`
- `config.py` (around L286–325: add `LLM_DAILY_BUDGET_USD` capped `<= 0.50`, `LLM_LEDGER_PATH`, `MAX_STRATEGIST_CALLS_PER_DAY = 10`, `MAX_CURATOR_CALLS_PER_DAY = 2`, `AGY_CLI_BIN`, `AGY_ENABLED`; `LLM_MODEL` at L292 defaults to `deepseek/deepseek-v4.1-flash-1017` per `D-033`, banned models fail closed)
- `generate_sentiment.py` (migrate `role="sentiment"` only if `SPEC-W4-03` cleared quality floor)
- `curate_universe.py` (migrate `role="curator"` with Wave 3 intel digests + structured output only if `SPEC-W4-03` cleared quality floor; preserve hard liquidity/sector validation)
- `src/execution.py` (L3501 `_strategist_consult`, L3581 `_strategist_negotiate_reentry`: migrate `role="strategist"` with Wave 3 intel context, daily call cap, `KEEP`/`uphold` fail-safe; keep `src/strategist.py` 100% pure portfolio math!)
- `tests/llm/test_role_migration.py`

### Invariants
- `I1` Migration gate: `check_migration_eligible(role, bakeoff_snapshot)` verifies the committed `SPEC-W4-03` snapshot passes quality floors for that role; any unbenchmarked or failing role stays on legacy `config.LLM_MODEL` (never silently migrated).
- `I2` `src/llm/digestor.py` consumes Wave 3 filtered `IntelEvent`s, batches them into the cache-aware `digestor@1.0.0` prompt, verifies every cited `event_id` exists in the input batch (rejects hallucinated citations), and emits deterministic rule-based briefs (`source="deterministic"`, `llm_used=False`) on budget exhaustion.
- `I3` `generate_sentiment.py` preserves prior `daily_sentiment.json` untouched on budget exhaustion or provider failure (oneshot exits non-zero cleanly, never corrupts on-disk file).
- `I4` `curate_universe.py` preserves deterministic liquidity floor & max-per-sector caps and keeps prior `active_universe.json` on failure.
- `I5` `src/execution.py` strategist consults enforce `MAX_STRATEGIST_CALLS_PER_DAY` (10), fail safe to `("keep", ...)` / `("uphold", ...)`, and `src/strategist.py` remains strictly LLM-free (AST import guard test).
- `I6` **High-Risk Path Review (`D-032`):** because `SPEC-W4-04` modifies `src/execution.py`, explicitly call out `src/execution.py` in the `Reviewer — Claude Sonnet 5.5` audit brief and run both `tests/llm/test_role_migration.py` and `tests/test_execution_hybrid.py` before merge (single independent reviewer per `D-032`; no `alt-reviewer`; stop and escalate to owner on 2nd `FAIL`).

### Pinned Required Tests (`tests/llm/test_role_migration.py`)
- `test_unbenchmarked_or_failing_role_blocked_from_migration`
- `test_digestor_batches_wave3_events_and_rejects_hallucinated_event_ids`
- `test_digestor_budget_exhaustion_produces_deterministic_brief`
- `test_sentiment_routes_via_llm_service_and_preserves_prior_file_on_budget_halt`
- `test_curator_routes_via_llm_service_and_enforces_liquidity_and_sector_caps`
- `test_strategist_consult_uses_llm_service_enforces_daily_cap_and_fails_safe_keep`
- `test_interday_strategist_module_remains_pure_math_no_llm_imports`
- `test_config_daily_budget_clamped_or_rejected_above_fifty_cents`

### PASS evidence
```bash
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/llm/test_role_migration.py tests/test_execution_hybrid.py -q -p no:cacheprovider
```

---

## SPEC-W4-05 — Docs, Runbook, Secrets Hygiene & Independent Wave 4 Closure Gate

**Covers:** discipline (`AGENTS.md`, `OPERATIONS.md`, `Vision.md`).

### Files
- `README.md` (router architecture, 2-tier role table, `$0.50/day` SQLite budget ledger schema, degradation modes, env vars `OPENROUTER_API_KEY`/`OPENAI_API_KEY`, `LLM_DAILY_BUDGET_USD <= 0.50`, spend inspection command)
- `README_SIMPLE.md` (plain-English "$0.50/day hard cap; switches to deterministic rules when budget runs out — never borrows more")
- `CHANGELOG.md` (`[Unreleased]` entries for Wave 4 router, ledger, bake-off, digestor, and role migrations)
- `OPERATIONS.md` (budget inspection command, `HALT_INTEL` alert, `OPENROUTER_API_KEY`/`OPENAI_API_KEY` handling, and `User=financebot` `agy` host-setup note — `/opt/financebot` remains untouched on Wave 2 paper build)
- `specs/ACCEPTANCE-COVERAGE.md` (record Lean Wave 4 amendment pointer + closure of §3 Vision-precedence conflict)

### Reviewer Gate (Strictly Read-Only, No Unverified Loophole)
Every `SPEC-W4-01..05` must be `PASS` with `file:line` and reviewer-executed command output. The closure gate verifies:
1. Simulated day + concurrent tests prove OpenRouter spend never exceeds `$0.50/day` and AGY daily caps hold.
2. Zero un-reserved LLM call paths in `src/llm/` and migrated callers.
3. Zero silent model substitution and zero banned-model (`z-ai/glm-5.3-flash` per `D-033`) usage in any catalog, config, or active Tier-A/Tier-B chain.
4. Every runnable primary and fallback model is live-verified in `tests/llm/fixtures/openrouter_catalog_verified.json` (zero unverified runnable models).
5. Zero API secrets and zero real-spend `*.db` files in repo/diff.
6. Full test suite (`tests/llm`, `tests/intel`, and repo-wide `pytest -q`) 100% green offline.

### PASS evidence (Wave Gate)
```bash
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/llm -q -p no:cacheprovider
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/intel -q -p no:cacheprovider
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest -q -p no:cacheprovider
grep -rnE "OPENROUTER_API_KEY|OPENAI_API_KEY" --include="*.py" . | grep -v tests
git status --porcelain
```

## 4. Exit criteria
1. All 5 lean items (`SPEC-W4-01`..`SPEC-W4-05`) independently reviewer-`PASS`ed; full repo suite green; Waves 1–3 still green.
2. Budget ledger proves a simulated day ≤ `$0.50` OpenRouter spend under concurrency + orphan recovery; AGY daily call caps hold.
3. Cache prefix stability and hit-rate/savings reporting verified.
4. Deterministic degradation & `HALT_INTEL` verified; zero un-reserved call paths.
5. `RD-07` and `RD-05` LLM half artifacts backed by real capped (`≤$0.35`) snapshot and offline recomputation tests, with quality floor enforced.
6. Only benchmark-passing roles migrated; `/opt/financebot` untouched.

## 5. Non-goals
- System 1 primary/escalation models (`perplexity/pplx-decider-v1.1-27b`, `typesafe/jev-1.14` — Wave 5).
- Polymarket/Hyperliquid paper trading (Wave 6).
- Any spend above `$0.50/day`.
- Wrapping `agy` in an HTTP/socket proxy or extracting AGY credentials.
- Claiming model quality from vendor benchmarks alone.
