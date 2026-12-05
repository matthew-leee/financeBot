---
project: financebot
wave: 3
slug: intel-engine-v2
title: "Wave 3 — Political-Economical & Asymmetric Primary Intelligence Engine v2 (src/intel/)"
requirements: [FBOT-04, RD-01, RD-08]
status: detailed-spec
authored: 2026-10-26
baseline_commit: af8b537705d7b1fd7b0c7df46b09ea4f650ba895
depends_on: WAVE-1-foundation-and-ops.md, WAVE-2-stop-bleed-and-replay.md
authority: Vision.md (repository copy)
---
<!-- acceptance-protocol-link:start -->
**Acceptance protocol — applies to every item in this file.** Central protocol:
[`specs/ACCEPTANCE-PROTOCOL.md`](ACCEPTANCE-PROTOCOL.md) · per-item coverage inventory:
[`specs/ACCEPTANCE-COVERAGE.md`](ACCEPTANCE-COVERAGE.md) · pre-dispatch template:
[`specs/ACCEPTANCE-TEMPLATE.md`](ACCEPTANCE-TEMPLATE.md). Every `SPEC-W*-NN` item is inventoried in
the coverage file with its recorded state, targeted evidence command and pre-dispatch contract. This
notice is documentation-only: it does **not** rewrite, re-score or lower any historical acceptance
(closed Wave 1 / Wave 2 / `SPEC-W3-01` history and the recorded `SPEC-W3-02` `FAIL` stand unchanged);
`Vision.md` remains the authoritative destination contract.
<!-- acceptance-protocol-link:end -->

# Wave 3 — Political-Economical & Asymmetric Primary Intelligence Engine v2

Final goal: production-ready **risk-adjusted, net-profitable autonomous multi-asset trading and
prediction-market platform**. Wave 3 replaces `"{symbol} stock"` Google-News scraping with an
immutable, point-in-time (PIT), entity-resolved, primary-source intelligence pipeline whose every
fact is reconstructable at decision time. Its signals feed later waves (router, System 1, venue
probability estimates) and are measured through Wave 2's causal replay only.

Wave 3 does **not** add LLM routing, System 1, Polymarket trading or Hyperliquid code.

## 0. Entry gate

| # | Condition |
|---|---|
| E1 | Wave 1 `SPEC-W1-*` and Wave 2 `SPEC-W2-*` all `PASS`; both committed |
| E2 | Suite green; `src/replay.py` is the only ablation path |
| E3 | PIT store guarantees from `SPEC-W1-08`/`SPEC-W1-09` (intraday bars, vintage-safe revision IDs) are in place — Wave 3 extends that store, never forks it |
| E4 | No paid data vendor or new metered service is introduced without approval |

## 1. Coverage map

| Requirement | Wave 3 sub-scope | Items |
|---|---|---|
| **FBOT-04(a)** | Canonical Entity & ETF Macro-Driver Ontology (legal name + CIK + Alpaca asset name; fixes `PSQ`/`SH`/`DOG` collisions) | `SPEC-W3-01`, `SPEC-W3-02` |
| **FBOT-04(b)** | SEC EDGAR: item-coded `8-K` material events + `Form 4` open-market insider purchase clusters with true acceptance timestamps | `SPEC-W3-03` |
| **FBOT-04(c)** | Vintage-safe FRED macro/yield/credit spreads (`DGS10, DGS2, DFII10, BAMLH0A0HYM2, CPIAUCSL, FEDFUNDS`) | `SPEC-W3-04` |
| **FBOT-04(d)** | Caldara-Iacoviello `GPRD/GPRT/GPRA` + GDELT geopolitical/supply-chain shocks | `SPEC-W3-05`, `SPEC-W3-06` |
| **FBOT-04(e)** | Polymarket CLOB `prices-history` + Kalshi `candlesticks` backfill and live book snapshot recorder | `SPEC-W3-07`, `SPEC-W3-08` |
| **FBOT-04(f)** | Deterministic, versioned 4-Gate Filter (entity, source tier, 7-day novelty decay, causal horizon) | `SPEC-W3-09` |
| integration | Retire Google-News scraping, wire v2 into the strategist | `SPEC-W3-10` |
| **RD-01** | Prior-art review + news-quality rubric + scored sample corpus | `SPEC-W3-11` |
| **RD-08** | Adversarial entity/vintage fixtures; leakage proof | `SPEC-W3-12` |

## 2. Global invariants

1. **Append-only PIT.** Records are never mutated or deleted; corrections are new vintages with new
   `revision_id`s (`SPEC-W1-09` semantics).
2. **Two timestamps are mandatory:** `event_time` (when the fact happened) and `available_at` (when
   we could know it). No record may be used before `available_at`.
3. **Entity precision before sentiment.** A headline that cannot be resolved to exactly one
   canonical entity is rejected by gate 1 — never guessed.
4. **Primary sources outrank commentary.** Tier-3 retail clickbait is banned by gate 2, not merely
   down-weighted.
5. **Everything is versioned:** ontology, filter, rubrics, connector schemas carry explicit version
   strings persisted with every derived signal.
6. **Deterministic and offline-testable**: connectors take injected transport/sleeper/clock seams;
   tests never reach the network.
7. **Loader-boundary trust model (`D-029` / `D-030`, applies Wave-3-wide):** external payloads,
   files, and SQLite/JSONL artifacts are validated strictly at the loader/parser/disk boundary and
   fail closed. In-process Python callers are trusted code — in-process anti-tampering DRM
   (`dataclasses.replace` guards, `ContextVar` capability mints, `weakref` instance registries) is
   out of scope across `SPEC-W3-02`..`W3-12`.

---

## SPEC-W3-01 — `src/intel/` PIT store: append-only schema, package layout

