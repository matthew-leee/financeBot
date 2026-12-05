---
project: financebot
wave: 5
slug: system1-tactical-rubric
title: "Wave 5 — Event-Driven Native System 1 Tactical Rubric (OpenRouter /api/v1/systemone)"
requirements: [FBOT-06, RD-04, RD-06]
status: detailed-spec
authored: 2026-10-26
baseline_commit: af8b537705d7b1fd7b0c7df46b09ea4f650ba895
depends_on: WAVE-1, WAVE-2 (calibration via replay), WAVE-3 (event triggers/intel), WAVE-4 (ledger/budget)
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

# Wave 5 — Event-Driven Native System 1 Tactical Rubric

Final goal: production-ready **risk-adjusted, net-profitable autonomous multi-asset trading and
prediction-market platform**. Wave 5 adds a **calibrated, event-driven** System 1 gate over
OpenRouter's native `/api/v1/systemone` protocol for three narrow tactical sub-decisions, while
leaving microstructure and limit pricing in deterministic code. Size modulation is disabled until
out-of-sample calibration is proven.

Model IDs, prices and endpoint semantics are **owner-supplied planning inputs (26 Oct 2026)**. The
exact request/response shape of `/api/v1/systemone` must be captured from OpenRouter's documentation
and recorded (date + response hash) before wiring; the adapter isolates that shape so a protocol
change cannot leak into trading logic.

## 0. Entry gate

| # | Condition |
|---|---|
| E1 | Waves 1–4 `PASS` and committed |
| E2 | Wave 4 ledger can reserve/reconcile the System 1 calls (same `$0.50/day` cap) |
| E3 | Wave 3 events carry `event_id`, `available_at`, gate verdict and causal horizon |
| E4 | Wave 2 replay can evaluate the incremental net edge of a variant |

## 1. Coverage map

| Requirement | Wave 5 sub-scope | Items |
|---|---|---|
| **FBOT-06** | Native System One client, event-driven invocation, 3-way rubrics, calibration gate, deterministic kill switch, microstructure untouched | `SPEC-W5-01` .. `SPEC-W5-08` |
| **RD-04** | Component decomposition: does System 1 add edge over deterministic rubrics? | `SPEC-W5-09` |
| **RD-06** | Best System 1 model (primary vs escalation) | `SPEC-W5-10` |
| discipline | docs/commit/reviewer | `SPEC-W5-11` |

## 2. Global invariants

1. **Event-driven only.** No periodic per-symbol polling. A 24h simulation with zero events produces
   zero calls.
2. **3-way calibrated choices.** No raw `noul` 0.50 thresholding; every sub-decision is a 3-way
   `choice` with an explicit abstention.
3. **Deterministic math stays deterministic.** Microstructure features, limit prices, sizing caps and
   risk limits are computed in code. The model may only gate/veto the *thesis* dimension.
4. **No size modulation before calibration.** Out-of-sample Brier/ECE gate must pass first.
5. **Kill switch.** One config/env flip returns the system to deterministic-only behavior, tested.
6. **Cost-bounded.** Every call goes through the Wave 4 ledger; escalation is budget-checked.

---

## SPEC-W5-01 — Native System One client and protocol adapter

**Covers:** FBOT-06 (client).

### Contract — `src/system1/client.py`

```python
SYSTEMONE_PROTOCOL_VERSION = "2026-10-26-verified"     # updated only after re-verification

class SystemOneError(RuntimeError): ...
class SystemOneSchemaError(SystemOneError): ...
class SystemOneUnavailableError(SystemOneError): ...

@dataclass(frozen=True)
class SystemOneRequest:
    model_id: str
    system_prompt: str
    user_content: str
    choices: tuple[str, str, str]          # exactly 3 labels
    max_tokens: int
    temperature: float = 0.0
    metadata: dict                         # event_id, symbol, rubric_id@version

@dataclass(frozen=True)
class SystemOneResponse:
    model_id: str
    choice: str
    choice_probabilities: dict[str, float] # sums to ~1.0
    noul: dict | None                      # raw protocol field if provided
    usage: Usage
    latency_ms: int
    raw: dict

class SystemOneClient:
    def __init__(self, *, transport=..., ledger: BudgetLedger, clock=..., sleeper=...) -> None: ...
    def decide(self, req: SystemOneRequest) -> SystemOneResponse: ...
```

Protocol rules:

- `POST https://openrouter.ai/api/v1/systemone` (native endpoint, not chat completions).
- The adapter validates: exactly 3 choices echoed, `choice` ∈ choices, probabilities finite, each in
  `[0,1]`, sum within `[0.99, 1.01]`; otherwise `SystemOneSchemaError`.
