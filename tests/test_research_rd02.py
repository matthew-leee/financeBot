"""SPEC-W2-10 / RD-02: execution-cost comparison across venues.

The tests are the *evidence gate* for ``artifacts/research/RD-02-venue-costs.md``:

1. schema — every row is dated, sourced and carries all three order sizes;
2. cost-at-size — stored costs are re-derived from measured inputs through the
   single SPEC-W2-07 formula (nothing is copied from the report);
3. recommendation consistency — the ranking and break-even bps quoted in the
   report are parsed back out of the markdown and compared with recomputation.

Nothing here touches the network: the measured quotes/fees are snapshotted in
``research/rd02_cost_table.json`` together with their capture timestamp.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

import config
import research.rd02_analysis as rd02
from src.edge import all_in_round_trip_cost_bps
from src.replay import CostModel

TABLE = rd02.load_cost_table()
REPORT = rd02.REPORT_PATH.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. Schema
# ---------------------------------------------------------------------------


def test_cost_table_schema() -> None:
    """Every row has a dated source and validated fee/spread/slippage numbers."""
    problems = rd02.validate_cost_table(TABLE)
    assert problems == (), "\n".join(problems)

    venues = {row["venue"] for row in TABLE["rows"]}
    # The four venues the spec names, plus the fee-bearing Polymarket split (the
    # spec assumed "standard CLOB markets" were fee-free; the 2026-10-27 docs are
    # not, so the honest comparison needs both shapes).
    assert {
        "alpaca_equities",
        "alpaca_crypto_spot",
        "hyperliquid_perps",
        "polymarket_clob_geopolitics",
        "polymarket_clob_fee_bearing",
    } <= venues

    for row in TABLE["rows"]:
        assert row["date_checked"] == "2026-10-27"
        assert isinstance(row["source"], str) and len(row["source"]) > 40
        assert isinstance(row["constraints"], str) and row["constraints"].strip()
        for field in ("spread_bps", "slippage_bps", "break_even_edge_bps", "min_notional_usd"):
            value = row[field]
            assert isinstance(value, (int, float)) and value == value, (row["venue"], field)
            assert value >= 0.0
        assert row["fee_bps"]["one_way_taker"] >= 0.0
        assert row["fee_bps"]["round_trip_taker_taker"] >= row["fee_bps"]["one_way_taker"]
        assert row["fee_bps"]["basis"].strip()
        assert set(row["round_trip_cost_bps_by_size"]) == set(rd02.SIZES)
        assert set(row["round_trip_cost_usd_by_size"]) == set(rd02.SIZES)
        assert set(row["cost_model"]["by_size"]) == set(rd02.SIZES)

    # The table must state its own formula in-band (a reader must not have to
    # trust this module's source).
    assert "2*slippage_bps_per_side" in TABLE["cost_formula"]["expression"]
    assert TABLE["reference_size"] == "$100"


def test_schema_rejects_missing_and_non_finite() -> None:
    """A missing date or a NaN cost is a contract violation, not a warning."""
    broken = copy.deepcopy(TABLE)
    del broken["rows"][0]["date_checked"]
    broken["rows"][1]["spread_bps"] = float("nan")
    problems = rd02.validate_cost_table(broken)
    assert any("date_checked" in problem for problem in problems)
    assert any("spread_bps" in problem for problem in problems)


def test_lower_bound_rows_disclose_their_unverified_inputs() -> None:
    """Hyperliquid's book depth is unverifiable here and must say so."""
    hyperliquid = rd02.row_by_venue(TABLE, "hyperliquid_perps")
    assert hyperliquid["lower_bound"] is True
    assert "unverified" in hyperliquid["verification_status"]
    assert hyperliquid["evidence"]["unverified_fields"]
    assert hyperliquid["evidence"]["measured_from_api"] is False
    assert rd02.venue_cost_bps(hyperliquid, "$100") == pytest.approx(3.0, abs=1e-9)


# ---------------------------------------------------------------------------
# 2. Cost at size, re-derived from measured inputs
# ---------------------------------------------------------------------------