**Covers:** FBOT-04 (foundation).

### Files (new package)

```
src/intel/__init__.py
src/intel/models.py          # IntelEvent, Entity, DriverLink, FilterVerdict dataclasses
src/intel/store.py           # IntelStore (SQLite, append-only) + JSONL export
src/intel/ontology.py        # SPEC-W3-02
src/intel/connectors/sec_edgar.py
src/intel/connectors/fred.py
src/intel/connectors/gpr.py
src/intel/connectors/gdelt.py
src/intel/connectors/polymarket.py
src/intel/connectors/kalshi.py
src/intel/recorder.py        # SPEC-W3-08 book snapshots
src/intel/filter.py          # SPEC-W3-09 4-Gate Filter
src/intel/features.py        # derive model features from IntelStore (no look-ahead)
src/intel/service.py         # orchestration: fetch -> filter -> store -> features
```

### Anchors to reuse (not duplicate)

| Existing | Reuse |
|---|---|
| `src/data.py:PointInTimeRecord` | Shared PIT record type; IntelEvent wraps it with content fields |
| `src/data.py:731-738` (`_by_key`) | Same key semantics: `(source, entity_id, field, event_time, revision_id)` |
| `src/data.py:775-798` (`_series`) | Same as-of query semantics; `IntelStore` must expose an equivalent |
| `src/macro.py:FredConnector` / `BlsConnector` / `SecEdgarConnector` | Reuse transport/rate-limit patterns; **no second HTTP implementation** |
| `src/macro.py:PointInTimeFeatureStore` | Live decision path already reads it; `src/intel/features.py` writes derived records into it (new `source="intel"`) |

### Contract — `src/intel/store.py`

```python
SCHEMA_VERSION = 1
FILTER_VERSION_PREFIX = "4g"

@dataclass(frozen=True)
class IntelEvent:
    event_id: str                 # sha256(source|natural_key|available_at)
    source: str                   # "sec_8k" | "sec_form4" | "fred" | "gpr" | "gdelt" | "polymarket" | "kalshi"
    source_version: str           # connector schema version
    event_time: datetime          # UTC-aware
    available_at: datetime        # UTC-aware, >= event_time
    retrieved_at: datetime
    entity_ids: tuple[str, ...]   # canonical entity ids, may be empty only for macro events
    title: str
    body: str
    url: str | None
    content_hash: str
    revision_id: str
    raw: dict                     # frozen JSON, source payload subset
    ontology_version: str
    filter_version: str

class IntelStore:
    def __init__(self, path: str | Path) -> None: ...
    def append(self, events: Iterable[IntelEvent]) -> int: ...      # idempotent by event_id
    def insert_rejected(self, verdict: "FilterVerdict") -> None: ...# audit of gate rejections
    def events_as_of(self, as_of: datetime, *, entity_ids=None, sources=None,
                     since=None) -> tuple[IntelEvent, ...]: ...
    def series_as_of(self, entity_id: str, field: str, as_of: datetime) -> pd.Series: ...
    def counts(self) -> dict[str, int]: ...
    def vacuum_forbidden(self) -> None: ...                        # guard: no DELETE allowed
```

SQLite tables: `events`, `rejected`, `schema_meta`; append-only enforced by `BEFORE UPDATE`/
`BEFORE DELETE` triggers that `RAISE(ABORT, 'intel store is append-only')`; a test proves an
`UPDATE`/`DELETE` fails.

Invariants:

- `I1` Idempotent append: same `event_id` twice ⇒ one row.
- `I2` `events_as_of(t)` returns only `available_at <= t`, ordered deterministically.
- `I3` No update/delete path exists (SQLite triggers + no API).
- `I4` `raw` payloads are JSON-serializable and hash-stable (`content_hash = sha256(canonical_json)`).
- `I5` Schema/filter/ontology versions are persisted per row and in `schema_meta`.
- `I6` Store is exportable to JSONL (for audit) without loss.

### Required tests

`tests/intel/test_intel_store.py`: idempotent append; as-of exclusion; update/delete rejected by
trigger; JSONL round-trip; version fields present; corrupt DB fails closed (no silent re-init).

---

## SPEC-W3-02 — Entity & ETF Macro-Driver Ontology (fixes `PSQ`, `SH`, `DOG` collisions)

**Covers:** FBOT-04(a), RD-08.
**Defect:** `src/news.py:176-177` queries `"{symbol} stock"`; `PSQ` collides with `PSQ Holdings`,
`SH` with many names, `DOG` with "dog" — headlines about an unrelated company are attributed to the
inverse ETF. `OPERATIONS.md` §7 item 8 records this as still open.

### Contract — `src/intel/ontology.py`

```python
ONTOLOGY_VERSION = "1.0.0"

@dataclass(frozen=True)
class Entity:
    entity_id: str                # "equity:US:AAPL" | "etf:US:PSQ" | "macro:US:CPIAUCSL" | "event:US:SEC:8K"
    ticker: str | None
    legal_name: str
    aliases: tuple[str, ...]
    cik: str | None               # zero-padded 10-digit
    alpaca_asset_name: str | None
    asset_class: Literal["equity", "etf", "crypto", "macro"]
    driver_links: tuple["DriverLink", ...] = ()

@dataclass(frozen=True)
class DriverLink:
    driver_id: str                # "rates:us10y", "credit:hy_oas", "commodity:oil", "vol:vix", "usd:broad"
    sign: Literal[-1, 1]
    weight: float                 # 0 < w <= 1
    rationale: str

def resolve(text: str, *, ticker_hint: str | None = None, asset_class: str | None = None) -> tuple[Entity, ...]: ...
def resolve_exact(ticker: str, *, asset_class: str | None = None) -> Entity: ...
def driver_exposure(entity_id: str) -> tuple[DriverLink, ...]: ...
```

