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

---

## D-023 — Central acceptance protocol + dispatch template + coverage inventory (2026-10-28, Task P2A)

**Status:** accepted (Markdown-only documentation; part of Task P2 of the
user-approved plan `docs/superpowers/plans/2026-10-28-acceptance-protocol.md`).
No code, test or fixture is changed by this decision.

**Decision:** every current and future `SPEC-*` item across the six waves
inherits one central acceptance rulebook (`specs/ACCEPTANCE-PROTOCOL.md`), a
completed per-item dispatch contract (`specs/ACCEPTANCE-TEMPLATE.md`), and a
73-ID inventory (`specs/ACCEPTANCE-COVERAGE.md`, produced by the parallel
P2B docs task). Historic accepted criteria and evidence for Wave 1, Wave 2 and
`SPEC-W3-01` are not rewritten.

**Why:** the acceptance rules were spread across `AGENTS.md`, `Vision.md` and
the wave specs and contradicted each other in practice — the WAVE-3..WAVE-6
wave-level `### PASS evidence` blocks could be read as per-item commands (so a
whole-suite command silently became the per-item default), and W3-02's
`BLOCKED` wording needed one unambiguous verdict grammar. One rulebook + one
template + one inventory makes dispatch requirements (exact per-ID targeted
evidence before work starts) and verdict recording checkable without
rewriting accepted history.

**Structural fixes (at the source, not layered on):** `AGENTS.md` now states
that wave-level `PASS` commands belong to the end-of-wave gate only; per-item
evidence comes from the completed contract / coverage row (or the item's own
`### PASS evidence` block); a missing or ambiguous evidence command is
`FAIL — blocked: missing evidence contract` and is never filled by inventing a
command or threshold; and the "Tests first" rule matches the targeted-pytest
rule (targeted tests per item; full `pytest -q` at the wave gate or on shared
core changes). The no-`workflow_agent`-inside-`codemode` guard is untouched.

**Language rationale (Rust-first policy):** Markdown-only documentation
artifact — no new runtime language is introduced. Python 3.11+ remains the
implementation language for the recorded ecosystem reasons (D-001); nothing
here changes that exception.

**Tradeoffs:** docs-only scope means the coverage inventory's completeness
depends on the parallel P2B task; an inventory row is a map, not proof of
completion (protocol §1).

---

## D-024 — Verdict grammar: `PASS`/`FAIL` only; `FAIL — blocked:<reason>` is descriptive (2026-10-28, Task P2A)

**Status:** accepted (codifying existing `AGENTS.md` End-of-Wave gate; no
change to any recorded verdict).

**Decision:** every spec item is scored `PASS` or `FAIL` only.
`FAIL — blocked:<reason>` is a descriptive `FAIL` — the reason is recorded,
the verdict stays `FAIL`. It is never a third accepted state and never a
waiver. Fix/audit round counters (max 3 rounds per item, plus only explicit
bounded owner exceptions) **persist across sessions and branches**; they are
not reset by resuming elsewhere. Consequences already in force:
`SPEC-W3-02` has consumed its rounds (recorded: 4 audits, all `FAIL`), no
further fix round is authorized without an explicit owner decision, its two
open defects and the paused owner question (`26644941`) remain open, and its
verdict remains `FAIL` — not accepted, not deployable. Frontier-reviewer
escalation for previously-`FAIL`ed and risk-path items remains mandatory
before acceptance.

**Tradeoffs:** strict binary verdicts can block progress on tooling failures
(`AGENTS.md` records that as `FAIL — tooling blocker: <command>` — still a
`FAIL`); that friction is accepted because a third state historically became a
waiver.

---

## D-025 — Corrections: no "40-step cap", no unsupported "empty set" claims, no model benchmarking (2026-10-28, Task P2A)

**Status:** accepted (correction entry; no historical record is rewritten).

**Decision:** three classes of unsupported claim are not carried forward:

1. **"40-step cap" — unsupported.** No 40-step cap exists. The configured
   implementer role step cap is **150** with a sizing target `<= 80`, unchanged
   by any of this work. The figure "40" is the **measured step consumption** of
   one round-1 `implementer` run (`artifacts/research/W3-02-task-report.md`),
   alongside `reviewer-task` 13 steps — consumption, not a configuration. The
   source session recorded **0** step-limit stops. No diagnosis beyond these
   recorded numbers is inferred.
