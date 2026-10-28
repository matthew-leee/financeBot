# Wave 3 Execution Ledger — intel-engine-v2 (`FBOT-04`, `RD-01`, `RD-08`)

Durable, append-only execution state for `specs/WAVE-3-intel-engine-v2.md`.
One record per task; anchors are immutable commit SHAs (never working-tree
labels). Updated by each Wave 3 implementer task; the wave report aggregates it.

**Spec:** `specs/WAVE-3-intel-engine-v2.md` (`SPEC-W3-01`..`SPEC-W3-12`)
**Authority:** `Vision.md` (`FBOT-04(a)`..`(f)`, `RD-01`, `RD-08`)
**Decisions:** `Decisions.md` (D-001..D-022)

## Inherited anchors

| Item | Status | Anchor | Evidence |
|---|---|---|---|
| `SPEC-W3-01` (PIT store, models, package layout) | `PASS (inherited @ 015036b5f207c842387087a033dc284dcb8f3c00)` | `015036b5f207c842387087a033dc284dcb8f3c00` | `src/intel/{models,store}.py` + `tests/intel/test_intel_store.py` (committed by that task) |
| Waves 1–2 (`SPEC-W1-*`, `SPEC-W2-*`) | accepted (prior waves) | see `CHANGELOG.md` / wave-2 gate note @ `121144a` | not re-audited (explicit scope rule) |

## Todo list

| Item | Scope | Depends on | Status |
|---|---|---|---|
| `SPEC-W3-02` | Entity & ETF macro-driver ontology (`src/intel/ontology.py`) | W3-01 | **reviewer-task rounds 1+2+3 = FAIL -> fix rounds applied through an owner-authorized ONE extra bounded fix round (3 named gaps only); awaiting reviewer re-run + commit; NOT accepted** |
| `SPEC-W3-03` | SEC EDGAR 8-K item codes + Form 4 purchase clusters | W3-02 (ontology/CIK) | pending |
| `SPEC-W3-04` | Vintage-safe FRED macro/yield/credit | W3-01 foundation | pending |
| `SPEC-W3-05` | Caldara-Iacoviello GPRD/GPRT/GPRA | W3-01 foundation | pending |
| `SPEC-W3-06` | GDELT geopolitical/supply-chain shocks | W3-01 foundation | pending |
| `SPEC-W3-07` | Polymarket CLOB `prices-history` backfill | W3-01 foundation | pending |
| `SPEC-W3-08` | Kalshi `candlesticks` backfill + book snapshot recorder | W3-01 foundation | pending |
| `SPEC-W3-09` | Deterministic versioned 4-Gate Filter | W3-02 (entity gate) | pending |
| `SPEC-W3-10` | Retire Google-News scraping, wire v2 into strategist | W3-09 | pending |
| `SPEC-W3-11` | RD-01 prior-art review + news-quality rubric + corpus | W3-09 | pending |
| `SPEC-W3-12` | RD-08 adversarial fixtures, leakage proof, docs, reviewer gate | all of W3-02..11 | pending |

**Dependency graph (from the wave plan):** `W3-02 -> {W3-03, W3-09}`;
`W3-04..W3-08` are independent of each other once the W3-01 foundation is in;
`W3-09 -> {W3-10, W3-11}`; `all -> W3-12` (the wave gate).

## Task record: W3-02 (this task)

| Field | Value |
|---|---|
| Task | implement `SPEC-W3-02` only (tests-first, targeted evidence) |
| Task start HEAD | `015036b5f207c842387087a033dc284dcb8f3c00` (clean tree) |
| Files touched | `src/intel/ontology.py` (new), `tests/intel/test_ontology.py` (new), `tests/intel/fixtures/company_tickers_official_extract.json` (new), `tests/intel/fixtures/company_tickers_official_extract.PROVENANCE.md` (new), `README.md`, `README_SIMPLE.md`, `CHANGELOG.md`, `Decisions.md` (new), `artifacts/research/WAVE-3-execution-ledger.md` (this file), `artifacts/research/W3-02-task-report.md`, `artifacts/research/W3-02-review.diff` |
| Untouched accepted modules | `src/intel/models.py`, `src/intel/store.py`, `src/intel/__init__.py` (no interface blocker found: `models.Entity`/`DriverLink` exactly match the W3-02 contract and are re-exported) |
| Evidence command (per item) | `.venv/bin/python -m pytest tests/intel/test_ontology.py -q` -> **20 passed** |
| Wave canonical commands (recorded for the end gate) | `.venv/bin/python -m pytest tests/intel -q` ; `.venv/bin/python -m pytest -q` ; `git status --porcelain` |
| Regression run performed | `.venv/bin/python -m pytest tests/intel -q` -> **126 passed** (20 new + 106 W3-01, no regression). Full `pytest -q` reserved for the End-of-Wave gate per `AGENTS.md` targeted-test rule |
| Review artifacts | `artifacts/research/W3-02-task-report.md`, `artifacts/research/W3-02-review.diff` (generated via `git diff` + untracked additions, read-only for the reviewer) |
| Constraint compliance | no subagents; no commit/stage/push; no live API calls; tests-first (pre-implementation run failed at import, then green); targeted-test rule honored |
| Task-call economics | not measured — single direct implementer run with no `workflow_agent` run records; recorded as unmeasured rather than estimated |

