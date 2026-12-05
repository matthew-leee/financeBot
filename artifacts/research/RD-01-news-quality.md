# RD-01 — News-Quality Prior Art, 4-Gate Rubric, and Scored Sample

| Field | Value |
|---|---|
| Spec | `SPEC-W3-11` (`RD-01`) |
| Artifact | `artifacts/research/RD-01-news-quality.md` |
| Fixture | `tests/intel/fixtures/rd01_sample_corpus.json` |
| Test | `tests/intel/test_rd01_rubric.py` |
| Filter | `FILTER_VERSION = "4g-v1"` (`src/intel/filter.py:36`) |
| Ontology | `DEFAULT_ONTOLOGY.ontology_version = "1.0.0"` (`src/intel/ontology.py:16`) |
| Corpus anchor | `as_of = 2026-11-15T16:00:00+00:00` |
| Corpus created | `2026-12-05` |
| Prior-art retrieval date | `2026-12-05` |
| Status | Offline research artifact. No live API calls, no licensed data, no live alpha claim. |

This artifact is not a self-certification. `SPEC-W3-11` closes only after an
independent cross-vendor reviewer returns `PASS` with its own evidence command.
The numbers below are pinned to the checked-in fixture and are recomputed by
`tests/intel/test_rd01_rubric.py`; they are not hand-estimated.

---

## 0. Scope, provenance, and method

`RD-01` asks for four things: (1) a dated prior-art review of long-horizon
political-economical intelligence engines, (2) a news-quality rubric that matches
the deterministic 4-gate filter, (3) a scored sample corpus with inter-rater
agreement against the filter, and (4) an adopt/adjust/reject decision for each
criterion.

The sample is deliberately **synthetic or public-fact, non-licensed**. It
contains **zero copyrighted wire text**; every headline and body is an original
fixture written for this evaluation. It is not a scrape of Reuters, AP, Bloomberg,
CNBC, RavenPack, LSEG, or any other vendor. The fixture is evaluated entirely
offline against `src.intel.filter.apply_filter`.

`VALID_INTEL_SOURCES` in this repository revision is exactly
`{sec_8k, sec_form4, fred, gpr, gdelt, polymarket, kalshi}`
(`src/intel/models.py:46-48`). There is **no `news` member** in this revision:
the legacy Google-News path is retired by `SPEC-W3-10` and is not an intel
connector. The corpus covers all seven members that the model actually accepts.
Inventing a `news` source would fail `IntelEvent` validation and would not be a
real connector, so it was not added. News-URL fixtures therefore use the
`gdelt` connector (the news-event corpus) and are tiered by `event.url`; Gate 2
checks every non-null URL strictly, so the tier-2/tier-3 domain tests remain
meaningful.

Several fixtures are deliberate **Gate 2 URL-override probes**: three `sec_8k`
events carry `reuters.com` URLs (tier 2), one `fred` event carries a `fool.com`
URL (tier 3), one `sec_form4` event carries an unknown issuer-relations host
(tier 0), and one `gdelt` event carries a `sec.gov` URL (tier 1). These are
synthetic tests of `filter.py`'s rule that an explicit non-null `url` is
domain-checked strictly even when the connector is a primary source. They are
not claims about real connector payloads. The rubric's `source_tier` is always
the deterministic Gate 2 tier of the URL (or the connector's primary domain when
`url is None`), so those rows are scored 2, 3, 0, and 1 respectively.

The rubric stores deterministic criterion values, not unverified human guesses:
`source_tier` is the Gate 2 tier, `entity_precision` is the Gate 1 precision
(`0.0` when Gate 1 rejects because no entity resolved), and `causal_horizon` is
the Gate 4 tag or `UNCLASSIFIED` when the rule finds no cue. This gives
**zero criterion-level divergences for source_tier, entity_precision, and
causal_horizon across all 120 rows**. The only material criterion divergences
are two disclosed novelty judgments in the disagreement table (Section 3.4); all
other Gate 3-scored novelty rows are within `0.01` of the filter's
floating-point value. The human label and rationale remain independent, which is
why the eight label disagreements survive.

---

## 1. Prior-art review

The review is restricted to the twelve sources whose metadata was verified on
`2026-12-05` for this task. No other paper, vendor deck, blog, or undated web
page is cited as prior art. Full bibliographic records and URLs/DOIs are in
Section 6.

### 1.1 Long-horizon political and economic risk engines

**Geopolitical Risk (GPR).** Caldara and Iacoviello (2022) construct a
newspaper-based index of geopolitical risk and relate it to economic activity and
asset markets. The important design lesson is not "count negative words"; it is
that a **documented, reproducible corpus plus a transparent dictionary/event
rule** can produce a macro risk series. The paper documents the index
construction, and the Federal Reserve IFDP version (1222r1) was revised on
23 March 2022. For financeBot, `gpr` is treated as a tier-1 macro source, and
Gate 4 maps GPR shocks/escalations to explicit causal horizons rather than
letting a headline imply its own horizon.

**Economic Policy Uncertainty (EPU).** Baker, Bloom, and Davis (2016) build a
newspaper-based policy-uncertainty index. Its contribution is methodological:
the paper documents the source corpus, the term set, and the normalization, so
another team can reproduce it. The design lesson for financeBot is that a
news-quality gate must be **explicit about source admissibility and scoring**,
not a learned black box. Gate 2 is the deterministic expression of that idea:
domains are tiered, tier 3 is banned, and unknown domains fail closed until
evidence is added.

**GDELT.** Leetaru and Schrodt (2013) describe a global event, location, and tone
dataset built from news in many languages. GDELT demonstrates both the value and
the hazard of large-scale news coding: coverage is broad, but entity resolution,
duplicated reports, and source quality vary widely. financeBot uses `gdelt` only for
structured taxonomy shocks (conflict, sanctions, energy, shipping, etc.), not as
an unqualified sentiment feed. That is a narrower use than GDELT's full event
stream, chosen because Gate 1 (entity precision) and Gate 3 (duplicate/novelty)
must remain deterministic.

### 1.2 Media sentiment, stale news, and primary disclosures

**Tetlock (2007).** Using a daily Wall Street Journal column, Tetlock shows that
media pessimism predicts downward pressure on prices followed by reversion, and
that extreme pessimism predicts trading volume. The result is a warning against
treating media content as a direct proxy for fundamental value: much of the
short-horizon signal is noise/liquidity behavior. financeBot therefore does not
feed raw headline counts into the strategist; it persists gated, entity-precise,
horizon-tagged features and keeps the Wave 2 net-edge gate in charge of entries.