2. **"Empty set" claims — unsupported until executed.** Any claim that a set
   difference is empty (e.g. spec-ID coverage vs the inventory), or that no
   defects/gaps exist, is unsupported until an actually executed, citable
   validator run prints that result. An inventory table or a prose assertion is
   not proof of an empty set.
3. **No model benchmarking assertions.** Nothing in this decision set claims
   that any role model outperforms another; model/pricing figures in
   `Vision.md` remain owner-supplied planning inputs to be re-verified, per the
   Vision's model-routing section.

**Tradeoffs:** recorded numbers are kept as-is and read narrowly, which leaves
some run economics "as measured, unexplained" — that is deliberate honesty,
not a gap to fill with a plausible story.

---

## D-025 correction (2026-10-28, P2 doc-fix round 1) — what the "empty set" claim actually was

**Status:** accepted correction (append-only; supersedes the *characterization*
in D-025 item 2, rewrites no historical record).

**What D-025 item 2 got wrong.** Item 2 read the former chat's "empty set"
claim as an ID-set-difference audit claim (spec-ID coverage vs the inventory).
That misreads the record. The actual incorrect diagnosis in the former chat was
a blanket unsatisfiability claim: **"real CIK evidence + offline tests is
impossible — the feasible set is empty."**

**Why that diagnosis was wrong.** The tests-only network ban (tests never call
live or paper external APIs) does **not** forbid the separately permitted
public read-only source capture **outside** the test suite. Honestly
provenanced captured data may be committed, and the offline test suite then
verifies against that committed capture. So "real evidence + offline tests"
is feasible in principle, and the blanket "impossible / empty feasible set"
claim is unsupported and is not carried forward.

**What this correction does not do.** It does not claim the current code is
fixed, does not recapture or re-verify any public evidence, and makes no claim
of any actual CIK proof. The two open `SPEC-W3-02` findings (evidence tampering,
`PSQH` alias rejection) remain open and `FAIL`.

**Unchanged.** D-025 item 1 (no 40-step cap; implementer cap 150, sizing
`<= 80`; "40"/"13" are measured consumption; **0** step-limit stops) and item 3
(no model benchmarking assertions) stand as written.

---

## D-029 — Owner-approved clean-slate trust boundary for SPEC-W3-02 (2026-12-05)

**Status:** owner-approved; rewrites `src/intel/ontology.py` clean-slate
(compact deterministic module) and `tests/intel/test_ontology.py` (offline
test suite, <0.5s).

**Decision:** External data loaders validate strictly at the boundary
(valid shape, non-zero 10-digit CIK, issuer title vs legal name/canonical
non-ticker alias, normalized-key collisions fail closed). In-process Python
callers are trusted code; `dataclasses.replace` guards, `ContextVar`
capability mints and `weakref` registries are out of scope and removed.

**Seams:** `AmbiguousEntity(message, *, candidates, reason)` is the deterministic
shortlist for Wave 5 `entity_disambiguation`; `search_query_for` returns the
exact quoted Alpaca/legal name (closes OPERATIONS.md §7 item 8).

**Tradeoffs:** forged evidence by in-process code is no longer detectable;
the SEC mapping payload is trusted at acquisition by assertion and
structurally validated. Determinism + fail-closed parsing retained.

---

## D-030 — Pre-flight Wave 3 spec amendments & parallel execution model (2026-12-05)

**Status:** owner-approved; amends `specs/WAVE-3-intel-engine-v2.md` for `SPEC-W3-03`..`W3-12` prior to parallel execution.

