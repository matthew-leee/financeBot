---
project: financebot
wave: 2
slug: stop-bleed-and-replay
title: "Wave 2 — Stop the Bleed, Macro Rate-Guard, SGOV Sweep & Causal Replay/Ablation"
requirements: [FBOT-03, FBOT-07, RD-02, RD-03]
status: detailed-spec
authored: 2026-10-26
baseline_commit: af8b537705d7b1fd7b0c7df46b09ea4f650ba895
depends_on: "WAVE-1-foundation-and-ops.md (all SPEC-W1-* PASS)"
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

# Wave 2 — Stop the Bleed, Macro Rate-Guard, SGOV Sweep & Causal Replay/Ablation

Final goal: production-ready **risk-adjusted, net-profitable autonomous multi-asset trading and
prediction-market platform**. Wave 2 removes the known negative-expectancy behaviors that produced
the historical losses, and makes **causal, cost-inclusive replay + paired ablation** the only accepted
evidence for every later strategy decision. Later waves (intel, router, System 1, venues) are
measured *through* this harness.

Wave 2 does **not** add `src/intel/`, LLM routing, System 1, Polymarket or Hyperliquid. Those are
Waves 3–6.

## 0. Entry gate

| # | Condition |
|---|---|
| E1 | `specs/WAVE-1-foundation-and-ops.md` `SPEC-W1-01..14` all `PASS`, Wave 1 committed |
| E2 | `.venv/bin/python -m pytest -q` green on the Wave 1 commit |
| E3 | `src/replay.py` and `research_replay.py` exist in version control (they were untracked WIP) and have their own tests |
| E4 | `src/accounting.py` is the PnL truth used by promotion (`SPEC-W1-11`); no Wave 2 metric may use reference-price PnL |

## 1. Coverage map

| Requirement | Wave 2 sub-scope | Items |
|---|---|---|
| **FBOT-03(a)** | Kill Active Pivot auto-buy of inverse ETFs on lukewarm sentiment; inverse hedges only as validated macro-breakdown overlays | `SPEC-W2-01` |
| **FBOT-03(b)** | Disable 1-hour Alpaca spot crypto market-order churn (30–50 bps round trip) | `SPEC-W2-02` |
| **FBOT-03(c)** | Macro yield-curve/rate-regime gate on `TLT`, `IEF`, `LQD`, `HYG` | `SPEC-W2-03` |
| **FBOT-03(d)** | All-in net-edge hurdle + passive/marketable limit orders | `SPEC-W2-04` |
| **FBOT-03(e)** | `SGOV` settled-cash sweep, buffers respected, carry reported separately | `SPEC-W2-05` |
| **FBOT-07** | Retire same-bar fills (`backtest.py:318-335`), causal `src/replay.py` only, complete cost model, 4-way ablation, deployment gate | `SPEC-W2-06` .. `SPEC-W2-09` |
| **RD-02** | Alpaca vs Hyperliquid vs Polymarket cost comparison at our order sizes | `SPEC-W2-10` |
| **RD-03** | KEEP vs DISCARD verdict forward-return spread + Gardener sizing analysis | `SPEC-W2-11` |
| discipline | docs, changelog, commit, reviewer gate | `SPEC-W2-12` |

## 2. Global invariants

1. **No strategy change ships without a paired replay delta** (same data, same period, only the
   variant changed) including costs.
2. **No fill may occur at the same bar/timestamp as its decision.** `fill_time > decision_time`
   strictly.
3. **Retired behaviors are deleted, not flag-disabled by default-off config that can be flipped
   back without evidence.** Any residual toggle is env-gated, loudly logged, and defaults to off.
4. **Carry ≠ alpha.** `SGOV` interest is reported in a separate ledger line and excluded from
   trading expectancy.
5. **Paper only.** No real-money venue code in this wave.
6. Every checklist item names a test that fails before the change.

---

## SPEC-W2-01 — Kill the Active Pivot (inverse-ETF auto-buy on weak sentiment)

**Covers:** FBOT-03(a).
**Defect:** `src/execution.py:161-168` — a BUY signal with daily sentiment `< SENTIMENT_MIN_SCORE`
(5.0) calls `_pivot_to_hedge()` (`src/execution.py:113-132`), which buys the most negatively
correlated inverse ETF from `config.INVERSE_SAFE_LIST` (`config.py:233`:
`SH, PSQ, BITI, SARK, SETH, RWM, DOG`). Inverse ETFs have daily-reset decay; buying them on
"lukewarm" sentiment is structurally negative after costs (Wave 2 replay must quantify it).

### Exact anchors

| File:line | Change |
|---|---|
| `src/execution.py:161-168` | Weak sentiment ⇒ **no trade** (`DECLINED_WEAK_SENTIMENT` telemetry), never a pivot |
| `src/execution.py:113-132` (`_pivot_to_hedge`) | Remove from the default path; keep only as an explicit macro-overlay helper (renamed `_apply_macro_hedge_overlay`) and unreachable without `MACRO_HEDGE_OVERLAY_ENABLED=true` |
| `src/execution.py:108-110` / `_record_order_ack` | Unchanged (ack contract from `SPEC-W1-04`) |
| `src/sentiment.py:71-90` (`is_trade_allowed`) | Keep as the sentiment gate; clarify it is a *veto*, not a pivot trigger |
| `src/sentiment.py:116-160` (`select_hedge_asset`) | Keep the correlation math for the overlay; not called on the sentiment path |
| `config.py:233` (`INVERSE_SAFE_LIST`) | Keep the list for the overlay; document it is not a default hedge menu |
| `config.py:236` (`HEDGE_CORR_LOOKBACK_DAYS`) | Keep |
| `tests/test_execution_hybrid.py:86-107` | Rewrite to assert **no order** on weak sentiment (replaces the pivot assertion) |
| `tests/test_execution_hybrid.py:120-137` (`test_explicit_weak_sentiment_still_pivots`) | Rename/rewrite: explicit weak sentiment ⇒ no order |
| `README.md` Active Pivot section + `README_SIMPLE.md` | Describe the new veto semantics |

