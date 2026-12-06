---
project: financebot
wave: 5
slug: system1-tactical-rubric
title: "Lean Wave 5 — Event-Driven Native System 1 Tactical Rubric (OpenRouter /api/alpha/decisions)"
requirements: [FBOT-06, RD-04, RD-06]
status: active-lean-spec
authored: 2026-10-26
amended: 2026-12-06
amendment_decision: D-034
baseline_commit: 2fead7b
depends_on: WAVE-1, WAVE-2 (calibration via replay), WAVE-3 (event triggers/intel), WAVE-4 (untouched $0.50/day System 2)
authority: Vision.md (repository copy)
---
<!-- acceptance-protocol-link:start -->
**Acceptance protocol — applies to every item in this file.** Central protocol:
[`specs/ACCEPTANCE-PROTOCOL.md`](ACCEPTANCE-PROTOCOL.md) · per-item coverage inventory:
[`specs/ACCEPTANCE-COVERAGE.md`](ACCEPTANCE-COVERAGE.md) · pre-dispatch template:
[`specs/ACCEPTANCE-TEMPLATE.md`](ACCEPTANCE-TEMPLATE.md). Every `SPEC-W5-01..05` item in this
amended lean spec carries explicit contracts, shared Python interfaces, mathematical invariants,
pinned test IDs, and targeted PASS evidence commands. Single-reviewer discipline applies per
`Decisions.md` `D-032` (`Reviewer — Claude Sonnet 5.5`, read-only; no `alt-reviewer`; 2-fail
owner escalation; pragmatic blocking bar). `D-033` permanent ban (`z-ai/glm-5.3-flash`,
`gpt-6.1-terra`) and `D-029`/`D-030` trust boundary (validate strictly at external HTTP/SQLite/
disk/config boundaries; in-process Python callers are trusted; no in-process DRM) apply throughout.
<!-- acceptance-protocol-link:end -->

# Lean Wave 5 — Event-Driven Native System 1 Tactical Rubric

Final goal: production-ready **risk-adjusted, net-profitable autonomous multi-asset trading and
prediction-market platform**. Lean Wave 5 (`Decisions.md` `D-034`, owner-approved 2026-12-06) adds
a fast, **event-driven**, **3-way calibrated** System 1 tactical gate over OpenRouter's live-verified
native Decisions API (`POST https://openrouter.ai/api/alpha/decisions`) using a single native model
(**`~perplexity/pplx-decider-latest`**, verified `2026-12-06T03:50:41Z` resolving to
`perplexity/pplx-decider-v1.2-20261016` at `$0.020/M` input, `$0.00/M` output), inside a dedicated
**`$0.10/day`** SQLite budget ledger (`models/system1_budget_ledger.db`) completely isolated from
Wave 4's `$0.50/day` ledger (`src/llm/` untouched). Microstructure features, net-edge hurdles, limit
pricing, and risk limits remain 100% deterministic in code. Entry size modulation remains locked at
`1.0×` and `FINANCEBOT_SYSTEM1_ENABLED=false` until post-deploy live out-of-sample calibration
(`n >= 200`) passes.

## 0. Entry gate

| # | Condition | Status |
|---|---|---|
| E1 | Waves 1–4 `PASS` and committed | Verified (`2fead7b`, 2,274/2,274 tests green) |
| E2 | Live probe to `POST https://openrouter.ai/api/alpha/decisions` with `~perplexity/pplx-decider-latest` verified `200 OK` | Verified (`2026-12-06T03:50:41Z`, `artifacts/research/systemone-protocol.md`, `tests/system1/fixtures/systemone_protocol_verified.json`) |
| E3 | Wave 4 System 2 (`src/llm/ledger.py`, `src/llm/service.py`, `$0.50/day`) remains untouched; System 1 uses separate `$0.10/day` ledger | Enforced (`D-034`, `SPEC-W5-01`) |
| E4 | Wave 3 events carry `event_id`, `available_at`, gate verdict, causal horizon, and `AmbiguousEntity.candidates` | Verified (`05ec15f`) |
| E5 | Wave 2 replay cost accounting & deterministic execution core intact | Verified (`acf3302`) |

## 1. Coverage map & traceability (`D-034` 11→5 consolidation)

