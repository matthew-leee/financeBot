# RD-08 — Adversarial fixtures, leakage proof, and Wave 3 closure

**Date:** 2026-12-05. This artifact verifies entity disambiguation, vintage
immutability, point-in-time (PIT) anti-lookahead, duplicate/clickbait
rejection, and the Wave 3 exit-criteria invariants using a checked-in,
100% synthetic, non-licensed corpus and a deterministic offline evaluator.
It is **not** a profitability claim and **not** a self-certification: the
closure item this artifact accompanies is marked
`PENDING INDEPENDENT REVIEWER GATE` everywhere below and `SPEC-W3-12` is
never recorded here as already accepted.

---

## 1. Executive summary & scope

This note covers the offline adversarial harness for the RD-08 item of
Wave 3 (`FBOT-04`, `RD-08`). The practice suite is three runnable pieces:

- `tests/intel/fixtures/rd08_adversarial_corpus.json` — the checked-in
  corpus: 8 adversarial fixture classes, 40 `entity_disambiguation_cases`,
  and a `pinned_summary` that must equal the evaluator output verbatim.
- `src/intel/eval_rd08.py` (`EVAL_RD08_VERSION = "1.0.0"`) — pure,
  deterministic, fully offline; temporary `IntelStore` /
  `PointInTimeFeatureStore` instances live under
  `tempfile.TemporaryDirectory()` in `/tmp`, so running it never creates
  files in the repository. CLI:
  `python -m src.intel.eval_rd08` prints canonical JSON and exits `0` iff
  `report.all_passed` else `1`.
- `tests/intel/test_rd08_adversarial.py` — pytest suite: one dedicated
  test per adversarial class, evaluator exact-match (pinned summary +
  this document), determinism (two runs byte-identical), no-network /
  no-LLM import checks, and independent Wave 3 exit-criteria probes.

**Result (recomputed, never hand-estimated).** Running

```bash
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m src.intel.eval_rd08
```

exits `0` with `all_passed = true` and `leakage_violations = 0`. Entity
disambiguation over the 40 labeled cases is exact (see §3). The corpus
provenance is `non_licensed_synthetic_public_fact`, created `2026-12-05`,
with zero copyrighted wire text; `ontology_version = "1.0.0"` and
`filter_version = "4g-v1"` match the production modules.

Scope is deliberately narrow: the harness exercises the production
modules in-process (`Ontology`, `apply_filter`, `IntelStore`,
`IntelService`, `PointInTimeFeatureStore`, `derive_macro_features`,
`materialize_macro_features`, `parse_8k_events`, `parse_form4_xml`)
under the `D-029` / `D-030` loader-boundary trust model (strict
validation at external/loader/disk boundaries; in-process Python
callers trusted; no in-process DRM). No network call is made anywhere and
`config.LLM_MODEL` is untouched (`z-ai/glm-5.3-flash`).

---

## 2. Adversarial fixture suite — all 8 classes

Every row below was executed by `python -m src.intel.eval_rd08`
(`src/intel/eval_rd08.py:895`) against the production modules and
recorded `PASS`. Case counts are the evaluator's `cases_tested` and are
pinned in `pinned_summary`.

