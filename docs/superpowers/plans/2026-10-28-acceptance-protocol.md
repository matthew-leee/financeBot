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

## Preflight conflicts and rulings

| # | Conflict | Ruling |
|---|---|---|
| 1 | "Record the snapshot" vs "no commit/stage by implementer" | Implementer copies bytes and documents hashes; **architect** fills the snapshot commit/tree via `git` later. No self-referential invented hash. |
| 2 | Byte-copy of untracked WIP vs "no staging" | Explicit `cp` of the 13 named paths only; nothing staged; untracked additions proven via `--no-index /dev/null` diffs. No ignored runtime/secrets/cache files. |
| 3 | Test run vs "no writes outside worktree" | `PYTHONDONTWRITEBYTECODE=1`, `-p no:cacheprovider`; venv is execute-only. |
| 4 | `BLOCKED` record vs acceptance states | `FAIL` and `FAIL` only; no third state, no "will fix later". |
| 5 | Green pytest vs item `PASS` | Test success alone never marks an item `PASS`; only reviewer-scored evidence does. |
| 6 | New defect discovery vs schedule | In-scope security/correctness/regression defects `BLOCK`; backlog is reserved for genuine out-of-scope enhancements. |
| 7 | Offline suite vs public evidence needs | Tests offline always; read-only public evidence acquisition is separately permitted, labelled and kept outside the suite. |
| 8 | Guarded delegated Git-list commands | Denied command forms are not re-tried in another form; direct metadata reads (`stat`/`sha256sum` of `.git/index`, `git status`, `git rev-parse`) are used instead. |
| 9 | Markdown-only P2 vs Rust-first policy | Docs-only artifact; the language rationale is recorded in `Decisions.md` during P2 (no new runtime language is introduced). |

## Tasks

### Task P1 — Snapshot preservation of failed W3-02 work (CURRENT)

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

- **files_touched:** `specs/ACCEPTANCE-PROTOCOL.md` (new),
  `specs/ACCEPTANCE-TEMPLATE.md` (new), `AGENTS.md` (integration + doc links),
  doc-link updates in the existing docs set, `Decisions.md`
  (Markdown-only language rationale), `CHANGELOG.md`/READMEs per `AGENTS.md`.
- **content contract:** one central protocol + one template; inventory coverage
  of **all 73 existing spec IDs** (W1=14, W2=12, W3=12, W4=11, W5=11, W6=13 —
  verified against the six `specs/WAVE-*.md` files); links from AGENTS and docs.
  **No accepted criterion is rewritten** (W1/W2/W3-01 history is read-only).
- **acceptance checks:** 73/73 IDs inventoried with pointer to owning spec item
  and evidence command; template usable standalone; no criterion text altered
  (diff review); Markdown-only (no new runtime language); all ground rules above
  reflected in the protocol text.
- **exact validation commands:**
  - `git diff --check`
  - ID-coverage check: every `SPEC-W<N>-<NN>` in `specs/WAVE-*.md` appears in
    `specs/ACCEPTANCE-PROTOCOL.md` inventory (`grep -o` set-difference is empty)
  - `PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/intel/test_ontology.py -q -p no:cacheprovider` (docs change must not disturb the preserved snapshot tests)

### Task P3 — Independent review, tests, local commits (blocked_by: P2)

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