- Reservation via `BudgetLedger` before the HTTP call; reconcile with actual usage after.
- `temperature=0.0` and a documented idempotency key (hash of request) to keep decisions repeatable.
- No retry that could double-charge: retries reuse the reservation and the idempotency key; a 429
  honors Retry-After.
- If the endpoint returns a non-3-way payload (protocol drift) ⇒ `SystemOneUnavailableError` and the
  kill-switch path (deterministic) engages; never guess a probability.

Invariants:

- `I1` The client cannot call any other endpoint (allow-list test).
- `I2` Every call has a ledger reservation; no free calls.
- `I3` Probabilities are validated; a malformed payload never reaches the decision layer.
- `I4` The verified protocol shape is documented in `artifacts/research/systemone-protocol.md` with
  the date and raw fixture (redacted).
- `I5` Secrets never logged; fixture tests use an injected transport.

### Required tests

`tests/system1/test_client.py`: valid payload parsing; choice not in list; wrong choice count;
probabilities out of range/sum; missing usage; ledger reservation/release on error; endpoint
allow-list; idempotency key stability; 429 handling.

---

## SPEC-W5-02 — Event-driven invocation only (no periodic polling)

**Covers:** FBOT-06 (event triggers).

### Contract — `src/system1/triggers.py`

```python
TRIGGER_VERSION = "1.0.0"

class TriggerReason(str, Enum):
    NEW_MATERIAL_EVENT = "new_material_event"       # gate-passed intel event
    CANDIDATE_THRESHOLD = "candidate_threshold"     # |edge - hurdle| <= band
    THESIS_INVALIDATION = "thesis_invalidation"    # stop/regime flip/contradicting event
    ESCALATION_TIE = "escalation_tie"               # primary model ambiguous
    MANUAL = "manual"                               # explicit operator/test

@dataclass(frozen=True)
class Trigger:
    reason: TriggerReason
    symbol: str
    event_id: str | None
    detail: dict

def collect_triggers(*, store, positions, allocation, now, last_seen_event_ids,
                     config=...) -> tuple[Trigger, ...]: ...
```

Rules:

- `NEW_MATERIAL_EVENT`: a gate-passed event with `available_at` in `(last_run, now]` affecting a
  held or candidate symbol. Deduplicated by `event_id`.
- `CANDIDATE_THRESHOLD`: only when an entry candidate's `expected_return_bps` is within
  `THRESHOLD_BAND_PCT` (e.g. 20 %) of the required hurdle — the decision is genuinely close.
- `THESIS_INVALIDATION`: position's thesis id flips (regime change), price crosses the documented
  stop, or a Tier-1 contradictory event arrives.
- No trigger ⇒ **no call**. Zero periodic calls per symbol.
- Rate caps: `MAX_CALLS_PER_SYMBOL_PER_HOUR`, `MAX_CALLS_PER_DAY`; excess triggers are queued and
  dropped with a counted reason, never silently polled.

Invariants:

- `I1` A 24h simulation with no new event/threshold/invalidation ⇒ `calls == 0` (explicit test).
- `I2` The old `150s per-symbol` cadence is structurally impossible (no timer in the caller; the
  executor loop only *collects* triggers).
- `I3` Trigger collection is deterministic and cheap (pure function over store/positions).
- `I4` Duplicate events produce one trigger.
- `I5` Trigger reasons and rates are logged/counted per day.

### Required tests

`tests/system1/test_triggers.py`: zero-event day ⇒ 0 calls; new event ⇒ 1; duplicate ⇒ 1; threshold
band boundaries; invalidation cases; per-symbol/hour cap; per-day cap; deterministic ordering.

---

## SPEC-W5-03 — 3-way `choice` rubrics for the three sub-decisions

**Covers:** FBOT-06 (rubrics).

### Contract — `src/system1/rubrics.py`

```python
RUBRIC_VERSION = "1.0.0"

RUBRICS = {
    "catalyst_authenticity": {
        "choices": ("authentic", "not_authentic", "abstain"),
        "question": "Is the claimed catalyst a real, material, entity-correct event "
                    "that is new within its causal horizon?",
        "evidence_required": ("event_id", "source_url", "event_time", "available_at"),
    },
    "macro_regime_alignment": {
        "choices": ("aligned", "misaligned", "abstain"),
        "question": "Does the proposed direction agree with the current measured macro "
                    "regime (rates/credit/growth) at this decision time?",
    },
    "thesis_integrity": {
        "choices": ("intact", "broken", "abstain"),
        "question": "Is the original thesis still supported by the accumulated evidence, "
                    "with no contradictory Tier-1 event since entry?",
    },
}
```