def test_cost_at_size_matches_spec_formula() -> None:
    """$5 / $100 / $5,000 recomputed from inputs == stored table == SPEC-W2-07."""
    assert rd02.recompute_mismatches(TABLE) == ()

    for row in TABLE["rows"]:
        model = row["cost_model"]
        for size in rd02.SIZES:
            inputs = model["by_size"][size]
            expected_bps = all_in_round_trip_cost_bps(
                spread_bps=inputs["spread_bps"],
                commission_bps_per_side=model["commission_bps_per_side"],
                slippage_bps_per_side=inputs["slippage_bps_per_side"],
                safety_margin_bps=model["safety_margin_bps"],
                venue_fee_bps_per_side=model["venue_fee_bps_per_side"],
            )
            assert rd02.size_cost_bps(row, size) == pytest.approx(expected_bps, abs=1e-9)

            notional = rd02.size_notional(size)
            assert row["round_trip_cost_bps_by_size"][size] == pytest.approx(
                expected_bps, abs=1e-6
            )
            assert row["round_trip_cost_usd_by_size"][size] == pytest.approx(
                expected_bps * notional / 1e4, abs=1e-6
            )

        # The quoted break-even is by definition the reference-size cost, so a
        # stale field would misstate the hurdle the report recommends against.
        assert row["break_even_edge_bps"] == pytest.approx(
            rd02.size_cost_bps(row, rd02.REFERENCE_SIZE), abs=1e-6
        )


def test_raw_captured_quote_to_spread_bps_matches_midpoint_formula() -> None:
    """Every captured bid/ask must reproduce the stored spread by the shared mid.

    Reviewer gap SPEC-W2-10: the Polymarket rows stored spreads derived as
    ``(ask - bid) / ask`` (526.316 bps for 0.18/0.19 and 306.905 bps for
    0.379/0.391), while ``src/edge.py:404-405`` defines the same spread against
    the midpoint: ``(ask - bid) / ((ask + bid) / 2) * 1e4`` (540.540541 and
    311.688312). Recomputing from the stored spread could not catch that source
    derivation, so this test starts from the RAW captured quote in the JSON.
    """
    checked: dict[str, float] = {}
    for row in TABLE["rows"]:
        quote = rd02.captured_quote(row)
        if quote is None:
            continue
        bid, ask = quote
        expected = round((ask - bid) / ((ask + bid) / 2.0) * 1e4, 6)
        assert row["spread_bps"] == pytest.approx(expected, abs=1e-6), row["venue"]
        assert rd02.midpoint_spread_bps(bid, ask) == pytest.approx(expected, abs=1e-6)
        checked[row["venue"]] = expected

    assert set(checked) == {
        "polymarket_clob_geopolitics",
        "polymarket_clob_fee_bearing",
    }
    assert checked["polymarket_clob_geopolitics"] == pytest.approx(540.540541)
    assert checked["polymarket_clob_fee_bearing"] == pytest.approx(311.688312)

    geo = rd02.row_by_venue(TABLE, "polymarket_clob_geopolitics")
    geo_bid = float(geo["evidence"]["best_bid"])
    geo_ask = float(geo["evidence"]["best_ask"])
    # The old ask-relative derivation is measurably different (and wrong).
    assert round((geo_ask - geo_bid) / geo_ask * 1e4, 6) == pytest.approx(526.315789)
    assert geo["spread_bps"] != pytest.approx(526.315789, abs=1e-6)

    fee = rd02.row_by_venue(TABLE, "polymarket_clob_fee_bearing")
    fee_bid = float(fee["evidence"]["best_bid"])
    fee_ask = float(fee["evidence"]["best_ask"])
    assert round((fee_ask - fee_bid) / fee_ask * 1e4, 6) == pytest.approx(306.905371)
    assert fee["spread_bps"] != pytest.approx(306.905371, abs=1e-6)

    # The derivation gate must bite on a hand-edited (ask-relative) spread.
    assert rd02.quote_spread_mismatches(TABLE) == ()
    broken = copy.deepcopy(TABLE)
    broken_geo = rd02.row_by_venue(broken, "polymarket_clob_geopolitics")
    broken_geo["spread_bps"] = 526.316
    assert any(
        "polymarket_clob_geopolitics" in problem
        for problem in rd02.recompute_mismatches(broken)
    )


