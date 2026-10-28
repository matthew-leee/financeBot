# W3-02 Blocked-Work Preservation Snapshot — Task P1

**Status of W3-02: `FAIL` — NOT accepted, NOT deployable.** This document is a
preservation snapshot of the failed W3-02 work, copied byte-for-byte into the
existing isolated worktree under the owner-authorized narrow WIP checkpoint
exception. It is **not** an acceptance, not a third acceptance state, and not a
`PASS` of any `SPEC-W3-*` item. No `W3-03`..`W3-12` and no Wave 4 work may
advance on top of it.

- **Worktree (all writes):** `/root/financeBot-worktrees/w3-02-ontology-blocked`
  — branch `w3-02-ontology-blocked` @ `015036b5f207c842387087a033dc284dcb8f3c00`
  (verified clean before this task).
- **Copy capture UTC:** 2026-10-28T07:32:09Z. Before-state recorded immediately
  prior; after-state re-verified after all copies and test runs (same UTC
  window, 2026-10-28). No snapshot commit/tree hash is recorded here — the
  architect fills commit/tree via `git` when the checkpoint is committed; no
  self-referential hash is invented by the capture agent.
- **Owner approval source (current task):** `PI_SESSION_ID`
  `01a18096-0e07-709c-ae5c-95624b3879ed` — owner statements *"Yes go ahead"*,
  *"Created"* (worktree created by owner), *"Try again, topped up"*.

## 1. The 13 copied files — source/dest SHA256 manifest (equality proven)

| # | Path (same relative path in source and worktree) | SHA256 source | SHA256 dest | Equal |
|---|---|---|---|---|
| 1 | `CHANGELOG.md` | `d2a009d13579bf4732907e37abac457af6de8a99d29ffc99859acad02346da9b` | `d2a009d13579bf4732907e37abac457af6de8a99d29ffc99859acad02346da9b` | YES |
| 2 | `README.md` | `0e034600c19f0befd27eb4828ebc9d4259ac4345b7e1619d5d076be497a9d12c` | `0e034600c19f0befd27eb4828ebc9d4259ac4345b7e1619d5d076be497a9d12c` | YES |
| 3 | `README_SIMPLE.md` | `e7601d15c26e00ffbce9b11871b1425e05c1b1a6cc8bd2c2683834e460cd29cd` | `e7601d15c26e00ffbce9b11871b1425e05c1b1a6cc8bd2c2683834e460cd29cd` | YES |
| 4 | `Decisions.md` | `f3b020e7a889551e604482d7104aaa84eb2c25565c0ff0b921d15eafb64e1455` | `f3b020e7a889551e604482d7104aaa84eb2c25565c0ff0b921d15eafb64e1455` | YES |
| 5 | `artifacts/research/W3-02-review.diff` | `ef10396dc730b161c95b73a87c58e4d73676de0bfb6f15e3ea30d74c7f70b25b` | `ef10396dc730b161c95b73a87c58e4d73676de0bfb6f15e3ea30d74c7f70b25b` | YES |
| 6 | `artifacts/research/W3-02-task-report.md` | `48e1adc331d0cba8fbfff2fdb86073932a26f0d465c27326ab25d4879c84ba3e` | `48e1adc331d0cba8fbfff2fdb86073932a26f0d465c27326ab25d4879c84ba3e` | YES |
| 7 | `artifacts/research/WAVE-3-execution-ledger.md` | `590dbbb48979276fe5a6662ac7cef8935eb0099ce093d00a68c7a91ad6e097ea` | `590dbbb48979276fe5a6662ac7cef8935eb0099ce093d00a68c7a91ad6e097ea` | YES |
| 8 | `src/intel/ontology.py` | `eb3d95d6a88ca9906aacfff8bfad51f422948c6e2d13a98e1e659d911f54658a` | `eb3d95d6a88ca9906aacfff8bfad51f422948c6e2d13a98e1e659d911f54658a` | YES |
| 9 | `tests/intel/test_ontology.py` | `ae9fff862578972bc91d1330114458e9de8401cee8d9dbdb17f4cbb882c37316` | `ae9fff862578972bc91d1330114458e9de8401cee8d9dbdb17f4cbb882c37316` | YES |
| 10 | `tests/intel/fixtures/company_tickers_synthetic_example.PROVENANCE.md` | `ed66a7501b60ad82aa36b74946e65026ff01e621b8fe46de8dc01a3695a615c1` | `ed66a7501b60ad82aa36b74946e65026ff01e621b8fe46de8dc01a3695a615c1` | YES |
| 11 | `tests/intel/fixtures/company_tickers_synthetic_example.json` | `8175dd9166f21ae200815518d4e7d9ae09058aceb57effa284168cbd417e9f8f` | `8175dd9166f21ae200815518d4e7d9ae09058aceb57effa284168cbd417e9f8f` | YES |
| 12 | `tests/intel/fixtures/sec_fund_metadata_evidence.PROVENANCE.md` | `3d61faeb1200838947cb08d640c44a3afb985979639733c648bec20ecefb9725` | `3d61faeb1200838947cb08d640c44a3afb985979639733c648bec20ecefb9725` | YES |
| 13 | `tests/intel/fixtures/sec_fund_metadata_evidence.json` | `1faf6d843b3740fe2374e54949be0d486e3014fcf71522f93a68099747e6d766` | `1faf6d843b3740fe2374e54949be0d486e3014fcf71522f93a68099747e6d766` | YES |