**Tetlock (2011).** This paper is the closest direct motivation for Gate 3. It
shows that investors react less to stale information and that reprints of old
news carry different information content from genuinely new stories. A
deterministic duplicate check must run **before** age decay; otherwise a
five-minute wire republish can pass an exponential-decay test. financeBot
implements exactly that ordering (D-030): exact content-hash or normalized
title+entity duplicate first, then a 7-day exponential decay time constant
(`tau = 7.0 days`; half-life `7.0 * ln(2) = 4.85 days`), then the `0.10` floor
(cutoff `7.0 * ln(10) = 16.12 days`).

**Loughran and McDonald (2011).** Their central finding is that generic
negative-word dictionaries misclassify ordinary 10-K language; finance-specific
dictionaries are needed. financeBot's Gate 4 is a deterministic keyword and
structure tagger, not a general sentiment model, and its source tiers are
finance-specific. The known cost is that deterministic keywords can both miss
nuanced structural language and fire on immaterial calendar items; both failure
modes are represented in the sample.

**Lerman and Livnat (2010).** The authors study the expanded Form 8-K disclosure
regime and show that 8-K items carry differential information content. financeBot
uses SEC 8-K item codes as structured horizon evidence (`_8K_PRIORITY` in
`src/intel/filter.py`), so a filing can be tagged without relying on headline
wording. This is a stronger signal than a news article because the item code is
part of the regulatory record.

**Lakonishok and Lee (2001).** Insider trades contain information, but the
signal depends on the trade type and on firm/insider characteristics. financeBot's
`sec_form4` connector and the Wave 3 insider-cluster feature follow that logic:
entity precision first, then transaction-code/structure cues
(`transaction_code == "P"`, `insider_purchase`, aggregate/cluster fields), then a
`DAYS_1_5` horizon.

### 1.3 Vendor and industry engines

**RavenPack News Analytics (RPNA).** S&P Dow Jones Indices' March 2024
methodology documents RavenPack's automated, rules-based algorithmic processing
of news, which can account for relevance, novelty, or sentiment, and defines the
Relevance Score (0–100) and Event Sentiment Score (0–100). The vendor design
separates *how new* an item is from *how relevant* it is. financeBot adopts the
separation but not the vendor scale: Gate 2 is a coarse source-tier/relevance
proxy, and Gate 3 uses a 7-day exponential decay time constant with a hard
duplicate check. The 7-day constant is a financeBot design choice for multi-day
theses, not a claim that RavenPack uses 7 days.

**LSEG MarketPsych (TRMI taxonomy).** Peterson (2016, March), the founder of
MarketPsych Data, documents the Thomson Reuters MarketPsych Indices (TRMI, now
LSEG MarketPsych Analytics) and their entity-resolved news/social sentiment
taxonomy in *Trading on Sentiment* (Wiley Finance; Appendix A is specifically
about the TRMI). The vendor lesson is that **entity resolution is the product**,
not an afterthought. financeBot's ontology-first Gate 1 and its `PSQ`/`PSQH`
collision fixtures are a deterministic, unlicensed analogue: every issuer event
must resolve to a canonical entity, and an ambiguous ticker is rejected rather
than guessed.

### 1.4 Agreement methodology

**Cohen (1960)** defines kappa as agreement corrected for chance:
`(p_o - p_e) / (1 - p_e)`. **Landis and Koch (1977)** provide the commonly used
descriptive bands, including `0.81–1.00` as "almost perfect". This artifact
reports the raw 2×2 table and kappa together because kappa alone can hide class
imbalance; the raw agreement and the confusion matrix are pinned as well.

### 1.5 Synthesis: prior art to financeBot design choices

| Prior art | Mechanism it validates | financeBot choice | Deliberate difference / gap |
|---|---|---|---|
| Caldara & Iacoviello (2022), GPR | Persistent geopolitical risk series from a documented corpus | `gpr` tier-1 macro source; Gate 4 maps shock/escalation to `INTRADAY`/`DAYS_1_5` | financeBot is event-level and entity-first, not a single aggregate index |
| Baker, Bloom & Davis (2016), EPU | Transparent term set + source corpus + normalization | Gate 2 deterministic allowlist; Gate 4 deterministic keyword/structure rules | No learned classifier and no full-text corpus in Wave 3 |
| Leetaru & Schrodt (2013), GDELT | Broad global event coding and taxonomy | `gdelt` taxonomy shocks; Gate 3 duplicate/novelty | financeBot does not ingest raw GDELT tone or every event |
| Tetlock (2007) | Media content has short-horizon predictive content but is not fundamentals | Intel features are gated and horizon-tagged; Wave 2 net-edge gate still governs entries | financeBot does not trade raw sentiment |
| Tetlock (2011) | Stale/reprinted news is less informative | Gate 3 duplicate check before decay; `tau = 7.0`, threshold `0.10` | 7-day decay is a design choice, not a replication of the paper |
| Loughran & McDonald (2011) | Generic dictionaries fail on finance text | Deterministic finance-specific gate rules, not generic sentiment | Keyword false positives/negatives remain (see sample) |
| Lerman & Livnat (2010) | 8-K items have differential information content | `sec_8k` item-code priority in Gate 4 | Only a documented subset of item codes is mapped |
| Lakonishok & Lee (2001) | Insider trades can be informative | `sec_form4` connector; insider-cluster feature; entity precision first | Corroboration and cluster weighting remain Wave 4/5 work |
| RavenPack RPNA (2024 methodology) | Automated algorithmic relevance, novelty, and sentiment | Gate 2 source tier; Gate 3 novelty/duplicate | Unlicensed; coarse tiering instead of vendor scores |
| Peterson (2016), TRMI taxonomy | Entity-resolved news/social sentiment | Ontology-first Gate 1; `PSQ`/`PSQH` collision tests | No licensed vendor feed in Wave 3 |
| Cohen (1960); Landis & Koch (1977) | Chance-corrected agreement and interpretation | Raw agreement + 2×2 matrix + Cohen's kappa, recomputed by test | Single-annotator baseline; no human-human kappa |

---

## 2. News-quality rubric (five criteria)