**Decision:**
1. **Wave-3-wide Trust Boundary:** extend `D-029` across `SPEC-W3-02`..`W3-12` (strict validation at external/loader/disk boundaries; in-process Python callers are trusted; no in-process DRM).
2. **`SPEC-W3-09` Gate 3 duplicate vs staleness separation:** exact/normalized duplicates in `known_events` (`available_at <= as_of`, distinct `event_id`) reject immediately as `gate3_duplicate` (`novelty=0.0`), fixing the rapid-republish bug where `exp(-Δt/7)` passed 5-minute duplicates; age decay `exp(-age_days/7) < 0.10` rejects as `gate3_stale`. Reuse `GateResult`/`FilterVerdict` from `src/intel/models.py`; handle `url=None` for `VALID_INTEL_SOURCES` via Tier-1 source map while still checking all non-null URLs strictly.
3. **Explicit typed result contracts:** pin `InsiderCluster`, `SecFetchResult`, `GdeltFetchResult`, `BackfillCoverage`, `BackfillResult`, `DepthQuote`, `InsufficientDepth`, and `PENDING_FILTER_VERSION = "4g-pending"`.
4. **Deterministic lookback & clock semantics:** FRED `20d` deltas use 20th prior stored observation and `cpi_yoy_pct` uses `(year-1, month)` (`SPEC-W3-04`); GDELT `shock_intensity` takes explicit `as_of` and emits absolute counts (`SPEC-W3-06`); `SnapshotRecorder` records `exchange_ts`/`received_at` verbatim with `clock_skew_flagged` on negative skew or `|skew| > 5s` (`SPEC-W3-08`).
5. **Legacy news retirement (`SPEC-W3-10`):** gate live callers (`src/execution.py`, `curate_universe.py`) behind `LEGACY_NEWS_ENABLED=False` default while preserving `legacy_enabled=True` for unit tests.
6. **`RD-01`/`RD-08` contract closure:** pin Cohen's kappa + raw agreement + 2×2 confusion matrix on checked-in ≥100-event `rd01_sample_corpus.json` (`W3-11`) and `src/intel/eval_rd08.py` + `tests/intel/test_rd08_adversarial.py` (`W3-12`).
7. **Parallel Paseo orchestration:** create `src/intel/connectors/__init__.py` once in Phase 0 so parallel worktrees (`W3-03..06` in Batch 1A, `W3-07..09` in Batch 1B, `W3-10..11` in Phase 2) stay 100% file-disjoint.

---

## D-031 — Lean Wave 4 (5-Spec Architecture), Hybrid OpenRouter + AGY Routing, & 10 Pre-Flight Spec Fixes (2026-12-05)

**Status:** owner-approved; supersedes the original 11-spec `specs/WAVE-4-mimo-system2-router.md` layout and MiMo v2.6 System 2 model names (`xiaomi/mimo-v2.6-flash` / `xiaomi/mimo-v2.6-pro`) while preserving 100% of `Vision.md` (`FBOT-05`, `RD-05`, `RD-07`) budget, verification, quality-floor, and deterministic-degradation invariants.

**Decision:**
1. **Lean 5-Spec Breakdown (`SPEC-W4-01`..`SPEC-W4-05`):** consolidate the original 11-spec Wave 4 into 5 cohesive, independently auditable contracts (`W4-01` router/clients/prompts, `W4-02` SQLite budget ledger & degradation/fallback service, `W4-03` unified real capped `RD-07` + `RD-05` bake-off, `W4-04` Wave 3 intel digestor + earned caller migration, `W4-05` docs/runbook/closure gate).
2. **Owner-Approved 2-Tier Hybrid Model Routing (live-verified 2026-12-05 in `tests/llm/fixtures/openrouter_catalog_verified.json`):**
   - **Tier-A (Fast / High-Volume, OpenRouter, hard `$0.50/day` SQLite cap):** roles `digestor` and `sentiment` route primary **`deepseek/deepseek-v4.1-flash-1017`** → fallback **`meta/muse-ember`**. **`z-ai/glm-5.3-flash` is NOT in any active Tier-A or Tier-B fallback chain** (it remains only as the historical baseline in the `RD-07`/`RD-05` bake-off and on legacy `config.LLM_MODEL` for backward compatibility).
   - **Tier-B (Rare / Frontier Deep):** roles `curator` (≤2 calls/day) and `strategist` (≤10 calls/day) route primary **`agy/gemini-4-carbon-high`** via unmodified headless read-only `agy -p --model gemini-4-carbon-high --mode plan --output-format json --json-schema <tmpfile> --disable-slash-commands --print-timeout 180s` (`$0.00` OpenRouter spend, tracked in SQLite ledger with per-role daily call caps; never wrapped in a proxy server and never extracting credentials). On `agy` unavailability, permission denial, quota exhaustion, or timeout, Tier-B falls back inside the `$0.50/day` OpenRouter SQLite cap in order: (1) **`google/gemini-4-carbon`** (`reasoning_effort="high"`), (2) **`meta/muse-ember`**, (3) **`deepseek/deepseek-v4.1-flash-1017`**.
