---
project: financebot
wave: 1
slug: foundation-and-ops
title: "Wave 1 — Foundation, Dual-Horizon Integrity & Zero-Blind-Spot Operations"
requirements: [FBOT-01, FBOT-02]
status: full-production-spec
authored: 2026-10-26
baseline_commit: af8b537705d7b1fd7b0c7df46b09ea4f650ba895
verified_baseline: "10 failed, 390 passed (tests/test_calendar_validation.py ×5, tests/test_data.py ×1, tests/test_execution_hybrid.py ×2, tests/test_macro_connectors.py ×2)"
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

# Wave 1 — Foundation, Dual-Horizon Integrity & Zero-Blind-Spot Operations

Final goal: production-ready **risk-adjusted, net-profitable autonomous multi-asset trading and
prediction-market platform** (`financeBot`). Wave 1 makes the foundation trustworthy enough to
measure anything later: the in-flight WIP is finished and committed, the 10 failing tests are fixed
for the *right* reason, the Dual-Horizon engine can no longer register or load a wrong-mode model,
risk state can no longer fail open, promotion reads fill truth, and a silent nine-day outage can no
longer happen unnoticed.

Wave 1 is **only** the foundation. It does not add venue code, `src/intel/`, MiMo routing or System 1
(Waves 3–6). Finishing Wave 1 is a milestone, not the destination.

## 0. Authority, precedence and non-negotiables

- `Vision.md` is authoritative. This spec adds anchors, contracts, formulas and tests; it may not
  narrow `FBOT-01`/`FBOT-02` or the production definition of done.
- **Paper only.** `FINANCEBOT_PAPER=true` stays. No real-money venue code, no live-capital
  enablement.
- **Tests never touch live/paper APIs.** All connectors/brokers are injected or mocked
  (`tests/conftest.py` blocks non-loopback sockets).
- **Every checklist item is binary.** `UNVERIFIED`/`PARTIAL`/`N/A` = `FAIL`.
- **No stub, no silent fallback, no swallowed exception on a risk path.** A fallback is only
  acceptable when it is (a) explicitly named in this spec, (b) logged at WARN/ERROR with a machine
  -readable reason, and (c) covered by a test that proves the fail-closed direction.
- **Delegation:** `implementer` writes code/tests/browser runs; `reviewer` scores this checklist;
  architect commits only after the gate is green. Delegated agents never commit/push/deploy.

## 1. Entry gate (must be satisfied before any `SPEC-W1-*` work is accepted)

| # | Condition | Command / evidence |
|---|---|---|
| E1 | Working tree inventory captured (`git status --porcelain`) and treated as the WIP batch — not rebuilt from scratch | `git status --porcelain`, `OPERATIONS.md` §5b |
| E2 | Baseline reproduced: exactly the 10 known failures | `.venv/bin/python -m pytest -q` → `10 failed, 390 passed` |
| E3 | No work started alongside the WIP (frontend/feature branches are blocked) | `OPERATIONS.md` §5b |
| E4 | This spec is the execution contract; work not traceable to a `SPEC-W1-*` id is rejected | this file |

## 2. Coverage map

| Requirement | Sub-scope delivered in Wave 1 | Checklist items |
|---|---|---|
| **FBOT-01** | F1 legacy calendar path; F2 label-end alignment; F3 macro vintage truthfulness (test/doc correction, code behavior kept); F4 order-ACK contract; D1 validation/leakage gate; D2 regressor vs classifier + fail-closed dispatch; D3 role contract + pre-broker verification; P0-A intraday PIT + horizon metadata; P0-B vintage-safe revision IDs + SEC acceptance; P0-C corrupt risk state + true 24h PnL/staleness; P0-D promotion from fill truth; WIP commit | `SPEC-W1-01` .. `SPEC-W1-12` |
| **FBOT-02** | Dead-man's-switch, `OnFailure=`, persistent journald, durable breaker quarantine/step-down | `SPEC-W1-13`, `SPEC-W1-14` |

Research deliverables `RD-*` are **not** in Wave 1. They are answered in Waves 2–6.

## 3. Global invariants for the whole wave

1. **Fail closed, never open.** Missing/corrupt/stale/unreadable risk input ⇒ refuse new risk
   (freeze/kill), never `NORMAL`.
2. **No look-ahead.** A record may only be used when `available_at <= decision_time`. Legacy
   `embargo_bars` is a *bar-group* purge, not a row purge.
3. **No same-bar fills** may be reintroduced; Wave 1 only removes the *ability* to silently
   mis-evaluate (the replay switch is Wave 2).
4. **Units are explicit.** All edge/cost comparisons are in basis points; `expected_return` is a
   **horizon return** (not per-day); PnL is in account currency; timestamps are UTC-aware.
5. **Time is monotonic per record.** A later vintage of a macro observation may append a new PIT
   record; it may never move a prior record's `available_at` forward.
6. **Exactly one source of truth per fact.** Order submission ⇒ `order_acks_log.csv`. Fill ⇒
   `fills_log.csv` + `src/accounting.py` ledger. PnL ⇒ ledger fill truth, never reference prices.
7. **Docs and code move together.** Every behavior change updates `README.md`,
   `README_SIMPLE.md` (user-visible) and `CHANGELOG.md` in the same commit.

---

## SPEC-W1-01 — F1: legacy `embargo_bars` path must not require `horizon`

**Covers:** FBOT-01 (F1).
**Failing baseline:** `tests/test_calendar_validation.py::test_calendar_split_produces_strictly_chronological_folds`,
`…::test_calendar_split_is_immune_to_input_row_order`, `…::test_calendar_split_purges_label_horizon`,
`…::test_embargo_purges_whole_timestamp_groups_not_rows`,
`…::test_embargo_never_trains_on_or_after_its_own_test_start` — all raise
`ValueError: calendar_walk_forward_validate requires an explicit label horizon…` before reaching the
logic under test.

### Exact anchors

| File:line | Current behavior | Required change |
|---|---|---|
| `src/validation.py:189-196` | `if horizon is None: raise ValueError(...)` unconditionally | Gate horizon **only** when `label_end_times is not None` |
| `src/validation.py:196-213` | Label-end branch validates length/NaT | Keep unchanged |
| `src/validation.py:227-252` | `embargo_bars` → whole timestamp-group purge | This is the legacy path and must be reachable with `horizon=None` |
| `src/validation.py:221-225` | Distinct-timestamp guard, message `"Not enough distinct timestamps (N) for K splits."` | Keep; single-timestamp test must assert this message |
| `src/validation.py:238-244` | Per-row purge when `ends_sorted is not None` | Keep; label path stays authoritative |
| `train.py:101-108` | Caller passes `label_end_times` + `horizon=1` | Keep as the canonical new-training call; add a regression test that the pairing is enforced |
| `tests/test_calendar_validation.py:28-32,37-46,54-59,89-95` | Call without `horizon`/`label_end_times` | Must pass without modification |
| `tests/test_calendar_validation.py:65-71` | `test_calendar_split_rejects_single_timestamp` currently passes for the *horizon* reason | Must assert the **distinct-timestamp** error specifically |

### Contract

```python
def calendar_walk_forward_validate(
    x: pd.DataFrame,
    y: pd.Series,
    timestamps: pd.Series,
    n_splits: int = 5,
    embargo_bars: int = 1,
    params: dict | None = None,
    label_end_times: pd.Series | None = None,
    horizon: int | None = None,
) -> WalkForwardReport: ...
```

Rules, in this order:

```
1. length alignment check                       (unchanged, src/validation.py:184-188)
2. if label_end_times is None:                  # LEGACY PATH
       horizon is optional.
       if horizon is not None and int(horizon) < 1: raise ValueError("horizon must be a positive integer.")
       horizon_used = None
   else:                                        # LABEL-END PATH (new training)
       if horizon is None: raise ValueError("label_end_times requires an explicit positive horizon ...")
       if int(horizon) < 1: raise ValueError("horizon must be a positive integer.")
       horizon_used = int(horizon)
3. label_end_times length/NaT validation        (unchanged)
4. row-count guard                              (unchanged)
5. stable sort by decision timestamp            (unchanged)
6. distinct-timestamp guard FIRST               # raises "Not enough distinct timestamps"
7. fold loop: ends_sorted is not None -> per-row purge, else embargo group purge
```

Invariants:

- `I1` `label_end_times is None` ⇒ the function never reads `horizon`; no `TypeError`/`ValueError`
  about horizon can occur.
- `I2` `label_end_times is not None and horizon in (None, 0, -1)` ⇒ `ValueError` mentioning
  `horizon`.
- `I3` Embargo purge counts **whole timestamp groups**: in a 2-symbol panel with `embargo_bars=1`,
  `train_size(no_purge) - train_size(purged) == 2` for every fold.
- `I4` Label-end purge condition is per row: every retained training row satisfies
  `label_end_times < test_start`.
- `I5` Input row order does not change fold sizes (stable sort).
- `I6` Leakage violations raise `ValueError`/`RuntimeError`, never `assert`
  (`python -O` cannot disable them).

### Required tests

| Test | Asserts |
|---|---|
| existing 5 embargo/chronology tests | pass **unchanged** (D1: no test edited to fit the fix) |
| `test_calendar_legacy_path_does_not_require_horizon` | `horizon=None` + `label_end_times=None` ⇒ folds produced, chronological |
| `test_calendar_label_end_path_requires_positive_horizon` (parametrize `None, 0, -1`) | `ValueError` matching `horizon` |
| `test_calendar_split_rejects_single_timestamp` (strengthened) | `pytest.raises(ValueError, match="distinct timestamps")` |
| `test_calendar_label_end_rejects_label_reaching_test_start` | hand-built `label_end_times` that overlap ⇒ raises (proves the purge is real, not a no-op) |
| `train.py` regression | `build_training_frame(include_label_end=True)` + `main()` call passes both `label_end_times` and `horizon` (grep-level assertion in `tests/test_train_contract.py` or equivalent) |

### Negative / adversarial

- `horizon=0` with `label_end_times=None` must **not** raise (documented legacy tolerance) —
  guarded by `I1`; add an explicit test so a future "tightening" cannot silently break F1 again.
- NaN/`NaT` inside `label_end_times` still raises, even with `horizon` present.
- `n_splits` too large for distinct timestamps raises the distinct-timestamp error, not a horizon
  error.

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_calendar_validation.py -q          # 9+ passed
.venv/bin/python -m pytest tests/test_calendar_validation.py -q -k "single_timestamp" -vv
sed -n '186,214p' src/validation.py
```

---

## SPEC-W1-02 — F2: `forward_label_end_times` must preserve the `DatetimeIndex`

**Covers:** FBOT-01 (F2).
**Failing baseline:** `tests/test_data.py::test_make_dataset_label_end_requires_known_horizon`
raises `ValueError: No usable rows after removing feature/label warm-up NaNs.` because
`data["label_end_time"]` is assigned from a `RangeIndex`-labelled Series onto a `DatetimeIndex`
frame, aligning to all-`NaT`, and `data.dropna()` then empties the frame.

### Exact anchors

| File:line | Current behavior | Required change |
|---|---|---|
| `src/data.py:163-173` | `future_starts = pd.Series(index).shift(-h)` loses the `DatetimeIndex`; result is `RangeIndex`-labelled | Build with `pd.Series(index, index=index).shift(-h)` and return a Series whose index is the **input** `index`, in its original order |
| `src/data.py:269-276` | `data["label_end_time"] = forward_label_end_times(index, …)` relies on label alignment | Keep index-aligned assignment **or** positional assignment; add an assertion that the assigned column is not all-NaT before `dropna()` |
| `src/data.py:278-285` | `dropna()` then returns `ends = data["label_end_time"]` | Keep; the last `horizon` rows legitimately become `NaT` and are dropped |
| `src/data.py:153-161` | Docstring promises availability of the future close | Keep; now true for `DatetimeIndex` frames |
| `tests/test_data.py:169-177` | Fails on the indexed frame | Must pass unchanged |
| `train.py:54-58` | `make_dataset(..., include_label_end=True)` then `label_end.reset_index(drop=True)` | Keep; per-symbol frame concatenation stays positional |

### Contract

```python
def forward_label_end_times(
    index: pd.DatetimeIndex,
    *,
    horizon: int,
    bar_duration: pd.Timedelta | str = "1h",
) -> pd.Series:
    """Series indexed exactly like `index` (same order, same tz, same name);
    dtype datetime64[ns, UTC]; last `horizon` entries are NaT."""
