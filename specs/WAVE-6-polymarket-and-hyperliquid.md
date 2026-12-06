---
project: financebot
wave: 6
slug: polymarket-and-hyperliquid
title: "Lean Wave 6 — Polymarket Paper/Calibration Gym, Hyperliquid Paper Track & Final Ablation / Decision Gate"
requirements: [FBOT-08, FBOT-09, FBOT-07]
status: active-lean-spec
authored: 2026-10-26
amended: 2026-12-06
amendment_decision: D-035
baseline_commit: 8e63db1
depends_on: WAVE-1..5
authority: Vision.md (repository copy)
---
<!-- acceptance-protocol-link:start -->
**Acceptance protocol — applies to every item in this file.** Central protocol:
[`specs/ACCEPTANCE-PROTOCOL.md`](ACCEPTANCE-PROTOCOL.md) · per-item coverage inventory:
[`specs/ACCEPTANCE-COVERAGE.md`](ACCEPTANCE-COVERAGE.md) · pre-dispatch template:
[`specs/ACCEPTANCE-TEMPLATE.md`](ACCEPTANCE-TEMPLATE.md). Every `SPEC-W6-01..05` item in this
amended lean spec carries explicit contracts, shared Python interfaces, corrected mathematical
formulas, pinned test IDs, and targeted PASS evidence commands. Single-reviewer discipline applies
per `Decisions.md` `D-032` (`Reviewer — Claude Sonnet 5.5`, read-only; no `alt-reviewer`; 2-fail
owner escalation; pragmatic blocking bar). `D-033` permanent ban (`z-ai/glm-5.3-flash`,
`gpt-6.1-terra`) and `D-029`/`D-030` trust boundary (validate strictly at external HTTP/SQLite/
disk/config boundaries; in-process Python callers are trusted; no in-process DRM) apply throughout.
<!-- acceptance-protocol-link:end -->

# Lean Wave 6 — Prediction-Market & Crypto Venue Tracks + Final Ablation & Decision Gate

Final goal: production-ready **risk-adjusted, net-profitable autonomous multi-asset trading and
prediction-market platform**. Lean Wave 6 (`Decisions.md` `D-035`, owner-approved 2026-12-06) builds
the two evidence-gated **paper-only** venue tracks (`src/venues/polymarket_paper.py` + `scoring.py`,
`src/venues/hyperliquid_paper.py`), completes the four-way causal ablation (`V0`..`V3` with honest
excluded-component reporting), and delivers the pre-registered forward-paper evaluator + pure
no-override go/no-go decision engine (`ops/final_decision.py` wired to `ops/deploy_gate.py`).

**Paper only.** Zero real-money Polymarket/Kalshi/Hyperliquid order paths, zero signing keys, zero
mainnet write endpoints. `FINANCEBOT_PAPER=true` stays. Completing 6–8 calendar weeks of live paper
fills (`>= 100`) is an explicit post-deploy milestone — Wave 6 ships the evaluator and decision
record honestly emitting **`STAY_SOAK` (`0 / 100` live forward fills)**.

## 0. Entry gate

| # | Condition | Status |
|---|---|---|
| E1 | Waves 1–5 `PASS` and committed | Verified (`8e63db1`, 2,311/2,311 tests green) |
| E2 | Wave 3 connectors + `BookSnapshot` / `SnapshotRecorder` exist and pass | Verified (`05ec15f`, `src/intel/recorder.py`) |
| E3 | Wave 2 replay + shared `CostModel` + `ops/deploy_gate.py` intact | Verified (`acf3302`) |
| E4 | Live read-only public venue endpoints & fees verified (`$0.00`, zero keys) | Verified (`2026-12-06T09:07:58Z`, `tests/venues/fixtures/venue_protocols_verified.json`, `Projects/financebot/Sources.md`) |

## 1. Coverage map & traceability (`D-035` 13→5 consolidation)

| Requirement | Lean Wave 6 sub-scope | Spec ID | Replaces former IDs |
|---|---|---|---|
| **FBOT-08** | Polymarket paper/calibration gym: blind `p_ex_market` write-before-odds, fixed-unit depth-walked VWAP cost, conservative edge + fractional binary Kelly + caps, SQLite scoring ledger (Brier/log-loss/skill/PnL), AST zero-real-money safety guard | `SPEC-W6-01` | former W6-01..W6-05 |
| **FBOT-09** | Hyperliquid pure-stdlib read-only mainnet collector (`POST /info`), delta-neutral funding-rate arb, maker-limit multi-day breakouts (Tier-0 `1.5 bps` + `1.0 bp` tier + adverse-selection fill modes) with full margin/funding/liquidation accounting, AST zero-mainnet-write safety guard | `SPEC-W6-02` | former W6-06..W6-09 |
| **FBOT-07** (final) | Final 4-way causal ablation (`V0`..`V3`), shared Wave 2 `CostModel`, paired day-blocked bootstrap, honest excluded-component reporting, reproducible artifact hash | `SPEC-W6-03` | former W6-10 |
| **FBOT-07** (final), **FBOT-02** | Pre-registered forward-paper evaluator (`W6-forward-paper.md`) + pure no-override `ops/final_decision.py` (`PROMOTE`/`STAY_SOAK`/`KILL_CRITERIA`/`BLOCKED`, `W6-decision.md`) wired to `ops/deploy_gate.py` | `SPEC-W6-04` | former W6-11, W6-12 |
| Discipline | `README.md`, `README_SIMPLE.md`, `CHANGELOG.md`, `OPERATIONS.md`, `Sources.md`, `specs/ACCEPTANCE-COVERAGE.md`, `Vision.md` (+ vault mirror), independent Wave 6 closure gate | `SPEC-W6-05` | former W6-13 |

