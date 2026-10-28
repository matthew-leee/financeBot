# 2026-10-28 — Acceptance Protocol Plan (USER-APPROVED design record)

Final goal: production-ready financeBot preserving full `/root/financeBot/Vision.md`
`FBOT-01`..`FBOT-09` and `RD-01`..`RD-08`. This plan is a **record of an
already user-approved design**, approved in chat by the owner
(`PI_SESSION_ID 01a18096-0e07-709c-ae5c-95624b3879ed`, owner: *"Yes go ahead"*,
*"Created"*, *"Try again, topped up"*). **No new design-approval gate is needed
to execute it.** Worktree: `/root/financeBot-worktrees/w3-02-ontology-blocked`
(branch `w3-02-ontology-blocked` @ `015036b5f207c842387087a033dc284dcb8f3c00`).

## Ground rules (binding on every task)

- **Vision unchanged / full goal.** `Vision.md` (`FBOT-01`..`09`, `RD-01`..`08`)
  is untouched by this plan; no requirement narrowing.
- **W3-02 stays `FAIL`.** The recorded `BLOCKED` reason is a `FAIL`, not a third
  acceptance state (`UNVERIFIED`/`PARTIAL`/`N/A` all count `FAIL` per
  `AGENTS.md`). Known latest two FAILs (source session entry `75cdc01f` @
  2026-10-28T06:30:11.822Z): (1) `dataclasses.replace` evidence tampering —
  trusted evidence remains mutable and is accepted by `build_ontology`;
  (2) valid `PSQH` alias rejection — the captured-identity path rejects a valid
  issuer alias. Paused owner question `26644941` @ 2026-10-28T06:30:29.787Z is
  unanswered. No `W3-03`..`W3-12`, no Wave 4 advance.
- **Narrow WIP checkpoint exception (owner-authorized, explicit):** a checkpoint
  of failed W3-02 work is permitted **only** on the isolated branch
  `w3-02-ontology-blocked`, as a preservation snapshot. It is not an acceptance,
  not a merge, and not precedent for committing unreviewed work elsewhere.
- **New defects block.** Any newly found in-scope security, correctness or
  regression defect **BLOCKS** the affected item; it is not auto-backlogged.
  Only genuine out-of-scope enhancements may go to a backlog.
- **Reviewer independence.** The reviewer executes the evidence commands
  itself; pasted implementer output is not evidence.
- **Fixtures ≠ authenticity.** Fixture-based tests prove behavior; they are not
  proof of external data authenticity.
- **Offline tests.** The suite never calls live/paper external APIs. Separately
  permitted **read-only public evidence acquisition** is distinct, labelled, and
  never part of the test suite.
- **Model/config unchanged.** Implementer role step cap stays 150 (measured 0
  step-limit stops); no model, prompt-template or config changes in this plan.
- **Originals untouched.** `/root/financeBot`, `/root/pi-projects/pi-workflow-tools`
  and `/root/.pi` configs/session files are read-only here; all writes go to the
  existing worktree or `/tmp`.
- **History preserved.** Completed W1 (`SPEC-W1-01`..`14`), W2
  (`SPEC-W2-01`..`12`) and W3-01 criteria/acceptance history are unchanged;
  future per-item dispatch requires a completed per-item contract
  (spec section + exact per-ID evidence command). Status gaps stay explicit.

**Snapshot record vs ongoing branch (read this before trusting a hash).** The
P1 preservation snapshot is the immutable record at commit
`2773981ed2731a6eb97293f74d4850ba380722eb` (tree
`284d481d425c25f5da9b7e9c7ff3762f5a372b49`). The branch is not frozen there:
it continues to receive the docs-only P2/P2A/P2B work, so the snapshot record
describes the tree at capture time, not the branch tip. The P1 manifest's
13-file byte hashes likewise describe the capture state *before* the later
docs-only changes to `CHANGELOG.md` / `README.md` / `README_SIMPLE.md` /
`Decisions.md` (see `artifacts/research/W3-02-blocked-preservation.md`).

## Preflight conflicts and rulings