| # | Fixture class | Cases | Target production modules | Invariant proved | Result |
|---|---|---:|---|---|---|
| 1 | `psq_vs_psqh` | 10 | `src/intel/ontology.py:156` (`resolve_exact`), `src/intel/ontology.py:206` (`resolve`), `src/intel/service.py:211` (`ingest`), `src/intel/service.py:591` (`derive_intel_features`) | `etf:US:PSQ` (CIK `0001174610`) vs `equity:US:PSQH` (CIK `0001847064`) never collide; PSQH news ingested via `IntelService.ingest` + `derive_intel_features(symbols=["PSQ", "PSQH"], as_of=...)` yields all five symbol-scoped `intel:*_missing == 1.0` for `PSQ` while `PSQH` receives its own `intel:*` features. The 2 market-wide macro fields (`intel:gpr_shock_z`, `intel:gdelt_shock_intensity`, `src/intel/service.py:67`) are excluded by design — they are shared market features, not symbol-scoped ones. | PASS |
| 2 | `fred_same_day_revisions` | 5 | `src/intel/features.py:316` (`derive_macro_features`), `src/data.py:652` (`PointInTimeFeatureStore`) | Same-day FRED revisions (`DFII10` observation `2026-03-05`, `rev-1` at `2026-03-06T08:00` value `1.5`, `rev-2` at `2026-03-06T18:00` value `1.75`): both vintages retained append-only, `rev-1` `available_at` immutable, `derive_macro_features(..., as_of=T1)` returns `1.5`, `as_of=T2` returns `1.75`, and `T1` still returns `1.5` after `rev-2` is ingested. | PASS |
| 3 | `sec_acceptance_vs_filing` | 10 | `src/intel/connectors/sec_edgar.py:242` (`parse_8k_events`), `src/intel/connectors/sec_edgar.py:485` (`parse_form4_xml`), `src/intel/store.py:1980` (`events_as_of`), `src/intel/connectors/sec_edgar.py:39` (`FALLBACK_LAG_DAYS = 1.0`) | Case A: `acceptanceDateTime = 2026-03-09T21:15:00Z` is honored exactly; `events_as_of(T_before_acceptance)` excludes the 8-K, `events_as_of(T_at_acceptance)` includes it. Case B: `acceptanceDateTime` missing falls back **conservatively, never to the filing date** — the 8-K default is `FALLBACK_LAG_DAYS = 1.0` (`2026-03-09` filing → `2026-03-10T00:00Z`), an explicit `fallback_lag_days=3.0` call yields `2026-03-12T00:00Z`, and neither is visible on `2026-03-09T00:00Z`. Form 4 missing-acceptance uses the conservative `+3d` lag (`transaction_date 2026-03-05` → `2026-03-08T00:00Z`); an explicit `acceptance_time` is honored verbatim. | PASS |
| 4 | `republished_wire_duplicate` | 2 | `src/intel/filter.py:575` (`apply_filter`), `src/intel/store.py` (`IntelStore.insert_rejected` / `counts`) | Original (`reuters.com`, Tier-2) passes all 4 gates (`passed=True`). Republished copy (same normalized title + entities + content hash, brand-new Tier-2 URL `apnews.com`, 1 hour later) rejects at Gate 3 with `reason = "gate3_duplicate"` and `novelty = 0.0`, and the rejection is recorded in `IntelStore.rejected`. | PASS |
| 5 | `tier3_clickbait` | 10 | `src/intel/filter.py:36` (`FILTER_VERSION`), `src/intel/filter.py:40` (`SOURCE_TIERS`), `src/intel/filter.py:575` (`apply_filter`) | All 10 Tier-3 / spoof URLs (`fool.com`, `seekingalpha.com`, `zacks.com`, `benzinga.com`, `marketbeat.com`, `yahoo.com`, `nasdaq.com`, subdomain `sub.seekingalpha.com`, backslash spoof `https://seekingalpha.com\@sec.gov/`, userinfo spoof) reject at Gate 2: `gate == 2`, `passed == False`, `reason` in `{"gate2_banned_tier3", "gate2_unknown_domain"}` (the two actual 4g-v1 codes), each recorded in `IntelStore.rejected`. | PASS |
| 6 | `ambiguous_tickers` | 20 | `src/intel/ontology.py:206` (`resolve`), `src/intel/filter.py:575` (`apply_filter`) | Unpinned (`SH`, `DOG`, `AI`, `MO`, `ALL`, `KEY` bare mentions) raise `AmbiguousEntity` / `NoCanonicalEntity` and are rejected `gate1_entity_ambiguous` / `gate1_no_canonical_entity` by `apply_filter` with the mention carried in `raw["mention_text"]`. Disambiguated (`ProShares Short S&P500 (SH)`, `ProShares Short Dow30 (DOG)`, `C3.ai (AI)`, `Altria (MO)`, `Allstate (ALL)`, `KeyCorp (KEY)`, and `ticker_hint + asset_class` pins) resolve cleanly to the exact canonical `entity_id`. | PASS |
| 7 | `macro_retroactive_revision` | 5 | `src/intel/features.py:316` (`derive_macro_features`), `src/intel/features.py:356` (`materialize_macro_features`), `src/data.py:652` (`PointInTimeFeatureStore`) | A revision arriving at `T_rev = 2026-03-09T08:00Z` that revises the `2026-03-05` `DFII10` observation (`1.5` → `1.9`): features queried/materialized at `T_before = 2026-03-06T12:00Z` are **bit-for-bit unchanged** (values and `revision_id`s) before and after the revision is ingested (zero retroactive rewrite), `as_of = T_after` produces the updated value with a new `revision_id`, and both vintages remain retained. | PASS |
| 8 | `future_dated_event` | 4 | `src/intel/models.py:249` (`IntelEvent`), `src/intel/service.py:211` (`ingest`), `src/intel/store.py:1980` (`events_as_of`), `src/data.py:652` (`PointInTimeFeatureStore.query_asof`) | Subcase A: `available_at < event_time` (causally impossible) raises `IntelValidationError` / `ValueError` at construction (counted as error, never stored). Subcase B: `available_at > as_of` (future availability) is skipped cleanly by `IntelService.ingest(..., as_of=T)` (`skipped_future` counted, `ingested == 0`), excluded from `IntelStore.events_as_of(T)`, and excluded from `PointInTimeFeatureStore.query_asof(..., as_of=T)` — zero leakage. | PASS |