## 2. Global invariants

1. **Blind estimate first.** `p_ex_market` is persisted (`fsync`ed, `odds_seen=False`) **before** any market-odds fetch; `MarketMeta` carries zero price/quote fields.
2. **Exact unit separation & depth-walked costs.** Dollars (`notional_usd`) and binary shares (`contracts = notional_usd / vwap`) are strictly separate everywhere; Polymarket books are explicitly sorted (`asks` ascending, `bids` descending) before walking; zero mid-price fantasy fills or last-level extrapolation.
3. **Conservative edge only.** Use conservative lower bound `p_L` for both edge and fractional binary Kelly; refuse when depth, fees, buffer, intel cost, or cluster/market caps fail.
4. **Structurally zero real-money / mainnet-write path.** Neither `src/venues/polymarket_paper.py` nor `src/venues/hyperliquid_paper.py` imports any signing library, private key loader, `Exchange` client, or order endpoint (enforced by AST + runtime + URL allow-list tests).
5. **Wave 3 clock-skew compatibility.** Preserve verbatim UTC `exchange_ts` and `received_at` without clamping; surface `clock_skew_seconds` and `clock_skew_flagged` matching `src/intel/recorder.py`.
6. **Every resolved contract is scored; honest `STAY_SOAK` posture.** No silent forgetting of losses; no fabricated profitability or live fill claims (`0 / 100` live forward fills ⇒ `STAY_SOAK`, `FINANCEBOT_PAPER=true`).
7. **100% offline `pytest`.** Zero live network calls, zero `*.db` files committed, zero secrets, Waves 1–5 untouched except explicit additive `V3`/deploy-gate hooks.

---

## SPEC-W6-01 — Polymarket Paper/Calibration Gym, Scoring Ledger & Zero-Real-Money Guard

**Covers:** `FBOT-08` (all sub-clauses (a)–(d) + safety).

### Files
- `src/venues/__init__.py`
- `src/venues/polymarket_paper.py`
- `src/venues/scoring.py`
- `tests/venues/test_polymarket_paper_and_safety.py`

### Contract