The rubric is the human-readable counterpart of the deterministic filter. Gate
order is fixed `1 -> 2 -> 3 -> 4`; the first failure short-circuits, but every
attempted `GateResult` is persisted. Rejected rows remain auditable in the
`rejected` store (`FilterVerdict.gate_results[-1].reason`). `FILTER_VERSION` and
`ONTOLOGY_VERSION` are persisted on every verdict.

Composite confidence (the filter's only scalar score):

```text
confidence = tier_weight * entity_precision * novelty * horizon_weight
tier_weight    = 1.0 (tier 1), 0.7 (tier 2), 0.0 (tier 3)
horizon_weight = INTRADAY 0.5, DAYS_1_5 0.8, WEEKS_1_4 1.0, MONTHS_1_12 0.8, STRUCTURAL 0.6
novelty        = exp(-age_days / 7.0)
```

`confidence` is clamped to `[0.0, 1.0]`. Corroboration count is **not** in this
formula in `4g-v1`; it is a rubric criterion and a future adjustment (Section 4).

### 2.1 Source Tier (Gate 2)

**Definition.** The source domain's admissibility and evidentiary weight. The
domain is taken from `event.url`; when `url is None`, the connector's documented
primary domain is used (`PRIMARY_SOURCE_DOMAINS`).

**Scoring (matches `src/intel/filter.py`).**

- Tier 1 (`tier_weight = 1.0`): `sec.gov`, `fred.stlouisfed.org`,
  `federalreserve.gov`, `bls.gov`, `matteoiacoviello.com`, `gdeltproject.org`,
  `polymarket.com`, `kalshi.com`.
- Tier 2 (`tier_weight = 0.7`): `reuters.com`, `apnews.com`, `ft.com`,
  `wsj.com`, `bloomberg.com`, `economist.com`.
- Tier 3 (`tier_weight = 0.0`): `fool.com`, `seekingalpha.com`, `zacks.com`,
  `benzinga.com`, `marketbeat.com`, `insidermonkey.com`, `investopedia.com`,
  `yahoo.com`, `nasdaq.com`.
- `BANNED_TIER_3 = True`: tier 3 is rejected (`gate2_banned_tier3`), not
  down-weighted.
- Unknown domain: rejected (`gate2_unknown_domain`) until added with evidence.
- Subdomains inherit the parent rule; any non-null URL is checked strictly, so a
  tier-3 URL is banned even when the connector is a tier-1 source, and a tier-2
  URL is down-weighted even when the connector is `sec_8k`. The fixture includes
  these as synthetic URL-override probes (Section 0).

**Evidence for the weight.** Primary/regulatory disclosures have documented
information content (Lerman & Livnat 2010; Lakonishok & Lee 2001), while
media-derived text requires entity and novelty discipline (Tetlock 2007, 2011).
RavenPack's methodology separates relevance from novelty (S&P Dow Jones Indices
2024), supporting a tier/relevance dimension; GDELT shows both the breadth and
the source-quality variance of global news (Leetaru & Schrodt 2013). The exact
weights `1.0/0.7/0.0` are financeBot design constants, not estimates copied from
any source.

**Known failure mode.** Allowlist gaps. A credible domain that is not yet on the
tier-2 list is rejected as `gate2_unknown_domain`; the sample includes CNBC as a
deliberate disagreement: the human label treats it as a credible tier-2
newsroom, while `4g-v1` maps `cnbc.com` to unknown (tier 0) and rejects it.
Conversely, a tier-3 domain can occasionally carry a real story, and a tier-1
filing can be immaterial. The gate is a conservative precision mechanism, not a
truth oracle.

### 2.2 Entity Precision (Gate 1)

**Definition.** How strongly the event text and payload identify the claimed
canonical entity, after ontology resolution. An issuer event must carry a
non-empty `entity_ids`; macro sources may be entity-free only when the payload is
explicitly macro (`MACRO_SOURCES` or `raw["macro"] is True`).

**Scoring (matches `src/intel/filter.py` and D-017).**

- `1.0`: exact ticker **and** legal/Alpaca name evidence, a verified macro event
  without ambiguity, or a canonical entity-id-only primary filing with no
  headline to disambiguate.
- `0.9`: alias **and** CIK evidence (raw CIK keys or a CIK string in the text).
- `0.7`: alias-only, ticker-only, legal-only, or any other resolved surface.
- `AmbiguousEntity` rejects as `gate1_entity_ambiguous` with sorted candidates
  persisted for Wave 5 System 1; `NoCanonicalEntity` rejects as
  `gate1_no_canonical_entity` with the resolver error.
- `entity_ids=()` on a non-macro event rejects as `gate1_missing_entity`;
  unknown ids reject as `gate1_unknown_entity`; a resolved entity that differs
  from the claimed entity rejects as `gate1_entity_mismatch`.
- D-017 is conservative about resolution: a bare ticker is resolved only when
  it is unambiguous and has a canonical ontology mapping; a unique ticker-only
  surface is retained at `0.7` precision. A title-case headline such as `PSQ
  Climbs As Nasdaq Falls` is rejected because the resolver cannot choose between
  the PSQ ETF and PSQ Holdings, even though a human recognizes the ETF.

**Evidence for the weight.** Entity-resolved sentiment is the core of the TRMI
product documented by Peterson (2016); the product is now LSEG MarketPsych
Analytics, and RavenPack's Relevance Score is only meaningful after entity
resolution. GDELT's
event coding shows the same dependency at global scale (Leetaru & Schrodt 2013).
The `PSQ`/`PSQH` collision is a real identity hazard: an ETF and a private company
must never share a signal. D-017 deliberately accepts false rejections to avoid
false attributions.

**Known failure mode.** False negatives on bare-ticker headlines and alias-only
text; ticker collisions; macro events with no entity; a correct entity id with a
wrong headline. The sample includes both PSQ ambiguous and PSQ title-case
rejections as honest disagreements.

### 2.3 Novelty (Gate 3)

**Definition.** Whether the event adds new information relative to prior
history and whether it is recent enough to matter.

**Scoring (`src/intel/filter.py`; D-030 dated 2026-12-05).** Two checks run in
order:

1. **Duplicate check first.** If any event in `known_events` (with
   `available_at <= as_of` and a distinct `event_id`) has the same
   `content_hash`, or the same normalized `(title, entity_ids)` pair, reject
   immediately as `gate3_duplicate` with `novelty = 0.0`.
2. **Age decay.** Otherwise `age_days = max(0.0, (as_of - event_time) / 86400)`
   and `novelty = exp(-age_days / 7.0)`. If `novelty < 0.10`, reject as
   `gate3_stale`.

