# Algo Trading Bot — Micro-Live Production Context

Entry point only. Full rules live in `docs/agent-guides/`; read the guide for
your task (index below). Global rules in `/root/.config/opencode/AGENTS.md`
still apply — these guides add project gates and never narrow them.

## Start Here (turn 1)
- **Read `OPERATIONS.md` before touching the live bot** — deploy runbook (dev
  `/root/financeBot` → live `/opt/financebot`), env/state map, runtime posture,
  incident log, decision queue.
- **Read `OPERATIONS.md` §5b before starting work.** The tree may hold another
  agent's in-flight WIP — finish and commit that first, never build alongside it.
- `Vision.md` is the destination contract (`FBOT-01..14`, `RD-01..10`); `specs/`
  holds the wave specs (`WAVE-1..7`) and the acceptance protocol.

## Non-Negotiable Guardrails
1. **No spec, no code.** No implementation or acceptance without a numbered
   `SPEC-*` item in `specs/WAVE-<N>-<slug>.md` traceable to `Vision.md`.
2. **No self-certification.** Every `SPEC-*` closure needs an independent
   cross-vendor reviewer `PASS` with `file:line` and the evidence command the
   reviewer ran itself. Author-pasted output is not evidence.
3. **Binary verdicts.** `PASS`/`FAIL` only; `UNVERIFIED`/`PARTIAL`/`N/A`/
   "follow-up" are `FAIL`. Any `FAIL`, stub, or silent fallback blocks the
   commit and the next wave; `build` may not waive it.
4. **Fail closed.** Never fabricate a price, quote, timestamp, or default when
   real input is missing. No silent fallbacks.
5. **Permanent banned-model list.** Enforce the banned-model list
   (`BANNED_MODELS` in `config.py` / `src/llm/router.py` /
   `src/system1/client.py`, recorded in `Decisions.md` `D-033`) across every
   role, catalog, config, and benchmark. Active, routing, reviewer, and worker
   models are role-based references configured in `config.py`,
   `src/llm/router.py`, `src/system1/client.py`, `/etc/financebot.env`, and
   Paseo profiles — never hardcoded names in governance or ops docs.
6. **Real capital, bounded micro-offensive risk — AI lock vs. owner authority.**
   AI/model logic can NEVER raise or bypass risk limits, slot limits, daily AI
   budget caps, or Dual-Latch live-money locks (`reduce_only` exits are never
   clamped). Root-owned `/etc/financebot.env` IS the owner's configuration
   authority: valid owner overrides for universe size, slots (uncapped
   universe-following by default, bounded by min order notional `$50–$100`,
   max symbol weight `10–15%`, and `<= 100%` gross exposure), paper/profile
   sizing (Option 2A `%`-of-equity sizing on the full paper balance, or
   optional `FINANCEBOT_VIRTUAL_EQUITY_USD` / `FINANCEBOT_MAX_OPEN_POSITIONS`),
   and daily AI budget are honored, never clamped or crashed by artificial
   hardcoded ceilings. (Approved Phase 0 governance contract per `SPEC-W7-07a`; Stage 1 (`SPEC-W7-07b`) has landed these controls in dev `/root/financeBot` — $2.00/day System 2 / $0.25/day System 1 owner defaults, uncapped universe-following slots, and `FINANCEBOT_VIRTUAL_EQUITY_USD` — while `/opt/financebot` stays on its verified live build until an owner-authorized deploy.) The rolling-24h `-6%` daily-loss breaker persists
   durable quarantine and calls `sys.exit(1)`. Real money stays `$0` at risk
   behind the Dual-Latch lock (`FINANCEBOT_PAPER=true` default). Use batched
   multi-symbol API calls with adaptive rate-limit header / HTTP 429
   exponential backoff — no blind fixed sleeps.
7. **No hardcoded secrets** — root-owned `/etc/financebot.env` only
   (`APCA_API_KEY_ID`, `APCA_API_SECRET_KEY`, mode `600`); never printed,
   committed, or pasted into prompts.
8. **Mandatory live read-only data tests; never submit live/paper orders in tests.**
   Unit tests mock order-submission (`submit_order` / `cancel_order` / write
   broker calls) so tests never move money. Every external news, filings,
   macro, market-data, broker, venue, or AI pipeline MUST ALSO pass the
   mandatory real-internet read-only suites (`@pytest.mark.live_data`):
   `tests/test_live_news_pipeline.py` and planned
   `tests/test_live_venues_and_broker_readonly.py`, against real live
   read-only endpoints (news, filings, macro, Alpaca read-only data/sync,
   Polymarket, Kalshi, Hyperliquid, and AI endpoints) — if any live feed fails
   to fetch, fails to filter, or fails to digest real articles, the check MUST
   FAIL (offline fake-data mocks alone never certify live pipelines). All
   order-submission/cancel endpoints stay 100% mocked.
9. **Reviewers are read-only.** A file-mutating shell command by a reviewer is a
   protocol violation; its result is discarded.
10. **No Unplugged Code.** No runtime feature, connector, or strategy may pass
    review unless it is wired into an active production entrypoint
    (`run_bot.py`, `ops/venues_paper_runner.py`, `ops/intel_collector.py`,
    `ops/watchdog.py`, etc.), verified through that entrypoint with zero
    hardcoded `None`/`0`/`[]` live hooks, and verified live on
    `/opt/financebot` after deploy.

## Guide Index — read on demand
| Read when | File |
|---|---|
| Planning/implementing a wave; spec content, wave map, acceptance protocol | `docs/agent-guides/01-spec-and-waves.md` |
| Dispatching/reviewing tasks; lean review, tiers, 2-fail owner escalation, single reviewer (D-032), evidence, commit-per-item, wave gate, harness | `docs/agent-guides/02-review-and-verification.md` |
| Writing bot code; stack, APIs, guardrails, testing standards, persona | `docs/agent-guides/03-engineering-standards.md` |
| Closing work; tests → commit → changelog → README | `docs/agent-guides/04-delivery-and-docs.md` |

`AGENTS.md` is read automatically at session start; honor the guards above on
turn 1, then load the guide for the work in front of you.
