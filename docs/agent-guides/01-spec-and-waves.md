# 01 — Specs, Waves & the Acceptance Contract

Read this before planning, dispatching, or implementing **any** wave work in
`/root/financeBot`.

This guide applies **only** to `/root/financeBot`. It layers project-specific
spec, wave, and acceptance gates on top of the global OpenCode v2 rules in
`/root/.config/opencode/AGENTS.md` without modifying global config.

## Start Here (live-bot context)

- **Read `OPERATIONS.md` before touching the live bot.** It holds the deploy
  runbook (dev tree `/root/financeBot` → live tree `/opt/financebot`), env/state
  map, current runtime posture, incident log, and the open decision queue.
- **Read `OPERATIONS.md` §5b before starting work.** The working tree may carry
  another agent's in-flight WIP (it does as of 2026-10-25) — finish and commit
  that first, never build alongside it.

## Destination contract and waves

`Vision.md` is the authoritative destination contract (non-negotiable IDs
`FBOT-01`..`FBOT-09`, research deliverables `RD-01`..`RD-08`, production
definition of done). Work is organized into **6 sequential Execution Waves**:

| Wave | Spec file | Requirement IDs |
|---|---|---|
| 1 | `specs/WAVE-1-foundation-and-ops.md` | `FBOT-01`, `FBOT-02` |
| 2 | `specs/WAVE-2-stop-bleed-and-replay.md` | `FBOT-03`, `FBOT-07`, `RD-02`, `RD-03` |
| 3 | `specs/WAVE-3-intel-engine-v2.md` | `FBOT-04`, `RD-01`, `RD-08` |
| 4 | `specs/WAVE-4-mimo-system2-router.md` | `FBOT-05`, `RD-05`, `RD-07` |
| 5 | `specs/WAVE-5-system1-tactical-rubric.md` | `FBOT-06`, `RD-04`, `RD-06` |
| 6 | `specs/WAVE-6-polymarket-and-hyperliquid.md` | `FBOT-08`, `FBOT-09`, completes `FBOT-07` |

## Central acceptance protocol (binding on all 73 `SPEC-*` items)

`specs/ACCEPTANCE-PROTOCOL.md` is the single acceptance rulebook for every
current and future spec item across the six waves; it inherits from, and never
narrows, `Vision.md`. `specs/ACCEPTANCE-TEMPLATE.md` is the per-item dispatch
contract that must be completed before an item is dispatched;
`specs/ACCEPTANCE-COVERAGE.md` inventories all 73 item IDs (W1=14, W2=12,
W3=12, W4=11, W5=11, W6=13) with recorded state and exact targeted
evidence/gap per ID. The inventory is a map, not proof of completion. Historic
accepted criteria and evidence for Wave 1, Wave 2 and `SPEC-W3-01` stand
unchanged; an accepted item's current validation reopens when a later
dependency, fixture, contract or cross-item change regresses it, even without
a direct change to its own files, **or when requirement-linked counterevidence
surfaces against its recorded proof**. Historical verdicts stay anchored at
their original recorded SHA and are never rewritten by a later re-check.
Verdicts stay binary (`PASS` / `FAIL`; `FAIL — blocked:<reason>` is a
descriptive `FAIL`, never a third accepted state and never a waiver), and
fix-round counters persist across sessions and branches.

## No spec, no code

Before any wave's code is implemented or accepted, its detailed specification
must exist at `/root/financeBot/specs/WAVE-<N>-<slug>.md` and must define all five
of the following. A wave task that is not traceable to a numbered spec item is
out of scope and must be rejected, not improvised.

1. **Exact requirement IDs covered** — the `FBOT-*` / `RD-*` identifiers from
   `Vision.md`, with the sub-clauses (a), (b), ... that the wave actually
   delivers.
2. **Exact implementation contract** — `file:line` targets (anchor + the line
   range that must change), module/function signatures, data schemas (column
   names, dtypes, JSON keys, SQLite tables) and the **mathematical invariants**
   (formulas, bounds, units, fail-closed conditions). "Improve X" is not a
   contract; a reviewer must be able to diff the tree against it.
3. **Required tests** — offline unit / integration / regression tests plus
   **negative and adversarial** cases (leakage, corrupt state, stale data,
   off-by-one, API error, budget exhaustion, entity collision). Tests never hit
   live or paper external APIs.
4. **Explicit acceptance checklist** — numbered items `SPEC-W<N>-01`,
   `SPEC-W<N>-02`, ... Each item is binary, independently verifiable, and names
   the command that proves it.
5. **A completed per-item dispatch contract** — `specs/ACCEPTANCE-TEMPLATE.md`
   filled in for the item (scope/non-goals, baseline anchor, trust boundary and
   caller model, paired positive/negative acceptance per invariant, exact
   targeted evidence command + expected assertion/artifact, provenance,
   reviewer/escalation/budgets, definition of done, open questions). The
   `specs/ACCEPTANCE-COVERAGE.md` inventory is a map of the 73 IDs, not proof
   that anything is complete.

A wave whose spec does not yet exist cannot be accepted at all.

## Next

- Reviewer gates, escalation, evidence ownership, sizing, and harness rules:
  `docs/agent-guides/02-review-and-verification.md`.
- Code, API, guardrail, and test standards:
  `docs/agent-guides/03-engineering-standards.md`.
- Commit/changelog/README discipline:
  `docs/agent-guides/04-delivery-and-docs.md`.