## Spec contradictions / ambiguities recorded (not silently narrowed)

1. **`resolve()` hint vs asset class.** The collision rules require
   "`ticker_hint` + asset class", but the contract signature
   `resolve(text, *, ticker_hint=None)` has no `asset_class` parameter.
   Resolution: additive optional keyword-only `asset_class`; hints also accept
   `"etf:SH"` (class-qualified) and `"etf:US:SH"` (entity id). Since the
   round-1 review, the rule is enforced literally: an ambiguous token is
   pinned only by a class-qualified hint, a bare hint **together with**
   `asset_class`, or a disambiguating alias — a bare hint alone never pins
   (D-004 as amended by D-013). Spec call sites unchanged.
2. **`event:US:SEC:8K` entity id.** Four segments and an `event` class that the
   contract's own `asset_class` literal — and accepted `src/intel/models.py`
   validation — forbid. W3-02 covers `equity`/`etf`/`crypto`/`macro` only; SEC
   event entities belong to `SPEC-W3-03` (whose events reference issuer
   entities). (D-007.)
3. **"DGS" in the required test row** (`TLT/IEF/LQD/HYG/DGS links present`): no
   ETF `DGS` exists in the seed table or either configured universe. Read as
   the FRED DGS-family rate drivers (`rates:us10y` <- DGS10, `rates:us3m` <-
   DGS3MO); the test asserts both the exact seed rows (incl. `SGOV`) and those
   driver ids. (D-006.)
4. **`SARK`** is in `config.HEDGE_UNIVERSE` (so I3 demands an entry) but absent
   from the required driver seed. Covered with one documented data link
   (`equity:arkk`, −1, 1.0; D-005) rather than left dead or silently dropped.

## Reviewer FAIL record + fix rounds (`SPEC-W3-02`, cap: 3 rounds)

**Round 1 — `reviewer-task` verdict: FAIL** (findings below; all classified
must-fix-in-W3-02, none deferred to W3-03).

| # | Finding (reviewer) | Fix (round 1/3) | Regression test |
|---|---|---|---|
| I1 | default `PSQ`/`PSQH` CIKs both `None`; only synthetic proof | real CIKs from verified SEC filing-index evidence (ProShares Trust `0001174610`, PSQ Holdings Inc `0001847064`) bundled as source-provenanced excerpt fixture; CIK shared legally across ETF share classes (ticker+series = identity) | `test_psq_vs_psq_holdings_never_collide`, `test_sec_fund_metadata_evidence_is_traceable`, `test_two_entities_never_merge_but_etf_share_classes_may_share_a_cik` |
| I2 | public `Ontology` constructor bypassed validation (duplicate aliases/order, first-match wins) | constructor runs the full never-merge/zero-CIK/duplicate validation and deterministic ordering | `test_direct_constructor_runs_full_validation` |
| I4 | `extra_entities` weight changes shared the `1.0.0` version | base `1.0.0` only for the canonical seed; custom bindings carry `1.0.0+<content fingerprint>` | `test_binding_version_fingerprint_separates_custom_ontologies` |
| — | silent wrong identity: `resolve('PSQ Ventures announces acquisition', ticker_hint='PSQ')` -> ETF | conservative rejection of embedded ticker without canonical alias (`NoCanonicalEntity`); standalone `PSQ` still resolves | `test_embedded_ticker_without_canonical_alias_is_rejected` |
| — | bare `SH` hint without `asset_class` passed | ambiguous pin requires hint **+ class** (inline or param) or a disambiguating alias | `test_bare_hint_or_asset_class_alone_never_pins_ambiguous` |
| — | `AI`/`MO`/`ALL`/`KEY` resolved empty instead of `AmbiguousEntity` | bare ambiguous uppercase tokens raise, never silently dropped | `test_bare_ambiguous_tokens_are_never_silently_dropped` |
| — | arbitrary `extra_entities` CIKs trusted; mapping issuer `title` ignored; all-zero string CIK accepted | unsourced extra CIKs refused; title verified against entity names; `0000000000` rejected everywhere | `test_extra_entity_cik_requires_authoritative_source`, `test_mapping_issuer_title_must_match_entity`, `test_zero_cik_is_rejected_everywhere` |
| — | normalised Alpaca keys collided last-write-wins | normalised-key collisions fail closed (both mapping and Alpaca seams) | `test_normalized_mapping_key_collisions_fail_closed` |
| — | "official" fixture hand-transcribed from mocks; README claims overstate | fixture renamed `company_tickers_synthetic_example.json`, explicitly SYNTHETIC with retracted claims; real evidence in `sec_fund_metadata_evidence.json` (URLs + actual UTC check date `2026-10-28T04:22:37Z`, labelled extracts not raw API responses); README/README_SIMPLE/CHANGELOG claims corrected | `test_company_tickers_example_fixture_is_explicitly_synthetic`, `test_sec_fund_metadata_evidence_is_traceable` |