ETF driver map (required seed, each with `rationale`):

| ETF | Drivers (sign) |
|---|---|
| `TLT`, `IEF` | `rates:us10y` (−1, 1.0), `rates:real10y` (−1, 0.8) |
| `LQD` | `credit:ig_oas` (−1, 0.9), `rates:us10y` (−1, 0.6) |
| `HYG` | `credit:hy_oas` (−1, 1.0), `equity:spx` (+1, 0.3) |
| `SGOV` | `rates:us3m` (+1, 0.9) |
| `PSQ`, `SH`, `DOG`, `RWM` | `equity:ndx`/`equity:spx`/`equity:dji`/`equity:rut` (−1, 1.0) |
| `SETH`, `BITI` | `crypto:eth`/`crypto:btc` (−1, 1.0) |
| `GLD` | `commodity:gold` (+1, 1.0) |
| `USO` | `commodity:oil` (+1, 1.0) |

Collision rules:

- Bare ticker is **never** sufficient when the name in the text is not an alias/legal name of that
  ticker's entity ⇒ reject with `NoCanonicalEntity`.
- `resolve("PSQ")` ⇒ `etf:US:PSQ`; `resolve("PSQ Holdings")` ⇒ `equity:US:PSQH` (different entity,
  and a test proves the two never merge).
- Ambiguous tickers (`SH`, `DOG`, `AI`, `MO`, `ALL`, `KEY`) require `ticker_hint` + asset class, or
  a disambiguating alias; otherwise `AmbiguousEntity` (rejected by gate 1, never guessed).
- CIK lookups use the official `company_tickers.json` mapping; CIK is authoritative over ticker.

Invariants:

- `I1` `resolve_exact("PSQ")` and `resolve_exact("PSQH")` yield different `entity_id`s, CIKs and
  names.
- `I2` The same text maps deterministically to the same entity set (no randomness, no LLM).
- `I3` Every ETF in `config.CORE_UNIVERSE` + `config.HEDGE_UNIVERSE` has an ontology entry or an
  explicit `ontology_gap` failure at test time (fail CI, not runtime silence).
- `I4` Driver links are data, not code paths; changing a weight is a version bump.
- `I5` Unknown symbols are rejected, never auto-created by ticker concatenation.

### Trust Boundary

- External data loaders (`load_company_tickers`, `alpaca_asset_names`) validate
  inputs strictly at the loader boundary: valid shape, non-zero 10-digit CIK,
  issuer title matches the entity legal name or a canonical non-ticker alias,
  normalized-key collisions fail closed, no silent last-write-wins.
- In-process Python callers are trusted code. In-process anti-tampering DRM
  (`dataclasses.replace` guards, `ContextVar` capability mints, `weakref`
  instance registries) is explicitly out of scope: there is no unvalidated
  construction path to guard, only the external acquisition boundary.

### Wave 5 disambiguation seam

`AmbiguousEntity(message, *, candidates: tuple[Entity, ...] = (), reason: str = "ambiguous_mention")`
is the deterministic shortlist handoff seam for Wave 5 System 1 disambiguation:
gate 1 rejects `gate1_entity_ambiguous` events whose `candidates` carry 1–2
ontology entities (sorted by `entity_id`) for the `entity_disambiguation`
rubric (see `specs/WAVE-5-system1-tactical-rubric.md`).

`search_query_for(symbol_or_entity_id, *, asset_class=None) -> str` returns the
exact quoted Alpaca asset name (`alpaca_asset_name`) or legal name (`legal_name`)
for news queries, closing `OPERATIONS.md` §7 item 8 (query with the exact quoted
fund name so bare-ticker collisions cannot happen).

### Required tests

`tests/intel/test_ontology.py`:

| Test | Asserts |
|---|---|
| `test_psq_vs_psq_holdings_never_collide` | two distinct ids/CIKs/names |
| `test_bare_ticker_ambiguous_requires_hint` | `SH`, `DOG` raise `AmbiguousEntity` without hint |
| `test_alpaca_asset_name_used_for_disambiguation` | uses injected Alpaca asset names |
| `test_every_configured_symbol_has_ontology_entry` | no gaps in `CORE_UNIVERSE ⊕ HEDGE_UNIVERSE` |
| `test_driver_map_covers_duration_and_credit_etfs` | TLT/IEF/LQD/HYG/DGS links present |
| `test_ontology_version_is_stable_and_persisted` | version string in events |

---

## SPEC-W3-03 — SEC EDGAR: item-coded `8-K` + `Form 4` insider purchase clusters

**Covers:** FBOT-04(b), RD-08.

### Anchors

| Existing | Reuse/change |
|---|---|
| `src/macro.py:352-493` (`SecEdgarConnector`, `fetch_filings`, `_parse_submissions`) | Extend: parse `acceptanceDateTime` (already required by `SPEC-W1-09`), `items` for 8-K, and Form 4 XML |
| `src/macro.py:466-485` | Current emit is `field="filing_date"` only | Add `field="material_event"` (8-K items) and `field="insider_purchase"` (Form 4 aggregate) |
| `config.py` SEC user-agent env | Keep; SEC requires a contact UA and ≤10 req/s; enforce `API_CALL_DELAY_SECONDS` |

### Contract — `src/intel/connectors/sec_edgar.py`

