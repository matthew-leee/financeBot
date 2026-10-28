# W3-02 Task Report — Entity & ETF Macro-Driver Ontology (`SPEC-W3-02`)

**Final goal:** production-ready, risk-adjusted net-profitable autonomous
multi-asset trading and prediction-market platform (financeBot, `FBOT-01..09` /
`RD-01..08`). This task closes exactly `SPEC-W3-02` (`FBOT-04(a)`, `RD-08`) of
`specs/WAVE-3-intel-engine-v2.md:157-236`. Waves 1–2 and `SPEC-W3-01` are
inherited (`PASS @ 015036b5f207c842387087a033dc284dcb8f3c00`), not re-audited.

**Current state:** `reviewer-task` round 3 = **FAIL** (3 named gaps:
nominal `CikEvidence` trust, registrant/series title drops, contradictory
D-002 fixture-authority claim). **Owner explicitly authorized ONE extra
bounded fix round** after the third audit FAIL -- scoped to exactly those 3
named gaps, **not an acceptance waiver**; fix round applied (this run) on top
tof task start HEAD `015036b5f207c842387087a033dc284dcb8f3c00` (change set
intentionally **uncommitted**, D-009). Awaiting reviewer re-run of the same
evidence command + frontier review -- **not claimed closed**; **no production
readiness claim until the gates run**.

## Reviewer scope (one item — within the ≤2-items-per-call rule)

| ID | Evidence command (reviewer runs itself) | Implementer-observed result |
|---|---|---|
| `SPEC-W3-02` | `.venv/bin/python -m pytest tests/intel/test_ontology.py -q` | `39 passed in 0.18s` (31 after round 1, 36 after round 2, + 3 round-3 regressions) |

No broad suite run this round per the task constraint (`No broad tests`);
the wave-level commands remain reserved for the End-of-Wave gate.

**Task start HEAD:** `015036b5f207c842387087a033dc284dcb8f3c00` (clean tree).
**Diff for review:** `artifacts/research/W3-02-review.diff` (`git diff` for
tracked changes + full content of untracked additions, self excluded).

## Round-1 reviewer FAIL -> fix map (regressions written first)

| FAIL finding | Fix | Regression test |
|---|---|---|
| I1 default `PSQ`/`PSQH` CIKs both `None`, only synthetic proof | real documentary CIKs: ProShares Trust `0001174610` (`PSQ`/`SH`/`DOG`/`RWM` share classes) and PSQ Holdings Inc `0001847064` (`PSQH`), transcribed from verified SEC filing-index pages into the source-provenanced excerpt fixture (URLs + actual UTC check date `2026-10-28T04:22:37Z`, labelled extracts, not raw API responses). CIK = registrant; ticker + series/class = ETF — CIK uniqueness is NOT enforced across ETF share classes | `test_psq_vs_psq_holdings_never_collide`, `test_sec_fund_metadata_evidence_is_traceable`, `test_two_entities_never_merge_but_etf_share_classes_may_share_a_cik` |
| I2 public `Ontology` constructor bypassed validation (duplicate aliases/order, first-match wins) | constructor runs full never-merge / zero-CIK / duplicate-id / duplicate-alias validation and deterministic `entity_id` ordering | `test_direct_constructor_runs_full_validation` |
| I4 `extra_entities` weight changes shared `1.0.0` | base `1.0.0` only for the canonical seed binding; any custom binding reports `1.0.0+<sha256 content fingerprint[:16]>` | `test_binding_version_fingerprint_separates_custom_ontologies` |
| silent wrong identity `resolve('PSQ Ventures announces acquisition', ticker_hint='PSQ')` -> ETF | conservative rejection of a ticker embedded in an unrecognised proper name without a canonical alias (`NoCanonicalEntity`); standalone unambiguous `PSQ` still resolves | `test_embedded_ticker_without_canonical_alias_is_rejected` |
| bare `SH` hint without `asset_class` passed | ambiguous pin requires class-qualified hint (`"etf:SH"`/full id) OR bare hint + `asset_class` OR disambiguating alias; bare hint and `asset_class` alone never pin | `test_bare_hint_or_asset_class_alone_never_pins_ambiguous`, `test_ambiguous_ticker_resolves_with_hint_plus_class_or_alias` |
| `AI`/`MO`/`ALL`/`KEY` empty instead of `AmbiguousEntity` | bare ambiguous uppercase tokens raise `AmbiguousEntity`; never silently dropped | `test_bare_ambiguous_tokens_are_never_silently_dropped` |
| arbitrary `extra_entities` CIK trusted without source; mapping issuer title ignored; zero string CIK accepted | unsourced extra CIKs refused (sources: bundled evidence / fund metadata / company mapping, all must agree); mapping `title` verified against entity name surfaces; `0000000000` rejected everywhere | `test_extra_entity_cik_requires_authoritative_source`, `test_mapping_issuer_title_must_match_entity`, `test_zero_cik_is_rejected_everywhere` |
| normalised Alpaca keys collide last-write-wins | normalised-key collisions fail closed in both the Alpaca and company-mapping seams | `test_normalized_mapping_key_collisions_fail_closed` |
| "official" fixture hand-transcribed from mocks; README claims overstate | fixture renamed `company_tickers_synthetic_example.json`, explicitly SYNTHETIC (transcribed from in-repo mocks, no authority, earlier claim retracted); real evidence separated into `sec_fund_metadata_evidence.json` + PROVENANCE; README/README_SIMPLE/CHANGELOG claims corrected | `test_company_tickers_example_fixture_is_explicitly_synthetic`, `test_sec_fund_metadata_evidence_is_traceable` |