3. **Ten Pre-Flight Spec Fixes baked into `specs/WAVE-4-mimo-system2-router.md`:**
   1. *API key resolution:* check `OPENROUTER_API_KEY` first, then `config.LLM_API_KEY_ENV` (`OPENAI_API_KEY`, matching `/etc/financebot.env`). Fail closed if neither is set; never log or leak secrets.
   2. *OpenRouter billing math:* do not double-count `reasoning_tokens` (it is a breakdown inside `completion_tokens` on OpenRouter); support `cache_write_tokens`; reconcile conservatively with `max(computed_cost, provider_cost)` whenever OpenRouter supplies `usage.cost`.
   3. *Conservative reservation upper bound:* estimate prompt tokens as `ceil(len(utf8_bytes) / 2) + overhead` with `1.10` safety multiplier; if actual spend ever exceeds reservation, book exact actual cost, clamp `remaining_usd` at `Decimal("0")`, log `[budget] OVERRUN`, and immediately trip `HALT_INTEL`.
   4. *No `logprobs` gate & alias-safe model echo:* `logprobs` is optional on System 2 JSON calls (saved for Wave 5 System 1; verified `meta/muse-ember` and `google/gemini-4-carbon` do not expose `logprobs` on OpenRouter); accept declared dated/canonical provider model aliases (e.g. `deepseek/deepseek-v4.1-flash-20261017`) while rejecting cross-model substitution.
   5. *No day-31 VPS crash bomb & Vision alignment:* void `SPEC-W4-11`'s "marked unverified with fallback behavior" loophole (`specs/ACCEPTANCE-COVERAGE.md` §3). Every runnable primary and fallback model must carry a live-verified catalog entry (`tests/llm/fixtures/openrouter_catalog_verified.json`) before wiring; if a verified snapshot ages beyond `MODEL_VERIFICATION_MAX_AGE_DAYS` (30 days) at runtime, emit a loud warning and degrade cleanly (or refuse unverified configs at load time) rather than crash-looping `financebot.service`.
   6. *Correct codebase anchors:* wire `role="strategist"` into `src/execution.py` (`_strategist_consult`, `_strategist_negotiate_reentry`), keeping `src/strategist.py` (`InterdayStrategist`) 100% pure portfolio math; fix stale `config.py:150` → `config.py:292`.
   7. *Streamlined roles & degradation modes:* 4 active roles (`digestor`, `sentiment`, `curator`, `strategist`; unused `verifier` dropped); 3 clear operational states (`NORMAL`, `DEGRADED` → `cached_only`/`deterministic`, `HALT_INTEL` after 3 budget refusals or any budget overrun).
   8. *Practical prompt caching:* stable prefix + schema first on every call, with provider `cache_control` breakpoint support for batched `digestor` bursts; record real `cached_tokens` and `savings_usd` per call/day.
   9. *Versioned Python prompt/schema builders:* `src/llm/prompts.py` with strict JSON Schema (`additionalProperties: false`), `template_id@version`, `schema_id@version`, `prefix_hash`, `prompt_hash`, and single repair retry on invalid JSON (no model switch on schema error).
   10. *Unified real capped bake-off (`RD-07` + `RD-05` LLM half):* manual (never CI) script `ops/run_w4_bakeoff.py` hard-capped at `≤ $0.35` OpenRouter spend, capturing `tests/llm/fixtures/w4_bakeoff_snapshot.json` for 100% offline pytest recomputation (`MIN_JSON_VALIDITY = 0.98`, `MIN_ENTITY_PRECISION = 0.95`).
4. **Trust boundary continuity:** extends `D-029`/`D-030` across `src/llm/` — strict validation at external HTTP/CLI/SQLite/JSON boundaries; in-process Python callers are trusted; no in-process DRM.

**Tradeoffs:** replaces `xiaomi/mimo-v2.6-flash`/`pro` with owner-chosen faster/cheaper Tier-A (`deepseek-v4.1-flash-1017` → `meta/muse-ember`) and zero-OpenRouter-cost frontier Tier-B (`agy/gemini-4-carbon-high` → `google/gemini-4-carbon` → `meta/muse-ember` → `deepseek-v4.1-flash-1017`). When deployed to `/opt/financebot` (`User=financebot`), `agy` requires explicit host setup (documented in `OPERATIONS.md`); if unavailable, Tier-B degrades cleanly to OpenRouter inside the `$0.50/day` ledger.