```python
SEC_CONNECTOR_VERSION = "1.0.0"

MATERIAL_8K_ITEMS = {
    "1.01": "material_definitive_agreement",
    "1.02": "termination_of_material_agreement",
    "1.03": "bankruptcy_or_receivership",
    "2.01": "completion_of_acquisition_or_disposition",
    "2.02": "results_of_operations",
    "2.03": "creation_of_direct_financial_obligation",
    "2.05": "costs_associated_with_exit_or_disposal",
    "2.06": "material_impairments",
    "3.01": "notice_of_delisting",
    "4.01": "change_in_certifying_accountant",
    "4.02": "non_reliance_on_prior_financials",
    "5.01": "change_in_control",
    "5.02": "departure_or_appointment_of_officers",
    "7.01": "regulation_fd_disclosure",
    "8.01": "other_material_event",
}

POISON_PILL_ITEMS = {"9.01"}          # exhibits only: never a standalone event

@dataclass(frozen=True)
class InsiderPurchase:
    issuer_cik: str
    insider_name: str
    insider_cik: str | None
    transaction_code: str            # "P" open-market purchase, "S" sale, "A" grant, ...
    transaction_date: date
    shares: float
    price_per_share: float | None
    aggregate_usd: float
    is_10b5_1_plan: bool             # aff10b5One == 1
    is_derivative: bool
    accession: str
    acceptance_time: datetime

PENDING_FILTER_VERSION = "4g-pending" # satisfies models.py FILTER_VERSION_PREFIX before W3-09 runs

@dataclass(frozen=True)
class InsiderCluster:
    issuer_cik: str
    entity_id: str | None
    insiders: tuple[str, ...]
    distinct_insiders: int
    aggregate_usd: float
    cluster_score: float
    event_time: datetime             # acceptance_time of the last purchase in the cluster
    available_at: datetime           # max(acceptance_time of each purchase)
    accessions: tuple[str, ...]
    revision_id: str                 # deterministic key over issuer_cik + sorted accessions

@dataclass(frozen=True)
class SecFetchResult:
    events: tuple[IntelEvent, ...] = ()
    purchases: tuple[InsiderPurchase, ...] = ()
    clusters: tuple[InsiderCluster, ...] = ()
    errors: tuple[str, ...] = ()

def fetch_8k_events(...) -> SecFetchResult: ...
def fetch_form4_purchases(...) -> SecFetchResult: ...
def insider_purchase_clusters(
    purchases: Sequence[InsiderPurchase],
    *,
    window_days: int = 14,
    min_distinct_insiders: int = 2,
    min_aggregate_usd: float = 50_000.0,
    errors: list[str] | None = None,
) -> tuple[InsiderCluster, ...]: ...
```

Formulas:

```
open_market_purchase  = transaction_code == "P" and not is_derivative and not is_10b5_1_plan
aggregate_usd         = shares * price_per_share        (when price missing -> exclude + report)
cluster(t)            = set of distinct insider_cik/name with a purchase in (t - 14d, t]
cluster qualifies     iff |insiders| >= 2 and sum(aggregate_usd) >= 50_000
cluster_score         = log1p(sum(aggregate_usd)) * |insiders|
event_time            = acceptance_time of the LAST purchase in the cluster
available_at          = max(acceptance_time of each purchase)      # no early cluster knowledge
```

8-K event:

```
event_time   = acceptance_time (fallback: filing_date + conservative lag)
available_at = event_time
items        = parsed "items" string split on ","
material     = any item in MATERIAL_8K_ITEMS and item not in POISON_PILL_ITEMS
```

Invariants:

- `I1` No Form 4 cluster is emitted before its last constituent purchase's acceptance time.
- `I2` Sales (`S`), grants (`A`), derivative transactions and 10b5-1 plan adoptions are excluded from
  the cluster (documented; tests per exclusion).
- `I3` Every event carries the accession number as `revision_id` and a deterministic `event_id`.
- `I4` Rate limiting: delay between SEC calls; a test asserts `sleep` called between requests.
- `I5` Malformed XML/section payloads are counted in `result.errors` and never raise through.
- `I6` 8-K `9.01` alone never produces a material event.

### Required tests

`tests/intel/test_sec_edgar.py`: 8-K item parsing; poison-pill exclusion; acceptance timestamp
preference; Form 4 code filtering; 14-day cluster window edges (day 14 included, day 15 excluded);
min insiders/aggregate boundaries; no-look-ahead cluster availability; rate-limit calls; malformed
payload non-fatal.

---

## SPEC-W3-04 — Vintage-safe FRED yields/credit spreads + derived macro features

**Covers:** FBOT-04(c), builds on `SPEC-W1-09`.

### Anchors

| File:line | Change |
|---|---|
| `src/macro.py:124-228` (`FredConnector` + `fetch_series`) | Keep; extend the series map (config) with `DGS10, DGS2, DFII10, BAMLH0A0HYM2, CPIAUCSL, FEDFUNDS` (some already present) |
| `src/macro.py:213` | Vintage-safe `revision_id` (already `SPEC-W1-09`) |
| `src/intel/features.py` (new) | Derive `macro:*` fields into the PIT feature store with `source="intel"`, `available_at` = max(input available_ats) |
| `config.py` `FRED_SERIES` | Document units: yields in percent, OAS in percent, CPI index level, FEDFUNDS percent |

### Derived fields (all PIT-gated)

```
slope_2s10s_pct          = DGS10 - DGS2
real_yield_10y_pct       = DFII10
real_yield_change_20d_bps= (DFII10_t - DFII10_{t-20d}) * 100
hy_oas_pct               = BAMLH0A0HYM2
hy_oas_change_20d_bps    = (HY_t - HY_{t-20d}) * 100
cpi_yoy_pct              = (CPIAUCSL_t / CPIAUCSL_{t-12m} - 1) * 100
fed_funds_pct            = FEDFUNDS
```

`available_at(derived) = max(available_at(inputs))`; if any input is missing, the derived field is
**absent** (not zero, not forward-filled across vintages).

