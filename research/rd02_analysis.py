"""RD-02: execution-cost comparison across venues at OUR order sizes.

What this module is for
-----------------------
``specs/WAVE-2-stop-bleed-and-replay.md`` SPEC-W2-10 asks "is Alpaca crypto too
expensive, what is the cheapest credible crypto route, and which markets deserve
a Wave 6 track?" and requires the answer to be *recomputable*:

    Every row in ``research/rd02_cost_table.json`` must carry the measured
    inputs, and a deterministic function must recompute the cost at $5, $100 and
    $5,000 from those inputs and check that the recommendation in
    ``artifacts/research/RD-02-venue-costs.md`` is consistent with it.

So this module is the single recomputation path for the table:

1. :func:`validate_cost_table` -- schema/vocabulary checks (dated sources, finite
   numbers, all three sizes, explicit verification status).
2. :func:`recompute_table` / :func:`size_cost_bps` / :func:`size_cost_usd` -- the
   SPEC-W2-07 additive formula, re-derived from each row's per-side inputs via
   :func:`src.edge.all_in_round_trip_cost_bps` (the same function the live hurdle
   and ``src.replay.CostModel`` use, so research and production cannot drift).
3. :func:`render_ranking_block` -- the ranking the report must contain verbatim,
   so text and numbers cannot disagree silently.
4. :func:`check_recommendation_consistency` -- parses the report and returns a
   pass/fail per claim.

Units, stated once
------------------
* ``spread_bps`` is the FULL quoted bid/ask cost of a round trip (paid once).
* ``slippage_bps`` / ``commission_bps`` / ``venue_fee_bps`` are PER SIDE.
* ``round_trip_cost_bps_by_size`` is trade-only (no holding carry). Perp funding
  and crypto churn are separate ``carry``/``churn`` blocks in the row because
  they scale with holding time, not with the fill.
* ``ai_cost_per_decision_usd`` is a fixed dollar amount per DECISION; it is added
  after the bps term so a $5 order shows the fixed cost dominating (SPEC-W2-07).
* Perp funding is quoted by the venue **per 8 hours**. Every hourly/daily/APR
  figure in the table and the report is derived from that one rate by
  :func:`funding_conversion` (0.01 % per 8h = 1 bp/8h = 0.125 bps/hour =
  3.0 bps/day = 10.95 % simple APR) -- never re-typed by hand.

Nothing here fetches a quote. The measured inputs are snapshotted in
``research/rd02_cost_table.json`` with the capture timestamp, endpoint and values
so the tests are offline and the numbers stay auditable.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Iterable, Mapping

from src.edge import all_in_round_trip_cost_bps
from src.replay import CostModel

RESEARCH_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = RESEARCH_DIR.parent
TABLE_PATH = RESEARCH_DIR / "rd02_cost_table.json"
REPORT_PATH = PROJECT_ROOT / "artifacts" / "research" / "RD-02-venue-costs.md"

SIZES: tuple[str, ...] = ("$5", "$100", "$5000")
SIZE_USD: dict[str, float] = {"$5": 5.0, "$100": 100.0, "$5000": 5000.0}
REFERENCE_SIZE = "$100"

#: Hyperliquid quotes funding per 8 hours; the docs also pay it hourly. Both
#: conversions below are exact ratios, not conventions that can drift.
FUNDING_INTERVAL_HOURS = 8.0
HOURS_PER_DAY = 24.0
DAYS_PER_YEAR = 365.0

RANKING_START = "<!-- RD02:RANKING -->"
RANKING_END = "<!-- /RD02:RANKING -->"

REQUIRED_ROW_FIELDS: tuple[str, ...] = (
    "venue",
    "instrument",
    "date_checked",
    "source",
    "fee_bps",
    "spread_bps",
    "slippage_bps",
    "round_trip_cost_bps_by_size",
    "round_trip_cost_usd_by_size",
    "break_even_edge_bps",
    "min_notional_usd",
    "constraints",
    "verification_status",
)

KNOWN_VERIFICATION_STATUSES: frozenset[str] = frozenset(
    {
        "verified_schedule_and_quotes",
        "verified_fee_and_book",
        "verified_fee_schedule_and_book",
        "schedule_documented_live_book_unverified",
        "unverified",
    }
)

#: Venues that compete for the *crypto* route decision (RD-02 question (b)).
CRYPTO_VENUES: frozenset[str] = frozenset({"alpaca_crypto_spot", "hyperliquid_perps"})

#: Venues whose row is explicitly a *lower bound* because one measured input is
#: missing (Hyperliquid's book depth: its /info endpoint is POST-only and the
#: analysis host has no public read access). A lower bound may never be presented
#: as a verified all-in cost; the report must say so and give the sensitivity.
LOWER_BOUND_NOTE = "lower bound: unverified input"


class CostTableError(ValueError):
    """The cost table violates its own contract (schema or arithmetic)."""


#: The one spread convention shared with ``src/edge.py``: a full quoted spread
#: in bps measured against the mid, not against the ask (or the bid).
BPS_PER_UNIT = 10_000.0


def midpoint_spread_bps(bid: float, ask: float) -> float:
    """Full quoted spread in bps using the shared ``src.edge`` midpoint formula.

    ``src.edge.evaluate_net_edge`` computes::

        mid = (bid + ask) / 2.0
        spread_bps = (ask - bid) / mid * 1e4

    (``src/edge.py:404-405``). RD-02's Polymarket rows previously divided by the
    ask instead, understating the spread (526.316 bps instead of 540.540541 for
    bid 0.18 / ask 0.19). This function is the one derivation the table and the
    regression test use; no row may store a differently-derived spread.
    """
    bid_value = float(bid)
    ask_value = float(ask)
    if not math.isfinite(bid_value) or not math.isfinite(ask_value):
        raise ValueError(f"bid/ask must be finite, got {bid!r}/{ask!r}")
    if bid_value <= 0.0 or ask_value <= 0.0:
        raise ValueError(f"bid/ask must be positive, got {bid!r}/{ask!r}")
    if ask_value < bid_value:
        raise ValueError(f"ask {ask_value!r} is below bid {bid_value!r} (crossed book)")
    mid = (bid_value + ask_value) / 2.0
    return (ask_value - bid_value) / mid * BPS_PER_UNIT


#: Field pairs that may carry a captured quote, in row or ``evidence`` scope.
_QUOTE_FIELD_PAIRS: tuple[tuple[str, str], ...] = (
    ("captured_bid", "captured_ask"),
    ("best_bid", "best_ask"),
    ("quote_bid", "quote_ask"),
    ("bid", "ask"),
)


def captured_quote(row: Mapping[str, Any]) -> tuple[float, float] | None:
    """The raw ``(bid, ask)`` recorded for a row, or ``None`` when absent.

    Only a genuine two-sided quote counts. A row that records a spread median or
    a per-ticker bps sample has no single raw quote and is skipped.
    """
    scopes: list[Mapping[str, Any]] = [row]
    evidence = row.get("evidence")
    if isinstance(evidence, Mapping):
        scopes.append(evidence)
    for scope in scopes:
        for bid_field, ask_field in _QUOTE_FIELD_PAIRS:
            if bid_field in scope and ask_field in scope:
                bid = scope.get(bid_field)
                ask = scope.get(ask_field)
                if _is_finite_number(bid) and _is_finite_number(ask):
                    return float(bid), float(ask)
    return None


def quote_spread_mismatches(
    table: Mapping[str, Any], tolerance: float = 1e-6
) -> tuple[str, ...]:
    """Every recorded raw quote must reproduce the stored ``spread_bps`` by mid.

    This is the source-derivation gate the earlier suite lacked: recomputing the
    cost from ``cost_model.by_size[*].spread_bps`` only proves internal
    arithmetic, not that the spread was derived from the captured quote with the
    SAME convention ``src.edge`` uses.
    """
    problems: list[str] = []
    for row in table.get("rows", ()):  # type: ignore[union-attr]
        if not isinstance(row, Mapping):
            continue
        quote = captured_quote(row)
        if quote is None:
            continue
        venue = str(row.get("venue"))
        bid, ask = quote
        try:
            derived = round(midpoint_spread_bps(bid, ask), 6)
        except ValueError as exc:
            problems.append(f"{venue}: captured quote is invalid: {exc}")
            continue
        stored = row.get("spread_bps")
        if not _is_finite_number(stored):
            problems.append(f"{venue}: spread_bps missing/not finite")
            continue
        if abs(float(stored) - derived) > tolerance:
            problems.append(
                f"{venue}: stored spread_bps {float(stored)} != midpoint-derived "
                f"{derived} from captured bid {bid} / ask {ask} "
                "((ask - bid) / ((ask + bid) / 2) * 1e4)"
            )
        # The per-size cost inputs must carry the SAME captured spread; a
        # partial update that fixes only the row field would silently keep
        # recomputing costs from the stale ask-relative number.
        model = row.get("cost_model")
        by_size = model.get("by_size") if isinstance(model, Mapping) else None
        if isinstance(by_size, Mapping):
            for size in SIZES:
                inputs = by_size.get(size)
                if not isinstance(inputs, Mapping) or "spread_bps" not in inputs:
                    continue
                size_spread = inputs.get("spread_bps")
                if not _is_finite_number(size_spread) or abs(
                    float(size_spread) - float(stored)
                ) > tolerance:
                    problems.append(
                        f"{venue} {size}: cost_model spread_bps {size_spread} "
                        f"!= row spread_bps {float(stored)}"
                    )
    return tuple(problems)


# ---------------------------------------------------------------------------
# Loading / validation
# ---------------------------------------------------------------------------


def load_cost_table(path: str | Path | None = None) -> dict:
    """Load the cost table JSON (default: the checked-in research artifact)."""
    table_path = Path(path) if path is not None else TABLE_PATH
    with open(table_path, "r", encoding="utf-8") as fh:
        table = json.load(fh)
    if not isinstance(table, dict) or "rows" not in table:
        raise CostTableError(f"{table_path} is not an RD-02 cost table (no 'rows').")
    return table


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _is_iso_date(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) is not None


def validate_cost_table(table: Mapping[str, Any]) -> tuple[str, ...]:
    """Return every schema violation found (empty tuple == valid).

    Reported instead of raised so tests can print the whole diff at once. The
    checks are deliberately about *contract*, not about specific numbers: a
    future re-measurement must be able to change the values without editing this
    module, but it may not drop a dated source, a size, or a verdict.
    """
    problems: list[str] = []

    formula = table.get("cost_formula")
    if not isinstance(formula, Mapping) or "expression" not in formula:
        problems.append("cost_formula.expression missing (the formula must be stated in-band)")
    for size in SIZES:
        if size not in (table.get("sizes") or ()):
            problems.append(f"top-level sizes missing {size!r}")
    if table.get("reference_size") != REFERENCE_SIZE:
        problems.append(f"reference_size must be {REFERENCE_SIZE!r}")

    rows = table.get("rows")
    if not isinstance(rows, list) or not rows:
        return tuple(problems + ["rows must be a non-empty list"])

    seen_venues: set[str] = set()
    for index, row in enumerate(rows):
        label = row.get("venue") if isinstance(row, Mapping) else f"rows[{index}]"
        if not isinstance(row, Mapping):
            problems.append(f"rows[{index}] is not an object")
            continue
        for field in REQUIRED_ROW_FIELDS:
            if field not in row:
                problems.append(f"{label}: missing required field {field!r}")

        for field in ("venue", "instrument", "source", "constraints", "verification_status"):
            value = row.get(field)
            if not isinstance(value, str) or not value.strip():
                problems.append(f"{label}: {field} must be a non-empty string")

        if row.get("venue") in seen_venues:
            problems.append(f"{label}: duplicate venue")
        seen_venues.add(str(row.get("venue")))

        if not _is_iso_date(row.get("date_checked")):
            problems.append(f"{label}: date_checked must be an ISO date (YYYY-MM-DD)")
        if row.get("verification_status") not in KNOWN_VERIFICATION_STATUSES:
            problems.append(
                f"{label}: unknown verification_status {row.get('verification_status')!r}"
            )

        for field in ("spread_bps", "slippage_bps", "break_even_edge_bps", "min_notional_usd"):
            value = row.get(field)
            if not _is_finite_number(value) or float(value) < 0.0:
                problems.append(f"{label}: {field} must be a finite non-negative number")

        fee = row.get("fee_bps")
        if not isinstance(fee, Mapping):
            problems.append(f"{label}: fee_bps must be an object with one-way and round-trip bps")
        else:
            for field in ("one_way_maker", "one_way_taker", "round_trip_maker_maker", "round_trip_taker_taker"):
                value = fee.get(field)
                if not _is_finite_number(value) or float(value) < 0.0:
                    problems.append(f"{label}: fee_bps.{field} must be finite and >= 0")
            if not isinstance(fee.get("basis"), str) or not str(fee.get("basis")).strip():
                problems.append(f"{label}: fee_bps.basis (documented source note) is required")

        for field in ("round_trip_cost_bps_by_size", "round_trip_cost_usd_by_size"):
            block = row.get(field)
            if not isinstance(block, Mapping):
                problems.append(f"{label}: {field} must be an object keyed by {SIZES}")
                continue
            for size in SIZES:
                value = block.get(size)
                if not _is_finite_number(value) or float(value) < 0.0:
                    problems.append(f"{label}: {field}[{size}] must be finite and >= 0")

        model = row.get("cost_model")
        if not isinstance(model, Mapping) or not isinstance(model.get("by_size"), Mapping):
            problems.append(f"{label}: cost_model.by_size is required for recomputation")
            continue
        for size in SIZES:
            inputs = model["by_size"].get(size)
            if not isinstance(inputs, Mapping):
                problems.append(f"{label}: cost_model.by_size[{size}] missing")
                continue
            for field in ("spread_bps", "slippage_bps_per_side"):
                value = inputs.get(field)
                if not _is_finite_number(value) or float(value) < 0.0:
                    problems.append(f"{label}: cost_model.by_size[{size}].{field} invalid")
        for field in ("commission_bps_per_side", "venue_fee_bps_per_side", "safety_margin_bps"):
            value = model.get(field)
            if not _is_finite_number(value) or float(value) < 0.0:
                problems.append(f"{label}: cost_model.{field} invalid")

        audited = row.get("audited_venue_cost_bps_by_size")
        if audited is not None and not isinstance(audited, Mapping):
            problems.append(f"{label}: audited_venue_cost_bps_by_size must be an object when present")

        # A per-day carry row must keep the venue's 8-hour funding source rate:
        # without it the hourly/daily/APR/break-even derivation has no anchor.
        carry = row.get("carry")
        if isinstance(carry, Mapping) and "funding_arb_break_even_days" in carry:
            evidence = row.get("evidence")
            if not isinstance(evidence, Mapping) or not _is_finite_number(
                evidence.get("funding_interest_component_bps_per_8h")
            ):
                problems.append(
                    f"{label}: carry row missing evidence.funding_interest_component_bps_per_8h"
                )

    return tuple(problems)


def assert_valid(table: Mapping[str, Any]) -> None:
    """Raise :class:`CostTableError` with every problem listed."""
    problems = validate_cost_table(table)
    if problems:
        raise CostTableError("RD-02 cost table invalid:\n" + "\n".join(f"  - {p}" for p in problems))


# ---------------------------------------------------------------------------
# Deterministic cost-at-size recomputation (SPEC-W2-07 formula)
# ---------------------------------------------------------------------------


def size_notional(size: str) -> float:
    """USD notional for a size key (``"$5"`` -> 5.0)."""
    if size not in SIZE_USD:
        raise KeyError(f"unknown size {size!r}; expected one of {SIZES}")
    return SIZE_USD[size]


def size_cost_bps(row: Mapping[str, Any], size: str) -> float:
    """Recompute round-trip cost in bps at ``size`` from the row's inputs.

    The arithmetic is *not* copied from the stored value: it is rebuilt through
    :func:`src.edge.all_in_round_trip_cost_bps`, which is the one implementation
    the live net-edge hurdle and ``src.replay.CostModel.round_trip_bps`` share.
    """
    # Validate the size key even though the arithmetic only needs its inputs.
    size_notional(size)
    model = row["cost_model"]
    inputs = model["by_size"][size]
    bps = all_in_round_trip_cost_bps(
        spread_bps=float(inputs["spread_bps"]),
        commission_bps_per_side=float(model["commission_bps_per_side"]),
        slippage_bps_per_side=float(inputs["slippage_bps_per_side"]),
        safety_margin_bps=float(model["safety_margin_bps"]),
        venue_fee_bps_per_side=float(model["venue_fee_bps_per_side"]),
    )
    # Carry is charged per day held, not per fill; the trade-only table sets it
    # to zero and the report shows the holding-cost table separately.
    hold_bps_per_day = float(row.get("hold_bps_per_day", 0.0) or 0.0)
    holding_days = float(model.get("holding_days", 0.0) or 0.0)
    return round(bps + hold_bps_per_day * holding_days, 6)


def funding_conversion(bps_per_8h: float) -> dict[str, float]:
    """Derive hourly, daily and simple-APR funding from the 8-hour rate.

    ``0.01 % per 8h`` is ``1 bp per 8h``, i.e. ``1/8 = 0.125 bps/hour``,
    ``0.125 * 24 = 3.0 bps/day`` and ``3.0 * 365 / 100 = 10.95 %`` simple APR.
    The first draft of RD-02 recorded ``1.25 bps/hour`` / ``30 bps/day`` /
    ``11.6 % APR`` and a ``0.37``-day break-even -- a 10x error -- so this
    function is now the single derivation and :func:`recompute_mismatches`
    rejects any stored funding field that disagrees with it.
    """
    rate = float(bps_per_8h)
    if not math.isfinite(rate) or rate < 0.0:
        raise ValueError(f"bps_per_8h must be finite and >= 0, got {bps_per_8h!r}")
    bps_per_hour = rate / FUNDING_INTERVAL_HOURS
    bps_per_day = bps_per_hour * HOURS_PER_DAY
    simple_apr_pct = bps_per_day * DAYS_PER_YEAR / 100.0
    return {
        "bps_per_8h": round(rate, 12),
        "bps_per_hour": round(bps_per_hour, 12),
        "bps_per_day": round(bps_per_day, 12),
        "simple_apr_pct": round(simple_apr_pct, 12),
    }


def funding_break_even_days(round_trip_bps: float, bps_per_day: float) -> float:
    """Days of per-day carry needed to clear a ``round_trip_bps`` entry cost.

    ``11.0 bps / 3.0 bps/day = 3.67 days`` for the measured Hyperliquid
    maker/maker funding-arb round trip at the zero-premium interest baseline.
    """
    cost = float(round_trip_bps)
    carry = float(bps_per_day)
    if not math.isfinite(cost) or cost < 0.0:
        raise ValueError(f"round_trip_bps must be finite and >= 0, got {round_trip_bps!r}")
    if not math.isfinite(carry) or carry <= 0.0:
        raise ValueError(f"bps_per_day must be finite and > 0, got {bps_per_day!r}")
    return round(cost / carry, 6)


def funding_mismatches(table: Mapping[str, Any], tolerance: float = 1e-6) -> tuple[str, ...]:
    """Return stored-vs-derived funding inconsistencies for every carry row."""
    problems: list[str] = []
    for row in table["rows"]:
        evidence = row.get("evidence")
        if not isinstance(evidence, Mapping):
            continue
        if "funding_interest_component_bps_per_8h" not in evidence:
            continue
        venue = str(row.get("venue"))
        derived = funding_conversion(float(evidence["funding_interest_component_bps_per_8h"]))
        stored_fields = {
            "funding_interest_component_bps_per_hour": "bps_per_hour",
            "funding_interest_component_bps_per_day": "bps_per_day",
            "funding_interest_apr_pct": "simple_apr_pct",
        }
        for stored, key in stored_fields.items():
            value = evidence.get(stored)
            if not _is_finite_number(value):
                problems.append(f"{venue}: evidence.{stored} missing/not finite")
                continue
            if abs(float(value) - derived[key]) > tolerance:
                problems.append(
                    f"{venue}: evidence.{stored} {float(value)} != derived {derived[key]} "
                    f"from {derived['bps_per_8h']} bps/8h"
                )

        carry = row.get("carry")
        if not isinstance(carry, Mapping):
            continue
        for field in ("hold_bps_per_day_long_cost", "hold_bps_per_day_short_income"):
            value = carry.get(field)
            if not _is_finite_number(value) or abs(float(value) - derived["bps_per_day"]) > tolerance:
                problems.append(
                    f"{venue}: carry.{field} {value} != derived {derived['bps_per_day']} bps/day"
                )
        row_hold = row.get("hold_bps_per_day")
        if not _is_finite_number(row_hold) or abs(float(row_hold) - derived["bps_per_day"]) > tolerance:
            problems.append(
                f"{venue}: hold_bps_per_day {row_hold} != derived {derived['bps_per_day']} bps/day"
            )
        round_trip = carry.get("funding_arb_round_trip_bps")
        break_even = carry.get("funding_arb_break_even_days")
        if _is_finite_number(round_trip):
            expected_days = funding_break_even_days(float(round_trip), derived["bps_per_day"])
            if not _is_finite_number(break_even) or abs(float(break_even) - expected_days) > 1e-3:
                problems.append(
                    f"{venue}: carry.funding_arb_break_even_days {break_even} != "
                    f"{expected_days} (round_trip / bps_per_day)"
                )
    return tuple(problems)


def size_cost_usd(row: Mapping[str, Any], size: str) -> float:
    """Recompute round-trip cost in USD at ``size`` (bps term + fixed AI cost)."""
    notional = size_notional(size)
    bps = size_cost_bps(row, size)
    ai_cost = float(row["cost_model"].get("ai_cost_per_decision_usd", 0.0) or 0.0)
    return round(bps * notional / 1e4 + ai_cost, 6)


def venue_cost_bps(row: Mapping[str, Any], size: str) -> float:
    """Venue costs only (fees + spread + slippage), excluding the safety margin.

    The safety margin is a decision buffer, not a fee (SPEC-W2-07), so a fair
    cross-venue comparison is quoted both ways: all-in live hurdle and raw venue
    cost. This helper is the raw one.
    """
    model = row["cost_model"]
    inputs = model["by_size"][size]
    return round(
        all_in_round_trip_cost_bps(
            spread_bps=float(inputs["spread_bps"]),
            commission_bps_per_side=float(model["commission_bps_per_side"]),
            slippage_bps_per_side=float(inputs["slippage_bps_per_side"]),
            safety_margin_bps=0.0,
            venue_fee_bps_per_side=float(model["venue_fee_bps_per_side"]),
        ),
        6,
    )


def hidden_cost_bps(row: Mapping[str, Any], holding_days: float, size: str = REFERENCE_SIZE) -> float:
    """Trade cost at ``size`` PLUS the row's per-day carry for ``holding_days``.

    Perp funding and crypto churn do not show up in a fill-based table, but they
    decide whether a route is viable. Positive means cost.
    """
    if holding_days < 0:
        raise ValueError("holding_days must be >= 0")
    per_day = float(row.get("hold_bps_per_day", 0.0) or 0.0)
    return round(size_cost_bps(row, size) + per_day * float(holding_days), 6)


def recompute_table(table: Mapping[str, Any]) -> dict[str, dict[str, dict[str, float]]]:
    """Recompute every row/size: stored vs derived bps and USD."""
    out: dict[str, dict[str, dict[str, float]]] = {}
    for row in table["rows"]:
        venue = str(row["venue"])
        out[venue] = {}
        for size in SIZES:
            out[venue][size] = {
                "stored_bps": float(row["round_trip_cost_bps_by_size"][size]),
                "computed_bps": size_cost_bps(row, size),
                "stored_usd": float(row["round_trip_cost_usd_by_size"][size]),
                "computed_usd": size_cost_usd(row, size),
                "venue_only_bps": venue_cost_bps(row, size),
            }
    return out


def recompute_mismatches(table: Mapping[str, Any], tolerance: float = 1e-6) -> tuple[str, ...]:
    """Return human-readable mismatches between stored and recomputed costs.

    Covers four independent promises: stored bps, stored USD, the
    ``break_even_edge_bps`` field equalling the reference-size bps (that field is
    what the report quotes, so a stale value would misstate the hurdle), and the
    per-8h funding conversions/carry in every row that declares them.
    """
    problems: list[str] = []
    for row in table["rows"]:
        venue = str(row["venue"])
        for size in SIZES:
            stored_bps = float(row["round_trip_cost_bps_by_size"][size])
            computed_bps = size_cost_bps(row, size)
            if abs(stored_bps - computed_bps) > tolerance:
                problems.append(
                    f"{venue} {size}: stored {stored_bps} bps != recomputed {computed_bps} bps"
                )
            stored_usd = float(row["round_trip_cost_usd_by_size"][size])
            computed_usd = size_cost_usd(row, size)
            if abs(stored_usd - computed_usd) > tolerance:
                problems.append(
                    f"{venue} {size}: stored ${stored_usd} != recomputed ${computed_usd}"
                )
        break_even = float(row["break_even_edge_bps"])
        reference = size_cost_bps(row, REFERENCE_SIZE)
        if abs(break_even - reference) > tolerance:
            problems.append(
                f"{venue}: break_even_edge_bps {break_even} != recomputed {reference} "
                f"at reference size {REFERENCE_SIZE}"
            )
    # Funding conversions are part of the same "stored numbers must equal the
    # derivation" promise: a 10x bps/day error is exactly what this catches.
    problems.extend(funding_mismatches(table, tolerance=tolerance))
    # So is the spread: every raw captured quote must reproduce the stored bps
    # through the shared midpoint formula (never ask- or bid-relative).
    problems.extend(quote_spread_mismatches(table, tolerance=tolerance))
    return tuple(problems)


# ---------------------------------------------------------------------------
# Ranking / recommendation evidence
# ---------------------------------------------------------------------------


def row_by_venue(table: Mapping[str, Any], venue: str) -> dict:
    for row in table["rows"]:
        if row["venue"] == venue:
            return row
    raise KeyError(f"venue {venue!r} not in table")


def ranking(table: Mapping[str, Any], size: str = REFERENCE_SIZE) -> list[dict]:
    """Rows ordered by recomputed all-in cost at ``size`` (cheapest first).

    ``lower_bound`` rows are ranked by their derived number but flagged, because
    a missing measured input makes them optimistically cheap by construction.
    """
    ranked = [
        {
            "venue": str(row["venue"]),
            "bps": size_cost_bps(row, size),
            "venue_only_bps": venue_cost_bps(row, size),
            "lower_bound": bool(row.get("lower_bound", False)),
            "verification_status": str(row["verification_status"]),
        }
        for row in table["rows"]
    ]
    ranked.sort(key=lambda item: (item["bps"], item["venue"]))
    return ranked


def cheapest_crypto_route(table: Mapping[str, Any], size: str = REFERENCE_SIZE) -> dict:
    """Cheapest crypto route by recomputed break-even bps, with its runner-up."""
    routes = [row for row in table["rows"] if row["venue"] in CRYPTO_VENUES]
    if not routes:
        raise CostTableError("no crypto venue rows present")
    ranked = sorted(routes, key=lambda row: size_cost_bps(row, size))
    cheapest = ranked[0]
    runner_up = ranked[1] if len(ranked) > 1 else None
    headroom = None
    if runner_up is not None:
        headroom = round(
            size_cost_bps(runner_up, size) - size_cost_bps(cheapest, size), 6
        )
    return {
        "venue": str(cheapest["venue"]),
        "break_even_edge_bps": size_cost_bps(cheapest, size),
        "lower_bound": bool(cheapest.get("lower_bound", False)),
        "runner_up": None
        if runner_up is None
        else {
            "venue": str(runner_up["venue"]),
            "break_even_edge_bps": size_cost_bps(runner_up, size),
        },
        "additive_cost_headroom_bps": headroom,
        "size": size,
    }


def outcome_answers(table: Mapping[str, Any]) -> dict:
    """The three owner questions, answered from the table (single source)."""
    alpaca_crypto = row_by_venue(table, "alpaca_crypto_spot")
    cheapest = cheapest_crypto_route(table)
    pm_geo = row_by_venue(table, "polymarket_clob_geopolitics")
    pm_fee = row_by_venue(table, "polymarket_clob_fee_bearing")
    alpaca_crypto_bps = size_cost_bps(alpaca_crypto, REFERENCE_SIZE)
    return {
        "alpaca_crypto_all_in_bps": alpaca_crypto_bps,
        "alpaca_crypto_round_trip_fee_bps": float(
            alpaca_crypto["fee_bps"]["round_trip_taker_taker"]
        ),
        "alpaca_crypto_break_even_bps": float(alpaca_crypto["break_even_edge_bps"]),
        "cheapest_crypto_venue": cheapest["venue"],
        "cheapest_crypto_break_even_bps": cheapest["break_even_edge_bps"],
        "cheapest_crypto_is_lower_bound": cheapest["lower_bound"],
        "crypto_headroom_bps": cheapest["additive_cost_headroom_bps"],
        "polymarket_geopolitics_bps": size_cost_bps(pm_geo, REFERENCE_SIZE),
        "polymarket_fee_bearing_bps": size_cost_bps(pm_fee, REFERENCE_SIZE),
        "equities_bps": size_cost_bps(row_by_venue(table, "alpaca_equities"), REFERENCE_SIZE),
    }


def render_comparison_table(table: Mapping[str, Any]) -> str:
    """Markdown comparison table: all-in bps and USD at all three sizes."""
    header = (
        "| venue | instrument | all-in $5 | all-in $100 | all-in $5,000 | "
        "$5 cost | $100 cost | $5,000 cost | break-even (bps @ $100) | verification |\n"
        "|---|---|---|---|---|---|---|---|---|---|\n"
    )
    lines = []
    for row in table["rows"]:
        bps = " | ".join(f"{size_cost_bps(row, size):.2f}" for size in SIZES)
        usd = " | ".join(f"${size_cost_usd(row, size):.4f}" for size in SIZES)
        flag = " (lower bound)" if row.get("lower_bound") else ""
        lines.append(
            f"| {row['venue']} | {row['instrument']} | {bps} | {usd} | "
            f"{float(row['break_even_edge_bps']):.2f}{flag} | {row['verification_status']} |"
        )
    return header + "\n".join(lines) + "\n"


def render_venue_cost_table(table: Mapping[str, Any]) -> str:
    """Markdown table of venue costs only (safety margin excluded)."""
    header = "| venue | venue cost $5 | venue cost $100 | venue cost $5,000 |\n|---|---|---|---|\n"
    lines = [
        f"| {row['venue']} | " + " | ".join(f"{venue_cost_bps(row, size):.2f}" for size in SIZES) + " |"
        for row in table["rows"]
    ]
    return header + "\n".join(lines) + "\n"


def render_ranking_block(table: Mapping[str, Any], size: str = REFERENCE_SIZE) -> str:
    """The exact ranking the report must quote (machine-checkable)."""
    lines = [
        RANKING_START,
        "",
        f"| rank | venue | all-in bps at {size} | lower bound | verification |",
        "|---|---|---|---|---|",
    ]
    for index, item in enumerate(ranking(table, size), start=1):
        lines.append(
            f"| {index} | {item['venue']} | {item['bps']:.3f} | "
            f"{'yes' if item['lower_bound'] else 'no'} | {item['verification_status']} |"
        )
    lines.extend(["", RANKING_END, ""])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Report consistency check
# ---------------------------------------------------------------------------


def parse_ranking_block(report_text: str, size: str = REFERENCE_SIZE) -> list[tuple[str, float, bool]]:
    """Parse the ``RD02:RANKING`` block out of a report (rank order preserved)."""
    if RANKING_START not in report_text or RANKING_END not in report_text:
        raise CostTableError("report is missing the RD02:RANKING block")
    block = report_text.split(RANKING_START, 1)[1].split(RANKING_END, 1)[0]
    parsed: list[tuple[str, float, bool]] = []
    for line in block.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 5 or not cells[0].isdigit():
            continue
        venue = cells[1]
        bps = float(cells[2])
        lower_bound = cells[3].lower() == "yes"
        parsed.append((venue, bps, lower_bound))
    if not parsed:
        raise CostTableError(f"report ranking block has no rows for size {size}")
    return parsed


def check_recommendation_consistency(
    table: Mapping[str, Any], report_text: str, size: str = REFERENCE_SIZE
) -> dict[str, bool]:
    """Verify the report's claims against the recomputed table.

    Each check is independent so a failing report names exactly one broken
    claim instead of a generic "mismatch".
    """
    answers = outcome_answers(table)
    checks: dict[str, bool] = {}

    # 1. The report's ranking block must match recomputation exactly (order,
    #    bps to 3dp, and lower-bound flag).
    expected = [(item["venue"], round(item["bps"], 3), item["lower_bound"]) for item in ranking(table, size)]
    try:
        parsed = [(venue, round(bps, 3), flag) for venue, bps, flag in parse_ranking_block(report_text, size)]
    except CostTableError:
        parsed = []
    checks["ranking_block_matches_recomputation"] = parsed == expected

    # 2. Every venue's break-even must be quoted in the prose.
    for row in table["rows"]:
        checks[f"break_even_quoted:{row['venue']}"] = f"{float(row['break_even_edge_bps']):.2f}" in report_text

    # 3. Question (b): the cheapest crypto route must be named with its number.
    checks["cheapest_crypto_route_named"] = (
        answers["cheapest_crypto_venue"] in report_text
        and f"{answers['cheapest_crypto_break_even_bps']:.2f}" in report_text
    )

    # 4. Question (a): Alpaca crypto's all-in cost must be stated.
    checks["alpaca_crypto_cost_stated"] = f"{answers['alpaca_crypto_all_in_bps']:.2f}" in report_text

    # 5. Question (c): both Wave 6 tracks must be named.
    checks["wave6_tracks_named"] = "FBOT-08" in report_text and "FBOT-09" in report_text

    # 6. Verified-vs-unverified must be explicit for every row that is a lower bound.
    lower_bounds = [row for row in table["rows"] if row.get("lower_bound")]
    checks["lower_bounds_disclosed"] = all(
        row["venue"] in report_text and LOWER_BOUND_NOTE.split(":")[0] in report_text
        for row in lower_bounds
    )
    return checks


def all_consistent(table: Mapping[str, Any], report_text: str, size: str = REFERENCE_SIZE) -> tuple[bool, dict[str, bool]]:
    """``(all_passed, checks)`` -- used by the CLI and the test suite."""
    checks = check_recommendation_consistency(table, report_text, size)
    return all(checks.values()), checks


# ---------------------------------------------------------------------------
# CostModel cross-check (same cost path as the replay / live hurdle)
# ---------------------------------------------------------------------------


def as_cost_model(row: Mapping[str, Any], size: str = REFERENCE_SIZE) -> CostModel:
    """Build the ``src.replay.CostModel`` equivalent of one row at one size.

    Why: SPEC-W2-07 invariant I3 requires the *same* cost model everywhere. If a
    venue row cannot be expressed as a ``CostModel`` (plus its per-day carry), the
    comparison is not comparable with the ablation or the live hurdle.
    """
    model = row["cost_model"]
    inputs = model["by_size"][size]
    return CostModel(
        spread_bps=float(inputs["spread_bps"]),
        commission_bps=float(model["commission_bps_per_side"]),
        slippage_bps=float(inputs["slippage_bps_per_side"]),
        venue_fee_bps=float(model["venue_fee_bps_per_side"]),
        safety_margin_bps=float(model["safety_margin_bps"]),
        ai_cost_per_decision_usd=float(model.get("ai_cost_per_decision_usd", 0.0) or 0.0),
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Iterable[str] | None = None) -> int:
    """Print the recomputation + consistency ledger; exit 1 on any mismatch."""
    import argparse

    parser = argparse.ArgumentParser(description="RD-02 cost table recomputation and check")
    parser.add_argument("--table", default=str(TABLE_PATH))
    parser.add_argument("--report", default=str(REPORT_PATH))
    parser.add_argument("--size", default=REFERENCE_SIZE, choices=list(SIZES))
    parser.add_argument("--print-markdown", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)

    table = load_cost_table(args.table)
    problems = validate_cost_table(table)
    mismatches = recompute_mismatches(table)
    print(f"rows: {len(table['rows'])}  schema problems: {len(problems)}  arithmetic mismatches: {len(mismatches)}")
    for problem in (*problems, *mismatches):
        print(f"  ! {problem}")

    if args.print_markdown:
        print(render_comparison_table(table))
        print(render_venue_cost_table(table))
        print(render_ranking_block(table, args.size))

    report_path = Path(args.report)
    if report_path.exists():
        ok, checks = all_consistent(table, report_path.read_text(encoding="utf-8"), args.size)
        for name, passed in checks.items():
            print(f"  {'PASS' if passed else 'FAIL'} {name}")
    else:
        ok = False
        print(f"  ! report not found: {report_path}")

    for name, values in recompute_table(table).items():
        print(
            f"{name:32s} " + "  ".join(f"{size}={values[size]['computed_bps']:8.2f}" for size in SIZES)
        )
    return 0 if ok and not problems and not mismatches else 1


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