Decision mapping:

```
p = choice_probabilities
best, p_best = argmax(p)
decision = best       iff p_best >= DECISION_MIN_PROB (default 0.60)
                     and p["abstain"] <= ABSTAIN_MAX_PROB (default 0.25)
         = "abstain"  otherwise

veto rules (deterministic, applied after the model):
  catalyst_authenticity == "not_authentic"  -> block entry
  macro_regime_alignment == "misaligned"    -> block entry (or reduce, per risk policy)
  thesis_integrity == "broken"              -> exit/reduce existing position
  "abstain"                                 -> no modulation; deterministic path proceeds
```

Invariants:

- `I1` Exactly 3 choices per rubric; no numeric 0.50 thresholding of a raw scalar.
- `I2` Rubric version/id is persisted with every verdict and with the resulting decision.
- `I3` The model can only veto/delay within the rubric's scope; it can never create an order, set a
  price, or increase size (see `SPEC-W5-04`).
- `I4` Abstain is a first-class outcome and is counted; it never silently maps to "approve".
- `I5` The evidence required by the catalyst rubric must be present in the prompt (no "vibes").

### Required tests

`tests/system1/test_rubrics.py`: 3-way schema; argmax + margin rules; abstain boundaries; veto
mapping per rubric; version persistence; missing evidence ⇒ abstain/reject; no order creation.

### Optional 4th rubric — `entity_disambiguation` (SPEC-W3-02 seam)

An optional 4th event-driven 3-way rubric may consume `gate1_entity_ambiguous`
rejections carrying 1–2 `candidates` from `AmbiguousEntity.candidates`:
choices (`entity_a`, `entity_b`, `abstain`) select which candidate entity the
mention refers to, cached in the PIT store by `(event_id, rubric_version)`.
It fails closed on low confidence (`p_best < DECISION_MIN_PROB`), budget cap,
or kill switch engaged (no call, deterministic reject stands). It never creates
an order or sets a price/size; ambiguity never silently resolves.

---

## SPEC-W5-04 — Deterministic microstructure and limit pricing remain in code

**Covers:** FBOT-06 (separation of concerns).

### Anchors

| File:line | Contract |
|---|---|
| `src/tactical_executor.py:490-510` | Net-edge hurdle remains deterministic (`SPEC-W2-04`) |
| `src/tactical_executor.py:150-180` | Limit price / order style remain deterministic |
| `src/edge.py` (new, Wave 2) | Single source of truth for pricing/costs |
| `src/system1/*` | Must not import `src/broker.py`, must not build `OrderIntent` |

Invariants:

- `I1` System 1 output cannot change `limit_price`, `quantity`, `side` or `order_style`.
- `I2` Microstructure features are computed from PIT bars (`SPEC-W1-08`), never from model output.
- `I3` An AST/import test proves `src/system1/` has no broker/order imports.
- `I4` Turning System 1 off leaves all deterministic tests byte-identical in behavior.

### Required tests

`tests/system1/test_deterministic_separation.py`: AST import guard; intent fields unchanged with
System1 on/off; limit price equality; feature provenance.

---

## SPEC-W5-05 — Out-of-sample calibration harness (Brier, ECE, confusion, abstention)

**Covers:** FBOT-06 (calibration gate).

### Contract — `src/system1/calibration.py`

```python
@dataclass(frozen=True)
class CalibrationReport:
    rubric_id: str
    rubric_version: str
    n: int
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
    window: tuple[datetime, datetime]

def evaluate_calibration(preds, labels, *, n_bins=10, bootstrap=2000) -> CalibrationReport: ...
def passes_calibration_gate(report: CalibrationReport, *, cfg=...) -> tuple[bool, tuple[str, ...]]: ...
```

Formulas:

```
Brier      = (1/N) * Σ (p_correct_i - y_i)^2                y_i ∈ {0,1}, p from the chosen label
Brier_base = (1/N) * Σ (p_base - y_i)^2                     p_base = base rate of the label
skill      = 1 - Brier / Brier_base                         (>0 required)
ECE        = Σ_b (n_b/N) * |acc_b - conf_b|                 10 equal-width bins on p_best
abstention = #abstain / #decisions
coverage   = 1 - abstention
95% CI     = percentile bootstrap over events (block by day to respect dependence)
```

Gate (all required):

```
n >= 200 labeled decisions
out_of_sample == True  (fit/tune on one window, evaluate on a strictly later window)
Brier_skill > 0
ECE <= 0.10
coverage >= 0.70
CI_low(Brier_skill) > 0
```

