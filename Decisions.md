# financeBot — Decisions

Recorded engineering decisions with rationale and tradeoffs. One entry per
non-obvious choice; superseded entries stay in place and are marked. This file
is the repo-local decision record for `/root/financeBot`; wave execution state
lives in `artifacts/research/WAVE-3-execution-ledger.md`, user-facing behavior
in `README.md` / `CHANGELOG.md` / `OPERATIONS.md`.

---

## D-001 — Language: Python 3.11+ (native existing ecosystem)

**Status:** accepted (standing, documented exception to the pi global Rust-first
default).

**Decision:** All financeBot implementation — including `src/intel/ontology.py`
(`SPEC-W3-02`) — is Python 3.11+.

**Rationale:** financeBot is an existing, established Python trading/ML stack
(`pandas`, `numpy`, `scikit-learn`, `xgboost`, `alpaca-py`, `pytest`) with an
accepted Wave 1–2 codebase and a documented project-local rule
(`AGENTS.md` "Tech Stack & Standards"; `OPERATIONS.md` §8 "Language: Python
3.11+ per `AGENTS.md`. This is the documented exception to pi's global
Rust-first default (ML/trading stack)"). The global workflow policy itself
allows another language for a significant task-specific runtime/ecosystem
advantage and requires preserving upstream/native runtimes of existing
projects; rewriting or forking the accepted stack into Rust would add
substantial migration and regression cost for zero task-specific advantage.

**Tradeoffs:** no Rust-level type/guarantee gains for the new modules; kept by
mirroring the accepted fail-closed validation style (`src/intel/models.py`
frozen dataclasses, explicit `__post_init__` validation) and offline pytest
coverage instead.

---

## D-002 — CIK identity is fixture/injection-authoritative; never invented (`SPEC-W3-02`)

**Status:** amended by D-010 (round-1 reviewer fix); in-place retraction
applied by the owner-authorized round-3 fix (see the marked block below). The
"company_tickers is the only CIK authority" clause is superseded: the bundled
source-provenanced SEC fund-metadata evidence is a second, equally
authoritative CIK source for ETF share classes. Everything else below stands
**except the "Tradeoff / residual gap" paragraph's fixture-authority claim,
which is SUPERSEDED / RETRACTED in place (D-014 governs; no contradictory
authority stands)**.

**Decision:** Entity CIKs enter `src/intel/ontology.py` **only** through the
official SEC `company_tickers.json` mapping
(`load_company_tickers()` -> `build_ontology(company_tickers=...)`). Seed
entities carry `cik=None`; a ticker absent from the injected mapping keeps
`cik=None` (fail closed). Conflicts (two entities sharing a CIK, a seed CIK
disagreeing with the mapping, malformed rows) raise `OntologyIntegrityError`.

**Rationale:** spec invariant "CIK lookups use the official
`company_tickers.json` mapping; CIK is authoritative over ticker" plus the task
rule "No invented CIK/asset identity". A fabricated CIK would silently attach
one issuer's filings to another entity — the exact failure class RD-08 exists
to prevent.

**Tradeoff / residual gap:** > **SUPERSEDED / RETRACTED (round-3 fix,
owner-authorized; D-014 governs).** The claim below that the checked-in
> extract "grounds" offline-verifiable CIKs (AAPL `0000320193`, MSFT
> `0000789019`) treats the fixture as official evidence. It is **not**:
> `company_tickers_official_extract.json` was renamed
> `company_tickers_synthetic_example.json` and is explicitly SYNTHETIC
> (transcribed from in-repo mocks, **no authority** -- see its PROVENANCE
> sidecar). It grounds **no** CIK, and AAPL/MSFT keep `cik=None` (D-014).
> The claim is retracted in place and has no standing; the original wording
> is preserved below only so the audit trail stays complete.
>
> ~~the checked-in extract
> (`tests/intel/fixtures/company_tickers_official_extract.json`) grounds only the
> CIKs verifiable offline (AAPL `0000320193`, corroborated in-repo at
> `tests/test_macro_vintage.py:244`; MSFT `0000789019`). `PSQ`/`PSQH`/ETF CIKs
> are deliberately absent (see the PROVENANCE sidecar).~~ `PSQ`/`PSQH`/ETF CIKs
are instead grounded in the source-provenanced SEC fund-metadata evidence
(`sec_fund_metadata_evidence.json`, D-010/D-014). The CIK-authoritative
mechanism is proven with clearly-labelled format-faithful test doubles in
`tests/intel/test_ontology.py`. **Follow-up (W3-03):** inject the real mapping
fetched by `src/macro.py:433-489` before Wave 3 exit.

---

## D-003 — Alpaca-name seam: exact quoted asset names injected, conflict fails closed

**Status:** accepted.

**Decision:** `build_ontology(alpaca_asset_names={ticker: exact_name})` sets
each entity's `alpaca_asset_name` and adds it as a disambiguation surface. An
injected name that collides with another entity's surface, or a key with no
entity, raises `OntologyIntegrityError`.

**Rationale:** `OPERATIONS.md` §7 item 8 (live-verified design): query news
with the exact quoted fund name from Alpaca's asset `name`, because bare
tickers collide (`PSQ` vs `PSQ Holdings`). The seam keeps the module offline
and deterministic while letting the exact production names arrive at
integration time (W3-10).

---

## D-004 — Ambiguous tickers: strict fail-closed; additive `asset_class` keyword (spec contradiction 1)

**Status:** accepted (records the spec contradiction without narrowing).

**Decision:** `AMBIGUOUS_TICKERS = {SH, DOG, AI, MO, ALL, KEY}` (spec list).
Bare tokens of these in free text raise `AmbiguousEntity` unless pinned by a
`ticker_hint`, an `asset_class`, or a disambiguating entity name in the text.
Common-word tickers only count as ticker evidence in exact uppercase form, so
lowercase prose (`"dog owners"`) resolves to nothing. `resolve_exact` is
strict: an ambiguous ticker without `asset_class` raises `AmbiguousEntity`.
`resolve()` keeps the spec signature working and adds an **optional
keyword-only** `asset_class`; hints accept `"SH"`, `"etf:SH"` or
`"etf:US:SH"`.

**Contradiction recorded:** the collision rule requires "`ticker_hint` **+
asset class**", but the contract signature `resolve(text, *, ticker_hint=None)`
has no `asset_class` parameter. Resolved additively (superset signature; spec
call sites unchanged) — not by silently dropping the class requirement.

**Tradeoff:** stricter than a permissive resolver (more rejections at gate 1),
chosen because "rejected by gate 1, never guessed" is a Wave 3 global
invariant.

---

## D-005 — `SARK` driver link extends the spec's required seed

**Status:** accepted (recorded so it is not read as spec text).

**Decision:** `etf:US:SARK` (in `config.HEDGE_UNIVERSE`, required to have an
entry by I3) gets `equity:arkk` (−1, 1.0) with the rationale that AXS Short
Innovation Daily seeks −1x the daily performance of ARK Innovation ETF
(`ARKK`). The spec's seed table does not list `SARK`.

**Rationale:** an I3-covered hedge instrument with zero driver exposure would
be dead data for the macro-driver map; the link states the fund's own
published objective (its sole driver), and it is versioned data (I4), not code.

---

## D-006 — "DGS" in the required test row is read as the FRED DGS-family rate drivers

**Status:** accepted (spec ambiguity recorded, not silently narrowed).

**Decision:** `test_driver_map_covers_duration_and_credit_etfs` asserts the
exact required seed rows for `TLT`/`IEF`/`LQD`/`HYG`/`SGOV` **and** that the
DGS-anchored rate drivers (`rates:us10y` <- FRED DGS10, `rates:us3m` <- DGS3MO)
plus the credit drivers (`credit:ig_oas`, `credit:hy_oas`) are wired.

**Contradiction recorded:** the spec test row says "TLT/IEF/LQD/HYG/DGS links
present", but no ETF `DGS` exists in the seed table or either universe; the
seed's short-duration row is `SGOV` -> `rates:us3m`, and the DGS series are
FRED rate feeds behind the `rates:*` drivers. Both readings are covered.

---

## D-007 — Crypto entity ids use the `<class>:<market>:<symbol>` pattern

**Status:** accepted.

**Decision:** `crypto:US:BTC` / `crypto:US:ETH` (tickers `BTC`/`ETH`, aliases
carry the Alpaca pair forms `BTC/USD`, `ETH/USD`). The spec's `entity_id`
examples give no crypto form; the three-segment `asset_class:market:symbol`
pattern is kept uniform (market = US trading venue/issuing jurisdiction).

**Contradiction recorded:** the spec example `event:US:SEC:8K` has four
segments and an `event` class its own `asset_class` literal (and accepted
`src/intel/models.py` validation) forbids; W3-02 builds `equity`/`etf`/
`crypto`/`macro` entities only and SEC *event* entities stay with SPEC-W3-03.

---

## D-008 — Test doubles for seam proofs, never for identity claims

**Status:** accepted.

**Decision:** Where a property can only be proven through injected data the
offline task cannot source (e.g. "PSQ and PSQH yield different CIKs under the
official mapping"), tests use clearly-labelled format-faithful **test doubles**
(`9990000001`…, `equity:XX:TESTA`), mirroring the accepted W3-01 test
convention (e.g. `tests/intel/test_intel_store.py` synthetic CIK strings).
Production seed data and checked-in fixtures contain no fabricated values.

---

## D-009 — W3-02 lands uncommitted for the reviewer gates (task constraint)

**Status:** accepted for this task.

**Decision:** despite `AGENTS.md`'s commit-per-item rule, this task's explicit
constraint is *no commit/stage/push*. The change set is left in the working
tree with a generated review diff
(`artifacts/research/W3-02-review.diff`) and task report so `reviewer-task`
can inspect before the architect commits.

**Tradeoff:** the item has no immutable commit SHA anchor until the architect
commits after review — recorded in the wave ledger so the anchor gap is visible.

---

## D-010 — CIK = registrant; ticker + series = ETF; real evidence replaces synthetic proof (`SPEC-W3-02` round 1)

**Status:** accepted (reviewer FAIL fix I1).

**Decision:** the canonical seed carries real, source-provenanced registrant
CIKs transcribed from SEC EDGAR filing-index pages (excerpts, URLs and check
date in `tests/intel/fixtures/sec_fund_metadata_evidence.json`): ProShares
Trust `0001174610` for the share classes `PSQ` (series `S000006831`/class
`C000018469`), `SH` (`S000006828`/`C000018466`), `DOG`
(`S000006830`/`C000018468`), `RWM` (`S000014263`/`C000038822`), and PSQ
Holdings Inc `0001847064` for `PSQH`. Never-merge validation no longer
enforces CIK uniqueness across ETF share classes — a CIK identifies the
*registrant*, so share classes of one trust legitimately share it and
identity is ticker + series/class id. Any other shared CIK (equity+equity,
equity+ETF) is still refused. The `company_tickers.json`-format mapping seam
stays as the company CIK authority plus necessary title verification.

**Rationale:** the round-1 reviewer failed the old proof (test doubles only,
default CIKs `None`) and explicitly forbade inventing CIKs — the verified
filing-index evidence grounds `PSQ`≠`PSQH` in real documents while the
share-class rule prevents the resolver from "discovering" false merges among
`PSQ`/`SH`/`DOG`/`RWM`. CIK non-uniqueness across share classes is an SEC
structural fact, not a loophole: reverse lookup by a trust CIK now raises
`AmbiguousEntity` (or returns the full tuple via `entities_by_cik`) instead of
picking one.

**Tradeoffs:** no CIKs exist for `AAPL`/`MSFT`/other seeds (fail-closed
`None`); an equity-issuer share-class case (e.g. dual-class stocks) would be
conservatively refused until series-style evidence exists for it.

---

## D-011 — Binding version: base `1.0.0` for the canonical seed, fingerprint-qualified for custom bindings

**Status:** accepted (reviewer FAIL fix I4).

**Decision:** `ONTOLOGY_VERSION = "1.0.0"` (the spec literal) is the version of
the *canonical seed binding* only. Every `Ontology` reports
`"1.0.0+<sha256-fingerprint[:16]>"` whenever its full content (ids, tickers,
names, aliases, CIKs, Alpaca names, driver links incl. weights/rationales)
differs from the canonical seed — so a changed driver weight, alias, injected
CIK/name or extra entity can never claim `1.0.0` or share a version with a
different binding.

**Rationale:** I4 says "changing a weight is a version bump"; with injectable
content a hand-managed bump number cannot enforce that, but a content
fingerprint does, deterministically and offline.

**Tradeoffs:** version strings are longer for production bindings and
content-specific rather than release-specific — two deployments with identical
content intentionally share a version (they *are* the same binding), and a
deployment that injects CIKs never reports plain `1.0.0`. Chosen over
"bump `ONTOLOGY_VERSION` by hand" because the latter silently failed I4.

---

## D-012 — Validation runs through the public constructor; no bypass

**Status:** accepted (reviewer FAIL fix I2).

**Decision:** `Ontology.__init__` runs exactly the never-merge / zero-CIK /
duplicate-id / duplicate-alias validation that `build_ontology` runs and sorts
entities deterministically by `entity_id`. Normalised mapping-key collisions
(`company_tickers` and `alpaca_asset_names`) and duplicate rows raise instead
of last-write-wins; mapping `title`s are verified against the bound entity's
name surfaces; the all-zero CIK string is refused everywhere.

**Tradeoffs:** stricter inputs (some previously-tolerated duplicate keys now
fail), accepted because silent last-write-wins was precisely the identity
hazard under review.

---

## D-013 — Conservative rejection of embedded tickers; strict hint+class pinning

**Status:** accepted (reviewer FAIL fixes for silent wrong identity and bare
`SH` hint).

**Decision:** (a) a bare ticker token immediately followed by a capitalised
word is treated as the leading fragment of an unrecognised proper name
(`"PSQ Ventures ..."`) and raises `NoCanonicalEntity` unless the full phrase
is a canonical alias; standalone unambiguous tickers still resolve. (b) An
ambiguous ticker token is pinned only by a class-qualified hint (`"etf:SH"` /
full entity id), a bare hint *together with* `asset_class`, or a
disambiguating alias in the text; a bare hint alone and `asset_class` alone
never pin. Bare uppercase `AI`/`MO`/`ALL`/`KEY` tokens raise
`AmbiguousEntity` instead of resolving to nothing.

**Tradeoffs:** (a) rejects some legitimate title-case headlines (e.g.
"PSQ Climbs As Nasdaq Falls") — conservative rejection is preferred over
silent wrong identity; callers that need such text resolved can use
`resolve_exact` or add the full name as an alias. (b) is stricter than the
earlier permissive hint parsing (which the reviewer failed), matching the spec
collision rule literally ("`ticker_hint` + asset class, or a disambiguating
alias").

---

## D-014 — Fixture honesty: synthetic example + source-provenanced evidence extracts

**Status:** accepted (reviewer FAIL fix for unsupported provenance claims).

**Decision:** the company-mapping example fixture is renamed
`company_tickers_synthetic_example.json` and explicitly labelled SYNTHETIC
(no authority; transcribed from in-repo mocks; the earlier "hand-checked
extract" claim is retracted). Real CIK evidence lives only in
`sec_fund_metadata_evidence.json` — hand-transcribed **excerpts** of SEC
EDGAR filing-index pages (not raw API responses) carrying source URLs,
filing dates and the actual UTC check date of the capture pass. `AAPL`/`MSFT`
seeds keep `cik=None` because no verifiable source for them was captured.

**Tradeoffs:** labelled test doubles remain acceptable for seam mechanics
(D-008) but never for identity claims; CIK values without a captured document
stay absent even when "everyone knows" them.

---

## D-015 — Universal CIK evidence binding (`CikEvidence`); no `verified=True` bypass

**Status:** accepted (reviewer FAIL round-2 fix, gap 1).

**Decision:** every entity CIK -- including one handed straight to the public
`Ontology` constructor -- must be backed by an explicit validated evidence
binding: `CikEvidence` rows (ticker, CIK, source, captured titles) produced by
the validated loaders (`load_company_tickers`, `load_sec_fund_metadata`) or
the bundled evidence table. Rows are cross-checked against the entity
(ticker, CIK, and captured source titles must name it). A bare `Entity` never
self-certifies its CIK and there is no nominal `verified=True` flag: trust is
the row's cross-checked claim set, never an adjective. The legitimate
official-injection seam (raw `company_tickers.json` payloads, loader rows,
fund-metadata evidence) is preserved unchanged.

**Tradeoffs:** direct construction of CIK-bearing entities now needs an
evidence argument; accepted because the reviewer proved an arbitrary
`cik="9990000001"` was trusted purely because it rode on an `Entity`.

---

## D-016 — Canonical content digest pinned immutably, never recomputed

**Status:** accepted (reviewer FAIL round-2 fix, gap 2).

**Decision:** the canonical seed digest is a source literal
(`_CANONICAL_SEED_DIGEST`), not a computation over the current seed table.
`build_ontology()` fails outright when the seed content drifts from the pin
(a source driver edit is a version bump: update `ONTOLOGY_VERSION` and the
pin together); every other binding reports a lifted `1.0.0+<fingerprint>`
version. Resetting the cached canonical fingerprint re-pins from the constant
and can never re-derive "canonical" from modified content.

**Tradeoffs:** legitimate seed edits need a two-line coordinated bump;
accepted because the old lazy recomputation let a modified seed keep `1.0.0`
across fresh processes, silently violating I4.

---

## D-017 — Total bare-ticker rule: full string or canonical name evidence

**Status:** accepted (reviewer FAIL round-2 fix, gap 3; supersedes the D-013(a)
name-shape pattern).

**Decision:** a bare ticker token inside free text is never sufficient
evidence on its own. Only (a) a full-string ticker mention or (b) canonical
name/alias evidence for the same entity elsewhere in the text resolves it;
anything else raises `NoCanonicalEntity` -- including
`"PSQ-Ventures announces acquisition"`, `"PSQ ventures announces
acquisition"`, `"PSQ, up 2% today"`. Ambiguous tickers keep their
class/hint pinning requirements (`AmbiguousEntity` when un-pinned) on top.
No name-shape regex: the earlier uppercase-space guard was bypassed by hyphen
and lowercase gluing, and every patched spelling is just the next bypass.

**Tradeoffs:** more conservative false positives (bare-ticker headlines like
`"PSQ Climbs As Nasdaq Falls"` reject) -- the reviewed direction from D-013,
now total instead of pattern-based. `resolve_exact` and canonical aliases
remain the documented escape hatches.

---

## D-018 — Ticker-identical names are never disambiguation evidence

**Status:** accepted (reviewer FAIL round-2 fix, gap 4).

**Decision:** a name or alias equal to its entity's ticker (casefolded) is
excluded as a name surface in every path (resolution, alias lookup, source
title checks): an injected Alpaca asset name like `"sh"` can never turn prose
(`"dog owners"`) or bare tokens into name evidence for the collision-prone
tickers `SH`/`DOG`/`AI`/`MO`/`ALL`/`KEY`. Such a name carries exactly the
ticker's information and nothing more.

**Tradeoffs:** a literally ticker-titled issuer's name surface would be
dropped (the ticker surface already matches that string); accepted because
the bypass -- silently resolving prose to a collision-prone ticker -- is the
exact hazard the ambiguity rules exist to prevent.

---

## D-019 — Source titles survive the loader; every mapping path title-validates

**Status:** accepted (reviewer FAIL round-2 fix, gap 5).

**Decision:** `load_company_tickers` returns title- and provenance-preserving
`CikEvidence` rows (never a bare `{TICKER: cik}` dict); both the raw official
payload path and the preloaded loader path in `build_ontology` title-validate
against the bound entity, and a second conflicting source title (company
mapping vs fund metadata) rejects instead of being hidden by a
first-writer-wins `setdefault`. Bare `{TICKER: cik}` maps are refused: they
carry no title evidence and cannot satisfy the invariant.

**Tradeoffs:** callers must pass titled rows (loader output or raw payload);
accepted because the title-discarding hop let `build_ontology` accept a
Microsoft title for `AAPL`, which the raw path would have refused.

---

## D-020 — Identity trust boundary: minted rows + comparison against the approved captured identities (`SPEC-W3-02` round 3)

**Status:** accepted (owner-authorized bounded fix round after round-3
reviewer FAIL; supersedes D-015's "caller-supplied `CikEvidence` rows are the
binding" wording in part).

**Decision:** a `CikEvidence` row is a claim minted at the acquisition
boundary only (`load_company_tickers`, `load_sec_fund_metadata` ->
`build_ontology`, or the bundled captured-identity table). (a) Row content is
validated: `source` must be a real `https://www.sec.gov/` filing-index URL or
a closed provenance (`official company_tickers.json mapping`, bundled
capture) — arbitrary strings (including labels that merely say "sec.gov") are
refused; `titles` are mandatory non-empty issuer/series titles. (b) A
hand-built row is refused: it skips exactly the loader validation and can
never attest identity. (c) The public `Ontology` constructor binds only the
approved offline captured identities (`_OFFICIAL_IDENTITIES` — registrant
+ series names included) and **compares** every supplied row/entity against
them; a known ticker + CIK pair is never reused with an arbitrary fake
`legal_name`. (d) New identities enter only through `build_ontology`'s
controlled official-mapping seam (`Ontology._from_acquisition`), where the
payload is necessarily externally trusted at the acquisition boundary.

**Honest limitation (reported, not worked around):** SEC fund-metadata rows
are limited to the approved offline captured identities — offline code cannot
verify new SEC claims, so untrusted extra rows are refused; extending the set
requires a new approved capture. The official `company_tickers.json` mapping
integration is **not** removed and remains the seam for company CIKs
(W3-03 injection). Python caveat: the mint is a module-private capability
convention, not a security boundary; the substantive trust anchors are the
source validation, the mandatory titles and the snapshot comparison.

**Tradeoffs:** direct `Ontology(entities, cik_evidence=...)` construction can
no longer bind non-captured CIKs (accepted: that was the self-attestation
path); `build_ontology` remains the documented injection entry.

---

## D-021 — Registrant titles and series titles are distinct claims, each checked against its own binding (`SPEC-W3-02` round 3)

**Status:** accepted (owner-authorized bounded fix round after round-3
reviewer FAIL; closes the build-side title drops).

**Decision:** `CikEvidence` carries `registrant_titles` (the registrant behind
the CIK, e.g. `PROSHARES TRUST`) separately from `titles` (the series/issuer
name that names the entity). `build_ontology`'s fund-metadata merge keeps the
registrant title on **every** row — never dropped when a `series_name`
exists, never silently dropped when it does not. Checks are role-separated:
series/issuer titles are checked against the entity, registrant titles
against the registrant binding (captured registrant title + cross-row
consistency per CIK), so a conflicting registrant can never hide behind a
correct company/series title. A fund row with `series_id` but no
`series_name` binds only with an **explicit verified series identity** (the
approved captured `(ticker, series_id, class_id)` triple — e.g. SH =
`S000006828`/`C000018466`); an unverified series id never binds. A registrant
title is never accepted in the series slot (the trust name does not name a
share class).

**Tradeoffs:** fund rows whose excerpt captured no series name bind only for
tickers already in the captured identity set (SH/DOG/RWM today); a new fund
needs a captured series name or a new approved capture — conservative refusal
over silent binding.

---

## D-022 — Owner-authorized bounded fix round 3; D-002 retraction made explicit (`SPEC-W3-02` round 3)

**Status:** accepted (explicit owner exception to the 3-round cap: ONE extra
bounded fix round after the third audit FAIL, scoped to the 3 named gaps only
— not an acceptance waiver).

**Decision:** the round-3 fix touches only the named gaps: (1) nominal
`CikEvidence` trust (D-020), (2) registrant/series title drops (D-021), (3)
the contradictory D-002 wording — "Everything else below stands" + the
fixture-authority claim at D-002's residual-gap paragraph — is marked
SUPERSEDED / RETRACTED in place (D-014 governs; the old claim has no standing
and the original wording is preserved struck-through for the audit trail).
No other backlog item is fixed; accepted W3-01 / earlier W3-02 behavior is
unchanged. Evidence command stays
`.venv/bin/python -m pytest tests/intel/test_ontology.py -q`.

**Tradeoffs:** the change set stays uncommitted (D-009, task constraint); no
production-readiness claim is made until the wave gates run.

---

## Backlog (not current invariants, not fixed in W3-02)

* `src/intel/ontology.py.__all__` exports `entities_by_cik` but no
  module-level function of that name exists (only the `Ontology.entities_by_cik`
  method), so `from src.intel.ontology import *` raises `AttributeError`.
  Recorded as backlog per the round-2 scope decision; not a W3-02 invariant.