| Requirement | Lean Wave 5 sub-scope | Spec ID | Replaces former IDs |
|---|---|---|---|
| **FBOT-06** | Native Decisions client (`POST /api/alpha/decisions`, `~perplexity/pplx-decider-latest`), dedicated `$0.10/day` SQLite ledger, deterministic kill switch, `config.py` constants | `SPEC-W5-01` | former W5-01, W5-07, W5-08 |
| **FBOT-06** | Event-driven triggers (0 periodic polling), 3-way `choice` rubrics + optional `entity_disambiguation` seam, deterministic separation + thin default-off `system1_gate=None` hook in `src/tactical_executor.py` | `SPEC-W5-02` | former W5-02, W5-03, W5-04 |
| **FBOT-06** | Out-of-sample calibration harness (Brier, skill, 10-bin ECE, day-blocked 95% bootstrap CI, `--status` CLI) & locked `1.0×` entry size modulation gate | `SPEC-W5-03` | former W5-05, W5-06 |
| **RD-04**, **RD-06** | Capped (`≤ $0.08`) live evaluation capture (`ops/run_w5_system1_eval.py`) + offline evaluator (`src/system1/eval_rd04_rd06.py`) & honest `inconclusive` `RD-04` / `RD-06` artifacts | `SPEC-W5-04` | former W5-09, W5-10 |
| Discipline | `README.md`, `README_SIMPLE.md`, `CHANGELOG.md`, `OPERATIONS.md` (incl. §7 `n >= 200` milestone), `specs/ACCEPTANCE-COVERAGE.md`, independent Wave 5 closure gate | `SPEC-W5-05` | former W5-11 |

## 2. Global invariants

1. **Event-driven only.** No periodic per-symbol polling. A 24h simulation with zero events produces zero calls.
2. **Single native 3-way `choice` model (`D-034`).** `~perplexity/pplx-decider-latest` on `POST https://openrouter.ai/api/alpha/decisions` exclusively. No raw `noul` 0.50 thresholding; no `typesafe/jev-1.14`; no chat models; low confidence emits `abstain`. `D-033` banned models (`z-ai/glm-5.3-flash`, `gpt-6.1-terra`) fail closed everywhere.
3. **Deterministic math stays deterministic.** Microstructure features, net-edge hurdles, limit prices, `order_style`, `MAX_POSITION_SIZE`, and exits remain in deterministic code. `src/system1/` must never import `src.broker` or construct `OrderIntent`.
4. **No size modulation before out-of-sample calibration.** Entry size multiplier stays locked at `1.0×` unless `n >= 200` out-of-sample decisions pass all 6 calibration gate criteria and the artifact is fresh (`<= 30` days). Exits are never modulated.
5. **Kill switch & default OFF.** `FINANCEBOT_SYSTEM1_ENABLED=false` by default; `FINANCEBOT_SYSTEM1_KILL_SWITCH=true`, `models/system1_kill`, ledger halt, protocol drift, or 3 consecutive schema errors immediately return behavior byte-identically to the deterministic path with 0 calls.
6. **Isolated `$0.10/day` budget ledger.** Every System 1 call reserves before HTTP and reconciles exact `Decimal` cost after against `models/system1_budget_ledger.db`. Wave 4 `src/llm/ledger.py` and `src/llm/service.py` are NEVER modified.
7. **100% offline `pytest`.** All tests inject mock transports; zero live network/CLI calls in `pytest`; zero `*.db` files or secrets committed.

---

## SPEC-W5-01 — Native System One Client, Dedicated `$0.10/day` Ledger & Kill Switch

**Covers:** `FBOT-06` (client, protocol adapter, dedicated budget ledger, kill switch, model guard).

### Files
- `src/system1/__init__.py`
- `src/system1/ledger.py`
- `src/system1/kill_switch.py`
- `src/system1/client.py`
- `config.py` (System 1 constants block)
- `tests/system1/test_client_ledger_killswitch.py`

### Contract