| # | Conflict | Ruling |
|---|---|---|
| 1 | "Record the snapshot" vs "no commit/stage by implementer" | Implementer copies bytes and documents hashes; **architect** fills the snapshot commit/tree via `git` later. No self-referential invented hash. |
| 2 | Byte-copy of untracked WIP vs "no staging" | Explicit `cp` of the 13 named paths only; nothing staged; untracked additions proven via `--no-index /dev/null` diffs. No ignored runtime/secrets/cache files. |
| 3 | Test run vs "no writes outside worktree" | `PYTHONDONTWRITEBYTECODE=1`, `-p no:cacheprovider`; venv is execute-only. |
| 4 | `BLOCKED` record vs acceptance states | Verdicts are `PASS`/`FAIL` only; `FAIL — blocked:<reason>` is a descriptive `FAIL`, never a third state and never a waiver (no "will fix later"). |
| 5 | Green pytest vs item `PASS` | Test success alone never marks an item `PASS`; only reviewer-scored evidence does. |
| 6 | New defect discovery vs schedule | In-scope security/correctness/regression defects `BLOCK`; backlog is reserved for genuine out-of-scope enhancements. |
| 7 | Offline suite vs public evidence needs | Tests offline always; read-only public evidence acquisition is separately permitted, labelled and kept outside the suite. |
| 8 | Guarded delegated Git-list commands | Denied command forms are not re-tried in another form; direct metadata reads (`stat`/`sha256sum` of `.git/index`, `git status`, `git rev-parse`) are used instead. |
| 9 | Markdown-only P2 vs Rust-first policy | Docs-only artifact; the language rationale is recorded in `Decisions.md` during P2 (no new runtime language is introduced). |

## Tasks

### Task P1 — Snapshot preservation of failed W3-02 work (COMPLETE @ `2773981ed2731a6eb97293f74d4850ba380722eb`, tree `284d481d425c25f5da9b7e9c7ff3762f5a372b49`)

**Status:** committed by the architect on the isolated branch after an
independent archival review and the targeted evidence run (39/39 tests
passed). The commit preserves the failed work; W3-02 itself remains `FAIL` —
not accepted, not deployable. The 13-file byte manifest in
`artifacts/research/W3-02-blocked-preservation.md` records the capture state
**before** the later docs-only P2 changes (P2A legitimately edits
`CHANGELOG.md`, `README.md`, `README_SIMPLE.md`, `Decisions.md`, this plan and
the preservation record; P2B edits the six WAVE spec files with a marked
notice block and adds `specs/ACCEPTANCE-COVERAGE.md`).

- **files_touched (worktree only):** the 13 exact copies
  (`CHANGELOG.md`, `README.md`, `README_SIMPLE.md`, `Decisions.md`,
  `artifacts/research/W3-02-review.diff`, `artifacts/research/W3-02-task-report.md`,
  `artifacts/research/WAVE-3-execution-ledger.md`, `src/intel/ontology.py`,
  `tests/intel/test_ontology.py`,
  `tests/intel/fixtures/company_tickers_synthetic_example.PROVENANCE.md`,
  `tests/intel/fixtures/company_tickers_synthetic_example.json`,
  `tests/intel/fixtures/sec_fund_metadata_evidence.PROVENANCE.md`,
  `tests/intel/fixtures/sec_fund_metadata_evidence.json`),
  plus new `artifacts/research/W3-02-blocked-preservation.md` and this plan.
  Review package in `/tmp` only.
- **blocked_by:** none (worktree already created and approved by owner; no
  worktree/branch creation or prior blocked Git operation is retried).
- **acceptance checks:** 13/13 SHA256 source==dest; source hashes unchanged
  before/after; original branch/HEAD/index/status and paused-session hash
  unchanged before/after; preservation doc records all of it plus owner approval
  source and the two known FAILs; W3-02 status text stays `FAIL`/not
  accepted/not deployable.
- **exact validation commands (worktree):**
  - `PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/intel/test_ontology.py -q -p no:cacheprovider`
  - `git diff --check`
  - manifest equality (13 source SHA256 == 13 dest SHA256)
  - source-unchanged re-verification of the 13 hashes

### Task P2 — Markdown-only central acceptance protocol (blocked_by: P1)

**Status:** split between two parallel, disjoint docs tasks — **P2A**
(central `specs/ACCEPTANCE-PROTOCOL.md` + `specs/ACCEPTANCE-TEMPLATE.md` +
integration docs: `AGENTS.md`, `README.md`, `README_SIMPLE.md`, `CHANGELOG.md`,
`Decisions.md`, this plan, the preservation record) and **P2B**
(`specs/ACCEPTANCE-COVERAGE.md` 73-ID inventory + the marked
`<!-- acceptance-protocol-link:start -->` … `<!-- acceptance-protocol-link:end -->`
notice blocks in the six `specs/WAVE-*.md` files, whose bytes outside the
marked block stay identical to the P1 snapshot). The ID-coverage audit runs
only after both have landed.