**Round 1/3 execution (this run):** regressions written first (pre-fix run
failed at import, then red, then green), then fixes limited to
`src/intel/ontology.py`, `tests/intel/test_ontology.py`,
`tests/intel/fixtures/*`, `Decisions.md`, `README.md`, `README_SIMPLE.md`,
`CHANGELOG.md`, this ledger, the task report and the review diff. Accepted
W3-01 modules untouched. Evidence: `.venv/bin/python -m pytest
tests/intel/test_ontology.py -q` -> **31 passed**; regression sanity
`.venv/bin/python -m pytest tests/intel -q` -> **137 passed** (full suite
reserved for the End-of-Wave gate).

**Call spend (recorded per task constraint; time not yet measured):**
measured calls this task (architect-provided, supersedes the round-1
estimates): `implementer` $0.1794 / 40 steps, `reviewer-task` $0.1824 / 13
steps. This round-2/3 implementer run: not measured at write time (recorded
as unmeasured rather than estimated). Wall-clock time: not measured.

**Decisions:** D-010 (CIK = registrant, ticker+series = ETF, real evidence),
D-011 (fingerprint-qualified binding versions), D-012 (constructor
validation), D-013 (conservative embedded-ticker rejection + strict hint+class
pinning), D-014 (fixture honesty).

**Round 2 — `reviewer-task` verdict: FAIL** (alternate paths inside the SAME
stated invariants; architect confirmed at `ontology.py` lines 795-845,
1010-1105, 1446-1480). All six findings classified must-fix-in-W3-02.

| # | Finding (reviewer) | Fix (round 2/3) | Regression test |
|---|---|---|---|
| 1 | direct `Ontology(entities)` accepted arbitrary `cik="9990000001"` (build validated, constructor did not) | universal source validation: every entity CIK needs a validated `CikEvidence` binding (ticker/CIK/source/captured titles) cross-checked against the entity -- loader rows or bundled evidence are the only seams; no nominal `verified=True` bypass | `test_direct_constructor_requires_validated_cik_evidence` |
| 2 | canonical version recomputed from a modified seed kept `1.0.0` across fresh processes | `_CANONICAL_SEED_DIGEST` pinned immutably (literal, never recomputed from `_SEEDS`); `build_ontology` fails on seed drift; direct bindings lift to `1.0.0+<fp>`; cache reset re-pins from the constant | `test_canonical_seed_digest_is_pinned_not_recomputed` (two simulated seed weight variants + fresh registry/canonical-cache reset) |
| 3 | `"PSQ-Ventures ..."` and `"PSQ ventures ..."` bypassed the uppercase-space guard | total bare-ticker rule: full-string ticker mention or same-entity canonical name/alias evidence only, anything else `NoCanonicalEntity` (incl. `"PSQ, up 2% today"`); no regex arms race; ambiguous tokens keep their class/hint requirements | `test_bare_ticker_in_free_text_requires_full_string_or_canonical_name` |
| 4 | Alpaca name == ticker (casefolded) turned `SH`/`DOG`/`AI`/`MO`/`ALL`/`KEY` into name evidence | ticker-identical aliases/names excluded as name surfaces in every path (resolution, alias lookup, source-title checks) | `test_ticker_identical_names_never_disambiguate_any_ambiguous_ticker` (all 6) |
| 5 | `load_company_tickers` discarded titles (preloaded path accepted a Microsoft title for `AAPL`); `titles.setdefault` hid a conflicting fund title | loader returns title+provenance-preserving `CikEvidence` rows; raw and preloaded mapping paths both title-validate; every source title validated (company + fund, no `setdefault` hiding); bare `{TICKER: cik}` maps refused | `test_source_titles_survive_the_loader_and_every_path_validates` |
| 6 | `README.md:1294` still called the synthetic fixture "official" | documentation corrected (README/README_SIMPLE/CHANGELOG); fixture PROVENANCE labels left clear and unchanged; no tests coupled to doc formatting | doc-only (per constraint) |