1. **`src/system1/ledger.py`:**
   ```python
   SYSTEM1_LEDGER_SCHEMA_VERSION = 1
   SYSTEM1_DAILY_LIMIT_USD = Decimal("0.10")
   SYSTEM1_RESERVATION_SAFETY_MULTIPLIER = Decimal("1.10")
   SYSTEM1_HALT_REFUSAL_THRESHOLD = 3
   SYSTEM1_PRICE_IN_PER_M_USD = Decimal("0.020")
   SYSTEM1_PRICE_OUT_PER_M_USD = Decimal("0.00")

   class SystemOneLedgerError(RuntimeError): ...
   class SystemOneBudgetExceededError(SystemOneLedgerError): ...

   class SystemOneMode(str, Enum):
       NORMAL = "normal"
       SYSTEM1_HALT = "system1_halt"

   @dataclass(frozen=True)
   class SystemOneUsage:
       input_tokens: int
       output_tokens: int
       provider_cost_usd: Decimal | None = None

   @dataclass(frozen=True)
   class SystemOneReservation:
       reservation_id: str
       day: date
       model_id: str
       rubric_id: str
       idempotency_key: str
       reserved_usd: Decimal
       estimated_input_tokens: int
       created_at: datetime

   @dataclass(frozen=True)
   class SystemOneDayTotals:
       day: date
       limit_usd: Decimal
       spent_usd: Decimal
       reserved_usd: Decimal
       remaining_usd: Decimal
       call_count: int
       refusal_count: int
       mode: SystemOneMode

   class SystemOneBudgetLedger:
       def __init__(self, db_path: str | Path, *, daily_limit_usd: Decimal = SYSTEM1_DAILY_LIMIT_USD, clock=...) -> None: ...
       def estimate_max_cost_usd(self, payload_bytes: int, *, price_in_per_m: Decimal = ..., price_out_per_m: Decimal = ...) -> Decimal: ...
       def compute_actual_cost_usd(self, usage: SystemOneUsage, *, price_in_per_m: Decimal = ..., price_out_per_m: Decimal = ...) -> Decimal: ...
       def reserve(self, *, model_id: str, rubric_id: str, idempotency_key: str, payload_bytes: int, now: datetime | None = None) -> SystemOneReservation: ...
       def reconcile(self, reservation: SystemOneReservation, *, usage: SystemOneUsage, resolved_model: str | None = None, now: datetime | None = None) -> Decimal: ...
       def release(self, reservation: SystemOneReservation, *, reason: str, now: datetime | None = None) -> None: ...
       def expire_orphans(self, *, older_than: timedelta, now: datetime | None = None) -> int: ...
       def trip_halt(self, *, reason: str, day: date | None = None, now: datetime | None = None) -> None: ...
       def is_halted(self, day: date | None = None, *, now: datetime | None = None) -> bool: ...
       def day_totals(self, day: date | None = None, *, now: datetime | None = None) -> SystemOneDayTotals: ...
       def daily_report(self, day: date | None = None, *, now: datetime | None = None) -> dict[str, Any]: ...
   ```
   - Rejects `daily_limit_usd <= 0`, `> Decimal("0.10")`, non-`Decimal`, or non-finite values.
   - Uses WAL mode + `busy_timeout` + `BEGIN IMMEDIATE` for atomic multi-thread/multi-process serialization.
   - Conservative upper bound: `estimated_input_tokens = ceil(payload_bytes / 2) + 128`, `reserved_usd = (estimated_input_tokens * price_in_per_m / 1_000_000) * 1.10`.
   - Reconciles `actual_cost_usd = max(computed_cost_usd, usage.provider_cost_usd)` if `usage.provider_cost_usd is not None`.
   - Overrun (`spent_usd > limit_usd`) books exact cost, clamps `remaining_usd` to `Decimal("0")`, logs `[system1] OVERRUN`, and persists `SYSTEM1_HALT` for that UTC day.
   - 3 budget refusals on a UTC day automatically persist `SYSTEM1_HALT`. Never touches Wave 4 `models/llm_budget_ledger.db`.

2. **`src/system1/kill_switch.py`:**
   ```python
   SCHEMA_ERROR_TRIP_THRESHOLD = 3

   @dataclass(frozen=True)
   class KillSwitchStatus:
       engaged: bool
       reason: str | None
       enabled_flag: bool
       env_kill_flag: bool
       file_latched: bool
       ledger_halted: bool
       in_memory_latched: bool
       consecutive_schema_errors: int
       engagement_count: int

   class SystemOneKillSwitch:
       def __init__(self, *, kill_file_path: str | Path | None = None, ledger: SystemOneBudgetLedger | None = None, enabled: bool | None = None, env_kill_switch: bool | None = None, schema_error_threshold: int = SCHEMA_ERROR_TRIP_THRESHOLD, clock=...) -> None: ...
       def is_engaged(self, *, now: datetime | None = None) -> bool: ...
       def status(self, *, now: datetime | None = None) -> KillSwitchStatus: ...
       def engage(self, reason: str, *, persist_file: bool = True, now: datetime | None = None) -> None: ...
       def record_schema_error(self, reason: str = "schema_error", *, now: datetime | None = None) -> bool: ...
       def record_success(self) -> None: ...
       def clear(self, *, remove_file: bool = False) -> None: ...
   ```
   - Checks `enabled=False`, `env_kill_switch=True`, in-memory latch, persistent `models/system1_kill` file, and `ledger.is_halted()`.
   - Logs `[system1] KILL SWITCH <reason>` on every engagement, increments `engagement_count`, and never raises into the trading loop.
   - `engage()` latches in-memory FIRST so an `OSError` writing `models/system1_kill` still fails closed.
   - `record_schema_error()` auto-engages + persists kill file on `>= 3` consecutive schema errors; `record_success()` resets the consecutive counter without clearing an already-engaged latch.

