"""RD-03: KEEP vs DISCARD verdict quality + Gardener sizing analysis.

Owner question (``Vision.md`` RD-03): *"is the verdict trustworthy, and what is it
actually deciding?"* SPEC-W2-11 requires an answer built from measured forward
returns, explicit small-sample caveats, and a Gardener sizing / bond-ETF
attribution -- not from opinion.

Design decisions that matter
----------------------------
* **The fixture is the input, not the live host.** ``research/rd03_verdicts_fixture.json``
  is a checked-in snapshot (verdict cache, journal-recovered consult history,
  daily close series, Gardener resize events, trade ledger) so this module and the
  test suite are offline, deterministic and reproducible after the live host
  rotates its logs. ``meta.live_sources`` records the sha256 of every live file.
* **Causality is measured from the last close STRICTLY BEFORE the decision date.**
  A strategist consult runs at ~13:30 UTC (09:30 ET), so that session's close is
  not knowable yet. Using it would be look-ahead. Consequence: ``h`` trading days
  are counted from the previous close, and ``base_date < verdict_date`` is an
  invariant (``assert``-ed in :func:`verdict_windows`, tested).
* **Costs are subtracted exactly once, in the direction the verdict claimed.**
  ``aligned_net = aligned_excess - cost_bps/1e4`` for BOTH KEEP and DISCARD
  (:attr:`VerdictOutcome.aligned_net`), using the SPEC-W2-07
  ``src.replay.CostModel`` that the live hurdle shares, including the crypto
  commission override. A verdict is a single decision, so a single round trip
  is charged -- not one per horizon day. Negating a DISCARD's *net* number would
  credit the cost to the verdict; that defect is proven fixed by
  ``test_discard_aligned_net_subtracts_cost``.
* **KEEP vs DISCARD is compared on shared dates, not as two independent
  samples.** :func:`paired_bootstrap_keep_vs_discard` resamples non-overlapping
  date blocks with replacement and carries every KEEP/DISCARD observation in a
  sampled block together, so the common market move cancels instead of
  inflating the spread's variance.
* **Small samples are labelled, not spun.** With ``n < 100`` the bootstrap CI can
  point anywhere and still be noise, so :func:`small_sample_label` refuses the
  word "significant" below the threshold even when the CI excludes zero.
* **The benchmark is equal-weight over the active universe** on the same dates,
  so "excess" means "did this symbol beat the book it sits in", not "did it go up".

Gardener sizing
---------------
``analyze_gardener`` re-prices every resize the Gardener actually took
(``topup``/``trim``/``crumb_sweep``/``new_buy``) and compares the incremental PnL
with the counterfactual of *not resizing* (hold the pre-resize notional flat),
net of one round trip's cost on the incremental notional. ``analyze_bond_etfs``
attributes the reported bond-ETF bleed to the inverse-vol multiplier that sized
low-volatility bond ETFs up to the position cap.
"""

from __future__ import annotations

import json
import math
import statistics
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

import config
from src.replay import CostModel

RESEARCH_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = RESEARCH_DIR.parent
FIXTURE_PATH = RESEARCH_DIR / "rd03_verdicts_fixture.json"
REPORT_PATH = PROJECT_ROOT / "artifacts" / "research" / "RD-03-verdicts.md"

HORIZONS: tuple[int, ...] = (1, 5, 20)

#: Below this n a bootstrap CI is "directionally suggestive, not significant".
SMALL_SAMPLE_THRESHOLD = 100

BOOTSTRAP_RESAMPLES = 10_000
BOOTSTRAP_SEED = 20261027
CONFIDENCE_LEVEL = 0.95

LABEL_SIGNIFICANT = "significant"
LABEL_NOT_SIGNIFICANT = "not_significant"
LABEL_NO_DATA = "no_data"

DATASET_CACHED = "cached_latest"
DATASET_EARLIEST = "earliest_known"
DATASET_JOURNAL = "journal_history"
DATASET_UNION = "union_dedup"
ALL_DATASETS: tuple[str, ...] = (
    DATASET_CACHED,
    DATASET_EARLIEST,
    DATASET_JOURNAL,
    DATASET_UNION,
)

#: Instruments whose structural drift is negative by design. A DISCARD on one of
#: these "wins" in a rising market without any verdict skill (inverse/volatility
#: ETPs decay), so they are excluded in the sensitivity run.
STRUCTURALLY_DECAYING: frozenset[str] = frozenset({"BITI", "SARK", "PSQ", "DOG", "RWM", "SH"})

#: Bond ETFs whose SIZING is analysed (inv-vol amplification + marks).
BOND_ETFS: tuple[str, ...] = ("TLT", "IEF", "LQD", "HYG")

#: Bond ETFs whose REALISED PnL is reported. SHY/SGOV are the cash-proxy sleeves:
#: they are not sized by inv-vol, but their realised PnL belongs in the same
#: attribution table, otherwise the bond PnL total is wrong by construction.
BOND_ETF_LEDGER: tuple[str, ...] = ("TLT", "IEF", "LQD", "HYG", "SHY", "SGOV")


class FixtureError(ValueError):
    """The RD-03 fixture is missing or inconsistent with this module."""


# ---------------------------------------------------------------------------
# Fixture loading / alignment
# ---------------------------------------------------------------------------


def load_fixture(path: str | Path | None = None) -> dict:
    """Load and minimally validate the offline RD-03 fixture."""
    fixture_path = Path(path) if path is not None else FIXTURE_PATH
    with open(fixture_path, "r", encoding="utf-8") as fh:
        fixture = json.load(fh)
    for key in ("calendar", "bars", "cached_verdicts", "journal_consults", "resize_events", "trades"):
        if key not in fixture:
            raise FixtureError(f"{fixture_path} missing {key!r}")
    if not fixture["calendar"]:
        raise FixtureError(f"{fixture_path} has an empty trading calendar")
    if "resize_event_columns" not in fixture:
        raise FixtureError(f"{fixture_path} missing resize_event_columns")
    return fixture


def trading_calendar(fixture: Mapping[str, Any]) -> list[str]:
    """The canonical trading-day calendar (ISO dates, ascending)."""
    calendar = list(fixture["calendar"])
    if calendar != sorted(calendar):
        raise FixtureError("calendar must be sorted ascending")
    return calendar


def aligned_closes(fixture: Mapping[str, Any]) -> dict[str, list[float | None]]:
    """Per-symbol close series already aligned on the fixture calendar.

    The fixture stores them aligned (forward-filled with the last known close,
    ``None`` before a symbol's first observation), so this is a defensive copy
    with numeric coercion rather than another alignment pass.
    """
    out: dict[str, list[float | None]] = {}
    for symbol, series in fixture["bars"].items():
        out[str(symbol)] = [None if value is None else float(value) for value in series]
    return out


