# Acceptance Protocol — one rulebook for every spec item (73 IDs, 6 waves)

**Plain language first.** This is the rulebook that decides when work on
financeBot may be called *accepted*. It applies to every numbered spec item in
the six wave specs — all **73** of them — and to every item added later. The
short version:

- **Two verdicts only:** `PASS` or `FAIL`. "Blocked" is still a `FAIL` with a
  reason. Nothing is ever "kind of done".
- **Proof, not green tests.** A passing test run is never enough. The person
  who did not write the code runs the proof commands themselves, plus their own
  probes on paths the builder never showed.
- **Say it before you build it.** An item is dispatched only with a completed
  contract ([specs/ACCEPTANCE-TEMPLATE.md](ACCEPTANCE-TEMPLATE.md)): what is in
  scope, what must be refused, and the exact command that proves each part.
  No command, no dispatch; never fabricate a command or a threshold to fill a
  gap. Designating planned test IDs, commands and methods is normal planning,
  not fabrication (§3).
- **Real evidence, honestly labelled.** Mocked tests prove behavior; captured
  public data proves facts — and only when its origin, binding, capture time and
  hash are recorded. A URL or a "sec.gov" label alone proves nothing.
- **Stop after two failures and escalate to the owner (`D-032`).** Single
  independent reviewer (`the independent cross-vendor read-only reviewer profile`; no `alt-reviewer`). If an item
  returns `FAIL` twice, stop the task immediately and escalate to the owner.
  Counters carry across sessions and branches; stopped work stays `FAIL` until
  the owner decides.

**Authority.** [Vision.md](../Vision.md) is the destination contract and is
**unchanged** by this protocol; nothing here narrows any `FBOT-*`/`RD-*`
requirement. `AGENTS.md` holds the working mechanics (roles, gates, budgets);
where this protocol and `AGENTS.md` both speak, they are kept consistent and
neither relaxes the other.

**Companions:**

| Doc | Role |
|---|---|
| [specs/ACCEPTANCE-TEMPLATE.md](ACCEPTANCE-TEMPLATE.md) | Per-item dispatch contract — must be completed before an item is dispatched |
| [specs/ACCEPTANCE-COVERAGE.md](ACCEPTANCE-COVERAGE.md) | The 73-ID inventory: item → spec section → recorded state → exact targeted evidence/gap → before-dispatch requirement |

## 1. Scope of inheritance

- Every current and future spec item across the six waves inherits this
  protocol: W1 = 14 items, W2 = 12, W3 = 12, W4 = 11, W5 = 11, W6 = 13 (73
  total), inventoried per ID in
  [specs/ACCEPTANCE-COVERAGE.md](ACCEPTANCE-COVERAGE.md). The wave specs keep
  their own exact anchors, formulas and per-item criteria.
- **Historic acceptance stands.** The accepted criteria and recorded evidence
  for Wave 1, Wave 2 and `SPEC-W3-01` are not rewritten, re-scored or
  retro-fitted by this protocol.
- **Reopen rule.** An accepted item's *current validation* reopens when a later
  dependency, fixture, contract or cross-item change regresses it — even when
  the item's own files did not change — **or when requirement-linked
  counterevidence surfaces against its recorded proof** (a reviewer probe or
  new evidence contradicting the requirement-linked evidence that earned the
  `PASS`). Historical records stay exactly as written at their original
  recorded SHA — verdicts are never rewritten; the reopened item must be
  re-verified to be `PASS` again for current validation.
- **Inventory is not proof.** A row in the coverage table is a map, not
  evidence that anything is complete or accepted.

## 2. Verdicts

- Exactly two states: `PASS` and `FAIL`. `UNVERIFIED`, `PARTIAL`, `N/A`,
  "follow-up" and "will fix later" are all `FAIL`.
- `FAIL — blocked:<reason>` is a descriptive `FAIL`: the reason is recorded,
  the verdict is still `FAIL`, and it is never a third accepted state and never
  a waiver.
- A green build, a green test run, or a builder's own report never marks an
  item `PASS`. Only an independent reviewer's scored evidence does
  (`AGENTS.md` per-task and wave gates).

## 3. Before dispatch: the completed contract