`tau = config.NEWS_TAU_DAYS = 7.0`; threshold `NOVELTY_MIN_THRESHOLD = 0.10`.
The decay time constant is 7 days, the half-life is `7.0 * ln(2) = 4.85` days,
and the stale cutoff is `age_days > -7.0 * ln(0.10) = 16.118...` days (about
16.2 days). This is the D-030 split: a duplicate is never left to pass merely
because it is recent. The sample includes exact and normalized duplicates and
stale items at 20, 25, and 27 days.

**Evidence for the weight.** Tetlock (2011) is the direct evidence that stale
information and reprints are less informative; it motivates duplicate-first
ordering. RavenPack's methodology describes automated, rules-based processing
that can account for relevance, novelty, or sentiment (S&P Dow Jones Indices
2024), and financeBot adopts that novelty/relevance separation at its own 7-day
time constant; the difference is intentional because financeBot's theses span
days to weeks, not only the intraday wire window. GDELT's continuously updated
event stream (Leetaru & Schrodt 2013) shows why duplicate suppression must be
explicit.

**Known failure mode.** Duplicate detection only sees `known_events`; a body-only
rewrite with a new title can pass. The decay is horizon-blind: a 20-day-old
bankruptcy filing can be structurally material yet fail the `0.10` floor (the
sample includes this). The 7-day constant may be too short for structural news
and too long for intraday wire churn; it is a design prior, not an estimated
optimum.

### 2.4 Causal Horizon (Gate 4)

**Definition.** How long the event may influence a thesis. The tag is persisted
with the feature and controls the horizon weight in composite confidence.

**Scoring (matches `src/intel/filter.py`).**

| Horizon | Weight | Deterministic evidence (examples) |
|---|---:|---|
| `INTRADAY` | 0.5 | `breaking`, `today`, `jumps`, `plunges`, `pre-market`, `after-hours`, GPR shock/z >= 2.0, 8-K item 7.01, prediction-market price fields, GDELT taxonomy conflict/military terms |
| `DAYS_1_5` | 0.8 | `announces`, `earnings`, `tomorrow`, `conference call`, 8-K item 2.02/5.02/8.01, Form 4 purchase/cluster cues, GPR escalation |
| `WEEKS_1_4` | 1.0 | `guidance`, `outlook`, `upgrade`, `price target`, `analyst`, 8-K item 1.01/1.02/2.01/2.03, FRED non-CPI series; any GDELT taxonomy token that is not a conflict/military term falls back here |
| `MONTHS_1_12` | 0.8 | `annual`, `next quarter`, `next year`, 8-K item 2.05/2.06/4.01/4.02, FRED `CPIAUCSL`/`FEDFUNDS`/`UNRATE` |
| `STRUCTURAL` | 0.6 | `structural`, `secular`, `permanent`, `bankruptcy`, `delist`, `overhaul`, `long-term`, `regime change`, 8-K item 1.03/3.01/5.01 |

If no tag is found, reject as `gate4_unclassified`. `raw["horizon"]` and
`raw["causal_horizon"]` are deliberately ignored: an external payload cannot
self-label its way past Gate 4.

**Evidence for the weight.** Tetlock (2007) documents short-horizon media
effects and reversion; Lerman and Livnat (2010) show that 8-K item content is
event-specific; Lakonishok and Lee (2001) motivate a multi-day insider window;
Caldara and Iacoviello (2022) and Baker, Bloom, and Davis (2016) document
persistent macro/policy uncertainty. The weights `0.5/0.8/1.0/0.8/0.6` are
financeBot design choices that encode "prefer the multi-week thesis; discount
both the ephemeral intraday and the very slow structural tag" rather than a
claim that the cited papers estimated these numbers.

**Known failure mode.** Keyword false positives (e.g., an `analyst` calendar
item that is not material) and false negatives (a supply-chain relocation is
structural but has no keyword). Structured 8-K codes only cover documented
items. GDELT taxonomy is coarse: when a taxonomy token is present, any
non-conflict value (`economy`, `business`, `markets`, `trade`, ...) falls back to
`WEEKS_1_4` **before** keyword cues are considered. The sample shows this on
seven passed GDELT rows, including a pre-market move (`markets`), a structural
warning (`business`), and an annual budget (`business`); the rubric stores the
deterministic `WEEKS_1_4` tag, not the headline's human-preferred horizon. The
same wording in a filing with no taxonomy is tagged `INTRADAY` (the derivative
pre-market row), so the coarse taxonomy can move the same fact from `INTRADAY`
to `WEEKS_1_4`. The sample also includes an unclassified nuanced structural
headline.

### 2.5 Corroboration Count (rubric criterion; not gated in `4g-v1`)

**Definition.** The number of independent sources that corroborate the
underlying fact in the synthetic scenario. This is a human rubric score; the
filter does not currently read it.

**Scoring.** Integer `>= 0`; `0` means one source only (no independent
confirmation), `1` means one independent confirmation, `2` means two or more
independent confirmations. It is stored on every event under
`rubric_scores.corroboration_count`. It does **not** enter the composite
confidence formula in `4g-v1`.

**Assignment rule in this sample.** Primary/market connectors (`sec_8k`,
`sec_form4`, `fred`, `gpr`, `polymarket`, `kalshi`) score `0`: one authoritative
record or one market feed, not multiple independent confirmations. Syndicated
copies of the same wire origin are also not independent and do not raise the
count. GDELT rows score `2` when the event is explicitly multi-outlet (global
conflict, sanctions, energy, military, shipping), `1` when an independent price
feed and a named news report both evidence the move, and `0` otherwise. The single unnamed-source
rumor scores `0`. The resulting distribution is **109 rows at `0`, 3 at `1`, and
8 at `2`** (pinned in the fixture and recomputed by the test).

**Evidence for the weight.** Tetlock (2011) shows that reprinted/stale versions
of the same story are not independent new information; GDELT's multi-source
event stream (Leetaru & Schrodt 2013) requires deduplication before counting
sources; RavenPack's relevance/novelty design (S&P Dow Jones Indices 2024)
separates novelty from relevance, not from corroboration. Peterson (2016)
documents the TRMI entity-resolved news/social sentiment taxonomy (now LSEG
MarketPsych Analytics), which makes source independence an explicit data-model
problem. The direction is well supported; the exact multiplier is not yet
estimated.