3. **`src/system1/client.py`:**
   ```python
   SYSTEMONE_PROTOCOL_VERSION = "2026-12-06-verified"
   SYSTEMONE_ENDPOINT = "https://openrouter.ai/api/alpha/decisions"
   SYSTEMONE_ALLOWED_ENDPOINTS: frozenset[str] = frozenset({SYSTEMONE_ENDPOINT})
   SYSTEMONE_DEFAULT_MODEL = "~perplexity/pplx-decider-latest"
   SYSTEMONE_ALLOWED_MODEL_PREFIX = "perplexity/pplx-decider-"
   BANNED_MODELS: frozenset[str] = frozenset({"z-ai/glm-5.3-flash", "gpt-6.1-terra"})

   class SystemOneError(RuntimeError): ...
   class SystemOneSchemaError(SystemOneError): ...
   class SystemOneUnavailableError(SystemOneError): ...
   class SystemOneRateLimitError(SystemOneError): ...

   @dataclass(frozen=True)
   class SystemOneRequest:
       model_id: str
       question_key: str
       instructions: str
       state: tuple[str, ...]
       choices: tuple[str, str, str]
       criteria: tuple[tuple[str, str], ...]
       metadata: dict[str, Any] = field(default_factory=dict)

   @dataclass(frozen=True)
   class SystemOneResponse:
       requested_model_id: str
       model_id: str
       question_key: str
       choice: str
       choice_probabilities: dict[str, float]
       confidence: float | None
       usage: SystemOneUsage
       latency_ms: int
       idempotency_key: str
       provider: str | None
       raw: dict[str, Any]

   def resolve_openrouter_api_key(env: Mapping[str, str] | None = None) -> str: ...
   def compute_idempotency_key(req: SystemOneRequest) -> str: ...
   def validate_system1_model(model_id: str) -> str: ...

   class SystemOneClient:
       def __init__(self, *, endpoint: str = SYSTEMONE_ENDPOINT, api_key: str | None = None, ledger: SystemOneBudgetLedger, kill_switch: SystemOneKillSwitch | None = None, transport=None, clock=..., sleeper=..., max_retries: int = 1, timeout_seconds: float = 30.0) -> None: ...
       def decide(self, req: SystemOneRequest) -> SystemOneResponse: ...
   ```
   - Strict endpoint allow-list: rejects any URL other than `https://openrouter.ai/api/alpha/decisions`.
   - Single-model enforcement: only `~perplexity/pplx-decider-latest` or `perplexity/pplx-decider-*` permitted; rejects `typesafe/*`, chat models, and `D-033` banned models (`glm-5.3-flash`, `gpt-6.1-terra`) on both request and provider echo.
   - Matches verified fixture `tests/system1/fixtures/systemone_protocol_verified.json`: sends `{model, state, questions: {question_key: {type: "choice", instructions, criteria}}}` and validates `answers[question_key]` (`type == "choice"`, exact 3 echoed choices, `choice in choices`, finite probabilities in `[0, 1]` summing in `[0.99, 1.01]`) plus mandatory `usage.{input_tokens, output_tokens}`.
   - Checks `kill_switch.is_engaged()` BEFORE reserving or calling HTTP.
   - Reuses the single reservation and deterministic `Idempotency-Key` across bounded HTTP `429` Retry-After retry (zero double-charging); releases reservation on transport/HTTP errors.
   - Protocol drift (missing `answers`, `type != "choice"`, non-3-way response) engages `kill_switch` (`protocol_drift`) and raises `SystemOneUnavailableError`.
   - Schema violations increment `kill_switch.record_schema_error(...)` and raise `SystemOneSchemaError`. Secrets never appear in logs or exception messages.

4. **`config.py` System 1 constants:**
   - `parse_system1_daily_budget_usd(raw) -> Decimal` (fail-closed `<= 0` or `> Decimal("0.10")`).
   - `validate_system1_model_config(raw: str) -> str` (rejects banned models and non-Perplexity-Decider models).
   - `SYSTEM1_ENABLED = _env_flag("FINANCEBOT_SYSTEM1_ENABLED", False)`
   - `SYSTEM1_KILL_SWITCH = _env_flag("FINANCEBOT_SYSTEM1_KILL_SWITCH", False)`
   - `SYSTEM1_ENDPOINT = "https://openrouter.ai/api/alpha/decisions"`
   - `SYSTEM1_MODEL = validate_system1_model_config(os.environ.get("FINANCEBOT_SYSTEM1_MODEL", "~perplexity/pplx-decider-latest"))`
   - `SYSTEM1_DAILY_BUDGET_USD = parse_system1_daily_budget_usd(os.environ.get("FINANCEBOT_SYSTEM1_DAILY_BUDGET_USD", "0.10"))`
   - `SYSTEM1_LEDGER_PATH = os.environ.get("FINANCEBOT_SYSTEM1_LEDGER_PATH", "models/system1_budget_ledger.db")`
   - `SYSTEM1_KILL_FILE_PATH = os.environ.get("FINANCEBOT_SYSTEM1_KILL_FILE_PATH", "models/system1_kill")`
   - `SYSTEM1_MAX_CALLS_PER_SYMBOL_PER_HOUR`, `SYSTEM1_MAX_CALLS_PER_DAY`