No future item is dispatched without a **completed**
[specs/ACCEPTANCE-TEMPLATE.md](ACCEPTANCE-TEMPLATE.md) contract for that item,
covering: scope and non-goals; dependencies and the baseline SHA (commit, or
tree + complete manifest including untracked paths); trust boundary and caller
model; each invariant paired with (a) positive valid-input acceptance and (b)
negative/adversarial refusal; the **exact per-ID targeted evidence command**
plus its expected assertion/artifact; provenance, assumptions and permissions;
reviewer routing, escalation triggers and budgets; definition of done; and open
questions.

If an item's targeted evidence command or expected outcome is missing or
ambiguous, the item is `FAIL — blocked: missing evidence contract`. Commands,
thresholds and expected values are **never fabricated** to fill a gap — the gap
is reported and routed.

**Designation is not fabrication.** Closing an evidence-contract gap is
routine planning work: the primary agent (`build` / `plan`) **may** designate
concrete planned test IDs and exact commands, and select reproducible methods
and output schemas, within the already approved requirements. Such entries carry
the label `PLANNED` until they have actually been run. "Never fabricated"
forbids fake execution records, fake results, fake provenance, invented
thresholds and unapproved quality cuts — it does not forbid designing the plan.

## 4. Evidence standard

- **Offline tests always.** Unit/integration/regression tests are mocked or
  fixture-based and never call live or paper external APIs.
- **Captured data ≠ test doubles.** Externally captured public data (a real SEC
  filing index, a real vendor response) is evidence of an external fact;
  synthetic fixtures and test doubles prove code behavior only. Neither
  substitutes for the other, and a synthetic example must be labelled as one.
- **A label is not authenticity.** A URL, a file hash, or the string "sec.gov"
  in a field does not by itself make data authentic.
- **Provenance, as applicable:** raw capture, issuer + series binding, source
  URL, retrieved UTC, acquisition method, session, hash, extraction transform,
  version, reviewer check, and limitations. Fields explicitly unknown are
  recorded as unknown — never invented. Capture plus recorded provenance
  **supports** the evidence, subject to source check — metadata alone never
  proves the underlying facts.
- **Authenticity and byte integrity are separate checks:** "this data really
  came from the claimed source" and "these bytes have not changed since
  capture" each need their own evidence.
- **Public read-only research stays permitted.** Ordinary read-only public
  research outside the test suite is not forbidden. Nothing here grants new
  metered services, credentials, live accounts, venue access, or order
  activity.
- **Research acceptance is method-based.** A research item is accepted on a
  predeclared method, output schema and checks — never on preordained positive
  findings and never on an unmeasured outcome claim. When the method contract
  is complete, an unknown research *result* is not an owner question: it is
  simply recorded when measured. A genuinely required unknown *scope or
  permission* is `FAIL — blocked` pending an owner decision; measurement
  outputs discovered during the task are recorded as findings, not routed as
  permission questions.
- **Live smoke checks** that are separately approved stay clearly labelled and
  outside the automated suite.
- **Paired acceptance examples (both sides required).** For evidence-bound
  identity work the pair is: *valid-input acceptance* — a genuine input (for
  example a valid issuer alias) is accepted — **and** *tamper rejection* —
  mutated or substituted evidence (for example a `dataclasses.replace`-style
  edit of a trusted evidence structure) is refused. These paired examples
  define what future acceptance evidence must show. They do **not** decide the
  current CIK/evidence design in `src/intel/ontology.py`, and they do **not**
  declare the open W3-02 findings out of scope.

## 5. Review independence, defects and scope

- The reviewer **executes the evidence commands itself** and adds its own
  requirement-linked probes on public alternate call paths. The builder may
  author tests but can never self-certify.
- Single independent cross-vendor verification (`reviewer` — `the independent cross-vendor read-only reviewer profile`,
  read-only; no `alt-reviewer` per `D-032`) is the required gate before
  acceptance.
- A genuinely newly discovered **in-scope** real safety, money/budget, leakage,
  fail-open, regression, or spec-contract defect **blocks** the affected item —
  even when found late in a review. Synthetic adversarial fuzz probes with no
  real trading impact (`D-032`) and genuine **out-of-scope enhancements** do
  not block.