**13/13 byte-equal.** Explicit copies only — no ignored runtime, secrets or
cache files were copied. Sources were re-hashed after copying and after the
test run: **unchanged** (abort condition not reached).

## 2. Original repository state — before / after (read-only)

| Probe | Before | After | Unchanged |
|---|---|---|---|
| Branch | `master` | `master` | YES |
| HEAD | `015036b5f207c842387087a033dc284dcb8f3c00` | `015036b5f207c842387087a033dc284dcb8f3c00` | YES |
| `.git/index` SHA256 (13840 bytes) | `15f54aacd9aa2154692a0b6cce3b39e889febd3395dbfd1696840aadb7fcef11` | `15f54aacd9aa2154692a0b6cce3b39e889febd3395dbfd1696840aadb7fcef11` | YES |
| `git ls-files -s \| sha256sum` | `c657d6db699ee3952e7d2f0dbdc7decc81569bdb6150b3d29c831d46796e1450` | `c657d6db699ee3952e7d2f0dbdc7decc81569bdb6150b3d29c831d46796e1450` | YES |
| `git status --porcelain=v1` | 10 entries (identical set) | 10 entries (identical set) | YES |

Status set (both probes): ` M CHANGELOG.md`, ` M README.md`,
` M README_SIMPLE.md`, `?? Decisions.md`, `?? artifacts/research/W3-02-review.diff`,
`?? artifacts/research/W3-02-task-report.md`, `?? artifacts/research/WAVE-3-execution-ledger.md`,
`?? src/intel/ontology.py`, `?? tests/intel/fixtures/`, `?? tests/intel/test_ontology.py`.

Delegated-agent guard notes: `git write-tree` and `git branch --list` were
denied to this agent and were **not** re-tried in any other form; state was
captured via read-only `git rev-parse`/`git status` and direct metadata reads
(`stat`/`sha256sum` of `.git/index`). Original `/root/financeBot`,
`/root/pi-projects/pi-workflow-tools` and `/root/.pi` configs/session files are
unchanged; no worktree/branch creation, staging, commit, push or deploy was
performed.

## 3. Paused source session — before / after (full hash computed, not inferred)

| Probe | Before | After | Unchanged |
|---|---|---|---|
| Path | `/root/.pi/agent/sessions/--root-pi-projects-financeBot--/2026-10-28T03-31-37-806Z_01a18090-38cd-709c-ae5c-9561fd69a689.jsonl` | same | YES |
| Size (bytes) | 529388 | 529388 | YES |
| SHA256 (full) | `43461abb17beeff52cbaf9af0aef08f811ed50ff7f634e7162cf339c7fb0955e` | `43461abb17beeff52cbaf9af0aef08f811ed50ff7f634e7162cf339c7fb0955e` | YES |

Matches the recorded fragments `43461abb…955e`; size matches 529388. The
paused public question in that session was **not** answered or mutated.

## 4. W3-02 disposition — known latest two `FAIL`s (from source session)

Entry `75cdc01f` @ 2026-10-28T06:30:11.822Z:

1. **`dataclasses.replace` evidence tampering** — a trusted evidence structure
   can be altered via `dataclasses.replace` (e.g. to `FAKE` / `9990000001` /
   `Fake Industries`) and is still **accepted** by `build_ontology`; mutable
   evidence can change without invalidating it.