```

Formal definition, for `n = len(index)`:

```
future_starts[i] = index[i + horizon]        for i < n - horizon
future_starts[i] = NaT                       for i >= n - horizon
label_end_times[i] = future_starts[i] + bar_duration   (i.e. the close of that future bar is
                                                        knowable at that bar's completion)
```

Invariants:

- `I1` `len(result) == len(index)`; `result.index.equals(index)` (incl. tz and name).
- `I2` `result.notna().sum() == max(0, len(index) - horizon)`.
- `I3` Every non-NaT value satisfies `result[i] > index[i]` and
  `result[i] - index[i] >= horizon * bar_duration`.
- `I4` `make_dataset(bars, include_label_end=True, label_horizon_bars=h)` returns
  `len(ends) == len(x) == len(y)`, `ends.index.equals(x.index)`, `ends.notna().all()`.
  (Rows whose label would exceed the frame are dropped, never backfilled.)
- `I5` No row is ever assigned a label end derived from a *different* row (positional, not label,
  semantics).
- `I6` Non-`DatetimeIndex` input still raises `TypeError`; `horizon < 1` raises `ValueError`.

### Required tests

| Test | Asserts |
|---|---|
| `tests/test_data.py::test_make_dataset_label_end_requires_known_horizon` | passes **unchanged** |
| `test_forward_label_end_times_preserves_datetime_index` | exact index equality (tz-aware, non-monotonic and unsorted input included) |
| `test_forward_label_end_times_never_crosses_rows` | for a synthetic frame with a known future close, `result[i]` equals `index[i+h] + bar_duration` |
| `test_forward_label_end_times_last_horizon_rows_are_nat` | tail `NaT` count == `horizon` |
| `tests/test_training_frame.py::test_build_training_frame_label_end_matches_x_index` | monkeypatch `train.fetch_bars` with a deterministic frame + `config.EQUITY_SYMBOLS`/`CRYPTO_SYMBOLS`; assert 4-tuple, equal lengths, `label_end > timestamp` for every row, and **zero** `NaT` |
| `tests/test_training_frame.py::test_build_training_frame_label_end_dtype_is_utc` | dtype is `datetime64[ns, UTC]` |

### Negative / adversarial

- Bars index with timezone-naive values: normalized to UTC once, never mixed.
- Duplicate timestamps: result length still equals input length (no accidental dedupe).
- An all-`NaT` assignment (the original bug) must be caught by an explicit
  `if data["label_end_time"].isna().all(): raise ValueError(...)` guard so a future regression fails
  with a precise message instead of the generic "no usable rows".

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_data.py -q
.venv/bin/python -m pytest tests/test_training_frame.py -q
.venv/bin/python -m pytest tests/test_calendar_validation.py tests/test_data.py -q
```

---

## SPEC-W1-03 — F3: current-vintage truthfulness for FRED/BLS `available_at`

**Covers:** FBOT-01 (F3).
**Failing baseline:** `tests/test_macro_connectors.py:61` and `:135` assert
`available_at == event_time + lag` while the connectors correctly compute
`available_at = max(event_time + lag, retrieved_at)` with an implicit "now" retrieval stamp
(2026-10-26). The **code is right; the tests and the README are wrong.**

### Exact anchors

| File:line | Contract | Action |
|---|---|---|
| `src/macro.py:208-210` | `available_at = max(event_time + lag, retrieval)` (FRED) | **Keep exactly**; no clamp, no `min` |
| `src/macro.py:330-333` | Same formula (BLS) | **Keep exactly** |
| `src/macro.py:213` | `revision_id=f"{sid}:{event_time.date()}"` | Superseded by `SPEC-W1-09` (vintage-safe ID); do not change here |
| `tests/test_macro_connectors.py:48-63` | FRED test passes no `retrieved_at` | Inject `retrieved_at = event_time + 1 day`; lag (`config.FRED_SERIES["CPIAUCSL"][2]`) dominates ⇒ assert `available_at == event_time + lag` |
| `tests/test_macro_connectors.py:110-136` | BLS test passes no `retrieved_at` | Inject `retrieved_at`; lag (38 days) dominates ⇒ assert `event_time + 38d` |
| `README.md:112-114` | Claims `available_at = observation_date + lag` | Change to `available_at = max(observation_date + publication_lag, retrieved_at)` and state why (a fetch later than the official lag cannot pretend to be knowable earlier) |

### Contract

For every FRED/BLS `PointInTimeRecord`:

```
available_at = max(event_time + timedelta(days=lag_days), retrieved_at_utc)
retrieved_at_utc = explicit per-fetch stamp (injectable) or connector construction time
```

- `I1` Never earlier than `event_time + lag` (no look-ahead).
- `I2` Never earlier than the moment *we* retrieved it (no fabricated back-history).
- `I3` `available_at` is timezone-aware UTC.
- `I4` The value is stable across a re-fetch with the same `retrieved_at` (deterministic tests).

### Required tests

| Test | Asserts |
|---|---|
| `test_fred_publication_lag_dominates_retrieval` | `retrieved = event+1d`, lag=30d ⇒ `available_at == event+30d` |
| `test_fred_retrieval_after_lag_stamps_retrieval` | `retrieved = event+100d`, lag=30d ⇒ `available_at == retrieved` |
| `test_bls_publication_lag_dominates_retrieval` | `retrieved = event+1d`, lag=38d ⇒ `event+38d` |
| `test_bls_retrieval_after_lag_stamps_retrieval` | `retrieved = event+100d` ⇒ `retrieved` |
| `test_macro_record_invisible_before_available_at` | `PointInTimeFeatureStore.query_asof(as_of=available_at - 1s)` excludes the record; `as_of=available_at` includes it |
| both existing parse tests (updated) | pass with explicit `retrieved_at` |

### Negative / adversarial

- `retrieved_at` naive datetime ⇒ treated as UTC (documented) or rejected; must not crash silently.
- `retrieved_at` **before** `event_time` (clock skew / fixture error) ⇒ `available_at` still
  `>= event_time + lag` (`I1`), and a WARN is logged.
- `lag_days = 0` ⇒ `available_at == max(event_time, retrieved_at)`.

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_macro_connectors.py -q          # all pass
git diff README.md | grep -n "retrieved_at"
```

---

## SPEC-W1-04 — F4: order ACK contract (submission ≠ fill)

**Covers:** FBOT-01 (F4).
**Failing baseline:** `tests/test_execution_hybrid.py::test_weak_sentiment_pivots_to_most_negatively_correlated_etf`
and `::test_strong_sentiment_buys_target_directly` monkeypatch `config.TRADES_LOG_PATH` and then
`pd.read_csv(tmp_path / "trades_log.csv")`; the runtime writes an **order ACK** to
`config.ORDER_ACK_LOG_PATH` instead, so the file does not exist (`FileNotFoundError`). The tests
encode the retired contract "submission writes a trade row with PnL".

### Exact anchors

| File:line | Contract | Action |
|---|---|---|
| `src/trade_log.py:22-29` | `TRADE_LOG_COLUMNS = [timestamp, ticker, side, price, size, pnl]` — **fill** schema | unchanged |
| `src/trade_log.py:31-41` | `ORDER_ACK_LOG_COLUMNS = [timestamp, client_order_id, broker_order_id, ticker, side, reference_price, size, status, reason]` — **submission** schema | unchanged |
| `src/trade_log.py:44-84` | `append_order_ack()` writes only ack columns, never `pnl` | unchanged |
| `src/execution.py:69-89` | `_record_order_ack()` calls `append_order_ack` after broker accept | unchanged |
| `tests/test_execution_hybrid.py:86-107` | Asserts a `trades_log.csv` row for a merely-submitted order | Rewrite: monkeypatch **both** `config.ORDER_ACK_LOG_PATH` and `config.TRADES_LOG_PATH` to `tmp_path`; assert ack file columns `== ORDER_ACK_LOG_COLUMNS`; assert `trades_log.csv` **does not exist** (no fill happened) |
| `tests/test_execution_hybrid.py:140-156` | Same for the strong-sentiment direct buy | Same rewrite |
| `tests/conftest.py:_RUNTIME_PATHS` | Already isolates `ORDER_ACK_LOG_PATH` and `TRADES_LOG_PATH` | Keep; tests may override with `tmp_path` |
| `OPERATIONS.md:87` | Calls `trades_log.csv` "append-only order log; **source of truth for trade history**" | Correct: `order_acks_log.csv` = submission truth (no PnL); `trades_log.csv` = fill truth; `src/accounting.py` ledger = authoritative PnL (`SPEC-W1-11`) |

### Contract

```
submit order  -> order_acks_log.csv : timestamp, client_order_id, broker_order_id, ticker, side,
                                      reference_price, size, status, reason
                (reference_price is NOT a fill price; no pnl column is ever written)

broker fill   -> fills_log.csv (portfolio manager) + accounting ledger transaction
              -> trades_log.csv only when the fill is applied by the fill path
```

- `I1` Order ACK row has exactly `ORDER_ACK_LOG_COLUMNS` in order; no `pnl` field.
- `I2` A submitted-but-unfilled order creates **no** `trades_log.csv` row.
- `I3` A fill creates a `trades_log.csv` row with `TRADE_LOG_COLUMNS` and PnL from fill prices.
- `I4` `_record_order_ack` never raises into the trading loop (already wrapped), but a write failure
  must be logged and counted — not silently ignored (add WARN + counter in `append_order_ack`).
- `I5` No test/temporary run writes into the repository root (paths always isolated).

### Required tests

| Test | Asserts |
|---|---|
| `test_weak_sentiment_pivots_to_most_negatively_correlated_etf` (rewritten) | one broker order, `PSQ` buy, ack row `ticker=PSQ`, ack columns exact, `trades_log.csv` absent |
| `test_strong_sentiment_buys_target_directly` (rewritten) | one broker order, `AAPL` buy, ack row `ticker=AAPL`, ack columns exact, `trades_log.csv` absent |
| `test_order_ack_never_contains_pnl` | `"pnl" not in ORDER_ACK_LOG_COLUMNS` and no ack row key `pnl` |
| `test_fill_path_writes_trade_row_not_ack` | applying a `BrokerFill` via `PortfolioManager` appends `TRADE_LOG_COLUMNS` to `trades_log.csv` and does not write an ack |
| `test_ack_write_failure_is_logged_not_raised` | unwritable ack path ⇒ process_symbol still returns, WARN emitted, counter increments |

### Negative / adversarial

- Broker rejects the order (`submit_*` returns `None`/`False`) ⇒ **no** ack row (ack means
  "broker accepted"), and no trade row.
- Duplicate `client_order_id` ⇒ both ack rows retained for audit (append-only), never deduped.
- PnL must never be derivable from `order_acks_log.csv`; a test asserts the file's header exactly.

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_execution_hybrid.py -q
.venv/bin/python -m pytest tests/test_trade_log.py -q               # if present; else add
ls -1 order_acks_log.csv trades_log.csv 2>/dev/null || true         # nothing created in repo root by tests
```

---

## SPEC-W1-05 — D1: mandatory validation & leakage gate before fit/registration

**Covers:** FBOT-01 (D1).
**Current defect:** `train_dual.py:176-205` prints `report.leakage_checks` and `report.aggregate`,
then unconditionally fits on the full panel and calls `save_registry_artifact()`. Zero folds, a
failed leakage check, or NaN aggregate metrics still produce a "validated" deployable artifact.

### Exact anchors

| File:line | Current behavior | Required change |
|---|---|---|
| `train_dual.py:176-189` | `walk_forward_validate_panel(...)` result used only for printing | Keep call; feed result into the gate |
| `train_dual.py:191-195` | `print(...)` leakage/aggregate | Replace with gate call **before** `final.fit` |
| `train_dual.py:197-198` | `final.fit(panel[feature_cols], panel[target_col])` | Only reachable when the gate passes |
| `train_dual.py:200-206` | `save_registry_artifact(...)` unconditional | Only reachable when the gate passes; stamp `validation["evidence_grade"]` |
| `src/validation.py:365-377` | `PanelWalkForwardReport(metrics_by_fold, aggregate, leakage_checks, requested_folds, skipped_folds, skip_reasons)` | Gate consumes this type |
| `src/validation.py:715-723` | `leakage_checks` keys: `no_train_after_test_start`, `no_label_overlap`, `all_symbols_split_by_time`, `deterministic_after_shuffle`, `embargo_covers_max_label_horizon` | All must be `True` |
| `src/model_io.py:319-377` | `save_registry_artifact(...)` has no validation gate | Add defense-in-depth: refuse `validation["evidence_grade"] != "performance"` unless `allow_ic_only=True` |

### Contract

New in `src/validation.py`:

```python
class ValidationGateError(RuntimeError):
    """Raised when a validation report is not fit to promote a model."""

@dataclass(frozen=True)
class ValidationGateResult:
    passed: bool
    evidence_grade: Literal["performance", "ic_only"]
    problems: tuple[str, ...]
    checks: dict[str, bool]

def assert_validation_gate(
    report: PanelWalkForwardReport,
    *,
    min_folds: int = 3,
    min_performance_folds: int = 2,
    accept_ic_only: bool = False,
) -> ValidationGateResult:
    """Raise ValidationGateError unless the report proves out-of-sample validity."""
```

Gate rules (all hard unless marked):

| # | Check | Failure |
|---|---|---|
| G1 | `len(report.metrics_by_fold) >= min_folds` | `"only N valid folds (< min_folds)"` |
| G2 | `report.leakage_checks` non-empty and `all(value is True)` | lists every `False`/missing key |
| G3 | `"no_train_after_test_start"`, `"no_label_overlap"`, `"all_symbols_split_by_time"`, `"embargo_covers_max_label_horizon"` present | missing key = failure (no defaults) |
| G4 | `report.aggregate.get("mean_rank_ic")` and `"mean_hit_rate"` are not `None` | `"no out-of-sample IC evidence"` |
| G5 | every non-`None` aggregate value is finite (`np.isfinite`) | names the offending key |
| G6 | every fold metric that is not `None` is finite | names fold + field |
| G7 | `report.aggregate.get("performance_folds", 0) >= min_performance_folds` | `"no cost-adjusted performance evidence"`; only bypassable with `accept_ic_only=True`, which stamps `evidence_grade="ic_only"` |

`train_dual.main()`:

```python
gate = assert_validation_gate(report, accept_ic_only=args.accept_ic_only)
# gate.evidence_grade -> validation metadata
final.fit(...)                      # only after gate
save_registry_artifact(..., validation={"panel": report.aggregate,
                                        "leakage": report.leakage_checks,
                                        "evidence_grade": gate.evidence_grade})
```

`save_registry_artifact()` defense-in-depth:

```python
grade = (validation or {}).get("evidence_grade", "ic_only")
if grade != "performance" and not allow_ic_only:
    raise ModelArtifactError("refusing to register an artifact without cost-adjusted performance evidence")
```

Invariants:

- `I1` A zero-fold report can never reach `final.fit()` or `save_registry_artifact()`.
- `I2` Any `leakage_checks` value `False` or missing blocks registration.
- `I3` NaN/`inf` in aggregate or fold metrics blocks registration (financial metrics must be real).
- `I4` `evidence_grade` is persisted in `registry.json` and readable via `ModelRegistry.artifact(role).validation`.
- `I5` Gate failures exit `train_dual` non-zero with the full `problems` list (no partial artifact
  written; no half-written registry file).
- `I6` `walk_forward_validate_panel` itself is unchanged; the gate is an explicit, testable layer.

### Required tests

| Test | Asserts |
|---|---|
| `tests/test_validation_gate.py::test_zero_folds_blocks_registration` | gate raises; `save_registry_artifact` monkeypatched and **never called** |
| `…::test_failed_leakage_check_blocks_registration` (parametrize each of the 5 keys) | each `False` raises with the key named |
| `…::test_missing_leakage_key_blocks_registration` | pop a key ⇒ raises |
| `…::test_nan_aggregate_blocks_registration` | inject `mean_rank_ic=nan`/`inf` ⇒ raises |
| `…::test_nan_fold_metric_blocks_registration` | inject `rank_ic=nan` in one fold ⇒ raises |
| `…::test_ic_only_requires_explicit_flag` | `performance_folds=0` raises unless `accept_ic_only=True`; then `evidence_grade=="ic_only"` |
| `…::test_save_registry_artifact_rejects_ic_only` | direct call with `evidence_grade="ic_only"` raises |
| `…::test_good_report_passes_and_registers` | gate returns `performance`, artifact written to `tmp_path` registry |

### Negative / adversarial

- Empty `metrics_by_fold` but `aggregate["folds"]=5` (inconsistent report) ⇒ G1 fails (folds counted
  from the list, never from the aggregate).
- `leakage_checks` present but containing truthy strings (`"True"`) ⇒ fails (`is True` required).
- Registry write interrupted: use temp file + `os.replace` so no corrupt `registry.json` remains.

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_validation_gate.py -q
grep -n "assert_validation_gate" train_dual.py src/validation.py
.venv/bin/python -m pytest tests/test_train_dual.py -q               # offline monkeypatched run
```

---

## SPEC-W1-06 — D2: regressor vs classifier serialization, verification and fail-closed dispatch

**Covers:** FBOT-01 (D2).
**Current defect:** `src/model_io.py:194` always constructs `XGBClassifier` when loading a role
artifact, so the `expected_return` regressor is deserialized as a classifier (wrong objective,
clipped/rounded outputs or outright failure). `src/strategist.py:273-281` swallows every
load/predict exception and silently substitutes momentum — the live loop then trades a "model" that
is not the registered model.

### Exact anchors

| File:line | Current behavior | Required change |
|---|---|---|
| `src/model_io.py:153-162` | `ModelArtifact(role, model_path, feature_columns, horizon, validation, trained_at)` | Add `estimator_type: Literal["regressor","classifier"]` and `objective: str` |
| `src/model_io.py:190-195` | `model = XGBClassifier(); model.load_model(model_path)` | Dispatch on `estimator_type`: `XGBRegressor` for regressor, `XGBClassifier` for classifier |
| `src/model_io.py:219-231` | `_load_metadata()` builds artifacts from `registry.json`; missing keys silently default | Require `estimator_type` + `objective`; a missing key is a `ModelArtifactError` naming role/file/remedy |
| `src/model_io.py:234-264` | `register()` (in-memory) has no estimator type | Add the same fields (required for non-test use; tests may pass explicit values) |
| `src/model_io.py:277-302` | `verify()` checks presence/emptiness only | Also check role↔estimator compatibility, objective non-empty, and `estimator_type` ∈ allowed set |
| `src/model_io.py:304-316` | `load()` / `predict()` | Unchanged, but must propagate `ModelArtifactError` (no swallowing) |
| `src/model_io.py:319-377` | `save_registry_artifact()` writes `model_path, feature_columns, horizon, validation, trained_at` | Add `estimator_type` + `objective`; infer from the model object when not passed (`isinstance(XGBRegressor)`), and require an explicit value when ambiguous |
| `src/strategist.py:266-283` | `except Exception: raw = None` → momentum fallback | Only fall back when `model_registry is None` **or** `config.ALLOW_MODEL_FALLBACK=true` (explicit, logged, non-default). With a registry present and a load/predict failure: raise `ModelArtifactError` (or return an all-`NaN` Series after logging ERROR + incrementing `model_failure_count`) so `SPEC-W1-08`'s edge gate refuses entries |
| `train_dual.py:160-174` | `XGBRegressor(objective="reg:squarederror", …)` | Pass `estimator_type="regressor"`, `objective="reg:squarederror"` to `save_registry_artifact` |
| `train.py:67-85` (`save_model`) | Legacy single-model classifier path | Leave intact; it is not the registry contract (documented) |

### Contract

```python
EstimatorType = Literal["regressor", "classifier"]

_ROLE_ESTIMATOR_CONTRACT: dict[str, EstimatorType] = {
    "expected_return": "regressor",
    "up_direction": "classifier",
    "regime": "classifier",
    "tactical": "classifier",
}

@dataclass(frozen=True)
class ModelArtifact:
    role: ModelRole
    model_path: str
    feature_columns: tuple[str, ...]
    horizon: Literal["interday", "intraday"]
    validation: dict
    trained_at: str
    estimator_type: EstimatorType
    objective: str

def _load_registry_model_file(model_path: str, *, estimator_type: EstimatorType) -> object: ...
```

`registry.json` entry (new schema, additive):

```json
{
  "expected_return": {
    "model_path": "models/registry/expected_return.json",
    "feature_columns": ["ret_20", "..."],
    "horizon": "interday",
    "estimator_type": "regressor",
    "objective": "reg:squarederror",
    "evidence_grade": "performance",
    "validation": {"panel": {}, "leakage": {}, "evidence_grade": "performance"},
    "trained_at": "2026-10-26T00:00:00+00:00"
  }
}
```

Invariants:

- `I1` A `regressor` artifact is loaded with `XGBRegressor`, a `classifier` with `XGBClassifier`;
  no code path can load `expected_return` as a classifier.
- `I2` Round-trip numerical equality: for the same feature matrix,
  `predict(before_save)` and `predict(after_reload)` differ by `<= 1e-9` absolute (float32 XGBoost
  tolerance; assert with `np.testing.assert_allclose(..., rtol=0, atol=1e-9)`).
- `I3` Classification roles keep `predict_proba`; regression roles expose continuous `predict`
  values and are **not** clipped to `{0,1}`.
- `I4` `verify(("expected_return",))` raises when the stored `estimator_type != "regressor"`, when
  `objective` is empty, or when the role is unknown to the contract map (unknown role ⇒
  `ModelArtifactError`, not a default).
- `I5` `verify()` never mutates or rewrites `registry.json`.
- `I6` With a registry configured and a corrupted/missing model file, `InterdayStrategist` emits
  ERROR + `model_artifact_errors` telemetry and produces no usable expected returns
  (`NaN`/raise) — it must **not** silently return momentum estimates.
- `I7` `ALLOW_MODEL_FALLBACK` is read once at construction, logged loudly when enabled, and is
  `False` by default; a test asserts the default.

### Required tests

| Test | Asserts |
|---|---|
| `tests/test_model_io_estimator.py::test_regressor_round_trip_numerical_equality` | train tiny `XGBRegressor` on synthetic data, `save_registry_artifact`, reload `ModelRegistry`, `assert_allclose` to `1e-9` |
| `…::test_classifier_round_trip_preserves_probabilities` | same for a classifier role |
| `…::test_missing_estimator_type_is_rejected` | hand-written legacy entry ⇒ `ModelArtifactError` mentioning `estimator_type` |
| `…::test_verify_rejects_role_estimator_mismatch` | `expected_return` marked `classifier` ⇒ verify raises |
| `…::test_verify_rejects_empty_objective` | raises |
| `…::test_unknown_role_is_rejected` | raises |
| `…::test_save_infers_estimator_type_from_model_object` | `XGBRegressor` without explicit arg ⇒ persisted as `regressor` |
| `tests/test_strategist_fail_closed.py::test_registry_load_failure_does_not_return_momentum` | corrupted artifact ⇒ no momentum values; ERROR logged; entries then blocked by the edge gate |
| `…::test_fallback_requires_explicit_flag` | `ALLOW_MODEL_FALLBACK=false` ⇒ raises; `=true` ⇒ momentum + loud warning |
| `…::test_momentum_fallback_never_used_for_expected_return_when_registry_present` | registry present + failing predict ⇒ `model_artifact_errors > 0`, `NaN` outputs |

### Negative / adversarial

- A JSON booster trained with `reg:squarederror` loaded as a classifier must fail **at load/verify**,
  not at predict time.
- Truncated/corrupt artifact file ⇒ `ModelArtifactError` from `verify` and from `load`.
- Duplicate role registration (two writers) ⇒ last-writer-wins is not enough; `save_registry_artifact`
  writes atomically and old entry is replaced, never merged into an invalid hybrid.

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_model_io_estimator.py tests/test_strategist_fail_closed.py -q
grep -n "XGBRegressor\|estimator_type" src/model_io.py
```

---

## SPEC-W1-07 — D3: explicit live model role contract verified before `Broker()`

**Covers:** FBOT-01 (D3).
**Current defect:** `src/tactical_executor.py:34` requires `("expected_return", "regime")`, but
`train_dual.py` only ever registers `expected_return`. `run_bot.py:64-65` constructs `Broker()`
before any model/feature/price-coverage verification; the registry is only checked later (or not at
all) via `_model_artifacts_valid()`.

### Exact anchors

| File:line | Current behavior | Required change |
|---|---|---|
| `src/tactical_executor.py:34` | `_REQUIRED_LIVE_MODEL_ROLES = ("expected_return", "regime")` | Set to `("expected_return",)` and document the deterministic regime contract |
| `src/tactical_executor.py:395-406` | `_model_artifacts_valid()` → `verify(roles)`, returns `False` on failure | Keep, but call once at construction and fail startup (not just a risk input) |
| `src/tactical_executor.py:205-230` | `__init__` builds the risk machine/loop | Add `model_registry.verify(REQUIRED)` in `__init__` (raise `ModelArtifactError`) |
| `src/strategist.py:96` | `AllocationMatrix.regime` field | Regime stays **deterministic** (`_classify_regime` from features); no model artifact required — declare it in the contract constant/docstring and in `README.md` |
| `run_bot.py:37-65` | Feature-store load → `is_empty()` → `Broker()` → `ModelRegistry` | Move registry construction + `verify_live_startup_contract(...)` **before** `Broker()` |
| `config.py:310-321` | Paths/lookbacks | Add `MIN_PRICE_COVERAGE: float = 0.90`, `MIN_FEATURE_COVERAGE: float = 0.90`, `STARTUP_MAX_DATA_STALENESS_SECONDS = MAX_DATA_STALENESS_SECONDS` |
| `src/data.py` `PointInTimeFeatureStore` | No coverage helper | Add `coverage_report(symbols, as_of, fields)` → per-symbol `last_available_at`, booleans |

### Contract

```python
# src/tactical_executor.py
REQUIRED_LIVE_MODEL_ROLES: tuple[str, ...] = ("expected_return",)
DETERMINISTIC_ROLE_CONTRACT: dict[str, str] = {
    "regime": "deterministic: src/strategist.py _classify_regime(features); no artifact",
}

# new: src/startup_contract.py
@dataclass(frozen=True)
class CoverageReport:
    symbols_required: tuple[str, ...]
    symbols_with_price: tuple[str, ...]
    price_coverage: float
    feature_coverage: float
    stalest_seconds: float
    missing_symbols: tuple[str, ...]
    as_of: datetime

@dataclass(frozen=True)
class StartupContractReport:
    registry_roles: tuple[str, ...]
    coverage: CoverageReport
    problems: tuple[str, ...]

def verify_live_startup_contract(
    *,
    feature_store,
    model_registry,
    symbols: Iterable[str],
    as_of: datetime,
    required_roles: tuple[str, ...] = REQUIRED_LIVE_MODEL_ROLES,
    min_price_coverage: float = config.MIN_PRICE_COVERAGE,
    min_feature_coverage: float = config.MIN_FEATURE_COVERAGE,
    max_staleness_seconds: int = config.STARTUP_MAX_DATA_STALENESS_SECONDS,
) -> StartupContractReport:  # raises StartupContractError on any problem
```

`run_bot.run_dual()` order (new):

```
1. load feature store (existing)          -> abort if empty (existing)
2. model_registry = ModelRegistry(...)    -> no broker yet
3. verify_live_startup_contract(...)      -> abort with actionable message
4. Broker()                               -> only now is capital reachable
5. strategist / portfolio manager / risk machine / executor
6. executor.run_forever()
```

Invariants:

- `I1` No `Broker()` call occurs before `verify_live_startup_contract` returns success (testable by
  monkeypatching `Broker` to raise).
- `I2` Missing `expected_return` artifact ⇒ abort with `SystemExit(1)` and a message naming the
  command to fix it (`python train_dual.py`).
- `I3` Price coverage is computed only over records with `available_at <= as_of` and within
  `max_staleness_seconds`; historical records never count as "fresh".
- `I4` < `min_price_coverage` symbols with a fresh price ⇒ abort (no trading a half-blind book).
- `I5` Feature coverage counts the fraction of the universe with all `config.FEATURE_COLUMNS`
  populated at `as_of`; below threshold ⇒ abort.
- `I6` The regime is explicitly documented as deterministic in `README.md` and the executor
  docstring; no `regime` artifact is silently required or silently ignored.
- `I7` `TacticalExecutor.__init__` re-verifies the same required roles, so a direct (non-`run_bot`)
  construction cannot skip the contract.

### Required tests

| Test | Asserts |
|---|---|
| `tests/test_startup_contract.py::test_missing_expected_return_aborts_before_broker` | `Broker` monkeypatched to raise `AssertionError` if constructed; run aborts with `SystemExit(1)` first |
| `…::test_low_price_coverage_aborts` | 50% coverage vs 90% threshold ⇒ abort with missing symbols listed |
| `…::test_stale_prices_do_not_count` | record `available_at = as_of - 2*max_staleness` ⇒ coverage 0 |
| `…::test_low_feature_coverage_aborts` | missing feature columns ⇒ abort |
| `…::test_happy_path_returns_report` | registry + full coverage ⇒ report returned, then broker constructed |
| `tests/test_tactical_contract.py::test_required_roles_is_expected_return_only` | `_REQUIRED_LIVE_MODEL_ROLES == ("expected_return",)` and `"regime"` in `DETERMINISTIC_ROLE_CONTRACT` |
| `…::test_executor_init_raises_on_missing_role` | constructing `TacticalExecutor` with an empty registry raises |

### Negative / adversarial

- Registry present but `expected_return` artifact corrupt ⇒ abort before broker.
- Feature store contains only macro records (no prices) ⇒ price coverage 0 ⇒ abort.
- `as_of` naive datetime ⇒ treated as UTC, documented; a test pins the behavior.
- Provider outage at startup (registry on a read-only FS) ⇒ abort, no retry loop that could race
  the `Broker()`.

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_startup_contract.py tests/test_tactical_contract.py -q
grep -n "verify_live_startup_contract\|Broker()" run_bot.py
```

---

## SPEC-W1-08 — P0-A: true intraday PIT bars + horizon metadata in the tactical edge gate

**Covers:** FBOT-01 (P0-A).

### Defect being fixed

1. `src/macro.py:501-558` (`_daily_bar_records`) ingests only one daily-close record per symbol per
   day, stamped at the last bar's completion. `PointInTimeFeatureStore.build_intraday_snapshot`
   (`src/data.py:953-1000`) asks for a 120-minute lookback (`config.INTRADAY_LOOKBACK_MINUTES=120`)
   but there are no intraday records, so `last_price` is `NaN` and all intraday features are missing.
2. `src/tactical_executor.py:150-151` refuses an intent when `latest_price` is missing — so the
   tactical layer silently never trades; worse, if a stale daily close is the only price it prices
   the order off yesterday's close.
3. `TargetAllocation` (`src/strategist.py:84-98`) carries `expected_return` with no horizon and no
   `as_of`, while `src/tactical_executor.py:495-510` compares it directly to a per-trade cost
   hurdle — comparing a 5-day model output to a one-way cost as if both were the same horizon.

### Exact anchors

| File:line | Current behavior | Required change |
|---|---|---|
| `src/macro.py:501-558` | `_daily_bar_records` → one record/day (`event_time = last_bar_start + 1h`) | Add `_intraday_bar_records(...)`; keep daily records for back-compat but stamp intraday bars distinctly |
| `src/macro.py:536-556` | `field="close"`, `revision_id=event_time.date()` | Intraday: `revision_id = f"{symbol}:{bar_start.isoformat()}"`, `event_time = bar_start`, `available_at = bar_start + bar_duration` |
| `src/data.py:953-1000` | `build_intraday_snapshot` reads `close` series + `vwap/bid/ask/order_flow_imbalance/volume_percentile` | Populate `last_price` from intraday closes; add bar-derived microstructure (`bar_range_bps`, `ret_1m`, `ret_5m`, `realized_vol_30m/60m`, `vwap_distance`, `volume_percentile`) and keep missing quote fields explicit (`spread_bps_missing=1.0`) |
| `src/strategist.py:84-98` | `TargetAllocation` has `expected_return`, `expected_volatility` | Add `horizon_days: int` and `as_of: datetime` (propagated from `AllocationMatrix.as_of`) |
| `src/tactical_executor.py:495-510` | `mu_bps = expected_return * 1e4`; hurdle `max(MIN_TRADE_EDGE_BPS, ESTIMATED_ROUND_TRIP_COST_BPS)` | `_edge_hurdle_bps(horizon_days)` and `_expected_edge_bps(expected_return, horizon_days)`; missing/unknown horizon ⇒ fail closed; stale `as_of` ⇒ fail closed |
| `src/tactical_executor.py:512-530` | Builds intraday snapshot, needs `last_price` | Use the freshest available price (intraday close, else last daily close **only if** `age <= STARTUP_MAX_DATA_STALENESS_SECONDS`) and record the source in telemetry |
| `config.py:318-321` | `INTRADAY_LOOKBACK_MINUTES = 120` | Keep; add `INTRADAY_BAR_DURATION = "1h"` and `MAX_INTRADAY_LOOKBACK_BARS = 48` (ingest buffer ≥ 2× lookback) |

### Contract and formulas

Ingestion (new `_intraday_bar_records`, in `src/macro.py`):

```python
def _intraday_bar_records(
    *, symbols: Iterable[str], start: datetime, end: datetime,
    bar_duration: timedelta = timedelta(hours=1),
) -> tuple[list[PointInTimeRecord], list[str]]: ...
```

For each bar `b` with start `s` and OHLCV columns:

```
event_time   = s                       # the interval the bar describes
available_at = s + bar_duration        # knowable only when the bar completes
source       = "alpaca"
entity_id    = symbol
field        = "close" | "open" | "high" | "low" | "volume" | "vwap" (only if column exists)
revision_id  = f"{symbol}:{s.isoformat()}"
value        = float(b[field])
```

Serving: `build_intraday_snapshot(symbols, as_of, lookback_minutes)` must return, for every symbol
with ≥1 eligible bar:

```
last_price          = close of the most recent bar with available_at <= as_of
ret_1m/ret_5m       = close[-1]/close[-k] - 1                      (only when enough bars)
realized_vol_30m/60m= stddev(bar returns) * sqrt(periods_per_year) (annualized, documented)
vwap_distance       = last_price / vwap - 1                        (when vwap present)
bar_range_bps       = (high - low) / close * 1e4                   (microstructure proxy)
volume_percentile   = percentile rank of last bar volume in lookback
```

Horizon-compatible edge hurdle (`src/tactical_executor.py`):

```
expected_edge_bps  = expected_return * 10_000                     # return over horizon_days
required_edge_bps  = max(MIN_TRADE_EDGE_BPS * horizon_days,
                         ESTIMATED_ROUND_TRIP_COST_BPS)
enter only if horizon_days >= 1
           and expected_edge_bps >= required_edge_bps
           and (now - allocation.as_of) <= ALLOCATION_STALE_SECONDS
           and expected_return is finite
```

Rationale (recorded in code): the full round-trip cost is paid once regardless of holding period,
so it can never be amortized below `ESTIMATED_ROUND_TRIP_COST_BPS`; the hard edge floor, however,
is a **per-day** requirement, so a multi-day horizon must clear `MIN_TRADE_EDGE_BPS * horizon_days`.

Invariants:

- `I1` Intraday records exist for ≥ `INTRADAY_LOOKBACK_MINUTES / bar_minutes` bars before any
  decision; `build_intraday_snapshot(as_of=now)` returns non-`NaN` `last_price` for every symbol
  with fresh bars.
- `I2` No intraday bar is visible before its completion (`available_at = bar_start + duration`).
- `I3` Intraday and daily records never collide in `_by_key` (distinct `revision_id`).
- `I4` `last_price` used for an order is ≤ `MAX_DATA_STALENESS_SECONDS` old; older ⇒ no order +
  explicit telemetry reason `stale_price`.
- `I5` Missing `horizon_days`, `horizon_days < 1`, `as_of` missing, or stale `as_of` ⇒ **no entry**
  (fail closed), with a printed/telemetry reason. Reductions/exits are never gated.
- `I6` `expected_edge_bps` and `required_edge_bps` are both reported in the telemetry line so the
  hurdle is auditable.
- `I7` Backwards compatibility: `TargetAllocation` construction without the new fields raises a
  clear `TypeError`/`ValueError` (no silent default of `horizon_days=1`).

### Required tests

| Test | Asserts |
|---|---|
| `tests/test_intraday_pit.py::test_intraday_records_have_bar_completion_availability` | `event_time=start`, `available_at=start+1h`, distinct revision ids |
| `…::test_intraday_snapshot_populates_last_price_over_120m` | 4 hourly bars ⇒ `last_price` == last close, `ret_1m`/`ret_5m` finite |
| `…::test_intraday_snapshot_never_uses_incomplete_bar` | `as_of` mid-bar ⇒ previous bar's close only |
| `…::test_daily_and_intraday_records_coexist` | both retained; `_series` returns the freshest vintage per event |
| `…::test_order_priced_off_fresh_bar_not_yesterday_close` | intent price from intraday close; `price_age_seconds` reported |
| `tests/test_horizon_edge_gate.py::test_one_day_horizon_hurdle_is_max_of_min_and_cost` | 20 bps edge, 1 day ⇒ passes (>= 20) |
| `…::test_multi_day_horizon_scales_min_edge` | 4-day horizon, 30 bps edge ⇒ blocked (needs >= 40) |
| `…::test_missing_horizon_fails_closed` | no `horizon_days` ⇒ no entry |
| `…::test_stale_allocation_as_of_fails_closed` | `as_of` older than `ALLOCATION_STALE_SECONDS` ⇒ no entry |
| `…::test_exit_never_gated_by_horizon` | reduction with missing horizon still allowed |

### Negative / adversarial

- Duplicate bar timestamps ⇒ single record per `(event_time, revision_id)`; no crash.
- Bar with `NaN` close ⇒ skipped + counted in `errors`, never a `NaN` feature.
- Crypto 24/7 bars vs equity session gaps: lookback is per symbol; a Friday equity bar is not
  presented as "fresh" on Sunday.
- Timezone-naive bar index ⇒ normalized once to UTC; mixed tz ⇒ error, not silent coercion.

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_intraday_pit.py tests/test_horizon_edge_gate.py -q
grep -n "_intraday_bar_records\|horizon_days\|required_edge_bps" src/macro.py src/strategist.py src/tactical_executor.py
```

---

## SPEC-W1-09 — P0-B: vintage-safe macro revision IDs and SEC acceptance timestamps

**Covers:** FBOT-01 (P0-B).

### Defect being fixed

`src/macro.py:213,332` use `revision_id = f"{sid}:{event_time.date()}"`. The store key
(`src/data.py:731-738`) includes `revision_id`, so a revised value for the same observation
**overwrites** the prior vintage instead of appending. Additionally
`src/macro.py:222-226` and `:317-319` collapse rows per `event_time`
(`deduped[rec.event_time] = rec`, `best_by_period[period] = ...`), discarding earlier vintages
entirely. Consequence: historical `available_at` can move forward / backward and a decision cannot
be reconstructed from what was knowable then. `src/macro.py:466-492` also dates SEC filings from
`filingDate` only, ignoring the true `acceptanceDateTime`.

### Exact anchors

| File:line | Current behavior | Required change |
|---|---|---|
| `src/macro.py:213` | `revision_id=f"{sid}:{event_time.date()}"` (FRED) | `revision_id=f"{sid}:{event_time.isoformat()}:{vintage_tag}"` where `vintage_tag = available_at.isoformat()` (or `sha1(f"{value:.10g}")[:12]` when two fetches share a stamp) |
| `src/macro.py:222-226` | `deduped[event_time] = rec` keeps last row per date | Dedupe only **identical** `(event_time, revision_id)`; distinct vintages are all retained |
| `src/macro.py:330-333` | BLS `available_at = max(...)` | Keep (SPEC-W1-03) |
| `src/macro.py:332` | BLS `revision_id=f"{sid}:{event_time.date()}"` | Same vintage-safe scheme |
| `src/macro.py:317-319` | `best_by_period[period] = (event_time, value)` keeps only the latest row per period | Preserve every distinct `(event_time, revision_id)`; if the source repeats a row verbatim, dedupe by `revision_id` only |
| `src/macro.py:466-492` | `_parse_submissions` uses `filingDate` only; `available_at = filing_date + lag` | Read `acceptanceDateTime` (ISO 8601 with time) where present: `event_time = acceptance_time`, `available_at = max(acceptance_time, ...)`; fallback to `filingDate + lag` only when absent |
| `src/data.py:731-738` | `_by_key = (source, entity_id, field, event_time, revision_id)` | Unchanged — distinct revision IDs now append |
| `src/data.py:775-798` (`_series`) | Keeps latest vintage per `event_time` as of `as_of` | Unchanged — this is the correct PIT query semantics; add a test that proves it |
| `README.md` macro section | Documents revision IDs as date-based | Update to vintage-safe revision IDs + SEC acceptance timestamps |

### Contract

```
FRED/BLS record:
  revision_id = f"{series_id}:{event_time.isoformat()}:{vintage_tag}"
  vintage_tag = available_at.isoformat()             # stable per fetch vintage
  or sha256(f"{value!r}")[:12]                       # when two fetches share a timestamp

SEC record (when acceptanceDateTime present):
  event_time   = acceptance_time (UTC)
  available_at = acceptance_time                     # knowable at acceptance
  revision_id  = accession_number
SEC record (fallback):
  event_time   = filing_date (00:00Z)
  available_at = filing_date + lag
  revision_id  = accession_number
```

Invariants:

- `I1` Two fetches returning different values for the same `event_time` produce **two** records with
  distinct `revision_id`s; `len(store)` grows by 2.
- `I2` The earlier vintage's `available_at` is byte-identical before and after the later fetch (no
  forward shift, no overwrite).