### Pinned Required Tests (`tests/system1/test_client_ledger_killswitch.py`)
- `test_verified_protocol_fixture_parses_cleanly`
- `test_endpoint_allowlist_rejects_other_urls`
- `test_model_validation_allows_pplx_decider_and_rejects_banned_or_other_models`
- `test_choice_probability_validation_and_schema_errors`
- `test_protocol_drift_trips_kill_switch_and_raises_unavailable`
- `test_429_retry_after_reuses_reservation_without_double_charge`
- `test_secret_never_leaks_in_errors`
- `test_ledger_enforces_ten_cent_ceiling_and_reconciles_provider_cost`
- `test_ledger_concurrent_threads_never_overspend`
- `test_ledger_release_on_error_and_orphan_expiry`
- `test_ledger_overrun_and_three_refusals_trip_system1_halt_without_touching_wave4`
- `test_kill_switch_flags_file_persistence_and_in_memory_fallback_on_io_error`
- `test_kill_switch_auto_engages_after_three_consecutive_schema_errors`
- `test_config_system1_defaults_and_fail_closed_guards`

### PASS evidence
```bash
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/system1/test_client_ledger_killswitch.py tests/llm -q -p no:cacheprovider
```

---

## SPEC-W5-02 — Event-Driven Triggers, 3-Way Rubrics & Deterministic Separation

**Covers:** `FBOT-06` (event-driven triggers, 3-way rubrics + optional `entity_disambiguation` seam, deterministic execution separation).

### Files
- `src/system1/triggers.py`
- `src/system1/rubrics.py`
- `src/tactical_executor.py` (thin default-off `system1_gate=None` hook)
- `tests/system1/test_triggers_rubrics_separation.py`

### Anchors (`src/tactical_executor.py`)
| File:line | Contract |
|---|---|
| `src/tactical_executor.py:782-867` | Limit price, `order_style`, `MAX_POSITION_SIZE`, `OrderIntent` remain 100% deterministic |
| `src/tactical_executor.py:914-999` | `TacticalExecutor.__init__` accepts optional `system1_gate: object | None = None` |
| `src/tactical_executor.py:2286-2319` | Entry-only opt-in `system1_gate` check strictly AFTER `_entry_gates_pass(...)` and ONLY when `config.SYSTEM1_ENABLED` is `True` |
| `src/tactical_executor.py:2546-2565` | Deterministic `evaluate_net_edge` breakdown untouched |
| `src/system1/*` | Must NEVER import `src.broker` or `OrderIntent` (AST guard test) |

### Contract

1. **`src/system1/triggers.py`:**
   ```python
   TRIGGER_VERSION = "1.0.0"

   class TriggerReason(str, Enum):
       NEW_MATERIAL_EVENT = "new_material_event"
       CANDIDATE_THRESHOLD = "candidate_threshold"
       THESIS_INVALIDATION = "thesis_invalidation"
       MANUAL = "manual"

   @dataclass(frozen=True)
   class Trigger:
       reason: TriggerReason
       symbol: str
       event_id: str | None
       detail: dict[str, Any] = field(default_factory=dict)

   @dataclass(frozen=True)
   class TriggerCollectionResult:
       triggers: tuple[Trigger, ...]
       dropped: tuple[tuple[Trigger, str], ...]
       counts_by_reason: dict[str, int]

   def collect_triggers(
       *,
       store=None,
       events=None,
       positions=None,
       allocation=None,
       now: datetime,
       last_run: datetime | None = None,
       last_seen_event_ids: AbstractSet[str] = frozenset(),
       candidate_edges: Mapping[str, tuple[float, float]] | None = None,
       regime_flips: AbstractSet[str] = frozenset(),
       stop_breaches: AbstractSet[str] = frozenset(),
       manual_triggers: Sequence[Trigger] = (),
       recent_call_timestamps: Mapping[str, Sequence[datetime]] | None = None,
       max_calls_per_symbol_per_hour: int = 3,
       max_calls_per_day: int = 100,
       threshold_band_pct: float = 0.20,
   ) -> TriggerCollectionResult: ...
   ```
   - Pure deterministic function over PIT events/store, positions, allocation, and explicit inputs; zero timers, zero periodic per-symbol polling.
   - `NEW_MATERIAL_EVENT`: gate-passed event (`gate_passed == True` or `verdict == "PASS"`) with `available_at` in `(last_run, now]` (and `available_at <= now` strictly PIT-safe) affecting a held or candidate symbol, deduplicated by `event_id` against `last_seen_event_ids` and within-call duplicates.
   - `CANDIDATE_THRESHOLD`: entry candidate where `|expected_edge_bps - required_hurdle_bps| <= threshold_band_pct * abs(required_hurdle_bps)` (handles zero hurdle cleanly).
   - `THESIS_INVALIDATION`: held symbol with regime flip, stop breach, or contradictory Tier-1 event.
   - Enforces `max_calls_per_symbol_per_hour` and `max_calls_per_day`; excess triggers are returned in `dropped` with counted reasons (`rate_cap_symbol_hour`, `rate_cap_daily`).
   - 24h simulation with zero new events/threshold crossings/invalidations produces `0` triggers and `0` calls.