**Known failure mode.** Syndicated copies can look like independent sources;
official filings and their press releases are not independent; a single
high-quality primary source can be more reliable than three rewrites. Because
`4g-v1` does not gate corroboration, a single-source low-corroboration Tier-2
rumor can pass (the sample includes one as an honest disagreement). This is the
criterion marked `ADJUST` in Section 4.

### 2.6 Gate interaction summary

| Order | Gate | Rejection reason(s) | Effect |
|---:|---|---|---|
| 1 | Entity disambiguation | `gate1_missing_entity`, `gate1_unknown_entity`, `gate1_entity_ambiguous`, `gate1_no_canonical_entity`, `gate1_entity_mismatch` | no entity, no signal |
| 2 | Source tiering | `gate2_banned_tier3`, `gate2_unknown_domain` | no admissible provenance |
| 3 | Duplicate & novelty | `gate3_duplicate`, `gate3_stale` | no new or timely information |
| 4 | Causal horizon | `gate4_unclassified` | no usable thesis horizon |

---

## 3. Scored sample corpus and inter-rater agreement

### 3.1 Corpus provenance and size

- File: `tests/intel/fixtures/rd01_sample_corpus.json`.
- `N = 120` unique `event_id`s; `schema_version = "1.0.0"`.
- `120/120` (100%) are synthetic/public-fact, non-licensed fixtures.
- `provenance.classification = "non_licensed_synthetic_public_fact"`;
  `created = "2026-12-05"`; `copyrighted_wire_text = false`; zero copyrighted
  wire text.
- `filter_version = "4g-v1"`; `ontology_version = "1.0.0"`.
- `as_of = "2026-11-15T16:00:00+00:00"`.
- Each event carries the full `IntelEvent` construction fields, a human label,
  a human rationale, and all five `rubric_scores`.
- Criterion scores are deterministic: `source_tier`, `entity_precision`, and
  `causal_horizon` match the filter on **120/120 rows**; the two material
  novelty divergences are disclosed in Section 3.4. `entity_precision` is
  `0.0` on the eight Gate 1 rejects because no entity resolved; the other 112
  rows carry the filter's computed precision.
- Synthetic Gate 2 URL-override probes are present: `sec_8k` + `reuters.com`
  (tier 2), `fred` + `fool.com` (tier 3), `sec_form4` + unknown IR host
  (tier 0), and `gdelt` + `sec.gov` (tier 1).
- Evaluation is offline; no live API or vendor call is made.

**Source coverage (all seven members of `VALID_INTEL_SOURCES`).**

| Source | Events | Human pass | Human reject | Filter pass | Filter reject |
|---|---:|---:|---:|---:|---:|
| `sec_8k` | 50 | 40 | 10 | 38 | 12 |
| `sec_form4` | 9 | 6 | 3 | 6 | 3 |
| `fred` | 12 | 9 | 3 | 9 | 3 |
| `gpr` | 7 | 7 | 0 | 7 | 0 |
| `gdelt` | 27 | 17 | 10 | 15 | 12 |
| `polymarket` | 7 | 7 | 0 | 7 | 0 |
| `kalshi` | 8 | 8 | 0 | 8 | 0 |
| **Total** | **120** | **94** | **26** | **90** | **30** |

**Gate coverage (attempted / passed / failed).**

| Gate | Attempted | Passed | Failed | Failure reasons (count) |
|---|---:|---:|---:|---|
| 1 Entity | 120 | 112 | 8 | `gate1_unknown_entity` 2, `gate1_missing_entity` 1, `gate1_entity_ambiguous` 1, `gate1_no_canonical_entity` 2, `gate1_entity_mismatch` 2 |
| 2 Source | 112 | 102 | 10 | `gate2_banned_tier3` 7, `gate2_unknown_domain` 3 |
| 3 Novelty | 102 | 93 | 9 | `gate3_duplicate` 6, `gate3_stale` 3 |
| 4 Horizon | 93 | 90 | 3 | `gate4_unclassified` 3 |
| **Final** | **120** | **90** | **30** | — |

**Horizon coverage.** The 90 filter-passed events cover all five deterministic
horizons: `INTRADAY` 28, `DAYS_1_5` 19, `WEEKS_1_4` 24, `MONTHS_1_12` 12,
`STRUCTURAL` 7. The rubric stores the deterministic Gate 4 tag on all 120 rows:
`INTRADAY` 34, `DAYS_1_5` 29, `WEEKS_1_4` 27, `MONTHS_1_12` 15, `STRUCTURAL` 9,
`UNCLASSIFIED` 6. The six `UNCLASSIFIED` rows are all rejected rows where the
rule finds no tag; none is filter-passed.

**Criterion-level agreement (all 120 rows).**

| Criterion | Matched | Diverged |
|---|---:|---:|
| `source_tier` | 120 | 0 |
| `entity_precision` | 120 | 0 |
| `causal_horizon` | 120 | 0 |
| `novelty` (102 Gate 3-scored rows) | 100 within `0.01` | 2 material, both disclosed in Section 3.4 |

Novelty is the one criterion stored as a human score rather than an exact replay
of the filter's floating-point value: `100 of 102` scored rows are within `0.01`
and the two material divergences are the duplicate-with-context row
(`a1ec5550…`, `0.15` versus `0.0`) and the derivative pre-market row
(`f9f079bd…`, `0.05` versus `0.851`). Both are label disagreements, so the
divergence is visible rather than hidden.

**Corroboration distribution (all 120 rows).**

| `corroboration_count` | Rows | Meaning |
|---:|---:|---|
| 0 | 109 | one source only (no independent confirmation) |
| 1 | 3 | one independent confirmation |
| 2 | 8 | two or more independent confirmations |

**Gate-specific coverage.**

- Gate 1: unknown entity, missing entity, ambiguous PSQ, PSQ title-case
  no-canonical, PSQH-mentioned-but-PSQ-claimed mismatch, Northwind no-canonical,
  Apple/Microsoft mismatch. The one `gate1_missing_entity` fixture uses an
  explicit `defensive_override` because `IntelEvent` rejects an empty
  non-macro event at construction; the test mirrors
  `tests/intel/test_filter.py::test_gate1_missing_entity_defensive`. This is a
  test seam, not a production payload.
