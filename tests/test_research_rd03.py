"""SPEC-W2-11 / RD-03: verdict quality + Gardener sizing evidence gate.

Required tests (spec names):
``test_forward_return_alignment``, ``test_cost_adjusted_excess``,
``test_small_sample_label``, ``test_report_contains_decision_and_caveat``.

Everything runs against the checked-in fixture, so the suite never touches
``/opt/financebot``, the network or the wall clock.
"""

from __future__ import annotations

import copy
import statistics

import numpy as np
import pytest

import research.rd03_analysis as rd03

FIXTURE = rd03.load_fixture()
REPORT = rd03.REPORT_PATH.read_text(encoding="utf-8")
# The artifact uses a typographic minus in prose; compare on ASCII.
REPORT_NUMERIC = REPORT.replace("\u2212", "-")


# ---------------------------------------------------------------------------
# Synthetic mini-fixture helpers (known prices -> analytic expectations)
# ---------------------------------------------------------------------------


def _mini_fixture(
    *,
    closes: dict[str, list[float]],
    verdicts: dict[str, dict] | None = None,
    journal: list[dict] | None = None,
    resize_rows: list[list] | None = None,
    trades: list[dict] | None = None,
    universe: list[str] | None = None,
) -> dict:
    dates = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09", "2026-01-12"]
    symbols = list(closes)
    # Keep every symbol exactly as long as the shortest one: the real fixture is
    # pre-aligned, and a misaligned synthetic fixture must not silently pass.
    length = min(len(values) for values in closes.values())
    calendar = dates[:length]
    return {
        "fixture_version": 1,
        "meta": {"synthetic_data": True},
        "calendar": calendar,
        "universe": list(universe) if universe is not None else symbols,
        "bars": {symbol: list(values) for symbol, values in closes.items()},
        "cached_verdicts": verdicts or {},
        "journal_consults": journal or [],
        "resize_event_columns": [
            "ts",
            "symbol",
            "mode",
            "cap",
            "prob",
            "conviction_mult",
            "sentiment_mult",
            "vol",
            "invvol_mult",
            "sized_notional",
            "current_notional",
            "taken_notional",
        ],
        "resize_events": resize_rows or [],
        "resize_state": {},
        "trades": trades or [],
    }


# ---------------------------------------------------------------------------
# 1. Forward-return alignment (no look-ahead)
# ---------------------------------------------------------------------------


def test_forward_return_alignment() -> None:
    """Base mark is the last close STRICTLY before the decision date."""
    # Synthetic: prices are a known ramp, so the expected return is arithmetic.
    fixture = _mini_fixture(
        closes={"AAA": [100.0, 101.0, 102.0, 104.0, 105.0, 107.0], "BBB": [50.0] * 6},
        verdicts={"AAA": {"date": "2026-01-06", "decision": "keep", "confidence": 0.6}},
    )
    record = rd03.dataset_records(fixture)[rd03.DATASET_CACHED][0]
    windows = rd03.verdict_windows(fixture, record)
    for window in windows:
        # causality: the base close precedes the decision date
        assert window["base_date"] < record.date
        # exact trading-day index alignment (None means "no forward window yet")
        if window["forward_index"] is None:
            assert window["base_index"] + window["horizon"] >= len(fixture["calendar"])
        else:
            assert window["forward_index"] == window["base_index"] + window["horizon"]
            assert window["forward_date"] == fixture["calendar"][window["forward_index"]]

    outcomes = rd03.evaluate_verdict(fixture, record)
    assert [(o.horizon, o.base_date, o.forward_date) for o in outcomes] == [
        (1, "2026-01-05", "2026-01-06"),
        (5, "2026-01-05", "2026-01-12"),
    ]
    # 101/100 - 1 and 107/100 - 1 with a flat benchmark: the verdict-day move is
    # *forward* information relative to the decision, never part of the base.
    assert outcomes[0].forward_return == pytest.approx(101.0 / 100.0 - 1.0)
    assert outcomes[1].forward_return == pytest.approx(107.0 / 100.0 - 1.0)

    # No look-ahead: changing a FUTURE bar must not change an earlier window, and
    # changing the verdict-day close must not change the BASE price used.
    mutated = copy.deepcopy(fixture)
    mutated["bars"]["AAA"][5] = 999.0  # 2026-01-12, the h=5 forward bar
    mutated_record = rd03.dataset_records(mutated)[rd03.DATASET_CACHED][0]
    mutated_outcome = rd03.evaluate_verdict(mutated, mutated_record)[0]
    assert mutated_outcome.base_index == outcomes[0].base_index
    assert mutated["bars"]["AAA"][mutated_outcome.base_index] == 100.0
    # h=1 is untouched by a bar four sessions later; h=5 must change.
    mutated_h5 = [o for o in rd03.evaluate_verdict(mutated, mutated_record) if o.horizon == 5][0]
    assert mutated_outcome.forward_return == outcomes[0].forward_return
    assert mutated_h5.forward_return != outcomes[1].forward_return

    # A horizon without data yields NO outcome (never a fabricated number).
    short = _mini_fixture(
        closes={"AAA": [100.0, 101.0, 102.0, 103.0, 104.0, 105.0], "BBB": [50.0] * 6},
        # A verdict dated after the last bar: the decision exists, the future does not.
        verdicts={"AAA": {"date": "2026-01-13", "decision": "keep"}},
    )
    short_record = rd03.dataset_records(short)[rd03.DATASET_CACHED][0]
    assert rd03.evaluate_verdict(short, short_record) == []

    # A verdict dated before the fixture's first bar cannot be scored honestly.
    with pytest.raises(rd03.FixtureError):
        rd03.base_index(fixture["calendar"], "2026-01-01")

    # Real fixture: every scored outcome must satisfy the same invariants.
    for record in rd03.dataset_records(FIXTURE)[rd03.DATASET_CACHED]:
        for outcome in rd03.evaluate_verdict(FIXTURE, record):
            assert outcome.base_date < record.date
            assert outcome.forward_index == outcome.base_index + outcome.horizon
            assert FIXTURE["calendar"][outcome.forward_index] == outcome.forward_date
            assert outcome.base_date < outcome.forward_date