2. **`src/system1/rubrics.py`:**
   ```python
   RUBRIC_VERSION = "1.0.0"
   DECISION_MIN_PROB = 0.60
   ABSTAIN_MAX_PROB = 0.25

   RUBRICS: dict[str, dict[str, Any]] = {
       "catalyst_authenticity": {
           "choices": ("authentic", "not_authentic", "abstain"),
           "evidence_required": ("event_id", "source_url", "event_time", "available_at"),
           ...
       },
       "macro_regime_alignment": {
           "choices": ("aligned", "misaligned", "abstain"),
           ...
       },
       "thesis_integrity": {
           "choices": ("intact", "broken", "abstain"),
           ...
       },
       "entity_disambiguation": {
           "choices": ("entity_a", "entity_b", "abstain"),
           ...
       },
   }

   @dataclass(frozen=True)
   class RubricVerdict:
       rubric_id: str
       rubric_version: str
       decision: str
       raw_choice: str | None
       probabilities: dict[str, float]
       p_best: float
       action: Literal["allow", "block_entry", "recommend_exit", "abstain", "resolve_entity"]
       resolved_entity_id: str | None
       model_id: str | None
       event_id: str | None
       reason: str
   ```
   - Decision mapping: `best, p_best = argmax(probabilities)`; `decision = best` iff `best != "abstain"` and `p_best >= DECISION_MIN_PROB (0.60)` and `probabilities["abstain"] <= ABSTAIN_MAX_PROB (0.25)`, else `"abstain"`.
   - Veto-only action mapping: `not_authentic` / `misaligned` → `"block_entry"`; `broken` → `"recommend_exit"`; `abstain` → `"abstain"` (deterministic path proceeds); `authentic` / `aligned` / `intact` → `"allow"`.
   - `catalyst_authenticity` requires non-empty `event_id`, `source_url`, `event_time`, `available_at` in `state`; missing evidence fails closed to `abstain` with zero client calls.
   - `disambiguate_entity(...)`: optional 4th rubric consuming 1–2 `candidates` from Wave 3 `AmbiguousEntity.candidates`, cached by `(event_id, RUBRIC_VERSION)`; fails closed to `abstain` (`resolved_entity_id=None`) on low confidence, wrong candidate count, kill switch, or client error.
   - `SystemOneEntryGate`: thin entry-gate wrapper checked by `TacticalExecutor`; checks `kill_switch` first, runs only when a trigger fires, catches any `SystemOneError` safely to `abstain` (never crashes the trading loop).

3. **`src/tactical_executor.py` High-Risk Live-Capital Execution Path (`D-032`):**
   - `TacticalExecutor.__init__` gains `system1_gate: object | None = None`.
   - In `process_symbol`, strictly AFTER `_entry_gates_pass(...)` passes and ONLY when `increases_exposure`, `self.system1_gate is not None`, and `bool(getattr(config, "SYSTEM1_ENABLED", False))`: call `self.system1_gate.evaluate_entry(...)`. If `action == "block_entry"`, call `self._refuse_downstream_entry(symbol=symbol, reason=...)` and block the entry (if side-flip `current_weight * target_weight < -_EPS`, de-risk to flat just like refused entry gates).
   - Never alters `limit_price`, `quantity`, `side`, `order_style`, `MAX_POSITION_SIZE`, or any `reduce_only` / `force_liquidation` exit.
   - Explicitly called out in `Reviewer — Claude Sonnet 5.5` audit brief as a High-Risk Path alongside `tests/test_tactical_contract.py`, `tests/test_edge.py`, and `tests/test_rate_guard.py`.

### Pinned Required Tests (`tests/system1/test_triggers_rubrics_separation.py`)
- `test_zero_event_24h_simulation_produces_zero_triggers_and_zero_calls`
- `test_new_material_event_deduplication_and_pit_window`
- `test_candidate_threshold_band_and_thesis_invalidation_triggers`
- `test_trigger_rate_caps_per_symbol_hour_and_per_day`
- `test_rubric_three_way_decision_margins_and_abstain_boundaries`
- `test_rubric_veto_action_mapping_and_missing_catalyst_evidence_fails_closed`
- `test_entity_disambiguation_seam_caching_and_fail_closed`
- `test_ast_guard_system1_never_imports_broker_or_order_intent`
- `test_tactical_executor_byte_identical_when_system1_disabled_or_killed`
- `test_tactical_executor_system1_veto_blocks_entry_without_changing_pricing_or_exits`

### PASS evidence
```bash
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/system1/test_triggers_rubrics_separation.py tests/system1/test_client_ledger_killswitch.py tests/test_tactical_contract.py tests/test_edge.py tests/test_rate_guard.py -q -p no:cacheprovider
```

---

## SPEC-W5-03 — Out-of-Sample Calibration Harness & Locked Size Modulation Gate