def base_index(calendar: Sequence[str], verdict_date: str) -> int:
    """Index of the last close STRICTLY BEFORE ``verdict_date``.

    Strictly before, because the decision is taken intraday: that session's close
    is future information. Raises when no earlier bar exists (a verdict before the
    fixture's first bar cannot be scored honestly).
    """
    if not isinstance(verdict_date, str) or len(verdict_date) != 10:
        raise ValueError(f"verdict_date must be an ISO date, got {verdict_date!r}")
    index = -1
    for position, date in enumerate(calendar):
        if date < verdict_date:
            index = position
        else:
            break
    if index < 0:
        raise FixtureError(f"no close before verdict date {verdict_date} in the fixture")
    return index


def forward_index(calendar_length: int, base: int, horizon: int) -> int | None:
    """``base + horizon`` if it exists, else ``None`` (no forward window yet)."""
    if horizon < 1:
        raise ValueError("horizon must be >= 1 trading day")
    candidate = base + horizon
    return candidate if candidate < calendar_length else None


def forward_return(closes: Sequence[float | None], base: int, forward: int) -> float | None:
    """``close[forward] / close[base] - 1`` or ``None`` when either end is missing."""
    start = closes[base]
    end = closes[forward]
    if start is None or end is None or start <= 0.0:
        return None
    return float(end) / float(start) - 1.0


# ---------------------------------------------------------------------------
# Cost model (SPEC-W2-07, shared with replay + live hurdle)
# ---------------------------------------------------------------------------


def default_cost_model() -> CostModel:
    """The SPEC-W2-07 cost model RD-03 subtracts, with the crypto override.

    Values come from ``config`` (single source of truth): full quoted spread 4
    bps, minimum slippage 2 bps/side, zero equity commission, 15 bps/side crypto
    commission. That yields 8 bps round trip for equities and 38 bps for crypto.
    """
    return CostModel(
        spread_bps=config.DEFAULT_SPREAD_BPS,
        commission_bps=config.EQUITY_COMMISSION_BPS,
        slippage_bps=config.SLIPPAGE_MIN_BPS,
        venue_fee_bps=config.DEFAULT_VENUE_FEE_BPS,
        ai_cost_per_decision_usd=config.AI_COST_PER_DECISION_USD,
        per_symbol_commission_bps={
            "BTC/USD": config.CRYPTO_COMMISSION_BPS,
            "ETH/USD": config.CRYPTO_COMMISSION_BPS,
        },
    )


def round_trip_cost_bps(symbol: str, model: CostModel | None = None) -> float:
    """All-in round-trip cost in bps for one verdict's symbol."""
    return float((model or default_cost_model()).round_trip_cost_bps(str(symbol).upper()))


def net_excess(excess: float, symbol: str, model: CostModel | None = None) -> float:
    """``excess - round_trip_cost_bps(symbol)/1e4`` -- cost subtracted ONCE."""
    return float(excess) - round_trip_cost_bps(symbol, model) / 1e4


# ---------------------------------------------------------------------------
# Verdict records / datasets
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VerdictRecord:
    """One KEEP/DISCARD decision, independent of any price outcome."""

    dataset: str
    symbol: str
    date: str
    decision: str
    confidence: float | None
    source: str

    def __post_init__(self) -> None:
        if self.decision not in ("keep", "discard"):
            raise ValueError(f"unsupported decision {self.decision!r}")


@dataclass(frozen=True)
class VerdictOutcome:
    """A verdict scored over one forward horizon."""

    record: VerdictRecord
    horizon: int
    base_index: int
    base_date: str
    forward_index: int
    forward_date: str
    forward_return: float
    benchmark_return: float
    benchmark_symbols: int
    excess: float
    cost_bps: float
    net: float

    @property
    def aligned_net(self) -> float:
        """Decision-aligned excess MINUS one round trip's cost.

        Positive always means "the verdict was right". A KEEP claims the symbol
        outperforms, so its aligned excess is ``+excess``; a DISCARD claims it
        underperforms, so its aligned excess is ``-excess``. The trading cost is
        then subtracted in BOTH directions:

            aligned_net = aligned_excess - cost_bps / 1e4

        Negating ``net`` for DISCARD would have *credited* the cost to the
        verdict (``-excess + cost``), making a DISCARD with -1.0 % raw excess
        and 8 bps costs look like +108 bps instead of the honest +92 bps.
        """
        return self.aligned_excess - self.cost_bps / 1e4

    @property
    def aligned_excess(self) -> float:
        """Excess (pre-cost) in the direction the verdict claimed."""
        return self.excess if self.record.decision == "keep" else -self.excess


def _cached_records(fixture: Mapping[str, Any]) -> list[VerdictRecord]:
    records = []
    for symbol, entry in fixture["cached_verdicts"].items():
        decision = str(entry.get("decision", "keep")).strip().lower()
        confidence = entry.get("confidence")
        records.append(
            VerdictRecord(
                dataset=DATASET_CACHED,
                symbol=str(symbol).upper(),
                date=str(entry.get("date")),
                decision=decision,
                confidence=None if confidence is None else float(confidence),
                source="cache",
            )
        )
    return sorted(records, key=lambda r: (r.date, r.symbol))


def _journal_records(fixture: Mapping[str, Any]) -> list[VerdictRecord]:
    records = []
    for entry in fixture["journal_consults"]:
        records.append(
            VerdictRecord(
                dataset=DATASET_JOURNAL,
                symbol=str(entry["symbol"]).upper(),
                date=str(entry["date"]),
                decision=str(entry["decision"]).strip().lower(),
                confidence=None if entry.get("confidence") is None else float(entry["confidence"]),
                source="journal",
            )
        )
    return sorted(records, key=lambda r: (r.date, r.symbol))


def nested_reentry_records(fixture: Mapping[str, Any]) -> list[dict]:
    """The ``reentry`` negotiations stored inside a symbol verdict.

    These are NOT KEEP/DISCARD verdicts (they are ALLOW/UPHOLD re-entry rulings),
    so they are counted and reported separately instead of being mixed into the
    KEEP-vs-DISCARD sample.
    """
    out = []
    for symbol, entry in fixture["cached_verdicts"].items():
        reentry = entry.get("reentry")
        if isinstance(reentry, Mapping):
            out.append({"symbol": str(symbol).upper(), **dict(reentry)})
    return out


def dataset_records(fixture: Mapping[str, Any]) -> dict[str, list[VerdictRecord]]:
    """Build the four analysis samples from the fixture.

    * ``cached_latest`` -- one record per symbol, the surviving cache (last write
      wins per symbol: this is exactly the overwrite the report documents).
    * ``journal_history`` -- consult events recovered from journald, including
      dates the cache overwrote.
    * ``earliest_known`` -- one record per symbol using the EARLIEST known consult
      (journal wins ties), i.e. a history-preserving alternative to the cache.
    * ``union_dedup`` -- every distinct (symbol, date) consult across both sources.
    """
    cached = _cached_records(fixture)
    journal = _journal_records(fixture)

    union: dict[tuple[str, str], VerdictRecord] = {}
    for record in (*cached, *journal):
        union.setdefault((record.symbol, record.date), record)
    union_records = sorted(union.values(), key=lambda r: (r.date, r.symbol))

    earliest: dict[str, VerdictRecord] = {}
    for record in (*cached, *journal):
        current = earliest.get(record.symbol)
        if current is None or record.date < current.date:
            earliest[record.symbol] = record
        elif record.date == current.date and record.source == "journal":
            # Journal evidence is authoritative for the same date: the cache can
            # have been rewritten after the consult.
            earliest[record.symbol] = record
    earliest_records = sorted(earliest.values(), key=lambda r: (r.date, r.symbol))

    return {
        DATASET_CACHED: cached,
        DATASET_EARLIEST: earliest_records,
        DATASET_JOURNAL: journal,
        DATASET_UNION: union_records,
    }


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------