def test_benchmark_is_equal_weight_and_causal() -> None:
    """Benchmark = arithmetic mean of universe returns over the same window."""
    fixture = _mini_fixture(
        closes={
            "AAA": [100.0, 110.0, 120.0, 130.0, 140.0, 150.0],
            "BBB": [100.0, 90.0, 100.0, 110.0, 120.0, 130.0],
            "CCC": [50.0, 55.0, 60.0, 65.0, 70.0, 75.0],
        },
        verdicts={"AAA": {"date": "2026-01-06", "decision": "keep"}},
    )
    record = rd03.dataset_records(fixture)[rd03.DATASET_CACHED][0]
    outcome = rd03.evaluate_verdict(fixture, record)[0]
    expected_benchmark = statistics.fmean(
        [110.0 / 100.0 - 1.0, 90.0 / 100.0 - 1.0, 55.0 / 50.0 - 1.0]
    )
    assert outcome.benchmark_return == pytest.approx(expected_benchmark)
    assert outcome.excess == pytest.approx((110.0 / 100.0 - 1.0) - expected_benchmark)
    assert outcome.benchmark_symbols == 3


# ---------------------------------------------------------------------------
# 2. Cost-adjusted excess (charged exactly once)
# ---------------------------------------------------------------------------


def test_cost_adjusted_excess() -> None:
    """``net == excess - round_trip_cost_bps(symbol)/1e4``, subtracted ONCE."""
    fixture = _mini_fixture(
        closes={"AAA": [90.0, 100.0, 110.0, 110.0, 110.0, 110.0], "BBB": [50.0] * 6},
        verdicts={"AAA": {"date": "2026-01-07", "decision": "keep"}},
        # Judge AAA against a flat book so excess == the symbol's own return.
        universe=["BBB"],
    )
    record = rd03.dataset_records(fixture)[rd03.DATASET_CACHED][0]
    outcome = rd03.evaluate_verdict(fixture, record)[0]

    # Equity round trip is 8 bps: full 4 bps spread + 2 x 2 bps slippage floor.
    assert outcome.cost_bps == pytest.approx(8.0)
    assert outcome.excess == pytest.approx(0.10)
    assert outcome.net == pytest.approx(0.10 - 8.0 / 1e4)
    # Not twice, and not zero.
    assert outcome.net != pytest.approx(0.10 - 2 * 8.0 / 1e4)
    assert outcome.net < outcome.excess
    assert rd03.net_excess(outcome.excess, "AAA") == pytest.approx(outcome.net)

    # Crypto pays the 15 bps/side commission override: 4 + 2*15 + 2*2 = 38 bps.
    assert rd03.round_trip_cost_bps("BTC/USD") == pytest.approx(38.0)
    assert rd03.round_trip_cost_bps("btc/usd") == pytest.approx(38.0)
    assert rd03.net_excess(0.01, "BTC/USD") == pytest.approx(0.01 - 38.0 / 1e4)

    # Real fixture: every primary outcome obeys the same identity.
    primary = rd03.evaluate_dataset(FIXTURE, rd03.DATASET_CACHED)
    assert primary, "fixture produced no scorable verdicts"
    for scored in primary:
        assert scored.cost_bps == pytest.approx(
            38.0 if "/" in scored.record.symbol else 8.0
        )
        assert scored.net == pytest.approx(scored.excess - scored.cost_bps / 1e4)
        # Cost is subtracted in the direction the verdict claimed, for BOTH sides.
        expected_aligned = scored.aligned_excess - scored.cost_bps / 1e4
        assert scored.aligned_net == pytest.approx(expected_aligned)
        if scored.record.decision == "keep":
            assert scored.aligned_net == pytest.approx(scored.net)
        else:
            assert scored.aligned_net == pytest.approx(-scored.excess - scored.cost_bps / 1e4)
            assert scored.aligned_net == pytest.approx(-scored.net - 2 * scored.cost_bps / 1e4)


