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
- **Exchange Protocol:** Use the official alpaca-py SDK for ALL market data and
  order routing (Crypto and Equities).
- **Error Handling:** Every API call must be wrapped in strict try/except blocks
  to handle network timeouts, HTTP 429 rate limits, and order errors cleanly.
- **Secrets Management:** ABSOLUTELY forbidden to hardcode API keys. Force the
  use of Windows Environment Variables (`APCA_API_KEY_ID` and
  `APCA_API_SECRET_KEY`).

## Hard-Coded Code Guardrails (Bot Rules)

- **Position Sizing Limit:** The code must include a hard-coded maximum dollar
  amount per trade that cannot be overridden by AI logic (e.g.,
  `MAX_POSITION_SIZE = 5.00`).
- **Circuit Breakers:** Implement a daily loss limit function. If the bot loses
  more than a set microscopic threshold in a 24-hour window, execute `sys.exit()`
  and shut down.
- **Rate Limiting:** Enforce a strict delay loop (e.g., `time.sleep(1)`) between
  API calls to prevent exchange bans.
- **Fail closed, never fabricate inputs.** If a real quote, timestamp, or other
  required input is missing, the item fails; it must never be synthesized from
  `last_price`, `spread`, or a hard-coded default. See the Wave 2 basis in
  `02-review-and-verification.md` (`src/tactical_executor.py:357-397`).

## Testing Standards

- **Pytest Framework:** Use `pytest` for all unit and integration tests.
- **Live Read-Only Data Tests + Mocked Order Calls:** Never submit live or paper
  orders in tests — always mock order-placement/cancel endpoints. However,
  every news, filings, macro, and market-data feed MUST pass a dedicated
  live-internet read-only test suite (`tests/test_live_news_pipeline.py`) that
  fetches and digests real live data and FAILS if any live news source returns
  empty or errors. Offline mocks alone are NEVER sufficient to certify live
  news/data pipelines.
- **Deterministic Validation:** Write edge-case tests ensuring that inputs
  exceeding guardrails (e.g., trying to trade $10 when `MAX_POSITION_SIZE =
  5.00`) strictly fail or clamp correctly.
- **Self-Documentation:** Every time you add a new feature, modify file
  structures, or change configuration variables, you must immediately update the
  main `README.md` to accurately reflect these changes. Keep the architecture
  diagram/list pristine and completely up to date.
- **Targeted tests first, full suite at wave end.** Per item, run only the
  targeted test file(s); run the full `pytest -q` suite before the End-of-Wave
  gate or when shared core files change (see
  `02-review-and-verification.md`, targeted pytest rule).

## Related

- Wave/spec gates: `docs/agent-guides/01-spec-and-waves.md`.
- Reviewer gates and harness discipline:
  `docs/agent-guides/02-review-and-verification.md`.
- Commit, changelog, README discipline:
  `docs/agent-guides/04-delivery-and-docs.md`.