- `I3` `query_asof(as_of=T1)` returns the vintage available at `T1`; `query_asof(as_of=T2>T1)`
  returns the newer vintage for the same `event_time`.
- `I4` Re-ingesting the same fetch twice does not grow the store (idempotent by `_by_key`).
- `I5` SEC `acceptanceDateTime` is preferred over `filingDate`; when both exist the record's
  `event_time` equals the acceptance time.
- `I6` SEC fallback still applies the conservative lag; no record is ever available at
  `filing_date` 00:00 when acceptance is unknown.
- `I7` `revision_id` is deterministic for the same input (no wall-clock in the ID unless it is the
  explicit `retrieved_at` vintage).

### Required tests

| Test | Asserts |
|---|---|
| `tests/test_macro_vintage.py::test_fred_revision_appends_not_overwrites` | two different values, same observation date ⇒ 2 records, 2 revision ids |
| `…::test_earlier_vintage_available_at_is_immutable` | capture record after fetch 1; fetch 2; compare |
| `…::test_as_of_selects_historical_vintage` | `as_of` between the two vintages returns vintage 1 |
| `…::test_reingest_is_idempotent` | same payload twice ⇒ unchanged count |
| `…::test_bls_revision_appends_not_overwrites` | same for BLS |
| `…::test_sec_uses_acceptance_datetime_when_present` | fixture with `acceptanceDateTime` distinct from `filingDate` ⇒ `event_time == acceptance` |
| `…::test_sec_falls_back_to_conservative_lag` | no acceptance field ⇒ `available_at == filing_date + lag` |
| `…::test_sec_acceptance_naive_timestamp_treated_as_utc` | pinned behavior |