def test_discard_aligned_net_subtracts_cost() -> None:
    """A DISCARD with -1 % raw excess and 8 bps cost must score +92 bps, not +108 bps.

    The original defect negated the whole net number for DISCARD
    (``-excess + cost``), which credited the round trip to the verdict: the
    same observation became +108 bps, making the verdict look better precisely
    because trading is expensive. The honest decision-aligned result is
    ``aligned_excess - cost = +100 - 8 = +92 bps``.
    """
    fixture = _mini_fixture(
        # -1 % forward return against a flat book (BBB) -> raw excess = -100 bps.
        closes={"AAA": [100.0, 99.0, 99.0, 99.0, 99.0, 99.0], "BBB": [50.0] * 6},
        verdicts={"AAA": {"date": "2026-01-06", "decision": "discard"}},
        universe=["BBB"],
    )
    record = rd03.dataset_records(fixture)[rd03.DATASET_CACHED][0]
    outcome = rd03.evaluate_verdict(fixture, record)[0]

    assert outcome.record.decision == "discard"
    assert outcome.excess == pytest.approx(-0.01)
    assert outcome.cost_bps == pytest.approx(8.0)
    assert outcome.aligned_excess == pytest.approx(0.01)  # +100 bps pre-cost
    assert outcome.aligned_net == pytest.approx(0.0092)  # +92 bps after cost
    # The retired formula would have produced +108 bps (+0.0108): cost must
    # REDUCE decision-aligned performance, never credit it.
    assert outcome.aligned_net != pytest.approx(0.0108)
    assert outcome.aligned_net < outcome.aligned_excess


def _synthetic_outcome(
    *,
    date: str,
    decision: str,
    aligned_net_bps: float,
    horizon: int = 1,
    symbol: str = "AAA",
    cost_bps: float = 8.0,
) -> rd03.VerdictOutcome:
    """Build a VerdictOutcome with an exact decision-aligned net value."""
    aligned_excess_bps = aligned_net_bps + cost_bps
    excess = (aligned_excess_bps / 1e4) if decision == "keep" else (-aligned_excess_bps / 1e4)
    return rd03.VerdictOutcome(
        record=rd03.VerdictRecord(
            dataset="synthetic",
            symbol=symbol,
            date=date,
            decision=decision,
            confidence=0.60,
            source="test",
        ),
        horizon=horizon,
        base_index=0,
        base_date=date,
        forward_index=horizon,
        forward_date=date,
        forward_return=0.0,
        benchmark_return=0.0,
        benchmark_symbols=1,
        excess=excess,
        cost_bps=cost_bps,
        net=excess - cost_bps / 1e4,
    )