**Round 2/3 execution (this run):** regressions written first (pre-fix run
red at import, then green), fixes limited to the same allowed W3-02 files:
`src/intel/ontology.py`, `tests/intel/test_ontology.py`, `README.md`,
`README_SIMPLE.md`, `CHANGELOG.md`, `Decisions.md`, this ledger, the task
report and the review diff. Accepted W3-01 modules (`models.py`, `store.py`)
untouched. Existing assertions updated only where the prescribed round-2
rules supersede them (determinism probe text uses canonical names;
`"PSQ, up 2% today"` now rejects; mapping seam calls use titled rows so they
test their stated invariant rather than bare-map refusal). Evidence (exact
command only, no broad suite per constraint):
`.venv/bin/python -m pytest tests/intel/test_ontology.py -q` -> **36 passed**.

**Decisions (round 2):** D-015 (universal `CikEvidence` binding), D-016
(pinned canonical digest), D-017 (total bare-ticker rule, supersedes
D-013(a)), D-018 (ticker-identical names carry no evidence), D-019 (loader
titles preserved; every mapping path title-validates).

**Backlog (recorded, not expanded into this fix):** `__all__` exports
`entities_by_cik` with no module-level function behind it (only the
`Ontology.entities_by_cik` method) -- `from src.intel.ontology import *`
raises `AttributeError`. Not a current W3-02 invariant; see `Decisions.md`
backlog.

**Round 3 — `reviewer-task` verdict: FAIL** (3 named gaps). **Owner
exception: explicitly authorized ONE extra bounded fix round after the third
audit FAIL -- scoped to the 3 named gaps below only, not an acceptance
waiver, no other item touched, no accepted W3-01 / W3-02 behavior changed.**

| # | Finding (reviewer, round 3) | Fix (owner-authorized bounded round) | Regression test |
|---|---|---|---|
| 1 | `CikEvidence` accepted any source string and empty titles; the direct constructor trusted it; the round-2 test itself accepted `FAKE9990000001` after the label `"sec.gov filing-index"` -- a NOMINAL trust flag under another name | explicit acquisition-boundary trust (D-020): `CikEvidence` validates the SEC source URL/type (real `https://www.sec.gov/` URL or closed provenance -- free strings refused) and requires mandatory non-empty issuer titles; rows are minted at the acquisition boundary only (loaders / bundled captured identities), so hand-built rows -- even well-formed ones -- can never attest identity; the public `Ontology` constructor compares against the actual official trusted rows (`_OFFICIAL_IDENTITIES`, names included) instead of trusting caller rows; bundled rows carry names (registrant `PROSHARES TRUST` vs individual ETF series names distinct) so a known ticker+CIK pair is never reused with an arbitrary fake `legal_name`; SEC rows outside the approved captured set are refused (honest limitation, reported not worked around) while the official `company_tickers.json` mapping integration stays as the controlled seam | `test_direct_constructor_requires_validated_cik_evidence` (rewritten: arbitrary strings / missing titles / hand-built rows / non-snapshot rows / fake `legal_name` all REJECT; seam + corroborating-row positives kept), `test_bundled_identity_rows_carry_registrant_and_series_names` |
| 2 | `load_sec_fund_metadata` retains `registrant_title` but `build` dropped it when `series_name` existed, and dropped ALL titles when `series_id` existed without `series_name` | registrant titles kept on every row (never dropped) and checked against the registrant binding while series/issuer titles check against the entity (D-021); a conflicting registrant can never hide behind a correct company/series title; a missing series name binds only with an explicit verified series identity (the approved captured `ticker+series_id+class_id` triple) | `test_registrant_title_checked_against_registrant_binding`, `test_missing_series_name_requires_verified_series_identity` |
| 3 | `Decisions.md` D-002 claimed the (synthetic) fixture was official grounding and "everything else below stands" contradicted the later retraction | old claim marked **SUPERSEDED / RETRACTED in place** at both sites (status line + residual-gap paragraph; original wording preserved struck-through for the audit trail; D-014 governs; no contradictory authority stands) | doc-only (`Decisions.md` D-002, D-022) |

