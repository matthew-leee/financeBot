# Provenance — `company_tickers_synthetic_example.json` (SYNTHETIC TEST DATA)

**File:** `tests/intel/fixtures/company_tickers_synthetic_example.json`
**Status:** **EXPLICITLY SYNTHETIC.** This is a format example / test double.
It carries **no authority** and no identity claims. Do not cite it as SEC data.
**Consumed by:** `tests/intel/test_ontology.py` (seam-mechanics proof for the
`company_tickers.json`-format mapping loader).
**Schema:** exact official SEC `company_tickers.json` row shape — a JSON object
keyed by row index, each row `{"cik_str": <int>, "ticker": <str>, "title":
<str>}` — which is what the loader
(`src/intel/ontology.py::load_company_tickers`) requires.

## Honest description of where these values came from

The two rows (`AAPL` / `MSFT`) were **hand-transcribed from mocks already in
this repository** (`tests/test_macro_vintage.py`, `tests/test_macro_connectors.py`),
i.e. from test fixtures, **not** from a captured SEC source. The numeric CIK
values coincide with widely published SEC CIK-registry values for Apple Inc.
and Microsoft Corp, but **no SEC document for them was captured or verified in
this project**, so they are treated as clearly-labelled synthetic doubles
(`Decisions.md` D-008/D-014): they prove the loader/binding *mechanism*, and
tests assert them exactly as they assert other test doubles (`9990000001`…).

Earlier revisions of this file described it as a checked extract of the
official registry; that claim was **unsupported** (reviewer FAIL finding on
`SPEC-W3-02` round 1) and has been removed. Nothing downstream may treat these
rows as authority.

## Where real CIK evidence lives

Real, source-provenanced CIK evidence (URLs + check date, labelled extracts,
not raw API responses) lives in
`tests/intel/fixtures/sec_fund_metadata_evidence.json` (see its PROVENANCE
sidecar). It covers the ProShares Trust share classes `PSQ`/`SH`/`DOG`/`RWM`
(CIK `0001174610`) and PSQ Holdings Inc (`PSQH`, CIK `0001847064`) only.

## Explicit gap (fail closed — no invented CIK/asset identity)

Every entity not covered by `sec_fund_metadata_evidence.json` keeps
`cik = None` in the canonical seed. In particular `AAPL`/`MSFT` seeds carry
`cik = None` even though this synthetic example contains their rows: a CIK is
bound to a production entity only through an **injected official
`company_tickers.json` mapping** (`build_ontology(company_tickers=...)`) or the
source-provenanced fund-metadata evidence above.

## Rules encoded by the consumer (`load_company_tickers`)

- Rows must carry `ticker`, `cik_str` **and `title`** (the official shape
  includes `title`; it is no longer ignored — the binder checks it against the
  entity's name surfaces and refuses a mismatch).
- Malformed rows (missing fields, non-integer or out-of-range or all-zero CIK)
  raise `OntologyIntegrityError` — nothing is skipped silently.
- One ticker maps to exactly one CIK; any duplicate ticker rows raise
  (even agreeing duplicates — the official file is unique per ticker).
- CIK is authoritative over ticker, but never invented: a ticker absent from
  every source keeps `cik = None`.