def test_paired_bootstrap_resamples_shared_dates() -> None:
    """KEEP vs DISCARD must be compared by resampling SHARED dates, not independently.

    The fixture below gives every date one KEEP and one DISCARD whose difference
    is exactly +1 bp, while the date level itself swings by thousands of bps. A
    genuinely date-paired bootstrap cancels the date effect and returns
    ``P(KEEP > DISCARD) = 1`` with a degenerate [+1, +1] spread CI. An
    independent two-sample bootstrap (the retired implementation) throws the
    pairing away and returns a value near 0.5 because the huge date swings
    dominate the tiny true difference.
    """
    names = [f"2026-01-{day:02d}" for day in range(5, 25)]  # 20 decision dates
    outcomes: list[rd03.VerdictOutcome] = []
    for index, date in enumerate(names):
        date_effect_bps = 1000.0 * index
        outcomes.append(
            _synthetic_outcome(
                date=date, decision="keep", aligned_net_bps=date_effect_bps + 1.0
            )
        )
        outcomes.append(
            _synthetic_outcome(
                date=date, decision="discard", aligned_net_bps=date_effect_bps
            )
        )

    result = rd03.paired_bootstrap_keep_vs_discard(outcomes, horizon=1)
    assert result["method"] == rd03.PAIRED_BOOTSTRAP_METHOD
    assert result["paired_uses_shared_dates"] is True
    assert result["n_dates"] == 20
    assert result["n_shared_dates"] == 20
    assert result["n_single_side_dates"] == 0
    assert result["n_blocks"] == 4  # 5 dates per block
    assert result["n_blocks_with_both_decisions"] == result["n_blocks"]
    assert result["valid_resamples"] == result["resamples"]
    assert result["p_keep_gt_discard"] == pytest.approx(1.0)
    assert result["keep_minus_discard"] == pytest.approx(1e-4)  # +1 bp
    # Every sampled block carries both sides, so the spread cannot move at all.
    assert result["keep_minus_discard_ci_low"] == pytest.approx(1e-4, abs=1e-12)
    assert result["keep_minus_discard_ci_high"] == pytest.approx(1e-4, abs=1e-12)

    # Contrast with the retired independent two-sample resampling on the same
    # data: it loses the pairing and cannot recover the +1 bp difference.
    rng = np.random.default_rng(rd03.BOOTSTRAP_SEED)
    keep = np.array([1000.0 * i + 1.0 for i in range(20)]) * 1e-4
    discard = np.array([1000.0 * i for i in range(20)]) * 1e-4
    ai = rng.integers(0, keep.size, size=(rd03.BOOTSTRAP_RESAMPLES, keep.size))
    bi = rng.integers(0, discard.size, size=(rd03.BOOTSTRAP_RESAMPLES, discard.size))
    unpaired_p = float(
        (keep[ai].mean(axis=1) - discard[bi].mean(axis=1) > 0.0).mean()
    )
    assert unpaired_p < 0.9, "fixture must actually distinguish paired from unpaired"

    # Dates that only have one side are still handled by BLOCK-level pairing;
    # they are not dropped and they do not make the resampling independent.
    first_half = [
        _synthetic_outcome(date=date, decision="keep", aligned_net_bps=100.0)
        for date in names[:10]
    ]
    second_half = [
        _synthetic_outcome(date=date, decision="discard", aligned_net_bps=0.0)
        for date in names[10:]
    ]
    asymmetric = rd03.paired_bootstrap_keep_vs_discard(
        first_half + second_half, horizon=1
    )
    assert asymmetric["n_shared_dates"] == 0
    assert asymmetric["n_single_side_dates"] == 20
    assert asymmetric["method"] == rd03.PAIRED_BOOTSTRAP_METHOD
    assert asymmetric["valid_resamples"] > 0
    assert asymmetric["p_keep_gt_discard"] is not None

    # summarize_groups must consume the paired comparison (the table's
    # P(KEEP>DISCARD) and spread CI have to be the paired numbers).
    table = rd03.summarize_groups(outcomes, metric="aligned_net")
    row = table["1"]
    assert row["p_keep_gt_discard"] == pytest.approx(1.0)
    assert row["paired_bootstrap"]["method"] == rd03.PAIRED_BOOTSTRAP_METHOD
    assert row["keep_minus_discard"] == pytest.approx(1e-4)
    assert row["keep_minus_discard_ci_low"] == pytest.approx(1e-4, abs=1e-12)


# ---------------------------------------------------------------------------
# 3. Small-sample labelling
# ---------------------------------------------------------------------------


