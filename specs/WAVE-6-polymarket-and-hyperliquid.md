---
project: financebot
wave: 6
slug: polymarket-and-hyperliquid
title: "Wave 6 — Polymarket Paper/Calibration Gym, Hyperliquid Paper Track & Final 4-Way Ablation"
requirements: [FBOT-08, FBOT-09, FBOT-07]
status: detailed-spec
authored: 2026-10-26
baseline_commit: af8b537705d7b1fd7b0c7df46b09ea4f650ba895
depends_on: WAVE-1..5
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

# Wave 6 — Prediction-Market & Crypto Venue Tracks + Final Ablation

Final goal: production-ready **risk-adjusted, net-profitable autonomous multi-asset trading and
prediction-market platform**. Wave 6 builds the two evidence-gated **paper-only** venue tracks, then
runs the final four-way causal ablation and the promotion/go-no-go decision against the
pre-registered kill criteria.

**Paper only.** No real-money Polymarket/Kalshi/Hyperliquid order path, no signing key, no mainnet
write. `FINANCEBOT_PAPER=true` stays.

## 0. Entry gate

| # | Condition |
|---|---|
| E1 | Waves 1–5 `PASS` and committed |
| E2 | Wave 3 connectors + book recorder exist and are fixture-tested |
| E3 | Wave 2 replay is the only evidence path; Wave 5 kill switch works |
| E4 | No venue API key/signing secret is required for the paper tracks (public read + local simulator) |

## 1. Coverage map

| Requirement | Wave 6 sub-scope | Items |
|---|---|---|
| **FBOT-08** | Blind `p_ex_market`, depth-walked VWAP cost, conservative edge + fractional Kelly + caps, scoring ledger, zero real-money path | `SPEC-W6-01` .. `SPEC-W6-05` |
| **FBOT-09** | Read-only mainnet collector, paper/testnet delta-neutral funding arb, 1 bp maker-limit breakouts, funding/margin/liquidation accounting, no mainnet order path | `SPEC-W6-06` .. `SPEC-W6-09` |
| **FBOT-07** (final) | Four-way ablation V0–V3, forward paper evidence, promotion/quarantine decision, deploy gate | `SPEC-W6-10` .. `SPEC-W6-12` |
| discipline | docs/commit/reviewer | `SPEC-W6-13` |

## 2. Global invariants

1. **Blind estimate first.** `p_ex_market` is written and fsynced **before** any market-odds fetch.
2. **Costs are depth-walked, not assumed.** No mid-price fills; no last-level extrapolation.
3. **Conservative edge only.** Use a lower confidence bound for `p_L`; refuse when depth, fees,
   buffer, intel cost or cluster caps cannot be cleared.
4. **No real signing key / order path** in either venue module; tests assert unreachable order
   methods.
5. **Every resolved contract is scored** — no silent forgetting of losses.
6. **No deploy** without the final ablation + forward-paper evidence and the Wave 6 reviewer gate.

---

## SPEC-W6-01 — Polymarket paper module + blind `p_ex_market` (before odds)

**Covers:** FBOT-08(a).

### Contract — `src/venues/polymarket_paper.py`

```python
POLYMARKET_PAPER_VERSION = "1.0.0"

@dataclass(frozen=True)
class BlindEstimate:
    market_id: str
    decided_at: datetime
    probability: float                 # 0..1
    lower_bound: float                 # p_L, e.g. 5th percentile / conservative shrink
    rationale: str
    evidence_event_ids: tuple[str, ...]
    model_or_rule: str                 # "system2:<model>" | "deterministic:<rule>"
    prompt_hash: str | None
    odds_seen: bool = False             # must be False at write time

@dataclass(frozen=True)
class PaperPosition:
    market_id: str
    side: Literal["YES", "NO"]
    contracts: float
    entry_vwap: float
    fee_paid: float
    opened_at: datetime
    cluster_id: str
    blind_estimate_id: str

class PolymarketPaperEngine:
    def __init__(self, *, store, ledger_path, clock=..., config=...) -> None: ...
    def estimate_blind(self, market: "MarketMeta", *, evidence) -> BlindEstimate: ...
    def on_book(self, snapshot: BookSnapshot, *, now: datetime) -> list[PaperPosition]: ...
    def on_resolution(self, market_id: str, outcome: int, *, resolved_at: datetime) -> "Settlement": ...
```