1. **`src/venues/polymarket_paper.py`:**
   ```python
   POLYMARKET_PAPER_VERSION = "1.0.0"
   POLYMARKET_ALLOWED_HOSTS: frozenset[str] = frozenset({"clob.polymarket.com", "gamma-api.polymarket.com"})
   POLYMARKET_ALLOWED_READ_PATHS: frozenset[str] = frozenset({"/book", "/markets", "/prices-history", "/fee-rate", "/tick-size"})
   POLYMARKET_FORBIDDEN_SEGMENTS: frozenset[str] = frozenset({"order", "orders", "cancel", "trade", "post-order", "sign"})

   @dataclass(frozen=True)
   class MarketMeta:
       market_id: str
       question: str
       resolution_rules: str
       close_time: datetime
       cluster_id: str
       yes_token_id: str
       no_token_id: str | None = None
       category: str = "other"
       ambiguous_rules: bool = False

   @dataclass(frozen=True)
   class BlindEstimate:
       estimate_id: str
       market_id: str
       decided_at: datetime
       probability: float                 # p_ex_market in [0, 1]
       lower_bound: float                 # p_L in [0, probability]
       rationale: str
       evidence_event_ids: tuple[str, ...]
       model_or_rule: str                 # "system2:<model>" | "deterministic:<rule>"
       prompt_hash: str | None
       odds_seen: bool = False            # MUST be False at write time

   @dataclass(frozen=True)
   class ExecutionCost:
       side: Literal["YES", "NO"]
       requested_notional_usd: float
       filled_notional_usd: float         # Q_usd
       contracts: float                   # Q_contracts = Q_usd / vwap
       vwap: float                        # average price per contract in (0, 1)
       worst_price: float
       levels_consumed: int
       venue_fee_usd: float
       execution_buffer_usd: float
       intel_cost_usd: float
       all_in_cost_per_contract: float    # c_Y(Q) = vwap + (venue_fee_usd + execution_buffer_usd) / contracts
       depth_capped: bool

   @dataclass(frozen=True)
   class PositionCaps:
       max_market_pct: float = 0.05
       max_cluster_pct: float = 0.15
       max_depth_pct: float = 0.20
       min_position_pct: float = 0.002
       min_contracts: float = 1.0

   @dataclass(frozen=True)
   class TradeAuthorization:
       authorized: bool
       edge_per_contract: float
       kelly_full: float
       kelly_fractional: float
       size_usd: float
       contracts: float
       cluster_exposure_pct: float
       binding_cap: str | None
       reasons: tuple[str, ...]

   @dataclass(frozen=True)
   class PaperPosition:
       position_id: str
       market_id: str
       side: Literal["YES", "NO"]
       contracts: float
       notional_usd: float
       entry_vwap: float
       market_prob_at_entry: float
       fee_paid_usd: float
       buffer_usd: float
       intel_cost_usd: float
       opened_at: datetime
       cluster_id: str
       blind_estimate_id: str

   def validate_polymarket_url(url: str) -> str: ...
   def compute_polymarket_taker_fee_usd(*, contracts: float, price: float, fee_rate: float = 0.0, fee_bps: float = 0.0) -> float: ...
   def depth_walked_cost(
       snapshot: BookSnapshot,
       *,
       side: Literal["YES", "NO"],
       notional_usd: float,
       fee_bps: float = 0.0,
       taker_fee_rate: float = 0.0,
       buffer_bps: float = 25.0,
       intel_cost_usd: float = 0.0,
       max_depth_pct: float = 0.20,
       min_contracts: float = 1.0,
   ) -> ExecutionCost: ...
   def authorize_trade(
       *,
       p_lower: float,
       payoff: float = 1.0,
       cost_per_contract: float,
       required_margin: float = 0.0,
       intel_cost_usd: float,
       contracts: float,
       equity_usd: float,
       kelly_fraction: float = 0.25,
       caps: PositionCaps = PositionCaps(),
       existing_cluster_exposure_pct: float = 0.0,
       existing_market_exposure_pct: float = 0.0,
   ) -> TradeAuthorization: ...
   ```
   - **Unit-clean formulas (`D-035`):**
     - Explicit sorting: sort `asks` ascending by price and `bids` descending by price before walking (never trust raw API order).
     - For `side == "YES"`: walk `asks` (`price p_i, size s_i` contracts, level notional `p_i * s_i`). For `side == "NO"`: use complementary synthetic asks `(1.0 - bid_price, bid_size)` sorted ascending by `1.0 - bid_price` (when trading a YES-token book).
     - Visible depth notional `V = Σ (p_i * s_i)`. Cap `Q_usd = min(notional_usd, max_depth_pct * V)`. Walk levels consuming `q_i = min(level_notional, remaining_usd)`, `contracts_i = q_i / p_i`, `contracts = Σ contracts_i`, `vwap = Q_usd / contracts`. Refuse (raise `InsufficientDepth`) if `remaining_usd > 1e-9` or `contracts < min_contracts` or `notional_usd <= 0`.
     - Venue fee supports both linear `fee_bps/1e4 * Q_usd` and Polymarket's verified quadratic taker fee `taker_fee_rate * contracts * vwap * (1 - vwap)` (mutually additive if both non-zero; reject negative/NaN).
     - `execution_buffer_usd = buffer_bps / 1e4 * Q_usd`.
     - `c_Y(Q) = vwap + (venue_fee_usd + execution_buffer_usd) / contracts` (strictly per-contract!).
     - Conservative edge surplus per contract: `surplus = p_lower * payoff - cost_per_contract - required_margin - (intel_cost_usd / contracts)`. Reject if `surplus <= 0` or any input missing/NaN/non-positive `contracts` or `cost_per_contract >= payoff`.
     - Fractional binary Kelly (`payoff=1.0`, `c = cost_per_contract`): `f* = (p_lower - c) / (1.0 - c)`, `f_used = kelly_fraction * f*`. Enforce `max_market_pct`, `max_cluster_pct` (accounting for `existing_cluster_exposure_pct`), `min_position_pct` (dust rejection); recompute `contracts = floor_no_round_up` capped by original depth-walked `contracts`, never rounding up!
   - **Blind-estimate ordering (`PolymarketPaperEngine`):**
     - `estimate_blind(market, *, probability, lower_bound, rationale, evidence_event_ids, model_or_rule, prompt_hash=None)` persists to an append-only hash-chained JSONL blind-estimate log with `os.fsync(...)` BEFORE any book is accepted. Refuses ambiguous rules (`market.ambiguous_rules == True` or blank `resolution_rules`), refuses `odds_seen != False`, refuses `lower_bound > probability`.
     - `on_book(snapshot, *, now, ...)` refuses to trade unless a durable persisted `BlindEstimate` exists for `snapshot.market_id` with `decided_at < snapshot.received_at` (strictly earlier) and `odds_seen is False`. Tampering with the append-only blind log raises `ValueError` / integrity error on reload.
     - `on_resolution(market_id, outcome, *, resolved_at)` settles all open paper positions on `market_id` into `src/venues/scoring.py` (`ScoringLedger`) and marks `outcome in (0, 1)` (unknown/None stays `pending`).
   - **Zero real-money safety:** AST + import guard forbids `PRIVATE_KEY`, `API_SECRET`, `SIGNATURE`, `eth_account`, `web3`, `py_clob_client`, `submit_order`, `post_order`, `sign_order`; `FINANCEBOT_PAPER=false` has zero effect because no live order path exists.

2. **`src/venues/scoring.py`:**
   ```python
   SCORE_VERSION = "1.0.0"
   MIN_CONTRACTS_FOR_CLAIM = 30

   @dataclass(frozen=True)
   class ContractScore:
       market_id: str
       model_prob: float
       market_prob_at_entry: float
       outcome: int                    # 0 or 1
       brier_model: float
       brier_market: float
       log_loss_model: float
       log_loss_market: float
       brier_skill: float              # 1 - brier_model / brier_market (0.0 if brier_market == 0)
       paper_pnl: float                # contracts * (outcome - entry_vwap) - fees - intel_cost (for YES; NO adjusts outcome_eff = 1 - outcome)
       fees: float
       intel_cost: float
       resolved_at: datetime
       score_version: str = SCORE_VERSION
       side: Literal["YES", "NO"] = "YES"

   @dataclass(frozen=True)
   class ScoreSummary:
       n: int
       mean_brier_model: float
       mean_brier_market: float
       mean_log_loss_model: float
       mean_log_loss_market: float
       brier_skill: float
       total_paper_pnl: float
       total_fees: float
       total_intel_cost: float
       ci_low: float
       ci_high: float
       sufficient_sample: bool         # n >= MIN_CONTRACTS_FOR_CLAIM
       verdict: str                    # "insufficient_evidence" when n < 30

   def score_contract(...) -> ContractScore: ...
   def aggregate_scores(scores: Sequence[ContractScore], *, bootstrap: int = 2000, seed: int = 42) -> ScoreSummary: ...
   class PolymarketScoringLedger: ...  # append-only SQLite (WAL, idempotent by (market_id, score_version); never edits/deletes)
   ```