def test_small_sample_label() -> None:
    """A CI excluding zero is NOT significant at n < 100 (pre-registered rule)."""
    assert rd03.small_sample_label(34, 5.3, 139.0) == rd03.LABEL_NOT_SIGNIFICANT
    assert rd03.small_sample_label(42, -1.0, 1.0) == rd03.LABEL_NOT_SIGNIFICANT
    assert rd03.small_sample_label(100, 5.3, 139.0) == rd03.LABEL_SIGNIFICANT
    assert rd03.small_sample_label(250, -139.0, -5.3) == rd03.LABEL_SIGNIFICANT
    assert rd03.small_sample_label(150, -1.0, 1.0) == rd03.LABEL_NOT_SIGNIFICANT
    assert rd03.small_sample_label(0, None, None) == rd03.LABEL_NO_DATA
    assert rd03.small_sample_label(42, None, None) == rd03.LABEL_NO_DATA

    caveat = rd03.sample_caveat(34, rd03.LABEL_NOT_SIGNIFICANT)
    assert "directionally suggestive, not significant" in caveat
    assert "not significant" in caveat and "n=34" in caveat

    # describe() must label a small, apparently strong sample as not_significant.
    small = rd03.describe([0.01] * 40)
    assert small["n"] == 40
    assert small["label"] == rd03.LABEL_NOT_SIGNIFICANT

    # Real DISCARD sample at h=1: CI excludes zero yet the label stays honest.
    primary = rd03.evaluate_dataset(FIXTURE, rd03.DATASET_CACHED)
    table = rd03.summarize_groups(primary, metric="aligned_net")
    discard_h1 = table["1"]["discard"]
    assert discard_h1["n"] < rd03.SMALL_SAMPLE_THRESHOLD
    assert discard_h1["label"] == rd03.LABEL_NOT_SIGNIFICANT
    assert discard_h1["ci_low"] is not None and discard_h1["ci_high"] is not None


# ---------------------------------------------------------------------------
# 4. The artifact answers the owner's question, with caveats
# ---------------------------------------------------------------------------


def test_report_contains_decision_and_caveat() -> None:
    """The report must state what the gate decides AND that it is not significant."""
    assert REPORT.strip(), "RD-03 artifact is empty"
    payload = rd03.report_payload(FIXTURE)
    counts = payload["counts"]

    required_sections = (
        "What the on-call strategist is actually deciding",
        "Why it is biased toward DISCARD",
        "Measured forward-return spread",
        "Verdict confidence calibration",
        "Gardener sizing analysis",
        "Recommendation",
        "Caveats",
        "What would change the conclusion",
    )
    for section in required_sections:
        assert section in REPORT, f"missing required section: {section}"

    # The observed record counts (not a remembered number) must be quoted.
    assert str(counts["cache_symbol_verdicts"]) == "42"
    assert counts["cache_discard"] == 34 and counts["cache_keep"] == 8
    assert counts["nested_reentry_records"] == 1
    assert counts["journal_consults"] == 23
    assert counts["pair_rotate_discards"] == 4
    for number in ("42", "34", "8", "23", "1", "4"):
        assert number in REPORT

    # The measured h=1 spread and its caveat wording.
    table = payload["primary"]["aligned_net"]["1"]
    for value in (
        table["keep"]["mean"],
        table["discard"]["mean"],
        table["discard"]["ci_low"],
        table["discard"]["ci_high"],
        table["keep_minus_discard"],
        table["keep_minus_discard_ci_low"],
        table["keep_minus_discard_ci_high"],
    ):
        assert f"{value * 1e4:.1f}" in REPORT_NUMERIC, f"missing measured value {value * 1e4:.1f}"
    assert table["paired_bootstrap"]["method"] == rd03.PAIRED_BOOTSTRAP_METHOD
    assert "shared-date paired bootstrap" in REPORT

    # The regenerated summary table (including the paired spread columns) must
    # be present verbatim, so a stale artifact cannot pass on its prose alone.
    for line in rd03.render_summary_table(payload).splitlines():
        assert line in REPORT_NUMERIC, f"RD-03 summary table stale: {line}"
    assert "not_significant" in REPORT
    assert "directionally suggestive, not significant" in REPORT

    # The recommendation must name the rebuild path (Waves 3-5) and the retire call.
    for token in ("Wave 3", "Wave 4", "Wave 5", "Retire", "append-only"):
        assert token.lower() in REPORT.lower(), f"missing recommendation token: {token}"

    # Mechanistic findings the owner asked about.
    for token in ("pair-rotate", "Google News RSS", "95 % CI", "0.60"):
        assert token.lower() in REPORT.lower(), f"missing finding token: {token}"

    # The cache-overwrite finding must be documented explicitly.
    assert "verdicts[key] = entry" in REPORT
    assert "overwrote" in REPORT or "overwritten" in REPORT

    # The Gardener / bond-ETF numbers must be the measured ones.
    bonds = payload["bonds"]
    for value in (
        bonds["sizing_log_mark"]["worst"]["unrealised_usd"],
        bonds["hold_through_scenario"]["worst"]["unrealised_usd"],
    ):
        assert f"${abs(value):,.2f}" in REPORT_NUMERIC, f"missing bond mark {value:,.2f}"
    assert "-$361.85" in REPORT_NUMERIC  # the owner-reported figure must be reconciled
    assert "invvol" in REPORT.lower()