## Round-2 reviewer FAIL -> fix map (regressions written first)

| FAIL finding | Fix | Regression test |
|---|---|---|
| 1. direct `Ontology(entities)` accepted arbitrary `cik="9990000001"` | universal source validation: `CikEvidence` evidence binding required + cross-checked (ticker/CIK/title) in the constructor; official-injection seam preserved; no `verified=True` bypass | `test_direct_constructor_requires_validated_cik_evidence` |
| 2. canonical version recomputed from modified seed kept `1.0.0` across processes | `_CANONICAL_SEED_DIGEST` pinned immutably; build fails on drift, direct bindings lift to `1.0.0+<fp>`; cache reset re-pins from the constant | `test_canonical_seed_digest_is_pinned_not_recomputed` (2 weight variants + fresh registry/cache reset) |
| 3. `"PSQ-Ventures ..."`/`"PSQ ventures ..."` bypassed the guard | total bare-ticker rule: full-string or same-entity canonical name evidence, else `NoCanonicalEntity`; ambiguous tokens keep class/hint requirements | `test_bare_ticker_in_free_text_requires_full_string_or_canonical_name` |
| 4. ticker-identical Alpaca names became name evidence | excluded as name surfaces in every path | `test_ticker_identical_names_never_disambiguate_any_ambiguous_ticker` (all 6) |
| 5. loader discarded titles; `titles.setdefault` hid conflicts | `load_company_tickers` preserves title+provenance (`CikEvidence` rows); all raw/preloaded paths title-validate; all source titles checked; bare `{TICKER: cik}` maps refused | `test_source_titles_survive_the_loader_and_every_path_validates` |
| 6. README.md:1294 said "official" for the synthetic fixture | corrected (README/README_SIMPLE/CHANGELOG); fixture labels clear; no formatting-coupled tests | doc-only |

Existing assertions updated only where the prescribed round-2 rules supersede
them (determinism probe uses canonical names; `"PSQ, up 2% today"` now
rejects; mapping seam calls use titled raw rows so each test exercises its
stated invariant). Backlog recorded, not expanded: `__all__` exports
`entities_by_cik` without a module-level function (see `Decisions.md`).

## Round-3 reviewer FAIL -> fix map (owner-authorized ONE extra bounded round;
reproductions written and observed before any change)

| FAIL finding | Fix | Regression test |
|---|---|---|
| 1. `CikEvidence` accepts any source string and empty titles; the direct constructor trusts it; the test itself accepts `FAKE9990000001` after the label `"sec.gov filing-index"` -- a NOMINAL trust flag under another name | explicit acquisition-boundary trust (D-020): source must be a real `https://www.sec.gov/` URL or a closed provenance (free strings refused), issuer titles are mandatory, rows are minted only at the acquisition boundary (hand-built rows -- even well-formed -- refused), the public constructor compares against the official captured rows (`_OFFICIAL_IDENTITIES`, registrant + series names), and SEC rows outside the captured set are refused (honest limitation; official mapping integration retained) | `test_direct_constructor_requires_validated_cik_evidence` (rewritten to REJECT the formerly-accepted path), `test_bundled_identity_rows_carry_registrant_and_series_names` |
| 1b. bundled rows were title-less, so a known ticker+CIK pair could be reused with an arbitrary fake `legal_name` | bundled rows carry names (registrant `PROSHARES TRUST` vs individual ETF series names distinct); a captured ticker+CIK pair binds exactly one name | `test_bundled_identity_rows_carry_registrant_and_series_names` (+ constructor cases) |
| 2. `build` drops `registrant_title` when `series_name` exists; drops ALL titles when `series_id` exists without `series_name` | registrant titles kept on every row and checked against the registrant binding, series/issuer titles against the entity (distinct bindings); conflicting registrant never hides behind a correct company/series title; a missing series name binds only with an explicit verified series identity (captured `ticker+series_id+class_id`) | `test_registrant_title_checked_against_registrant_binding`, `test_missing_series_name_requires_verified_series_identity` |
| 3. `Decisions.md` D-002 claims the synthetic fixture is official; "everything else below stands" contradicts the later retraction | old claim marked **SUPERSEDED / RETRACTED in place** (status line + residual-gap paragraph; struck-through original preserved; D-014 governs; no contradictory authority) | doc-only |