Headline coverage note for class 1: the corpus includes the required
adversarial headlines `"PSQ Holdings reports Q3 revenue growth today"`,
`"PublicSquare expands merchant network in outlook weeks ahead"`,
`"PSQ Holdings announces acquisition today"`,
`"ProShares Short QQQ (PSQ) inverse Nasdaq-100 ETF tracks daily move
today"`, the full-string mentions `"PSQ"` / `"PSQ Holdings"` /
`"PublicSquare"`, and the bare-prose trap
`"PSQ Ventures announces acquisition today"` (rejected
`NoCanonicalEntity` — a bare ticker inside free text is never sufficient
evidence, `D-017`).

---

## 3. Entity disambiguation metrics & leakage proof

Metrics below are computed by `src/intel/eval_rd08.py:895` over the 40
labeled `entity_disambiguation_cases` in
`tests/intel/fixtures/rd08_adversarial_corpus.json` (21 expected-resolve
positives, 19 expected-reject negatives). They match
`rd08_adversarial_corpus.json` `pinned_summary` and
`tests/intel/test_rd08_adversarial.py` verbatim.

| Metric | Value |
|---|---|
| total_cases = 40 | 40 cases (21 positives, 19 negatives) |
| tp = 21 | 21/21 positives resolved to the exact canonical `entity_id` |
| fp = 0 | 0 wrong-entity or should-have-rejected resolutions |
| fn = 0 | 0 missed expected entities |
| tn = 19 | 19/19 negatives rejected (`AmbiguousEntity` / `NoCanonicalEntity` / empty resolve) |
| precision = 1.0 | `tp / (tp + fp) = 21 / 21` |
| recall = 1.0 | `tp / (tp + fn) = 21 / 21` |
| f1 = 1.0 | harmonic mean of precision and recall |
| psq_psqh_collisions = 0 | no `PSQ`↔`PSQH` cross-resolution in any case |
| unpinned_ambiguous_leaks = 0 | no unpinned `SH`/`DOG`/`AI`/`MO`/`ALL`/`KEY` mention resolved |
| leakage_violations = 0 | no PIT/lookahead violation: no early SEC visibility, no vintage history mutation, no retroactive derived-feature rewrite, no future-event visibility, no PSQ cross-entity feature leak |