Rules:

- `estimate_blind()` must persist the estimate with an append-only ledger write + `fsync`, and assert
  `odds_seen=False`; the method must not receive book/price data at all (type-level separation: the
  `MarketMeta` carries question/rules/resolution time, no quotes).
- The engine refuses to trade a market without a persisted blind estimate whose `decided_at` precedes
  the first book snapshot used for execution.
- Market metadata (question, rules, close time, token ids) is immutable and stored at first sight.

Invariants:

- `I1` Books are never read before the blind estimate is durable (audit test with a fake store that
  raises if `on_book` is called first).
- `I2` The blind estimate is reproducible (model/rule + prompt hash + evidence ids) and cannot be
  edited after the fact (append-only).
- `I3` A market with ambiguous resolution rules is refused (never traded).
- `I4` No signing key/order method exists in the module (import/AST guard).

### Required tests

`tests/venues/test_polymarket_blind.py`: write-before-odds ordering; tamper detection; ambiguous
rules refused; no-order-path guard; clock/UTC handling; reproducibility.

---

## SPEC-W6-02 — Depth-walked VWAP ask cost `c_Y(Q)` + fees + execution buffer

**Covers:** FBOT-08(b).

### Contract

```python
@dataclass(frozen=True)
class ExecutionCost:
    contracts: float
    vwap: float
    worst_price: float
    levels_consumed: int
    venue_fee: float
    execution_buffer: float
    intel_cost: float
    all_in_cost_per_contract: float          # c_Y(Q)
    depth_capped: bool

def depth_walked_cost(snapshot: BookSnapshot, *, side, notional: float,
                      fee_bps: float, buffer_bps: float,
                      intel_cost_usd: float, max_depth_pct: float) -> ExecutionCost: ...
```

Formulas (YES/ask side shown; NO uses the complementary book):

```
Q            = min(requested_notional, max_depth_pct * visible_depth_notional)
levels       = asks ascending by price, q_i = min(level_notional, remaining)
vwap         = Q / Σ (q_i / p_i)                    # notional-weighted harmonic = avg price paid
venue_fee    = fee_bps/1e4 * Q
exec_buffer  = buffer_bps/1e4 * Q
intel_cost   = C_intel (allocated to this trade; if amortized: C_intel/Q per contract)
c_Y(Q)       = (vwap + fee_per_contract + buffer_per_contract)
c_Y_per_$    = c_Y(Q)                               # per $1 of notional
refuse       iff remaining > 0 (insufficient depth) or Q < MIN_CONTRACTS
```

Invariants:

- `I1` `vwap` equals the exact share-weighted average price (test vs hand-computed ladder).
- `I2` Insufficient depth ⇒ refusal, never partial silent fill with extrapolated price.
- `I3` Fees and buffer are charged per notional and reported separately from the VWAP.
- `I4` `max_depth_pct` caps consumption of visible depth (default 20 %); the cap is recorded.
- `I5` The same function is used by replay and live-paper execution (one implementation).

### Required tests

`tests/venues/test_polymarket_cost.py`: VWAP exactness on multi-level ladders; NO-side complement;
insufficient depth; fee/buffer math; depth cap; zero/negative notional rejected; determinism.

---

## SPEC-W6-03 — Conservative edge inequality + fractional binary Kelly with caps

**Covers:** FBOT-08(c).

### Contract

```python
@dataclass(frozen=True)
class TradeAuthorization:
    authorized: bool
    edge: float
    kelly_full: float
    kelly_fractional: float
    size_usd: float
    contracts: float
    cluster_exposure_pct: float
    reasons: tuple[str, ...]

def authorize_trade(
    *, p_lower: float, payoff: float, market_cost: float, required_margin: float,
    intel_cost_usd: float, contracts: float, kelly_fraction: float, caps, portfolio,
) -> TradeAuthorization: ...
```

Formulas (exactly as specified in `Vision.md`, with variables defined):

