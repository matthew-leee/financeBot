# Changelog

All notable changes to financeBot are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/); versions are git tags when
releases start being cut. Until then each entry maps to a push to `master`.

## [Unreleased]

### Changed
- **Structural Trust & Failure-Class Elimination Overhaul (`F1..F7`):** eliminated entire recurring failure classes structurally and encoded permanent chaos/property/AST guardrails in `tests/test_system_trust_invariants.py`:
  - **Removed retired split-brain & V1 legacy traps:** deleted retired V1 `src/execution.py`, `bot_state.json` legacy breaker (`LegacyStateFileError`, `STATE_PATH`), legacy `--engine` profiles (`ENGINE` restricted to `"dual"`), and 47 dead pre-`70d6b74` test files.
  - **Typed Broker-Truth Boundary (`F1`):** added `BrokerTruthOk` / `BrokerTruthUnavailable` / `BrokerTruthBundle`, `BrokerUnavailableError`, and single-pass `Broker.fetch_truth_bundle()` in `src/broker.py`; replaced silent `except Exception: pass` in `PortfolioManager._load_state()` with `PortfolioStateCorruptError`, removed `{}` / `$0` error-masking in `PortfolioManager`, and updated `RiskStateMachine` + `TacticalExecutor` to hold open positions safely in `FREEZE_NEW_ENTRIES` during upstream 503/outage passes without self-assassinating on fabricated `$0` equity or overwriting healthy `broker_truth_heartbeat.json`.
  - **Session-Aware Watchdog (`F2`):** separated `broker_truth_heartbeat.json` (only written when `broker_available=True`) from `bot_loop_heartbeat.json` (`ops/watchdog.py`), returning exit `0` (`upstream_maintenance_market_closed`) strictly when NYSE is closed, the unit is active, and the loop heartbeat is fresh — while still exiting `2` when market is open, unit is inactive, or loop is stale.
  - **O(k) PIT Append (`F3`), Honest Collector/Tournament Health & Zero Fabrication (`F4`):** added flock-locked incremental `PointInTimeFeatureStore.append_records_to_disk()` with stale `records_*.tmp` cleanup; enforced live-feed + FRED presence for `live_news_status.json` `healthy=True` and added parenthesized `OR` handling in `src/intel/connectors/gdelt.py::_build_context_url`; parsed real Polymarket `close_time` and deleted hardcoded `2026-12-31` fabrication in `ops/venues_paper_runner.py`; omitted uncreated live DBs in paper-mode `ops/offensive_tournament.py` (`ledgers_missing=0`) and added per-sleeve `2A` / `2B` PnL attribution.
  - **Reconciled Hidden `70d6b74` Regressions (`F5..F7`):** fixed `curate_universe.py` `Router.from_config()`, `src/llm/ledger.py` `_is_banned_model()` dead lookup against `BANNED_MODELS`, `src/treasury_sweep.py` unguarded broker getters & mandatory ledger proof, `src/intel/store.py` append-only/macro `series_as_of`, and `src/tactical_executor.py` discretionary stale-price exit guard + `apply_turnover_dampening` signed-direction handling; reconciled all offline (`1,932 passed`) and real-internet read-only live (`27 passed`, AST zero-order-writes verified) suites with zero `--ignore` flags.