- **files_touched:** `specs/ACCEPTANCE-PROTOCOL.md` (new),
  `specs/ACCEPTANCE-TEMPLATE.md` (new), `AGENTS.md` (integration + doc links),
  doc-link updates in the existing docs set, `Decisions.md`
  (Markdown-only language rationale), `CHANGELOG.md`/READMEs per `AGENTS.md`.
- **content contract:** one central protocol + one template; inventory coverage
  of **all 73 existing spec IDs** (W1=14, W2=12, W3=12, W4=11, W5=11, W6=13 —
  verified against the six `specs/WAVE-*.md` files); links from AGENTS and docs.
  **No accepted criterion is rewritten** (W1/W2/W3-01 history is read-only).
- **acceptance checks:** 73/73 IDs inventoried in the coverage table with
  pointer to owning spec item and evidence command; template usable
  standalone; no criterion text altered (diff review); Markdown-only (no new
  runtime language); all ground rules above reflected in the protocol text.
  The central `specs/ACCEPTANCE-PROTOCOL.md` links the coverage inventory and
  does not duplicate the 73 IDs; the inventory is a map, not completed proof.
- **exact validation commands:**
  - `git diff --check`
  - ID-coverage check: every `SPEC-W<N>-<NN>` item heading in
    `specs/WAVE-*.md` appears exactly once in the `specs/ACCEPTANCE-COVERAGE.md`
    inventory table (first column `Item`; set difference empty — expected
    14/12/12/11/11/13 = 73 IDs)
  - `PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/intel/test_ontology.py -q -p no:cacheprovider` (docs change must not disturb the preserved snapshot tests)
  - the P2A read-only audit validator (stdlib, writes nothing; scratch file
    `/tmp/financebot-acceptance-audit-<id>.py` — exact path in the P2A session
    report; `/tmp` is scratch and is not persisted). The architect/reviewer
    runs it after both P2A and P2B have landed.

### Task P3 — Independent review, tests, local commits (blocked_by: P2A + P2B) — pending

- **files_touched:** none by reviewer (read-only evidence execution); local
  commits made by the **architect** only, on the isolated branch.
- **acceptance checks:** reviewer independently runs every evidence command from
  P1/P2 and scores each acceptance check `PASS`/`FAIL` with `file:line` or
  command output; any `FAIL` blocks commit; commits are local only (no push,
  no deploy) with CHANGELOG/README updates per `AGENTS.md`.
- **exact validation commands:** the P1 + P2 command sets, re-executed by the
  reviewer itself, plus `git status --porcelain` review before each local
  commit (architect).

## Status gaps (explicit)

- W3-02 `FAIL` (two open defects above); `SPEC-W3-03`..`W3-12` and Wave 4–6 not
  started; owner question `26644941` open; forward-paper/ablation evidence for
  later waves absent; no deploy authorization exists.
- Task status: **P1 complete** (snapshot @ `2773981ed…` / tree `284d481…`);
  **P2A complete** (protocol + template + integration docs); **P2B** owned by
  the parallel docs task (coverage inventory + WAVE notice blocks); **P3
  pending** — the independent review, the coverage audit and any local commits
  happen only after both P2A and P2B have landed.

## P2 doc-fix round 1 — P3 review findings F1–F9 + clarifications A/B (record; P3 NOT declared passed)

**Scope.** Docs-only fix round, separate from the exhausted `SPEC-W3-02`
code-fix rounds. files_touched (worktree, uncommitted): `AGENTS.md`,
`specs/ACCEPTANCE-PROTOCOL.md`, `specs/ACCEPTANCE-TEMPLATE.md`,
`specs/ACCEPTANCE-COVERAGE.md`, `README_SIMPLE.md`, `Decisions.md` (D-025
correction, append-only), and this plan (this record). No wave-spec files, no
accepted criteria, no `README.md`/`CHANGELOG.md` (no finding required them),
no code/tests/fixtures/role-config. Original `/root/financeBot`, source session
and harness configs untouched. The P3 local commit remains the architect's
decision after an independent recheck.

### Fix report — finding → location → fix