```
conservative edge surplus = p_L * r - c_Y(Q) - m - C_intel / Q
authorize iff surplus > 0

binary Kelly (buy at c, payout 1):
  f* = (p_L - c) / (1 - c)                    c = c_Y(Q) per $1
  f_used = kelly_fraction * f*                (kelly_fraction default 0.25)
  caps:
    f_used <= MAX_MARKET_PCT          (e.g. 0.05 of equity)
    Σ same-cluster f_used <= MAX_CLUSTER_PCT   (e.g. 0.15)
    contracts <= MAX_DEPTH_PCT * visible_depth  (already in SPEC-W6-02)
    f_used >= MIN_POSITION_PCT (else skip, no dust)
```

where:

- `p_L` = conservative lower bound of the calibrated probability (e.g. 5th percentile bootstrap or
  `p - z*se`, documented).
- `r` = payout per contract (`1.0` for a binary YES, `1/market_price` only if the instrument is
  quoted in probability terms — document which; default `1.0`).
- `c_Y(Q)` = all-in cost per contract from `SPEC-W6-02`.
- `m` = required risk-capital/margin charge per contract (0 for fully-paid binary, non-zero if margin).
- `C_intel/Q` = intel cost allocated per contract (never silently zero).
- `Q` = number of contracts.

Invariants:

- `I1` Any non-positive surplus ⇒ refusal with the failing term named.
- `I2` Kelly uses `p_L` (not the point estimate), so it is conservative by construction.
- `I3` Caps are enforced independently and the binding cap is reported.
- `I4` No trade if any input is missing/NaN/stale (fail closed).
- `I5` `contracts` is recomputed from `size_usd` and cost, then re-capped; no rounding up.

### Required tests

`tests/venues/test_polymarket_edge.py`: surplus positive/zero/negative; missing intel cost;
Kelly known-answer; fractional scaling; each cap binding; NaN/stale refusal; dust rejection; no
rounding up.

---

## SPEC-W6-04 — Scoring ledger: Brier, log-loss, Brier skill vs market, paper PnL

**Covers:** FBOT-08(d).

### Contract — `src/venues/scoring.py` + ledger tables

```python
@dataclass(frozen=True)
class ContractScore:
    market_id: str
    model_prob: float
    market_prob_at_entry: float
    outcome: int                    # 0/1
    brier_model: float
    brier_market: float
    log_loss_model: float
    log_loss_market: float
    brier_skill: float              # 1 - brier_model / brier_market
    paper_pnl: float
    fees: float
    intel_cost: float
    resolved_at: datetime

def score_contract(...) -> ContractScore: ...
def aggregate_scores(scores, *, by="all") -> "ScoreSummary": ...
```

Formulas:

```
brier(p, y)     = (p - y)^2
logloss(p, y)   = -(y*ln(p) + (1-y)*ln(1-p)), p clipped to [1e-6, 1-1e-6]
brier_skill     = 1 - brier_model / brier_market          (market baseline = entry VWAP/mid)
paper_pnl       = contracts * (outcome - entry_vwap) - fees - intel_cost
```

Ledger (SQLite, append-only, separate from the trading ledger):

```
market_scores(market_id PK, model_prob, market_prob, outcome, brier_model, brier_market,
              brier_skill, log_loss_model, log_loss_market, paper_pnl, fees, intel_cost,
              resolved_at, score_version)
```

Invariants:

- `I1` Every resolved market with a paper position has exactly one score row (idempotent by
  `market_id`; re-scoring with different data is a new version, not a silent edit).
- `I2` Market baseline uses the market probability actually available at entry (no hindsight).
- `I3` PnL includes all fees + intel cost; carry/other tracks are not mixed in.
- `I4` Aggregates report n, mean Brier, mean log-loss, skill, PnL, and CI; no significance claim
  under `MIN_CONTRACTS` (e.g. 30).
- `I5` A contract with unknown outcome is `pending`, never scored as a loss or win.

### Required tests

`tests/venues/test_polymarket_scoring.py`: known-answer Brier/log-loss/skill; p=0/1 clipping;
PnL with fees+intel; idempotent scoring; pending handling; min-n labeling; CI math.

---

