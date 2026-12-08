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
- `Vision.md` is the destination contract (`FBOT-01..09`, `RD-01..08`); `specs/`
  holds the six wave specs and the acceptance protocol.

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
5. **Never use `GPT-6.1 Terra` or `z-ai/glm-5.3-flash`** in any role, catalog, config, or benchmark.
6. **Real capital, bounded micro-offensive risk.** Hard-coded per-profile
   single-order notional caps in `config.py` / `src/guardrails.py`
   (`soak`: `$5.00`; `offensive_micro`: `min(0.25 * equity, 1250.00)`) are
   resolved once at startup and never overridable by AI/model logic or env
   vars (`reduce_only` exits are never clamped); rolling-24h daily-loss
   breaker (`-6%` for `offensive_micro`) persists durable quarantine and calls
   `sys.exit(1)`; rate-limit sleeps between API calls.
7. **No hardcoded secrets** — env vars only (`APCA_API_KEY_ID`,
   `APCA_API_SECRET_KEY`).
8. **Mandatory live read-only data tests; never submit live/paper orders in tests.**
   Unit tests mock order-submission (`submit_order` / `cancel_order` / write
   broker calls) so tests never move money. Every news, filings, macro, or
   market-data pipeline MUST ALSO pass a live read-only verification suite
   (`tests/test_live_news_pipeline.py`) against the real internet — if any live
   news feed fails to fetch, fails to filter, or fails to digest real articles,
   the check MUST FAIL (offline fake-data mocks alone never certify live news).
9. **Reviewers are read-only.** A file-mutating shell command by a reviewer is a
   protocol violation; its result is discarded.

## Guide Index — read on demand
| Read when | File |
|---|---|
| Planning/implementing a wave; spec content, wave map, acceptance protocol | `docs/agent-guides/01-spec-and-waves.md` |
| Dispatching/reviewing tasks; tiers, 2-fail owner escalation, single reviewer (D-032), evidence, commit-per-item, wave gate, sizing, harness, economics | `docs/agent-guides/02-review-and-verification.md` |
| Writing bot code; stack, APIs, guardrails, testing standards, persona | `docs/agent-guides/03-engineering-standards.md` |
| Closing work; tests → commit → changelog → README | `docs/agent-guides/04-delivery-and-docs.md` |

`AGENTS.md` is read automatically at session start; honor the guards above on
turn 1, then load the guide for the work in front of you.