- **`SPEC-W7-07l` — Post-Deploy Live Catch: Fix PortfolioManager Buy Double-Counting, Verified Open-Book Reconciliation for Expired/Canceled Reservations, and Executor Zero-to-Zero No-Op Fast Path:** added `PENDING_ORDER_OPEN_BOOK_GRACE_SECONDS` (`config.py`, `120s` SPEC-W2-05 I1 grace window against venue indexing lag / ambiguous submissions); replaced the naive mirrored `_pending_buy_notional` sum in `_settled_cash_allows()` with the deduplicated `pending_buy_notional_total()` so a single mirrored buy reserves its notional once (`$300` cash -> `$200` buy #1 -> `$80` buy #2 succeeds, `$120` buy #3 blocked); stamped an ISO `ts` on every new `pending_reduce_orders` entry; added `_reconcile_pending_orders_with_broker_open_book()` (fail-closed on missing/incomplete/unverified `list_open_orders()` reads, kept when grouped commitment ids appear in the verified open book or age is below the grace window, released + `portfolio_state.json`-persisted when absent and at/older than the grace window or unparseable, with ghost-reduce recomputation/clamping and legacy qty-only retirement) invoked from `reconcile_with_broker()` right after `_sync_pending_reductions()` with durable `_save_state()` whenever either step mutates pending state; added the `process_symbol()` 0 -> 0 early no-op return (no intraday snapshot fetch, no fake `reasons=reduce_only` / `no passing net-edge breakdown` spam) and tightened `closing_to_flat` to require a held position (`abs(current_weight) > _EPS`); added offline regression tests in `tests/test_cash_account_guards.py` (double-count, young/aged/unverified/no-signal buy reconciliation + persistence, ghost reduce retirement incl. legacy no-`ts` and qty-only vs. open/young keeps, reduce `ts` stamping) and `tests/test_tactical_executor.py` (clean 0 -> 0 no-op vs. held `closing_to_flat` sell). `/opt/financebot` remains on its verified live build pending owner-authorized deploy.
- **`SPEC-W7-07k` — Post-Deploy Live Catch: Future-Proof Hyperliquid Verbatim Coins & Per-Coin Fault Isolation, Kalshi Empty-Book Handling, Portfolio BSS Formula & Fast Symbol-Indexed Feature Store:** preserved exact verbatim wire coin names from `metaAndAssetCtxs` (for example `kPEPE`) in `_parse_meta_and_asset_contexts()` and `discover_liquid_coins()` with zero hardcoded coin maps and zero `.upper()` mangling of wire names; resolved caller symbols case-insensitively against `metaAndAssetCtxs` in `fetch_snapshots()` and the new `fetch_snapshots_isolated()` (single meta fetch, each coin's `l2Book` isolated in `try/except Exception` returning healthy snapshots plus per-coin errors) and preserved mixed-case wire names verbatim in `fetch_funding_history()` / `fetch_candles()` while pure-lowercase convenience inputs still normalize; removed `.upper()` mangling of Hyperliquid wire coins in `run_hl_cycle()` (`.upper()` only for `spot_prices` lookup), added per-coin `coin_failures`, 1-hour `coin_cooldowns` after 3 consecutive failures, and `skipped_coins` with venue-wide `hyperliquid` errors only when `metaAndAssetCtxs` fails, zero healthy snapshots return, or at least 25% of attempted coins fail in one cycle; in `run_pm_cycle()` Phase 4, skipped Kalshi `no visible depth` empty books into `empty_books_skipped` without incrementing venue or last-cycle error counters (real HTTP/network/schema errors still count); fixed `collect_ledger()` to query `AVG(brier_model)` / `AVG(brier_market)` and compute true portfolio BSS (`0.0` when the market average is zero, else `1.0 - avg_model / avg_market`) matching `aggregate_scores()`; added a synchronized per-entity `_by_entity` secondary index (resynced on upsert/load and on direct `_by_key` mutation/replacement) with `_eligible()` scanning only entity buckets, and hoisted symbol-independent macro/yield/rate lookups once per call in `build_interday_snapshot()` with identical outputs; added offline tests for `kPEPE` verbatim plus isolated partial failure and 3-strike 1-hour cooldown, Kalshi empty-book skip versus real errors, portfolio BSS versus single-contract distortion, and indexed/hoisted parity, and upgraded the live Hyperliquid test to the full discovered universe with mixed-case coverage on `l2Book`, `fundingHistory`, and `candleSnapshot`. `/opt/financebot` remains on its verified live build pending owner-authorized deploy.
- **`SPEC-W7-07j` — Post-Deploy Live Catch: Halt `HALT_INTEL` Only on Real Daily-Cap Breach & Live Dual-Model Ledger Verification:** aligned `BudgetLedger.reconcile()` (`src/llm/ledger.py`) with the System 1 ledger — added `estimate_drift: bool = False` to `ReconciledCall`, computing `estimate_drift = actual > stored_reserved` and `overrun = new_spent > effective_limit`, always booking the exact `new_spent` atomically; only a real daily-cap breach now trips `DegradationMode.HALT_INTEL` and logs `[budget] OVERRUN`, while sub-cap estimate drift logs `[budget] ESTIMATE_DRIFT` and leaves the day `NORMAL` so fallback models and subsequent calls keep operating inside the daily cap; updated offline tests (`tests/llm/test_budget_and_service.py`: sub-cap drift asserts `overrun is False` / `estimate_drift is True` / exact `$0.002` booked / `remaining_usd == $1.998` / `NORMAL` + clean follow-up call, and a cumulative `$1.50 + $0.51 = $2.01 > $2.00` boundary test proving `HALT_INTEL`) and added the permanent live dual-model test (`tests/test_live_venues_and_broker_readonly.py::test_live_session6_tier_a_primary_and_fallback_estimate_drift_no_halt` on a throwaway `$0.05` ledger). `/opt/financebot` remains on its verified live build pending owner-authorized deploy.
- **`SPEC-W7-07i` — Post-Deploy Live Catch: Prevent Reasoning-Token Truncation on 120-Stock Curator/Sentiment & Provider-Price Reservation False Halts:** raised `curator` `max_output_tokens` from `8192` to `24576` and `sentiment` `max_output_tokens` from `4096` to `12288` in `src/llm/router.py` (preserving `tier`, `primary`, `fallbacks`, `daily_call_cap`, `reasoning_effort`, and `BANNED_MODELS`) so reasoning models do not exhaust output tokens on chain-of-thought and return empty or truncated JSON when selecting/scoring `120+` stocks; raised `RESERVATION_SAFETY_MULTIPLIER` from `Decimal("1.10")` to `Decimal("2.50")` in `src/llm/ledger.py` so live provider pricing and reasoning-token billing variance do not trigger false day-wide `HALT_INTEL` shutdowns while the hard pre-call reservation and reconcile `overrun` invariants stay intact; and added offline assertions in `tests/llm/test_router_and_clients.py` and `tests/llm/test_budget_and_service.py`. `/opt/financebot` remains on its verified live build pending owner-authorized deploy.
- **`SPEC-W7-07h` — Post-Deploy Live Catch: Fix 120-Stock Curator Sector-Bucket Bottleneck, Prompt Target Sizing & Root-Anchored Deploy `rsync`:** updated the curator rubric (`src/llm/prompts.py::build_curator_prompt`) to select `target_size` symbols whenever enough liquid candidates exist (never exceeding `target_size`, at most `max_per_sector` per sector) with true broad sector labels and concise rationale (12 words or fewer), fixing the fail-closed floor trip on the 120-stock target; bucketed dynamically discovered equities via `_normalize_sector_label()` plus `_validate_selection(..., sector_overrides=...)` in `curate_universe.py` (`SECTOR_GROUPS` priority, normalized overrides before the `"other"` fallback, and `CURATOR_MAX_PER_SECTOR` strictly enforced per sector, including the `LLMService` curator path); root-anchored the Step 4 deploy `rsync` excludes in `OPERATIONS.md` (`/models/`, `/data/`, `/active_universe.json`, `/daily_sentiment.json`, `/artifacts/`) so nested package data is preserved; and added offline unit tests in `tests/test_universe_curator.py` proving 120-stock dynamic bucketing with per-sector cap, priority, and rubric guidance. `/opt/financebot` remains on its verified live build pending owner-authorized deploy.
- **`SPEC-W7-07g` — Stage 6: Complete Real-Internet Read-Only Verification Audit, Connector Fix, Docs Sync & Pre-Deploy Readiness Gate (Tickets `T6.1` & `T6.2`):** fixed the Polymarket/Kalshi default-transport header bug (`src/intel/connectors/polymarket.py::_default_http_get` now sends explicit `User-Agent` + `Accept: application/json` over `GET`), closed all real-internet read-only coverage gaps (all 8 FRED series over 120d with per-series finite-observation checks, Polymarket CLOB `prices-history` via the real default transport + `fee-rate` with `base_fee` validation, capped `$0.05` OpenRouter sentiment + curator verification with zero key leakage and zero production writes, and the Rule #10/Dual-Latch/systemd read-only audit with `systemd-analyze verify` clean and `DISARMED` verification for all 7 engine/venue pairs), extended the AST zero-order guard to both live suites, and synced the active docs (`OPERATIONS.md`, `README.md`, `README_SIMPLE.md`) to the final landed dev state (Stages 1–6, dual-layer offline + live read-only testing, `$0` real money behind Dual-Latch, `/opt/financebot` pending owner-authorized deploy). `/opt/financebot` remains on its verified live build pending owner-authorized deploy.
- **`SPEC-W7-07f` — Stage 5: System 1 Fast Trade Checker, Catalyst Verdicts, Capital Router & Clean AGY Subprocess Handling (Tickets `T5.1` & `T5.2`):** wired the stateful System 1 fast trade checker (`TriggerController`) and read-only reliability calibrator (`ReliabilityCalibrator`) into `run_dual()` via `build_system1_gate()` -> `TacticalExecutor(system1_gate=...)`, completed the Stage 3 Option-1 catalyst handoff so live S2 PEAD (`catalyst_direction`) and S3 Material 8-K (`catalyst_authenticity`) verdicts are evaluated with in-memory per-filing caching, kill-switch-first fail-closed handling and calibrated entry-size modulation locked at `1.0x` until a fresh passing out-of-sample report exists; added the `AgyClient` executable fast-check (fail fast on missing/non-executable binary before any temp file or subprocess, injected test runners unchanged); and wired the live capital router into the venues paper runner (`resolve_venue_capital_allocation()` -> `allocate_capital()` with explicit/env/ledger/state/broker/default equity discovery, drawdown demotion and routed HL/PM bankrolls persisted to `venues_runner_state.json` and `graduation_inputs.json`). Extended the permanent real-internet read-only live suite with four Stage 5 live tests (System 1 decisions/ledger/kill-switch, executor System 1 gate + catalysts, capital router in the venues runner, AGY permission fast-check; zero orders, all artifacts under `tmp_path`). `/opt/financebot` remains on its verified live build pending owner-authorized deploy.
- **`SPEC-W7-07e` — Stage 4: Broad Discovery & Full Wiring for Polymarket, Kalshi & Hyperliquid (`1A`, `1B`, `2A`, `2B`, `2C`, `3` & Auto-Replays):** raised discovery breadth to 150 Polymarket / 150 Kalshi markets with a 500-row Gamma fetch cap and bounded offset pagination, `$5M` Hyperliquid OI liquid-coin discovery, live Gamma resolution polling settling finished open bets into scoring, real `1B` category fees with a 25 bps buffer, recorded AI intel costs, fractional Kelly and learned-kappa shrinkage, Gamma NegRisk catch-all/exhaustive fixes with unified rule-equivalence receipts, the Kalshi series candlestick URL fix, Poly<->Kalshi candidate matching with a cached rule auditor and deduplicated simulated `1A` net PnL (opposite-side hedged legs only), wrapped-spot (`UBTC`/`UETH`/`USOL`) true `2A` spot-perp basis, live candle-built `2B` TSMOM contexts across the liquid universe, stateful `2C` shadow alt-carry episodes, auto-discovered `W7-replays-*.json` merging with verified sections winning, and real read-only Engine `3` paper-ledger round-trip/slippage/trading-PnL metrics. Bundled bake-off snapshot moved into production package data (`src/llm/data/w4_bakeoff_snapshot.json`) with zero runtime reads from the test fixtures directory. Extended `tests/test_live_venues_and_broker_readonly.py` with permanent real-internet read-only tests covering Polymarket, Kalshi, Hyperliquid, Engine `3` live paper-ledger export, and capped live AI forecaster/rule-auditor verification (zero orders placed). `/opt/financebot` remains on its verified live build pending owner-authorized deploy.
- **`SPEC-W7-07d2` — Stage 3 Live Bug Fixes & Broker/Venue Read-Only Suite:** `discover_us_equity_candidates` now uses `TradingClient(raw_data=True)` and mapping/`class`-alias aware asset reads so `TXSE`/`NYSEARCA` equities survive discovery; `fetch_form4_purchases` gains bounded `since_days`/`max_filings` pre-fetch filtering (collector Stage 3b passes `30d`/`15` with legacy fallback); new `tests/test_live_venues_and_broker_readonly.py` live read-only suite.
- **`SPEC-W7-07d-docs` — Active Documentation Sync & Contradiction Purge (Docs-Only):** synced the active docs (`README.md`, `README_SIMPLE.md`, `DASHBOARD_MANUAL.md`, `specs/ACCEPTANCE-PROTOCOL.md`, `specs/WAVE-7-offensive-v16-profit-engine.md`) to landed dev code — dual-layer testing standard (fast offline mocked-order unit tests plus mandatory `@pytest.mark.live_data` real-internet read-only tests, order writes 100% mocked/blocked), role-based routing references (zero hardcoded active/routing/reviewer/worker model names; `BANNED_MODELS` per `D-033`), owner-configurable `/etc/financebot.env` daily AI budgets (defaults `$2.00/day` System 2, `$0.25/day` System 1), dynamic market-wide US equity discovery (default 120 stocks, `$5M/day` liquidity floor, 25 per-sector cap), `FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE` default 500 (`1..5000`), universe-following slots default on, `offensive_paper` profile + `FINANCEBOT_VIRTUAL_EQUITY_USD`, and owner override authority vs. AI lock. Docs-only: zero `.py` edits, zero `/opt/financebot` touches.
- **`SPEC-W7-07d` — Stage 3: Market-Wide US Stock Discovery, SEC Fixes & Live `run_dual()` Wiring:** `strip_sec_xsl_prefix`/`_normalize_form4_xml_url` raw-XML Form 4 fetching, share-class ticker directory (deterministic duplicate-issuer disambiguation, seed entities preserved), bounded Form 4 insider clusters + cost-bounded `IntelDigestor` briefs in `collect_live_intel()`, widened `CatalystScanner` to `$5T` (`None` = unbounded), batched `fetch_bars_batch` (PIT-filtered, 429 backoff, zero blind sleeps) + market-wide `discover_us_equity_candidates`/`discover_candidates` with `$5M` floor / 120 target / sector breadth, and full live `run_dual()` wiring (`_resolve_dual_universe`, hot-reload, sentiment veto, live catalysts, batched retrain). `/opt/financebot` remains on its verified live build pending owner-authorized deploy.
- **`SPEC-W7-07c` — Stage 2: Fix Live News Clobber, Live Scoped Ledger & `SGOV` Sweep Unblock, and Watchdog / Systemd Unit Hardening:** locked reload-merge atomic `news.jsonl` persistence in `PointInTimeFeatureStore` (shared `_news_event_payload`/`_news_event_from_mapping`, `news.jsonl.lock`, refuse to wipe non-empty corrupt `news.jsonl` to 0 bytes); account-scoped ledger discovery (`discover_scoped_ledger_path`), `Broker.get_account_id` + scoped-path preference over empty `account_ledger.{mode}.db`, real-account auto-init binding, `AccountingLedger.latest_activity_timestamp` + `AccountActivitySync.sync_once` incremental cursor, and periodic executor sync (`_maybe_sync_account_ledger`, `ACCOUNT_SYNC_INTERVAL_SECONDS`, `run_bot._build_live_account_sync`) so the `SGOV` sweep sees real settled cash in dev `/root/financeBot`; stdlib-only watchdog extensions (venues-runner default, scoped broker-truth fallback, news + dashboard health checks with CLI/env toggles) and systemd hardening (`financebot.service --engine dual`, `OnFailure` on curate/sentiment, tournament `--output-json`, watchdog check toggles) with `tests/test_w7_07c_plumbing_and_watchdog.py`. `/opt/financebot` remains on its verified live build pending owner-authorized deploy.
- **`SPEC-W7-07b` — Stage 1: Unlock Artificial Settings Cages (Universe Cap, Option 2A Sizing, Uncapped Slots, Turnover Damping & AI Daily Budget Unblock):** raised `FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE` to 5,000 sanity cap (default 500), uncapped universe-following slots by default, added paper-only `offensive_paper` Option 2A profile (15% per stock, 100% gross, -6% 24h breaker) with `FINANCEBOT_VIRTUAL_EQUITY_USD` virtual bankroll, cash-account-only turnover damping with force flag, and raised AI daily budgets to $2.00/day System 2 / $0.25/day System 1 (sanity caps $50.00 / $25.00) in dev `/root/financeBot` (owner `/etc/financebot.env` authority honored, -6% hard ceiling and quarantine step-down preserved, `reduce_only` exits unclamped); synced `AGENTS.md`, `OPERATIONS.md`, `Vision.md` (+ vault mirror on merge to `master`) and added `tests/test_w7_07b_cage_removal.py`.
- **`SPEC-W7-07a` — Phase 0: Governance, Operational Runbook & Cage-Removal Docs Overhaul (Docs-Only):** updated the eight governance/ops docs (`AGENTS.md`, `docs/agent-guides/01-spec-and-waves.md`, `docs/agent-guides/02-review-and-verification.md`, `docs/agent-guides/03-engineering-standards.md`, `docs/agent-guides/04-delivery-and-docs.md`, `Vision.md` + byte-identical vault mirror synced on merge to `master`, `OPERATIONS.md`, this changelog) plus the Wave 7 spec section — with zero hardcoded model names (role-based routing via `config.py`, `src/llm/router.py`, `src/system1/client.py`, `/etc/financebot.env`, Paseo profiles, `BANNED_MODELS` per `D-033`), Option 2A paper sizing & uncapped universe-following slots, owner `/etc/financebot.env` authority vs. AI lock, batched market-wide discovery + adaptive 429 backoff, mandatory `@pytest.mark.live_data` real-internet read-only tests, Guardrail #10 ("No Unplugged Code"), the Real 5-Step Deploy Gate, and the lean review protocol. Zero Python code or `/opt/financebot` changes.

### Added
- **Institutional End-to-End UAT Plan (`docs/UAT-PLAN.md`, `FBOT-UAT-2026-W7`):** added a version-controlled, ISO/IEC/IEEE 29119-3, ISTQB, MiFID II RTS 6, and FIA-aligned User Acceptance Test Plan covering a 7-calendar-day (5 US trading days + weekend) multi-day live-paper soak and isolated sandbox suite (`FINANCEBOT_PAPER=true`, Dual-Latch `DISARMED`, `$0` real money). Includes Document Control & Change Freeze, SIT vs. UAT boundary, full `Vision.md` (`FBOT-01..14`) & escape (`SPEC-W7-07h..07l`) Requirements Traceability Matrix, RACI separation of duties, Entry/Suspension/Resumption/Exit gates, 38 executable test scripts across 6 trading pillars (including `UAT-A-04` sentiment threshold sensitivity across `5.0 / 4.0 / 3.0 / 2.0 / 1.0`, and forensic audits `UAT-E-04` Engine `2B` `max_drawdown=1.1278`, `UAT-E-05` Engine `1A` `fill_integrity=6.9%`, and `UAT-E-06` Engine `3` withheld replay/slippage), 4-tier defect severity & 3-way triage policy (Defect vs. Change Request vs. Honest Strategy Performance), Risk Register, immutable Evidence Archive standard, Formal Go/No-Go Sign-Off Certificate, and reusable execution/defect templates. Docs-only; zero code or `/opt/financebot` changes.
- **`SPEC-W7-06m` — V16 Dashboard & Documentation: Live News Query Pipeline Health Indicator:**
  - Extended read-only `src/dashboard_v16_data.py` with `_load_news_pipeline_health()` (`models/live_news_status.json`, `data/feature_store/{news,live_headlines}.jsonl`, `models/intel_store.db` via `?mode=ro`, `models/pm_ai_estimates_cache.json`), `NEWS_PIPELINE_FRESH_MAX_SECONDS = 1800.0` (30 min), `financebot-intel.{timer,service}` systemd monitoring, and plain-English Operational Health Banner alerts for stale, unhealthy, empty, corrupt, missing, or failed news collection.
  - Updated `dashboard_v16.py` with a top Masthead `NEWS` status pill, 6th KPI cell (`LIVE NEWS PIPELINE`), Tab `05D // LIVE NEWS PIPELINE` (4-box summary strip, 6-source feed status table, explicit error box, and collapsible latest-10 live headlines table), and glossary/daemon explainers.
  - Updated `DASHBOARD_MANUAL.md`, `README.md`, `README_SIMPLE.md`, and `OPERATIONS.md` to document the live news pipeline health indicator and 9 background workers.
- **`SPEC-W7-06l` — Live Real-Time News & Intel Activation (Real-Time GDELT, GPR `.xls`, Alpaca News, Required Live News Startup Contract & Mandatory Live-Internet Verification Suite):**
  - Updated `AGENTS.md` Rule #8, `Vision.md` (+ vault mirror), `docs/agent-guides/03-engineering-standards.md`, and `tests/conftest.py` (`@pytest.mark.live_data`): tests still never submit live or paper orders, AND every live news/filings/macro pipeline now requires passing a real-internet read-only verification test (`tests/test_live_news_pipeline.py`) that fails loudly on any live fetch/filter/digest error.
  - Fixed real-time GDELT (`src/intel/connectors/gdelt.py`): falls back seamlessly from DOC 2.0 HTTP 429 on cloud subnets to GDELT's official real-time Context 2.0 API (`/api/v2/context/context`, minutes-fresh, not 15-min bulk CSV), banning Tier-3 clickbait while passing legitimate live English articles cleanly through the 4-Gate Filter.
  - Installed `xlrd>=2.0.1` (`requirements.txt` + both venvs) so Caldara-Iacoviello GPR (`src/intel/connectors/gpr.py`) parses live binary `.xls` files cleanly.
  - Added read-only real-time Alpaca News connector (`src/intel/connectors/alpaca_news.py`) using existing Alpaca keys.
  - Added 24/7 live collector (`ops/intel_collector.py`, `deploy/financebot-intel.service`, `deploy/financebot-intel.timer`) populating native `data/feature_store/news.jsonl`, `data/feature_store/live_headlines.jsonl`, `models/intel_store.db`, `data/feature_store/records.jsonl`, and `models/live_news_status.json` (exiting non-zero if any required live feed fails).
  - Made live news strictly REQUIRED at dual-engine startup (`src/startup_contract.py`, `run_bot.py`) and in live sentiment runs (`generate_sentiment.py`), wired real live company + GDELT macro headlines into `generate_sentiment.py`, `curate_universe.py` (fixing the empty `[]` digest pass-through bug), and `ops/venues_paper_runner.py` (`FINANCEBOT_PM_LLM_ENABLED=true` using `meta/muse-ember` + live news).
- **`SPEC-W7-06k` (independently audited `PASS`, Claude Sonnet 5.5 read-only `plan` mode) — Leakage-Proof Post-Cutoff Polymarket Forecaster Backtest (`DeepSeek V4.1 Flash` vs. `Muse Ember`):**
  - Added read-only historical PIT dataset fetcher (`ops/fetch_polymarket_pit_history.py`) pinning verified OpenRouter release-date floors (`2026-10-18T00:00:00Z` for `deepseek/deepseek-v4.1-flash-1017`; `2026-11-10T00:00:00Z` for `meta/muse-ember`), paginating resolved binary Gamma markets and CLOB `prices-history?interval=max&fidelity=60` (all URLs validated via `validate_polymarket_url`), screening short/already-decided markets, classifying topics deterministically, optionally attaching strictly PIT-filtered GDELT headlines (`event_time`/`available_at <= decision_time`), and signing canonical JSON with `dataset_sha256`.
  - Added read-only paper-simulation backtest runner (`ops/run_pm_post_cutoff_backtest.py`) with fail-closed anti-leakage gating, blind-before-odds prompt sanitization (`odds_seen=False`, `temperature=0.0`, strict JSON schema, zero web search), isolated throwaway SQLite `BacktestBudgetLedger` reservation-capped at `--max-spend-usd` (default `$1.00`, zero live-ledger mutation), conservative `+200 bps` adverse spread haircut + quadratic taker fees + exact OpenRouter `intel_cost` scored via `src/venues/scoring.py`, paired day-blocked bootstrap 95% CIs, 10-bin ECE calibration, per-topic and `blind_prior` vs. `pit_news` breakdowns, explicit `what_remains_unproven`, and 10 offline unit tests including AST zero-real-money guard (`tests/test_w7_06k_pm_post_cutoff_backtest.py`).
- **V16 Dashboard ELI5 Manual (`DASHBOARD_MANUAL.md`):** step-by-step plain-English guide explaining every sidebar control, masthead badge, Operational Health Banner alert, hero card, KPI box, tab (`01`–`05`), slider, chart, table column, and a 60-second daily check routine for non-finance readers.

### Fixed
- **`SPEC-W7-06j` (independently audited `PASS`, Claude Sonnet 5.5 read-only `plan` mode) — V16 Dashboard & Tournament Scorecard Full Data-Accuracy Audit Fixes:**
  - Updated `ops/offensive_tournament.py::discover_ledgers()` to resolve live canonical filenames (`llm_budget_ledger.db`, `system1_budget_ledger.db`, and populated scoped `account_ledger.paper-*.db` over empty `account_ledger.paper.db`) with legacy fallbacks, and updated `collect_ledger()` to extract deterministic `latest_budget_day`, `latest_day_spent_usd`, and `daily_limit_usd` from `budget_days`.
  - Updated `src/dashboard_v16_data.py` & `dashboard_v16.py` (read-only AST guard intact): display real today's AI spend vs. real daily cap with 4-decimal sub-dollar formatting (`_format_usd_precise`), filter closed/sub-dust (`<= 1e-4`) stock positions, scan the entire blind log read-only for `pm_market_questions` (eliminating `Market #ID` fallbacks beyond the 50-row diary tail), add `FUNDING` and `FEES` columns to Hyperliquid open positions, show 24h equity change on the top KPI bar, and compute true elapsed market-data age (`snap_age + freshest`) without overnight/weekend false alarms.
- **`SPEC-W7-06h` (independently audited `PASS`, Claude Sonnet 5.5 read-only `plan` mode) — Live Dual-Engine Intraday Market-Data Refresh & Watchdog Heartbeat Telemetry:**
  - Added batched read-only `Broker.get_market_snapshots()` (`src/broker.py`) validating finite positive uncrossed quotes and aware-timestamped bars/trades fail-closed with zero fabricated prices or timestamps.
  - Added opt-in `live_market_data_refresh=True` in `run_bot.py::run_dual()` (`TacticalExecutor` defaults `False` for hermetic offline tests) that refreshes active allocation + held positions + core/hedge/sweep symbols on every loop before `build_risk_metrics()`, upserts PIT-safe intraday `bid`/`ask`/`close` records without contaminating daily series, atomically persists `models/live_market_snapshot.json`, throttles `records.jsonl` disk flushes, emits `[loop] <SYM>: price=...` only on genuinely fresh live prices, and emits `[telemetry] engine=dual ...` with broker-truth tokens only when `broker_available=True` (omitting all `BROKER_TRUTH_TOKENS` when degraded so `ops/watchdog.py` still fails closed).
- **`SPEC-W7-06i` (independently audited `PASS`, Claude Sonnet 5.5 read-only `plan` mode) — Weekly Curator Resilience, Venue Cycle Error Tracking & Honest V16 Dashboard Health Surfacing:**
  - Extended `ProviderError` (`src/llm/models.py`) with `fallback_eligible` (defaulting to `bool(retryable)`): OpenRouter HTTP 200 empty content (`src/llm/client.py`) now raises `retryable=False, fallback_eligible=True` so `LLMService.call()` (`src/llm/service.py`) advances cleanly to the next fallback model (`meta/muse-ember`) without retrying the failing model, while non-retryable 400/401/403 errors still halt the chain immediately.
  - Replaced permanently 404 Treasury / legacy-BLS RSS URLs in `src/news.py::POLICY_FEEDS` with live federal feeds (Federal Reserve, BLS Latest `bls_latest.rss`, SEC Press Releases).
  - Added per-cycle `last_cycle_venue_errors`, `last_venue_error_at`, and `cycle_errors=` telemetry in `ops/venues_paper_runner.py` alongside cumulative `venue_errors`.
  - Upgraded read-only `src/dashboard_v16_data.py` & `dashboard_v16.py` (AST guard intact) to inspect actual oneshot systemd results (`financebot-watchdog.service`, `financebot-curate.service`, `financebot-sentiment.service` via `systemctl show`), surface live stock price freshness (`live_market_snapshot.json` / `records.jsonl` fallback), display last-cycle vs lifetime venue errors, and show a plain-English Operational Health Alert Banner at the top whenever any check fails or prices go stale.
- **Clock-drift test fixture (`tests/test_train_dual.py`):** anchored `_seed_store`
  relative to `datetime.now(UTC)` instead of hardcoded `2025-06-01`, so
  `test_build_panel_is_leakage_safe_and_complete` remains inside
  `build_panel(..., lookback_days=400)` as wall-clock time advances.
- **`SPEC-W6-06` (`b1bb699`, independently audited `PASS`) — Post-Wave-6 Live-Data Paper Deploy Fixes:** Alpaca `CFEE` now normalizes negative coin-qty debits (`fee_qty=abs(qty)`, `fee_usd=fee_qty*price`) and permits symbolless USD cash fees (`cash_delta=-abs(fee_amount)`) while rejecting zero-qty and non-USD symbolless fees; `train_dual.py` `_resolve_embargo` widens the purge to the panel max label span (holiday-safe) and `build_feature_store.py` defaults to a `450d` lookback; off-hours XNYS equity startup accepts completed closes up to `4d` when `allow_closed_market_equity_close=True` (`run_bot.py`) while crypto always stays on the `900s` budget and session trading stays strict.
- **`SPEC-W6-07` — Dual-Horizon Live Boot & Audit CLI Fixes (`PENDING INDEPENDENT REVIEWER GATE`, never self-certified):** widened `PointInTimeFeatureStore.build_interday_snapshot` lookback to `500` calendar days (and `build_feature_store.py`/`train_dual.py` default `--lookback-days` to `500`) so thinly traded inverse ETFs (`SARK`, `SETH`, `RWM`, `DOG`) populate `ret_252`; added opt-in `hourly_bar_grace_seconds=0` default (`3600` in `run_bot.run_dual()`) to `verify_live_startup_contract` matching 1h completed crypto bars while failing closed beyond `max_staleness + grace`; fixed `audit_account._print_human` to format `account["scope"]["mode"]`.

### Changed
- **Lean Wave 6 — Paper-Only Venue Tracks, Final 4-Way Ablation & Go/No-Go Decision Gate (`D-035`, Phase 0 `803d5a9`, `SPEC-W6-01` `fc10deb`, `SPEC-W6-02` `f2e01a3`, `SPEC-W6-03` `4496aae`, `SPEC-W6-04` `291e449`, `SPEC-W6-05` — `PENDING INDEPENDENT REVIEWER GATE`, recorded in `specs/ACCEPTANCE-COVERAGE.md` §9):**
  - `Phase 0` (`803d5a9`): owner-approved `D-035` consolidating Wave 6 into 5 lean contracts (`SPEC-W6-01`..`SPEC-W6-05`), syncing `Vision.md` (+ byte-identical vault mirror), and verifying live read-only public Polymarket & Hyperliquid endpoints and fee schedules (`2026-12-06T09:07:58Z`, `$0.00`, zero keys; `tests/venues/fixtures/venue_protocols_verified.json` + `/root/Knowledge/Projects/financebot/Sources.md`).
  - `SPEC-W6-01` (`fc10deb`, independently audited `PASS`): Polymarket paper/calibration gym (`src/venues/polymarket_paper.py`, `src/venues/scoring.py`, `src/venues/__init__.py`) enforcing `fsync`ed hash-chained blind estimates before odds, explicit book sorting and unit-clean depth-walked VWAP + linear/quadratic taker fees + buffer, conservative edge + fractional binary Kelly + caps, append-only SQLite scoring ledger (`MIN_CONTRACTS_FOR_CLAIM=30`), AST/URL zero-real-money guard, and 6 pinned offline tests (`tests/venues/test_polymarket_paper_and_safety.py`).
  - `SPEC-W6-02` (`f2e01a3`, independently audited `PASS`): Hyperliquid pure-stdlib read-only mainnet collector (`POST /info` allow-list only, verbatim UTC clock-skew tracking), delta-neutral funding-rate arbitrage planner/simulator (signed entry basis drag, hourly funding accrual, isolated-margin liquidation), maker-limit multi-day breakout planner/simulator (Tier-0 `1.5 bps` default + `1.0 bp` target tier, taker fallback refusal, `"touch"` vs. `"trade_through"` fill modes), hard AST/`dir()`/URL no-mainnet-write guard (`src/venues/hyperliquid_paper.py`), and 5 pinned offline tests (`tests/venues/test_hyperliquid_paper_and_safety.py`).
  - `SPEC-W6-03` (`4496aae`, independently audited `PASS`): final four-way causal ablation `V0..V3` (`src/venues/final_ablation.py`) wrapping Wave 2 `src/ablation.py` + `src/replay.py` on one shared `CostModel` instance, identical window/symbols, and `seed=42`, with honest `V3ComponentGates` defaulting `system1_calibrated=False` (`"system1"` in `excluded_components`, `system1_multiplier=1.0`), paired day-blocked bootstrap 95% CIs, separated `SGOV` carry, `ai_spend_usd` + `venue_fees_usd`, `MIN_TRADES_FOR_CLAIM=100`, deterministic `reproducibility_sha256`, `"what_remains_unproven"`, `ops/deploy_gate.py` integration, and 4 pinned offline tests (`tests/venues/test_final_ablation.py`).
  - `SPEC-W6-04` (`291e449`, independently audited `PASS`): immutable `ForwardPaperPreRegistration` + read-only `AccountingLedger.open_readonly(...).trading_evidence()` evaluator (`src/venues/forward_paper.py`), pure no-override go/no-go decision engine (`ops/final_decision.py`, `--force` rejected with exit `2`, strictly `PROMOTE`/`STAY_SOAK`/`KILL_CRITERIA`/`BLOCKED`), additive `--decision-record` verification in `ops/deploy_gate.py`, committed honest initial `STAY_SOAK` (`0 / 100` live forward fills) artifacts (`artifacts/research/W6-forward-paper.md`, `artifacts/research/W6-decision.md`), and 6 pinned offline tests (`tests/venues/test_forward_paper_and_decision.py`).
  - `SPEC-W6-05`: docs, runbook, `OPERATIONS.md` §7 forward-paper milestone, `Vision.md` (+ vault mirror after merge), and `specs/ACCEPTANCE-COVERAGE.md` §8–§9 updates — `PENDING INDEPENDENT REVIEWER GATE` (never self-certified; no profitability claim; `/opt/financebot` remains untouched on the verified Wave 2 paper build).
- **Lean Wave 5 — Event-Driven Native System 1 Tactical Rubric (`D-034`, Phase 0 `fe96214`, `SPEC-W5-01` `dfaaef5`, `SPEC-W5-02` `3d036ef`, `SPEC-W5-03` `8fec71d`, `SPEC-W5-04` `4a4473e`, `SPEC-W5-05` `8e63db1` — 5/5 `PASS`, recorded in `specs/ACCEPTANCE-COVERAGE.md` §8):**
  - `Phase 0` (`fe96214`): owner-approved `D-034` consolidating Wave 5 into 5 lean contracts (`SPEC-W5-01`..`SPEC-W5-05`), syncing `Vision.md` (+ vault mirror) and `OPERATIONS.md`, and verifying live OpenRouter native Decisions protocol (`POST https://openrouter.ai/api/alpha/decisions`, `~perplexity/pplx-decider-latest` → `perplexity/pplx-decider-v1.2-20261016` on `Perplexity`, `$0.020/M` in / `$0.00/M` out, `460 ms`, `200 OK` on `2026-12-06T03:50:41Z`; `typesafe/jev-1.14` retired per `D-034`; fixture `tests/system1/fixtures/systemone_protocol_verified.json` + `artifacts/research/systemone-protocol.md`).
  - `SPEC-W5-01` (`dfaaef5`, independently audited `PASS`): native `SystemOneClient` (`src/system1/client.py`, strict endpoint/model allow-list enforcing `D-033` permanent ban), isolated `$0.10/day` SQLite `SystemOneBudgetLedger` (`src/system1/ledger.py`, `models/system1_budget_ledger.db`, leaving Wave 4 `src/llm/` `$0.50/day` ledger 100% untouched), deterministic `SystemOneKillSwitch` (`src/system1/kill_switch.py`), `config.py` System 1 constants, and 14 pinned offline tests (`tests/system1/test_client_ledger_killswitch.py`).
  - `SPEC-W5-02` (`3d036ef`, independently audited `PASS`): pure event-driven `collect_triggers` (`src/system1/triggers.py`, zero periodic per-symbol polling), versioned 3-way `choice` rubrics + cached `disambiguate_entity` seam + `SystemOneEntryGate` (`src/system1/rubrics.py`), thin default-off `system1_gate=None` entry hook in `src/tactical_executor.py` keeping deterministic pricing/sizing/exits untouched, and 10 pinned offline tests incl. `src.broker`/`OrderIntent` AST guard (`tests/system1/test_triggers_rubrics_separation.py`).
  - `SPEC-W5-03` (`8fec71d`, independently audited `PASS`): out-of-sample calibration harness (`src/system1/calibration.py`: Brier, base-rate Brier, `brier_skill`, 10-bin `ECE`, confusion, coverage, deterministic day-blocked 95% bootstrap CI `seed=42`, 6-condition `passes_calibration_gate`, read-only `--status` CLI), locked `1.0×` entry size modulation gate (`src/system1/sizing_gate.py`), and 7 pinned offline tests (`tests/system1/test_calibration_and_sizing.py`).
  - `SPEC-W5-04` (`4a4473e`, independently audited `PASS`): deterministic paired-arm `D0..D3` evaluator + `RD-06` model profile (`src/system1/eval_rd04_rd06.py`, Wave 2 `SymbolCostModel` + exact `Decimal` System 1 call costs), manual-only `$0.08`-capped capture script (`ops/run_w5_system1_eval.py`, throwaway temp ledger leaving zero `*.db` in repo), live-captured redacted 48-call snapshot (`tests/system1/fixtures/w5_system1_snapshot.json`, `$0.00023260` total spend, `1.0000` schema validity, 275 ms p50 / 301 ms p95 local latency), honest `inconclusive` reports (`artifacts/research/RD-04-system1-edge.md`, `RD-06-system1-models.md`), and offline recomputation tests (`tests/system1/test_rd04_rd06.py`).
  - `SPEC-W5-05`: docs, runbook, `OPERATIONS.md` §7 `n >= 200` calibration milestone, and coverage inventory (`README.md`, `README_SIMPLE.md`, `OPERATIONS.md`, `CHANGELOG.md`, `specs/ACCEPTANCE-COVERAGE.md`, `Vision.md`) — `PENDING INDEPENDENT REVIEWER GATE` (never self-certified; no profitability claim; `/opt/financebot` remains untouched on the verified Wave 2 paper build).
- **Review & escalation protocol update (`D-032`, `85a9a0f`):**
  - Retired `alt-reviewer` (`GPT-6.2 Sol`) in favor of a single independent cross-vendor reviewer (`Claude Sonnet 5.5`, read-only) on non-Claude implementer diffs, with a hard 2-fail stop-and-escalate-to-owner rule and a pragmatic blocking bar (block on real safety, money/budget, leakage, fail-open, regression, or spec-contract defects; no fuzz-theater `FAIL`s).
- **Lean Wave 4 Phase 0 & Batch 1 (`D-031`, `bf48746`, `SPEC-W4-01` `3fc7888`, `SPEC-W4-02` `2d0936c`, all independently reviewer-accepted `PASS`):**
  - `Phase 0` (`D-031`, `Vision.md`, `specs/WAVE-4-mimo-system2-router.md`, `tests/llm/fixtures/openrouter_catalog_verified.json`): consolidated Wave 4 into 5 lean contracts (`SPEC-W4-01`..`SPEC-W4-05`), pinned the owner-approved 2-tier hybrid OpenRouter + headless `agy` routing chain with live-verified catalog pricing, and baked in 10 pre-flight spec fixes.
  - `SPEC-W4-01` (`src/llm/models.py`, `src/llm/router.py`, `src/llm/client.py`, `src/llm/agy_client.py`, `src/llm/prompts.py`, `tests/llm/test_router_and_clients.py`): hybrid Tier-A/Tier-B router, OpenRouter HTTP client, read-only headless `agy` CLI wrapper, and versioned strict-JSON prompt/schema builders (`38/38` offline tests green).
  - `SPEC-W4-02` (`src/llm/ledger.py`, `src/llm/service.py`, `tests/llm/test_budget_and_service.py`): SQLite `$0.50/day` hard budget cap (`BEGIN IMMEDIATE` reserve/reconcile/overrun->`HALT_INTEL`, 3-refusal->`HALT_INTEL`, AGY `$0` OpenRouter spend + daily call caps, fail-closed corruption detection) and `LLMService` deterministic fallback/degradation engine with single same-model repair + UTF-8 surrogate sanitization (`87/87` offline `tests/llm/` green).
- **Wave 4 Batch 2 (`SPEC-W4-03` `8dfb795`, `D-033` `44763ef`, `SPEC-W4-04` `85850f9`, `SPEC-W4-05` — `PENDING INDEPENDENT REVIEWER GATE`, all as recorded in `specs/ACCEPTANCE-COVERAGE.md` §7):**
  - `SPEC-W4-03` (`8dfb795`): unified real capped bake-off — `$0.014551 <= $0.35` OpenRouter spend over 28 captured calls — with `RD-07`/`RD-05` artifacts (`artifacts/research/RD-07-model-bakeoff.md`, `artifacts/research/RD-05-intel-llm.md`) and the `AgyClient` v1.5.25 envelope fix (`structured_output` + `input_tokens`/`output_tokens`).
  - `D-033` (`44763ef`): permanent ban of `z-ai/glm-5.3-flash` everywhere (catalog, router, bake-off, and every active/fallback path) and `config.LLM_MODEL` default switch to `deepseek/deepseek-v4.1-flash-1017` (banned overrides fail closed).
  - `SPEC-W4-04` (`85850f9`): Wave 3 `IntelDigestor` (`src/llm/digestor.py`) and the benchmark-gated migration of `generate_sentiment.py`, `curate_universe.py`, and `src/execution.py`, with `src/strategist.py` untouched pure math.
  - `SPEC-W4-05`: docs, runbook, secrets hygiene and coverage inventory (`README.md`, `README_SIMPLE.md`, `CHANGELOG.md`, `OPERATIONS.md`, `specs/ACCEPTANCE-COVERAGE.md`) — `PENDING INDEPENDENT REVIEWER GATE` (never self-certified; no profitability claim; `/opt/financebot` remains on the verified Wave 2 paper build).
- **Wave 3 pre-flight spec amendments (`D-030`, `specs/WAVE-3-intel-engine-v2.md`, `src/intel/connectors/__init__.py`):**
  - Resolved 9 spec contradictions ahead of parallel Wave 3 implementation: separated Gate 3 duplicate rejection from age decay, reused `models.GateResult`/`FilterVerdict` with `url=None` Tier-1 fallback, pinned typed connector/recorder result dataclasses (`SecFetchResult`, `InsiderCluster`, `GdeltFetchResult`, `BackfillResult`, `DepthQuote`), pinned FRED 20-obs/12-month lookbacks, added `as_of` + absolute counts to GDELT `shock_intensity`, fixed `SnapshotRecorder` negative-skew flag semantics, defined `LEGACY_NEWS_ENABLED=false` gating without breaking legacy unit tests, pinned `RD-01`/`RD-08` evaluation contracts, extended `D-029` loader-boundary trust model Wave-3-wide, and added `src/intel/connectors/__init__.py`.
- **OpenCode v2 harness migration (`AGENTS.md`, `specs/ACCEPTANCE-PROTOCOL.md`,
  `specs/ACCEPTANCE-TEMPLATE.md`):**
  - Replaced Pi coding-harness roles and tools (`reviewer-task` =
    `openrouter/openai/gpt-6.1-terra`, `implementer` = `xiaomi/mimo-v2.6-pro`,
    `reviewer` = `moonshotai/kimi-k3.1-pro`, `workflow_agent`, `codemode`,
    `pi-workflow-tools/pi/agents.mjs`, `/root/.pi/`) with OpenCode v2 routing
    backed by `/root/.config/opencode/AGENTS.md` and `opencode.jsonc`:
    primary `build` (`openrouter/google/gemini-4-neon#high`; may perform
    small/ordinary edits directly but never self-certifies `SPEC-*` items) and
    read-only `plan` (now allowlisted for `/root/financeBot/PLAN.md`), default
    `worker` (`openrouter/deepseek/deepseek-v4.1-flash-1017`, 60-step cap,
    sizing target `<= 45`), escalation implementers `escalate-opus` /
    `escalate-fable` (60 steps), and read-only shell-capable cross-vendor
    reviewers `reviewer` (`openrouter/anthropic/claude-sonnet-5.5`, 40 steps)
    and `alt-reviewer` (`openrouter/openai/gpt-6.2-sol`, 40 steps, mandatory
    whenever Claude authored code and for rule 4 dual cross-vendor sign-off).
    Explicitly enforces the global `GPT-6.1 Terra` ban across all coding roles
    while keeping `xiaomi/mimo-v2.6-flash` / `xiaomi/mimo-v2.6-pro` untouched
    as the bot's runtime System 2 intelligence models (`FBOT-05`).
  - Preserved all project-local guardrails verbatim: `OPERATIONS.md` two-tree
    deploy runbook (`/root/financeBot` → `/opt/financebot`), `Vision.md` 6-wave
    contract, `No spec, no code`, binary `PASS`/`FAIL`, adversarial
    fail-closed/silent-fallback hunting, targeted pytest rule, commit-per-item,
    hard 3-round stopping rule, immutable SHA anchors, and all bot/testing/VCS
    standards.
  - Pre-migration WIP preservation: the 10 uncommitted unreviewed W3-02
    round-5/6 files (`D-026`–`D-028`, 50/50 `tests/intel/test_ontology.py`
    passing) were parked cleanly on isolated branch `wip/w3-02-round6`
    (`f1e7540`, NOT accepted; no wave advance or deploy authority) before
    migrating `master`.
  - Verification: `/root/financeBot/.venv/bin/python -m pytest tests/intel/test_intel_store.py -q`
    (**106 passed** on `master`), global OpenCode config updated in
    `/root/pi-projects/opencode-workflow/config/opencode.jsonc` (`npm run sync`
    + `npm run verify -- --schema --live` PASS), and `opencode --standalone
    debug agents` verified inside `/root/financeBot`.

### Added
- **Offensive Wave 7 — Small-Capital Multi-Venue Profit Engine (`$1k–$5k`), Plumbing Unblocks & Live-Paper Tournament (`D-037`, Phase 0 `ff0ecc4`, `SPEC-W7-01` `9e13614` / re-verified `1bb1b60`, `SPEC-W7-02` `c53ce1e`, `SPEC-W7-03` `d2f2c68`, `SPEC-W7-04` `453c1e5`, `SPEC-W7-05` `dd72392`, `SPEC-W7-06` code `2af95af` + docs `1bb1b60` — CLOSED 6/6 `PASS` (`Reviewer — Claude Sonnet 5.5`, 2,724/2,724 full offline suite green), recorded in `specs/ACCEPTANCE-COVERAGE.md` §10):**
  - `SPEC-W7-01` (`9e13614`, independently audited `PASS`, Round 2): 10 live-blocking plumbing unblocks + `offensive_micro` risk profile (`min(0.25 * equity, $1,250)` hard cap, `-6%` 24h / `-10%` / `-12%` 7d / `-18%` / `-25%` drawdown ladder), margin/paper withdrawable cash + scoped ledger path (`models/account_ledger.{paper|live}.db`), 500-order `GetOrdersRequest` pagination, `run_dual()` `resolve_risk_policy()` wiring, unclamped `reduce_only=True` exits, `CRYPTO_SPOT_EXECUTION_ENABLED=False` enforcement, XNYS calendar session-hours staleness & `stale -> FREEZE_NEW_ENTRIES`, `estimate_covariance()` `* 252.0` annualization, proportional long-only `_apply_exposure_caps()`, `MACRO_HEDGE_OVERLAY_ENABLED` gate, equity-only `_classify_regime()`, once-per-trade net-edge hurdle (`15 bps + 1.5 bps/day`), `fcntl.flock` atomic PIT `records.jsonl` persistence, and historical FRED `backfill_mode` vintage handling (`tests/test_w7_01_plumbing.py`).
  - `SPEC-W7-02` (`c53ce1e`, independently audited `PASS`, Round 2): Polymarket + Kalshi Velocity Printer — durable SQLite `_positions` + Global/US Polymarket fee profiles + strict `trade_through` maker fill simulation (`src/venues/polymarket_paper.py`), pure-stdlib AST-guarded read-only Kalshi collector & exact `ceil_cent` quadratic fee model (`src/venues/kalshi_paper.py`), deterministic NegRisk / logical monotonicity / 3-way equivalence-gated Poly↔Kalshi parity arb scanner (`src/venues/pm_arb_scanner.py`), and resolution-lag sniper (`E3`), blind-Kelly directional (`E4`), and shadow-only maker-reward quoting (`E5`) engine (`src/venues/pm_velocity_engine.py`, `tests/venues/test_w7_02_pm_velocity.py`).
  - `SPEC-W7-03` (`d2f2c68`, independently audited `PASS`, Round 1): Hyperliquid Spot+Perp Carry & Carry-Aligned TSMOM — read-only `fundingHistory` 24h/72h EMA & 14d OI z-score + verified native HL spot-perp universe selector (`src/venues/hyperliquid_paper.py`), true delta-neutral Spot+Perp Carry (`2A`), anti-crowding vol-targeted TSMOM with taker-costed `3× ATR_14` hard stops (`2B`), and strictly `0%` live-eligible shadow-only alt carry/squeeze (`2C`) in `src/venues/hl_offensive_engine.py` (`tests/venues/test_w7_03_hl_offensive.py`).
  - `SPEC-W7-04` (`453c1e5`, independently audited `PASS`, Round 1): Alpaca Concentrated Catalyst Engine & Validation Floor — deterministic `load_sec_cik_ontology()` (`src/intel/ontology.py`, preserving `AMBIGUOUS_TICKERS` and `PSQ`/`PSQH` invariants), PIT-strict `src/catalyst_scanner.py` (universe filter hard-banning `TLT/IEF/LQD/HYG` & inverse ETFs, S1 Form 4 insider clusters, S2 PEAD + fractional `day` marketable limit `ask + 5 bps`, S3 material 8-K `1.01/2.01/5.02`, and `reduce_only=True` exits), signed Intel v2 + System 1 features in `src/intel/service.py`, concentrated offensive catalyst allocation in `src/strategist.py` (`4–5` / `6–8` slots, `0.25` max symbol weight & annual vol target, `SGOV` residual-only), and rule G8 positive-expectancy OOS floor in `src/validation.py::assert_validation_gate()` (`allow_negative_oos=False` strict default, `tests/test_w7_04_catalysts.py`).
  - `SPEC-W7-05` (`dd72392`, independently audited `PASS`, Round 1): Active AI Offense Stack — fixed `_gate_passed()` for Wave 3 `IntelEvent`s (`src/system1/triggers.py`), 3 signed offensive System 1 rubrics + `resolution_equivalence` + `signed_conviction_score()` + Bayesian unlock (`n >= 60` paper / `n >= 100` live, `ECE <= 0.08`, `P(BSS > 0) >= 0.90`), refreshed router catalog with 7-day expiry warning + `$0` AGY Carbon `pm_forecaster`/`pm_rule_auditor` (`30/day`) + `D-033` ban intact, signed `DigestBrief` with `>= 1024`-token cacheable prefix, and `$0.15/day` offensive runtime default + equity-scaled soft governor + Day-60 `> 10%` ROI demotion (`tests/system1/test_w7_05_system1_offense.py`, `tests/llm/test_w7_05_llm_offense.py`).
  - `SPEC-W7-06` (`2af95af` code + `1bb1b60` docs, independently audited `PASS`, Round 2 + Wave 7 6/6 Closure Gate): equity-tier `src/capital_router.py` (`$1k/$2.5k/$5k/$15k+`, `exp(2*g_hat)` tilt, 14d capacity clip, `[0.7, 1.2]` regime throttle, hard venue caps `PM<=60%/HL<=45%/Alpaca<=50%`, `-30%` sleeve demotion, fail-closed post-conditions), AST-pure Wave 7B `BaseLiveAdapter` & mandatory dual-latch `verify_live_arm()` (`src/venues/live/__init__.py`), read-only `?mode=ro` tournament aggregator (`ops/offensive_tournament.py`), 5-engine zero-override graduation gate (`ops/graduation_gate.py`, `--force` exit `2`), `deploy/financebot-venues.service` (`systemd-analyze verify` clean), additive stdlib-only `financebot-venues.service` monitoring in `ops/watchdog.py`, and 43 tests (`tests/test_w7_06_tournament_and_router.py`). `/opt/financebot` remains paused and untouched post `D-036`.
  - **Wave 7A Operational Completion (`SPEC-W7-06b` `226e320`, `SPEC-W7-06c` `ad99ae7`, both independently audited `PASS`):**
    - `SPEC-W7-06b` (`226e320`, Round 2 `PASS`): 24/7 paper-only multi-venue collector & runner loop (`ops/venues_paper_runner.py`, `deploy/financebot-venues-runner.service`, `tests/test_w7_06b_venues_runner.py`) with stateful per-coin Hyperliquid `2A` carry & deduped `2B` TSMOM, idempotent Polymarket blind-before-odds / open positions, strictly-later passive maker `fill_integrity` (exporting `None` until evaluated), explicit `is_exhaustive` NegRisk partitions, bounded `arb.keys`, per-venue error isolation, and atomic fail-closed `models/graduation_inputs.json` export rejecting synthetic/unverified replays.
    - `SPEC-W7-06c` (`ad99ae7`, Round 1 `PASS` + `7d6bb49` Round 2 `PASS` live HL pagination/429 backoff fix): causal historical replay CLI (`ops/run_w7_replays.py`, `tests/test_w7_06c_replays.py`) for Engine `2B` (1-yr Hyperliquid TSMOM: next-bar `trade_through` maker entries, `>30%` crowding skip, taker-costed `3× ATR_14` stops) and Engine `3` (2-yr Alpaca PIT catalysts: `available_at <= decision_time`, `TLT/IEF/LQD/HYG` & inverse ETF hard bans, separated `SGOV` residual carry, `reduce_only` exits), with `seed=42` day-blocked bootstrap 95% CI, canonical `reproducibility_sha256`, `synthetic_fixture` honesty guard, and manual-only read-only `--fetch-hl-live` (`POST /info` `candleSnapshot`/`fundingHistory` with rate-limit sleep & bounded 429 retry). First real 1-yr Hyperliquid `2B` replay (`2025-12-07`→`2026-12-07`, `BTC/ETH/SOL/HYPE`, `$0.00`, zero keys): `29` trades, `+$96.39/trade` net expectancy, `+27.95%` net return, Sharpe `1.11`, max DD `17.08%`, 95% CI `[-$62.66, +$269.33]` (`not_significant`, `CONTINUE_PAPER`).
    - `SPEC-W7-06d` (`1b887d8`, Round 1 `PASS`): live read-only Polymarket Gamma + Kalshi market discovery wired into `ops/venues_paper_runner.py` (strictly stripping price/odds before blind estimation, persisting `BlindEstimate(odds_seen=False)` before CLOB `/book` fetch, confirmed non-augmented exhaustive NegRisk grouping, `--max-pm-markets` / `--max-kalshi-markets` / `--disable-discovery`, 17 offline tests in `tests/test_w7_06b_venues_runner.py`).
    - `SPEC-W7-06e` (`7e166cc`, Round 2 `PASS`): read-only 2-yr Alpaca `StockHistoricalDataClient` + SEC EDGAR PIT historical fetcher (`ops/fetch_alpaca_pit_history.py`, shared `>=0.15s` SEC pacer, true `acceptanceDateTime` / `+3d` fallback, 29 offline tests in `tests/test_w7_06e_alpaca_pit_history.py`). First real 2-yr Engine `3` replay (`2024-12-09`→`2026-12-04`, `31/40` mid-caps, `41` executed pure-PEAD trades, `0` PIT violations, `real_market_verified=True`): trading net PnL `-$1,334.72`, separate `SGOV` carry `+$5.06` (`insufficient_evidence`, `CONTINUE_PAPER`).
    - `SPEC-W7-06f` (`760541e`, Round 2 `PASS`): Polymarket Gamma 24h-volume-sorted discovery (`order=volume24hr&ascending=false`, wider `100..200` page, strict blind sanitization intact), Kalshi v3.39.0 fixed-point string activity parsing (`volume_24h_fp`, `open_interest_fp`, `volume_fp`, `liquidity_dollars`) + `mve_filter=exclude&min_close_ts=...&max_close_ts=...` liquidity filter & ranking, and `--catalyst-types` filter on `ops/fetch_alpaca_pit_history.py` (53 tests passing across `test_w7_06b_venues_runner.py` + `test_w7_06e_alpaca_pit_history.py`).
    - `SPEC-W7-06g` (`1619e99`, Round 2 `PASS`): Interactive Read-Only Wave 7 V16 Multi-Venue Command Center (`src/dashboard_v16_data.py`, `dashboard_v16.py`, `deploy/financebot-dashboard.service` on port `8501` with `ProtectSystem=strict`, `NoNewPrivileges=true`, `MemoryMax=512M`, `tests/test_w7_06g_dashboard_v16.py` — 48 passed incl. legacy dashboard tests): 5 interactive dark-theme tabs (V16 Graduation Dyno, live Capital Router Simulator, Live Venues Telemetry, Alpaca + Real Historical Replays, Safety/Dual-Latch/Ledgers Audit).
- **Wave 3 Phase 2 Intel v2 integration & RD-01 rubric (`SPEC-W3-10` `d973ac7`, `SPEC-W3-11` `482db2e`, both independently reviewer-accepted `PASS`):**
  - `SPEC-W3-10` (`config.py`, `src/news.py`, `src/execution.py`, `curate_universe.py`, `src/data.py`, `src/startup_contract.py`, `src/strategist.py`, `src/intel/service.py`, `tests/intel/test_intel_integration.py`): Google-News `"{symbol} stock"` RSS retired from live decision paths behind `FINANCEBOT_LEGACY_NEWS_ENABLED=false` (strict, default `False`); `IntelService` ingest + PIT `intel:*` feature derivation wired into the InterdayStrategist with `*_missing` indicators and audit traces; `/opt/financebot` untouched.
  - `SPEC-W3-11` (`artifacts/research/RD-01-news-quality.md`, `tests/intel/fixtures/rd01_sample_corpus.json`, `tests/intel/test_rd01_rubric.py`): prior-art review, 5-criterion news-quality rubric, and 120-event scored corpus with recomputed agreement math (confusion matrix, raw agreement, Cohen's kappa).
- **Wave 3 Phase 3 RD-08 adversarial corpus, leakage proof & closure artifacts (`SPEC-W3-12` — pending independent reviewer gate, NOT self-certified):** checked-in 8-class adversarial corpus `tests/intel/fixtures/rd08_adversarial_corpus.json` (PSQ vs PSQH collision, same-day FRED revisions, SEC acceptance vs filing, republished-wire duplicate, Tier-3 clickbait incl. subdomain/spoof variants, ambiguous tickers, macro retroactive revision, future-dated events; 40 entity-disambiguation cases), deterministic offline evaluator `src/intel/eval_rd08.py` (`EVAL_RD08_VERSION = "1.0.0"`, exact entity-disambiguation precision/recall/F1 with `psq_psqh_collisions = 0`, `unpinned_ambiguous_leaks = 0`, `leakage_violations = 0`), pytest suite `tests/intel/test_rd08_adversarial.py`, research artifact `artifacts/research/RD-08-adversarial.md` (full `SPEC-W3-01`..`SPEC-W3-12` acceptance & evidence table), and Wave 3 docs + `OPERATIONS.md` §4/§7 item 8 closure (`README.md`, `README_SIMPLE.md`). Note: no live profitability or API-uptime claim; `/opt/financebot` still runs the verified Wave 2 paper build until an owner-authorized deploy.
- **Wave 3 Batch 1B prediction-market backfill, order-book recorder & 4-gate filter (`SPEC-W3-07`..`W3-09`, all independently reviewer-accepted `PASS`):**
  - `SPEC-W3-07` (`src/intel/connectors/polymarket.py`, `src/intel/connectors/kalshi.py`, `tests/intel/test_prediction_market_connectors.py`): Read-only HTTPS URL allow-listed Polymarket CLOB `prices-history` (`fidelity=<minutes>`) and Kalshi `candlesticks` (`end_period_ts` + `close_dollars`/`close`, explicit `mid` vs `last` basis) backfill connectors with strict `[0, 1]` probability validation, bucket-close `available_at`, deterministic `IntelStore`-idempotent events, `BackfillCoverage` gap reports, and persisted `market_metadata`.
  - `SPEC-W3-08` (`src/intel/recorder.py`, `tests/intel/test_recorder.py`): Append-only SHA-256 hash-linked JSONL `SnapshotRecorder` with size-based segment rotation carrying `prev_hash` headers, tamper detection via `verify_chain()`, Decimal-exact `walk_book_depth()`/`depth_walk()` with PIT `as_of` filtering and `InsufficientDepth` guard, verbatim UTC `exchange_ts`/`received_at` with `clock_skew_seconds`/`clock_skew_flagged`, and non-fatal bounded retry buffer + drop counter.
  - `SPEC-W3-09` (`src/intel/filter.py`, `tests/intel/test_filter.py`): Pure deterministic 4-gate filter (`FILTER_VERSION = "4g-v1"`, reusing `models.GateResult`/`FilterVerdict` with zero network/LLM imports): fixed 1→2→3→4 short-circuiting over entity disambiguation (Wave 5 `AmbiguousEntity` sorted `candidates` seam), strict source tiering (Tier-3 ban, subdomain inheritance, backslash/userinfo/whitespace spoof rejection, `url=None` Tier-1 source map), `D-030` PIT duplicate-first + exponential novelty decay (`config.NEWS_TAU_DAYS`), deterministic causal horizon tagging, exact composite confidence, and `IntelStore.insert_rejected()` audit persistence.
- **Wave 3 Batch 1A primary intelligence connectors & derived macro features (`SPEC-W3-03`..`W3-06`, all independently reviewer-accepted `PASS`):**
  - `SPEC-W3-03` (`src/intel/connectors/sec_edgar.py`, `tests/intel/test_sec_edgar.py`): SEC EDGAR item-coded `8-K` parser (15 material items, `9.01` poison-pill exclusion), real SEC Form 4 `<value>` XML + document-level `<aff10b5One>` parser with expat `DOCTYPE`/`ENTITY` guard across all encodings, conservative `+3d` missing-acceptance lag, and PIT rolling 14-day `InsiderCluster` emission.
  - `SPEC-W3-04` (`src/intel/features.py`, `tests/intel/test_fred_features.py`): 7 PIT-gated `macro:*` derived FRED features (`slope_2s10s_pct` date-aligned on latest common UTC observation date, `real_yield_10y_pct`, `real_yield_change_20d_bps`, `hy_oas_pct`, `hy_oas_change_20d_bps`, `cpi_yoy_pct`, `fed_funds_pct`) with vintage-safe append immutability and `<field>_missing` indicators.
  - `SPEC-W3-05` (`src/intel/connectors/gpr.py`, `tests/intel/test_gpr.py`): Caldara-Iacoviello `GPRD`/`GPRT`/`GPRA` (plus published `GPRD_THREAT`/`GPRD_ACT` aliases) parser & connector with explicit `source_url`/`retrieved_at`, `UPSTREAM_GPR_XLS_URL`, idempotent `ingest_gpr_events()`, causal `shift(1)` 252-day z-score, 20-day escalation, and divide-by-zero-safe `acts_ratio`.
  - `SPEC-W3-06` (`src/intel/connectors/gdelt.py`, `tests/intel/test_gdelt.py`): GDELT geopolitical/supply-chain shock feed with inflection-aware `SHOCK_TAXONOMY`, 5s rate-limit floor, 20m ingestion lag, URL-host vs domain validation, strict English filter, and deterministic `(as_of - 24h, as_of]` absolute-count `shock_intensity`.
- **Owner-approved clean-slate rewrite of Wave 3 entity ontology (`SPEC-W3-02`, D-029).**
  `src/intel/ontology.py` rewritten clean-slate (compact deterministic module, was 2,219 lines):
  deterministic, offline, trust at the loader boundary only; in-process
  callers trusted (no `ContextVar`/`weakref` DRM). `AmbiguousEntity.candidates`
  is the Wave 5 `entity_disambiguation` shortlist seam;
  `search_query_for` returns the exact quoted Alpaca/legal name
  (closes OPERATIONS.md §7 item 8). `tests/intel/test_ontology.py` rewritten
  (offline test suite, <0.5s); `test_intel_store.py` offline suite passes.
- **Central acceptance protocol + per-item dispatch template (docs-only).**
  `specs/ACCEPTANCE-PROTOCOL.md` — one acceptance rulebook for every current
  and future `SPEC-*` item across the six waves (73 IDs): binary `PASS`/`FAIL`
  verdicts with `FAIL — blocked:<reason>` as a descriptive `FAIL` (never a
  third state or waiver), reviewer independence (builders author tests but
  cannot self-certify; reviewers execute evidence plus own probes), the
  evidence/provenance standard (offline mocked tests vs externally captured
  data; URL/hash/label alone is not authenticity; authenticity ≠ byte
  integrity; paired valid-input acceptance + tamper rejection examples that
  decide no current CIK design), 3-round fix/audit cap with counters
  persisting across sessions/branches (W3-02 exhausted: 4 audits `FAIL`, no
  fix round authorized), reopen-on-regression for accepted items, and the
  immutable-anchor / narrow preservation-exception / budget rules.
  `specs/ACCEPTANCE-TEMPLATE.md` — the required pre-dispatch contract (scope /
  non-goals / dependencies / baseline SHA, trust boundary + caller model,
  invariant → positive + negative/adversarial acceptance pairs, exact per-ID
  targeted evidence command + expected assertion/artifact, provenance /
  assumptions / permissions, reviewer + escalation / budgets, definition of
  done, unresolved questions). Companion 73-ID inventory is
  `specs/ACCEPTANCE-COVERAGE.md` (separate parallel docs task). Linked and
  integrated from `AGENTS.md`, `README.md` and `README_SIMPLE.md`.
- **Wave 3 entity & ETF macro-driver ontology (`FBOT-04(a)`, `RD-08`,
  `SPEC-W3-02`)** — `src/intel/ontology.py` plus `tests/intel/test_ontology.py`
  and CIK fixtures:
  * Deterministic, fail-closed entity resolution (`resolve` /
    `resolve_exact` / `driver_exposure`, `ONTOLOGY_VERSION = "1.0.0"`): the
    `PSQ` (ProShares Short QQQ) vs `PSQ Holdings, Inc.` (`PSQH`) collision is
    structurally impossible, ambiguous common-word tickers (`SH`, `DOG`,
    `AI`, `MO`, `ALL`, `KEY`) raise `AmbiguousEntity` unless pinned by a
    class-qualified hint / hint + asset class / disambiguating name (a bare
    hint alone never pins), a bare ticker hint never overrides a foreign name
    in the text (`NoCanonicalEntity`), a bare ticker inside free text resolves
    only as a full-string mention or with canonical name/alias evidence for
    the same entity (`"PSQ-Ventures ..."`, `"PSQ ventures ..."` and every
    other spelling are rejected -- a total rule, not a pattern), and unknown
    symbols are rejected, never auto-created.
  * CIK-authoritative identity that is never invented: real, source-provenanced
    SEC filing-index evidence for the ProShares Trust share classes
    `PSQ`/`SH`/`DOG`/`RWM` (CIK `0001174610`) and PSQ Holdings Inc (`PSQH`,
    CIK `0001847064`) is bundled as transcribed excerpts with source URLs and
    check date (`tests/intel/fixtures/sec_fund_metadata_evidence.json`,
    injectable via `load_sec_fund_metadata` ->
    `build_ontology(sec_fund_metadata=...)`), alongside the unchanged official
    `company_tickers.json`-format mapping seam (`load_company_tickers` ->
    `build_ontology(company_tickers=...)`). With no source the CIK stays
    `None`; sources must agree; mapping `title`s are verified against entity
    names on every path (raw payload and preloaded loader rows alike --
    `load_company_tickers` preserves source title + provenance, conflicting
    source titles reject, bare `{TICKER: cik}` maps are refused); all-zero and
    unsourced CIKs are refused. Trust has one explicit boundary (round-3
    reviewer fix, owner-authorized): `CikEvidence` rows are minted at the
    acquisition boundary only (validated loaders / bundled captured
    identities -- a hand-built row, arbitrary source string or missing titles
    can never attest identity), the public `Ontology` constructor binds only
    the approved offline captured identities and compares every row against
    them (registrant titles vs the registrant binding, series/issuer titles vs
    the entity, a missing series name only with an explicit verified series
    identity, a known ticker+CIK pair never reused with a fake `legal_name`),
    SEC fund-metadata rows outside the captured set are refused (honest
    limitation: extending them needs a new approved capture), and new CIKs
    enter only through the unchanged official `company_tickers.json` mapping
    seam. A CIK may only be shared
    by ETF share classes of one registrant (CIK = registrant, ticker+series =
    ETF); any other shared CIK or name surface is a build/construction-time
    `OntologyIntegrityError`. The checked-in company-mapping example is
    explicitly synthetic seam test data (provenance:
    `tests/intel/fixtures/company_tickers_synthetic_example.PROVENANCE.md`).
  * Injected Alpaca asset-name seam (`alpaca_asset_names`) so news queries use
    the exact quoted fund name (OPERATIONS.md §7 item 8), with
    conflict-fails-closed semantics and normalised-key collision refusal
    (never last-write-wins).
  * Required ETF driver seed (data with per-link `rationale`):
    `TLT`/`IEF` -> `rates:us10y`/`rates:real10y`, `LQD` ->
    `credit:ig_oas`/`rates:us10y`, `HYG` -> `credit:hy_oas`/`equity:spx`,
    `SGOV` -> `rates:us3m`, `PSQ`/`SH`/`DOG`/`RWM` -> `equity:ndx`/`spx`/`dji`/`rut`,
    `SETH`/`BITI` -> `crypto:eth`/`btc`, `GLD` -> `commodity:gold`, `USO` ->
    `commodity:oil`; configured-universe coverage of
    `config.CORE_UNIVERSE ⊕ config.HEDGE_UNIVERSE` fails CI on any
    `ontology_gap`.
  * Evidence: `.venv/bin/python -m pytest tests/intel/test_ontology.py -q`
    (39 passed after the owner-authorized round-3 fix round: the public
    `Ontology` constructor runs the same validation as the factory **and**
    compares every CIK binding against the official captured identities
    (hand-built `CikEvidence` rows are refused, so a caller-created row can
    never attest itself), custom bindings
    carry fingerprint-qualified versions `1.0.0+<fingerprint>` so changed
    driver weights can never share the canonical `1.0.0`, and the canonical
    seed digest is pinned immutably so a source driver edit can never keep
    `1.0.0` across fresh processes). Wave 3 execution
    state: `artifacts/research/WAVE-3-execution-ledger.md`.
- **Wave 1 core hardening (`FBOT-01`, `SPEC-W1-01`..`SPEC-W1-11`)** — code,
  tests and docs, in independently tested pieces:
  * `src/startup_contract.py` (`verify_live_startup_contract`,
    `StartupContractReport`/`CoverageReport`) proves the live start **before**
    any `Broker()` exists: `REQUIRED_LIVE_MODEL_ROLES = ('expected_return',)`
    must be registered and loadable, and `MIN_PRICE_COVERAGE` /
    `MIN_FEATURE_COVERAGE` (0.90) of the universe must carry a fresh price and
    a complete interday feature row (no older than
    `STARTUP_MAX_DATA_STALENESS_SECONDS`). `run_bot.run_dual()` now orders
    feature-store load → registry → contract → `Broker()` → loop, and
    `TacticalExecutor.__init__` re-verifies the same roles.
  * `DETERMINISTIC_ROLE_CONTRACT`: `regime` is computed by
    `src/strategist.py::_classify_regime(features)` and needs **no** model
    artifact — declared so it is neither silently required (which would block
    every live start) nor silently ignored.
  * `order_acks_log.csv` as a first-class artifact:
    `src/trade_log.append_order_ack()` writes exactly
    `ORDER_ACK_LOG_COLUMNS` (never `pnl`) and counts write failures
    (`ACK_WRITE_FAILURE_COUNT`/`get_ack_write_failure_count()`);
    `trades_log.csv` remains fill truth.
  * `src/macro.py::_intraday_bar_records()` emits one PIT record per (symbol,
    bar, field) with `event_time = bar_start`,
    `available_at = bar_start + bar_duration` and
    `revision_id = f"{symbol}:{bar_start.isoformat()}"`;
    `build_intraday_snapshot()` now fills `last_price` plus `bar_range_bps`,
    `ret_1m`/`ret_5m`, `realized_vol_30m/60m`, `vwap_distance`,
    `volume_percentile` and `price_age_seconds`.
  * Vintage-safe macro revision IDs
    (`{series_id}:{event_time}:{available_at}:{value_sha1}`): a revised value
    appends a new vintage instead of overwriting the earlier one; ingestion
    dedupes only identical `(event_time, revision_id)` pairs.
  * `models/equity_curve.jsonl` with `ROLLING_PNL_WINDOW_HOURS` /
    `EQUITY_CURVE_MAX_SAMPLES`: a genuine 24h rolling PnL from an append-only
    equity curve (nearest-earlier anchor + `window_complete` flag).
  * `AccountingLedger.trading_evidence()` (`TradingEvidence`): read-only,
    Decimal, ledger-derived fill count / net realized PnL /
    arrival-reference slippage p95 / unreconciled activities for promotion
    evidence.
  * Risk-state `schema_version: 2` with `equity_anchor` and `breaker` blocks,
    atomic temp + `fsync` + `os.replace` writes, and a corrupt file that is
    never overwritten until an operator clears it.
  * `src/validation.py::assert_validation_gate()` (`ValidationGateResult`,
    `ValidationGateError`) plus the `train_dual.py --accept-ic-only` opt-in that
    stamps `evidence_grade="ic_only"`.
  * Registry schema now carries `estimator_type` (`regressor`|`classifier`) +
    `objective` + `evidence_grade` on every artifact, with role↔estimator
    pinning in `_ROLE_ESTIMATOR_CONTRACT`.
  * New regression tests: `test_startup_contract.py`, `test_tactical_contract.py`,
    `test_intraday_pit.py`, `test_horizon_edge_gate.py`, `test_macro_vintage.py`,
    `test_model_io_estimator.py`, `test_validation_gate.py`,
    `test_risk_fail_closed.py`, `test_rolling_pnl.py`, `test_staleness.py`,
    `test_promotion_evidence.py`, `test_trade_log.py`.
- **Durable circuit-breaker quarantine (`SPEC-W1-14`)**:
  `RiskStateMachine.record_breaker_trip()` / `breaker_status()` persist a
  `breaker` block (`tripped_at`, `trip_count`, `last_pnl` (nullable),
  `last_limit`, `quarantine_until`, `step_down_profile`,
  `last_trip_window_start`, `trip_reason`) with
  `fsync` + `os.replace` **before** the breaker's `sys.exit(1)`. Quarantine
  escalates 24h → 48h → 96h → 7d; a quarantined boot steps
  `growth_live`/`small_live` down to `soak` (with
  `FINANCEBOT_ALLOW_UNEARNED_PROMOTION` logged as ignored) and keeps
  `KILL_PROCESS`; expiry steps down to `FREEZE_NEW_ENTRIES` (never `NORMAL`);
  `>= 3` trips refuse to start **any** profile (including `soak`) until an
  operator writes `models/breaker_clear.json` (`{cleared_at, operator, reason}`,
  validated: ISO-8601 with a UTC offset, `>= tripped_at`, non-empty strings).
  Wall-clock rollback (NTP) is measured from `max(tripped_at, state-file mtime)`
  so a quarantine never shortens; a corrupt state file is copied to
  `<path>.corrupt.<ts>` before the trip is written; a per-process trip is
  idempotent while sequential trips increment the ladder. Config:
  `BREAKER_QUARANTINE_SECONDS` (24h), `BREAKER_QUARANTINE_MULTIPLIER` (2.0),
  `BREAKER_QUARANTINE_MAX_SECONDS` (7d), `BREAKER_TRIP_RESET_PATH`
  (`models/breaker_clear.json`). New suite: `tests/test_breaker_quarantine.py`
  (27 cases incl. the 5-iteration crash-loop, escalation/cap, expiry, operator
  clear, wall-clock rollback, torn-temp-file, corrupt-state and failed-
  `os.replace` adversarial paths).
- **Ops/alerting (`SPEC-W1-13`)**: `deploy/financebot.service` now carries
  `OnFailure=financebot-alert@%n.service`; `deploy/financebot-alert@.service`
  always writes a journal `[ALERT]` line (tag `financebot-alert`) and optionally
  POSTs to `FINANCEBOT_ALERT_WEBHOOK` with a 5 s bound that can never fail the
  unit or cause a retry storm; `deploy/financebot-watchdog.service` + `.timer`
  (every 5 min, own `MemoryMax`, loop `ops/watchdog.py`) flags a silent bot
  (`[telemetry]` > 30 min), stale broker truth (> 15 min), missing or stale
  market data (missing: warn when provably flat, critical with positions or
  unknown exposure; stale > 15 min, critical > 60 min with positions), an
  inactive or unknowable in-window service, unknown position exposure,
  future-dated timestamps (warn) and an unreadable journal (critical, never
  `ok`) with exit codes 0/1/2; and `deploy/journald-financebot.conf` makes the
  journal persistent (`Storage=persistent`, `SystemMaxUse=2G`,
  `SystemMaxFileSize=200M`, `MaxRetentionSec=30day`). `OPERATIONS.md` §3 documents
  host install, the alert/watchdog guarantees and the silence drill
  (`ops/watchdog.py --once --simulate-silence 31m` ⇒ `exit=2`;
  `--simulate-silence 2m` ⇒ `exit=0`); `README.md` / `README_SIMPLE.md` carry the
  operator-facing summary. Tests: `tests/test_watchdog.py`.
- **Watchdog tri-state signals (`SPEC-W1-13`, reviewer audit)**:
  `HealthSnapshot` carries `service_active: bool | None`,
  `positions_open: bool | None` and `service_state_known`, and `evaluate_health()`
  can no longer call an unknown signal healthy —
  `cannot_determine_service_state` (critical, exit 2),
  `missing_market_data` (critical when holding or exposure unknown, warn when
  provably flat, exit 1) and `unknown_position_exposure` (at least warn,
  escalated to critical by missing/stale market data or missing broker truth).
  `detect_positions_open()` returns `None` for an unreadable/corrupt state
  artifact instead of `False`, and a present-but-corrupt file beats a readable
  flat sibling. New tests:
  `test_unknown_service_state_is_critical`,
  `test_missing_market_data_warns_when_flat_and_critical_with_positions`,
  `test_unreadable_position_state_reports_unknown_exposure_and_escalates`
  (plus live-collection coverage for `systemctl` failure).
- `OPERATIONS.md`: live-run runbook and agent handoff — dev/live two-tree
  deploy procedure, env/state file map, service & timer inventory, current
  runtime posture (growth_live + promotion override), incident log (breaker
  trip + 9-day silent outage, journald rotation, accounting gap), prioritized
  decision queue with pre-registered kill criteria, and operator rules.
  `AGENTS.md` now points every agent at it before live operation.
- **The Gardener (continuous position sizing)**: every order and holding is
  sized by conviction (P up 0.58→0.60 … 0.70+→1.00), mood card (5→0.80 …
  10→1.00, missing→0.90), and inverse realized volatility (clamp 0.33–3.0
  around a 20% reference) — replacing flat per-order allocation. Held
  positions are re-evaluated every pass: TOP-UP undersized active targets,
  TRIM oversized ones (hedges included — investments, judged on own merits),
  crumb-sweep residual dust after deliberate exits. Quarter-rule band (±25%),
  1h hand-off cooldown, $50 min trade. Never throws away a whole position,
  never exceeds the cap, degenerate inputs fall back to flat. Full
  decomposition logged to `models/sizing_log.csv` (the sized-vs-flat stats
  engine). Env: `FINANCEBOT_SIZING_MODE` (conviction_vol|flat), resize knobs.
- Pair-rotate now writes a same-day DISCARD verdict (routes model re-entries
  through re-entry negotiation; blocks same-day Gardener top-ups).
- Stale-exit/strategist review now covers hedges too (investment philosophy).
- Test-state isolation: runtime state files are per-test tmp by default.
- Read-only account dashboard: opens the Phase 1 broker-activity SQLite ledger
  with `AccountingLedger.open_readonly`, shows account scope, ledger age, cash,
  cost basis, fees, and persisted reconciliation state, and reports missing/
  corrupt/unreconciled or unmarked data as unavailable. Legacy CSV/FIFO metrics
  moved to an explicitly labeled estimates section.
- Honest portfolio replay (`src/replay.py`): next-bar execution (a target decided
  on bar `t` fills at bar `t+1`'s open, so the last decision never trades),
  explicit `CostModel` commission/slippage, proportional `max_gross_exposure`
  clamping, stale-price fill skipping, and marked-to-market equity with a real
  portfolio-return Sharpe via `src.analytics.sharpe_from_returns`. Legacy
  `backtest.py::simulate` is untouched.
- Legacy `backtest.py` now prints a concrete research limitation and points to
  the offline cost-aware research replay CLI instead of implying production
  validity.
- **Wave 2 — macro rate-guard on duration/credit ETFs (`SPEC-W2-03`, `FBOT-03(c)`).**
  `src/rate_guard.py` converts vintage-safe FRED records (`DGS10`, `DGS2`,
  `DFII10`, `BAMLH0A0HYM2`) into one deterministic `RateGuardState` with
  inclusive thresholds: `CREDIT_STRESS` (HY OAS change `>= +50` bps or level
  `>= 600` bps) blocks `TLT/IEF/LQD/HYG`; `RISING_REAL_YIELD` (`>= +25` bps)
  blocks `TLT/IEF/LQD`; `BEAR_STEEPENER` (slope `>= +25` bps and real-yield
  change `>= +10` bps) blocks `TLT/IEF`; `BULL_FLATTENER` and `NEUTRAL` block
  nothing. The guard **fails closed**: a missing series, a stamp older than
  `RATE_GUARD_MAX_SERIES_AGE_HOURS=72`, fewer than 21 observations, or a stale
  decision timestamp marks the state stale and blocks every guarded symbol with
  `guard_reason="rate_guard:stale"`. `src/strategist.py` zeroes blocked
  allocation rows and the executor re-checks the guard on entry. Thresholds are
  published by `rate_guard_thresholds_dict()` and recorded in every ablation
  report. Tests: `tests/test_rate_guard.py`, `tests/test_strategist.py`.
- **Wave 2 — all-in net-edge hurdle and passive/marketable limit orders
  (`SPEC-W2-04`, `FBOT-03(d)`).** `src/edge.py` rebuilds the entry hurdle per
  decision from the live quote and a per-symbol cost model:
  `all_in_cost_bps = full_spread_bps + 2*(commission_bps + slippage_bps +
  venue_fee_bps) + safety_margin_bps`; the entry needs
  `net_edge_bps = expected_return_bps - all_in_cost_bps > 0` **and**
  `expected_return_bps >= MIN_TRADE_EDGE_BPS * horizon_days`, a usable quote and
  `spread_bps <= MAX_SPREAD_BPS`. Every component is returned in an
  `EdgeBreakdown` (`as_dict()` for telemetry). `all_in_round_trip_cost_bps` is
  the single implementation also used by `src/replay.py::CostModel`, so live
  and research cannot drift. Orders are always **limit** orders shaped from the
  quote: `passive_limit` when urgency `< URGENCY_MARKETABLE_THRESHOLD` (0.65) or
  the spread exceeds `MARKETABLE_MAX_SPREAD_BPS` (10 bps), posted
  `PASSIVE_OFFSET_BPS` inside the mid; otherwise `marketable_limit` priced at
  most 2 bps past the mid and capped at the opposite touch. Reductions/exits
  are never gated and always marketable. Missing/crossed/stale quotes fail
  closed with a named reason (`missing_quote`, `crossed_quote`, `stale_quote`,
  `below_min_edge`, `net_edge_not_positive`, `spread_above_max`). Size is capped
  at `MAX_PARTICIPATION_PCT` (2%) of bar volume. Tests: `tests/test_edge.py`,
  `tests/test_horizon_edge_gate.py`, `tests/test_tactical_executor.py`.
- **Wave 2 — `SGOV` settled-cash treasury sweep with carry separate from alpha
  (`SPEC-W2-05`, `FBOT-03(e)`).** `src/treasury_sweep.py` provides a pure
  planner (`plan_sweep()` → `SweepPlan`, submits nothing) plus one
  side-effecting adapter (`execute_sweep_after_entries`) shared by both live
  engines. Operating buffer = `max($100, 5% of equity)`;
  `investable_cash = settled_cash - buffer - open_order_notional -
  pending_fee_reserve`; buys `whole_shares(min(investable_cash, 80% of equity))`;
  sells only when cash is short. Settled cash only (T+1 on the XNYS calendar),
  XNYS market hours only (09:30-16:00, 13:00 early closes), whole shares, $100
  minimum notional both ways, and idempotent per pass. Every sweep order is a
  limit order priced with the `SPEC-W2-04` cost model. `src/accounting.py`
  splits the ledger into `carry_pnl` (SGOV dividends + realized sweep PnL,
  `source="sgov_sweep"`) and `trading_pnl`; `total_pnl == trading_pnl +
  carry_pnl`. Carry is excluded from trading expectancy, Sharpe, ablation
  deltas and promotion evidence; sweep fills count as `carry_fill_count` rather
  than trading fills. Tests: `tests/test_treasury_sweep.py`,
  `tests/test_accounting.py`.
- **Wave 2 — four-way paired ablation harness (`SPEC-W2-08`, `FBOT-07`).**
  `src/ablation.py` + `research_ablation.py` build one identical bar panel,
  derive a causal target schedule per variant, and run V0/V1/V2 through the same
  `replay_portfolio` with **one shared `CostModel` instance**. V3 is recorded as
  `unavailable` until the Wave 3-5 signal stack exists and is never imputed.
  Every variant must share the window and symbol set; a paired comparison
  resamples the same seeded non-overlapping 5-day date blocks (10,000 resamples);
  `trade_count >= MIN_TRADES_FOR_CLAIM` (100) is required before any
  significance claim. Reports land under `artifacts/ablation/<run>/` and
  `latest/` (gitignored). Ablation v1 (`2263305` + Wave 2 implementation,
  window `2024-01-01`..`2025-12-31`, 523 sessions, 15 symbols, deterministic
  synthetic fixture, run `20261027-114700`): V0 **+4.68 bps** over 416 trades
  (CI [-135.88, 149.77]), V1 **+120.32 bps** over 144 (CI [28.47, 138.84]), V2
  **+732.64 bps** over 669 trading round trips (CI [252.34, 1,208.21]); paired
  V1-V0 **+115.64 bps** (CI [20.60, 279.42], P(positive) 0.9869) and V2-V1
  **+612.32 bps** (CI [87.09, 1,190.12], P(positive) 0.9887), both significant;
  V3 unavailable. Retired-behavior attribution after costs:
  `active_pivot_inverse_etf` **-131.30 bps** (40 trades), `crypto_spot_churn`
  **-6.71 bps** (256), `ungated_duration` **-27.48 bps** (24). Each V2
  `SweepPlan` is applied to the SGOV target and executed by the replay (450
  SGOV fills, 416 FIFO closes); carry **$6,431.68** is FIFO+mark reconciled
  (`reconciliation_gap_usd ~ 0`, $547.39 sweep costs) and excluded from every
  alpha number (`$17,688.88 total = $11,257.20 trading + $6,431.68 carry`).
  Tests: `tests/test_ablation.py`.
- **Wave 2 — read-only deployment gate (`SPEC-W2-09`, `FBOT-07`).**
  `ops/deploy_gate.py --report <path>` is read-only and has no bypass flag. It
  blocks a deploy unless the report exists and is valid JSON, `evidence_valid`
  is true with non-zero costs, `window_consistent` and `symbols_consistent` are
  true, the recorded `git_commit` is HEAD or an ancestor of the deployed HEAD,
  the symbol set is non-empty (and matches `--expected-symbols` when supplied),
  V0/V1/V2 each have `trade_count >= 100`, and `V1_vs_V0` / `V2_vs_V1` are
  available, non-negative with a paired CI lower bound `>= 0`. Every present
  shared-cost-model marker (`cost_model_shared`,
  `cost_model_shared_across_variants`, `cost_model_shared_instance`; top-level
  or under `consistency`) must be literally true, so a contradictory report is
  blocked and an instance-only true is accepted. Targeting V3 additionally
  requires V3 to be available. Exit codes: `0` allowed, `1` blocked (each
  reason printed), `2` invalid invocation or `--force`. Break-glass decisions
  belong in `OPERATIONS.md`, not in CI. Tests: `tests/test_deploy_gate.py`.
- **Wave 2 — research deliverables `RD-02` and `RD-03` (`SPEC-W2-10`, `SPEC-W2-11`).**
  `artifacts/research/RD-02-venue-costs.md` (machine-readable
  `research/rd02_cost_table.json`, reproduced by
  `.venv/bin/python -m research.rd02_analysis --print-markdown`) compares venue
  all-in costs at $5/$100/$5,000: Alpaca crypto spot **69.15 bps** at $100 and
  **79.62 bps** at $5,000 vs Alpaca equities **24.32 bps** vs Hyperliquid perps
  **8.00 bps** (lower bound; live book unverified). Hyperliquid funding is
  converted once from the venue's **0.01 % per 8 h = 1 bp/8 h = 0.125 bps/hour =
  3.0 bps/day = 10.95 % simple APR**, so the 11.0 bps funding-arb round trip
  breaks even in **3.67 days** (the earlier 1.25 bps/hour / 30 bps/day /
  11.6 % APR / 0.37-day reading was a 10x error). Polymarket taker costs are
  **545.54 bps** (geopolitics) / **808.69 bps** (fee-bearing) at $100, with the
  full spread derived from captured bid/ask against the midpoint
  (`(ask - bid) / mid * 1e4`, the `src/edge.py` convention).
  `artifacts/research/RD-03-verdicts.md` (machine-readable
  `research/rd03_verdicts_fixture.json`, reproduced by
  `.venv/bin/python -m research.rd03_analysis`) reports the KEEP/DISCARD verdict
  quality and the Gardener sizing analysis: the verdict is a stale-position
  judge (81% DISCARD, 12% fabricated by `pair-rotate`, cache last-write-wins).
  Costs are subtracted from decision-aligned performance for both KEEP and
  DISCARD, and the KEEP-vs-DISCARD comparison is a shared-date paired bootstrap:
  the DISCARD point estimate is +46.3 bps at h=1 (95 % CI [-13.1, 118.1], which
  includes zero; the retired `-net` formula credited cost and overstated it at
  +65.9 bps), it flips to -23.9 bps on journal-recovered records and collapses to
  +5.6 bps excluding decaying inverse ETPs; `P(KEEP>DISCARD) = 0.30`. All labels
  are `not_significant` (max n=34), and Gardener sizing added +$199.91 net
  (pooled +$1.80/event; dominant `new_buy` mode t=0.47, CI [-$8.00,
  +$12.87]) while its inverse-vol multiplier parked TLT/LQD/HYG at
  $4,742-$5,000 per position and produced -$279.40 to -$436.94 of bond drawdown.

### Changed
- **`AGENTS.md` acceptance-evidence contradictions resolved (docs-only).**
  Wave-level `### PASS evidence` commands (WAVE-3..WAVE-6) are now explicitly
  **wave-gate** commands and never the per-item default; per-item dispatch
  takes its exact targeted evidence command from the completed
  `specs/ACCEPTANCE-TEMPLATE.md` contract / `specs/ACCEPTANCE-COVERAGE.md`
  row (or the item's own `### PASS evidence` block), and a missing or
  ambiguous command is `FAIL — blocked: missing evidence contract` —
  commands/thresholds are never fabricated. The "Tests first" rule now matches
  the targeted-pytest rule (targeted tests per item; full `pytest -q` at the
  end-of-wave gate or on shared-core changes). The
  no-`workflow_agent`-inside-`codemode` guard is unchanged.
- **Wave 2 workflow protocol — five measured efficiency fixes (`AGENTS.md`,
  "Per-Task Reviewer Gate").** Process/documentation text only (no code, no
  in-tree config), encoding the Wave 2 run audit:
  * *Task sizing* (new rule 6): one `implementer` task per spec item, target
    `<= 80 of 150` steps, no multi-item fix batch; a `STOPPED at the step limit`
    run is not a completed task and the re-dispatch must be smaller. Basis: the
    four capped runs took 142 min (32% of subagent wall time) and $2.04 (21% of
    wave-2 spend) plus three follow-up calls (~42 min, $0.22), and all four were
    3-item batches.
  * *Escalation at task closure* (rule 4): `git diff --name-only
    <commit-at-task-start>..HEAD` is matched against the rule-4 triggers before
    an item is accepted; deferring to the wave gate is a protocol violation.
    Basis: 9 of 12 items escaped the cheap gate, and `src/execution.py` /
    `src/guardrails.py` were touched with no frontier escalation.
  * *Adversarial `reviewer-task` brief* (rule 2): per invariant the reviewer must
    name the enforcing line and a call path where it can be bypassed, and hunt
    silent fallbacks (values fabricated from `last_price`/`spread`/a default);
    at most two items per call. Basis: `SPEC-W2-04` was `PASS`ed while
    `src/tactical_executor.py:357-397` fabricated a quote.
  * *Commit-anchored inheritance* (rule 5): an inherited `PASS` cites a commit
    SHA, never `working-tree-on-<sha>`, so `git diff <sha>..HEAD -- <files>`
    proves "unchanged since PASS". Basis: wave 2 recorded a working-tree anchor.
  * *Wave metrics* (rule 8): the wave report records total role spend, wall
    time, call count, runs that hit a step limit, and items that passed
    `reviewer-task` but were `FAIL`ed by the frontier gate.
  The same change also raised the `reviewer-task` per-call step budget from 20
  to 30 steps (per-call cap `$0.40` and thinking level `high` unchanged),
  because a two-item audit exhausted the 20-step budget during Wave 2.
  Follow-up: the role lineup is updated to match `workflow-roles.json` —
  `implementer` = `mimo-v2.6-pro`, `reviewer-task` = `gpt-6.1-terra` (with a
  `mimo-v2.6-pro` fallback) — and three closure rules were added: targeted
  pytest only inside per-item tasks (full `pytest -q` before the End-of-Wave
  gate), commit-per-item right after `PASS`, and a hard 3-round fix<->audit
  stopping rule per spec item.
- **Ops units installed on the live host (2026-10-26)** — no longer repo-only.
  `/etc/systemd/journald.conf.d/50-financebot.conf` is the effective journald
  config (`Storage=persistent`, `SystemMaxUse=2G`, 30-day retention; the host now
  reports `1.7G` and retains three boots), `financebot-watchdog.timer` is
  `enabled` and `financebot-watchdog.service` ticks `healthy=true exit=0`
  (`ExecMainStatus=0`) against the running legacy loop, `ops/watchdog.py` is
  deployed at `/opt/financebot/ops/` (`financebot:financebot`), and
  `OnFailure=financebot-alert@financebot.service.service` is active on
  `financebot.service`. The hook was installed as the drop-in
  `financebot.service.d/10-onfailure.conf` so **no restart was needed** —
  `NRestarts=0` and `ActiveEnterTimestamp` unchanged (`2026-10-24 23:57:02`).
  The watchdog's legacy-host fallback (see Fixed below) is what makes the tick
  green instead of a permanent `missing_market_data` warn. Verbatim transcript:
  `OPERATIONS.md` §3.
- **Macro availability is truthful to the fetch**: every FRED/BLS record is
  stamped `available_at = max(observation_date + publication_lag,
  retrieved_at)` (previously `observation_date + lag`). A fetch that happens
  later than the official lag cannot pretend the value was knowable earlier,
  and `fredgraph.csv` current-vintage values can no longer leak a revision
  backward. `retrieved_at` is an explicit, injectable per-fetch stamp (naive ⇒
  UTC; `retrieved_at` before `event_time` ⇒ WARN and still
  `>= event_time + lag`; `lag_days=0` ⇒ `max(event_time, retrieved_at)`).
- SEC filings prefer `acceptanceDateTime` where present (`event_time =
  available_at = acceptance_time`, `revision_id = accession_number`), falling
  back to `filingDate + lag` only when it is absent or malformed.
- `TargetAllocation` requires `horizon_days` and `as_of` (no silent
  `horizon_days=1`). The tactical entry gate is horizon-compatible:
  `required_edge_bps = max(MIN_TRADE_EDGE_BPS * horizon_days,
  ESTIMATED_ROUND_TRIP_COST_BPS)`. A missing/invalid horizon, missing or stale
  `as_of`, or a non-finite edge fails closed; reductions/exits are never gated.
- Orders price off the freshest **completed** intraday bar (source reported in
  telemetry). A daily close is only a fallback within
  `MAX_DATA_STALENESS_SECONDS`; otherwise the order is refused with the
  `stale_price` reason instead of trading yesterday's close.
- `growth_live` promotion evidence is now computed from
  `models/account_ledger.db` via `AccountingLedger.open_readonly` +
  `trading_evidence()` (fills, Decimal net PnL, arrival-reference slippage p95,
  unreconciled activities) instead of CSV rows. CSVs remain only an advisory
  row-count cross-check, and an active breaker quarantine or a
  corrupt/`KILL_PROCESS` risk state is never overridable.
- `ALLOW_MODEL_FALLBACK` (`FINANCEBOT_ALLOW_MODEL_FALLBACK`) defaults to
  `false`: with a registry present, a load/predict failure raises
  `ModelArtifactError` (or yields an all-NaN series) instead of silently trading
  a momentum substitute.
- Docs batch for the above landed with the behaviour (`SPEC-W1-12`): `README.md`
  (macro `available_at`, vintage IDs, order-ACK vs fill vs ledger truth,
  registry `estimator_type`/`objective`/`evidence_grade`,
  `ALLOW_MODEL_FALLBACK`, startup contract + deterministic `regime`, intraday
  bars and horizon hurdle, risk-state schema/v2 + rolling PnL, ledger-based
  promotion gate), `README_SIMPLE.md` (plain-language Wave 1 consequences) and
  `OPERATIONS.md` §4 (truth chain, `equity_curve.jsonl`, `account_ledger.db`,
  corrupt-`risk_state.json` operator procedure).
- Default `SIZING_MODE=conviction_vol`; `flat` restores prior behavior.
- systemd unit:: a same-day strategist DISCARD no longer means the
  short-horizon model is deaf for 24h. A direct BUY against a morning
  DISCARD triggers ONE real-time strategist re-examination (fresh research
  file + the morning verdict + model confidence) ruling ALLOW or UPHELD
  (cached for the day; failure defaults to uphold). The verdict's
  `confidence` field is now captured instead of discarded.
- Stale-conviction exit with on-call long-horizon strategist: held targets
  aged >= `FINANCEBOT_STALE_EXIT_DAYS` (7) with dead conviction
  (`FINANCEBOT_STALE_EXIT_LOW/HIGH` band, default 0.45-0.55) trigger a deep
  research consult -- 30-day news trajectory (Google News `when:Nd`), FRED
  macro regime, long-horizon stats -- and the verdict (KEEP/DISCARD, cached
  once per symbol per day, KEEP re-consulted daily) gates the exit. Any LLM
  failure defaults to KEEP. Targets only; hedges keep pair lifecycle.
- `SLOTS_FOLLOW_UNIVERSE` (default false): effective max_open_positions =
  startup universe size; soak profile ceiling raised to 50.
- Weekly universe curator (`curate_universe.py`, `financebot-curate.timer`
  Sundays 22:00 UTC): the political-economical research engine. Builds a dated
  news corpus (Google News RSS per candidate + Fed/Treasury/BLS policy feeds,
  new `src/news.py`), a FRED macro brief, and a quant screen (liquidity,
  momentum, vol, drawdown, corr-to-SPY) over all 47 candidates; one
  epistemics-framed Gemini call proposes the pool; deterministic post-
  validation enforces pool membership, liquidity floor, sector-cap breadth,
  and forced BTC/ETH. Writes `active_universe.json` + audit rationale
  artifact; fail-closed to last week's pool. `--dry-run` supported.
- `soak` risk profile: research sizing ($5/order, $10/day) with 12 concurrent
  slots -- data-gathering throughput without added blast radius.
- `FINANCEBOT_LOOP_INTERVAL_SECONDS` env knob (validated >= 5).

- Hedge pair lifecycle: pivot origins persisted to `models/hedge_pairs.json`
  (`pairs` + persistent `origins` + transition stamps). Two cleanup rules now
  close the hedge-holding loop:
  * **Unwind** -- holding a paired hedge while its target regains a clean
    direct-buy exits the hedge and clears the pair.
  * **Rotation** -- holding a pivot-expressed target when today's sentiment is
    explicitly bad releases the direct leg; re-entry as the hedge happens via
    the normal pivot path. Sentiment-driven transitions are damped to once per
    calendar day (`PAIR_TRANSITION_DAMPENER_DAYS`).
- Daily sentiment generator robustness: layered parsing (strict -> trailing
  comma/control-char sanitizer -> one self-correction re-prompt -> regex
  salvage of valid fragments), diagnostic raw-output logging in journald on
  failure, `SENTIMENT_LLM_MAX_ATTEMPTS`. A partial salvage still refreshes the
  report; full failure keeps yesterday's file.
- Decision-threshold env knobs: `FINANCEBOT_BUY_THRESHOLD` /
  `FINANCEBOT_SELL_THRESHOLD` (strategy knobs, import-time validated 0 < sell
  < buy < 1; defaults unchanged at 0.58 / 0.42).

- `growth_live` risk profile (sized for $10k-30k equity) gated by
  `verify_promotion_evidence()`: >=50 fills, positive net FIFO PnL, p95
  slippage <= 25bps, non-KILL risk state. Override via
  `FINANCEBOT_ALLOW_UNEARNED_PROMOTION` logs loudly every startup.
- Daily sentiment generator (`generate_sentiment.py`) calling an
  OpenAI-compatible LLM (default: `google/gemini-3.7-flash` via OpenRouter)
  once per morning; atomic, fail-closed writes of `daily_sentiment.json`.
  Scheduled weekdays 10:30 UTC via `financebot-sentiment.timer`.
- Cost-aware dual-engine entry gate: exposure increases require the modeled edge
  to clear `max(MIN_TRADE_EDGE_BPS * horizon_days,
  ESTIMATED_ROUND_TRIP_COST_BPS)` — horizon-compatible, see `Changed`.
- T+1 settled-funds gate on buys and cash-account turnover dampener for the
  dual executor (increases scaled/cooldown-limited; reductions never).
- Political-economical PIT ingestion: FRED/BLS/SEC EDGAR connectors,
  persisted feature store (`build_feature_store.py`), macro-aware regime
  classifier, deterministic long-only max-Sharpe core construction, and the
  dual-engine training path (`train_dual.py`).
- `deploy/financebot.service` + `deploy/financebot-sentiment.{service,timer}`.

- Default LLM switched to `z-ai/glm-5.3-flash` (OpenRouter): current-gen flash
  tier, ~14x cheaper than Gemini 3.7 Flash, with reasoning disabled in-request
  and `max_tokens` raised to 8000 -- fixes the Monday truncation class where
  Gemini's internal reasoning tokens consumed the completion budget and
  amputated the 32-symbol JSON (salvage degraded coverage to 1/32).
- Hedge selection is fractionability-aware: candidates that cannot be
  expressed at the active profile (non-fractionable, 1 share > cap -- e.g.
  SETH at $5 clips) are excluded BEFORE correlation ranking, so the runner-up
  is chosen instead of a guaranteed broker rejection. Tier-aware by
  construction: excluded names return automatically at larger caps.
- Curator liquidity metric now uses daily-resampled dollar volume (hourly
  averaging undercounted ~7x and over-dropped liquid sector ETFs).
- Missing/invalid daily sentiment scores are now NEUTRAL-PASS by default
  (`FINANCEBOT_SENTIMENT_MISSING_IS_PASS=true`): targets trade normally when
  the report omits them. Explicit low scores still pivot. Legacy behavior
  available by setting the flag false.
- Non-fractionable assets are bought in whole shares only within the position
  cap (`broker.is_fractionable()` pre-check); skipped when one share exceeds
  the cap.
- Active Pivots into equity-ETF hedges are deferred while the equity market
  is closed instead of queueing stale-price fills.
- **Review contract is now per-task plus incremental per-wave** (`AGENTS.md` →
  `### Per-Task Reviewer Gate (reviewer-task)`). Task closure is gated by the
  cheap, narrow `reviewer-task` role (`openrouter/xiaomi/mimo-v2.6-pro`, 20
  steps) on an explicit ID list with one evidence command per spec ID, `PASS`
  or `FAIL` per ID with `file:line` evidence and reviewer-executed command
  output, and re-checks limited to the failed IDs on `FAIL`. Escalation to the
  frontier `reviewer` is mandatory for the breaker/quarantine and
  risk-profile paths (`src/guardrails.py`, `src/execution.py`,
  `src/model_io.py`, `ops/watchdog.py`), for any item whose spec states an
  invariant / fail-closed condition / `raise`-`assert` contract / "must
  never" guarantee, and for an ID that fails twice. The end-of-wave
  `### End-of-Wave Reviewer Audit Gate` is now **incremental**: it re-verifies
  only items whose files changed since their recorded `PASS`
  (`git diff <last-pass-commit>..HEAD`), plus `Vision.md` alignment and
  cross-item regressions, and reports `PASS (inherited @ <commit>)` /
  `PASS (verified @ <commit>)` / `FAIL` per ID. Both reviewer roles now have
  `bash` and must execute the evidence commands themselves; architect-pasted
  output can no longer stand in for a review. Harness rules recorded as
  hard rules: never wrap `workflow_agent` in `codemode`, a `STOPPED at the step
  limit` run is not a completed task, and orphaned edits from a
  cancelled/timed-out call stay unreviewed until a task closes them.
- **Wave 2 — the research cost model is now the one shared truth (`SPEC-W2-07`).**
  `src/replay.py::CostModel` carries the full stack (`spread_bps` charged once,
  `commission_bps` plus per-symbol overrides, `slippage_bps`, `venue_fee_bps`,
  `borrow_bps_per_day` only when a holding period is declared,
  `ai_cost_per_decision_usd` charged once per **decision** and allocated across
  its fills) and exposes `total_cost_bps(...)`. Every report records
  `cost_inputs`; an all-zero model requires the explicit
  `CostModel.zero_costs(allow_zero_costs=True)` construction and stamps the
  report `evidence_valid=False`; `research_replay.py` refuses a zero-cost run
  without `--allow-zero-costs`. Live (`src/edge.py`) and research import the
  same `all_in_round_trip_cost_bps` implementation.
- **Wave 2 — `backtest.py` is demoted to a smoke surface.** Its dual-horizon
  run now delegates to `replay_portfolio()`; the same-bar fill path and
  `_ZeroSlippageModel` are retired. A same-bar result is printed with an
  explicit invalidity notice instead of implying research validity.

### Removed
- **Wave 2 — the Active Pivot default inverse-ETF auto-buy (`SPEC-W2-01`, `FBOT-03(a)`).**
  A BUY signal meeting weak daily sentiment (`< SENTIMENT_MIN_SCORE`, 5.0) now
  places **no order at all**: no target, no hedge, no PnL row. The decline is
  machine-readable (`declined_weak_sentiment`), and the old pivot helper is
  reachable only as `_apply_macro_hedge_overlay()` behind
  `MACRO_HEDGE_OVERLAY_ENABLED=true` **and** a confirmed `RISK_OFF_CONFIRMED`
  macro state **and** a correlation `<= HEDGE_MAX_CORR` **and** a passing
  all-in net-edge hurdle. `process_symbol` no longer references the pivot
  helper. The retired behavior measures **-131.30 bps** net expectancy per
  trade over 40 trades in the causal replay. Tests:
  `tests/test_pivot_guards.py`, `tests/test_execution_hybrid.py`.
- **Wave 2 — 1-hour Alpaca spot crypto market-order churn (`SPEC-W2-02`, `FBOT-03(b)`).**
  `CRYPTO_SPOT_EXECUTION_ENABLED` defaults to **false**
  (`FINANCEBOT_CRYPTO_SPOT_ENABLED`, strictly parsed; an unknown value raises at
  startup). The legacy loop skips a symbol containing `/` (or in
  `CRYPTO_SYMBOLS`, case/alias-normalized) with `crypto_spot_disabled`, prints
  one startup banner, and leaves **sells** allowed so an existing position is
  never trapped. Re-enabling prints a loud research/forensics-only warning.
  Crypto *data* ingestion is unchanged. The retired churn measures **-6.71 bps**
  net expectancy over 256 trades. Tests: `tests/test_crypto_guard.py`.
- **Wave 2 — same-bar close fills in `backtest.py` (`SPEC-W2-06`, `SPEC-W2-07`, `FBOT-07`).**
  The `_ZeroSlippageModel` helper and the same-bar dual-horizon replay path are
  retired from every research path: a decision stamped at `t` may only execute
  at the first bar strictly after `t`, at that bar's open. `backtest.py` remains
  only as a legacy smoke/regression surface and delegates its dual-horizon run
  to `replay_portfolio()`; its same-bar numbers are labelled invalid evidence.
  Tests: `tests/test_backtest.py`, `tests/test_replay.py`.

### Fixed
- **Wave 2 post-acceptance corrections (`SPEC-W2-04`, `SPEC-W2-05` —
  calibration leads `F1`..`F6`).** Six confirmed post-acceptance defects; each
  became a bounded fix task with its own reviewer-task closure.
  * `F1` (`src/execution.py`) — every exposure-INCREASING buy path now clears
    the live hurdle itself. `_execute_buy`, `_hardened_buy`, `_resize_buy` and
    `_apply_macro_hedge_overlay` evaluate `evaluate_net_edge` (a caller-supplied
    `EdgeBreakdown` is advisory only) and log a reconstructible `[edge]`
    `EdgeBreakdown` on EVERY decision -- early refusals, overlay refusals,
    submission rejections/ambiguity and reductions included -- and submit LIMIT
    entries via `submit_order_intent`; `submit_market_order` is never used for
    an entry (it remains on exits/reductions).
  * `F2` (`src/replay.py`, `src/edge.py`) — replay and live price the same
    cost. `CostModel` no longer deletes `atr_bps`: it carries `k_atr` and
    delegates `slippage_per_side_bps`, `causal_atr_bps`, `causal_atr_series`
    and the crypto commission lookup (`CRYPTO_COMMISSION_BPS`, under any symbol
    spelling) to `src/edge.py`, so the replayed fill price and attributed
    slippage pay the same `max(floor, k_atr * atr_bps)` the live hurdle charges
    (I6) and a default crypto pair pays the 43 bps round trip in both.
  * `F3` (`src/edge.py`, `src/tactical_executor.py`, `src/execution.py`,
    `src/broker.py`) — an omitted or unprovable quote age fails closed.
    `evaluate_net_edge` defaults `quote_age_seconds=None` and `_entry_gates_pass`
    defaults `price_age_seconds=None` (both validated finite), so a caller that
    forgets the age gets `stale_quote` instead of a free fresh book;
    `quote_for_edge` requires an explicit `bid`/`ask` and never synthesizes a
    book from `spread_bps`/`last_price`; `Broker.get_quote` and every
    edge/sweep resolver validate ALL timestamp and stated-age aliases
    (contradictory or unprovable aliases are refused) and age a quote from
    `min(event_time, available_at)`.
  * `F4` (`src/treasury_sweep.py`) — the sweep cannot infer a fresh market or a
    0-second age. `execute_sweep_after_entries` never substitutes `0.0` when
    `sgov_quote_age_seconds is None`, validates every timestamp and stated-age
    alias against both the pass clock and the wall clock, and re-checks
    `is_equity_market_open` across normal and early-close sessions, so a stale
    `market_open=True` cannot carry a pass over a 13:00 ET close.
  * `F5` (`src/broker.py`, `src/treasury_sweep.py`, `src/portfolio_manager.py`)
    — settled cash is proven, never assumed. `Broker.get_withdrawable_cash`
    excludes `non_marginable_buying_power` and subtracts unsettled proceeds;
    `PortfolioManager._withdrawable_cash` never falls back to raw `get_cash`
    when `get_withdrawable_cash()` returns `None`; `execute_sweep_after_entries`
    enforces settled-cash proof, excludes the accounting ledger's unsettled
    proceeds, reserves share-based pending buy/sell and ambiguous submissions,
    and reserves a conservative `pending_sgov_buy_notional` cap.
  * `F6` (`src/guardrails.py`) — carry can never be read as alpha. The
    promotion gate requires a PRESENT, FINITE `carry_pnl`, `trading_pnl` and
    `total_pnl` and verifies `trading_pnl == realized_pnl` plus
    `trading_pnl + carry_pnl == total_pnl`, so a folded or inconsistent split
    fails promotion (SPEC-W2-05 I3).
  * Also carried from the same wave: `EdgeBreakdown` records the thresholds its
    verdict was judged against (`min_edge_bps_per_day`, `max_spread_bps`,
    `max_quote_age_seconds`, `passive_offset_bps`,
    `urgency_marketable_threshold`) in `as_dict()`/`to_dict()`, so a telemetry
    row is recomputable and a config change shows in the next decision;
    `cap_quantity_by_participation` raises `ValueError` for a NEGATIVE volume;
    `causal_atr_bps` returns `None` on a corrupt latest bar (never an older
    bar's ATR); a known ZERO bar volume caps quantity at `0.0`
    (`participation_cap_zero`); the 1-second future-timestamp tolerance is gone
    (`quoted_at > now` is `stale_quote`); `plan_sweep` shapes both sweep sides
    with the shared `shape_limit_prices_and_costs` and claims no alpha (no
    fabricated `SWEEP_EXPECTED_RETURN`/`SWEEP_HORIZON_DAYS`);
    `submit_order_intent` no longer defaults a missing `order_style` to `market`
    and refuses a `market` intent unless `reduce_only=True`;
    `model_io._meta_horizon_days` rejects fractional values (`1.9` is not `1`)
    instead of truncating them.
  * Regressions: `tests/test_edge.py` (incl.
    `test_omitted_quote_age_fails_closed`,
    `test_entry_gates_default_price_age_fails_closed`,
    `test_live_and_replay_cost_formulas_agree`,
    `test_replay_fill_price_and_slippage_reflect_atr_bps`),
    `tests/test_replay.py` (incl.
    `test_atr_slippage_is_imported_from_the_live_hurdle`,
    `test_replay_prices_a_volatile_fill_with_the_causal_atr`),
    `tests/test_execution_hybrid.py`,
    `tests/test_treasury_sweep.py`, `tests/test_broker.py`,
    `tests/test_guardrails.py`, `tests/test_cash_account_guards.py`.
- **Wave 2 reviewer gap `SPEC-W2-08` — V2 counted `plan_sweep` calls but never
  applied or executed them, and carry was a coarse idle-cash estimate.**
  `build_production_targets` now tracks a simulated SGOV sleeve and applies
  every `SweepPlan` (buy adds whole shares, sell removes them, hold carries the
  existing weight) to V2's SGOV target. The replay therefore produces genuine
  SGOV fills (450 fills, 236 buys / 214 sells, 416 FIFO closes), and
  `_carry_for_variant` derives carry from those fills (FIFO, commissions/venue
  fees included) plus the final SGOV mark instead of guessing one entry/exit.
  The sub-book identity `cash_in - cash_out + final mark == FIFO + mark` is
  asserted (`reconciliation_gap_usd ~ 0`), `compute_carry_vs_trading_pnl` splits
  total PnL into trading and carry, and SGOV fills are removed from FIFO trading
  round trips, expectancy/hit-rate/profit-factor, trading fills and trading
  turnover. `net_sharpe`/`cagr` are computed on the marked equity curve with the
  replayed SGOV carry PnL path subtracted (ex-carry), with
  `net_sharpe_total_including_carry` / `cagr_total_including_carry` reported
  alongside; carry is therefore excluded from both alpha and risk-adjusted
  trading return. Regression:
  `tests/test_ablation.py::test_v2_executes_sgov_sweep_in_targets_and_blotter_and_reconciles_carry`
  (target SGOV weights vary, blotter has SGOV buys+sells, carry reconciles and
  is excluded from `net_expectancy_bps`/`per_symbol`/turnover).
- **Wave 2 reviewer gap `SPEC-W2-09` — the deploy gate ignored
  `cost_model_shared_instance` and could pass a contradictory report.**
  `ops/deploy_gate.py` now inspects all three aliases (`cost_model_shared`,
  `cost_model_shared_across_variants`, `cost_model_shared_instance`) at the top
  level and inside `consistency`. At least one must be present and every present
  marker must be literally `True`; `cost_model_shared=True` plus
  `cost_model_shared_instance=False` is rejected, and an instance-only `True`
  is accepted. Regression:
  `test_cost_model_shared_instance_false_blocks_even_when_alias_true`,
  `test_cost_model_shared_instance_only_true_is_accepted`.
- **Wave 2 reviewer gap `SPEC-W2-10` — Polymarket spreads divided by the ask
  instead of the midpoint.** The captured quotes now use the shared
  `src/edge.py:404-405` convention `(ask - bid) / ((ask + bid) / 2) * 1e4`:
  geopolitics bid 0.18 / ask 0.19 -> **540.540541 bps** (was 526.316) and
  fee-bearing bid 0.379 / ask 0.391 -> **311.688312 bps** (was 306.905).
  `research/rd02_analysis.py::midpoint_spread_bps` is the single derivation,
  `quote_spread_mismatches` is part of `recompute_mismatches` (so the CLI and
  tests reject any row whose stored spread disagrees with its raw quote), and all
  dependent per-size costs, USD costs, break-evens and report prose were
  regenerated (geopolitics **545.54 bps** at $5/$100; fee-bearing **808.69
  bps**). Regression:
  `tests/test_research_rd02.py::test_raw_captured_quote_to_spread_bps_matches_midpoint_formula`.
- **Wave 2 reviewer gap `SPEC-W2-10` — Hyperliquid funding was converted 10x too
  large.** The venue quotes `0.01 % per 8 h`, i.e. `1 bp/8 h = 0.125 bps/hour =
  3.0 bps/day = 10.95 % simple APR`; the table/report had recorded
  `1.25 bps/hour`, `30 bps/day`, `11.6 % APR` (which annualises to 109.5 %) and a
  `0.37`-day break-even. `research/rd02_analysis.py::funding_conversion` is now
  the single derivation, `recompute_mismatches` rejects any stored funding field
  that disagrees with it, the FK/spot-hedge `11.0 bps` round trip breaks even in
  `11.0 / 3.0 = 3.67 days`, and
  `tests/test_research_rd02.py::test_funding_hourly_daily_apr_and_breakeven_consistency`
  proves the hourly → daily → APR → break-even chain.
- **Wave 2 reviewer gap `SPEC-W2-11` — DISCARD verdicts were credited with
  trading costs, and KEEP vs DISCARD used an independent bootstrap.**
  `VerdictOutcome.aligned_net` is now `aligned_excess - cost_bps/1e4` for both
  decisions, so a DISCARD with `-1 %` raw excess and `8 bps` cost scores
  `+100 - 8 = +92 bps` (never `+108 bps`).
  `paired_bootstrap_keep_vs_discard` resamples shared non-overlapping 5-date
  blocks with replacement and carries both verdict sides together; the RD-03
  artifact was regenerated (DISCARD h=1: `+46.3 bps`, CI `[-13.1, 118.1]`,
  paired `P(KEEP>DISCARD) = 0.30`, spread `-31.0 bps`). Tests:
  `test_discard_aligned_net_subtracts_cost`,
  `test_paired_bootstrap_resamples_shared_dates`.
- **Wave 2 reviewer gap `SPEC-W2-12` — docs/vault evidence was stale.** README,
  CHANGELOG, OPERATIONS, the vault Findings and the Vision mirror now quote the
  `20261027-114700` production-parity ablation
  (V0 `+4.68` / V1 `+120.32` / V2 `+732.64` bps; paired `+115.64` / `+612.32`
  bps; retired attribution `-131.30` / `-6.71` / `-27.48` bps), the corrected
  RD-02 funding/midpoint-spread math and the corrected RD-03 numbers. `Overview.md` marks replay
  fidelity and legacy bleed `CLOSED (Wave 2)` with module anchors, and
  `Handoff.md` now names Wave 3 as the next task. `cmp -s` verifies the Vision
  mirror is byte-identical. The last README references that still labelled the
  **current** hedge-selection path "Active Pivot" (the `src/sentiment.py` module
  row, the `INVERSE_SAFE_LIST` note, the closed-market deferral bullet and the
  test-coverage bullet) now name the Macro Hedge Overlay, per `SPEC-W2-12`
  step 1 ("remove Active Pivot prose"); only the V0 baseline row, the
  retirement section and the explicit "retired" note keep the old name.
- **`SPEC-W1-10` final re-audit finding — a recovered `equity_anchor` now
  survives the tick AFTER the recovery (was: one-tick recovery, then silent
  window loss).** `TacticalExecutor.rolling_pnl_status()` consulted
  `risk_machine.equity_anchor` only when the equity-curve sample pool was
  entirely empty. After `equity_curve.jsonl` was deleted and rebuilt from the
  risk state on one pass, that pass wrote a curve containing just the current
  sample; the next pass (5m later) therefore found one "strictly earlier"
  sample, reported `window_complete=False`, anchored on it and **overwrote the
  recovered 24h anchor in `risk_state.json`** — losing the true 24h window while
  reporting a 5-minute delta as rolling PnL. The persisted anchor is now parsed
  up-front, merged into the candidate sample pool (when `ts <= now` and not
  already present; the curve still wins on an exact-timestamp collision) and
  re-seeded into `models/equity_curve.jsonl`, so it stays at/before the cutoff —
  `window_complete=True` with the real 24h PnL — until a newer curve sample
  crosses the cutoff. Extended regression in `tests/test_rolling_pnl.py`:
  recovery at `NOW` (`50.0`), next tick at `NOW + 5m` (`60.0`) and a second
  restart at `NOW + 10m` (`70.0`), all `window_complete=True`, anchor always
  `NOW - 24h` / `1000.0`, and exactly one re-seeded copy per timestamp
  (`123 passed` for the targeted suites, `962 passed` overall).
- **Wave 1 reviewer re-audit — final 3 residual findings (`F1`, `F2`, `F3`).**
  All 14 Wave 1 spec items (`SPEC-W1-01`..`SPEC-W1-14`) now have their
  reviewer-grade evidence (`962 passed`).
  * `F1` / `SPEC-W1-08` — the REAL daily fallback is no longer mislabelled an
    intraday print: `PointInTimeFeatureStore.build_intraday_snapshot()` records
    `last_price_is_daily` (1.0 when the intraday series was empty) and
    `lineage['price_sources'][symbol]` (`daily_close` | `intraday_close`), and
    `TacticalExecutor._resolve_order_price()` reports
    `price_source=daily_close` for such a price **while still enforcing** the
    `MAX_DATA_STALENESS_SECONDS` freshness gate (stale daily close ⇒
    `stale_price`). The lineage marker is honoured too, so a producer that only
    sets provenance cannot be mislabelled. Tests: real-store end-to-end in
    `test_intraday_pit.py` and `test_horizon_edge_gate.py`.
  * `F2` / `SPEC-W1-10` — the required `risk_machine.equity_anchor` fallback now
    has a producer: `TacticalExecutor.rolling_pnl_status()` mirrors the anchor
    it used into `risk_machine.equity_anchor` (`{ts, equity,
    window_complete}`), and the very first sample is seeded at `now` with
    `window_complete=false`; `RiskStateMachine.evaluate()` persists it to
    `models/risk_state.json`. `_parse_risk_machine_anchor()` accepts the legacy
    `{anchor_ts, anchor_equity}` shape and derives `window_complete` from
    `ts <= cutoff`. Regression: delete `equity_curve.jsonl` and a fresh
    executor still recovers the exact anchor + `rolling_24h_pnl`
    (`test_rolling_pnl.py`).
  * `F3` / `SPEC-W1-14` — an unknown `rolling_24h_pnl` is no longer flattened to
    `0.0` in the breaker forensics: `_record_breaker_trip_before_exit()` passes
    `pnl=None` and the risk decision's `reason`, and `record_breaker_trip()`
    persists `"last_pnl": null` + `"trip_reason": "<why>"` to both durable
    copies (`_validate_breaker_block` accepts `null` for `last_pnl`). Tests:
    `test_tactical_executor.py`, `test_breaker_quarantine.py`.
- **`deploy/financebot-alert@.service` journals the real `[ALERT] …` payload.**
  `ExecStart` used `printf "%s\n"`, and a single `%` opens a **systemd
  specifier** — `%s` is the user's shell — so the expanded argv became
  `printf "/bin/bash\n" …` (proven with
  `systemctl show -p ExecStart financebot-alert@drill.service`): the drill
  exited `0` with `Result=success` and the correct `systemd-cat` tag, but the
  page carried no diagnosable text. The format string is now `printf "%%s\n"`,
  the unit is reinstalled on the reference VPS (`/etc/systemd/system/`), and
  `systemctl daemon-reload && systemctl start financebot-alert@drill.service`
  ends with
  `[ALERT] unit=drill severity=critical source=financebot-alert signal=unit-failed-or-tripped inspect=journalctl -u drill -n 200`
  in `journalctl -t financebot-alert -n 5`. New regression guard:
  `tests/test_watchdog.py::test_unit_files_contain_required_directives` rejects
  an unescaped `%s` in any active directive of the unit (the shell-level test
  could not catch it — it feeds the snippet straight to `/bin/sh` and bypasses
  specifier expansion). Verbatim outputs: `OPERATIONS.md` §3 item 4.
- **`tests/test_run_loop.py` fixtures now seed a completed 24h anchor** — the
  suite is **950 passed, 0 failed, 0 errors, 0 skipped** (was `948 passed,
  2 failed`). `test_run_loop_pivots_to_hedge_on_weak_sentiment` and
  `test_run_loop_direct_buy_on_strong_sentiment` assert one order per pass but
  `_wire_loop` pointed `config.STATE_PATH` at a temp file with no anchor, so the
  (correct) `SPEC-W1-10` rule "incomplete 24h window ⇒ deny new exposure"
  blocked those buys. `_wire_loop` now writes
  `{"anchor_ts": <now − 25h>, "anchor_equity": 10000.0}` (a documented scalar
  anchor candidate in `guardrails._window_candidates`), which completes the
  window and keeps the anchor equity a *gain* against the stub's 100k — the
  gate was never relaxed, only fed. No production code changed for this.
- **Post-audit closure batch `1E-1` / `1E-2` / `1E-3`** (full suite green —
  950/950):
  * `1E-1` — `assert_validation_gate` (`src/validation.py`) now checks **all ten
    numeric fold metrics** for finiteness (`n_train`, `n_test`, `rank_ic`,
    `hit_rate`, `mean_return`, `turnover`, `max_drawdown`, `net_sharpe`,
    `cost_adjusted_pnl`, `n_return_windows`), rejecting `NaN` **and** `±inf`, and
    rejects negative/boolean sample counts. It walks the `ValidationMetrics`
    dataclass, so a new numeric field cannot escape the gate. `n_return_windows`
    is the evidence `G7` leans on and a `NaN` `n_test` denies that anything
    out-of-sample was scored, so both were silent holes before.
  * `1E-2` — `ModelRegistry.load()` / `predict()` enforce
    `_ROLE_ESTIMATOR_CONTRACT` **before any booster is read**, and
    `registry.json` entries are validated when the registry is opened. A
    classifier registered under `expected_return` can no longer be loaded on any
    path; previously `load()` dispatched on `art.estimator_type` alone, so a
    caller that never ran `verify()` got `{0,1}` classifier labels where the
    strategist expects a return.
  * `1E-3` — `PointInTimeFeatureStore(resolution='daily')` isolates interday
    features and 5-day labels from hourly intraday bars (`ret_20` is 20 **days**,
    `horizon=5` is 5 **days** even with 48 hourly bars in the store) while
    intraday snapshots still see every bar; the legacy 24h rolling-PnL breaker
    evaluates against the **nearest-earlier 24h anchor before rotating**, so a
    25h-old anchor breach is never erased (it used to reset first, compute PnL 0
    and keep buying); partial windows are evaluated and deny new entries, and no
    history at all means unknown PnL and is denied too; `models/bot_state.json`
    gains per-pass `last_broker_truth_at` / `last_market_data_at` heartbeats and
    the loop's `[telemetry]` equity/positions and `[loop]` price journal lines
    feed the dead-man's switch on a legacy host.
- **Reviewer audit on ops + docs (`SPEC-W1-12`, `SPEC-W1-13`)**:
  `ops/watchdog.py` no longer translates an unavailable/failed `systemctl` into
  `ops/watchdog.py` no longer translates an unavailable/failed `systemctl` into
  `service_active=True` (which could report green over a stopped unit), no
  longer ignores a missing `market_data_last`, and no longer treats an
  unreadable position artifact as a flat book; live collection now propagates
  `service_active=None` so the verdict is
  `critical/cannot_determine_service_state`. `.gitignore` blocks
  `models/**/*.json`, `models/**/*.jsonl`, `models/**/*.db*`,
  `models/**/*.bak*`, `models/**/*.tmp*`, `models/**/.registry.lock`,
  `data/feature_store/`, `daily_sentiment.json`, `historical_sentiment.csv`,
  `order_acks_log.csv`, `orders_log.csv`, `fills_log.csv` and `trades_log.csv`,
  so no runtime data or model artifact can be staged. `OPERATIONS.md` now opens
  with the verbatim `Vision.md` Final goal (operations work is a milestone, never
  a paper-only destination); `README_SIMPLE.md` replaces "it can only ever lose
  pennies" with the real per-profile caps ($5/$10 in `research`/`soak`; larger,
  evidence-gated tiers above) and states plainly that profitability is unproven,
  with the leak-free walk-forward → next-bar causal replay after costs → forward
  paper evidence ladder. Docs also record the **dual breaker latch** (in-process
  trip idempotency + the durable `breaker` block written before `sys.exit(1)` to
  both `models/breaker_state.json` — latch first — and `models/risk_state.json`,
  see the `SPEC-W1-14` entry below) and the requirement that a promotion fill
  carry its arrival `reference_price` (unreferenced fills are excluded from p95
  slippage evidence, never assumed 0 bps).
- **Breaker re-arm loop (`SPEC-W1-14`)**: a trip no longer exits without
  persisted state, so `Restart=on-failure` cannot re-arm `growth_live`
  (2026-10-14: 5 restarts × −$1,502 against a −$750 limit).
  `_enforce_circuit_breaker()` and the legacy `check_circuit_breaker()` persist
  the trip before exiting; `resolve_risk_policy()` consults the quarantine on
  every boot **before any `Broker()` exists**; and `verify_promotion_evidence()`
  fails on an active quarantine, on a required operator clear, and on a
  rejected/stale clear file — `FINANCEBOT_ALLOW_UNEARNED_PROMOTION=true`
  bypasses none of them.
- **Breaker trip durability: companion latch + emergency sentinel
  (`SPEC-W1-14`, 1D-2/1D-3)**: `RiskStateMachine._persist_trip()` now writes the
  trip to the independent companion latch `models/breaker_state.json` **first**
  and to `models/risk_state.json` second, so a failing/corrupt primary write can
  no longer lose the quarantine; boot merges both copies and keeps the stricter
  one, so a latch-only trip still forces the `soak` step-down and still counts
  toward the `>= 3`-trip operator-clear gate. When **neither** write succeeds it
  writes `models/breaker_state.json.EMERGENCY` (plain `fsync`ed write, not an
  atomic replace) carrying `state: KILL_PROCESS` + the `breaker` block, then
  raises `RuntimeError` so the caller logs the failure before exiting. Every
  boot, `resolve_risk_policy()` and `verify_promotion_evidence()` read that
  sentinel as `KILL_PROCESS` + quarantine; the bot never auto-clears it. The
  trip's success log line now names only the copies that actually landed (and
  says so explicitly when it was just one). `verify_promotion_evidence()` also
  consults `load_breaker_status()` for the sentinel and for a
  `KILL_PROCESS`-only latch state that carries no `breaker` block, so the
  fail-closed checks still run ahead of the `FINANCEBOT_ALLOW_UNEARNED_PROMOTION`
  override. Regression coverage: `tests/test_breaker_quarantine.py`
  (`test_latch_only_trip_resumes_the_ladder`,
  `test_both_writes_failing_writes_emergency_sentinel`,
  `test_enforce_circuit_breaker_primary_write_failure_still_quarantines`,
  `test_legacy_check_circuit_breaker_primary_write_failure_still_quarantines`).
- **F1 (`SPEC-W1-01`)**: the legacy `embargo_bars` path of
  `calendar_walk_forward_validate` is reachable with `horizon=None` again;
  `horizon` is only mandatory when `label_end_times` is supplied, so legacy
  callers no longer fail on a horizon requirement they never opted into.
- **F2 (`SPEC-W1-02`)**: `forward_label_end_times` returns a Series indexed
  exactly like the input `DatetimeIndex` (same order/tz/name) instead of a
  `RangeIndex`-labelled one, so `label_end_time` assignment can no longer align
  to all-`NaT` and empty the frame.
- **F4 (`SPEC-W1-04`)**: a submitted-but-unfilled order no longer writes a
  `trades_log.csv` row carrying fabricated PnL — it writes an ACK row with
  exactly `ORDER_ACK_LOG_COLUMNS` and no `pnl` field, and ACK write failures are
  logged and counted instead of vanishing.
- **D1 (`SPEC-W1-05`)**: `train_dual.py` can no longer fit and register an
  artifact from zero folds, a failed leakage check, or NaN aggregate metrics —
  `assert_validation_gate` runs first and stamps `evidence_grade` into the
  registry entry.
- **D2 (`SPEC-W1-06`)**: the `expected_return` regressor is deserialized as
  `XGBRegressor` (previously always `XGBClassifier`: wrong objective, clipped or
  rounded outputs), and the strategist no longer swallows load/predict errors
  into a momentum fallback while a registry is present.
- **D3 (`SPEC-W1-07`)**: the live role contract is `('expected_return',)` and
  `regime` is declared deterministic instead of being a phantom required
  artifact; any contract failure aborts before `Broker()` is constructed.
- **P0-A (`SPEC-W1-08`)**: the tactical layer no longer silently never trades
  (no intraday records ⇒ `last_price` NaN) and no longer prices orders off
  yesterday's daily close.
- **P0-B (`SPEC-W1-09`)**: a revised macro value can no longer overwrite the
  earlier vintage, so a historical `available_at` never shifts and decisions
  stay reconstructible from what was knowable then.
- **P0-C (`SPEC-W1-10`)**: corrupt/unreadable risk state maps to `KILL_PROCESS`
  (never `NORMAL`) and is never overwritten; missing timestamps count as stale
  instead of fresh; unknown open-order count returns `-1` and unknown API error
  rate `1.0` (never benign); and "rolling PnL" is a genuine 24h equity delta
  (unknown ⇒ deny new entries, never `0.0`).
- **P0-D (`SPEC-W1-11`)**: a fabricated `trades_log.csv` with positive `pnl` can
  no longer pass the promotion gate; a missing/corrupt/schema-mismatched/
  wrong-scope ledger, unreconciled activities, and clock-traveled fills all fail
  closed.
- **Sunday curation was silently ignored by the live loop**: the universe
  resolved exactly once at startup, so the weekly pool sat on disk while the
  bot kept trading the previous week's targets. Mid-run refresh now checks
  the active-universe file once per pass and re-resolves targets + slots
  BETWEEN passes on change (diff logged; fail-conservative on refresh
  errors). Orphan positions dropped by pool churn are now strategist-
  reviewable (stale-exit covers every held non-hedge, not just active
  targets); target buys register ever-target origins for the audit trail.
- systemd unit: `StartLimitIntervalSec`/`StartLimitBurst` moved to `[Unit]`
  (rate limiter was silently inert); `PYTHONUNBUFFERED=1` so journald receives
  loop telemetry live.
- Pending settled-cash commitments: prune no longer deletes the broker-id
  mirror entries needed for fill-driven release (phantom cash reservations).
- Test state isolation now also redirects `trades_log.csv` and
  `models/inventory_state.json` to per-test tmp paths, so running the suite
  can no longer overwrite the live trades ledger or FIFO inventory state.
- Hedge selection now FAILS CLOSED when no genuinely inverse candidate exists:
  `select_hedge_asset()` rejects any ETF whose target correlation is at or above
  `config.HEDGE_MAX_CORR` (default 0.0 = strictly negative) instead of silently
  buying the least-positively-correlated name. The bound is resolved at call
  time and the new `FINANCEBOT_HEDGE_MAX_CORR` env knob is parsed defensively
  (a bad value falls back to 0.0 instead of killing startup).
- `train.py` now validates walk-forward on CALENDAR TIME via the new
  `src.validation.calendar_walk_forward_validate()` (with label-horizon
  embargo), instead of splitting the stacked multi-symbol frame by row index.

- Analytics exposes portfolio-level risk metrics: `portfolio_sharpe()` and
  `sharpe_from_returns()` compute an ANNUALIZED Sharpe from marked equity /
  periodic returns, with a zero-variance and short-series fail-safe. The
  existing trade-level `compute_metrics()["sharpe"]` is unchanged and now
  documented as a trade ratio, not a portfolio Sharpe.

### Notes
- **Wave 2 evidence status:** the latest ablation report (`20261027-125428`,
  evidence-identical to `20261027-114700`) is a deterministic synthetic fixture,
  not live venue data. V0/V1/V2 clear the 100-round-trip floor; V3 is explicitly
  `unavailable`. SGOV carry is excluded from every alpha number. The
  forward-paper window (>=100 fills over 6-8 weeks) is not complete, so Wave 2
  proves the measurement machinery and the removal of known bleed -- **not
  profitability**. The Wave 2 reviewer gate is **closed**: `SPEC-W2-01`..
  `SPEC-W2-12` re-scored **12 PASS / 0 FAIL** at `acf3302`, and
  `ops/deploy_gate.py` returned `ALLOWED` (`gate_exit=0`) on that clean tree. The
  only remaining open item is the **operator deploy decision** for
  `/opt/financebot`: a closed reviewer gate and an `ALLOWED` gate are evidence,
  not authorization to deploy.
- **No known open defects in this release.** The two issues reported on
  2026-10-26 are fixed and verified, not deferred: the alert unit's `%s`
  systemd-specifier expansion (`printf "%%s\n"`, reinstalled + re-drilled,
  now regression-pinned in `tests/test_watchdog.py`) and the two
  `tests/test_run_loop.py` fixtures that starved the `SPEC-W1-10` 24h window
  (fixture-only seed, suite 950/950). Operational evidence lives in
  `OPERATIONS.md` §3 item 4 and §5b.
- Profitability is still **unproven**: green tests prove the risk and
  observability floor, not an edge (see `README_SIMPLE.md` and the
  pre-registered kill criteria in `OPERATIONS.md` §7).

## [0.1.0] - 2026-08-25

### Added
- Initial public baseline: legacy XGBoost hourly engine with sentiment-gated
  Active Pivot hedging, FIFO accounting, walk-forward validation, backtester,
  Streamlit dashboard, dual-horizon skeleton (strategist / tactical executor /
  portfolio manager / risk state machine) with full mocked test suite.