def test_counts_and_datasets_match_the_fixture() -> None:
    """Dataset construction is derived from the fixture, not hard-coded."""
    datasets = rd03.dataset_records(FIXTURE)
    cached = datasets[rd03.DATASET_CACHED]
    assert len(cached) == 42
    assert sum(1 for r in cached if r.decision == "discard") == 34
    assert sum(1 for r in cached if r.decision == "keep") == 8
    assert len(rd03.nested_reentry_records(FIXTURE)) == 1
    assert len(datasets[rd03.DATASET_JOURNAL]) == 23
    assert len(datasets[rd03.DATASET_EARLIEST]) == 42
    # The union is strictly larger: journald preserved consults the cache erased.
    assert len(datasets[rd03.DATASET_UNION]) > len(cached)

    overwritten = [
        record
        for record in datasets[rd03.DATASET_JOURNAL]
        if record.symbol in {r.symbol for r in cached}
        and record.date
        < next(r.date for r in cached if r.symbol == record.symbol)
    ]
    assert len(overwritten) == 8
    assert {record.decision for record in overwritten} == {"keep"}

    # The fixture must be real market data (no synthetic bars).
    assert FIXTURE["meta"]["synthetic_data"] is False
    assert FIXTURE["meta"]["real_market_data"] is True


def test_horizon_coverage_is_reported_not_faked() -> None:
    """KEEP observations collapse at longer horizons: that must be visible."""
    payload = rd03.report_payload(FIXTURE)
    coverage = payload["horizon_coverage"]
    assert coverage["1"] >= coverage["5"] >= coverage["20"]
    primary = payload["primary"]["aligned_net"]
    assert primary["1"]["keep"]["n"] > primary["5"]["keep"]["n"]
    assert primary["5"]["keep"]["n"] > primary["20"]["keep"]["n"]
    for horizon in rd03.HORIZONS:
        assert primary[str(horizon)]["keep"]["label"] == rd03.LABEL_NOT_SIGNIFICANT
        assert primary[str(horizon)]["discard"]["label"] == rd03.LABEL_NOT_SIGNIFICANT


def test_gardener_event_study_prices_the_incremental_notional() -> None:
    """topup PnL = taken x return, minus one round trip, vs a flat counterfactual."""
    # 2026-01-08 resize at close 100 -> 2026-01-09 close 110 (+10%).
    fixture = _mini_fixture(
        closes={"AAA": [100.0, 100.0, 100.0, 100.0, 110.0, 110.0]},
        resize_rows=[
            [
                "2026-01-08T14:30:00+00:00",
                "AAA",
                "topup",
                5000.0,
                0.6,
                1.0,
                1.0,
                0.2,
                1.5,
                1000.0,
                500.0,
                500.0,
            ]
        ],
    )
    result = rd03.analyze_gardener(fixture)
    rows = [row for row in result["events"] if row["horizon"] == 1]
    assert len(rows) == 1
    row = rows[0]
    assert row["taken_notional"] == pytest.approx(500.0)
    assert row["forward_return"] == pytest.approx(0.10)
    assert row["incremental_pnl_usd"] == pytest.approx(50.0)
    assert row["cost_usd"] == pytest.approx(8.0 * 500.0 / 1e4)
    assert row["net_usd"] == pytest.approx(50.0 - 0.40)
    assert row["counterfactual_no_resize_usd"] == 0.0
    assert result["summary"]["1"]["total"]["net_usd"] == pytest.approx(49.60)

    # A trim is the SAME trade with the opposite exposure sign.
    trim_fixture = copy.deepcopy(fixture)
    trim_fixture["resize_events"][0][2] = "trim"
    trim_rows = [r for r in rd03.analyze_gardener(trim_fixture)["events"] if r["horizon"] == 1]
    assert trim_rows[0]["incremental_pnl_usd"] == pytest.approx(-50.0)
    assert trim_rows[0]["net_usd"] == pytest.approx(-50.0 - 0.40)