**Covers:** `FBOT-06` (calibration gate & locked `1.0×` size modulation).

### Files
- `src/system1/calibration.py`
- `src/system1/sizing_gate.py`
- `tests/system1/test_calibration_and_sizing.py`

### Contract

1. **`src/system1/calibration.py`:**
   ```python
   @dataclass(frozen=True)
   class CalibrationSample:
       rubric_id: str
       rubric_version: str
       model_id: str
       decision_time: datetime
       decision: str
       p_best: float
       outcome_correct: bool | None          # None when abstained; realized outcome only

   @dataclass(frozen=True)
   class CalibrationReport:
       rubric_id: str
       rubric_version: str
       model_id: str
       n: int
       n_decided: int
       brier: float
       brier_baseline: float
       brier_skill: float
       ece: float
       ece_bins: int
       confusion: dict[str, dict[str, int]]
       abstention_rate: float
       coverage: float
       ci_low: float
       ci_high: float
       out_of_sample: bool
       train_window: tuple[datetime, datetime] | None
       eval_window: tuple[datetime, datetime]
       generated_at: datetime
       kappa: float = 0.0

   def evaluate_calibration(samples, *, rubric_id, rubric_version, model_id, out_of_sample, eval_window, train_window=None, n_bins=10, bootstrap=2000, seed=42, generated_at=None, kappa=0.0) -> CalibrationReport: ...
   def passes_calibration_gate(report: CalibrationReport) -> tuple[bool, tuple[str, ...]]: ...
   ```
   - Gate requires ALL 6: `n >= 200`, `out_of_sample == True` (with disjoint `train_window[1] <= eval_window[0]` when `train_window` provided), `brier_skill > 0`, `ece <= 0.10`, `coverage >= 0.70`, `ci_low > 0`.
   - Day-blocked percentile 95% bootstrap CI (`seed=42` deterministic) over UTC days.
   - Read-only CLI `python -m src.system1.calibration --status [--store-path ...]` prints `labeled_count / 200` per rubric and `[system1] CALIBRATION_READY` when `n >= 200`.

2. **`src/system1/sizing_gate.py`:**
   ```python
   def compute_entry_size_multiplier(
       *,
       rubric_id: str,
       model_id: str,
       p_best: float,
       calibration_report: CalibrationReport | None,
       now: datetime,
       is_exit: bool = False,
       max_age_days: int = 30,
   ) -> float: ...
   ```
   - Always returns `1.0` for exits (`is_exit=True`), absent report, failed calibration gate (`n < 200` or any condition fails), stale report (`(now - generated_at).days > max_age_days` or future-dated), or mismatched `rubric_id`/`model_id`.
   - When calibrated, matched, and fresh on entries: `clip(1.0 + report.kappa * (p_best - DECISION_MIN_PROB), 0.5, 1.5)`; `MAX_POSITION_SIZE` always re-applied downstream.

### Pinned Required Tests (`tests/system1/test_calibration_and_sizing.py`)
- `test_brier_skill_ece_and_confusion_known_answers`
- `test_day_blocked_bootstrap_ci_deterministic`
- `test_calibration_gate_rejects_insample_overlapping_or_small_n`
- `test_calibration_recomputation_from_raw_rows_exact`
- `test_calibration_cli_status_prints_progress_and_ready_marker`
- `test_sizing_gate_locked_one_point_zero_before_calibration`
- `test_sizing_gate_post_calibration_bounds_staleness_mismatch_and_exits`

### PASS evidence
```bash
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/system1/test_calibration_and_sizing.py -q -p no:cacheprovider
```

---

## SPEC-W5-04 — Capped Live System 1 Evaluation (`RD-04` & `RD-06` Honest `inconclusive` Study)

**Covers:** `RD-04`, `RD-06`; artifacts `artifacts/research/RD-04-system1-edge.md`, `artifacts/research/RD-06-system1-models.md`.

### Files
- `src/system1/eval_rd04_rd06.py`
- `ops/run_w5_system1_eval.py` (manual-only; NEVER invoked by `pytest`)
- `tests/system1/fixtures/w5_system1_snapshot.json` (dated redacted capture, `≤ $0.08`, zero secrets)
- `artifacts/research/RD-04-system1-edge.md`
- `artifacts/research/RD-06-system1-models.md`
- `tests/system1/test_rd04_rd06.py`

### Contract
- Paired arms on identical snapshots and Wave 2 replay cost accounting + System 1 call costs:
  - `D0`: deterministic baseline
  - `D1`: `D0 + catalyst_authenticity`
  - `D2`: `D1 + macro_regime_alignment`
  - `D3`: `D2 + thesis_integrity`