### Negative / adversarial

- Same event_time, same value, different `retrieved_at` ⇒ new vintage is allowed (it proves when we
  knew it) but `I3` must still return the correct historical value.
- Malformed `acceptanceDateTime` (e.g. `"not-a-date"`) ⇒ fall back + WARN, never crash the connector.
- Two series from different sources with identical ids must not collide (`source` is part of the
  key).
- Future-dated `acceptanceDateTime` ⇒ clamped/rejected with an explicit error counted in
  `connector.result.errors` (no data from the future).

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_macro_vintage.py -q
.venv/bin/python -m pytest tests/test_macro_connectors.py -q
```

---

## SPEC-W1-10 — P0-C: corrupt risk state fails closed; true 24h rolling PnL and staleness

**Covers:** FBOT-01 (P0-C).

### Defect being fixed

| Defect | Anchor | Current |
|---|---|---|
| Corrupt/unreadable state → `NORMAL` | `src/guardrails.py:268-269` | `except Exception: self.state = RiskState.NORMAL` |
| "Rolling PnL" is a snapshot sum | `src/tactical_executor.py:331-334` | `realized + unrealized` since inception, not 24h |
| Missing data timestamps → fresh | `src/tactical_executor.py:336-346` | `if not candidates: return 0` |
| Unknown order count/error rate → benign | `src/tactical_executor.py:379-394` | `return 0` / `return 0.0` |

### Exact anchors

| File:line | Required change |
|---|---|
| `src/guardrails.py:255-269` | On any load exception (parse error, wrong enum value, unreadable, `TypeError`): set `self.state = RiskState.KILL_PROCESS`, set `self._state_corrupt = True`, log `[risk] CORRUPT RISK STATE ...` with the path and reason; **never** overwrite the corrupt file until an operator clears it |
| `src/guardrails.py:271-300` (`_save`) | Add fields: `equity_anchor` (`{ts, equity, window_complete}`), `breaker` (`{tripped_at, trip_count, quarantine_until, step_down_profile}`); atomic write (tmp + `os.replace`) |
| `src/guardrails.py:375-394` | `permissions_for_state(KILL_PROCESS)` already denies new/increase/liquidation-allowed/kill — keep; add an explicit test that corrupt-load state resolves to `KILL_PROCESS` and `kill_process=True` |
| `src/tactical_executor.py:331-334` | `_rolling_pnl(snapshot, now)` = `snapshot.equity - anchor_equity_24h(now)`; anchor persisted in `models/equity_curve.jsonl` (append `{ts, equity}` on every loop, prune `> 25h`), fallback to the persisted `equity_anchor` in risk state; if neither exists ⇒ return `None` (unknown) and treat as breach-risk (deny new entries), never `0.0` |
| `src/tactical_executor.py:336-346` | `if not candidates: return MAX_DATA_STALENESS_SECONDS + 1` (fail closed ≠ fresh); also treat `now - newest > MAX_DATA_STALENESS_SECONDS` as stale |
| `src/tactical_executor.py:379-394` | `_open_order_count()` unknown ⇒ `return -1` (sentinel = "limit reached", deny new entries) and set `degraded=True`; `_api_error_rate()` unknown ⇒ `return 1.0` |
| `config.py:316` | Keep `RISK_STATE_PATH`; add `EQUITY_CURVE_PATH = "models/equity_curve.jsonl"`, `ROLLING_PNL_WINDOW_HOURS = 24`, `EQUITY_CURVE_MAX_SAMPLES = 288` |
| `deploy/` + `OPERATIONS.md` §4 | Document the new state files and the operator reset procedure |

### Contract

```
24h rolling PnL:
  anchor(now) = equity sample with the greatest ts <= now - 24h
                (nearest-earlier; if none, the oldest available sample with window_complete=False)
  rolling_pnl(now) = equity_now - anchor(now).equity
  window_complete  = anchor(now).ts <= now - 24h