### Contract

```
on BUY signal:
  if sentiment score is None      -> neutral-pass (unchanged, config.SENTIMENT_MISSING_IS_PASS)
  elif score >= SENTIMENT_MIN_SCORE -> buy target
  else                            -> DECLINE (no order, no hedge, no PnL row)

macro overlay (only when MACRO_HEDGE_OVERLAY_ENABLED=true):
  requires a fresh macro-breakdown state from SPEC-W2-03 (duration/credit stress + risk-off),
  a correlation <= HEDGE_MAX_CORR, and a net-edge pass from SPEC-W2-04.
```

Invariants:

- `I1` Sentiment `< 5.0` produces zero broker orders and zero trade rows.
- `I2` The neutral-pass behavior for a missing score is unchanged (no regression of the WIP fix).
- `I3` No code path can reach `select_hedge_asset()` unless the overlay flag is explicitly true and
  the macro state is `RISK_OFF_CONFIRMED`.
- `I4` Overlay hedges pass the same all-in net-edge hurdle and hard position cap as any long.
- `I5` Telemetry emits a machine-readable decline reason (`declined_weak_sentiment`) per symbol.

### Required tests

| Test | Asserts |
|---|---|
| `test_explicit_weak_sentiment_places_no_order` | weak score 4.0 ⇒ `len(broker.orders) == 0`, ack file empty/absent |
| `test_explicit_weak_sentiment_never_buys_inverse_etf` | `PSQ/SH/DOG` never ordered |
| `test_missing_sentiment_still_neutral_pass` | existing behavior preserved |
| `test_macro_overlay_requires_explicit_flag` | flag off ⇒ `RISK_OFF` macro still no hedge |
| `test_macro_overlay_requires_risk_off_and_edge` | flag on + weak macro ⇒ no hedge; flag on + confirmed + edge ⇒ hedge allowed |
| `test_pivot_helper_not_imported_on_default_path` | AST/grep check that `_pivot_to_hedge` is not referenced by `process_symbol` |

### Negative / adversarial

- Empty sentiment report for one symbol in a mixed report ⇒ only that symbol is neutral-passed.
- `SENTIMENT_MIN_SCORE` misconfigured (0, negative, NaN) ⇒ startup/config validation rejects (no
  accidental pivot re-enable).
- Inverse ETF data missing ⇒ decline, never blind-buy.

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_execution_hybrid.py -q
grep -n "_pivot_to_hedge" src/execution.py    # only definition + overlay guard
grep -n "declined_weak_sentiment" src/execution.py
```

---

## SPEC-W2-02 — Disable 1-hour Alpaca spot crypto market-order churn

**Covers:** FBOT-03(b), feeds `RD-02`.
**Defect:** the legacy loop evaluates `BTC/USD` and `ETH/USD` on 1-hour bars
(`config.BAR_TIMEFRAME = "1Hour"`, `config.py:270`; `config.CRYPTO_SYMBOLS` `config.py:77`) and
submits **market** orders at ~30–50 bps round-trip, far above any 1-hour edge on this model family.

### Exact anchors

| File:line | Change |
|---|---|
| `config.py:76-77` | Keep symbol lists; add `CRYPTO_SPOT_EXECUTION_ENABLED: bool = False` (env `FINANCEBOT_CRYPTO_SPOT_ENABLED`, default **false**) |
| `config.py:270` (`BAR_TIMEFRAME`) | Document that legacy 1h crypto loop is retired; keep constant for legacy tests only |
| `src/execution.py` universe/process loop (`build_processing_universe` / `run`) | Exclude `CRYPTO_SYMBOLS` from the legacy order path when the flag is false; log once at startup |
| `src/broker.py:359-391` (`submit_market_order`) | Unchanged, but assert-not-reached-in-tests for crypto market orders while disabled |
| `src/tactical_executor.py` | Dual engine may still *price* crypto but entries must pass `SPEC-W2-04`; no 1h churn path |
| `README.md` crypto section + `README_SIMPLE.md` | State that spot crypto market-order churn is disabled pending the Hyperliquid track (`FBOT-09`) |
| `OPERATIONS.md` §5 posture | Record the flag and the reason |

### Contract

```
crypto_spot_execution_enabled = bool(env FINANCEBOT_CRYPTO_SPOT_ENABLED, default False)

legacy loop:
  universe = equities if not crypto_spot_execution_enabled else old behavior (logged CRYPTO-LEGACY)
dual engine:
  crypto prices/features are still ingested (they are macro risk signals),
  but an entry order requires all-in net edge (SPEC-W2-04) AND order_style == "limit".
```

Invariants:

- `I1` With the flag false, no order for a symbol containing `/` is submitted by the legacy loop.
- `I2` Startup logs `[config] crypto spot execution DISABLED (FBOT-03b)` exactly once.
- `I3` The dual engine's crypto **data** ingestion is unaffected (features remain available).
- `I4` A test proves that re-enabling the flag is the only way to restore the old path and that it
  logs a loud warning.
- `I5` No silent fallback: an unknown env value (e.g. `"yes"`) is rejected at config parse, not
  truthy-coerced.

### Required tests

| Test | Asserts |
|---|---|
| `test_legacy_loop_skips_crypto_when_disabled` | 0 crypto market orders; equities unaffected |
| `test_crypto_flag_defaults_false` | `config.CRYPTO_SPOT_EXECUTION_ENABLED is False` |
| `test_crypto_flag_invalid_value_raises` | `FINANCEBOT_CRYPTO_SPOT_ENABLED=yes` ⇒ `ValueError` at startup |
| `test_dual_engine_still_ingests_crypto_features` | intraday/daily crypto records present |
| `test_enabling_flag_logs_loud_warning` | caplog/`capsys` contains the legacy-risk banner |

### Negative / adversarial

- Symbol casing (`btc/usd`) and alias (`BTCUSD`) must not bypass the guard — normalize the same way
  the broker/portfolio manager does (single helper, tested).
- A crypto symbol accidentally added to `EQUITY_SYMBOLS` ⇒ test asserts the guard is symbol-based
  (contains `/` or is in `CRYPTO_SYMBOLS`), not list-membership only.

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_crypto_guard.py -q
grep -n "CRYPTO_SPOT_EXECUTION_ENABLED" config.py src/execution.py
```