No unrelated backlog fix; no accepted W3-01 / earlier W3-02 behavior changed
(the only rewritten assertion is the round-2 gap-1 test's former "ok" case,
which the round-3 audit explicitly required to flip from accept to reject --
it was NOT softened to accept fake issuer evidence).

## Files (round-1 fix set — W3-02 files only)

| File | Change |
|---|---|
| `src/intel/ontology.py` | fixes: evidence CIKs + share-class never-merge rule, validated constructor, fingerprint-qualified binding versions, embedded-ticker rejection, strict hint+class pinning, ambiguous-token scan, sourced-CIK binding + title verification + zero-CIK refusal, `load_sec_fund_metadata`/`FundShareClass`/`entities_by_cik` |
| `tests/intel/test_ontology.py` | 31 offline tests: 6 required + regressions for every FAIL finding + negatives/boundaries |
| `tests/intel/fixtures/sec_fund_metadata_evidence.json` | new — source-provenanced SEC filing-index excerpts (PSQ/SH/DOG/RWM/PSQH), URLs + check date, extracts-not-API label |
| `tests/intel/fixtures/sec_fund_metadata_evidence.PROVENANCE.md` | new — evidence provenance + explicit gaps (series names captured only for PSQ) |
| `tests/intel/fixtures/company_tickers_synthetic_example.json` | renamed from `company_tickers_official_extract.json` — explicit synthetic seam test data |
| `tests/intel/fixtures/company_tickers_synthetic_example.PROVENANCE.md` | rewritten — SYNTHETIC label, retracted authority claims, honest description of origin |
| `README.md`, `README_SIMPLE.md`, `CHANGELOG.md` | corrected claims (CIK sources, share-class rule, pinning rule, binding versions) |
| `Decisions.md` | D-002 amended; D-010..D-014 recorded |
| `artifacts/research/WAVE-3-execution-ledger.md` | reviewer FAIL record, round-1 fix map, spend, decisions |
| `artifacts/research/W3-02-task-report.md` | this file |
| `artifacts/research/W3-02-review.diff` | regenerated review artifact |

**Not touched:** `src/intel/models.py`, `src/intel/store.py`,
`src/intel/__init__.py`, `tests/intel/test_intel_store.py` (accepted W3-01).
Public spec APIs preserved: `resolve_exact` / `resolve` / `driver_exposure`
signatures and determinism are unchanged (additive keywords only).

## Invariant → enforcement map (adversarial checklist for `reviewer-task`)

| Invariant | Enforced at | Bypass hunt |
|---|---|---|
| I1 never-merge (`PSQ` vs `PSQH`) | real evidence CIKs (`0001174610` vs `0001847064`) + `_check_never_merge` name-surface refusal + CIK-share rule (only ETF share classes) + `resolve` longest-surface greedy | enforced in `Ontology.__init__` too, so direct construction cannot bypass; `entity_by_cik` on the trust CIK raises `AmbiguousEntity` instead of guessing |
| I2 determinism | pure pattern matching; sorted entities/surfaces in the constructor; explicit result sort; no randomness/LLM | `DEFAULT_ONTOLOGY` built once from literals; `build_ontology()` rebuild equality tested; constructor input order provably irrelevant (`test_direct_constructor_runs_full_validation`) |
| I3 configured-universe coverage | `test_every_configured_symbol_has_ontology_entry` fails CI with explicit `ontology_gap:` list | coverage loops `config.CORE_UNIVERSE ⊕ config.HEDGE_UNIVERSE` (11 symbols asserted), class-pinned lookups |
| I4 driver links are data + version binding | seed table + `models.DriverLink` validation + `_content_fingerprint` (sha256 over full content) | canonical seed = `1.0.0`; every changed byte is `1.0.0+<fp>` (`test_binding_version_fingerprint_separates_custom_ontologies`) |
| I5 unknown rejected, never created | `resolve_exact`/`_lookup_symbol` raise `NoCanonicalEntity`; no entity factory | tested incl. registry-size stability |
| No invented CIK | seeds carry only `_EVIDENCE_CIKS` (source-provenanced); binding requires agreement of all sources; `_normalize_cik` rejects bools/bad strings/zero; `extra_entities` CIKs need corroboration | `test_only_evidence_backed_ciks_are_set_by_default`, `test_zero_cik_is_rejected_everywhere`, `test_extra_entity_cik_requires_authoritative_source` |
| Never guess ambiguous tickers | `_pinned_ticker_entities` (hint+class or alias only), `_AMBIGUOUS_TOKEN_PATTERN` scan, embedded-ticker rejection | `test_bare_hint_or_asset_class_alone_never_pins_ambiguous`, `test_bare_ambiguous_tokens_are_never_silently_dropped`, `test_embedded_ticker_without_canonical_alias_is_rejected` |
| Version persisted into events | `IntelEvent.ontology_version` (W3-01 validation) + store round-trip | `test_ontology_version_is_stable_and_persisted` |