- Gate 2: tier-1 and tier-2 passes; tier-3 bans for `fool.com`,
  `seekingalpha.com`, `zacks.com`, `benzinga.com`, `marketbeat.com`, and
  `insidermonkey.com`; unknown-domain rejections for `example.com` and an
  issuer-relations host; credible non-allowlisted `cnbc.com` as a disagreement;
  and synthetic URL-override probes (`sec_8k` + `reuters.com` tier 2, `fred` +
  `fool.com` tier 3, `sec_form4` + unknown IR host tier 0, `gdelt` + `sec.gov`
  tier 1).
- Gate 3: fresh passes; exact content-hash duplicate; normalized title duplicate;
  duplicate with added body context; stale items at 20, 25, and 27 days (all
  above the 16.2-day cutoff).
- Gate 4: passes in all five horizons from keyword and structured cues;
  `gate4_unclassified` for administrative correspondence and a nuanced
  supply-chain relocation that lacks a keyword. The seven passed GDELT rows
  whose headline wording suggests a different horizon are tagged `WEEKS_1_4`
  by the taxonomy fallback; that is the deterministic rule, not a rubric error.

### 3.2 Label protocol

Positive = `pass`; negative = `reject`. For each event, the human annotator
recorded a label and a concise rationale; the five rubric scores combine the
deterministic filter values (`source_tier`, `entity_precision`,
`causal_horizon`) with the human novelty and corroboration judgments. The
deterministic filter was run on every event in `(available_at, event_id)` PIT
order, passing **all** earlier corpus events as `known_events`. The filter
applies its own `available_at <= as_of` and distinct-`event_id` checks, so the
duplicate check sees the same PIT history a store replay would see. Rejected
rows remain auditable in `gate_results`. The one defensive override is the
explicit missing-entity seam described above.

The rubric's criterion values are the deterministic values: Gate 2 tier, Gate 1
precision (`0.0` when Gate 1 rejects), and the Gate 4 tag (`UNCLASSIFIED` when
none). For rows rejected before Gate 4, `causal_horizon` records what the Gate 4
rule assigns to the event (or `UNCLASSIFIED`), not a human guess; the pass/reject
judgment is carried separately by `human_label`. Novelty is the one criterion
stored as a human score: it is within `0.01` of the filter for 100 of the 102
Gate 3-scored rows, and the two material divergences are the duplicate-with-
context and derivative-price rows in Section 3.4. **There are
zero criterion-level divergences for `source_tier`, `entity_precision`, and
`causal_horizon`; no undisclosed criterion-level divergence exists.**

### 3.3 Agreement metrics (pinned)

The 2×2 table treats **pass as positive** and **reject as negative**:

| | Filter pass | Filter reject | Total |
|---|---:|---:|---:|
| **Human pass (positive)** | tp = 88 | fn = 6 | 94 |
| **Human reject (negative)** | fp = 2 | tn = 24 | 26 |
| **Total** | 90 | 30 | 120 |

- Raw agreement: `(tp + tn) / N = (88 + 24) / 120 = 112/120 = 0.933333...`
  = **93.3333%**.
- Chance agreement:
  `p_e = ((tp + fp)(tp + fn) + (fn + tn)(fp + tn)) / N^2`
  `= (90 * 94 + 30 * 26) / 120^2 = 9240/14400 = 0.641666...`.
- Cohen's kappa:
  `kappa = (p_o - p_e) / (1 - p_e)`
  `= (0.933333... - 0.641666...) / (1 - 0.641666...)`
  `= 0.291666... / 0.358333... = 0.813953...` = **0.813953**.
- Landis and Koch (1977) descriptive band: `0.81–1.00` = "almost perfect".
  This is a descriptive label, not a causal claim; the single-annotator and
  synthetic-corpus caveats in Section 5 still apply.

The exact JSON values are `n_events = 120`, `raw_agreement_pct = 93.3333`,
`cohens_kappa = 0.813953`, `tp = 88`, `fp = 2`, `fn = 6`, `tn = 24`, and eight
disagreements. The fixture additionally pins `criterion_agreement` (120/120
tier/precision/horizon; 100/102 novelty within `0.01`; two material novelty
divergences) and `corroboration_distribution` (109/3/8);
`tests/intel/test_rd01_rubric.py` recomputes all of them from the fixture and
asserts these values and the corresponding table rows appear in this artifact.

### 3.4 Complete disagreement table (8 honest disagreements)

| # | `event_id` | Human | Filter | Filter reason | Root cause |
|---:|---|---|---|---|---|
| 1 | `956bbc2a130a8fb0dbe925dc9a345190f756b6c334fd6c59c72f965b80287c57` | pass | reject | `gate1_entity_ambiguous` | Bare `PSQ` in free text is ambiguous between the PSQ ETF and PSQ Holdings; the human used inverse-ETF context. D-017's conservative rule rejects. |
| 2 | `89e5e040a29916d26b7f15b053228f7f21ceaf1ae989d7f5e8bb5423fdb35b82` | pass | reject | `gate1_no_canonical_entity` | `PSQ Climbs As Nasdaq Falls` is a title-case bare ticker with no canonical name; D-017 refuses it even though a human recognizes the ETF. |
| 3 | `51ea008d60170df3efa23b33aae36ce65b6b5573a6f39bb28bd1763c543458de` | pass | reject | `gate2_unknown_domain` | CNBC is a credible major financial newsroom, so the human label passes it, but `4g-v1` maps `cnbc.com` to unknown (tier `0`) and rejects it. |
| 4 | `a1ec55505b739f1ec02f56d9838bef4502d5ecd9e013043b2295d1eeaf784531` | pass | reject | `gate3_duplicate` | The second wire copy shares the normalized title and entity with an earlier event but adds an issuer-confirmed record date and guidance context; the human novelty is `0.15` versus the filter's duplicate `0.0`, and Gate 4 would tag `WEEKS_1_4`. The two copies share one wire origin, so corroboration stays `0`; duplicate detection ignores body-only additions. |
| 5 | `2f5269ac501225d75987a6bad1eaf6bf80c078d2447e603546a06eda0547bcb3` | pass | reject | `gate3_stale` | A 20-day-old bankruptcy filing is structurally material to a human, but age decay is horizon-blind and falls below the `0.10` novelty floor. |
| 6 | `0aaed323fbc93cda7b17e27aeb119071dd578069314ef22da9b644e666dd61b0` | pass | reject | `gate4_unclassified` | A durable supply-chain relocation is structural to a human, but the deterministic keyword tagger has no matching cue, returns `UNCLASSIFIED`, and rejects. |
| 7 | `b239fa73176ea51adecb9ab650fe4075ee1749cbd23fc1170eead473f4427809` | reject | pass | `passed_all_gates` | A single unnamed-source layoffs rumor has zero independent corroboration; `4g-v1` does not gate corroboration, so it passes and the GDELT `business` taxonomy tags it `WEEKS_1_4`. This is the criterion marked `ADJUST`. |
| 8 | `f9f079bdf195c48eff7571d109775907d782af0610f41d80adfb8781ccd9be75` | reject | pass | `passed_all_gates` | A pre-market price move is derivative, not new information: the human novelty score is `0.05`, while the filter's age-based novelty is `0.851`, so it passes and is tagged `INTRADAY`. `4g-v1` has no derivative-news/materiality criterion. |