```

Breaker usage (`src/execution.py:1770-1797` and the dual risk machine):

- `rolling_pnl` finite and `window_complete` ⇒ normal 24h loss limit evaluation.
- `rolling_pnl` finite but `window_complete=False` ⇒ loss limit still evaluated against the partial
  window (never silently skipped), `[risk]` telemetry marks `window_incomplete=true`, and new
  entries are denied until the window completes **or** 24h of history exists.
- `rolling_pnl is None` (no history/equity) ⇒ deny new entries, `HALT_TRADING` if a loss limit
  cannot be evaluated at all, and never `NORMAL`.

Staleness:

```
staleness_seconds = now - max(allocation.as_of, latest feature available_at)
missing timestamps  => staleness_seconds = MAX_DATA_STALENESS_SECONDS + 1  (stale)
```

Invariants:

- `I1` No code path maps corrupt risk state to `NORMAL`/`FREEZE`/`REDUCE`; only `KILL_PROCESS`.
- `I2` `_rolling_pnl` equals `equity_now − equity_24h_anchor` when the window is complete.
- `I3` Samples older than 24h are pruned but the anchor used is the nearest sample at/before
  `now − 24h` (not the oldest retained sample), so the window never silently shortens.
- `I4` A missing/unknown timestamp produces `staleness_seconds > MAX_DATA_STALENESS_SECONDS`.
- `I5` Unknown order count/error rate cannot look healthy (`-1` / `1.0`).
- `I6` Risk-state writes are atomic and survive `kill -9` between loop iterations (temp+rename,
  `fsync`).

### Required tests

| Test | Asserts |
|---|---|
| `tests/test_risk_fail_closed.py::test_corrupt_json_loads_kill_process` | malformed JSON ⇒ `state == KILL_PROCESS`, `kill_process=True`, file not overwritten |
| `…::test_unknown_state_enum_loads_kill_process` | `{"state": "BANANA"}` ⇒ `KILL_PROCESS` |
| `…::test_unreadable_state_file_loads_kill_process` | `chmod 000` (skip if root) or path is a directory ⇒ `KILL_PROCESS` |
| `…::test_state_write_is_atomic` | monkeypatch `os.replace`; assert tmp file used; no partial JSON on simulated failure |
| `tests/test_rolling_pnl.py::test_rolling_pnl_uses_24h_anchor` | curve with known equities ⇒ exact delta |
| `…::test_anchor_is_nearest_earlier_sample_not_oldest` | sparse curve ⇒ correct anchor |
| `…::test_missing_history_returns_none_and_blocks_entries` | empty curve ⇒ `None`, no entry |
| `…::test_window_incomplete_is_reported` | 2h of history ⇒ `window_complete=False`, partial-window limit still evaluated |
| `tests/test_staleness.py::test_missing_timestamps_are_stale` | `>= MAX_DATA_STALENESS_SECONDS + 1` |
| `…::test_unknown_order_count_blocks_entries` | `-1` sentinel ⇒ `limit_reached` |
| `…::test_unknown_api_error_rate_is_one` | `1.0` |

### Negative / adversarial

- `risk_state.json` contains a valid state but `high_watermark_equity` is `NaN`/negative ⇒ treated as
  corrupt ⇒ `KILL_PROCESS`.
- Clock skew moving `now` backwards ⇒ staleness `>= 0`, anchor lookup still nearest-earlier.
- Equity curve file truncated mid-line ⇒ last valid sample used, corrupt tail logged, no crash.
- Concurrent writers ⇒ single-writer assumption documented; file lock or append-only with `O_APPEND`
  and a test for interleaved lines.

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_risk_fail_closed.py tests/test_rolling_pnl.py tests/test_staleness.py -q
sed -n '255,300p' src/guardrails.py
```