Leakage definition: a `leakage_violation` is any of — an event visible
before its `available_at`, a later vintage overwriting an earlier
`as_of`, a derived feature materialized/queryable at an earlier `as_of`
changing after a later revision is ingested, a future-availability
record visible at an earlier decision time, or PSQ symbol features
produced from PSQH news. All five families are probed in §2 and all
tally to `0`. The `entity_disambiguation_cases` span true positives for
unambiguous entities (`AAPL`, `MSFT`, `TLT`, `BTC`, `USO`), the
`PSQ`/`PSQH` pair, disambiguated `SH`/`DOG`/`AI`/`MO`/`ALL`/`KEY`, and
`ticker_hint + asset_class` pins — plus true negatives for `PSQ`/`PSQH`
collisions, unpinned `SH`/`DOG`/`AI`/`MO`/`ALL`/`KEY`, bare-ticker prose
(`"PSQ Ventures"`, `"PSQ jumps today"`, `"PSQH rises today"`), hint-only
(no class) non-pins, bare tickers (`TLT`/`BTC`/`MSFT` in prose), and
unknown issuers (`"Acme Corp ..."`).

**Wave 3 exit invariants (programmatically verified).** The evaluator
also checks, and reports in `exit_criteria_checks`:

- `append_only_store = true` — `IntelStore` (`src/intel/store.py:917`)
  rejects `UPDATE`, `DELETE`, and `INSERT OR REPLACE` at the SQLite
  trigger level (`intel store is append-only`).
- `all_configured_symbols_in_ontology = true` — every symbol in
  `config.CORE_UNIVERSE`, `config.HEDGE_UNIVERSE`,
  `config.RATE_GUARD_SYMBOLS`, and `config.SWEEP_SYMBOL` resolves via
  `DEFAULT_ONTOLOGY` (`src/intel/ontology.py:445`); collision tickers
  `SH`/`DOG` are pinned by asset class (`etf`), and crypto pair symbols
  `BTC/USD` / `ETH/USD` resolve via their `BTC/USD` / `ETH/USD` aliases.
- `legacy_news_disabled = true` — `config.LEGACY_NEWS_ENABLED is False`
  (`FINANCEBOT_LEGACY_NEWS_ENABLED` defaults to a strict `False`).
- `llm_model_unchanged = true` — `config.LLM_MODEL` remains
  `z-ai/glm-5.3-flash`.

---

## 4. Wave 3 acceptance & evidence table

Each row lists the exact commit, the key `file:line`, the test file, and
the recorded verdict. `SPEC-W3-01`–`SPEC-W3-11` are independently
reviewer-audited `PASS`; the RD-08 closure row has not been
self-certified.

| Item | Commit | Key files | Tests | Verdict |
|---|---|---|---|---|
| SPEC-W3-01 | `015036b` | `src/intel/models.py:249`, `src/intel/store.py:917` | `tests/intel/test_intel_store.py` | PASS |
| SPEC-W3-02 | `4b1dc73` | `src/intel/ontology.py:206` | `tests/intel/test_ontology.py` | PASS |
| SPEC-W3-03 | `fc9ac08` | `src/intel/connectors/sec_edgar.py:242` | `tests/intel/test_sec_edgar.py` | PASS |
| SPEC-W3-04 | `44b3cde` | `src/intel/features.py:316` | `tests/intel/test_fred_features.py` | PASS |
| SPEC-W3-05 | `fc98b28` | `src/intel/connectors/gpr.py` | `tests/intel/test_gpr.py` | PASS |
| SPEC-W3-06 | `4a1985a` | `src/intel/connectors/gdelt.py` | `tests/intel/test_gdelt.py` | PASS |
| SPEC-W3-07 | `68d68eb` | `src/intel/connectors/polymarket.py`, `src/intel/connectors/kalshi.py` | `tests/intel/test_prediction_market_connectors.py` | PASS |
| SPEC-W3-08 | `050b14b` | `src/intel/recorder.py` | `tests/intel/test_recorder.py` | PASS |
| SPEC-W3-09 | `b956f51` | `src/intel/filter.py:575` | `tests/intel/test_filter.py` | PASS |
| SPEC-W3-10 | `d973ac7` | `config.py`, `src/news.py`, `src/execution.py`, `curate_universe.py`, `src/data.py`, `src/startup_contract.py`, `src/strategist.py`, `src/intel/service.py:196` | `tests/intel/test_intel_integration.py` | PASS |
| SPEC-W3-11 | `482db2e` | `artifacts/research/RD-01-news-quality.md`, `tests/intel/fixtures/rd01_sample_corpus.json` | `tests/intel/test_rd01_rubric.py` | PASS |
| SPEC-W3-12 | PENDING INDEPENDENT REVIEWER GATE | `src/intel/eval_rd08.py`, `tests/intel/fixtures/rd08_adversarial_corpus.json`, `tests/intel/test_rd08_adversarial.py`, `artifacts/research/RD-08-adversarial.md` | `tests/intel/test_rd08_adversarial.py` | PENDING INDEPENDENT REVIEWER GATE |