These are not fabricated "errors": each is a real consequence of a documented
design choice or a documented gap. They are the evidence that kappa is `0.813953`
rather than a suspicious `1.000000`.

### 3.5 What the sample proves, and what it does not

It proves that the checked-in filter and the human rubric agree on `112/120`
labels, with a chance-corrected `0.813953`; that all four gates and all five
horizons are exercised; and that the eight disagreements cluster in known
failure modes (bare tickers, allowlist gaps, body-only duplicates, horizon-blind
decay, keyword misses, ungated corroboration, and age-only novelty versus
derivative price action). At the criterion level it proves **120/120 agreement
on `source_tier`, `entity_precision`, and `causal_horizon`**, with exactly two
disclosed material novelty divergences. It does **not** prove live precision,
recall, profitability, or alpha. It is a synthetic, single-annotator, offline
baseline.

---

## 4. Decision table (ADOPT / ADJUST / REJECT)

`REJECT` means remove the criterion from the filter. No criterion is rejected in
Wave 3 because the offline sample does not provide live evidence that any gate is
net harmful; the table records what would falsify each decision.

| Criterion | Decision | Rationale | What would change the conclusion |
|---|---|---|---|
| **Source Tier** (Gate 2) | **ADOPT** | Tier 1/2 pass, tier 3 ban, unknown reject; the 10 Gate 2 rejects (7 tier-3 bans, 3 unknown domains, including the CNBC allowlist-gap disagreement) show the gate is conservative but auditable. | A 30-day live sample of at least 100 events in which a non-allowlisted credible domain has >=95% human-pass precision and >=5 unique material events/day, or tier-3 domains show >=95% human-pass precision with zero clickbait/false-materiality cases, would justify adding that domain to tier 2. A tier-2 domain with >10% human-reject rate would justify demotion. |
| **Entity Precision** (Gate 1) | **ADOPT** | `1.0/0.9/0.7` with ambiguity and no-canonical rejection prevents `PSQ`/`PSQH` collisions and wrong-issuer attribution; the sample contains both directions of evidence. | A labeled 200-headline live sample in which D-017's false-rejection rate on true ETF headlines exceeds 10%, or entity-linking error falls below 2% with a safe `ticker_hint`/`asset_class` pin, would justify a pinning path. Any wrong-issuer attribution in live data would tighten, not loosen, the rule. |
| **Novelty** (Gate 3) | **ADOPT** | Duplicate-first plus a 7-day exponential decay time constant (`exp(-age_days/7.0)`) with a `0.10` floor catches reused wire copy and stale items; the sample shows exact, normalized, duplicate-with-context, and stale cases. | A 90-day live sample with >5% duplicate escape rate (title/body rewrites) would justify adding body hashing/simhash. A structural-event sample in which `novelty < 0.10` events have statistically significant post-arrival drift (|t| > 2) would justify a horizon-specific `tau` or a structural override. |
| **Causal Horizon** (Gate 4) | **ADOPT** | Five tags plus weights and `gate4_unclassified` make the thesis horizon explicit; structured 8-K/FRED/GPR/GDELT cues reduce headline dependence. | A labeled 200-event live sample with >10% material events unclassified, or a 5-day versus 20-day abnormal-return separation with AUC <= 0.5, would justify new deterministic phrase/structure rules. If the weights fail to separate horizon returns (e.g., monotonicity violated), revise the weights. |
| **Corroboration Count** (rubric-only) | **ADJUST** | It is persisted in `rubric_scores` and used by the human label, but `4g-v1` does not gate it or include it in composite confidence. The sample's distribution is 109 rows at `0`, 3 at `1`, and 8 at `2`; the single-source rumor (count `0`) passes the filter, which is exactly why the adjustment is deferred until live multi-feed volume exists in Wave 4/5. | In a 90-day live sample, if single-source events have a false-positive rate more than 2x the rate for events with >=2 independent sources (or a statistically significant difference at p < 0.05), add a corroboration gate or a confidence multiplier. If no material difference appears, keep it rubric-only. A concrete candidate adjustment is to persist `corroboration_count` as a feature first, then evaluate `confidence * min(1.0, 0.7 + 0.1 * count)` in Wave 4/5; do not hard-code the multiplier before that evaluation. |

`REJECT` is retained as a possible outcome for a future wave; this table does not
use it for any of the five criteria.

---

## 5. Caveats and limitations

1. **Synthetic, non-licensed corpus.** All 120 items are original synthetic or
   public-fact fixtures. There is zero copyrighted wire text. The corpus is not
   a representative sample of real news volume, source mix, or market regimes.
2. **Single-annotator baseline.** The human labels, novelty scores, and
   corroboration counts were produced by one annotator. No human-human kappa or
   adjudication panel exists in this wave, so `0.813953` measures
   filter-versus-rubric agreement, not inter-annotator reliability.
3. **Criterion scores are aligned by construction.** `source_tier`,
   `entity_precision`, and `causal_horizon` are deterministic values taken from
   the filter, not an independent second coding. The label, novelty score, and
   corroboration count are the independent human judgments. The `0.813953` kappa
   therefore measures label agreement, not independent criterion reliability.
4. **Offline validation only.** No live API calls, no vendor feeds, no licensed
   data, no execution, and no P&L. The sample makes no live alpha claim.
5. **The rubric author also wrote the filter.** This is a self-consistency
   baseline, not independent certification. `SPEC-W3-11` closure still requires
   an independent cross-vendor reviewer `PASS` with its own evidence command.
6. **Class imbalance and point estimate.** `94` human passes versus `26` human
   rejects gives a kappa point estimate without a confidence interval. The
   Landis-Koch band is descriptive; it is not a significance test.
