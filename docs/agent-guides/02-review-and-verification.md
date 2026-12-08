# 02 — Reviewer Gates, Escalation & Harness Discipline (Lean Review Protocol)

Read this before dispatching any task, accepting any `SPEC-*` item, or running
a wave gate in `/root/financeBot`.

All roles are defined by configured Paseo/OpenCode profiles in
`/root/.config/opencode/opencode.jsonc` and follow
`/root/.config/opencode/AGENTS.md`. This guide uses role-based references only
— never hardcoded active/routing/reviewer/worker model names. The permanent
banned-model list (`BANNED_MODELS` in `config.py`, `src/llm/router.py`,
`src/system1/client.py`) is recorded in `Decisions.md` `D-033` and applies in
every role, catalog, config, and benchmark.

## End-of-Wave Reviewer Audit Gate

When the configured implementer profile finishes a wave **and** the targeted
plus offline suite is green, the independent cross-vendor read-only reviewer
(different vendor from the implementer; read-only mode, shell access enabled
to run targeted evidence commands) MUST audit the working tree / diff **item
by item** against `specs/WAVE-<N>-<slug>.md` **and** `Vision.md`:

- Score every `SPEC-W<N>-*` item **`PASS`** or **`FAIL`**. There is no third
  state; `UNVERIFIED`, `PARTIAL`, `N/A` and "follow-up" all count as `FAIL`.
- Every `PASS` needs `file:line` evidence (or the exact test id + assertion
  that proves it) and the command that produced it.
- Every `FAIL` needs the gap, the offending `file:line`, and the minimum
  change that would clear it.
- The reviewer also re-checks `Vision.md` alignment: requirement IDs not
  silently narrowed, no scope reduction, no performance/readiness claim
  without replay or paper evidence.

**Any `FAIL`, stub, silent fallback, or unverified item blocks committing the
wave and blocks advancing to `Wave N+1` until it is fixed and re-verified by
the independent cross-vendor reviewer.** The primary architect/orchestrator
may not waive the gate, accept "will fix later", commit a
partially-verified wave, or start `Wave N+1` work alongside it. A wave whose
spec does not yet exist cannot be accepted at all.

The reviewer's report is attached to the wave's commit message / handoff note
in this shape:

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
change or by requirement-linked counterevidence — even when its own files
did not change**, plus `Vision.md` alignment and cross-item regressions; an
item unchanged since its `PASS` and not re-opened is inherited with its
original evidence and the commit that proved it. Historical verdicts stay
anchored at their original recorded SHA and are never rewritten by a later
re-check. The reviewer has read-only shell access and **must execute the
evidence commands itself** — pasted output from the implementer or
orchestrator is not evidence.

## Per-Task Reviewer Gate

### 1. Tiers

All roles are defined in `/root/.config/opencode/opencode.jsonc` and follow
`/root/.config/opencode/AGENTS.md`:

- **Primary architect/orchestrator profile:** owns Vision alignment, per-item
  dispatch contracts, small/ordinary edits, Git commits, and owner
  questions. **It never self-certifies any `SPEC-*` item** — every spec-item
  closure still requires independent cross-vendor review before commit.
- **Configured implementer profile:** handles bounded per-item
  implementation, tests, refactors, and docs (corresponds to `Vision.md`'s
  `implementer` role). Cannot commit, spawn subagents, or ask the user.
- **Independent cross-vendor read-only reviewer** (different vendor from the
  implementer; read-only mode; shell access enabled only to run targeted
  evidence commands): the sole independent per-task and wave reviewer
  (`D-032`).
- **Retired secondary reviewer (`D-032`):** must not be invoked. If an item
  fails review twice, stop and escalate to the owner (see Escalation).
- **Banned models:** never use any model on the permanent banned-model list
  (`BANNED_MODELS`, `Decisions.md` `D-033`) in any role.

The reviewer holds read-only shell access to execute evidence commands; any
file-mutating shell command is a protocol violation and its result is
discarded, not an accepted change. The reviewer verifies; it does not fix.

### 2. Per-task closure contract

