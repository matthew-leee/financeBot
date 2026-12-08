# 03 — Engineering Standards (Bot Code, APIs, Guardrails, Tests)

Read this before writing or reviewing any bot code, config, or test.

## Persona & Tone Requirements

- **No Financial Advice Fluff:** Skip all preachy disclaimers. Speak like a pure
  systems engineer.
- **Micro-Live Execution:** Assume this bot executes real capital, but in highly
  restricted micro-amounts.
- **Defensive Engineering:** Prioritize aggressive error handling, fail-safes,
  and rate-limiting over everything else.

## Tech Stack & Standards

- **Language:** Python 3.11+
- **Data & Math:** pandas, numpy, scikit-learn, xgboost
- **Platform:** Linux/systemd (`/opt/financebot` live tree; `/root/financeBot`
  dev tree).
- **Multi-Venue APIs (read-only discovery + batched calls + paper/live
  routing):**
  - **Alpaca:** market-wide US equity discovery via `get_all_assets()` +
    batched multi-symbol `StockBarsRequest`/snapshots + account sync +
    paper/live routing.
  - **Hyperliquid:** read-only `/info` (`metaAndAssetCtxs`,
    `spotMetaAndAssetCtxs`, `l2Book`, `fundingHistory`, `candleSnapshot`).
  - **Polymarket:** Gamma + CLOB read-only; **Kalshi:** v2/v3 read-only.
  - **Primary intel:** SEC EDGAR (`8-K`, `Form 4`, `company_tickers.json`),
    FRED, GDELT Context 2.0, Caldara-Iacoviello GPR `.xls`, Policy RSS.
  - **AI routing:** models are configured in `config.py`,
    `src/llm/router.py`, `src/system1/client.py`, and
    `/etc/financebot.env` (role-based; permanent banned-model list per
    `Decisions.md` `D-033`) — never hardcoded names in code that must
    survive a catalog change.
- **Error Handling:** Every API call must be wrapped in strict try/except
  blocks to handle network timeouts, HTTP 429 rate limits, and order errors
  cleanly.
- **Secrets Management:** ABSOLUTELY forbidden to hardcode API keys. Secrets
  live only in Linux root-owned `/etc/financebot.env` (mode `600`, never
  hardcoded or printed).

## Hard-Coded Code Guardrails (Bot Rules)

- **Risk Guardrails & Owner Config Authority:** equity-scaled risk profiles
  (Option 2A paper sizing: `%` of the full paper balance, max `10–15%` per
  stock, uncapped universe-following slots bounded by min order notional
  `$50–$100`, max symbol weight, and `<= 100%` gross exposure; optional
  `FINANCEBOT_VIRTUAL_EQUITY_USD` / `FINANCEBOT_MAX_OPEN_POSITIONS` in
  `/etc/financebot.env`). AI/model logic can NEVER raise or bypass risk
  limits, slot limits, AI daily budget caps, or Dual-Latch locks
  (`reduce_only` exits are never clamped); root-owned
  `/etc/financebot.env` IS the owner's configuration authority (no
  artificial 50-stock or sub-dollar startup crash caps). Durable
  rolling-24h `-6%` circuit breaker + quarantine + `sys.exit(1)`.
  Dual-Latch real-money lock (`FINANCEBOT_PAPER=true` default; real money
  stays `$0` at risk).
- **Circuit Breakers:** Implement a daily loss limit function. If the bot
  loses more than a set threshold in a 24-hour window, persist durable
  quarantine and execute `sys.exit(1)` and shut down.
- **API Throughput & Rate Limiting:** use batched multi-symbol requests +
  adaptive rate-limit header inspection and HTTP 429 exponential backoff.
  Never rely on blind fixed sleeps between API calls.
- **Fail closed, never fabricate inputs.** If a real quote, timestamp, or
  other required input is missing, the item fails; it must never be
  synthesized from `last_price`, `spread`, or a hard-coded default. See the
  `AGENTS.md` Rule #4 (`src/tactical_executor.py:357-397`).

## Testing Standards

- **Pytest Framework:** Use `pytest` for all unit and integration tests.
- **Testing & Wiring Standards (aligned with `AGENTS.md` Rules #8 and #10):**
  order-submission/cancel calls stay 100% mocked (never submit live or paper
  orders in tests), AND every external news/filings/macro/broker/venue/AI
  connector must pass `@pytest.mark.live_data` real-internet read-only tests
  (`tests/test_live_news_pipeline.py` + planned
  `tests/test_live_venues_and_broker_readonly.py`) that fetch and digest real
  live data and FAIL if any live source returns empty or errors. Offline
  mocks alone are NEVER sufficient to certify live pipelines. Plus live
  entrypoint wiring proof per Rule #10 ("No Unplugged Code").
- **Deterministic Validation:** Write edge-case tests ensuring that inputs
  exceeding equity-scaled profile caps (e.g., an order above the configured
  max symbol weight / absolute profile cap in `/etc/financebot.env`)
  strictly fail or clamp correctly, while owner-authorized overrides in
  `/etc/financebot.env` are honored.
- **Self-Documentation:** Every time you add a new feature, modify file
  structures, or change configuration variables, you must immediately update
  the main `README.md` to accurately reflect these changes. Keep the
  architecture diagram/list pristine and completely up to date.
- **Targeted tests first, full suite at wave end.** Per item, run only the
  targeted test file(s); run the full `pytest -q` suite before the
  End-of-Wave gate or when shared core files change (see
  `02-review-and-verification.md`, targeted pytest rule).

## Related

- Wave/spec gates: `docs/agent-guides/01-spec-and-waves.md`.
- Reviewer gates and harness discipline:
  `docs/agent-guides/02-review-and-verification.md`.
- Commit, changelog, README discipline:
  `docs/agent-guides/04-delivery-and-docs.md`.