| # | Finding | Fixed at | Fix applied |
|---|---|---|---|
| F1 | Recheck/reopen restricted to failed IDs / own-file changes | `AGENTS.md` End-of-Wave "This gate is incremental"; per-task rule 2 re-check bullet; rule 5 wave-gate incremental; rule 7 fix-batch bullet; central-protocol intro clause; `specs/ACCEPTANCE-PROTOCOL.md` §1 "Reopen rule" + §5 "Re-check scope after a fix" | Re-check = failed IDs **plus affected/re-opened IDs**; reopen on dependency/fixture/contract/cross-item change **or requirement-linked counterevidence**, even when own files unchanged; historical verdicts anchored at original recorded SHA, never rewritten |
| F2 | New defect class silently backlogged | `AGENTS.md` per-task rule 2 "Hard 3-round stopping rule" | In-scope safety/correctness/fail-open/regression defects **always block**; only genuine out-of-scope **enhancements** are backlogged; out-of-scope dependency defects route a blocking escalation; 3-round cap stays bounded with durable counters; a further round needs explicit bounded owner authorization — never endless |
| F3 | Unverified-fallback allowance invented | `specs/ACCEPTANCE-COVERAGE.md` §3 + `SPEC-W4-01`/`SPEC-W4-11` rows | Allowance **removed**: unverified catalog data is non-runnable planning/test material only (never any runnable position, primary **or** fallback); the actual conflicting `SPEC-W4-11` criterion text (wave file line "explicitly marked unverified with fallback behavior") must be corrected by the architect under `Vision.md:160` precedence + reviewer verification **before any Wave 4 work**; owner approval only if material goals/quality/permissions/budget change. Wave body deliberately NOT modified here — required future correction recorded |
| F4 | Blanket no-commit-on-FAIL vs P1 exception | `AGENTS.md` per-task rule 2 commit bullet | Single narrow owner-authorized preservation exception added: commit `2773981ed2731a6eb97293f74d4850ba380722eb` on branch `w3-02-ontology-blocked`, architect-owned, records `FAIL` — not accepted, no wave advance, no production/deploy authority, no precedent. Normal acceptance gate unchanged |
| F5 | Wave full-suite commands called "exact targeted" | `specs/ACCEPTANCE-COVERAGE.md` intro + §2 legend + rows `SPEC-W1-12`, `SPEC-W2-12`, `SPEC-W3-12`, `SPEC-W4-11`, `SPEC-W5-11`, `SPEC-W6-13` | **Recorded (item evidence)** vs **WAVE-GATE ONLY** labels separated in legend and inline per row; wave full-suite command never a per-item dispatch substitute (protocol §7); history stays attributed to its recorded commit, not re-run here |
| F6 | W3-02 row required fixes before ANY dispatch (impossible) | `specs/ACCEPTANCE-COVERAGE.md` `SPEC-W3-02` before-dispatch cell | Ordering fixed: **RE-DISPATCH** requires explicit bounded owner fix authorization (rounds exhausted) + completed per-item contract; **CLOSURE** requires both findings fixed with failing-on-old-behavior regression tests + owner question `26644941` answered + independent required gates `PASS`. Verdict stays `FAIL`; this docs round adds no authorization |
| F7 | Tally enumerated 32 IDs but claimed 34 | `specs/ACCEPTANCE-COVERAGE.md` §10 pin-test-ID row + new inclusion-policy note | `SPEC-W1-01` and `SPEC-W4-01` added so the row lists **34/34**; explicit inclusion policy stated; no recorded state changed; 50/73 tally coherent |
| F8 | "all four" (list has five) | `AGENTS.md` "No spec, no code" | "all four" → "all five" |
| F9 | "at most three" vs four historical audits | `README_SIMPLE.md` rules + paused-job paragraph | "three tries plus only an explicit bounded owner exception"; paused job = three regular rounds + one owner-authorized exception round (four checks, all `FAIL`); no fifth authorized |
| A | D-025 misread the former "empty set" claim | `Decisions.md` appended "D-025 correction" | Actual claim recorded faithfully: "real CIK evidence + offline tests is impossible/empty feasible set"; corrected: tests-only network ban does not forbid permitted public read-only capture **outside** tests; committed honestly-provenanced capture supports offline verification; blanket unsatisfiability unsupported. No claim the code is fixed, no recapture, no CIK proof claims. 150/0 correction stays |
| B | "Never invent"/provenance wording risked permanent gap deadlock | `specs/ACCEPTANCE-PROTOCOL.md` §3 "Designation is not fabrication", §4 "Research acceptance is method-based" + provenance support wording; `specs/ACCEPTANCE-TEMPLATE.md` how-to-use + §3 + §6; `README_SIMPLE.md` provenance line | Architect may designate planned test IDs/commands and reproducible methods/schemas within approved requirements (labelled `PLANNED` until run); "never fabricate" = no fake execution/results/provenance/thresholds/unapproved quality cuts; research acceptance = predeclared method/output schema/checks, not preordained findings; unknown research results ≠ owner question when method contract complete; required unknown scope/permission = `blocked` vs measurement outputs = recorded findings; provenance: capture + metadata **support** evidence subject to source check |