def verdict_windows(
    fixture: Mapping[str, Any],
    record: VerdictRecord,
    horizons: Iterable[int] = HORIZONS,
) -> list[dict]:
    """Index/date windows for one verdict (no prices involved -- pure alignment).

    Exposed separately from :func:`evaluate_verdict` so the alignment invariant can
    be tested without any return arithmetic: ``base_date < record.date`` and
    ``forward_index == base_index + horizon``.
    """
    calendar = trading_calendar(fixture)
    base = base_index(calendar, record.date)
    windows = []
    for horizon in horizons:
        forward = forward_index(len(calendar), base, int(horizon))
        windows.append(
            {
                "horizon": int(horizon),
                "base_index": base,
                "base_date": calendar[base],
                "forward_index": forward,
                "forward_date": None if forward is None else calendar[forward],
            }
        )
    return windows


def benchmark_return(
    closes_by_symbol: Mapping[str, Sequence[float | None]],
    universe: Sequence[str],
    base: int,
    forward: int,
) -> tuple[float | None, int]:
    """Equal-weight universe return over the same window (causal, same dates).

    Symbols with a missing endpoint are dropped from *that* window rather than
    treated as 0% -- a delisted or not-yet-listed name must not dilute the
    benchmark. The count is returned so the report can state coverage.
    """
    returns = []
    for symbol in universe:
        series = closes_by_symbol.get(str(symbol))
        if series is None:
            continue
        value = forward_return(series, base, forward)
        if value is not None:
            returns.append(value)
    if not returns:
        return None, 0
    return float(statistics.fmean(returns)), len(returns)


def evaluate_verdict(
    fixture: Mapping[str, Any],
    record: VerdictRecord,
    *,
    horizons: Iterable[int] = HORIZONS,
    closes: Mapping[str, Sequence[float | None]] | None = None,
    universe: Sequence[str] | None = None,
    model: CostModel | None = None,
) -> list[VerdictOutcome]:
    """Score one verdict at every horizon that has a complete forward window."""
    calendar = trading_calendar(fixture)
    closes_by_symbol = dict(closes) if closes is not None else aligned_closes(fixture)
    universe_symbols = list(universe) if universe is not None else list(fixture.get("universe", ()))
    symbol_series = closes_by_symbol.get(record.symbol)
    if symbol_series is None:
        return []

    outcomes: list[VerdictOutcome] = []
    for window in verdict_windows(fixture, record, horizons):
        if window["forward_index"] is None:
            continue
        forward = int(window["forward_index"])
        base = int(window["base_index"])
        symbol_return = forward_return(symbol_series, base, forward)
        if symbol_return is None:
            continue
        benchmark, coverage = benchmark_return(closes_by_symbol, universe_symbols, base, forward)
        if benchmark is None:
            continue
        excess = symbol_return - benchmark
        cost_bps = round_trip_cost_bps(record.symbol, model)
        outcomes.append(
            VerdictOutcome(
                record=record,
                horizon=int(window["horizon"]),
                base_index=base,
                base_date=calendar[base],
                forward_index=forward,
                forward_date=calendar[forward],
                forward_return=symbol_return,
                benchmark_return=benchmark,
                benchmark_symbols=coverage,
                excess=excess,
                cost_bps=cost_bps,
                net=excess - cost_bps / 1e4,
            )
        )
    return outcomes


def evaluate_dataset(
    fixture: Mapping[str, Any],
    dataset: str = DATASET_CACHED,
    *,
    horizons: Iterable[int] = HORIZONS,
    exclude: Iterable[str] = (),
    model: CostModel | None = None,
) -> list[VerdictOutcome]:
    """Score every record in ``dataset`` (optionally excluding symbols)."""
    records = dataset_records(fixture)[dataset]
    excluded = {str(symbol).upper() for symbol in exclude}
    closes = aligned_closes(fixture)
    outcomes: list[VerdictOutcome] = []
    for record in records:
        if record.symbol in excluded:
            continue
        outcomes.extend(
            evaluate_verdict(
                fixture, record, horizons=horizons, closes=closes, model=model
            )
        )
    return outcomes


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------


def bootstrap_ci(
    values: Sequence[float],
    *,
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
    level: float = CONFIDENCE_LEVEL,
) -> tuple[float | None, float | None]:
    """Percentile bootstrap CI of the MEAN, deterministic for a given seed.

    Seeded on purpose: two runs of the report must produce byte-identical numbers,
    otherwise nobody can tell a real change from resampling noise.
    """
    sample = np.asarray([float(v) for v in values], dtype=float)
    if sample.size == 0:
        return None, None
    if sample.size == 1:
        return float(sample[0]), float(sample[0])
    rng = np.random.default_rng(seed)
    draws = rng.integers(0, sample.size, size=(int(resamples), sample.size))
    means = sample[draws].mean(axis=1)
    alpha = (1.0 - float(level)) / 2.0
    return float(np.quantile(means, alpha)), float(np.quantile(means, 1.0 - alpha))


def describe(
    values: Sequence[float],
    *,
    threshold: int = SMALL_SAMPLE_THRESHOLD,
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
) -> dict:
    """mean / median / hit-rate / t-stat / bootstrap CI / n for one group.

    ``label`` is the only significance claim this module ever makes, and it needs
    BOTH ``n >= threshold`` and a CI that excludes zero (see
    :func:`small_sample_label`).
    """
    sample = [float(v) for v in values]
    n = len(sample)
    if n == 0:
        return {
            "n": 0,
            "mean": None,
            "median": None,
            "hit_rate": None,
            "t_stat": None,
            "ci_low": None,
            "ci_high": None,
            "label": LABEL_NO_DATA,
        }
    mean = float(statistics.fmean(sample))
    median = float(statistics.median(sample))
    hit_rate = float(sum(1 for v in sample if v > 0.0) / n)
    if n >= 2:
        stdev = float(np.std(sample, ddof=1))
        t_stat = None if stdev == 0.0 else float(mean / (stdev / math.sqrt(n)))
    else:
        t_stat = None
    ci_low, ci_high = bootstrap_ci(sample, resamples=resamples, seed=seed)
    return {
        "n": n,
        "mean": mean,
        "median": median,
        "hit_rate": hit_rate,
        "t_stat": t_stat,
        "ci_low": ci_low,
        "ci_high": ci_high,
        "label": small_sample_label(n, ci_low, ci_high, threshold),
    }