---

## SPEC-W2-03 — Macro rate-guard on duration/credit ETFs (`TLT`, `IEF`, `LQD`, `HYG`)

**Covers:** FBOT-03(c).
**Evidence basis:** the user audit attributes **−$361.85 (~95 % of historical losses)** to bond ETFs
(recorded as a user-reported figure in `Vision.md`; to be independently re-derived by
`SPEC-W2-11`'s replay). Regardless of the exact figure, unconditional duration exposure without a
rate-regime gate is unproven edge.

### Exact anchors

| File:line | Change |
|---|---|
| `src/strategist.py` (allocation build) | Insert `apply_rate_guard(rows, macro_state, now)` before returns; blocked symbols get `target_weight = 0`, `expected_return = None`, reason `rate_guard:<state>` |
| `src/strategist.py:84-98` (`TargetAllocation`) | Add `guard_reason: str \| None = None` (additive) |
| `src/macro.py` FRED series (`config.FRED_SERIES`) | Ensure `DGS10`, `DGS2`, `DFII10`, `BAMLH0A0HYM2` are ingested with vintage-safe records (`SPEC-W1-09`) |
| `config.py` | Add `RATE_GUARD_SYMBOLS = ("TLT", "IEF", "LQD", "HYG")`, threshold constants below, `RATE_GUARD_ENABLED = True` |
| `src/tactical_executor.py:490-510` | No change to the hurdle; the guard zeroes targets upstream **and** an entry-time re-check blocks a stale allocation |
| `README.md` | Document the gate, thresholds and evidence source |

### Contract — new `src/rate_guard.py`

```python
class RateRegime(str, Enum):
    NEUTRAL = "neutral"
    RISING_REAL_YIELD = "rising_real_yield"
    BEAR_STEEPENER = "bear_steepener"
    CREDIT_STRESS = "credit_stress"
    BULL_FLATTENER = "bull_flattener"

@dataclass(frozen=True)
class RateGuardState:
    regime: RateRegime
    dgs10: float | None
    dgs2: float | None
    dfii10: float | None
    hy_oas_bps: float | None
    slope_2s10s_bps: float | None
    real_yield_change_20d_bps: float | None
    as_of: datetime
    stale: bool
    reasons: tuple[str, ...]

def evaluate_rate_guard(store, *, as_of: datetime, now: datetime) -> RateGuardState: ...
def apply_rate_guard(rows, state: RateGuardState, *, symbols=config.RATE_GUARD_SYMBOLS): ...
```

Formulas (all from PIT records with `available_at <= as_of`):

```
slope_2s10s_bps        = (DGS10 - DGS2) * 100
real_yield_change_bps  = (DFII10(t) - DFII10(t - 20 trading days)) * 100
hy_oas_change_bps      = BAMLH0A0HYM2(t) - BAMLH0A0HYM2(t - 20 trading days)   (already % -> *100)
stale                  = (now - as_of) > MAX_DATA_STALENESS_SECONDS
                        or any required series missing / older than RATE_GUARD_MAX_SERIES_AGE_HOURS (72h)

regime (first match wins):
  CREDIT_STRESS        if hy_oas_change_bps >= +50  or hy_oas_bps >= 600
  RISING_REAL_YIELD    if real_yield_change_bps >= +25
  BEAR_STEEPENER       if slope_2s10s_bps >= +25 and real_yield_change_bps >= +10
  BULL_FLATTENER       if slope_2s10s_bps <= -25 and real_yield_change_bps <= -10
  NEUTRAL              otherwise

blocked symbols:
  TLT, IEF  -> blocked when regime in {RISING_REAL_YIELD, BEAR_STEEPENER, CREDIT_STRESS}
  LQD       -> blocked when regime in {CREDIT_STRESS, RISING_REAL_YIELD}
  HYG       -> blocked when regime in {CREDIT_STRESS}
  any       -> blocked when state.stale (fail closed)
```

Invariants:

- `I1` A blocked symbol never receives a positive target weight from the strategist, and any
  in-flight entry for it is refused by the executor.
- `I2` Stale/missing macro data ⇒ **all** `RATE_GUARD_SYMBOLS` blocked (fail closed), with
  `guard_reason="rate_guard:stale"`.
- `I3` The gate is monotone in risk: adding stress can only block more, never un-block.
- `I4` Decisions are PIT: the state at `as_of` uses only records with `available_at <= as_of`
  (test with a revision published later).
- `I5` Thresholds live in config and are recorded in the replay report so an ablation can vary them
  explicitly.

### Required tests

| Test | Asserts |
|---|---|
| `tests/test_rate_guard.py::test_rising_real_yield_blocks_duration` | +30 bps real-yield rise ⇒ TLT/IEF blocked, weights 0 |
| `…::test_credit_stress_blocks_credit_and_duration` | HY OAS +60 bps ⇒ TLT/IEF/LQD/HYG blocked |
| `…::test_neutral_allows_duration` | flat regime ⇒ unchanged allocation |
| `…::test_stale_macro_blocks_all` | stale/missing ⇒ all blocked |
| `…::test_pit_no_lookahead` | later revision not used |
| `…::test_executor_refuses_entry_on_stale_allocation_guard` | stale allocation + guard reason ⇒ no order |
| `…::test_threshold_boundary_is_inclusive` | exactly +25 bps ⇒ blocked (documented boundary) |
| `…::test_guard_reason_persisted_in_allocation_matrix` | JSON round-trip |

### Negative / adversarial

- `DGS2 > DGS10` (inverted curve) is not automatically a block; only the defined regimes are.
- Single missing series (`DFII10`) ⇒ stale/blocked, not "neutral".
- Division/units: OAS is in percent in FRED; test pins `*100` conversion exactly once.

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_rate_guard.py -q
.venv/bin/python -m pytest tests/test_strategist.py -q
```

---

## SPEC-W2-04 — All-in net-edge hurdle and passive/marketable limit orders

**Covers:** FBOT-03(d).
**Defect:** `src/tactical_executor.py:490-510` compares `expected_return*1e4` to
`max(MIN_TRADE_EDGE_BPS, ESTIMATED_ROUND_TRIP_COST_BPS)` where the cost is a static 20 bps estimate
and the order style defaults to `market` (`src/tactical_executor.py:150-180`,
`src/broker.py:393-450`).

### Exact anchors

| File:line | Change |
|---|---|
| `src/tactical_executor.py:490-510` | Replace with `evaluate_net_edge(...)`; requires per-symbol cost model + horizon (`SPEC-W1-08`) |
| `src/tactical_executor.py:150-180` (`convert_weight_delta_to_order_intent`) | Set `order_style="limit"` with a computed `limit_price`; market only for exits/liquidation |
| `src/broker.py:393-450` | Limit path exists; add `post_only`/TIF mapping where supported and assert `limit_price` present |
| `config.py:380-385` | Keep `MIN_TRADE_EDGE_BPS`, `ESTIMATED_ROUND_TRIP_COST_BPS`; add `TRADE_SAFETY_MARGIN_BPS = 5.0`, `PASSIVE_OFFSET_BPS = 2.0`, `MARKETABLE_MAX_SPREAD_BPS = 10.0`, `MAX_PARTICIPATION_PCT = 0.02` |
| `src/replay.py:73-122` (`CostModel`) | Extend with `spread_bps`, `commission_bps`, `slippage_bps`, `venue_fee_bps`, `ai_cost_per_decision_usd` |
| `src/portfolio_manager.py` | Record `decision_time`, `reference_price`, `fill_time`, `fill_price` on every fill (needed for slippage truth in `SPEC-W1-11`) |

### Contract — new `src/edge.py`

```python
@dataclass(frozen=True)
class EdgeBreakdown:
    expected_return_bps: float
    horizon_days: int
    half_spread_bps: float
    commission_bps_round_trip: float
    slippage_bps_round_trip: float
    safety_margin_bps: float
    all_in_cost_bps: float
    net_edge_bps: float
    allowed: bool
    limit_price_buy: float | None
    limit_price_sell: float | None
    order_style: Literal["limit", "market"]
    reasons: tuple[str, ...]

def evaluate_net_edge(
    *,
    expected_return: float | None,
    horizon_days: int | None,
    reference_price: float,
    bid: float | None,
    ask: float | None,
    atr_bps: float | None,
    urgency: float,
    symbol: str,
    costs: SymbolCostModel,
) -> EdgeBreakdown: ...
```

Formulas (units: bps of notional, all rounded to 1e-6):

```
half_spread_bps        = (ask - bid) / mid * 1e4 / 2        (fail closed if quote missing/stale)
commission_rt_bps      = 2 * commission_bps(symbol)         (Alpaca 0 for equities; crypto per venue)
slippage_rt_bps        = 2 * max(SLIPPAGE_BPS.min, k_atr * atr_bps)   (k_atr default 0.10)
all_in_cost_bps        = 2*half_spread_bps + commission_rt_bps + slippage_rt_bps
                         + TRADE_SAFETY_MARGIN_BPS
expected_return_bps    = expected_return * 1e4               (return over horizon_days)
min_edge_bps           = MIN_TRADE_EDGE_BPS * horizon_days
net_edge_bps           = expected_return_bps - all_in_cost_bps

allowed  iff horizon_days >= 1
         and expected_return is finite
         and net_edge_bps >= 0
         and expected_return_bps >= min_edge_bps
         and spread_bps <= MAX_SPREAD_BPS
         and quote is fresh (<= MAX_DATA_STALENESS_SECONDS)

limit prices (buy):
  passive   = mid * (1 - PASSIVE_OFFSET_BPS/1e4)      (post-only where venue supports it)
  marketable= min(ask, mid * (1 + PASSIVE_OFFSET_BPS/1e4))
  choose passive when urgency < URGENCY_MARKETABLE_THRESHOLD else marketable;
  order_style = "limit" for entries; "market" only for forced exits/liq.
  quantity capped by MAX_POSITION_SIZE and MAX_PARTICIPATION_PCT * bar volume (when volume known)
```

Invariants:

- `I1` No entry passes without `net_edge_bps >= 0` **and** `expected_return_bps >= MIN_TRADE_EDGE_BPS
  * horizon_days` (the `SPEC-W1-08` invariant is preserved, now with real per-symbol costs).
- `I2` Every entry intent carries a finite `limit_price` and `order_style="limit"`.
- `I3` A missing/stale quote cannot be "free" — it fails closed (`reasons` names it).
- `I4` Exits/risk reductions may be market and are never blocked by the hurdle.
- `I5` `EdgeBreakdown` is logged per decision so later analysis can recompute the hurdle exactly.
- `I6` The replay cost model and the live hurdle share the same formulas (one implementation,
  imported by both) — a test asserts equality on a table of cases.

### Required tests

| Test | Asserts |
|---|---|
| `tests/test_edge.py::test_zero_net_edge_is_rejected` | `net_edge_bps == 0` ⇒ blocked (strictly positive required for entry? document: blocked) |
| `…::test_positive_net_edge_passes` | pass with all components reported |
| `…::test_missing_quote_fails_closed` | no bid/ask ⇒ blocked, reason `missing_quote` |
| `…::test_spread_above_max_spread_blocked` | 30 bps spread ⇒ blocked |
| `…::test_multi_day_min_edge_scaling` | horizon 4, 30 bps ⇒ blocked (needs 40) |
| `…::test_limit_price_is_inside_spread` | passive/marketable bounds |
| `…::test_entry_style_always_limit` | intent.order_style == "limit" |
| `…::test_exit_is_market_and_ungated` | exit allowed with no edge |
| `…::test_live_and_replay_cost_formulas_agree` | table-driven equality |
| `…::test_participation_cap` | qty ≤ 2% of bar volume |

### Negative / adversarial

- `ask < bid` (crossed/stale book) ⇒ blocked.
- `atr_bps = 0` ⇒ slippage floor applied (`SLIPPAGE_BPS.min`), never zero-cost.
- Negative or zero price ⇒ blocked.
- Fee schedule changes (venue) ⇒ single source of truth in config; test asserts no hardcoded 30/50 bps
  remains outside config.

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_edge.py -q
grep -n "evaluate_net_edge\|order_style" src/tactical_executor.py
```

---

## SPEC-W2-05 — `SGOV` settled-cash sweep (carry ≠ alpha)

**Covers:** FBOT-03(e), supports `RD-02`.

### Contract — new `src/treasury_sweep.py`

```python
@dataclass(frozen=True)
class SweepPlan:
    action: Literal["buy", "sell", "hold"]
    symbol: str = "SGOV"
    notional: float = 0.0
    quantity: int = 0
    settled_cash: float = 0.0
    operating_buffer: float = 0.0
    order_reserve: float = 0.0
    reasons: tuple[str, ...] = ()
    as_of: datetime | None = None

def plan_sweep(
    *,
    settled_cash: float,
    open_order_notional: float,
    pending_fee_reserve: float,
    sgov_position_value: float,
    equity: float,
    market_open: bool,
    now: datetime,
    config=...,
) -> SweepPlan: ...
```

Formulas:

```
operating_buffer   = max(SWEEP_MIN_CASH_BUFFER_ABS, equity * SWEEP_MIN_CASH_BUFFER_PCT)
investable_cash    = settled_cash - operating_buffer - open_order_notional - pending_fee_reserve
buy_notional       = floor_to_whole_shares(min(investable_cash, equity * SWEEP_MAX_ALLOCATION_PCT), sgov_price)
sell_notional      = min(sgov_position_value, max(0, -investable_cash))     # only when cash is short
action             = buy if buy_notional >= SWEEP_MIN_NOTIONAL and market_open
                   = sell if sell_notional >= SWEEP_MIN_NOTIONAL and market_open
                   = hold otherwise
```

Constraints:

- Only **settled** cash (T+1 equity settlement; use broker `cash` plus unsettled-activity exclusion
  from `src/accounting.py`), never margin buying power.
- Equity market hours only (`XNYS` calendar; `zoneinfo`), no crypto-side sweep.
- Whole shares of `SGOV`; no fractional.
- Never sells `SGOV` below `SWEEP_MIN_NOTIONAL` (fee/churn avoidance).
- `sgov_position_value <= equity * SWEEP_MAX_ALLOCATION_PCT` (hard cap).
- Never places the sweep before/together with a risk-increasing trade in the same pass that would
  need the cash (sweep runs **after** the entry pass; a pending order reserve covers open orders).

Accounting:

```
carry_ledger rows: {date, symbol, qty, price, dividends, realized_carry, source:"sgov_sweep"}
carry_pnl = dividends + realized_sgov_pnl            # reported separately
trading_pnl = total_pnl - carry_pnl                  # alpha only
```

Invariants:

- `I1` `settled_cash - operating_buffer - open_order_notional - pending_fee_reserve` is never
  exceeded by a buy.
- `I2` Unsettled proceeds are not sweepable; a test injects unsettled activities and proves the buy
  is smaller/none.
- `I3` Carry is reported on its own line and never included in trading expectancy or promotion
  evidence.
- `I4` Sweep is idempotent per pass: two consecutive plans with unchanged inputs produce no second
  buy (position cap + cash buffer).
- `I5` A missing/unknown `sgov_price` ⇒ `hold` with reason, not a market order.
- `I6` Any sweep order is a `limit` order at/near the current quote with the `SPEC-W2-04` cost model;
  no market orders for treasury rotation.

### Required tests

| Test | Asserts |
|---|---|
| `tests/test_treasury_sweep.py::test_sweeps_only_cash_above_buffer` | exact notional |
| `…::test_respects_open_order_reserve` | reserve subtracted |
| `…::test_unsettled_cash_not_swept` | accounting-injected unsettled proceeds excluded |
| `…::test_no_sweep_outside_market_hours` | `hold` |
| `…::test_no_fractional_shares` | `quantity == int(quantity)`, whole shares |
| `…::test_cap_and_min_notional` | caps + min respected |
| `…::test_sell_only_when_cash_short` | sell path |
| `…::test_carry_reported_separately` | `trading_pnl == total - carry` |
| `…::test_idempotent_no_double_buy` | second plan = hold |
| `…::test_missing_price_holds` | hold |

### Negative / adversarial

- Broker reports negative cash (margin) ⇒ no sweep, reason `negative_cash`.
- `SGOV` halted/no quote ⇒ hold, never a stale-price limit.
- Dividend/split adjustments must not produce fake carry PnL (cash-flow reconciliation test).
- Timezone/DST around market close: use the exchange calendar, not naive 16:00 local time.

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_treasury_sweep.py -q
grep -n "carry_pnl\|settled_cash" src/treasury_sweep.py src/accounting.py
```

---

## SPEC-W2-06 — Retire same-bar fills; `src/replay.py` is the only accepted evidence path

**Covers:** FBOT-07 (core).
**Defect:** `backtest.py:318-335` calls `process_symbol(now=bar_time)` and fills at
`bar_prices[symbol]` (the **same** bar's close, `backtest.py:331-335`). This overstates edge: the
decision uses information from the bar that the fill is priced on.

### Exact anchors

| File:line | Change |
|---|---|
| `backtest.py:318-335` | Remove the same-bar fill loop; either delete the legacy path or make it delegation-only: build a target schedule and call `replay_portfolio()` |
| `backtest.py:275-300` (`run_dual_backtest` docstring/contract) | Document the causal contract; keep signature but return `ReplayResult`-derived frames |
| `src/replay.py:486-884` (`replay_portfolio`) | Already causal ("executable only at an open strictly after `t`", `src/replay.py:498-506`); make it the single implementation |
| `src/replay.py:73-122` (`CostModel`) | Extend for spread/commission/slippage/venue/AI (see `SPEC-W2-07`) |
| `research_replay.py` | Use the same `replay_portfolio` path; no parallel fill logic |
| `tests/test_replay.py` | Already asserts next-bar; add the explicit same-bar rejection test |
| `README.md` backtest section | State that `backtest.py` legacy same-bar results are **invalid evidence** and replay is authoritative |

### Contract

```
decision at t  ->  executable only at the first bar with timestamp > t
fill price     = open(t_next) adjusted by half-spread + slippage (CostModel)
                never close(t), never any price stamped at t
pending orders -> retry at next open; no same-bar catch-up
marks          -> last close at/before now; stale marks named in the equity curve
```

Invariants:

- `I1` For every fill: `fill_time > decision_time` (strict), asserted in code and tests.
- `I2` No code path in `backtest.py`/`research_replay.py` can produce a fill from the same bar.
- `I3` Replay is deterministic: same inputs ⇒ identical equity curve (seeded, no wall clock).
- `I4` Costs are never zero by default: `CostModel()` has explicit non-zero defaults for equities
  (commission 0 is allowed only if declared) and every report records the exact cost inputs.
- `I5` The legacy `BacktestResult` API remains importable for old tests without reintroducing
  same-bar fills (documented compatibility shim).

### Required tests

| Test | Asserts |
|---|---|
| `tests/test_replay.py::test_fill_is_strictly_after_decision` | property-based over random schedules |
| `…::test_same_bar_fill_is_rejected` | a deliberately same-bar schedule raises/fills later |
| `…::test_pending_order_retries_next_open` | gap handling |
| `…::test_deterministic_replay` | two runs byte-identical metrics |
| `…::test_legacy_backtest_delegates_to_replay` | monkeypatched `replay_portfolio` called once; no local fill loop |
| `…::test_zero_cost_model_requires_explicit_opt_in` | `CostModel(commission_bps=0, slippage_bps=0)` only via explicit test helper, not default in research scripts |

### Negative / adversarial

- Sparse panels (a symbol missing the next open) ⇒ pending, then next available open, never previous
  close.
- Corporate-action-like price jumps ⇒ no fill through a missing bar.
- Timezone-naive bar index ⇒ normalized once; mixed tz ⇒ error.

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_replay.py -q
grep -n "simulate_fill\|bar_price" backtest.py        # no same-bar fill remains
```

---

## SPEC-W2-07 — Complete cost model: spread, slippage, commission, venue fees, AI spend

**Covers:** FBOT-07 (cost honesty).

### Exact anchors

| File:line | Change |
|---|---|
| `src/replay.py:73-122` | Add `spread_bps`, `venue_fee_bps`, `ai_cost_per_decision_usd`, `borrow_bps_per_day`; keep `round_trip_bps` formula additive and documented |
| `src/replay.py:119-122` (`cost()`) | Deprecate ambiguous helper; replace with `total_cost_bps(symbol, notional) -> float` |
| `backtest.py:343-360` (`_ZeroSlippageModel`) | Remove from research paths; keep only for legacy unit tests with an explicit name |
| `research_replay.py` | Accept `--cost-model` JSON; refuse to run with all-zero costs unless `--allow-zero-costs` (labelled invalid evidence) |
| `config.py` | Single source of venue/AI cost constants; no numbers duplicated in scripts |
| Reports (`artifacts/ablation/*.json`) | Record every cost input + the AI spend per decision |

### Contract

```
total_cost_bps(notional) =
    spread_bps * notional/1e4
  + commission_bps(symbol) * notional/1e4
  + slippage_bps(symbol, notional) * notional/1e4
  + venue_fee_bps * notional/1e4
  + ai_cost_per_decision_usd / notional * 1e4
```

Invariants:

- `I1` No research/ablation run can silently use zero costs (explicit opt-in that marks the report
  `evidence_valid=false`).
- `I2` AI spend is charged per decision (not per fill) and is included in net expectancy.
- `I3` The same cost model instance is used for all four ablation variants (no per-variant tuning of
  costs to make a favorite win).
- `I4` Units test: a $10 order with 30 bps all-in costs pays exactly $0.03 (± 1e-9).

### Required tests

| Test | Asserts |
|---|---|
| `tests/test_cost_model.py::test_additive_total_cost` | formula exactness |
| `…::test_ai_cost_per_decision_amortized` | small notional ⇒ AI dominates cost, reported |
| `…::test_zero_cost_requires_opt_in` | research CLI refuses |
| `…::test_symbol_specific_commission` | crypto vs equity |
| `…::test_report_records_cost_inputs` | JSON round-trip |

### Negative / adversarial

- Negative/NaN cost inputs rejected.
- Notional 0 ⇒ division explained (cost = AI fixed cost only, flagged).
- Currency mismatch (USD-only documented).

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_cost_model.py -q
```

---

## SPEC-W2-08 — Four-way paired ablation harness and report

**Covers:** FBOT-07 (ablation gate).

### Contract — new `research_ablation.py` + `src/ablation.py`

Variants (identical data window, symbols, costs, seeds):

| ID | Variant | Settings |
|---|---|---|
| V0 | Baseline Legacy | today's legacy loop semantics (Active Pivot on, crypto spot churn on, no rate guard, market orders) |
| V1 | Legacy minus bleed | Active Pivot off, crypto spot off, rate guard on (end-state of `SPEC-W2-01..05`) |
| V2 | Dual-Horizon Quant | V1 + strategist/tactical dual engine, net-edge hurdle, limit orders, SGOV sweep |
| V3 | Dual-Horizon + Intel + System 1 + SGOV | V2 + Wave 3–5 signal stack (this variant stays `unavailable` until Waves 3–5 exist; the Wave 2 report must say so explicitly) |

Metrics per variant (all net of `SPEC-W2-07` costs):

```
net_expectancy_per_trade = mean(net_pnl_per_trade)                  (USD)
net_expectancy_bps       = mean(net_pnl / entry_notional) * 1e4
hit_rate, profit_factor, turnover (sum |Δweight|), time_in_market
max_drawdown, net_sharpe (non-overlapping windows), CAGR (when horizon allows)
bootstrap 95% CI (block bootstrap, 10_000 resamples, block = 5 days) for net_expectancy_bps
ai_spend_usd, cost_per_fill, carry_pnl (excluded from alpha)
```

Report requirements:

- JSON + Markdown under `artifacts/ablation/<YYYYMMDD-HHMMSS>/report.{json,md}` (gitignored) with
  the git commit, data window, symbol set, cost inputs, seed, and `evidence_valid`.
- Paired comparison: V1 vs V0, V2 vs V1, V3 vs V2 with the **same** resampled dates; report the
  paired delta and CI (not two independent CIs).
- Explicit "what remains unproven" section (V3 unavailable, forward paper absent).

Invariants:

- `I1` Same data window for all variants; a variant with a different window is a report error.
- `I2` Costs and AI spend identical across variants except where a variant genuinely adds AI calls
  (then the delta is reported).
- `I3` V3 cannot be fabricated: if Wave 3–5 artifacts are missing, the report marks V3 `unavailable`
  and the deploy gate remains closed for V3.
- `I4` The report states the number of trades per variant and refuses to claim significance below
  `MIN_TRADES_FOR_CLAIM` (e.g. 100).
- `I5` No report writes outside `artifacts/ablation/` and it is gitignored.

### Required tests

| Test | Asserts |
|---|---|
| `tests/test_ablation.py::test_four_variants_have_identical_windows` | window equality check |
| `…::test_paired_bootstrap_matches_known_delta` | synthetic fixture with analytic delta |
| `…::test_v3_unavailable_without_wave3_artifacts` | `unavailable`, gate closed |
| `…::test_min_trades_blocks_significance_claim` | 30 trades ⇒ `insufficient_evidence` |
| `…::test_report_records_costs_and_commit` | JSON required keys |
| `…::test_no_ai_cost_double_count` | AI charged per decision once |

### Negative / adversarial

- Survivorship: delisted/missing symbols must be reported, not silently dropped.
- Overlapping labels: metrics use non-overlapping windows (`src/replay.py` marks) — test with a
  5-day label sampled daily.
- Bootstrap with a tiny sample ⇒ refuse (`insufficient_evidence`).

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_ablation.py -q
.venv/bin/python research_ablation.py --variants V0,V1,V2 --window 2024-01-01:2025-12-31   # offline fixture data
ls artifacts/ablation/*/report.md
```

---

## SPEC-W2-09 — Deployment gate: no ablation artifact, no deploy

**Covers:** FBOT-07 (deployment blocking).

### Contract

`OPERATIONS.md` §1 deploy procedure gains a mandatory pre-step:

```
1. CI/test gate:            .venv/bin/python -m pytest -q  -> green
2. Evidence gate:           ablation report exists, evidence_valid=true,
                            commit == deployed commit (or ancestor),
                            paired V1>=V0 and V2>=V1 on net_expectancy_bps (CI lower bound >= 0
                            for the change being deployed), trade counts >= MIN_TRADES_FOR_CLAIM
3. Spec gate:               Wave N reviewer table all PASS
4. Deploy (rsync -> restart) only if 1-3 pass
```

Add `ops/deploy_gate.py` (pure function + CLI) that reads the latest report and returns
`(allowed: bool, reasons: tuple[str, ...])`.

Invariants:

- `I1` A missing/stale/inconsistent report blocks deploy with a readable reason.
- `I2` A report built on a different commit or different symbol set blocks deploy.
- `I3` The gate is read-only (no report mutation).
- `I4` The gate cannot be bypassed by `--force` in the documented procedure; a break-glass path must
  be an explicit operator decision recorded in `OPERATIONS.md` §7, not a flag in CI.

### Required tests

| Test | Asserts |
|---|---|
| `tests/test_deploy_gate.py::test_missing_report_blocks` | blocked |
| `…::test_wrong_commit_blocks` | blocked |
| `…::test_below_min_trades_blocks` | blocked |
| `…::test_positive_paired_delta_allows` | allowed |
| `…::test_negative_delta_blocks` | blocked |
| `…::test_gate_is_read_only` | file mtime/hash unchanged |

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_deploy_gate.py -q
.venv/bin/python ops/deploy_gate.py --report artifacts/ablation/latest/report.json; echo $?
```

---

## SPEC-W2-10 — RD-02: execution-cost comparison across venues

**Covers:** `RD-02`; produces `artifacts/research/RD-02-venue-costs.md`.

### Contract

Measure at **our** order sizes (`MAX_POSITION_SIZE` per profile; micro $5, small $100, growth $5,000):

| Venue / instrument | Fee | Spread (observed, dated) | Slippage estimate | Min notional / constraints |
|---|---|---|---|---|
| Alpaca equities | 0 bps commission | measured from quotes | participation/ATR model | fractional support |
| Alpaca crypto spot | venue fee bps | measured | 1h churn cost | 24/7, GTC |
| Hyperliquid perps | 1 bp maker / taker schedule (re-verify) | order-book depth | funding + margin | testnet/paper only in Wave 2 |
| Polymarket CLOB | fee schedule (re-verify) | depth-walked | binary payoff | paper only |

Requirements: every number is dated and sourced (URL/doc/API response captured in the artifact);
no fabricated fees; explicitly state what could not be verified. The recommendation must cover
(a) whether Alpaca crypto is too expensive, (b) the cheapest credible crypto route, (c) which
markets deserve a Wave 6 track.

### Required tests / checks

| Check | Asserts |
|---|---|
| `research/rd02_cost_table.json` schema test | every row has `date_checked`, `source`, `fee_bps`, `spread_bps`, `slippage_bps` |
| cost-at-size calculation test | $5 / $100 / $5,000 rows recomputed deterministically |
| recommendation consistency test | recommendation references the measured break-even bps |

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_research_rd02.py -q
test -s artifacts/research/RD-02-venue-costs.md
```

---

## SPEC-W2-11 — RD-03: KEEP vs DISCARD verdict quality + Gardener sizing analysis

**Covers:** `RD-03`; produces `artifacts/research/RD-03-verdicts.md`.

### Anchors

| File:line | Item |
|---|---|
| `src/execution.py:845-877` | `_load_verdicts` / `_save_verdicts` (cache: `models/strategist_verdicts.json`) |
| `src/execution.py:1178-1245` | Deep-research verdict function (`KEEP`/`DISCARD` + confidence + reason) |
| `src/execution.py:1308-1330` | Same-day DISCARD gate (`_reentry_negotiation_ok`) |
| `models/strategist_verdicts.json` | 42 cached verdicts as of 2026-10-25 (per `Vision.md`) |
| `src/replay.py` | Forward-return measurement harness |
| Gardener/sizing | `src/execution.py` resize state (`models/resize_state.json`), `config.RESIZE_*` |

### Analysis contract

For every cached verdict `v` at decision time `t_v` for symbol `s` with decision
`KEEP`/`DISCARD`:

```
fwd_ret(s, h) = close(s, t_v + h) / close(s, t_v) - 1     for h in {1,5,20} trading days
benchmark      = equal-weight universe return over the same window
excess         = fwd_ret - benchmark
net            = excess - round_trip_cost_bps(s)/1e4        (SPEC-W2-07 cost model)

KEEP vs DISCARD:
  mean_excess, median_excess, hit_rate (>0), t-stat / bootstrap CI, n
  P(KEEP excess > DISCARD excess) via paired bootstrap
  verdict confidence calibration: bucket by stated confidence, compare realized excess
Caveats:
  n=42 is small: report CI and a "directionally suggestive, not significant" label unless the
  bootstrap CI excludes 0
```

Gardener sizing analysis:

```
for each resize event: compare post-resize realized PnL of the symbol vs pre-resize,
holding period, and counterfactual (no resize) from replay;
report whether Gardener sizing added or subtracted net expectancy, with costs.
```

Requirements: the report must answer the owner's question plainly — "is the verdict trustworthy,
and what is it deciding?" — with the measured numbers and an explicit recommendation (keep, rebuild,
or retire the verdict gate), plus what would change the conclusion (more samples, different window).