def test_gardener_counts_and_bond_attribution_from_real_fixture() -> None:
    """Mode counts and the three bond marks come from the fixture rows."""
    gardener = rd03.analyze_gardener(FIXTURE)
    counts = gardener["mode_counts"]
    assert counts["no_action"] == 419
    assert counts["new_buy"] == 80
    assert counts["trim"] == 29
    assert counts["topup"] == 7
    assert "crumb_sweep" not in counts or counts.get("crumb_sweep", 0) >= 0

    bonds = rd03.analyze_bond_etfs(FIXTURE)
    assert set(bonds["invvol_by_symbol"]) == {"TLT", "LQD", "HYG"}
    for stats in bonds["invvol_by_symbol"].values():
        assert stats["max_invvol_mult"] >= stats["min_invvol_mult"] >= 1.0
    # The multiplier drove low-vol bond ETFs to the $5,000 cap.
    assert bonds["notional_by_symbol"]["HYG"]["max_sized"] == pytest.approx(5000.0)
    assert bonds["invvol_by_symbol"]["HYG"]["max_invvol_mult"] == pytest.approx(3.0)

    book = bonds["sizing_log_mark"]["worst"]
    ledger = bonds["trade_ledger_mark"]["worst"]
    hold = bonds["hold_through_scenario"]["worst"]
    assert book is not None and ledger is not None and hold is not None
    assert book["unrealised_usd"] < 0
    assert ledger["unrealised_usd"] < 0
    assert hold["unrealised_usd"] < book["unrealised_usd"]
    # Realised bond PnL is small: TLT recovered after re-entry.
    realised = bonds["trade_ledger_mark"]["realised_pnl_by_symbol"]
    assert realised["TLT"] > 0
    assert realised["SHY"] == pytest.approx(-6.77)  # cash-proxy sleeve, not margin
    assert bonds["trade_ledger_mark"]["realised_pnl_total"] == pytest.approx(-3.32, abs=0.01)


def test_analysis_is_deterministic() -> None:
    """Seeded bootstrap: two runs of the same fixture must agree exactly."""
    first = rd03.report_payload(FIXTURE)
    second = rd03.report_payload(FIXTURE)
    for horizon in ("1", "5", "20"):
        assert first["primary"]["aligned_net"][horizon] == second["primary"][
            "aligned_net"
        ][horizon]
    assert first["gardener"]["summary"] == second["gardener"]["summary"]
    assert first["bonds"]["sizing_log_mark"]["worst"] == second["bonds"][
        "sizing_log_mark"
    ]["worst"]


def test_confidence_buckets_are_pre_registered() -> None:
    """Buckets are fixed in code so they cannot be chosen after seeing results."""
    buckets = rd03.confidence_buckets(
        rd03.evaluate_dataset(FIXTURE, rd03.DATASET_CACHED), horizon=1
    )
    assert {"0.55", "0.60", "0.62-0.65", "0.70", "missing"} <= set(buckets)
    assert sum(stats["n"] for stats in buckets.values()) == 42
    # Mode of the stated confidence is 0.60, and the label stays honest.
    assert buckets["0.60"]["n"] == 18
    assert buckets["0.60"]["label"] == rd03.LABEL_NOT_SIGNIFICANT

    # The report must carry BOTH the pre-cost and net calibration columns, so the
    # caveat cannot be blamed on the cost model.
    payload = rd03.report_payload(FIXTURE)
    assert set(payload["confidence_excess"]["1"]) == set(payload["confidence"]["1"])
    for bucket, stats in payload["confidence_excess"]["1"].items():
        assert f"{stats['mean'] * 1e4:.1f}" in REPORT.replace("\u2212", "-")
    assert "mean aligned **excess** bps (pre-cost)" in REPORT