def small_sample_label(
    n: int,
    ci_low: float | None,
    ci_high: float | None,
    threshold: int = SMALL_SAMPLE_THRESHOLD,
) -> str:
    """``significant`` only if ``n >= threshold`` AND the CI excludes 0.

    Why so strict: with 40 observations a bootstrap CI can exclude zero by luck
    (multiple comparisons across 3 horizons x 2 decisions x 4 datasets), so the
    sample-size floor is a *pre-registered* guard, not a formality.
    """
    if n <= 0 or ci_low is None or ci_high is None:
        return LABEL_NO_DATA
    if n < int(threshold):
        return LABEL_NOT_SIGNIFICANT
    return LABEL_SIGNIFICANT if (ci_low > 0.0 or ci_high < 0.0) else LABEL_NOT_SIGNIFICANT


def sample_caveat(n: int, label: str, threshold: int = SMALL_SAMPLE_THRESHOLD) -> str:
    """Human sentence used verbatim in the report."""
    if label == LABEL_NO_DATA:
        return "no scorable observation"
    if label == LABEL_SIGNIFICANT:
        return f"significant at n={n} (>= {threshold}) with a bootstrap CI excluding zero"
    return (
        f"directionally suggestive, not significant (n={n} < {threshold}); "
        "the bootstrap CI is reported but cannot carry a significance claim"
    )


#: Width of the shared calendar/date blocks the paired bootstrap resamples.
#: Five sessions matches the ablation gate's date-block width so the two
#: evidence layers answer "is this difference bigger than date noise?" the same
#: way, without sharing any implementation.
PAIRED_BLOCK_DAYS = 5
PAIRED_BOOTSTRAP_METHOD = "shared_date_block_bootstrap"


def paired_bootstrap_keep_vs_discard(
    outcomes: Sequence[VerdictOutcome],
    *,
    horizon: int,
    metric: str = "aligned_net",
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
    level: float = CONFIDENCE_LEVEL,
    block_days: int = PAIRED_BLOCK_DAYS,
) -> dict:
    """Date-paired bootstrap for ``P(KEEP > DISCARD)`` and the ``KEEP - DISCARD`` spread.

    Why paired: KEEP and DISCARD verdicts on the same date share that day's
    market move, sector rotation and news flow. An independent two-sample
    bootstrap throws that shared variance away and answers a different question
    ("would draws from these two marginal distributions differ?") than the one
    SPEC-W2-11 asks ("is the KEEP/DISCARD split informative given the dates we
    actually have?").

    Method: the observed decision dates are cut into non-overlapping blocks of
    ``block_days`` consecutive dates. Blocks are resampled **with replacement**
    and every KEEP/DISCARD observation inside a sampled block is drawn together,
    so a date with both sides is always *paired* across the two arms. A date
    with only one side (a KEEP day with no DISCARD, or vice versa) cannot be
    paired at the date level, so it is paired at the block level: the whole
    block is drawn or not drawn as a unit, which keeps the shared calendar
    effect in the resampling instead of treating the groups as independent
    samples.

    Returns point estimates, the probability that the resampled KEEP mean exceeds
    the resampled DISCARD mean, the percentile CI of the spread, and the
    diagnostics (:data:`PAIRED_BOOTSTRAP_METHOD`, block width, shared/single-side
    date counts, valid resamples) the report and the tests quote.
    """
    if int(block_days) < 1:
        raise ValueError("block_days must be >= 1")

    # One row per decision date; a date can host several KEEP/DISCARD verdicts
    # (multiple symbols consulted the same day).
    by_date: dict[str, dict[str, list[float]]] = {}
    for outcome in outcomes:
        if outcome.horizon != horizon:
            continue
        by_date.setdefault(outcome.base_date, {"keep": [], "discard": []})[
            outcome.record.decision
        ].append(float(getattr(outcome, metric)))
    dates = sorted(by_date)

    blocks: list[tuple[list[float], list[float]]] = []
    for start in range(0, len(dates), int(block_days)):
        keep_values: list[float] = []
        discard_values: list[float] = []
        for date in dates[start : start + int(block_days)]:
            keep_values.extend(by_date[date]["keep"])
            discard_values.extend(by_date[date]["discard"])
        blocks.append((keep_values, discard_values))

    n_keep = sum(len(keep) for keep, _discard in blocks)
    n_discard = sum(len(discard) for _keep, discard in blocks)
    shared_dates = sum(
        1 for date in dates if by_date[date]["keep"] and by_date[date]["discard"]
    )
    keep_all = [value for keep, _discard in blocks for value in keep]
    discard_all = [value for _keep, discard in blocks for value in discard]
    point_spread = (
        None
        if not keep_all or not discard_all
        else float(statistics.fmean(keep_all) - statistics.fmean(discard_all))
    )

    result: dict[str, Any] = {
        "method": PAIRED_BOOTSTRAP_METHOD,
        "paired_uses_shared_dates": True,
        "block_days": int(block_days),
        "resamples": int(resamples),
        "seed": int(seed),
        "horizon": int(horizon),
        "metric": metric,
        "n_keep": n_keep,
        "n_discard": n_discard,
        "n_dates": len(dates),
        "n_blocks": len(blocks),
        "n_shared_dates": shared_dates,
        "n_single_side_dates": len(dates) - shared_dates,
        "n_blocks_with_both_decisions": sum(
            1 for keep, discard in blocks if keep and discard
        ),
        "p_keep_gt_discard": None,
        "keep_minus_discard": point_spread,
        "keep_minus_discard_ci_low": None,
        "keep_minus_discard_ci_high": None,
        "valid_resamples": 0,
    }
    if not blocks or n_keep == 0 or n_discard == 0:
        return result

    # Pooled mean of a sampled set of blocks is sum(block sums) / sum(block
    # counts), so precompute those and keep the resampling vectorised.
    keep_sums = np.asarray([sum(values) for values, _discard in blocks], dtype=float)
    keep_counts = np.asarray([len(values) for values, _discard in blocks], dtype=float)
    discard_sums = np.asarray([sum(values) for _keep, values in blocks], dtype=float)
    discard_counts = np.asarray([len(values) for _keep, values in blocks], dtype=float)

    rng = np.random.default_rng(seed)
    draws = rng.integers(0, len(blocks), size=(int(resamples), len(blocks)))
    resampled_keep_counts = keep_counts[draws].sum(axis=1)
    resampled_discard_counts = discard_counts[draws].sum(axis=1)
    valid = (resampled_keep_counts > 0.0) & (resampled_discard_counts > 0.0)
    if not bool(valid.any()):
        return result

    keep_means = keep_sums[draws].sum(axis=1)[valid] / resampled_keep_counts[valid]
    discard_means = (
        discard_sums[draws].sum(axis=1)[valid] / resampled_discard_counts[valid]
    )
    deltas = keep_means - discard_means
    alpha = (1.0 - float(level)) / 2.0
    result.update(
        {
            "p_keep_gt_discard": float((deltas > 0.0).mean()),
            "keep_minus_discard_ci_low": float(np.quantile(deltas, alpha)),
            "keep_minus_discard_ci_high": float(np.quantile(deltas, 1.0 - alpha)),
            "valid_resamples": int(valid.sum()),
        }
    )
    return result