**Round-3 execution (this run):** reproductions written and observed first
(all 6 gap paths accepted pre-fix), then regressions and fixes limited to the
allowed W3-02 files: `src/intel/ontology.py`, `tests/intel/test_ontology.py`,
`tests/intel/fixtures/*` (PROVENANCE sidecar note only), `Decisions.md`,
`README.md`, `README_SIMPLE.md`, `CHANGELOG.md`, this ledger, the task report
and the review diff. Accepted W3-01 modules untouched. Evidence (exact
command only, no full suite per constraint):
`.venv/bin/python -m pytest tests/intel/test_ontology.py -q` -> **39 passed**
(36 prior + 3 new regressions; the round-2 gap-1 test rewritten to REJECT the
formerly-accepted `FAKE9990000001` path rather than to accept it). Reviewer
re-runs the same command.

**Decisions (round 3):** D-020 (minted rows + comparison against approved
captured identities; honest limitation: SEC identities captured-only, official
mapping integration retained), D-021 (registrant vs series title bindings +
verified series identity), D-022 (owner-authorized bounded fix round; D-002
retraction made explicit).

**Economics (measured, architect-provided; recorded verbatim):** current
measured economics: 6 calls, role spend $1.1555, role wall 6806.840s, 0
step-limit, 0 task-PASS/frontier-FAIL; actual session
`01a18090-38cd-709c-ae5c-9561fd69a689`. Prior current calls: `implementer`
$0.1987 / 39 steps, `reviewer-task` $0.2262 / 10 steps. (Earlier rounds:
`implementer` $0.1794 / 40 steps, `reviewer-task` $0.1824 / 13 steps at the
round-1 record.)

## Residual gaps / follow-ups (loud, not silent)

- **Closed by round 1:** real `PSQ`/`PSQH`/ETF CIKs are now grounded in
  verified SEC filing-index evidence
  (`tests/intel/fixtures/sec_fund_metadata_evidence.json` + PROVENANCE);
  `test_psq_vs_psq_holdings_never_collide` proves I1 on real values.
- **Remaining:** `AAPL`/`MSFT` (and every other non-evidence seed) keep
  `cik=None` by design — no verifiable source captured; W3-03 may inject the
  official `company_tickers.json` fetched by `src/macro.py:433-489` through
  `build_ontology(company_tickers=...)` (title-verified, fail-closed).
- **Honest limitation (round 3, D-020/D-021):** SEC fund-metadata identities
  are limited to the approved offline captured set
  (`_OFFICIAL_IDENTITIES`: 5 tickers / 2 CIKs). Untrusted extra SEC rows are
  refused; a new fund or a captured-missing series name needs a new approved
  capture (fixture + identity table updated together). The official
  `company_tickers.json` mapping integration is unchanged and remains the
  acquisition seam for company CIKs. Direct `Ontology(...)` construction
  binds only the captured identities.
- **Known conservative false positives (accepted, D-013/D-017):** any bare
  ticker mention inside free text without same-entity canonical name evidence
  is rejected ("PSQ Climbs As Nasdaq Falls", "PSQ, up 2% today"); bare
  uppercase `AI`/`MO`/`ALL`/`KEY` in prose-like capitalised text raise
  `AmbiguousEntity`. Gate 1 rejects these; documented, not silent --
  `resolve_exact`/canonical aliases are the escape hatches.
- **Alpaca exact quoted names** are injected at W3-10 integration (seam ready;
  D-003).
- **Commit anchor for `SPEC-W3-02`** exists only after the architect commits
  this change set post-review (D-009); until then the item's anchor is the task
  start SHA `015036b5` plus the review diff.