---

## SPEC-W1-11 — P0-D: promotion evidence from reconciled fill truth

**Covers:** FBOT-01 (P0-D).

### Defect being fixed

`src/guardrails.py:758-800` computes promotion evidence from `trades_log.csv` (or `fills_log.csv`)
rows and a logged/reference-price PnL. `Vision.md`'s verified baseline records ~$250 drift vs
broker-true equity. `src/accounting.py` (untracked WIP) already provides a broker-activity ledger
with `Decimal` replay, `snapshot()`, `reconcile()` and `summary()`.

### Exact anchors

| File:line | Current behavior | Required change |
|---|---|---|
| `src/guardrails.py:711-745` | Signature `verify_promotion_evidence(profile, *, trades_log_path, fills_log_path, risk_state_path, min_trades, max_slippage_bps_p95)` | Add `accounting_db_path: str \| None = None`; PnL/fill evidence **must** come from the ledger |
| `src/guardrails.py:745-760` | Override flag short-circuits before evidence | Override stays, but `SPEC-W1-14` limits it during quarantine |
| `src/guardrails.py:758-800` | Reads CSV rows, computes `total_pnl` from a `pnl` column | Delete the PnL-from-CSV path; CSV is used only for a count cross-check / reconciliation warning |
| `src/guardrails.py:800-840` | `n_trades`, `total_pnl`, `slippages`, verdict | Recompute from `PromotionEvidence` (ledger) |
| `src/accounting.py:926-950` | `balances()`, `summary()` | Reuse; add read-only `trading_evidence()` |
| `src/accounting.py:954-1023` | `reconcile(broker_cash, positions)` | Use to detect reconciliation gaps; unreconciled activities block promotion |
| `config.py:126` / accounting path | `ACCOUNT_LEDGER_PATH` | Confirm/define default (`models/account_ledger.db`) and document it in `OPERATIONS.md` §4 |
| `README.md` promotion section | Describes CSV-based evidence | Describe ledger-based evidence |

### Contract

New read-only method in `src/accounting.py`:

```python
@dataclass(frozen=True)
class TradingEvidence:
    fill_count: int
    realized_pnl: Decimal
    pnl_source: str                      # "accounting_ledger"
    slippage_bps_p95: float | None
    unreconciled_count: int
    reconciliation_gaps: tuple[str, ...]
    window_start: datetime | None
    window_end: datetime | None

def trading_evidence(self, *, min_trades: int = 0) -> TradingEvidence: ...
```

`verify_promotion_evidence()` decision table:

| Condition | Result |
|---|---|
| Profile not evidence-gated | pass (unchanged) |
| Override flag set **and** breaker not quarantined | pass + loud banner (unchanged) |
| Override flag set **and** quarantine active | **fail** (`SPEC-W1-14`) |
| Ledger missing/unopenable/`SCHEMA_VERSION` mismatch | **fail** (`"accounting ledger unavailable"`) |
| `unreconciled_activities` non-empty | **fail** (`"unreconciled broker activities"`) |
| `fill_count < min_trades` | **fail** |
| `realized_pnl <= 0` | **fail** |
| `slippage_bps_p95 > max_slippage_bps_p95` | **fail** |
| All pass | pass, evidence string includes ledger path + fill count + PnL |

Invariants:

- `I1` No reference-price PnL is accepted as evidence; a fabricated `trades_log.csv` with positive
  `pnl` cannot pass a promotion check.
- `I2` The ledger is opened read-only (`AccountingLedger.open_readonly`), never mutated by a gate.
- `I3` Decimal arithmetic end-to-end; no float rounding before the `> 0` comparison.
- `I4` `slippage_bps_p95` is computed per fill from `(fill_price − reference_price)/reference_price`
  with the **reference recorded at order arrival**, and documented as such; if no reference exists
  for a fill, it is excluded and the count is reported (never assumed 0 bps).
- `I5` Every failure message names the exact missing/invalid artifact and the command to build it.

### Required tests