def summarize_groups(
    outcomes: Sequence[VerdictOutcome],
    *,
    metric: str = "aligned_net",
    threshold: int = SMALL_SAMPLE_THRESHOLD,
) -> dict:
    """Per-horizon KEEP vs DISCARD table plus the date-paired comparison.

    ``metric`` selects the value compared: ``aligned_net`` (default, after one
    round trip's cost), ``aligned_excess`` (pre-cost), or ``net``/``excess`` (raw,
    direction-agnostic). The KEEP-vs-DISCARD probability and spread come from
    :func:`paired_bootstrap_keep_vs_discard` (shared date blocks), never from an
    independent two-sample bootstrap.
    """
    table: dict[str, dict] = {}
    for horizon in HORIZONS:
        by_decision: dict[str, list[float]] = {"keep": [], "discard": []}
        for outcome in outcomes:
            if outcome.horizon != horizon:
                continue
            by_decision[outcome.record.decision].append(float(getattr(outcome, metric)))
        keep = describe(by_decision["keep"], threshold=threshold)
        discard = describe(by_decision["discard"], threshold=threshold)
        paired = paired_bootstrap_keep_vs_discard(
            outcomes, horizon=horizon, metric=metric
        )
        table[str(horizon)] = {
            "keep": keep,
            "discard": discard,
            "p_keep_gt_discard": paired["p_keep_gt_discard"],
            "keep_minus_discard": (
                keep["mean"] - discard["mean"]
                if keep["mean"] is not None and discard["mean"] is not None
                else None
            ),
            "keep_minus_discard_ci_low": paired["keep_minus_discard_ci_low"],
            "keep_minus_discard_ci_high": paired["keep_minus_discard_ci_high"],
            "paired_bootstrap": paired,
            "metric": metric,
        }
    return table


def confidence_buckets(
    outcomes: Sequence[VerdictOutcome],
    *,
    horizon: int = 1,
    metric: str = "aligned_net",
) -> dict[str, dict]:
    """Realised outcome bucketed by the confidence the strategist stated.

    Buckets are fixed and pre-registered (0.55, 0.60, 0.62-0.65, 0.70, missing) so
    a bucket cannot be chosen after seeing the result. Calibration means the
    realised mean should rise with stated confidence; if every bucket lands on the
    same number, the number carries no information.
    """
    def bucket_of(confidence: float | None) -> str:
        if confidence is None:
            return "missing"
        if abs(confidence - 0.55) < 1e-9:
            return "0.55"
        if abs(confidence - 0.60) < 1e-9:
            return "0.60"
        if 0.615 <= confidence <= 0.655:
            return "0.62-0.65"
        if abs(confidence - 0.70) <= 0.005:
            return "0.70"
        return "other"

    buckets: dict[str, list[float]] = {}
    counts_by_decision: dict[str, dict[str, int]] = {}
    for outcome in outcomes:
        if outcome.horizon != horizon:
            continue
        name = bucket_of(outcome.record.confidence)
        buckets.setdefault(name, []).append(float(getattr(outcome, metric)))
        counts_by_decision.setdefault(name, {"keep": 0, "discard": 0})
        counts_by_decision[name][outcome.record.decision] += 1
    out = {}
    for name in ("0.55", "0.60", "0.62-0.65", "0.70", "missing", "other"):
        if name not in buckets:
            continue
        stats = describe(buckets[name])
        stats["decisions"] = counts_by_decision[name]
        stats["stated_confidence_midpoint"] = {
            "0.55": 0.55,
            "0.60": 0.60,
            "0.62-0.65": 0.635,
            "0.70": 0.70,
            "missing": None,
            "other": None,
        }[name]
        out[name] = stats
    return out


# ---------------------------------------------------------------------------
# Gardener sizing analysis
# ---------------------------------------------------------------------------


def resize_events(fixture: Mapping[str, Any]) -> list[dict]:
    """Normalised Gardener sizing rows (numbers coerced, mode lower-cased)."""
    columns = list(fixture["resize_event_columns"])
    events = []
    for row in fixture["resize_events"]:
        raw = dict(zip(columns, row))
        events.append(
            {
                "ts": str(raw["ts"]),
                "date": str(raw["ts"])[:10],
                "symbol": str(raw["symbol"]).upper(),
                "mode": str(raw["mode"]).strip().lower(),
                "cap": float(raw["cap"] or 0.0),
                "prob": float(raw["prob"] or 0.0),
                "conviction_mult": float(raw["conviction_mult"] or 0.0),
                "sentiment_mult": float(raw["sentiment_mult"] or 0.0),
                "vol": float(raw["vol"] or 0.0),
                "invvol_mult": float(raw["invvol_mult"] or 0.0),
                "sized_notional": float(raw["sized_notional"] or 0.0),
                "current_notional": float(raw["current_notional"] or 0.0),
                "taken_notional": float(raw["taken_notional"] or 0.0),
            }
        )
    return events


def _event_base_index(calendar: Sequence[str], timestamp: str) -> int | None:
    """First mark at/after the resize timestamp (the fill already happened).

    Unlike a verdict, a resize is an executed trade, so using that session's close
    is legitimate: the position is already on the book. Anything else would book
    the entry-day move as if it happened before the trade.
    """
    date = str(timestamp)[:10]
    index = None
    for position, day in enumerate(calendar):
        if day <= date:
            index = position
        else:
            break
    return index


