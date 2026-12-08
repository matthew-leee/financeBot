# financeBot -- Hybrid XGBoost + Dual-Horizon Trading Bot

A micro-live algorithmic trading bot for equities + crypto via `alpaca-py`.

The core decision engine is a locally-trained **XGBoost** model serialized to
JSON (Option A: zero API/token cost, deterministic, backtestable). A daily
**FinRobot/LLM sentiment report** shapes execution: strong sentiment buys the
target directly, while a weak score (`< SENTIMENT_MIN_SCORE`, i.e. `< 5.0`) is a
**veto** -- the symbol places **no order at all**. Inverse ETFs are not a
default hedge any more: they are reachable only through the macro-breakdown
overlay, which stays disabled unless `FINANCEBOT_MACRO_HEDGE_OVERLAY_ENABLED=true`
**and** a fresh `RISK_OFF_CONFIRMED` macro state **and** a passing all-in
net-edge hurdle agree (Wave 2, `FBOT-03(a)`). Realized PnL is tracked with a
strict **FIFO** inventory queue and visualized on a decoupled, read-only
**Streamlit + Plotly** dashboard.

## Decision Flow

    train.py ── fetch history ─ features/labels ─ walk-forward validate
                             └─ fit final model ─ models/model.json (+ meta)

    run_bot.py (live loop):
        circuit breaker ─ load daily_sentiment.json ─ per symbol:
            fetch bars ─ features ─ P(up) ─ threshold ─ action
                              │
              action == BUY:
                crypto spot retired? ── yes ─> skip (crypto_spot_disabled)
                              │ no
                sentiment >= MIN ?  ── yes ─> buy TARGET directly
                                    └─ no  ─> DECLINE: no order, no trade row
                                              (telemetry: declined_weak_sentiment)
                              │
              (macro overlay only: inverse ETF, default-OFF flag + confirmed
               RISK_OFF_CONFIRMED + negative correlation + net-edge pass)
                              │
              guardrails (size clamp / position cap) ─ all-in net-edge hurdle
                              │                        ─ limit order
              broker ACCEPT   ─ append row to order_acks_log.csv
                              (submission truth under the EXECUTED ticker:
                               target or hedge; reference price, NEVER pnl)
                              │
              broker FILL     ─ accounting ledger (authoritative PnL)
                              └ fills_log.csv / trades_log.csv (fill paths)

    backtest.py ── legacy smoke test only: same-bar historical replay
                             └─ NOT evidence (see "Causal replay", FBOT-07)

    research_ablation.py ── V0/V1/V2 causal next-open replay, shared CostModel
                             └─ artifacts/ablation/<run>/report.{json,md}
                                → ops/deploy_gate.py (read-only deploy veto)

    dashboard.py ── read-only view of the broker-activity accounting ledger
                     + daily_sentiment.json; legacy CSV/FIFO only as estimates

## Sentiment veto & the Macro Hedge Overlay (retired "Active Pivot")

**The Active Pivot default is gone (`SPEC-W2-01`, `FBOT-03(a)`).** It used to
buy the most negatively correlated inverse ETF whenever a BUY signal met a
"lukewarm" mood card. Inverse ETFs reset daily, so that paid decay and
volatility drag for a signal that carried no edge -- the Wave 2 causal replay
prices the retired behavior at **-131.30 bps** net expectancy per trade over
40 trades (see `artifacts/ablation/latest/report.md`, run `20261027-114700`).

Current contract, on every BUY signal:

| Daily sentiment score | Action |
|---|---|
| missing (symbol absent from the report) | neutral pass -- target trades normally (`SENTIMENT_MISSING_IS_PASS=true`) |
| `>= SENTIMENT_MIN_SCORE` (default `5.0`) | buy the target directly |
| `< SENTIMENT_MIN_SCORE` | **veto**: no target, no hedge, no PnL row |

A veto is machine-readable and never silent: the loop prints
`[loop] <SYMBOL>: declined_weak_sentiment (macro_overlay=<reason>); no order.`
and the pass telemetry records `skipped["declined_weak_sentiment"] += 1`.

**Inverse exposure remains possible only as a validated macro-breakdown
overlay.** All four conditions are enforced before any hedge is selected or
priced:

1. `FINANCEBOT_MACRO_HEDGE_OVERLAY_ENABLED=true` (default **false**; parsed
   strictly -- a typo raises at startup instead of silently arming the path).
2. A confirmed risk-off macro state (`RISK_OFF_CONFIRMED`, or a confirmed
   stress rate regime from `src/rate_guard.py`).
3. A candidate whose trailing correlation with the target is `<= HEDGE_MAX_CORR`
   (default `0.0`, i.e. **strictly negative**). Buying a name that merely
   co-moves with the target would ADD exposure, not offset it.
4. A passing all-in net-edge hurdle (`src/edge.py`, `SPEC-W2-04`) plus the hard
   position cap -- an overlay hedge is a long like any other.

```
INVERSE_SAFE_LIST = ["SH", "PSQ", "BITI", "SARK", "SETH", "RWM", "DOG"]  # overlay-only
HEDGE_CORR_LOOKBACK_DAYS = 30
HEDGE_MAX_CORR = 0.0      # env: FINANCEBOT_HEDGE_MAX_CORR
MACRO_HEDGE_OVERLAY_ENABLED = false   # env: FINANCEBOT_MACRO_HEDGE_OVERLAY_ENABLED
```

The list above is **not** a default hedge menu. Key functions in
`src/sentiment.py`: `is_trade_allowed()` (the veto gate), `daily_returns()`
(day-resampled close returns, feed-agnostic) and `select_hedge_asset()` (the
correlation selector, injectable `bar_fetcher` for tests). Execution routing
lives in `src/execution.py` (`process_symbol` -> `_execute_buy` for the direct
path, `macro_overlay_preconditions` + `_apply_macro_hedge_overlay` for the
overlay).

## Wave 2 — Stop the Bleed & Causal Truth (`FBOT-03`, `FBOT-07`)

Wave 2 removes the known negative-expectancy behaviors and makes causal,
cost-inclusive replay + paired ablation the only accepted evidence for later
strategy decisions (`specs/WAVE-2-stop-bleed-and-replay.md`,
`SPEC-W2-01`..`SPEC-W2-12`). Full suite: **1315 passed** (2026-10-27). The Wave 2
reviewer gate is **closed**: `SPEC-W2-01`..`SPEC-W2-12` re-scored **12 PASS /
0 FAIL** at `acf3302` (audit recorded verbatim in that commit message), and
`ops/deploy_gate.py` returned **`ALLOWED`** (`gate_exit=0`, run `20261027-125428`,
`git_dirty=false`) on that clean tree. Only the **operator deploy decision**
remains open -- deploying to `/opt/financebot` is not a documentation step. The
acceptance belongs to the clean `acf3302` tree, so a gate re-run after this
docs-only update correctly reports `BLOCKED` (`working_tree_dirty`) until the
docs are committed and the report is regenerated. Nothing here is a
profitability claim.

### 1. Sentiment `< 5.0` is a veto, not a pivot (`SPEC-W2-01`)

See "Sentiment veto & the Macro Hedge Overlay" above. Invariants: zero broker
orders and zero trade rows for a weak score; the missing-score neutral pass is
unchanged; `select_hedge_asset()` is unreachable unless the overlay flag and
`RISK_OFF_CONFIRMED` both hold; every decline is counted as
`declined_weak_sentiment` in the pass telemetry. Tests:
`tests/test_pivot_guards.py`, `tests/test_execution_hybrid.py`,
`tests/test_run_loop.py`.

### 2. Alpaca 1-hour spot crypto churn is retired (`SPEC-W2-02`)

The legacy loop used to evaluate `BTC/USD` and `ETH/USD` on 1-hour bars and
submit **market** orders at 30-50 bps round trip -- far above any edge this
model family has at that horizon (`FBOT-03(b)`). It is now off by default:

```
CRYPTO_SPOT_EXECUTION_ENABLED = false   # env: FINANCEBOT_CRYPTO_SPOT_ENABLED
```

- Parsed strictly (`true/false/1/0/empty` only). `yes`, `on` or any other value
  raises at startup instead of truthy-coercing into an armed churn loop.
- Startup emits exactly one banner: `[config] crypto spot execution DISABLED
  (FBOT-03b)`. Re-enabling logs a loud research/forensics-only warning.
- The symbol check is structural (`/` in the symbol or `CRYPTO_SYMBOLS`
  membership, case/alias normalized), so an accidentally mis-filed ticker
  cannot slip past it.
- **Sells stay allowed**, so a pre-existing crypto position is never trapped.
- Crypto **data** ingestion is untouched: prices/features remain macro risk
  signals for the dual engine. Dual-engine crypto *entries* must still clear
  the all-in net-edge hurdle and be `limit` orders.
- Measured cost basis (RD-02): Alpaca crypto spot all-in round trip **69.15 bps
  at $100** and **79.62 bps at $5,000** on BTC/USD (50 bps of that is the
  Tier-1 taker fee); the realised retired loop paid **14.47 bps/day** of churn
  drag. Prefer the Hyperliquid track (`FBOT-09`).

Tests: `tests/test_crypto_guard.py`.

### 3. Macro Rate-Guard on `TLT`, `IEF`, `LQD`, `HYG` (`SPEC-W2-03`)

`src/rate_guard.py` turns vintage-safe FRED records into one deterministic
`RateGuardState` and zeroes the target of the instruments the regime is hostile
to (`FBOT-03(c)`). Duration exposure without a rate/credit gate has no
demonstrated edge -- it was the historical loss cluster.

Inputs (all point-in-time, `available_at <= as_of`, latest knowable revision
wins): `DGS10`, `DGS2`, `DFII10` (10-year TIPS real yield) and `BAMLH0A0HYM2`
(HY OAS, FRED percent -> bps exactly once). Derived:

```
slope_2s10s_bps       = (DGS10 - DGS2) * 100
real_yield_change_bps = (DFII10(t) - DFII10(t-20 obs)) * 100
hy_oas_bps            = BAMLH0A0HYM2 * 100
hy_oas_change_bps     = (OAS(t) - OAS(t-20 obs)) * 100
```

Regime (first match wins, thresholds inclusive):

| Regime | Trigger | Blocked |
|---|---|---|
| `CREDIT_STRESS` | HY OAS change `>= +50` bps **or** level `>= 600` bps | `TLT`, `IEF`, `LQD`, `HYG` |
| `RISING_REAL_YIELD` | real-yield change `>= +25` bps | `TLT`, `IEF`, `LQD` |
| `BEAR_STEEPENER` | 2s10s slope `>= +25` bps **and** real-yield change `>= +10` bps | `TLT`, `IEF` |
| `BULL_FLATTENER` | 2s10s slope `<= -25` bps **and** real-yield change `<= -10` bps | none (informational) |
| `NEUTRAL` | otherwise | none |

**The guard fails closed.** A missing series, an observation/availability stamp
older than `RATE_GUARD_MAX_SERIES_AGE_HOURS = 72` (tolerates a weekend, refuses
a frozen feed), fewer than 21 observations for the 20-observation change, or a
decision timestamp itself older than `MAX_DATA_STALENESS_SECONDS` marks the
state `stale` and blocks **every** guarded symbol with
`guard_reason="rate_guard:stale"`. An inverted curve (`DGS2 > DGS10`) is not
by itself a block -- only the defined regimes are.

Wiring: `src/strategist.py` applies the guard to the allocation rows before
they are returned (blocked rows get `target_weight = 0`, `expected_return =
None`, `guard_reason="rate_guard:<state>"`), and the executor re-checks the
guard on entry so a stale allocation cannot sneak through. The enabled flag is
an env-gated research escape hatch, **default on**:

```
RATE_GUARD_ENABLED = true               # env: FINANCEBOT_RATE_GUARD_ENABLED
RATE_GUARD_SYMBOLS = ("TLT", "IEF", "LQD", "HYG")
RATE_GUARD_MAX_SERIES_AGE_HOURS = 72
RATE_GUARD_LOOKBACK_TRADING_DAYS = 20
RATE_GUARD_HY_OAS_CHANGE_BPS = 50.0
RATE_GUARD_HY_OAS_LEVEL_BPS = 600.0
RATE_GUARD_REAL_YIELD_CHANGE_BPS = 25.0
RATE_GUARD_STEEPENER_SLOPE_BPS = 25.0
```

`rate_guard_thresholds_dict()` publishes the thresholds actually in force, and
every ablation report records them so a threshold ablation stays reproducible.
Tests: `tests/test_rate_guard.py`, `tests/test_strategist.py`.

### 4. All-in net-edge hurdle & passive/marketable limit orders (`SPEC-W2-04`)

The old entry test compared the modelled edge against a static 20 bps guess.
`src/edge.py` now rebuilds the hurdle per decision from the live quote and a
per-symbol cost model (`FBOT-03(d)`):

```
all_in_cost_bps = full_spread_bps          # charged once per round trip
                + 2 * commission_bps_per_side
                + 2 * slippage_bps_per_side
                + 2 * venue_fee_bps_per_side
                + safety_margin_bps        # decision buffer, not a fee

enter  <=>  net_edge_bps = expected_return_bps - all_in_cost_bps  > 0
            and expected_return_bps >= MIN_TRADE_EDGE_BPS * horizon_days
            and usable quote (bid/ask present, not crossed, not stale)
            and spread_bps <= MAX_SPREAD_BPS
```

Every component is returned in an `EdgeBreakdown` (`as_dict()` for telemetry),
so a decision can be recomputed exactly afterwards. The same formulas are the ONE
implementation imported by `src/replay.py::CostModel` --
`all_in_round_trip_cost_bps` for the round trip and
`slippage_per_side_bps` (`max(slippage_floor, k_atr * atr_bps)`) for the
volatility term -- so live and research can never drift apart.