| Test | Asserts |
|---|---|
| `tests/test_promotion_evidence.py::test_positive_ledger_passes` | 50+ fills, positive realized PnL ⇒ pass |
| `…::test_negative_ledger_fails` | negative PnL ⇒ raise |
| `…::test_too_few_fills_fails` | 49 fills ⇒ raise |
| `…::test_missing_ledger_fails_closed` | no DB ⇒ raise (not CSV fallback) |
| `…::test_unreconciled_activity_fails` | ledger with unknown activity ⇒ raise |
| `…::test_fabricated_trades_log_cannot_pass` | trades_log with +$10k PnL + no ledger ⇒ raise |
| `…::test_slippage_p95_gate` | synthetic fills with known slippage ⇒ passes/fails at 25 bps |
| `…::test_ledger_opened_readonly` | gate cannot insert/update/delete |
| `…::test_promotion_uses_decimal_and_exact_threshold` | `0.00000001` positive passes; exactly `0` fails |

### Negative / adversarial

- Corrupt SQLite file ⇒ fail closed with a readable message.
- Ledger for the wrong account scope (`AccountScope(mode="live")` when running paper) ⇒ fail.
- Clock-traveled fills (`filled_at` in the future) ⇒ fail closed / reported as gap.
- Duplicate `activity_id` with different payload ⇒ existing `AccountingConflictError` propagates as
  a promotion failure.

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_promotion_evidence.py tests/test_accounting.py -q
grep -n "trading_evidence\|accounting_db_path" src/guardrails.py src/accounting.py
```

---

## SPEC-W1-12 — Commit the in-flight WIP batch cleanly (after 01–11)

**Covers:** FBOT-01 (WIP completion + discipline).
**Precondition:** `SPEC-W1-01` .. `SPEC-W1-11` all `PASS` and
`.venv/bin/python -m pytest -q` is **100 % green** (0 failed, 0 errors, 0 skipped as a substitute
for a real test).

### Steps (exact)

1. `git status --porcelain` — confirm the inventory matches `OPERATIONS.md` §5b.
2. Review every staged diff (`git diff` + `git diff --cached`); nothing unrelated, no secrets, no
   `models/` artifacts, no `trades_log.csv`/`fills_log.csv` data.
3. Update `CHANGELOG.md` → `[Unreleased]` with `Added`/`Changed`/`Fixed`/`Removed` lines for each
   F/D/P0 fix and the ops units.
4. Update `README.md` (modules, schemas, env vars, macro `available_at`, order-ACK vs fill truth,
   `_REQUIRED_LIVE_MODEL_ROLES`, risk-state schema, ops units) and `README_SIMPLE.md` (plain
   language: "the bot now refuses to start without a trained edge model", "a silent bot now alerts").
5. Update `OPERATIONS.md` §4 (state files) and §3 (services/timers), including the new watchdog and
   journald config.
6. Commit the WIP + Wave 1 core fixes **before** the ops unit changes, as two commits:
   - `fix(core): complete WIP — F1–F4, D1–D3, P0-A…D (FBOT-01)` — code + tests + docs.
   - `feat(ops): dead-man's-switch, OnFailure, persistent journald, breaker quarantine (FBOT-02)`.
   (If the reviewer requires one commit, use one commit with a body listing both groups; the
   requirement is that core fixes are separable in the history.)
7. `git status` clean afterwards; `git log --oneline -2` shows the commits.

### Invariants

- `I1` The commit contains **no** `.venv/`, `models/`, `data/`, `*.csv` runtime data, `*.db`,
  credentials or `/etc/financebot.env` content.
- `I2` Full suite green **at the commit**, not "green before the last doc edit".
- `I3` `CHANGELOG.md`, `README.md`, `README_SIMPLE.md` are in the same commit batch as the behavior.
- `I4` No force-push, no amend of existing commits, no rebase, no remote change. Push only when the
  operator's standing authorization is active and the README update is in the batch
  (`AGENTS.md` §Version Control).
- `I5` Commit message states what + why and references the spec IDs.

### Negative / adversarial

- A late failing test after staging ⇒ unstage/fix, never commit "known red".
- Untracked WIP file discovered during staging (e.g. `research_replay.py`) ⇒ decide explicitly:
  include (with tests) or leave out and list as a gap; never commit an unmentioned file.

### PASS evidence

```bash
.venv/bin/python -m pytest -q                       # all green
git status --porcelain                              # empty
git show --stat HEAD                                # intended paths only
git log -1 --pretty=%B | grep -E "FBOT-01|FBOT-02"
```

---

## SPEC-W1-13 — Zero-blind-spot operations: dead-man's-switch, `OnFailure=`, persistent journald

**Covers:** FBOT-02 (observability half).

### Defect being fixed

The 2026-10-14 → 2026-10-23 outage (9 days) happened because nothing watched the bot.
`deploy/financebot.service:28-56` has `Restart=on-failure` but no `OnFailure=`; logging is
`StandardOutput=journal` with no explicit `Storage=`/size cap (mid-October rotation destroyed
forensics); there is no independent monitor for a *hung but running* process.

### Files to add / change

| File | Purpose |
|---|---|
| `ops/watchdog.py` (new) | Pure health evaluation + CLI; no third-party deps |
| `deploy/financebot-watchdog.service` (new) | `Type=oneshot`, runs `watchdog.py --once` |
| `deploy/financebot-watchdog.timer` (new) | every 5 min, `Persistent=true` |
| `deploy/financebot-alert@.service` (new) | `OnFailure=` target; journals a structured alert and optionally POSTs to `FINANCEBOT_ALERT_WEBHOOK` |
| `deploy/journald-financebot.conf` (new) | `/etc/systemd/journald.conf.d/` drop-in |
| `deploy/financebot.service` (change) | add `OnFailure=financebot-alert@%n.service`; drop the misleading comment that treats restarts as harmless |
| `OPERATIONS.md` §3/§6 | install + drill procedure (simulated silence) |

### Contract

```python
# ops/watchdog.py
@dataclass(frozen=True)
class HealthSnapshot:
    now: datetime
    telemetry_last: datetime | None
    broker_truth_last: datetime | None
    market_data_last: datetime | None
    service_active: bool

@dataclass(frozen=True)
class HealthVerdict:
    healthy: bool
    reasons: tuple[str, ...]
    severity: Literal["ok", "warn", "critical"]

def evaluate_health(
    snap: HealthSnapshot,
    *,
    telemetry_max_age: timedelta = timedelta(minutes=30),
    broker_max_age: timedelta = timedelta(minutes=15),
    data_max_age: timedelta = timedelta(minutes=15),
    active_window: tuple[time, time] | None = None,
) -> HealthVerdict: ...
```

Rules:

- Only evaluate during an **active trading window** (default 24/7 for the dual engine; equities-only
  windows configurable). Outside the window ⇒ `healthy=True` with reason `outside_window`.
- `telemetry_last is None` or older than 30 min ⇒ **critical** (`missing_telemetry`).
- `broker_truth_last` older than 15 min ⇒ **critical** (`stale_broker_truth`).
- `market_data_last` older than 15 min ⇒ **warn** (critical if the bot is holding positions and the
  data is older than 60 min).
- `service_active is False` while the timer window is active ⇒ **critical**.
- Exit codes: `0` healthy, `1` warn, `2` critical. systemd `OnFailure=` fires on non-zero only when
  configured as `ExecStart=… || exit 1` — instead the watchdog unit uses `ExecStart` + the alert
  unit is triggered by `OnFailure=` on the **bot** unit, and the watchdog itself calls
  `systemctl start financebot-alert@watchdog.service` on critical (documented, idempotent).

`deploy/journald-financebot.conf`:

```ini
[Journal]
Storage=persistent
SystemMaxUse=2G
SystemMaxFileSize=200M
MaxRetentionSec=30day
Compress=yes
```

`deploy/financebot.service` additions:

```ini
OnFailure=financebot-alert@%n.service
```

Invariants:

- `I1` A simulated silent bot (`telemetry_last = now − 31 min`) yields `critical` and a non-zero
  exit within one timer tick.
- `I2` A healthy bot produces `ok` and no alert (no alert fatigue).
- `I3` Clock skew (`telemetry_last > now`) does not crash; treated as `warn` (`future_timestamp`).
- `I4` The monitor is independent of the bot process (systemd timer, separate unit) and cannot be
  starved by the bot's `MemoryMax`.
- `I5` `journald` persistence is explicitly configured and verified with
  `journalctl --disk-usage` + a reboot drill.
- `I6` Alerting works without any paid SaaS: journal entry always; webhook optional via env.

### Required tests

| Test | Asserts |
|---|---|
| `tests/test_watchdog.py::test_missing_telemetry_critical` | 31 min ⇒ critical, exit 2 |
| `…::test_fresh_telemetry_ok` | 2 min ⇒ ok, exit 0 |
| `…::test_outside_active_window_is_ok` | windowed equity mode ⇒ ok |
| `…::test_stale_broker_truth_critical` | 16 min ⇒ critical |
| `…::test_stale_market_data_warn_vs_critical_with_positions` | 16 min ⇒ warn; 61 min + positions ⇒ critical |
| `…::test_service_inactive_critical` | inactive + in-window ⇒ critical |
| `…::test_future_timestamp_warn` | `now + 1h` ⇒ warn |
| `…::test_unit_files_contain_required_directives` | parse `deploy/*.service` text: `OnFailure=`, `Restart=on-failure`, no `Restart=always` |
| `…::test_journald_dropin_has_persistent_storage_and_cap` | `Storage=persistent`, `SystemMaxUse` present |

### Negative / adversarial

- `journalctl` unavailable/permission denied ⇒ watchdog returns `critical` (`cannot_read_journal`),
  never `ok`.
- A flapping bot (5 restarts in 30 min) triggers the alert unit **and** `StartLimitBurst` burns.
- Alert webhook timeout ⇒ journal alert still written, exit code unchanged, no infinite retry.

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_watchdog.py -q
grep -n "OnFailure" deploy/financebot.service deploy/financebot-alert@.service
grep -n "Storage=persistent\|SystemMaxUse" deploy/journald-financebot.conf
# drill (documented, run on host with operator approval):
python ops/watchdog.py --once --simulate-silence 31m ; echo "exit=$?"   # expect 2
```

---

## SPEC-W1-14 — Durable circuit-breaker quarantine / step-down policy

**Covers:** FBOT-02 (resilience half).

### Defect being fixed

`src/execution.py:1770-1797` cancels orders, logs, and `sys.exit(1)` — with **no persisted trip
state**. `deploy/financebot.service:41-42` restarts on failure, and
`FINANCEBOT_ALLOW_UNEARNED_PROMOTION=true` in `/etc/financebot.env` re-arms `growth_live` on every
boot. On 2026-10-14 this produced 5 restarts × re-trip at −$1,502 vs a −$750 limit.

### Exact anchors

| File:line | Current behavior | Required change |
|---|---|---|
| `src/execution.py:1770-1797` | breaker check → `print` → `sys.exit(1)` | Before `sys.exit(1)`: persist `breaker` state (trip time, count, last PnL, step-down profile, quarantine_until) via `RiskStateMachine.record_breaker_trip()` with `fsync` + atomic replace |
| `src/execution.py:1799-1825` | `run()` boot paths | On boot, `RiskStateMachine` surfaces quarantine/step-down to `_gate_legacy_profile()` |
| `src/guardrails.py:271-300` | `_save()` writes `state/high_watermark_equity/last_change_ts` | Persist the `breaker` block; add `record_breaker_trip(now, pnl, limit)`, `breaker_status(now)` |
| `src/guardrails.py:589-629` (`resolve_risk_policy`) | Reads env only | Consult quarantine/step-down: if quarantined, `growth_live`/`small_live` requests are **downgraded to `soak`** and logged; never silently honored |
| `src/guardrails.py:711-745` (`verify_promotion_evidence`) | Override flag returns `pass` unconditionally | Override does **not** bypass an active quarantine (see `SPEC-W1-11` table) |
| `config.py` | — | Add `BREAKER_QUARANTINE_SECONDS = 24*3600`, `BREAKER_QUARANTINE_MULTIPLIER = 2.0`, `BREAKER_QUARANTINE_MAX_SECONDS = 7*24*3600`, `BREAKER_TRIP_RESET_PATH = "models/breaker_clear.json"` |
| `deploy/financebot.service:17-20,41-42` | Comment: "on-failure restarts are acceptable … pair with an alert" + `Restart=on-failure` | Replace: restart is acceptable **only** because quarantine prevents re-arming; link to `SPEC-W1-13` alerting |
| `OPERATIONS.md` §5b/§7 | No quarantine procedure | Add operator reset procedure + drill |

### Contract

Risk-state schema (additive, `schema_version: 2`):

```json
{
  "state": "KILL_PROCESS",
  "high_watermark_equity": 24750.0,
  "last_change_ts": "2026-10-26T13:00:00+00:00",
  "schema_version": 2,
  "breaker": {
    "tripped_at": "2026-10-26T13:00:00+00:00",
    "trip_count": 2,
    "last_pnl": -1502.0,
    "last_limit": -750.0,
    "quarantine_until": "2026-11-03T13:00:00+00:00",
    "step_down_profile": "soak",
    "last_trip_window_start": "2026-10-25T13:00:00+00:00"
  }
}
```

Trip policy:

```
on_trip:
  trip_count   = previous.trip_count + 1
  quarantine   = BREAKER_QUARANTINE_SECONDS * BREAKER_QUARANTINE_MULTIPLIER ** (trip_count - 1)
  quarantine   = min(quarantine, BREAKER_QUARANTINE_MAX_SECONDS)
  state        = KILL_PROCESS
  step_down    = "soak"
  persist_atomically_then_exit(1)