Invariants:

- `I1` No in-sample calibration can pass (`out_of_sample` must be true and the windows disjoint).
- `I2` Labels come from realized outcomes (forward returns / event adjudication), never from the
  model's own output.
- `I3` Bootstrap respects time dependence (day blocks), documented.
- `I4` Reports are persisted per rubric/model/window and versioned.
- `I5` Metrics are recomputed identically from stored predictions (a test recomputes from raw rows).

### Required tests

`tests/system1/test_calibration.py`: known-answer Brier/ECE; base-rate skill; abstention/coverage;
in-sample rejection; CI excludes 0; gate failure modes; recompute from raw.

---

## SPEC-W5-06 — Size modulation gate (disabled until calibration passes)

**Covers:** FBOT-06 (no premature sizing).

### Contract

```
if not system1_calibrated(rubric_id, model_id, now) -> multiplier = 1.0 (deterministic path)
else -> multiplier = clip(1 + KAPPA * (p_best - DECISION_MIN_PROB), 0.5, 1.5)
        final_size = base_size * multiplier, then re-capped by risk machine + MAX_POSITION_SIZE
```

- `KAPPA` is calibrated per rubric (reported in the calibration artifact), not a magic constant.
- The multiplier applies only to **entries**, never to exits; exits remain full-size.
- The multiplier cannot bypass the net-edge hurdle, risk limits, or daily loss breaker.
- The calibration artifact must be < `CALIBRATION_MAX_AGE_DAYS` old; stale ⇒ multiplier 1.0.

Invariants:

- `I1` Default multiplier is exactly 1.0; a test proves no size change before calibration.
- `I2` Any modulation is bounded `[0.5, 1.5]` and logged with the rubric/model/citation.
- `I3` Calibration expiry/staleness disables modulation automatically.
- `I4` Exits are never scaled by a model multiplier.

### Required tests

`tests/system1/test_sizing_gate.py`: pre-calibration 1.0; post-calibration formula; bounds; stale
artifact; exit unaffected; risk cap still binding; calibration artifact mismatch (rubric/model)
rejected.

---

## SPEC-W5-07 — Deterministic fallback kill switch

**Covers:** FBOT-06 (kill switch).

### Contract

```
FINANCEBOT_SYSTEM1_ENABLED=false        # default false until wave sign-off
FINANCEBOT_SYSTEM1_KILL_SWITCH=true     # immediate deterministic-only at runtime
```

- Kill switch is checked **before** trigger collection: no calls, no spend, no latency.
- Engaged automatically on: protocol drift, budget `HALT_INTEL`, 3 consecutive schema errors, or an
  operator-written `models/system1_kill` file.
- Every engagement logs `[system1] KILL SWITCH <reason>` and increments a counter; it never raises
  into the trading loop.
- Re-enabling requires an explicit action (env/file removal) and a fresh health check.

Invariants:

- `I1` With the kill switch on, behavior is byte-identical to the deterministic path (orders,
  prices, sizes).
- `I2` Automatic engagement happens within one decision cycle of the fault, not after the day.
- `I3` Kill switch state is visible in telemetry and cannot be silently reset by a restart if the
  file persists.
- `I4` Failure to write the kill file does not fail open (in-memory latch still engages).

### Required tests

`tests/system1/test_kill_switch.py`: flag off ⇒ zero calls; file latch; auto-engage on 3 schema
errors; auto-engage on budget halt; deterministic equality; persistence across restart; telemetry.

---

## SPEC-W5-08 — Model routing: pplx-decider primary, jev escalation, budget-capped

**Covers:** FBOT-06 (models).

### Contract

| Role | Primary | Escalation |
|---|---|---|
| Fast gatekeeper | `perplexity/pplx-decider-v1.1-27b` (`~perplexity/pplx-decider-latest`, $0.020/M in, $0.00 out) | `typesafe/jev-1.14` (`~typesafe/jev-latest`, $0.042/M in, $0.00 out) for tie/high-stakes |

Rules:

- Escalate ONLY when: `p_best` in `ESCALATION_TIE_BAND` (e.g. `[0.45, 0.60]`), or the trigger is
  `THESIS_INVALIDATION`, or notional > `ESCALATION_NOTIONAL_USD`; and the ledger can afford it.
- Escalation result is recorded with both model verdicts and the final decision rule
  (documented: escalation wins on ties, primary otherwise — never a silent third choice).
- No escalation on budget exhaustion (`SPEC-W4-05` degradation applies).
- Each model must pass `SPEC-W5-10` before being used beyond shadow mode.

Invariants:

- `I1` Non-tie, low-stakes decisions never call the escalation model (cost control test).
- `I2` Both verdicts are persisted for audit; the decision rule is reproducible.
- `I3` Model IDs are verified and dated (same regime as `SPEC-W4-01`).
- `I4` All calls go through the Wave 4 ledger with the shared `$0.50/day` cap.

### Required tests

`tests/system1/test_model_routing.py`: escalation band boundaries; thesis-invalidation escalation;
notional escalation; budget blocks escalation; both verdicts persisted; decision rule reproducibility.

---

## SPEC-W5-09 — RD-04: does decomposed System 1 add edge over deterministic code?

**Covers:** `RD-04`; artifact `artifacts/research/RD-04-system1-edge.md`.

Design (paired, event-driven, identical snapshots):

| Arm | Description |
|---|---|
| D0 | Deterministic rubric only (gate + code rules) |
| D1 | D0 + System 1 catalyst_authenticity |
| D2 | D1 + macro_regime_alignment |
| D3 | D2 + thesis_integrity |
| D4 | D3 + escalation (jev) on ties |

Measured through Wave 2 replay with the same costs + System 1 call costs:

```
incremental_net_edge_bps(arm) = net_expectancy_bps(arm) - net_expectancy_bps(D0)
cost_per_decision_usd, latency_p95_ms, call_count
paired bootstrap CI over days
```

Decision rule: an arm is adopted only if the incremental net edge is positive with a CI that
excludes zero (or the study is explicitly labelled `inconclusive` and no modulation is enabled).
The report must state plainly whether System 1 helps, hurts, or is inconclusive, and what would
change the conclusion.

Invariants: same snapshots/period/costs across arms; no arm tuned on the evaluation window;
inconclusive is an acceptable, reported result.

### Required tests/checks

`tests/system1/test_rd04_analysis.py`: paired delta math; CI on synthetic known deltas; arm isolation;
cost inclusion; artifact schema; `inconclusive` labeling path.

---

## SPEC-W5-10 — RD-06: head-to-head System 1 model selection

**Covers:** `RD-06`; artifact `artifacts/research/RD-06-system1-models.md`.

Compare `pplx-decider-v1.1-27b` vs `jev-1.14` (and any documented candidate):

- Calibration on held-out event set (Brier/ECE), abstention behaviour, confusion matrix.
- Latency p50/p95, schema-validity rate, protocol stability across repeated calls.
- Cost per successful decision; cost per avoided bad trade (where measurable).
- Verdict: primary/escalation assignment with evidence; explicit note on what was not measured.

Invariants: identical rubric/prompt versions; held-out window; no cherry-picked events; results
reproducible from stored rows.

### Required checks/tests

`tests/system1/test_rd06_analysis.py`: metric recomputation; held-out enforcement; protocol stability
summary; recommendation consistency.

---

## SPEC-W5-11 — Docs, changelog, commit, reviewer gate

1. `README.md`: System 1 architecture, event triggers, rubrics, calibration gate, kill switch,
   cost/budget interaction, how to inspect shadow-mode results.
2. `README_SIMPLE.md`: "the model can only veto a thesis; price and size stay in fixed rules; it
   only gets to adjust size after a proven calibration".
3. `CHANGELOG.md`: Added client/rubrics/triggers/calibration; Changed (n/a unless enabled).
4. `OPERATIONS.md`: kill-switch procedure, shadow-mode default, protocol-drift procedure.
5. Commit in reviewable units; no secrets, no live-call fixtures with tokens.

Reviewer gate: all `SPEC-W5-01..11` `PASS`/`FAIL` with `file:line`/test-id; reviewer additionally
runs a 24h zero-event simulation and a kill-switch equivalence test.

### PASS evidence

```bash
.venv/bin/python -m pytest tests/system1 -q
.venv/bin/python -m pytest -q
grep -rn "api/v1/systemone" src/system1
```

---

## 3. Exit criteria

1. All 11 items `PASS`; full suite green; earlier waves green.
2. Zero-event day ⇒ zero System 1 calls; no 150s per-symbol polling exists (test).
3. Rubrics are 3-way, versioned, and persisted; deterministic pricing/sizing untouched.
4. Calibration report exists for each enabled rubric/model with out-of-sample windows; size
   modulation remains 1.0 unless the gate passed.
5. Kill switch returns deterministic behavior (tested equivalence).
6. `RD-04` and `RD-06` artifacts exist, including an honest inconclusive outcome if that is the
   result.

## 4. Non-goals

- Polymarket/Hyperliquid (Wave 6).
- Letting the model compute prices, sizes, or risk limits.
- Shipping size modulation before calibration evidence.