---

## D-032 — Single-Reviewer Gate (No `alt-reviewer`), 2-Fail Owner Escalation, & Pragmatic Blocking Bar (2026-12-06)

**Status:** owner-approved; supersedes the dual cross-vendor `alt-reviewer` escalation and 3-round loop in `docs/agent-guides/02-review-and-verification.md` and `specs/ACCEPTANCE-PROTOCOL.md` (historical Wave 1–3 records and `SPEC-W4-01` stay unchanged).

**Decision:**
1. **Single independent reviewer only — no `alt-reviewer`:** Every spec item and wave gate is independently audited by **`reviewer` (`Claude Sonnet 5.5`, read-only)**. **`alt-reviewer` (`GPT-6.2 Sol`) is retired and not used.** (`GPT-6.1 Terra` remains permanently banned in every role.) Non-Claude implementers (`worker` — Muse Ember / DeepSeek V4.1 Flash) author implementation diffs so `Claude Sonnet 5.5` remains strictly cross-vendor.
2. **2-fail stop & escalate to owner:** If a spec item returns `FAIL` **twice** (2 review failures), **stop work on that task immediately and escalate to the owner** with the concrete findings and options. Do not automatically run a 3rd round or invoke a second reviewer; further work requires explicit owner authorization.
3. **Pragmatic blocking bar (no fuzz-theater `FAIL`s):** Keep binary `PASS`/`FAIL` verdicts (no silent waivers), but reviewers may only `FAIL` on **real safety, money/budget, leakage, fail-open, regression, or spec-contract defects**. Synthetic adversarial fuzz probes with no real trading impact — e.g., `$1e-40` sub-cent rounding, 30-decimal provider invoices, lone UTF-16 surrogates (`\ud800`), 5,000-digit ints, or manually running `DROP TABLE`/row corruption against the bot's own local SQLite DB — must never trigger a `FAIL`.
4. **Lean module discipline:** Keep remaining Wave 4 (`SPEC-W4-03`..`SPEC-W4-05`) and future wave implementations compact and readable; avoid defensive bloat.

**Tradeoffs:** Removes the second cross-vendor fuzzer pass (`GPT-6.2 Sol`) that caused 3–4 round loops and 10,000+ lines of defensive code on `SPEC-W4-01` and `SPEC-W4-02`, aligning the written rulebook with the fast, clean single-reviewer workflow that already succeeded across Wave 3 (`W3-02`..`W3-12`) while putting the owner directly in the loop whenever an item fails twice.

---

## D-033 — Permanent Ban of `z-ai/glm-5.3-flash` Everywhere (2026-12-06)

**Status:** owner-approved; supersedes `D-031`'s historical-baseline / legacy `config.LLM_MODEL` exception for `z-ai/glm-5.3-flash`.

**Decision:**
1. **Permanent ban:** `z-ai/glm-5.3-flash` (and its dated aliases, e.g. `z-ai/glm-5.3-flash-20260826`) is permanently banned from the catalog, router, bake-off, `config.LLM_MODEL`, and all active or fallback paths. Owner directive: "never use glm 5.3 flash again, never, anywhere in this project."
2. **`config.LLM_MODEL` default** becomes `deepseek/deepseek-v4.1-flash-1017`; setting `FINANCEBOT_LLM_MODEL` to any `glm-5.3-flash` variant fails closed.
3. **Router / bake-off:** `z-ai/glm-5.3-flash` is removed from `DEFAULT_CATALOG` / `BANNED_MODELS` (`src/llm/router.py`), from `TIER_A_CANDIDATES` (`src/llm/bakeoff.py`), and from the verified catalog fixture and bake-off snapshot/artifacts. Banned model ids (or aliases containing `glm-5.3-flash` / `gpt-6.1-terra`) are rejected fail-closed in catalog, routes, and snapshot evaluation.
4. **No live API calls:** this decision is implemented 100% offline — the two `z-ai/glm-5.3-flash` bake-off runs are filtered from the committed snapshot and `RD-07`/`RD-05` are re-rendered deterministically from the remaining 28 real captured calls; no new API spend.