### Pinned Required Tests (`tests/venues/test_polymarket_paper_and_safety.py`)
- `test_blind_estimate_written_and_fsynced_before_odds_and_tamper_detected`
- `test_ambiguous_resolution_rules_refused_and_missing_blind_blocks_on_book`
- `test_depth_walked_cost_exact_vwap_unsorted_book_no_complement_and_caps`
- `test_authorize_trade_conservative_edge_fractional_kelly_caps_and_no_round_up`
- `test_scoring_ledger_brier_logloss_skill_pnl_idempotency_and_min_n`
- `test_polymarket_zero_real_money_ast_url_allowlist_and_paper_only`

### PASS evidence
```bash
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/venues/test_polymarket_paper_and_safety.py -q -p no:cacheprovider
```

---

## SPEC-W6-02 — Hyperliquid Pure-Stdlib Read-Only Collector, Funding Arb, Maker Breakouts & Safety Guard

**Covers:** `FBOT-09` (all sub-clauses + safety).

### Files
- `src/venues/hyperliquid_paper.py`
- `tests/venues/test_hyperliquid_paper_and_safety.py`

### Contract

1. **Read-Only Mainnet Collector (`src/venues/hyperliquid_paper.py`):**
   ```python
   HYPERLIQUID_VENUE_VERSION = "1.0.0"
   HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"
   HYPERLIQUID_ALLOWED_URLS: frozenset[str] = frozenset({HYPERLIQUID_INFO_URL})
   HYPERLIQUID_ALLOWED_INFO_TYPES: frozenset[str] = frozenset({"metaAndAssetCtxs", "l2Book", "fundingHistory"})
   HYPERLIQUID_TIER0_MAKER_FEE_BPS = 1.5
   HYPERLIQUID_TIER0_TAKER_FEE_BPS = 4.5
   HYPERLIQUID_TARGET_MAKER_FEE_BPS = 1.0

   @dataclass(frozen=True)
   class HlMarketSnapshot:
       symbol: str
       exchange_ts: datetime
       received_at: datetime
       clock_skew_seconds: float
       clock_skew_flagged: bool
       mark_price: float
       mid_price: float                # derived from l2Book (best_bid + best_ask) / 2 -> guarantees bid <= mid <= ask
       bid: float
       ask: float
       funding_hourly: float           # fraction per hour
       funding_apr: float              # funding_hourly * 24 * 365
       open_interest: float
       book: BookSnapshot

   class HyperliquidReadOnlyCollector:
       def __init__(self, *, endpoint: str = HYPERLIQUID_INFO_URL, transport=None, clock=...) -> None: ...
       def fetch_snapshots(self, symbols: Sequence[str] = ("BTC", "ETH")) -> tuple[HlMarketSnapshot, ...]: ...
   ```
   - Uses stdlib `urllib.request` only (zero `hyperliquid-python-sdk`, zero `Exchange`, zero signing/key loaders).
   - Strict endpoint allow-list (`https://api.hyperliquid.xyz/info` only) and `type` allow-list (`metaAndAssetCtxs`, `l2Book`, `fundingHistory`).
   - Validates positive finite prices, `bid <= mid <= ask`, finite funding; preserves verbatim UTC `exchange_ts`/`received_at` and computes `clock_skew_seconds = (received_at - exchange_ts).total_seconds()` + `clock_skew_flagged = (clock_skew_seconds < 0.0) or (clock_skew_seconds > 5.0)` matching Wave 3 `src/intel/recorder.py`. Malformed payloads raise `HyperliquidPayloadError` (no partial snapshot).

2. **Delta-Neutral Funding-Rate Arbitrage (`plan_funding_arb` & `simulate_funding_arb`):**
   ```python
   @dataclass(frozen=True)
   class FundingArbPlan:
       symbol: str
       spot_qty: float
       perp_qty: float                 # -spot_qty (delta == 0 within 1e-9)
       notional_usd: float
       entry_basis_bps: float          # (perp_mid / spot_mid - 1) * 1e4
       adverse_basis_drag_bps: float   # max(0.0, -entry_basis_bps) for Long Spot + Short Perp
       funding_apr: float
       fees_round_trip_bps: float
       expected_net_apr: float
       margin_required_usd: float
       liq_price: float
       liquidation_buffer_bps: float
       authorized: bool
       reasons: tuple[str, ...]
   ```
   - `expected_net_apr = funding_apr - (fees_round_trip_bps / 1e4) * turnover_per_year - (adverse_basis_drag_bps / 1e4) * convergence_per_year`.
   - Authorizes iff `funding_apr > 0`, `expected_net_apr > hurdle_apr`, `abs(entry_basis_bps) <= max_basis_bps`, `liquidation_buffer_bps >= min_liq_buffer_bps`, and `leverage <= max_leverage`.
   - Short perp isolated liquidation: `liq_price = entry_perp * (1.0 + 1.0 / leverage - maintenance_margin_rate)`, `liquidation_buffer_bps = (liq_price / mark_price - 1.0) * 1e4`.
   - `simulate_funding_arb(...)`: applies hourly funding `funding_pnl = -perp_qty * mark_price * funding_hourly` (short receives when `funding_hourly > 0`), deducts entry/exit fees, tracks spot + perp MTM equity, and triggers liquidation immediately if `mark_price >= liq_price` (terminating position and recording liquidation loss).