Quote age is an **argument, not an assumption**: `evaluate_net_edge` defaults
`quote_age_seconds=None` and `TacticalExecutor._entry_gates_pass` defaults
`price_age_seconds=None`. An omitted/unknown age fails closed with
`stale_quote`; a caller that knows the book is 0s old must say `0.0`
(`src/treasury_sweep.py::plan_sweep` resolves the age once, passes the same
freshness check and hands that age to both sides' limit shaping).

**Order pricing** is a limit order shaped from the quote -- never a market
order -- and never through the far touch:

- `passive_limit` when urgency `< URGENCY_MARKETABLE_THRESHOLD` (0.65) or the
  quoted spread exceeds `MARKETABLE_MAX_SPREAD_BPS` (10 bps): posted
  `PASSIVE_OFFSET_BPS` (2 bps) inside the mid.
- `marketable_limit` otherwise: priced at most 2 bps past the mid, capped at
  the opposite touch (buy at `min(ask, mid*(1+offset))`).
- Reductions/exits are never blocked by the hurdle and always marketable --
  de-risking must not fail on a moved book.

For an **entry**, a missing, crossed or stale quote fails **closed** with a
named reason (`missing_quote`, `crossed_quote`, `stale_quote`, `below_min_edge`,
`net_edge_not_positive`, `spread_above_max`); nothing fabricates a free fill.
The one deliberate `SPEC-W2-04` exception is the **de-risking path**: an exit
(`reduce_only=True`) returns `allowed=True` with `order_style="market"` because
I4 says a reduction must never be blocked by a moved book; the quote
diagnostics are still retained in `reasons` for forensics, so the bypass is
disclosed rather than silent. Order size is also capped at
`MAX_PARTICIPATION_PCT` (2%) of the bar volume. Tests: `tests/test_edge.py`
(`test_missing_quote_fails_closed`, `test_exit_is_market_and_ungated`),
`tests/test_horizon_edge_gate.py`, `tests/test_tactical_executor.py`.

### 5. `SGOV` settled-cash treasury sweep (`SPEC-W2-05`)

Idle settled cash now earns the front-end T-bill yield instead of 0%.
`src/treasury_sweep.py` is a **pure planner** (`plan_sweep()` returns a
`SweepPlan` and submits nothing) plus one side-effecting adapter
(`execute_sweep_after_entries`) shared by both live engines (`FBOT-03(e)`).

```
operating_buffer = max(SWEEP_MIN_CASH_BUFFER_ABS = $100, 5% of equity)
investable_cash  = settled_cash - operating_buffer
                   - open_order_notional - pending_fee_reserve
buy_notional     = whole_shares(min(investable_cash, 80% of equity))
sell_notional    = min(SGOV position, max(0, -investable_cash))   # cash short only
```

- **Settled cash only.** Unsettled sale proceeds are never spendable and never
  trigger a sell; T+1 settlement is computed on the XNYS calendar.
- **XNYS market hours only** (`zoneinfo("America/New_York")`, 09:30-16:00, 13:00
  early closes) -- no crypto-side or after-hours sweep. A missing/halted/wide
  quote yields `hold`, never a market order.
- **Whole shares**, `$100` minimum notional both ways (below it the round trip
  is pure churn), hard `80%` of equity cap, and idempotent per pass (open-order
  reserve plus cash buffer prevent a double buy).
- **Runs after the entry pass** with that pass's submitted notional as the
  reserve, so the sweep cannot spend cash a pending entry still needs.
- Every sweep order is a **limit** order priced with the `SPEC-W2-04` cost
  model -- treasury rotation never crosses the book.

**Carry is not alpha.** `src/accounting.py` splits the ledger into
`carry_pnl` (SGOV dividends + realized sweep PnL, `source="sgov_sweep"`) and
`trading_pnl`; `total_pnl == trading_pnl + carry_pnl`. Carry is excluded from
trading expectancy, Sharpe, ablation deltas and promotion evidence, and sweep
fills are counted as `carry_fill_count` rather than trading fills. The ablation
report prints it on its own excluded column.

```
SWEEP_ENABLED = true                    # env: FINANCEBOT_SWEEP_ENABLED
SWEEP_SYMBOL = "SGOV"
SWEEP_MIN_CASH_BUFFER_ABS = 100.0
SWEEP_MIN_CASH_BUFFER_PCT = 0.05
SWEEP_MAX_ALLOCATION_PCT = 0.80
SWEEP_MIN_NOTIONAL = 100.0
SWEEP_SETTLEMENT_LAG_DAYS = 1
```

Tests: `tests/test_treasury_sweep.py`, `tests/test_accounting.py`.

### 6. Causal replay is the only accepted evidence (`SPEC-W2-06`, `SPEC-W2-07`)

**Legacy `backtest.py` same-bar results are invalid evidence.** It used to fill
at the close of the very bar that produced the signal -- look-ahead that
inflates every headline number. The same-bar fill path and its
`_ZeroSlippageModel` helper are retired from every research path; `backtest.py`
now delegates its dual-horizon run to `replay_portfolio()` and remains only as
a legacy regression/smoke surface.

`src/replay.py::replay_portfolio` is the **single causal execution path**
(`FBOT-07`): a decision stamped at `t` is executable only at the first bar with
timestamp strictly `> t`, at that bar's **open**, adjusted by half-spread and
slippage. A pending order retries at the next available open; it never
back-fills from a previous close. Replay is deterministic (seeded, no wall
clock) and never borrows.

`src/replay.py::CostModel` carries the complete cost stack (`SPEC-W2-07`):
`spread_bps` (full spread, charged once), `commission_bps` and per-symbol
overrides, `slippage_bps` (the FLOOR of the shared slippage model) plus
`k_atr` (`SLIPPAGE_ATR_COEFF`), `venue_fee_bps`, `borrow_bps_per_day` (only
when a holding period is declared) and `ai_cost_per_decision_usd` (charged once
per **decision**, allocated across its fills). `slippage_bps_for(...)`,
`round_trip_cost_bps(..., atr_bps=...)`, `execution_price(..., atr_bps=...)`
and `_execute_fill(..., atr_bps=...)` all call `src.edge.slippage_per_side_bps`,
so a volatile fill pays the same slippage the live hurdle charges and the
attributed `slippage` column matches the price impact actually paid.
`replay_portfolio` prices each fill with the **causal** ATR known at the
decision stamp (bars at or before it; true range when `high`/`low` exist, else
the close-to-close move over `ATR_LOOKBACK_BARS`), falling back to the floor
when no history exists -- never to a free fill. It exposes `total_cost_bps(...)`
and an additive round-trip total, and records `cost_inputs` (including `k_atr`)
in every report.

Costs are never zero by default. An all-zero model must be constructed
`CostModel.zero_costs(allow_zero_costs=True)` (tests/fixtures only) and the
report is then stamped `evidence_valid=False`; `research_replay.py` refuses a
zero-cost run unless `--allow-zero-costs` is passed explicitly. A $10 order at
30 bps all-in pays exactly $0.03.

Canonical command (unchanged interface, stricter evidence):

```bash
.venv/bin/python research_replay.py --bars bars.csv --targets targets.csv \
  --initial-cash 100000 --commission-bps 10 --slippage-bps 5 \
  --periods-per-year 252 --output-dir replay-output
```

Tests: `tests/test_replay.py`, `tests/test_cost_model.py`,
`tests/test_backtest.py`, `tests/test_research_replay.py`.

### 7. Four-way paired ablation (`SPEC-W2-08`)

`src/ablation.py` + `research_ablation.py` build one identical bar panel,
derive a causal target schedule per variant from bars that already closed, and
run every variant through the *same* `replay_portfolio` with **one shared
`CostModel` instance**:

| Variant | Definition |
|---|---|
| `V0` | Baseline legacy -- Active Pivot inverse auto-buy, 1h/daily crypto churn, ungated duration/credit exposure, market orders |
| `V1` | Legacy minus bleed -- weak sentiment veto, crypto spot retired, `src/rate_guard.py` gate on duration/credit; market orders still |
| `V2` | Dual-Horizon (net-edge hurdle + conservative limit entries + `SGOV` sweep) on top of V1 |
| `V3` | Dual-Horizon + Intel v2 + System 1 + `SGOV` -- **`unavailable` in Wave 2**, reported as such, never imputed |

```bash
.venv/bin/python research_ablation.py --variants V0,V1,V2 \
  --window 2024-01-01:2025-12-31
# writes artifacts/ablation/<YYYYmmdd-HHMMSS>/report.{json,md} and latest/
```

Evidence rules: every variant uses the same window and symbol set (checked
before a report exists), a paired comparison resamples the **same** seeded
non-overlapping date blocks (5 trading days, 10,000 resamples),
`trade_count >= MIN_TRADES_FOR_CLAIM` (100) is required before any significance
claim, and no report may be written outside `artifacts/ablation/` (gitignored).
V2's limit entries are modelled conservatively: the full spread and slippage
are still charged and no passive price improvement is credited. Each
`src.treasury_sweep.plan_sweep` result is **applied** to V2's SGOV target
(buy/sell/hold), so `replay_portfolio` executes genuine SGOV fills; the plan is
evaluated for the *next replayed open* (the decision-bar close is a decision
stamp, not an execution session). Carry is FIFO-reconciled from those fills plus
the final SGOV mark (`reconciliation_gap_usd ~ 0`) and excluded from trading
expectancy, hit rate, profit factor and turnover, which count only non-SGOV
trading round trips. `net_sharpe`/`cagr` subtract the replayed carry PnL path
from the marked equity curve (ex-carry); the total-equity versions are reported
as `net_sharpe_total_including_carry` / `cagr_total_including_carry`.

Ablation v1 (`2263305` + the Wave 2 implementation, window
`2024-01-01`..`2025-12-31`, 523 sessions, 15 symbols, deterministic synthetic
fixture, run `20261027-114700`): V0 **+4.68 bps** net expectancy over 416 trades
(CI [-135.88, 149.77]), V1 **+120.32 bps** over 144 (CI [28.47, 138.84]), V2
**+732.64 bps** over 669 trading round trips (CI [252.34, 1,208.21]); paired
deltas V1-V0 **+115.64 bps** (CI [20.60, 279.42], `P(positive) = 0.9869`) and
V2-V1 **+612.32 bps** (CI [87.09, 1,190.12], `P(positive) = 0.9887`), both
`significant`; V3 `unavailable`. Retired-behavior attribution is negative after
costs: `active_pivot_inverse_etf` **-131.30 bps** (40 trades), `crypto_spot_churn`
**-6.71 bps** (256), `ungated_duration` **-27.48 bps** (24). Caveat: this is a
deterministic **synthetic fixture**, not live venue data. V2's SGOV carry
(**$6,431.68**: 450 replayed sweep fills, 416 FIFO closes, $547.39 of sweep
costs) is excluded from every alpha number, and total PnL is split as
`$17,688.88 total = $11,257.20 trading + $6,431.68 carry`.

### 8. Read-only deployment gate (`SPEC-W2-09`)

```bash
.venv/bin/python ops/deploy_gate.py --report artifacts/ablation/latest/report.json
```

`ops/deploy_gate.py` is boring on purpose: read-only, no "passed" marker, no
bypass flag. It blocks a deploy unless the report exists and is valid JSON,
`evidence_valid is true` with non-zero costs, `window_consistent` and
`symbols_consistent` both true, the recorded `git_commit` is
HEAD or an ancestor of the deployed HEAD, the symbol set is non-empty (and
matches `--expected-symbols` when supplied), `V0`/`V1`/`V2` each have
`trade_count >= 100`, and `V1_vs_V0` / `V2_vs_V1` are available, non-negative,
with a paired CI lower bound `>= 0`. Targeting `V3` additionally requires V3 to
be available.

Shared-cost-model evidence is checked across all three alias names
(`cost_model_shared`, `cost_model_shared_across_variants`,
`cost_model_shared_instance`), at the top level **or** inside `consistency`.
At least one must be present and every present marker must be literally `true`;
`cost_model_shared=true` plus `cost_model_shared_instance=false` is blocked,
while an instance-only `true` is accepted.

Exit codes: `0` allowed, `1` blocked (each reason printed), `2` invalid
invocation or `--force` (there is no force-through). Break-glass deploy
decisions belong in `OPERATIONS.md`, not in CI. Tests:
`tests/test_deploy_gate.py`, `tests/test_ablation.py`.

### 9. Research deliverables `RD-02` / `RD-03` (`SPEC-W2-10`, `SPEC-W2-11`)

| Deliverable | Artifact | Machine-readable / reproduce |
|---|---|---|
| `RD-02` venue costs at our order sizes | `artifacts/research/RD-02-venue-costs.md` | `research/rd02_cost_table.json`, `.venv/bin/python -m research.rd02_analysis --print-markdown` |
| `RD-03` KEEP/DISCARD verdict quality + Gardener sizing | `artifacts/research/RD-03-verdicts.md` | `research/rd03_verdicts_fixture.json`, `.venv/bin/python -m research.rd03_analysis` |

**RD-02 headline** (checked 2026-10-27): Alpaca crypto spot all-in **69.15 bps**
($100) / **79.62 bps** ($5,000) vs Alpaca equities **24.32 bps** vs Hyperliquid
perp maker/maker **8.00 bps**; Polymarket CLOB is unusable for taker edges
(**545.54 bps** geopolitics / **808.69 bps** fee-bearing at $100, full spread
measured against the midpoint per `src/edge.py`). Hyperliquid
funding converts exactly as **0.01 % per 8 h = 1 bp/8 h = 0.125 bps/hour =
3.0 bps/day = 10.95 % simple APR**, so the 11.0 bps funding-arb round trip
breaks even in **11.0 / 3.0 = 3.67 days** of baseline carry. Hyperliquid live
book depth and funding premium are **not verified** (read API unavailable on the
analysis host, marked `lower bound`) -- testnet measurement gates `FBOT-09`.

**RD-03 headline** (2026-10-27): the strategist verdict is a stale-position
judge, not a portfolio verdict -- 81% of cached records are `DISCARD`, 12% of
those are fabricated by the `pair-rotate` path (hard-coded `confidence=0.6`, no
consult), the cache is last-write-wins so 8 known KEEP consults were overwritten,
and the +46.3 bps DISCARD point estimate at h=1 (95 % CI [-13.1, 118.1], already
including zero; the old +65.9 bps figure credited the 8 bps cost to DISCARD
instead of charging it) flips sign on the journal-recovered sample (-23.9 bps)
and collapses to +5.6 bps once decaying inverse ETPs are excluded. The KEEP vs
DISCARD comparison is a shared-date paired bootstrap (`P(KEEP>DISCARD) = 0.30`,
paired spread -31.0 bps). Every label is `not_significant` (max n = 34 < 100);
`confidence` is uncalibrated. Gardener sizing added +$199.91 net (pooled
+$1.80/event; the dominant `new_buy` mode is +$2.53/event, t = 0.47, CI
[-$8.00, +$12.87]) while its inverse-vol multiplier parked TLT/LQD/HYG at
$4,742-$5,000 per position and produced -$279.40 to -$436.94 of bond drawdown. Recommendation:
retire the RSS-fed consult + fake verdict, rebuild on Wave 3-5, make the verdict
store append-only, cap the Gardener risk budget.

## Wave 3 — Political-Economical Intelligence Engine v2 (`FBOT-04`, in progress)

Wave 3 replaces naive `"{symbol} stock"` news scraping with an immutable,
point-in-time (PIT), entity-resolved, primary-source intelligence pipeline in
`src/intel/`. Spec: `specs/WAVE-3-intel-engine-v2.md` (`SPEC-W3-01`..`SPEC-W3-12`).
Status: `SPEC-W3-01`..`SPEC-W3-11` are independently reviewer-accepted `PASS`;
`SPEC-W3-12` (RD-08 adversarial fixtures, leakage proof, and closure
artifacts) is implemented and ready for the Wave 3 closure reviewer gate --
it is not yet accepted. Current Wave 3 `SPEC-W3-01`..`SPEC-W3-12`
acceptance summary: `artifacts/research/RD-08-adversarial.md`.

```
connectors (primary sources) ──► 4-gate filter ──► append-only IntelStore
      sec_8k, sec_form4, fred, gpr, gdelt,         (append-only SQLite:
      polymarket, kalshi                            events / rejected /
                                                   schema_meta + JSONL
                                                   audit export)
                                                     ──► IntelService
                                                       ──► PointInTimeFeatureStore
                                                           intel:* features
                                                     ──► InterdayStrategist
```

- **Connectors (5 modules in `src/intel/connectors/` plus FRED via
  `src/macro.py`, covering 7 primary intel sources):** `sec_edgar.py` covers
  both `sec_8k` (item-coded 8-K material events) and `sec_form4`
  (open-market insider purchase clusters), `gpr.py` (`GPRD`/`GPRT`/`GPRA`),
  `gdelt.py` (geopolitical/supply-chain shocks), `polymarket.py` (CLOB
  `prices-history`), `kalshi.py` (`candlesticks`), plus FRED via
  `src/macro.py` (`FredConnector`: `DGS10`, `DGS2`, `DFII10`,
  `BAMLH0A0HYM2`, `CPIAUCSL`, `FEDFUNDS`, with derived `macro:*` features in
  `src/intel/features.py`) -- 7 primary intel sources total (`sec_8k`,
  `sec_form4`, `fred`, `gpr`, `gdelt`, `polymarket`, `kalshi`). Every
  connector is offline-testable with injected transport/sleeper/clock seams;
  tests follow the dual-layer standard (`AGENTS.md` Rule #8): fast offline
  mocked-order unit tests **plus** mandatory `@pytest.mark.live_data`
  real-internet read-only tests, with all order-submission/cancel endpoints
  100% mocked/blocked.
- **4-gate filter (`FILTER_VERSION = "4g-v1"`, `src/intel/filter.py`):**
  (1) entity disambiguation -- unknown/ambiguous entity rejects, never guesses;
  (2) source tiering -- Tier-1/2 pass, Tier-3 retail clickbait
  (`fool.com`, `seekingalpha.com`, `zacks.com`, `benzinga.com`,
  `marketbeat.com`, `yahoo.com`, `nasdaq.com`) is **banned**, unknown domains
  reject, subdomains inherit the parent rule, backslash/userinfo spoofs
  fail closed; (3) duplicate & novelty decay (`D-030`: exact/normalized
  duplicates reject immediately as `gate3_duplicate` with `novelty = 0.0`,
  age decay `exp(-age_days / 7)` rejects below `0.10`); (4) causal horizon
  tagging (`INTRADAY | DAYS_1_5 | WEEKS_1_4 | MONTHS_1_12 | STRUCTURAL`).
  `confidence = tier_weight * entity_precision * novelty * horizon_weight`.
- **Append-only store + vintage safety:** `IntelStore` (`src/intel/store.py`)
  enforces immutability with SQLite `BEFORE UPDATE`/`BEFORE DELETE`/`BEFORE
  INSERT` guards (UPDATE/DELETE/REPLACE abort), `available_at <= as_of`
  gating on every read, and deterministic `event_id`/`content_hash`.
  `src/intel/features.py` derives the 7 `macro:*` FRED features vintage-safe
  (`available_at(derived) = max(input available_ats)`; revisions append new
  derived records, never rewrite history). SEC filings prefer the true
  `acceptanceDateTime`; missing timestamps fall back conservatively (8-K
  `FALLBACK_LAG_DAYS = 1.0`, Form 4 `+3d`) -- never to the filing date.
  `SnapshotRecorder` (`src/intel/recorder.py`) is the append-only,
  hash-linked JSONL order-book recorder.
- **Google News retired:** `"{symbol} stock"` RSS scraping is retired from
  live decision paths behind `FINANCEBOT_LEGACY_NEWS_ENABLED=false`
  (strict parse, default `False`; `config.LEGACY_NEWS_ENABLED`). Live
  callers (`src/execution.py`, `curate_universe.py`) degrade to neutral
  missing-indicator treatment with a logged line, never to a silent Google
  News fallback; `fetch_symbol_news(..., legacy_enabled=True)` stays only for
  forensic/unit-test use. `config.LLM_MODEL` is unchanged in Wave 3.
- **Research artifacts:** `artifacts/research/RD-01-news-quality.md`
  (`SPEC-W3-11`, `PASS`: prior-art review, 5-criterion rubric, 120-event
  scored corpus `tests/intel/fixtures/rd01_sample_corpus.json`) and
  `artifacts/research/RD-08-adversarial.md` (`SPEC-W3-12`, pending reviewer
  gate: 8-class adversarial suite, exact entity-disambiguation
  precision/recall/F1, `psq_psqh_collisions = 0`,
  `unpinned_ambiguous_leaks = 0`, `leakage_violations = 0`). Reproduce:
  `/root/financeBot/.venv/bin/python -m src.intel.eval_rd08`.
- **Repo map:** `src/intel/` -- `models.py` (immutable events), `store.py`
  (append-only PIT store), `ontology.py` (canonical identity, `SPEC-W3-02`),
  `filter.py` (4-gate filter), `features.py` (derived macro features),
  `service.py` (ingest + `intel:*` materialization), `recorder.py`
  (order-book recorder), `connectors/` (5 connector modules: `sec_edgar.py`
  for `sec_8k`/`sec_form4`, `gpr.py`, `gdelt.py`, `polymarket.py`, `kalshi.py`,
  plus FRED via `src/macro.py` -- 7 primary intel sources),
  `eval_rd08.py` (RD-08 evaluator). `tests/intel/` -- offline suites
  (`test_intel_store.py`, `test_ontology.py`, `test_sec_edgar.py`,
  `test_fred_features.py`, `test_gpr.py`, `test_gdelt.py`,
  `test_prediction_market_connectors.py`, `test_recorder.py`,
  `test_filter.py`, `test_intel_integration.py`, `test_rd01_rubric.py`,
  `test_rd08_adversarial.py`) plus fixtures (`rd01_sample_corpus.json`,
  `rd08_adversarial_corpus.json`, `sec_fund_metadata_evidence.json` with
  PROVENANCE sidecar, synthetic `company_tickers` example with PROVENANCE
  sidecar).

### Canonical entity & ETF macro-driver ontology (`src/intel/ontology.py`, `SPEC-W3-02`)

Clean-slate rewrite (D-029): the ontology is a compact deterministic module that owns **identity**.
Canonical seed reports `ONTOLOGY_VERSION = "1.0.0"`; any added/modified entity
or changed driver weight lifts it to `1.0.0+<sha256[:12]>`.

- **API:** `resolve` / `resolve_exact` / `driver_exposure` /
  `search_query_for` / `entities_by_cik` / `entity_by_cik`, with top-level
  helpers delegating to `DEFAULT_ONTOLOGY`. Errors: `AmbiguousEntity`
  (carries sorted `candidates` + `reason`, the Wave 5 `entity_disambiguation`
  seam), `NoCanonicalEntity`, `OntologyIntegrityError`.
- **Trust boundary:** external loaders validate at the boundary; in-process
  callers trusted (no DRM). Verified seed CIKs (`0001174610` for
  PSQ/SH/DOG/RWM, `0001847064` for PSQH) are seeded constants in
  `src/intel/ontology.py` transcribed from the SEC filing-index excerpts
  documented in `tests/intel/fixtures/sec_fund_metadata_evidence.json`
  (not read from that test fixture at runtime).
- **Resolution:** longest name/alias first; bare tickers in free text never
  guess — proper-noun-attached (`PSQ Ventures`) -> `NoCanonicalEntity`,
  colliding/ambiguous (`PSQ jumps...`, `DOG rallies...`) ->
  `AmbiguousEntity` with exact candidates. `search_query_for` returns the
  exact quoted Alpaca/legal name (OPERATIONS.md §7 item 8).
- **Driver map (data):** required seed with `rationale` per link
  (TLT/IEF, LQD, HYG, SGOV, PSQ/SH/DOG/RWM, SETH/BITI, GLD, USO, SARK).
- **Evidence:** `/root/financeBot/.venv/bin/python -m pytest tests/intel/test_ontology.py -q` (offline test suite passes); store suite passes.

## Wave 4 — Cost-Bounded Hybrid System 2 Router (`FBOT-05`, `RD-05`, `RD-07`)

Wave 4 replaces the single-model LLM configuration with a role-separated,
cache-aware **2-tier hybrid router** (`src/llm/`) protected by a durable
SQLite owner-configurable System 2 daily budget ledger (**$2.00/day**
owner default, `<= $50.00` sanity cap) and per-role daily AGY call caps.
Spec: `specs/WAVE-4-mimo-system2-router.md` (`SPEC-W4-01`..`SPEC-W4-05`,
Lean Wave 4 per `D-031`, as amended by `D-033`). The LLM must never be the
reason the system loses money, and must never silently switch to an
undeclared or unbudgeted model.

### 2-tier hybrid routing architecture & role table

| Tier | Roles | Primary (role-based; see `config.py` / `src/llm/router.py` / `/etc/financebot.env`) | Fallback chain (ordered, logged, budget-capped) | Daily cap / budget |
|---|---|---|---|---|
| **Tier-A (`fast`)** | `digestor`, `sentiment` | Owner-configured fast-role OpenRouter model | Owner-configured fallback OpenRouter model | Owner-configurable shared OpenRouter SQLite cap (default `$2.00/day`, `<= $50.00`) |
| **Tier-B (`deep`)** | `curator` (≤2/day), `strategist` (≤10/day) | Owner-configured deep-role CLI model (`$0.00` OpenRouter spend) | Owner-configured OpenRouter fallback chain inside the System 2 SQLite cap | CLI primary caps above; OpenRouter fallbacks inside the owner-configurable System 2 daily cap |

Every rung is live-verified in
`tests/llm/fixtures/openrouter_catalog_verified.json` before wiring;
unverified specs are non-runnable planning/test material only and may never
occupy any runnable primary or fallback slot. Banned models
(`BANNED_MODELS`) are permanently banned everywhere per `D-033` (catalog,
router, bake-off, `config.LLM_MODEL`, and all active/fallback paths), and
`config.LLM_MODEL` is a role-based owner-configured default in `config.py` /
`src/llm/router.py` — setting a banned model fails closed.

### Durable owner-configurable System 2 daily budget ledger

`src/llm/ledger.py` (`BudgetLedger`) persists the hard ceiling in SQLite
(WAL mode, `BEGIN IMMEDIATE` per reservation so concurrent threads and
processes serialize):

| Table | Columns |
|---|---|
| `budget_days` | `day`, `limit_usd`, `spent_usd`, `reserved_usd`, `updated_at` |
| `calls` | `call_id`, `day`, `role`, `provider`, `model_id`, `reserved_usd`, `max_cost_usd`, `prompt_tokens`, `cached_tokens`, `cache_write_tokens`, `completion_tokens`, `reasoning_tokens`, `provider_cost_usd`, `cost_usd`, `savings_usd`, `status`, `reason`, `created_at`, `reconciled_at` |
| `day_state` | `day`, `mode`, `budget_refusals`, `last_reason`, `updated_at` |

**Reserve → call → reconcile flow:** every OpenRouter and AGY call through
`LLMService` must first obtain a durable reservation (conservative prompt
estimate × 1.10 safety multiplier; AGY calls reserve exactly `$0` and are
admitted by the role's daily call cap instead), then call the transport/CLI,
then reconcile immediately on the provider response — releasing the
reservation on any transport/CLI error, expiring orphaned reservations, and
billing the greater of the computed cost and the provider-reported cost.
An overrun past the limit clamps `remaining_usd` to `Decimal("0")`, logs
`[budget] OVERRUN`, and trips `HALT_INTEL` for that UTC day.

**Degradation modes** (`DegradationMode`, per UTC day):
`NORMAL` → `CACHED_ONLY` / `DETERMINISTIC` → `HALT_INTEL`. A budget refusal
advances the day toward deterministic fallback; after 3 budget refusals
(`HALT_REFUSAL_THRESHOLD = 3`) or an overrun, the day is `HALT_INTEL`:
zero further provider/CLI calls are attempted, callers receive the
deterministic/cached fallback (`source="deterministic"` or `"halt_intel"`,
`degraded=True`), and the mode resets automatically on the next UTC day.
Exhausted-budget degradation never returns an empty string and never crashes
into the trading loop.

### API-key resolution & budget validation

`src/llm/client.py::resolve_openrouter_api_key` resolves the key as
`OPENROUTER_API_KEY` first, then the fallback named by
`config.LLM_API_KEY_ENV` (`OPENAI_API_KEY` by default); if neither is
non-empty it fails closed with `OpenRouterError`, and the key value never
appears in errors or logs. `config.LLM_DAILY_BUDGET_USD` is parsed by
`parse_llm_daily_budget_usd` from `FINANCEBOT_LLM_DAILY_BUDGET_USD`
(owner-configurable in `/etc/financebot.env`, default `2.00`) and any value
that is non-numeric, non-finite, `<= 0`, or `> 50.00` raises `ValueError` at
import — the `$50.00` sanity cap cannot be exceeded by configuration.

### Read-only daily spend inspection

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -c "from datetime import datetime, timezone; from src.llm.ledger import BudgetLedger; import config, json; print(json.dumps(BudgetLedger(config.LLM_LEDGER_PATH, daily_limit_usd=config.LLM_DAILY_BUDGET_USD).daily_report(datetime.now(timezone.utc).date()), indent=2, default=str))"
```

`/opt/financebot` remains untouched on the verified Wave 2 paper build;
Wave 4 runs in the dev tree until an owner-authorized deploy.

## Wave 5 — Event-Driven Native System 1 Tactical Rubric (`FBOT-06`, `RD-04`, `RD-06`)

Lean Wave 5 (`specs/WAVE-5-system1-tactical-rubric.md`, `SPEC-W5-01`..`SPEC-W5-05`,
owner-approved `D-034`) adds a fast, **event-driven**, **3-way calibrated** System 1
tactical gate (`src/system1/`) over OpenRouter's live-verified native Decisions API
(`POST https://openrouter.ai/api/alpha/decisions`) using a single native decider model:

- **Model & endpoint:** configured in `config.SYSTEM1_MODEL` / `src/system1/client.py` / `FINANCEBOT_SYSTEM1_MODEL` (live-verified
  `2026-12-06T03:50:41Z` on
  provider `Perplexity` at `$0.020/M` input, `$0.00/M` output; fixture in
  `tests/system1/fixtures/systemone_protocol_verified.json` and probe note in
  `artifacts/research/systemone-protocol.md`). `typesafe/jev-1.14` is retired per
  `D-034`; `z-ai/glm-5.3-flash` and `gpt-6.1-terra` are permanently banned
  everywhere per `D-033`. Any other URL or model fails closed.
- **Event-driven triggers (`src/system1/triggers.py`):** zero periodic per-symbol
  polling (a 24h zero-event simulation produces `0` triggers and `0` calls).
  Triggers fire only on `NEW_MATERIAL_EVENT` (PIT-safe, deduplicated by `event_id`),
  `CANDIDATE_THRESHOLD` (within ±20% of the required net-edge hurdle),
  `THESIS_INVALIDATION`, or explicit `MANUAL`, bounded by
  `SYSTEM1_MAX_CALLS_PER_SYMBOL_PER_HOUR` and `SYSTEM1_MAX_CALLS_PER_DAY`.
- **3-way calibrated `choice` rubrics & deterministic separation (`src/system1/rubrics.py`):**
  versioned rubrics `catalyst_authenticity` (`authentic`/`not_authentic`/`abstain`),
  `macro_regime_alignment` (`aligned`/`misaligned`/`abstain`), `thesis_integrity`
  (`intact`/`broken`/`abstain`), plus the optional cached `entity_disambiguation`
  seam consuming Wave 3 `AmbiguousEntity.candidates`. A non-abstain decision
  requires `p_best >= 0.60` and `p_abstain <= 0.25`; otherwise it emits `abstain`
  and defers to deterministic code. Actions are strictly veto/abstain only
  (`block_entry`, `recommend_exit`, `allow`, `abstain`, `resolve_entity`).
  Microstructure features, net-edge hurdles, limit prices, `order_style`,
  `MAX_POSITION_SIZE`, and exits stay 100% deterministic in `src/tactical_executor.py`
  behind a thin opt-in `system1_gate=None` entry hook; `src/system1/` is AST-guarded
  never to import `src.broker` or reference `OrderIntent`.
- **Isolated owner-configurable System 1 SQLite budget ledger (`src/system1/ledger.py`):**
  `SystemOneBudgetLedger` (`models/system1_budget_ledger.db`, WAL + `BEGIN IMMEDIATE`,
  conservative pre-call reservation + exact `Decimal` post-call reconciliation,
  `SYSTEM1_HALT` on overrun or 3 budget refusals) with an owner-configurable
  daily ceiling (default `$0.25/day`, `<= $25.00` sanity cap) is completely
  separate from Wave 4's System 2 ledger (`src/llm/ledger.py` and
  `src/llm/service.py` remain untouched).
- **Calibration harness & locked `1.0×` sizing gate (`src/system1/calibration.py`,
  `src/system1/sizing_gate.py`):** entry size modulation (`compute_entry_size_multiplier`)
  stays strictly locked at `1.0×` (and exits are never modulated) until an
  out-of-sample `CalibrationReport` passes all 6 gate criteria (`n >= 200`,
  `out_of_sample == True` with disjoint `train_window[1] <= eval_window[0]`,
  `brier_skill > 0`, 10-bin `ece <= 0.10`, `coverage >= 0.70`, day-blocked 95%
  bootstrap `ci_low > 0`) and is fresh (`<= 30` days, non-future) and matched to
  `(rubric_id, model_id)`.
- **Kill switch & shadow-mode default (`src/system1/kill_switch.py`):**
  `FINANCEBOT_SYSTEM1_ENABLED=false` by default. Setting
  `FINANCEBOT_SYSTEM1_KILL_SWITCH=true`, creating `models/system1_kill`, a ledger
  `SYSTEM1_HALT`, protocol drift, or 3 consecutive schema errors immediately
  reverts behavior byte-identically to the deterministic path with 0 System 1 calls.
- **Honest `RD-04` / `RD-06` evaluation (`src/system1/eval_rd04_rd06.py`,
  `ops/run_w5_system1_eval.py`):** a single manual capped capture (`<= $0.08`,
  throwaway temp ledger leaving zero `*.db` files in the repo) recorded 48 live
  synthetic-corpus calls (`$0.00023260` total spend, `1.0000` schema validity,
  275 ms p50 / 301 ms p95 local latency) in `tests/system1/fixtures/w5_system1_snapshot.json`.
  Both `artifacts/research/RD-04-system1-edge.md` and
  `artifacts/research/RD-06-system1-models.md` honestly report **`inconclusive`**
  (`not calibrated; n < 200 live out-of-sample; size multiplier locked at 1.0×;
  FINANCEBOT_SYSTEM1_ENABLED=false`).

### System 1 inspection commands

```bash
# Calibration progress (strictly read-only; never creates or mutates a store)
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m src.system1.calibration --status --store-path models/system1_calibration.jsonl

# Separate owner-configurable System 1 ledger report (default $0.25/day; records no spend; initializes empty DB if absent; Wave 4 System 2 ledger untouched)
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -c "from datetime import datetime, timezone; from src.system1.ledger import SystemOneBudgetLedger; import config, json; print(json.dumps(SystemOneBudgetLedger(config.SYSTEM1_LEDGER_PATH, daily_limit_usd=config.SYSTEM1_DAILY_BUDGET_USD).daily_report(datetime.now(timezone.utc).date()), indent=2, default=str))"
```

`/opt/financebot` remains untouched on the verified Wave 2 paper build;
Wave 5 runs in the dev tree until an owner-authorized deploy.

## Wave 6 — Paper-Only Venue Tracks, Final 4-Way Ablation & Go/No-Go Decision Gate (`FBOT-08`, `FBOT-09`, completes `FBOT-07`)

Lean Wave 6 (`specs/WAVE-6-polymarket-and-hyperliquid.md`, `SPEC-W6-01`..`SPEC-W6-05`,
owner-approved `D-035`) delivers two evidence-gated **paper-only** venue tracks in
`src/venues/`, completes the honest four-way causal ablation (`V0`..`V3`), and wires
the pre-registered forward-paper evaluator + pure no-override go/no-go decision gate
into `ops/deploy_gate.py`:

- **Polymarket paper/calibration gym (`src/venues/polymarket_paper.py`, `src/venues/scoring.py`, `SPEC-W6-01`):**
  - **Blind estimate before odds:** `PolymarketPaperEngine.estimate_blind(...)`
    persists `BlindEstimate` (`odds_seen=False`) to an append-only, hash-chained,
    `fsync`ed JSONL log strictly before `on_book(...)` may inspect any market book
    (`decided_at < snapshot.received_at`). Ambiguous resolution rules are refused;
    tampering with the blind log raises on reload.
  - **Unit-clean depth-walked execution cost:** `depth_walked_cost(...)` explicitly
    sorts `asks` ascending and `bids` descending (working around Polymarket's
    verified worst-to-best API order), separates dollars (`notional_usd`) from
    binary contracts (`contracts = notional_usd / vwap`), supports complementary
    `NO` pricing (`1.0 - bid_price`), visible depth cap (`max_depth_pct=0.20`),
    linear `fee_bps` and verified quadratic taker fees
    (`taker_fee_rate * contracts * vwap * (1 - vwap)`), plus `execution_buffer_usd`.
  - **Conservative edge + fractional binary Kelly:** `authorize_trade(...)` requires
    positive surplus using conservative lower bound `p_L` after all-in per-contract
    cost, margin, and amortized `intel_cost_usd`, sizes via fractional binary Kelly
    (`f* = (p_L - c) / (1 - c)`), enforces `max_market_pct`, `max_cluster_pct`,
    `min_position_pct`, and never rounds contracts up.
  - **Append-only SQLite scoring ledger (`PolymarketScoringLedger`):** scores every
    resolved contract idempotently on Brier score, log-loss, Brier skill vs. market
    baseline, and net paper PnL (with `MIN_CONTRACTS_FOR_CLAIM = 30`; below 30
    emits `"insufficient_evidence"`).
- **Hyperliquid read-only collector, funding arb & maker breakouts (`src/venues/hyperliquid_paper.py`, `SPEC-W6-02`):**
  - **Pure-stdlib read-only mainnet collector (`HyperliquidReadOnlyCollector`):**
    uses `urllib.request` strictly allow-listed to `POST https://api.hyperliquid.xyz/info`
    and `type in {"metaAndAssetCtxs", "l2Book", "fundingHistory"}` (verified live
    `2026-12-06T09:07:58Z`, zero keys, `$0.00`; zero `hyperliquid-python-sdk`, zero
    `Exchange` client). Preserves verbatim UTC `exchange_ts`/`received_at` and Wave 3
    `clock_skew_seconds`/`clock_skew_flagged` semantics.
  - **Delta-neutral funding-rate arbitrage (`plan_funding_arb`, `simulate_funding_arb`):**
    Long Spot + Short Perp (`delta == 0` within `1e-9`) with signed entry basis drag,
    annualized net hurdle vs. round-trip fees + basis convergence, isolated-margin
    liquidation price + buffer checks, hourly funding accrual, and immediate
    liquidation termination on breach.
  - **Maker-limit multi-day breakouts (`plan_maker_breakout`, `simulate_maker_breakout`):**
    models verified Tier-0 `1.5 bps` maker fees by default and explicit `1.0 bp`
    target-tier parameterization, multi-day hourly funding cost, refusal of taker
    fallback unless explicitly enabled and re-checked at `4.5 bps`, and explicit
    `"touch"` vs. `"trade_through"` adverse-selection fill modes.
- **Paper-only zero-real-money structural guarantees:** AST, `dir()`, URL allow-list,
  and repository grep guards verify `src/venues/` and `ops/final_decision.py` contain
  zero signing libraries, private key loaders, `Exchange` clients, or order/write
  endpoints (`FINANCEBOT_PAPER=true` stays; flipping it cannot activate a live path
  because none exists).
- **Final four-way causal ablation (`src/venues/final_ablation.py`, `SPEC-W6-03`):**
  wraps Wave 2 `src/ablation.py` + `src/replay.py` so `V0`, `V1`, `V2`, and `V3`
  run on the identical window, symbol set, ONE shared `CostModel` instance, and
  `seed=42`. `V3` inspects `V3ComponentGates` honestly: with Wave 5 System 1
  uncalibrated (`system1_calibrated=False`), `"system1"` is explicitly listed in
  `excluded_components` (`system1_multiplier=1.0`) — `V3` is never fabricated as
  "all features on". Emits paired day-blocked bootstrap 95% CIs (`V1_vs_V0`,
  `V2_vs_V1`, `V3_vs_V2`), separated `SGOV` carry, `ai_spend_usd`, `venue_fees_usd`,
  `MIN_TRADES_FOR_CLAIM = 100` (`significance="insufficient_evidence"` below 100),
  deterministic `reproducibility_sha256`, `"what_remains_unproven"`, and full
  `ops/deploy_gate.py` compatibility.
- **Pre-registered forward-paper evaluator & pure no-override decision gate (`src/venues/forward_paper.py`, `ops/final_decision.py`, `ops/deploy_gate.py`, `SPEC-W6-04`):**
  immutable `ForwardPaperPreRegistration` (`pre_reg_sha256`), read-only
  `AccountingLedger.open_readonly(...).trading_evidence()` integration separating
  equities alpha, `SGOV` carry, Polymarket paper PnL, and Hyperliquid paper PnL,
  and pure `evaluate_final_decision(...)` emitting strictly one of `PROMOTE`,
  `STAY_SOAK`, `KILL_CRITERIA`, or `BLOCKED` (rejecting `--force` with exit code `2`).
  Committed honest artifacts `artifacts/research/W6-forward-paper.md` and
  `artifacts/research/W6-decision.md` record **`0 / 100` live forward fills** and
  **`STAY_SOAK`** (never fabricated fills or profitability claims). `ops/deploy_gate.py`
  accepts an optional `--decision-record <path>` flag verifying matching `git_commit`,
  `ablation_report_sha256`, and non-blocking verdict (`PROMOTE` or `STAY_SOAK`).

### Wave 6 inspection & decision commands

```bash
# Run offline Wave 6 venue, final ablation, and forward-paper/decision test suite
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest tests/venues -q -p no:cacheprovider

# Inspect the pure read-only Wave 6 final decision CLI (--force is rejected with exit 2)
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python ops/final_decision.py --help

# Verify a candidate ablation report together with a Wave 6 decision record (read-only)
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python ops/deploy_gate.py \
  --report artifacts/ablation/latest/report.json \
  --decision-record artifacts/research/W6-decision.md
```

`/opt/financebot` remains untouched on the verified Wave 2 paper build;
Wave 6 runs in the dev tree until an owner-authorized deploy.

## Offensive Wave 7 — Small-Capital Multi-Venue Velocity Engine (`$1k–$5k`, `FBOT-10..14`, `RD-09..10`)

Offensive Wave 7 (`specs/WAVE-7-offensive-v16-profit-engine.md`, `SPEC-W7-01`..`SPEC-W7-06`,
owner-approved `D-037`) keeps **`FINANCEBOT_PAPER=true`** and AST zero-real-money guards
100% intact across all `src/venues/` modules while unblocking verified live-execution bugs,
activating the full multi-venue paper tournament across Polymarket, Kalshi, Hyperliquid, and
Alpaca, and staging the Wave 7B dual-latch live-adapter contract:

- **Plumbing Unblocks & `offensive_micro` Profile (`SPEC-W7-01`, `9e13614`):** fixes margin/paper
  withdrawable cash & scoped `models/account_ledger.{paper|live}.db` paths (`src/broker.py`),
  500-order `GetOrdersRequest` pagination, `run_dual()` `resolve_risk_policy()` wiring, unclamped
  `reduce_only=True` exits, `CRYPTO_SPOT_EXECUTION_ENABLED=False` enforcement, XNYS calendar
  session-hours staleness (`stale -> FREEZE_NEW_ENTRIES`, never blind `LIQUIDATE_ONLY`),
  `estimate_covariance()` `* 252.0` annualization, proportional long-only `_apply_exposure_caps()`,
  `MACRO_HEDGE_OVERLAY_ENABLED` gate, equity-only `_classify_regime()`, once-per-trade net-edge
  hurdle (`15 bps + 1.5 bps/day`), `fcntl.flock` PIT `records.jsonl` persistence, historical FRED
  `backfill_mode`, and `offensive_micro` hard caps (`min(0.25 * equity, $1,250)` + `-6%`/`-10%`/
  `-12%`/`-18%`/`-25%` drawdown ladder).
- **Polymarket + Kalshi Velocity Printer (`SPEC-W7-02`, `c53ce1e`):** durable SQLite `_positions`,
  `FINANCEBOT_POLYMARKET_VENUE_PROFILE` (`polymarket_global` vs `polymarket_us`), strict
  `trade_through` maker fills (`src/venues/polymarket_paper.py`), read-only `src/venues/kalshi_paper.py`
  (`ceil_cent` quadratic fees), NegRisk / monotonicity / 3-way equivalence-gated Poly↔Kalshi parity
  arb (`src/venues/pm_arb_scanner.py`), and resolution-lag sniper (`E3`), blind-Kelly (`E4`), and
  shadow-only maker quoting (`E5`) (`src/venues/pm_velocity_engine.py`).
- **Hyperliquid Spot+Perp Carry & Carry-Aligned TSMOM (`SPEC-W7-03`, `d2f2c68`):** `fundingHistory`
  24h/72h EMA & 14d OI z-score + native HL spot-perp universe selector (`src/venues/hyperliquid_paper.py`),
  delta-neutral Spot+Perp Carry (`2A`), anti-crowding vol-targeted TSMOM with taker-costed `3× ATR_14`
  stops (`2B`), and strictly `0%` live-eligible shadow-only alt carry/squeeze (`2C`) (`src/venues/hl_offensive_engine.py`).
- **Alpaca Concentrated Catalyst Engine & Validation Floor (`SPEC-W7-04`, `453c1e5`):** deterministic
  `load_sec_cik_ontology()` (`src/intel/ontology.py`, preserving `PSQ`/`PSQH` & `AMBIGUOUS_TICKERS`),
  PIT-strict `src/catalyst_scanner.py` (`$300M–$10B`, hard-ban `TLT/IEF/LQD/HYG` & inverse ETFs,
  S1 Form 4 clusters, S2 PEAD + fractional `day` marketable limit `ask + 5 bps`, S3 material 8-K
  `1.01/2.01/5.02`, `reduce_only=True` exits), signed Intel v2 + System 1 features (`src/intel/service.py`),
  concentrated offensive catalyst allocation (`src/strategist.py`, `4–5`/`6–8` slots, `0.25` max weight &
  vol target, `SGOV` residual-only), and rule **G8** positive-expectancy OOS floor in
  `src/validation.py::assert_validation_gate()` (`allow_negative_oos=False` default).
- **Active AI Offense Stack (`SPEC-W7-05`, `dd72392`):** Wave 3 `IntelEvent` `_gate_passed()` fix,
  signed System 1 rubrics (`catalyst_direction`, `pm_resolution_signal`, `crypto_crowding_regime`,
  `resolution_equivalence`) + `signed_conviction_score()` + Bayesian unlock (`n >= 60` paper / `n >= 100`
  live), refreshed router catalog with 7-day expiry warning + `$0-cost configured Tier-B role` `pm_forecaster` /
  `pm_rule_auditor` (`30/day`), signed `DigestBrief` with `>= 1024`-token cacheable prefix, and
  `$0.15/day` runtime default + equity-scaled soft governor + Day-60 `> 10%` ROI demotion.
- **Cross-Venue Capital Router, Wave 7B Contract, Tournament & Graduation Gate (`SPEC-W7-06`, `2af95af`):**
  - `src/capital_router.py`: equity-tier splits (`$1k` / `$2.5k` / `$5k` / `$15k+`, `SGOV` buffer at
    `>= $25k`), `clip(exp(2*g_hat_28d), 0.5, 1.5)` tilt, 14d fillable-depth capacity clip, `[0.7, 1.2]`
    Dual-Horizon regime throttle, hard venue caps (`PM <= 60%`, `HL <= 45%`, `Alpaca <= 50%`), and
    `-30%` single-sleeve shadow demotion.
  - `src/venues/live/__init__.py`: AST-pure abstract `BaseLiveAdapter` + mandatory fail-closed dual-latch
    `verify_live_arm()` requiring BOTH `FINANCEBOT_LIVE_<VENUE>_ARMED=true` AND owner-written
    `models/live_arm/<engine>.json` matching a verified `GRADUATE_LIVE` receipt hash from
    `ops/graduation_gate.py`.
  - `ops/offensive_tournament.py` & `ops/graduation_gate.py`: read-only `?mode=ro` SQLite tournament
    scorecard CLI (`--once` / `--loop`) and independent 5-engine graduation gate (`1A`, `1B`, `2A`, `2B`,
    `3` → `GRADUATE_LIVE` / `CONTINUE_PAPER` / `KILL_AND_REBUILD`, `--force` refused with exit `2`).
  - `deploy/financebot-venues.service` & `ops/watchdog.py`: 24/7 read-only tournament unit (`systemd-analyze
    verify` clean) with opt-in stdlib-only watchdog monitoring (`--check-venues` /
    `FINANCEBOT_WATCHDOG_CHECK_VENUES=true`).
- **Live Dual-Engine Refresh, Curator Resilience & Honest V16 Health Surfacing (`SPEC-W7-06h`, `SPEC-W7-06i`):**
  - `src/broker.py::Broker.get_market_snapshots()`, `src/tactical_executor.py`, `run_bot.py`: batched fail-closed
    Alpaca snapshot refresh on every live dual-engine pass (opt-in `live_market_data_refresh=True` in `run_dual()`,
    default `False` in offline tests) populating live intraday `bid`/`ask`/`close` PIT records without contaminating
    daily series, atomically updating `models/live_market_snapshot.json`, throttling `records.jsonl` persistence, and
    emitting honest per-pass `[loop]` and `[telemetry]` watchdog heartbeats.
  - `src/llm/models.py`, `src/llm/client.py`, `src/llm/service.py`, `src/news.py`: empty HTTP 200 OpenRouter replies
    mark `retryable=False, fallback_eligible=True` so curator/strategist routes fall back cleanly to the next owner-configured fallback model
    without burning retries (while HTTP 400/401/403 still halt), and `POLICY_FEEDS` uses live Fed, BLS Latest, and SEC
    RSS feeds.
  - `ops/venues_paper_runner.py`, `src/dashboard_v16_data.py`, `dashboard_v16.py`: per-cycle vs cumulative venue error
    counters, read-only oneshot `systemctl show` verdicts for `financebot-watchdog.service`, `financebot-curate.service`,
    and `financebot-sentiment.service`, live stock price freshness tracking, and a top-of-page plain-English Operational
    Health Alert Banner.
- **V16 Dashboard & Scorecard Data-Accuracy Audit Fixes (`SPEC-W7-06j`):**
  - `ops/offensive_tournament.py`: resolves canonical `llm_budget_ledger.db`, `system1_budget_ledger.db`, and populated
    scoped `account_ledger.paper-*.db` (with legacy fallbacks), plus deterministic `latest_budget_day` /
    `latest_day_spent_usd` / `daily_limit_usd` extraction.
  - `src/dashboard_v16_data.py` & `dashboard_v16.py`: real daily AI spend vs. ledger cap with 4-decimal sub-dollar
    formatting, closed/dust (`<= 1e-4`) stock position filtering, full-file Polymarket question lookup beyond the 50-row
    diary tail, Hyperliquid position `FUNDING`/`FEES` columns, 24h equity delta, and exact `snap_age + freshest`
    freshness math with closed-market support.
- **V16 Dashboard Live News Query Pipeline Health (`SPEC-W7-06m`):**
  - `src/dashboard_v16_data.py` & `dashboard_v16.py`: strictly read-only probe of `models/live_news_status.json`,
    `data/feature_store/{news,live_headlines}.jsonl`, `models/intel_store.db` (`?mode=ro`), `models/pm_ai_estimates_cache.json`,
    and `financebot-intel.{timer,service}` — surfacing a masthead status pill, 6th KPI cell (`LIVE NEWS PIPELINE`),
    Operational Health Banner alerts (stale > 30m / unhealthy / empty store / collector failed), and Tab `05D` per-source
    feed table + recent live headlines preview (documented in `DASHBOARD_MANUAL.md`).

### Wave 7 Full-Wiring & Live-Data Completion (`SPEC-W7-07a`..`SPEC-W7-07g`)

Six landed dev stages complete Wave 7 full-wiring (dev `/root/financeBot`):

- **Stage 1 (`SPEC-W7-07b`):** unlocked the artificial cages — owner
  `/etc/financebot.env` authority for universe size, slots, risk sizing,
  optional virtual equity, and owner-configured daily AI budgets (defaults
  `$2.00/day` System 2 / `$0.25/day` System 1; role-based routing via
  `config.py` / `src/llm/router.py` / `src/system1/client.py`, `BANNED_MODELS`
  per `D-033`).
- **Stage 2 (`SPEC-W7-07c`):** fixed the `news.jsonl` merge, live scoped-ledger
  `SGOV` sweep, and hardened the watchdog/systemd units.
- **Stage 3 (`SPEC-W7-07d`/`07d2`):** dynamic market-wide US stock discovery,
  SEC/Form 4 fixes, and live `run_dual()` wiring; new live read-only suite
  `tests/test_live_venues_and_broker_readonly.py`.
- **Stage 4 (`SPEC-W7-07e`):** broad Polymarket/Kalshi/Hyperliquid wiring across
  engines `1A`/`1B`/`2A`/`2B`/`2C`/`3` with auto-discovered replays.
- **Stage 5 (`SPEC-W7-07f`):** System 1 fast checker, S2/S3 catalyst verdicts,
  live capital router, and `AgyClient` fast-check.
- **Stage 6 (`SPEC-W7-07g`):** Polymarket/Kalshi default-transport header fix
  (`_default_http_get` explicit `User-Agent`/`Accept` over `GET`), all-8-FRED
  live verification, Polymarket `prices-history`/`fee-rate`, capped OpenRouter
  sentiment + curator, and the Rule #10/Dual-Latch/systemd read-only audit.

Dual-layer testing is mandatory: fast offline mocked-order unit tests **plus**
real-internet read-only suites (`tests/test_live_news_pipeline.py` +
`tests/test_live_venues_and_broker_readonly.py`, order writes 100% mocked/blocked).
`$0` real money stays behind Dual-Latch (`FINANCEBOT_PAPER=true`, `DISARMED`)
while `/opt/financebot` waits for owner-authorized deploy.

### Wave 7 inspection & tournament commands

```bash
# Run paper-only multi-venue collector/runner once on deterministic offline fixtures (SPEC-W7-06b)
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python ops/venues_paper_runner.py --once --dry-run-fixtures

# Run causal historical replays for Engine 2B (HL TSMOM) & Engine 3 (Alpaca Catalysts) (SPEC-W7-06c)
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python ops/run_w7_replays.py --synthetic-fixture

# Run read-only multi-venue tournament scorecard once (never creates/mutates *.db)
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python ops/offensive_tournament.py --once

# Run independent per-engine graduation gate (--force is rejected with exit 2)
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python ops/graduation_gate.py --help

# Run watchdog with opt-in financebot-venues.service liveness monitoring
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python ops/watchdog.py --once --check-venues

# Launch strictly read-only Wave 7 V16 Interactive Command Center (port 8501, SPEC-W7-06g)
.venv/bin/streamlit run dashboard_v16.py --server.port 8501 --server.headless true
```

`/opt/financebot` remains paused and untouched post `D-036`; Wave 7 is closed **6/6 PASS** @ `1bb1b60`
(`2,724/2,724` offline tests green) in paper-pure mode and runs in the dev tree until an explicit owner
deploy authorization.

## Dual-Horizon Engine (additive, opt-in)

A second, additive engine layers a **slow interday Strategist** and a **fast
intraday Executor** on top of the legacy loop. Every legacy contract above is
preserved. The safe/default deployment path remains legacy:

    python run_bot.py                 # FINANCEBOT_ENGINE or legacy
    python run_bot.py --engine legacy # explicit legacy engine

Dual execution now has a production boot path:

    python build_feature_store.py     # 1. populate + persist the PIT store
    python train_dual.py              # 2. train + register expected_return model
    python run_bot.py --engine dual   # 3. boots only if step 1 succeeded

`run_dual()` hydrates the persisted point-in-time store from disk and still
exits with `SystemExit(1)` when it is empty -- it refuses to trade on nothing.
Before a `Broker` object exists it also runs the **live startup contract**
(`src/startup_contract.py`, below): the required model role must be registered
and loadable, and enough of the universe must have a fresh price plus a complete
interday feature row. A missing model or a half-blind book aborts with a remedy
message (`python build_feature_store.py`, `python train_dual.py`) and
`SystemExit(1)`, while no capital is reachable.

### Political-economical data pipeline (new)

The strategic layer consumes long-horizon macro/filing state through the same
anti-lookahead boundary as everything else:

                      ┌────────────────────────────────────────┐
     FRED (keyless) ──►│ src/macro.py connectors                │
     BLS  (optional)──►│ vintage-safe available_at per series   │──► PointInTimeRecord
     SEC EDGAR     ───►│ rate-limited, fail-closed, mockable    │         │
                      └────────────────────────────────────────┘         ▼
                                        Alpaca daily closes ──► data/feature_store/
                                                                    records.jsonl

- `FredConnector` pulls rates (`US3M/US2Y/US5Y/US10Y` yields), CPI and fed
  funds from the keyless `fredgraph.csv` endpoint. Each series carries a
  **conservative publication lag** (`config.FRED_SERIES`) and every record is
  stamped

      available_at = max(observation_date + publication_lag, retrieved_at)

  Both halves of that `max()` are load-bearing:

  - `observation_date + publication_lag` is the earliest moment the value could
    officially exist (no look-ahead), and
  - `retrieved_at` is when *we* actually fetched it. A fetch that happens
    **later** than the official lag cannot pretend the value was knowable
    earlier -- we simply did not have it, so stamping the earlier official date
    would fabricate back-history that no decision could have used.

  `fredgraph.csv` serves current-vintage (already revised) values, so
  lag-only arithmetic would also let a revision leak backward into features.
  `retrieved_at` is an explicit per-fetch stamp (injectable for deterministic
  tests) defaulting to connector construction time, and is always normalized to
  timezone-aware UTC (a naive stamp is treated as UTC, documented). A
  `retrieved_at` before `event_time` (clock skew / fixture error) still cannot
  produce `available_at < event_time + lag`; it logs a WARN. `lag_days = 0`
  collapses to `max(event_time, retrieved_at)`.
- `BlsConnector` posts to BLS public API v2/v1 (key optional via env,
  series map empty by default) and applies the same
  `max(event_time + lag, retrieved_at)` rule.
- **Macro revision IDs are vintage-safe**:
  `{series_id}:{event_time.isoformat()}:{available_at.isoformat()}:{value_sha1}`
  (`src/macro.py::_revision_id` + `_vintage_tag`; the trailing SHA-1 of the
  value disambiguates two fetches that share an `available_at` stamp). Because
  the store key includes `revision_id`, a revised value for the same observation
  **appends a new vintage** instead of overwriting the old one. Ingestion dedupes
  only identical `(event_time, revision_id)` pairs -- it never keeps "the latest
  row per observation" -- so an earlier vintage's `available_at` is unchanged by
  a later fetch, and an as-of query returns the vintage that was really
  available at the decision time.
- `SecEdgarConnector` maps tickers -> CIK via `company_tickers.json`, then
  emits records for tracked forms (10-K/10-Q/8-K/...). It prefers the SEC
  **`acceptanceDateTime`** over `filingDate`: `event_time = acceptance_time`,
  `available_at = acceptance_time` (that is the moment the filing became
  public), `revision_id = accession_number`. Only when `acceptanceDateTime` is
  missing or malformed (WARN logged, never a crash) does it fall back to
  `filing_date` at 00:00Z plus the conservative post-close lag -- never to a
  bare filing date.
- Every connector wraps its transport in strict try/except and degrades to
  captured errors -- never raises into research or live loops. Alpaca
  connectors use batched multi-symbol requests with adaptive rate-limit
  header / HTTP 429 exponential backoff; keyless SEC/FRED feeds keep polite
  `API_CALL_DELAY_SECONDS` delays. HTTP + sleep are injected seams for
  offline mocked-order tests, **plus** mandatory `@pytest.mark.live_data`
  real-internet read-only tests (all order-submission/cancel endpoints 100%
  mocked/blocked).

The interday snapshot now also emits `cpi_yoy`, `cpi_yoy_chg_3m`,
`unemployment`, `unemployment_chg_3m`, and `fed_funds_rate` (with automatic
missing indicators when absent), feeding the regime classifier below.

### Max-Sharpe core construction (new)

`InterdayStrategist.optimize_core_portfolio()` now builds the core book with a
deterministic **long-only max-Sharpe (tangency) construction**
(`max_sharpe_weights()`): seed `w ∝ pinv(Σ)μ` restricted to μ > 0, refined by a
fixed number of projected-gradient steps on `μᵀw / sqrt(wᵀΣw)`. Degenerate
inputs fall back to the legacy inverse-volatility heuristic automatically
(`USE_MAX_SHARPE_CORE` toggles this). Downstream safety is unchanged: vol-target
scaling, symbol/gross/net caps, turnover smoothing, and the hard per-order
`MAX_POSITION_SIZE` clamp all still apply after optimization.

### Macro-aware regime classifier (new)

`predict_regime()` keeps its legacy vol/drawdown ladder and adds two
political-economical triggers when the macro columns exist:

    crisis            drawdown <= -20%                     (legacy)
    liquidity_stress  vol_63 >= 35%                        (legacy)
    inflation_shock   cpi_yoy >= 4% AND rising (+0.2pp/3m) (new)
    growth_slowdown   drawdown <= -10% OR inverted 10y-2y  (extended)
    risk_on           otherwise

### Topology

                     ┌────────────────────────────┐
                     │ src/data.py                │
                     │ PIT store + feature engine │
                     └──────────────┬─────────────┘
                       interday / intraday snapshots
          ┌─────────────────────────┴─────────────────────────┐
    ┌─────▼──────────────┐                        ┌────────────▼───────────┐
    │ src/strategist.py  │  daily allocation ───► │ src/tactical_executor.py│
    │ Interday Strategist│  matrix + envelopes    │ Intraday Executor       │
    └─────┬──────────────┘                        └────────────┬───────────┘
          │ target weights, hedge ratios, envelopes            │ order intents
          │                                        ┌────────────▼───────────┐
          │                                        │ src/portfolio_manager.py│
          │                                        │ fills + FIFO reconcile  │
          │                                        └────────────┬───────────┘
          └───────────────────────┬────────────────────────────┘
                                  │ risk metrics
                         ┌────────▼──────────┐
                         │ src/guardrails.py │
                         │ Risk state machine│
                         └───────────────────┘

- **`src/strategist.py`** decides *structural* exposure once per day.
- **`src/tactical_executor.py`** times execution *inside* that exposure.
- **`src/portfolio_manager.py`** owns broker truth, fills, and FIFO.
- **`src/guardrails.py`** decides what actions are legal at every moment.

### Point-in-Time (PIT) data rules

`src/data.py` gains a `PointInTimeFeatureStore`, the anti-lookahead boundary:

- Every record carries `event_time` (when it happened) and `available_at` (when
  we could first know it). Every query enforces `available_at <= as_of`.
- Macro revisions are vintage-safe: the latest vintage *available as of* the
  decision time is used, never a future revision.
- Absent fields become explicit `<field>_missing` indicators; values are never
  backfilled from the future.
- News is folded into a time-decayed state via `build_news_embedding_state()`:
  `exp(-(t - available_at)/τ)`-weighted embedding direction + `log1p(mass)`
  intensity, τ = `NEWS_TAU_DAYS`.
- `build_interday_snapshot()` emits daily strategic features (multi-horizon
  returns/vol, drawdown, yield-curve level/slope/curvature, filing age, news
  intensity); `build_intraday_snapshot()` emits execution-timing features
  (1m/5m returns, realized vol, VWAP distance, spread bps, order-flow).

### Leakage-safe panel validation

`src/validation.py` adds `make_temporal_group_folds()`,
`walk_forward_validate_panel()`, and `build_forward_return_labels()`. Folds split
all symbols by **calendar time** (not row index) with an embargo that must cover
the max label horizon, killing cross-asset and label-overlap leakage. Metrics are
strategy-aware: rank IC, hit-rate, turnover, cost-adjusted PnL, net Sharpe, max
drawdown, plus explicit `leakage_checks`. Legacy `walk_forward_validate()` stays.

The legacy single-symbol harness now has a calendar-aware sibling:
`calendar_walk_forward_validate(x, y, timestamps, n_splits, embargo_bars)`
sorts rows by decision timestamp before cutting folds and purges the last
`embargo_bars` training rows, so a stacked multi-symbol frame can never leak a
late symbol into an early fold's training set. `train.py` uses this path.

### Portfolio-level Sharpe

`src/analytics.py` exposes `portfolio_sharpe(equity, periods_per_year=252,
risk_free_rate=0.0)` and `sharpe_from_returns(returns, ...)`: annualized Sharpe
from **marked account equity** (or an explicit periodic return series), so idle
cash and time between trades are accounted for. Undefined ratios (fewer than 2
observations, zero variance) return `0.0` rather than a misleading number.

The pre-existing `compute_metrics()["sharpe"]` is a **trade-level** mean/std
ratio over realized per-trade PnL. It is kept for backward compatibility, is
not annualized, and must not be compared against a benchmark Sharpe.

### Honest portfolio replay (`src/replay.py`)

`replay_portfolio(bars_by_symbol, targets, ...)` replays a target-weight schedule
across a multi-symbol bar panel with the three properties the legacy
`backtest.py::simulate` path lacks:

- **Next-bar execution.** A target decided on bar `t` fills at bar `t+1`'s open.
  The final decision row therefore never trades. Filling at the signal bar's own
  close, as the legacy simulator does, books a price that was not tradable when
  the decision was made.
- **Explicit costs.** `CostModel(commission_bps, slippage_bps)` charges commission
  on traded notional and moves the fill price against the trade (buys pay up,
  sells receive less). `round_trip_bps` is `2 * (commission + slippage)`. The
  default is zero cost -- realism is opt-in, never silently assumed.
- **Portfolio returns, not trade dollars.** Equity is marked to market every bar,
  including idle days and open positions, and Sharpe comes from that series via
  `src.analytics.sharpe_from_returns`. `periods_per_year` is explicit (252 for
  daily equity bars, 365 for daily crypto bars, `252 * 6.5` for hourly equity
  bars); zero-exposure bars are kept, because dropping them inflates Sharpe.

`max_gross_exposure` (default 1.0) scales weights down proportionally, so the
replay can never lever up. Symbols with no price printed on the execution bar
are skipped instead of filled at a stale price. `constant_weight_targets()` is
the fixed-weight benchmark the strategy has to beat on identical costs.

Decision logic is intentionally absent from this module: callers pass a
`targets` frame (decision timestamp -> target weight per symbol), so one
target generator can drive both historical replay and live allocation.

Returned metrics: `observations`, `total_return`, `annualized_return`,
`annualized_volatility`, `sharpe`, `max_drawdown` (negative fraction),
`final_equity`, `periods_per_year`, `total_costs`, `total_trades`.

### Model registry, estimator types & evidence grade

`src/model_io.ModelRegistry` is an additive, role-keyed multi-model loader
(`legacy_direction`, `expected_return`, `regime`, `covariance`, `tactical`). It
reads `models/registry/registry.json`, enforces per-artifact feature-column order
at inference, and `verify()` fails fast if a required role is missing/invalid.
Legacy `load_model()` / `verify_model_artifacts()` / `LoadedModel` are untouched.

Every registry entry is a **typed** contract, not just a path:

```json
{
  "expected_return": {
    "model_path": "models/registry/expected_return.json",
    "feature_columns": ["..."],
    "horizon": "interday",
    "estimator_type": "regressor",
    "objective": "reg:squarederror",
    "evidence_grade": "performance",
    "validation": {"evidence_grade": "performance", "min_folds": 3},
    "trained_at": "2026-10-25T12:00:00+00:00"
  }
}
```

- `estimator_type` (`"regressor"` | `"classifier"`) + `objective` are
  **required**. Loading dispatches on them (`XGBRegressor` vs `XGBClassifier`),
  so an `expected_return` regressor can never be deserialized as a classifier
  (wrong objective, clipped/rounded outputs). A missing key is a
  `ModelArtifactError` naming the role, file and remedy -- never a silent
  default.
- `_ROLE_ESTIMATOR_CONTRACT` pins role -> estimator family (`expected_return`
  is a `regressor`; `up_direction`, `regime` and `tactical` are `classifier`s).
  `verify()` rejects a role/estimator mismatch, an empty `objective`, an
  `estimator_type` outside the allowed set, and any role absent from
  `_ROLE_ESTIMATOR_CONTRACT` (it refuses to assume an estimator type).
  `register()` and `save_registry_artifact()` write the same fields; the
  training helper infers them from the model object and raises when the model is
  ambiguous.
- Classifier roles surface P(class 1) from both `predict()` and
  `predict_proba()` (an `XGBClassifier.predict()` hard label destroys ranking
  signal); regressor outputs are never clipped.
- `evidence_grade` records how the artifact was validated:
  `"performance"` (cost-adjusted out-of-sample folds) or `"ic_only"`
  (out-of-sample IC/hit-rate evidence only). `save_registry_artifact()` refuses
  a non-`performance` artifact unless the caller passes `allow_ic_only=True`
  (defense in depth behind the training-side gate below).
- **No silent model fallback.** `config.ALLOW_MODEL_FALLBACK`
  (`ALLOW_MODEL_FALLBACK` / `FINANCEBOT_ALLOW_MODEL_FALLBACK`) defaults to
  **`false`**. With a registry present, a load/predict failure raises
  `ModelArtifactError` (or yields an all-`NaN` series after an ERROR log and a
  `model_failure_count` increment) so the edge gate refuses entries; the
  momentum heuristic is used only when `model_registry is None` **or** the flag
  was explicitly set, and that substitution is logged. A silent fallback is
  indistinguishable from an untrained bot, which is the failure this closes.

### Validation gate before fit/registration (`train_dual.py`)

No model is registered off a report nobody checked. After walk-forward
validation, `train_dual.py` calls
`src/validation.py::assert_validation_gate(report, min_folds=3,
min_performance_folds=2, accept_ic_only=False)` **before** `final.fit(...)` and
before `save_registry_artifact(...)`:

- `min_folds` is counted from `report.metrics_by_fold` (never from an
  inflatable `aggregate["folds"]`),
- every `leakage_checks` value must be literally `True` (`is True`) and the four
  decisive keys must be present,
- out-of-sample IC evidence must exist and every aggregate/fold metric must be
  finite,
- `aggregate["performance_folds"] >= min_performance_folds`.

Any failure raises `ValidationGateError` and **nothing is fitted or
registered** -- zero folds, a failed leakage check, or NaN aggregate metrics can
no longer produce a "validated" deployable artifact. `--accept-ic-only` (or
`accept_ic_only=True`) bypasses only the cost-adjusted-performance-folds rule and
does so visibly: the gate returns `evidence_grade="ic_only"` and
`train_dual.py` stamps it into the registry entry, which
`save_registry_artifact()` then refuses without a second explicit opt-in.

### Live startup contract (`src/startup_contract.py`)

The dual engine must prove it can trade *before* any capital exists:

```python
REQUIRED_LIVE_MODEL_ROLES: tuple[str, ...] = ("expected_return",)
DETERMINISTIC_ROLE_CONTRACT: dict[str, str] = {
    "regime": "deterministic: src/strategist.py _classify_regime(features); no artifact",
}

verify_live_startup_contract(*, feature_store, model_registry, symbols, as_of)
    # -> StartupContractReport; raises StartupContractError on any problem
```

- `REQUIRED_LIVE_MODEL_ROLES` is the *only* artifact contract the live path
  depends on, because `train_dual.py` only ever registers `expected_return`.
  Demanding more would abort every live start.
- **`regime` is deterministic and requires no model artifact**: it is computed
  from the interday feature snapshot by
  `src/strategist.py::_classify_regime(features)` and declared explicitly in
  `DETERMINISTIC_ROLE_CONTRACT`, so it can be neither silently required (which
  would block startup) nor silently ignored (which would hide where the value
  comes from). A registry `regime` artifact, if present, is an advisory override
  that only tightens gross exposure.
- Thresholds (all in `config.py`): `MIN_PRICE_COVERAGE = 0.90`,
  `MIN_FEATURE_COVERAGE = 0.90`, `STARTUP_MAX_DATA_STALENESS_SECONDS =
  MAX_DATA_STALENESS_SECONDS` (900 s). Below either coverage floor the start
  aborts and lists the missing symbols -- the book is never traded half-blind.
- Coverage counts only records with `available_at <= as_of` **and**
  `age <= STARTUP_MAX_DATA_STALENESS_SECONDS`, so a historical record is never
  "fresh" merely because it exists (stale contributes 0.0, exactly like
  missing). Feature completeness ignores optional macro/SEC/news columns whose
  absence is already encoded in `<column>_missing` indicators.
- `TacticalExecutor.__init__` re-verifies the same required roles, so a direct
  (non-`run_bot`) construction cannot skip the contract.
- Remedy text names the exact commands: `python build_feature_store.py`,
  `python train_dual.py`, then `python run_bot.py --engine dual`.

### Allocation matrix schema

The strategist emits an `AllocationMatrix` (`as_of`, `regime`,
`covariance_version`, `feature_snapshot_id`, `diagnostics`, and per-symbol
`rows`). Each `TargetAllocation` row:

    symbol, target_weight, min_weight, max_weight, direction_bias,
    volatility_ceiling, rebalance_priority, hedge_for, hedge_ratio,
    expected_return, expected_volatility, horizon_days, as_of

`horizon_days` (default `DEFAULT_HORIZON_DAYS = 5`, validated `>= 1`) and `as_of`
are **required** -- they carry the horizon and vintage of `expected_return` into
the tactical edge gate, which fails closed when either is missing or stale.

Covariance is EWMA + shrinkage + PSD eigen-floored. Hedging is a min-variance
overlay (`h_raw = -Σ_HH⁻¹ Σ_HC w_C`) kept only if it clears
`MIN_HEDGE_EFFECTIVENESS`. Hedges no longer needed are emitted with
`target_weight = 0` so the executor exits them (orphaned-hedge fix).

### Fill-based logging & reconciliation

`src/portfolio_manager.py` is the only live writer of orders/fills/inventory.
Live PnL and FIFO lots derive from actual `BrokerFill` events — never requested
size or a stale bar close. Fills are idempotent by `fill_id`. Two new logs:

    orders_log.csv: submitted_at, client_order_id, broker_order_id, symbol, side,
                    requested_qty, order_type, limit_price, reduce_only, reason, status
    fills_log.csv:  filled_at, fill_id, broker_order_id, symbol, side, actual_qty,
                    actual_price, fees, realized_pnl, arrival_price, slippage_bps,
                    liquidity_flag

`reconcile_with_broker()` diffs broker truth vs. internal FIFO and grades breaks
`none/minor/major`; a major break escalates the risk state. `src/broker.py`
now implements the full dual-engine adapter contract: account equity/cash,
broker-truth positions, latest prices, recent fill activities, order-intent
submission with `client_order_id`, open-order counts, kill-switch cancels,
and API health/error-rate telemetry. Legacy `src/trade_log.py` remains a
shim for existing tests and the dashboard.

### Hedge pair lifecycle (unwind / rotation)

Active Pivot hedges used to lack an exit policy beyond their own sell signal,
so a hedge could linger indefinitely. Pivot origins are now persisted
(`models/hedge_pairs.json`: `pairs`, persistent `origins`, `transitions`):

- **Unwind** — holding hedge H for target T while T regains a legitimate
  direct buy (P≥`BUY_THRESHOLD` AND sentiment passes) sells H and clears the
  pair (`[pivot-unwind]`).
- **Rotation** — holding target T that was ever pivot-expressed while its own
  signal stays ≥BUY but today's card is explicitly bad (<`SENTIMENT_MIN_SCORE`)
  sells T (`[pair-rotate]`); the hedge leg is re-entered next pass by the
  normal pivot path.

Both transitions are one reduction each — entries always reuse the existing
direct/pivot paths on later passes, so no same-pass sell/rebuy races with the
position-count gates. Sentiment-driven transitions run at most once per
calendar day per symbol (mood-card jitter dampener); model-driven exits are
uncapped. Night behavior: equity-leg trades wait for RTH as usual.

The generator also hardens against malformed LLM JSON: strict parse →
sanitize (trailing commas/smart quotes) → one self-correction re-prompt →
regex salvage of valid fragments. Failed outputs are logged head-first into
journald; yesterday's file survives total failure untouched.

### Weekly universe curator (research engine)

`curate_universe.py` (Sundays 22:00 UTC, `financebot-curate.timer`) decides
WHAT is tradable -- the missing half of the macro loop:

1. Quant screen over dynamic market-wide US equity discovery
   (`discover_candidates()` in `curate_universe.py`: Alpaca US equities +
   crypto + SEC Form 4 / 8-K catalyst tickers) with batched multi-symbol
   screening (liquidity $-volume, 20/60d momentum, vol, drawdown,
   corr-to-SPY) from 60d bars
2. FRED macro brief (curve level/slope, CPI YoY, policy rate)
3. Dated news corpus: Intel v2 features (`src/intel/`, primary sources +
   4-gate filter) as the default; per-symbol Google News RSS
   (`src/news.py`, stdlib XML, per-feed fail-closed) is retired behind
   `FINANCEBOT_LEGACY_NEWS_ENABLED=false` (`SPEC-W3-10`, `d973ac7`) -- the
   printed RSS step below survives only for forensic use with
   `legacy_enabled=True`, and Fed/Treasury/BLS policy feeds remain the
   primary-source policy leg
4. One role-based curator LLM call (owner-configured in `config.py` /
   `src/llm/router.py` / `/etc/financebot.env`, never a hardcoded model
   name) with an explicit epistemics frame: training data declared stale;
   provided dated headlines win; rationale must cite them
5. Deterministic post-validation -- candidate-pool membership, liquidity
   floor ($5M avg daily $vol), <=25 names per sector group, BTC/USD+ETH/USD
   force-included, truncated to `FINANCEBOT_CURATOR_TARGET_SIZE` (120)

Writes `active_universe.json` (schema v1) + `models/universe_rationale.json`
(macro note + per-name cited rationale). Fail-closed: any error keeps last
week's pool trading. Run manually with `--dry-run` to inspect a proposal.

Install alongside the other schedulers:

    sudo cp deploy/financebot-curate.{service,timer} /etc/systemd/system/
    sudo systemctl daemon-reload && sudo systemctl enable --now financebot-curate.timer


### The Gardener (continuous position sizing)

Every order and every holding is sized by merit instead of a flat allocation:

    notional = cap x conviction x mood x inverse-vol   (clamped 15%..100% of cap)

- **conviction**: P(up) 0.58 -> 0.60 ... 0.70+ -> 1.00 (pivot hedges: 0.75)
- **mood**: card 5 -> 0.80 ... 10 -> 1.00; missing -> 0.90
- **inverse-vol**: clamp(20% / realized-30d-vol, 0.33, 3.0) — jumpy toys get
  smaller pieces; calm toys reach the full cap

The Gardener re-evaluates every held position each pass and routes the
correction: TOP-UP undersized active targets, TRIM oversized ones (hedges
included — they are investments, judged on own merits), sweep crumbs after
deliberate exits. Full exits stay with their existing owners (sell signals,
strategist, rotation). Guards: ±25% rebalance band, 1h per-symbol cooldown,
$50 minimum trade; never exceeds the cap; degenerate inputs fall back to
flat. Every decision is logged with its full decomposition to
`models/sizing_log.csv` — the sized-vs-flat stats engine.

`FINANCEBOT_SIZING_MODE=conviction_vol|flat` (default conviction_vol);
knobs: `FINANCEBOT_RESIZE_COOLDOWN_SECONDS` etc.

### Fractionability & market-hours guards

Two execution-path guards close real-money gaps observed in paper soak:

- **Non-fractionable assets** (`broker.is_fractionable()`, cached per process):
  several inverse ETFs reject fractional quantities outright (Alpaca
  40310000). For such assets `_hardened_buy` sizes in WHOLE shares within the
  position cap, and skips cleanly (`non_fractionable_too_expensive`) when even
  one share exceeds it. Unknown fractionability falls back to legacy sizing.
- **Fractionability-aware hedge selection**: non-expressable candidates are
  excluded before correlation ranking (`select_hedge_asset(exclude=...)`) --
  the runner-up hedge is chosen instead of a guaranteed broker rejection.
  Exclusion is tier-aware: names return automatically at larger caps.
- **Closed-market hedge deferral** (`hedge_market_closed`): a Macro Hedge
  Overlay pivot into an equity-ETF hedge while the equity market is closed would
  queue a fill at stale reference prices. Such pivots are now deferred to the
  first post-open pass instead. Crypto-target processing itself remains 24/7.

### Daily sentiment pipeline (role-based model via OpenRouter)

`generate_sentiment.py` is the morning helper behind `daily_sentiment.json`.
Weekdays at 10:30 UTC (`deploy/financebot-sentiment.timer`) it:

1. Resolves the active universe,
2. Builds a compact momentum context per symbol (last close, 5d/20d return,
   annualized vol) from recent bars,
3. Makes ONE batched OpenAI-compatible chat call — role-based defaults from
   `config.py` / `src/llm/router.py` / `/etc/financebot.env`: `LLM_BASE_URL`
   (default `https://openrouter.ai/api/v1`), `LLM_MODEL` (owner-configured
   role model, never a hardcoded name), key from the env var named by
   `LLM_API_KEY_ENV` (default `OPENAI_API_KEY`) — requesting strict JSON
   `{ticker: {score 0-10, summary}}`,
4. Atomically writes `daily_sentiment.json` in the exact schema the loop reads.

Fail-closed: a missing API key or any LLM/parse error leaves yesterday's report
untouched and exits 1. Symbols omitted by the model are simply absent from the
report.

**Missing-score semantics**: `SENTIMENT_MISSING_IS_PASS=true` (env
`FINANCEBOT_SENTIMENT_MISSING_IS_PASS`, default true) treats an absent score as
NEUTRAL-PASS — trade the target normally. An explicit low score always
blocks/pivots regardless; only absence is neutral, never bad news. Set the flag
false to restore legacy pivot-on-missing behavior.

Install the scheduler alongside the trading service:

    sudo cp deploy/financebot-sentiment.{service,timer} /etc/systemd/system/
    sudo systemctl daemon-reload && sudo systemctl enable --now financebot-sentiment.timer

### Cash-account guards (T+1 settlement reality)

Paper trading never simulates settlement, but live cash accounts cannot reuse
sell proceeds until T+1. Two guards close that gap (both env-toggleable,
conservative by default):

- **Settled-funds gate** (`src/portfolio_manager.py`) -- every BUY must fit
  inside `get_withdrawable_cash()` (preference ladder:
  `cash_withdrawable` → `non_marginable_buying_power` → `cash`) minus unfilled
  buy commitments tracked in `models/portfolio_state.json`. Unknown funds fail
  closed for buys; sells/reductions are always exempt so de-risking is never
  blocked. Blocked orders are audited in `orders_log.csv` as
  `blocked_settled_cash`.
- **Turnover dampener** (`src/tactical_executor.py`) -- exposure-INCREASING
  order deltas are scaled to `TURNOVER_DAMPING_FACTOR` (0.25) of desired size
  and cooldown-limited to one increase per symbol per
  `SYMBOL_RETRADE_COOLDOWN_SECONDS` (900). Reductions/exits pass through
  untouched, always.

### Risk state machine

`src/guardrails.RiskStateMachine` adds graduated states —
`NORMAL → FREEZE_NEW_ENTRIES → REDUCE_RISK → LIQUIDATE_ONLY → KILL_PROCESS` —
driven by a drawdown ladder, exposure caps, data staleness, and reconciliation
breaks. It escalates immediately but recovers at most one level per evaluation
after a cooldown (never LIQUIDATE_ONLY → NORMAL directly). `is_order_allowed()`
enforces per-order permissions. Legacy `check_circuit_breaker()` still calls
`sys.exit(1)` on a 24h `DAILY_LOSS_LIMIT` breach.

**Corrupt risk state fails closed.** If `models/risk_state.json` cannot be read
or trusted — malformed JSON, a non-object payload, an unknown state enum, a
NaN/negative `high_watermark_equity`, an unparseable `quarantine_until`, or an
unreadable path — the machine enters `KILL_PROCESS`, sets an internal
`_state_corrupt` flag, logs `[risk] CORRUPT RISK STATE …` with the path and
reason, and **never overwrites the file** until an operator clears it (forensics
survive). No code path maps corruption to `NORMAL`/`FREEZE_NEW_ENTRIES`/
`REDUCE_RISK`.

Risk state schema is `schema_version: 2`:

```json
{
  "state": "KILL_PROCESS",
  "high_watermark_equity": 24750.0,
  "last_change_ts": "2026-10-26T13:00:00+00:00",
  "schema_version": 2,
  "equity_anchor": {"ts": "2026-10-24T12:00:00+00:00", "equity": 24850.0, "window_complete": true},
  "breaker": {
    "tripped_at": "2026-10-26T13:00:00+00:00",
    "trip_count": 2,
    "last_pnl": -1502.0,
    "last_limit": -750.0,
    "quarantine_until": "2026-11-03T13:00:00+00:00",
    "step_down_profile": "soak",
    "last_trip_window_start": "2026-10-25T13:00:00+00:00",
    "trip_reason": "rolling 24h PnL -1502.00 <= limit -750.00 (window_complete=True)"
  }
}
```

`last_pnl` is `null` — never a fabricated `0.0` — when the kill fired from a
non-PnL condition (drawdown, invalid model artifact, broker down) and the
rolling 24h PnL was genuinely unknown; `trip_reason` always records why the
breaker fired.

Writes are atomic (temp file + `fsync` + `os.replace`), so `kill -9` between loop
iterations leaves either the previous or the new complete file — never a
truncated one.

#### Durable circuit-breaker quarantine (`SPEC-W1-14`)

A trip used to cancel orders, log and `sys.exit(1)` with **no persisted state**,
so `Restart=on-failure` re-armed `growth_live` on every boot and the account
re-tripped in a loop (2026-10-14: 5 restarts × −$1,502 vs a −$750 limit). Now
`RiskStateMachine.record_breaker_trip()` writes the trip **before** the process
dies:

```
quarantine_seconds = min(BASE * MULTIPLIER ** (trip_count - 1), MAX)
BASE = 24h   MULTIPLIER = 2.0   MAX = 7d      (config.BREAKER_*)
```

| Consecutive trip | Quarantine |
|---|---|
| 1 | 24 h |
| 2 | 48 h |
| 3 | 96 h |
| 4+ | 7 d (cap) |

The persisted block keeps `last_pnl`, `last_limit` and `trip_reason` (forensics
survive journald rotation), and `trip_count` only resets via a valid operator
clear file or a full 7-day clean window.

Boot behaviour (`resolve_risk_policy()` runs before any `Broker()` is built, and
`run_bot.py::_gate_legacy_profile()` calls it too):

- **quarantine active** ⇒ a requested `growth_live`/`small_live` is **downgraded
to `soak`** ($5/order, −$10/day) with a loud `[risk] STEP-DOWN` log, and
  `FINANCEBOT_ALLOW_UNEARNED_PROMOTION` is explicitly logged as **ignored**.
  The persisted state stays `KILL_PROCESS`;
- **`trip_count >= 3`** inside the window and no valid `models/breaker_clear.json`
  ⇒ `SystemExit(1)` for **every** profile, including `soak` (`[risk] ABORT --
  breaker tripped >= 3 times ...`);
- **quarantine expired** (and `< 3` trips, or cleared) ⇒ `KILL_PROCESS` steps down
  to **`FREEZE_NEW_ENTRIES`** (never `NORMAL`) and a fresh promotion decision is
  required before new entries;
- a hand-edited softer `state` is escalated back to `KILL_PROCESS`, and a corrupt
  state file is copied to `<path>.corrupt.<ts>` before the trip is written, so the
trip is still durable while the forensics survive.

Operator reset (`models/breaker_clear.json`, never written by the bot):

```json
{"cleared_at": "<ISO-8601 with UTC offset, >= breaker.tripped_at>",
 "operator": "<name>", "reason": "<what was reviewed>"}
```

A rejected clear (missing/blank/unparseable/naive `cleared_at`, empty
`operator`/`reason`, non-object, invalid JSON, or `cleared_at < tripped_at`)
leaves the ladder intact and the `>= 3`-trip start refusal stands. A valid clear
resets `trip_count` to 0 and sets `FREEZE_NEW_ENTRIES` (never `NORMAL`); the file
is not deleted by the bot and becomes stale for the next trip. Full procedure and
drill: `OPERATIONS.md` §4b.

Wall-clock rollback (an NTP step backwards) never shortens a quarantine: the
scheduled duration is measured from the later of `tripped_at` and the state
file's mtime, and never below the persisted `quarantine_until`.

`verify_promotion_evidence()` fails on an active quarantine, on a required
operator clear, and on a rejected clear file; the promotion override flag does
not bypass any of them.

**True 24h rolling PnL.** `TacticalExecutor` no longer reports a since-inception
`realized + unrealized` snapshot as "rolling". It appends `{ts, equity}` samples
to `models/equity_curve.jsonl` (`config.EQUITY_CURVE_PATH`) on every pass and
computes:

```
anchor(now)        = equity sample with the greatest ts <= now - ROLLING_PNL_WINDOW_HOURS (24h)
rolling_pnl(now)   = equity_now - anchor(now).equity
window_complete    = anchor(now).ts <= now - 24h
```

The anchor is the **nearest-earlier** sample at/before the cutoff (not the
oldest retained sample), so pruning can never silently shorten the window; the
anchor sample is always retained and samples older than 25h are dropped
(`EQUITY_CURVE_MAX_SAMPLES = 288` caps the file). With 2h of history the window
is incomplete: the loss limit is still evaluated against the *partial* window
(never silently skipped), telemetry marks `window_incomplete=true`, and new
entries are denied until the window completes. With no history at all
(`rolling_pnl is None`) new entries are denied and `HALT_TRADING` may be raised —
`0.0` is never used as a stand-in for "unknown".

**The anchor has a second home.** Every pass mirrors the selected anchor into
the `equity_anchor` block (`{ts, equity, window_complete}`) of
`models/risk_state.json`, and the very first sample is seeded at `now` with
`window_complete: false` (an honest partial window, never an invented 24h-ago
anchor). Deleting or truncating `models/equity_curve.jsonl` therefore no longer
blinds the executor: the next process recovers the exact anchor — and the same
`rolling_24h_pnl` — from the risk state. Legacy `{anchor_ts, anchor_equity}`
anchors are still accepted and rewritten in the canonical shape.

A recovered anchor is **merged into the candidate sample pool, not merely used
as a last resort**, and it is **re-seeded into `models/equity_curve.jsonl`** on
the recovering pass. Otherwise recovery would last exactly one pass: that pass
would write a curve holding only the current sample, so the *next* pass would
see a single "strictly earlier" sample (today's), report a partial window and
overwrite the recovered 24h anchor in the risk state. With the merge it stays
in the pool at/before the cutoff until a newer curve sample crosses the cutoff,
so post-loss ticks and restarts keep `window_complete: true` and the true 24h
PnL (`60.0` / `70.0` in the multi-tick regression, not a 5-minute delta).

**Unknown telemetry can never look healthy:**

- missing allocation/feature timestamps ⇒ `staleness_seconds =
  MAX_DATA_STALENESS_SECONDS + 1` (stale, not fresh); `now - newest >
  MAX_DATA_STALENESS_SECONDS` is likewise stale,
- unknown open-order count ⇒ sentinel `-1` (interpreted as "limit reached" ⇒ deny
  new entries) plus `degraded=True`,
- unknown API error rate ⇒ `1.0` (maximally unhealthy).

`src/tactical_executor.py` builds live `RiskMetrics` from broker-truth portfolio
snapshots, persisted high-watermark equity, allocation/data freshness,
model-registry verification, broker-health hooks, open-order counts, API error
rate hooks, and reconciliation diffs before the state machine decides whether
new entries, reductions, liquidation, or process kill are allowed.

### Dual-horizon backtest

`backtest.replay_dual_horizon()` is an event-driven replay mirroring the live
flow (strategist → executor → portfolio manager → fills) so hedge exits, partial
fills, fees, and slippage are validated exactly as in production. Legacy
`simulate()` is unchanged.

## Acceptance protocol, dispatch template & coverage inventory

Every numbered spec item across the six waves (73 items: `SPEC-W1-01` ..
`SPEC-W6-13`) is dispatched and accepted under one central rulebook:

- [`specs/ACCEPTANCE-PROTOCOL.md`](specs/ACCEPTANCE-PROTOCOL.md) — the
  acceptance protocol: binary `PASS`/`FAIL` verdicts (`FAIL — blocked:<reason>`
  is a descriptive `FAIL`, never a third state), reviewer independence
  (builders cannot self-certify), the evidence/provenance standard (mocked
  offline tests vs externally captured data; authenticity ≠ byte integrity;
  paired valid-input acceptance + tamper rejection), the 3-round fix/audit cap
  with counters persisting across sessions/branches, and the
  preservation-snapshot / budget rules.
- [`specs/ACCEPTANCE-TEMPLATE.md`](specs/ACCEPTANCE-TEMPLATE.md) — the per-item
  dispatch contract, required before an item is dispatched: scope and
  non-goals, dependencies, baseline SHA (commit, or tree + complete manifest
  incl. untracked paths), trust boundary and caller model, invariant →
  positive valid-input acceptance + negative/adversarial refusal, **exact
  per-ID targeted evidence command** with expected assertion/artifact,
  provenance/assumptions/permissions, reviewer + escalation/budgets,
  definition of done, unresolved questions.
- [`specs/ACCEPTANCE-COVERAGE.md`](specs/ACCEPTANCE-COVERAGE.md) — the 73-ID
  inventory (Item | Spec / section | Recorded state | Exact targeted evidence /
  gap | Before-dispatch requirement), one row per `SPEC-*` ID.

**Usage.** Before dispatching (or resuming) a `SPEC-*` item: complete the
`specs/ACCEPTANCE-TEMPLATE.md` contract for that item, cross-check its
`specs/ACCEPTANCE-COVERAGE.md` row for the exact targeted evidence command and
recorded state, then have the independent reviewer execute that command plus
its own requirement-linked probes. A green test run alone never marks an item
`PASS`; a missing or ambiguous evidence command is
`FAIL — blocked: missing evidence contract` (commands and thresholds are never
invented to fill the gap). Wave-level whole-suite commands belong to the
end-of-wave gate only. The inventory is a map, not proof of completion.

## Repository Layout

| Path                       | Role                                                                 |
|----------------------------|---------------------------------------------------------------------|
| `OPERATIONS.md`            | Live-run runbook: deploy, state map, posture, incidents, decisions   |
| `config.py`                | Guardrails, thresholds, symbols, inverse safe list, file paths       |
| `src/data.py`              | Alpaca historical fetch + leakage-free features/labels              |
| `src/validation.py`        | Expanding-window walk-forward harness + final fit                   |
| `src/model_io.py`          | Save/load native XGBoost JSON + feature/threshold sidecar           |
| `src/guardrails.py`        | Legacy guardrails + immutable runtime risk profiles/policies         |
| `src/broker.py`            | Rate-limited alpaca-py broker adapter: orders, clock, snapshots, health |
| `src/sentiment.py`         | Daily-report loader + Macro Hedge Overlay inverse-ETF hedge selection |
| `src/fifo.py`              | FIFO inventory queue: realized PnL, avg price, positions, persistence|
| `src/trade_log.py`         | CSV writers: `TRADE_LOG_COLUMNS` (fill truth) and `ORDER_ACK_LOG_COLUMNS` (order submission ACK, never PnL) |
| `src/startup_contract.py`  | Pre-broker live startup gate: required model roles + fresh price/feature coverage |
| `src/analytics.py`         | Shared PnL/win-rate/drawdown/Sharpe + open-inventory summary         |
| `src/accounting.py`        | Fill-truth SQLite activity ledger: immutable facts, Decimal replay, reconciliation |
| `src/account_sync.py`      | Read-only paginated Alpaca activity ingestion and account reconciliation |
| `src/account_dashboard.py` | Strict read-only projection of the broker-activity accounting ledger |
| `src/execution.py`         | Hardened legacy live loop: universe, clock gating, snapshots, risk gate |
| `src/strategist.py`        | Interday Strategist: max-Sharpe core, covariance, hedge overlay, macro regime |
| `src/tactical_executor.py` | Intraday Executor: envelopes → order intents inside risk state (24h rolling PnL, horizon edge gate) |
| `src/portfolio_manager.py` | Broker truth: fills, FIFO, reconciliation, orders/fills logs |
| `src/rate_guard.py`        | Wave 2 macro rate/credit guard: FRED vintage-safe regime gate on duration/credit ETFs |
| `src/edge.py`              | Wave 2 all-in net-edge hurdle + passive/marketable limit pricing + cost breakdown |
| `src/treasury_sweep.py`    | Wave 2 SGOV settled-cash sweep planner + side-effecting adapter (carry != alpha) |
| `src/ablation.py`          | Wave 2 four-way paired ablation harness (V0/V1/V2 causal replay, V3 unavailable) |
| `src/replay.py`            | Causal next-bar replay engine + shared `CostModel` (the only accepted evidence path) |
| `audit_account.py`          | Read-only account backfill, reconciliation, and report CLI           |
| `research_replay.py`        | Offline target-weight replay over local bars with costs and comparator |
| `research_ablation.py`      | Wave 2 ablation CLI: writes `artifacts/ablation/<run>/report.{json,md}` |
| `ops/deploy_gate.py`        | Wave 2 read-only deploy veto: refuses a deploy without valid ablation evidence |
| `research/rd02_analysis.py` | RD-02 venue-cost comparison (machine-readable table + markdown) |
| `research/rd03_analysis.py` | RD-03 verdict-quality + Gardener sizing analysis |
| `src/macro.py`             | FRED/BLS/EDGAR PIT connectors + feature-store population      |
| `src/intel/`               | Wave 3 intel package: 5 connector modules in `connectors/` (`sec_edgar.py` for `sec_8k`/`sec_form4`, `gpr.py`, `gdelt.py`, `polymarket.py`, `kalshi.py`) plus FRED via `src/macro.py` (7 primary intel sources: `sec_8k`, `sec_form4`, `fred`, `gpr`, `gdelt`, `polymarket`, `kalshi`), 4-gate filter `4g-v1` (`filter.py`), append-only PIT store (`store.py`), immutable models (`models.py`), entity & ETF macro-driver ontology (`ontology.py`, `SPEC-W3-02`), derived macro features (`features.py`), `intel:*` service (`service.py`), order-book recorder (`recorder.py`), RD-08 evaluator (`eval_rd08.py`) |
| `tests/intel/`             | Wave 3 offline tests + fixtures: 12 suites (`test_intel_store.py`, `test_ontology.py`, `test_sec_edgar.py`, `test_fred_features.py`, `test_gpr.py`, `test_gdelt.py`, `test_prediction_market_connectors.py`, `test_recorder.py`, `test_filter.py`, `test_intel_integration.py`, `test_rd01_rubric.py`, `test_rd08_adversarial.py`) and corpora (`rd01_sample_corpus.json`, `rd08_adversarial_corpus.json`, explicitly SYNTHETIC `company_tickers.json` format example + source-provenanced SEC fund-metadata evidence extracts, each with a PROVENANCE sidecar) |
| `deploy/financebot.service`| systemd unit: restart policy, `OnFailure=` alert hook, MemoryMax, env-file, hardening |
| `deploy/financebot-alert@.service` | alert target for `OnFailure=`: always a journal `[ALERT]` line, optional bounded webhook |
| `deploy/financebot-watchdog.{service,timer}` | independent dead-man's switch every 5 min (silent bot ⇒ exit 2 ⇒ alert) |
| `deploy/journald-financebot.conf` | persistent journald (`Storage=persistent`, 2G cap, 30-day retention) |
| `ops/watchdog.py`          | stdlib-only health evaluation (`--once`, exit 0/1/2, `--simulate-silence` drill) |
| `src/universe.py`          | Active live universe loader, schema validation, startup resolution    |
| `train.py`                 | Legacy direction-model training entrypoint                    |
| `train_dual.py`            | Dual-engine expected_return training (panel walk-forward)     |
| `build_feature_store.py`   | Offline PIT store population (bars + FRED/BLS/EDGAR)         |
| `run_bot.py`               | Live entrypoint; `--engine` or `FINANCEBOT_ENGINE` selects engine    |
| `backtest.py`              | Legacy research smoke test only; not production strategy             |
| `dashboard.py`             | Read-only Streamlit + Plotly dashboard                              |
| `tests/`                   | Pytest suite: fast offline mocked-order unit tests + mandatory `@pytest.mark.live_data` real-internet read-only tests (order writes 100% mocked/blocked) |
| `tests/test_run_loop.py`   | Permanent end-to-end integration guard for `run()` pivot routing     |
| `tests/test_broker.py`     | Offline broker-adapter contract tests; no Alpaca network calls       |
| `tests/test_universe.py`   | Active-universe schema, precedence, strict/live failure tests         |
| `tests/test_risk_profiles.py` | Immutable risk policy formulas and override validation             |
| `tests/test_execution_hardening.py` | Legacy VPS loop risk-gate, clock-gate, and cache tests      |
| `active_universe.example.json` | Operator template for `active_universe.json`                     |
| `specs/`                   | Wave specs (`WAVE-<N>-<slug>.md`) + central acceptance protocol/template/coverage inventory |

## Data & State Files

**No runtime artifact can be committed (`SPEC-W1-12`).** `.gitignore` covers
`models/**/*.json`, `models/**/*.jsonl`, `models/**/*.db*`, `models/**/*.bak*`,
`models/**/*.tmp*`, `models/**/.registry.lock`, `data/feature_store/`,
`daily_sentiment.json`, `historical_sentiment.csv` and the runtime logs
(`order_acks_log.csv`, `orders_log.csv`, `fills_log.csv`, `trades_log.csv`), so
a `git add -A` on a live tree cannot stage model artifacts, sqlite sidecars,
registries or fill data. If a new state path is added, extend `.gitignore` in
the same change.

| File                            | Written by                   | Read by                         |
|---------------------------------|------------------------------|---------------------------------|
| `models/model.json`             | `train.py`                   | `run_bot.py`, `backtest.py`     |
| `models/feature_meta.json`      | `train.py`                   | model loader (feature order)    |
| `models/bot_state.json`         | circuit breaker (24h anchor) | guardrails                      |
| `models/inventory_state.json`   | `src/trade_log.py` (FIFO)    | `dashboard.py` (legacy estimates) |
| `active_universe.json`          | operator-local (gitignored)  | legacy `run_bot.py` startup     |
| `active_universe.example.json`  | repo template                | copied/trimmed by operator      |
| `daily_sentiment.json`          | FinRobot/LLM (out-of-band)   | `run_bot.py`, `dashboard.py`    |
| `order_acks_log.csv`            | `src/trade_log.append_order_ack` (order submit path) | audit / submission truth |
| `trades_log.csv`                | a fill-applying path / legacy `trade_log.append_trade` (tests, backtests) | `dashboard.py` (labeled legacy estimate) |
| `models/account_ledger.db` (or `.<scope>.db`) | `audit_account.py` / `src/accounting.py` | **authoritative PnL** (promotion gate, dashboard) |
| `models/equity_curve.jsonl`     | `src/tactical_executor.py`   | true 24h rolling PnL anchor     |
| `historical_sentiment.csv`      | `backtest.py` (auto-aligned) | `backtest.py`                   |
| `backtest_results.csv`          | `backtest.py`                | manual review                   |
| `orders_log.csv`                | `src/portfolio_manager.py`   | audit / reconciliation          |
| `fills_log.csv`                 | `src/portfolio_manager.py`   | audit / reconciliation cross-check (ledger holds PnL) |
| `models/portfolio_state.json`   | `src/portfolio_manager.py`   | dual engine restart recovery    |
| `models/risk_state.json`        | `src/guardrails.py` (`schema_version: 2`) | risk machine restart recovery; carries the durable `breaker` quarantine (trip count, PnL/limit that fired, `quarantine_until`, step-down profile) — the **primary half of the dual breaker latch** (in-process trip idempotency + durable record written before `sys.exit(1)`) |
| `models/breaker_state.json`     | `src/guardrails.py` (`RiskStateMachine._persist_trip`) | **secondary half of the dual breaker latch**: the same `schema_version: 2` payload (state + `breaker` block) is written on **every** breaker trip, and is written **before** `models/risk_state.json` so a failing/corrupt primary write cannot lose the quarantine. Boot reads the stricter of the two copies, a trip-only-in-the-latch still forces the `soak` step-down, and a corrupt latch fails closed to `KILL_PROCESS` (never overwritten while corrupt; forensics copied aside) |
| `models/breaker_state.json.EMERGENCY` | `src/guardrails.py` (`_write_emergency_sentinel`) | **last-resort halt sentinel**, written only when *both* trip writes failed (disk full / read-only FS / broken `os.replace`). It is a plain `fsync`ed write (deliberately not an atomic replace), carries `state: KILL_PROCESS` plus the trip `breaker` block, is read as `KILL_PROCESS` + quarantine on every boot, blocks a promotion even with the override flag, and is **never** removed by the bot — an operator resolves the disk problem, preserves the file, and deletes it deliberately (`OPERATIONS.md` §4b) |
| `models/breaker_clear.json`     | **operator only** (hand-written; never written by the bot) | breaker quarantine reset `{cleared_at, operator, reason}` read at boot (`OPERATIONS.md` §4b) |
| `data/feature_store/records.jsonl` | `build_feature_store.py`  | `run_dual()`, `train_dual.py`   |
| `data/feature_store/news.jsonl`    | PIT store persistence     | `run_dual()` (news state)       |
| `models/registry/registry.json`    | `train_dual.py` / registry| strategist model loading        |

`trades_log.csv` schema: `timestamp,ticker,side,price,size,pnl`
(`ticker` is the EXECUTED symbol -- target or inverse hedge; `pnl` is realized
FIFO PnL on SELL rows, `0.0` on BUY rows). `order_acks_log.csv` schema:
`timestamp,client_order_id,broker_order_id,ticker,side,reference_price,size,status,reason`.

#### Submission truth vs fill truth vs authoritative PnL

Three artifacts, three different claims -- never conflate them:

| Artifact | Written when | Contracts it carries |
|---|---|---|
| `order_acks_log.csv` | the broker **accepts** an order intent | submission truth only: exactly `ORDER_ACK_LOG_COLUMNS` (`src/trade_log.py`), in that order. `reference_price` is the decision/arrival reference, **not** a fill price, and **no `pnl` column is ever written**. A submitted-but-unfilled order therefore creates **no** `trades_log.csv` row. |
| `trades_log.csv` | a fill is applied by a fill path (`trade_log.append_trade`) | fill truth: `TRADE_LOG_COLUMNS` (`timestamp,ticker,side,price,size,pnl`) with FIFO PnL from actual fill prices. The live loop no longer writes it at submission (that was the retirement); it survives for legacy tests/backtests and the dashboard's labeled estimates section. |
| `fills_log.csv` (`src/portfolio_manager.py`) | the portfolio manager ingests a `BrokerFill` | fill truth per fill id (`actual_price`, `fees`, `realized_pnl`, `arrival_price`, `slippage_bps`, `liquidity_flag`), idempotent by `fill_id`. |
| `models/account_ledger.db` (`src/accounting.py`) | broker activities are ingested/replayed | **authoritative PnL**: Decimal replay of `FILL`/`FEE`/`CFEE`/cash activities with `snapshot()`, `reconcile()` and `trading_evidence()`. Promotion evidence and the dashboard's account truth come from here only. |

Consequences: an ACK is not an execution (it must never mutate FIFO inventory or
fabricate PnL), an ACK write failure is logged and counted
(`ACK_WRITE_FAILURE_COUNT` / `get_ack_write_failure_count()`) instead of being
swallowed, and any PnL question is answered by the ledger -- CSV numbers are
labeled estimates, and a positive `pnl` column in a CSV is never accepted as
promotion evidence.

## Hard Guardrails (`config.py`)

Legacy constants are intentionally unchanged and remain import-stable:

- `MAX_POSITION_SIZE = 5.00` -- legacy default notional cap per trade.
- `DAILY_LOSS_LIMIT = -10.00` -- legacy rolling 24h loss limit.
- `MAX_OPEN_POSITIONS = 3` -- legacy concurrent position cap.
- `PAPER` defaults to `True`; live still requires explicit `FINANCEBOT_PAPER=false`.
- `ENGINE` defaults to `legacy`; this deployment pass does **not** make dual VPS execution ready.

### Active live universe

`src/universe.py` resolves live legacy targets once at startup only. Research,
training, backtesting, sentiment generation, and dual replay keep using their
existing universes (`EQUITY_SYMBOLS`, `CRYPTO_SYMBOLS`, `CORE_UNIVERSE`).

- `active_universe.json` is operator-local and gitignored; copy from `active_universe.example.json`.
- Schema: `{"version": 1, "as_of": "2026-08-03T00:00:00Z", "symbols": ["SPY", "QQQ", "BTC/USD"]}`.
- `version` must be integer `1`; `as_of` accepts ISO-8601 UTC timestamps or `YYYY-MM-DD`; naive timestamps are interpreted as UTC.
- `symbols` must be a non-empty string list; each symbol is `strip()`ed, `upper()`ed, deduplicated preserving order, and matched against `^[A-Z0-9][A-Z0-9./-]{0,14}$`.
- Symbols containing `/` are classified as crypto; all others are equities.
- One invalid symbol invalidates the whole file; no partial files are silently accepted.
- The code-defined candidate set has 45 equity/ETF targets plus `BTC/USD` and `ETH/USD` (47 total), but it is activated only by file contents or `FINANCEBOT_USE_DEFAULT_LIVE_UNIVERSE=true`.
- `INVERSE_SAFE_LIST` is not merged into targets; inverse ETFs are hedges selected by the Macro Hedge Overlay (the retired "Active Pivot" name) and remain subject to risk checks.

Live universe precedence:

- Path: explicit loader argument > `FINANCEBOT_UNIVERSE_FILE` > `ACTIVE_UNIVERSE_PATH` (`active_universe.json`).
- Cap: explicit loader argument > `FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE` > `MAX_LIVE_UNIVERSE_SIZE` (`500`). Owner env overrides are honored directly and must be `1..5000`.
- Maximum age: explicit loader argument > `FINANCEBOT_UNIVERSE_MAX_AGE_HOURS` > `UNIVERSE_MAX_AGE_HOURS` (`96.0`).
- Strict mode is on when `PAPER` is false or `FINANCEBOT_UNIVERSE_STRICT=true`.

Failure behavior:

- Missing optional file in non-strict paper mode uses `EQUITY_SYMBOLS + CRYPTO_SYMBOLS`.
- Missing file in strict/live mode raises `UniverseError` unless `FINANCEBOT_USE_DEFAULT_LIVE_UNIVERSE=true`.
- Malformed/invalid/unreadable explicit files warn and fall back only in non-strict paper mode; strict/live mode stops before broker initialization.
- Stale files warn but stay active in non-strict paper mode; strict/live mode stops.
- Over-cap files truncate deterministically to the first `N` symbols only in non-strict paper mode; strict/live mode stops.

### Immutable risk profiles

`src/guardrails.py` adds an immutable `RiskPolicy` resolved once at process
startup. Environment overrides may tighten a profile only; invalid values raise
`RiskConfigurationError`, while loosening values are clamped to the code-defined
ceiling with a warning.

| Profile      | Position % | Gross % | Daily loss % | Abs position | Abs daily loss | Max positions |
|--------------|------------|---------|--------------|--------------|----------------|---------------|
| `research`   | none       | none    | none         | `$5.00`      | `$10.00`       | `3`           |
| `micro_live` | `0.02`     | `0.25`  | `0.005`      | `$100.00`    | `$50.00`       | `3`           |
| `small_live` | `0.05`     | `0.50`  | `0.01`       | `$1000.00`   | `$250.00`      | `5`           |
| `growth_live`| `0.12`     | `0.85`  | `0.03`       | `$5000.00`   | `$750.00`      | `8`           |
| `soak`       | none       | `0.05`  | none         | `$5.00`      | `$10.00`       | `50`*         |

At a $25k anchor, `growth_live` resolves to a $3,000/order cap (pct-bound),
-$750 daily loss, 8 concurrent names. **`growth_live` is evidence-gated** --
see "Promotion evidence gate" below.

\* soak: `resolve_effective_slots` with `FINANCEBOT_SLOTS_FOLLOW_UNIVERSE=true` follows the universe uncapped (pool of `120` -> `120` slots), bounded naturally by min order notional, max symbol weight, and `<= 100%` gross exposure; no `50` hard ceiling.

### Stale-conviction exit (on-call long-horizon strategist)

A held target that goes **stale** (>= 7 days, `FINANCEBOT_STALE_EXIT_DAYS`)
and **conviction-dead** (P(up) inside the 0.45-0.55 dead zone,
`FINANCEBOT_STALE_EXIT_LOW/HIGH`) triggers an on-call strategist consult --
a deep research pass, not a daily glance:

- **30-day news trajectory** for the name (dated headlines, story arc)
- **FRED macro regime** (curve, CPI, policy rate)
- **Long-horizon stats** (126d/252d momentum, vol, drawdown)
- Position facts (age, entry-vs-current, today's mood + P(up))

The strategist rules **KEEP or DISCARD** (strict JSON, must cite specific
headlines/data). KEEP holds the position today and is re-consulted daily
while still stale; DISCARD releases it via the standard exit path
(`[stale-exit]`). Verdicts are cached once per symbol per day
(`models/strategist_verdicts.json`); any LLM failure defaults to KEEP.
The strategist rules **KEEP or DISCARD** (strict JSON, must cite specific
headlines/data). KEEP holds the position today and is re-consulted daily
while still stale; DISCARD releases it via the standard exit path
(`[stale-exit]`). Verdicts are cached once per symbol per day
(`models/strategist_verdicts.json`, including model `confidence`); any LLM
failure defaults to KEEP. Eligibility covers **every held non-hedge
position** -- including names dropped from the pool by weekly churn, which
would otherwise rot as exit-only orphans. Hedges (pair keys) remain
governed by pair lifecycle + own signals. Slots:
`FINANCEBOT_SLOTS_FOLLOW_UNIVERSE=true` sizes the book to the pool.

**Re-entry negotiation** (`STRATEGIST_REENTRY_NEGOTIATION`, default on): a
same-day DISCARD does not bluntly block the short-horizon model for 24h.
When the model re-fires a buy on a discarded symbol, the strategist
re-examines with fresh research and rules ALLOW or UPHELD -- once per
symbol per day, cached, failure defaults to uphold. Long-horizon concerns
are respected without deafening the fast brain; the disagreement rate is
observable in the verdict cache and journal.

### Mid-run universe refresh

The active-universe file is fingerprinted (mtime+size) once per pass. On
change, targets + slots re-resolve BETWEEN passes and the added/removed diff
is logged (`[universe] REFRESHED`). Sunday curation therefore self-applies
within one loop pass -- no restarts. Fail-conservative: an unreadable file
keeps the previous targets and is not retried until its content changes.

Exact formulas:

- Position cap with trusted positive equity: `min(policy.max_position_size_abs, equity * policy.max_position_pct)`.
- Position cap when `max_position_pct is None`: `policy.max_position_size_abs`.
- Rolling 24h loss threshold: `-min(policy.daily_loss_limit_abs, anchor_equity * policy.daily_loss_pct)`.
- Daily loss when `daily_loss_pct is None`: `-policy.daily_loss_limit_abs`.
- The threshold is always negative; the stricter-limit formula is negative `min()` of positive magnitudes.
- At `$10,000` equity: research cap `$5` / loss `-$10`; micro cap `min($200, $100) = $100` / loss `-min($50, $50) = -$50`; small cap `min($500, $1000) = $500` / loss `-min($100, $250) = -$100`.

Pre-trade risk gate formulas:

- `current_notional = abs(broker position market_value)`.
- `pending_increase_notional = notional of pending buy orders for that symbol`.
- `effective_notional_before = current_notional + pending_increase_notional`.
- Buy: `projected_symbol_notional = effective_notional_before + requested_order_notional`.
- Verified sell: `projected_symbol_notional = max(0, current_notional - sell_notional) + pending_increase_notional`.
- Enforced gates: total symbol cap, max open positions, projected gross exposure, trusted positive price, long-only sell quantity.
- Pending buys count toward symbol cap, gross exposure, and open-position count.
- Exit/reduction orders remain prioritized when position truth is trusted, including when gross exposure is already high or equity is unknown.
- Target caps exclude exit-only held symbols so removing a target does not force liquidation; risk calculations still include every broker/FIFO-held position and hedge.

### Promotion evidence gate (`growth_live`)

Bigger allowance must be earned — and it is now earned from **reconciled broker
fill truth**, not from a CSV estimate. When `FINANCEBOT_RISK_PROFILE=growth_live`,
`run_bot.py` calls `guardrails.verify_promotion_evidence()` at startup, BEFORE
any broker initialization. The gate opens the accounting ledger strictly
read-only (`AccountingLedger.open_readonly`, `models/account_ledger.db` by
default via `config.ACCOUNT_LEDGER_PATH`, never a mutating handle) and asks it for
`trading_evidence()`:

- **>= 50 executed fills** — `FILL` activities only; an order submission is not
  a fill and can never satisfy the gate,
- **net realized PnL > 0** in exact `Decimal` arithmetic, net of every valued fee
  (embedded fill fees, `FEE` and valued `CFEE`); no float rounding before the
  `> 0` comparison,
- **p95 |arrival-reference slippage| <= 25 bps**, computed per fill as
  `|(fill_price - reference_price) / reference_price| * 10_000` where the
  reference price is the one recorded **at order arrival**. Fills without a
  usable reference are excluded and reported (`reference_price_count`) — never
  assumed 0 bps. **A promotion fill is therefore required to carry its arrival
  `reference_price`** (written by the order-submit path, never back-filled from
  a fill print): an unreferenced fill is inadmissible evidence, and a run whose
  p95 prints as `n/a` has not demonstrated the slippage budget at all — do not
  promote on it, re-earn it with referenced fills,
- **no unreconciled broker activities and no reconciliation gaps** (an
  unreconciled activity, a clock-traveled/future-dated fill, or an inconsistent
  fill window blocks promotion),
- current `risk_state.json` must not be `KILL_PROCESS`, must be readable, and the
  circuit breaker must not be in an active quarantine, must not require an
  operator clear (`trip_count >= 3`), and must not carry a rejected/invalid
  `models/breaker_clear.json`.

Failure prints an itemized report naming the exact missing/invalid artifact and
the command that rebuilds it
(`python audit_account.py --db models/account_ledger.db --since <ISO-8601> …`),
then exits with `SystemExit(1)`. A missing, corrupt, schema-mismatched
(`SCHEMA_VERSION`) or wrong-scope ledger (paper vs live) fails closed — there is
**no CSV fallback**. `trades_log.csv` / `fills_log.csv` are used only for an
advisory row-count cross-check, so a fabricated `trades_log.csv` with a positive
`pnl` column can no longer pass a promotion check. Lower tiers are never gated.

Escape hatch: `FINANCEBOT_ALLOW_UNEARNED_PROMOTION=true` arms the profile
without evidence — and prints an explicit OVERRIDE banner at every startup so the
choice is permanently visible in logs. The override does **not** bypass a
corrupt/`KILL_PROCESS` risk state or an active breaker quarantine (it only skips
the earned-evidence rules).

Known limitation: major reconciliation breaks are not yet persisted as discrete
events; they surface through the ledger's unreconciled-activity list and
reconciliation gaps. A `risk_events.csv` append-log remains the noted follow-up.

### Cost-aware, horizon-compatible entry gate (dual engine)

Every `TargetAllocation` carries a `horizon_days` (default
`DEFAULT_HORIZON_DAYS = 5`) and an `as_of`, both **required**: an interday
expected return is a ~1 week estimate, so comparing it directly to a one-way
cost as if both shared a horizon would understate the required edge. Both are
validated at construction (no silent `horizon_days=1` default).

`TacticalExecutor.process_symbol()` refuses exposure-INCREASING intents unless:

```
expected_edge_bps   = expected_return * 10_000         # return over horizon_days
required_edge_bps   = max(MIN_TRADE_EDGE_BPS * horizon_days,
                          ESTIMATED_ROUND_TRIP_COST_BPS)

enter  <=>  horizon_days >= 1
            and finite(expected_edge_bps)
            and expected_edge_bps >= required_edge_bps      # 10 bps/day floor
            and (now - allocation.as_of) <= ALLOCATION_STALE_SECONDS
```

The asymmetry is deliberate: the round-trip cost (`20` bps) is paid once per
trade regardless of holding period, so it can never be amortized below
`ESTIMATED_ROUND_TRIP_COST_BPS`; the hard edge floor (`MIN_TRADE_EDGE_BPS=10`)
is a **per-day** requirement, so a 4-day horizon must clear 40 bps. A missing or
non-integer `horizon_days`, a missing/stale `as_of`, or a non-finite estimate
fails closed; reductions/exits are never gated by the horizon. Both
`expected_edge_bps` and `required_edge_bps` are printed on every decision so the
hurdle is auditable (`edge gate PASS` / `edge gate expected_edge_bps=…`).

Order pricing comes from **real intraday bars**, not yesterday's close:
`src/macro.py::_intraday_bar_records()` emits one record per (symbol, bar start,
field) with `event_time = bar_start`, `available_at = bar_start + bar_duration`
and `revision_id = f"{symbol}:{bar_start.isoformat()}"`. Bars are therefore
invisible until they complete, and never collide with the daily records from
`_daily_bar_records()` (distinct revision ids). `build_intraday_snapshot()`
then populates `last_price` from the most recent completed bar plus bar-derived
microstructure (`bar_range_bps`, `ret_1m`/`ret_5m`, `realized_vol_30m/60m`,
`vwap_distance`, `volume_percentile`) and `price_age_seconds`; missing quote
fields stay explicit (`spread_bps_missing=1.0`). The executor prefers that
intraday close, falls back to the freshest daily close **only** when it is
within `MAX_DATA_STALENESS_SECONDS`, records the price source in telemetry, and
refuses the order with the `stale_price` reason when the price is older than
that bound (a Friday equity close is not "fresh" on Sunday).

Price provenance is explicit, never inferred: when the store holds no hourly
bars it degrades to the daily resolution and says so —
`last_price_is_daily=1.0` on the row and
`lineage['price_sources'][symbol] = 'daily_close'` on the snapshot — and the
executor then reports `price_source=daily_close` (instead of mislabelling a
DAILY close as an `intraday_close`) while still enforcing the same freshness
bound. Config:
`INTRADAY_BAR_DURATION = "1h"`, `MAX_INTRADAY_LOOKBACK_BARS = 48` (an ingest
buffer of at least 2x the 120-minute lookback, i.e. a full weekend of hourly
bars). Legacy engine keeps its `BUY_THRESHOLD` proxy for now.

### Circuit breaker and market hours

- The daily loss anchor is a persisted rolling 24-hour UTC anchor in `models/bot_state.json`, not a US calendar-day reset.
- **Dual breaker latch.** Both breaker paths — the legacy `check_circuit_breaker()` (24h anchor in `models/bot_state.json`) and the dual-engine `_enforce_circuit_breaker()` (the `equity_anchor` block in `models/risk_state.json`) — latch the *same* durable record: an in-process flag makes one trip event count once per process lifetime, and `record_breaker_trip()` writes the trip (trip count, the PnL/limit that fired, `quarantine_until`, step-down profile) **before** `sys.exit(1)` with `fsync` + `os.replace` to **both** `models/breaker_state.json` (first) and the `breaker` block of `models/risk_state.json`. A boot reads the stricter of the two, so a trip that only reached the latch still steps `growth_live`/`small_live` down to `soak`; a corrupt copy is never overwritten (forensics preserved) and keeps the boot in `KILL_PROCESS`. If **neither** write succeeds, `models/breaker_state.json.EMERGENCY` is written as a last-resort sentinel that every later boot reads as `KILL_PROCESS` + quarantine — the promotion gate honours it too, so the override flag cannot re-arm the bot.
- On breach, the loop **first persists the trip**, then attempts `Broker.cancel_all_open_orders()`, then exits with `SystemExit(1)` regardless of cancellation outcome. The persisted trip is what makes `Restart=on-failure` safe: the reboot runs in a quarantine (stepped down to `soak`) instead of re-arming the losing profile, and `>= 3` trips refuse to start without an operator clear file (`OPERATIONS.md` §4b).
- The equity market clock is fetched once per loop pass. Closed or unknown clock state skips equity bars and equity orders before data download.
- Crypto pairs containing `/` remain eligible while the equity market is closed.
- Broker snapshot failures fail closed: unknown positions or open orders block new submissions and trigger cancel/retry; unknown equity permits only verified reductions/closures.
- Per-pass telemetry logs elapsed time, active target count, processed count, submitted count, broker error rate when available, and skipped reason counts.

### Wave 2 guardrails (`SPEC-W2-01`..`SPEC-W2-09`)

Every retired behavior is either deleted or **environment-gated with a safe
default and a loud log line**. No default-on path silently re-enables bleed.

| Knob | Default | Effect |
|---|---|---|
| `MACRO_HEDGE_OVERLAY_ENABLED` (`FINANCEBOT_MACRO_HEDGE_OVERLAY_ENABLED`) | `false` | Arm the inverse-ETF overlay. Still requires `RISK_OFF_CONFIRMED`, negative correlation, and a net-edge pass. |
| `CRYPTO_SPOT_EXECUTION_ENABLED` (`FINANCEBOT_CRYPTO_SPOT_ENABLED`) | `false` | Re-enable the legacy 1-hour crypto market-order path. Prints a loud research/forensics warning. Sells are always allowed. |
| `RATE_GUARD_ENABLED` (`FINANCEBOT_RATE_GUARD_ENABLED`) | `true` | Gate `TLT/IEF/LQD/HYG` on the FRED rate/credit regime. Fails closed on stale/missing series. |
| `SWEEP_ENABLED` (`FINANCEBOT_SWEEP_ENABLED`) | `true` | Park idle settled cash in `SGOV`; carry is booked as `carry_pnl`, never alpha. |
| `RATE_GUARD_MAX_SERIES_AGE_HOURS` | `72` | A series stamp older than this marks the guard stale and blocks every guarded symbol. |
| `RATE_GUARD_LOOKBACK_TRADING_DAYS` | `20` | Observations used for the real-yield and HY-OAS change. |
| `MIN_TRADES_FOR_CLAIM` | `100` | Round trips a variant needs before an ablation may claim significance. |
| `ABLATION_BOOTSTRAP_RESAMPLES` / `ABLATION_BOOTSTRAP_BLOCK_DAYS` | `10000` / `5` | Seeded block-bootstrap settings for the per-variant CI and paired deltas. |
| `ABLATION_ARTIFACTS_DIR` | `artifacts/ablation` | Generated evidence root. A report outside it is refused. |

Cost constants (`EQUITY_COMMISSION_BPS=0`, `CRYPTO_COMMISSION_BPS=15`,
`DEFAULT_SPREAD_BPS=4`, `DEFAULT_VENUE_FEE_BPS=0`, `AI_COST_PER_DECISION_USD=0`)
are the single source of truth imported by both `src/edge.py` and
`src/replay.py::CostModel`. A script must not hardcode its own round-trip
assumption.

### Environment variables

| Variable | Type | Default / precedence |
|----------|------|----------------------|
| `FINANCEBOT_PAPER` | bool | safe default `true`; live only with explicit `false` |
| `FINANCEBOT_ENGINE` | enum | `legacy` by default; deployment examples use `legacy` |
| `FINANCEBOT_UNIVERSE_FILE` | path | overrides `ACTIVE_UNIVERSE_PATH` |
| `FINANCEBOT_UNIVERSE_STRICT` | bool | `false`; strict also turns on automatically when paper is false |
| `FINANCEBOT_USE_DEFAULT_LIVE_UNIVERSE` | bool | `false`; explicit opt-in to the code candidate set (dynamic market-wide discovery is the default path) |
| `FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE` | int | default `500`; owner `/etc/financebot.env` override honored, valid `1..5000` (no legacy `1..50` clamp) |
| `FINANCEBOT_SLOTS_FOLLOW_UNIVERSE` | bool | default `true`; uncapped universe-following slots unless owner sets `FINANCEBOT_MAX_OPEN_POSITIONS` |
| `FINANCEBOT_UNIVERSE_MAX_AGE_HOURS` | float | defaults to `96.0` |
| `FINANCEBOT_RISK_PROFILE` | enum | `research` (default), `micro_live`, `small_live`, `growth_live`, `soak`, `offensive_micro`, `offensive_paper` (Option 2A paper-only); a `growth_live`/`small_live` request is stepped down to `soak` while a breaker quarantine is active |
| `FINANCEBOT_VIRTUAL_EQUITY_USD` | positive float | optional virtual bankroll sizing knob for Option 2A paper sizing (`<= real equity`) |
| `FINANCEBOT_MAX_POSITION_PCT` | fraction | owner `/etc/financebot.env` override, `0 < value <= 1`; honored on normal startup, tighten-only clamp while a breaker quarantine is active |
| `FINANCEBOT_MAX_GROSS_EXPOSURE_PCT` | fraction | owner `/etc/financebot.env` override, `0 < value <= 1`; honored on normal startup, tighten-only clamp while a breaker quarantine is active |
| `FINANCEBOT_DAILY_LOSS_LIMIT_PCT` | fraction | owner `/etc/financebot.env` override, `0 < value <= 1`; honored on normal startup, tighten-only clamp while a breaker quarantine is active; `-6%` hard daily-loss ceiling always preserved |
| `FINANCEBOT_MAX_POSITION_SIZE_ABS` | positive float | owner `/etc/financebot.env` override; honored on normal startup, tighten-only clamp while a breaker quarantine is active |
| `FINANCEBOT_DAILY_LOSS_LIMIT_ABS` | positive float | owner `/etc/financebot.env` override; stored as positive magnitude; `-6%` hard daily-loss ceiling always preserved |
| `FINANCEBOT_MAX_OPEN_POSITIONS` | positive int | owner `/etc/financebot.env` override; honored on normal startup, tighten-only clamp while a breaker quarantine is active |
| `FRED_API_KEY` | str | optional; unused by default (keyless fredgraph endpoint) |
| `BLS_API_KEY` | str | optional; switches BLS connector to API v2 |
| `SEC_CONTACT_EMAIL` | str | optional; SEC requires a contact User-Agent |
| `FINANCEBOT_ENFORCE_SETTLED_CASH_GATE` | bool | default `true`; blocks buys beyond settled cash |
| `FINANCEBOT_CASH_ACCOUNT_DAMPING` | bool | default `true`; scales/cooldowns exposure increases in the dual executor |
| `FINANCEBOT_ALLOW_UNEARNED_PROMOTION` | bool | default `false`; override the growth_live evidence gate (loudly logged; never bypasses a corrupt/KILL risk state, an active breaker quarantine, or a required operator clear) |
| `FINANCEBOT_ALLOW_MODEL_FALLBACK` (also `ALLOW_MODEL_FALLBACK`) | bool | default `false`; only when true may a load/predict failure degrade to the momentum heuristic. With a registry present the default is fail-closed |
| `MIN_TRADE_EDGE_BPS` / `ESTIMATED_ROUND_TRIP_COST_BPS` | float | code constants; dual-engine entry edge floor / cost model |
| `FINANCEBOT_SENTIMENT_MISSING_IS_PASS` | bool | default `true`; absent sentiment = neutral-pass |
| `FINANCEBOT_BUY_THRESHOLD` / `FINANCEBOT_SELL_THRESHOLD` | float | decision conviction gates (defaults 0.58/0.42; validated 0<sell<buy<1) |
| `FINANCEBOT_LLM_BASE_URL` | URL | default OpenRouter (`https://openrouter.ai/api/v1`) |
| `FINANCEBOT_LLM_MODEL` | str | role-based default configured in `config.py` / `src/llm/router.py` / `/etc/financebot.env` (no hardcoded model name); banned models (`BANNED_MODELS`) fail closed per `D-033` |
| `FINANCEBOT_LLM_MAX_TOKENS` | int | default 8000 (headroom for large JSON) |
| `FINANCEBOT_SIZING_MODE` | enum | `conviction_vol` (default) or `flat` |
| `FINANCEBOT_RESIZE_COOLDOWN_SECONDS` | float | per-symbol hand-off rule (default 3600) |
| `OPENAI_API_KEY` (or custom via `FINANCEBOT_LLM_API_KEY_ENV`) | str | REQUIRED for sentiment + universe curator |
| `OPENROUTER_API_KEY` | str | preferred OpenRouter key (resolved before `OPENAI_API_KEY`); never hardcoded, never logged |
| `FINANCEBOT_LLM_DAILY_BUDGET_USD` | Decimal USD | owner-configurable in `/etc/financebot.env`; System 2 default `2.00`; must be `> 0` and `<= 50.00`, otherwise fails closed (`config.LLM_DAILY_BUDGET_USD`) |
| `FINANCEBOT_SYSTEM1_DAILY_BUDGET_USD` | Decimal USD | owner-configurable in `/etc/financebot.env`; System 1 default `0.25`; must be `> 0` and `<= 25.00`, otherwise fails closed (`config.SYSTEM1_DAILY_BUDGET_USD`) |
| `FINANCEBOT_LLM_LEDGER_PATH` | path | default `models/llm_budget_ledger.db` (`config.LLM_LEDGER_PATH`) |
| `FINANCEBOT_MAX_STRATEGIST_CALLS_PER_DAY` | int | default `10` (`config.MAX_STRATEGIST_CALLS_PER_DAY`) |
| `FINANCEBOT_MAX_CURATOR_CALLS_PER_DAY` | int | default `2` (`config.MAX_CURATOR_CALLS_PER_DAY`) |
| `FINANCEBOT_AGY_CLI_BIN` | str | default `agy` (`config.AGY_CLI_BIN`) |
| `FINANCEBOT_AGY_ENABLED` | bool | default `true` (`config.AGY_ENABLED`); set `false` to skip the headless `agy` CLI and use OpenRouter fallbacks inside the owner-configurable System 2 daily budget ledger |
| `FINANCEBOT_LOOP_INTERVAL_SECONDS` | float | execution loop cadence (default 60; >= 5 validated) |
| `FINANCEBOT_ACCOUNT_LEDGER_PATH` | path | dashboard's read-only account ledger; otherwise the sole `models/account_ledger*.db` file is discovered |
| `FINANCEBOT_CURATOR_TARGET_SIZE` | int | weekly pool size (default 120) |
| `FINANCEBOT_CURATOR_LIQUIDITY_FLOOR_USD` | float | quant liquidity floor (default 5000000 = $5M/day) |
| `FINANCEBOT_CURATOR_MAX_PER_SECTOR` | int | per-sector breadth cap (default 25) |
| `FINANCEBOT_MACRO_HEDGE_OVERLAY_ENABLED` | bool | default `false`; arm the inverse-ETF macro overlay (still needs confirmed risk-off + negative correlation + net-edge pass) |
| `FINANCEBOT_CRYPTO_SPOT_ENABLED` | bool | default `false`; re-enable the retired 1-hour crypto market-order path; strict parse (`true/false/1/0/empty` only) |
| `FINANCEBOT_RATE_GUARD_ENABLED` | bool | default `true`; FRED rate/credit regime gate on `TLT`, `IEF`, `LQD`, `HYG` |
| `FINANCEBOT_SWEEP_ENABLED` | bool | default `true`; SGOV settled-cash sweep during XNYS hours only |
| `FINANCEBOT_RATE_GUARD_MAX_SERIES_AGE_HOURS` | float | default `72.0`; staleness budget per FRED series |
| `FINANCEBOT_RATE_GUARD_LOOKBACK_TRADING_DAYS` | int | default `20`; observations for real-yield/HY-OAS change |
| `FINANCEBOT_MIN_TRADES_FOR_CLAIM` | int | default `100`; significance floor per ablation variant |

Also see `README_SIMPLE.md` for a plain-language tour of the whole system.

## FIFO Realized PnL

- `src/fifo.py` maintains per-ticker lot queues.
- BUY pushes a lot; SELL matches the **oldest lots first**, realizing
  `matched_qty * (sell_price - lot_price)`.
- Handles partial fills, multi-lot exits, empty-queue sells (returns `0.0`,
  never fabricates a short), and oversized sells (only realizes existing lots).
- Persisted to `models/inventory_state.json` so cost basis survives restarts.
- `src/trade_log.append_trade()` owns PnL: any caller-supplied `pnl` is ignored;
  the recorded value is always FIFO-derived. Hedge buys are keyed by the inverse
  ticker so inventory reflects what is actually held.
- Introspection for the dashboard: `open_qty()`, `average_price()`, `positions()`.

## Dashboard (decoupled, read-only)

    streamlit run dashboard.py

Sections, top to bottom:

1. **Broker Accounting Ledger** -- account scope (`paper`/`live`), latest
   persisted snapshot age, verified cash, fees paid, unreconciled activity
   count, and reconciliation status from the Phase 1 SQLite ledger. Cash and
   quantities are broker-activity truth only when the latest snapshot's
   `reconciliation.ok` is true.
2. **Ledger Positions** -- broker quantities, average entry prices, and book
   cost basis. The ledger stores no market marks, so current equity is shown as
   unavailable; `equity_basis` is never presented as market equity.
3. **Validated Equity Performance** -- the only eligible history is marked,
   fixed-cadence, cash-flow-adjusted equity, and the shared
   `validated_equity_metrics` API is the sole metric source. Ledger snapshots
   currently store cash/cost-basis state, so performance is normally reported
   unavailable. A single reconciled snapshot is account-state evidence, not a
   performance record; irregular audit snapshots are never annualized.
4. **FinRobot Daily Sentiment** -- per-symbol score with PASS/BLOCK badges.
5. **Legacy CSV/FIFO Estimates** -- `trades_log.csv` and
   `models/inventory_state.json` remain visible for debugging but are labeled as
   non-broker-truth estimates. Missing prices leave PnL unknown; they are not
   converted to zero.

The dashboard only ever *reads* local files; it never calls a broker, routes
orders, or writes state. Unavailable, corrupt, stale, or unreconciled ledger
data is reported as unavailable rather than as zero.

## Backtester

    python backtest.py             # legacy smoke test only; same-bar fills are INVALID evidence
    python backtest.py --seed 42   # deterministic legacy smoke test

`backtest.py` is **legacy research scaffolding, not the production strategy**.
Its same-bar fill path (`_ZeroSlippageModel`) is retired from every accepted
research path because it fills at the close of the very bar that generated the
signal -- look-ahead that inflates every headline number. The dual-horizon run
now delegates to `replay_portfolio()` and prints an explicit invalidity notice.
It remains only for legacy regression and smoke tests; **do not cite its
numbers as evidence** (`SPEC-W2-06`, `FBOT-07`).

- Downloads held-out bars once, then **auto-generates `historical_sentiment.csv`
  aligned to the actual bar dates** (static dates never intersect a trailing
  window -> the original zero-trades bug).
- `--seed` makes `generate_historical_sentiment()` deterministic via a seeded RNG.
- Prints Total PnL, Win Rate, Max Drawdown, Sharpe; saves `backtest_results.csv`.

The canonical causal replay command is:

    python research_replay.py --bars bars.csv --targets targets.csv \
      --initial-cash 100000 --commission-bps 10 --slippage-bps 5 \
      --periods-per-year 252 --output-dir replay-output

It requires `timestamp,symbol,open,close[,volume]` bars and a targets CSV with
`timestamp` plus one target-weight column per symbol. Optional flags include
`--allocation SPY=0.6,BTC/USD=0.4`, `--symbol-commission-bps SYMBOL=BPS`,
`--whole-share-symbols`, `--min-trade-notional`, `--max-gross-exposure`, and
`--skip-buy-and-hold`. The command writes trades, orders, equity curve,
comparator files, and `metadata.json` to the output directory. Costs are never
zero by default; an all-zero model must be constructed explicitly and stamps
the report `evidence_valid=False`, and `research_replay.py` refuses a zero-cost
run without `--allow-zero-costs`.

The canonical **paired ablation** command (Wave 2, `SPEC-W2-08`) is:

    python research_ablation.py --variants V0,V1,V2 \
      --window 2024-01-01:2025-12-31

It writes `artifacts/ablation/<YYYYmmdd-HHMMSS>/report.{json,md}` and updates
`latest/`. The report must share one `CostModel` instance, one window and one
symbol set across variants; a paired comparison resamples the same seeded
non-overlapping date blocks; `trade_count >= 100` is required before any
significance claim; V3 is recorded as `unavailable` until Waves 3-5 exist.
The deploy gate then reads the report:

    python ops/deploy_gate.py --report artifacts/ablation/latest/report.json

Exit `0` = allowed, `1` = blocked (reasons printed), `2` = invalid invocation
or a forbidden `--force`. There is no bypass flag; break-glass decisions belong
in `OPERATIONS.md`.

The audit CLI is deliberately read-only against Alpaca:

    python audit_account.py --db models/account_ledger.db --since 2026-01-01T00:00:00Z \
      --opening-cash 1000 --confirm-empty-start --paper

It uses `APCA_API_KEY_ID` / `APCA_API_SECRET_KEY`, pages account activities,
ingests them idempotently, reports reconciliation, and exits nonzero on an
incomplete sync or reconciliation gap. Add `--snapshot` to persist the
reconciliation report used by the dashboard. The DB path is automatically
namespaced by account identity unless it contains `{mode}`, `{account}`, or
`{scope}` placeholders.

Canonical research uses the offline target replay rather than this script. The
replay requires explicit targets, executes at the next bar's open, charges
`CostModel` commission and slippage, enforces long-only cash limits, and
reports the real buy-and-hold comparator on the same bars and costs. See
`src/replay.py` and `research_replay.py`. There are no archived LLM decisions,
so historical production-strategy reproduction is not possible from this
repository alone. The replay operates on the supplied causal targets; it does
not claim the same strategy as the live bot.

## Setup

> **Prerequisites:** You MUST run `python train.py` at least once before
> starting the live loop (`run_bot.py`) or the backtester (`backtest.py`). Both
> fail fast at startup if `models/model.json` or `models/feature_meta.json` is
> missing, empty, or a 1-byte placeholder, printing a message telling you to
> train first. This prevents trading on a non-existent or corrupt model.

1. Python 3.11+ and install deps:

   Debian/Ubuntu VPS note: there is no bare `python` binary by default -- use
   a virtualenv, which gives you one (recommended, matches
   `deploy/financebot.service`):

       sudo apt install python3-venv python3-pip
       python3 -m venv .venv
       source .venv/bin/activate     # now `python` works inside this shell
       pip install -r requirements.txt

   Or, system-wide alias instead of a venv:

       sudo apt install python-is-python3
       pip install -r requirements.txt

   All later commands (`python train.py`, `python -m pytest -q`,
   `streamlit run dashboard.py`) assume that venv is activated.

2. Set credentials (never hard-coded) — Linux root-owned `/etc/financebot.env`
   (mode `600`):

       # /etc/financebot.env — root-owned, mode 600, never committed
       APCA_API_KEY_ID=your_key_id
       APCA_API_SECRET_KEY=your_secret_key
       FINANCEBOT_PAPER=true
       FINANCEBOT_ENGINE=legacy

   Source it with:

       set -a && source /etc/financebot.env && set +a

   Paper trading is the safe default. Do not set `FINANCEBOT_PAPER=false` during
   this restricted paper-deployment pass.

3. Train the model locally/offline:

       python train.py

4. Prepare a small operator-local live universe:

       cp active_universe.example.json active_universe.json
       # update as_of, then trim to roughly 15-25 symbols for a 2-vCPU/4-GB VPS

5. Run components:

       python run_bot.py                  # env-selected engine, defaults legacy
       python backtest.py --seed 42       # legacy smoke test only, not canonical
       streamlit run dashboard.py         # read-only local monitor

   Dual-horizon engine (opt-in, after legacy is stable):

       python build_feature_store.py      # populate + persist PIT store (once)
       python train_dual.py               # train + register strategist model
       python run_bot.py --engine dual    # strategic + tactical engine

## Legacy Paper VPS Deployment Path

This patch hardens the **legacy** engine for restricted paper execution on a
small Linux VPS. The VPS should do only execution, risk enforcement, broker
reconciliation, state persistence, and logging. Research, model training,
backtesting, sentiment generation, and universe selection remain local/offline.

Recommended order:

1. **Local correctness** -- `python -m pytest -q` must pass with all Alpaca calls mocked.
2. **Prepare universe** -- copy `active_universe.example.json` to `active_universe.json`, update `as_of`, and trim to the initial 15-25 targets.
3. **Paper VPS start** -- run `FINANCEBOT_PAPER=true`, `FINANCEBOT_ENGINE=legacy`, `FINANCEBOT_RISK_PROFILE=micro_live`, and strict universe mode.
4. **Soak and inspect** -- watch loop telemetry, broker-health warnings, cancellation behavior, `order_acks_log.csv` (submissions), the accounting ledger (fills/PnL), FIFO state, and circuit-breaker anchor state.
5. **Dual remains opt-in until soaked** -- `FINANCEBOT_ENGINE=dual` boots only
   after `build_feature_store.py` has populated the persisted PIT store; it still
   refuses (`SystemExit(1)`) on an empty or corrupt store. Promote it to paper
   default only after a clean dual-engine soak.

Example Linux VPS environment:

    export APCA_API_KEY_ID="..."
    export APCA_API_SECRET_KEY="..."
    export FINANCEBOT_PAPER="true"
    export FINANCEBOT_ENGINE="legacy"
    export FINANCEBOT_RISK_PROFILE="micro_live"
    export FINANCEBOT_UNIVERSE_STRICT="true"
    export FINANCEBOT_UNIVERSE_FILE="/opt/financebot/active_universe.json"
    export FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE="25"
    python run_bot.py

Or run it as a service with restart policy, memory cap, and env-file:

    sudo cp deploy/financebot.service /etc/systemd/system/
    sudo systemctl daemon-reload && sudo systemctl enable --now financebot

On a bot that is **already running**, install the `OnFailure=` hook as a drop-in
instead of replacing the unit — installing an outage detector must never require
an outage:

    sudo mkdir -p /etc/systemd/system/financebot.service.d
    printf '[Unit]\nOnFailure=financebot-alert@%%n.service\n' | sudo tee \
      /etc/systemd/system/financebot.service.d/10-onfailure.conf
    sudo systemctl daemon-reload
    systemctl show financebot -p OnFailure   # financebot-alert@financebot.service.service

`Restart=on-failure` is safe **because** a breaker trip is persisted before the
exit (`SPEC-W1-14`): the restart boots into the quarantine / `soak` step-down and
`>= 3` trips refuse to start without `models/breaker_clear.json`. Alerting on a
silent or failed bot (`SPEC-W1-13`): `OnFailure=financebot-alert@%n.service`,
`deploy/financebot-alert@.service` is the alert target that journals the
`[ALERT] unit=<name> …` line (drill-verified, `OPERATIONS.md` §3), with an
optional never-fatal webhook via `FINANCEBOT_ALERT_WEBHOOK`,
`financebot-watchdog.timer` runs `ops/watchdog.py` every 5 minutes (exit 0 ok /
1 warn / 2 critical) and `deploy/journald-financebot.conf` makes the journal
persistent (`Storage=persistent`, `SystemMaxUse=2G`, 30-day retention).

These units and the drop-in are **installed on the reference VPS** (2026-10-26)
with the loop left running (`NRestarts=0`); the full verbatim install/verify
transcript is `OPERATIONS.md` §3. Install with:

    sudo install -m 0644 deploy/financebot-alert@.service \
            deploy/financebot-watchdog.service deploy/financebot-watchdog.timer \
            /etc/systemd/system/
    sudo install -D -m 0644 deploy/journald-financebot.conf \
         /etc/systemd/journald.conf.d/50-financebot.conf
    sudo systemctl daemon-reload && sudo systemctl restart systemd-journald
    sudo systemctl enable --now financebot-watchdog.timer
    sudo systemctl start financebot-watchdog.service    # one immediate tick

**Percent signs in a unit file must be doubled.** `ExecStart` uses
`printf "%%s\n"` because a single `%` opens a *systemd specifier* and `%s`
expands to the user's shell — the original `printf "%s\n"` logged `/bin/bash`
instead of `[ALERT] …` while still exiting `0` (proved with
`systemctl show -p ExecStart`). The escape is applied, reinstalled on the
reference VPS and re-drilled; `tests/test_watchdog.py::test_unit_files_contain_required_directives`
now rejects an unescaped `%s` in any active directive, and
`OPERATIONS.md` §3 item 4 has both raw outputs. Verify a drill with **both**
channels:

    journalctl -t financebot-alert -t financebot-watchdog --since '1 hour ago' | grep ALERT

Drill (expect `exit=2`):

    .venv/bin/python ops/watchdog.py --once --simulate-silence 31m ; echo "exit=$?"

**The watchdog fails closed on "cannot see".** Three signals are tri-state and
`None` never means healthy:

| Signal | Unknown case | Verdict / exit code |
|---|---|---|
| `service_active` | `systemctl is-active` missing, timed out or unparseable | critical → 2 (`cannot_determine_service_state`) |
| `market_data_last` | no market-data artifact | warn → 1 (`missing_market_data`) when provably flat; critical → 2 when holding positions **or** exposure is unknown |
| `positions_open` | `models/inventory_state.json` / `portfolio_state.json` unreadable or corrupt | at least warn → 1 (`unknown_position_exposure`); missing/stale market data or missing broker truth escalate it to critical → 2 |

Corruption of a *present* position artifact is never downgraded to "flat", and a
completely absent one (a host that never traded) is still a verified-flat book.
`systemctl` blindness used to be converted into `service_active=True`; it is now
`critical`, so a monitor that cannot inspect the unit cannot report green.

Broker-truth and market-data freshness are taken as the **newest** of two
independent channels (a `max`, never a lowered threshold): state artifacts
(`models/portfolio_state.json`, `models/inventory_state.json`,
`data/feature_store/records.jsonl`, and `models/bot_state.json` with its
per-pass `last_broker_truth_at` / `last_market_data_at` stamps) **and** the
bot's own journal lines (`[telemetry] pass start: equity=… positions=…` for
broker truth, `[loop] <SYM>: … price=…` for market data). That is why a
legacy-engine host with no `data/feature_store/` now ticks `healthy=true`
against a bot that is provably alive, instead of warning
`missing_market_data` forever. If your engine refreshes a different per-pass
artifact, point `FINANCEBOT_WATCHDOG_MARKET_DATA_PATH` (colon-separated) in
`/etc/financebot.env` at it; an explicitly supplied path is authoritative and
disables the `bot_state.json` fallback (`OPERATIONS.md` §3).

Full procedure in `OPERATIONS.md` §3. Never set `Restart=always` and never delete
`models/risk_state.json` to "clear" a trip.

Expected startup/loop telemetry:

- Universe summary: source path, symbol count, cap, `as_of`, and stale status.
- Startup risk summary: risk profile and active target count.
- Pass summary: elapsed seconds, active target count, processed count, submitted order count, market-open state, broker API error rate when available, and skipped reason counts.
- Overrun warning when elapsed wall time exceeds `LOOP_INTERVAL_SECONDS`; the next pass starts without an extra full-interval sleep.

Why the 15-25 target recommendation:

- `API_CALL_DELAY_SECONDS = 1.0` deliberately rate-limits calls; batched multi-symbol API calls eliminate the old per-symbol slowness.
- `MAX_LIVE_UNIVERSE_SIZE` defaults to `500`, valid up to `5,000`; batched multi-symbol fetches with adaptive 429 backoff keep the first paper deployment fast on a 2-vCPU/4-GB VPS.
- Start smaller than the cap and scale only after telemetry is clean.

Dual VPS execution requires a populated feature store: run
`python build_feature_store.py` (Alpaca bars + FRED + BLS + EDGAR into
`data/feature_store/records.jsonl`), then `python train_dual.py` to register the
strategist's `expected_return` model. Without those artifacts `run_dual()` fails
closed before any broker initialization.

For the local admin model, prefer a separate service boundary (for example
Ollama for simple "local/open-weights models" deployment, or vLLM on a GPU VPS). Give it
read-only access to logs/state by default and route any mutation through a
human-approved command layer.

## Wave-1 post-audit closure (`1E-1` … `1E-3`)

The Wave 1 audit left three gate-level holes that would have let bad evidence or a
mis-typed model through a *green* pipeline. Each is closed in code and pinned by a
regression test:

### `1E-1` — the validation gate checks every numeric fold metric

`src/validation.py::assert_validation_gate` now validates **all ten numeric
`ValidationMetrics` fields** for finiteness:
`n_train`, `n_test`, `rank_ic`, `hit_rate`, `mean_return`, `turnover`,
`max_drawdown`, `net_sharpe`, `cost_adjusted_pnl`, `n_return_windows` — rejecting
`NaN` **and** `±inf` — and also rejects negative or boolean sample counts (a
`n_train=True` is one row only to a truthiness bug). The sample counts matter
because `n_return_windows` is the evidence `G7` relies on and a `NaN` `n_test`
denies that anything out-of-sample was scored. The check walks the dataclass, so
a newly added numeric field cannot silently escape the gate.

### `1E-2` — no path can load a role↔estimator mismatch

`ModelRegistry.load()` / `predict()` now enforce `_ROLE_ESTIMATOR_CONTRACT`
**before any booster file is read**, and `registry.json` is validated when the
registry is opened, so a hand-edited registry that maps `expected_return` to a
`binary:logistic` classifier can neither be opened nor loaded. Previously
`load()` dispatched purely on `art.estimator_type`, so a caller that never ran
`verify()` received hard `{0,1}` labels where the strategist expects a return.

### `1E-3` — daily semantics, a breach-proof 24h window, and real heartbeats

- **`resolution='daily'`** on `PointInTimeFeatureStore` keeps interday features
  and forward labels daily when the same store also holds hourly bars:
  `ret_20` is a 20-**day** return and `horizon=5` is a 5-**day** label, while
  intraday snapshots still see every hourly bar. Before this split, a store that
  had ingested intraday bars silently turned the model's labels into 5-hour
  labels.
- **Legacy 24h rolling PnL** resolves the anchor from the persisted samples and
  evaluates the loss limit against the **nearest-earlier 24h anchor *before***
  rotating/appending today's sample. A 25h-old `1000` anchor with `900` equity is
  a `-100` window and trips; it used to reset the anchor first, compute `0`, and
  keep buying through a real breach. A *partial* window (anchor younger than
  24h) is still evaluated and denies new exposure; no history at all means
  unknown PnL and is also denied.
- **Heartbeats:** the legacy loop stamps `last_broker_truth_at` (trusted broker
  snapshot) and `last_market_data_at` (non-empty bar read) in
  `models/bot_state.json` every pass, alongside its `[telemetry]`
  equity/positions and `[loop]` price journal lines — the signal the dead-man's
  switch ages. Host installation of the persistent journal, the watchdog timer
  and the `OnFailure=` hook is done and verified, including the alert unit's
  `[ALERT]` journal payload (`OPERATIONS.md` §3).

## Determinism

- Training pins `random_state`; the live path is a pure function of the latest
  feature row and (for pivots) the trailing correlation window.
- Backtest sentiment is reproducible with `--seed`.
- FIFO PnL is exact and order-dependent by construction.

## Testing

    python -m pytest -q

Current state (2026-10-27): **`1315 passed, 0 failed, 0 errors, 0 skipped`**
(one benign `websockets.legacy` `DeprecationWarning`; ~257 s). Wave 2 added
regression suites for the retired behaviors and the new machinery:
`tests/test_pivot_guards.py`, `tests/test_crypto_guard.py`,
`tests/test_rate_guard.py`, `tests/test_edge.py`,
`tests/test_horizon_edge_gate.py`, `tests/test_treasury_sweep.py`,
`tests/test_ablation.py`, `tests/test_cost_model.py`,
`tests/test_deploy_gate.py`, `tests/test_research_rd02.py`,
`tests/test_research_rd03.py`, plus additions to `test_replay.py`,
`test_backtest.py`, `test_accounting.py`, `test_strategist.py` and
`test_tactical_executor.py`. The Wave 1 history below is retained because the
fail-closed rules still apply: the two tests that were red —
`tests/test_run_loop.py::test_run_loop_pivots_to_hedge_on_weak_sentiment` and
`::test_run_loop_direct_buy_on_strong_sentiment` — were fixed **at the fixture,
not by relaxing the gate**: their `_wire_loop` harness now seeds a completed 24h
anchor (`anchor_ts` = now − 25h, `anchor_equity` = 10000.0) in its temp
`config.STATE_PATH`, so the correct `SPEC-W1-10` rule "incomplete 24h window ⇒
deny new exposure" no longer starves the routing assertions. The gate still
fails closed on an incomplete window; see `OPERATIONS.md` §5b.

- All Alpaca market-data/order calls and Streamlit/Plotly UI are mocked in
  the fast offline unit layer (per AGENTS.md Rule #8), supplemented by
  mandatory `@pytest.mark.live_data` real-internet read-only tests; order
  submission/cancel stays 100% mocked/blocked in every layer.
- Coverage includes: broker adapter methods, broker risk snapshots, market-clock gating, env runtime defaults,
  immutable risk profiles, guardrail typing/clamping, dynamic circuit breaker cancellation + `sys.exit()`,
  leakage-free features, active-universe schema/precedence/strict failures,
  projected pre-trade risk gates, sentiment scoring, **Macro Hedge Overlay hedge selection**
  (deterministic mocked correlations picking a specific inverse ETF), FIFO edge
  cases (partial / full / empty / oversized / persistence), date-aligned
  sentiment generation, backtest merge alignment, inventory summary math,
  hedge-vs-direct realized PnL breakdown, and dashboard empty-state /
  open-positions / breakdown rendering.
- `tests/test_universe.py` covers missing/invalid/stale/over-cap active universes,
  symbol normalization, candidate count, inverse exclusion, and deterministic env precedence.
- `tests/test_risk_profiles.py` covers exact research/micro/small formulas,
  tightening/clamping/rejected overrides, unknown profiles, and dynamic loss breaches.
- `tests/test_execution_hardening.py` covers equity clock fail-closed behavior,
  crypto eligibility, unknown broker truth, repeated/pending order exposure caps,
  gross exposure exits, non-target exit-only behavior, hedge risk checks, data-cache reuse,
  and circuit-breaker open-order cancellation.
- `tests/test_run_loop.py` is a permanent **integration test** that drives the
  real `src.execution.run()` loop with a stub broker + mocked correlation
  universe (a patched `time.sleep` ends it after one pass). It strictly guards
  dynamic pivot routing plus deterministic startup universe resolution.

### Dual-horizon engine tests

No test may hit Alpaca, SEC, FRED, BLS, EDGAR, or any news provider live — the
entire dual engine is exercised with mocks, doubles, and in-memory stores:

- `tests/test_legacy_contract.py` — freezes every legacy public contract.
- `tests/test_model_registry.py` — missing-role rejection + feature-column order.
- `tests/test_pit_data.py` — `available_at > as_of` exclusion, macro-revision
  vintage, news decay/direction/intensity, missing indicators (no backfill).
- `tests/test_validation_panel.py` — deterministic folds after shuffle, no
  train-after-test / label overlap, embargo covers max label horizon.
- `tests/test_strategist.py` — negative-covariance hedge, zero-variance/singular
  covariance safety, low-effectiveness → no hedge, orphaned-hedge exit, PSD cov.
- `tests/test_portfolio_manager.py` — partial fills, duplicate `fill_id`
  idempotency, sell PnL net of fees, actual (not stale) fill price, major
  reconciliation break.
- `tests/test_risk_machine.py` — every state transition, per-order permissions,
  gradual recovery, and the preserved legacy circuit breaker.
- `tests/test_tactical_executor.py` — orphaned-hedge processing/exit, hard
  `MAX_POSITION_SIZE` re-cap, freeze blocks entries, kill cancels + exits, and a
  kill with unknown rolling PnL persists `last_pnl: null` (never `0.0`) plus
  `trip_reason`. Also the `equity_anchor` persistence contract.
- `tests/test_dual_replay.py` — full mocked strategist→executor→PM→fills replay.
- `tests/test_run_bot_hardening.py` — empty PIT feature store exits before broker initialization.
- `tests/test_startup_contract.py` — the live startup contract: missing
  `expected_return` aborts **before** `Broker()` (broker monkeypatched to raise),
  low price/feature coverage aborts with the missing symbols listed, stale prices
  count as 0 coverage, and the happy path returns a report first.
- `tests/test_tactical_contract.py` — `REQUIRED_LIVE_MODEL_ROLES ==
  ("expected_return",)`, `"regime"` in `DETERMINISTIC_ROLE_CONTRACT`, and a direct
  `TacticalExecutor` construction with an empty registry raises.
- `tests/test_macro_connectors.py` — FRED/BLS/EDGAR parsing, publication-lag
  and retrieval-stamp vintage safety, rate limiting, fail-closed transport
  failures, and store population. Offline unit tests mock transports and
  order submission; mandatory `@pytest.mark.live_data` real-internet
  read-only tests verify live feeds, with order writes 100% mocked/blocked.
- `tests/test_macro_vintage.py` — revised macro values append a new vintage
  instead of overwriting, an earlier vintage's `available_at` is immutable,
  as-of queries select the historical vintage, re-ingest is idempotent, and SEC
  `acceptanceDateTime` is preferred over `filingDate` (with the conservative
  fallback).
- `tests/test_intraday_pit.py` — intraday bars become available only at
  completion, `build_intraday_snapshot` fills `last_price` over a 120-minute
  lookback without using an in-progress bar, daily and intraday records coexist,
  and orders price off a fresh bar rather than yesterday's close. Also pins the
  daily-fallback PROVENANCE (`last_price_is_daily` / `lineage.price_sources`)
  and runs a real `PointInTimeFeatureStore` (daily closes only) through
  `TacticalExecutor.process_symbol`: a fresh daily close reports
  `price_source=daily_close`, a stale one is refused with `stale_price`.
- `tests/test_horizon_edge_gate.py` — the 1-day hurdle is
  `max(MIN_TRADE_EDGE_BPS, ROUND_TRIP_COST)`, a multi-day horizon scales the
  per-day floor, missing `horizon_days`/stale `as_of` fail closed, and exits are
  never gated. Price-source tests cover the real-store daily fallback
  (`daily_close` fresh vs. stale) and the `lineage` provenance marker.
- `tests/test_model_io_estimator.py` — regressor/classifier dispatch, required
  `estimator_type`/`objective`, role↔estimator mismatch rejection, and
  `evidence_grade` refusal on `save_registry_artifact`.
- `tests/test_validation_gate.py` — the `assert_validation_gate` rules (folds,
  literal leakage checks, finite metrics, performance folds) and the
  `--accept-ic-only` stamping path.
- `tests/test_risk_fail_closed.py` — corrupt/unreadable/unknown-enum risk state
  loads as `KILL_PROCESS`, the file is not overwritten, and state writes are
  atomic.
- `tests/test_breaker_quarantine.py` — durable breaker quarantine
  (`SPEC-W1-14`): the trip is on disk (`fsync` + `os.replace`) before `sys.exit`,
  a 5-iteration restart loop can never re-arm `growth_live` (even with
  `ALLOW_UNEARNED_PROMOTION=true`), the ladder escalates 24h→48h→96h→7d, a
  quarantined boot stays `KILL_PROCESS`, expiry steps down to
  `FREEZE_NEW_ENTRIES` (never `NORMAL`), `>= 3` trips require a valid
  `models/breaker_clear.json` (invalid/stale/naive clears are rejected),
  wall-clock rollback, torn temp files, corrupt state and a failed `os.replace`
  all fail closed, and a kill with unknown rolling PnL persists `"last_pnl":
  null` + `trip_reason` in BOTH durable copies (never a fabricated `0.0`).
- `tests/test_rolling_pnl.py` — rolling PnL uses the nearest-earlier 24h anchor
  (not the oldest sample), missing history returns `None` and blocks entries,
  and an incomplete window is reported while still enforcing the limit. Also the
  anchor PERSISTENCE round trip: the executor publishes `equity_anchor`, the
  risk machine writes it to `risk_state.json`, and a fresh executor recovers the
  exact `(ts, equity, window_complete)` + `rolling_24h_pnl` after
  `equity_curve.jsonl` is deleted (legacy `anchor_ts`/`anchor_equity` and
  `window_complete` derivation included) — and keeps it for the **following**
  ticks and a second restart (`NOW`, `NOW + 5m`, `NOW + 10m`: `50.0` / `60.0` /
  `70.0`, always `window_complete=True`, anchor always the recovered
  `NOW - 24h` sample, re-seeded into the curve exactly once).
- `tests/test_staleness.py` — missing timestamps are stale, an unknown order
  count (`-1`) blocks entries, and an unknown API error rate is `1.0`.
- `tests/test_promotion_evidence.py` — ledger-backed promotion: positive ledger
  passes, negative/too-few/missing/unreconciled evidence fails, a fabricated
  positive `trades_log.csv` cannot pass, the slippage-p95 gate holds, and the
  ledger is opened read-only.
- `tests/test_accounting.py` — Decimal replay, idempotent activity ingestion,
  reconciliation and `trading_evidence()` contracts.
- `tests/test_pit_persistence.py` — JSONL round-trip, vintage gating after
  reload, corrupt-file fail-closed behavior, `latest_available_at()` telemetry.
- `tests/test_max_sharpe_optimizer.py` — tangency beats heuristic on crafted
  correlated inputs, determinism, long-only + cap compliance, degenerate-mu
  fallback, and every macro regime transition.
- `tests/test_train_dual.py` — panel builder leakage safety (label_end_time >
  timestamp, labels inside stored history) on a synthetic store.
- `tests/test_cash_account_guards.py` — settled-funds gate (submit/block/
  fail-closed/fallback/pending-release/config-off), sells exempt, and every
  turnover-dampener rule (scale, cooldown, reduction passthrough, disable).
- `tests/test_promotion_gate.py` — growth_live arming blocked without
  ledger-backed fills / short history / negative PnL / slippage-p95 breach /
  KILL state / active quarantine; a qualifying ledger record passes; CSV rows
  are only an advisory count check; lower tiers never gated; override banner
  path (which still cannot bypass a corrupt/KILL state or quarantine).
- `tests/test_risk_profiles.py` + growth_live exact formulas at $10k/$25k
  anchors, tighten-only overrides, and gated-profile set contract.
- `tests/test_live_news_pipeline.py` & `tests/test_w7_06l_live_news_wiring.py` —
  mandatory real-internet read-only live news verification suite + offline
  wiring tests for `ops/intel_collector.py` (`deploy/financebot-intel.timer`),
  real-time GDELT (`DOC 2.0` + `Context 2.0` fallback), live Alpaca News
  (`src/intel/connectors/alpaca_news.py`), live GPR `.xls` (`xlrd`), SEC 8-K,
  FRED, Policy RSS, 4-Gate Filter, live AI digestion (`IntelDigestor`),
  required-live-news startup gate (`src/startup_contract.py`), and live news
  wiring in `generate_sentiment.py`, `curate_universe.py`, and
  `ops/venues_paper_runner.py`.
- `tests/test_w7_06k_pm_post_cutoff_backtest.py` — leakage-proof post-cutoff
  Polymarket forecaster backtest (`ops/fetch_polymarket_pit_history.py` +
  `ops/run_pm_post_cutoff_backtest.py`), pinning OpenRouter release-date floors
  for the two historical bake-off backtest models (`2026-10-18T00:00:00Z` and
  `2026-11-10T00:00:00Z`; exact pins live in the test file), blind-before-odds prompt
  sanitization (`odds_seen=False`), strict PIT GDELT filtering, isolated
  `BacktestBudgetLedger` spend ceiling (`--max-spend-usd 1.00`), conservative
  `+200 bps` spread haircut + quadratic taker fees + exact `intel_cost`
  scoring, paired day-blocked bootstrap 95% CIs, 10-bin ECE, and AST
  zero-real-money guard.

## Notes / Next Steps

**Wave 2 status (2026-10-27):** code, tests, docs and the **reviewer gate** are
closed; the suite is green at **1315 passed**. The full Wave 2 **reviewer
re-score** (`SPEC-W2-01`..`SPEC-W2-12` scored PASS/FAIL with `file:line`/test-id
evidence) is recorded at `acf3302`: **12 PASS / 0 FAIL** (`Summary: 12 PASS /
0 FAIL -- wave accepted`), and `ops/deploy_gate.py` accepted that clean tree --
**`ALLOWED`**, `gate_exit=0`, run `20261027-125428` (`git_commit=acf33026ad4…`,
`git_dirty=false`). The named gaps for `SPEC-W2-08` (applied and
FIFO-reconciled SGOV sweep), `SPEC-W2-09` (all shared-cost-model markers),
`SPEC-W2-10` (midpoint spread derivation + regenerated RD-02 costs),
`SPEC-W2-11` (DISCARD cost alignment + shared-date paired bootstrap) and
`SPEC-W2-12` (docs/vault sync) are fixed and re-scored PASS. **The only open
item is the operator's live-deploy decision** (`OPERATIONS.md` §1 four-step
procedure, §7): `/opt/financebot` still runs the 2026-10-24 build, and a gate
`ALLOWED` is a pre-deploy evidence check, never a deploy. Note that the
acceptance belongs to the clean `acf3302` tree -- this docs-only update leaves
the tree dirty, so a gate re-run reports `BLOCKED -- working_tree_dirty` until
it is committed and the report is regenerated. The latest ablation report (run
`20261027-125428`, evidence-identical to `20261027-114700`) is a deterministic
synthetic fixture, not live venue data; the forward-paper window (>=100 fills
over 6-8 weeks) has not run. Nothing here is a profitability claim.

- Do not re-enable the retired behaviors without new paired evidence:
  `MACRO_HEDGE_OVERLAY_ENABLED`, `CRYPTO_SPOT_EXECUTION_ENABLED` and the sweep
  flag are env-gated and loudly logged, not silently default-on.
- Tune `INVERSE_SAFE_LIST` / `HEDGE_CORR_LOOKBACK_DAYS` only inside the overlay
  path; they no longer control a default hedge menu.
- Tune features in `src/data.FEATURE_COLUMNS` and hyperparameters in
  `src/validation.DEFAULT_PARAMS`; both flow through validation automatically.
- Rate-guard thresholds are recorded in every ablation report; change them with
  a paired run, not by editing constants in place.
- The FinRobot daily report is consumed as a pre-computed file; generating it is
  out-of-band by design to keep the LLM out of the latency-critical path.
- Re-run the ablation and the deploy gate after any strategy change; a green
  pytest run alone is never deploy evidence.