**Tradeoffs:** the historical `RD-07`/`RD-05` baseline comparison against `z-ai/glm-5.3-flash` under `D-031` is retired; quality-floor evidence now covers only the non-banned candidates (`deepseek/deepseek-v4.1-flash-1017`, `meta/muse-ember`, `agy/gemini-4-carbon-high`).

---

## D-034 — Lean Wave 5 (`SPEC-W5-01`..`SPEC-W5-05`), Separate `$0.10/day` System 1 Ledger, & Single-Model `~perplexity/pplx-decider-latest` on `/api/alpha/decisions` (2026-12-06)

**Status:** owner-approved; consolidates the original 11-item `specs/WAVE-5-system1-tactical-rubric.md` into 5 lean contracts (`SPEC-W5-01`..`SPEC-W5-05`) and updates the 26 Oct 2026 System 1 planning inputs to the live-verified OpenRouter Decisions protocol (`2026-12-06T03:50:41Z`) while preserving 100% of `Vision.md` (`FBOT-06`, `RD-04`, `RD-06`) event-driven, 3-way rubric, deterministic-separation, calibration-gate, and kill-switch invariants.

**Decision:**
1. **Separate Budgets & Ledgers (Zero Wave 4 Edits):**
   - Wave 4 System 2 ledger (`models/llm_budget_ledger.db`, `src/llm/ledger.py`, `src/llm/service.py`) stays **`$0.50/day`** untouched — Wave 5 does not modify Wave 4 code.
   - Wave 5 System 1 gets a dedicated SQLite ledger (`models/system1_budget_ledger.db`, `src/system1/ledger.py`) with a hard **`$0.10/day`** ceiling (`SYSTEM1_DAILY_BUDGET_USD = Decimal("0.10")`, fail-closed above `$0.10` or `<= 0`) and its own independent halt/kill-switch latch (`models/system1_kill`, `SYSTEM1_HALT`), so a System 1 fault can never trip Wave 4's `HALT_INTEL`.
   - Combined trading intelligence ceiling becomes **`$0.60/day`** (`$0.50/day` System 2 + `$0.10/day` System 1).
2. **Single Live-Verified System 1 Model & Endpoint (`2026-12-06T03:50:41Z`):**
   - Target OpenRouter's live-verified native Decisions endpoint **`POST https://openrouter.ai/api/alpha/decisions`** (superseding the 26 Oct 2026 `/api/v1/systemone` planning URL) with **`~perplexity/pplx-decider-latest`** (resolving on provider `Perplexity` to `perplexity/pplx-decider-v1.2-20261016` at live-verified `$0.020/M` input, `$0.00/M` output; captured in `tests/system1/fixtures/systemone_protocol_verified.json` and `artifacts/research/systemone-protocol.md`).
   - Drop `typesafe/jev-1.14` escalation and never route chat-completion models into System 1; low-confidence or ambiguous probability distributions (`p_best < DECISION_MIN_PROB` or `p["abstain"] > ABSTAIN_MAX_PROB`) simply emit **`abstain`** and defer cleanly to the deterministic code path.
   - `D-033` permanent ban (`z-ai/glm-5.3-flash`, `gpt-6.1-terra`) continues to fail closed in System 1 config and client validation.
3. **Lean 5-Spec Breakdown (`SPEC-W5-01`..`SPEC-W5-05`):**
   - `SPEC-W5-01`: Native Decisions client (`src/system1/client.py`), dedicated `$0.10/day` SQLite ledger (`src/system1/ledger.py`), kill switch (`src/system1/kill_switch.py`), and `config.py` System 1 constants (consolidating former W5-01, W5-07, W5-08).
   - `SPEC-W5-02`: Event-driven triggers (`src/system1/triggers.py`), 3-way rubrics + optional `entity_disambiguation` seam (`src/system1/rubrics.py`), and thin default-off `system1_gate=None` hook in `src/tactical_executor.py` (consolidating former W5-02, W5-03, W5-04).
   - `SPEC-W5-03`: Out-of-sample calibration harness (`src/system1/calibration.py`) and locked `1.0×` entry size modulation gate (`src/system1/sizing_gate.py`) (consolidating former W5-05, W5-06).
   - `SPEC-W5-04`: Capped (`≤ $0.08`) live System 1 evaluation capture (`ops/run_w5_system1_eval.py`) + offline evaluator (`src/system1/eval_rd04_rd06.py`) and honest `inconclusive` `RD-04` / `RD-06` artifacts (consolidating former W5-09, W5-10).
   - `SPEC-W5-05`: Docs (`README.md`, `README_SIMPLE.md`, `CHANGELOG.md`, `OPERATIONS.md`), `specs/ACCEPTANCE-COVERAGE.md`, and independent Wave 5 closure gate under `D-032` single-reviewer rules (`Reviewer — Claude Sonnet 5.5`, read-only, 2-fail owner escalation, pragmatic blocking bar).