3. **Maker-Limit Multi-Day Breakouts (`plan_maker_breakout` & `simulate_maker_breakout`):**
   - Evaluates multi-day BTC/ETH breakouts using shared Wave 2 `SymbolCostModel` / `all_in_round_trip_cost_bps` plus explicit Hyperliquid maker fee (`maker_fee_bps=1.0` for target tier and `1.5` for verified Tier-0 default) and multi-day hourly funding cost (`sum(funding_hourly)` over expected hold).
   - Refuses taker fallback unless explicitly enabled AND re-checked against `net_edge_bps > 0` with `taker_fee_bps` (`4.5 bps`).
   - Supports explicit `fill_mode: Literal["touch", "trade_through"] = "trade_through"` so adverse selection on breakouts is honestly modeled and tested (`trade_through` requires bar low/high strictly crossing the resting limit price).
   - Full isolated-margin & liquidation accounting (`max_leverage` enforced).

4. **Hard No-Mainnet-Write Safety Guard:**
   - AST + runtime `dir()` guard asserts `src/venues/hyperliquid_paper.py` exposes ZERO symbols/methods/attributes matching `{"order", "exchange", "sign", "cancel", "modify", "private_key", "Exchange", "eth_account"}` and never imports `hyperliquid.exchange` or any signing library.

### Pinned Required Tests (`tests/venues/test_hyperliquid_paper_and_safety.py`)
- `test_readonly_collector_parses_verified_fixture_skew_and_rejects_malformed`
- `test_funding_arb_plan_hurdle_signed_basis_delta_neutrality_and_liq_buffer`
- `test_funding_arb_simulator_hourly_accrual_sign_and_liquidation_trigger`
- `test_maker_breakout_1bp_and_tier0_fees_taker_refusal_funding_and_fill_modes`
- `test_hyperliquid_hard_no_mainnet_write_ast_attr_and_url_allowlist`

### PASS evidence
```bash
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/venues/test_hyperliquid_paper_and_safety.py -q -p no:cacheprovider
```

---

## SPEC-W6-03 — Final Four-Way Causal Ablation (`V0`..`V3`)

**Covers:** `FBOT-07` (final ablation).

### Files
- `src/venues/final_ablation.py` (cleanly wraps/extends Wave 2 `src/ablation.py` + `src/replay.py` shared `CostModel` without breaking any Wave 2 test!)
- `tests/venues/test_final_ablation.py`

### Contract
- Runs all 4 variants `V0` (Legacy), `V1` (Legacy minus bleed), `V2` (Dual-Horizon Quant + `SGOV`), and `V3` (Dual-Horizon + gated Wave 3–5 components + `SGOV`) on the **identical window, symbol set, shared Wave 2 `CostModel` instance, and seed (`42`)**:
  - Honest gate-check rule: `V3` inspects explicit component gate flags (`intel_v2_passed`, `system2_passed`, `system1_calibrated`, `polymarket_passed`, `hyperliquid_passed`). Because Wave 5 System 1 is `inconclusive` (`n < 200`, `FINANCEBOT_SYSTEM1_ENABLED=false`), `V3` runs **with `system1` explicitly listed in `excluded_components`** — `V3` is NEVER fabricated as "all features on"!
  - Computes paired day-blocked bootstrap 95% CIs for `V1_vs_V0`, `V2_vs_V1`, and `V3_vs_V2`, separating `SGOV` carry from trading alpha and reporting `ai_spend_usd`, `venue_fees_usd`, `trade_count`, `net_expectancy_bps`, `max_drawdown`, `net_sharpe`, `reproducibility_sha256`, `excluded_components`, and an explicit `"what_remains_unproven"` list.
  - Enforces `MIN_TRADES_FOR_CLAIM` (default `100`): below threshold emits `significance = "insufficient_evidence"`.
  - Emits report JSON compatible with `ops/deploy_gate.py::evaluate_deploy_gate(...)` (including `cost_model_shared=True`, `cost_model_shared_instance=True`, `window_consistent=True`, `symbols_consistent=True`, `git_commit`, `git_dirty`).

### Pinned Required Tests (`tests/venues/test_final_ablation.py`)
- `test_final_ablation_four_variants_shared_cost_and_paired_deltas`
- `test_v3_excludes_uncalibrated_components_honestly`
- `test_final_ablation_min_trades_insufficient_evidence_and_reproducibility_hash`
- `test_final_ablation_report_integrates_with_deploy_gate`

### PASS evidence
```bash
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/venues/test_final_ablation.py tests/test_ablation.py tests/test_deploy_gate.py -q -p no:cacheprovider
```

---

## SPEC-W6-04 — Pre-Registered Forward-Paper Evaluator & Pure Go/No-Go Decision Gate