### Validation evidence (executed in this round, worktree)

- `PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python /tmp/financebot-acceptance-audit-w302p2a1.py`
  → `summary: 19 PASS / 0 FAIL / 0 PENDING`, `RESULT: PASS — exit 0` (incl.
  `coverage-ids 73/73`, `wave-bytes` ×6 vs BASE, `vision-unchanged`,
  `code-immutable`, `original-13-source-hashes` 13/13).
- `PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/intel/test_ontology.py -q -p no:cacheprovider`
  → `39 passed in 0.33s` (preserved snapshot tests undisturbed).
- `git diff --check` → clean (exit 0).

### REPLAYABLE checks (standalone; do not depend on the /tmp scratch validator)

1. Heading↔inventory ID-set equality (run from the worktree root):

   ```bash
   python3 - <<'EOF'
   import re, glob
   spec = set()
   for f in glob.glob('specs/WAVE-*.md'):
       spec |= set(re.findall(r'^#{2,4}\s+`?(SPEC-W\d-\d\d)`?', open(f).read(), re.M))
   cov = set()
   for line in open('specs/ACCEPTANCE-COVERAGE.md'):
       if line.lstrip().startswith('|'):
           m = re.search(r'SPEC-W(\d)-(\d\d)', line.strip().strip('|').split('|')[0])
           if m: cov.add('SPEC-W%s-%s' % m.groups())
   assert spec == cov and len(spec) == 73, (sorted(spec-cov), sorted(cov-spec), len(spec))
   print('OK 73/73 headings==inventory rows')
   EOF
   ```

2. Vision / code / data / tests unchanged vs BASE:

   ```bash
   git diff --stat 2773981ed2731a6eb97293f74d4850ba380722eb -- Vision.md src tests   # empty output
   ```

3. Relative `.md` links in the seven touched docs resolve:

   ```bash
   python3 - <<'EOF'
   import os, re
   docs = ["AGENTS.md", "specs/ACCEPTANCE-PROTOCOL.md", "specs/ACCEPTANCE-TEMPLATE.md",
           "specs/ACCEPTANCE-COVERAGE.md", "README_SIMPLE.md", "Decisions.md",
           "docs/superpowers/plans/2026-10-28-acceptance-protocol.md"]
   bad = []
   for d in docs:
       base = os.path.dirname(d)
       for t in re.findall(r'\[[^\]]*\]\(\s*<?([^)\s>]+)>?', open(d).read()):
           p = t.split('#', 1)[0]
           if not p or '://' in t or t.startswith('#') or not p.lower().endswith('.md'):
               continue
           r = os.path.join(base if not p.startswith('/') else '.', p.lstrip('/'))
           if not os.path.isfile(os.path.normpath(r)):
               bad.append((d, t))
   print('OK relative .md links resolve' if not bad else bad)
   EOF
   ```

4. The exact task validation triple (scratch validator + preserved tests + whitespace).

All four were executed in this round: checks 1–3 printed `OK …`, check 4 is the
validation evidence above.

**Scratch-validator caveat.** `/tmp/financebot-acceptance-audit-w302p2a1.py` is
scratch tooling in `/tmp` (556 lines, not checked in, not persisted; it writes
nothing). Its `19 PASS` is mechanical consistency evidence only — it does not
replace the independent semantic review of this fix round's diffs, and it does
not turn any `SPEC-W*` item `PASS`.

**Round-1 diff artifacts.** Full tracked P2 diff to base plus the three new
docs (no-index): `/tmp/P2fix1-20261028-084530-w302.diff`; findings map (scratch):
`/tmp/P2fix1-20261028-084530-findings-map.md`.

### Remaining risks / not done here