def test_cost_at_size_matches_the_replay_cost_model() -> None:
    """RD-02's numbers must be expressible as the replay's CostModel (same path).

    SPEC-W2-07 I3: one cost model everywhere. If a venue row's inputs cannot be
    reproduced by ``CostModel``, the venue comparison is not comparable with the
    ablation or the live net-edge hurdle.
    """
    for row in TABLE["rows"]:
        for size in rd02.SIZES:
            cost_model = rd02.as_cost_model(row, size)
            assert cost_model.round_trip_bps == pytest.approx(
                rd02.size_cost_bps(row, size), abs=1e-6
            )
            assert cost_model.evidence_valid is True


def test_dollar_cost_identity_from_spec_w2_07() -> None:
    """$10 at 30 bps all-in pays exactly $0.03 (SPEC-W2-07 I4), via CostModel.

    ``total_cost_usd`` prices ONE fill leg plus the full spread (the replay pays
    commission/slippage per fill), so the identity is built from a 30 bps spread
    rather than 20 bps spread + 5 bps/side commission -- the latter is 30 bps
    round-trip but 25 bps on the single leg the helper charges.
    """
    model = CostModel(
        spread_bps=30.0,
        commission_bps=0.0,
        slippage_bps=0.0,
        venue_fee_bps=0.0,
        safety_margin_bps=0.0,
    )
    assert model.round_trip_bps == pytest.approx(30.0)
    assert model.total_cost_usd("SPY", 10.0) == pytest.approx(0.03, abs=1e-9)

    # The same 30 bps expressed as spread + per-side legs (RD-02's convention).
    split = CostModel(
        spread_bps=20.0,
        commission_bps=5.0,
        slippage_bps=0.0,
        venue_fee_bps=0.0,
        safety_margin_bps=0.0,
    )
    assert split.round_trip_bps == pytest.approx(30.0)
    assert split.total_cost_bps("SPY", 10.0) == pytest.approx(25.0)


def test_size_cost_includes_fixed_ai_cost_once() -> None:
    """A per-decision AI cost is a fixed dollar term (SPEC-W2-07), not a bps term."""
    row = copy.deepcopy(rd02.row_by_venue(TABLE, "alpaca_equities"))
    row["cost_model"]["ai_cost_per_decision_usd"] = 0.02
    bps = rd02.size_cost_bps(row, "$5")
    assert rd02.size_cost_usd(row, "$5") == pytest.approx(bps * 5.0 / 1e4 + 0.02, abs=1e-6)

    # At a $5 size the fixed cost dominates: that is the documented behaviour.
    assert rd02.size_cost_usd(row, "$5") > 2.0 * bps * 5.0 / 1e4


def test_crypto_participation_raises_cost_at_growth_size() -> None:
    """Alpaca crypto costs MORE at $5,000 because the order must be clipped."""
    row = rd02.row_by_venue(TABLE, "alpaca_crypto_spot")
    clips = row["evidence"]["fill_clips_by_size"]
    assert clips["$5"] == 1 and clips["$100"] == 1
    assert clips["$5000"] > 1
    assert rd02.size_cost_bps(row, "$5000") > rd02.size_cost_bps(row, "$100")
    assert row["evidence"]["participation_pct_by_size"]["$5000"] > config.MAX_PARTICIPATION_PCT


def test_holding_carry_is_separate_from_fill_cost() -> None:
    """Perp funding scales with holding time and must not be baked into the fill."""
    row = rd02.row_by_venue(TABLE, "hyperliquid_perps")
    assert row["carry"]["hold_bps_per_day_long_cost"] == pytest.approx(3.0)
    assert rd02.hidden_cost_bps(row, 0.0) == pytest.approx(rd02.size_cost_bps(row, "$100"))
    assert rd02.hidden_cost_bps(row, 5.0) == pytest.approx(
        rd02.size_cost_bps(row, "$100") + 5.0 * 3.0
    )
    # 8 bps fill + 3 bps/day: 11 bps for one day, 23 for five, 68 for twenty.
    assert rd02.hidden_cost_bps(row, 1.0) == pytest.approx(11.0)
    assert rd02.hidden_cost_bps(row, 20.0) == pytest.approx(68.0)


