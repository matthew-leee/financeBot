# Algo Trading Bot - Micro-Live Production Context

## Start Here
- **Read `OPERATIONS.md` before touching the live bot.** It holds the deploy
  runbook (dev tree `/root/financeBot` → live tree `/opt/financebot`), env/state
  map, current runtime posture, incident log, and the open decision queue.
- **Read `OPERATIONS.md` §5b before starting work.** The working tree may carry
  another agent's in-flight WIP (it does as of 2026-10-25) — finish and commit
  that first, never build alongside it.

## Per-Wave Spec & Reviewer Verification Gate (Project-Local Mandatory Workflow)

This section applies **only** to `/root/financeBot`. It layers project-specific
spec, wave, and acceptance gates on top of the global OpenCode v2 rules in
`/root/.config/opencode/AGENTS.md` without modifying global config.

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

**Central acceptance protocol (binding on all 73 `SPEC-*` items).**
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
Verdicts stay binary (`PASS` / `FAIL`;
`FAIL — blocked:<reason>` is a descriptive `FAIL`, never a third accepted
state and never a waiver), and fix-round counters persist across sessions and
branches.

### No spec, no code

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

### End-of-Wave Reviewer Audit Gate

When `worker` (or an escalation implementer `escalate-opus` / `escalate-fable` —
corresponding to `Vision.md`'s `implementer` role) finishes a wave **and**
`.venv/bin/python -m pytest -q` is green, an independent cross-vendor reviewer
(`reviewer` when non-Claude agents authored the code; `alt-reviewer` whenever a
Claude model authored any code in the diff, and dual cross-vendor sign-off where
rule 4 requires it) MUST audit the working tree / diff **item by item** against
`specs/WAVE-<N>-<slug>.md` **and** `Vision.md`:

- Score every `SPEC-W<N>-*` item **`PASS`** or **`FAIL`**. There is no third
  state; `UNVERIFIED`, `PARTIAL`, `N/A` and "follow-up" all count as `FAIL`.
- Every `PASS` needs `file:line` evidence (or the exact test id + assertion that
  proves it) and the command that produced it.
- Every `FAIL` needs the gap, the offending `file:line`, and the minimum change
  that would clear it.
- The reviewer also re-checks `Vision.md` alignment: requirement IDs not
  silently narrowed, no scope reduction, no performance/readiness claim without
  replay or paper evidence.

**Any `FAIL`, stub, silent fallback, or unverified item blocks committing the
wave and blocks advancing to `Wave N+1` until it is fixed and re-verified by
the independent cross-vendor reviewer.** The primary agent (`build`) may not
waive the gate, accept "will fix later", commit a partially-verified wave, or
start `Wave N+1` work alongside it. A wave whose spec does not yet exist cannot
be accepted at all.

The reviewer's report is attached to the wave's commit message / handoff note in
this shape:

```
Wave N reviewer audit — spec specs/WAVE-N-<slug>.md @ <commit>
SPEC-WN-01 PASS  src/file.py:12-34 + tests/test_x.py::test_y
SPEC-WN-02 FAIL  src/file.py:56 still returns 0.0 on missing timestamp
...
Summary: 12 PASS / 2 FAIL — wave NOT accepted, no commit, no Wave N+1.
```

**This gate is incremental.** Per-item closure is proven by the independent
per-task reviewer before a task is accepted (next section), so this audit
re-verifies the items whose files changed since their last recorded `PASS`,
**plus every item re-opened by a dependency, fixture, contract or cross-item
change or by requirement-linked counterevidence — even when its own files did
not change**, plus `Vision.md` alignment and cross-item regressions; an item
unchanged since its `PASS` and not re-opened is inherited with its original
evidence and the commit that proved it. Historical verdicts stay anchored at
their original recorded SHA and are never rewritten by a later re-check. Both
`reviewer` and `alt-reviewer` have shell access and **must execute the evidence
commands themselves** — pasted output from `build` or `worker` is not evidence.

### Per-Task Reviewer Gate (OpenCode v2 Routing & Verification Tiers)

**1. Tiers (OpenCode v2).** All roles are defined in
`/root/.config/opencode/opencode.jsonc` and follow `/root/.config/opencode/AGENTS.md`:

- **Primary agent (`build` / `plan`):** `build`
  (`openrouter/google/gemini-4-neon#high`) owns Vision alignment, per-item
  dispatch contracts (`specs/ACCEPTANCE-TEMPLATE.md`), small/ordinary edits, Git
  commits, and owner questions; `plan` is read-only planning (may only edit
  `/root/financeBot/PLAN.md` and `/root/.opencode/plan/*`). Although OpenCode v2
  permits `build` to make small/ordinary edits directly (relaxing Pi's strict
  architect-never-edits rule), **`build` never self-certifies any `SPEC-*` item**
  — every spec-item closure still requires independent cross-vendor review before
  commit.
- **Default implementer — `worker` (`openrouter/deepseek/deepseek-v4.1-flash-1017`,
  `steps: 60`, sizing target `<= 45`):** handles bounded per-item implementation,
  tests, refactors, and docs (corresponds to `Vision.md`'s `implementer` role).
  Cannot commit, spawn subagents, or ask the user.
- **Escalation implementers — `escalate-opus` (`openrouter/anthropic/claude-opus-5.5`,
  `steps: 60`) and `escalate-fable` (`openrouter/anthropic/claude-fable-5.2`,
  `steps: 60`):** use `escalate-opus` after two failures on the same ID/issue or
  for high-blast-radius changes (rule 4 risk-path files, migrations, auth/secrets,
  release/deploy); use `escalate-fable` if Opus is also stuck or the problem is
  genuinely frontier-hard.
- **Independent cross-vendor reviewers (read-only — `edit`/`write`/`patch` denied
  in OpenCode config; shell access enabled to run targeted evidence commands):**
  - **`reviewer`** (`openrouter/anthropic/claude-sonnet-5.5`, `steps: 40`):
    default independent per-task and wave reviewer when non-Claude agents
    (`worker` or `build`) authored the code.
  - **`alt-reviewer`** (`openrouter/openai/gpt-6.2-sol`, `steps: 40`):
    **mandatory** independent reviewer whenever a Claude model (`escalate-opus`
    or `escalate-fable`) authored any code in the diff, and used as the **second
    independent cross-vendor gate** for rule 4 risk-path, post-`FAIL`, and
    escalated wave checks.
  - **Banned model:** **Never use `GPT-6.1 Terra` (`openrouter/openai/gpt-6.1-terra`)
    in any role.** (Replaces Pi's retired `reviewer-task`/`implementer`/Kimi
    coding-harness tiers. Note: `xiaomi/mimo-v2.6-flash` and `xiaomi/mimo-v2.6-pro`
    in `Vision.md`, `OPERATIONS.md`, and `specs/WAVE-4-mimo-system2-router.md`
    remain the trading bot's own runtime intelligence LLMs under `FBOT-05`,
    separate from coding-harness agents.)

Both `reviewer` and `alt-reviewer` hold shell access to execute evidence
commands; for them any file-mutating shell command is a protocol violation and
its result is discarded, not an accepted change. They verify, they do not fix.

**2. Per-task closure contract.** For every implementation task (`worker`,
`escalate-opus`, `escalate-fable`, or a small `build` edit) the primary agent
must, before accepting it:

- State the spec item IDs the task closes and the **exact targeted evidence
  command per ID**, taken from the item's completed
  `specs/ACCEPTANCE-TEMPLATE.md` contract / its row in
  `specs/ACCEPTANCE-COVERAGE.md`, or the item's own `### PASS evidence` block
  in `specs/WAVE-<N>-<slug>.md` where one exists (e.g. `SPEC-W1-01` →
  `.venv/bin/python -m pytest tests/test_calendar_validation.py -q`). A task
  that names no spec item is out of scope under "No spec, no code".
  Wave-level `### PASS evidence` blocks (WAVE-3..WAVE-6 carry one each) hold
  **wave-gate** commands — whole-suite or multi-item checks run at the
  end-of-wave gate only. They are never the per-item default and never stand in
  for an item's targeted command. If an item's targeted evidence command or
  expected outcome is missing or ambiguous, that item is
  `FAIL — blocked: missing evidence contract` — never invent a command,
  threshold or expected value to fill the gap.
- Dispatch the appropriate independent reviewer (`reviewer` for non-Claude diffs;
  `alt-reviewer` whenever Claude authored the diff) with a brief scoped to
  **those IDs only**: the spec section for those IDs,
  `git diff <commit-at-task-start>..HEAD` (or the working-tree diff from the
  baseline commit), the touched files, and the evidence commands. Never hand a
  per-task audit the whole wave.
- The brief must require an **adversarial fail-closed check per ID**, not bare
  conformance: for **every** invariant the item states, the reviewer names the
  `file:line` that enforces it **and** a call path where it could be **bypassed**
  (a second caller of the same helper, a missing-input branch, a retry/recovery
  path, a test-only entry point). It must also **hunt silent fallbacks** — a
  value fabricated from `last_price`, `spread` or a hard-coded default when the
  real input is missing — and report every one it finds as that ID's `FAIL` with
  its `file:line`. Basis (Wave 2): a shallow single-pass review `PASS`ed
  `SPEC-W2-04` while `src/tactical_executor.py:357-397` fabricated a bid/ask from
  `last_price + MAX_SPREAD_BPS` when quotes were absent.
- **At most two items per per-task reviewer call.** `reviewer` and `alt-reviewer`
  each have a 40-step per-call budget; bundling three or more items exhausts
  adversarial review depth, so a third item is a separate reviewer call with its
  own evidence commands, not an extension of this one.
- The verdict is `PASS` or `FAIL` **per ID**, each with `file:line` evidence and
  the output of the evidence command the reviewer ran itself.
- On `FAIL` the implementer (`worker`, or `escalate-opus`/`escalate-fable` on
  escalation) fixes **only the named gaps**, then the independent reviewer
  re-checks **the failed IDs plus every ID affected or re-opened by the fix** —
  a dependency, fixture, contract or cross-item change inside the fix, or
  requirement-linked counterevidence, re-opens an inherited ID even when its
  own files did not change. Already-`PASS`ed IDs that are not re-opened are
  inherited, not re-audited; historical verdicts stay anchored at their
  original recorded SHA.
- A task is not "done" and may not be committed while any of its IDs is
  `FAIL`. Historical preservation snapshots (such as the owner-authorized W3-02
  snapshot `2773981ed2731a6eb97293f74d4850ba380722eb` on
  `w3-02-ontology-blocked` and the pre-migration WIP park `wip/w3-02-round6`)
  exist strictly to preserve bytes on isolated branches — they record `FAIL` /
  unreviewed state, grant no acceptance, no wave advance, and no deploy
  authority, and set no precedent for committing failed work to `master`.
- **Targeted pytest rule.** Inside per-item `worker` / escalation and per-task
  reviewer runs, run ONLY the targeted test file(s) for that item (e.g.
  `.venv/bin/python -m pytest tests/intel/test_<module>.py -q`), NEVER the full
  1,500+ test suite (`pytest -q`, which takes ~3 minutes due to
  `test_ablation.py`). The full `pytest -q` suite runs before the End-of-Wave
  gate (or when shared core files are modified).
- **Commit-per-item rule.** Commit each spec item immediately after the
  independent reviewer (and any rule 4 escalation) returns `PASS`, so every
  closed item gets an immutable commit SHA anchor right away and working trees
  never accumulate multi-hour uncommitted diffs.
- **Hard 3-round stopping rule.** At most **3** fix<->audit rounds per spec
  item. If an item is not `PASS` after 3 rounds, stop and ask the owner; a
  further round needs an explicit, bounded owner authorization — the counters
  are durable and the loop is never endless. **The cap never narrows what
  blocks:** a newly discovered **in-scope** safety, correctness, fail-open or
  regression defect (inside the item's stated invariants or its requirement
  mapping `Vision.md` ID → behavior) **always blocks** the affected item, even
  when found late in a re-audit. Only genuine **out-of-scope enhancements** go
  to the backlog. A defect in an out-of-scope **dependency** is routed as a
  blocking dependency escalation to the primary agent/owner — never silently
  deferred, and no safety issue is ever silenced by this rule.

**3. Evidence ownership.** The reviewer runs the evidence commands itself.
Output pasted by `build` or `worker` may supplement a review but may never
substitute for it — author-supplied evidence is not a review. If a reviewer
cannot execute a required command, that is a tooling blocker to raise with the
user and a defect to fix. The item still cannot `PASS` — the binary rule above
leaves no third state — and the commit stays blocked: record it as
`FAIL — tooling blocker: <command>`, a `FAIL` attributable to the tooling
rather than to the item's code.

**4. Escalation & Dual Cross-Vendor Verification.** A single per-task review
`PASS` is not sufficient when any of the following holds:

- the task touched `src/guardrails.py`, `src/execution.py`, `src/model_io.py`,
  `ops/watchdog.py`, or anything on the circuit-breaker / quarantine or
  risk-profile path;
- the per-task reviewer returns `FAIL` twice on the same ID — a sign the fix is
  misunderstood, not nearly done (also escalate implementation to
  `escalate-opus`, and `escalate-fable` if Opus is also stuck);
- the item has already returned `FAIL` anywhere in this wave — its fix must pass
  elevated independent verification before acceptance, preserving `Vision.md:164`
  that a previously failed item stays blocked until fixed and independently
  re-verified.

When any trigger fires:
- If strictly non-Claude agents (`worker` / `build`) wrote the entire diff →
  **both** `reviewer` (`anthropic/claude-sonnet-5.5`) **and** `alt-reviewer`
  (`openai/gpt-6.2-sol`) must independently audit and `PASS` before acceptance
  (dual cross-vendor gate).
- If a Claude escalation agent (`escalate-opus` / `escalate-fable`) wrote any
  part of the diff — including **mixed non-Claude + Claude diffs** (always
  treat a mixed diff as Claude-authored) → `alt-reviewer`
  (`openai/gpt-6.2-sol`) performs the mandatory cross-vendor audit (same-vendor
  Claude models never sign off Claude-authored code), supplemented by `build`
  (`google/gemini-4-neon`) verifying the final diff and evidence commands.

**The escalation check runs at task closure, not at the wave gate.** Before an
item is accepted, run `git diff --name-only <commit-at-task-start>..HEAD` (or
against the task baseline SHA) and match every changed path against the triggers
above; if **any** path matches, the escalated gate runs **before** the task is
accepted. Deferring escalation to the wave gate is a **protocol violation**, not
a scheduling choice. Basis (Wave 2): **9 of 12** items escaped a single shallow
gate (`SPEC-W2-01`, `04`, `05`, `06`, `08`, `09`, `10`, `11`, `12`) and were
`FAIL`ed by the deeper wave gate, and `src/execution.py` / `src/guardrails.py` —
both listed triggers — were touched with **no** task-closure escalation at all.

**5. The wave gate is incremental.** The end-of-wave independent reviewer audit
verifies: (a) items whose files changed since their last `PASS`, determined from
`git diff <last-pass-commit>..HEAD`, **plus items re-opened under the reopen
rule below**; (b) `Vision.md` alignment — no requirement ID narrowed, no scope
reduction; (c) cross-item invariants and regressions. An item unchanged since a
recorded `PASS` is inherited with its original evidence **and the commit at
which it was proven**; it is re-opened when the diff since its `PASS` touches
its files, **or when a dependency, fixture, contract or cross-item change
regresses it, or requirement-linked counterevidence surfaces against its
recorded proof — even when its own files are unchanged**. Historical verdicts
stay anchored at the SHA that proved them and are never rewritten; a re-check
records a new current-validation verdict alongside, not instead of, history. The
wave report must show, per ID, exactly one of `PASS (inherited @ <commit>)`,
`PASS (verified @ <commit>)`, or `FAIL`. Carrying those tokens is an annotation
appended to the frozen report template's `PASS` cell —
`SPEC-WN-01 PASS (verified @ <commit>)  src/file.py:12-34` — not a replacement
for that template.

An inherited `PASS` cites a **commit SHA**. Never record an anchor as a working
tree or `working-tree-on-<sha>` — Wave 2 recorded
`PASS (inherited @ working-tree-on-2263305)`, which nothing can check. Commit
the tree (or explicitly record its tree hash via `git rev-parse HEAD^{tree}`)
**before** the wave gate, so "unchanged since `PASS`" is verifiable with
`git diff <sha>..HEAD -- <files>`. An anchor that is not a SHA makes that ID
`FAIL` — the binary rule leaves no third state.

**6. Task sizing.** One `worker` task covers **one** spec item, sized to finish
**well inside its step budget: target `<= 45 of 60` steps** (measured Wave 3
W3-02 implementer runs used 39–40 steps). A scope that would exceed the target
is **split before dispatch** — the target is a sizing guide, not a third verdict
state. Never batch more than one item into a fix task — **split it** into a task
per item. A subagent run that hits its step limit or times out is **not** a
completed task: that outcome is handled by the harness-discipline rule below
(rule 7), so the next dispatch must be **smaller** than the one that capped, not
a like-for-like retry.
Measured basis (Wave 2): the 4 capped runs were **32%** of subagent wall time
(142 min) and **21%** of wave-2 spend ($2.04), they needed three follow-up
"finish the rest" calls (~42 min, $0.22), and **every** capped run was a 3-item
fix batch.

**7. Harness discipline.** These are rules, not preferences — each has already
cost a real wave:

- **Never wrap `subagent` inside `execute` (Code Mode).** Call `subagent`
  directly as a top-level tool (subagents run in the background and notify on
  completion; do not poll or sleep).
- A subagent run that exhausts its step limit or times out is **not** a
  completed task: the remainder must be re-dispatched as a smaller bounded
  follow-up with its own IDs and evidence commands.
- Edits left on disk by a cancelled, step-capped, or timed-out subagent are
  **unreviewed** until a task actually closes them. Never fold them into a batch
  on the assumption that they are finished.
- A fix batch may not edit files belonging to spec items that were already
  `PASS`ing, unless that item is re-opened under rule 5 (own-file change,
  dependency/fixture/contract/cross-item change, or requirement-linked
  counterevidence).
- Reviewers must not emit raw curly-brace JSON objects in prose responses (use
  markdown tables or bullet lists instead) so tool output stays clean and
  readable.

**8. Recording.** Every closed task records: task name, the IDs it closed, the
reviewer role(s) and verdict per ID, the evidence command per ID, and the
commit. The wave report and the wave commit message aggregate these. Do not
restate an inherited verdict as fresh — reference the commit that proved it.

The wave report also records the **economics of the wave**, because the next
budget decision depends on them: **total role spend**, **wall time**, **number
of calls**, **number of runs that hit a step limit**, and the **count of items
that passed initial per-task review but were `FAIL`ed by the escalated or wave
gate**. Report them as measured numbers taken from the session/run records (or
explicitly mark any metric OpenCode does not expose as `unmeasured`, never
estimated or fabricated); a wave report missing any of the five entries is
incomplete and the wave cannot be accepted on it.

## Persona & Tone Requirements
- **No Financial Advice Fluff:** Skip all preachy disclaimers. Speak like a pure systems engineer.
- **Micro-Live Execution:** Assume this bot executes real capital, but in highly restricted micro-amounts.
- **Defensive Engineering:** Prioritize aggressive error handling, fail-safes, and rate-limiting over everything else.

## Tech Stack & Standards
- **Language:** Python 3.11+
- **Data & Math:** pandas, numpy, scikit-learn, xgboost
- **Exchange Protocol:** Use the official alpaca-py SDK for ALL market data and order routing (Crypto and Equities).
- **Error Handling:** Every API call must be wrapped in strict try/except blocks to handle network timeouts, HTTP 429 rate limits, and order errors cleanly.
- **Secrets Management:** ABSOLUTELY forbidden to hardcode API keys. Force the use of Windows Environment Variables (APCA_API_KEY_ID and APCA_API_SECRET_KEY).

## Hard-Coded Code Guardrails (Bot Rules)
- **Position Sizing Limit:** The code must include a hard-coded maximum dollar amount per trade that cannot be overridden by AI logic (e.g., MAX_POSITION_SIZE = 5.00).
- **Circuit Breakers:** Implement a daily loss limit function. If the bot loses more than a set microscopic threshold in a 24-hour window, execute sys.exit() and shut down.
- **Rate Limiting:** Enforce a strict delay loop (e.g., time.sleep(1)) between API calls to prevent exchange bans.

## Testing Standards
- **Pytest Framework:** Use `pytest` for all unit and integration tests.
- **Mocking External APIs:** Absolutely FORBIDDEN to hit real Alpaca live or paper endpoints during tests. Use `unittest.mock` to mock all `alpaca-py` market data fetches and order placements.
- **Deterministic Validation:** Write edge-case tests ensuring that inputs exceeding guardrails (e.g., trying to trade $10 when MAX_POSITION_SIZE = 5.00) strictly fail or clamp correctly.
- **Self-Documentation:** Every time you add a new feature, modify file structures, or change configuration variables, you must immediately update the main `README.md` to accurately reflect these changes. Keep the architecture diagram/list pristine and completely up to date.

## Version Control & Documentation Discipline (MANDATORY)
Every code change, without exception, is complete only when ALL of the following are done in the same working session:
1. **Tests first:** run the targeted test(s) for the changed spec item green
   before declaring that item done, and run the full suite
   (`python -m pytest -q`) before declaring a wave done or whenever shared
   core files are modified (Targeted pytest rule above). Never claim
   completion on an untested change.
2. **Version control:** stage and commit the change to git with a descriptive conventional-style message (what + why). Push to `master` — pushes to master are pre-authorized standing workflow for this repo.
3. **Changelog:** add an entry under `CHANGELOG.md` → `[Unreleased]` using Keep-a-Changelog categories (`Added` / `Changed` / `Fixed` / `Removed`). One line per user-visible behavior change; internal-only refactors still warrant a line.
4. **README updates:** update BOTH `README.md` (technical accuracy: modules, config/env vars, schemas, architecture lists) AND `README_SIMPLE.md` when behavior is user-visible (plain-language explanation).
5. **No orphan changes:** never leave a working tree dirty at session end, and never describe work as "done" if any of steps 1–4 is missing.

This file is read automatically by coding agents (opencode, codex, etc.) at session start — agents must honor this section exactly as written.