**Silent-fallback hunt:** the resolver has no default-value path — every
unresolvable input raises or returns the empty tuple; `cik` absence stays
`None` (never zero-filled); normalised-key collisions raise instead of
last-write-wins; a shared registrant CIK lookup raises `AmbiguousEntity`
instead of selecting the first.

## Decisions / tradeoffs (full detail in `Decisions.md`)

1. Python 3.11+ (D-001). 2. CIK never invented; evidence + mapping sources
must agree (D-002 amended, D-010). 3. Alpaca-name seam (D-003). 4. Strict
ambiguous pinning: hint+class or alias (D-004 as amended by D-013).
5. `SARK` link (D-005). 6. "DGS" reading (D-006). 7. crypto id form (D-007).
8. Test doubles for seam proofs only (D-008). 9. Uncommitted per constraint
(D-009). 10. CIK = registrant / ticker+series = ETF, real evidence (D-010).
11. Fingerprint-qualified binding versions (D-011). 12. Constructor-level
validation (D-012). 13. Conservative embedded-ticker rejection (D-013,
superseded in part by D-017). 14. Fixture honesty (D-014). 15. Universal
`CikEvidence` binding (D-015). 16. Pinned canonical digest (D-016). 17. Total
bare-ticker rule (D-017). 18. Ticker-identical names carry no evidence
(D-018). 19. Loader titles preserved, every path title-validates (D-019).

## Blockers / residual gaps (loud)

- **Not closed:** awaiting `reviewer-task` round 3 and frontier review; this
  report claims only that the six named round-2 gaps are fixed with
  regressions, nothing more.
- **Known conservative false positives (accepted, D-013/D-017):** any bare
  ticker mention inside free text without same-entity canonical name evidence
  is rejected ("PSQ Climbs As Nasdaq Falls", "PSQ, up 2% today"); capitalised
  prose containing bare `AI`/`MO`/`ALL`/`KEY` raises `AmbiguousEntity`. This
  is the reviewed tradeoff (conservative rejection over silent wrong
  identity); `resolve_exact` or canonical aliases are the documented escape
  hatches. One residual edge: when the text elsewhere contains a canonical
  name for the entity, a bare ticker in a foreign-looking phrase is still
  admitted (the rule is text-level corroboration, not proximity).
- **Backlog (not a current invariant):** `__all__` exports `entities_by_cik`
  without a module-level function (only the `Ontology.entities_by_cik`
  method) -- `import *` raises `AttributeError`; recorded, not fixed here.
- **Honest limitation (round 3, D-020/D-021):** SEC fund-metadata identities
  are limited to the approved offline captured set (5 tickers / 2 CIKs);
  untrusted extra SEC rows are refused and a missing series name binds only
  with the captured series identity -- extending either needs a new approved
  capture. The official `company_tickers.json` mapping integration is
  unchanged (the controlled acquisition seam for company CIKs); direct
  `Ontology(...)` construction binds only the captured identities. The mint
  is a module-private Python capability convention, not a security boundary;
  the substantive trust anchors are source validation, mandatory titles and
  the comparison against the captured identities.
- **`AAPL`/`MSFT` CIKs** deliberately absent from the canonical seed (no
  verifiable captured source — the example fixture is explicitly synthetic).
  W3-03 may inject the official `company_tickers.json` mapping
  (title-verified) before Wave 3 exit.
- **Economics (measured, architect-provided; recorded verbatim):** current
  measured economics: 6 calls, role spend $1.1555, role wall 6806.840s, 0
  step-limit, 0 task-PASS/frontier-FAIL; actual session
  `01a18090-38cd-709c-ae5c-9561fd69a689`. Prior current calls: `implementer`
  $0.1987 / 39 steps, `reviewer-task` $0.2262 / 10 steps. Earlier round-1
  record: `implementer` $0.1794 / 40 steps, `reviewer-task` $0.1824 / 13
  steps.