2. **Valid `PSQH` alias rejection** — the captured-identity path rejects a
   valid issuer alias of `PSQH` (a different entity from `PSQ`).

Paused owner question `26644941` @ 2026-10-28T06:30:29.787Z remains open
(unanswered). **W3-02 is `FAIL`, not accepted, not deployable** — per
`AGENTS.md`, `FAIL` is the only state; there is no third acceptance state.

## 5. Historical metrics (previous failed attempt — NOT this task's costs)

Entry `7546d81d` of the source session records the prior attempt's run metrics,
reproduced here for history only: **$1.6104, 8 role calls, 9615.012 seconds,
0 step-limit stops**. These are not the costs of this preservation task. Model
and configuration remain unchanged (implementer step cap 150; measured 0
step-limit stops).

## 6. Checks executed for this snapshot

- `PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/intel/test_ontology.py -q -p no:cacheprovider`
  (in worktree): **39 passed** — targeted evidence only; this does **not** mark
  any `SPEC-W3-*` item `PASS` and no full suite was run.
- `git diff --check` (in worktree): clean (exit 0).
- Manifest equality (section 1) and source-unchanged re-verification: pass.

Companion plan record: `docs/superpowers/plans/2026-10-28-acceptance-protocol.md`.

## 7. Post-capture record — actual snapshot commit/tree (Task P2A append, 2026-10-28)

**W3-02 status is unchanged: `FAIL` — NOT accepted, NOT deployable.** Nothing
in this section accepts the preserved work.

- **Actual snapshot (filled in by the architect after independent archival
  review):** commit
  `2773981ed2731a6eb97293f74d4850ba380722eb` on branch
  `w3-02-ontology-blocked`, tree
  `284d481d425c25f5da9b7e9c7ff3762f5a372b49`. Committed after the independent
  archival review and the targeted evidence run recorded in §6 (39/39 tests
  passed). The commit is a preservation checkpoint under the narrow
  owner-authorized exception only: no acceptance, no wave advance, no deploy
  authority.
- **What the §1 manifest describes (read carefully):** the 13-file source/dest
  byte manifest records the P1 capture state **before the later docs-only
  changes**. The P2 acceptance-protocol work (P2A/P2B) deliberately edits the
  four doc files in that manifest — `CHANGELOG.md`, `README.md`,
  `README_SIMPLE.md`, `Decisions.md` — plus this record and the companion plan,
  and the parallel P2B task adds `specs/ACCEPTANCE-COVERAGE.md` and a marked
  `<!-- acceptance-protocol-link:start -->` … `<!-- acceptance-protocol-link:end -->`
  notice block to the six `specs/WAVE-*.md` files. Therefore those four docs'
  **worktree** hashes diverge from the §1 dest column by design after P2A/P2B;
  the **source-side** hashes in §1 remain the record of the original
  `/root/financeBot` state and stay binding. The other 9 manifest paths
  (`artifacts/research/W3-02-*`, `artifacts/research/WAVE-3-execution-ledger.md`,
  `src/intel/ontology.py`, `tests/intel/test_ontology.py`,
  `tests/intel/fixtures/*`) must remain byte-identical to §1 and to the
  snapshot tree.
- **Snapshot record vs ongoing branch:** §1–§6 describe the tree at capture
  time. The branch continues past the snapshot with docs-only work; that does
  not alter the snapshot record itself and does not change any W3-02 verdict.
- **Ongoing rules restated:** the pause of the source session is untouched
  (§3 hash re-verifiable at
  `/root/.pi/agent/sessions/--root-pi-projects-financeBot--/2026-10-28T03-31-37-806Z_01a18090-38cd-709c-ae5c-9561fd69a689.jsonl`);
  original `/root/financeBot`, the source session and
  `/root/pi-projects/pi-workflow-tools` stay read-only; a clean isolated branch
  does not imply the main tree is clean.
- **Verification aid:** Task P2A produced a read-only stdlib audit validator in
  scratch (`/tmp/financebot-acceptance-audit-<id>.py`; exact path in the P2A
  session report). It re-checks the §1 source hashes, the index/session
  anchors, `Vision.md`, code/tests/fixture immutability against the snapshot
  tree, and the 73-ID coverage — for the architect/reviewer after P2B lands.