4. **Honest `inconclusive` Calibration Posture & Post-Deploy `n >= 200` Milestone:**
   - Collecting `n >= 200` live out-of-sample labeled trading decisions is explicitly post-deploy (3–10 trading weeks in shadow mode). Wave 5 ships `FINANCEBOT_SYSTEM1_ENABLED=false` and entry size multiplier locked at `1.0×`, marks `RD-04`/`RD-06` honestly as `inconclusive` / `not calibrated (n < 200 live out-of-sample)`, and records the post-deploy `n >= 200` review trigger in `OPERATIONS.md` §7.

**Tradeoffs:** Retires the secondary `typesafe/jev-1.14` tie-breaker in favor of clean `abstain` fallbacks on a single ultra-cheap (`$0.020/M` in, `$0.00` out) native Decisions model, isolates System 1 spend/faults completely from Wave 4 (`$0.50/day` untouched + `$0.10/day` System 1), and avoids modifying already-closed Wave 4 code.

---

## D-035 — Lean Wave 6 (`SPEC-W6-01`..`SPEC-W6-05`), Formula/Skew/Basis Fixes, Stdlib Read-Only Hyperliquid Client & Honest `STAY_SOAK` Forward-Paper Gate (2026-12-06)

**Status:** owner-approved; consolidates the original 13-item `specs/WAVE-6-polymarket-and-hyperliquid.md` into 5 lean contracts (`SPEC-W6-01`..`SPEC-W6-05`) and corrects five pre-flight spec defects discovered before implementation while preserving 100% of `Vision.md` (`FBOT-08`, `FBOT-09`, final `FBOT-07`) paper-only, zero-real-money, blind-estimate, depth-walked, and kill-criteria invariants.

**Decision:**
1. **Lean 5-Spec Breakdown (`SPEC-W6-01`..`SPEC-W6-05`):**
   - `SPEC-W6-01`: Polymarket paper & calibration gym (`src/venues/polymarket_paper.py`, `src/venues/scoring.py`, `tests/venues/test_polymarket_paper_and_safety.py`) — consolidating former W6-01..W6-05 (blind `p_ex_market` write-before-odds, fixed-unit depth-walked VWAP cost, conservative edge + fractional binary Kelly + caps, SQLite scoring ledger for Brier/log-loss/skill/PnL, AST zero-real-money safety guard).
   - `SPEC-W6-02`: Hyperliquid read-only mainnet collector + paper/testnet simulator (`src/venues/hyperliquid_paper.py`, `tests/venues/test_hyperliquid_paper_and_safety.py`) — consolidating former W6-06..W6-09 (pure-stdlib HTTPS `POST https://api.hyperliquid.xyz/info` collector, delta-neutral funding-rate arb, maker-limit multi-day breakouts with full margin/funding/liquidation accounting, AST zero-mainnet-write safety guard).
   - `SPEC-W6-03`: Final 4-way causal ablation (`V0`..`V3` in `src/ablation.py` / `src/venues/final_ablation.py`, `tests/venues/test_final_ablation.py`) — consolidating former W6-10 (shared Wave 2 `CostModel`, paired day-blocked bootstrap, honest excluded-component reporting so uncalibrated Wave 5 System 1 is never fabricated as "on", reproducible artifact hash).
   - `SPEC-W6-04`: Pre-registered forward-paper evaluator (`src/venues/forward_paper.py`, `artifacts/research/W6-forward-paper.md`) + pure no-override decision gate (`ops/final_decision.py`, `artifacts/research/W6-decision.md`, wired to `ops/deploy_gate.py`, `tests/venues/test_forward_paper_and_decision.py`) — consolidating former W6-11..W6-12.
   - `SPEC-W6-05`: Docs (`README.md`, `README_SIMPLE.md`, `CHANGELOG.md`, `OPERATIONS.md`, `/root/Knowledge/Projects/financebot/Sources.md`, `specs/ACCEPTANCE-COVERAGE.md`, `Vision.md` + vault mirror) and independent Wave 6 closure gate under `D-032` single-reviewer rules (`Reviewer — Claude Sonnet 5.5`, read-only, 2-fail owner escalation, pragmatic blocking bar) — consolidating former W6-13.