Lookback conventions (`D-030`, matching `src/rate_guard.py` and avoiding weekend/holiday gaps):
- `DFII10_{t-20d}` and `HY_{t-20d}` = the **20th prior stored observation** (20 business observations
  back) among observations with `available_at <= as_of`, using the latest vintage known at `as_of`
  per observation date.
- `CPIAUCSL_{t-12m}` = the stored observation matching `(year - 1, month)` known at `as_of`; if
  that calendar month is absent, `cpi_yoy_pct` is omitted (never interpolated or zero-filled).

Invariants:

- `I1` Derived records never precede their slowest input's availability.
- `I2` Revisions produce new derived records rather than rewriting history.
- `I3` A revision that changes a prior value does not retroactively change a stored derived record.
- `I4` Missing inputs ⇒ `*_missing` indicator (existing `query_asof` pattern in `src/data.py:800-830`).
- `I5` Units are pinned by tests (percent vs bps conversion exactly once).

### Required tests

`tests/intel/test_fred_features.py`: derived formulas exact; as-of gating; revision append;
missing-input absence + indicator; unit conversion; no cross-vintage forward-fill.

---

## SPEC-W3-05 — Caldara-Iacoviello Geopolitical Risk (`GPRD`, `GPRT`, `GPRA`)

**Covers:** FBOT-04(d).

### Contract — `src/intel/connectors/gpr.py`

```python
GPR_CONNECTOR_VERSION = "1.0.0"
GPR_SERIES = {"GPRD": "daily", "GPRT": "threats", "GPRA": "acts"}

@dataclass(frozen=True)
class GprObservation:
    series: str
    event_time: datetime       # observation date (UTC midnight)
    value: float
    available_at: datetime     # publication/data-file timestamp if known, else +1 day conservative
    revision_id: str
    source_url: str

def fetch_gpr(*, start, end, http_get=..., sleeper=...) -> tuple[GprObservation, ...]: ...
def gpr_shock(series: pd.Series, *, window: int = 252, z_threshold: float = 2.0) -> ...
```

Formulas:

```
z_t          = (GPRD_t - mean(GPRD[t-252:t])) / sd(GPRD[t-252:t], ddof=1)
shock        = z_t >= 2.0
escalation   = GPRD_t / max(GPRD[t-20:t]) - 1 >= 0.25
acts_ratio   = GPRA_t / GPRD_t            (0 when GPRD == 0 -> missing, never div-by-zero)
```

Invariants:

- `I1` `available_at` = dataset publication stamp when supplied by the fixture; otherwise
  `event_time + 1 day` (conservative), never `event_time`.
- `I2` The 252-day window uses only prior observations (`shift(1)` semantics) — the current value is
  not in its own baseline.
- `I3` Zero-variance window ⇒ no z-score (reported `insufficient_history`), never `inf`.
- `I4` Series are versioned by observation date + source file vintage.

### Required tests

`tests/intel/test_gpr.py`: z-score against a hand-computed fixture; current value excluded from
baseline; zero-variance handling; escalation threshold; missing data; no look-ahead.

---

## SPEC-W3-06 — GDELT geopolitical / supply-chain shock feed

**Covers:** FBOT-04(d).

### Contract — `src/intel/connectors/gdelt.py`

```python
GDELT_CONNECTOR_VERSION = "1.0.0"

SHOCK_TAXONOMY = {
    "conflict": ("WAR", "ARMEDCONFLICT", "TERROR", "MILITARY"),
    "sanctions": ("SANCTION", "EMBARGO", "EXPORT_CONTROL"),
    "supply_chain": ("BLOCKADE", "PORT", "SHIPPING", "STRIKE", "LOGISTICS"),
    "energy": ("OIL", "GAS", "PIPELINE", "OPEC"),
}

@dataclass(frozen=True)
class GdeltFetchResult:
    events: tuple[IntelEvent, ...] = ()
    errors: tuple[str, ...] = ()

def fetch_events(*, query: str, start: datetime, end: datetime, max_records: int = 250,
                 http_get=..., sleeper=...) -> GdeltFetchResult: ...
def classify_shock(text: str) -> tuple[str, ...]: ...
def shock_intensity(
    events: Sequence[IntelEvent],
    *,
    as_of: datetime,
    window_hours: int = 24,
) -> dict[str, float]: ...
```

Rules:

- GDELT `seendate` is the event time; `available_at = seendate + ingestion lag` (GDELT 15-minute
  update cadence + safety margin, documented constant).
- Deduplicate by source URL + title hash.
- No entity attribution unless gate 1 resolves it; macro shocks may have empty `entity_ids`.
- Language/false-positive handling: query restricted to English + trusted domains; source-tier gate
  still applies.

Invariants:

- `I1` No event available before `seendate + lag`.
- `I2` Intensity counts are computed over `(as_of - window_hours, as_of]` (strictly gated by
  `available_at <= as_of`, zero `datetime.now()` calls) using **absolute counts** (float count per
  taxonomy key, `0.0` when absent).
- `I3` A feed error degrades to zero events + `errors` entry, never an exception storm.
- `I4` Rate limit respected (GDELT asks for ≤1 req/5s).

### Required tests

`tests/intel/test_gdelt.py`: classify taxonomy; dedupe; lag gating; error degradation; rate limit;
intensity window boundary.

---

## SPEC-W3-07 — Polymarket CLOB + Kalshi historical backfill

**Covers:** FBOT-04(e), feeds `FBOT-08`.

### Contract — connectors