## SPEC-W6-05 — Polymarket zero real-money path

**Covers:** FBOT-08 (safety).

Invariants (all tested):

- `I1` No private key, API secret, signing library, or order-submitting HTTP method is imported in
  `src/venues/polymarket_paper.py` (AST + import allow-list test).
- `I2` The module only calls public read endpoints (a URL allow-list test).
- `I3` `FINANCEBOT_PAPER=false` cannot enable a Polymarket order path (there is none).
- `I4` Any future order path must be a separate, explicitly reviewed module with its own spec; this
  module fails closed if asked to trade real capital.
- `I5` Secrets scanning test: no `PRIVATE_KEY`, `SIGNATURE`, `API_SECRET` literals in the repo.

### Required tests

`tests/venues/test_polymarket_safety.py`: import guard; URL allow-list; paper-only assertion; secret
scan; no order method.

---

## SPEC-W6-06 — Hyperliquid read-only mainnet collector

**Covers:** FBOT-09 (read-only).

### Contract — `src/venues/hyperliquid_paper.py`

```python
HYPERLIQUID_VENUE_VERSION = "1.0.0"

@dataclass(frozen=True)
class HlMarketSnapshot:
    symbol: str                 # "BTC", "ETH"
    exchange_ts: datetime
    received_at: datetime
    mark_price: float
    mid_price: float
    bid: float
    ask: float
    funding_hourly: float       # fraction per hour (e.g. 0.0000125)
    open_interest: float
    book: BookSnapshot

class HyperliquidReadOnlyCollector:
    def __init__(self, *, transport=..., now=...) -> None: ...
    def snapshot(self, symbols=("BTC", "ETH")) -> tuple[HlMarketSnapshot, ...]: ...
    # NO order methods by design
```

Rules:

- Uses only `MAINNET_API_URL` public info endpoints (and the public WebSocket if needed); never the
  exchange/signing endpoint.
- Every number validated: `bid <= mid <= ask`, positive prices, finite funding.
- `funding_hourly` is stored as a fraction/hour and also reported as `APR = funding_hourly * 24 * 365`.
- Adapter is swappable for tests (`transport` injection).

Invariants:

- `I1` A test enumerates the public API surface and asserts **no** `order`/`exchange`/`sign` method is
  reachable from this class.
- `I2` Mainnet usage is read-only (URL allow-list).
- `I3` Malformed payloads ⇒ typed error, no partial snapshot.
- `I4` Timestamps are UTC and `received_at >= exchange_ts`.

### Required tests

`tests/venues/test_hyperliquid_readonly.py`: snapshot parsing; bid/mid/ask ordering; APR math;
malformed payload; URL allow-list; no order methods; clock/skew flag.

---

## SPEC-W6-07 — Delta-neutral funding-rate arbitrage (paper/testnet)

**Covers:** FBOT-09(a).

### Contract

```python
@dataclass(frozen=True)
class FundingArbPlan:
    symbol: str
    spot_qty: float
    perp_qty: float
    entry_basis_bps: float
    funding_apr: float
    fees_round_trip_bps: float
    expected_net_apr: float
    margin_required: float
    liquidation_buffer_bps: float
    authorized: bool
    reasons: tuple[str, ...]

def plan_funding_arb(snapshot, *, equity, fee_bps_maker, fee_bps_taker,
                     hurdle_apr, max_leverage, maintenance_margin_rate) -> FundingArbPlan: ...
```

Formulas:

```
funding_apr            = funding_hourly * 24 * 365
round_trip_fees_bps    = spot_entry + spot_exit + perp_entry + perp_exit (taker or maker as modelled)
basis_entry_bps        = (perp_mid / spot_mid - 1) * 1e4
expected_net_apr       = funding_apr - round_trip_fees_bps/1e4 * turnover_per_year
                       - |basis_entry_bps|/1e4 * convergence_per_year
authorize iff expected_net_apr > hurdle_apr
          and funding_apr > 0
          and |basis_entry_bps| <= MAX_BASIS_BPS
          and liquidation_buffer_bps >= MIN_LIQ_BUFFER_BPS

short perp liquidation (isolated, approx):
  liq_price ≈ entry_perp * (1 + 1/leverage - maintenance_margin_rate)
  liquidation_buffer_bps = (liq_price / mark_price - 1) * 1e4
```

