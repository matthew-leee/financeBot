# RD-03 — KEEP vs DISCARD verdict quality + Gardener sizing analysis

**Date:** 2026-10-27 (UTC). **Spec:** `SPEC-W2-11` (`specs/WAVE-2-stop-bleed-and-replay.md`).
**Covers:** `RD-03`; feeds `FBOT-05` (System 2 router), `FBOT-06` (System 1 rubric), `FBOT-03`
(retire bleed).
**Inputs:** `research/rd03_verdicts_fixture.json` (offline snapshot: verdict cache, journal-recovered
consult history, daily closes, Gardener resize events, trade ledger — sha256 of every live file is in
`meta.live_sources`). **Analysis:** `research/rd03_analysis.py`.
**Reproduce:** `.venv/bin/python -m research.rd03_analysis` · `.venv/bin/python -m pytest tests/test_research_rd03.py -q`

---

## 1. The plain answer

**The verdict is not trustworthy as a signal, and it is deciding something much narrower than
"should we hold this asset?".**

* It is a **stale-position judge**: it only runs when a held position is **≥ 7 days old** *and*
  **P(up) is inside the [0.45, 0.55] dead zone** (`config.STALE_EXIT_DAYS = 7`,
  `STALE_EXIT_DEADZONE_LOW/HIGH = 0.45/0.55`). It never looks at entries, never ranks
  opportunities, and by construction only judges positions the short-horizon model already finds
  unattractive.
* Its output is **81 % DISCARD** (34 of 42 surviving records) and **12 % of those DISCARDs are
  fabricated**: 4 of the 34 DISCARDs were written by the `pair-rotate` path with a hard-coded `confidence = 0.6` and the
  boilerplate reason `"pair-rotate: model bullish but sentiment explicitly bad"` — no consult, no
  research file, no model call (`src/execution.py:2361-2368`).
* **Directionally it leans right on the surviving cache, but not measurably so** (DISCARD names
  underperformed their universe by +46.3 bps at h = 1 day, net of cost, bootstrap CI [−13.1, 118.1]
  bps) — and that conclusion **does not survive** (i) the pre-registered small-sample rule (n = 34 <
  100 → `not_significant`) or even the CI (it includes zero), (ii) excluding the six structurally
  decaying inverse/volatility ETPs that a DISCARD trivially "wins" on (+5.6 bps, CI [−36.6, 50.9]),
  or (iii) using the journal-recovered consult stream instead of the latest-per-symbol cache (KEEP
  −1.8 bps, DISCARD −23.9 bps — the sign **flips**).
* The confidence number carries **no calibration**: the modal value is exactly `0.60` (18 of 42), five
  records have none, and realised outcomes are not monotone in stated confidence (0.55 → +60.3 bps,
  0.62–0.65 → −16.9 bps, 0.70 → +130.0 bps).