```python
# src/intel/connectors/polymarket.py
POLYMARKET_CONNECTOR_VERSION = "1.0.0"

@dataclass(frozen=True)
class MarketPricePoint:
    market_id: str          # condition_id / token_id
    event_time: datetime    # candle timestamp (UTC)
    probability: float      # mid or last, documented per endpoint
    bid: float | None
    ask: float | None
    volume: float | None
    available_at: datetime
    revision_id: str

@dataclass(frozen=True)
class BackfillCoverage:
    market_id: str
    expected_buckets: int
    stored_buckets: int
    missing_timestamps: tuple[datetime, ...]

@dataclass(frozen=True)
class BackfillResult:
    points: tuple[MarketPricePoint, ...] = ()
    events: tuple[IntelEvent, ...] = ()
    rejected_count: int = 0
    coverage: BackfillCoverage | None = None
    errors: tuple[str, ...] = ()

def fetch_prices_history(*, token_id: str, start, end, fidelity_minutes: int = 60,
                         http_get=..., sleeper=...) -> BackfillResult: ...

# src/intel/connectors/kalshi.py
KALSHI_CONNECTOR_VERSION = "1.0.0"

def fetch_candlesticks(*, series_ticker: str, market_ticker: str, start, end,
                       period_minutes: int = 60, http_get=..., sleeper=...) -> BackfillResult: ...
```

Rules:

- Polymarket `prices-history` returns `{t, p}`; `p` is a probability in `[0,1]`. Reject values
  outside `[0,1]` (data error) and count them.
- Kalshi candlesticks: use `yes_bid`/`yes_ask` closes; `mid = (bid+ask)/2`; if only `price` exists,
  document which and do not pretend it is a mid.
- `event_time` = candle timestamp; `available_at` = `event_time + bucket_duration` (the candle is
  only complete at the end of its bucket) **or** the API's explicit close time.
- Backfill must be resumable and rate-limited; no duplicate rows (idempotent by `revision_id`).
- Market metadata (question text, resolution rules, close time) is stored with the market id so
  later scoring (Wave 6) never re-fetches a resolved market's rules from a dead endpoint.

Invariants:

- `I1` A candle is never available before its bucket closes.
- `I2` Probabilities are validated to `[0,1]`; `NaN`/out-of-range rejected and counted.
- `I3` Backfill idempotent; re-running produces no duplicates.
- `I4` Coverage report: per market, `expected_buckets` vs `stored_buckets`, gaps listed.
- `I5` No trading/order endpoints are called — read-only public history only.

### Required tests

`tests/intel/test_prediction_market_connectors.py`: probability validation; bucket-close
availability; idempotent backfill; gap report; Kalshi bid/ask mid; rate limit; no order endpoints
asserted by an allow-list of URL paths.

---

## SPEC-W3-08 — Live order-book snapshot recorder

**Covers:** FBOT-04(e), feeds `FBOT-08`/`FBOT-09`.

### Contract — `src/intel/recorder.py`

```python
@dataclass(frozen=True)
class BookSnapshot:
    venue: str                  # "polymarket" | "kalshi" | "hyperliquid"
    market_id: str
    exchange_ts: datetime | None
    received_at: datetime
    bids: tuple[tuple[float, float], ...]   # (price, size), best-first
    asks: tuple[tuple[float, float], ...]
    checksum: str
    raw_hash: str

class InsufficientDepth(ValueError): ...

@dataclass(frozen=True)
class DepthQuote:
    vwap: float
    levels_consumed: int
    worst_price: float
    filled: float

class SnapshotRecorder:
    def __init__(self, path: str, *, fsync_interval: int = 100, max_bytes: int = ...) -> None: ...
    def record(self, snap: BookSnapshot) -> None: ...     # append-only JSONL
    def depth_walk(self, market_id: str, side: str, notional: float,
                   *, as_of: datetime | None = None) -> DepthQuote: ...
```

Formulas (depth walk, used again in Wave 6):

```
walk(side, Q):                     # buy cost for Q notional against asks
  remaining = Q
  cost = 0
  for price, size in asks:         # ascending price
      level_notional = price * size
      take = min(remaining, level_notional)
      cost += take
      remaining -= take
      if remaining <= 0: break
  if remaining > 0: raise InsufficientDepth
  vwap = Q / sum(take/price)       # share-weighted harmonic, exact for notional walk
  return DepthQuote(vwap=vwap, levels_consumed=n, worst_price=price, filled=Q)
```

Invariants:

- `I1` Snapshots are append-only and hash-linked (each line carries `prev_hash`) so tampering is
  detectable.
- `I2` `depth_walk` refuses insufficient depth (`InsufficientDepth`, never extrapolates the last
  level); `side="buy"` walks `asks` ascending, `side="sell"` walks `bids` descending; crossed,
  unordered, or non-positive book levels fail closed.
- `I3` `exchange_ts` and `received_at` are stored verbatim as aware UTC datetimes (never silently
  clamped); `clock_skew_seconds = (received_at - exchange_ts).total_seconds()` and
  `clock_skew_flagged = (received_at < exchange_ts) or abs(clock_skew_seconds) > 5.0` are recorded
  on the JSONL entry and counter.
- `I4` Recorder failure never kills the trading loop (bounded buffer + drop counter + alert).
- `I5` Files rotate at `max_bytes` without losing the hash chain (segment header carries prev hash).

### Required tests

`tests/intel/test_recorder.py`: append/hash-chain integrity; tamper detection; depth walk exactness
vs hand-computed; insufficient depth; rotation; drop counter; skew flag.

---

## SPEC-W3-09 — Deterministic, versioned 4-Gate Filter

**Covers:** FBOT-04(f), RD-01.

### Contract — `src/intel/filter.py`