**Covers:** `FBOT-07` (final decision), `FBOT-02` interaction.

### Files
- `src/venues/forward_paper.py`
- `ops/final_decision.py`
- `ops/deploy_gate.py` (additive optional `--decision-record` check; zero breaking changes to existing Wave 2 CLI/tests)
- `artifacts/research/W6-forward-paper.md` (initial honest pre-registration & `0 / 100` live fills report)
- `artifacts/research/W6-decision.md` (initial honest `STAY_SOAK` decision record)
- `tests/venues/test_forward_paper_and_decision.py`

### Contract
1. **`src/venues/forward_paper.py`:**
   - Immutable `ForwardPaperPreRegistration` (`window_start`, `window_end`, `min_additional_fills=100`, `max_drawdown_budget_pct`, `kill_expectancy_threshold_bps=0.0`, `pre_registered_at`, `git_commit`, `pre_reg_sha256`) and `ForwardPaperReport` consuming `AccountingLedger.open_readonly(...).trading_evidence()` (or typed `ForwardPaperInput` for offline tests), separating equities alpha, `SGOV` carry, Polymarket paper PnL, and Hyperliquid paper PnL, verifying `unreconciled_count == 0`, computing day-blocked 95% CI, and rendering deterministic `W6-forward-paper.md` with verbatim pre-registered thresholds.
2. **`ops/final_decision.py` (pure function + read-only CLI, zero manual override flag!):**
   - Consumes `ForwardPaperReport` + final ablation report + Wave 1–6 reviewer gate statuses and emits exactly one of:
     - `PROMOTE`: all Waves 1–6 reviewer gates `PASS`, `reconciliation_gaps == 0` / `unreconciled == 0`, `fill_count >= min_additional_fills (100)`, `net_expectancy_bps > 0`, `ci_low_bps > 0`, `max_drawdown <= max_drawdown_budget_pct`, hashes/commit valid, zero real-capital path detected. (Declares eligibility only — never executes a live toggle.)
     - `KILL_CRITERIA`: valid reconciled window with `fill_count >= min_additional_fills` and `net_expectancy_bps <= 0.0` (declares price-model thesis dead → signal rebuild per `OPERATIONS.md` §7).
     - `STAY_SOAK`: valid reconciled inputs with `fill_count < min_additional_fills` (e.g. `0 / 100` pre-deploy!) OR positive point estimate with `ci_low_bps <= 0.0`.
     - `BLOCKED`: missing/invalid artifacts, hash/commit mismatch, `unreconciled > 0` / reconciliation gap, any Wave 1–6 reviewer `FAIL`, or `--force` / override attempt (CLI rejects `--force` with exit code 2).
   - Renders deterministic `artifacts/research/W6-decision.md` with input hashes, commit, reviewer table, verdict, and explicit "What remains unproven".
   - Committed `W6-forward-paper.md` and `W6-decision.md` honestly record `0 / 100` live forward fills and **`STAY_SOAK`** (never fabricated fills).
3. **`ops/deploy_gate.py` integration:**
   - Optional `--decision-record <path>` argument: when supplied, verifies the decision record's `git_commit` and `ablation_report_sha256` match the candidate ablation report and blocks on mismatch or `BLOCKED` / `KILL_CRITERIA` verdict. All existing `tests/test_deploy_gate.py` tests remain 100% green.

### Pinned Required Tests (`tests/venues/test_forward_paper_and_decision.py`)
- `test_forward_paper_preregistration_fill_gate_carry_separation_and_reconciliation`
- `test_final_decision_all_four_outcomes_promote_stay_soak_kill_blocked`
- `test_final_decision_blocks_on_reviewer_fail_reconciliation_gap_or_hash_mismatch`
- `test_final_decision_no_override_flag_and_no_real_capital_path`
- `test_deploy_gate_rejects_mismatched_or_kill_decision_record`
- `test_committed_w6_artifacts_match_honest_stay_soak_recomputation`

### PASS evidence
```bash
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/venues/test_forward_paper_and_decision.py tests/test_deploy_gate.py -q -p no:cacheprovider
```

---

## SPEC-W6-05 — Docs, Runbook, Sources, Coverage Inventory & Independent Wave 6 Closure Gate

**Covers:** discipline (`AGENTS.md`, `OPERATIONS.md`, `Vision.md`).

### Files
- `README.md` (`src/venues/` architecture, Polymarket blind-estimate/depth-walk/Kelly/scoring, Hyperliquid read-only/funding-arb/maker-breakout, paper-only guarantees, final ablation & `ops/final_decision.py` commands)
- `README_SIMPLE.md` (plain-English: "two extra paper-only tracks, both scored honestly; no real money; final report card stays in `STAY_SOAK` until 100 real practice trades finish")
- `CHANGELOG.md` (`[Unreleased]` entries for Lean Wave 6 `D-035`, `SPEC-W6-01`..`SPEC-W6-05`, `SPEC-W6-05` not self-certified)
- `OPERATIONS.md` (Wave 6 paper-venue runbook, pre-registered 6–8 week forward-paper window & kill-criteria status, `ops/final_decision.py` record, §7 milestone; `/opt/financebot` untouched on Wave 2 paper build; `tests/test_watchdog.py` green)
- `specs/ACCEPTANCE-COVERAGE.md` (§9 Lean Wave 6 `D-035` 5-item SHA anchors; `SPEC-W6-05` never self-certified)
- `Vision.md` (+ byte-identical vault mirror `/root/Knowledge/Projects/financebot/Vision.md`) & `/root/Knowledge/Projects/financebot/Sources.md`