For every implementation task the primary architect/orchestrator must,
before accepting it:

- State the spec item IDs the task closes and the **exact targeted evidence
  command per ID**, taken from the item's own `### PASS evidence` block in
  `specs/WAVE-<N>-<slug>.md` where one exists (or its dispatch contract
  where one applies). A task that names no spec item is out of scope under
  "No spec, no code". Wave-level `### PASS evidence` blocks hold
  **wave-gate** commands — whole-suite or multi-item checks run at the
  end-of-wave gate only. They are never the per-item default and never stand
  in for an item's targeted command. If an item's targeted evidence command
  or expected outcome is missing or ambiguous, that item is
  `FAIL — blocked: missing evidence contract` — never invent a command,
  threshold or expected value to fill the gap.
- Dispatch the independent cross-vendor read-only reviewer with a brief
  scoped to **those IDs only**: the spec section for those IDs,
  `git diff <commit-at-task-start>..HEAD` (or the working-tree diff from the
  baseline commit), the touched files, and the evidence commands. Never hand
  a per-task audit the whole wave.
- **Pragmatic adversarial check (`D-032`):** For every stated invariant, the
  reviewer verifies the `file:line` that enforces it, checks realistic
  alternate call paths, and hunts silent fallbacks (e.g. fabricating a
  bid/ask, quote, timestamp, or default when real input is missing).
  **Blocking bar:** `FAIL` strictly on real **safety, money/budget,
  leakage, fail-open, regression, or spec-contract** defects. Do **not**
  `FAIL` on synthetic adversarial fuzz probes with no real trading impact.