def test_funding_hourly_daily_apr_and_breakeven_consistency() -> None:
    """0.01 % per 8h is 0.125 bps/hour, 3 bps/day, 10.95 % APR, 3.67-day break-even.

    The first draft of RD-02 read ``0.01 % per 8h`` as ``1.25 bps/hour`` and then
    wrote ``30 bps/day`` alongside ``11.6 % APR`` (which annualises to 109.5 %)
    and a ``0.37``-day break-even -- a 10x error in three places at once. This
    test re-derives every conversion from the one 8-hour rate the venue quotes.
    """
    row = rd02.row_by_venue(TABLE, "hyperliquid_perps")
    evidence = row["evidence"]
    carry = row["carry"]

    bps_per_8h = float(evidence["funding_interest_component_bps_per_8h"])
    bps_per_hour = float(evidence["funding_interest_component_bps_per_hour"])
    bps_per_day = float(evidence["funding_interest_component_bps_per_day"])
    simple_apr_pct = float(evidence["funding_interest_apr_pct"])
    round_trip_bps = float(carry["funding_arb_round_trip_bps"])
    breakeven_days = float(carry["funding_arb_break_even_days"])

    # The exact conversions the artifact quotes.
    assert bps_per_8h == pytest.approx(1.0)  # 0.01 % of notional = 1 bp
    assert bps_per_8h / 8.0 == pytest.approx(bps_per_hour)
    assert bps_per_hour * 24.0 == pytest.approx(bps_per_day)
    assert bps_per_day * 365.0 / 100.0 == pytest.approx(simple_apr_pct)
    assert round_trip_bps / bps_per_day == pytest.approx(breakeven_days, abs=1e-4)
    assert bps_per_hour == pytest.approx(0.125)
    assert bps_per_day == pytest.approx(3.0)
    assert simple_apr_pct == pytest.approx(10.95)
    assert breakeven_days == pytest.approx(3.6667, abs=1e-4)

    # The helper is the single derivation and the carry block reuses it.
    derived = rd02.funding_conversion(bps_per_8h)
    assert derived["bps_per_hour"] == pytest.approx(bps_per_hour)
    assert derived["bps_per_day"] == pytest.approx(bps_per_day)
    assert derived["simple_apr_pct"] == pytest.approx(simple_apr_pct)
    assert rd02.funding_break_even_days(round_trip_bps, bps_per_day) == pytest.approx(
        breakeven_days
    )
    assert carry["hold_bps_per_day_long_cost"] == pytest.approx(bps_per_day)
    assert carry["hold_bps_per_day_short_income"] == pytest.approx(bps_per_day)
    assert row["hold_bps_per_day"] == pytest.approx(bps_per_day)
    assert rd02.funding_mismatches(TABLE) == ()
    assert rd02.recompute_mismatches(TABLE) == ()

    # A hand-edited 10x error (the original defect) cannot pass the gate.
    broken = copy.deepcopy(TABLE)
    broken_row = rd02.row_by_venue(broken, "hyperliquid_perps")
    broken_row["evidence"]["funding_interest_component_bps_per_hour"] = 1.25
    assert any(
        "bps_per_hour" in problem for problem in rd02.funding_mismatches(broken)
    )
    broken_row["evidence"]["funding_interest_component_bps_per_hour"] = 0.125
    broken_row["carry"]["funding_arb_break_even_days"] = 0.37
    assert any(
        "break_even_days" in problem for problem in rd02.funding_mismatches(broken)
    )
    broken_row["carry"]["funding_arb_break_even_days"] = 3.666667

    # Deleting the 8-hour source rate must fail schema validation, not silently
    # disable the derivation gate.
    del broken_row["evidence"]["funding_interest_component_bps_per_8h"]
    assert any(
        "funding_interest_component_bps_per_8h" in problem
        for problem in rd02.validate_cost_table(broken)
    )