### PASS evidence (Wave 6 Closure Gate — Executed Independently by `Reviewer — Claude Sonnet 5.5`)
```bash
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/venues -q -p no:cacheprovider
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/system1 tests/llm tests/intel -q -p no:cacheprovider
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest -q -p no:cacheprovider
grep -rnE "PRIVATE_KEY|Exchange\(|submit_order|post_order|eth_account|py_clob_client" src/venues
find . -name "*.db" -not -path "./.git/*"
git status --porcelain
```

## 3. Exit criteria
1. All 5 lean items (`SPEC-W6-01`..`SPEC-W6-05`) independently `PASS`ed by `Reviewer — Claude Sonnet 5.5`; full repo suite green; Waves 1–5 green and unregressed.
2. Blind estimate provably persisted before odds; cost is depth-walked with clean dollars vs. contracts units; edge/Kelly/caps tested with refusal cases; scoring ledger reports Brier, log-loss, skill, and PnL vs. market.
3. Structurally zero real-money / mainnet-write path in either venue module (AST + attr + URL allow-list + grep proofs).
4. Hyperliquid pure-stdlib read-only collector, funding-arb, and maker-limit breakout accounting exact on fixtures (with Tier-0 `1.5 bps` + `1.0 bp` tiers and adverse-selection fill modes).
5. Final 4-way causal ablation (`V0`..`V3`) exists with paired CIs, honest excluded-component reporting, and `"what_remains_unproven"`.
6. Pre-registered forward-paper evaluator & `ops/final_decision.py` wired to `ops/deploy_gate.py`, with committed `W6-forward-paper.md` / `W6-decision.md` honestly emitting `STAY_SOAK` (`0 / 100` live forward fills); `/opt/financebot` untouched; zero secrets and zero `*.db` files in repo.

## 4. Non-goals
- Any real-capital Polymarket/Kalshi/Hyperliquid order, signing key, or mainnet write.
- Fabricating 6–8 weeks of live forward-paper fills or claiming profitability before real paper fills accumulate.
- Modifying Wave 4 `src/llm/` or Wave 5 `src/system1/` runtime logic.

---

## SPEC-W6-06 — Post-Wave-6 Live-Data Paper Deploy Fixes (Alpaca `CFEE`, Holiday-Safe Embargo & Off-Hours Startup Freshness)

**Covers:** `FBOT-01` (`D1`, `D3`, `P0-D`), `FBOT-02`, operational paper-soak deploy (`OPERATIONS.md` §1 / §7).

### Motivation (Observed on Live Alpaca Paper Account `PA38WDIGZJA9`, 2026-12-06)
1. Live Alpaca `CFEE` activities arrive in two real shapes: (a) non-USD coin fee debits with negative `qty` (e.g. `qty="-0.000051105"`, `price="44789.67"`, `net_amount="0"`) and (b) USD cash crypto fees without a `symbol` field (e.g. `net_amount="-2.76"`, `currency="USD"`). `src/accounting.py` previously raised `AccountingValidationError` on both, blocking `audit_account.py` backfill.
2. Live 5-trading-day forward labels (`fwd_return_5`) across US holidays span 10–11+ calendar days, exceeding `train_dual.py`'s hardcoded `embargo=timedelta(days=horizon * 2)` (`10d`) and tripping `embargo_covers_max_label_horizon=False`. Meanwhile, a 400-day calendar pull leaves inverse ETFs (`SARK`, `SETH`, `RWM`, `DOG`) slightly below 253 trading closes for `ret_252`.
3. Booting `run_bot.py --engine dual` outside XNYS regular trading hours (weekend/overnight/holiday) failed `verify_live_startup_contract` because non-crypto equity closes were older than `900s` (Friday close on Sunday is ~1.6d old).

### Files
- `src/accounting.py` + `tests/test_accounting.py`
- `train_dual.py` + `build_feature_store.py` + `tests/test_train_dual.py`
- `src/startup_contract.py` + `run_bot.py` + `tests/test_startup_contract.py`
- `CHANGELOG.md` + `OPERATIONS.md`

### Contract
1. **Alpaca `CFEE` compatibility (`src/accounting.py`):**
   - Non-USD coin `CFEE` with negative `qty` (debit of coin from inventory): normalize `fee_qty = abs(raw_fee_qty)`. Zero `qty` (`raw_fee_qty == 0`) MUST still raise `AccountingValidationError`.
   - When `fee_usd is None`, value via `fee_qty * conversion_rate` if `conversion_rate` is present, else `fee_qty * price` if `price is not None and price > 0`, else append `coin_fee_valuation_unavailable` (preserving `test_coin_fee_without_conversion_is_explicitly_unvalued`).
   - USD-denominated `CFEE` with `raw_fee_qty is None`, `fee_currency in {"", "USD", "US$"}`, and non-null `fee_amount` (`fee_amount` / `net_amount`): allow missing `symbol` and book `cash_delta = -abs(fee_amount)`, `embedded_fee = abs(fee_amount)`, `fee_usd = embedded_fee`. Non-USD / coin `CFEE` without `symbol` MUST still raise `AccountingValidationError`.