```python
FILTER_VERSION = "4g-v1"

SOURCE_TIERS = {
    1: {"sec.gov", "fred.stlouisfed.org", "federalreserve.gov", "bls.gov",
        "matteoiacoviello.com", "gdeltproject.org", "polymarket.com", "kalshi.com"},
    2: {"reuters.com", "apnews.com", "ft.com", "wsj.com", "bloomberg.com", "economist.com"},
    3: {"fool.com", "seekingalpha.com", "zacks.com", "benzinga.com", "marketbeat.com",
        "insidermonkey.com", "investopedia.com", "yahoo.com", "nasdaq.com"},
}
BANNED_TIER_3 = True          # gate 2 bans, not down-weights

# Reuse immutable GateResult and FilterVerdict from src/intel/models.py (never redefine).
from src.intel.models import FilterVerdict, GateResult

def apply_filter(
    event: IntelEvent,
    *,
    as_of: datetime,
    known_events=(),
    ontology: Ontology | None = None,
) -> FilterVerdict: ...
```

Gate definitions:

1. **Entity disambiguation** — `event.entity_ids` must be non-empty for company events and every id
   must exist in `ontology` (unknown id ⇒ `gate1_unknown_entity`); macro events may have empty
   `entity_ids` only when `source in MACRO_SOURCES` or `raw["macro"] is True`. When `raw` carries
   `mention_text` (or headline mention verification is requested), run `ontology.resolve(...)`;
   `AmbiguousEntity` ⇒ reject (`gate1_entity_ambiguous`, persisting sorted `candidates` in
   `GateResult.detail` for Wave 5 System 1) and `NoCanonicalEntity` ⇒ reject
   (`gate1_no_canonical_entity`).
2. **Source tiering** — domain-tier lookup; tier 1/2 pass, tier 3 is **banned**
   (`gate2_banned_tier3`), unknown domain ⇒ reject (`gate2_unknown_domain`) until added with
   evidence. Subdomains inherit the parent domain rule. When `event.url is None`, primary
   `VALID_INTEL_SOURCES` map to their documented Tier-1 domain (`sec_8k`/`sec_form4` → `sec.gov`,
   `fred` → `fred.stlouisfed.org`, `gpr` → `matteoiacoviello.com`, `gdelt` → `gdeltproject.org`,
   `polymarket` → `polymarket.com`, `kalshi` → `kalshi.com`); any non-null `event.url` is ALWAYS
   domain-checked strictly so a Tier-3 URL is banned regardless of `source`.
3. **Duplicate & novelty decay (`D-030`)** — two distinct checks so rapid wire republishes never
   slip past decay:
   - **Duplicate check first:** if any event in `known_events` (with `available_at <= as_of` and
     distinct `event_id`) is equivalent (`content_hash` match OR normalized `(title, entity_ids)`
     match), reject immediately as `gate3_duplicate` (`novelty = 0.0`).
   - **Age-based novelty decay:** otherwise `age_days = max(0.0, (as_of - event.event_time).total_seconds() / 86400.0)`
     and `novelty = exp(-age_days / τ)` with `τ = config.NEWS_TAU_DAYS = 7.0`; `novelty < 0.10` ⇒
     reject as `gate3_stale`.
4. **Causal horizon tagging** — deterministic keyword/structure rules map to
   `INTRADAY | DAYS_1_5 | WEEKS_1_4 | MONTHS_1_12 | STRUCTURAL`; an event with no tag ⇒ reject
   (`gate4_unclassified`). The tag controls how long the signal may influence a thesis and is
   persisted with the feature.

Composite:

```
confidence = tier_weight * entity_precision * novelty * horizon_weight
tier_weight    = 1.0 (tier 1), 0.7 (tier 2), 0 (tier 3)
horizon_weight = INTRADAY 0.5, DAYS_1_5 0.8, WEEKS_1_4 1.0, MONTHS_1_12 0.8, STRUCTURAL 0.6
entity_precision = 1.0 exact ticker+name match, 0.9 alias+CIK, 0.7 alias only (rejected if ambiguous)
```

Invariants:

- `I1` Gate order is fixed 1→2→3→4; the first failure short-circuits but all attempted gates are
  recorded.
- `I2` `FILTER_VERSION` and `ONTOLOGY_VERSION` are persisted on every verdict.
- `I3` Rejected events are stored in `rejected` with the gate + reason (auditable, not dropped).
- `I4` The filter is pure/deterministic: same event + same `as_of` + same known history ⇒ identical
  verdict.
- `I5` No LLM call in the filter (deterministic only); a test asserts no network client is imported.
- `I6` Units/thresholds live in config or module constants with tests at boundaries.

### Required tests

`tests/intel/test_filter.py`: one test per gate for pass/fail; gate order; tier-3 ban (Motley Fool,
Seeking Alpha); unknown domain reject; novelty at Δt=0 (1.0) and Δt=30d (<0.02 reject); duplicate
detection; horizon tag coverage for representative headlines; determinism; rejection audit rows;
filter version persisted.

---

## SPEC-W3-10 — Retire Google-News scraping; wire Intel v2 into the strategist

**Covers:** FBOT-04 integration.

### Anchors

| File:line | Change |
|---|---|
| `src/news.py:6,176-177` | `"{symbol} stock"` Google News RSS query is retired from the live decision path |
| `src/news.py` (whole module) | Keep only as a legacy, flag-off adapter (`LEGACY_NEWS_ENABLED=false` default in `config.py`, env `FINANCEBOT_LEGACY_NEWS_ENABLED`); gate live callers (`src/execution.py:3274`, `curate_universe.py:196`) strictly behind it with logged neutral degradation, and support explicit `legacy_enabled=True` in `fetch_symbol_news(...)` so existing unit tests (`tests/test_universe_curator.py`) stay green without silently enabling Google News in production |
| `src/strategist.py:190-196` | Snapshot builder consumes `Intel v2` features (entity-precise, tiered, horizon-tagged) instead of raw headline counts |
| `src/data.py` `PointInTimeFeatureStore.query_asof` | New `<field>_missing` indicators for intel features (existing pattern) |
| `config.py:150` `LLM_MODEL` | **Not** changed in Wave 3 (router is Wave 4) |
| `README.md` news/intel section | New architecture diagram + source list + gate description |