### Required tests / checks

| Check | Asserts |
|---|---|
| `tests/test_research_rd03.py::test_forward_return_alignment` | no look-ahead; `t_v` index alignment |
| `…::test_cost_adjusted_excess` | cost subtracted once |
| `…::test_small_sample_label` | n < threshold ⇒ `not_significant` |
| `…::test_report_contains_decision_and_caveat` | required sections present |

### PASS evidence

```bash
.venv/bin/python -m pytest tests/test_research_rd03.py -q
test -s artifacts/research/RD-03-verdicts.md
```

---

## SPEC-W2-12 — Docs, changelog, commit and reviewer gate

**Covers:** FBOT-03/FBOT-07 discipline.

### Steps

1. `README.md`: remove Active Pivot prose; document the veto semantics, crypto flag, rate guard,
   net-edge formula + limit orders, SGOV sweep, causal replay only, ablation workflow.
2. `README_SIMPLE.md`: plain-language "stop the bleed" explanation and what the bot will/won't do.
3. `CHANGELOG.md` `[Unreleased]`: Removed (Active Pivot auto-buy, crypto churn, same-bar fills),
   Added (rate guard, net-edge, SGOV, ablation harness, deploy gate), Changed (cost model).
4. `OPERATIONS.md`: deploy gate step, SGOV operational notes, ablation command, new artifacts path.
5. Commit in reviewable units (one per SPEC group), no runtime data, no `.venv/`.