Paper simulator:

```
on each hourly funding tick:
  funding_pnl = -perp_qty * mark_price * funding_hourly     (short receives when funding > 0)
  apply fees on entry/exit; mark-to-market spot + perp; equity = cash + spot value - perp liability
  if mark crosses liq_price -> liquidate at liq price, record liquidation, stop track
```

Invariants:

- `I1` Entry only when the all-in expected net APR clears the hurdle (fees + spread + convergence).
- `I2` Spot and perp quantities are equal and opposite (delta ≈ 0) within a tolerance; a test asserts
  the residual delta.
- `I3` Funding accrual is applied hourly with the correct sign; a known fixture reproduces the exact
  cumulative funding.
- `I4` Margin, maintenance margin and liquidation are accounted; a liquidation ends the position and
  is scored.
- `I5` No mainnet order path; paper/testnet simulator only.

### Required tests

`tests/venues/test_funding_arb.py`: APR math; hurdle rejection below fees; basis cap; sign of funding
PnL; hourly accrual fixture; delta neutrality; liquidation trigger and buffer; no-order guard.

---

## SPEC-W6-08 — Maker-limit (1 bp) multi-day breakouts with full accounting

**Covers:** FBOT-09(b).

### Contract

```
strategy: BTC/ETH, multi-day macro/momentum breakout (donchian/ATR per Wave 2 signal)
entry:    maker limit at/inside the touch, 1 bp fee, must be filled (no taker fallback unless
          MAX_TAKER_FEE_BPS allows and the net edge still clears SPEC-W2-04)
holding:  multi-day; funding paid/received each hour; margin + liquidation maintained
exit:     maker limit on target/stop; forced market exit only on liquidation/risk kill
```

Formulas:

```
entry_fee_bps    = 1.0 (maker)
round_trip_bps   = 2 * maker_fee_bps + spread_paid_bps + slippage_bps
expected_hold    = days_to_target (from signal) ; funding_cost = Σ funding_hourly over hold
net_edge_bps     = breakout_expected_move_bps - round_trip_bps - funding_cost_bps
authorize iff net_edge_bps > 0 and risk caps pass (SPEC-W2-04 hurdle)
liquidation      = same isolated-margin formula as SPEC-W6-07
```

Invariants:

- `I1` Maker fee is exactly 1 bp in the model; a taker fill is either refused or explicitly priced
  and re-checked against the net edge.
- `I2` Multi-day holding costs (funding) are accrued, not ignored.
- `I3` Margin and liquidation are accounted; leverage cap enforced (`max_leverage`).
- `I4` No mainnet order path.
- `I5` Results are scored through Wave 2 replay (`CostModel` + venue fee), not a separate PnL path.

### Required tests

`tests/venues/test_maker_breakout.py`: 1 bp fee; taker fallback refusal; funding accrual over days;
net edge gate; leverage/liquidation; replay integration (same cost model).

---

## SPEC-W6-09 — Hard no-mainnet-write guarantee for Hyperliquid

**Covers:** FBOT-09 (safety).

Invariants (all tested):

- `I1` `src/venues/hyperliquid_paper.py` exposes no method that submits/cancels/signs an order; an
  AST + runtime attribute test asserts `{"order","exchange","sign","cancel","modify"}` are absent.
- `I2` The only URLs used are public read endpoints; a URL allow-list test.
- `I3` The SDK import (if used) is limited to info/market-data clients; no `Exchange` client, no
  private key loader.
- `I4` A paper flag is not required to be safe — the module is structurally read-only/simulated.
- `I5` A future live adapter requires a new spec, separate review, explicit owner approval and a
  different module.

### Required tests

`tests/venues/test_hyperliquid_safety.py`: AST/attr guard; URL allow-list; no private-key loader;
no `Exchange` import; simulated-trading-only assertion.

---

## SPEC-W6-10 — Final four-way causal ablation (V0–V3)

**Covers:** FBOT-07 (final).

### Variants (from `WAVE-2` `SPEC-W2-08`, now complete)