### Contract

```
live decision inputs (as_of):
  intel:entity_precision          float 0..1
  intel:novelty_weighted_count    float (sum of confidence over 7d)
  intel:material_8k_count_5d      float
  intel:insider_cluster_score_14d float
  intel:gpr_shock_z               float
  intel:gdelt_shock_intensity     float (per taxonomy, 24h)
  intel:causal_horizon_mode       categorical encoded
  intel:<field>_missing           1.0 when absent
```

Invariants:

- `I1` With the legacy adapter disabled, a news-dependent path never falls back to Google News
  silently; missing intel ⇒ `*_missing` indicators + neutral treatment, logged.
- `I2` Every intel-derived feature can be traced to `event_id`s (audit join).
- `I3` Strategist decisions are reproducible from the PIT store at `as_of` (a test replays a decision
  and matches feature values exactly).
- `I4` No `available_at` violation: features at `as_of` exclude later intel.
- `I5` The strategist's `expected_return` path does not change semantics in this wave (Wave 2's
  net-edge gate still governs entries).

### Required tests

`tests/intel/test_intel_integration.py`: features present/absent; missing indicators; no legacy
fallback; PIT replay equality; decision trace join; flag default off.

---

## SPEC-W3-11 — RD-01: prior art + news-quality rubric + scored sample

**Covers:** `RD-01`; artifact `artifacts/research/RD-01-news-quality.md`.

Required content:

1. **Prior-art review** of long-horizon political-economical intel engines (vendor and academic;
   dated sources recorded in `Projects/financebot/Sources.md` or the artifact).
2. **News-quality rubric** with the criteria actually implemented by the 4-gate filter: source tier,
   entity precision, novelty, causal horizon, corroboration count. Each criterion has: definition,
   scoring, evidence for its weight, and known failure mode.
3. **Scored sample corpus**: ≥100 labeled events checked into
   `tests/intel/fixtures/rd01_sample_corpus.json` (no licensed data) with per-criterion scores and
   pinned inter-rater agreement metrics (**raw agreement %, Cohen's kappa, and 2×2 pass/reject
   confusion matrix**) between the deterministic 4-gate filter and the human label set (also
   reporting disagreements).
4. **Decision**: adopt/adjust/reject each criterion, with what would change the conclusion.

Invariants: every claim has a dated source; no fabricated counts; the sample corpus is checked into
the repo as fixtures (no live API calls).

### Required checks/tests

`tests/intel/test_rd01_rubric.py`: rubric covers all 4 gates; sample corpus schema valid; agreement
math recomputed; artifact exists and cites sources.

---

## SPEC-W3-12 — RD-08: adversarial fixtures, leakage proof, docs, commit, reviewer gate

**Covers:** `RD-08` + discipline; artifact `artifacts/research/RD-08-adversarial.md`.

Adversarial fixture set (checked in under `tests/intel/fixtures/`):

| Fixture | Must prove |
|---|---|
| PSQ vs PSQH headlines | never collide; the ETF is not moved by the private company's news |
| Same-day FRED revisions | both vintages retained; historical `available_at` immutable |
| SEC acceptance vs filing timestamps | acceptance preferred; no early availability |
| Republished wire story (same content, new URL) | novelty decay rejects as duplicate |
| Tier-3 clickbait | banned at gate 2 |
| Ambiguous tickers (`SH`, `DOG`, `AI`) | rejected unless disambiguated |
| Macro revision that changes a prior value | derived features do not retroactively change |
| Future-dated event | rejected/clamped, counted as error |

Deliverables: checked-in adversarial corpus `tests/intel/fixtures/rd08_adversarial_corpus.json`,
deterministic evaluator `src/intel/eval_rd08.py` + `tests/intel/test_rd08_adversarial.py` computing
entity-disambiguation precision/recall and leakage proof, `artifacts/research/RD-08-adversarial.md`,
docs updates (`README.md`, `README_SIMPLE.md`, `CHANGELOG.md`, `OPERATIONS.md` §4/§7 item 8 closed);
commit; reviewer table.

Reviewer gate: every `SPEC-W3-01..12` `PASS`/`FAIL` with `file:line` + test-id; any `FAIL` blocks
commit and Wave 4.

### PASS evidence

```bash
.venv/bin/python -m pytest tests/intel -q
.venv/bin/python -m pytest -q
git status --porcelain
```

---

## 3. Exit criteria

1. All 12 items `PASS`; full suite green; Wave 1–2 tests still green.
2. Every connector has fixture tests with true timestamps and rate-limit assertions; no live calls.
3. Entity disambiguation proves PSQ/PSQH (and `SH`/`DOG`) cannot collide; every configured symbol has
   an ontology entry.
4. Append-only store verified (update/delete rejected); vintage audit shows historical
   `available_at` immutability.
5. 4-gate filter is versioned, deterministic, and its rejection audit is queryable.
6. `RD-01`/`RD-08` artifacts exist with dated sources and explicit caveats.
7. Google-News `"{symbol} stock"` path is retired from live decisions.

## 4. Non-goals

- Wave 4 router / MiMo models; Wave 5 System 1; Wave 6 venue trading.
- Any paid data feed; any live scraping beyond documented public endpoints.
- Letting a headline (tier-3 or ambiguous) move size — the net-edge gate and risk machine still
  govern every order.