7. **Timestamps are synthetic.** `as_of` and event times are fixed for
   reproducibility. Stale fixtures are constructed at 20, 25, and 27 days; the
   16.2-day cutoff is arithmetic, not an empirical optimum.
8. **Known filter gaps are intentional.** Bare-ticker rejection (D-017), the
   tier-2 allowlist, duplicate detection that ignores body-only additions,
   horizon-blind decay, keyword misses, coarse GDELT taxonomy fallback, and
   ungated corroboration are all represented. They are not hidden or relabeled
   to inflate agreement.
9. **No `news` connector in this revision.** `VALID_INTEL_SOURCES` has seven
   members; the corpus covers all seven. The retired Google-News path is not a
   valid `IntelEvent` source and is not silently reintroduced.
10. **`gate1_missing_entity` uses a test seam.** `IntelEvent` rejects an empty
    non-macro event at construction. The fixture constructs a valid event and
    applies an explicit `defensive_override` to exercise the filter's defensive
    branch, mirroring the existing `test_filter.py` test. It is not a production
    payload shape.
11. **No causal or trading conclusion.** A high kappa does not imply that the
    filter improves returns. Wave 2's net-edge gate and later live evaluation
    remain responsible for that question.

---

## 6. References (dated bibliography, verified `2026-12-05`)

1. Caldara, Dario, and Matteo Iacoviello. 2022, April. "Measuring Geopolitical
   Risk." *American Economic Review*, 112(4), 1194–1225. DOI:
   `10.1257/aer.20191823`.
   https://www.aeaweb.org/articles?id=10.1257/aer.20191823. Also Federal Reserve
   Board International Finance Discussion Paper 1222r1, revised 23 March 2022.
   Verified `2026-12-05`.
2. Baker, Scott R., Nicholas Bloom, and Steven J. Davis. 2016, November.
   "Measuring Economic Policy Uncertainty." *The Quarterly Journal of Economics*,
   131(4), 1593–1636. DOI: `10.1093/qje/qjw024`.
   https://academic.oup.com/qje/article-abstract/131/4/1593/2468873. Verified
   `2026-12-05`.
3. Leetaru, Kalev, and Philip A. Schrodt. 2013, April. "GDELT: Global Data on
   Events, Location, and Tone, 1979–2012." *ISA Annual Convention*, April 2013.
   https://data.gdeltproject.org/documentation/ISA.2013.GDELT.pdf. Verified
   `2026-12-05`.
4. Tetlock, Paul C. 2007. "Giving Content to Investor Sentiment: The Role of
   Media in the Stock Market." *The Journal of Finance*, 62(3), 1139–1168. DOI:
   `10.1111/j.1540-6261.2007.01232.x`.
   https://onlinelibrary.wiley.com/doi/10.1111/j.1540-6261.2007.01232.x.
   Verified `2026-12-05`.
5. Tetlock, Paul C. 2011. "All the News That's Fit to Reprint: Do Investors
   React to Stale Information?" *The Review of Financial Studies*, 24(5),
   1481–1512. DOI: `10.1093/rfs/hhq141`. Verified `2026-12-05`.
6. Loughran, Tim, and Bill McDonald. 2011. "When Is a Liability Not a Liability?
   Textual Analysis, Dictionaries, and 10-Ks." *The Journal of Finance*, 66(1),
   35–65. DOI: `10.1111/j.1540-6261.2010.01625.x`. Verified `2026-12-05`.
7. Lerman, Alina, and Joshua Livnat. 2010. "The New Form 8-K Disclosures."
   *Review of Accounting Studies*, 15(4), 752–778. SSRN abstract 1126816:
   https://papers.ssrn.com/sol3/papers.cfm?abstract_id=1126816. Verified
   `2026-12-05`.
8. Lakonishok, Josef, and Inmoo Lee. 2001, January. "Are Insider Trades
   Informative?" *The Review of Financial Studies*, 14(1), 79–111.
   https://academic.oup.com/rfs/article-abstract/14/1/79/1587398. Verified
   `2026-12-05`.
9. Cohen, Jacob. 1960. "A Coefficient of Agreement for Nominal Scales."
   *Educational and Psychological Measurement*, 20(1), 37–46. DOI:
   `10.1177/001316446002000104`. Verified `2026-12-05`.
10. Landis, J. Richard, and Gary G. Koch. 1977, March. "The Measurement of
    Observer Agreement for Categorical Data." *Biometrics*, 33(1), 159–174. DOI:
    `10.2307/2529310`. Verified `2026-12-05`.
11. S&P Dow Jones Indices. 2024, March (methodology PDF revised December 2024).
    *S&P 500 RavenPack AI Sentiment Indices Methodology*. RavenPack News
    Analytics (RPNA) provides real-time structured sentiment, relevance, and
    novelty data for entities and events detected in unstructured text; the
    methodology defines the Relevance Score (0–100) and Event Sentiment Score
    (0–100) and describes the data as produced by automated, rules-based
    algorithmic processing that can account for relevance, novelty, or
    sentiment.
    https://www.spglobal.com/spdji/en/documents/methodologies/methodology-sp-500-rvnpck-ai-sentiment-indices.pdf.
    Verified `2026-12-05`.
12. Peterson, Richard L. 2016, March. *Trading on Sentiment: The Power of Minds
    Over Markets*. Wiley Finance Series. Hoboken, NJ: John Wiley & Sons.
    Hardcover ISBN `978-1-119-12276-0`; e-book ISBN `978-1-119-16375-6`.
    https://www.wiley.com/en-us/Trading+on+Sentiment%3A+The+Power+of+Minds+Over+Markets-p-9781119122760.
    Appendix A documents the Thomson Reuters MarketPsych Indices (TRMI, now
    LSEG MarketPsych Analytics). Verified `2026-12-05`.

---

### Reproducibility commands

```bash
PYTHONDONTWRITEBYTECODE=1 /root/financeBot/.venv/bin/python -m pytest \
  tests/intel/test_rd01_rubric.py tests/intel/test_filter.py -q -p no:cacheprovider
```

The test loads the checked-in fixture, reconstructs every `IntelEvent`, replays
`apply_filter` in PIT order, recomputes the 2×2 matrix, raw agreement, kappa, and
the disagreement set, and asserts every pinned value above. It also checks the
corpus gate/horizon coverage and the presence of the dated DOI/URL citations in
this file.
