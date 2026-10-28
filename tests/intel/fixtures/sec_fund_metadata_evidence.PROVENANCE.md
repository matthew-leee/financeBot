# Provenance — `sec_fund_metadata_evidence.json`

**File:** `tests/intel/fixtures/sec_fund_metadata_evidence.json`
**Consumed by:** `src/intel/ontology.py::load_sec_fund_metadata` (injected via
`build_ontology(sec_fund_metadata=...)`) and
`tests/intel/test_ontology.py::test_sec_fund_metadata_evidence_is_traceable`.
**Schema:** `sec-edgar-filing-index-excerpts/v1` — a hand-transcribed excerpt
table, **NOT raw API responses** and not a download of any SEC data file.

## What this fixture is

Offline, human-verified **excerpts** of SEC EDGAR filing-index pages, captured
during architect-approved web research (`pi_search`, read-only) and transcribed
by hand with their source URLs and filing dates. `checked_at_utc`
(`2026-10-28T04:22:37Z`) is the actual system UTC time of this session's
capture pass.

| Claim | Value | Source |
|---|---|---|
| PROSHARES TRUST registrant CIK | `0001174610` | <https://www.sec.gov/Archives/edgar/data/1174610/0001752724-25-186802-index.htm> (filed 2025-08-13) |
| `PSQ` share class | series `S000006831` "ProShares Short QQQ", class `C000018469` | same index |
| `SH` share class | series `S000006828`, class `C000018466` | same index |
| `DOG` share class | series `S000006830`, class `C000018468` | same index |
| `RWM` share class | series `S000014263`, class `C000038822` | same index |
| PSQ Holdings Inc registrant CIK | `0001847064` | <https://www.sec.gov/Archives/edgar/data/0001847064/000121390024091268/0001213900-24-091268-index.htm> (filed 2024-10-22) |

## Identity semantics this evidence establishes

- **CIK identifies the registrant, not the ETF.** `PSQ`, `SH`, `DOG` and `RWM`
  are series/share classes of PROSHARES TRUST and therefore **legitimately
  share CIK `0001174610`**. Never-merge validation must NOT enforce CIK
  uniqueness across ETF share classes; identity of an ETF is
  ticker + series/class id (recorded in `share_classes`).
- `PSQH` (PSQ Holdings Inc) is a **different registrant** with CIK
  `0001847064` — the never-merge proof for the `PSQ`/`PSQH` collision is now
  grounded in real documentary evidence, not test doubles.

## Explicit gaps (fail closed)

- `series_name` is captured only for `PSQ`. It is `null` for `SH`/`DOG`/`RWM`
  because the captured excerpt did not state the series names; it is **not
  invented** here. The code-side bundled identity rows
  (`src/intel/ontology.py::_OFFICIAL_IDENTITIES`) bind each of those tickers
  to its **canonical seed name** (e.g. `SH` -> "ProShares Short S&P500"),
  which is the already-asserted entity identity, not a new source claim; the
  captured series id remains the documentary identity for the share class,
  and a row whose excerpt captured no series name binds **only** through that
  explicitly verified series identity. A ticker + CIK pair is never reused
  with a different `legal_name`.
- No CIKs beyond `0001174610` / `0001847064` are asserted. `AAPL`, `MSFT` and
  every other entity keep `cik=None` in the canonical seed unless an official
  `company_tickers.json` mapping is injected at build time
  (`build_ontology(company_tickers=...)`).
- SEC fund-metadata rows are limited to the identities captured in this
  fixture: acquisition offline can only be satisfied by the approved captured
  source identities, so a payload claiming a ticker/series outside this set is
  refused rather than trusted (extend the set by a new approved capture).
  The `company_tickers.json`-format mapping seam is unchanged and remains the
  CIK authority for ordinary equities; this fixture is the **necessary ETF
  supplement**, because ETF share classes are frequently absent from the
  company-ticker mapping (only registrant-level trust entries exist).

## Re-verification

Open each `source_url` and compare the filing-index header rows with the
`excerpt` fields. If the pages move (EDGAR archives are stable but not
guaranteed), re-capture and update `checked_at_utc`; never replace an excerpt
with an unsourced value.