2. **Holiday-safe embargo & 450d feature lookback (`train_dual.py`, `build_feature_store.py`):**
   - `train_dual.py` computes `max_label_span = (panel[label_end_col] - panel["timestamp"]).max()` and passes `embargo = max(timedelta(days=args.horizon * 2), max_label_span)` (when positive/finite) to `walk_forward_validate_panel(...)` — strictly strengthening (never weakening!) the purge window across market holidays.
   - `build_feature_store.py` defaults `--lookback-days` to `450` (configurable) so `ret_252` is complete across the full core + hedge universe.
3. **Off-hours XNYS equity startup freshness (`src/startup_contract.py`, `run_bot.py`):**
   - Add optional `allow_closed_market_equity_close: bool = False` (default `False` — 100% backward-compatible with all existing `tests/test_startup_contract.py` invariants!) to `verify_live_startup_contract(...)`; `run_bot.run_dual()` passes `allow_closed_market_equity_close=True`.
   - When `allow_closed_market_equity_close=True` AND `as_of` is strictly outside XNYS regular market hours (Mon–Fri 09:30–16:00 `America/New_York`): non-crypto equity symbols accept a completed close with `available_at <= as_of` and `age <= 4 * 86400s` (4 calendar days, covering 3-day holiday weekends); 24/7 crypto symbols (`/` in symbol or `is_crypto_asset(symbol)`) ALWAYS strictly enforce `max_staleness_seconds` (`900s`). During XNYS regular market hours, ALL symbols strictly enforce `max_staleness_seconds` (`900s`). Never accept future-dated records (`available_at > as_of`) or > 4d stale closes.

### Pinned Required Tests
- `tests/test_accounting.py::test_alpaca_cfee_negative_coin_qty_and_symbolless_usd_fee`
- `tests/test_train_dual.py::test_train_dual_embargo_covers_holiday_spanning_labels`
- `tests/test_startup_contract.py::test_closed_market_equity_close_allowed_off_hours_but_strict_during_session_and_for_crypto`

### PASS evidence
```bash
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/test_accounting.py tests/test_account_sync.py tests/test_train_dual.py tests/test_startup_contract.py tests/test_watchdog.py -q -p no:cacheprovider
```

---

## SPEC-W6-07 — Dual-Horizon Live Boot & Audit CLI Fixes (500d Interday Lookback, Hourly Bar Grace & `audit_account.py` Human Output)

**Covers:** `FBOT-01` (`D3`, `P0-D`), `FBOT-02`, operational paper-soak deploy (`OPERATIONS.md` §1 / §7).

### Motivation (Observed on Live Alpaca Paper Account `PA38WDIGZJA9`, 2026-12-06)
1. `PointInTimeFeatureStore.build_interday_snapshot()` sliced `price_lookback = timedelta(days=400)`, leaving thinly traded inverse ETFs (`SARK`, `SETH`, `RWM`, `DOG`) slightly below 253 trading closes for `ret_252` (`Feature coverage 64% < 90%`) even when 450+ calendar days were persisted.
2. `populate_feature_store()` ingests completed **1-hour** (`3600s`) crypto bars (`BTC/USD`, `ETH/USD`), whose natural age spans `[0s, 3600s]` + API lag, so booting `run_bot.py --engine dual` between minutes `:15` and `:59` failed the raw `900s` startup check (`1726s > 900s`).
3. `audit_account.py::_print_human()` formatted `account["scope"]` with `{scope_mode}` instead of `{mode}`, raising `KeyError: 'scope_mode'` after successful ledger ingestion.

### Files
- `src/data.py`, `build_feature_store.py`, `train_dual.py`
- `src/startup_contract.py`, `run_bot.py`
- `audit_account.py`
- `tests/test_data.py`, `tests/test_startup_contract.py`, `tests/test_account_sync.py`, `CHANGELOG.md`

### Contract
1. **500-day interday lookback (`src/data.py`, `build_feature_store.py`, `train_dual.py`):**
   - `PointInTimeFeatureStore.build_interday_snapshot` uses `price_lookback = timedelta(days=500)` (strictly `available_at <= as_of`, zero lookahead) so `ret_252` is populated for thinly traded ETFs; `build_feature_store.py` and `train_dual.py` default `--lookback-days` to `500`.
2. **Opt-in hourly-bar cadence grace (`src/startup_contract.py`, `run_bot.py`):**
   - Add optional `hourly_bar_grace_seconds: int = 0` to `verify_live_startup_contract(...)` (default `0`, 100% backward-compatible; reject bool or `< 0` with `ValueError`), adding `hourly_bar_grace_seconds` to `max_staleness_seconds` for completed hourly bars while still failing closed on stale (> `max_staleness + grace`) or future-dated records. `run_bot.run_dual()` passes `hourly_bar_grace_seconds=3600` (matching the 1h bar cadence of `populate_feature_store`).
3. **`audit_account.py` human report fix:**
   - `_print_human()` formats `account["scope"]` using `{mode}` (matching `AccountScope.to_dict()`).

### Pinned Required Tests
- `tests/test_data.py::test_interday_snapshot_500d_lookback_populates_ret_252_for_sparse_etf`
- `tests/test_startup_contract.py::test_hourly_bar_grace_accepts_completed_hour_and_rejects_stale_or_negative`
- `tests/test_account_sync.py::test_audit_account_print_human_formats_scope_mode_cleanly`

### PASS evidence
```bash
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/test_data.py tests/test_startup_contract.py tests/test_account_sync.py tests/test_train_dual.py tests/test_accounting.py -q -p no:cacheprovider
```