### Reviewer gate

Every `SPEC-W2-01..12` scored `PASS`/`FAIL` with `file:line` + test-id evidence. Any `FAIL` blocks
the commit, the release of Wave 3, and any deploy. The reviewer must also check
**no cross-wave scope creep** (no `src/intel/`, no router, no System 1 in this diff).

### PASS evidence

```bash
.venv/bin/python -m pytest -q
git status --porcelain
git show --stat HEAD
```

---

## 3. Exit criteria

1. All 12 items `PASS`; full suite green; Wave 1 tests still green.
2. Replay proves each retired behavior is negative after costs and each replacement is no worse on
   the paired comparison (CI reported, even if not significant).
3. `artifacts/ablation/*/report.md` exists for V0–V2 with V3 explicitly `unavailable`.
4. `RD-02` and `RD-03` artifacts exist with dated sources and explicit caveats.
5. `ops/deploy_gate.py` blocks a deploy without valid evidence (demonstrated).
6. No real-capital path, no new vendor subscription, no secrets in the repo.

## 4. Non-goals

- Wave 3 `src/intel/`, Wave 4 router, Wave 5 System 1, Wave 6 venues.
- Proving profitability: this wave produces the *evidence machinery* and removes known bleed; the
  forward-paper window and the 4-way ablation with V3 happen later.
- Any real-money enablement.