- **Re-check scope after a fix.** A fix round re-checks the failed IDs **plus**
  every ID affected or re-opened by the fix (dependency, fixture, contract or
  cross-item changes, or requirement-linked counterevidence) — never the
  failed IDs in isolation from what the fix touched. Historical verdicts at
  their original recorded SHA stay unchanged.
- A scope dispute is routed to the primary agent (`build`) with an explicit
  requirement mapping (`Vision.md` ID → spec item → observed behavior). Only the
  owner changes goals, permissions or budget scopes. A reviewer or builder
  cannot suppress an existing defect or unilaterally relax acceptance.
- An out-of-scope defect may require a routed, blocking dependency escalation;
  it is never silently deferred.

## 6. Rounds, counters and paused work

- **2-fail stopping & owner-escalation rule (`D-032`):** If a spec item returns
  `FAIL` **twice** (2 review failures), stop work on that item immediately and
  escalate to the owner; no `alt-reviewer` and no automatic extra round without
  explicit owner authorization. Failure counters **persist across sessions and
  branches**.
- **`SPEC-W3-02` is exhausted:** its rounds are spent (recorded: 4 audits,
  every one `FAIL`), no further fix round is authorized without an explicit
  owner decision, and its two open defects and the paused owner question stay
  open. Its verdict remains `FAIL` — not accepted, not deployable. Recorded
  state per ID lives in
  [specs/ACCEPTANCE-COVERAGE.md](ACCEPTANCE-COVERAGE.md).

## 7. Commands: targeted per item, full suite at the gate

- Per-item work runs **only the targeted evidence test(s)** for that item
  (`AGENTS.md` targeted-pytest rule). The per-item evidence command comes from
  the completed contract / coverage row, never from a wave-level block.
- Wave-level `PASS` commands (whole-suite or multi-item commands) belong to
  the **end-of-wave gate only**; they are never the per-item default.
- The existing shared-core / full-suite triggers are retained: the full
  `pytest -q` suite runs at the end-of-wave gate and whenever shared core files
  are modified.
- This protocol document performs no code acceptance and no wave gate by
  itself; it defines how those gates record their verdicts.

## 8. Anchors, preservation snapshots and budgets

- **Immutable review anchor:** a commit SHA, or a tree hash **plus a complete
  manifest that includes untracked paths**. A working-tree label is not an
  anchor.
- **Normal acceptance commits happen only after the gates pass.**
- **Narrow preservation exception (owner-authorized, current instance only):**
  the preservation snapshot of failed W3-02 work is allowed only on the isolated
  branch `w3-02-ontology-blocked`, at the current P1 snapshot commit. It is not
  a general ability to checkpoint arbitrary failed items into `master`, and it
  sets no precedent.
- A snapshot grants **no wave advance and no deploy authority**. Preserved
  failed work stays `FAIL`.
- All original files and the paused source session stay untouched. A clean
  isolated branch does **not** imply the main tree is clean — that is checked
  separately.
- **Budgets:** the product intelligence budget (owner-configured in
  `/etc/financebot.env`, default `$2.00/day` System 2, FBOT-05, `SPEC-W7-07b`)
  is separate from agent/role run budgets. Review follows the lean review
  protocol in `docs/agent-guides/02-review-and-verification.md` (no retired
  60/45-step sizing rule; roles are configured profile references, never
  hardcoded model names).
  Recorded historical figures such as "40 steps" from the Pi-era W3-02 source
  session are **measured consumption**, not cap settings; that session recorded
  0 step-limit stops. No diagnosis beyond the recorded numbers is inferred here.

## 9. Where things live

| Concern | Doc |
|---|---|
| Destination, requirement IDs, definition of done | [Vision.md](../Vision.md) |
| Roles, gates, budgets, targeted-pytest and commit mechanics | [AGENTS.md](../AGENTS.md) |
| Wave specs (per-item anchors, formulas, criteria) | `specs/WAVE-<N>-<slug>.md` |
| Per-item dispatch contract | [specs/ACCEPTANCE-TEMPLATE.md](ACCEPTANCE-TEMPLATE.md) |
| 73-ID inventory (state + evidence/gap per item) | [specs/ACCEPTANCE-COVERAGE.md](ACCEPTANCE-COVERAGE.md) |
| Blocked-W3-02 preservation snapshot record | `artifacts/research/W3-02-blocked-preservation.md` |