- **Mandatory Live Entrypoint Wiring Check (`AGENTS.md` Rule #10, "No
  Unplugged Code"):** for any runtime feature/connector/strategy, the
  reviewer must grep the active live callers (`run_bot.py`, `ops/`,
  `deploy/*.service`) to confirm the new code is actually invoked from a
  production entrypoint, with zero unplugged modules and zero hardcoded
  `None`/`0`/`[]` live hooks.
- The verdict is `PASS` or `FAIL` **per ID**, each with `file:line` evidence
  and the output of the evidence command the reviewer ran itself.
- On a first `FAIL`, the implementer fixes **only the named gaps**, then the
  reviewer re-checks **the failed IDs plus every ID affected or re-opened by
  the fix** — a dependency, fixture, contract or cross-item change inside
  the fix, or requirement-linked counterevidence, re-opens an inherited ID
  even when its own files did not change. Already-`PASS`ed IDs that are not
  re-opened are inherited, not re-audited; historical verdicts stay anchored
  at their original recorded SHA.
- A task is not "done" and may not be committed while any of its IDs is
  `FAIL`.
- **Targeted pytest rule.** Inside per-item implementer and per-task
  reviewer runs, run ONLY the targeted test file(s) for that item. When an
  external connector/pipeline changes, also run the matching
  `@pytest.mark.live_data` real-internet read-only suite. The full offline
  suite runs before the End-of-Wave gate (or when shared core files are
  modified).
- **Commit-per-item rule.** Commit each spec item immediately after the
  reviewer returns `PASS`, so every closed item gets an immutable commit SHA
  anchor right away.
- **Hard 2-fail stopping & owner-escalation rule (`D-032`).** If a spec item
  returns `FAIL` **twice** (2 review failures), **stop the task immediately
  and escalate to the owner** with the concrete findings and options. Do not
  automatically launch a 3rd round or a second reviewer; further rounds
  require explicit owner authorization. Counters are durable across
  sessions/branches. Real **in-scope** safety, money/budget, leakage,
  fail-open, or regression defects always block; genuine out-of-scope
  enhancements and synthetic fuzz probes do not block.

### 3. Evidence ownership

The reviewer runs the evidence commands itself. Output pasted by the
implementer or orchestrator may supplement a review but may never substitute
for it — author-supplied evidence is not a review. If a reviewer cannot
execute a required command, that is a tooling blocker to raise with the user
and a defect to fix. The item still cannot `PASS` — the binary rule above
leaves no third state — and the commit stays blocked: record it as
`FAIL — tooling blocker: <command>`, a `FAIL` attributable to the tooling
rather than to the item's code.

### 4. Escalation Policy (`D-032`: Stop on 2nd `FAIL`, No Second Reviewer)

Per owner decision `D-032`:

- **Single independent reviewer only:** the independent cross-vendor
  read-only reviewer is the sole independent audit gate for per-task and wave
  closure. **Do not invoke the retired secondary reviewer.**
- **Normal Round-1 fix flow:** When the reviewer returns a first `FAIL`, the
  implementer fixes the named gaps and the reviewer re-audits. A clean
  Round-2 `PASS` closes and accepts the item immediately.
- **2-fail stop & escalate to owner:** If the reviewer returns `FAIL` **a
  second time** on the same spec item (2 failures total), **stop the task
  immediately and escalate to the owner** with the exact remaining gaps,
  `file:line` evidence, and concrete options. Do not burn further rounds or
  spin up a second reviewer without owner direction.
- **High-risk path awareness:** When a task touches live-capital / execution
  risk-path files (`src/guardrails.py`, `src/execution.py`,
  `src/model_io.py`, `ops/watchdog.py`, or the circuit-breaker / risk-profile
  path), explicitly note those paths in the reviewer brief and run the
  targeted tests plus relevant core regression checks before acceptance —
  still audited by the single independent reviewer, escalating directly to
  the owner if anything fails twice or raises a safety doubt.

### 5. The wave gate is incremental

The end-of-wave independent reviewer audit verifies: (a) items whose files
changed since their last `PASS`, determined from
`git diff <last-pass-commit>..HEAD`, **plus items re-opened under the reopen
rule below**; (b) `Vision.md` alignment — no requirement ID narrowed, no
scope reduction; (c) cross-item invariants and regressions. An item unchanged
since a recorded `PASS` is inherited with its original evidence **and the
commit at which it was proven**; it is re-opened when the diff since its
`PASS` touches its files, **or when a dependency, fixture, contract or
cross-item change regresses it, or requirement-linked counterevidence
surfaces against its recorded proof — even when its own files are
unchanged**. Historical verdicts stay anchored at the SHA that proved them
and are never rewritten; a re-check records a new current-validation
verdict alongside, not instead of, history. The wave report must show, per
ID, exactly one of `PASS (inherited @ <commit>)`,
`PASS (verified @ <commit>)`, or `FAIL`.

An inherited `PASS` cites a **commit SHA**. Never record an anchor as a
working tree or `working-tree-on-<sha>`. Commit the tree (or explicitly
record its tree hash via `git rev-parse HEAD^{tree}`) **before** the wave
gate, so "unchanged since `PASS`" is verifiable with
`git diff <sha>..HEAD -- <files>`. An anchor that is not a SHA makes that ID
`FAIL` — the binary rule leaves no third state.

### 6. Harness discipline

These are rules, not preferences:

- **Never wrap `subagent` inside `execute` (Code Mode).** Call `subagent`
  directly as a top-level tool (subagents run in the background and notify
  on completion; do not poll or sleep).
- A subagent run that exhausts its step limit or times out is **not** a
  completed task: the remainder must be re-dispatched as a smaller bounded
  follow-up with its own IDs and evidence commands.
- Edits left on disk by a cancelled, step-capped, or timed-out subagent are
  **unreviewed** until a task actually closes them. Never fold them into a
  batch on the assumption that they are finished.
- A fix batch may not edit files belonging to spec items that were already
  `PASS`ing, unless that item is re-opened under §5 (own-file change,
  dependency/fixture/contract/cross-item change, or requirement-linked
  counterevidence).
- Reviewers must not emit raw curly-brace JSON objects in prose responses
  (use markdown tables or bullet lists instead) so tool output stays clean
  and readable.

### 7. Recording

Every closed task records: task name, the IDs it closed, the reviewer role
and verdict per ID, the evidence command per ID, and the commit. The wave
report and the wave commit message aggregate these. Do not restate an
inherited verdict as fresh — reference the commit that proved it.