def test_tampered_cost_is_detected() -> None:
    """A hand-edited table cannot slip through the recomputation gate."""
    broken = copy.deepcopy(TABLE)
    broken["rows"][0]["round_trip_cost_bps_by_size"]["$100"] += 1.0
    mismatches = rd02.recompute_mismatches(broken)
    assert any("$100" in problem for problem in mismatches)


# ---------------------------------------------------------------------------
# 3. Recommendation consistency with the report
# ---------------------------------------------------------------------------


def test_report_recommendation_is_consistent_with_measured_break_even() -> None:
    """The report's ranking/break-evens must equal the recomputed table."""
    assert REPORT.strip(), "RD-02 artifact is empty"
    ok, checks = rd02.all_consistent(TABLE, REPORT)
    failed = [name for name, passed in checks.items() if not passed]
    assert ok, f"report disagrees with the table: {failed}"

    parsed = rd02.parse_ranking_block(REPORT)
    expected = rd02.ranking(TABLE)
    assert [venue for venue, _bps, _flag in parsed] == [item["venue"] for item in expected]
    assert [round(bps, 3) for _venue, bps, _flag in parsed] == [
        round(item["bps"], 3) for item in expected
    ]

    # The cheapest crypto route must be named *with its number*, otherwise the
    # recommendation cannot be checked by a reader.
    cheapest = rd02.cheapest_crypto_route(TABLE)
    assert cheapest["venue"] == "hyperliquid_perps"
    assert cheapest["lower_bound"] is True
    assert f"{cheapest['break_even_edge_bps']:.2f}" in REPORT
    assert cheapest["venue"] in REPORT
    # … and the headroom that keeps the recommendation robust.
    assert "61.15" in REPORT

    haystack = REPORT.lower()
    assert "alpaca crypto" in haystack and "too expensive" in haystack
    assert "FBOT-08".lower() in haystack and "FBOT-09".lower() in haystack


def test_report_contains_the_generated_comparison_table() -> None:
    """Every rendered comparison row appears verbatim in the artifact."""
    rendered = rd02.render_comparison_table(TABLE)
    for line in rendered.splitlines():
        if line.startswith("| alpaca") or line.startswith("| hyperliquid") or line.startswith(
            "| polymarket"
        ):
            assert line in REPORT, f"comparison row missing/stale in report: {line}"

    venue_only = rd02.render_venue_cost_table(TABLE)
    for line in venue_only.splitlines():
        if line.startswith("| "):
            assert line in REPORT, f"venue-only row missing/stale in report: {line}"


def test_report_is_dated_and_separates_verified_from_unverified() -> None:
    """The artifact must be dated and must state what could not be verified."""
    assert "2026-10-27" in REPORT
    for status in ("verified_schedule_and_quotes", "schedule_documented_live_book_unverified"):
        assert status in REPORT
    assert "lower bound" in REPORT.lower()
    assert "not verified" in REPORT.lower()
    # No fabricated claim of a measured Hyperliquid book.
    hyperliquid = rd02.row_by_venue(TABLE, "hyperliquid_perps")
    assert hyperliquid["spread_bps"] == 0.0
    assert "NOT measured" in hyperliquid["source"]


def test_markdown_output_is_deterministic() -> None:
    """Two renders of the same table must be byte-identical (no wall clock)."""
    assert rd02.render_comparison_table(TABLE) == rd02.render_comparison_table(TABLE)
    assert rd02.render_ranking_block(TABLE) == rd02.render_ranking_block(TABLE)


def test_table_file_is_committed_next_to_the_module() -> None:
    """The artifact path is what the spec names, not a temp file."""
    assert Path(rd02.TABLE_PATH).name == "rd02_cost_table.json"
    assert Path(rd02.TABLE_PATH).parent.name == "research"
    assert json.loads(Path(rd02.TABLE_PATH).read_text())["date_checked"] == "2026-10-27"
    assert Path(rd02.REPORT_PATH).name == "RD-02-venue-costs.md"
