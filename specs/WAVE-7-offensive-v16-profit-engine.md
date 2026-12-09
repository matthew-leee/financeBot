---
project: financebot
wave: 7
slug: offensive-v16-profit-engine
title: "Offensive Wave 7 — Small-Capital Multi-Venue Velocity Engine ($1k–$5k), Plumbing Unblocks & Live-Paper Tournament"
requirements: [FBOT-01, FBOT-02, FBOT-03, FBOT-04, FBOT-05, FBOT-06, FBOT-07, FBOT-08, FBOT-09, FBOT-10, FBOT-11, FBOT-12, FBOT-13, FBOT-14, RD-09, RD-10]
status: active-offensive-spec
authored: 2026-12-06
amendment_decision: D-037
baseline_commit: 3db50a6
depends_on: WAVE-1..6
authority: Vision.md (repository copy)
---
<!-- acceptance-protocol-link:start -->
**Acceptance protocol — applies to every item in this file.** Central protocol:
[`specs/ACCEPTANCE-PROTOCOL.md`](ACCEPTANCE-PROTOCOL.md) · per-item coverage inventory:
[`specs/ACCEPTANCE-COVERAGE.md`](ACCEPTANCE-COVERAGE.md) · pre-dispatch template:
[`specs/ACCEPTANCE-TEMPLATE.md`](ACCEPTANCE-TEMPLATE.md). Every `SPEC-W7-01..06` item carries exact
`file:line` anchors, shared Python interfaces, mathematical invariants, required offline positive +
negative/adversarial tests, and targeted PASS-evidence commands. Single-reviewer discipline applies
per `D-032` (independent cross-vendor read-only audit; 2-fail owner escalation; binary `PASS`/`FAIL`
verdicts only). `D-033` permanent ban (`z-ai/glm-5.3-flash`, `gpt-6.1-terra`) and `D-029`/`D-030`
trust boundary apply throughout.
<!-- acceptance-protocol-link:end -->

# Offensive Wave 7 — Small-Capital Multi-Venue Profit Engine (`$1,000 – $5,000`)

**Owner Mandate (`D-037`, 2026-12-06):** *"There's enough guard — it's time to go OFFENSIVE."*
Waves 1–6 built the safety floor (`2,332` passing offline tests). Wave 7 unblocks all verified
live-execution bugs, activates Argon's full 6-wave chassis (`Dual-Horizon` + `src/intel/` +
`$0-cost configured Tier-B` & cached Tier-A System 2 + signed System 1 tactical rubric + 4 venues), and launches a
24/7 live-book paper tournament engineered specifically for **micro-to-small real capital
(`$1,000 – $5,000`)** across **Polymarket, Kalshi, Hyperliquid, and Alpaca**.

**Paper-Pure Staging (`SPEC-W7-01..06` → Wave 7B):** Wave 7 keeps `FINANCEBOT_PAPER=true` and keeps
all `src/venues/*_paper.py` modules strictly AST-pure (zero signing libraries, zero private keys,
zero mainnet order endpoints). `SPEC-W7-06` ships the `src/venues/live/` interface contract and
dual-latch arming schema (`FINANCEBOT_LIVE_<VENUE>_ARMED=true` + owner-written
`models/live_arm/<engine>.json`). Each engine that clears its independent Weeks 2–4 graduation gate
earns its own dedicated, minimal single-venue live adapter micro-spec (`SPEC-W7-07+` / Wave 7B).

---

## 0. Entry Gate & Batch Parallelization Map

| # | Condition | Status |
|---|---|---|
| E1 | Waves 1–6 closed (`d6bbc83` 5/5 PASS; `3db50a6` clean `master`, `2,332` tests green) | Verified (`3db50a6`) |
| E2 | Step 0 live fire resolved on `/opt/financebot` (`financebot.service` + watchdog paused, `1,000` queued paper sells cancelled → `0` open orders, `risk_state.json` backed up & stepped down to `FREEZE_NEW_ENTRIES`, W6 soak voided `D-036`) | Verified (`2026-12-06`) |
| E3 | External facts verified: FINRA RN 26-10 (PDT retired 4 Jun 2026; Reg T `$2k` margin floor), Alpaca fractional `day` limit orders, Polymarket Global vs US fee schedules, Hyperliquid non-withdrawable agent wallets / `1.5/4.5` perp & `4/7` spot bps / `0.01%/8h` (`~11%` APR) interest baseline | Verified (`2026-12-06`) |

**Disjoint Parallel Execution Batches (Zero File Overlap Inside Batch 1):**
- **Batch 1 (4 parallel worktrees off `master`):** `SPEC-W7-01`, `SPEC-W7-02`, `SPEC-W7-03`, `SPEC-W7-05`.
- **Batch 2 (after Batch 1 merges cleanly to `master`):** `SPEC-W7-04` (builds on `W7-01` `src/strategist.py`) and `SPEC-W7-06` (integrates all engines, tournament, graduation gate, systemd unit, and docs sync + 6/6 Wave 7 closure gate).

---

## 1. Coverage Map & Traceability

| Spec ID | Covers | Deliverable Summary | Owned Files (Disjoint in Batch 1) |
|---|---|---|---|
| `SPEC-W7-01` | `FBOT-01`, `FBOT-02`, `FBOT-03(d)`, `FBOT-10` | 10 verified live-blocking plumbing fixes + `offensive_micro` profile & drawdown ladder | `src/broker.py`, `src/portfolio_manager.py`, `src/tactical_executor.py`, `src/strategist.py`, `src/edge.py`, `src/guardrails.py`, `src/data.py`, `src/macro.py`, `run_bot.py`, `config.py` |
| `SPEC-W7-02` | `FBOT-08`, `FBOT-11`, `RD-09` | Polymarket + Kalshi Velocity Printer (durable SQLite `_positions`, Global/US fee profiles, Kalshi paper collector, NegRisk/monotonicity/cross-venue parity arb, resolution-lag sniper, blind-Kelly + `trade_through` maker) | `src/venues/polymarket_paper.py`, NEW `src/venues/kalshi_paper.py`, NEW `src/venues/pm_arb_scanner.py`, NEW `src/venues/pm_velocity_engine.py`, `tests/venues/` |
| `SPEC-W7-03` | `FBOT-09`, `FBOT-12`, `RD-10` | Hyperliquid Spot+Perp Carry (`2A`) + Carry-Aligned TSMOM (`2B`) + Shadow-Only Squeeze (`2C`), `fundingHistory` backfill, taker-costed hard stops, AST read-only guard | `src/venues/hyperliquid_paper.py`, NEW `src/venues/hl_offensive_engine.py`, `tests/venues/` |
| `SPEC-W7-04` | `FBOT-03`, `FBOT-04`, `FBOT-13` | Alpaca Concentrated Catalyst Engine (`PEAD`, `Form 4` clusters, material `8-K`), dynamic SEC CIK ontology loader, fractional `day` limit execution, `src/validation.py` positive-OOS floor | `src/intel/ontology.py`, `src/intel/service.py`, NEW `src/catalyst_scanner.py`, `src/strategist.py`, `src/validation.py`, `tests/intel/`, `tests/test_validation_gate.py` |
| `SPEC-W7-05` | `FBOT-05`, `FBOT-06` | Active AI Offense Stack: fix `_gate_passed()` for Wave 3 `IntelEvent`s, 3 signed System 1 rubrics + Bayesian unlock (`n>=60` paper / `n>=100` live), refresh router catalog + 7d expiry alert, `$0-cost configured Tier-B role + owner-configured spend governor` `pm_forecaster`/`pm_rule_auditor` (`30/day`), signed `DigestBrief`, `$0.15/day` offensive runtime default + equity-scaled soft governor + Day-60 `>10%` ROI demotion | `src/system1/triggers.py`, `src/system1/rubrics.py`, `src/system1/sizing_gate.py`, `src/system1/calibration.py`, `src/llm/router.py`, `src/llm/prompts.py`, `src/llm/digestor.py`, `src/llm/ledger.py`, `tests/system1/`, `tests/llm/` |
| `SPEC-W7-06` | `FBOT-07`, `FBOT-10`, `FBOT-14` | `src/capital_router.py` (equity-tier splits, `exp(2·ĝ)` tilt, Dual-Horizon `[0.7, 1.2]` regime throttle, `-30%` sleeve demotion), `ops/offensive_tournament.py`, `ops/graduation_gate.py`, `src/venues/live/` interface contract & `models/live_arm/<engine>.json` dual-latch schema + AST ban, `deploy/financebot-venues.service`, docs sync & 6/6 closure gate | NEW `src/capital_router.py`, NEW `src/venues/live/__init__.py`, NEW `ops/offensive_tournament.py`, NEW `ops/graduation_gate.py`, NEW `deploy/financebot-venues.service`, docs sync |

---

## 2. Global Offensive Invariants

1. **Hard-coded, non-overridable single-order caps:** Per-profile ceilings in `config.py` / `src/guardrails.py` (`soak`: `$5.00`; `offensive_micro`: `min(0.25 * equity, 1250.00)`). No AI output, LLM field, or env var may raise them. **`reduce_only=True` exits are NEVER clamped** by `MAX_POSITION_SIZE`.
2. **Drawdown ladder (`offensive_micro`):**
   - Rolling 24h loss `<= -6.0%` equity → durable dual-latch quarantine + `sys.exit(1)`.
   - Peak-to-trough `<= -10.0%` → halve Kelly multiplier (`λ -> 0.5λ`), tighten edge hurdle `+50%`.
   - Trailing 7-day loss `<= -12.0%` → `FREEZE_NEW_ENTRIES` for 72h.
   - Peak-to-trough `<= -18.0%` → cut directional exposure cap to `50%` (carry/arb only).
   - Peak-to-trough `<= -25.0%` → `KILL_PROCESS` halt, cancel open orders, require operator `models/breaker_clear.json`.
   - Single-sleeve drawdown `<= -30.0%` → auto-demote that sleeve to shadow-only (`0%` live).