Evidence commands (offline, deterministic):

```bash
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m src.intel.eval_rd08
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest tests/intel -q -p no:cacheprovider
```

---

## 5. Explicit caveats & non-claims

- **Synthetic, non-licensed corpus.** Every headline, URL, accession
  number, XML payload, and series value in
  `tests/intel/fixtures/rd08_adversarial_corpus.json` is synthetic or a
  public fact invented for adversarial testing; it contains zero
  copyrighted wire text and is not licensed content.
- **Offline deterministic proof only.** The evaluator and tests are
  100% offline (no network or LLM imports; temporary stores under
  `/tmp` only). Nothing here establishes live profitability, live API
  uptime, or production readiness.
- **Trust model.** All proofs run under `D-029` / `D-030`: strict
  validation at external/loader/disk boundaries, in-process Python
  callers trusted, no in-process anti-tampering DRM.
- **Gate-reason spelling.** The actual 4g-v1 codes are
  `gate2_banned_tier3` and `gate2_unknown_domain` (backslash/userinfo
  spoofs); older shorthand names for these do not exist in the code.
- **SEC fallback lag.** The 8-K default fallback is
  `FALLBACK_LAG_DAYS = 1.0` (`src/intel/connectors/sec_edgar.py:39`):
  §2 case B proves that +1d default, the explicit `+3d` parameterization,
  and the Form 4 `+3d` missing-acceptance lag — never filing-date
  availability.
- **Macro features are shared.** `intel:gpr_shock_z` and
  `intel:gdelt_shock_intensity` are market-wide (not symbol-scoped) and
  are intentionally excluded from the per-symbol isolation assertion in
  §2 class 1; the five symbol-scoped fields are all `missing == 1.0` for
  `PSQ`.
- **`/opt/financebot` untouched.** The live tree still runs the verified
  Wave 2 paper build; no deploy is authorized by this artifact.
- **No self-certification.** `SPEC-W3-12` is recorded throughout as
  `PENDING INDEPENDENT REVIEWER GATE`; the `SPEC-W3-01`–`SPEC-W3-11`
  `PASS` verdicts above are the previously audited records, not new
  claims by this item.

---

## 6. Dated references

- `specs/WAVE-3-intel-engine-v2.md` — the Wave 3 spec (`SPEC-W3-12`
  adversarial table, §3 exit criteria).
- `Decisions.md` — `D-029` (owner-approved clean-slate trust boundary)
  and `D-030` (Wave 3-wide trust boundary + Gate 3 duplicate/staleness
  separation).
- `artifacts/research/RD-01-news-quality.md` — the `SPEC-W3-11` prior
  art, rubric, and scored corpus this suite builds on.
- `OPERATIONS.md` §7 item 8 (`PSQH name-collision fix`) — closed in
  Wave 3 by `SPEC-W3-02` (`4b1dc73`), `SPEC-W3-10` (`d973ac7`), and the
  harness documented here.
- `tests/intel/fixtures/sec_fund_metadata_evidence.json` — the
  source-provenanced SEC EDGAR filing-index evidence grounding the
  `PSQ`/`SH`/`DOG`/`RWM` (CIK `0001174610`) and `PSQH` (CIK
  `0001847064`) identities (with its `PROVENANCE` sidecar).