def analyze_gardener(
    fixture: Mapping[str, Any],
    *,
    horizons: Iterable[int] = HORIZONS,
    model: CostModel | None = None,
) -> dict:
    """Post-resize realised PnL vs the no-resize counterfactual, net of costs.

    Per event with a taken notional:

    * ``incremental_exposure`` = ``+taken`` for ``new_buy``/``topup`` and
      ``-taken`` for ``trim``/``crumb_sweep`` (the exposure CHANGE the Gardener
      made);
    * ``incremental_pnl`` = ``incremental_exposure * forward_return``;
    * counterfactual "no resize" = hold the pre-resize notional flat, so its
      incremental PnL is exactly 0 by construction;
    * ``cost_usd`` = one round trip on the incremental notional (the resize opens
      it, the horizon closes it), so ``net_usd`` is a like-for-like contribution.

    Positive ``net_usd`` means the resize added value; negative means it destroyed
    value versus simply not touching the position.
    """
    calendar = trading_calendar(fixture)
    closes = aligned_closes(fixture)
    events = resize_events(fixture)
    sign = {"new_buy": 1.0, "topup": 1.0, "trim": -1.0, "crumb_sweep": -1.0}
    rows = []
    skipped = {"no_action": 0, "no_taken_notional": 0, "no_window": 0, "no_price": 0}
    for event in events:
        if event["mode"] == "no_action":
            skipped["no_action"] += 1
            continue
        if event["mode"] not in sign:
            continue
        taken = abs(event["taken_notional"])
        if taken <= 0.0:
            skipped["no_taken_notional"] += 1
            continue
        base = _event_base_index(calendar, event["ts"])
        series = closes.get(event["symbol"])
        if base is None or series is None or series[base] is None:
            skipped["no_price"] += 1
            continue
        for horizon in horizons:
            forward = forward_index(len(calendar), base, int(horizon))
            if forward is None:
                skipped["no_window"] += 1
                continue
            realised = forward_return(series, base, forward)
            if realised is None:
                skipped["no_price"] += 1
                continue
            exposure = sign[event["mode"]] * taken
            incremental_pnl = exposure * realised
            cost_usd = round_trip_cost_bps(event["symbol"], model) * taken / 1e4
            net_usd = incremental_pnl - cost_usd
            rows.append(
                {
                    "symbol": event["symbol"],
                    "mode": event["mode"],
                    "date": event["date"],
                    "horizon": int(horizon),
                    "taken_notional": taken,
                    "incremental_exposure": exposure,
                    "forward_return": realised,
                    "incremental_pnl_usd": incremental_pnl,
                    "counterfactual_no_resize_usd": 0.0,
                    "cost_usd": cost_usd,
                    "net_usd": net_usd,
                    "net_bps_of_taken": net_usd / taken * 1e4,
                    "invvol_mult": event["invvol_mult"],
                }
            )

    summary: dict[str, dict[str, dict]] = {}
    for horizon in horizons:
        per_mode: dict[str, dict] = {}
        for mode in ("new_buy", "topup", "trim", "crumb_sweep"):
            selected = [r for r in rows if r["horizon"] == int(horizon) and r["mode"] == mode]
            if not selected:
                continue
            net = [r["net_usd"] for r in selected]
            per_mode[mode] = {
                "n": len(selected),
                "taken_notional_usd": sum(r["taken_notional"] for r in selected),
                "incremental_pnl_usd": sum(r["incremental_pnl_usd"] for r in selected),
                "cost_usd": sum(r["cost_usd"] for r in selected),
                "net_usd": sum(net),
                "mean_net_bps_of_taken": float(statistics.fmean([r["net_bps_of_taken"] for r in selected])),
                "describe": describe(net),
            }
        total = [r for r in rows if r["horizon"] == int(horizon)]
        summary[str(horizon)] = {
            "by_mode": per_mode,
            "total": {
                "n": len(total),
                "net_usd": sum(r["net_usd"] for r in total),
                "cost_usd": sum(r["cost_usd"] for r in total),
                "incremental_pnl_usd": sum(r["incremental_pnl_usd"] for r in total),
            },
        }
    return {
        "events": rows,
        "summary": summary,
        "skipped": skipped,
        "mode_counts": {
            mode: sum(1 for event in events if event["mode"] == mode)
            for mode in sorted({event["mode"] for event in events})
        },
        "cost_model": (model or default_cost_model()).cost_inputs(),
    }