- Paired day-blocked bootstrap 95% CI on `incremental_net_edge_bps(arm) = net_expectancy_bps(arm) - net_expectancy_bps(D0)`, plus `cost_per_decision_usd`, `latency_p50_ms`, `latency_p95_ms`, `call_count`.
- `RD-06` evaluates live-captured `~perplexity/pplx-decider-latest` (echoed `perplexity/pplx-decider-v1.2-20261016`) on calibration/abstention/schema-validity/latency/cost and explicitly documents `typesafe/jev-1.14` retired per `D-034`.
- Honest verdict rule: when live out-of-sample `n < 200` or CI includes `0`, both reports explicitly emit **`inconclusive` (`not calibrated; n < 200 live out-of-sample; size multiplier locked at 1.0×; FINANCEBOT_SYSTEM1_ENABLED=false`)** and state what post-deploy evidence would change the conclusion.
- `ops/run_w5_system1_eval.py` enforces `MAX_W5_EVAL_BUDGET_USD = Decimal("0.08")` via a throwaway `SystemOneBudgetLedger` inside `tempfile.TemporaryDirectory()` (zero `*.db` in repo).

### Pinned Required Tests (`tests/system1/test_rd04_rd06.py`)
- `test_rd04_paired_delta_and_bootstrap_ci_on_known_deltas`
- `test_rd04_arm_isolation_and_cost_inclusion`
- `test_rd04_and_rd06_emit_honest_inconclusive_when_small_n_or_ci_crosses_zero`
- `test_committed_snapshot_schema_and_exact_artifact_recomputation`
- `test_rd04_rd06_suite_makes_zero_network_calls`

### PASS evidence
```bash
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/system1/test_rd04_rd06.py -q -p no:cacheprovider
```

---

## SPEC-W5-05 — Docs, Runbook, Coverage Inventory & Independent Wave 5 Closure Gate

**Covers:** discipline (`AGENTS.md`, `OPERATIONS.md`, `Vision.md`).

### Files
- `README.md` (System 1 architecture, `/api/alpha/decisions`, `~perplexity/pplx-decider-latest`, event triggers, 3-way rubrics, separate `$0.10/day` ledger, locked `1.0×` calibration gate, kill switch, `--status` inspection command)
- `README_SIMPLE.md` (plain-English explanation: "the bouncer can only say no or abstain; price and size stay in fixed math; separate $0.10/day coin jar; size adjustment stays off until 200 real live decisions prove it helps")
- `CHANGELOG.md` (`[Unreleased]` entries for Lean Wave 5 `SPEC-W5-01`..`SPEC-W5-05`)
- `OPERATIONS.md` (System 1 kill-switch procedure, shadow-mode default `FINANCEBOT_SYSTEM1_ENABLED=false`, protocol-drift procedure, separate `$0.10/day` ledger inspection, and **§7 Decision Queue entry for the post-deploy `n >= 200` calibration review milestone**; `/opt/financebot` untouched on Wave 2 paper build)
- `specs/ACCEPTANCE-COVERAGE.md` (Lean Wave 5 `D-034` SHA anchors; `SPEC-W5-05` never self-certified)

### PASS evidence (Wave 5 Closure Gate — Executed Independently by `Reviewer — Claude Sonnet 5.5`)
```bash
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/system1 -q -p no:cacheprovider
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/llm tests/intel -q -p no:cacheprovider
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest -q -p no:cacheprovider
grep -rn "api/alpha/decisions" src/system1
grep -rnE "OPENROUTER_API_KEY|OPENAI_API_KEY" --include="*.py" . | grep -v tests
find . -name "*.db" -not -path "./.git/*"
git status --porcelain
```

## 3. Exit criteria
1. All 5 lean items (`SPEC-W5-01`..`SPEC-W5-05`) independently `PASS`ed by `Reviewer — Claude Sonnet 5.5`; full repo suite green; Waves 1–4 untouched and green.
2. Zero-event 24h simulation ⇒ `0` System 1 calls; no periodic per-symbol polling exists.
3. Rubrics are 3-way, versioned, veto/abstain only; deterministic pricing/sizing untouched (`src/system1/` AST-free of `src.broker`/`OrderIntent`).
4. Calibration harness + locked `1.0×` sizing gate verified; `RD-04` and `RD-06` artifacts honestly report `inconclusive` (`n < 200` live out-of-sample).
5. Kill switch (`FINANCEBOT_SYSTEM1_ENABLED=false` / `FINANCEBOT_SYSTEM1_KILL_SWITCH=true` / `models/system1_kill` / ledger halt / 3 schema errors / protocol drift) returns deterministic-only behavior (tested equivalence).
6. `/opt/financebot` untouched; zero secrets and zero `*.db` files in repo.

## 4. Non-goals
- Polymarket/Hyperliquid venue tracks (Wave 6).
- Modifying Wave 4 `src/llm/ledger.py` or `src/llm/service.py`.
- `typesafe/jev-1.14` escalation or chat models in System 1 (retired per `D-034`).
- Enabling size modulation or `FINANCEBOT_SYSTEM1_ENABLED=true` before post-deploy `n >= 200` live out-of-sample calibration passes.