on_boot:
  if now < quarantine_until:
      requested profile in {growth_live, small_live} -> "soak" (logged, loud)
      ALLOW_UNEARNED_PROMOTION is ignored (still logged as ignored)
      state remains KILL_PROCESS until operator clears OR quarantine expires
  if trip_count >= 3 within 7 days:
      require models/breaker_clear.json with {"cleared_at": iso, "operator": str, "reason": str}
      otherwise refuse to start (SystemExit(1)) even for "soak"
  when quarantine expires: clear to FREEZE_NEW_ENTRIES (not NORMAL) and require the
      next promotion check to pass on fresh fill truth
```

Invariants:

- `I1` Breaker state is durable **before** the process exits; `kill -9` immediately after the trip
  still leaves the trip recorded (`fsync` + atomic rename).
- `I2` A restart loop cannot re-arm `growth_live`/`small_live` while quarantine is active, **even
  with `FINANCEBOT_ALLOW_UNEARNED_PROMOTION=true`**.
- `I3` Escalation: trip 1 → 24h, trip 2 → 48h, trip 3 → 96h (cap 7d); `trip_count` only resets via
  the operator clear file or a full `BREAKER_QUARANTINE_MAX_SECONDS` clean window.
- `I4` A quarantined start never returns `NORMAL`; after expiry it returns
  `FREEZE_NEW_ENTRIES`, requiring a separate promotion decision.
- `I5` The persisted trip includes the PnL and the limit that fired (forensics survive journald
  rotation).
- `I6` `record_breaker_trip` is idempotent within a single process lifetime (one trip per trip event),
  but two sequential trips must increment (`trip_count` 2, 3, …).

### Required tests

| Test | Asserts |
|---|---|
| `tests/test_breaker_quarantine.py::test_trip_persists_before_exit` | monkeypatch `sys.exit` to capture; assert file written + fsync called + `os.replace` used |
| `…::test_crash_loop_cannot_rearm_growth_live` | 5 iterations: trip → "restart" → `resolve_risk_policy()` with env `FINANCEBOT_RISK_PROFILE=growth_live` + override `true` ⇒ profile is `soak` every time, never `growth_live` |
| `…::test_quarantine_escalates_and_caps` | 1/2/3/9 trips ⇒ 24h/48h/96h/7d |
| `…::test_boot_during_quarantine_stays_kill_process` | state stays `KILL_PROCESS`, `kill_process=True` |
| `…::test_operator_clear_file_required_after_three_trips` | without `breaker_clear.json` ⇒ `SystemExit(1)`; with valid file ⇒ starts in `soak` |
| `…::test_quarantine_expiry_freezes_not_normal` | expiry ⇒ `FREEZE_NEW_ENTRIES` |
| `…::test_override_flag_does_not_bypass_quarantine` | promotion gate fails while quarantined |
| `…::test_trip_state_atomic_under_corruption` | truncated temp file does not clobber the last good state |

### Negative / adversarial

- `risk_state.json` corrupt **and** quarantine recorded elsewhere? The breaker block lives in the
  same file — corruption ⇒ `SPEC-W1-10` `KILL_PROCESS`; a separate `models/breaker_state.json` may
  be used as a secondary copy (if so, it must be written first and tested).
- Wall-clock rollback (NTP) ⇒ quarantine uses the later of persisted trip time and file mtime; never
  shortens below 24h.
- Operator clear file with a missing/invalid timestamp ⇒ rejected, starts refused.
- A manual `systemctl start` during quarantine ⇒ runs in `soak` (does not refuse to start unless
  trip_count >= 3 requires the clear file).

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_breaker_quarantine.py -q
sed -n '1770,1800p' src/execution.py
cat models/risk_state.json | head -40   # after a simulated trip in a temp dir
```

---

## 4. Wave 1 test matrix and commands

| Suite | Files | Command |
|---|---|---|
| Calendar/leakage (F1) | `tests/test_calendar_validation.py` | `.venv/bin/python -m pytest tests/test_calendar_validation.py -q` |
| Label alignment (F2) | `tests/test_data.py`, `tests/test_training_frame.py` | `.venv/bin/python -m pytest tests/test_data.py tests/test_training_frame.py -q` |
| Macro vintage (F3, P0-B) | `tests/test_macro_connectors.py`, `tests/test_macro_vintage.py` | `.venv/bin/python -m pytest tests/test_macro_connectors.py tests/test_macro_vintage.py -q` |
| Order ACK vs fill (F4) | `tests/test_execution_hybrid.py`, `tests/test_trade_log.py` | `.venv/bin/python -m pytest tests/test_execution_hybrid.py -q` |
| Validation gate (D1) | `tests/test_validation_gate.py`, `tests/test_train_dual.py` | `.venv/bin/python -m pytest tests/test_validation_gate.py tests/test_train_dual.py -q` |
| Model serde (D2) | `tests/test_model_io_estimator.py`, `tests/test_strategist_fail_closed.py` | `.venv/bin/python -m pytest tests/test_model_io_estimator.py tests/test_strategist_fail_closed.py -q` |
| Live contract (D3) | `tests/test_startup_contract.py`, `tests/test_tactical_contract.py` | `.venv/bin/python -m pytest tests/test_startup_contract.py tests/test_tactical_contract.py -q` |
| Intraday PIT + horizon (P0-A) | `tests/test_intraday_pit.py`, `tests/test_horizon_edge_gate.py` | `.venv/bin/python -m pytest tests/test_intraday_pit.py tests/test_horizon_edge_gate.py -q` |
| Risk fail-closed (P0-C) | `tests/test_risk_fail_closed.py`, `tests/test_rolling_pnl.py`, `tests/test_staleness.py` | `.venv/bin/python -m pytest tests/test_risk_fail_closed.py tests/test_rolling_pnl.py tests/test_staleness.py -q` |
| Promotion truth (P0-D) | `tests/test_promotion_evidence.py`, `tests/test_accounting.py` | `.venv/bin/python -m pytest tests/test_promotion_evidence.py tests/test_accounting.py -q` |
| Ops (FBOT-02) | `tests/test_watchdog.py`, `tests/test_breaker_quarantine.py` | `.venv/bin/python -m pytest tests/test_watchdog.py tests/test_breaker_quarantine.py -q` |
| Full gate | everything | `.venv/bin/python -m pytest -q` |

Additional required non-test evidence:

- `git diff` for `README.md`, `README_SIMPLE.md`, `CHANGELOG.md`, `OPERATIONS.md`.
- A simulated trip + restart loop transcript (commands + outputs) attached to the wave handoff.
- A watchdog silence drill transcript.

## 5. Reviewer audit protocol (end-of-wave gate)

The `reviewer` must produce one row per `SPEC-W1-01` .. `SPEC-W1-14`:

| SPEC | Verdict | Evidence (`file:line` / test id) | Gap + minimum fix |
|---|---|---|---|
| `SPEC-W1-01` | PASS/FAIL | `src/validation.py:189-215`, `tests/test_calendar_validation.py::…` | — |
| … | … | … | … |

Rules:

- `PASS` requires **the actual tree at the audited commit** (not the implementer's claim) plus a test
  that fails on the pre-fix behavior. "Code looks right" is `FAIL`.
- Any `FAIL`, stub, silent fallback, `TODO`, `pass  # later`, or unverified item ⇒ **no commit, no
  Wave 2**.
- Reviewer must separately confirm `Vision.md` alignment: no narrowed `FBOT-01`/`FBOT-02`, no claim
  of profitability/readiness beyond evidence, paper-only still enforced.
- The reviewer re-runs the full suite (read-only) and records the exact tail line.

## 6. Wave 1 exit criteria (definition of done)

1. `.venv/bin/python -m pytest -q` → `0 failed`, with the suite count ≥ 430 (baseline 400 +
   Wave 1 tests).
2. All 14 `SPEC-W1-*` items `PASS` in the reviewer's table.
3. WIP batch committed in a clean working tree, with `CHANGELOG.md` + both READMEs + `OPERATIONS.md`.
4. `git log` shows the core-fix commit and the ops commit; no force-push, no amended history.
5. Documented, reproducible drills: corrupt risk state ⇒ kill; crash loop ⇒ `soak`; silent bot ⇒
   alert; journald survives restart.
6. `OPERATIONS.md` records the new posture, the quarantine reset procedure and the residual gaps.

## 7. Explicit non-goals and remaining gaps after Wave 1

- **Not** retiring Active Pivot / crypto churn / duration exposure — Wave 2 (`FBOT-03`).
- **Not** switching backtests to `src/replay.py` — Wave 2 (`FBOT-07`).
- **No** `SGOV`, `src/intel/`, router, System 1, Polymarket or Hyperliquid code — Waves 2–6.
- **Not** proving profitability. Wave 1 proves the measurement/risk foundation is honest; net edge
  remains unproven until Wave 2's causal replay + ablation and Wave 6's forward paper evidence.
- Known limitation to carry forward: `verify_promotion_evidence` now uses ledger fill truth, but
  reference-price capture at order arrival must still be recorded for a meaningful slippage p95; if
  it is missing, the gate reports it as unverified rather than passing.

## 8. Change control

- Any change to a `SPEC-W1-*` contract requires: (a) a written rationale in this file, (b) a
  `Decisions.md` entry, (c) reviewer acknowledgment. Silently weakening a checklist item is a
  specification violation, not an implementation choice.
- If an anchor line has drifted (code moved), the spec must be re-anchored in the same change —
  a reviewer `FAIL` for a stale anchor is a real failure, not a technicality.