- **P3 is not passed.** These fixes are architect/author claims until the
  independent `reviewer` re-checks the round-1 diff and re-executes the
  evidence; nothing here may be reported as a P3 acceptance.
- The `SPEC-W4-11` conflicting criterion text in the wave body still exists;
  Wave 4 work stays blocked until the recorded correction is made and
  reviewed (F3).
- `SPEC-W3-02` remains `FAIL` with two open defects and the paused owner
  question `26644941`; no authorization for a fifth round exists.
- 50/73 rows still carry pre-dispatch contract gaps by design; they close via
  architect designation (`PLANNED` until run) under the clarified §3, one
  per-item contract at a time.
- `README.md`/`CHANGELOG.md` intentionally untouched in this round (no finding
  required them); if the owner wants the P2/P2A doc set logged there, that is a
  follow-up for the commit batch.

## P2 doc-fix round 2 — residual finding F9 (round-cap wording; P3 NOT declared passed)

**Scope.** Tiny bounded docs-only correction of the one residual review finding
(`F9`): the prior final review recorded F1–F8 + A/B addressed and **F9 not
addressed** only because the protocol summary and the standalone template still
served an unqualified `max 3` / "At most 3" while `AGENTS.md`,
`README_SIMPLE.md` and protocol §6 already carry the owner exception.
files_touched (worktree, uncommitted) — exactly three; every other prior P2
file remains untouched; no code/tests/fixtures/config; original
`/root/financeBot` and the paused session unchanged; no W3-02 acceptance and
no round-cap weakening.

### Fix report (round 2) — finding → exact location → fix

| # | Finding | Fixed at (exact location) | Fix applied |
|---|---|---|---|
| F9-residual | Standalone template and protocol summary still said unqualified "max 3"/"At most 3" fix↔audit rounds while `AGENTS.md` / `README_SIMPLE.md` / protocol §6 correctly carry the owner exception | 1) `specs/ACCEPTANCE-PROTOCOL.md` plain-language summary bullet **"Stop after three tries"** (was: "At most 3 fix↔audit rounds per item"); 2) `specs/ACCEPTANCE-TEMPLATE.md` **"Budgets"** bullet, `Round cap:` clause (was: "Round cap: max 3 fix↔audit rounds"); 3) this plan record | Both now say "three regular fix↔audit rounds, plus only an explicit, bounded owner-authorized exception" (granted by the **owner** only — never by the architect). Preserved verbatim: the recorded W3-02 history — its fourth round was an owner-authorized exception, verdict `FAIL` (4 audits, every one `FAIL`), **no fifth round authorized** (protocol §6, `README_SIMPLE.md` paused-job paragraph untouched). Counters are not weakened: the cap remains three regular rounds; a further round exists solely via an explicit, bounded owner-authorized exception. No new policy, no code fix. |

### Validation evidence (executed in this round, worktree, after the two wording fixes)

- `PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python /tmp/financebot-acceptance-audit-w302p2a1.py`
  → `summary: 19 PASS / 0 FAIL / 0 PENDING`, `RESULT: PASS — exit 0`.
- `PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/intel/test_ontology.py -q -p no:cacheprovider`
  → `39 passed` (timings vary per run, ~0.3–0.4s).
- `git diff --check` → clean (exit 0).

### Round-2 diff artifacts (review package)

- Full tracked P2 diff to base `2773981ed2731a6eb97293f74d4850ba380722eb`
  plus the three untracked new docs (`git diff --no-index`):
  `/tmp/P2fix2-20261028-085948.diff`.
- Tiny scoped 3-file patch of this round's wording fix only (vs pre-fix state):
  `/tmp/P2fix2-20261028-085948-scope3.diff`.

### Status as of this write (no misleading completion metadata)

- Implementation of the F9-residual wording fix: **done** (three locations
  above, executed and verified in this round).
- Validation: **done** — the exact three commands above were executed in this
  worktree; results recorded above are the observed outputs.
- Independent `reviewer` re-check of the round-2 diff: **pending** as of this
  write. **No P3 review PASS is claimed or implied.** The final P3 review result
  and the architect's documentation commit will be recorded in the ARCHITECT
  documentation **commit message**; this file deliberately does not invent its
  own future commit hash — final evidence lives in that commit message.
- `SPEC-W3-02` verdict stays `FAIL` (4 audits, all `FAIL`; fourth round was the
  recorded owner-authorized exception; no fifth authorized). This round is
  docs-only and authorizes nothing.
