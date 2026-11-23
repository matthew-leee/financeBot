# Per-Item Dispatch Contract — TEMPLATE

**Purpose.** One completed copy of this contract per spec item is required
**before** that item is dispatched. It is the handoff between the primary agent
(`build` / `plan`) who splits the work, the builder who implements it and the
reviewer who scores it.
Rules of the game live in
[specs/ACCEPTANCE-PROTOCOL.md](ACCEPTANCE-PROTOCOL.md); the 73-ID state map
lives in [specs/ACCEPTANCE-COVERAGE.md](ACCEPTANCE-COVERAGE.md).

**How to use.** Copy this file (or its sections) into the dispatch brief and
fill every field. Mark genuinely unknown values `unknown — not captured`;
never fabricate a command, threshold, hash or provenance field. **Designating
is not fabricating:** the primary agent (`build` / `plan`) normally closes a
gap by *designating*
concrete planned test IDs and exact commands, and by selecting reproducible
methods and output schemas, within the already approved requirements — label
such entries `PLANNED` until they have actually been run. Fabrication means a
fake execution record, result, provenance field or threshold, or an unapproved
quality cut — never the act of writing the plan down. An unfilled
Required field, or a missing/ambiguous evidence command, makes the item
`FAIL — blocked: missing evidence contract` — it is not dispatchable until the
gap is closed. This template is usable standalone: it does not assume any
particular wave, module or tooling beyond `pytest` and `git`.

---

## 0. Identity (Required)

| Field | Value |
|---|---|
| Item ID | `SPEC-W<N>-<NN>` |
| Wave / spec file / section | `specs/WAVE-<N>-<slug>.md` → `<heading>` |
| Requirement IDs (Vision) | `FBOT-<n>(<sub-clause>)` / `RD-<n>` |
| Baseline anchor | commit SHA, **or** tree SHA + complete manifest (including untracked paths) |
| Builder / reviewer | role names as configured in `AGENTS.md` |
| Prior verdicts on this item | none, or `FAIL` history + round counter used (counters persist across sessions/branches) |

## 1. Scope (Required)

- **In scope:** the behavior this item delivers, with `file:line` anchors,
  signatures, schemas and formulas (as in the wave spec section).
- **Non-goals:** explicitly excluded behavior, so a late-discovered gap can be
  classified honestly as in-scope defect vs out-of-scope enhancement.
- **Dependencies / `blocked_by`:** upstream items, fixtures, captured external
  data, shared core files.
- **Trust boundary & caller model:** who mints/validates data, every caller
  (including alternate public entry points, retries and test-only paths), and
  which inputs each caller is allowed to trust. State what must fail closed.

## 2. Invariants → acceptance (Required, paired)

For **every** invariant, give both sides:

| # | Invariant | Positive: valid-input acceptance | Negative/adversarial: refusal |
|---|---|---|---|
| I1 | `<invariant>` | what must work on valid input (alias acceptance, happy path) | what must be refused (tamper/mutation, missing input, second-caller bypass, retry path, silent fallback) |

Paired example expectations for evidence-bound identity work: a genuine valid
input (e.g. a valid issuer alias) is accepted **and** tampered evidence (e.g. a
`dataclasses.replace`-style mutation of a trusted evidence structure) is
rejected. Both halves are required. These examples do not decide current code
design and do not declare any current finding out of scope.

## 3. Evidence (Required, per ID)

| ID | Exact targeted evidence command | Expected assertion / artifact |
|---|---|---|
| `SPEC-W<N>-<NN>` | e.g. `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest tests/<file>.py::<test_id> -q -p no:cacheprovider` | test id + assertion, or produced file/report path and its expected content |

- Commands are **targeted** per item (never the full suite as a per-item
  default; wave-level commands belong to the end-of-wave gate).
- Research evidence is accepted on a **predeclared method, output schema and
  checks** — never on preordained positive findings or an unmeasured outcome
  claim. Unknown research *results* are simply recorded when measured; a
  required unknown *scope or permission* is `FAIL — blocked` pending an owner
  decision.
- Offline unit/integration/regression evidence is mocked/fixture-based; tests
  never call live or paper external APIs.
- **Provenance** (for any externally captured data used as evidence), as
  applicable: raw capture, issuer + series binding, source URL, retrieved UTC,
  acquisition method, session, hash, extraction transform, version, reviewer
  check, limitations. Synthetic fixtures must say so and are never authenticity
  evidence. Authenticity and byte integrity are recorded separately.

## 4. Reviewer, escalation and budgets (Required)

- **Reviewer scope:** the IDs of this item only (at most two IDs per
  independent per-task reviewer call: `reviewer` for non-Claude diffs,
  `alt-reviewer` whenever Claude authored the diff; `GPT-6.1 Terra` banned),
  the spec section, the diff from the task's baseline anchor, and the evidence
  commands above. The reviewer runs the commands and its own requirement-linked
  probes on public alternate paths; author-supplied output is not evidence.
- **Escalation & dual cross-vendor triggers (checked at task closure, not
  deferred):** risk-path files (`AGENTS.md` rule 4 list), previously-`FAIL`ed
  items, or two `FAIL`s on the same ID → dual cross-vendor verification
  (`reviewer` + `alt-reviewer` for strictly non-Claude diffs; `alt-reviewer`
  plus `build` verification for Claude-authored or mixed diffs) before
  acceptance, and implementation escalation to `escalate-opus` /
  `escalate-fable` on repeated failures.
- **Budgets:** OpenCode v2 role settings per `AGENTS.md` (`worker` step cap 60,
  sizing target `<= 45`; `reviewer` / `alt-reviewer` 40 steps; `escalate-opus` /
  `escalate-fable` 60 steps). Product intelligence budget `$0.50/day`
  (FBOT-05) is separate and untouched. Round cap: three regular fix↔audit
  rounds, plus only an explicit, bounded owner-authorized exception (granted
  by the owner only — never by the primary agent).
- **Scope discipline:** newly found in-scope safety/correctness/fail-open/
  regression defects block; only genuine out-of-scope enhancements go to the
  backlog; scope disputes go to the primary agent (`build`) with a requirement
  mapping.

## 5. Definition of done (Required)

- [ ] Every invariant's positive and negative evidence executed and recorded.
- [ ] Verdict per ID is `PASS` or `FAIL` with `file:line`/test-id evidence and
      the command output the reviewer produced itself.
- [ ] Anchor recorded as a commit SHA (or tree SHA + complete manifest).
- [ ] `README.md`/`README_SIMPLE.md`/`CHANGELOG.md` updated where behavior or
      docs changed; coverage row's recorded state updated.
- [ ] Unresolved questions listed below (or "none").

## 6. Unresolved questions / open owner decisions

- `…` or "none". Anything blocking stays explicit here; it is never silently
  dropped and never converted into a `PASS` condition. Only genuinely required
  unknown **scope or permission** belongs here as an owner question; an unknown
  **measurement output** discovered during the task is recorded as a finding,
  not parked here as a deadlock.