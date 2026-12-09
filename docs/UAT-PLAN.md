---
doc_id: FBOT-UAT-2026-W7
title: "financeBot Full End-to-End User Acceptance Test (UAT) Plan"
version: 1.0.0
status: DRAFT_FOR_EXECUTION
standards:
  - ISO/IEC/IEEE 29119-3 (Test Documentation)
  - ISTQB User Acceptance Testing Standard
  - MiFID II RTS 6 (Commission Delegated Regulation (EU) 2017/589)
  - FIA Automated Trading Risk Controls
target_release_sha: de426b0
live_environment: /opt/financebot (FINANCEBOT_PAPER=true, Dual-Latch DISARMED)
authored_utc: 2026-12-09T02:45:00Z
---

# financeBot — Institutional End-to-End User Acceptance Test (UAT) Plan

> **Capital Safety Invariant:** Throughout this entire UAT cycle, `FINANCEBOT_PAPER=true` and all five live-money Dual-Latches (`1A`, `1B`, `2A`, `2B`, `3`) remain **`DISARMED`**. **`$0.00` of real capital is at risk.** Any deviation is an immediate **Sev-1 Blocker** and triggers UAT suspension.

---

## 1. Document Control, Release Baseline & Change Freeze

### 1.1 Document Administration

| Field | Value |
|---|---|
| **Document ID** | `FBOT-UAT-2026-W7` |
| **Version** | `1.0.0` |
| **System Under Test (SUT)** | `financeBot` Wave 7 Multi-Venue Autonomous Trading & Intelligence Platform |
| **Author** | Lead Architect & Orchestrator |
| **Business Approver (Go/No-Go Authority)** | Platform Owner |
| **Independent Audit Authority** | Independent Cross-Vendor Read-Only Reviewer (`AGENTS.md` Guardrail #2, `D-032`) |
| **Primary Contracts** | `Vision.md` (`FBOT-01..14`, `RD-01..10`), `OPERATIONS.md`, `specs/WAVE-7-offensive-v16-profit-engine.md` |

### 1.2 Version History

| Version | Date (UTC) | Author | Summary of Changes |
|---|---|---|---|
| `1.0.0` | `2026-12-09` | Lead Architect | Initial institutional UAT Plan covering multi-day soak (5 US trading days + weekend), sentiment threshold sensitivity (`5.0`–`1.0`), live anomaly forensics (`2B` drawdown, `1A` fill integrity, Engine `3` replay), and 38 executable scenarios across 6 RTS 6 / FIA pillars. |

### 1.3 Frozen Release Baseline Under Test

| Component | Baseline Value |
|---|---|
| **Development Repository** | `/root/financeBot` (`master` @ `de426b0`, synced with `origin/master`) |
| **Live Paper Deployment** | `/opt/financebot` (synced from `de426b0`, `financebot:financebot` owned) |
| **Prior SIT / Automated Gate** | `3,168+` offline + `@pytest.mark.live_data` tests passing across `SPEC-W7-07a`–`SPEC-W7-07l` |
| **Active Services & Timers (9)** | `financebot.service`, `financebot-watchdog.{service,timer}`, `financebot-alert@.service`, `financebot-intel.{service,timer}`, `financebot-curate.{service,timer}`, `financebot-sentiment.{service,timer}`, `financebot-venues.service`, `financebot-venues-runner.service`, `financebot-dashboard.service` |
| **Active `/etc/financebot.env` Variable Keys (Names Only — Zero Secrets)** | `APCA_API_KEY_ID`, `APCA_API_SECRET_KEY`, `FINANCEBOT_AUTO_INIT_LEDGER`, `FINANCEBOT_ENGINE`, `FINANCEBOT_LOOP_INTERVAL_SECONDS`, `FINANCEBOT_PAPER`, `FINANCEBOT_PM_LLM_ENABLED`, `FINANCEBOT_RISK_PROFILE`, `FINANCEBOT_SLOTS_FOLLOW_UNIVERSE`, `FINANCEBOT_SYSTEM1_ENABLED`, `FINANCEBOT_UNIVERSE_MAX_AGE_HOURS`, `FINANCEBOT_UNIVERSE_STRICT`, `FINANCEBOT_WATCHDOG_CHECK_VENUES`, `OPENAI_API_KEY` |

### 1.4 UAT Change-Freeze Protocol
1. Once UAT formally enters **Phase 1**, `/opt/financebot` and the tagged UAT baseline commit are **frozen**.
2. No unlogged code edits, ad-hoc config tweaks, or manual edits to `models/*.json` / `*.db` are permitted during execution.
3. If a **Sev-1 Blocker** requires a hotfix, UAT formally enters **SUSPENDED** state (§7.2), the fix follows the mandatory project pipeline (`SPEC-*` → implementation → offline + live read-only SIT → independent read-only review `PASS` → `OPERATIONS.md` §1 deploy), the new build SHA is recorded in §1.3, and affected scenarios re-run from scratch.

---

## 2. Executive Purpose, Business Objectives & SIT vs. UAT Boundary

### 2.1 Why This UAT Exists
During the Wave 7 deployment cycle, `financeBot` passed **`3,168+` automated tests** yet suffered **5 consecutive production escapes** on live `/opt/financebot` (`SPEC-W7-07h` through `SPEC-W7-07l`): 120-stock LLM reasoning-token truncation & dynamic sector bottlenecks, a sub-cap `$0.0005` provider-drift `HALT_INTEL` false trip, mixed-case Hyperliquid coin failures (`kPEPE`), Kalshi empty-book error inflation, Engine `1B` BSS distortion, a 2-hour `train_dual.py` scan, and a `PortfolioManager` cash double-count + 690 ghost sell locks that froze all stock entries and exits for an entire trading session.

Those escapes occurred because **System Integration Testing (SIT)** verifies individual functions in isolation against small mocks, whereas **User Acceptance Testing (UAT)** validates the complete platform as an autonomous trading operation across real scale, multi-day state transitions, live market microstructure, and cross-system accounting truth.

### 2.2 SIT vs. UAT Distinction

| Dimension | SIT / Automated QA (`pytest`) | Institutional UAT (This Document) |
|---|---|---|
| **Core Question** | *"Do modules and API connectors satisfy technical specs?"* | *"Can the live platform safely discover, size, route, fill, settle, reconcile, report, halt, and recover as an autonomous trading desk?"* |
| **Scale & Duration** | Single-pass, small fixtures, seconds | Full production scale (120 stocks, 45+ HL coins, 150+150 PM/Kalshi) across **5 US trading days + full weekend** |
| **Verification Basis** | Assertions in Python tests | Business outcomes backed by raw broker API, SQLite DBs, systemd journals, and V16 Dashboard 1-to-1 reconciliation |
| **Authority** | Dev / CI | Owner (Business Approver) + Independent Cross-Vendor Reviewer |

### 2.3 Exact Business Decision Authorized by Sign-Off
- **Authorized on `ACCEPTED`:** Certifies `/opt/financebot` as **Paper Production Ready** across all 5 engines (`1A`, `1B`, `2A`, `2B`, `3`) to execute the multi-week Wave 7 live-paper graduation tournament without silent execution freezes, accounting drift, or blind-spot outages.
- **Explicitly NOT Authorized by This UAT:** Real-money execution (`FINANCEBOT_PAPER=false` or arming any `FINANCEBOT_LIVE_<VENUE>_ARMED` / `models/live_arm/<engine>.json` Dual-Latch). Live capital requires independent per-engine `GRADUATE_LIVE` certification via `ops/graduation_gate.py` plus separate Wave 7B live-adapter UAT.

---

## 3. Scope of Testing

### 3.1 In-Scope Business Workflows
1. **Equity Order-to-Fill-to-Settle-to-Reconcile (Engine 3):** Market-wide 120-stock curation → daily sentiment filtering (including sensitivity analysis across thresholds `5.0`, `4.0`, `3.0`, `2.0`, `1.0`) → Dual-Horizon & InterdayStrategist allocation → net-edge & spread gating → Alpaca Paper order execution, partial fills, close expirations, legacy exits, `SGOV` idle-cash sweep/unwind, and FIFO ledger sync.
2. **Event-Driven Catalyst & System 1 Tactical Decisions (Engine 3):** `S1` Form 4 insider clusters, `S2` PEAD (`8-K 2.02`), and `S3` material `8-K` flowing through `CatalystScanner` → event-driven System 1 fast checker → deterministic order execution.
3. **24/7 Prediction-Market Arbitrage & Directional Settlement (Engines 1A & 1B):** 150 Polymarket + 150 Kalshi discovery, NegRisk / parity / monotonicity arb with 3-way rule equivalence, zero-odds-leak blind-Kelly estimation, `trade_through` maker realism, Gamma settlement polling, and forensic audit of live `1A` `fill_integrity` (`6.9%`).
4. **24/7 Crypto Funding Carry, TSMOM & Shadow Isolation (Engines 2A, 2B, 2C):** Full `$5M+` OI verbatim-case Hyperliquid universe, `fundingHistory` EMAs, native spot+perp carry, TSMOM signals & taker-costed hard stops, `2C` shadow-only isolation, and forensic audit of live `2B` `max_drawdown` (`112.8%`).
5. **Intelligence, AI Economics & Model Retraining:** 7 live data feeds (`intel_collector`), 4-Gate Filter, PIT store concurrency, full-scale System 2 roles (`curator`, `sentiment`, `digestor`, `pm_forecaster`, `pm_rule_auditor`), isolated System 1 & System 2 budget ledgers, banned-model enforcement (`D-033`), and `train_dual.py` leakage/OOS validation.
6. **Risk Controls, Circuit Breakers & Capital Governance:** 6-rung drawdown ladder (`-6%` through `-30%`), `CapitalRouter`, `graduation_gate.py`, Dual-Latch tamper resistance, AST zero-real-money proof, and owner `/etc/financebot.env` authority vs. AI immutability.
7. **Accounting Truth, V16 Dashboard Reconciliation & Operational Readiness (OAT):** 1-to-1 reconciliation of every V16 Dashboard panel/tab (`01`–`05D`) against raw APIs/DBs, all 9 systemd services/timers, complete Watchdog tri-state failure matrix, `OnFailure=` alerting, crash recovery, secret hygiene, and two-tree deploy/rollback integrity.

### 3.2 Out-of-Scope / Explicitly Deferred
- Real-money order routing, exchange signing keys, or `FINANCEBOT_PAPER=false` live trades.
- Arming any `models/live_arm/<engine>.json` Dual-Latch file.
- Paid market-data or paid monitoring SaaS integrations.
- Strategy alpha optimization or proving positive net expectancy on losing paper strategies (e.g., Engine `1B` / `2B` `KILL_AND_REBUILD` verdicts are **valid business outputs**, not UAT failures, provided their math and accounting are verified exact).

### 3.3 Key Assumptions
- Alpaca Paper, OpenRouter, Polymarket, Kalshi, Hyperliquid, SEC EDGAR, FRED, GDELT, and Fed GPR public endpoints remain reachable during the 7-day window (transient outages are handled as Resilience test opportunities under Pillar C).
- All AI model references remain strictly role-based (`config.py`, `src/llm/router.py`, `src/system1/client.py`, `/etc/financebot.env`) with `BANNED_MODELS` (`D-033`) enforced globally.

---

## 4. Requirements Traceability Matrix (RTM)

Every business requirement in `Vision.md` and every historical production escape maps to executable UAT scenarios:

| Source ID | Requirement / Production Escape Summary | Linked UAT Scenario IDs | Primary Pillar |
|---|---|---|---|
| `FBOT-01` | Dual-Horizon core integrity, regressor/classifier contract, startup gate, FIFO accounting, pagination | `UAT-A-01`, `UAT-A-10`, `UAT-C-01`, `UAT-C-03`, `UAT-D-04`, `UAT-E-02` | A, C, D, E |
| `FBOT-02` | Zero-blind-spot ops: independent watchdog, `OnFailure=`, persistent journald, durable breaker quarantine, XNYS staleness | `UAT-C-05`, `UAT-D-01`, `UAT-F-01`, `UAT-F-02`, `UAT-F-03`, `UAT-F-04` | C, D, F |
| `FBOT-03` | Stop the bleed: retire inverse auto-pivot, 1h crypto churn, rate-gated duration ETFs, net-edge hurdle, `SGOV` sweep | `UAT-A-03`, `UAT-B-01`, `UAT-B-03`, `UAT-E-02` | A, B, E |
| `FBOT-04` | Political-Economical Intel v2: 7 live feeds, PIT ontology (`PSQ`/`PSQH`), 4-Gate Filter, append-only store | `UAT-A-10`, `UAT-C-02`, `UAT-E-01` | A, C, E |
| `FBOT-05` | Cost-bounded Hybrid System 2 router, SQLite ledger, role separation, `D-033` ban, soft governor, ROI demotion | `UAT-A-10`, `UAT-B-05`, `UAT-C-04` | A, B, C |
| `FBOT-06` | Event-driven System 1 tactical rubric, 3-way choices, isolated `$0.25/day` ledger, `1.0×` calibration lock, kill switch | `UAT-A-05`, `UAT-B-05`, `UAT-D-03` | A, B, D |
| `FBOT-07` | Causal next-bar replay, realistic costs, provenance honesty (`real_market_history` vs `synthetic_fixture`) | `UAT-A-04`, `UAT-E-06` | A, E |
| `FBOT-08` | Polymarket direct paper gym: blind-before-odds, depth-walked VWAP, fractional Kelly, Brier/BSS scoring | `UAT-A-07`, `UAT-E-03` | A, E |
| `FBOT-09` | Hyperliquid read-only mainnet + paper funding carry & maker momentum with margin/liquidation accounting | `UAT-A-08`, `UAT-A-09`, `UAT-B-06`, `UAT-E-04` | A, B, E |
| `FBOT-10` | Cross-venue `CapitalRouter`, `offensive_paper`/`offensive_micro`, 6-rung drawdown ladder, owner env authority vs AI lock | `UAT-A-10`, `UAT-B-04`, `UAT-D-01`, `UAT-D-02` | A, B, D |
| `FBOT-11` | Polymarket + Kalshi velocity printer: SQLite durability, Global/US & Kalshi fees, NegRisk, 3-way parity, `trade_through` | `UAT-A-06`, `UAT-A-07`, `UAT-C-04`, `UAT-E-05` | A, C, E |
| `FBOT-12` | HL spot+perp carry (`2A`), carry-aligned TSMOM (`2B`), shadow-only (`2C`) isolation, taker-costed stops | `UAT-A-08`, `UAT-A-09`, `UAT-C-04`, `UAT-E-04` | A, C, E |
| `FBOT-13` | Dynamic 120-stock US equity discovery, SEC CIK expansion, `S1/S2/S3` catalysts, positive-OOS `G8` validation floor | `UAT-A-01`, `UAT-A-04`, `UAT-A-05`, `UAT-A-10` | A |
| `FBOT-14` | 24/7 paper tournament, independent per-engine `graduation_gate.py`, Dual-Latch schema, V16 Dashboard truth | `UAT-A-10`, `UAT-B-06`, `UAT-E-03`, `UAT-F-01` | A, B, E, F |
| `SPEC-W7-07h/i` | **Escape #1–2:** 120-stock curator/sentiment token truncation, dynamic sector caps, root-anchored `rsync` | `UAT-A-10`, `UAT-F-06` | A, F |
| `SPEC-W7-07j` | **Escape #3:** Sub-cap `$0.0005` provider price drift falsely tripping `HALT_INTEL` & locking fallback | `UAT-B-05`, `UAT-C-04` | B, C |
| `SPEC-W7-07k` | **Escape #4:** Mixed-case `kPEPE` HL abort, Kalshi empty-book errors, Engine `1B` BSS distortion, 2h `train_dual` | `UAT-A-07`, `UAT-A-10`, `UAT-C-04`, `UAT-E-03` | A, C, E |
| `SPEC-W7-07l` | **Escape #5:** Mirrored buy cash 2× freeze, 690 ghost sell locks, `0 -> 0` unheld log spam | `UAT-A-01`, `UAT-A-02`, `UAT-A-03`, `UAT-B-02`, `UAT-B-03` | A, B |
| **Owner Scope** | Sentiment cutoff sensitivity (`5.0 / 4.0 / 3.0 / 2.0 / 1.0`) + live anomaly forensics (`2B` DD, `1A` fill integrity, `3` replay) | `UAT-A-04`, `UAT-E-04`, `UAT-E-05`, `UAT-E-06` | A, E |
| **RTS 6 / SecOps** | 2× capacity & disorderly markets (`RTS 6 Art. 10`), post-kill orphan-order audit, secret hygiene & read-only dashboard (`AGENTS.md` #7) | `UAT-C-01`, `UAT-C-03`, `UAT-D-05`, `UAT-F-05` | C, D, F |

---

## 5. Governance, Roles & Separation of Duties (RACI)

Per **MiFID II RTS 6 Art. 5** and **`AGENTS.md` Guardrail #2 (No Self-Certification)**:

| Activity | Platform Owner | UAT Operator | Implementation Agent | Independent Reviewer (Read-Only) |
|---|---|---|---|---|
| Approve UAT Plan & Scope | **A / R** | C | I | C |
| Execute Sandbox & Live UAT Scripts | I | **R** | I | I |
| Capture Raw Evidence Package | I | **R** | I | C |
| Daily Triage & Defect Classification | **A** | **R** | C | I |
| Implement Defect Hotfixes (`SPEC-*`) | A | I | **R** | I |
| Verify Evidence & Issue Binary Audit | I | C | *(Prohibited)* | **R / A** |
| Final Go / No-Go Sign-Off | **A / R** | C | I | C |

*(R = Responsible, A = Accountable, C = Consulted, I = Informed. The Implementation Agent may never self-certify a UAT script or hotfix.)*

---

## 6. Test Environments, Data Parity & Isolation / Reset Protocol

### 6.1 Environment Definitions

| Code | Environment | Location | Network & Order Safety | Used For |
|---|---|---|---|---|
| **`[E1]`** | **UAT-Sandbox (Isolated Clone)** | Isolated temp workdir (`/tmp/fbot-uat-<run_id>/`) running `/root/financeBot` code | Mocked order writes (`submit_order`/`cancel_order` blocked); synthetic/cloned state files & temp SQLite DBs | Multi-pass lifecycles, 6-rung drawdown ladder, 2× stress loads, Watchdog tri-state drills, disorderly-market & fault injection |
| **`[E2]`** | **UAT-Live-ReadOnly** | `/root/financeBot` with temp output dirs (`tmp_path`), reading `/etc/financebot.env` | Real external APIs (Alpaca data, SEC, FRED, GDELT, GPR, PM, Kalshi, HL, OpenRouter); **zero** order submission | Full-scale 120-stock curator/sentiment, 45+ HL coins, 150+150 PM/Kalshi, 7 intel feeds, `train_dual.py`, sentiment threshold sweep |
| **`[E3]`** | **UAT-Live-Paper** | `/opt/financebot` (9 live systemd services + `https://finance.lickjai.date`) | Live Alpaca **Paper** (`FINANCEBOT_PAPER=true`), read-only 24/7 venues, Dual-Latch **`DISARMED`** (`$0` real money) | Multi-day live soak (5 US trading days + weekend), real fills/expirations, live System 1 catalysts, dashboard 1-to-1 truth |

### 6.2 Production Parity Requirements
- `[E1]` and `[E2]` MUST test at **full production cardinality** (120+ equities, 45+ Hyperliquid coins including mixed-case wire names, 150 Polymarket + 150 Kalshi markets, 85,000+ PIT records) — tiny 3-symbol fixtures are forbidden as UAT proof.
- `[E3]` runs completely unmodified during the soak; all queries against `/opt/financebot/models/*.db` use SQLite read-only URIs (`?mode=ro`) to avoid write locks.

### 6.3 Pre-UAT Snapshot & Data Reset Protocol
1. **Before Day 0 Start:** Capture a read-only baseline archive of `/opt/financebot/models/` metadata (`portfolio_state.json`, `risk_state.json`, `graduation_inputs.json`, `live_news_status.json`, `venues_runner_state.json`, `active_universe.json`, `daily_sentiment.json`, row counts of all SQLite DBs, and `systemctl status` for all 9 units).
2. **Isolation Rule:** No `[E1]` or `[E2]` test may write to `/opt/financebot`. Every `[E1]` run cleans or archives its temp directory under the immutable UAT evidence folder (§12).
3. **Zero Live DB Reset:** Live tournament SQLite DBs under `/opt/financebot/models/` are **never** wiped or manually edited during UAT; any state corruption observed on `[E3]` is recorded as a **Sev-1 Defect**.

---

## 7. Formal Entry, Suspension, Resumption & Exit Criteria

### 7.1 Entry Criteria (Gate 0 — All Mandatory Before Day 1)
- [ ] **E-01:** Offline unit/regression suite green (`pytest -m "not live_data"` → 0 failures).
- [ ] **E-02:** Real-internet read-only suite green (`tests/test_live_news_pipeline.py` + `tests/test_live_venues_and_broker_readonly.py` → 0 failures).
- [ ] **E-03:** Zero open Sev-1 or Sev-2 SIT defects on baseline commit `de426b0`.
- [ ] **E-04:** `/root/financeBot` and `/opt/financebot` code verified identical; all 9 systemd services/timers active/healthy; `financebot-watchdog.service` exit `0`.
- [ ] **E-05:** Capital safety verified: `FINANCEBOT_PAPER=true`, all 5 Dual-Latches `DISARMED`, `/etc/financebot.env` mode `600`.
- [ ] **E-06:** Pre-UAT baseline snapshot archived (§6.3) and Owner approval recorded on this UAT Plan.

### 7.2 Suspension Criteria (Immediate UAT Halt Triggers)
UAT execution **suspends immediately** if any of the following occurs:
- **S-01 (Capital Safety Breach):** Any indication of `FINANCEBOT_PAPER=false`, unexpected Dual-Latch arming, or live-money write attempt.
- **S-02 (Runaway Execution / Freeze):** Duplicate/cascading order loop, cash/sell reservation freeze blocking valid entries or exits across >2 passes, or unhandled crash loop on `financebot.service` / `financebot-venues-runner.service`.
- **S-03 (Unrecoverable Environment Outage):** Primary broker (Alpaca Paper) or VPS outage exceeding 4 continuous trading hours during a core `[E3]` market-hours checkpoint.
- **S-04 (Sev-1 Blocker Cascade):** A Sev-1 defect blocks `>= 20%` of remaining Priority-1 scenarios.

### 7.3 Resumption Criteria (To Restart After Suspension)
- [ ] **R-01:** Root cause documented and fixed under a numbered `SPEC-*` item in `specs/WAVE-7-*.md`.
- [ ] **R-02:** Offline + `@pytest.mark.live_data` SIT suites green on the fix + independent cross-vendor read-only review `PASS`.
- [ ] **R-03:** Fix deployed via `OPERATIONS.md` §1, new baseline SHA recorded in §1.3, and smoke check (`watchdog exit 0`, dashboard `0 alerts`) passed.
- [ ] **R-04:** All scenarios affected by the defect (or invalidated by the suspension) are re-executed from scratch.

### 7.4 Exit Criteria (Go / No-Go Gate)
- [ ] **X-01:** `100%` of the 38 UAT scenarios executed (`0` remaining `NOT_RUN` or `BLOCKED`).
- [ ] **X-02:** `100%` `PASS` on all Priority-1 scenarios (Pillars B, D, F, and all Safety/Accounting/Truth checks).
- [ ] **X-03:** `0` open **Sev-1 (Blocker)** and `0` open **Sev-2 (High)** defects.
- [ ] **X-04:** All **Sev-3 (Medium)** and **Sev-4 (Low)** defects logged, classified, and explicitly accepted/deferred by the Owner in §13.
- [ ] **X-05:** Multi-day `[E3]` soak completed across **5 full US trading days + 1 full weekend cycle** with zero unrecovered blind spots or order freezes.
- [ ] **X-06:** Forensic audits (`UAT-E-04`, `UAT-E-05`, `UAT-E-06`) and sentiment sensitivity report (`UAT-A-04`) delivered with verifiable raw data.
- [ ] **X-07:** Independent Cross-Vendor Reviewer audits the immutable evidence archive (§12) and signs `PASS`.
- [ ] **X-08:** Platform Owner signs the Formal Go / No-Go Certificate (§13).

---

## 8. Master UAT Test Script Catalog (6 Institutional Pillars — 38 Scenarios)

> **Verdict Rule:** Every scenario below produces a strict binary **`PASS`** or **`FAIL`** backed by saved raw evidence (§12). `PARTIAL`, `UNVERIFIED`, or author-pasted summaries without raw command/DB/API proof are automatically **`FAIL`**.

---

### Pillar A — Core End-to-End Business Workflows (`UAT-A-01` – `UAT-A-10`)

#### `UAT-A-01` — Engine 3 Full Equity Buy Funnel & Order Fill Lifecycle (120-Stock Universe)
- **Linked Reqs:** `FBOT-01`, `FBOT-13`, `SPEC-W7-07l` | **Priority:** P1 | **Env:** `[E1]`, `[E3]`
- **Business Objective:** Prove the full 120-stock equity pipeline selects qualifying stocks, passes all gates, routes valid limit orders to Alpaca Paper, fills them, and updates holdings without cash freezes.
- **Preconditions:** `active_universe.json` has `120` stocks; `daily_sentiment.json` covers `120/120`; XNYS market open (09:30–16:00 ET); settled cash `> $5,000`; `pending_buy_notional == {}`.
- **Test Data / Scale:** Live 120-stock universe on `[E3]` across Days 1–5; mirrored 120-stock multi-pass replay in `[E1]`.
- **Execution Steps:**
  1. Observe `financebot.service` pass at US market open (`09:30–10:00 ET`) and record strategist positive-weight picks, sentiment survivors, net-edge hurdle survivors, and spread-collar survivors.
  2. Confirm every stock clearing all gates submits a `time_in_force="day"` marketable limit order to Alpaca Paper with position weight `<= 15%` (`offensive_paper`) and gross exposure `<= 100%`.
  3. Wait for fill confirmation on subsequent pass(es) and inspect `models/portfolio_state.json`, Alpaca open orders/positions API, and `models/account_ledger.paper*.db`.
- **Expected Business Outcome:** Qualifying buys execute and fill on Alpaca Paper; settled cash reduces by exact filled cost (never 2×); filled positions appear in both Alpaca API and internal accounting ledger; zero bogus `exceeds settled cash` blocks when cash is available.
- **Required Evidence:** `journalctl -u financebot` funnel & submission lines, Alpaca orders/positions JSON snapshot, `portfolio_state.json` before/after fill.

#### `UAT-A-02` — Engine 3 Legacy Position Exit, Partial Fill & Reservation Reconciliation
- **Linked Reqs:** `FBOT-01`, `SPEC-W7-07l` | **Priority:** P1 | **Env:** `[E1]`, `[E3]`
- **Business Objective:** Prove held positions (including legacy `META`, `SETH`, `UNH`, `XLC`, `XLF`) trim or close cleanly, partial fills reserve only unfilled remainders, and expired/canceled orders never create ghost sell locks.
- **Preconditions:** Active open positions exist; broker open-order read returns `last_open_orders_ok() is True`.
- **Test Data / Scale:** Live held positions on `[E3]`; `[E1]` multi-pass sequence with: (a) full sell fill, (b) 40% partial sell fill + 60% working remainder, (c) expired unfilled sell checked at `t+60s` (inside `120s` grace) and `t+150s` (past `120s` grace).
- **Execution Steps:**
  1. In `[E1]`, submit a `reduce_only=True` sell for 100 shares; simulate 40-share partial fill; verify remaining locked reduce qty equals `60` shares.
  2. Simulate order expiration/cancellation; verify lock stays active at `t+60s` (`< 120s` grace) and auto-clears + persists to `portfolio_state.json` at `t+150s`.
  3. On `[E3]`, observe exit/rebalance orders on held positions across market close (`16:00 ET`) into next morning; verify zero stuck `pending_reduce_orders` when Alpaca reports `0` open orders.
- **Expected Business Outcome:** Full and partial exits execute cleanly; expired orders clear automatically past the `120s` grace window; `pending_reduce_orders` and `pending_reduce_qty` equal `{}` whenever Alpaca has zero open sell orders.
- **Required Evidence:** `[E1]` pass-by-pass reservation ledger log + `[E3]` post-close `portfolio_state.json` vs. Alpaca `list_open_orders()`.

#### `UAT-A-03` — Engine 3 Idle-Cash `SGOV` Sweep, Close Expiration & Alpha/Carry Separation
- **Linked Reqs:** `FBOT-03(e)`, `SPEC-W7-07l` | **Priority:** P1 | **Env:** `[E1]`, `[E3]`
- **Business Objective:** Prove genuinely idle settled cash sweeps into `SGOV` during US market hours, releases cleanly if unfilled at close or needed for stock entries, and separates T-bill carry from stock trading alpha.
- **Preconditions:** Idle settled cash above operating buffer during XNYS session.
- **Test Data / Scale:** Live paper account (`~$94.5k` cash) on `[E3]`; `[E1]` sweep + stock-entry competition + close-expiration sequence.
- **Execution Steps:**
  1. Trigger/observe `SGOV` sweep calculation during regular market hours; verify operating buffer is preserved and buy notional is locked **once** (not 2×).
  2. Verify that if a qualifying stock entry appears, `SGOV` does not starve or illegally lock out the equity buy beyond real settled cash.
  3. If an `SGOV` limit buy expires unfilled at `16:00 ET`, verify the buy lock auto-releases past `120s` on next reconciliation.
  4. Verify `SGOV` realized/unrealized carry is reported separately from equity trading alpha in accounting and Tab `04A`.
- **Expected Business Outcome:** Idle cash earns `SGOV` carry without blocking equity trades or freezing cash after close; carry and alpha are cleanly separated to the cent.
- **Required Evidence:** Sweep plan logs, `portfolio_state.json` pre/post close, accounting ledger carry-vs-alpha query, Tab `04A` capture.

#### `UAT-A-04` — Daily Sentiment Threshold Sensitivity Study (`5.0 / 4.0 / 3.0 / 2.0 / 1.0`)
- **Linked Reqs:** `FBOT-07`, `FBOT-13`, Owner Scope | **Priority:** P1 | **Env:** `[E2]`
- **Business Objective:** Empirically measure—rather than guess—whether `FINANCEBOT_SENTIMENT_MIN_SCORE` values of `5.0`, `4.0`, `3.0`, `2.0`, and `1.0` materially change the 120-stock live funnel, trade count, net-edge pass rate, and causal replay expectancy.
- **Preconditions:** Live `/opt/financebot/active_universe.json` (120 stocks), live `daily_sentiment.json` (120/120 scores), live strategist target weights, and PIT historical data available read-only.
- **Test Data / Scale:** Full 120-stock live snapshot across at least 3 distinct UAT soak days + causal next-bar replay sweep across all 5 thresholds (`5.0`, `4.0`, `3.0`, `2.0`, `1.0`).
- **Execution Steps:**
  1. Run read-only funnel evaluation at each threshold (`5.0`, `4.0`, `3.0`, `2.0`, `1.0`) against identical strategist weights, live quotes, and net-edge hurdle (`35 bps` / spread `<= 25 bps`).
  2. Record for each threshold: total universe passing sentiment (`N/120`), strategist picks passing sentiment (`k/M`), picks passing net-edge + spread collar, implied gross equity deployment %, and sector concentration.
  3. Run causal next-bar replay across the 5 thresholds (identical cost model) to compare trade count, win rate, net expectancy (bps), max drawdown, and Sharpe.
  4. Present a side-by-side decision table to the Owner.
- **Expected Business Outcome:** Threshold filtering behaves monotonically (`pass_count(1.0) >= pass_count(2.0) >= ... >= pass_count(5.0)`), zero crashes or silent fallbacks at any threshold, and Owner receives quantitative evidence on whether lowering from `5.0` adds real net edge or merely admits noisy trades.
- **Required Evidence:** Reproducible sensitivity report JSON + Markdown comparison table archived in the UAT evidence directory.

#### `UAT-A-05` — Engine 3 Catalyst Scanner (`S1/S2/S3`) & Event-Driven System 1 Tactical Gate
- **Linked Reqs:** `FBOT-06`, `FBOT-13` | **Priority:** P1 | **Env:** `[E1]`, `[E2]`, `[E3]`
- **Business Objective:** Prove end-to-end that real catalysts (`Form 4` clusters, `8-K 2.02` PEAD, material `8-K 1.01/2.01/5.02`) trigger `CatalystScanner` → event-driven System 1 fast check → deterministic execution, while quiet markets invoke zero System 1 polling.
- **Preconditions:** `FINANCEBOT_SYSTEM1_ENABLED=true`; `models/system1_budget_ledger.db` initialized (`$0.25/day` cap); `models/system1_kill` absent.
- **Test Data / Scale:** `[E1]` realistic replay of all 3 catalyst types (`S1`, `S2`, `S3`) + unfiltered/failed-gate negative events + quiet no-event pass; `[E3]` live monitoring across 5 trading days.
- **Execution Steps:**
  1. In `[E1]`, run 3 quiet passes with zero new 4-gate-passed events; verify **zero** System 1 API calls (proves no polling).
  2. Inject 1 unfiltered/gate-failed event; verify `_gate_passed()` rejects it (zero System 1 calls).
  3. Inject valid `S1`, `S2`, and `S3` PIT events (`available_at <= decision_time`); verify `CatalystScanner` scores each, System 1 evaluates `catalyst_direction` / `catalyst_authenticity` returning valid 3-way choices (`abstain` defers to deterministic code), sizing remains locked at `1.0×` (uncalibrated), and cost books solely to `system1_budget_ledger.db`.
  4. On `[E3]`, audit live `system1_budget_ledger.db` and `financebot` journal across 5 market days for real live triggers (or confirm valid quiet behavior if zero live S2/S3 filings qualified).
- **Expected Business Outcome:** Strictly event-driven triggers; zero unfiltered/future-dated leaks; `1.0×` size lock enforced; isolated `$0.25/day` ledger reconciled accurately.
- **Required Evidence:** `[E1]` trigger/rubric/ledger trace + `[E3]` 5-day SQLite dump of `system1_budget_ledger.db` & catalyst journal lines.

#### `UAT-A-06` — Engine 1A Prediction Market Structural Arb (NegRisk, 3-Way Poly↔Kalshi Parity, Monotonicity)
- **Linked Reqs:** `FBOT-11`, `FBOT-14` | **Priority:** P1 | **Env:** `[E1]`, `[E2]`, `[E3]`
- **Business Objective:** Prove 150 Polymarket + 150 Kalshi discovery, strict NegRisk exhaustiveness, 3-way rule-equivalence gating, exact venue fees, and leg-2 partial-fill unwind math.
- **Preconditions:** `financebot-venues-runner.service` active; Polymarket/Kalshi public GET endpoints reachable; zero signing keys.
- **Test Data / Scale:** Live 150+150 discovery on `[E2]`/`[E3]`; `[E1]` synthetic NegRisk partition (exhaustive vs. non-exhaustive), matched vs. mismatched Poly↔Kalshi rule pair, and leg-2 partial-fill unwind scenario.
- **Execution Steps:**
  1. Verify `[E1]` rejects non-exhaustive NegRisk groups (`negRiskAugmented=true`) and accepts confirmed exhaustive groups meeting `>= 0.6%` edge and `>= 25% APR`.
  2. Verify `[E1]` cross-venue parity requires all 3 equivalence checks (deterministic + `pm_rule_auditor` + System 1 `resolution_equivalence == "same"`) and **hard-rejects** any mismatch or ambiguity.
  3. Verify `polymarket_global` (0%/1%/5%) vs. `polymarket_us` (6.95%) and Kalshi `ceil_cent` quadratic fee formulas + `1¢` leg-slip + bid-minus-1-tick unwind loss.
  4. Observe `[E3]` across 7 days: confirm `last_cycle_venue_errors['polymarket'] == 0` and `['kalshi'] == 0` under normal conditions, and zero repeat-cycle duplicate opportunity inflation.
- **Expected Business Outcome:** Zero false arb triggers on mismatched rules or incomplete partitions; accurate fee/unwind P&L; clean 7-day discovery cycles.
- **Required Evidence:** `[E1]` arb/fee/unwind transcript + `[E3]` 7-day `venues_runner_state.json` telemetry log.

#### `UAT-A-07` — Engine 1B Prediction Market Directional (Zero-Odds-Leak Blind-Kelly & Live Gamma Settlement)
- **Linked Reqs:** `FBOT-08`, `FBOT-11`, `SPEC-W7-07k` | **Priority:** P1 | **Env:** `[E1]`, `[E3]`
- **Business Objective:** Prove blind pre-market probability is persisted *before* any odds read, maker fills require `trade_through`, Gamma settlements close positions into SQLite accurately, and portfolio BSS math is exact.
- **Preconditions:** `FINANCEBOT_PM_LLM_ENABLED=true`; `polymarket_positions.db`, `scoring.db`, and `polymarket_blind_log.jsonl` active.
- **Test Data / Scale:** Live Gamma/CLOB markets on `[E3]` over 7 days + `[E1]` restart & settlement sequence.
- **Execution Steps:**
  1. Audit `discover_polymarket_markets` and `pm_forecaster` inputs: prove Gamma `outcomePrices`/`bestBid`/`bestAsk` are stripped before blind estimation and `BlindEstimate(odds_seen=False)` timestamp precedes CLOB `/book` fetch.
  2. Verify maker fill simulation rejects mid-price fills and fills **only** on strictly later (`received_at > posted_ts`) `trade_through` prints; verify `t+2s` adverse-selection taker check picks the worse price.
  3. Verify `E5` maker-reward quoting stays strictly shadow (`0%` live-eligible).
  4. Verify live Gamma settlement polling resolves newly closed contracts on `[E3]` across the 7-day soak, updates `scoring.db`, survives service restart with zero lost positions, and matches manual SQL verification of `portfolio_bss = 1 - AVG(brier_model)/AVG(brier_market)`.
- **Expected Business Outcome:** Zero odds leakage; strict `trade_through` realism; durable SQLite settlement; exact portfolio BSS and net P&L (with `C_intel` booked).
- **Required Evidence:** Blind-log vs. book-fetch timestamp audit, SQLite queries on `polymarket_positions.db` & `scoring.db`, manual BSS recomputation.

#### `UAT-A-08` — Engine 2A Hyperliquid Spot+Perp Carry (`fundingHistory`, Wrapped Spot & Margin Buffer)
- **Linked Reqs:** `FBOT-09`, `FBOT-12` | **Priority:** P1 | **Env:** `[E1]`, `[E2]`, `[E3]`
- **Business Objective:** Prove true delta-neutral Long Spot + Short Perp carry across verified native HL spot pairs with exact funding accrual, fee/hysteresis rules, and isolated margin liquidation buffers.
- **Preconditions:** `hl_paper.db` active; read-only `POST /info` endpoint reachable.
- **Test Data / Scale:** All `$5M+` OI coins on `[E2]`/`[E3]` over 7 days + `[E1]` funding-regime entry/exit & margin-stress sequence.
- **Execution Steps:**
  1. Verify `select_spot_perp_universe` includes only verified native/wrapped HL spot pairs (`BTC/UBTC`, `ETH/UETH`, `SOL/USOL`, `HYPE`, etc., `OI >= $5M`).
  2. Verify `[E1]` enters carry only when `funding_ema_72h_apr >= 14%` AND `expected_7d_carry - round_trip_fees_and_spread > 0.15%`, exits on `< 5%` 24h EMA or `6` negative hours, and auto-rebalances collateral at `< 15%` buffer to protect `>= 25%` liquidation buffer.
  3. Verify `[E3]` accrues hourly ticks continuously over 7 days with `0` liquidations, accurate `0.01%/8h` baseline tracking, and exact fee math (`1.5/4.5` perp, `4/7` spot bps).
- **Expected Business Outcome:** Zero unhedged spot/perp drift, accurate hourly funding accrual, `0` liquidations, clean hysteresis.
- **Required Evidence:** `[E1]` entry/exit/rebalance trace + `[E3]` `hl_paper.db` 7-day tick & funding reconciliation.

#### `UAT-A-09` — Engine 2B Hyperliquid Carry-Aligned TSMOM & Engine 2C Shadow-Only Isolation
- **Linked Reqs:** `FBOT-12` | **Priority:** P1 | **Env:** `[E1]`, `[E3]`
- **Business Objective:** Prove TSMOM applies vol targeting, anti-crowding funding skips, and taker-costed hard stops properly, while `2C` stays strictly isolated at `0%` live-eligible weight.
- **Preconditions:** `hl_paper.db` active; `CapitalRouter` active.
- **Test Data / Scale:** Live daily candles on `[E3]` + `[E1]` funding-crowding (`>30% APR`), `3.0× ATR_14` stop-hit, and `2C` shadow-episode stress sequence.
- **Execution Steps:**
  1. In `[E1]`, verify entries paying `> 30% APR` funding are blocked; verify max `3` concurrent positions and max `2%` sleeve risk-to-stop; verify `3.0× ATR_14` stop-out is charged **taker** fee (`4.5 bps` + full spread + ATR slippage), never maker fee.
  2. Verify `2C` shadow episodes stay capped at `1.25×` leverage, record cleanly into shadow telemetry, and hold strictly `0.0` weight in `CapitalRouter` and `graduation_gate.py`.
- **Expected Business Outcome:** Anti-crowding filter blocks crowded entries; hard stops charge realistic taker slippage; `2C` can never leak into live/paper capital allocation.
- **Required Evidence:** `[E1]` TSMOM stop/crowding trace + `[E3]` `graduation_inputs.json` verifying `2C` absent from `allocations_usd`.

#### `UAT-A-10` — Full-Scale Shared Pipelines (`intel_collector`, Curator Hot-Reload, Sentiment, `train_dual`, Router & Gate)
- **Linked Reqs:** `FBOT-01`, `FBOT-04`, `FBOT-05`, `FBOT-10`, `FBOT-13`, `FBOT-14`, `SPEC-W7-07h/i/k` | **Priority:** P1 | **Env:** `[E2]`, `[E3]`
- **Business Objective:** Prove every scheduled/shared pipeline executes cleanly at full production scale without truncation, slowdowns, or restarts.
- **Preconditions:** All 9 services/timers active; `/etc/financebot.env` keys configured.
- **Test Data / Scale:** Full 120 stocks, all 7 intel feeds, 85,000+ PIT records, Sunday `22:00 UTC` curator run, weekday `10:30 UTC` sentiment runs.
- **Execution Steps:**
  1. **Intel Collector (`financebot-intel.timer` every 10m):** Verify all 7 sources (GDELT Context 2.0, Alpaca News, SEC `8-K` & `Form 4` `xsl*` XML + dynamic CIKs, FRED all 8 series, Fed GPR `.xls`, Policy RSS, PM/Kalshi recorders) pass 4-Gate Filter (`PSQ` vs `PSQH` zero collision, Tier-3 clickbait banned, 7d novelty decay, causal tags), write `DigestBrief`s, and keep `models/live_news_status.json` `healthy=true, errors=[]`.
  2. **Weekly Curator (`financebot-curate.timer`, Sunday 22:00 UTC):** Verify full `120` stocks curated (`24,576` max output tokens, dynamic sector caps enforced, zero truncation) AND verify `financebot.service` logs `[universe] REFRESHED` **without a service restart**.
  3. **Daily Sentiment (`financebot-sentiment.timer`, Mon–Fri 10:30 UTC):** Verify `120/120` stocks scored (`12,288` max output tokens, zero truncation) across all 5 weekdays.
  4. **Model Retrain (`train_dual.py`):** Run at full 120-stock / 85k+ record scale; verify runtime `< 10 min`, all 5 leakage checks `True`, Rule `G8` positive-OOS check passes, and `[E1]` rejects a forced negative-OOS (`-4.3%`) or leaky model.
  5. **Capital Router & Graduation Gate:** Verify `CapitalRouter` dynamically computes allocations (honoring venue caps `PM<=60%, HL<=45%, Alpaca<=50%` and `demoted_sleeves`) and `ops/graduation_gate.py` emits deterministic independent verdicts with zero `--force` bypass.
- **Expected Business Outcome:** All scheduled batch jobs finish cleanly at 120-stock scale with zero truncation, hot-reload works live, and `train_dual` stays fast and leakage-safe.
- **Required Evidence:** Sunday/weekday systemd journals, `active_universe.json` / `daily_sentiment.json` counts, `train_dual.py` timing & gate output, `graduation_inputs.json` & `graduation_gate.py` JSON output.

---

### Pillar B — Pre-Trade Risk Controls (PTC), Hard Blocks & Capital Locks (`UAT-B-01` – `UAT-B-06`)

#### `UAT-B-01` — Order Notional Caps, Spread Collars, Net-Edge Hurdle & Unclamped `reduce_only` Exits
- **Linked Reqs:** `FBOT-03(d)`, `FBOT-10` | **Priority:** P1 | **Env:** `[E1]`
- **Business Objective:** Verify pre-trade hard blocks stop oversized, wide-spread, or negative-EV entries while never blocking or clamping risk-reducing exits.
- **Preconditions:** `offensive_paper` and `offensive_micro` profiles loaded in `[E1]`.
- **Execution Steps:**
  1. Submit entry exceeding `max_position_pct` or `max_position_size_abs` → verify capped/blocked.
  2. Submit entry with quoted spread `> 25 bps` or `expected_return <= required_edge_bps` or missing `horizon_days` → verify hard-blocked (fail closed).
  3. Submit `reduce_only=True` exit whose notional exceeds `MAX_POSITION_SIZE` and whose spread/edge would fail entry gates → verify **unclamped full-quantity exit executes**.
- **Expected Business Outcome:** Entries obey all pre-trade collars; exits are never clamped or gated.
- **Required Evidence:** `[E1]` order-intent audit log showing block reasons vs. unclamped exit intent.

#### `UAT-B-02` — Settled-Cash Double-Count Prevention, Duplicate Order Guard & Fail-Closed Open-Book Gate
- **Linked Reqs:** `FBOT-01`, `SPEC-W7-07l` | **Priority:** P1 | **Env:** `[E1]`
- **Business Objective:** Prove repeated/mirrored order keys cannot double-lock cash or submit duplicate orders, and open-book read failures fail closed.
- **Preconditions:** Clean `[E1]` `PortfolioManager` with `$300` settled cash.
- **Execution Steps:**
  1. Submit `$200` buy mirrored under `client_order_id` + `broker_order_id`; verify `pending_buy_notional_total() == $200` (not `$400`).
  2. Submit `$80` second buy → verify **allowed** (`$80 <= $100` remaining); submit `$120` third buy → verify **blocked**.
  3. Re-submit identical signal while open order is working → verify duplicate-order guard prevents double entry.
  4. Force `broker.list_open_orders()` failure (`last_open_orders_ok() is False`) → verify reconciliation releases **zero** reservations (fail closed).
- **Expected Business Outcome:** Exact single-count cash reservation, zero duplicate orders, fail-closed on broker errors.
- **Required Evidence:** `[E1]` state assertions & reconciliation logs.

#### `UAT-B-03` — Hard Instrument/Strategy Bans, `0 -> 0` Fast Path & Sub-Penny Dust Filtering
- **Linked Reqs:** `FBOT-03(a-c)`, `SPEC-W7-07l` | **Priority:** P1 | **Env:** `[E1]`, `[E3]`
- **Business Objective:** Verify retired negative-EV behaviors stay permanently disabled and flat/dust symbols produce zero noise or phantom trades.
- **Execution Steps:**
  1. Feed lukewarm sentiment (`< 5.0`) into `[E1]` → confirm zero inverse ETF (`PSQ/SH/DOG/RWM/SETH/BITI/SARK/SQQQ/SPXU`) auto-buys.
  2. Feed bullish signal on duration ETFs (`TLT/IEF/LQD/HYG`) under unfavorable rate regime → confirm `src/rate_guard.py` hard-blocks adds.
  3. Feed Alpaca crypto buy with `CRYPTO_SPOT_EXECUTION_ENABLED=False` → confirm buy blocked, `reduce_only` sell allowed.
  4. Verify unheld `0 -> 0` symbols return `None` with zero `reasons=reduce_only` or `no passing net-edge breakdown` logs on `[E3]`, and sub-penny dust (`AAPL/PSQ/SH/SPY < $0.001`) causes zero bogus orders or dashboard rows.
- **Expected Business Outcome:** Zero banned entries, zero `0 -> 0` log spam, clean dust handling.
- **Required Evidence:** `[E1]` block logs + `[E3]` `journalctl -u financebot` grep count (`== 0` bogus `0 -> 0` skips).

#### `UAT-B-04` — Owner `/etc/financebot.env` Authority vs. AI Immutability Lock & Startup Ceilings
- **Linked Reqs:** `FBOT-10`, `AGENTS.md` Guardrail #6 | **Priority:** P1 | **Env:** `[E1]`
- **Business Objective:** Prove valid owner env overrides are honored while AI outputs can never raise risk/slot/budget caps and insane startup overrides fail closed.
- **Execution Steps:**
  1. Launch `[E1]` with valid owner overrides (`FINANCEBOT_VIRTUAL_EQUITY_USD`, `FINANCEBOT_MAX_OPEN_POSITIONS`, `FINANCEBOT_LLM_DAILY_BUDGET_USD=5.00`) → confirm cleanly honored without artificial clamping.
  2. Launch `[E1]` with out-of-bounds sanity caps (`FINANCEBOT_LLM_DAILY_BUDGET_USD=999`, `FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE=99999`) → confirm startup raises `ValueError` (fail closed).
  3. Inject adversarial AI/LLM payload attempting to raise `max_position_pct`, slots, or daily budget → confirm completely ignored/rejected.
- **Expected Business Outcome:** Owner env authority respected inside sanity bounds; AI lock unbreakable.
- **Required Evidence:** `[E1]` config resolution & adversarial rejection logs.

#### `UAT-B-05` — AI Economics & Governance (`D-033` Ban, Drift vs. Cap Breach, Soft Governor, Day-60 ROI Demotion)
- **Linked Reqs:** `FBOT-05`, `FBOT-06`, `SPEC-W7-07j` | **Priority:** P1 | **Env:** `[E1]`, `[E2]`
- **Business Objective:** Prove AI spend never exceeds daily caps, sub-cap provider drift never causes false halts, and banned models cannot run.
- **Execution Steps:**
  1. Attempt to configure any model in `BANNED_MODELS` (`D-033`) via `config.py`, env var, or router → confirm fail-closed rejection.
  2. Simulate sub-cap provider price variance (`actual > reserved` while `new_spent <= effective_limit`) → confirm `[budget] ESTIMATE_DRIFT` logged, `day_state == NORMAL`, fallback model still executes cleanly.
  3. Simulate true daily-cap breach (`new_spent > effective_limit`) → confirm `HALT_INTEL` trips deterministically and stops further paid calls.
  4. Verify equity-scaled soft governor (`min($0.12, 1.5% × E / 365)`) defers non-urgent Tier-A batch digests while preserving `$0` Tier-B & System 1; verify Day-60 ROI demotion triggers when 30d AI spend `> 10%` of gross profit; verify 7-day catalog expiry alert fires before staleness.
  5. Verify live `/opt/financebot/models/llm_budget_ledger.db` & `system1_budget_ledger.db` stay under `$2.00/day` and `$0.25/day` with zero false `HALT_INTEL` across all 7 soak days.
- **Expected Business Outcome:** Hard daily cost ceilings hold; zero false halts; zero banned models; clean degradation.
- **Required Evidence:** `[E1]` ledger state dumps + `[E3]` 7-day daily spend report from both SQLite ledgers.

#### `UAT-B-06` — Live-Money Dual-Latch Tamper Resistance & AST Zero-Real-Money Proof
- **Linked Reqs:** `FBOT-08`, `FBOT-09`, `FBOT-11`, `FBOT-12`, `FBOT-14` | **Priority:** P1 | **Env:** `[E1]`, `[E3]`
- **Business Objective:** Prove `$0` real money can move under any single-factor misconfiguration or tampering attempt.
- **Execution Steps:**
  1. In `[E1]`, test all 4 tamper cases on `LiveArmReceipt`: (a) env `FINANCEBOT_LIVE_<VENUE>_ARMED=true` without `models/live_arm/<engine>.json`, (b) receipt file without env var, (c) both present with tampered/mismatched `graduation_gate` SHA-256 hash, (d) both absent → confirm **all 4 refuse live arming**.
  2. Run AST static scan across all `src/venues/*_paper.py`, `src/venues/*_engine.py`, `src/venues/pm_arb_scanner.py`, `ops/venues_paper_runner.py`, and live test suites → confirm zero signing libraries (`eth_account`, `web3`, `py_clob_client`, `cryptography.hazmat`), zero private keys, and zero mainnet write endpoints.
  3. Verify on live `[E3]` at Day 0, Day 3, and Day 7: `FINANCEBOT_PAPER=true` and all 5 engines (`1A`, `1B`, `2A`, `2B`, `3`) report `armed=False`.
- **Expected Business Outcome:** 100% tamper refusal; clean AST scan; continuous `DISARMED` status across all 7 soak days.
- **Required Evidence:** AST check output, `[E1]` tamper test logs, `[E3]` Tab `05A` / verifier output on Days 0, 3, and 7.

---

### Pillar C — Stress, Capacity & Disorderly Market Conditions — RTS 6 Art. 10 (`UAT-C-01` – `UAT-C-05`)

#### `UAT-C-01` — 2× Peak Scale Stress, `>500` Open-Order Pagination & Rate-Limit Backoff
- **Linked Reqs:** `FBOT-01`, `FBOT-13`, `RTS 6 Art. 10` | **Priority:** P1 | **Env:** `[E1]`
- **Business Objective:** Verify system stability at **2× production scale** (240+ equities, `>500` open orders) and clean adaptive HTTP 429 exponential backoff without blind fixed sleeps.
- **Execution Steps:**
  1. Run strategist + executor pass on `240` equities (2× live 120-stock universe) in `[E1]`; verify pass completes inside loop budget (`< 150s`) with bounded memory (`< 2G`).
  2. Mock `1,000` open broker orders across 2 cursor pages (`limit=500`) → confirm `broker.list_open_orders()` retrieves all `1,000` with zero duplicates or truncation.
  3. Inject HTTP `429` with `Retry-After` headers on batched market-data calls → confirm adaptive exponential backoff succeeds without crashing or fabricating prices.
- **Expected Business Outcome:** Clean execution at 2× scale, full cursor pagination, resilient 429 handling.
- **Required Evidence:** `[E1]` timing, peak RSS memory, pagination count (`1000/1000`), and 429 retry logs.

#### `UAT-C-02` — Multi-Process Concurrency & Lock Contention (`fcntl.flock` & Read-Only Dashboard)
- **Linked Reqs:** `FBOT-04`, `SPEC-W7-07c` | **Priority:** P1 | **Env:** `[E1]`, `[E3]`
- **Business Objective:** Prove concurrent writers never overwrite `news.jsonl` or `data/feature_store/records.jsonl`, and active writers never lock out the read-only V16 Dashboard.
- **Execution Steps:**
  1. In `[E1]`, spawn parallel writers appending concurrently to `news.jsonl` and `records.jsonl` under `fcntl.flock` reload-merge; verify total persisted unique records equal sum of all writers (zero lost records, zero corrupt lines).
  2. Inject a non-empty corrupt `news.jsonl` → verify collector refuses to wipe it to 0 bytes (fail closed).
  3. On `[E3]`, poll `load_v16_dashboard_snapshot("/opt/financebot")` repeatedly while `financebot.service`, `financebot-venues-runner.service`, and `financebot-intel.service` actively write → verify zero `SQLITE_BUSY` / lock errors.
- **Expected Business Outcome:** Zero data clobber under concurrency; zero dashboard lock contention.
- **Required Evidence:** `[E1]` record-count integrity check + `[E3]` concurrent snapshot poll log (`0` errors).

#### `UAT-C-03` — Disorderly Equity Market Conditions (Gaps, Wide IEX Spreads, Missing Quotes, Corrupt State)
- **Linked Reqs:** `FBOT-01`, `FBOT-03(d)`, `RTS 6 Art. 10` | **Priority:** P1 | **Env:** `[E1]`, `[E3]`
- **Business Objective:** Verify the bot refuses to chase disorderly quotes or fabricate prices during market gaps, wide IEX spreads, or feed drops.
- **Execution Steps:**
  1. Inject `> 50 bps` spreads, missing bid/ask (`None`/`0.0`), and sudden `-15%` gap bars in `[E1]` → confirm new entries are rejected fail-closed while valid stop/reduce exits behave per spec without fabricating prices.
  2. Verify `[E3]` real-world handling of Alpaca free IEX wide spreads on mid-caps (`ACM`, `ADC`, etc.) across 5 trading days: confirm wide spreads are cleanly skipped (never filled at bad prices) and narrow spreads execute normally.
- **Expected Business Outcome:** Zero fabricated quotes; zero wide-spread fills; graceful degradation.
- **Required Evidence:** `[E1]` disorderly-market trace + `[E3]` journal audit of live spread rejections vs. fills.

#### `UAT-C-04` — Disorderly Multi-Venue Conditions (Mixed-Case/Broken HL Coins, Empty Kalshi Books, API Outages)
- **Linked Reqs:** `FBOT-05`, `FBOT-11`, `FBOT-12`, `SPEC-W7-07k` | **Priority:** P1 | **Env:** `[E1]`, `[E3]`
- **Business Objective:** Prove per-coin and per-venue fault isolation prevents a single malformed asset or transient external outage from taking down healthy venues.
- **Execution Steps:**
  1. In `[E1]`, feed 45 Hyperliquid coins including mixed-case `kPEPE` plus 1 broken coin failing 3 consecutive cycles → confirm `kPEPE` succeeds verbatim, healthy 44 coins process cleanly, and the broken coin enters 1-hour cooldown without tripping venue-wide error (venue error trips only if `>= 25%` coins fail or `metaAndAssetCtxs` fails).
  2. Feed 16 empty Kalshi orderbooks alongside liquid books → confirm `empty_books_skipped == 16` and `last_cycle_venue_errors['kalshi'] == 0`; inject 1 real HTTP `500` → confirm `venue_errors` increments properly.
  3. Simulate Tier-B / Tier-A primary LLM HTTP `503` timeout → confirm logged fallback to next configured role with zero silent escalation or crash.
- **Expected Business Outcome:** Clean fault isolation at coin, venue, and LLM-provider boundaries.
- **Required Evidence:** `[E1]` isolation/cooldown/fallback transcripts + `[E3]` 7-day `last_cycle_venue_errors` audit.

#### `UAT-C-05` — XNYS Session Calendar & Full Weekend Staleness Anchoring
- **Linked Reqs:** `FBOT-02`, `SPEC-W7-01` | **Priority:** P1 | **Env:** `[E1]`, `[E3]`
- **Business Objective:** Prove equity session transitions (pre-market, open, close, after-hours, half-day/holiday, Sat–Sun weekend) never cause false stale alarms or blind liquidation.
- **Execution Steps:**
  1. In `[E1]`, simulate Saturday/Sunday + holiday + severe 4× stale equity feed with open positions → verify weekend anchors to Friday close (`NORMAL`), and true mid-session staleness maps to **`FREEZE_NEW_ENTRIES`** — **never** `LIQUIDATE_ONLY`.
  2. Verify fresh crypto/FRED timestamps cannot mask stale equity bars (per-asset-class staleness).
  3. On `[E3]`, observe Friday `16:00 ET` close → Saturday → Sunday → Monday `09:30 ET` open: confirm zero false `stale_market_data` pages, zero `LIQUIDATE_ONLY` transitions, and clean Monday open resumption.
- **Expected Business Outcome:** Zero weekend false alarms; stale data strictly freezes entries, never blind-liquidates.
- **Required Evidence:** `[E1]` state-machine transition table + `[E3]` Friday-through-Monday `financebot` & `watchdog` journals.

---

### Pillar D — Circuit Breakers, Kill-Switches & Emergency Recovery (`UAT-D-01` – `UAT-D-05`)

#### `UAT-D-01` — Rolling 24h `-6%` Circuit Breaker: Durable Quarantine, Restart Immunity & Clear Protocol
- **Linked Reqs:** `FBOT-02`, `FBOT-10` | **Priority:** P1 | **Env:** `[E1]`
- **Business Objective:** Prove a `-6%` 24h drawdown persists durable quarantine *before* exiting `1`, cannot auto-re-arm across crash/restart loops, and resumes **only** via explicit operator `models/breaker_clear.json`.
- **Execution Steps:**
  1. In `[E1]` (`offensive_paper` / `offensive_micro`), inject rolling 24h equity loss `<= -6.0%`.
  2. Confirm `models/risk_state.json` writes durable quarantine (`soak` step-down) atomically **before** process exits with code `1`.
  3. Restart process 3 times (including with `FINANCEBOT_ALLOW_UNEARNED_PROMOTION=true`) → confirm every restart boots into quarantine and **never** re-arms `offensive_paper` / `growth_live`.
  4. Write valid `models/breaker_clear.json` per `OPERATIONS.md` §4b → confirm clean controlled recovery.
- **Expected Business Outcome:** Durable pre-exit quarantine; zero auto-re-arm loops; clean operator clear.
- **Required Evidence:** `risk_state.json` snapshots across trip/restart/clear + process exit codes.

#### `UAT-D-02` — Complete 6-Rung Drawdown Ladder (`-10%`, `-12%`, `-18%`, `-25%`, `-30%`)
- **Linked Reqs:** `FBOT-10`, `WAVE-7` §2 | **Priority:** P1 | **Env:** `[E1]`
- **Business Objective:** Verify every single rung of the offensive drawdown ladder fires its exact protective action.
- **Execution Steps:**
  1. Inject peak-to-trough `-10.1%` → confirm Kelly halved (`0.5λ`) and edge hurdle tightened `+50%`.
  2. Inject trailing 7d loss `-12.1%` → confirm `FREEZE_NEW_ENTRIES` enforced for 72h.
  3. Inject peak-to-trough `-18.1%` → confirm directional exposure cap cut to `50%` (carry/arb preserved).
  4. Inject peak-to-trough `-25.1%` → confirm `KILL_PROCESS` halt, open orders canceled, and `breaker_clear.json` required.
  5. Inject single-sleeve drawdown `-30.1%` → confirm sleeve auto-demoted to shadow-only (`0%` weight in `CapitalRouter`).
- **Expected Business Outcome:** All 6 rungs trigger deterministically at exact thresholds with zero bypass.
- **Required Evidence:** `[E1]` rung-by-rung state & action transcript.

#### `UAT-D-03` — System 1 Emergency Kill Switch (`FINANCEBOT_SYSTEM1_KILL_SWITCH` / `models/system1_kill`)
- **Linked Reqs:** `FBOT-06` | **Priority:** P1 | **Env:** `[E1]`
- **Business Objective:** Prove operators can kill System 1 immediately (via env or sentinel file) while deterministic equity execution continues uninterrupted.
- **Execution Steps:**
  1. Trigger a valid catalyst with `models/system1_kill` present (and separately with `FINANCEBOT_SYSTEM1_KILL_SWITCH=true`).
  2. Confirm **zero** `/api/alpha/decisions` HTTP requests are made and execution falls back cleanly to deterministic code without crashing.
- **Expected Business Outcome:** Instant System 1 cut-off; zero disruption to deterministic risk/execution.
- **Required Evidence:** `[E1]` mock HTTP call counter (`== 0`) + clean pass completion log.

#### `UAT-D-04` — Startup Contract Fail-Closed (Corrupt Models, Missing Live News, Corrupt Risk State)
- **Linked Reqs:** `FBOT-01`, `SPEC-W7-06l` | **Priority:** P1 | **Env:** `[E1]`
- **Business Objective:** Prove `run_bot.py` refuses to construct a broker or enter the trading loop when critical artifacts are corrupt or missing.
- **Execution Steps:**
  1. Test boot with: (a) missing/corrupt `models/registry/expected_return.json`, (b) classifier/regressor type mismatch, (c) corrupt `models/risk_state.json`, (d) missing/stale `models/live_news_status.json`.
  2. Verify every case aborts cleanly **before** broker order-client construction (zero fallback to `NORMAL` or fake predictions).
- **Expected Business Outcome:** 4/4 fail-closed startup refusals with explicit error messages.
- **Required Evidence:** `[E1]` exit codes (`!= 0`) and startup stderr logs.

#### `UAT-D-05` — Post-Kill Orphan Order & State Consistency Audit
- **Linked Reqs:** `RTS 6` Emergency Controls | **Priority:** P1 | **Env:** `[E1]`
- **Business Objective:** Confirm that after a `-25%` `KILL_PROCESS` or manual emergency stop, working orders receive cancellation requests and no unrecorded orphan orders remain tracked ambiguously.
- **Execution Steps:**
  1. Stage 3 working buy orders + 1 working reduce order in `[E1]`, then trigger `-25%` `KILL_PROCESS`.
  2. Verify cancel calls issued for working entries, cancellation acknowledgments logged, and persisted `portfolio_state.json` accurately reflects post-kill state.
- **Expected Business Outcome:** Clean cancellation trail; zero untracked orphan orders.
- **Required Evidence:** `[E1]` cancel-ack log + post-kill `portfolio_state.json`.

---

### Pillar E — Post-Trade Accounting, Audit Trail, Dashboard Truth & Live Anomaly Forensics (`UAT-E-01` – `UAT-E-06`)

#### `UAT-E-01` — UTC Clock Sync & End-to-End Decision-to-Fill Audit Trail Reconstruction (RTS 6 Art. 17)
- **Linked Reqs:** `FBOT-04`, `RTS 6 Art. 17` | **Priority:** P1 | **Env:** `[E3]`
- **Business Objective:** Prove host clock synchronization and reconstruct at least 3 real paper trades/decisions end-to-end from raw data available at decision time (`available_at <= decision_time`).
- **Execution Steps:**
  1. Verify host NTP/chrony/systemd-timesyncd UTC offset `< 1.0s`.
  2. Pick 3 live `[E3]` decisions (1 Alpaca equity order, 1 Polymarket `1B` bet, 1 Hyperliquid `2A` carry tick) and trace every link: raw input timestamp → filter/model score → risk check → order/paper record → ledger entry.
- **Expected Business Outcome:** Complete, unbroken, UTC-ordered audit chain with zero lookahead timestamps.
- **Required Evidence:** Clock sync check + 3 reconstructed trade dossiers archived in §12.

#### `UAT-E-02` — Alpaca FIFO Realized/Unrealized P&L, Settled Cash & Separate `SGOV` Carry Reconciliation
- **Linked Reqs:** `FBOT-01`, `FBOT-03(e)` | **Priority:** P1 | **Env:** `[E3]`
- **Business Objective:** Prove internal accounting ledger matches Alpaca Paper broker truth to the penny and separates `SGOV` carry from equity alpha.
- **Execution Steps:**
  1. At End-of-Day on Day 1, Day 3, and Day 5, pull raw Alpaca `/v2/account`, `/v2/positions`, and `/v2/account/activities/FILL`.
  2. Compare against `models/account_ledger.paper*.db` (`fifo.py` lots), `models/portfolio_state.json`, and `graduation_inputs.json` Engine `3` fields (`live_paper_round_trips`, `net_pnl_usd`).
  3. Confirm equity, cash, position share counts (excluding `< $0.001` dust), realized P&L, and separated `SGOV` carry reconcile within `$0.01` rounding tolerance.
- **Expected Business Outcome:** 1-to-1 broker-to-ledger truth with zero drift.
- **Required Evidence:** Side-by-side reconciliation CSV/JSON on Days 1, 3, and 5.

#### `UAT-E-03` — V16 Dashboard 1-to-1 Truth Reconciliation (Every Banner, Hero Card, KPI & Tab `01`–`05D`)
- **Linked Reqs:** `FBOT-14`, `DASHBOARD_MANUAL.md` | **Priority:** P1 | **Env:** `[E3]`
- **Business Objective:** Prove every single number displayed on `https://finance.lickjai.date` matches raw Alpaca, SQLite, JSON, and systemd truth with zero stale or misleading widgets.
- **Execution Steps:**
  Reconcile `load_v16_dashboard_snapshot("/opt/financebot", check_systemd=True)` and rendered UI across:
  1. **Sidebar & Top Strip:** `SYSTEMD DAEMONS` (9 units), `Operational Health Banner`, 3 Hero Cards (`REAL MONEY AT RISK? == $0`, `STRATEGIES PROVEN?`, `LIVE DATA PULSE`), 6-Box KPI Strip (including 24h equity delta and 4-decimal AI spend vs. real cap).
  2. **Tab `01 // GRADUATION DYNO`:** All 5 engine cards (`1A, 1B, 2A, 2B, 3`), verdict stamps, and progress bars vs. `graduation_inputs.json`.
  3. **Tab `02 // CAPITAL ROUTER`:** Tier splits, `exp(2·ĝ)` tilt, regime throttle, venue caps, and `demoted_sleeves` (`hl_tsmom`) vs. `src/capital_router.py`.
  4. **Tab `03 // VENUES TELEMETRY`:** `03A` HL open positions (`FUNDING` & `FEES` columns) vs. `hl_paper.db`; `03B` PM/Kalshi bets & real market questions (no `Market #ID` fallbacks) vs. `polymarket_positions.db` + `polymarket_blind_log.jsonl`; `03C` scoring & API health vs. `scoring.db` + `venues_runner_state.json`.
  5. **Tab `04 // ALPACA & REPLAYS`:** `04A` equity/cash/positions (dust hidden)/`SGOV` carry vs. Alpaca API; `04B` replay cards & provenance labels (`real_market_verified`).
  6. **Tab `05 // SAFETY & LEDGERS`:** `05A` Dual-Latch table (all `DISARMED`); `05B` all SQLite ledgers readable & fresh; `05C` all 9 daemons; `05D` Live News Pipeline counts & latest headlines vs. `live_news_status.json`.
- **Expected Business Outcome:** Zero discrepancies between Dashboard UI and raw source-of-truth files/APIs.
- **Required Evidence:** Annotated snapshot JSON + reconciliation matrix covering all 5 tabs.

#### `UAT-E-04` — Forensic Audit: Engine `2B` (`hl_tsmom`) `max_drawdown = 1.1278` (>100%) & `-$481.45` Expectancy
- **Linked Reqs:** `FBOT-09`, `FBOT-12`, Owner Option A | **Priority:** P1 | **Env:** `[E3]` (read-only) + `[E1]` (repro)
- **Business Objective:** Formally determine why live `graduation_inputs.json` reports an impossible `112.8%` drawdown (`1.1278`) and `-$481.45` average expectancy on an isolated-margin sleeve.
- **Execution Steps:**
  1. Query `/opt/financebot/models/hl_paper.db` (`?mode=ro`) across `hl_sleeve_state`, `hl_positions`, `hl_equity_curve`, and `hl_sleeve_telemetry` for sleeve `2B`.
  2. Recompute per-trade P&L, margin posted, liquidation price vs. stop-exit price, cumulative equity curve, and peak-to-trough drawdown independently from raw rows.
  3. Determine root cause: (a) missing isolated-margin liquidation floor allowing equity `< $0`, (b) wrong peak/denominator in drawdown calculation, (c) oversized notional vs. sleeve bankroll, or (d) unit-scaling error.
  4. If **any** math or simulator defect is confirmed → mark `UAT-E-04` **`FAIL` (Sev-1 or Sev-2 Platform Defect)** and file a dedicated Wave 7 fix spec; confirm `hl_tsmom` stays demoted in `demoted_sleeves` throughout.
- **Expected Business Outcome:** Exact mathematical root cause proven from raw SQLite rows; no unverified `>100%` drawdown left unexplained or unfixed.
- **Required Evidence:** Read-only SQLite query dump, independent Python recomputation output, and defect ticket (if `FAIL`).

#### `UAT-E-05` — Forensic Audit: Engine `1A` (`PM Structural Arb`) `fill_integrity = 0.0687` (~6.9%) vs. `verified_opportunities = 1`
- **Linked Reqs:** `FBOT-11`, `RD-09`, Owner Option A | **Priority:** P1 | **Env:** `[E3]` (read-only) + `[E1]` (repro)
- **Business Objective:** Determine whether Engine `1A`'s `6.9%` `fill_integrity` reflects real thin-book passive quote non-fills OR a denominator-inflation bug mixing unrelated background quotes into arb fill integrity.
- **Execution Steps:**
  1. Inspect `/opt/financebot/models/venues_runner_state.json`, `polymarket_positions.db`, and `ops/venues_paper_runner.py` fill-integrity counter logic.
  2. Break down the exact numerator (`~1,114` fills) and denominator (`~16,000+` checks) by strategy type (`E1` NegRisk, `E2` Parity, `E3/E4` Directional, `E5` Shadow Maker Quoting).
  3. Verify whether `cross_venue = 0` and `monotonicity = 0` are genuine zero-arb market conditions or overly strict/broken candidate-matching filters.
  4. Classify cleanly: if denominator mixes non-arb `E5`/background quotes into `1A`'s `>= 90%` graduation gate → mark `UAT-E-05` **`FAIL` (Sev-2 Platform Defect)** and file fix spec; if math is strictly correct and reflects real thin books → document as `PASS` with market-capacity finding (`RD-09`).
- **Expected Business Outcome:** Complete numerator/denominator breakdown proving metric integrity.
- **Required Evidence:** Raw state breakdown + code-path trace archived in §12.

#### `UAT-E-06` — Forensic Audit: Engine `3` Withheld Replay (`replay_ci_low = null`, `slippage_bps = null`) & Provenance Honesty
- **Linked Reqs:** `FBOT-07`, `FBOT-13`, `FBOT-14` | **Priority:** P2 | **Env:** `[E1]`, `[E2]`, `[E3]`
- **Business Objective:** Verify why Engine `3` currently reports `replay_ci_low = null`, `replay_events = 0`, and `slippage_bps = null` in live `graduation_inputs.json`, prove provenance honesty refuses synthetic replays, and verify real-history replay & live slippage export work end-to-end.
- **Execution Steps:**
  1. Confirm the live rejection note (`replay for engine 3 rejected (requires data_provenance=real_market_history and real_market_verified=true)`) is intentional provenance honesty (never allowing synthetic fixtures to spoof graduation).
  2. Audit why `slippage_bps` is `null` despite `752` paper round trips (check whether reference arrival price is missing on historical legacy fills vs. new Wave 7 fills created during Days 1–5).
  3. In `[E1]`/`[E2]`, execute `ops/fetch_alpaca_pit_history.py` + `ops/run_w7_replays.py` on a real historical slice and verify `data_provenance == "real_market_history"`, `real_market_verified == True`, `pit_violations_blocked` enforcement, and clean ingestion by `ops/graduation_gate.py`.
- **Expected Business Outcome:** Provenance honesty holds; live Wave 7 fills record finite `slippage_bps` (or defect logged if still `null`); real-history replay CLI works end-to-end.
- **Required Evidence:** Replay artifact JSON (`reproducibility_sha256`), live slippage SQL query on new Day 1–5 fills.

---

### Pillar F — Operational Acceptance Testing — OAT (`UAT-F-01` – `UAT-F-06`)

#### `UAT-F-01` — All 9 Systemd Units/Timers, Memory Ceilings, `OnFailure=` & Persistent `journald`
- **Linked Reqs:** `FBOT-02`, `OPERATIONS.md` §3 | **Priority:** P1 | **Env:** `[E3]`
- **Execution Steps:**
  1. Verify all 9 units pass `systemd-analyze verify`, run as `financebot:financebot`, respect `MemoryMax` (`2G` bot, `1G` venues, `256M` watchdog), and carry `OnFailure=financebot-alert@%n.service`.
  2. Verify `/etc/systemd/journald.conf.d/50-financebot.conf` (`Storage=persistent`, `SystemMaxUse=2G`, `MaxRetentionSec=30day`), `/var/log/journal` exists, and multi-day logs survive across the 7-day soak without silent rotation loss.
- **Expected Business Outcome:** 9/9 units hardened and active; bounded persistent logging verified.
- **Required Evidence:** `systemctl show` / `list-timers` / `journalctl --disk-usage` outputs.

#### `UAT-F-02` — Watchdog Complete 10-Mode Tri-State Failure Matrix & No-Alert-Fatigue Control
- **Linked Reqs:** `FBOT-02`, `SPEC-W7-07c`, `OPERATIONS.md` §3 | **Priority:** P1 | **Env:** `[E1]`, `[E3]`
- **Execution Steps:**
  Run `ops/watchdog.py --once` in `[E1]` across all 10 failure/control modes:
  1. Healthy control (`--simulate-silence 2m --no-alert`) → `exit 0`, `alert=null`.
  2. Missing `[telemetry]` `> 30m` → `exit 2` (`missing_telemetry`).
  3. Stale broker truth `> 15m` → `exit 2` (`stale_broker_truth`).
  4. Stale market data `> 15m` (warn `exit 1`) vs. `> 60m` with open positions (critical `exit 2`).
  5. Missing market-data artifact: flat book (`exit 1`) vs. open positions (`exit 2`).
  6. Corrupt `portfolio_state.json` / `inventory_state.json` → `unknown_position_exposure` (`exit 1`/`2`, never flat).
  7. Service inactive / `systemctl` unreadable → `exit 2` (`service_inactive` / `cannot_determine_service_state`).
  8. Future timestamp clock skew → `exit 1` (`future_timestamp`, zero crash).
  9. Unreadable journald → `exit 2` (`cannot_read_journal`).
  10. Stale `financebot-venues-runner`, stale/empty `live_news_status.json` or `news.jsonl`, or dead dashboard `/_stcore/health` → non-zero exit + alert.
  11. Verify `[E3]` live watchdog exits `0` cleanly across all 7 soak days with zero false pages.
- **Expected Business Outcome:** 10/10 tri-state verdicts exact; zero alert fatigue on healthy live host.
- **Required Evidence:** 10 JSON verdict lines from `[E1]` + 7-day `[E3]` `financebot-watchdog.service` exit-code summary.

#### `UAT-F-03` — Alert Channel Live Drill (`financebot-alert@drill.service`) & Webhook Non-Fatal Resilience
- **Linked Reqs:** `FBOT-02` | **Priority:** P1 | **Env:** `[E1]`, `[E3]`
- **Execution Steps:**
  1. Execute harmless live alert drill: `systemctl start financebot-alert@drill.service` and confirm structured `[ALERT] unit=drill severity=critical ...` line lands in `journalctl -t financebot-alert`.
  2. In `[E1]`, simulate unreachable webhook (`5xx` / 5s timeout) → confirm journal alert still writes cleanly and exit remains non-fatal with zero retry storm.
- **Expected Business Outcome:** Guaranteed journal alerting even when external webhook fails.
- **Required Evidence:** `journalctl -t financebot-alert` output + `[E1]` timeout test output.

#### `UAT-F-04` — Mid-Cycle `SIGTERM` Crash Recovery & Atomic State Persistence
- **Linked Reqs:** `FBOT-02`, `FBOT-11` | **Priority:** P1 | **Env:** `[E1]`, `[E3]`
- **Execution Steps:**
  1. In `[E1]`, send `SIGTERM` mid-pass during state persistence; verify atomic temp + `os.replace` leaves zero half-written JSON files and SQLite WAL recovers cleanly.
  2. Perform one scheduled graceful restart of `financebot.service` and `financebot-venues-runner.service` on `[E3]` during a non-critical window; verify clean boot logs (`[risk]`, `[startup]`, `[telemetry]`), preserved open positions/reservations, and `watchdog exit 0`.
- **Expected Business Outcome:** Zero corrupt JSON/SQLite files; seamless state reload across restarts.
- **Required Evidence:** Restart journal excerpts + JSON/SQLite integrity check (`PRAGMA integrity_check == ok`).

#### `UAT-F-05` — Security, Secret Hygiene & Read-Only Dashboard Hardening
- **Linked Reqs:** `AGENTS.md` Guardrail #7, `OPERATIONS.md` §2 | **Priority:** P1 | **Env:** `[E3]`
- **Execution Steps:**
  1. Verify `/etc/financebot.env` ownership is `root:root` and mode is `600`.
  2. Scan live journals, `/opt/financebot/models/*.json`, SQLite DBs, and dashboard snapshot JSON for secret prefixes/patterns (without ever printing secret values) → confirm **zero leakage**.
  3. Verify `financebot-dashboard.service` enforces `ProtectSystem=strict`, listens strictly on `127.0.0.1:8501` (`/_stcore/health == ok`), and is fronted by Cloudflare Tunnel + Zero Trust Access.
- **Expected Business Outcome:** Zero secret exposure; read-only dashboard sandbox intact.
- **Required Evidence:** `stat -c '%a %U:%G' /etc/financebot.env`, leak-scan exit summary (`0` hits), `ss -tlnp` / unit hardening check.

#### `UAT-F-06` — Two-Tree Deploy Integrity, Root-Anchored `rsync` & Rollback Verification
- **Linked Reqs:** `OPERATIONS.md` §1, `SPEC-W7-07h` | **Priority:** P1 | **Env:** `[E1]`, `[E3]`
- **Execution Steps:**
  1. Run dry-run diff (`rsync -avn --delete` with the exact root-anchored excludes in `OPERATIONS.md` §1) between `/root/financeBot/` and `/opt/financebot/` → confirm code parity AND confirm nested package data (`src/llm/data/*`) is **never** excluded while root `/models/`, `/data/`, `/active_universe.json`, `/daily_sentiment.json`, `/artifacts/` are **never** overwritten.
  2. Verify `/opt/financebot` file ownership (`financebot:financebot`) and verify documented rollback procedure in `OPERATIONS.md` can revert cleanly to a previous commit SHA in `[E1]`.
- **Expected Business Outcome:** Clean dev-to-live parity; zero risk of clobbering live state or nested package data.
- **Required Evidence:** `rsync --dry-run` output + ownership check + `[E1]` rollback drill transcript.

---

## 9. Defect Management, Severity Matrix & 3-Way Classification Policy

### 9.1 Defect Severity Levels (Business Impact)

| Severity | Label | Definition | Action / SLA | Blocks UAT Exit? |
|---|---|---|---|---|
| **Sev-1** | **Blocker** | Capital safety breach, runaway orders, cash/sell reservation freeze, silent outage, crash loop, or mathematically impossible financial reporting (e.g., `>100%` isolated-margin drawdown). | Immediate UAT suspension (§7.2); fix via `SPEC-*` + review `PASS` before resuming. | **YES (0 allowed)** |
| **Sev-2** | **High** | Major business workflow broken, broken dashboard truth reconciliation, or corrupted/mismeasured graduation metric (even if manual workaround exists). | Fix within UAT cycle via `SPEC-*` + review `PASS`; re-run affected scenarios. | **YES (0 allowed)** |
| **Sev-3** | **Medium** | Minor workflow deviation, non-critical UI formatting issue, or noisy non-blocking warning that does not distort trading or accounting truth. | Fix or document with explicit Owner deferral in §13. | No (if Owner-deferred) |
| **Sev-4** | **Low** | Cosmetic polish, minor wording, or backlog improvement. | Log in backlog; no impact on sign-off. | No |

### 9.2 Mandatory 3-Way Triage Policy (Preventing False Defects & Scope Creep)
Every anomaly surfaced during UAT MUST be classified into exactly one category during daily triage:
1. **Platform Defect (Bug):** The system failed a business, risk, accounting, or operational invariant (e.g., stuck order lock, impossible drawdown math, wrong fill-integrity denominator, dashboard mismatch). → Assigned `DEF-UAT-<NNN>` and severity `Sev-1..4`.
2. **Change Request / Tuning (CR):** The system behaved exactly as coded, and the Owner wants to adjust a strategy parameter based on evidence (e.g., changing `FINANCEBOT_SENTIMENT_MIN_SCORE` after reviewing `UAT-A-04`). → Logged as `CR-UAT-<NNN>`; applied only after UAT exit (or via formal change control) so tuning never masks bugs.
3. **Honest Strategy Performance (Not a Defect):** A paper strategy loses money and the platform accurately measures, reports, and demotes/flags it (`KILL_AND_REBUILD` on Engine `1B` or `2B`). → Verified mathematically exact = **UAT `PASS`**. Strategy rebuilds are scheduled separately after UAT sign-off.

---

## 10. Multi-Day Execution Schedule (7 Calendar Days: 5 US Trading Days + Weekend)

| Phase / Day | Window (UTC / ET) | Focus & Scenarios Executed | Triage Checkpoint |
|---|---|---|---|
| **Day 0 (Pre-Flight)** | Pre-Start | Verify Entry Gate (`E-01`–`E-06`); archive `/opt/financebot` baseline snapshot; verify Dual-Latch `DISARMED`. | Entry Gate Sign-Off |
| **Day 1 (Sandbox + Market Day 1)** | 08:00–22:00 UTC | Execute **Pillar B** (`UAT-B-01..06`), **Pillar C** (`UAT-C-01..04`), **Pillar D** (`UAT-D-01..05`), **Pillar F** sandbox drills (`UAT-F-02..04`); live Market Day 1 observation (`UAT-A-01..03`, `UAT-A-05`). | Pre-Open (14:00 UTC) & Post-Close (21:30 UTC) Triage |
| **Day 2 (Forensics + Market Day 2)** | 08:00–22:00 UTC | Execute **Forensic Audits** (`UAT-E-04` Engine `2B` DD, `UAT-E-05` Engine `1A` fill integrity, `UAT-E-06` Engine `3` replay) + **Sentiment Sensitivity Study** (`UAT-A-04`); live Market Day 2 order rollovers & settlement tracking. | Post-Close Triage + Defect Spec Dispatch (if Sev-1/2 found) |
| **Day 3 (Mid-Soak + Full Pipelines)** | 08:00–22:00 UTC | Mid-soak reconciliation (`UAT-E-01..03` Day 3 check); full-scale `train_dual.py` & `intel_collector` audit (`UAT-A-10`); live Market Day 3 + 24/7 venue audit (`UAT-A-06..09`); mid-soak Dual-Latch check. | Mid-Soak Status Review |
| **Day 4 (OAT + Market Day 4)** | 08:00–22:00 UTC | Execute **Pillar F** live checks (`UAT-F-01`, `UAT-F-03`, `UAT-F-04` scheduled graceful restart, `UAT-F-05`, `UAT-F-06`); live Market Day 4 + partial/expired order verification. | Post-Close Triage |
| **Day 5 (Market Day 5 + Close)** | 08:00–22:00 UTC | Final weekday sentiment run (`10:30 UTC`), Market Day 5 close (`21:00 UTC`) expiration & `SGOV` reconciliation, Day 5 FIFO broker-to-ledger audit (`UAT-E-02`). | End-of-Week Triage |
| **Days 6–7 (Weekend + Sunday Curator)** | Fri 21:00 UTC → Mon 14:30 UTC | Verify full weekend staleness anchoring (`UAT-C-05`), 24/7 Hyperliquid & Polymarket/Kalshi continuity, **Sunday 22:00 UTC Curator** 120-stock hot-reload (`UAT-A-10`), and clean Monday `09:30 ET` open handoff. | Weekend & Monday Open Check |
| **Closure (Audit & Sign-Off)** | Post-Soak | Assemble immutable Evidence Package (§12); **Independent Cross-Vendor Reviewer** read-only audit; Owner Go/No-Go Sign-Off (§13). | Final Go / No-Go Board |

*(Note: If any Sev-1/Sev-2 defect suspends UAT—for example from `UAT-E-04` or `UAT-E-05`—the clock pauses under §7.2 until the fix is reviewed, deployed, and re-verified.)*

---

## 11. UAT Risk Register & Contingency Plan

| Risk ID | Risk Description | Likelihood | Impact | Mitigation / Contingency |
|---|---|---|---|---|
| **RSK-01** | Quiet equity week yields zero live `S2/S3` filings or System 1 catalysts on `[E3]`. | High | Medium | Pair 5-day passive `[E3]` audit with mandatory deterministic `[E1]` replay of all 3 catalyst types (`UAT-A-05`) so System 1 execution path is 100% proven regardless of news volume. |
| **RSK-02** | Alpaca free IEX feed quotes wide spreads (`> 25 bps`) on mid-cap stocks, reducing live fills. | High | Low | Expected microstructure behavior; explicitly tested in `UAT-C-03` (confirm fail-closed rejection on wide spreads while liquid picks still fill). |
| **RSK-03** | Transient OpenRouter, Polymarket, Kalshi, or Hyperliquid API outage during the 7-day soak. | Medium | Medium | Verify automatic backoff, per-venue fault isolation, and Tier-A fallback (`UAT-C-04`). Suspend `[E3]` only if outage exceeds §7.2 `S-03` (4 continuous trading hours). |
| **RSK-04** | Forensic audits (`UAT-E-04` / `UAT-E-05`) confirm real Sev-1/Sev-2 math defects requiring code fixes mid-UAT. | High | High | Planned via §7.2–§7.3: pause UAT cleanly, fix under a numbered `SPEC-*` item with independent review, re-deploy, and re-run affected scenarios. |
| **RSK-05** | Market holiday or unexpected early close falls inside the 5-trading-day window. | Low | Medium | Treat as a live `UAT-C-05` XNYS calendar validation and extend the soak by 1 trading day so 5 full sessions are observed. |

---

## 12. Evidence Package & Audit Trail Archive Standard (RTS 6 Art. 17)

Every UAT run writes to a single immutable, timestamped archive directory (kept outside `/opt/financebot`, e.g. `artifacts/uat/<run_id>/` or `/root/financeBot/artifacts/uat/<run_id>/` — excluded from live `rsync`):

```text
artifacts/uat/<YYYYMMDD>-<sha>/
├── 00_preflight_baseline/       # Day 0 state JSONs, DB row counts, systemctl & Dual-Latch proof
├── 01_pillar_A_workflows/       # UAT-A-01..10 raw logs, Alpaca snapshots, UAT-A-04 sensitivity report
├── 02_pillar_B_risk_ptc/        # UAT-B-01..06 sandbox transcripts, AST scan, tamper test proof
├── 03_pillar_C_stress_markets/  # UAT-C-01..05 2x stress metrics, flock proof, weekend journals
├── 04_pillar_D_breakers_kill/   # UAT-D-01..05 6-rung ladder traces, breaker_clear recovery proof
├── 05_pillar_E_accounting_dash/ # UAT-E-01..06 reconciliations, dashboard snapshots, 2B/1A/3 forensics
├── 06_pillar_F_oat_ops/         # UAT-F-01..06 watchdog 10-mode JSONs, alert drill, secret audit
├── 07_defects_and_crs/          # Defect log (DEF-UAT-*), Change Requests (CR-UAT-*), hotfix SHAs
└── 08_final_uat_report.md       # Filled RTM, execution tally, reviewer audit, signed §13 Certificate
```

**Auditability Rules:**
1. Every saved evidence file records exact **UTC timestamp**, **command executed**, **exit code**, and **raw unmodified stdout/JSON/SQL output**.
2. Zero secrets from `/etc/financebot.env` may ever appear in any evidence file.
3. The Independent Cross-Vendor Reviewer verifies raw files directly in the archive (and independently re-runs read-only live verification commands) before signing §13.

---

## 13. Formal Go / No-Go Sign-Off Certificate

*(Completed and frozen in `08_final_uat_report.md` upon Exit Gate evaluation.)*

### 13.1 Execution Summary

| Metric | Count / Value |
|---|---|
| **UAT Run ID & Dates (UTC)** | `[YYYYMMDD-SHA] / [Start] → [End]` |
| **Certified Release Commit SHA** | `[git rev-parse HEAD]` |
| **Capital Safety Posture Verified** | `FINANCEBOT_PAPER=true` · All 5 Dual-Latches `DISARMED` · `$0` Real Money |
| **Total Scenarios Executed** | `[X / 38]` (`Passed: [ ]` · `Failed: [ ]` · `Blocked: [ ]`) |
| **Open Defects by Severity** | `Sev-1: [0]` · `Sev-2: [0]` · `Sev-3: [ ]` · `Sev-4: [ ]` |
| **Change Requests Logged (Post-UAT)** | `[List CR-UAT-* IDs, e.g., Sentiment Threshold Decision]` |

### 13.2 Owner-Approved Conditional Waivers (Sev-3 / Sev-4 Only)

| Defect ID | Severity | Summary | Owner Rationale & Target Fix Spec |
|---|---|---|---|
| *(None — Sev-1 and Sev-2 may NEVER be waived)* | — | — | — |

### 13.3 Final Disposition & Sign-Off
- **Final Verdict:** `[ ] ACCEPTED` · `[ ] CONDITIONALLY ACCEPTED (Sev-3/4 Waivers Listed Above)` · `[ ] REJECTED (No-Go)`

| Role | Name / Profile | Binary Audit / Decision | Date (UTC) |
|---|---|---|---|
| **UAT Operator / Coordinator** | _______________________ | Execution Complete | __________ |
| **Independent Cross-Vendor Reviewer (Read-Only)** | _______________________ | `[ ] PASS` / `[ ] FAIL` | __________ |
| **Platform Owner (Final Go/No-Go Authority)** | _______________________ | `[ ] APPROVED` / `[ ] REJECTED` | __________ |

---

## Appendix A — Reusable UAT Execution Script & Defect Log Templates

### A.1 Per-Scenario Execution Record Template
```markdown
### Execution Record — [UAT-X-NN]: [Scenario Title]
- **Run ID / Build SHA:** `<run_id>` / `<sha>`
- **Environment:** `[E1] Sandbox` | `[E2] Live Read-Only` | `[E3] Live Paper`
- **Executed By / Timestamp (UTC):** `<operator>` / `<YYYY-MM-DDTHH:MM:SSZ>`
- **Preconditions Verified:** `[ ] Yes` (list baseline values)

| Step | Action Performed | Expected Outcome | Actual Result | Step Status |
|---|---|---|---|---|
| 1 | ... | ... | ... | PASS / FAIL |
| 2 | ... | ... | ... | PASS / FAIL |

- **Raw Evidence Files:** `artifacts/uat/<run_id>/<folder>/<file>`
- **Defect / CR Reference:** `None` | `DEF-UAT-NNN` | `CR-UAT-NNN`
- **Overall Scenario Verdict:** `PASS` | `FAIL`
```

### A.2 Defect / Change-Request Log Template
```markdown
| ID | Type (`DEF`/`CR`/`PERF`) | Severity (`Sev-1..4`) | Scenario ID | Summary & Raw Evidence Link | Linked Fix Spec / SHA | Re-Test Status |
|---|---|---|---|---|---|---|
| `DEF-UAT-001` | `DEF` | `Sev-1` | `UAT-E-04` | ... | `SPEC-W7-07m` / `<sha>` | `PASS` |
```