2. **Five Pre-Flight Spec Fixes Baked Into `specs/WAVE-6-polymarket-and-hyperliquid.md`:**
   - **Unit separation (`SPEC-W6-01`):** Strictly separate `notional_usd` (dollars spent) from `contracts = notional_usd / vwap` (binary shares paying `$1.00`) in both `depth_walked_cost` and `authorize_trade`, fixing the original `Q` unit-mixing bug. Explicitly sort Polymarket CLOB `asks` ascending and `bids` descending (live read-only probe on `2026-12-06T09:07:58Z` verified `clob.polymarket.com/book` returns bids ascending and asks descending). Support both explicit linear `fee_bps` and Polymarket's live-verified quadratic taker fee `rate * contracts * p * (1 - p)`.
   - **Pure-stdlib read-only Hyperliquid client (`SPEC-W6-02`):** Use stdlib `urllib.request` against `POST https://api.hyperliquid.xyz/info` (`metaAndAssetCtxs`, `l2Book`, `fundingHistory`) with zero `hyperliquid-python-sdk` / `Exchange` / `eth_account` dependency installed in `.venv`, making the zero-mainnet-write invariant structurally airtight. Derive `mid_price = (best_bid + best_ask) / 2` directly from `l2Book` (guaranteeing `bid <= mid <= ask`) while preserving `mark_price` from `metaAndAssetCtxs`.
   - **Clock-skew alignment with Wave 3 (`SPEC-W6-02`):** Preserve verbatim UTC `exchange_ts` and `received_at` without clamping and surface `clock_skew_seconds` + `clock_skew_flagged` matching `src/intel/recorder.py` (`SPEC-W3-08`), eliminating the contradiction with `received_at >= exchange_ts`.
   - **Signed funding-arb basis & maker adverse-selection sensitivity (`SPEC-W6-02`):** Charge only adverse basis drag `max(0.0, -basis_entry_bps)` on `Long Spot + Short Perp` (positive contango basis is not penalized as drag) while modeling explicit isolated short-perp liquidation + rebalance buffer; model both live-verified Hyperliquid Tier-0 `1.5 bps` maker fee (`2026-12-06` schedule) and the `1.0 bp` maker tier explicitly, plus `fill_mode` (`"touch"` vs `"trade_through"`) sensitivity for breakout adverse selection.
   - **Honest `STAY_SOAK` post-deploy forward-paper milestone (`SPEC-W6-04`):** Completing 6–8 calendar weeks of live paper trading (`>= 100` fills) is post-deploy, not runnable inside a coding wave (mirroring `D-034`'s `n >= 200` System 1 calibration milestone). Wave 6 ships the full pre-registration schema, evaluator, and `ops/final_decision.py` + `artifacts/research/W6-forward-paper.md` / `W6-decision.md` honestly emitting **`STAY_SOAK` (`0 / 100` live forward fills; `FINANCEBOT_PAPER=true`)** while testing every branch (`PROMOTE`, `STAY_SOAK`, `KILL_CRITERIA`, `BLOCKED`) deterministically on offline fixtures.
3. **Zero Real Capital & Zero Earlier-Wave Regressions:** `FINANCEBOT_PAPER=true` stays; Waves 1–5 (`src/llm/`, `src/system1/`, `src/intel/`) and `/opt/financebot` remain untouched (only additive `V3` ablation/deploy-gate integration where required by `SPEC-W6-03`/`04`). `D-032` and `D-033` continue to apply throughout.

**Tradeoffs:** Avoids 13-item ceremony and prevents a calendar-time deadlock on `SPEC-W6-11`, while keeping every safety, accounting, and statistical discipline from `Vision.md` intact and fixing five real formula/API bugs before a single line of venue code is written.