3. **Fail-closed & zero silent fallbacks:** Missing prices, missing quotes, mismatched cross-venue oracle rules, or corrupt state fail closed. Stale market data maps to `FREEZE_NEW_ENTRIES` — never blind `LIQUIDATE_ONLY`.
4. **AST zero-real-money guard preserved during Wave 7:** All `src/venues/*_paper.py` and `src/venues/*_engine.py` / `pm_arb_scanner.py` modules must pass AST checks proving zero signing libraries (`eth_account`, `web3`, `py_clob_client`, `cryptography.hazmat`), zero private keys, and zero write endpoints. `src/venues/live/` holds only the abstract interface contract (`BaseLiveAdapter` + dual-latch schema) until Wave 7B graduation.
5. **Model bans (`D-033`):** `z-ai/glm-5.3-flash` and `GPT-6.1 Terra` remain permanently banned everywhere.
6. **Dual-layer testing (`AGENTS.md` Rule #8):** Order-submission and cancel endpoints stay 100% mocked/blocked (zero real or paper orders in tests), zero `*.db` files committed, zero secrets printed or committed — **AND** every external news, filings, macro, market-data, broker, venue, or AI connector MUST also pass mandatory `@pytest.mark.live_data` real-internet read-only tests (`tests/test_live_news_pipeline.py` and `tests/test_live_venues_and_broker_readonly.py`) in the same session it is modified (offline mocks alone never certify live pipelines).

---

## `SPEC-W7-01` — Live-Blocking Plumbing Unblocks & `offensive_micro` Profile

**Covers:** `FBOT-01`, `FBOT-02`, `FBOT-03(d)`, `FBOT-10`.

### Exact File Targets & Contracts
1. **Withdrawable cash & scoped ledger path** — `src/broker.py:263-401`, `src/portfolio_manager.py:653-733`:
   - In `Broker.get_withdrawable_cash()`: when `cash_withdrawable` is absent on Alpaca paper/margin accounts (`is_cash_account() is False` or `config.PAPER is True`), compute `max(0.0, float(acct.cash) - unsettled_from_ledger)` (using `0.0` unsettled when the ledger has zero unsettled cash-account sales); fail closed (`None`) only when `cash` and `non_marginable_buying_power` are ALL absent/unreadable. Keep strict `cash_withdrawable` / ledger subtraction for live cash accounts.
   - In `Broker.get_accounting_ledger()` (`src/broker.py:383-387`): resolve `FINANCEBOT_ACCOUNT_LEDGER_PATH` → `namespaced_db_path(config.ACCOUNT_LEDGER_PATH, paper=config.PAPER)` (`models/account_ledger.{paper|live}.db`) → `config.ACCOUNT_LEDGER_PATH`. Support `FINANCEBOT_AUTO_INIT_LEDGER=true` on paper boot to initialize an empty schema cleanly rather than deadlocking boot.
2. **Open-order pagination (fixes 50-order truncation)** — `src/broker.py:849-872`:
   - Pass `limit=500` to `GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500)` and paginate via `after` / `until` cursor whenever a page returns `500` orders, deduplicating by order ID, until all open orders are retrieved.
3. **Dual-engine risk policy wiring, uncapped `reduce_only` exits, and crypto spot flag** — `run_bot.py:34-128`, `src/tactical_executor.py:770-860`, `src/tactical_executor.py:1089-1161`:
   - Call `resolve_risk_policy()` inside `run_dual()` (`run_bot.py`) and construct `RiskLimits` from the resolved policy (never raw `-$10` / `$5` config defaults when an offensive/growth profile is active).
   - In `TacticalExecutor`, **never clamp `reduce_only=True` exits** by `MAX_POSITION_SIZE` (exits must close full held quantity).
   - Enforce `config.CRYPTO_SPOT_EXECUTION_ENABLED=False` in `TacticalExecutor` (block new spot crypto entries when disabled; always allow `reduce_only` sells).
4. **XNYS session-hours gate & `stale -> FREEZE_NEW_ENTRIES`** — `src/tactical_executor.py:1089-1161, 1302, 1773-1807`, `src/guardrails.py:1945-1965`:
   - Determine equity market open status from broker clock + XNYS calendar (`exchange_calendars`, handling holidays & half-days); never pass `market_open=None` to guess session hours.
   - Measure staleness per asset class/venue (so 1 fresh crypto/FRED timestamp cannot mask stale equities). Outside XNYS regular session hours, anchor equity bar age to the prior regular session close rather than flagging overnight/weekends as stale.
   - In `RiskStateMachine._required_state()` (`src/guardrails.py:1945-1946`), map `data_staleness_seconds > max_staleness * 3` (and unknown staleness) to **`FREEZE_NEW_ENTRIES`**, never blind `LIQUIDATE_ONLY`.
5. **Covariance annualization (`* 252.0`)** — `src/strategist.py:1031-1064, 1226, 1261-1263, 1350`:
   - Add `annualization_factor: float = 252.0` to `estimate_covariance()` and scale daily covariance once before shrinkage/PSD floor so `port_vol = sqrt(w' Σ w)` and `TargetAllocation.expected_volatility` match annualized `VOLATILITY_TARGET_ANNUAL` (a 1% daily-vol asset yields `~15.87%` annualized vol).
6. **Strategist exposure caps, hedge overlay gate, and equity-only regime** — `src/strategist.py:977-1027, 1084-1129, 1308-1321`:
   - In `_apply_exposure_caps()`: when `not cfg.allow_core_shorts` (long-only book) and `net > cfg.max_net_exposure`, scale positive weights **proportionally** (`weights * (cfg.max_net_exposure / net)`) instead of uniform subtraction — zero weights may go negative.
   - In `compute_portfolio_hedge_overlay()`: return empty/zero overlay immediately when `not config.MACRO_HEDGE_OVERLAY_ENABLED`.
   - In `_classify_regime()`: compute `vol_63` / `drawdown_252` strictly over non-crypto equity symbols so crypto volatility cannot falsely trigger equity `liquidity_stress`/`crisis`.
7. **Once-per-trade net-edge hurdle** — `src/edge.py:746-752, 894-903`, `src/tactical_executor.py:196-210`:
   - Replace `MIN_TRADE_EDGE_BPS * horizon_days` with:
     `required_edge_bps = all_in_rt_cost_bps + max(MIN_TRADE_EDGE_BPS, OPPORTUNITY_CARRY_BPS_DAY * horizon_days)`
     with `MIN_TRADE_EDGE_BPS = 15.0` (charged once per round trip) and `OPPORTUNITY_CARRY_BPS_DAY = 1.5` (`~3.8%/yr` opportunity carry). Preserve existing `exit_is_market_and_ungated` and `missing_horizon_fails_closed` invariants.
8. **Multi-process safe PIT persistence** — `src/data.py:715-755`:
   - Guard `records.jsonl` persistence with `fcntl.flock` + reload-merge-atomic-replace (plus optional live-quote snapshot helper `models/live_market_snapshot.json`) so concurrent processes (`financebot.service` + `financebot-venues.service` + `build_feature_store.py`) never clobber each other's records.
9. **Historical FRED `available_at` vintage fix** — `src/macro.py:256-280`:
   - Keep `retrieved_at` as explicit audit metadata while allowing historical backfill (`backfill_mode=True` / historical observations older than `lag_days`) to stamp `available_at = event_time + timedelta(days=lag_days)` (when `retrieval` is later than `event_time + lag_days` in backfill mode; preserving strict live-vintage `max(event_time + lag, retrieved_at)` for real-time fetches so `SPEC-W1-03` tests remain 100% green!).
10. **`offensive_micro` risk profile & drawdown ladder** — `config.py`, `src/guardrails.py:2147-2205`:
    - Add `offensive_micro` profile to `_RISK_PROFILES`: `max_position_pct=0.25`, `max_position_size_abs=1250.00`, `max_gross_exposure_pct=1.00`, `daily_loss_pct=0.06`, `daily_loss_limit_abs=600.00`, `max_open_positions=6`, plus the `-6%` 24h / `-10%` half-Kelly / `-12%` 7d 72h freeze / `-18%` 50% directional cut / `-25%` `KILL_PROCESS` ladder. Keep `soak` (`$5.00` / `-$10.00`) intact as the breaker step-down target.

### Required Offline Tests & PASS Evidence (`SPEC-W7-01`)
- New `tests/test_w7_01_plumbing.py` covering every item 1–10 with failing-before / passing-after regression tests (including negative/adversarial tests: missing cash fields fail closed, 1,000-order pagination returns all 1,000, `reduce_only` sells full position even above `MAX_POSITION_SIZE`, Sunday/overnight stale tick stays `NORMAL` or `FREEZE_NEW_ENTRIES` never `LIQUIDATE_ONLY`, 1%-daily-vol covariance yields `~15.87%` annual vol, long-only `_apply_exposure_caps` produces `min(weights) >= 0`, `MACRO_HEDGE_OVERLAY_ENABLED=False` emits zero hedges, crypto vol excluded from equity regime, 10-day `+120 bps` trade passes once-per-trade hurdle, concurrent `flock` writes lose zero records, `offensive_micro` enforces `-6%` daily / `-25%` peak and rejects AI/env cap escalation).
- **PASS Command:** `.venv/bin/python -m pytest tests/test_w7_01_plumbing.py tests/test_edge.py tests/test_horizon_edge_gate.py tests/test_staleness.py tests/test_risk_fail_closed.py tests/test_strategist.py tests/test_macro_connectors.py tests/test_treasury_sweep.py -q`

---

## `SPEC-W7-02` — Polymarket + Kalshi Velocity Printer (Paper-Pure, `#1` Small-Capital Earner)

**Covers:** `FBOT-08`, `FBOT-11`, `RD-09`.

### Exact File Targets & Contracts
1. **Durable SQLite `_positions` & Venue Fee Profiles** — `src/venues/polymarket_paper.py`:
   - Persist open `PaperPosition` rows and linked `BlindEstimate` metadata in SQLite (next to `PolymarketScoringLedger`) so restarts never wipe open paper positions or tournament evidence.
   - Add configurable venue fee profile `FINANCEBOT_POLYMARKET_VENUE_PROFILE` (`"polymarket_global"` default vs `"polymarket_us"`):
     - `polymarket_global`: maker `0%`; taker `C * rate * p * (1 - p)` with `rate = 0.0` (geopolitics), `0.01` (economics/culture/weather/non-election politics/general crypto), `0.05` (finance/sports/elections/tech/short-duration crypto).
     - `polymarket_us`: maker `0%`; taker `C * 0.0695 * p * (1 - p)`.
   - Add `simulate_maker_fill(order_price, next_book)` requiring strict **`trade_through`** (subsequent ask `<= order_price` for buy, or observed trade print `< order_price`; never mid-price fills).
   - Add offensive `PositionCaps` preset (`max_market_pct=0.10` structural/lag, `0.04` forecast, `max_cluster_pct=0.25` arb / `0.15` cluster, `max_depth_pct=0.25`).
2. **Kalshi Read-Only Paper Collector & Fee Model** — NEW `src/venues/kalshi_paper.py`:
   - Pure-stdlib read-only public Kalshi API client (URL allow-list strictly read-only market/orderbook/candlestick GET endpoints; zero signing/auth/POST order paths; AST-guarded identical to `polymarket_paper.py`).
   - Exact Kalshi quadratic fee math: `taker_fee = ceil_cent(0.07 * N * P * (1 - P))`, `maker_fee = ceil_cent(0.0175 * N * P * (1 - P))`.
   - Depth-walked VWAP cost `depth_walked_cost()` with strict bid/ask sorting and zero extrapolation past visible depth.
3. **Deterministic Structural Arb Scanner** — NEW `src/venues/pm_arb_scanner.py`:
   - **E1 — Intra-Venue NegRisk Multi-Outcome Partition Arb:** Exhaustive mutually exclusive partition `{M_1..M_k}` (including "Other") where `K(Q) = sum(vwap_ask_i(Q) + fee_i(Q))`, `(Q - K)/K >= 0.006`, annualized velocity `((Q - K)/K) * 365 / max(T_days, 1) >= 0.25`, and `T_days <= 30`.
   - **E2 — Cross-Venue Parity Arb (Polymarket ↔ Kalshi):** Edge `e = 1.0 - (vwap_A + fee_A/N + vwap_B + fee_B/N + delta_leg)` (`delta_leg = 0.01`), requiring **3-way resolution equivalence** (`RuleEquivalenceReceipt`: deterministic source/deadline/threshold match + `$0` AGY Carbon `pm_rule_auditor` match + System 1 `resolution_equivalence == "same"`). **Hard-reject on any mismatch or ambiguity.** Mismatch risk `q` defaults `0.01`, gate `(1 - q)*e - q*K > 0.005`, annualized `>= 25% APR`, `T_days <= 30`. Simulate leg-2 partial-fill unwind at bid minus 1 tick.
   - **Logical Monotonicity / Term-Structure Arb:** Dominating pair `A ⊆ B` where `ask_B + ask_not_A + fees + delta_leg < 1.00 - 0.006`.
4. **Velocity & Resolution-Lag Engine** — NEW `src/venues/pm_velocity_engine.py`:
   - **E3 — Primary-Source Resolution-Lag Sniper (`<= 21d`):** Triggered by Tier-1 `src/intel/` PIT events (`sec_8k`, `fred`, `gdelt`, `gpr`) mapped to market resolution rules + System 1 `pm_resolution_signal`. Conservative `p_L = 1 - q_dispute` (default `0.985`), enter when `c_all_in <= p_L - 0.01`, fractional Kelly `λ = 0.50`, capped at `10% E` per market / `25% E` sniper cluster.
   - **E4 — Calibrated Blind-Kelly Directional (`<= 21d`):** Preserves hash-chained `BlindEstimate(odds_seen=False)` written before any quote fetch; shrunk `p_L = p_mkt + κ*(p_model - p_mkt)` (`κ` initialized `0.30`, learned from resolved Brier scores); enter when `p_L - c_all_in - C_intel/N >= 0.035`; fractional Kelly `λ = 0.25`, capped at `4% E` per bet. Maker-first limit posting when spread `> $0.03`.
   - **E5 — Maker-Reward Quoting (Shadow/Tournament Only):** Logs simulated passive quote PnL and adverse-selection drift; `0%` live-eligible until measured positive.
   - Taker shadow fill realism: walk decision-time L2 book, then compare against delayed `t + 2s` snapshot when available and take the **worse** price.

### Required Offline Tests & PASS Evidence (`SPEC-W7-02`)
- New `tests/venues/test_w7_02_pm_velocity.py` testing: SQLite position persistence across engine restarts, Global vs US Polymarket fee math, Kalshi quadratic `ceil_cent` fees, NegRisk 4-bucket arb, cross-venue rule-mismatch hard rejection, leg-2 partial-fill unwind loss accounting, E3 lag sniper, E4 blind-before-odds hash chain + shrinkage, `trade_through` maker fill realism (rejecting mid-price fills), and AST zero-real-money guards across all `src/venues/` paper/scanner/velocity modules.
- **PASS Command:** `.venv/bin/python -m pytest tests/venues/test_w7_02_pm_velocity.py tests/venues/test_polymarket_paper.py -q`

---

## `SPEC-W7-03` — Hyperliquid Spot+Perp Carry & Carry-Aligned TSMOM (Paper-Pure)

**Covers:** `FBOT-09`, `FBOT-12`, `RD-10`.

### Exact File Targets & Contracts
1. **Read-Only `fundingHistory` Collector & Multi-Asset Universe** — `src/venues/hyperliquid_paper.py`:
   - Add `fetch_funding_history(coin, start_ms, end_ms)` using existing allow-listed read-only `POST /info {"type": "fundingHistory"}` to compute `funding_ema_24h_apr`, `funding_ema_72h_apr`, and `oi_zscore_14d`.
   - Add `select_spot_perp_universe(contexts, spot_assets, min_oi_usd=5_000_000)` restricting live-eligible carry strictly to perps with a verified native HL spot pair (`BTC, ETH, SOL, HYPE` + any verified native HL spot wrapper meeting `OI >= $5M`).
   - Use verified base fees (`1.5 bps` perp maker / `4.5 bps` perp taker; `4.0 bps` spot maker / `7.0 bps` spot taker; zero gas) and track the `0.01%/8h` (`~10.95%` APR) baseline interest component in RD-10 metrics.
2. **Offensive HL Paper Engine (`2A` + `2B` + Shadow `2C`)** — NEW `src/venues/hl_offensive_engine.py`:
   - **Sleeve 2A — True Delta-Neutral Spot+Perp Carry (`50%` of HL):** Long Spot + Short Perp on native HL spot pairs (`leverage = 2.0×–2.5×` isolated margin only, `liquidation_buffer >= 25%`, auto-rebalance collateral at `15%` buffer). Enter when `funding_ema_72h_apr >= 14.0%` AND `expected_7d_carry - round_trip_maker_fees_and_spread > 0.15%`. Exit hysteresis when `funding_ema_24h_apr < 5.0%` for 24h OR `6` consecutive negative funding hours.
   - **Sleeve 2B — Carry-Aligned Time-Series Momentum (`50%` of HL):** Low-parameter vol-targeted TSMOM on `BTC, ETH, SOL, HYPE` (expandable up to top-8 `OI >= $25M` perps only when replay improves Sharpe): signal `s = sign(0.5*r_20 + 0.5*r_60)`, notional `min(2.0, 0.40 / sigma_ann) * sleeve_capital` (isolated margin, max `2.0%` sleeve risk to stop, max `3` concurrent positions). **Anti-crowding filter:** skip any entry paying `> 30% APR` funding; incorporate Wave 3 GPR shock + OI z-score + System 1 `crypto_crowding_regime` veto/modulation. Entries modeled strictly as `trade_through` maker limits (`1.5 bps`); **all `3.0× ATR_14` hard stop-loss exits modeled strictly as taker (`4.5 bps` + full spread + ATR slippage)**.
   - **Sleeve 2C — Cross-Perp Alt Carry / Crowding Squeeze (Shadow-Only, `0%` Live-Eligible):** Explicitly isolated at `0.0` live-eligible weight, capped at `1.25×` isolated leverage, logging replay/paper stress behavior across alt short-squeeze episodes (cannot enter graduation without `>= 30` episodes, worst episode `< 1.5×` stop, `max_dd < 12%`, `CI-low > 0`).

### Required Offline Tests & PASS Evidence (`SPEC-W7-03`)
- New `tests/venues/test_w7_03_hl_offensive.py` testing: `fundingHistory` EMA & OI z-score math, spot+perp fee/carry entry & exit hysteresis, isolated liquidation buffer rebalance, TSMOM anti-crowding filter (`>30%` paying funding blocked), taker-costed hard stop exits (never maker-costed), `2C` strictly locked to `0%` live-eligible shadow mode, and AST zero-mainnet-write guard across `hyperliquid_paper.py` and `hl_offensive_engine.py`.
- **PASS Command:** `.venv/bin/python -m pytest tests/venues/test_w7_03_hl_offensive.py tests/venues/test_hyperliquid_paper.py -q`

---

## `SPEC-W7-04` — Alpaca Concentrated Catalyst Engine & Validation Floor

**Covers:** `FBOT-03`, `FBOT-04`, `FBOT-13`. *(Runs in Batch 2 after `SPEC-W7-01` merges.)*

### Exact File Targets & Contracts
1. **Dynamic SEC CIK Ontology Expansion** — `src/intel/ontology.py`:
   - Add deterministic `load_sec_cik_ontology(path)` ingesting a PIT SEC `company_tickers.json` snapshot so `IntelService` and `sec_edgar.py` resolve small/mid-cap `$300M–$10B` catalyst equities cleanly while keeping `AMBIGUOUS_TICKERS` and all `PSQ` vs `PSQH` collision tests 100% intact.
2. **Catalyst Scanner (`PEAD` + `Form 4` + Material `8-K`)** — NEW `src/catalyst_scanner.py`:
   - Universe filter: market cap `$300M–$10B`, price `>= $5.00`, `ADV >= $2M` (preferred `$5M`), quoted spread `<= 25 bps`, hard-banning `TLT, IEF, LQD, HYG` and inverse ETFs.
   - **S1 — Form 4 Insider Cluster:** `>= 2` distinct officers/directors with open-market code `P` (non-10b5-1) within 10–14 trading days totaling `>= $100,000`, zero distress `8-K` (`1.03/3.01/4.02`), `close > SMA_20`. Hold `20–60d` (`2.5× ATR_14` trailing stop).
   - **S2 — PEAD (Earnings Drift without Paid Consensus):** `8-K Item 2.02` (`available_at` within 24h) + overnight/earnings-day abnormal gap `>= +4.0%` + volume confirmation (`RVOL >= 2.0×`) + System 1 `catalyst_direction == "bullish_catalyst"` (`p >= 0.65`). Entry via fractional/whole-share `time_in_force="day"` marketable limit (ask + 5 bps) after opening stabilization. Hold `20–60d` (`2.0× ATR_14` trailing stop).
   - **S3 — Material 8-K Asymmetric Catalyst (`1.01/2.01/5.02`):** DeepSeek signed `DigestBrief` (`relevance >= 0.75`, `direction == +1`) + System 1 `catalyst_authenticity == "authentic"`. Hold `10–20d`.
3. **Concentrated Offensive Strategist Integration** — `src/intel/service.py`, `src/strategist.py`:
   - Wire signed Intel v2 + System 1 features (`intel:pead_gap_z`, `intel:insider_cluster_usd_pct_mcap`, `intel:digest_signed_score`, `intel:s1_signed_conviction`) into offensive strategist scoring, using Dual-Horizon `expected_return` as ranker/filter and annualized covariance (`W7-01`) for slot correlation caps.
   - Concentrated slot rules: `4–5` slots (`$2.5k–$5k`) scaling to `6–8` slots (`>= $5k`), `max_symbol_weight = 0.25`, `VOLATILITY_TARGET_ANNUAL = 0.25`, `SGOV` residual-only (`$0` when slots are full). Exits (`reduce_only=True`): trailing ATR stop, `-12%` hard stop, time stop, or System 1 `thesis_integrity == "broken"` (`p >= 0.70`).
4. **Validation Gate Positive-Expectancy Floor** — `src/validation.py:955-1035`:
   - Extend `assert_validation_gate()` with rule **G8**: reject any model whose out-of-sample aggregate `cost_adjusted_pnl <= 0` or `mean_return <= 0` (preventing `-4.3%` models from ever being registered or promoted; explicit opt-in flag `allow_negative_oos=False` default strictly `False`).

### Required Offline Tests & PASS Evidence (`SPEC-W7-04`)
- New `tests/test_w7_04_catalysts.py` covering: dynamic CIK ontology load + zero `PSQ`/`PSQH` regression, S1/S2/S3 candidate scoring with strict `available_at <= decision_time` PIT checks, `TLT/IEF/LQD/HYG` & inverse ETF hard exclusion, fractional `day` limit order shape, `SGOV` dropping to `$0` when catalyst slots fill, and `assert_validation_gate()` rejecting `-4.3%` OOS models.
- **PASS Command:** `.venv/bin/python -m pytest tests/test_w7_04_catalysts.py tests/intel/test_ontology.py tests/test_validation_gate.py -q`

---

## `SPEC-W7-05` — Active AI Offense Stack (`$0.15/day` Default + Equity Scaler + Signed System 1)

**Covers:** `FBOT-05`, `FBOT-06`.

### Exact File Targets & Contracts
1. **Fix System 1 `_gate_passed()` for Wave 3 `IntelEvent`s** — `src/system1/triggers.py:183-192`:
   - Accept 4-gate-stamped Wave 3 `IntelEvent` payloads (including `filter_verdict`, `gate_verdict`, `metadata["gate_passed"]`, `metadata["verdict"]`, and `FilterVerdict.passed is True`) without accepting unfiltered/failed events (`passed is False` or missing verdict still fail closed!).
2. **Signed System 1 Offensive Rubrics & Bayesian Unlock** — `src/system1/rubrics.py`, `src/system1/sizing_gate.py`, `src/system1/calibration.py`:
   - Add 3 signed 3-way offensive rubrics (preserving all 4 Wave 5 rubrics intact):
     1. `catalyst_direction`: `("bullish_catalyst", "bearish_catalyst", "abstain")`
     2. `pm_resolution_signal`: `("resolves_yes", "resolves_no", "abstain")`
     3. `crypto_crowding_regime`: `("squeeze_up", "squeeze_down", "abstain")`
     *(plus `resolution_equivalence`: `("same", "different", "abstain")` for cross-venue PM parity arb)*
   - Add `signed_conviction_score(verdict) -> float` returning `p_pos - p_neg ∈ [-1.0, +1.0]` when `p_abstain <= 0.25` and `max(p_pos, p_neg) >= 0.60`, else `0.0`.
   - Extend `sizing_gate.py` / `calibration.py` with `mode: Literal["paper_tournament", "live"]`: unlock `0.5×–1.5×` modulation when `ECE <= 0.08`, Bayesian/bootstrap `P(BSS > 0) >= 0.90`, and **`n >= 60`** (`paper_tournament`) or **`n >= 100`** (`live`). Exits remain unconditionally `1.0×`.
3. **Router Catalog Refresh, Expiry Alert & `$0` AGY Offensive Roles** — `src/llm/router.py`, `src/llm/prompts.py`, `src/llm/digestor.py`, `src/llm/ledger.py`:
   - Refresh `_VERIFIED_AT` in `src/llm/router.py` (with helper check emitting a structured warning `7` days before `MODEL_VERIFICATION_MAX_AGE_DAYS` expiry so it never silently dies on `2027-01-04`). Keep `BANNED_MODELS` (`z-ai/glm-5.3-flash`, `gpt-6.1-terra`) strictly enforced (`D-033`).
   - Add two Tier-B `$0` AGY Carbon roles (`agy/gemini-4-carbon-high` primary → `google/gemini-4-carbon` → `meta/muse-ember` → `deepseek/deepseek-v4.1-flash-1017`): `pm_forecaster` (strict blind prompt with AST/unit guard proving zero odds/prices enter prompt) and `pm_rule_auditor` (structured `RuleEquivalenceReceipt` JSON). Raise `$0` AGY daily call cap to `30/day`.
   - Extend `DigestBrief` (`src/llm/digestor.py`) with signed `direction: Literal[-1, 0, 1]` and `catalyst_type`, using a static `>= 1024`-token cacheable system prefix for DeepSeek V4.1 Flash cache-read hits.
   - **Spend Governor & Day-60 ROI Demotion:** Keep Wave 4/5 hard SQLite ledger ceilings (`$0.50` / `$0.10`) intact (zero Wave 4/5 test regressions). Add offensive runtime budget profile (`$0.10` System 2 + `$0.05` System 1 = `$0.15/day` hard runtime default) AND equity-scaled soft governor `soft_cap_usd = min(0.12, 0.015 * total_equity / 365.0)` deferring non-urgent Tier-A batch digests while preserving `$0` AGY and System 1 calls. Book exact per-trade `C_intel` into trade/sleeve PnL; implement `evaluate_ai_roi_demotion(sleeve_ai_cost_30d, sleeve_gross_profit_30d, days_active)` auto-demoting any sleeve to deterministic + `$0` AGY-only after Day 60 if AI spend `> 10%` of gross profit (or gross profit `<= 0`).

### Required Offline Tests & PASS Evidence (`SPEC-W7-05`)
- New `tests/system1/test_w7_05_system1_offense.py` and `tests/llm/test_w7_05_llm_offense.py` testing: `_gate_passed` accepts 4-gate-passed `IntelEvent`s and rejects failed/unfiltered events, signed conviction scores + Bayesian `n >= 60 / n >= 100` unlock, `7`-day catalog expiry warning, `pm_forecaster` blind-prompt zero-odds-leak assertion, `D-033` ban intact, equity-scaled soft governor at `$1k` (`~$0.04/day`) vs `$5k` (`$0.12/day`), and Day-60 ROI demotion trigger.
- **PASS Command:** `.venv/bin/python -m pytest tests/system1/ tests/llm/ -q`

---

## `SPEC-W7-06` — Cross-Venue Capital Router, 24/7 Paper Tournament, Independent Graduation Gate & Docs Sync

**Covers:** `FBOT-07`, `FBOT-10`, `FBOT-14`. *(Runs in Batch 2 after Batch 1 + `SPEC-W7-04` merge.)*

### Exact File Targets & Contracts
1. **Cross-Venue Capital Router** — NEW `src/capital_router.py`:
   - Equity-tier base splits:
     - `$1,000 – $2,499`: `55%` PM (`30%` Poly / `25%` Kalshi), `40%` HL (`20%` Carry / `20%` TSMOM), `5%` reserve, `0%` live Alpaca *(Alpaca still paper-active from Day 1)*.
     - `$2,500 – $4,999`: `45%` PM, `35%` HL, `20%` Alpaca Catalysts (once graduated; else redistributed to passing sleeves/reserve).
     - `$5,000 – $14,999`: `35%` PM, `35%` HL, `30%` Alpaca.
     - `>= $15,000`: `25%` PM, `35%` HL, `40%` Alpaca (`SGOV` idle-cash buffer at `>= $25k`).
   - Dynamic weighting: `w_i = base_i * clip(exp(2.0 * g_hat_28d_i), 0.5, 1.5)` renormalized, capacity-clipped by 14d median fillable depth, multiplied by Dual-Horizon global regime throttle in `[0.7, 1.2]`, respecting hard venue caps (`PM <= 60%`, `HL <= 45%`, `Alpaca <= 50%`), and enforcing `-30%` single-sleeve shadow demotion.
2. **Wave 7B Live-Adapter Interface Contract & Dual-Latch Schema** — NEW `src/venues/live/__init__.py`:
   - Abstract `BaseLiveAdapter` protocol + `LiveArmReceipt` verifier requiring **both** `FINANCEBOT_LIVE_<VENUE>_ARMED=true` AND an owner-written `models/live_arm/<engine>.json` referencing a valid `GRADUATE_LIVE` receipt hash from `ops/graduation_gate.py`.
   - Zero signing libraries, zero private keys, zero mainnet order calls in Wave 7 (enforced by AST test across `src/venues/`).
3. **24/7 Live-Paper Tournament & Independent Per-Engine Graduation Gate** — NEW `ops/offensive_tournament.py`, NEW `ops/graduation_gate.py`:
   - Read-only CLI aggregating SQLite ledgers (`account_ledger.{paper|live}.db`, PM/Kalshi `scoring.db`, HL `hl_paper.db`, LLM & System 1 budget ledgers) into a reproducible daily tournament scorecard + binary per-engine verdict (`GRADUATE_LIVE` / `CONTINUE_PAPER` / `KILL_AND_REBUILD`):
     - **1A — PM Structural Arb:** `>= 20–30` verified opportunities over `>= 14d`, `0` unrecovered leg failures, fill integrity `>= 90%`, net PnL `> 0` after fees + `1¢` leg-slip.
     - **1B — PM Lag + Blind Kelly:** `>= 40` resolved contracts, `BSS > +0.02`, net PnL `> 0` after depth-walk + fees + `C_intel`.
     - **2A — HL Spot+Perp Carry:** `>= 21d` (`>= 500` hourly ticks), net annualized yield `>= 12%`, `0` liquidations, `max_dd < 8%`.
     - **2B — HL Carry-Aligned TSMOM:** 1-yr `trade_through` + taker-stop replay CI-low `> 0` AND `>= 25` live-paper round trips, net expectancy `> 0`, `max_dd < 12%`.
     - **3 — Alpaca Concentrated Catalysts:** 2-yr PIT causal replay (`>= 100` events, CI-low `> 0`) AND `>= 15` live-paper round trips over `>= 21d`, slippage `<= 25 bps`, net PnL `> 0`.
   - No `--force` or override flag (identical discipline to `ops/final_decision.py`).
4. **24/7 Multi-Venue Paper Service Unit** — NEW `deploy/financebot-venues.service`:
   - Systemd unit running the read-only live-book/funding 24/7 paper tournament loop on `/opt/financebot`, verified with `systemd-analyze verify` and wired into `ops/watchdog.py` monitoring.
5. **Docs Sync & Wave 7 Independent Closure Gate:**
   - Sync `Vision.md` (+ `/root/Knowledge/Projects/financebot/Vision.md` byte-identical mirror), `OPERATIONS.md`, `CHANGELOG.md`, `README.md`, `README_SIMPLE.md`, `specs/ACCEPTANCE-COVERAGE.md`, and run full offline test suite + independent cross-vendor read-only audit (`6/6 PASS`).

### Required Offline Tests & PASS Evidence (`SPEC-W7-06`)
- New `tests/test_w7_06_tournament_and_router.py` covering: tier splits across `$1k / $3k / $10k / $25k`, `exp(2·ĝ)` tilt + regime multiplier + venue caps + `-30%` sleeve demotion, `LiveArmReceipt` fail-closed verification (missing env or missing/tampered file refuses), per-engine `GRADUATE_LIVE` / `CONTINUE_PAPER` / `KILL_AND_REBUILD` verdicts with zero `--force` flag, AST zero-signing check across `src/venues/`, and `deploy/financebot-venues.service` directive checks.
- **PASS Command:** `.venv/bin/python -m pytest tests/test_w7_06_tournament_and_router.py tests/test_watchdog.py -q` and full suite `.venv/bin/python -m pytest -q`.

---

## Wave 7A Operational Completion Addendum (`SPEC-W7-06b` & `SPEC-W7-06c`)

*(Paper-pure operational wiring enabling the Weeks 2–4 live-paper tournament and immediate historical replays before Wave 7B `SPEC-W7-07+` live adapters.)*

### `SPEC-W7-06b` — 24/7 Paper-Only Multi-Venue Runner Loop & Live-Book Collector

**Covers:** `FBOT-11`, `FBOT-12`, `FBOT-14`, `RD-09`, `RD-10`.

#### Exact File Targets & Contracts
1. **Paper-Only Multi-Venue Runner (`NEW ops/venues_paper_runner.py`):**
   - Strictly read-only public venue ingestion (zero signing libs, zero private keys, zero mainnet order/write endpoints — verified by AST guard covering `ops/venues_paper_runner.py` alongside `src/venues/**/*.py`).
   - Polls public venue feeds via injectable transports/collectors (zero real network calls in unit tests):
     - **Hyperliquid (`2A` Carry + `2B` TSMOM + `2C` Shadow):** uses `HyperliquidReadOnlyCollector` (`fetch_snapshots`, `fetch_funding_history`) to feed `HlOffensivePaperEngine` (`models/hl_paper.db`), updating `hl_sleeve_state`, `hl_positions`, `hl_equity_curve`, and `hl_sleeve_telemetry` on every cycle while honoring isolated-margin liquidation buffer rebalance (`< 15%`), `funding_ema_72h_apr >= 14%` entry / `< 5%` exit hysteresis, and TSMOM anti-crowding (`> 30% APR` skip) + taker-costed stops.
     - **Polymarket + Kalshi (`1A` Arb + `1B` Lag/Blind Kelly):** uses read-only public Polymarket CLOB/Gamma GET + `KalshiPaperCollector` GET (strictly allow-listed read-only URLs via `validate_polymarket_url` / `validate_kalshi_url`) to feed `PMArbScanner` (`scan_negrisk_partition`, `evaluate_cross_venue_parity`, `scan_monotonicity_arb`) and `PolymarketPaperEngine` (`models/polymarket_positions.db`, `models/scoring.db`, `models/polymarket_blind_log.jsonl`), preserving strict blind-before-odds ordering and `trade_through` maker fill realism.
   - **Graduation Metrics Export:** writes a deterministic, fail-closed `models/graduation_inputs.json` snapshot (atomic temp-file + `os.replace`) derived from the paper SQLite ledgers + optional replay artifact (`--replays-json`), directly consumable by `ops/graduation_gate.py --inputs models/graduation_inputs.json`.
   - **Resilience & CLI:** supports `--once`, `--loop --interval-seconds <N>` (default `300`), `--models-dir`, `--replays-json`, `--dry-run-fixtures` (offline smoke mode), clean `SIGTERM`/`SIGINT` shutdown, per-venue exception isolation (one venue HTTP timeout/error logs `[venues_runner] venue_error=...` and increments error counters without crashing other venues or fabricating zero prices!), and emits `[telemetry] venues_runner ...` lines on stdout.
2. **Hardened Systemd Unit (`NEW deploy/financebot-venues-runner.service`):**
   - Separate from read-only `deploy/financebot-venues.service` (leaving `SPEC-W7-06` untouched!).
   - Matches `deploy/financebot.service` / `deploy/financebot-venues.service` hardening: `FINANCEBOT_PAPER=true`, `OnFailure=financebot-alert@%n.service`, `StartLimitIntervalSec=1800`, `StartLimitBurst=5`, `User=financebot`, `Group=financebot`, `WorkingDirectory=/opt/financebot`, `EnvironmentFile=/etc/financebot.env`, `Environment=PYTHONUNBUFFERED=1`, `ExecStart=/opt/financebot/.venv/bin/python /opt/financebot/ops/venues_paper_runner.py --loop`, `Restart=on-failure`, `RestartSec=15`, `NoNewPrivileges=true`, `ProtectSystem=full`, `ProtectHome=read-only`, `PrivateTmp=true`, `MemoryMax=1G`, `SyslogIdentifier=financebot-venues-runner`. Verified clean with `systemd-analyze verify`.

#### Required Offline Tests & PASS Evidence (`SPEC-W7-06b`)
- New `tests/test_w7_06b_venues_runner.py` testing: one full mocked cycle populating `hl_paper.db`, `polymarket_positions.db`, `scoring.db`, and `graduation_inputs.json`; verifying `ops/offensive_tournament.py::build_scorecard()` reads the populated DBs with `status="ok"` and non-zero observations; verifying `ops/graduation_gate.py::evaluate_graduation_gate()` consumes `graduation_inputs.json` cleanly; per-venue error isolation (HL error does not crash PM or fabricate prices); AST zero-signing / zero-write guard on `ops/venues_paper_runner.py`; and `deploy/financebot-venues-runner.service` directive checks + `systemd-analyze verify`.
- **PASS Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_w7_06b_venues_runner.py tests/test_w7_06_tournament_and_router.py -p no:cacheprovider -q`

---

### `SPEC-W7-06c` — Historical Causal Replay CLI for Engine 2B (1-Yr HL TSMOM) & Engine 3 (2-Yr Alpaca Catalysts)

**Covers:** `FBOT-07`, `FBOT-12`, `FBOT-13`, `RD-10`.

#### Exact File Targets & Contracts
1. **Deterministic Causal Replay Engine & CLI (`NEW ops/run_w7_replays.py`):**
   - **Engine 2B — 1-Yr Hyperliquid Carry-Aligned TSMOM Replay (`run_hl_tsmom_replay`):**
     - Replays historical daily OHLCV + funding series across `BTC, ETH, SOL, HYPE` strictly causally (decision at bar `t` using history `<= t`, entry fill strictly at `t + 1` via `trade_through` maker limit `1.5 bps`, anti-crowding filter skipping entries paying `> 30% APR` funding, and all `3.0× ATR_14` hard stops modeled strictly as taker `4.5 bps` + full spread + ATR slippage via `src/venues/hl_offensive_engine.py`).
     - Computes net expectancy, total trades, max drawdown, annualized Sharpe, day-blocked bootstrap 95% CI (`seed=42`, emitting `replay_ci_low`, `replay_ci_high`), `replay_completed` boolean, and honest `significance` (`"insufficient_evidence"` when `< 25` trades).
   - **Engine 3 — 2-Yr Alpaca Concentrated Catalyst PIT Replay (`run_alpaca_catalyst_replay`):**
     - Replays historical PIT catalyst events (`S1` Form 4 clusters, `S2` PEAD `8-K 2.02`, `S3` material `8-K 1.01/2.01/5.02`) + daily OHLCV strictly enforcing `available_at <= decision_time` (any future-dated event is rejected and counted in `pit_violations_blocked`, NEVER leaked into returns!), next-bar `t + 1` open/marketable-limit entry (`ask + 5 bps` / spread + slippage), `TLT/IEF/LQD/HYG` & inverse ETF hard exclusion, `src/strategist.py::allocate_offensive_catalysts()` slot/weight/correlation rules, `SGOV` residual-only carry separated cleanly from trading alpha, and `reduce_only=True` exits (ATR trailing stop, `-12%` hard stop, time stop).
     - Computes `replay_events`, net PnL, mean slippage bps, max drawdown, day-blocked bootstrap 95% CI (`seed=42`, emitting `replay_ci_low`, `replay_ci_high`), separated `sgov_carry_usd`, and honest `significance` (`"insufficient_evidence"` when `< 100` events).
   - **Provenance & Graduation-Gate Compatibility:**
     - Every replay report carries explicit `data_provenance: Literal["real_market_history", "synthetic_fixture"]`, `reproducibility_sha256` (canonical JSON excluding volatile `generated_at`), `"what_remains_unproven"`, and `graduation_replay_fields` matching `ops/graduation_gate.py` keys (`2B`: `replay_ci_low`, `replay_completed`; `3`: `replay_events`, `replay_ci_low`).
     - **Critical honesty guard:** Synthetic fixtures (`data_provenance == "synthetic_fixture"`) MUST stamp `real_market_verified = False` and NEVER represent themselves as live-market graduation proof (while real historical data fetched manually via `--fetch-hl-live` or supplied via `--hl-data` / `--alpaca-data` carries `data_provenance = "real_market_history"` + source timestamps/checksums).
     - Optional manual-only `--fetch-hl-live` flag uses a strictly allow-listed read-only `POST https://api.hyperliquid.xyz/info` fetcher inside `ops/run_w7_replays.py` (`type in {"candleSnapshot", "fundingHistory"}` only, zero signing/exchange endpoints, zero keys, `$0.00`, leaving `src/venues/hyperliquid_paper.py` untouched) to run a real 1-year Hyperliquid 2B replay on demand from CLI (NEVER invoked inside `pytest`!).

#### Required Offline Tests & PASS Evidence (`SPEC-W7-06c`)
- New `tests/test_w7_06c_replays.py` testing: causal next-bar execution (same-bar lookahead rejected), strict PIT `available_at > decision_time` event rejection, taker-costed `3× ATR` stops & anti-crowding `> 30%` funding skip in 2B replay, `TLT/IEF/LQD/HYG` hard ban & separated `SGOV` carry in Engine 3 replay, deterministic `seed=42` bootstrap CI + `reproducibility_sha256`, `synthetic_fixture` provenance honesty guard, direct output compatibility with `ops/graduation_gate.py`, and zero network calls during `pytest`.
- **PASS Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_w7_06c_replays.py tests/test_w7_06_tournament_and_router.py -p no:cacheprovider -q`

---

### `SPEC-W7-06d` — Live Polymarket Gamma + Kalshi Market Discovery in Paper Runner

**Covers:** `FBOT-11`, `FBOT-14`, `RD-09`.

#### Exact File Targets & Contracts
1. **Live Read-Only Market Discovery (`ops/venues_paper_runner.py`):**
   - **Polymarket Gamma Discovery (`discover_polymarket_markets`):**
     - Polls strictly allow-listed `https://gamma-api.polymarket.com/markets?active=true&closed=false&limit=<N>` (validated via `validate_polymarket_url`, injectable transport for 100% offline unit tests, polite rate-limit sleep).
     - Filters deterministically to active, non-closed binary CLOB markets resolving within `<= 30 days` (`enableOrderBook=true`, valid `clobTokenIds`, non-empty `question`/`description`, valid `endDate`).
     - Groups multi-outcome NegRisk events (`negRisk=true` + shared `negRiskMarketID` / event ID with `>= 2` outcomes AND explicit `negRiskAugmented=false` / exhaustive confirmation metadata) into verified exhaustive `negrisk_partitions` ONLY when exhaustiveness is explicitly confirmed (never blindly assuming arbitrary markets form a partition!).
     - **Strict Blind-Before-Odds Discipline:** Discovers market metadata (`question`, `resolution_rules`, `end_date`, `category`) ONLY — strips/ignores Gamma `outcomePrices`/`bestBid`/`bestAsk` completely before passing metadata to the blind estimator seam (default deterministic uncalibrated prior / optional injected estimator; never peeking at odds!), persists `estimate_blind(...)` BEFORE fetching CLOB `/book` snapshots, and keeps `1B` blind log idempotent per `(market_id, model_version)`!
   - **Kalshi Public Discovery (`discover_kalshi_markets`):**
     - Polls strictly allow-listed `https://api.elections.kalshi.com/trade-api/v2/markets?status=open&limit=<N>` via `KalshiPaperCollector` (`validate_kalshi_url`, injectable transport, polite rate-limit sleep), selecting open markets resolving within `<= 30 days` with non-empty ticker and rules so `run_pm_cycle` fetches real Kalshi orderbooks in live `--loop` mode.
   - **Wired into `run_once` / `run_loop`:**
     - When `dry_run_fixtures=False` and no manual `pm_markets` / `kalshi_tickers` override is passed, `run_once` automatically discovers live Polymarket & Kalshi markets (with per-venue error isolation and bounded market count e.g. `--max-pm-markets 20`, `--max-kalshi-markets 15` so cycle time and API traffic stay bounded!), fetches live L2 books, scans verified NegRisk partitions, tracks passive maker `fill_integrity` across consecutive cycles (`None` on cycle 1, strictly-later `received_at > posted_ts` evaluation on cycle 2+), and keeps ALL `SPEC-W7-06b` repeat-cycle anti-inflation invariants intact!
     - Zero signing libraries, zero private keys, zero write endpoints (AST guard intact!).

#### Required Offline Tests & PASS Evidence (`SPEC-W7-06d`)
- Extend `tests/test_w7_06b_venues_runner.py` with offline mocked tests proving: Gamma discovery strips `outcomePrices`/`bestBid`/`bestAsk` before blind estimation (proving zero odds leak!), filters out `>30d` / closed / non-CLOB markets, groups only confirmed exhaustive NegRisk partitions (rejecting non-exhaustive multi-market lists), Kalshi discovery populates open tickers & fetches books via `validate_kalshi_url`, live-mode `run_once` (non-fixture, mocked transport) populates `polymarket_positions.db` + `venues_runner_state.json` + `graduation_inputs.json` cleanly with zero repeat-cycle duplication, and AST zero-real-money guard stays green.
- **PASS Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_w7_06b_venues_runner.py tests/test_w7_06_tournament_and_router.py -p no:cacheprovider -q`

---

### `SPEC-W7-06e` — Real 2-Yr Alpaca + SEC EDGAR PIT Historical Fetcher for Engine 3 Replay

**Covers:** `FBOT-04`, `FBOT-07`, `FBOT-13`.

#### Exact File Targets & Contracts
1. **Read-Only Alpaca + SEC EDGAR PIT Historical Fetcher (`NEW ops/fetch_alpaca_pit_history.py`):**
   - Produces the exact `--alpaca-data` JSON contract consumed by `ops/run_w7_replays.py::load_alpaca_dataset()` (`data_provenance="real_market_history"`, non-empty `source` block with venue/timestamps/SHA-256 checksum, `events`, `bars`, `sgov`, `universe`).
   - **SEC EDGAR PIT Event Collector (strictly read-only, rate-limited `>= 0.15s`/req with compliant `User-Agent`):**
     - Fetches `company_tickers.json` + per-CIK `https://data.sec.gov/submissions/CIK{cik10}.json` (reusing `src/intel/connectors/sec_edgar.py::parse_8k_events` & `parse_form4_xml` / `insider_purchase_clusters` where applicable, with strict `acceptanceDateTime` UTC parsing or conservative `+3d` fallback when missing — NEVER raw `filingDate` as same-day available!).
     - Extracts PIT-safe `S2` PEAD (`8-K Item 2.02` + realized overnight/earnings-day gap `>= +4%` + `RVOL >= 2.0x` computed strictly from daily OHLCV bars up to `decision_time`!), `S1` Form 4 open-market code `P` non-10b5-1 clusters (`>= 2` distinct officers/directors, `>= $100k`, zero distress `1.03/3.01/4.02`, `close > SMA_20`), and `S3` material `8-K` (`1.01/2.01/5.02`) events over a configurable 2-year window (`--days 730`).
     - Enforces hard-ban on `TLT, IEF, LQD, HYG` and inverse ETFs (`PSQ, SH, DOG, RWM, SETH, BITI, SARK, SQQQ, SPXU, ...`) and `$300M–$10B` / `price >= $5` / `ADV >= $2M` universe filtering cleanly (explicitly recording screened-out counts!).
   - **Alpaca Historical Daily Bars Collector (read-only `StockHistoricalDataClient` / Alpaca market-data REST using `APCA_API_KEY_ID` / `APCA_API_SECRET_KEY` from env only — NEVER hardcoded secrets, NEVER order submission!):**
     - Fetches 2-year split-adjusted daily OHLCV bars for every selected catalyst symbol + `SGOV` (for separate idle-cash carry), with polite rate-limit sleeps and bounded retry on HTTP 429.
     - Injectable `sec_transport` and `bars_fetcher` so 100% of unit tests run completely offline with ZERO network calls!
   - **Fail-Closed & Zero-Real-Money Discipline:**
     - AST guard proves zero `TradingClient`, zero `submit_order`, zero order/trade endpoints, zero hardcoded secrets.
     - Missing `APCA_API_KEY_ID`/`APCA_API_SECRET_KEY` in live mode exits non-zero cleanly (never fabricates bars or falls back to synthetic data!).

#### Required Offline Tests & PASS Evidence (`SPEC-W7-06e`)
- New `tests/test_w7_06e_alpaca_pit_history.py` testing: SEC EDGAR `8-K Item 2.02` PEAD + `1.01/2.01/5.02` extraction with true `acceptanceDateTime` PIT timestamps (rejecting lookahead / future timestamps), Form 4 cluster extraction, banned ETF (`TLT/IEF/LQD/HYG`/inverse) exclusion, real-market provenance + SHA-256 checksum emission, direct round-trip into `ops/run_w7_replays.py::load_alpaca_dataset()` + `run_alpaca_catalyst_replay()` (`data_provenance == "real_market_history"`, `real_market_verified is True`, `pit_violations_blocked == 0`), missing-credential fail-closed exit, AST zero-order/zero-secret guard, and zero network calls during `pytest`.
- **PASS Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_w7_06e_alpaca_pit_history.py tests/test_w7_06c_replays.py -p no:cacheprovider -q`

---

### `SPEC-W7-06f` — Liquidity-Ranked Polymarket/Kalshi Discovery & Catalyst-Type Replay Filter

**Covers:** `FBOT-11`, `FBOT-13`, `FBOT-14`, `RD-09`.

#### Exact File Targets & Contracts
1. **Polymarket 24h-Volume-Sorted Discovery (`ops/venues_paper_runner.py`):**
   - Update `discover_polymarket_markets()` Gamma query to fetch a wider active page (`limit=max(100, limit * 5)` capped at `200`) ordered by 24h volume descending (`order=volume24hr&ascending=false`, still strictly validated via `validate_polymarket_url`!) so the top `max_pm_markets` (default `20`) active CLOB markets resolving within `<= 30 days` are selected instead of 1 unsorted market.
   - Preserve strict blind-before-odds sanitization (`_sanitize_blind_market_payload` still strips `outcomePrices`, `bestBid`, `bestAsk`, `volume24hr` etc. before `blind_estimator` ever sees `MarketMeta`!).
2. **Kalshi Liquid-Market Discovery (`ops/venues_paper_runner.py`):**
   - Update `discover_kalshi_markets()` to fetch a wider open page (`limit=max(100, limit * 5)` capped at `200`) with `status=open&mve_filter=exclude&min_close_ts=...&max_close_ts=...` (strictly validated via `validate_kalshi_url`), parse both Kalshi v3.39.0 fixed-point string activity fields (`volume_24h_fp`, `open_interest_fp`, `volume_fp`, `liquidity_dollars`) and legacy numeric fields (`volume_24h`, `open_interest`, `volume`, `liquidity`), filter out zero-liquidity / dead markets when `require_liquidity=True` (default in live mode; `require_liquidity=False` opt-out for legacy fixtures), and sort descending by `(volume_24h, open_interest, volume, liquidity)` before capping at `max_kalshi_markets`.
3. **Catalyst-Type Replay Filter (`ops/fetch_alpaca_pit_history.py`):**
   - Add `--catalyst-types` CLI flag (comma-separated subset of `pead,form4_cluster,material_8k`, default all three) and `catalyst_types` parameter on `extract_pit_catalyst_events()` / `build_alpaca_pit_dataset()` so operators can run pure-math directional replays (`--catalyst-types pead,form4_cluster --include-form4`) cleanly excluding blind unread `S3` `material_8k` filings. Record `catalyst_types` in `source` metadata and fail closed on unknown catalyst type names!

#### Required Offline Tests & PASS Evidence (`SPEC-W7-06f`)
- Extend `tests/test_w7_06b_venues_runner.py` and `tests/test_w7_06e_alpaca_pit_history.py` verifying: Gamma URL carries `order=volume24hr&ascending=false` & wider fetch limit while still stripping all price/volume fields before blind estimation; Kalshi discovery filters out zero-volume/zero-OI dead markets and ranks by 24h volume descending; `build_alpaca_pit_dataset(catalyst_types=("pead", "form4_cluster"))` excludes `material_8k` cleanly and rejects invalid catalyst type names.
- **PASS Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_w7_06b_venues_runner.py tests/test_w7_06e_alpaca_pit_history.py -p no:cacheprovider -q`

---

### `SPEC-W7-06g` — Interactive Read-Only Wave 7 V16 Multi-Venue Command Center Dashboard

**Covers:** `FBOT-02`, `FBOT-07`, `FBOT-10`, `FBOT-14`.

#### Exact File Targets & Contracts
1. **Pure Read-Only Data Layer (`NEW src/dashboard_v16_data.py`):**
   - Strictly **read-only** (`sqlite3.connect("file:...?mode=ro", uri=True)`, zero file creation, zero DB writes, zero broker/HTTP network calls, zero secret reads — enforced by AST guard!).
   - Loads & normalizes all Wave 7 live-paper artifacts from a configurable `base_dir` (default `/opt/financebot` when `models/graduation_inputs.json` exists there, else `.` or `FINANCEBOT_DASHBOARD_DIR`):
     - `models/graduation_inputs.json` → live `ops/graduation_gate.py::evaluate_graduation_gate()` verdicts + per-engine threshold progress ratios (`1A`, `1B`, `2A`, `2B`, `3`).
     - `ops/offensive_tournament.py::build_scorecard()` ledger health (`ok`/`missing`/`corrupt`), `c_intel_usd`, `scorecard_sha256`.
     - `models/hl_paper.db` → `hl_sleeve_state`, `hl_positions`, `hl_equity_curve`, `hl_sleeve_telemetry`.
     - `models/polymarket_positions.db`, `models/scoring.db`, `models/polymarket_blind_log.jsonl`, `models/venues_runner_state.json` → open PM positions, blind log tail, maker `fill_integrity`, arb telemetry, error counts.
     - `models/risk_state.json`, `models/portfolio_state.json`, `models/equity_curve.jsonl` → Alpaca risk state, high-watermark equity, rolling equity curve, positions summary.
     - Optional replay JSON artifacts (e.g. `artifacts/research/W7-replays*.json` or `--replays-dir`) → Engine `2B` & Engine `3` real historical replay metrics with explicit `data_provenance` / `real_market_verified` badge.
     - Dual-latch safety status via `src/venues/live/__init__.py::verify_live_arm()` showing every engine's arm status (`DISARMED` in Wave 7).
     - Optional read-only `systemctl is-active` snapshot (bounded 2s timeout, fails gracefully to `"unknown"` when systemd unavailable / in offline tests).
2. **Interactive Streamlit + Plotly UI (`NEW dashboard_v16.py`):**
   - Lazy UI imports inside `render()` (importable cleanly without starting Streamlit; leaves legacy `dashboard.py` & `tests/test_dashboard.py` 100% untouched!).
   - Sleek dark-theme Command Center styling (custom CSS cards, metric badges, status pills, responsive layout, manual refresh + optional auto-refresh) with 5 interactive tabs:
     1. **V16 Graduation Dyno (`1A / 1B / 2A / 2B / 3`)** — Plotly progress gauges & threshold tables + receipt hash.
     2. **Interactive Capital Router Simulator** — live sliders (`equity_usd`, `regime_throttle`, `alpaca_graduated`, per-sleeve `g_hat_28d` & drawdowns) wired to `src/capital_router.py::allocate_capital()` with Plotly Sunburst/Bar allocation charts & hard-cap indicators.
     3. **Live Venues Telemetry (Hyperliquid + Polymarket + Kalshi)** — HL equity curve & positions, PM open positions & blind-before-odds diary, Kalshi/PM discovery & error metrics.
     4. **Alpaca Dual-Horizon & Real Historical Replays** — Alpaca equity curve, risk state, and Engine `2B` / `3` replay comparison cards with explicit provenance labels.
     5. **Safety, Ledgers & Dual-Latch Audit** — `verify_live_arm()` disarmed badges, ledger health table, systemd service status pills.
3. **Hardened Systemd Unit (`NEW deploy/financebot-dashboard.service`):**
   - Runs read-only Streamlit headless on loopback port `8501` (`--server.address 127.0.0.1 --server.port 8501 --server.headless true`, fronted by Cloudflare Tunnel + Access at `https://finance.lickjai.date`), `User=financebot`, `Group=financebot`, `WorkingDirectory=/opt/financebot`, `Environment=FINANCEBOT_DASHBOARD_DIR=/opt/financebot`, `NoNewPrivileges=true`, `ProtectSystem=strict`, `ProtectHome=read-only`, `PrivateTmp=true`, `MemoryMax=512M` (read-only filesystem hardening — cannot mutate `/opt/financebot/models/`!). Verified clean with `systemd-analyze verify`.

#### Required Offline Tests & PASS Evidence (`SPEC-W7-06g`)
- New `tests/test_w7_06g_dashboard_v16.py` testing: `load_v16_dashboard_snapshot(tmp_path)` against empty dir, populated SQLite DBs (`hl_paper.db`, `polymarket_positions.db`, `scoring.db`) + JSON files proving strictly read-only reads (zero DB mutation, zero DB creation on missing files), corrupt SQLite handling (never crashes, reports `corrupt`), interactive router simulation wrapper calling `allocate_capital`, graduation progress calculation, AST guard proving zero write/order/network/secret paths in `src/dashboard_v16_data.py` & `dashboard_v16.py`, and `deploy/financebot-dashboard.service` directive checks (`ProtectSystem=strict`, `NoNewPrivileges=true`, `MemoryMax=512M`, `ExecStart`).
- **PASS Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_w7_06g_dashboard_v16.py tests/test_dashboard.py tests/test_account_dashboard.py -p no:cacheprovider -q`

---

### `SPEC-W7-06h` — Live Dual-Engine Intraday Market-Data Refresh & Watchdog Heartbeat Telemetry

**Covers:** `FBOT-01`, `FBOT-02`, `FBOT-07`, `FBOT-10`.

#### Exact File Targets & Contracts
1. **Batched Read-Only Live Market Snapshot Fetcher (`src/broker.py`):**
   - Add `Broker.get_market_snapshots(self, symbols: Sequence[str]) -> dict[str, dict]` using `StockHistoricalDataClient.get_stock_snapshot(StockSnapshotRequest(...))` for equities and `CryptoHistoricalDataClient.get_crypto_snapshot(CryptoSnapshotRequest(...))` for crypto (`"/"` in symbol), with `self._throttle()` between calls.
   - **Strict Fail-Closed Validation (zero fabricated prices or timestamps):**
     - `latest_quote`: accepted ONLY when `bid > 0`, `ask > 0`, `ask >= bid` (uncrossed), finite, and carrying a parseable timezone-aware timestamp. Never fabricates `bid`/`ask` from a trade price; never fabricates a timestamp from wall-clock `now`.
     - `minute_bar` (`open`/`high`/`low`/`close`/`volume`/`timestamp`) and `latest_trade` (`price`/`timestamp`): accepted ONLY when positive, finite, and carrying a parseable timezone-aware timestamp.
     - API/transport failures record `self._note(False, health=False)`, log cleanly, and return `{}` (never raise out of the loop, never substitute stale/synthetic defaults).
2. **Opt-In Per-Pass Live Market-Data Refresh & Honest Watchdog Telemetry (`src/tactical_executor.py`, `run_bot.py`):**
   - Extend `TacticalExecutor.__init__` with opt-in `live_market_data_refresh: bool = False` (default `False` so every existing offline/replay/ablation test stays byte-identical) and `live_snapshot_path: str | None = None`, `store_persist_interval_seconds: float = 900.0`.
   - Wire `live_market_data_refresh=True` in `run_bot.py::run_dual()`.
   - Inside `TacticalExecutor.run_once(now=now)` **before** `build_risk_metrics(...)`:
     - When `live_market_data_refresh` is `True`, refresh the union of active allocation symbols, held broker positions, `CORE_UNIVERSE`, `HEDGE_UNIVERSE`, and `SGOV` (when `SWEEP_ENABLED`) via `broker.get_market_snapshots(symbols)` (falling back to `broker.get_quote(sym)` only if a custom broker lacks `get_market_snapshots`).
     - Reject any record whose timestamp exceeds `now + 60s` (anti-lookahead / future-clock guard).
     - Upsert validated intraday `PointInTimeRecord`s (`source="alpaca"`, `revision_id=f"{sym}:{ts.isoformat()}"` containing `"T"` so `_is_intraday_bar_record` keeps daily interday series uncontaminated!) for `bid`, `ask`, `close` (from verified `minute_bar` or newer `latest_trade`, never fabricated), and optional `high`/`low`/`volume` into `self.feature_store.upsert_records(...)`.
     - Atomically persist a lightweight live quote summary to `models/live_market_snapshot.json` via `src.data.persist_live_market_snapshot(...)` (carrying `updated_at`, `symbols`, `fresh_count`, `stalest_fresh_age_seconds`) ONLY when at least one valid quote/price was retrieved.
     - Persist the updated feature store via `self.feature_store.save_to_disk()` at most once per `store_persist_interval_seconds` (default 15 min) when new records were accepted, keeping `records.jsonl` fresh across restarts without disk churn.
     - Emit a `[loop] <SYM>: price=<p> source=<src> age_seconds=<age>` journal line ONLY when a genuinely fresh live price (`age_seconds <= MAX_DATA_STALENESS_SECONDS`) was retrieved on that pass (proving live market data to `ops/watchdog.py` without ever faking freshness on a dead feed).
   - At the end of `TacticalExecutor.run_once(now=now)`, emit ONE structured `[telemetry]` pass-summary line:
     - When `metrics.broker_available` is `True`: `[telemetry] engine=dual equity=<val> positions=<n> submitted=<k> risk_state=<state> api_error_rate=<rate> data_staleness_seconds=<age> market_open=<bool>` (satisfies `ops/watchdog.py` `TELEMETRY_MARKER` and `BROKER_TRUTH_TOKENS` honestly).
     - When `metrics.broker_available` is `False` (broker unreachable/degraded): emit `[telemetry] engine=dual broker_degraded=true risk_state=<state> data_staleness_seconds=<age>` **omitting** all `BROKER_TRUTH_TOKENS` (`equity=`, `positions=`, `submitted=`, `api_error_rate=`, `broker_truth`) so the watchdog still fails closed with `stale_broker_truth` on a real broker outage.

#### Required Offline Tests & PASS Evidence (`SPEC-W7-06h`)
- New `tests/test_w7_06h_live_refresh_and_telemetry.py` testing:
  - `Broker.get_market_snapshots` (mocked `alpaca-py` clients, zero network calls): accepts valid stock + crypto snapshots, rejects crossed quotes (`ask < bid`), non-positive/NaN prices, missing/naive timestamps, and fails closed to `{}` on API exception.
  - `TacticalExecutor` with `live_market_data_refresh=True`: ingests fresh live quotes + intraday bars before `build_risk_metrics()`, brings `_data_staleness_seconds` under `MAX_DATA_STALENESS_SECONDS`, populates real `bid`/`ask` (`quote_source="quote"`, never `"missing_quote"`), keeps `resolution="daily"` interday series uncontaminated, persists `live_market_snapshot.json`, throttles `save_to_disk()`, rejects future timestamps (`> now + 60s`), emits `[loop] ... price=` ONLY on genuinely fresh live prices (never on stale/empty fetches), and emits `[telemetry]` WITH broker-truth tokens when `broker_available=True` and WITHOUT them when `broker_available=False`.
  - Default `live_market_data_refresh=False` leaves existing offline/replay behavior untouched (zero calls to `get_market_snapshots`).
  - Watchdog integration check (`ops/watchdog.py::read_journal_telemetry` + `evaluate_health`) proving the new dual-engine `[telemetry]` and `[loop]` lines turn healthy (`exit_code=0`) when fresh and still fail closed (`exit_code=2`) when broker is degraded or silent.
- **PASS Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_w7_06h_live_refresh_and_telemetry.py tests/test_watchdog.py tests/test_tactical_contract.py -p no:cacheprovider -q`

---

### `SPEC-W7-06i` — Weekly Curator Resilience, Venue Cycle Error Tracking & Honest V16 Dashboard Health Surfacing

**Covers:** `FBOT-02`, `FBOT-05`, `FBOT-07`, `FBOT-10`, `FBOT-14`.

#### Exact File Targets & Contracts
1. **Weekly Curator Fallback & Policy Feed Resilience (`src/llm/models.py`, `src/llm/client.py`, `src/llm/service.py`, `src/news.py`):**
   - Extend `ProviderError.__init__` in `src/llm/models.py` with optional `fallback_eligible: bool | None = None` (default `bool(retryable)` for 100% backwards compatibility).
   - In `src/llm/client.py`, when HTTP 200 returns empty/whitespace `message.content`, raise `ProviderError(..., status_code=status, retryable=False, fallback_eligible=True)` — preventing wasted retries on the same model while allowing `LLMService.call()` (`src/llm/service.py`) to advance to the next configured fallback model (e.g., `google/gemini-4-carbon` → `meta/muse-ember`). Non-retryable client/auth errors (`400`/`401`/`403`, `fallback_eligible=False`) MUST still stop the fallback chain immediately.
   - Update `POLICY_FEEDS` in `src/news.py` to replace the permanently 404 Treasury/legacy-BLS URLs with live working federal RSS feeds: Federal Reserve (`https://www.federalreserve.gov/feeds/press_all.xml`), BLS Latest (`https://www.bls.gov/feed/bls_latest.rss`), and SEC Press Releases (`https://www.sec.gov/news/pressreleases.rss`).
2. **Per-Cycle vs Cumulative Venue Error Telemetry (`ops/venues_paper_runner.py`):**
   - Track `last_cycle_venue_errors: {"hyperliquid": 0, "polymarket": 0, "kalshi": 0}` and `last_venue_error_at: {"hyperliquid": None, "polymarket": None, "kalshi": None}` in `venues_runner_state.json` alongside cumulative `venue_errors` (backwards-compatible with existing state files), resetting `last_cycle_venue_errors` to zeros at the start of each `run_once()` cycle so current-cycle errors are distinguishable from historical lifetime counts, and emit `cycle_errors=<n>` in the `[telemetry] venues_runner ...` line.
3. **Honest Read-Only Operational Health Surfacing in V16 Dashboard (`src/dashboard_v16_data.py`, `dashboard_v16.py`):**
   - Strictly read-only (AST guard preserved: zero writes, zero network calls, zero order paths).
   - Expand `DEFAULT_SYSTEMD_UNITS` and `get_systemd_statuses` to inspect actual oneshot outcomes (`Result` / `ExecMainStatus` via read-only `systemctl show`) for `financebot-watchdog.service`, `financebot-curate.service`, and `financebot-sentiment.service` (returning `"ok"` when `inactive` + `Result=success`, `"failed"` when `failed` or non-zero exit — never masking a failing watchdog behind a green timer!).
   - Read live market-data freshness in `load_v16_dashboard_snapshot` from `models/live_market_snapshot.json` (falling back to `data/feature_store/records.jsonl` mtime when absent), exposing `market_data_age_seconds`, `market_data_source`, and `market_data_fresh` (against `900s`, fail-closed `False` when stale or unknown).
   - Surface `last_cycle_venue_errors` & `last_venue_error_at` alongside cumulative `venue_errors` on the Venues tab.
   - Display a clear plain-English Operational Health Alert Banner at the top of `dashboard_v16.py` whenever any critical operational alert exists (`financebot-watchdog.service == "failed"`, `financebot-curate.service == "failed"`, `risk_state in ("FREEZE_NEW_ENTRIES", "KILL_PROCESS")`, or stale/missing market data).

#### Required Offline Tests & PASS Evidence (`SPEC-W7-06i`)
- New `tests/test_w7_06i_curator_and_dashboard_health.py` (plus existing LLM, curator, venues runner, and V16 dashboard tests) testing:
  - `OpenRouterClient` HTTP 200 empty content raises `ProviderError(retryable=False, fallback_eligible=True)`; `LLMService.call()` does NOT retry the failing model and DOES fall back to the next candidate (`meta/muse-ember`), while HTTP 400 (`fallback_eligible=False`) still halts the fallback chain immediately.
  - `src.news.POLICY_FEEDS` contains the updated Fed/BLS-latest/SEC URLs and offline `fetch_policy_news` parses them cleanly and degrades on errors.
  - `ops/venues_paper_runner.py` tracks `last_cycle_venue_errors` (resets per cycle) and `last_venue_error_at` while preserving cumulative `venue_errors`.
  - `src/dashboard_v16_data.py` accurately classifies oneshot systemd units (`inactive`+`success` → `"ok"`, `failed` → `"failed"`), computes `market_data_age_seconds` / `market_data_fresh` from `live_market_snapshot.json` and `records.jsonl` fallback (failing closed on missing/stale/corrupt files), exposes `last_cycle_venue_errors`, and passes the strict read-only AST guard.
- **PASS Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_w7_06i_curator_and_dashboard_health.py tests/llm/test_router_and_clients.py tests/llm/test_budget_and_service.py tests/test_universe_curator.py tests/test_w7_06b_venues_runner.py tests/test_w7_06g_dashboard_v16.py -p no:cacheprovider -q`

---

### `SPEC-W7-06j` — V16 Dashboard & Tournament Scorecard Full Data-Accuracy Audit Fixes

**Covers:** `FBOT-02`, `FBOT-05`, `FBOT-07`, `FBOT-10`, `FBOT-14`.

#### Exact File Targets & Contracts
1. **Accurate Read-Only Ledger Discovery & Daily AI Budget Extraction (`ops/offensive_tournament.py`):**
   - Update `discover_ledgers()` to resolve:
     - `llm_budget`: prefer `llm_budget_ledger.db` when present, else fall back to legacy `llm_budget.db`.
     - `system1_budget`: prefer `system1_budget_ledger.db` when present, else fall back to legacy `system1_budget.db`.
     - `account_ledger_paper`: when `account_ledger.paper.db` is missing or empty (0 rows in `activities` and `transactions`) and one or more scoped `account_ledger.paper-*.db` files exist, select the populated scoped file deterministically (falling back to `account_ledger.paper.db` when none match).
   - Update `collect_ledger()` so `budget_days` parsing also records deterministic `latest_budget_day`, `latest_day_spent_usd`, and `daily_limit_usd` (from the latest row) in `extra` without wall-clock calls (keeping `scorecard_sha256` 100% deterministic), while preserving cumulative `c_intel_usd`; `load_v16_dashboard_snapshot()` computes `c_intel_today_usd` by matching `latest_budget_day` against today's UTC date.
2. **Data-Layer Accuracy Fixes (`src/dashboard_v16_data.py`):**
   - Strictly read-only (AST guard preserved: zero writes, zero network calls, zero order/secret paths).
   - Expose `c_intel_today_usd`, `c_intel_daily_cap_usd` (from ledger `daily_limit_usd`, fallback `0.50`), and `pm_market_questions: Mapping[str, str]` (full read-only scan of `polymarket_blind_log.jsonl` so every open PM position maps to its real question even when total open positions exceed the 50-row diary tail).
   - In `_summarize_portfolio()`, filter out closed/sub-dust FIFO positions (`abs(total_qty) <= 1e-4`) and sort open positions by symbol so Tab 4 never displays closed `0.00` rows.
   - In `_load_market_data_freshness()`: compute true elapsed quote age `effective_age = snap_age + freshest` (fixing `max()` under-reporting); when `market_open is False`, treat live polling as fresh while `snap_age <= MARKET_DATA_FRESH_MAX_SECONDS` (preventing overnight/weekend false alarms while still alerting immediately if the bot stops updating the snapshot).
3. **UI Precision & Transparency Fixes (`dashboard_v16.py`):**
   - Add `_format_usd_precise()` (4 decimals for `0 < abs(x) < 1.0`, 2 decimals otherwise) and `_format_qty()` (4 decimals for fractional stock shares) so sub-cent AI spend (`$0.0077`) and Hyperliquid funding accruals (`$0.0108`) never round to `$0.00`.
   - Use `snapshot.c_intel_today_usd` vs `snapshot.c_intel_daily_cap_usd` (showing lifetime spend in tooltip/subtext) instead of hardcoded `$0.15`.
   - Use `snapshot.pm_market_questions` (merged with tail fallback) so 100% of open Polymarket positions show their human-readable question.
   - Add `FUNDING` and `FEES` columns to the Hyperliquid positions table on Tab 3.
   - Show 24h equity change vs `equity_anchor` in the top `ALPACA PAPER EQUITY` KPI card; update Tab 5 `05C // DAEMONS` copy to accurately reflect oneshot `systemctl show` checks; show a plain-English note on Tab 1 when replay artifacts exist on Tab 4 while `graduation_inputs.json` has `replays_json: null`.

#### Required Offline Tests & PASS Evidence (`SPEC-W7-06j`)
- New `tests/test_w7_06j_dashboard_audit_fixes.py` testing:
  - `discover_ledgers()` resolves `llm_budget_ledger.db`, `system1_budget_ledger.db`, and populated scoped `account_ledger.paper-*.db` over empty `account_ledger.paper.db` while keeping legacy `llm_budget.db` / `account_ledger.paper.db` fallback working.
  - `collect_ledger()` extracts `c_intel_today_usd` and `daily_limit_usd` accurately (and `0.0` today when only yesterday's row exists).
  - `_summarize_portfolio()` excludes `0.0` and `<= 1e-4` dust lots while preserving real open holdings.
  - `load_v16_dashboard_snapshot()` resolves PM questions from entries older than the 50-line `blind_log_tail` cap (`pm_market_questions`).
  - `_load_market_data_freshness()` sums `snap_age + freshest` (rejecting `800s + 800s = 1600s > 900s` as stale) and avoids false alarms when `market_open=False` and `snap_age <= 900s` (while still alerting when `snap_age > 900s`).
  - `_format_usd_precise()` formats `$0.0077` without rounding to `$0.01`/`$0.00`, and strict read-only AST guard stays green.
- **PASS Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_w7_06j_dashboard_audit_fixes.py tests/test_w7_06g_dashboard_v16.py tests/test_w7_06i_curator_and_dashboard_health.py tests/test_w7_06_tournament_and_router.py -p no:cacheprovider -q`

---

### `SPEC-W7-06k` — Leakage-Proof Post-Cutoff Polymarket Forecaster Backtest (DeepSeek V4.1 Flash vs. Muse Ember)

**Covers:** `FBOT-05`, `FBOT-07`, `FBOT-11`, `FBOT-14`, `RD-07`.

#### Exact File Targets & Contracts
1. **Read-Only Post-Cutoff Polymarket Historical PIT Fetcher (`NEW ops/fetch_polymarket_pit_history.py`):**
   - Pins verified hard release-date leakage floors (never trusting self-reported model cutoffs):
     - `deepseek/deepseek-v4.1-flash-1017`: `2026-10-18T00:00:00+00:00` (OpenRouter release `2026-10-17T08:27:04Z`).
     - `meta/muse-ember`: `2026-11-10T00:00:00+00:00` (OpenRouter release `2026-11-09T18:07:28Z`).
   - Queries Polymarket Gamma API (`closed=true`, paginated, all URLs validated via `src/venues/polymarket_paper.py::validate_polymarket_url`) for clean binary YES/NO resolved markets with `created_at >= cutoff_floor`, `resolved_at > created_at`, and `volume_usd >= min_volume`.
   - Fetches real hourly historical YES price series via `https://clob.polymarket.com/prices-history?market=<yes_token_id>&interval=max&fidelity=60` (validated via `validate_polymarket_url`, rate-limited), screening out markets with `< min_history_points` (default `6`) or already-decided prices outside `[min_price, max_price]` (default `[0.05, 0.95]`) at the selected pre-resolution `decision_time` (`created_at <= decision_time < resolved_at`).
   - Optional strictly PIT-dated historical headlines (`--include-gdelt`) via `src/intel/connectors/gdelt.py::fetch_events` with `end = decision_time`, strictly rejecting any article with `published_at > decision_time` (zero future leak).
   - Classifies each market into deterministic topic buckets (`macro_politics_tech`, `crypto`, `sports_esports`, `other`) and writes canonical JSON carrying `data_provenance="real_market_history"`, `real_market_verified=True`, `cutoff_floor_utc`, screened-out counts, and `dataset_sha256`.
   - Injectable `gamma_transport`, `clob_transport`, and `gdelt_fetcher` so 100% of unit tests run offline with zero network calls.
2. **Leakage-Proof Blind Post-Cutoff Replay & Paired Evaluator (`NEW ops/run_pm_post_cutoff_backtest.py`):**
   - Strictly read-only / paper-simulation evaluator (zero signing libraries, zero private keys, zero live order/write endpoints, zero mutation of live `/opt/financebot/models/`; enforced by AST guard).
   - **Fail-Closed Anti-Leakage Gate:** refuses to score any market for a model where `created_at < MODEL_HARD_CUTOFF_UTC[model_id]`, `decision_time < MODEL_HARD_CUTOFF_UTC[model_id]`, or `decision_time >= resolved_at`.
   - **Strict Blind-Before-Odds Sanitization (`odds_seen=False`):** strips all forbidden fields (`outcome`, `outcomePrices`, `market_prob_at_decision`, `price_history`, `resolved_at`, `volume_usd`) before building prompts. Supports both `blind_prior` (question + rules + `decision_time` only) and `pit_news` (same + strictly `published_at <= decision_time` headlines). Forces `temperature=0.0`, strict JSON schema `{"probability": float, "lower_bound": float, "rationale": str}`, and zero online/web-search plugins.
   - **Isolated Spend Ceiling:** uses a throwaway temp SQLite `BacktestBudgetLedger` (delegating exact `Decimal` cost math to `src/llm/ledger.py::compute_actual_cost_usd` / `estimate_max_cost_usd` without relaxing live `BudgetLedger`'s `$0.50/day` ceiling; max safety ceiling `$5.00`) reservation-capped at `--max-spend-usd` (default `1.00`, with any unexpected provider overrun bounded to one call), halting cleanly upon cap exhaustion without touching live `models/llm_budget_ledger.db`.
   - **Conservative Cost & Scoring Parity:** evaluates each model alongside `naive_50pct` and `market_crowd` baselines using `src/venues/pm_velocity_engine.py::fractional_kelly` (`lam=0.25`, `$20` cap/market), explicit conservative adverse spread/slippage haircut (`--spread-haircut-bps`, default `200 bps` / 2¢), `compute_venue_taker_fee_usd()`, exact per-call `intel_cost`, `src/venues/scoring.py::score_contract()`, and `aggregate_scores(bootstrap=2000, seed=42)`. Computes paired day-blocked bootstrap 95% CI comparing `deepseek/deepseek-v4.1-flash-1017` vs. `meta/muse-ember`, 10-bin calibration ECE, per-topic breakdowns, `reproducibility_sha256`, and explicit `what_remains_unproven` (`book_depth_reconstructed=False`, not a bypass for live `graduation_gate.py`).

#### Required Offline Tests & PASS Evidence (`SPEC-W7-06k`)
- New `tests/test_w7_06k_pm_post_cutoff_backtest.py` testing: hard release-date anti-leakage rejection (`created_at < cutoff` / `decision_time >= resolved_at`), blind-before-odds prompt sanitization (proving zero market odds or outcome ever reach the prompt), GDELT PIT `published_at <= decision_time` filtering, pre-resolution `decision_time` selection & already-decided price screening, conservative `+200 bps` spread haircut + taker fee + exact `intel_cost` scoring via `score_contract`/`aggregate_scores`, paired DeepSeek-vs-Muse bootstrap CI + topic breakdown + ECE, `--max-spend-usd` budget cap enforcement & zero mutation of live ledger, and AST zero-real-money/zero-write guard across both `ops/` files.
- **PASS Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_w7_06k_pm_post_cutoff_backtest.py tests/venues/test_polymarket_paper_and_safety.py tests/venues/test_w7_02_pm_velocity.py tests/test_w7_06c_replays.py -p no:cacheprovider -q`

---

### `SPEC-W7-06l` — Live Real-Time News & Intel Activation (Real-Time GDELT, GPR, Alpaca News, Required News Contract & Mandatory Live-Data Tests)

**Covers:** `FBOT-02`, `FBOT-04`, `FBOT-05`, `FBOT-11`, `FBOT-13`, `FBOT-14`.

#### Exact File Targets & Contracts
1. **Policy & Docs Update (`AGENTS.md`, `Vision.md` + vault mirror, `docs/agent-guides/03-engineering-standards.md`, `requirements.txt`):**
   - Preserve order-safety rule (tests never submit live or paper orders), and add mandatory live read-only data verification rule: every news, filings, macro, or market-data pipeline must pass `tests/test_live_news_pipeline.py` against real live endpoints; any live fetch/filter/digest failure flags as `FAIL`.
   - Pin `xlrd>=2.0.1` in `requirements.txt` and install in both dev and live `.venv` so `src/intel/connectors/gpr.py` parses live binary `.xls` payloads.
2. **Real-Time GDELT Fix (`src/intel/connectors/gdelt.py`):**
   - Retain `GDELT_DOC_API_URL` (`DOC 2.0`), add polite HTTP 429 retry/backoff, and add automatic fallback to GDELT's official real-time `Context 2.0` API (`https://api.gdeltproject.org/api/v2/context/context` — NOT the 15-minute bulk CSV) when DOC 2.0 returns HTTP 429 on live calls (preserving injected `http_get` behavior for existing offline unit tests).
   - Reject banned Tier-3 clickbait domains while accepting legitimate English news domains returned live by GDELT Context 2.0 (`raw["gdelt_endpoint"] = "context_v2"`).
3. **Real-Time Alpaca News Connector (`NEW src/intel/connectors/alpaca_news.py`):**
   - Fetch real-time Wall Street & crypto breaking headlines from `https://data.alpaca.markets/v1beta1/news` using existing `APCA_API_KEY_ID` / `APCA_API_SECRET_KEY` (read-only GET, zero order endpoints), emitting structured `AlpacaNewsItem` records serialized cleanly to `live_headlines.jsonl` and native `NewsEvent`s in `news.jsonl`, while keeping Wave 3's `VALID_INTEL_SOURCES` and `SOURCE_TIERS` (`RD-01`/`RD-08` parity) untouched.
4. **News Required (Not Silently Optional) in Live Startup Contract (`src/startup_contract.py`, `run_bot.py`):**
   - Add `require_live_news: bool = False` (default `False` for offline historical tests; passed explicitly as `require_live_news=True` in `run_bot.py::run_dual()`), plus `news_jsonl_path`, `live_news_status_path`, and `max_news_age_hours=24.0`, to `verify_live_startup_contract(...)` so live startup fails closed (`StartupContractError`) when `news.jsonl` is missing, 0 bytes, or stale, or when `live_news_status.json` reports `healthy=False`.
5. **24/7 Live News & Intel Collector (`NEW ops/intel_collector.py`, `NEW deploy/financebot-intel.service`, `NEW deploy/financebot-intel.timer`):**
   - Collects live data from real-time GDELT, Alpaca News, SEC EDGAR 8-K, Caldara-Iacoviello GPR (`.xls`), FRED macro (`DGS10`, `DGS2`, `CPIAUCSL`, `FEDFUNDS`, `BAMLH0A0HYM2`), and Fed/BLS/SEC Policy RSS.
   - Persists deduplicated rich live headlines atomically to `data/feature_store/live_headlines.jsonl`, upserts native `PointInTimeFeatureStore` `NewsEvent` rows into `data/feature_store/news.jsonl`, appends passing `IntelEvent`s to `models/intel_store.db`, materializes real `news_intensity`, `intel:gdelt_shock_intensity` / `intel:gpr_shock_z`, and FRED records into `data/feature_store/records.jsonl`, and atomically writes `models/live_news_status.json` with per-source counts, latest timestamps, and errors. Exits non-zero if required live feeds fail.
6. **Wire Real Live News Into All 3 AI Consumers (`generate_sentiment.py`, `curate_universe.py`, `ops/venues_paper_runner.py`):**
   - `generate_sentiment.py`: loads real recent per-symbol + macro/GDELT headlines from `live_headlines.jsonl` (falling back to `news.jsonl` or live Alpaca News + GDELT fetch when running standalone) and injects them into the AI mood prompt; fails loudly (`require_news=True` default on live runs) if zero live headlines exist instead of burning tokens on price math alone.
   - `curate_universe.py`: populates `corpus["symbols"]` and `corpus["macro"]` from live `live_headlines.jsonl` / Alpaca News / GDELT alongside Fed/BLS/SEC policy feeds, converts them into `effective_digests` for `build_curator_prompt`, and fails closed when `effective_digests` is empty on live runs (`require_news=True`).
   - `ops/venues_paper_runner.py`: loads recent live headlines from `live_headlines.jsonl` and provides `build_live_pm_blind_estimator` (enabled via `FINANCEBOT_PM_LLM_ENABLED=true`, using `OpenRouterClient` with `meta/muse-ember` + `BudgetLedger` + per-market cache, zero market odds ever passed to the prompt).
7. **Live-Internet Verification Suite (`NEW tests/test_live_news_pipeline.py`) + Offline Regressions (`NEW tests/test_w7_06l_live_news_wiring.py`):**
   - `tests/test_live_news_pipeline.py` hits REAL live endpoints (real-time GDELT, Alpaca News, SEC 8-K, GPR `.xls`, FRED, Policy RSS, 4-Gate Filter, live `IntelDigestor` on real articles with throwaway `$0.05`-capped ledger, `generate_sentiment` prompt with real headlines, `curate_universe` corpus with real headlines, and `ops/intel_collector.py` end-to-end) and FAILS loudly if any live source fails to fetch, filter, or digest.
   - **Offline PASS Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_w7_06l_live_news_wiring.py tests/intel/test_gdelt.py tests/intel/test_filter.py tests/intel/test_gpr.py tests/test_startup_contract.py tests/test_universe_curator.py tests/test_w7_06b_venues_runner.py -p no:cacheprovider -q`
   - **Mandatory Live-Internet PASS Command:** `set -a && source /etc/financebot.env && set +a && PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_live_news_pipeline.py -p no:cacheprovider -v`

---

### `SPEC-W7-06m` — V16 Dashboard & Documentation: Live News Query Pipeline Health Indicator

**Covers:** `FBOT-02`, `FBOT-05`, `FBOT-11`.

#### Exact File Targets & Contracts
1. **Read-Only Data Layer & Operational Alerts (`src/dashboard_v16_data.py`):**
   - Add `financebot-intel.timer` (continuous timer checked via `is-active`) and `financebot-intel.service` (oneshot service added to `ONESHOT_SYSTEMD_UNITS`, checked via `systemctl show`) to `DEFAULT_SYSTEMD_UNITS`.
   - Define `NEWS_PIPELINE_FRESH_MAX_SECONDS: float = 1800.0` (30 minutes = 3× the 10-minute `financebot-intel.timer` cadence).
   - Add strictly read-only `_load_news_pipeline_health(base, models_dir, *, now)`:
     - Reads `models/live_news_status.json` (fail-closed: `"missing"` / `"corrupt"` / `"ok"`).
     - Verifies freshness (`age_seconds <= NEWS_PIPELINE_FRESH_MAX_SECONDS`), non-empty `data/feature_store/news.jsonl` (`news_jsonl_bytes > 0`) and `data/feature_store/live_headlines.jsonl` (`live_headlines_bytes`), reads up to the latest 10 headlines from `live_headlines.jsonl`, reads `models/pm_ai_estimates_cache.json` cached count, and probes `models/intel_store.db` strictly read-only (`?mode=ro`) for `events` / `rejected` counts.
     - Computes `healthy = (status == "ok" and raw_healthy is True and fresh is True and news_jsonl_bytes > 0)` (never fabricates healthy status when missing, stale, empty, or corrupt).
   - Surface immutable fields on `V16DashboardSnapshot` (`news_pipeline_status`, `news_pipeline_healthy`, `news_pipeline_fresh`, `news_pipeline_age_seconds`, `news_pipeline_updated_at`, `news_pipeline_latest_headline_ts`, `news_pipeline_total_headlines`, `news_pipeline_new_headlines`, `news_pipeline_counts`, `news_pipeline_errors`, `news_pipeline_recent_headlines`, `news_pipeline_pm_ai_cached`, `news_jsonl_bytes`, `live_headlines_bytes`, `intel_store_status`, `intel_store_events_count`, `intel_store_rejected_count`) and include summary keys in `to_dict()`.
   - Extend `build_operational_alerts(..., news_pipeline=None)` (backwards compatible) to raise plain-English operational alerts when `financebot-intel.timer` is not active, `financebot-intel.service` failed, `live_news_status.json` is missing (when `check_systemd=True`), corrupt, `healthy=False`, stale (> 30m), `news.jsonl` is 0 bytes, or `errors` is non-empty.
   - Make `ops/intel_collector.py` skip already-stored immutable `event_id`s before `service.ingest(...)` so repeat 10-minute collector passes with fresh `retrieved_at` timestamps never hit `IntelStoreConflictError`.
2. **V16 Dashboard UI (`dashboard_v16.py`):**
   - Add `financebot-intel.timer` and `financebot-intel.service` to `_SYSTEMD_EXPLAINERS`.
   - Surface a top Masthead status pill (`NEWS: HEALTHY · Xm` in green or `NEWS: STALE / UNHEALTHY / MISSING` in orange/red) AND a 6th KPI Tape Strip cell (`LIVE NEWS PIPELINE`) with headline count, age, and GDELT/Alpaca summary.
   - Add Section `05D // LIVE NEWS PIPELINE` inside Tab 05 (`Safety & Ledgers`) displaying:
     - 4-box health summary strip (`PIPELINE STATUS`, `LAST COLLECTED`, `STORED HEADLINES`, `AI & INTEL STORE`).
     - Per-source 6-feed table (`Real-Time GDELT`, `Alpaca Live News`, `SEC EDGAR 8-K`, `Geopolitical Risk (GPR)`, `US Economic Data (FRED)`, `Fed / BLS / SEC Policy RSS`) with status stamps and counts.
     - Explicit error banner when any feed errors exist, plus collapsible `RECENT LIVE HEADLINES (LATEST 10)` table.
   - Add a plain-English `Live News Query Pipeline` entry to `JARGON_GLOSSARY`.
3. **Dashboard & Operational Documentation (`DASHBOARD_MANUAL.md`, `README.md`, `README_SIMPLE.md`, `CHANGELOG.md`, `OPERATIONS.md`):**
   - Update `DASHBOARD_MANUAL.md` (9 background workers, Masthead badge, Operational Health Banner news alerts, 6-box KPI strip, Section `05D // LIVE NEWS PIPELINE`, and 60-Second Daily Check Routine) in plain everyday English.
   - Document the new dashboard news-pipeline health indicator in `README.md`, `README_SIMPLE.md`, `OPERATIONS.md`, and `CHANGELOG.md`.
4. **Tests (`NEW tests/test_w7_06m_dashboard_news_health.py`):**
   - Verify healthy/fresh, stale (>30m), unhealthy (`healthy=False`), 0-byte `news.jsonl`, corrupt JSON, missing files, `financebot-intel.{timer,service}` classification + operational alerts, `?mode=ro` read-only `intel_store.db` access, zero file mutations, and zero write/order AST tokens in `dashboard_v16.py` / `src/dashboard_v16_data.py`.
   - **PASS Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_w7_06m_dashboard_news_health.py tests/test_w7_06g_dashboard_v16.py tests/test_w7_06i_curator_and_dashboard_health.py tests/test_w7_06j_dashboard_audit_fixes.py -p no:cacheprovider -q`

---

### SPEC-W7-07a — Phase 0: Governance, Operational Runbook & Cage-Removal Docs Overhaul (Docs-Only)

**Covers:** `FBOT-01`, `FBOT-02`, `FBOT-04`, `FBOT-05`, `FBOT-06`, `FBOT-07`, `FBOT-10`, `FBOT-13`, `FBOT-14`.

#### Exact File Targets & Contracts

1. **Docs-only boundary (zero `.py` changes, zero `/opt/financebot` deploys, `Decisions.md` immutable):** this phase edits exactly these eight governance/ops doc files — `AGENTS.md`, `docs/agent-guides/01-spec-and-waves.md`, `docs/agent-guides/02-review-and-verification.md`, `docs/agent-guides/03-engineering-standards.md`, `docs/agent-guides/04-delivery-and-docs.md`, `Vision.md` (+ byte-identical vault mirror `/root/Knowledge/Projects/financebot/Vision.md` synced on merge to `master`), `OPERATIONS.md`, `CHANGELOG.md` — plus this spec section. It creates, edits, or deletes no `.py` file, touches no `/opt/financebot` path, and does not edit `Decisions.md`, `MEMORY.md`, `MEMORY.md.bak`, or the vault mirror directly (the orchestrator syncs the vault mirror atomically upon merge to `master`).

2. **Governance contracts (owner-approved; zero hardcoded model names — role-based references only, pointing to `config.py`, `src/llm/router.py`, `src/system1/client.py`, `/etc/financebot.env`, Paseo profiles, and `BANNED_MODELS` per `Decisions.md` `D-033`):**
   1. Zero hardcoded active/routing/reviewer/worker model names across updated governance/ops docs — use role-based references pointing to `config.py`, `src/llm/router.py`, `src/system1/client.py`, `/etc/financebot.env`, Paseo profiles, and `BANNED_MODELS` (`Decisions.md` `D-033`).
   **Target-vs-current (docs-only phase):** this spec records the owner-approved target defaults — `$2.00/day` System 2 and `$0.25/day` System 1 via `/etc/financebot.env`, uncapped universe-following slots, and `FINANCEBOT_VIRTUAL_EQUITY_USD` (planned) — at the time of docs-only Phase 0, unchanged .py code capped budgets at <= 0.50 / <= 0.10 and universe at <= 50 with no virtual-equity knob — subsequently lifted by Stage 1 SPEC-W7-07b.
   2. Option 2A paper sizing (`%`-of-equity sizing on the full paper balance, max `10–15%` per stock, true `-6%` rolling 24h durable circuit breaker intact, `$0` real money locked via Dual-Latch, uncapped universe-following slots by default bounded naturally by min order notional `$50–$100`, max symbol weight, and `<= 100%` gross exposure, with optional owner override in `/etc/financebot.env`).
   3. Owner `/etc/financebot.env` authority vs. AI lock (AI/model logic can never raise or bypass risk, slot, budget, or Dual-Latch limits; root-owned `/etc/financebot.env` is the owner's configuration authority for universe size, slots, risk sizing, optional virtual equity, and daily AI budget — no artificial 50-stock or sub-dollar startup crash caps).
   4. Dynamic market-wide discovery & batched multi-symbol APIs + adaptive rate-limit header / HTTP 429 exponential backoff (retiring the static 45-stock / 32-target / fixed-sleep cages; broad Polymarket / Kalshi / Hyperliquid discovery).
   5. Mandatory real-internet read-only testing (`@pytest.mark.live_data`: `tests/test_live_news_pipeline.py` + planned `tests/test_live_venues_and_broker_readonly.py`, while order-submission/cancel endpoints stay 100% mocked) & Guardrail #10 ("No Unplugged Code": live entrypoint wiring + post-deploy live verification on `/opt/financebot`).
   6. Real 5-Step Deploy Gate in `OPERATIONS.md` §1 (replacing the synthetic-bar `research_ablation.py` + `ops/deploy_gate.py` deploy blocker).
   7. Lean review process in `02-review-and-verification.md` (retaining independent cross-vendor read-only review, binary `PASS`/`FAIL`, reviewer-run commands, 2-fail owner escalation `D-032`, and live-wiring checks; dropping max-2-items-per-call, 45-of-60 step sizing, 5-metric wave economics tables, and Wave 7+ 73-ID template ceremony).

3. **Per-file contracts:** `AGENTS.md` (Rule #5 banned-list enforcement, Rule #6 AI lock vs. owner authority + Option 2A + batched backoff, Rule #7 root-owned env only, Rule #8 both live-data suites + 100% mocked orders, NEW Rule #10 "No Unplugged Code", lean Guide Index); `01-spec-and-waves.md` (`FBOT-01..14` / `RD-01..10`, Wave 7 row, 73-ID ceremony scoped to Waves 1–6, live-data tests + Rule #10 call-site); `02-review-and-verification.md` (role-based tiers, binary verdicts, reviewer-run evidence, pragmatic `D-032` bar, live-wiring check, targeted + live-data pytest, commit-per-item, 2-fail escalation, incremental SHA-anchored gate, concise harness/recording); `03-engineering-standards.md` (Linux multi-venue V16 stack, root-owned env secrets, equity-scaled risk + owner authority, batched + adaptive backoff, fail-closed, Rules #8/#10 testing); `04-delivery-and-docs.md` (Step 1b live-data & live-deploy proof, step 5 coverage); `Vision.md` (role-based routing everywhere except the verbatim owner quote and the immutable Wave 4 spec filename, FBOT-10 Option 2A/slots/authority, FBOT-13 dynamic discovery, DoD live-data + real-replay + owner-configured budgets, Rule #10 alignment; `Vision.md:8` Final-goal line quoted verbatim at the top of `OPERATIONS.md`); `OPERATIONS.md` (verbatim Final-goal blockquote, Real 5-Step Deploy Gate, §2 owner authority + knob list, §3 nine-unit table + planned watchdog coverage, role-based Wave 4/5 runbooks without sub-dollar startup crashes, §8 aligned test policy; all five fail-closed contract strings preserved); `CHANGELOG.md` (`SPEC-W7-07a` entry under `[Unreleased]`).

#### Required Verification & PASS Evidence (SPEC-W7-07a)

- `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_watchdog.py -k test_ops_docs_keep_the_goal_and_fail_closed_contracts -p no:cacheprovider -v`
- `git diff --name-only` confirming docs-only (zero `.py` files, zero `Decisions.md` / `MEMORY.md` edits)
- Model-name audit grep over `AGENTS.md`, `docs/agent-guides/01..04`, `Vision.md`, and `OPERATIONS.md` confirming zero hardcoded model names (expecting only the verbatim historical owner quote in `Vision.md` and the immutable Wave 4 spec filename)
- Contradiction audit grep over the same files confirming zero leftover contradictory rules (offline-only test ban, OS-specific env naming, fixed-sleep rule, fixed sub-dollar position cap example, network-in-tests-is-a-bug blanket, blanket offline-and-mocked phrasing)
- Mirror sync check on `master`: `diff -u /root/financeBot/Vision.md /root/Knowledge/Projects/financebot/Vision.md` exits `0`

---

### SPEC-W7-07b — Stage 1: Unlock Artificial Settings Cages (Universe Cap, Option 2A Sizing, Uncapped Slots, Turnover Damping & AI Daily Budget Unblock)

**Covers:** `FBOT-01`, `FBOT-02`, `FBOT-05`, `FBOT-06`, `FBOT-10`, `FBOT-13`, `FBOT-14`.

#### Exact File Targets & Contracts

1. **T1.1 — Universe Size Cap Removal (`config.py`, `src/universe.py`):**
   - In `config.py`: define `MAX_LIVE_UNIVERSE_SANITY_CAP: int = 5000` and fail-closed `parse_max_live_universe_size(raw) -> int` (rejecting non-int, `bool`, `<= 0`, or `> 5000` with `ValueError`); set `MAX_LIVE_UNIVERSE_SIZE: int = parse_max_live_universe_size(os.environ.get("FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE", "500"))`.
   - In `src/universe.py`: raise `_CAP_MAX = 5000` (keeping `_CAP_MIN = 1`); update `_resolve_cap(cap)` to honor `explicit cap arg > FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE > config.MAX_LIVE_UNIVERSE_SIZE` directly within `1..5000` (removing the legacy `min(value, config.MAX_LIVE_UNIVERSE_SIZE)` artificial clamp while still rejecting booleans, non-integers, `<= 0`, or `> 5000` with `UniverseError`).
   - **Live Wiring Call-Site (Rule #10):** `src/execution.py::run()` and `_maybe_refresh_universe()` invoke `resolve_live_universe()`.

2. **T1.2 — Option 2A Paper Sizing, Uncapped Universe-Following Slots & Turnover Damping Fix (`config.py`, `src/guardrails.py`, `src/tactical_executor.py`, `run_bot.py`, `src/execution.py`):**
   - **Default uncapped universe-following slots:** flip `config.SLOTS_FOLLOW_UNIVERSE` default to `True` (`_env_flag("FINANCEBOT_SLOTS_FOLLOW_UNIVERSE", True)`). Add `RiskPolicy.max_open_positions_explicit: bool = False` (set `True` when owner explicitly provides `FINANCEBOT_MAX_OPEN_POSITIONS` in `/etc/financebot.env`) and `resolve_effective_slots(policy, universe_size=None, *, slots_follow_universe=None) -> int` in `src/guardrails.py`: explicit owner `FINANCEBOT_MAX_OPEN_POSITIONS` wins; otherwise when `SLOTS_FOLLOW_UNIVERSE` is `True` and `universe_size >= 1`, slots equal `int(universe_size)` with no 6/50 artificial ceiling (bounded naturally by min order notional, max symbol weight, and `<= 100%` gross exposure); otherwise the profile default applies.
   - **Owner `/etc/financebot.env` authority vs. AI lock & Quarantine safety:**
     - Keep `RiskPolicy`, `RiskLimits` (`frozen=True`), and `DrawdownLadder` immutable so AI/model logic can never mutate or raise risk, slot, budget, or Dual-Latch limits; keep `reduce_only=True` exits 100% unclamped; keep Dual-Latch (`FINANCEBOT_PAPER=true` default, `src/venues/live/__init__.py`) intact.
     - Add Option 2A paper-only profile `"offensive_paper"` to `_RISK_PROFILES` and `_QUARANTINE_STEP_DOWN_PROFILES` (`max_position_pct=0.15`, `max_gross_exposure_pct=1.00`, `daily_loss_pct=0.06`, `max_position_size_abs=25000.00`, `daily_loss_limit_abs=10000.00`, `max_open_positions=500`, `drawdown_ladder=DrawdownLadder()`); fail closed (`RiskConfigurationError`) if selected when `config.PAPER is False`.
     - Add optional `virtual_equity_usd: float | None = None` to `RiskPolicy` and `RiskLimits`, parsed from `FINANCEBOT_VIRTUAL_EQUITY_USD` (unset/empty -> `None`; non-finite/`<= 0`/non-numeric -> `RiskConfigurationError`). Add `resolve_effective_equity(policy_or_limits, equity) -> float | None`: fails closed (`None`) when real/broker `equity` is missing/invalid/`<= 0`; otherwise returns `min(real_equity, virtual_equity_usd)` when `virtual_equity_usd` is configured (so virtual equity can size a paper account to a smaller virtual bankroll and can never exceed actual account equity). Wire `resolve_effective_equity()` into `resolve_position_cap()`, `resolve_daily_loss_threshold()`, `RiskLimits.from_policy()`, `RiskLimits.position_cap()`, `src/execution.py::check_buy()`, and `TacticalExecutor.process_symbol()` -> `convert_weight_delta_to_order_intent(..., effective_equity=...)` (entries only; `reduce_only` exits always close full held quantity).
     - In `resolve_risk_policy()` (normal non-quarantined startup): honor valid owner `/etc/financebot.env` overrides without clamping down to profile defaults: `FINANCEBOT_MAX_POSITION_PCT` in `(0, 1]`, `FINANCEBOT_MAX_GROSS_EXPOSURE_PCT` in `(0, 1]` (preserving `<= 100%` gross exposure), `FINANCEBOT_MAX_POSITION_SIZE_ABS > 0`, `FINANCEBOT_DAILY_LOSS_LIMIT_ABS > 0`, `FINANCEBOT_MAX_OPEN_POSITIONS` in `1..5000` (setting `max_open_positions_explicit=True`), and `FINANCEBOT_DAILY_LOSS_LIMIT_PCT` in `(0, 1]` capped at `HARD_MAX_DAILY_LOSS_PCT = 0.06` so the rolling-24h `-6%` circuit breaker is never weakened past `-6%`. All invalid/non-finite/out-of-range values fail closed (`RiskConfigurationError`).
     - **Quarantine step-down invariant (`SPEC-W1-14`):** when an active circuit-breaker quarantine steps a profile down to `soak`, tighten-only clamping to `soak` MUST remain enforced so owner env overrides from normal operation can never weaken a durable breaker quarantine.
   - **Cash-account-only turnover damping:** add `FORCE_CASH_ACCOUNT_TURNOVER_DAMPING: bool = _env_flag("FINANCEBOT_FORCE_CASH_ACCOUNT_DAMPING", False)` in `config.py`. In `TacticalExecutor`, add `_should_apply_turnover_dampening(self) -> bool` returning `False` when `CASH_ACCOUNT_TURNOVER_DAMPING` is `False`, `True` when `FORCE_CASH_ACCOUNT_TURNOVER_DAMPING` / `FINANCEBOT_FORCE_CASH_ACCOUNT_DAMPING` is `True`, and otherwise `True` ONLY when `broker.is_cash_account() is True` (caching definitive `True`/`False` on the executor to avoid repeated `get_account()` calls per symbol). Paper/margin accounts (`is_cash_account() is False`) no longer have buys slashed by 75%.
   - **Live Wiring Call-Site (Rule #10):** `run_bot.py::run_dual()` resolves `policy`, applies `resolve_effective_slots(policy, len(config.CORE_UNIVERSE))`, passes `universe_size` into `RiskLimits.from_policy(policy, equity=boot_equity, universe_size=...)`, and runs `TacticalExecutor`; `src/execution.py::run()` & `_maybe_refresh_universe()` apply `resolve_effective_slots(policy, len(active_targets))` and `check_buy()` uses `resolve_effective_equity()`.

3. **T1.3 — AI Daily Budget Cap Unblock (`config.py`, `src/llm/ledger.py`, `src/llm/digestor.py`, `src/system1/ledger.py`, `ops/venues_paper_runner.py`):**
   - In `config.py`: raise sanity upper bounds to `LLM_DAILY_BUDGET_MAX_USD = Decimal("50.00")` and `SYSTEM1_DAILY_BUDGET_MAX_USD = Decimal("25.00")`; update `parse_llm_daily_budget_usd()` and `parse_system1_daily_budget_usd()` to accept finite `Decimal` values in `(0, max]` (rejecting `None`, `bool`, non-numeric, `NaN`, `Inf`, `<= 0`, or `> max` with `ValueError`); update defaults to `FINANCEBOT_LLM_DAILY_BUDGET_USD` `"2.00"` (`$2.00/day` System 2) and `FINANCEBOT_SYSTEM1_DAILY_BUDGET_USD` `"0.25"` (`$0.25/day` System 1).
   - In `src/llm/ledger.py`: update `DAILY_LIMIT_USD = Decimal("2.00")`, add `MAX_DAILY_LIMIT_USD = Decimal("50.00")` (exported in `__all__`), and enforce `0 < limit <= MAX_DAILY_LIMIT_USD` in `BudgetLedger.__init__` and `_from_limit_text()` while preserving exact `Decimal` accounting, `BEGIN IMMEDIATE` serialization, tamper rejection (`"100"`, `"0"`, `"-1"` -> `LedgerCorruptError`), `HALT_INTEL` on overrun/3 refusals, `OFFENSIVE_RUNTIME_DAILY_USD`, and `equity_soft_cap_usd`.
   - In `src/system1/ledger.py`: update `SYSTEM1_DAILY_LIMIT_USD = Decimal("0.25")`, add `SYSTEM1_MAX_DAILY_LIMIT_USD = Decimal("25.00")` (exported in `__all__`), and enforce `0 < daily_limit_usd <= SYSTEM1_MAX_DAILY_LIMIT_USD` in `SystemOneBudgetLedger.__init__` while preserving full isolation from Wave 4 and `SYSTEM1_HALT` on overrun/3 refusals.
   - **Live Wiring Call-Site (Rule #10):** `src/llm/digestor.py` uses `config.LLM_DAILY_BUDGET_USD` (updating fallback default to `Decimal("2.00")`); `ops/venues_paper_runner.py` constructs `BudgetLedger(ledger_path, daily_limit_usd=config.LLM_DAILY_BUDGET_USD)` instead of hardcoded `Decimal("0.50")`.

4. **Documentation Sync (`AGENTS.md`, `OPERATIONS.md`, `Vision.md` + vault mirror synced on merge, `CHANGELOG.md`):**
   - Update Phase 0 "current code still caps `<= $0.50` / `<= $0.10` / `<= 50` / no virtual equity" caveats in `AGENTS.md`, `OPERATIONS.md`, and `Vision.md` to reflect that Stage 1 (`SPEC-W7-07b`) has landed these controls in dev `/root/financeBot` (keeping zero hardcoded model names, keeping `/opt/financebot` live-tree posture accurate, and keeping all `test_ops_docs_keep_the_goal_and_fail_closed_contracts` invariants green).
   - Record `SPEC-W7-07b` under `[Unreleased]` in `CHANGELOG.md`.

#### Required Offline Tests & PASS Evidence (SPEC-W7-07b)

- New `tests/test_w7_07b_cage_removal.py` covering:
  - `T1.1`: `_CAP_MAX == 5000`, `FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE` honored for `99` / `200` / `500` / `5000` without clamping to `50`, fail-closed `UniverseError`/`ValueError` on `0` / `-1` / `5001` / non-int / bool.
  - `T1.2`: `SLOTS_FOLLOW_UNIVERSE` defaults `True`; uncapped universe-following slots (`120` / `250`) when `FINANCEBOT_MAX_OPEN_POSITIONS` is unset; explicit `FINANCEBOT_MAX_OPEN_POSITIONS` honored; `offensive_paper` Option 2A `%`-of-equity sizing (`15%` = `$15k`, `-6%` = `-$6k` on `$100k` paper) and paper-only fail-closed check when `PAPER=False`; owner `/etc/financebot.env` overrides honored for position pct/abs, daily loss abs, slots, and `FINANCEBOT_VIRTUAL_EQUITY_USD`; `virtual_equity_usd` scales down `$100k` paper to `$5k` virtual bankroll, never exceeds real equity, and fails closed when real equity is `None`; `-6%` `HARD_MAX_DAILY_LOSS_PCT` ceiling enforced; quarantine step-down to `soak` STILL clamps overrides to `soak` ceilings; frozen `RiskPolicy`/`RiskLimits` immutable against AI mutation; `reduce_only=True` exits remain 100% unclamped; `TacticalExecutor` skips turnover damping when `broker.is_cash_account() is False` (paper/margin), applies damping when `is_cash_account() is True` or `FORCE_CASH_ACCOUNT_TURNOVER_DAMPING=True`, and caches definitive account type; `run_bot.py::run_dual()` and `src/execution.py` live wiring verified.
  - `T1.3`: `config.LLM_DAILY_BUDGET_USD` defaults to `Decimal("2.00")` and accepts owner overrides up to `Decimal("50.00")` (rejecting `> 50.00`, `<= 0`, `NaN`, `Inf`, `bool`); `config.SYSTEM1_DAILY_BUDGET_USD` defaults to `Decimal("0.25")` and accepts owner overrides up to `Decimal("25.00")` (rejecting `> 25.00`, `<= 0`, `NaN`, `Inf`, `bool`); `BudgetLedger` and `SystemOneBudgetLedger` enforce owner ceilings with exact `Decimal` reservation/reconciliation, tamper rejection (`LedgerCorruptError` on `"100"`/`"0"`/`"-1"`), and `HALT_INTEL` / `SYSTEM1_HALT` on overrun; `ops/venues_paper_runner.py` uses `config.LLM_DAILY_BUDGET_USD`.
- Targeted surgical updates to retired-cage-only assertions in existing tests (`tests/test_universe.py`, `tests/test_risk_profiles.py`, `tests/test_w7_01_plumbing.py`, `tests/llm/test_role_migration.py`, `tests/llm/test_budget_and_service.py`, `tests/llm/test_w7_05_llm_offense.py`, `tests/system1/test_client_ledger_killswitch.py`) while keeping every safety, overflow, concurrency, tamper, and AI-lock test strict.
- **Targeted PASS Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_w7_07b_cage_removal.py tests/test_universe.py tests/test_risk_profiles.py tests/test_w7_01_plumbing.py tests/test_cash_account_guards.py tests/test_breaker_quarantine.py tests/llm/ tests/system1/ tests/test_watchdog.py -k "not test_slow" -p no:cacheprovider -q`
- **Docs Contract Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_watchdog.py -k test_ops_docs_keep_the_goal_and_fail_closed_contracts -p no:cacheprovider -v`
- **Full Offline Suite (core files modified):** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest -p no:cacheprovider -q`
- **Mirror sync check on `master`:** `diff -u /root/financeBot/Vision.md /root/Knowledge/Projects/financebot/Vision.md` exits `0`

---

### SPEC-W7-07c — Stage 2: Fix Live News Clobber, Live Scoped Ledger & `SGOV` Sweep Unblock, and Watchdog / Systemd Unit Hardening

**Covers:** `FBOT-01`, `FBOT-02`, `FBOT-04`, `FBOT-07`, `FBOT-11`, `FBOT-14`.

#### Exact File Targets & Contracts

1. **T2.1 — Fix `news.jsonl` 15-Minute Overwrite (`src/data.py`):**
   - Extract single-sourced helpers `_news_event_payload(ev: NewsEvent) -> dict[str, Any]` and `_news_event_from_mapping(raw: Mapping[str, Any]) -> NewsEvent` in `src/data.py` (used by both `save_to_disk()` and `load_from_disk()`).
   - Inside `PointInTimeFeatureStore.save_to_disk()`, apply the same multi-process safe locking, reload-merge, and atomic durability discipline to `self.news_path` (`news.jsonl`) as already enforced for `records.jsonl`:
     - Acquire an exclusive `fcntl.flock(..., fcntl.LOCK_EX)` on `f"{self.news_path}.lock"` (always releasing `fcntl.LOCK_UN` in `finally`).
     - If `self.news_path` exists on disk, reload its valid `NewsEvent` JSONL rows into `merged_news: dict[str, NewsEvent]` keyed by `ev.event_id` (skipping blank lines; logging a warning if individual lines or the file fail to parse, and refusing to overwrite an existing non-empty unreadable/corrupt on-disk `news.jsonl` with 0 bytes when `self._news` is empty).
     - Merge `merged_news.update(self._news)` so in-memory updates win on identical `event_id` while headlines written concurrently by `ops/intel_collector.py` are strictly preserved.
     - Write `merged_news.values()` via `tempfile.mkstemp(dir=self.storage_path, suffix=".tmp", prefix="news_")`, call `fh.flush()` and `os.fsync(fh.fileno())`, atomically `os.replace(tmp_path, self.news_path)` (unlinking `tmp_path` on exception), and publish `self._news = merged_news` in memory.
   - **Live Wiring Call-Site (Rule #10):** Both `src/tactical_executor.py::_refresh_live_market_data()` (called from `run_bot.py::run_dual()` every 15 minutes) and `ops/intel_collector.py::collect_live_intel()` (called every 10 minutes by `deploy/financebot-intel.timer` -> `deploy/financebot-intel.service`) persist through `PointInTimeFeatureStore.save_to_disk()`, serializing on the shared `news.jsonl.lock`.

2. **T2.2 — Live Scoped Ledger Resolution & Incremental `AccountActivitySync` for `SGOV` Sweep (`src/accounting.py`, `src/account_sync.py`, `src/broker.py`, `src/tactical_executor.py`, `run_bot.py`, `config.py`):**
   - **Shared scoped-ledger discovery (`src/account_sync.py`):** add `discover_scoped_ledger_path(base: str, *, paper: bool, account_id: str | None = None) -> str | None`:
     - Uses `mode = "paper" if paper else "live"`.
     - If `account_id` is non-empty, returns `namespaced_db_path(base, AccountScope(mode=mode, account_id=str(account_id)))` (i.e. `models/account_ledger.{paper|live}-<account_id>.db`).
     - If `account_id` is `None`/empty, scans `Path(base).parent` for existing files matching `f"{stem}.{mode}-*.{suffix}"` (strictly scoped to `mode`, never cross-mixing paper and live). If **exactly one** matching scoped ledger exists, returns its path; if zero or multiple distinct account files exist (ambiguous without `account_id`), returns `None` (fail closed — never guesses between two accounts).
   - **Broker unified ledger path & account ID (`src/broker.py`):**
     - Add `Broker.get_account_id(self) -> str | None` reading `id` / `account_id` / `account_number` from `self._client.get_account()`, caching a non-empty value on `self._cached_account_id`, and returning `None` cleanly if unavailable (never crashing).
     - Update `Broker._resolve_accounting_ledger_path(self) -> str | None` priority order:
       1. `FINANCEBOT_ACCOUNT_LEDGER_PATH` env var (explicit operator override).
       2. `config.ACCOUNTING_DB_PATH` (explicit test/deploy override).
       3. `base = config.ACCOUNT_LEDGER_PATH` (returns `None` if unset).
       4. Account-scoped path via `discover_scoped_ledger_path(str(base), paper=paper, account_id=self.get_account_id())`:
          - When `account_id` is known, compute `scoped = namespaced_db_path(str(base), AccountScope(mode, account_id))`. Prefer `scoped` whenever `os.path.exists(scoped)` or `auto_init` is enabled (preventing an empty unscoped `account_ledger.paper.db` from shadowing the real `account_ledger.paper-<account_id>.db`).
          - When `account_id` is unknown, if `discover_scoped_ledger_path(str(base), paper=paper)` finds an unambiguous single `account_ledger.{mode}-*.db`, return it.
       5. Mode-scoped fallback `_paper_live_ledger_path(str(base), paper=paper)` (`models/account_ledger.{mode}.db`) if it exists or `auto_init` is enabled (preserving backward compatibility when no account ID or scoped DB exists).
       6. Legacy unscoped `str(base)` if it already exists.
       7. Canonical target (`scoped` when `account_id` is known, else mode-scoped fallback).
     - Update `Broker._auto_init_accounting_ledger(self, path: str)` to bind the real `AccountScope("paper", account_id)` when `self.get_account_id()` is known (falling back to `"paper-auto-init"` only when `account_id` is unavailable), so `AccountActivitySync` matches the exact account scope without mismatch.
   - **Incremental sync cursor (`src/accounting.py`, `src/account_sync.py`):**
     - Add `AccountingLedger.latest_activity_timestamp(self) -> datetime | None` returning the newest aware UTC timestamp from the `activities` table (or `None` when empty).
     - Add `AccountActivitySync.sync_once(self, *, since: datetime | str | None = None, page_size: int = 100, lookback_seconds: float = 300.0) -> SyncResult`:
       - Fails closed (`AccountSyncError`) if `self.ledger is None`.
       - Clears cached `self._reference_index = None` and `self._references_unavailable = False` so newly written `order_acks_log.csv` rows are matched on every live cycle.
       - When `since` is `None`, queries `self.ledger.latest_activity_timestamp()`; if present, sets `effective_since = latest - timedelta(seconds=max(0.0, float(lookback_seconds)))` (5-minute overlap safely deduplicated by idempotent `activity_id` ingestion); if empty, performs an initial full backfill (`since=None`).
       - Delegates to `self.full_refresh(since=effective_since, page_size=page_size)` (strictly read-only `get_account` + `GET /account/activities`, zero write/order endpoints).
   - **Live periodic wiring (`config.py`, `src/tactical_executor.py`, `run_bot.py`):**
     - Add `ACCOUNT_SYNC_INTERVAL_SECONDS: float = 900.0` (overridable via `FINANCEBOT_ACCOUNT_SYNC_INTERVAL_SECONDS` when finite `> 0`, default `900.0`) in `config.py`.
     - Add optional `account_sync: object | None = None` and `account_sync_interval_seconds: float = 900.0` to `TacticalExecutor.__init__()` (default `None` keeps offline unit/replay tests hermetic), plus `_maybe_sync_account_ledger(self, *, now: datetime) -> bool` invoked inside `TacticalExecutor.run_once()` **after** the `kill_process` check and **before** `process_symbol()` / `_sweep_idle_cash()`, with full exception isolation (logs clear warning on transient failure without crashing the loop or fabricating settled cash; updates `_last_account_sync_at` to avoid hammering on repeated failures).
     - Add `_build_live_account_sync(broker) -> AccountActivitySync | None` in `run_bot.py` and wire it in `run_bot.py::run_dual()`:
       - Obtains `ledger = broker.get_accounting_ledger()` (catching `RuntimeError`/exception with a clear fail-closed log if ledger is unavailable), constructs `AccountActivitySync(client=broker._client, paper=bool(config.PAPER), ledger=ledger, min_delay_seconds=0.25)`, runs an initial startup `sync.sync_once()` inside exception isolation, and passes `account_sync=sync` and `account_sync_interval_seconds=config.ACCOUNT_SYNC_INTERVAL_SECONDS` into `TacticalExecutor(...)` (recording startup sync time on success so pass 1 does not immediately double-sync).
   - **Live Wiring Call-Site (Rule #10):** `run_bot.py::run_dual()` -> `_build_live_account_sync(broker)` -> startup `sync_once()` -> `TacticalExecutor(..., account_sync=sync)` -> `run_once()` -> `_maybe_sync_account_ledger()` -> `_sweep_idle_cash()` -> `execute_sweep_after_entries()` -> `broker.get_withdrawable_cash()` / `broker.get_accounting_ledger()`.

3. **T2.3 — Watchdog & Systemd Unit Hardening (`ops/watchdog.py`, `deploy/*.service`, `OPERATIONS.md`, `CHANGELOG.md`):**
   - **Stdlib-only `ops/watchdog.py` extensions (100% offline-testable, fail-closed):**
     - Point `DEFAULT_VENUES_UNIT = "financebot-venues-runner.service"` (the active 24/7 paper venue runner, replacing passive `financebot-venues.service` as the default `--venues-unit`).
     - Update `read_state_files()` to also discover scoped `account_ledger.*.db` files as a fallback broker-truth candidate when `portfolio_state.json` and unscoped `account_ledger.db` are absent.
     - Add live news pipeline health check:
       - Constants `DEFAULT_NEWS_STATUS_FILE = "live_news_status.json"`, `NEWS_STATUS_MAX_AGE = timedelta(minutes=30)`.
       - Pure dataclass `NewsHealthSnapshot` (`now`, `status_present`, `status_valid`, `healthy_flag`, `updated_at`, `news_jsonl_bytes=None`, `errors=()`) and pure evaluator `evaluate_news_health(snap, *, max_age=NEWS_STATUS_MAX_AGE) -> HealthVerdict` failing closed (`critical`, exit `2`) on missing (`news_status_missing`), corrupt/unparseable (`news_status_corrupt`), `healthy != True` (`news_pipeline_unhealthy`), stale > `max_age` (`news_status_stale`), or 0-byte `news.jsonl` (`news_jsonl_empty`), and `warn` on future `updated_at` (`news_future_timestamp`).
       - Collector `collect_news_snapshot(*, now=None, models_dir=DEFAULT_MODELS_DIR, news_status_path=None, simulate_silence=None)` (drill-safe under `simulate_silence`, zero external deps).
     - Add dashboard health check:
       - Constants `DEFAULT_DASHBOARD_UNIT = "financebot-dashboard.service"`, `DEFAULT_DASHBOARD_HEALTH_URL = "http://127.0.0.1:8501/_stcore/health"`, `DEFAULT_DASHBOARD_HEALTH_TIMEOUT = 5.0`.
       - Pure dataclass `DashboardHealthSnapshot` (`now`, `service_active`, `http_ok`, `http_status=None`, `http_body=""`, `service_state_known=True`) and pure evaluator `evaluate_dashboard_health(snap) -> HealthVerdict` failing closed (`critical`, exit `2`) on unknown unit state (`dashboard_cannot_determine_service_state`), inactive unit (`dashboard_service_inactive`), or failed/non-200/non-`ok` HTTP probe (`dashboard_health_check_failed`).
       - Injectable stdlib probe `probe_dashboard_health(url=DEFAULT_DASHBOARD_HEALTH_URL, *, timeout=DEFAULT_DASHBOARD_HEALTH_TIMEOUT, http_get=None) -> tuple[bool, int | None, str]` (never raises; accepts injectable `http_get` for 100% offline unit tests) and collector `collect_dashboard_snapshot(...)`.
     - Add CLI flags & env defaults in `build_parser()`: `--check-news` (`FINANCEBOT_WATCHDOG_CHECK_NEWS`), `--news-status-path` (`FINANCEBOT_WATCHDOG_NEWS_STATUS_PATH`), `--news-max-age` (`30m`), `--check-dashboard` (`FINANCEBOT_WATCHDOG_CHECK_DASHBOARD`), `--dashboard-unit` (`FINANCEBOT_WATCHDOG_DASHBOARD_UNIT`), `--dashboard-health-url` (`FINANCEBOT_WATCHDOG_DASHBOARD_HEALTH_URL`), `--dashboard-timeout` (`5.0`). All opt-in checks default `False` on bare CLI invocation so existing single-unit `tests/test_watchdog.py` behavior stays unchanged, and merge cleanly into the verdict + JSON payload (`"news"`, `"dashboard"`, `"venues"`, plus `"news_max_age_seconds"` in `"thresholds"`) when enabled.
   - **Systemd unit updates (`deploy/*.service`):**
     - `deploy/financebot.service`: set `ExecStart=/opt/financebot/.venv/bin/python /opt/financebot/run_bot.py --engine dual` (and update header example `FINANCEBOT_ENGINE=dual`), preserving `OnFailure=financebot-alert@%n.service`, `Restart=on-failure` (never `Restart=always`), and the `SPEC-W1-13`/`SPEC-W1-14` quarantine comments.
     - `deploy/financebot-curate.service`: add `OnFailure=financebot-alert@%n.service` under `[Unit]`.
     - `deploy/financebot-sentiment.service`: add `OnFailure=financebot-alert@%n.service` under `[Unit]`.
     - `deploy/financebot-venues.service`: append `--output-json /opt/financebot/models/tournament_scorecard.json` to `ExecStart`.
     - `deploy/financebot-watchdog.service`: wire `Environment=FINANCEBOT_WATCHDOG_CHECK_VENUES=true`, `Environment=FINANCEBOT_WATCHDOG_CHECK_NEWS=true`, and `Environment=FINANCEBOT_WATCHDOG_CHECK_DASHBOARD=true` before `EnvironmentFile=-/etc/financebot.env` (keeping `ExecStart=.../ops/watchdog.py --once` and `%%s` / `Restart=on-failure` invariants intact so systemd enables all three checks in production while `/etc/financebot.env` can still override them).
   - **Live Wiring Call-Site (Rule #10):** `deploy/financebot-watchdog.timer` -> `deploy/financebot-watchdog.service` -> `ops/watchdog.py --once` with `FINANCEBOT_WATCHDOG_CHECK_VENUES=true`, `FINANCEBOT_WATCHDOG_CHECK_NEWS=true`, `FINANCEBOT_WATCHDOG_CHECK_DASHBOARD=true`; `deploy/financebot.service` -> `run_bot.py --engine dual`; `deploy/financebot-curate.service` & `deploy/financebot-sentiment.service` -> `OnFailure=financebot-alert@%n.service`; `deploy/financebot-venues.service` -> `ops/offensive_tournament.py --loop --output-json /opt/financebot/models/tournament_scorecard.json`.
   - **Documentation Sync (`OPERATIONS.md`, `CHANGELOG.md`):**
     - Update `OPERATIONS.md` §3 service table (`financebot.service` dual engine) and replace the "Planned (Phase 1): `ops/watchdog.py` coverage extends to..." paragraph to reflect that `SPEC-W7-07c` landed in dev `/root/financeBot` (keeping `/opt/financebot` live-tree posture accurate, zero hardcoded model names, and preserving all 5 fail-closed contract strings verified by `test_ops_docs_keep_the_goal_and_fail_closed_contracts`).
     - Record `SPEC-W7-07c` under `[Unreleased]` in `CHANGELOG.md`.

#### Required Offline Tests & PASS Evidence (SPEC-W7-07c)

- New `tests/test_w7_07c_plumbing_and_watchdog.py` covering:
  - `T2.1`: `PointInTimeFeatureStore.save_to_disk()` locks (`news.jsonl.lock`), reloads & merges on-disk `news.jsonl` written by another writer (`ops/intel_collector.py` simulation) without wiping headlines even when the saving store's in-memory `_news` is empty; preserves concurrent/sequential additions from two independent store instances; publishes merged `_news` into memory; tolerates corrupt line / preserves non-empty unreadable file rather than truncating to 0 bytes; `load_from_disk()` round-trips every `NewsEvent` field.
  - `T2.2`: `discover_scoped_ledger_path()` resolves exact `account_ledger.{mode}-<account_id>.db`, discovers single unambiguous scoped DB when `account_id` is absent, fails closed (`None`) when multiple distinct account DBs exist without `account_id`, and never cross-mixes `paper` and `live`; `Broker._resolve_accounting_ledger_path()` prefers real `account_ledger.paper-<account_id>.db` over an empty `account_ledger.paper.db`, preserves explicit env / `config.ACCOUNTING_DB_PATH` / legacy fallback, and `_auto_init_accounting_ledger()` binds the real `account_id`; `AccountingLedger.latest_activity_timestamp()` returns latest UTC timestamp or `None`; `AccountActivitySync.sync_once()` performs initial backfill on empty ledger, incremental `since = latest - lookback` sync on populated ledger, refreshes `AckReferenceIndex` for new ACK rows, and fails closed without an attached ledger; `TacticalExecutor` calls `account_sync.sync_once()` on schedule before `_sweep_idle_cash()`, isolates transient exceptions without crashing or fabricating settled cash, and `run_bot.py::run_dual()` wires `_build_live_account_sync()` (startup sync + periodic executor wiring) so `SGOV` sweep sees real settled cash.
  - `T2.3`: `ops/watchdog.py` remains stdlib-only; `DEFAULT_VENUES_UNIT == "financebot-venues-runner.service"`; `evaluate_news_health()` & `collect_news_snapshot()` pass on fresh `healthy=True` status and fail closed (`exit_code=2`) on missing, corrupt, `healthy=False`, stale (>30m), and 0-byte `news.jsonl`, and warn on future timestamp; `evaluate_dashboard_health()`, `probe_dashboard_health()` (injectable `http_get`, zero network), and `collect_dashboard_snapshot()` pass on active unit + HTTP 200 `"ok"` and fail closed (`exit_code=2`) on inactive unit, unknown unit, non-200, non-`"ok"` body, and timeout/exception; CLI `--check-venues --check-news --check-dashboard` merges verdicts and emits structured JSON payload while bare `--once` preserves single-unit defaults; systemd units (`deploy/financebot.service` `--engine dual`, `deploy/financebot-curate.service` & `deploy/financebot-sentiment.service` `OnFailure=financebot-alert@%n.service`, `deploy/financebot-venues.service` `--output-json /opt/financebot/models/tournament_scorecard.json`, `deploy/financebot-watchdog.service` `FINANCEBOT_WATCHDOG_CHECK_*=true` & `--once`) all carry required directives and zero `Restart=always` or unescaped `%s`.
- Targeted surgical update to `tests/test_w7_06_tournament_and_router.py` for the updated `deploy/financebot-venues.service` `--output-json` flag and `DEFAULT_VENUES_UNIT = "financebot-venues-runner.service"`.
- **Targeted PASS Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_w7_07c_plumbing_and_watchdog.py tests/test_watchdog.py tests/test_data.py tests/test_treasury_sweep.py tests/test_accounting.py tests/test_w7_01_plumbing.py tests/test_w7_06_tournament_and_router.py -p no:cacheprovider -q`
- **Docs Contract Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_watchdog.py -k test_ops_docs_keep_the_goal_and_fail_closed_contracts -p no:cacheprovider -v`
- **Systemd Verify Command:** `systemd-analyze verify deploy/*.service deploy/*.timer`
- **Full Offline Suite (core files modified):** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest -m "not live_data" -p no:cacheprovider -q`

---

### SPEC-W7-07d — Stage 3: Market-Wide US Stock Discovery, SEC Fixes & Live `run_dual()` Wiring

**Covers:** `FBOT-01`, `FBOT-02`, `FBOT-04`, `FBOT-05`, `FBOT-10`, `FBOT-13`, `FBOT-14`.

#### Exact File Targets & Contracts

1. **T3.1 — Fix SEC Form 4, Full SEC Ticker Directory, Collector Form 4 + Bounded Digestor & Catalyst Market-Cap Filter (`src/intel/connectors/sec_edgar.py`, `src/intel/ontology.py`, `ops/intel_collector.py`, `src/catalyst_scanner.py`):**
   - **SEC Form 4 `xsl*` URL stripping, officer/director role metadata, cluster purchase serialization & SEC shares outstanding (`src/intel/connectors/sec_edgar.py`):**
     - Add and export `strip_sec_xsl_prefix(primary_document: str) -> str`: strips leading/trailing whitespace and leading slashes; when path segments exist and the leading segment starts with `xsl` (case-insensitive, e.g. `xslF345X05/form4.xml`, `xslF345X03/wk-form4.xml`), strips that leading `xsl*` stylesheet directory so SEC EDGAR serves raw XML instead of XSLT-rendered HTML.
     - Add `_normalize_form4_xml_url(url: str) -> str` so direct SEC Archives URLs carrying `/xsl[^/]+/<file>.xml` also normalize to raw XML (leaving non-SEC / non-`xsl*` URLs intact).
     - Update `fetch_form4_purchases()` to strip `xsl*` via `strip_sec_xsl_prefix(primary)` before validating `.xml` (case-insensitive) and constructing `xml_url_fetch`, and apply `_normalize_form4_xml_url()` on direct URLs.
     - Parse real `<reportingOwnerRelationship>` XML fields (`isOfficer`, `isDirector`, `officerTitle`) onto optional default fields `is_officer: bool = False`, `is_director: bool = False`, `officer_title: str = ""` on `InsiderPurchase` (zero fabrication when absent); carry real cluster member purchases on `InsiderCluster.purchases: tuple[InsiderPurchase, ...] = ()` and serialize them into `raw["purchases"]` inside `clusters_to_events(..., market_caps=None)` (also recording real `raw["market_cap_usd"]` when supplied).
     - Add and export read-only `fetch_sec_shares_outstanding(cik, *, as_of=None, http_get=None, sleeper=None, delay_seconds=None) -> tuple[float | None, tuple[str, ...]]` reading official SEC EDGAR `companyfacts/CIK{cik:010d}.json` (`dei:EntityCommonStockSharesOutstanding` / `us-gaap:CommonStockSharesOutstanding`, PIT-filtered `filed <= as_of` when given, failing closed with `None` if absent/invalid).
   - **SEC `company_tickers.json` share classes & duplicate issuer names (`src/intel/ontology.py`):**
     - Update `_SEC_TICKER_RE` to `re.compile(r"^[A-Z0-9][A-Z0-9./\-]{0,19}$")` so real SEC share-class tickers containing `/` (e.g. `BRK/B`, `BF/B`), `.` (`BRK.B`), or `-` (`BRK-B`) are accepted while malformed tickers with spaces or non-alpha strings are still rejected (`OntologyIntegrityError`).
     - In `_parse_sec_cik_records()`: deduplicate exact identical `(ticker, cik)` repeats cleanly; continue to fail closed (`OntologyIntegrityError`) when one `ticker` maps to two *different* CIKs (preserving `load_company_tickers()` strict duplicate-ticker refusal as well).
     - In `load_sec_cik_ontology()`: preserve all `base_ontology` seed entities byte-for-byte (`PSQ`, `PSQH`, `AAPL`, `SH`, etc. never mutated); when two distinct new CIKs share the same normalized issuer `title`, OR when a new CIK's `title` collides with an existing entity's name or normalized ticker, deterministically disambiguate the new entity's `legal_name` (`f"{title} ({ticker})"`, falling back to `f"{title} (CIK {cik})"` if still colliding) instead of crashing `_check_integrity()` or silently dropping valid entities; track normalized tickers alongside `used_names` so share-class aliases never collide with another entity's ticker or name. Keep default `min_market_cap_usd=300_000_000.0` / `max_market_cap_usd=10_000_000_000.0` (with `None` unbounded) for backwards compatibility with Wave 7-04 ontology callers.
   - **Form 4 insider clusters & bounded `IntelDigestor` briefs (`ops/intel_collector.py`):**
     - Extend `collect_live_intel()` with optional injectable `form4_fetcher=None`, `digestor=None`, `max_form4_ciks: int = 8`, `max_digest_events: int = 10`, and `enable_digestor: bool | None = None`:
       - **Form 4 stage:** read-only fetch via `form4_fetcher` (default `fetch_form4_purchases` on live runs; skipped when `form4_fetcher is None` and other fetchers are injected in offline unit tests so tests never perform unintended network calls) over tracked active equity CIKs (bounded by `max_form4_ciks`), runs `insider_purchase_clusters()` + `clusters_to_events()`, appends qualifying `sec_form4` `IntelEvent`s into `intel_events` (feeding `intel_store.db` -> `intel:insider_cluster_score_14d` in `records.jsonl`) and adds cluster headlines; increments `counts["sec_form4"]` and `counts["sec_form4_clusters"]`. Fully exception-isolated.
       - **Bounded `IntelDigestor` stage:** when enabled (`enable_digestor=True`, or when `digestor` is explicitly injected, or on live runs when `FINANCEBOT_INTEL_DIGESTOR_ENABLED` is true and `config.LLM_API_KEY_ENV` is set), runs `IntelDigestor.digest(events[:max_digest_events], as_of=now_utc)` strictly bounded to `max_digest_events` newest `IntelEvent`s through the cost-bounded `BudgetLedger` (never unbounded; never crashes on degradation), atomically merges & persists latest briefs (capped at 200) to `models/intel_digest_briefs.json`, and records `counts["digest_briefs"]`. Fully exception-isolated; core live news health remains strict on real news delivery.
   - **Widen `CatalystScanner` market-cap filter (`src/catalyst_scanner.py`):**
     - Raise `CATALYST_MARKET_CAP_MAX_USD = 5_000_000_000_000.0` (`$5T`) and allow `CatalystUniverseFilter.max_market_cap_usd: float | None = CATALYST_MARKET_CAP_MAX_USD` (`None` means unbounded upper cap) while keeping `CATALYST_MARKET_CAP_MIN_USD = 300_000_000.0`, `CATALYST_MIN_PRICE = 5.0`, `CATALYST_MIN_ADV_USD = 2_000_000.0`, `CATALYST_MAX_SPREAD_BPS = 25.0`, `HARD_BANNED_CATALYST_SYMBOLS` (`TLT/IEF/LQD/HYG`), and `INVERSE_ETF_BAN` strictly enforced. Eliminates the `45 ∩ <$10B = 0` deadlock so both `$300M+` mid-caps and liquid large-cap catalyst movers qualify.
   - **Live Wiring Call-Site (Rule #10):** `deploy/financebot-intel.timer` -> `deploy/financebot-intel.service` -> `ops/intel_collector.py::collect_live_intel()` invokes `fetch_form4_purchases()` -> `insider_purchase_clusters()` -> `clusters_to_events()` and bounded `IntelDigestor.digest()`, persisting `models/intel_store.db`, `models/intel_digest_briefs.json`, and `data/feature_store/records.jsonl`; `run_bot.py::run_dual()` -> `TacticalExecutor` invokes `CatalystScanner` with the widened filter.

2. **T3.2 — Dynamic Market-Wide US Equity Discovery (`src/data.py`, `src/universe.py`, `curate_universe.py`, `config.py`):**
   - **Config defaults (`config.py`):**
     - Update `UNIVERSE_CURATOR_TARGET_SIZE` default from `"32"` to `"120"` (via `FINANCEBOT_CURATOR_TARGET_SIZE`, validated `1..MAX_LIVE_UNIVERSE_SANITY_CAP`, zero `32`/`50` artificial cap).
     - Update `CURATOR_LIQUIDITY_FLOOR_USD` default from `"50000000"` to `"5000000"` (`$5M/day`, via `FINANCEBOT_CURATOR_LIQUIDITY_FLOOR_USD`).
     - Update `CURATOR_MAX_PER_SECTOR` default from `"6"` to `"25"` (via `FINANCEBOT_CURATOR_MAX_PER_SECTOR`).
     - Add `CURATOR_MIN_PRICE_USD` (default `5.0`), `CURATOR_MAX_SPREAD_BPS` (default `50.0`), `CURATOR_DISCOVERY_BATCH_SIZE` (default `100`), and `CURATOR_DISCOVERY_MAX_CANDIDATES` (default `600`).
   - **Batched multi-symbol bar fetcher with adaptive rate-limit / HTTP 429 exponential backoff (`src/data.py`):**
     - Add `fetch_bars_batch(symbols, lookback_days=..., *, timeframe="1Day", batch_size=100, now=None, stock_client=None, crypto_client=None, sleeper=None, max_retries=4) -> dict[str, pd.DataFrame]`.
     - Batches equity symbols into chunks of `batch_size` via multi-symbol `StockBarsRequest` (and crypto via `CryptoBarsRequest`), filters out unfinished bars (`index + bar_duration <= now_utc`) for strict PIT discipline, and handles HTTP 429 / rate-limit headers (`Retry-After` / `X-RateLimit-Remaining` / `X-RateLimit-Reset`) with exponential backoff — **zero blind per-ticker `time.sleep(1)`**. Fully injectable clients & sleeper for 100% offline tests.
   - **Dynamic US equity discovery (`src/universe.py`):**
     - Keep `EQUITY_CANDIDATES`, `CRYPTO_CANDIDATES`, and `FULL_CANDIDATE_UNIVERSE` exported for backward compatibility.
     - Add `discover_us_equity_candidates(*, trading_client=None, exclude_inverse: bool = True, max_symbols: int | None = None) -> list[str]` querying Alpaca `get_all_assets()` (US equities, `ACTIVE`, `tradable=True`, major US exchanges `NYSE`/`NASDAQ`/`ARCA`/`AMEX`/`BATS`, excluding inverse ETFs in `INVERSE_ETF_BAN` / `config.INVERSE_SAFE_LIST` and malformed/non-common symbols), with injectable `trading_client` for offline tests.
   - **Upgraded market-wide curator (`curate_universe.py`):**
     - Add `discover_candidates(*, trading_client=None, news_jsonl_path=None, intel_db_path=None, static_fallback=False) -> list[str]` combining dynamic Alpaca US equities + `CRYPTO` + active SEC 8-K / Form 4 / Alpaca News catalyst tickers (falling back cleanly to `FULL_CANDIDATE_UNIVERSE` + active catalyst tickers when offline / non-live test without `trading_client`).
     - Upgrade `_quant_screen()` to use `fetch_bars_batch()` by default (zero blind per-ticker sleeps; keeping legacy single-symbol `fetcher` seam intact), screening `$5M+/day` average dollar volume, `>= $5` price floor, and reasonable quoted spread (`<= CURATOR_MAX_SPREAD_BPS` when quotes are supplied via optional `snapshot_fetcher`).
     - Update `_validate_selection()` to allow dynamically discovered screened symbols (`set(quant.keys()) | set(FULL_CANDIDATE_UNIVERSE)`) while still dropping hallucinated/malformed symbols, enforcing liquidity floor, price floor, spread ceiling, sector breadth cap, force-included crypto, and `target_size` (honoring `FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE` up to `5,000` with no `32`/`50` cap).
     - Preserve backward compatibility with existing single-arg `_quant_screen` monkeypatches in tests and fail-closed pool-size floor (`len(pool) < max(int(target_size * 0.6), 8)`).
   - **Live Wiring Call-Site (Rule #10):** `deploy/financebot-curate.timer` -> `deploy/financebot-curate.service` -> `curate_universe.py::main()` -> `curate()` -> `discover_candidates()` -> `_quant_screen()` (`fetch_bars_batch`) -> atomic `active_universe.json`.

3. **T3.3 — Full Live `run_dual()` Wiring & Batched Retrain Pipeline (`run_bot.py`, `src/strategist.py`, `src/tactical_executor.py`, `src/macro.py`, `build_feature_store.py`, `train_dual.py`, `CHANGELOG.md`):**
   - **Live universe + hot-reload + live slot following (`run_bot.py`, `src/strategist.py`, `src/tactical_executor.py`):**
     - Add `StrategistConfig.from_config(*, core_universe=None)` in `src/strategist.py` so `InterdayStrategist` operates on the active universe from `active_universe.json` rather than hardcoded `("AAPL", "MSFT")`.
     - Add `_resolve_dual_universe()` in `run_bot.py`: loads `active_universe.json` via `src.universe.resolve_live_universe()` when `FINANCEBOT_UNIVERSE_FILE` or `config.ACTIVE_UNIVERSE_PATH` exists on disk, otherwise falls back cleanly to `tuple(config.CORE_UNIVERSE)`.
     - In `run_bot.py::run_dual()`: use `active_core_universe = _resolve_dual_universe()` for `resolve_effective_slots(policy, len(active_core_universe))`, `verify_live_startup_contract(symbols=...)`, `StrategistConfig.from_config(core_universe=active_core_universe)`, and `RiskLimits.from_policy(policy, equity=boot_equity, universe_size=len(active_core_universe))`; pass `risk_policy=policy`, `enable_universe_hot_reload=True`, `sentiment_path=config.DAILY_SENTIMENT_PATH`, and `catalyst_scanner=CatalystScanner()` into `TacticalExecutor(...)`.
     - In `TacticalExecutor`: add `_maybe_hot_reload_universe()` called on each `run_once()` pass when `enable_universe_hot_reload=True`: detects `active_universe.json` `(mtime_ns, size)` change, calls `resolve_live_universe()`, updates `self.strategist.config` (`core_universe`), invalidates `self._allocation`, and updates `self.risk_machine.limits` via `resolve_effective_slots(self._risk_policy, len(new_symbols))` + `RiskLimits.from_policy(...)` (fail-conservative on corrupt/invalid file). Update `_live_refresh_symbols()` and `build_processing_universe()` to include `self.strategist.config.core_universe`.
   - **Daily sentiment veto wiring (`src/tactical_executor.py`, `run_bot.py`):**
     - When `sentiment_path` is set, `TacticalExecutor` loads `daily_sentiment.json` (mtime-cached via `src.sentiment.load_sentiment`) and applies `src.sentiment.is_trade_allowed()` on exposure-increasing entries inside `process_symbol()` (declining explicit weak scores; never blocking `reduce_only` exits or forced liquidations; obeying `config.SENTIMENT_MISSING_IS_PASS` when a ticker is absent).
   - **Live `CatalystScanner` (`allocate_offensive_catalysts` + `evaluate_catalyst_exit`) wiring (`src/tactical_executor.py`, `src/strategist.py`, `run_bot.py`, `ops/intel_collector.py`):**
     - **Option 1 scope (owner-approved):** Live **S1 (Form 4 Insider Clusters)** works end-to-end on real collector output in Stage 3 (`ops/intel_collector.py` persists `sec_form4` events containing real `raw["purchases"]` from `clusters_to_events()` plus real SEC `shares_outstanding` / `market_cap_usd` in `models/sec_market_caps.json` via `fetch_sec_shares_outstanding()`). Live **S2 (PEAD)** and **S3 (Material 8-K)** require live System 1 verdicts (`catalyst_direction` / `catalyst_authenticity`), which are wired in Stage 5 (`SPEC-W7-07f`); in Stage 3 they parse real `sec_8k` events + `intel_digest_briefs.json` and fail closed with an explicit log when System 1 verdicts are absent (never fabricating verdicts).
     - When `catalyst_scanner` is configured (wired by `run_bot.py::run_dual()`), `TacticalExecutor.run_once()` runs exception-isolated `_evaluate_live_catalysts()` (logging warnings on unexpected errors), reading live PIT catalyst evidence from `models/intel_store.db` (`?mode=ro` read-only) + `models/intel_digest_briefs.json` + `models/sec_market_caps.json` (computing real `market_cap_usd = shares_outstanding * live_price` when real shares and real live price are present; failing closed per symbol when any required field is missing), invokes `catalyst_scanner.scan(...)` and `self.strategist.allocate_offensive_catalysts(...)`, merges qualifying catalyst weights into the pass `AllocationMatrix` (respecting risk/exposure limits and never fabricating prices/timestamps), and records active catalyst metadata (`entry_price`, `peak_price`, `entry_time`, `hold_days_max`, `trailing_stop_atr_mult`) without resetting existing tracked catalyst positions across recurring passes.
     - On held catalyst positions, `TacticalExecutor.process_symbol()` calls `self.strategist.evaluate_catalyst_exit(...)` (trailing ATR stop, `-12%` hard stop, time stop, or broken thesis) and immediately emits an unclamped `reduce_only=True` full exit when `should_exit=True`.
   - **Batched feature-store build & full-feature `train_dual.py` (`src/macro.py`, `build_feature_store.py`, `train_dual.py`):**
     - Upgrade `src/macro.py::_memoized_bar_provider(symbols=..., lookback_days=..., batch_fetcher=...)` to prefetch multi-symbol bars via `src.data.fetch_bars_batch()` (zero blind per-ticker `sleep(1)` in production; preserving monkeypatched `src.data.fetch_bars` compatibility for existing unit tests) and wire `lookback_days` through `populate_feature_store()`.
     - Update `build_feature_store.py` to resolve `active_universe.json` (falling back to `config.CORE_UNIVERSE`) + `config.HEDGE_UNIVERSE`, preserve existing `intel:*` / `news.jsonl` records on disk when hydrating/saving, and populate via batched multi-symbol fetches.
     - Update `train_dual.py` (`_resolve_training_universe()`, `_date_grid()`, `build_panel(..., universe=None)`) to train over the active universe (defaulting cleanly to `config.CORE_UNIVERSE + config.HEDGE_UNIVERSE` when `active_universe.json` is absent or unpopulated) and verify that `build_panel()` includes both FRED macro columns (`curve_10y_2y`, `cpi_yoy`, `fed_funds_rate`, etc.) and all 7 `intel:*` columns + `*_missing` indicators end-to-end.
   - **Documentation Sync (`CHANGELOG.md`):**
     - Add `SPEC-W7-07d` entry under `[Unreleased]` in `CHANGELOG.md` (zero hardcoded model names; `test_ops_docs_keep_the_goal_and_fail_closed_contracts` green).
   - **Live Wiring Call-Site (Rule #10):** `deploy/financebot.service` -> `run_bot.py --engine dual` -> `run_dual()` -> `_resolve_dual_universe()` + `StrategistConfig.from_config(core_universe=...)` + `TacticalExecutor(..., risk_policy=policy, enable_universe_hot_reload=True, sentiment_path=config.DAILY_SENTIMENT_PATH, catalyst_scanner=CatalystScanner())` -> `run_once()` (`_maybe_hot_reload_universe()`, `_evaluate_live_catalysts()` -> `allocate_offensive_catalysts()`, `process_symbol()` -> `is_trade_allowed()` + `evaluate_catalyst_exit()`); `build_feature_store.py` -> `populate_feature_store()` -> `fetch_bars_batch()`; `train_dual.py` -> `build_panel()` -> `save_registry_artifact("expected_return")`.

#### Required Offline Tests & PASS Evidence (SPEC-W7-07d)

- New `tests/test_w7_07d_discovery_sec_and_run_dual.py` covering:
  - `T3.1`: `strip_sec_xsl_prefix()` and `fetch_form4_purchases()` strip `xslF345X05/` / `xsl*/` prefixes to fetch clean raw XML (never HTML); `load_sec_cik_ontology()` accepts real SEC share-class tickers (`BRK/B`, `BF/B`, `BRK.B`, `HEI-A`) and deterministically disambiguates duplicate issuer names across distinct CIKs without crashing or dropping valid entities while preserving seed entities byte-for-byte and failing closed on conflicting duplicate tickers; `ops/intel_collector.py::collect_live_intel()` collects Form 4 insider clusters (`sec_form4` events + `intel:insider_cluster_score_14d`) and runs cost-bounded `IntelDigestor` briefs (`models/intel_digest_briefs.json`) with full exception isolation; `CatalystUniverseFilter` accepts both `$300M+` mid-caps and liquid large-caps (`$50B`, `$3T`) while still rejecting sub-`$300M`, `< $5`, illiquid, wide-spread, bond ETFs (`TLT/IEF/LQD/HYG`), and inverse ETFs.
  - `T3.2`: `fetch_bars_batch()` fetches multi-symbol batches with zero blind per-ticker `sleep(1)`, filters unfinished bars (PIT), and applies exponential backoff on HTTP 429 / rate-limit headers; `discover_us_equity_candidates()` filters active tradable US equities and excludes inverse ETFs; `curate_universe.py` discovers dynamic US equities + catalyst movers, defaults to `120` target size & `$5M/day` liquidity floor (honoring `FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE` up to `5,000` with no `32`/`50` cap), rejects hallucinated/penny/illiquid/wide-spread tickers, and preserves fail-closed behavior on broken LLM output.
  - `T3.3`: `run_bot.py::run_dual()` loads `active_universe.json`, sizes slots via `resolve_effective_slots()`, and wires `enable_universe_hot_reload=True`, `sentiment_path=config.DAILY_SENTIMENT_PATH`, and `catalyst_scanner=CatalystScanner()`; `TacticalExecutor._maybe_hot_reload_universe()` hot-reloads updated `active_universe.json`, updates `strategist.config.core_universe`, invalidates cached allocation, and updates `risk_machine.limits.max_open_positions` live without restart (and stays fail-conservative on corrupt file); `daily_sentiment.json` vetoes explicit weak entries while never blocking `reduce_only` exits; `CatalystScanner` -> `allocate_offensive_catalysts` merges catalyst targets into live pass allocation and `evaluate_catalyst_exit` triggers unclamped `reduce_only=True` exits on stop/time/thesis breach; `populate_feature_store()` / `build_feature_store.py` uses batched multi-symbol fetches with zero blind per-ticker sleeps and preserves existing `intel:*`/`news.jsonl`; `train_dual.py::build_panel()` trains over active universe symbols and includes live `intel:*` and FRED macro feature columns end-to-end.
- Targeted surgical updates to retired-cage assertions in `tests/test_w7_06c_replays.py`, `tests/test_w7_06e_alpaca_pit_history.py` (widened `$5T` market-cap ceiling), and `tests/test_w7_07b_cage_removal.py` (`run_dual()` upgraded from static `CORE_UNIVERSE` to `_resolve_dual_universe()`).
- **Targeted PASS Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_w7_07d_discovery_sec_and_run_dual.py tests/intel/test_sec_edgar.py tests/intel/test_ontology.py tests/test_w7_04_catalysts.py tests/test_universe_curator.py tests/test_universe.py tests/test_w7_06l_live_news_wiring.py tests/test_w7_06m_dashboard_news_health.py tests/test_startup_contract.py tests/test_train_dual.py tests/test_macro_connectors.py tests/test_intraday_pit.py tests/llm/test_role_migration.py tests/test_w7_07c_plumbing_and_watchdog.py tests/test_w7_07b_cage_removal.py -p no:cacheprovider -q`
- **Docs Contract Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_watchdog.py -k test_ops_docs_keep_the_goal_and_fail_closed_contracts -p no:cacheprovider -v`
- **Full Offline Suite (core files modified):** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest -m "not live_data" -p no:cacheprovider -q`
- **Mandatory Live Read-Only Verification (`AGENTS.md` Rule #8):** Real-internet read-only tests (`@pytest.mark.live_data`) for modified SEC & Alpaca connectors and `tests/test_live_news_pipeline.py` are required alongside offline unit tests (order writes 100% mocked/blocked).

---

### SPEC-W7-07d-docs — Active Documentation Sync & Contradiction Purge (Docs-Only)

**Covers:** `FBOT-02`, `FBOT-04`, `FBOT-05`, `FBOT-06`, `FBOT-10`, `FBOT-13`, `FBOT-14`.

#### Exact File Targets & Contracts

1. **Docs-only boundary (zero `.py` edits, zero `/opt/financebot` touches, `Decisions.md` / `MEMORY.md` / `MEMORY.md.bak` / archived `specs/WAVE-1..6-*.md` untouched):** edits ONLY `README.md`, `README_SIMPLE.md`, `DASHBOARD_MANUAL.md`, `Vision.md` (+ byte-identical vault mirror synced on merge to `master`), `specs/ACCEPTANCE-PROTOCOL.md`, `specs/WAVE-7-offensive-v16-profit-engine.md`, and `CHANGELOG.md` (plus the external shared session tracker `tickets_and_sessions.md`).
2. **`README.md`:**
   - Replace all four stale offline-only test claims (`L518`, `L1041`, `L1737`, `L2591`) so documentation accurately reflects the dual-layer testing standard (`AGENTS.md` Rule #8): fast offline mocked-order unit tests **plus** mandatory `@pytest.mark.live_data` real-internet read-only tests (with all order-submission/cancel endpoints 100% mocked/blocked).
   - Update Wave 4 & Wave 5 budget sections (`L603–625`, `L663–667`, `L710–746`), weekly curator section (`L1360–1382`), and environment variable reference table (`L2078–2126`) to match landed dev code (`SPEC-W7-07a`..`07d`): role-based routing references pointing to `config.py` / `src/llm/router.py` / `src/system1/client.py` / `/etc/financebot.env` (zero hardcoded active/routing/reviewer/worker model names; `BANNED_MODELS` enforced per `D-033`); owner-configurable daily AI budgets (default `$2.00/day` System 2 `<= $50.00`, `$0.25/day` System 1 `<= $25.00`); dynamic market-wide US equity discovery (`curate_universe.py`, default `120` stocks, `$5M/day` ADV floor, `25` per-sector cap, batched multi-symbol fetches with adaptive 429 backoff); `FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE` (default `500`, `1..5000`); `FINANCEBOT_SLOTS_FOLLOW_UNIVERSE` (default `true`), `offensive_paper` profile, `FINANCEBOT_VIRTUAL_EQUITY_USD`, and owner `/etc/financebot.env` override authority vs. AI lock.
3. **`README_SIMPLE.md`:**
   - Update `L421–422` (plain-English explanation of both fast offline practice tests AND real-internet read-only checks with zero trades placed) and `L450`, `L457`, `L473`, `L476–478` (replace stale `$0.50` / `$0.10` / `32 stock doors` with owner-configurable daily budgets `$2.00/day` & `$0.25/day` defaults and the active dynamic stock list).
4. **`DASHBOARD_MANUAL.md`:**
   - Update `L67` (dynamic active stock list, default `120` liquid US stocks instead of `32`), `L139` (role-based AI helpers + owner-configured daily cap, default `$2.00/day`, zero hardcoded model names), and `L440` (`pennies out of your daily cap`).
5. **`specs/ACCEPTANCE-PROTOCOL.md`:**
   - Update `L208–211` to match `SPEC-W7-07a`/`07b` (owner-configured `/etc/financebot.env` product AI budget, default `$2.00/day`, and lean review protocol per `docs/agent-guides/02-review-and-verification.md`).
6. **`specs/WAVE-7-offensive-v16-profit-engine.md` & `CHANGELOG.md`:**
   - Replace obsolete Wave 7 global rule #6 (`L84`, `"100% offline pytest"`) with the dual-layer testing standard aligned with `AGENTS.md` Rule #8; add this `SPEC-W7-07d-docs` section and `[Unreleased]` entry in `CHANGELOG.md` (zero hardcoded model names).

#### Required Verification & PASS Evidence (SPEC-W7-07d-docs)

- **Docs Contract Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_watchdog.py -k test_ops_docs_keep_the_goal_and_fail_closed_contracts -p no:cacheprovider -v`
- **Docs-Only Diff Check:** `git diff --name-only master` contains ONLY the 7 markdown files (`README.md`, `README_SIMPLE.md`, `DASHBOARD_MANUAL.md`, `Vision.md`, `specs/ACCEPTANCE-PROTOCOL.md`, `specs/WAVE-7-offensive-v16-profit-engine.md`, `CHANGELOG.md`) — zero `.py` files, zero `Decisions.md` / `MEMORY.md` edits.
- **Full-Repo All-Docs Rescan:** Automated grep across ALL active `.md` files (`AGENTS.md`, `Vision.md`, `OPERATIONS.md`, `README.md`, `README_SIMPLE.md`, `DASHBOARD_MANUAL.md`, `docs/agent-guides/01..04.md`, `specs/ACCEPTANCE-PROTOCOL.md`, `specs/WAVE-7-offensive-v16-profit-engine.md`) confirms zero active offline-only test bans, zero stale `32`/`45`/`50`/`$0.50`/`$0.10` active cages, and zero hardcoded active/routing/reviewer/worker model names in the updated docs.

---

### SPEC-W7-07d2 — Live Read-Only Test Harness Hardening, Stage 3 Live Bug Fixes & Broker/Venue Read-Only Suite

**Covers:** `FBOT-02`, `FBOT-03`, `FBOT-05`, `FBOT-06`, `FBOT-10`, `FBOT-13`, `FBOT-14`.

#### Exact File Targets & Contracts

1. **`tests/conftest.py` (Fixed First — Dual-Layer Test Harness):**
   - Keep offline isolation (`_dummy_test_credentials`, `_block_nonlocal_sockets`) intact for fast unit tests (`not live_data`).
   - Add `_load_readonly_env_file()` + `autouse` `_hydrate_live_data_env` fixture for `@pytest.mark.live_data` tests so missing environment variables are auto-hydrated read-only from `/etc/financebot.env` (never printed, never clobbering explicit env vars) and `pytest -m live_data` runs cleanly in a single command.
   - Add `is_blocked_trade_write_http(method, url)` + `autouse` `_block_live_trade_writes` fixture for `@pytest.mark.live_data` tests that physically blocks order/position writes across **three layers**: HTTP (`requests.Session.request`, `urllib.request.urlopen`, and `httpx` if installed — blocking non-read methods on Alpaca trading endpoints, Polymarket CLOB, Kalshi, and Hyperliquid `/exchange`, while allowing read-only `GET`/`HEAD`/`OPTIONS`, Hyperliquid `POST /info`, and AI inference endpoints), Alpaca SDK (`TradingClient` order/cancel/close methods), and `src.broker.Broker` (`submit_market_order`, `submit_order_intent`, `cancel_all_open_orders`), while forcing `FINANCEBOT_PAPER=true` during live tests.
2. **`src/universe.py` (Live Bug #1 — Alpaca `TXSE` Exchange Crash in `discover_us_equity_candidates`):**
   - Live Alpaca `/v2/assets` returns active US equities on `TXSE` (Texas Stock Exchange), causing `alpaca-py`'s Pydantic `AssetExchange` enum to raise validation errors and collapse discovery to `0` symbols.
   - Construct `TradingClient(..., raw_data=True)` inside `discover_us_equity_candidates()` so raw JSON asset dicts bypass brittle SDK exchange enums.
   - Update `_asset_field()` to read both `Mapping` dicts (including Alpaca's raw `"class"` alias for `"asset_class"`) and object attributes (preserving mock-object unit tests), and include `"NYSEARCA"` and `"TXSE"` in `_US_EQUITY_EXCHANGES`.
3. **`src/intel/connectors/sec_edgar.py` & `ops/intel_collector.py` (Live Bug #2 — Unbounded SEC Form 4 XML Lookback):**
   - Live SEC `submissions.recent` for large issuers contains hundreds of historical Form 4 filings (`AAPL` alone has `593`), causing `fetch_form4_purchases()` and `ops/intel_collector.py` Stage 3b to hang downloading hundreds of old XML files.
   - Add optional `since_days: float | None = None` and `max_filings: int | None = None` parameters to `fetch_form4_purchases()` that filter candidate Form `4`/`4/A` filings by `acceptanceDateTime` / `filingDate` (relative to `retrieved_at` or UTC now) and cap the number of XML fetches per CIK **before** downloading XML documents (preserving default `None` behavior for existing callers/tests).
   - Update `ops/intel_collector.py` Stage 3b to pass `since_days=30, max_filings=15, delay_seconds=0.15` (with graceful `TypeError` fallback for legacy mock `form4_fetcher` callables in unit tests) so live collection completes in seconds.
4. **`tests/test_live_venues_and_broker_readonly.py` (NEW — Mandatory Real-Internet Read-Only Verification Suite, `@pytest.mark.live_data`):**
   - Static AST zero-order guard verifying zero broker/venue order-submission or cancel calls in the test module.
   - Real-internet read-only verification covering Sessions 1, 2, and 3:
     - Session 1: live Alpaca paper account read-only checks (`Broker().get_equity()`, `is_cash_account()`, `get_account_id()`) and owner-override risk/slot policy (`resolve_risk_policy()`, `resolve_effective_slots()`).
     - Session 2: live `AccountActivitySync.sync_once()` against real Alpaca paper activities into `tmp_path` SQLite ledger, `discover_scoped_ledger_path()`, and read-only `ops/watchdog.py` dashboard/news health probes.
     - Session 3: live `discover_us_equity_candidates()` returning real active US equities (proving `TXSE` no longer crashes discovery), live `fetch_bars_batch()` multi-symbol fetch, live bounded `fetch_form4_purchases(since_days=30, max_filings=5)`, live `fetch_sec_shares_outstanding()`, and live full SEC `company_tickers.json` load via `load_sec_cik_ontology()`.
5. **Unit Regression Tests & Docs Sync (`tests/test_w7_07d_discovery_sec_and_run_dual.py`, `OPERATIONS.md`, `AGENTS.md`, `CHANGELOG.md`):**
   - Add offline unit regression tests for `conftest.py` live trade-write blocker & env-file parser, raw dict + `TXSE` + `"class"` alias in `discover_us_equity_candidates()`, and `since_days` / `max_filings` pre-fetch filtering in `fetch_form4_purchases()` and `ops/intel_collector.py`.
   - Update `OPERATIONS.md` §1 Step 2 and `AGENTS.md` Rule #8 so `tests/test_live_venues_and_broker_readonly.py` is active (no longer "planned"), and add `SPEC-W7-07d2` to `CHANGELOG.md` under `[Unreleased]` (zero hardcoded model names).

#### Required Verification & PASS Evidence (SPEC-W7-07d2)

- **Targeted Unit Tests:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_w7_07d_discovery_sec_and_run_dual.py tests/intel/test_sec_edgar.py tests/test_universe.py tests/test_w7_06l_live_news_wiring.py tests/test_watchdog.py -p no:cacheprovider -q`
- **Mandatory Real-Internet Read-Only Suites (BOTH must pass 100%, zero trades):**
  `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_live_news_pipeline.py tests/test_live_venues_and_broker_readonly.py -p no:cacheprovider -v`
- **Docs Contract Test:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_watchdog.py -k test_ops_docs_keep_the_goal_and_fail_closed_contracts -p no:cacheprovider -v`
- **Full Offline Suite (on merge to `master`):** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest -m "not live_data" -p no:cacheprovider -q`

---

### SPEC-W7-07e — Stage 4: Broad Discovery & Full Wiring for Polymarket, Kalshi & Hyperliquid (`1A`, `1B`, `2A`, `2B`, `2C`, `3` & Auto-Replays)

**Covers:** `FBOT-07`, `FBOT-08`, `FBOT-09`, `FBOT-11`, `FBOT-12`, `FBOT-13`, `FBOT-14`, `RD-09`, `RD-10`.

#### Exact File Targets & Contracts

1. **T4.1 — Expand Venue Breadth & Wire Polymarket `1B` Settlement/Costs (`ops/venues_paper_runner.py`, `src/venues/polymarket_paper.py`, `src/venues/pm_velocity_engine.py`, `src/llm/bakeoff.py`, `src/llm/digestor.py`, `src/llm/data/w4_bakeoff_snapshot.json`):**
   - **Broad discovery defaults (`ops/venues_paper_runner.py`):**
     - Raise `DEFAULT_MAX_PM_MARKETS = 150` (was `20`), `DEFAULT_MAX_KALSHI_MARKETS = 150` (was `15`), `DISCOVERY_FETCH_LIMIT_MAX = 500` (was `200`), and add `DEFAULT_HL_MIN_OI_USD = 5_000_000.0` (honoring optional owner env overrides `FINANCEBOT_MAX_PM_MARKETS`, `FINANCEBOT_MAX_KALSHI_MARKETS`, `FINANCEBOT_HL_MIN_OI_USD`, and CLI `--max-pm-markets` / `--max-kalshi-markets` / `--hl-min-oi-usd`).
     - Support bounded Gamma `offset` pagination in `discover_polymarket_markets()` (up to `max_pages=5`, fetching the next `offset` page ONLY when `len(survivors) < effective_limit` and the previous page returned at least `100` rows, preserving single-request behavior for small limits and offline fixtures).
     - Discover all liquid Hyperliquid coins (`openInterest * markPx >= min_oi_usd`, sorted by OI USD descending) via `HyperliquidReadOnlyCollector.discover_liquid_coins()` (using the single `metaAndAssetCtxs` read-only payload) when live discovery is enabled in `run_once()` / `run_hl_cycle()` (retaining `DEFAULT_COINS = ("BTC", "ETH", "SOL", "HYPE")` for offline dry-run fixtures and minimal test fakes).
   - **Live Gamma resolution poller (`src/venues/polymarket_paper.py`, `ops/venues_paper_runner.py`):**
     - Preserve strict AST purity in `src/venues/polymarket_paper.py` (ZERO `urllib.request`, ZERO write/signing/order tokens).
     - Add pure parser `parse_gamma_market_resolution(payload: Any) -> tuple[int, datetime | None] | None` in `src/venues/polymarket_paper.py`: returns `(outcome, resolved_at)` (`1` for YES won, `0` for NO won) ONLY when `closed is True` AND `outcomes` + `outcomePrices` decisively resolve (`yes_px >= 0.99 and no_px <= 0.01` -> `1`; `yes_px <= 0.01 and no_px >= 0.99` -> `0`); voided/cancelled (`["0", "0"]`), active (`closed=False`), split, or malformed payloads fail closed to `None`.
     - Add transport-injected `poll_resolved_polymarket_positions(open_market_ids: Sequence[str], *, transport: Callable[[str, float], Any], timeout: float = 15.0) -> dict[str, tuple[int, datetime | None]]` in `src/venues/polymarket_paper.py` validating every URL (`https://gamma-api.polymarket.com/markets/{quote(market_id)}`) through `validate_polymarket_url()` with per-market exception isolation.
     - Expose `poll_resolved_polymarket_positions()` in `ops/venues_paper_runner.py` (defaulting `transport` to `_default_gamma_transport`) and wire it into `run_pm_cycle()` Phase 3 (invoked automatically in live `run_once()` cycles for all open `polymarket_positions.db` positions not confirmed active-open in the current cycle's discovery response, or whenever an explicit `resolution_transport` / `poll_resolutions=True` is supplied), settling resolved open positions via `engine.on_resolution(market_id, outcome, resolved_at=...)` into `scoring.db`.
   - **Real Engine `1B` fees, buffer, AI cost, fractional Kelly & `learn_kappa_from_resolved` (`src/venues/polymarket_paper.py`, `src/venues/pm_velocity_engine.py`, `ops/venues_paper_runner.py`):**
     - Add `resolve_pm_category_taker_rate(category: str, profile: str | None = None, *, fallback_rate: float = 0.02) -> float` in `src/venues/polymarket_paper.py` (delegating to `polymarket_taker_rate_for_category()` and applying a conservative non-zero fallback rate for unmapped Gamma tags like `"other"`, while keeping `polymarket_taker_rate_for_category()` fail-closed).
     - Extend `PolymarketPaperEngine.on_book()` with optional `kappa: float | None = None` (default `None` preserving legacy Wave 6 call semantics): when `kappa` is supplied, shrinks the blind estimate probability toward observed `market_prob` (`p_shrunk = p_mkt + kappa * (p_model - p_mkt)`) before deriving the conservative bound and fractional Kelly size.
     - Extend `learn_kappa_from_resolved()` in `src/venues/pm_velocity_engine.py` to also accept `market_prob_at_entry` on `ContractScore` objects/dicts directly.
     - In `ops/venues_paper_runner.py::run_pm_cycle()`:
       - Compute `learned_kappa = learn_kappa_from_resolved(engine.scoring_ledger.all_scores(), initial_kappa=DEFAULT_KAPPA)` every cycle and persist `runner_state["pm"]["learned_kappa"]`.
       - Record real per-market AI spend (`cost_usd`) in `pm_ai_estimates_cache.json` inside `build_live_pm_blind_estimator()` and propagate `intel_cost_usd` into `blind_map` (`0.0` only for zero-cost deterministic priors).
       - Replace hardcoded `0.0` fee/buffer/intel args in `engine.on_book(...)` with real category taker fee rate (`resolve_pm_category_taker_rate(market.category)`), `buffer_bps=25.0`, real `intel_cost_usd`, fractional Kelly (`kelly_fraction=0.25`), `kappa=learned_kappa`, and `offensive_position_caps("forecast")`.
   - **Remove `tests/llm/fixtures/` runtime dependency (`src/llm/bakeoff.py`, `src/llm/digestor.py`, `src/llm/data/w4_bakeoff_snapshot.json`):**
     - Copy verified bake-off snapshot into production package data `src/llm/data/w4_bakeoff_snapshot.json` (synced to `/opt/financebot`, byte-identical to `tests/llm/fixtures/w4_bakeoff_snapshot.json`).
     - Expose `DEFAULT_BAKEOFF_SNAPSHOT_PATH` and `load_default_bakeoff_snapshot()` in `src/llm/bakeoff.py` pointing to `src/llm/data/w4_bakeoff_snapshot.json`, and update `src/llm/digestor.py` to import and use it so ZERO production code under `src/llm/bakeoff.py` or `src/llm/digestor.py` reads `tests/llm/fixtures/` at runtime.

2. **T4.2 — Wire Polymarket <-> Kalshi Arbitrage (`1A`) (`src/venues/pm_arb_scanner.py`, `src/venues/kalshi_paper.py`, `src/llm/prompts.py`, `ops/venues_paper_runner.py`):**
   - **Fix Gamma NegRisk `is_other` & exhaustive detection (`src/venues/pm_arb_scanner.py`, `ops/venues_paper_runner.py`):**
     - Add `_is_gamma_other_leg(raw: Mapping[str, Any], market_id: str = "") -> bool` detecting real Gamma catch-all legs via `negRiskOther` / `neg_risk_other`, `groupItemTitle` / `group_item_title` (`"other"`, `"other / none"`, `"other/none"`, `"none of the above"`, `"any other"`, `"other outcome"`, or leading `"other "` / trailing `"(other)"`), and legacy `market_id.strip().lower() == "other"` (never relying solely on `market_id == "other"` on numeric Gamma IDs).
     - Fix `_is_exhaustive_negrisk(raw)` to inspect both top-level `negRiskAugmented`/`neg_risk_augmented` and nested `events[0]["negRiskAugmented"]` when top-level is absent/`None`, returning `True` iff `negRisk is True` and resolved `negRiskAugmented is False`.
     - Preserve each leg's real `is_other` flag end-to-end through `_group_negrisk_partitions()`, `_enrich_negrisk_partitions()` (removing the bug that overwrote `is_other` with `member_id.lower() == "other"`), and `_coerce_negrisk_partitions()`.
     - Update `src/venues/pm_arb_scanner.py::_coerce_leg()` to respect `negRiskOther`/`neg_risk_other`/`groupItemTitle`/`group_item_title`, and add optional `require_other: bool = True` to `scan_negrisk_partition()` (keeping `True` default fail-closed for existing callers; `require_other=False` permitted only when `exhaustive=True` and `len(parsed) >= 2` for verified complete non-augmented closed Gamma partitions).
   - **Unify `RuleEquivalenceReceipt` schema (`src/venues/pm_arb_scanner.py`, `src/llm/prompts.py`):**
     - Extend `src/venues/pm_arb_scanner.py::RuleEquivalenceReceipt` with optional auditor metadata (`market_question`, `source_match`, `deadline_match`, `threshold_match`, `rationale`) and `RuleEquivalenceReceipt.from_auditor_output(...)` classmethod converting `src.llm.prompts.RuleEquivalenceReceipt` or validated `pm_rule_auditor` JSON dicts fail-closed (`auditor_match=True` and `resolution_equivalence="same"` ONLY when `equivalent is True and source_match is True and deadline_match is True and threshold_match is True`).
     - In `is_valid_equivalence()`: when all three explicit auditor match booleans (`source_match`, `deadline_match`, `threshold_match`) are `bool`, those booleans govern equivalence (no byte-identical prose required across venues); when any is `None` (legacy receipts), retain exact prose equality and reject any `False` flag.
     - Add `.to_scanner_receipt(...)` on `src/llm/prompts.py::RuleEquivalenceReceipt` producing a canonical `src.venues.pm_arb_scanner.RuleEquivalenceReceipt`.
   - **Fix Kalshi `get_candlesticks` URL (`src/venues/kalshi_paper.py`):**
     - Update `validate_kalshi_url()` and `KALSHI_ALLOWED_READ_PATHS` to allow read-only `/trade-api/v2/series/{series_ticker}/markets/{ticker}/candlesticks` (and `/series/{series_ticker}/markets/{ticker}/candlesticks`) while keeping all forbidden write segments rejected.
     - Update `KalshiPaperCollector.get_candlesticks(self, ticker: str, *, series_ticker: str | None = None, start_ts: Any = None, end_ts: Any = None, period_interval: Any = None)` to resolve `series_ticker` explicitly or from `ticker.split("-", 1)[0]` and request `/trade-api/v2/series/{series_ticker}/markets/{ticker}/candlesticks` (fixing real HTTP 404).
   - **Wire Kalshi metadata, candidate Poly<->Kalshi matching, cached `pm_rule_auditor`, opposite-side hedged legs, and real simulated `1A` paper arb PnL (`ops/venues_paper_runner.py`):**
     - Add `discover_kalshi_markets_with_meta()` preserving Kalshi `title`, `rules_primary`, `close_time`, `series_ticker`/`event_ticker` alongside `discover_kalshi_markets()` (preserving `tuple[str, ...]` return on `discover_kalshi_markets()`).
     - Add `match_polymarket_kalshi_candidates()` scoring token overlap and deadline proximity between discovered Polymarket and Kalshi markets.
     - Add cached `build_live_pm_rule_auditor()` (persisting verdicts in `models/pm_rule_auditor_cache.json` so each `(pm_id, kalshi_ticker)` pair is audited at most once through `build_pm_rule_auditor_prompt` + `validate_rule_equivalence_receipt` + `BudgetLedger(daily_limit_usd=config.LLM_DAILY_BUDGET_USD)`, failing closed to `None` on budget/API/schema error).
     - Wire matched Poly<->Kalshi pairs + cached `pm_rule_auditor` into `run_pm_cycle()` Phase 5 evaluating strictly **opposite-side hedged parity directions** only (`pmYES+kNO`: PM YES ask + `1 - Kalshi YES bid`; and `pmNO+kYES`: `1 - PM YES bid` + Kalshi YES ask — never same-side YES+YES or NO+NO!), with real Polymarket category fee + Kalshi taker fee.
     - Track deduplicated `runner_state["pm"]["arb"]["simulated_net_pnl_usd"]` across NegRisk, Cross-Venue, and Monotonicity verified opportunities (crediting simulated net PnL only on first observation of a unique arb key so repeated cycles never double-count) and export it as `engines["1A"]["net_pnl_usd"]` in `export_graduation_inputs()` (replacing hardcoded `0.0`).

3. **T4.3 — Activate Hyperliquid `2A/2B/2C` & Engine `3` Scorecard/Replays (`src/venues/hyperliquid_paper.py`, `src/venues/hl_offensive_engine.py`, `ops/venues_paper_runner.py`, `CHANGELOG.md`):**
   - **Allow-list read-only `spotMetaAndAssetCtxs` & `candleSnapshot` (`src/venues/hyperliquid_paper.py`):**
     - Extend `HYPERLIQUID_ALLOWED_INFO_TYPES` to `frozenset({"metaAndAssetCtxs", "spotMetaAndAssetCtxs", "l2Book", "fundingHistory", "candleSnapshot"})` while maintaining strict AST purity (zero forbidden import roots, zero forbidden name tokens or write/signing/order endpoints).
     - Add `HYPERLIQUID_WRAPPED_SPOT_BASE_MAP` mapping Hyperliquid wrapped spot bases (`UBTC -> BTC`, `UETH -> ETH`, `USOL -> SOL`, `UFART -> FARTCOIN`, `UPUMP -> PUMP`, `UXPL -> XPL`) plus native pairs (`HYPE -> HYPE`, `PURR -> PURR`, etc.) and `canonical_perp_base_for_spot(token_name: str) -> str`.
     - Add `HyperliquidReadOnlyCollector.discover_liquid_coins(min_oi_usd=5_000_000.0)`, `HyperliquidReadOnlyCollector.fetch_spot_market_prices()` (resolving each `meta["universe"]` entry's base/quote token indices through `meta["tokens"]`, requiring `USDC` quote, matching asset contexts strictly by `ctx["coin"] == entry["name"]`, and canonicalizing wrapped bases so `@142` `UBTC/USDC`, `@151` `UETH/USDC`, `@156` `USOL/USDC`, `@107` `HYPE/USDC` resolve exact live spot prices), and `HyperliquidReadOnlyCollector.fetch_candles(coin, interval="1d", start_ms=..., end_ms=...)` sending the documented nested `{"type": "candleSnapshot", "req": {...}}` payload.
     - Update `_spot_pair_metadata` / `_spot_asset_registry` / `select_spot_perp_universe` in `src/venues/hyperliquid_paper.py` and `plan_carry_entry()` in `src/venues/hl_offensive_engine.py` to recognize real Hyperliquid wrapped spot pairs (`UBTC/USDC`, `UETH/USDC`, `USOL/USDC`, `HYPE/USDC`, and raw `[spotMeta, spotAssetCtxs]` payloads) while preserving fail-closed mismatch rejection.
   - **True `2A` spot-perp basis, live `2B` candles/`tsmom_contexts`, and real stateful `2C` shadow episodes (`src/venues/hl_offensive_engine.py`, `ops/venues_paper_runner.py`):**
     - Add pure helper `build_tsmom_context_from_candles(candles, *, spread_bps=2.0, oi_zscore_14d=None, gpr_shock_z=None) -> dict[str, Any] | None` in `src/venues/hl_offensive_engine.py` computing real `r_20`, `r_60`, `sigma_ann`, `atr_bps`, and `bars` from `>= 61` daily candles (failing closed to `None` on insufficient or invalid data).
     - In `ops/venues_paper_runner.py::run_hl_cycle()`:
       - Fetch real spot prices via `fetch_spot_market_prices()` for true `2A` spot-perp basis; skip `2A` carry entry when a coin lacks a real observed spot market and defer non-liquidation exits when live spot is unavailable (never faking `spot_price = mark`).
       - When `tsmom_contexts` is not explicitly supplied by caller and collector supports `fetch_candles`, fetch `1d` candles and build live `tsmom_contexts` every cycle across all active liquid Hyperliquid perps (`OI >= $5M`), passing `allowed_coins=active_coins` into `engine.plan_tsmom_entry(...)` so `2B` (`tsmom_checked > 0`) runs live across the full liquid universe.
       - Run a real stateful `2C` shadow alt-carry episode lifecycle in `runner_state["hl"]["open_shadow_2c_by_coin"]` (`coin not in HYPERLIQUID_NATIVE_SPOT_BASES`, `live_eligible=False`, `live_weight=0.0`, leverage `<= 1.25x` isolated), accruing strictly newer funding, tracking real mark-to-market drawdown and stop multiple, and persisting `ShadowCarryEpisode` via `engine.record_shadow_episode(...)` ONLY upon a real exit trigger with `entry_ts < exit_ts` (never fabricating instant zero-valued episodes).
   - **Auto-discover `artifacts/research/W7-replays-*.json` & real Engine `3` Alpaca paper ledger metrics (`ops/venues_paper_runner.py`):**
     - In `export_graduation_inputs()`, when `replays_json is None`, auto-discover `W7-replays-*.json` and `W7-replays.json` under `models.parent / "artifacts" / "research"` (merging verified real-market sections for `2B` / `hl_tsmom` and `3` / `alpaca_catalyst` with `real_market_history` + `real_market_verified is True` strictly taking priority over synthetic fixtures, never letting synthetic fixtures overwrite verified replays).
     - Compute real Engine `3` graduation metrics strictly read-only from the discovered Alpaca paper ledger (`by_key["account_ledger_paper"]` via `AccountingLedger.open_readonly(path)`): real `live_paper_round_trips` (non-carry `FILL` sell transactions), real `slippage_bps` (`evidence.slippage_bps_p95`, remaining `None` when no arrival reference prices exist), and real `net_pnl_usd` (`float(evidence.trading_pnl)`, strictly excluding passive `SGOV` carry), failing closed to `0 / None / 0.0` only when no valid Alpaca paper ledger exists.
   - **Permanent Real-Internet Read-Only Verification (`tests/test_live_venues_and_broker_readonly.py`):**
     - Extend `tests/test_live_venues_and_broker_readonly.py` (strictly `@pytest.mark.live_data`, AST zero-order guard intact, all writes confined to `tmp_path`, zero trades placed) with permanent Stage 4 live tests covering:
       1. Polymarket 150-market discovery + live CLOB book + NegRisk checks + real closed-market resolution settlement into `tmp_path/scoring.db` + `learn_kappa_from_resolved`.
       2. Kalshi 150-market discovery + live orderbook snapshot + live series candlesticks HTTP 200 + live Poly<->Kalshi candidate matcher.
       3. Hyperliquid `$5M+` OI discovery + wrapped spot prices (`BTC`/`ETH`/`SOL`/`HYPE`) + live snapshots + live funding history + live daily candles/TSMOM context + full `run_hl_cycle()` into `tmp_path/hl_paper.db` (`2A`/`2B`/`2C`).
       4. End-to-end live `run_once()` + Engine `3` read-only synced Alpaca paper-ledger export inside `export_graduation_inputs()` (proving real `live_paper_round_trips` / `slippage_bps` / trading-only `net_pnl_usd` rather than an empty fallback).
       5. Live capped OpenRouter AI test (`$0.05` throwaway budget ledger in `tmp_path`) verifying BOTH `build_live_pm_blind_estimator()` (recorded `cost_usd`, zero odds leakage) AND `build_live_pm_rule_auditor()` -> `RuleEquivalenceReceipt.from_auditor_output()` + cache files.
   - **Documentation Sync (`CHANGELOG.md`):**
     - Add `SPEC-W7-07e` entry under `[Unreleased]` above `SPEC-W7-07d2` in `CHANGELOG.md` (zero hardcoded model names; `test_ops_docs_keep_the_goal_and_fail_closed_contracts` green).
   - **Live Wiring Call-Site (Rule #10):** `deploy/financebot-venues-runner.service` -> `ops/venues_paper_runner.py --loop` -> `run_once()` -> `discover_polymarket_markets(limit=150)` + `discover_kalshi_markets_with_meta(limit=150)` + `HyperliquidReadOnlyCollector.discover_liquid_coins(min_oi_usd=5_000_000.0)` -> `run_hl_cycle()` (real `fetch_spot_market_prices()` for `2A`, live `fetch_candles()` + `build_tsmom_context_from_candles()` for `2B`, stateful `record_shadow_episode()` for `2C`) + `run_pm_cycle()` (`poll_resolved_polymarket_positions()` -> `on_resolution()`, real category fees + `buffer_bps=25.0` + `intel_cost_usd` + `learn_kappa_from_resolved()` for `1B`, `match_polymarket_kalshi_candidates()` + cached `build_live_pm_rule_auditor()` + `RuleEquivalenceReceipt.from_auditor_output()` + opposite-side hedged legs + simulated `1A` net PnL) -> `export_graduation_inputs()` (auto-discovered `W7-replays-*.json` + read-only `AccountingLedger.open_readonly()` Engine `3` metrics).

#### Required Verification & PASS Evidence (SPEC-W7-07e — Dual-Layer Mandatory)

- **Layer 1 — Targeted Offline Unit/Regression Tests:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_w7_07e_venues_broad_wiring.py tests/test_w7_06b_venues_runner.py tests/venues/test_polymarket_paper_and_safety.py tests/venues/test_hyperliquid_paper_and_safety.py tests/venues/test_w7_02_pm_velocity.py tests/venues/test_w7_03_hl_offensive.py tests/llm/test_w7_05_llm_offense.py tests/llm/test_role_migration.py tests/test_w7_06g_dashboard_v16.py -p no:cacheprovider -q`
- **Layer 2 — Mandatory Real-Internet Read-Only Suites (BOTH must pass 100%, zero trades, zero leaked `*.db` files):** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_live_news_pipeline.py tests/test_live_venues_and_broker_readonly.py -p no:cacheprovider -v`
- **Docs Contract Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_watchdog.py -k test_ops_docs_keep_the_goal_and_fail_closed_contracts -p no:cacheprovider -v`
- **Production Snapshot Byte-Identity Check:** `cmp -s tests/llm/fixtures/w4_bakeoff_snapshot.json src/llm/data/w4_bakeoff_snapshot.json && echo IDENTICAL`
- **Full Offline Suite (on merge to `master`):** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest -m "not live_data" -p no:cacheprovider -q`

---

### SPEC-W7-07f — Stage 5: System 1 Fast Trade Checker, Catalyst Verdicts, Capital Router & Clean AGY Subprocess Handling (Tickets `T5.1` & `T5.2`)

**Covers:** `FBOT-02`, `FBOT-03`, `FBOT-04`, `FBOT-06`, `FBOT-07`, `FBOT-12`, `FBOT-13`, `FBOT-14`, `D-033`, `D-034`.

#### Exact File Targets & Contracts

1. **T5.1 — Wire System 1 Fast Trade Checker & Catalyst Verdicts into `run_dual()` + Fix Pre-Existing Test (`src/system1/client.py`, `src/system1/triggers.py`, `src/system1/calibration.py`, `src/system1/sizing_gate.py`, `src/system1/rubrics.py`, `src/system1/__init__.py`, `run_bot.py`, `src/tactical_executor.py`, `tests/system1/test_client_ledger_killswitch.py`, `tests/test_w7_07f_stage5_system1_router_agy.py`):**
   - **API Key Resolution (`src/system1/client.py`):**
     - Confirm `resolve_openrouter_api_key()` checks `OPENROUTER_API_KEY` first, then the configured fallback environment variable (`config.LLM_API_KEY_ENV`), and finally explicit `OPENAI_API_KEY` fallback before failing closed with `SystemOneError` (never leaking secret values in exceptions or logs).
   - **Stateful Event-Driven Trigger Controller (`src/system1/triggers.py` & `src/system1/__init__.py`):**
     - Add `TriggerController` wrapping the pure deterministic `collect_triggers()` helper, owning bounded `last_run`, `last_seen_event_ids`, and `recent_call_timestamps` (pruned to 24h), enforcing `max_calls_per_symbol_per_hour` and `max_calls_per_day`, reading optional PIT-safe gate-passed events from a feature/intel store or loader, and extracting `candidate_edges` from `EdgeBreakdown` when present.
     - Implement `__call__(**context)` and `collect_triggers(**context)` so `TriggerController` plugs directly into `SystemOneEntryGate(triggers_provider=...)` while preserving the strict zero-polling invariant (no material event, no threshold crossing, and no thesis invalidation -> empty triggers -> zero model calls).
   - **Read-Only Reliability Calibrator (`src/system1/calibration.py`, `src/system1/sizing_gate.py`, `src/system1/__init__.py`):**
     - Add `ReliabilityCalibrator` wrapping read-only calibration store loading (`load_calibration_samples`), `evaluate_calibration()`, `passes_calibration_gate()`, `calibration_status_counts()`, and `compute_entry_size_multiplier()`.
     - Strict fail-closed invariant: missing/empty/unpassing/stale calibration stores lock `entry_size_multiplier()` at `1.0x`, exits are unconditionally `1.0x`, and no store file is ever created on read.
   - **Entry Gate & Catalyst Verdict Seam (`src/system1/rubrics.py`):**
     - Extend `SystemOneEntryGate.__init__()` with optional `calibrator: object | None = None` (100% backwards-compatible).
     - Add `SystemOneEntryGate.evaluate_catalyst(*, rubric_id, state, event_id=None, now=None) -> RubricVerdict | None`: checks `kill_switch` first (failing closed to `abstain` with zero network calls when engaged), caches verdicts in-memory by `(rubric_id, event_id)` when `event_id` is non-empty so repeated trading passes never re-spend AI budget on the same SEC 8-K filing, and delegates to `evaluate_rubric()` (collapsing all client/rate-limit/budget/drift errors cleanly to `abstain`, zero raises).
     - Add `SystemOneEntryGate.entry_size_multiplier(verdict, *, now, is_exit=False) -> float` delegating to `self.calibrator.entry_size_multiplier(...)` when `action == "allow"` and `is_exit is False`, otherwise returning `1.0`.
   - **Production Factory & `run_dual()` Wiring (`run_bot.py`):**
     - Add reusable `build_system1_gate(...) -> SystemOneEntryGate | None` controlled by `FINANCEBOT_SYSTEM1_ENABLED` (`config.SYSTEM1_ENABLED`, default `False`).
     - When disabled, return `None` with zero DB creation and zero API calls.
     - When enabled, assemble `SystemOneBudgetLedger`, `SystemOneKillSwitch`, `SystemOneClient`, `TriggerController`, and `ReliabilityCalibrator` into `SystemOneEntryGate`, wrapped in exception isolation so ledger/init errors log a sanitized warning and fail closed (`None`) without crashing `run_dual()`.
     - Wire `system1_gate=build_system1_gate(feature_store=feature_store)` directly into `TacticalExecutor(..., system1_gate=system1_gate)` inside `run_bot.py::run_dual()`.
   - **Stage 3 Option-1 Catalyst Verdict Handoff (`src/tactical_executor.py`):**
     - In `_read_catalyst_inputs()`, select `url` when present in `events` (checked via `PRAGMA table_info(events)` for backwards compatibility with minimal test schemas) and retain `event_time`, `title`, `body`, and `url` per row.
     - When `self.system1_gate is not None` and `bool(getattr(config, "SYSTEM1_ENABLED", False))`:
       - For S2 PEAD (SEC 8-K Item `2.02`) payloads without a pre-populated `s1_verdict`, evaluate live System 1 `catalyst_direction` verdict via `self.system1_gate.evaluate_catalyst(...)` and attach it to `_pead["s1_verdict"]` with explicit structured logging (`[executor] catalyst pead <SYM>: system1 verdict ...`).
       - For S3 Material 8-K (Items `1.01`/`2.01`/`5.02`) payloads without a pre-populated `s1_verdict`, evaluate live System 1 `catalyst_authenticity` verdict (passing `event_id`, `source_url`, `event_time`, `available_at`, `symbol`, `items`, `title`, `body`, `digest`) via `self.system1_gate.evaluate_catalyst(...)` and attach it to `_material["s1_verdict"]` with explicit structured logging (`[executor] catalyst material_8k <SYM>: system1 verdict ...`).
     - When System 1 is disabled, halted, rate-limited, drifted, missing evidence, or unavailable, continue failing closed with an explicit log (logging exception type only, never secret-bearing messages) and never crashing trades.
   - **Pre-Existing Isolation Conflict Fix (`tests/system1/test_client_ledger_killswitch.py`):**
     - Fix `test_config_system1_defaults_and_fail_closed_guards` so it passes cleanly alongside `tests/conftest.py`'s `_isolated_runtime_state` `SYSTEM1_LEDGER_PATH` isolation without weakening `tests/conftest.py`, while still verifying the exact real default `"models/system1_budget_ledger.db"` on clean `config` reload.

2. **T5.2 — `AgyClient` Executable Fast-Check & `CapitalRouter` Wired into `ops/venues_paper_runner.py` (`src/llm/agy_client.py`, `src/capital_router.py`, `src/venues/hl_offensive_engine.py`, `ops/venues_paper_runner.py`, `tests/test_w7_07f_stage5_system1_router_agy.py`):**
   - **`AgyClient` Permission/Executable Fast-Check (`src/llm/agy_client.py`):**
     - Before creating temp schema files or invoking `subprocess.run` (when using the real default runner, preserving injected test-double `runner` callables unchanged), validate the configured binary via `shutil.which` (for bare command names) and `os.path.isfile` + `os.access(..., os.X_OK)` (for both explicit paths and resolved PATH entries).
     - Fail fast with `AgyClientError(..., retryable=True)` ("agy binary not found" / "agy binary not executable") so non-root `User=financebot` never spawns doomed `/root` subprocesses.
   - **Live `CapitalRouter` Wiring in Paper Venue Runner (`ops/venues_paper_runner.py`, `src/venues/hl_offensive_engine.py` & `src/capital_router.py`):**
     - Add `resolve_venue_capital_allocation(...)` in `ops/venues_paper_runner.py` that discovers paper equity (explicit `equity_usd` override -> owner `FINANCEBOT_VIRTUAL_EQUITY_USD` -> read-only synced Alpaca paper ledger `equity_basis` via `AccountingLedger.open_readonly()` -> `portfolio_state.json` / `risk_state.json` / `bot_state.json` -> read-only live Alpaca equity when available -> transparent baseline paper bankroll `PM_EQUITY_USD + HL_CAPITAL_USD` in empty offline sandboxes), gathers real observed sleeve drawdowns / tilts / capacities / regime throttle, and invokes `src.capital_router.allocate_capital(...)` directly (zero hardcoded placeholder weights; fail closed on invalid equity or corrupt router inputs).
     - Feed dynamically routed bankrolls from `CapitalAllocation.allocations_usd` into `run_hl_cycle()` (`hl_capital_usd` = `hl_carry + hl_tsmom`, `carry_notional_usd` bounded by `hl_carry`, `hl_tsmom_capital_usd` = `hl_tsmom`), `run_pm_cycle()` (`pm_equity_usd` = `polymarket`, `pm_requested_notional_usd` bounded by `polymarket`), and `export_graduation_inputs()` (`capital_2a` from routed `hl_carry` allocation when positive). Demoted `$0.0` sleeves pass `$0.0` through (`HlOffensivePaperEngine` accepts non-negative `hl_capital_usd >= 0.0`, still rejecting negative values) and open zero new entries rather than reverting to static defaults.
     - Persist the full live allocation snapshot (`equity_usd`, `equity_source`, `tier`, `weights`, `allocations_usd`, `venue_totals`, `demoted_sleeves`, `regime_throttle`, `alpaca_paper_active`, `alpaca_live_active`, `sgov_idle_cash_enabled`, `computed_at`) cleanly into `venues_runner_state.json` (`state["capital_allocation"]`), `graduation_inputs.json` (`document["capital_allocation"]`), and the `run_once()` return dict, preserving full compatibility with `ops/graduation_gate.py::load_inputs_document()`.

3. **Mandatory Permanent Real-Internet Read-Only Verification (`tests/test_live_venues_and_broker_readonly.py`):**
   - Extend `tests/test_live_venues_and_broker_readonly.py` (`@pytest.mark.live_data`, AST zero-order guard intact, all DBs/files confined to `tmp_path`, throwaway `$0.05` max daily spend cap, zero broker/venue orders submitted) with four permanent Stage 5 live tests:
     1. `test_live_session5_system1_decisions_api_ledger_and_killswitch` — hits real `https://openrouter.ai/api/alpha/decisions` via `SystemOneClient` with `/etc/financebot.env` credentials and `$0.05`-capped `tmp_path/system1_budget_ledger.db`; asserts HTTP 200 protocol-valid 3-way choice response, finite `choice_probabilities` summing to ~1.0, real usage cost recorded in SQLite ledger, kill-switch unengaged, and zero secret leakage.
     2. `test_live_session5_tactical_executor_system1_gate_and_catalysts_readonly` — constructs the real production System 1 gate via `run_bot.build_system1_gate(...)` backed by a `$0.05`-capped `tmp_path` ledger/kill-switch; feeds real live read-only Alpaca market snapshots and real live SEC EDGAR 8-K filings through `TacticalExecutor`'s real System 1 entry gate and `_read_catalyst_inputs()` S2 PEAD / S3 Material 8-K verdict path; asserts live verdicts evaluate and log cleanly, fail closed when disabled/halted, leave zero files outside `tmp_path`, and submit zero orders.
     3. `test_live_session5_capital_router_wired_in_venues_runner` — runs a bounded live read-only `ops/venues_paper_runner.py::run_once()` cycle into `tmp_path` consuming real live synced Alpaca equity/ledger plus real live Polymarket/Kalshi/Hyperliquid snapshots; asserts `allocate_capital()` ran live, weights sum to `1.0` respecting `VENUE_CAPS`, dynamically sized venue bankrolls, and persisted the allocation snapshot into `tmp_path/venues_runner_state.json` and `tmp_path/graduation_inputs.json`.
     4. `test_live_session5_agy_client_permission_fastcheck` — verifies against the real Linux filesystem (`tmp_path` non-executable/missing file vs real executable) that `AgyClient` fails fast cleanly via `os.access` without spawning a doomed subprocess when the binary is unreadable or non-executable.

4. **Documentation Sync (`CHANGELOG.md`):**
   - Add `SPEC-W7-07f` entry under `[Unreleased]` above `SPEC-W7-07e` in `CHANGELOG.md` (zero hardcoded active/routing/reviewer/worker model names; `test_ops_docs_keep_the_goal_and_fail_closed_contracts` green).

5. **Live Wiring Call-Site (Rule #10):**
   - `deploy/financebot.service` -> `run_bot.py --engine dual` -> `run_dual()` -> `build_system1_gate(feature_store=feature_store)` -> `TacticalExecutor(system1_gate=...)` -> `process_symbol()` entry gate + `_read_catalyst_inputs()` S2 PEAD (`catalyst_direction`) / S3 Material 8-K (`catalyst_authenticity`) live verdicts.
   - `deploy/financebot-venues-runner.service` -> `ops/venues_paper_runner.py --loop` -> `run_once()` -> `resolve_venue_capital_allocation()` -> `src.capital_router.allocate_capital()` -> `run_hl_cycle()` + `run_pm_cycle()` + `export_graduation_inputs()` (`venues_runner_state.json` + `graduation_inputs.json`).
   - `src/llm/router.py` -> `src/llm/agy_client.py::AgyClient.chat()` -> `_check_executable()` (`shutil.which` + `os.access(..., os.X_OK)` before `subprocess.run`).

#### Required Verification & PASS Evidence (SPEC-W7-07f — Dual-Layer Mandatory)

- **Layer 1 — Targeted Offline Unit/Regression Tests:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_w7_07f_stage5_system1_router_agy.py tests/system1/ tests/llm/test_router_and_clients.py tests/test_w7_06_tournament_and_router.py tests/test_w7_06b_venues_runner.py tests/test_w7_07e_venues_broad_wiring.py tests/test_w7_07d_discovery_sec_and_run_dual.py tests/test_w7_06i_curator_and_dashboard_health.py -p no:cacheprovider -q`
- **Layer 2 — Mandatory Real-Internet Read-Only Suites (BOTH must pass 100%, zero trades, zero leaked `*.db` files):** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_live_news_pipeline.py tests/test_live_venues_and_broker_readonly.py -p no:cacheprovider -v`
- **Docs Contract Command:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_watchdog.py -k test_ops_docs_keep_the_goal_and_fail_closed_contracts -p no:cacheprovider -v`
- **Full Offline Suite (on merge to `master`):** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest -m "not live_data" -p no:cacheprovider -q`

---

### SPEC-W7-07g — Stage 6: Complete Real-Internet Read-Only Verification Audit, Connector Fix, Docs Sync & Pre-Deploy Readiness Gate (Tickets `T6.1` & `T6.2`)

**Covers:** `FBOT-02`, `FBOT-03`, `FBOT-04`, `FBOT-05`, `FBOT-06`, `FBOT-07`, `FBOT-10`, `FBOT-11`, `FBOT-12`, `FBOT-13`, `FBOT-14`, `RD-09`, `RD-10`, `D-032`, `D-033`, `D-034`, `D-035`, `D-037`.

#### Exact File Targets & Contracts

1. **T6.1 — Real-Internet Read-Only Test Suite Coverage Audit, Live Bug Fix & Gap Closure (`src/intel/connectors/polymarket.py`, `tests/intel/test_polymarket_kalshi.py`, `tests/test_live_news_pipeline.py`, `tests/test_live_venues_and_broker_readonly.py`):**
   - **Real Live Bug Fix — Polymarket/Kalshi Connector Default HTTP Headers (`src/intel/connectors/polymarket.py`):**
     - `_default_http_get(url: str) -> bytes` previously called bare `urllib.request.urlopen(url, timeout=30)` with Python's default `Python-urllib/*` User-Agent, which triggers HTTP `403 Forbidden` on real `https://clob.polymarket.com/prices-history` (also imported and shared by `src/intel/connectors/kalshi.py`).
     - Update `_default_http_get(url: str) -> bytes` to construct an explicit `urllib.request.Request(url, headers={"User-Agent": "financeBot/1.0 (read-only)", "Accept": "application/json"}, method="GET")` before `urllib.request.urlopen(req, timeout=30)` (read-only `GET` only, preserving `_validate_outbound_url` enforcement and injected `http_get` seam).
     - Add an offline unit test in `tests/intel/test_polymarket_kalshi.py` verifying `_default_http_get` sends explicit `User-Agent` and `Accept: application/json` headers over `GET` without touching the network.
   - **Close ALL Real-Internet Read-Only Coverage Gaps Across the 7 Required Categories (`tests/test_live_news_pipeline.py`, `tests/test_live_venues_and_broker_readonly.py`):**
     - **AST Zero-Order Guard Expansion (`tests/test_live_venues_and_broker_readonly.py`):** extend `test_static_ast_zero_order_writes_in_live_suite()` to scan **BOTH** `tests/test_live_venues_and_broker_readonly.py` AND `tests/test_live_news_pipeline.py` so every live-data test file is statically proven to contain zero broker/venue order-submission or cancel calls.
     - **All 8 `FRED_SERIES` Live Verification (`tests/test_live_news_pipeline.py`):** expand `test_live_fred_macro_returns_real_series()` so `FredConnector` fetches **ALL 8** series in `config.FRED_SERIES` (`DGS3MO`, `DGS2`, `DGS5`, `DGS10`, `DFII10`, `BAMLH0A0HYM2`, `CPIAUCSL`, `FEDFUNDS`) over a 120-day window (covering monthly `CPIAUCSL` and `FEDFUNDS` as well as daily yields/spreads), asserting `len(config.FRED_SERIES) == 8`, `fred.result.errors == []`, and `>= 1` finite observation returned for EVERY SINGLE ONE of the 8 series.
     - **Polymarket CLOB `/prices-history` & `/fee-rate` Live Verification (`tests/test_live_venues_and_broker_readonly.py`):** add permanent `@pytest.mark.live_data` test `test_live_session6_polymarket_prices_history_and_fee_rate()`:
       - Discovers live active Polymarket markets via `ops.venues_paper_runner.discover_polymarket_markets(limit=10, now=now)`.
       - Calls `src.intel.connectors.polymarket.fetch_prices_history(token_id=..., start=now - timedelta(days=3), end=now, fidelity_minutes=60, delay=0.0, sleeper=lambda _: None, retrieved_at=now)` using the **real default transport** (ZERO mocked/overridden `http_get`!) across up to the first 5 discovered tokens until real price history points are returned; asserts `len(res.points) > 0`, `len(res.events) == len(res.points)`, `res.errors == ()`, and every probability is finite in `[0.0, 1.0]`.
       - Validates `https://clob.polymarket.com/fee-rate?token_id=<yes_token_id>` via `validate_polymarket_url()` and fetches it read-only via `ops.venues_paper_runner._default_pm_transport(url, 15.0)`; asserts a JSON mapping containing finite non-negative numeric `base_fee`.
     - **Live OpenRouter `sentiment` & `curator` Verification (`tests/test_live_venues_and_broker_readonly.py`):** add permanent `@pytest.mark.live_data` test `test_live_session6_openrouter_sentiment_and_curator_capped(tmp_path)`:
       - Collects real live headlines into `tmp_path` via `ops.intel_collector.collect_live_intel(feature_store_dir=tmp_path / "fs", models_dir=tmp_path / "models", symbols=["AAPL", "MSFT", "NVDA", "SPY", "QQQ"], gdelt_queries=("Federal Reserve",), fred_series=("DGS10",))` (zero writes outside `tmp_path`).
       - Constructs a throwaway `$0.05`-capped `LLMService` via `build_default_llm_service(ledger_path=tmp_path / "llm_budget_ledger.db", daily_budget_usd=Decimal("0.05"), agy_enabled=False)`.
       - Calls real `generate_sentiment.generate(universe=["AAPL", "SPY"], out_path=str(tmp_path / "daily_sentiment.json"), llm_service=svc, news_jsonl_path=str(tmp_path / "fs" / "live_headlines.jsonl"), require_news=True, allow_live_news_fetch=False)`; asserts valid scores in `[0.0, 10.0]` for the requested symbols, non-empty summaries, and atomic file creation inside `tmp_path`.
       - Calls real `curate_universe.curate(target_size=10, dry_run=True, llm_service=svc, news_jsonl_path=str(tmp_path / "fs" / "live_headlines.jsonl"), require_news=True, candidates=["AAPL", "MSFT", "NVDA", "SPY", "QQQ", "AMZN", "JPM", "XOM", "GLD", "UNH", "HD", "PG", "KO", "COST", "TLT"])`; asserts `len(result["pool"]) >= 8`, `"BTC/USD"` and `"ETH/USD"` present, non-empty `rationale`, zero writes to production `active_universe.json` or `models/universe_rationale.json`, real SQLite ledger spend `< $0.05`, and zero OpenRouter API key leakage in outputs or ledger bytes.
     - **End-to-End Rule #10 Live Wiring, Dual-Latch & Systemd Read-Only Audit (`tests/test_live_venues_and_broker_readonly.py`):** add permanent `@pytest.mark.live_data` test `test_live_session6_rule10_wiring_dual_latch_and_systemd_readonly()`:
       - Verifies `FINANCEBOT_PAPER=true` (`config.PAPER is True`), zero `FINANCEBOT_LIVE_*_ARMED=true` active latches, and `src.venues.live.verify_live_arm(engine_id, venue)` returns `armed=False` (`DISARMED`) for every engine/venue pair (`("1A", "polymarket")`, `("1B", "polymarket")`, `("1A", "kalshi")`, `("2A", "hyperliquid")`, `("2B", "hyperliquid")`, `("2C", "hyperliquid")`, `("3", "alpaca")`) against real repo `models/live_arm` (read-only).
       - Executes `systemd-analyze verify deploy/*.service deploy/*.timer` and asserts exit code `0`.
       - Verifies Rule #10 live wiring across `deploy/*.service` (`financebot.service` invokes `run_bot.py --engine dual` with `FINANCEBOT_PAPER=true` and `OnFailure=`; `financebot-venues-runner.service` invokes `ops/venues_paper_runner.py --loop` with `FINANCEBOT_PAPER=true`; `financebot-intel.service` invokes `ops/intel_collector.py --once`; `financebot-watchdog.service` invokes `ops/watchdog.py --once` with venues/news/dashboard checks enabled; `financebot-dashboard.service` launches `dashboard_v16.py` with `ProtectSystem=strict`; `financebot-curate.service` and `financebot-sentiment.service` include `OnFailure=financebot-alert@%n.service`).
       - Verifies zero leaked `*.db` files in the repo root directory.
     - **Confirm Remaining Categories Intact:** Alpaca (`get_all_assets()` + `TXSE`, batched `StockBarsRequest`, `Broker.get_market_snapshots()`, read-only `AccountActivitySync`), SEC Form 4 XML + `company_tickers.json` + SEC 8-K + GDELT Context 2.0 + GPR `.xls` + Policy RSS, Kalshi v2/v3 `/markets` + `/orderbook` + `/series/{s}/markets/{m}/candlesticks`, Hyperliquid `/info` (`metaAndAssetCtxs`, `spotMetaAndAssetCtxs`, `l2Book`, `fundingHistory`, `candleSnapshot` -> `tsmom_contexts`, `run_hl_cycle` `2A`/`2B`/`2C`), and capped AI (`IntelDigestor`, `pm_forecaster`, `pm_rule_auditor`, `SystemOneClient` + `TacticalExecutor`) all remain 100% live and passing.

2. **T6.2 — Active Docs Sync to Final Landed Dev State (`OPERATIONS.md`, `README.md`, `README_SIMPLE.md`, `CHANGELOG.md`):**
   - **Zero hardcoded active/routing/reviewer/worker model names** in any edited section of `OPERATIONS.md`, `README.md`, `README_SIMPLE.md`, `CHANGELOG.md`, or this spec (role-based references only; `BANNED_MODELS` enforced per `D-033`).
   - **`OPERATIONS.md`:**
     - Confirm §1 Step 2 of the Real 5-Step Deploy Gate cleanly lists BOTH `tests/test_live_news_pipeline.py` and `tests/test_live_venues_and_broker_readonly.py` with zero stale "planned" wording.
     - Remove the stale `planned` qualifier from `OPERATIONS.md` §8 (`tests/test_live_venues_and_broker_readonly.py` is active and passing).
     - Document Stages 1–6 (`SPEC-W7-07a` through `SPEC-W7-07g`) landed dev status concisely (noting `/opt/financebot` remains untouched on its verified live build with `FINANCEBOT_PAPER=true` and Dual-Latch `DISARMED` pending explicit owner deploy authorization).
   - **`README.md`:**
     - Add a concise summary under Wave 7 reflecting all 6 landed dev stages (`SPEC-W7-07a`..`SPEC-W7-07g`): unlocked owner `/etc/financebot.env` cages, dynamic market-wide US stock discovery, fixed `news.jsonl` merge + live scoped ledger `SGOV` sweep + hardened watchdog, broad Polymarket/Kalshi/Hyperliquid wiring (`1A`/`1B`/`2A`/`2B`/`2C`/`3`), System 1 fast checker + S2/S3 catalyst verdicts + live capital router + `AgyClient` fast-check, mandatory dual-layer offline + real-internet read-only test suite (`tests/test_live_news_pipeline.py` + `tests/test_live_venues_and_broker_readonly.py`), and `$0` real money behind Dual-Latch while `/opt/financebot` waits for owner-authorized deploy.
     - Preserve every contract assertion required by `tests/test_watchdog.py::test_ops_docs_keep_the_goal_and_fail_closed_contracts`.
   - **`README_SIMPLE.md`:**
     - Update the Wave 7 summary and testing section in plain English to reflect all 6 landed dev stages (dynamic market-wide stock list, owner-configured daily AI budgets `$2.00/day` + `$0.25/day` defaults instead of stale `$0.15/day`, live Polymarket/Kalshi/Hyperliquid practice engines, System 1 fast checker, live capital router, Real 5-Step Deploy Gate with both fast offline tests and real-internet read-only checks placing zero trades, and `$0` real money behind Dual-Latch).
     - Preserve every contract assertion required by `tests/test_watchdog.py::test_ops_docs_keep_the_goal_and_fail_closed_contracts` (`per-order cap`, `How changes are tested before the robot is trusted`, `profitability is unproven`, `leak-free walk-forward`, `next-bar causal replay`, `paper evidence`, and no `can only ever lose pennies`).
   - **`CHANGELOG.md`:**
     - Add `SPEC-W7-07g` cleanly above `SPEC-W7-07f` under `[Unreleased]` (zero hardcoded active/routing/reviewer/worker model names).

3. **Live Wiring Call-Site (Rule #10):**
   - `src/intel/connectors/polymarket.py::_default_http_get()` -> `fetch_prices_history()` & `src/intel/connectors/kalshi.py::fetch_candlesticks()` (live read-only backfill connectors).
   - All production entrypoints (`deploy/financebot.service` -> `run_bot.py --engine dual`, `deploy/financebot-venues-runner.service` -> `ops/venues_paper_runner.py --loop`, `deploy/financebot-intel.service` -> `ops/intel_collector.py --once`, `deploy/financebot-watchdog.service` -> `ops/watchdog.py --once`, `deploy/financebot-dashboard.service` -> `dashboard_v16.py`, `deploy/financebot-curate.service` -> `curate_universe.py`, `deploy/financebot-sentiment.service` -> `generate_sentiment.py`) verified live-wired, `systemd-analyze verify` clean (`exit 0`), and `DISARMED` (`FINANCEBOT_PAPER=true`).

#### Required Verification & PASS Evidence (SPEC-W7-07g — Dual-Layer + Systemd + Docs Mandatory)

- **Layer 1 — Targeted Offline Unit/Regression Tests & Docs Contract:**
  `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/intel/test_polymarket_kalshi.py tests/test_watchdog.py -p no:cacheprovider -v`
- **Layer 2 — Mandatory Real-Internet Read-Only Suites (BOTH must pass 100%, zero skips, zero failed feeds, AST zero-order guard green, zero leaked `*.db`):**
  `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_live_news_pipeline.py tests/test_live_venues_and_broker_readonly.py -p no:cacheprovider -v`
- **Systemd Unit Verification (exit `0`):**
  `systemd-analyze verify deploy/*.service deploy/*.timer`
- **Full Offline Suite (on merge to `master`, 0 failures across all 3,140+ tests):**
  `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest -m "not live_data" -p no:cacheprovider -q`

---

### SPEC-W7-07h — Post-Deploy Live Catch: Fix 120-Stock Curator Sector-Bucket Bottleneck, Prompt Target Sizing & Root-Anchored Deploy `rsync`

**Covers:** `FBOT-02`, `FBOT-10`, `FBOT-13`, `FBOT-14`.

#### Exact File Targets & Contracts

1. **`src/llm/prompts.py` (`build_curator_prompt`):**
   - Update the `curator` rubric wording from `"at most target_size symbols total"` (which allowed models to stop at ~48 picks and trip `curate_universe.py`'s `len(pool) < max(int(target_size * 0.6), 8)` fail-closed floor on `target_size=120`) to instruct selecting `target_size` symbols whenever enough liquid candidates exist (never exceeding `target_size`, at most `max_per_sector` per sector), labeling each symbol with its true broad sector (`tech`, `financials`, `health`, `energy`, `industrials`, `cons_disc`, `cons_staples`, `comm`, `materials`, `utilities`, `reit`, `broad`, `rates_credit`, `metals`, `intl`), and keeping each rationale concise (`<= 12 words`) so 120 selections fit cleanly inside `max_output_tokens=8192`.
2. **`curate_universe.py` (`_normalize_sector_label`, `_validate_selection`, `curate`):**
   - Add `_normalize_sector_label(raw: object) -> str | None` normalizing common sector labels/aliases (e.g. `technology`/`information technology` -> `tech`, `healthcare`/`health care` -> `health`, `financial`/`finance` -> `financials`, `consumer discretionary` -> `cons_disc`, `consumer staples` -> `cons_staples`, `communication services`/`telecom` -> `comm`, `real estate` -> `reit`, `basic materials` -> `materials`, etc.; returning `None` for empty/`"other"`/`"unknown"`).
   - Extend `_validate_selection(proposed, quant, *, target_size: int, sector_overrides: dict[str, str] | None = None)` (100% backwards-compatible default `None`): resolve each equity's sector from `SECTOR_GROUPS` first, then `_normalize_sector_label(sector_overrides.get(sym))`, falling back to `"other"` only when neither supplies a real sector. Keep `per_sector[sector] >= config.CURATOR_MAX_PER_SECTOR` strictly enforced on every sector (zero concentration bypass).
   - In `curate()` (`LLMService` path): extract `sector_overrides` from `res.data["selected"]` (`item["sector"]`) and pass it into `_validate_selection(...)` so dynamically discovered equities outside the legacy 45-stock `SECTOR_GROUPS` table are bucketed into their real sectors instead of all colliding in `"other"` and capping out at 25.
3. **`OPERATIONS.md` (§1 Step 4 `rsync`):**
   - Root-anchor `--exclude '/models/'`, `--exclude '/data/'`, `--exclude '/active_universe.json'`, `--exclude '/daily_sentiment.json'`, and `--exclude '/artifacts/'` so live `/opt/financebot/data/` is protected without excluding nested package data such as `src/llm/data/w4_bakeoff_snapshot.json`.
4. **Tests & `CHANGELOG.md` (`tests/test_universe_curator.py`, `CHANGELOG.md`):**
   - Add offline unit tests in `tests/test_universe_curator.py` proving 120 dynamically discovered equities with `sector_overrides` pass `_validate_selection(..., target_size=120)` while still enforcing `CURATOR_MAX_PER_SECTOR` per sector, and verifying `build_curator_prompt` rubric guidance.
   - Add `SPEC-W7-07h` under `[Unreleased]` above `SPEC-W7-07g` in `CHANGELOG.md` (zero hardcoded active/routing/reviewer/worker model names).
5. **Live Wiring Call-Site (Rule #10):**
   - `deploy/financebot-curate.timer` -> `deploy/financebot-curate.service` -> `curate_universe.py::main()` -> `curate()` -> `build_curator_prompt()` -> `LLMService.call("curator")` -> `_validate_selection(..., sector_overrides=...)` -> atomic `active_universe.json`.

#### Required Verification & PASS Evidence (SPEC-W7-07h)
- **Offline Tests & Docs Contract:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_universe_curator.py tests/test_w7_07d_discovery_sec_and_run_dual.py tests/llm/test_router_and_clients.py tests/test_watchdog.py -p no:cacheprovider -q`
- **Live Curator Read-Only Test:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_live_venues_and_broker_readonly.py -k test_live_session6_openrouter_sentiment_and_curator_capped -p no:cacheprovider -v`

---

### SPEC-W7-07i — Post-Deploy Live Catch: Prevent Reasoning-Token Truncation on 120-Stock Curator/Sentiment & Provider-Price Reservation False Halts

**Covers:** `FBOT-02`, `FBOT-05`, `FBOT-10`, `FBOT-13`, `FBOT-14`, `D-031`, `D-033`.

#### Exact File Targets & Contracts

1. **`src/llm/router.py` (`DEFAULT_ROUTES`):**
   - Raise `curator` `max_output_tokens` from `8192` to `24576` and `sentiment` `max_output_tokens` from `4096` to `12288` so reasoning models do not exhaust output tokens on chain-of-thought and return empty HTTP 200 or truncated JSON when selecting/scoring `120+` stocks, while preserving `tier`, `primary`, `fallbacks`, `daily_call_cap`, `reasoning_effort`, and `BANNED_MODELS`.
2. **`src/llm/ledger.py` (`RESERVATION_SAFETY_MULTIPLIER`):**
   - Raise `RESERVATION_SAFETY_MULTIPLIER` from `Decimal("1.10")` to `Decimal("2.50")` so live provider pricing and reasoning-token billing variance (~`1.5x–2.0x` over static catalog estimates) do not trigger false day-wide `HALT_INTEL` shutdowns when `< 5%` of the daily budget has been spent, while keeping the hard pre-call reservation + reconcile `overrun` (`actual > stored_reserved` or `new_spent > effective_limit`) invariants 100% intact and unweakened.
3. **Tests & `CHANGELOG.md` (`tests/llm/test_router_and_clients.py`, `tests/llm/test_budget_and_service.py`, `CHANGELOG.md`):**
   - Add/update offline unit assertions verifying `curator` `max_output_tokens == 24576`, `sentiment` `max_output_tokens == 12288`, and `RESERVATION_SAFETY_MULTIPLIER == Decimal("2.50")` with all existing budget/overrun/halt/routing tests passing.
   - Add `SPEC-W7-07i` under `[Unreleased]` above `SPEC-W7-07h` in `CHANGELOG.md` (zero hardcoded active/routing/reviewer/worker model names).
4. **Live Wiring Call-Site (Rule #10):**
   - `deploy/financebot-curate.service` -> `curate_universe.py` -> `LLMService.call("curator")` (`src/llm/router.py` + `src/llm/ledger.py`).
   - `deploy/financebot-sentiment.service` -> `generate_sentiment.py` -> `LLMService.call("sentiment")` (`src/llm/router.py` + `src/llm/ledger.py`).

#### Required Verification & PASS Evidence (SPEC-W7-07i)
- **Offline Tests & Docs Contract:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/llm/ tests/test_universe_curator.py tests/test_watchdog.py -p no:cacheprovider -q`
- **Live Curator/Sentiment Read-Only Test:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_live_venues_and_broker_readonly.py -k test_live_session6_openrouter_sentiment_and_curator_capped -p no:cacheprovider -v`

---

### SPEC-W7-07j — Post-Deploy Live Catch: Halt `HALT_INTEL` Only on Real Daily-Cap Breach & Live Dual-Model Ledger Verification

**Covers:** `FBOT-02`, `FBOT-05`, `FBOT-13`, `FBOT-14`, `D-031`, `D-033`.

#### Exact File Targets & Contracts

1. **`src/llm/ledger.py` (`ReconciledCall`, `BudgetLedger.reconcile`):**
   - Align System 2's `BudgetLedger.reconcile()` with System 1 (`src/system1/ledger.py`):
     - Add optional diagnostic field `estimate_drift: bool = False` on `ReconciledCall` (backwards-compatible default `False`).
     - Compute `new_spent = _exact_add(spent, actual)`, `estimate_drift = _exact_gt(actual, stored_reserved)`, and `overrun = _exact_gt(new_spent, effective_limit)`.
     - Always book exact `new_spent` and release `stored_reserved` atomically inside `BEGIN IMMEDIATE` (hard daily ceiling stays 100% ironclad).
     - Trip `DegradationMode.HALT_INTEL` and log `[budget] OVERRUN ...` **ONLY** when `overrun` is `True` (`new_spent > effective_limit`).
     - When `estimate_drift` is `True` and `overrun` is `False` (`actual > stored_reserved` while `new_spent <= effective_limit`), log warning `[budget] ESTIMATE_DRIFT day=%s model=%s actual_usd=%s reserved_usd=%s spent_usd=%s limit_usd=%s remaining_usd=%s` and leave `day_state.mode` unchanged (`NORMAL`) so fallback models and subsequent calls keep operating cleanly inside the daily cap.
   - Leave OpenRouter default provider routing (`src/llm/client.py`) and model routing order (`src/llm/router.py`) untouched for maximum stability.
2. **Offline Unit Tests (`tests/llm/test_budget_and_service.py`):**
   - Keep the true daily-cap breach assertions (`new_spent > effective_limit` -> `overrun=True`, `remaining_usd == 0`, `HALT_INTEL`, `[budget] OVERRUN`, subsequent reserve refused).
   - Update the sub-cap drift test (`$0.002` actual vs. `$0.001` reserved on `$2.00` cap) to verify `overrun is False`, `estimate_drift is True`, exact `$0.002` booked (`remaining_usd == $1.998`), `[budget] ESTIMATE_DRIFT` logged, mode stays `NORMAL`, and a follow-up call still reserves and reconciles cleanly.
   - Add a cumulative boundary test proving a second call that pushes `new_spent > effective_limit` trips `HALT_INTEL` with `overrun=True`.
3. **Permanent Real-Internet Read-Only Dual-Model Live Test (`tests/test_live_venues_and_broker_readonly.py`):**
   - Add `@pytest.mark.live_data` test `test_live_session6_tier_a_primary_and_fallback_estimate_drift_no_halt(tmp_path)` (capped at `$0.05` throwaway SQLite ledger in `tmp_path`, zero orders, zero secret leakage):
     - Resolves the configured Tier-A primary and Tier-A fallback `ModelSpec`s directly from `Router().route_for("digestor")` (both live OpenRouter models).
     - Calls the live Tier-A primary model with a deliberately tiny pre-call reservation (`Decimal("0.000001")`) so real live OpenRouter billing (`actual > stored_reserved` while `new_spent <= $0.05`) exercises the real `ESTIMATE_DRIFT` path; asserts `reconciled.estimate_drift is True`, `reconciled.overrun is False`, `ledger.get_mode(day) is DegradationMode.NORMAL`, and exact cost booked.
     - Immediately calls the live Tier-A fallback model on the **same** ledger (proving the fallback model is NOT locked out after the primary's estimate drift!); asserts HTTP 200 valid structured response, exact cost booked, total `spent_usd < $0.05`, mode still `NORMAL`, and zero API key leakage in ledger bytes.
4. **Documentation Sync (`CHANGELOG.md`):**
   - Add `SPEC-W7-07j` under `[Unreleased]` above `SPEC-W7-07i` (zero hardcoded active/routing/reviewer/worker model names).
5. **Live Wiring Call-Site (Rule #10):**
   - `src/llm/service.py::LLMService.call()` -> `src/llm/ledger.py::BudgetLedger.reconcile()` across `curate_universe.py`, `generate_sentiment.py`, `ops/intel_collector.py`, and `ops/venues_paper_runner.py`.

#### Required Verification & PASS Evidence (SPEC-W7-07j)
- **Offline Tests & Docs Contract:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/llm/ tests/test_watchdog.py -p no:cacheprovider -q`
- **Live Dual-Model Read-Only Test (Primary + Fallback):** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_live_venues_and_broker_readonly.py -k "test_static_ast_zero_order_writes_in_live_suite or test_live_session6_tier_a_primary_and_fallback_estimate_drift_no_halt" -p no:cacheprovider -v`

---

### SPEC-W7-07k — Post-Deploy Live Catch: Future-Proof Hyperliquid Verbatim Coins & Per-Coin Fault Isolation, Kalshi Empty-Book Handling, Portfolio BSS Formula & Fast Symbol-Indexed Feature Store

**Covers:** `FBOT-02`, `FBOT-07`, `FBOT-08`, `FBOT-10`, `FBOT-11`, `FBOT-12`, `FBOT-13`, `FBOT-14`.

#### Exact File Targets & Contracts

1. **Future-Proof Hyperliquid Verbatim Coin Names & Per-Coin Fault Isolation (`src/venues/hyperliquid_paper.py`, `ops/venues_paper_runner.py`):**
   - Preserve strict AST purity in `src/venues/hyperliquid_paper.py` (zero forbidden import roots or write/signing/order tokens).
   - **Zero hardcoded coin tables & zero `.upper()` mangling:**
     - In `_parse_meta_and_asset_contexts()`: preserve each perp's exact verbatim wire name (`entry["name"].strip()`, e.g. `"kPEPE"`, `"BTC"`, or any future mixed-case/prefixed listing) as the key in the returned mapping.
     - In `discover_liquid_coins()`: return the exact verbatim wire names published by `metaAndAssetCtxs`.
     - In `fetch_snapshots()`, `fetch_snapshots_isolated()`, `fetch_funding_history()`, and `fetch_candles()`: resolve symbols case-insensitively against `metaAndAssetCtxs` (`name.casefold() -> exact_wire_name`) when contexts are fetched, and preserve mixed-case wire names verbatim (e.g. `"kPEPE"` stays `"kPEPE"` on the wire while purely lowercase convenience inputs like `"btc"` still normalize cleanly to `"BTC"`).
   - **Per-coin fault isolation (`HyperliquidReadOnlyCollector.fetch_snapshots_isolated`):**
     - Keep existing `fetch_snapshots()` strict and backwards-compatible for existing unit tests.
     - Add `fetch_snapshots_isolated(self, symbols: Sequence[str]) -> tuple[tuple[HlMarketSnapshot, ...], dict[str, str]]`: fetches `metaAndAssetCtxs` once (raising on global meta failure), then fetches/parses each requested coin's `l2Book` inside per-coin `try / except Exception`, returning `(healthy_snapshots, coin_errors)` so 1 broken/delisted/new coin never aborts the other healthy coins.
   - **Per-coin isolation & 1-hour cooldown in `ops/venues_paper_runner.py::run_hl_cycle()`:**
     - Preserve verbatim discovered coin strings in `active_coins`, `candle_method(coin_name, ...)`, and `coin = str(snapshot.symbol).strip()` (using `.upper()` ONLY when looking up spot prices in `spot_prices`).
     - Use `fetch_snapshots_isolated()` when supported by the collector (falling back cleanly to `fetch_snapshots()` for minimal mock collectors in unit tests).
     - Track per-coin consecutive failures in `runner_state["hl"]["coin_failures"]`, 1-hour per-coin cooldowns after `>= 3` consecutive failures in `runner_state["hl"]["coin_cooldowns"]` (auto-reprobing once cooldown expires), and skipped coins in `runner_state["hl"]["skipped_coins"]`.
     - Only record a venue-wide `hyperliquid` error via `_venue_error()` when `metaAndAssetCtxs` fails, zero healthy snapshots return, or `>= 25%` of attempted coins fail in the same cycle.
2. **Kalshi Empty-Orderbook Handling (`ops/venues_paper_runner.py`):**
   - In `run_pm_cycle()` Phase 4: when `_fetch_kalshi_snapshot()` raises `ValueError` indicating an empty book (`"no visible depth"`), increment `runner_state["kalshi"]["empty_books_skipped"]` and continue without incrementing `venue_errors` / `last_cycle_venue_errors`. Real HTTP/network/schema errors continue to increment `venue_errors` loudly.
3. **Portfolio Brier Skill Score Alignment (`ops/offensive_tournament.py`):**
   - In `collect_ledger()` (`scores` table aggregate): query `COUNT(*), COALESCE(SUM(paper_pnl), 0.0), COALESCE(AVG(brier_model), 0.0), COALESCE(AVG(brier_market), 0.0), COALESCE(SUM(intel_cost), 0.0)` and compute true portfolio BSS `0.0 if avg_brier_market == 0.0 else 1.0 - (avg_brier_model / avg_brier_market)` — matching `src/venues/scoring.py::aggregate_scores()` verbatim and eliminating extreme single-contract ratio distortion.
4. **Fast Symbol-Indexed `PointInTimeFeatureStore` (`src/data.py`):**
   - Maintain a synchronized per-entity secondary index `self._by_entity: dict[str, dict[tuple, PointInTimeRecord]]` inside `PointInTimeFeatureStore` (kept in sync on upsert/load and automatically resynced if `_by_key` is replaced or mutated directly).
   - Update `_eligible()` to scan ONLY `self._by_entity.get(eid, {}).values()` for `eid in entity_ids` instead of scanning all records in `self._by_key.values()`.
   - Hoist symbol-independent macro/yield/rate lookups (`US3M`, `US2Y`, `US5Y`, `US10Y`, `CPI`, `FEDFUNDS`, `HY_OAS`, `US10Y_REAL`, `UNRATE`) once per call outside the `for symbol in universe:` loop inside `build_interday_snapshot()` — 100% mathematically identical output, 50×–100× faster multi-symbol training.
5. **Tests & `CHANGELOG.md`:**
   - Offline unit tests proving:
     - Hyperliquid verbatim mixed-case coin preservation (`kPEPE`), `fetch_snapshots_isolated()` partial-failure resilience, and 3-strike 1-hour per-coin cooldown in `run_hl_cycle()`.
     - Kalshi `"no visible depth"` skipped cleanly into `empty_books_skipped` without inflating `venue_errors`, while real HTTP errors still trigger `venue_errors`.
     - `ops/offensive_tournament.py` portfolio BSS matches `src/venues/scoring.py::aggregate_scores()` on extreme low-probability contracts.
     - Indexed `PointInTimeFeatureStore._eligible()` and hoisted macro snapshot produce identical DataFrames to naive full-scan computation.
   - Permanent live test upgrade in `tests/test_live_venues_and_broker_readonly.py`:
     - Upgrade `test_live_session4_hyperliquid_discovery_spots_candles_and_hl_cycle` to pass the **FULL real list returned by `discover_liquid_coins(min_oi_usd=5_000_000.0)`** into `fetch_snapshots_isolated()`, asserting `>= 95%` of ALL live discovered coins return valid snapshots with zero batch abort, and explicitly verifying every discovered mixed-case coin succeeds live on `l2Book`, `fundingHistory`, and `candleSnapshot`.
   - Add `SPEC-W7-07k` under `[Unreleased]` above `SPEC-W7-07j` in `CHANGELOG.md` (zero hardcoded active/routing/reviewer/worker model names).
6. **Live Wiring Call-Site (Rule #10):**
   - `deploy/financebot-venues-runner.service` -> `ops/venues_paper_runner.py` -> `run_hl_cycle()` (`discover_liquid_coins` + `fetch_snapshots_isolated` + per-coin cooldown) & `run_pm_cycle()` (Kalshi empty-book skip) -> `export_graduation_inputs()` -> `ops/offensive_tournament.py::build_scorecard()` (true portfolio BSS).
   - `train_dual.py` / `run_bot.py` -> `src/data.py::PointInTimeFeatureStore.build_interday_snapshot()` (`_by_entity` indexed `_eligible` + hoisted macro lookups).

#### Required Verification & PASS Evidence (SPEC-W7-07k)
- **Offline Tests & Docs Contract:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/venues/test_hyperliquid_paper_and_safety.py tests/test_w7_06_tournament_and_router.py tests/test_w7_06b_venues_runner.py tests/test_w7_07e_venues_broad_wiring.py tests/test_pit_persistence.py tests/test_train_dual.py tests/test_watchdog.py -p no:cacheprovider -q`
- **Live Full-Discovered-Universe Hyperliquid & Venues Runner Test:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_live_venues_and_broker_readonly.py -k "test_static_ast_zero_order_writes_in_live_suite or test_live_session4_hyperliquid_discovery_spots_candles_and_hl_cycle or test_live_session4_end_to_end_runner_cycle_and_engine3_live_ledger_export" -p no:cacheprovider -v`

---

### SPEC-W7-07l — Post-Deploy Live Catch: Fix PortfolioManager Buy Double-Counting, Verified Open-Book Reconciliation for Expired/Canceled Reservations, and Executor Zero-to-Zero No-Op Fast Path

**Covers:** `FBOT-02`, `FBOT-03`, `FBOT-04`, `FBOT-07`, `FBOT-12`, `FBOT-13`.

#### Exact File Targets & Contracts

1. **Deduplicated Settled-Cash Reservation Accounting (`src/portfolio_manager.py`, `config.py`):**
   - In `config.py`: add `PENDING_ORDER_OPEN_BOOK_GRACE_SECONDS: int = 120` (minimum age in seconds before broker open-book reconciliation may retire a pending buy or pending reduction absent from `broker.list_open_orders()`, preserving `SPEC-W2-05 I1` safety against venue indexing lag and ambiguous-submit timeouts).
   - In `src/portfolio_manager.py::_settled_cash_allows()`:
     - Replace naive `sum(float(entry.get("notional", 0.0)) for entry in self._pending_buy_notional.values())` (which doubled every order because `_record_pending_buy()` mirrors each commitment under both `client_order_id` and `broker_order_id`) with `pending = self.pending_buy_notional_total()` (deduplicated by `(symbol, notional, ts)` and pruned first).
     - Keep unknown/unproven settled-cash fail-closed behavior (`available is None -> (False, None)`) and `ENFORCE_SETTLED_CASH_GATE` / `SETTLED_CASH_EPSILON` semantics intact.
   - In `src/portfolio_manager.py::submit_order_intent()`:
     - Stamp `"ts": _to_utc(None).isoformat()` on every newly recorded entry in `self._pending_reduce_orders[order_key]`.
2. **Verified Broker Open-Book Reconciliation for Unfilled / Expired / Canceled Orders (`src/portfolio_manager.py`):**
   - Add a helper `_reconcile_pending_orders_with_broker_open_book(self, broker_positions: dict[str, BrokerPosition] | None = None) -> bool` called inside `reconcile_with_broker()` (right after `_sync_pending_reductions()`).
   - **Fail closed:** Only run when `callable(getattr(self.broker, "list_open_orders", None))` AND the broker explicitly confirms a complete open-orders read — specifically:
     - If `callable(getattr(self.broker, "last_open_orders_ok", None))`, it MUST return `True`;
     - Else if `hasattr(self.broker, "_last_open_orders_ok")`, `getattr(self.broker, "_last_open_orders_ok") is True`;
     - Otherwise (broker exposes no open-book completeness signal, or read failed/incomplete, or `list_open_orders()` raised), fail closed and release NOTHING.
   - Extract the set of live open order IDs (`id` and `client_order_id`, supporting both attribute and dict access) and live open reducing-order symbols from the returned open orders.
   - **Pending buys (`self._pending_buy_notional`):** Group keys by commitment signature `(symbol, notional, ts)`. For any group whose timestamp is unparseable OR older than `config.PENDING_ORDER_OPEN_BOOK_GRACE_SECONDS` (`now - ts >= grace`), if **none** of the group's keys appear in the live open order IDs, remove all mirrored keys for that commitment and log `[pm] reconciled closed pending buy ...`. Commitments younger than the grace window stay untouched (protecting in-flight / ambiguous orders per `SPEC-W2-05 I1`).
   - **Pending reductions (`self._pending_reduce_orders` & `self._pending_reduce_qty`):**
     - For any entry in `self._pending_reduce_orders`, check whether any of `(order_key, entry.get("client_order_id"), entry.get("broker_order_id"))` is in the live open order IDs.
     - If present in open orders -> keep.
     - If absent from open orders -> inspect `entry.get("ts")`: if `"ts"` is absent (legacy persisted entry from before this fix) OR unparseable OR `now - ts >= grace`, remove the ghost entry from `self._pending_reduce_orders`. Entries younger than the grace window stay untouched.
     - Before retiring ghost entries, capture each symbol's pre-retirement tracked total (`pre_tracked[sym] = sum(abs(qty))` over `self._pending_reduce_orders`). For every symbol affected by retired entries, preserve any untracked partial-fill remainder (`untracked = max(0.0, reserved_before - pre_tracked[sym])`) and recompute `self._pending_reduce_qty[sym]` as `surviving_tracked + untracked` (clamped to current held `abs(broker_qty)` when known; pop `sym` if `<= 1e-9`), so a partially filled still-open reduce order never loses its reservation when a second ghost reduce order on the same symbol is retired.
     - For any symbol in `self._pending_reduce_qty` that has NO per-order entries in `self._pending_reduce_orders` AND NO open reducing-side order at the broker (e.g., legacy qty-only state or a retired partial-fill remainder whose order has also closed), pop `sym` from `self._pending_reduce_qty` (only when broker position quantities are confirmed available; fail closed when unavailable).
   - **Durable self-heal:** If `_sync_pending_reductions()` or `_reconcile_pending_orders_with_broker_open_book()` mutated `_pending_buy_notional`, `_pending_reduce_orders`, or `_pending_reduce_qty`, call `self._save_state()` so `models/portfolio_state.json` persists the reconciled state immediately across restarts.
3. **Tactical Executor Zero-to-Zero No-Op Fast Path (`src/tactical_executor.py`):**
   - In `TacticalExecutor.process_symbol()`: right after computing `current_weight`, `flush_to_flat`, `desired_delta_weight`, and `increases_exposure`, if `abs(current_weight) <= _EPS and abs(target_weight) <= _EPS and not increases_exposure and not flush_to_flat`: return `None` immediately without fetching an intraday snapshot, logging bogus `reasons=reduce_only` breakdowns, or emitting `skip entry ...: no passing net-edge breakdown`.
   - Also tighten `closing_to_flat` (around line 4457) to require an actual held position: `closing_to_flat = not increases_exposure and abs(current_weight) > _EPS and abs(target_weight) <= _EPS`.
   - Existing held positions (`abs(current_weight) > _EPS`, `target_weight == 0.0`) and all entries (`increases_exposure == True`) remain 100% governed by existing edge/risk/liquidation rules.
4. **Tests & `CHANGELOG.md`:**
   - In `tests/test_cash_account_guards.py`:
     - Add regression test proving a single mirrored pending buy does NOT double-count settled cash (`$300` cash -> `$200` buy #1 -> `$80` buy #2 MUST SUCCEED because `$80 <= $300 - $200 = $100`, while `$120` buy #3 MUST BE BLOCKED).
     - Add regression tests for verified open-book reconciliation:
       - Unfilled/expired buy absent from verified empty open book (`last_open_orders_ok() is True`) is KEPT inside the grace window (`SPEC-W2-05 I1`) and RELEASED + persisted to disk once past the grace window (allowing a subsequent buy).
       - Unverified/failed open-book read (`last_open_orders_ok() is False`) fails closed and releases NOTHING.
       - Ghost expired/canceled `pending_reduce_orders` (both aged entries with `"ts"` and legacy persisted entries without `"ts"`) are retired and `_pending_reduce_qty` unlocked + persisted when absent from a verified open book, while active open reduce orders stay reserved and young `< grace` reduce orders stay reserved.
   - In `tests/test_tactical_executor.py`:
     - Add regression test proving an unheld symbol (`current_weight == 0.0`) with `target_weight == 0.0` returns `None` cleanly with zero `reasons=reduce_only` or `no passing net-edge breakdown` log spam, while a held position (`current_weight > 0.0`, `target_weight == 0.0`) still executes its `closing_to_flat` market reduction normally.
   - Add `SPEC-W7-07l` under `[Unreleased]` above `SPEC-W7-07k` in `CHANGELOG.md` (zero hardcoded active/routing/reviewer/worker model names).
5. **Live Wiring Call-Site (Rule #10):**
   - `deploy/financebot.service` -> `run_bot.py` -> `TacticalExecutor.run_once()` -> `PortfolioManager.reconcile_with_broker()` (`_sync_pending_reductions` + `_reconcile_pending_orders_with_broker_open_book` + `_save_state`) -> `TacticalExecutor.process_symbol()` (0->0 fast path) -> `PortfolioManager.submit_order_intent()` (`_settled_cash_allows` calling deduplicated `pending_buy_notional_total()`).

#### Required Verification & PASS Evidence (SPEC-W7-07l)
- **Offline Tests & Docs Contract:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_cash_account_guards.py tests/test_portfolio_manager.py tests/test_tactical_executor.py tests/test_treasury_sweep.py tests/test_watchdog.py -p no:cacheprovider -q`
- **Live Read-Only Broker & AST Zero-Order Guard:** `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. /root/financeBot/.venv/bin/python -m pytest tests/test_live_venues_and_broker_readonly.py -k "test_static_ast_zero_order_writes_in_live_suite or alpaca" -p no:cacheprovider -v`