* **Gardener sizing added a small, statistically indistinguishable amount of value**
  (+$199.91 net at h = 1 on $269.16 of costs and $269,810.73 of taken notional; pooled +$1.80 per
  event across the 111 resizes, and the dominant `new_buy` mode is +$2.53 per event with t = 0.47 and
  a 95 % CI of [−$8.00, +$12.87]), but its **inverse-vol multiplier is what created the bond-ETF
  bleed**: it scaled
  TLT/LQD/HYG to $4,742–$5,000 per position (invvol 1.68–3.00×), and the September bond entries
  marked to their worst close lost **−$279.40 (Gardener's own book, 2026-10-01)**, **−$226.57
  (trade-ledger marks, 2026-09-29)** or **−$436.94 (hold-through trough, 2026-10-05)**.

**Recommendation:** **retire** the uncalibrated RSS-fed LLM consult *and* the `pair-rotate` fake
verdict; **rebuild** the exit decision on Wave 3 PIT Intel + Wave 4 `xiaomi/mimo-v2.6-pro` strategist
+ Wave 5 calibrated System 1 rubric with a dated consult ledger; **keep** the axis gate
(`kill` on ≥7-day stale positions when the calibrated rubric says so). Details in §8.

---

## 2. What the on-call strategist is actually deciding

| anchor | behaviour |
|---|---|
| `src/execution.py:2193-2247` (`_stale_exit_check`) | Fires only when `STALE_EXIT_DEADZONE_LOW <= P(up) <= STALE_EXIT_DEADZONE_HIGH` **and** `position_age_days >= STALE_EXIT_DAYS`. A verdict is consulted **once per symbol per calendar day**; a cached DISCARD releases the position, a cached KEEP suppresses the exit for the rest of the day. |
| `config.py:312-314` | `STALE_EXIT_DAYS = 7`, dead zone `[0.45, 0.55]`. |
| `src/execution.py:1770-1847` (`_strategist_consult`) | Builds a "deep research" file, calls one LLM, expects `{"decision", "confidence", "reason"}`, defaults to **KEEP on any failure** (`"strategist unavailable"`). |
| `src/execution.py:1518-1600` (`_build_research_file`) | 400-day quant stats + FRED macro + a 30-day **news trajectory sourced from Google News RSS** (`src/news.py:158-176`, `news.google.com/rss/search?q=…`). Headline counts and recency drive the "story arc" the model cites. |
| `src/execution.py:2181-2190` (`_cache_verdict`) | `entry = {"date", "decision", "reason"[,"confidence"]}` then **`verdicts[key] = entry`** — one record per symbol, full overwrite. This is the architectural defect in §3. |
| `src/execution.py:2361-2368` (`pair-rotate`) | Writes `{"date", "decision": "discard", "confidence": 0.6, "reason": "pair-rotate: model bullish but sentiment explicitly bad"}` directly into the cache and sells. **No consult, no research file.** |
| `src/execution.py:1911-1950` (`_reentry_negotiation_ok`) | A same-day DISCARD blocks re-entry until an ALLOW/UPHOLD negotiation is stored in `entry["reentry"]` — that nested record is not a KEEP/DISCARD verdict and is excluded from the statistics below (it is counted separately). |

So the decision surface is: *"a position I already hold, which my own model has rated a coin flip for
a week, is about to be sold unless an LLM citing news headlines says keep."* That is not a
portfolio-construction verdict and it should not be read as one.

---

## 3. Key architectural finding: the verdict cache is not a history

The cache is keyed by **symbol only**, so every new consult for that symbol destroys the previous one.
Verified in code (`src/execution.py:2188`, `verdicts[key] = entry`) and, more importantly, **measured**
against the systemd journal, which still holds the dates the cache erased.

| record set (2026-10-27) | count | KEEP | DISCARD |
|---|---|---|---|
| Cached symbol keys | **42** | **8** | **34** |
| Nested `reentry` records inside a symbol entry (XLC, 2026-10-01, `uphold`) | 1 | — | — |
| Total records on disk | **43** | | |
| Consult events recovered from `journalctl -u financebot` (2026-10-13/23/26) | 23 | 14 | 9 |
| Consult events recovered **whose date the cache overwrote** | **8** | 8 | 0 |
| Distinct (symbol, date) consults across cache + journal | 50 | | |

The eight provably-overwritten consults are AAPL 2026-10-13, MSFT 2026-10-13, AAPL 2026-10-23,
MSFT 2026-10-23, GOOGL 2026-10-23, AMZN 2026-10-23, TLT 2026-10-23 and SH 2026-10-23 — **all eight
were KEEP**. TLT and SH were later flipped to DISCARD on 2026-10-26, which means the cache you see
today reports "TLT: DISCARD" and silently hides "TLT: KEEP as of four days earlier". Any analysis that
treats the cache as the verdict history is therefore analysing *one verdict per symbol, selected by
when the bot last happened to hold the position*.

**Record-count reconciliation (honesty note).** `Vision.md:95` and the Wave-2 spec anchor say "42
cached verdicts as of 2026-10-25"; the file read on 2026-10-27 has **42 symbol keys + 1 nested reentry
= 43 records**, matching that 42. Earlier readings recorded **33 symbol keys (28 DISCARD / 5 KEEP) + 1
reentry = 34 records**; that count is **not reproducible from the file on this date** (sha256 in
`meta.live_sources.verdicts`) because the bot kept writing to the same cache and the symbol-key count
grew as more tickers were consulted: today it is **34 DISCARD / 8 KEEP**. The mechanism behind the
missing history is verified either way; only the absolute count (and its DISCARD/KEEP split) is
time-dependent, and it will keep drifting until the cache becomes append-only (§8 R3). This is why
every table in this document is generated from the fixture rather than quoted from the spec.

**Consequences measured in this analysis**

* **KEEP records are censored out of longer horizons.** 5 of 8 KEEP verdicts are dated 2026-10-23/26,
  so they have no 5- or 20-day forward window in this snapshot: scorable KEEP observations collapse
  from **8 (h=1) → 3 (h=5) → 1 (h=20)**. The KEEP-vs-DISCARD comparison cannot be run at h=20 on this
  cache; that is a data-architecture limit, not a modelling choice.
* **The surviving cache is DISCARD-skewed relative to the consult stream**: 34/8 = 81 % DISCARD in the
  cache vs 9/14 = 39 % DISCARD in the journal-recovered stream. Most likely because a symbol that
  gets KEEP'd stays in the book and is consulted again later, while a symbol that gets DISCARD'd is
  sold and leaves it — so last-write-wins records roughly one verdict per symbol with a DISCARD bias.
* **The two samples disagree on the sign of the edge** (§6), which is the single most important
  robustness result in this document.

Scorable observations (causal windows available): **h=1 → 42, h=5 → 30, h=20 → 14** of 42 cached
symbol verdicts.

---

## 4. Why it is biased toward DISCARD

1. **Selection by construction.** The consult only runs on positions that are already 7+ days old with
   P(up) in [0.45, 0.55]. The aggregate model state is "this is dead money" before the LLM is asked
   anything; a KEEP has to argue against the premise, a DISCARD only has to agree with it.
2. **The measured ratio.** 34 DISCARD vs 8 KEEP (81 % / 19 %) in the surviving cache; 9 vs 14 in the
   journal-recovered stream (§3). Both are far from a decision that is genuinely undecided 50/50 —
   though in opposite directions, which is itself a red flag on the cache.
3. **12 % of DISCARDs are fabricated.** `pair-rotate` wrote 4 of the 34 cached DISCARDs (GLD
   2026-10-23, MA 2026-09-30, BTC/USD 2026-10-12, ETH/USD 2026-10-07) with a hard-coded
   `confidence: 0.6` and a fixed reason string. These records look exactly like model verdicts in the
   cache and are indistinguishable downstream.
4. **Confidence is uncalibrated and clustered.** Distribution over the 42 cached records: `0.60` ×18,
   `0.65` ×6, `0.70` ×6, `0.62` ×3, `0.55` ×3, `0.72` ×1, **missing** ×5. Every value sits in a
   0.55–0.72 band, `0.60` is the mode, and realised outcomes are not monotone in the stated number
   (§7). A confidence that never leaves 0.55–0.72 and does not order outcomes is decoration.
5. **The research file is a headline counter.** `_build_research_file` feeds Google News RSS results
   (`news.google.com/rss/search?q=<SYMBOL> stock`) as the "30-day trajectory". The cached reasons show
   it: options-listing spam, "GuruFocus 34 % overvaluation", single-day headlines. Noise-rich input
   plus a "deteriorating story" prior produces DISCARDs.

---

## 5. Measured forward-return spread (surviving cache, decision-aligned, net of cost)

Method (all causal): base mark = **last close strictly before the verdict date** (the consult runs
~13:30 UTC / 09:30 ET, so that day's close is not knowable); `fwd_ret(h) = close[t_v + h]/close[t_v] − 1`
in trading days; benchmark = **equal-weight active universe** over the same window; `excess = fwd_ret −
benchmark`; `net = excess − round_trip_cost_bps(symbol)/1e4` with the SPEC-W2-07 `CostModel`
(**8 bps** equities, **38 bps** crypto — charged once per verdict). *Decision-aligned* negates a
DISCARD's **excess**, and then subtracts the same round-trip cost in BOTH directions:
`aligned_net = aligned_excess − cost_bps/1e4` (a DISCARD with −1.0 % raw excess and 8 bps of cost is
`+100 − 8 = +92 bps`, never `+108 bps`). Positive always means "the verdict was right". Group CIs are
percentile bootstraps (10 000 resamples, seed 20261027); the KEEP-vs-DISCARD spread and
`P(KEEP>DISCARD)` come from a **shared-date paired bootstrap** that resamples non-overlapping 5-date
blocks with replacement and carries both verdict sides of a sampled date together.

| h (days) | n KEEP | KEEP mean bps | KEEP median | KEEP hit | KEEP t | KEEP 95% CI | n DISCARD | DISCARD mean bps | DISCARD median | DISCARD hit | DISCARD t | DISCARD 95% CI | KEEP-DISCARD bps | spread 95% CI | P(KEEP>DISCARD) | label |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 8 | 15.3 | 26.9 | 0.75 | 0.40 | [-56.8, 83.2] | 34 | 46.3 | -0.3 | 0.50 | 1.35 | [-13.1, 118.1] | -31.0 | [-89.2, 88.6] | 0.30 | KEEP=not_significant, DISCARD=not_significant |
| 5 | 3 | 130.8 | 53.1 | 0.67 | 0.96 | [-56.9, 396.2] | 27 | 78.9 | 94.3 | 0.56 | 1.22 | [-44.8, 207.3] | 51.9 | [-77.9, 145.5] | 0.85 | KEEP=not_significant, DISCARD=not_significant |
| 20 | 1 | 1190.4 | 1190.4 | 1.00 | n/a | [1190.4, 1190.4] | 13 | 12.9 | 270.8 | 0.62 | 0.07 | [-329.3, 334.8] | 1177.5 | [1177.5, 1541.4] | 1.00 | KEEP=not_significant, DISCARD=not_significant |

Reading it honestly:

* **DISCARD's h = 1 edge is not measurable**: discarded names trailed the equal-weight universe by
  +46.3 bps net (median −0.3 bps, 50 % hit rate, t = 1.35) with a 95 % CI of [−13.1, 118.1] that
  includes zero. The label is `not_significant` both because n = 34 < 100 (pre-registered rule, §9)
  and because the interval cannot separate the effect from no effect. Before the cost fix the same
  number read +65.9 bps with a CI excluding zero — 19.6 bps of that "edge" was the round-trip cost
  being *credited* to DISCARD rather than charged against it.
* **KEEP carries no measurable information**: +15.3 bps net at h = 1 with a CI straddling zero
  ([−56.8, 83.2]) on 8 observations, and at h=5 the CI is [−56.9, 396.2] on 3.
* **KEEP is not better than DISCARD** at h = 1: the date-paired `P(KEEP > DISCARD) = 0.30`; the paired
  KEEP−DISCARD spread is −31.0 bps (95 % CI [−89.2, 88.6]). At h = 5 it is 0.85 (coin flip on three
  KEEP observations). The "keep the good ones" half of the decision is unsupported.
* Raw (direction-agnostic) DISCARD net excess is −65.9 bps (median −15.7, hit 0.41). It is NOT the
  mirror image of the aligned number: aligned subtracts the round trip on top of the sign flip, which
  is exactly why a DISCARD cannot earn a cost rebate.

---

## 6. Sensitivity: does the conclusion survive a different sample?

| dataset | records | h | n KEEP | KEEP mean bps | n DISCARD | DISCARD mean bps | DISCARD 95% CI | P(KEEP>DISCARD) |
|---|---|---|---|---|---|---|---|---|
| `cached_latest` (primary) | 42 | 1 | 8 | +15.3 | 34 | **+46.3** | [−13.1, 118.1] | 0.30 |
| `earliest_known` (journal wins ties) | 42 | 1 | 11 | +18.2 | 31 | +48.9 | [−16.8, 125.7] | 0.37 |
| `journal_history` (real recovered consults) | 23 | 1 | 14 | **−1.8** | 9 | **−23.9** | [−92.4, 46.5] | 1.00 |
| `union_dedup` (all distinct consults) | 50 | 1 | 16 | +13.1 | 34 | +46.3 | [−13.1, 118.1] | 0.32 |
| `cached_latest` minus inverse/decaying ETPs | 36 | 1 | 7 | +13.7 | 29 | **+5.6** | [−36.6, 50.9] | 0.78 |

Three findings, in order of importance:

1. **The edge is not robust to the erased history.** On the journal-recovered consult stream the
   DISCARD edge **inverts** (KEEP −1.8 bps, DISCARD −23.9 bps): discarded names slightly *outperformed*.
   With 23 events that is not proof of the opposite either — it is proof that the "+46.3 bps" headline
   is a property of *which* verdicts survived the cache, not of the verdict process.
2. **Most of the apparent DISCARD skill is structural decay.** Excluding `BITI`, `SARK`, `PSQ`, `DOG`,
   `RWM`, `SH` (inverse/volatility ETPs with negative drift by design) collapses the DISCARD edge from
   +46.3 to **+5.6 bps**, with the CI crossing zero ([−36.6, 50.9]). In a rising tape, "DISCARD the
   inverse ETF" is a beta call, not an analytical one.
3. **The sample composition moves the answer more than any measured quantity.** Four datasets (plus
   the confound-excluded variant) give four different readings at h = 1: +46.3, −23.9, +48.9 and
   +5.6 bps for DISCARD. That is the definition of `not_significant`.

---

## 7. Verdict confidence calibration (h = 1, decision-aligned, net of cost)

| stated confidence | n | n KEEP | n DISCARD | mean aligned **excess** bps (pre-cost) | mean aligned **net** bps | median net | hit rate | 95% CI (net) |
|---|---|---|---|---|---|---|---|---|
| 0.55 | 3 | 1 | 2 | 68.3 | 60.3 | 47.2 | 1.00 | [4.5, 129.2] |
| 0.60 | 18 | 1 | 17 | 78.5 | 67.2 | 3.8 | 0.56 | [-5.4, 151.9] |
| 0.62-0.65 | 9 | 3 | 6 | -8.9 | -16.9 | -6.9 | 0.44 | [-70.3, 37.5] |
| 0.70 | 6 | 2 | 4 | 138.0 | 130.0 | 25.0 | 0.67 | [-57.7, 423.0] |
| missing | 5 | 1 | 4 | -9.1 | -17.1 | -37.4 | 0.40 | [-82.5, 53.0] |
| other (0.72) | 1 | 0 | 1 | -226.7 | -234.7 | -234.7 | 0.00 | [-234.7, -234.7] |

Both the pre-cost and the net columns tell the same story, so costs are not what breaks calibration.
Calibration would require the realised mean to rise with the stated number. It does not: 0.62–0.65
sits at −16.9 bps net while 0.55 sits at +60.3 bps (n = 3), and the widest bucket (0.60, n = 18) mixes
17 DISCARDs with 1 KEEP. Every bucket is `not_significant` (all n < 100) and every CI overlaps every
other. **Conclusion: the confidence field carries no information and should not be consumed by any
downstream gate.**

---

## 8. Gardener sizing analysis

### 8.1 What the Gardener actually did (535 sizing rows, 2026-09-17 → 2026-10-27)

| mode | rows | taken notional (h=1 sample) |
|---|---|---|
| `no_action` | 419 | — |
| `new_buy` | 80 | $222,307.35 (76 with a forward window) |
| `trim` | 29 | $33,424.57 |
| `topup` | 7 | $14,078.81 (6 with a forward window) |
| `crumb_sweep` | **0** | mode exists in code (`src/execution.py:2085`) but never fired in this window |

### 8.2 Post-resize realised PnL vs the no-resize counterfactual (net of one round trip on the
incremental notional)

| mode | h=1 n | h=1 net | h=5 net | h=20 net | h=1 mean net (bps of taken) |
|---|---|---|---|---|---|
| `new_buy` | 76 | **+$192.33** | +$874.12 | +$811.75 | +30.4 |
| `topup` | 6 | **+$20.95** | −$119.49 | +$170.30 | +39.4 |
| `trim` | 29 | **−$13.36** | +$281.61 | **−$652.15** | −11.4 |
| **total** | 111 | **+$199.91** (gross +$469.07, costs $269.16) | +$1,036.24 | +$329.89 | — |

* The total h=1 contribution is **+$199.91** on $269.16 of costs, i.e. the resizes roughly paid for
  themselves (gross $469.07 vs cost $269.16). Pooled across all 111 events that is **+$1.80** net per
  event; the dominant `new_buy` mode is **+$2.53** net per event with **t = 0.47 and a 95 % CI of
  [−$8.00, +$12.87]** → `not_significant`. Sizing is not proven to *add* value.
* **The trims are the clearest loss**: at h = 20 the 18 trimmable events net **−$652.15** (−308.8 bps
  of taken notional) — the Gardener cut positions that then rallied. Trimming at h = 20 is
  systematically on the wrong side in this window.
* Top-ups are the strongest positive at h = 20 (+$170.30 on 5 events) but tiny.
* The counterfactual "no resize" is exactly $0 incremental PnL by construction, so every number above
  *is* the value added/destroyed versus leaving the position alone.

### 8.3 Bond ETFs: inverse-vol amplification into a rising-yield drawdown

| symbol | `invvol_mult` range | rows | max `sized_notional` | total taken |
|---|---|---|---|---|
| TLT | **1.676 – 2.386** | 12 | $5,000.00 | $9,562.55 |
| LQD | **1.789 – 2.894** | 16 | $5,000.00 | $9,851.98 |
| HYG | **3.000** (clamped at `SIZE_VOL_MULT_HIGH = 3.0`) | 9 | $5,000.00 | $10,000.00 |

The sizing chain is `cap × conviction × sentiment × invvol_mult`, and `invvol_mult` is deliberately
**inverse** to volatility (`SIZE_REF_VOL_ANNUAL = 0.20`, clamp `[0.33, 3.0]`). Bond ETFs are the
lowest-vol names in the universe (`vol` column of `sizing_log.csv`: HYG 4.0–4.4 %, LQD 7.0–11.2 %,
TLT 8.4–11.9 % annualised), so the multiplier inflates them to 1.7–3.0×, and the $5,000
growth-profile cap then binds. Result: **three roughly
$5,000 bond positions ($14,742.32 total) opened 2026-09-17…09-23**, exactly as the 10-year yield rose
and long-duration credit sold off.

Measured bleed (three independent marks, all reproducible from the fixture):

| measure | value | date | detail |
|---|---|---|---|
| Gardener's own book mark (worst) | **−$279.40** | 2026-10-01 | TLT −$61.62, LQD −$164.20, HYG −$53.58 (`current_notional − entry_notional`) |
| Trade-ledger mark (worst open position PnL) | **−$226.57** | 2026-09-29 | LQD −$140.13, HYG −$86.43 (average-cost positions marked to close) |
| Hold-through counterfactual (worst) | **−$436.94** | 2026-10-05 | −2.964 % of the $14,742.32 deployed; TLT −$253.24 (the bot actually exited TLT before this, hence a counterfactual) |
| Realised PnL, bond ETFs | **−$3.32** | 2026-08-25 → 10-27 | TLT **+$190.09** (after the 2026-10-09 re-entry), LQD −$125.63, HYG −$61.00, IEF −$0.01, SHY −$6.77 |

**Reconciling the owner-reported −$361.85.** The figure sits between the worst *actual* book mark
(−$279.40) and the hold-through trough (−$436.94), and equals **−2.454 %** of the $14,742.32 deployed
(versus −1.895 % and −2.964 % for the two measured marks). The mechanism, the scale and the sign all
match; the exact cent is **not reproducible** from the artifacts available read-only, because the
quantity the owner saw also depends on mark timing and account equity snapshots that are not in
`trades_log.csv` / `sizing_log.csv` / `resize_state.json`. What *is* reproducible is enough to
conclude: **inverse-vol sizing at the position cap turned a routine 1.5–3 % bond drawdown into a
$230–$440 hole, and every one of those positions was ~2–3× larger than a flat $1,750–$2,000 slot would
have been.** That is the finding, and it does not depend on the exact cent.

### 8.4 Concrete sizing guardrail this implies

Because `invvol_mult` is unbounded in *dollars* (it is clamped at 3.0× relative, and then the
position cap binds), every low-vol asset lands at the same $5,000. Held alone, that is fine; held as
three **duration-correlated** bond ETFs it means ~$14.7 k of one factor at the cap simultaneously —
which is exactly what converted a 1.5–3 % rate move into a $230–$440 hole. A correlation/factor-aware
aggregate budget (the same machinery the hedge-correlation guard already uses for inverse-ETF
pairing) would have limited the *duration sleeve total*, not each line independently. That is a
Wave 5 rubric/`FBOT-06` change, not a silent tweak: it belongs in the calibrate-then-ablate flow, not
in this research task.

---

## 9. Caveats — what this analysis can and cannot say

* **Every label in this document is `not_significant`** except where explicitly stated. The
  pre-registered rule is: `significant` requires **n ≥ 100** *and* a bootstrap CI excluding zero.
  Maximum n here is 34 (DISCARD, h = 1) and the KEEP arm never exceeds 16 (union), 8 on the primary
  cache. The correct sentence for the DISCARD edge is **"directionally suggestive, not significant"**,
  not "the verdict works".
* **Cost is charged once per verdict** as one round trip (8 bps equity / 38 bps crypto), and it is
  subtracted from the decision-aligned result for BOTH KEEP and DISCARD. If a KEEP actually holds for
  20 days with one entry and one exit, that is right; if the exit would have happened anyway, the
  DISCARD row is charged for a trip it partly avoided. Both directions are tested
  (`test_cost_adjusted_excess`, `test_discard_aligned_net_subtracts_cost`); the bias is ≤ 8 bps
  against a 46 bps effect.
* **Slow-moving benchmarks.** The equal-weight universe is the *current* active universe
  (32 symbols) applied retroactively to September/October dates. That is a mild survivorship bias; it
  affects KEEP and DISCARD rows identically in sign, but it does mean the benchmark is not a true PIT
  universe (Wave 3 builds that).
* **IEX-feed closes.** The fixture uses the same free IEX feed the live bot reads. A SIP close would
  move individual forward returns by a few bps, not by the 46 bps spread being measured.
* **Censoring is the binding limit, not model quality.** 5 of 8 KEEP verdicts are 1–4 days old, so
  h = 5/20 KEEP statistics rest on 3 and 1 observations. No statistical treatment fixes that; only an
  append-only ledger plus time does.
* **The Gardener event study mixes symbols and regimes.** 111 events at h = 1 with overlapping windows
  are not independent draws; the CI is therefore optimistic, which is another reason to read
  `not_significant` literally.

**What would change the conclusion**

1. **n ≥ 100 scorable verdicts per arm** with the append-only ledger. At the observed rate (42
   verdicts in 47 days ≈ 0.9/day, of which 19 % are KEEP) that is **~5 months for 100 DISCARDs and
   ~19 months for 100 KEEPs** — long enough that waiting is not a strategy; the rebuild has to happen
   first. Then the same code, unchanged, produces a defensible label.
2. **Fixing the two confounds**: score only non-decaying instruments, and use the PIT universe from
   Wave 3. If DISCARD still shows ≥ +30 bps net with a CI excluding zero at n ≥ 100, the gate is worth
   keeping (rebuilt, not retired).
3. **A calibrated confidence** whose buckets order realised outcomes monotonically. If Wave 4's
   `mimo-v2.6-pro` cannot produce that, confidence should be dropped from the contract entirely.
4. **Reversing on the journal stream**: if the recovered history (which flips the sign today) is the
   right sample, then no amount of extra n will rescue the current verdict — which is exactly why the
   recommended rebuild, not a threshold tweak, is the right move.

---

## 10. Recommendation

| # | Action | Why (measured) |
|---|---|---|
| **R1** | **Retire** the current RSS-fed LLM consult and the `pair-rotate` fake-verdict overwrite (`src/execution.py:2361-2368`). | The cache is 19 % KEEP / 12 % fabricated DISCARD; confidence is uncalibrated (mode 0.60, 5 missing, non-monotone buckets); realised edge flips sign across samples. |
| **R2** | **Rebuild** the exit decision on Wave 3 PIT Intel (dated, vintaged news instead of Google News RSS), Wave 4 `xiaomi/mimo-v2.6-pro` strategist (System 2), and the Wave 5 calibrated System 1 rubric — with `confidence` only accepted if it passes a calibration gate. | Headline-count research (`_build_research_file`) is the input defect; the spec already budgets Wave 3–5 for exactly this. |
| **R3** | **Make the verdict store append-only** (`verdicts.jsonl`: `{symbol, date, decision, confidence, reason, source: consult|pair_rotate, model, research_file_hash}`) and keep a derived "latest per symbol" view for the live gate. | 8 provably-overwritten consults; KEEP records censored (1 scorable at h=20); the cache cannot audit itself. |
| **R4** | **Keep the axis gate** (≥7-day stale position + dead-zone P(up)) but make it *fail closed to a calibrated rubric*, not to an LLM KEEP-on-error default. | The trigger is a sensible definition of "dead money"; the verdict layer on top of it is what failed. |
| **R5** | **Do not consume `confidence` anywhere** until it passes the Wave 5 calibration gate. | §7: buckets do not order outcomes. |
| **R6** | **Add a risk-budget cap to the Gardener** (notional × ATR bounded) so inverse-vol cannot park every low-vol asset at the position cap. | TLT/LQD/HYG at $14.7 k aggregate produced −$279 to −$437 of drawdown (§8.3); trims cost −$652 at h = 20. |
| **R7** | **Re-run this analysis unchanged** after R3 lands, at n ≥ 100, and only then decide keep-vs-retire on evidence. | The method is the deliverable; the current n cannot decide. |

---

## 11. Provenance and limits of the fixture

* `research/rd03_verdicts_fixture.json` — `meta.live_sources` records the absolute path, sha256, mtime
  and row count of every snapshot source (`/opt/financebot/models/strategist_verdicts.json`,
  `sizing_log.csv`, `resize_state.json`, `/opt/financebot/trades_log.csv`, `active_universe.json`) and
  the `journalctl -u financebot` capture command/time. Files were **only read**; nothing under
  `/opt/financebot` was modified.
* Close series: Alpaca daily bars (stocks: v2 + IEX feed + `adjustment=all`; crypto: v1beta3),
  captured 2026-10-27, aligned on the SPY trading calendar (103 sessions, 2026-06-01 → 2026-10-26),
  forward-filled from the last known close. **No synthetic prices are used** (`synthetic_data: false`).
* Limitation: verdicts dated after 2026-09-28 have no 20-day forward window in this snapshot, and
  verdicts after 2026-10-19 have no 5-day window. The fixture is a point-in-time snapshot; extending
  the window requires re-fetching bars, not editing the analysis.
* The Gardener/trade analysis inherits the ledger's own limits: `trades_log.csv` is the legacy book of
  record (not the accounting SQLite truth of SPEC-W1-12), and `no_action` rows are the Gardener's own
  decision log.