def _bond_positions_from_trades(trades: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Average-cost positions per bond ETF from the trade ledger."""
    positions: dict[str, dict[str, Any]] = {}
    for trade in trades:
        symbol = str(trade["ticker"]).upper()
        if symbol not in BOND_ETFS:
            continue
        state = positions.setdefault(symbol, {"qty": 0.0, "avg_cost": 0.0})
        size = float(trade["size"])
        price = float(trade["price"])
        if str(trade["side"]).lower() == "buy":
            new_qty = state["qty"] + size
            if new_qty > 0:
                state["avg_cost"] = (state["avg_cost"] * state["qty"] + size * price) / new_qty
            state["qty"] = new_qty
        else:
            state["qty"] = max(0.0, state["qty"] - size)
            if state["qty"] == 0.0:
                state["avg_cost"] = 0.0
    return positions


def analyze_bond_etfs(fixture: Mapping[str, Any]) -> dict:
    """Attribute the bond-ETF bleed to inverse-vol sizing, measured two ways.

    1. ``sizing_log_mark`` -- Gardener's own book: for each bond ETF, the position
       notional relative to the notional the resize actually took, i.e.
       ``current_notional - entry_notional`` accumulated per day. This is the
       closest reconstruction of what the operator saw as unrealised loss.
    2. ``trade_ledger_mark`` -- mark-to-market of average-cost positions rebuilt
       from ``trades_log.csv`` closes, plus realised PnL per symbol.

    Both are reported with their worst date so the report cannot cherry-pick.
    """
    events = resize_events(fixture)
    calendar = trading_calendar(fixture)
    closes = aligned_closes(fixture)

    invvol: dict[str, dict[str, float]] = {}
    notionals: dict[str, dict[str, float]] = {}
    for event in events:
        if event["symbol"] not in BOND_ETFS:
            continue
        stats = invvol.setdefault(
            event["symbol"], {"min": event["invvol_mult"], "max": event["invvol_mult"], "rows": 0.0}
        )
        stats["min"] = min(stats["min"], event["invvol_mult"])
        stats["max"] = max(stats["max"], event["invvol_mult"])
        stats["rows"] += 1
        taken = notionals.setdefault(
            event["symbol"], {"max_taken": 0.0, "max_sized": 0.0, "max_current": 0.0, "total_taken": 0.0}
        )
        taken["max_taken"] = max(taken["max_taken"], event["taken_notional"])
        taken["max_sized"] = max(taken["max_sized"], event["sized_notional"])
        taken["max_current"] = max(taken["max_current"], event["current_notional"])
        taken["total_taken"] += event["taken_notional"]

    # -- 1. Gardener book mark ------------------------------------------------
    state: dict[str, dict[str, float]] = {}
    by_date: dict[str, list[dict]] = {}
    for event in events:
        by_date.setdefault(event["date"], []).append(event)
    mark_path: list[dict] = []
    for date in sorted(by_date):
        for event in by_date[date]:
            symbol = event["symbol"]
            if symbol not in BOND_ETFS:
                continue
            entry = state.setdefault(symbol, {"entry_notional": 0.0, "unrealised": 0.0})
            if event["mode"] in ("new_buy", "topup") and event["taken_notional"] > 0:
                entry["entry_notional"] = event["taken_notional"]
            elif event["mode"] in ("trim", "crumb_sweep") and event["taken_notional"] > 0:
                entry["entry_notional"] = max(0.0, entry["entry_notional"] - event["taken_notional"])
            if entry["entry_notional"] > 0 and event["current_notional"] > 0:
                entry["unrealised"] = event["current_notional"] - entry["entry_notional"]
            elif entry["entry_notional"] == 0:
                entry["unrealised"] = 0.0
        total = sum(item["unrealised"] for item in state.values())
        mark_path.append(
            {
                "date": date,
                "unrealised_usd": round(total, 2),
                "by_symbol": {sym: round(item["unrealised"], 2) for sym, item in state.items()},
            }
        )
    worst_book = min(mark_path, key=lambda row: row["unrealised_usd"]) if mark_path else None

    # -- 2. Trade-ledger mark -------------------------------------------------
    positions = _bond_positions_from_trades(fixture["trades"])
    realised: dict[str, float] = {}
    for trade in fixture["trades"]:
        symbol = str(trade["ticker"]).upper()
        if symbol not in BOND_ETF_LEDGER:
            continue
        realised[symbol] = round(realised.get(symbol, 0.0) + float(trade.get("pnl") or 0.0), 2)

    trades_by_date: dict[str, list[Mapping[str, Any]]] = {}
    for trade in fixture["trades"]:
        trades_by_date.setdefault(str(trade["timestamp"])[:10], []).append(trade)
    live_state: dict[str, dict[str, float]] = {}
    ledger_path: list[dict] = []
    for date in calendar:
        for trade in trades_by_date.get(date, []):
            symbol = str(trade["ticker"]).upper()
            if symbol not in BOND_ETFS:
                continue
            item = live_state.setdefault(symbol, {"qty": 0.0, "avg_cost": 0.0})
            size = float(trade["size"])
            price = float(trade["price"])
            if str(trade["side"]).lower() == "buy":
                new_qty = item["qty"] + size
                if new_qty > 0:
                    item["avg_cost"] = (item["avg_cost"] * item["qty"] + size * price) / new_qty
                item["qty"] = new_qty
            else:
                item["qty"] = max(0.0, item["qty"] - size)
                if item["qty"] == 0.0:
                    item["avg_cost"] = 0.0
        total = 0.0
        per_symbol: dict[str, float] = {}
        for symbol, item in live_state.items():
            if item["qty"] <= 0.0:
                continue
            series = closes.get(symbol)
            if series is None:
                continue
            index = calendar.index(date)
            price = series[index]
            if price is None:
                continue
            value = item["qty"] * (price - item["avg_cost"])
            per_symbol[symbol] = round(value, 2)
            total += value
        if per_symbol:
            ledger_path.append(
                {
                    "date": date,
                    "unrealised_usd": round(total, 2),
                    "by_symbol": per_symbol,
                }
            )
    worst_ledger = min(ledger_path, key=lambda row: row["unrealised_usd"]) if ledger_path else None

    # -- 3. Hold-through counterfactual --------------------------------------
    # What the FIRST September entry per bond ETF would have lost had it simply
    # been held to its worst close. This prices the *sizing* decision (how much
    # bond exposure the multiplier created) independently of the exits that
    # happened to salvage TLT later. It is a counterfactual, and is labelled as
    # one in the report -- never mixed into realised PnL.
    first_entries: dict[str, dict[str, Any]] = {}
    for event in events:
        if event["symbol"] not in BOND_ETFS or event["mode"] not in ("new_buy", "topup"):
            continue
        if event["taken_notional"] <= 0 or event["symbol"] in first_entries:
            continue
        series = closes.get(event["symbol"])
        start = _event_base_index(calendar, event["ts"])
        if series is None or start is None or series[start] is None:
            continue
        first_entries[event["symbol"]] = {
            "date": event["date"],
            "notional_usd": event["taken_notional"],
            "entry_close": float(series[start]),
            "start_index": start,
        }
    hold_path: list[dict] = []
    if first_entries:
        start = max(entry["start_index"] for entry in first_entries.values())
        for index in range(start, len(calendar)):
            total = 0.0
            per_symbol: dict[str, float] = {}
            for symbol, entry in first_entries.items():
                price = closes[symbol][index]
                if price is None:
                    continue
                value = entry["notional_usd"] * (price / entry["entry_close"] - 1.0)
                per_symbol[symbol] = round(value, 2)
                total += value
            if per_symbol:
                hold_path.append(
                    {
                        "date": calendar[index],
                        "unrealised_usd": round(total, 2),
                        "by_symbol": per_symbol,
                    }
                )
    worst_hold = min(hold_path, key=lambda row: row["unrealised_usd"]) if hold_path else None
    deployed = round(sum(entry["notional_usd"] for entry in first_entries.values()), 2)

    return {
        "hold_through_scenario": {
            "worst": worst_hold,
            "deployed_notional_usd": deployed,
            "entries": first_entries,
            "note": "counterfactual: first September entry per bond ETF held to its worst close; not realised PnL",
            "worst_pct_of_deployed": None
            if worst_hold is None or deployed == 0
            else round(worst_hold["unrealised_usd"] / deployed * 100.0, 3),
        },
        "invvol_by_symbol": {
            symbol: {
                "min_invvol_mult": round(stats["min"], 4),
                "max_invvol_mult": round(stats["max"], 4),
                "rows": int(stats["rows"]),
            }
            for symbol, stats in invvol.items()
        },
        "notional_by_symbol": {
            symbol: {key: round(value, 2) for key, value in stats.items()}
            for symbol, stats in notionals.items()
        },
        "sizing_log_mark": {
            "worst": worst_book,
            "path": mark_path,
            "entry_basis": "current_notional - entry_notional taken by the resize",
        },
        "trade_ledger_mark": {
            "worst": worst_ledger,
            "path": ledger_path,
            "realised_pnl_by_symbol": realised,
            "realised_pnl_total": round(sum(realised.values()), 2),
        },
        "positions_now": positions,
    }


# ---------------------------------------------------------------------------
# Report payload
# ---------------------------------------------------------------------------


def report_payload(fixture: Mapping[str, Any] | None = None, *, threshold: int = SMALL_SAMPLE_THRESHOLD) -> dict:
    """Everything the RD-03 artifact quotes, computed once.

    The markdown report is written from these numbers (and the test suite asserts
    the report still contains them), so prose cannot drift from measurement.
    """
    fixture = fixture if fixture is not None else load_fixture()
    datasets = dataset_records(fixture)
    primary = evaluate_dataset(fixture, DATASET_CACHED)

    payload: dict = {
        "fixture_meta": fixture.get("meta", {}),
        "counts": {
            "cache_symbol_verdicts": len(datasets[DATASET_CACHED]),
            "cache_keep": sum(1 for r in datasets[DATASET_CACHED] if r.decision == "keep"),
            "cache_discard": sum(1 for r in datasets[DATASET_CACHED] if r.decision == "discard"),
            "journal_consults": len(datasets[DATASET_JOURNAL]),
            "journal_keep": sum(1 for r in datasets[DATASET_JOURNAL] if r.decision == "keep"),
            "journal_discard": sum(1 for r in datasets[DATASET_JOURNAL] if r.decision == "discard"),
            "earliest_known": len(datasets[DATASET_EARLIEST]),
            "union_dedup": len(datasets[DATASET_UNION]),
            "nested_reentry_records": len(nested_reentry_records(fixture)),
            "pair_rotate_discards": sum(
                1
                for entry in fixture["cached_verdicts"].values()
                if "pair-rotate" in str(entry.get("reason", "")).lower()
            ),
            "missing_confidence": sum(
                1 for entry in fixture["cached_verdicts"].values() if entry.get("confidence") is None
            ),
        },
        "cache_dates": {
            "min": min(r.date for r in datasets[DATASET_CACHED]),
            "max": max(r.date for r in datasets[DATASET_CACHED]),
        },
        "cost_model": default_cost_model().cost_inputs(),
        "per_symbol_cost_bps": {
            symbol: round_trip_cost_bps(symbol)
            for symbol in sorted({r.symbol for r in datasets[DATASET_CACHED]})
        },
        "horizon_coverage": {
            str(horizon): sum(1 for outcome in primary if outcome.horizon == horizon)
            for horizon in HORIZONS
        },
        "primary": {
            "aligned_net": summarize_groups(primary, metric="aligned_net", threshold=threshold),
            "aligned_excess": summarize_groups(primary, metric="aligned_excess", threshold=threshold),
            "raw_net": summarize_groups(primary, metric="net", threshold=threshold),
        },
        "confidence": {
            str(horizon): confidence_buckets(primary, horizon=horizon)
            for horizon in HORIZONS
        },
        # Pre-cost view of the same buckets: "compare realised excess" as the spec
        # asks, so the reader can see that cost is not what breaks calibration.
        "confidence_excess": {
            str(horizon): confidence_buckets(primary, horizon=horizon, metric="aligned_excess")
            for horizon in HORIZONS
        },
        "datasets": {},
        "sensitivity_exclude_decaying": {},
        "decaying_symbols": sorted(STRUCTURALLY_DECAYING),
    }

    for dataset in ALL_DATASETS:
        outcomes = evaluate_dataset(fixture, dataset)
        payload["datasets"][dataset] = {
            "n_records": len(datasets[dataset]),
            "n_outcomes": len(outcomes),
            "aligned_net": summarize_groups(outcomes, metric="aligned_net", threshold=threshold),
        }

    survivors = evaluate_dataset(fixture, DATASET_CACHED, exclude=STRUCTURALLY_DECAYING)
    payload["sensitivity_exclude_decaying"] = {
        "n_outcomes": len(survivors),
        "aligned_net": summarize_groups(survivors, metric="aligned_net", threshold=threshold),
    }

    payload["gardener"] = analyze_gardener(fixture)
    payload["bonds"] = analyze_bond_etfs(fixture)
    return payload


def _fmt(value: float | None, digits: int = 1, *, scale: float = 1.0, suffix: str = "") -> str:
    if value is None:
        return "n/a"
    return f"{value * scale:.{digits}f}{suffix}"


def render_summary_table(payload: Mapping[str, Any]) -> str:
    """Markdown KEEP-vs-DISCARD table (bps, decision-aligned, net of cost).

    The KEEP-DISCARD spread and its CI come from the shared-date paired
    bootstrap, so the table cannot silently fall back to an independent
    two-sample comparison.
    """
    header = (
        "| h (days) | n KEEP | KEEP mean bps | KEEP median | KEEP hit | KEEP t | KEEP 95% CI | "
        "n DISCARD | DISCARD mean bps | DISCARD median | DISCARD hit | DISCARD t | DISCARD 95% CI | "
        "KEEP-DISCARD bps | spread 95% CI | P(KEEP>DISCARD) | label |\n"
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|\n"
    )
    lines = []
    table = payload["primary"]["aligned_net"]
    for horizon in ("1", "5", "20"):
        row = table[horizon]
        keep, discard = row["keep"], row["discard"]
        ci_keep = (
            "n/a"
            if keep["ci_low"] is None
            else f"[{keep['ci_low'] * 1e4:.1f}, {keep['ci_high'] * 1e4:.1f}]"
        )
        ci_discard = (
            "n/a"
            if discard["ci_low"] is None
            else f"[{discard['ci_low'] * 1e4:.1f}, {discard['ci_high'] * 1e4:.1f}]"
        )
        spread_ci = (
            "n/a"
            if row["keep_minus_discard_ci_low"] is None
            else f"[{row['keep_minus_discard_ci_low'] * 1e4:.1f}, "
            f"{row['keep_minus_discard_ci_high'] * 1e4:.1f}]"
        )
        labels = f"KEEP={keep['label']}, DISCARD={discard['label']}"
        p_value = row["p_keep_gt_discard"]
        lines.append(
            f"| {horizon} | {keep['n']} | {_fmt(keep['mean'], scale=1e4)} | "
            f"{_fmt(keep['median'], scale=1e4)} | {_fmt(keep['hit_rate'], 2)} | "
            f"{_fmt(keep['t_stat'], 2)} | {ci_keep} | {discard['n']} | "
            f"{_fmt(discard['mean'], scale=1e4)} | {_fmt(discard['median'], scale=1e4)} | "
            f"{_fmt(discard['hit_rate'], 2)} | {_fmt(discard['t_stat'], 2)} | {ci_discard} | "
            f"{_fmt(row['keep_minus_discard'], scale=1e4)} | {spread_ci} | "
            f"{_fmt(p_value, 2)} | {labels} |"
        )
    return header + "\n".join(lines) + "\n"


def render_confidence_table(payload: Mapping[str, Any], horizon: str = "1") -> str:
    header = (
        "| stated confidence | n | n KEEP | n DISCARD | mean aligned net bps | median | hit rate | 95% CI |\n"
        "|---|---|---|---|---|---|---|---|\n"
    )
    lines = []
    for bucket, stats in payload["confidence"][horizon].items():
        ci = "n/a" if stats["ci_low"] is None else (
            f"[{stats['ci_low'] * 1e4:.1f}, {stats['ci_high'] * 1e4:.1f}]"
        )
        lines.append(
            f"| {bucket} | {stats['n']} | {stats['decisions']['keep']} | "
            f"{stats['decisions']['discard']} | {_fmt(stats['mean'], scale=1e4)} | "
            f"{_fmt(stats['median'], scale=1e4)} | {_fmt(stats['hit_rate'], 2)} | {ci} |"
        )
    return header + "\n".join(lines) + "\n"


def main(argv: Iterable[str] | None = None) -> int:
    """Print the measured ledger (JSON or markdown) for the RD-03 artifact."""
    import argparse

    parser = argparse.ArgumentParser(description="RD-03 verdict-quality + Gardener analysis")
    parser.add_argument("--fixture", default=str(FIXTURE_PATH))
    parser.add_argument("--json", action="store_true", help="dump the full payload")
    parser.add_argument("--markdown", action="store_true", help="print the report tables")
    args = parser.parse_args(list(argv) if argv is not None else None)

    payload = report_payload(load_fixture(args.fixture))
    if args.json:
        print(json.dumps(payload, indent=1, default=str))
    else:
        print("counts:", json.dumps(payload["counts"], indent=1))
        print("horizon coverage:", payload["horizon_coverage"])
        print(render_summary_table(payload))
        print(render_confidence_table(payload, "1"))
        for dataset, block in payload["datasets"].items():
            row = block["aligned_net"]["1"]
            print(
                dataset,
                "h=1 KEEP n/mean:",
                row["keep"]["n"],
                _fmt(row["keep"]["mean"], scale=1e4),
                "DISCARD n/mean:",
                row["discard"]["n"],
                _fmt(row["discard"]["mean"], scale=1e4),
            )
        print("gardener summary h=1:", json.dumps(payload["gardener"]["summary"]["1"], indent=1)[:900])
        print("bond worst (sizing log):", payload["bonds"]["sizing_log_mark"]["worst"])
        print("bond worst (ledger):", {k: payload["bonds"]["trade_ledger_mark"]["worst"][k] for k in ("date", "unrealised_usd")})
        print("bond realised:", payload["bonds"]["trade_ledger_mark"]["realised_pnl_by_symbol"])
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