| ID | Variant |
|---|---|
| V0 | Baseline Legacy (Active Pivot, crypto churn, market orders, no rate guard) |
| V1 | Legacy minus bleed (Wave 2 `SPEC-W2-01..05`) |
| V2 | Dual-Horizon Quant (strategist/tactical, net-edge, limit orders, SGOV) |
| V3 | Dual-Horizon + Intel v2 + System 1 + SGOV sweep (Waves 3–5 enabled only where their gates passed) |

Requirements:

- Same window, symbols, costs, and seeds; paired bootstrap (block by day) for every delta.
- Metrics: net expectancy (USD and bps), hit rate, turnover, max drawdown, net Sharpe, CAGR where
  applicable, AI spend, venue fees, SGOV carry (separate), trade counts, CI.
- Report both `V3 vs V2` (incremental value of intel/System 1) and `V2 vs V1`, `V1 vs V0`.
- If any Wave 3–5 component did not pass its gate, V3 is run **without** that component and the report
  states exactly what was excluded — V3 is never fabricated as "all features on".
- Explicit "what remains unproven" section.

Invariants:

- `I1` No variant tuned on the evaluation window.
- `I2` Paired comparisons use identical dates/events; unpaired comparisons are labelled invalid.
- `I3` Minimum trade count for a significance claim (`MIN_TRADES_FOR_CLAIM`, e.g. 100); else
  `insufficient_evidence`.
- `I4` The report is reproducible from committed code + fixture/labelled data (or documented private
  market data with hashes).
- `I5` The deploy gate (`SPEC-W2-09`) consumes this report; no deploy without it.

### Required tests

`tests/venues/test_final_ablation.py`: four-variant schema; paired deltas; excluded-component
reporting; insufficient-evidence path; reproducibility hash; deploy-gate integration.

---

## SPEC-W6-11 — Forward paper evidence collection (pre-registered window)

**Covers:** FBOT-07 + `OPERATIONS.md` §7 pre-registered kill criteria.

### Contract

Pre-registration (written **before** collecting the window):

```
start_at, end_at                    (6–8 weeks per OPERATIONS.md §7)
min_additional_fills >= 100         at small size
primary metric                      net-of-cost expectancy per trade (bps) and total
secondary                           risk-adjusted return, max drawdown, exposure, fill count
kill criteria                       net expectancy <= 0 over the window => declare the price-model
                                    thesis dead and rebuild the signal, not the platform
promotion criteria                  net expectancy > 0 with CI lower bound > 0, drawdown within
                                    the pre-registered risk budget, and the Wave 6 reviewer gate
```

Deliverable `artifacts/research/W6-forward-paper.md`:

- Window dates, environment (`FINANCEBOT_PAPER=true`, profile, universe), commit hash.
- Fill count and net expectancy with CI; per-venue breakdown (equities, SGOV carry, Polymarket paper,
  Hyperliquid paper).
- Reconciliation status from `src/accounting.py` (unreconciled = 0 for a valid result).
- The pre-registered thresholds as written before the window started (verbatim, unedited).

Invariants:

- `I1` The window and thresholds are pre-registered before data collection; the report cannot move
  the goalposts.
- `I2` Paper PnL uses ledger fill truth, not reference prices.
- `I3` Carry and venue-specific PnL are reported separately and excluded where the claim is about
  trading alpha.
- `I4` An inconclusive or negative result is reported plainly; no narrative substitution.
- `I5` No real-money enablement occurs as part of this item.

### Required checks/tests

`tests/venues/test_forward_paper.py`: pre-registration schema; fill-count gate; CI computed;
carry separation; reconciliation-gap blocks validity; window/commit recorded.

---

## SPEC-W6-12 — Go/no-go, promotion/quarantine decision record and deploy gate

**Covers:** FBOT-07 (final decision), FBOT-02 interaction.

### Contract

`ops/final_decision.py` (pure function + CLI) consumes the forward-paper artifact + the final ablation
report + the Wave 6 reviewer table and emits exactly one of:

| Decision | Condition | Effect |
|---|---|---|
| `PROMOTE` | net expectancy > 0 with CI lower bound > 0, ≥100 fills, drawdown within budget, reconciliation 0, reviewer all PASS | eligible for the operator's separate real-capital decision (never automatic) |
| `STAY_SOAK` | positive point estimate but CI includes 0, or <100 fills, or any unverified item | keep paper/soak; extend the window with a newly pre-registered one |
| `KILL_CRITERIA` | net expectancy <= 0 over the window | declare the price-model thesis dead; trigger a signal rebuild (`OPERATIONS.md` §7) — **not** a platform rewrite and **not** a narrative |
| `BLOCKED` | missing/invalid artifacts, reconciliation gaps, reviewer FAIL, or real-capital path detected | no decision is made; fix and re-run |

The decision record (`artifacts/research/W6-decision.md`) stores: decision, inputs (artifact hashes),
commit, date, reviewer table, and the explicit statement of what remains unproven. Promotion is
never executed by the script; it only declares eligibility and records the evidence.

Invariants:

- `I1` The decision is a pure function of the pre-registered inputs; no manual override flag exists.
- `I2` `PROMOTE` cannot be emitted while any Wave 1–6 `SPEC-*` item is `FAIL`.
- `I3` `KILL_CRITERIA` is reachable and tested — a negative-expectancy fixture must produce it.
- `I4` No real-capital action, signing key, or venue write occurs in this module (safety test).
- `I5` The deploy gate (`SPEC-W2-09`) refuses any deploy whose commit/report do not match the record.

### Required tests

`tests/venues/test_final_decision.py`: each decision path; CI-boundary; reviewer-FAIL ⇒ `BLOCKED`;
reconciliation gap ⇒ `BLOCKED`; hashes/commit mismatch ⇒ `BLOCKED`; kill-criteria fixture; no
side-effect/order path; deploy-gate integration.

---

## SPEC-W6-13 — Docs, changelog, commit, reviewer gate

1. `README.md`: `src/venues/` architecture, blind-estimate protocol, cost/Kelly formulas, scoring
   ledger, funding-arb/maker-limit accounting, paper-only guarantees, final ablation command.
2. `README_SIMPLE.md`: "two extra paper-only tracks, both scored honestly; no real money".
3. `CHANGELOG.md`: Added venue modules/scoring/ablation; Changed nothing in live capital.
4. `OPERATIONS.md`: kill-criteria status, forward-paper window, go/no-go decision record, deploy gate.
5. `Projects/financebot/Sources.md`: venue fee/API sources with dates checked.
6. Commit in reviewable units; no keys, no live order artifacts, no signing material.

Reviewer gate: all `SPEC-W6-01..13` `PASS`/`FAIL` with `file:line`/test-id; reviewer additionally:

- verifies no real-money path exists in either venue module;
- re-runs the full suite and the final ablation (or validates the committed artifact's hash);
- checks that the go/no-go statement matches the measured numbers and the pre-registered thresholds.

### PASS evidence

```bash
.venv/bin/python -m pytest tests/venues -q
.venv/bin/python -m pytest -q
grep -rn "PRIVATE_KEY\|Exchange(\|submit_order" src/venues  # must be empty
```

---

## 3. Exit criteria

1. All 13 items `PASS`; full suite green; Waves 1–5 green.
2. Blind estimate provably written before odds; cost is depth-walked; edge/Kelly/caps tested with
   refusal cases; scoring ledger reports Brier, log-loss, skill and PnL vs market.
3. No real-money path in either venue module (tests prove it).
4. Hyperliquid funding/margin/liquidation accounting is exact on fixtures; 1 bp maker economics
   modelled; funding-arb hurdle enforced.
5. Final four-way ablation exists with paired CIs and an honest "unproven" section.
6. Forward-paper window completed and reported against the pre-registered kill/promotion criteria;
   explicit go/no-go recorded; deploy gate enforced.

## 4. Non-goals

- Any real-capital Polymarket/Kalshi/Hyperliquid order, signing key, or mainnet write.
- Guaranteeing profitability. The final answer may be "no-go"; that is a valid, required outcome and
  triggers a signal rebuild, not a narrative.
- Features outside `Vision.md`'s requirement IDs.
