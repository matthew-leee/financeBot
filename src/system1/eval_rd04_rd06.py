"""Offline RD-04 / RD-06 evaluator for the capped System 1 study (SPEC-W5-04).

The evaluator is deliberately pure and deterministic.  It never opens a socket,
never reads an API key, and never touches the broker/order layer.  A separate
manual-only capture script
(``ops/run_w5_system1_eval.py``) records the labelled API exercise; this module
recomputes every metric from that snapshot.

Cost accounting is the Wave 2 replay accounting, not a new formula:
``src.edge.all_in_round_trip_cost_bps`` via ``SymbolCostModel`` (the same code
path used by the live hurdle and by research replay).  The per-symbol
spread/ATR inputs below are the measured RD-02 samples in
``research/rd02_cost_table.json``; names outside that sample fall back to the
measured eight-ticker median.  System 1 API spend is the exact ``Decimal``
reconciled by the throwaway ledger, converted to bps of the scenario notional as
``(cost_usd / notional_usd) * 10_000``.

The study is intentionally honest: the committed capture is a labelled
synthetic-corpus API exercise (``live_out_of_sample_n = 0``), so both reports
emit ``inconclusive`` until the post-deploy shadow-mode study collects at least
200 live out-of-sample decisions.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from src.edge import DEFAULT_SYMBOL_COST_MODEL
from src.system1.client import (
    SYSTEMONE_DEFAULT_MODEL,
    SYSTEMONE_ENDPOINT,
)
from src.system1.rubrics import (
    RUBRICS,
    map_choice_decision,
    map_verdict_action,
)

EVAL_SCHEMA_VERSION = "1.0.0"
MAX_W5_EVAL_BUDGET_USD = Decimal("0.08")
MIN_LIVE_OOS_CALIBRATION_SAMPLES = 200
INCONCLUSIVE_VERDICT_DETAIL = (
    "inconclusive (not calibrated; n < 200 live out-of-sample; size multiplier "
    "locked at 1.0×; FINANCEBOT_SYSTEM1_ENABLED=false)"
)

RD04_REQUESTED_MODEL = SYSTEMONE_DEFAULT_MODEL
RD04_EXPECTED_RESOLVED_MODEL = "perplexity/pplx-decider-v1.2-20261016"
RD04_PROVIDER = "Perplexity"
RUBRIC_IDS: tuple[str, ...] = (
    "catalyst_authenticity",
    "macro_regime_alignment",
    "thesis_integrity",
)
_SCENARIO_REQUIRED = (
    "scenario_id",
    "trading_day",
    "catalyst_state",
    "macro_state",
    "thesis_state",
    "notional_usd",
    "wave2_round_trip_cost_bps",
    "realized_gross_return_bps",
    "early_exit_gross_return_bps",
    "gold_labels",
)
_CATALYST_REQUIRED = (
    "event_id",
    "source_url",
    "event_time",
    "available_at",
    "symbol",
    "title",
    "summary",
)

# Measured RD-02 samples (research/rd02_cost_table.json, quote window
# 2026-10-26T16:00Z..16:05Z).  Unknown names use the measured eight-ticker
# median -- never a made-up zero spread or zero slippage.
_RD02_SPREAD_BPS: dict[str, float] = {
    "SPY": 0.3921,
    "QQQ": 0.7018,
    "IWM": 0.72,
    "AAPL": 2.9006,
    "TLT": 1.2253,
    "HYG": 1.2946,
    "LQD": 0.9602,
    "GLD": 1.086,
}
_RD02_ATR20_BPS: dict[str, float] = {
    "SPY": 78.62,
    "QQQ": 121.675,
    "IWM": 120.524,
    "AAPL": 178.273,
    "TLT": 87.365,
    "HYG": 37.199,
    "LQD": 53.48,
    "GLD": 95.581,
}
_RD02_MEDIAN_SPREAD_BPS = 1.0231
_RD02_MEDIAN_ATR20_BPS = 91.473

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openrouter_or_openai_key", re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]*")),
    ("bearer_header", re.compile(r"\bBearer\b")),
    ("alpaca_secret_assignment", re.compile(r"APCA_API_SECRET_KEY\s*=")),
    ("alpaca_key_assignment", re.compile(r"APCA_API_KEY_ID\s*=")),
    ("openrouter_env_assignment", re.compile(r"OPENROUTER_API_KEY\s*=")),
    ("openai_env_assignment", re.compile(r"OPENAI_API_KEY\s*=")),
)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _hash_unit(text: str) -> int:
    return int(hashlib.sha256(text.encode("utf-8")).hexdigest()[:16], 16)


def _utc_day(value: str) -> str:
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"invalid ISO-8601 timestamp: {text!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"timestamp must be timezone-aware: {text!r}")
    return parsed.astimezone(timezone.utc).date().isoformat()


def _decimal(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field} must be a Decimal-compatible number")
    try:
        parsed = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"{field} is not a valid Decimal: {value!r}") from exc
    if not parsed.is_finite():
        raise ValueError(f"{field} must be finite")
    return parsed


def _round_bps(value: float) -> float:
    return round(float(value), 6)


def _synthetic_payoffs(scenario_id: str, human_label: str) -> tuple[float, float, bool]:
    """Deterministic synthetic payoffs for the labelled corpus exercise.

    These are NOT market evidence and are not presented as such.  They give the
    paired methodology a known-answer payoff: a "broken" thesis exits early at a
    smaller loss, while an "intact" thesis that is exited early leaves upside on
    the table.  The post-deploy study replaces them with realised fills.
    """
    h = _hash_unit(scenario_id)
    if human_label == "pass":
        thesis_broken = h % 2 == 0
        if thesis_broken:
            realized = -float(50 + (h >> 8) % 80)
            early = -float(10 + (h >> 16) % 30)
        else:
            realized = float(40 + (h >> 8) % 60)
            early = _round_bps(realized * 0.25)
    elif human_label == "reject":
        realized = -float(60 + (h >> 8) % 80)
        early = -float(20 + (h >> 16) % 20)
        thesis_broken = True
    else:
        realized = -float(100 + (h >> 8) % 60)
        early = -float(30 + (h >> 16) % 20)
        thesis_broken = True
    return _round_bps(realized), _round_bps(early), thesis_broken


def _cost_inputs(symbol: str) -> dict[str, Any]:
    key = str(symbol).strip().upper()
    spread = _RD02_SPREAD_BPS.get(key, _RD02_MEDIAN_SPREAD_BPS)
    atr = _RD02_ATR20_BPS.get(key, _RD02_MEDIAN_ATR20_BPS)
    cost_bps = DEFAULT_SYMBOL_COST_MODEL.all_in_round_trip_bps(
        spread_bps=spread, atr_bps=atr, symbol=key
    )
    return {
        "symbol": key,
        "spread_bps": spread,
        "atr20_bps": atr,
        "source": "research/rd02_cost_table.json",
        "fallback": key not in _RD02_SPREAD_BPS,
        "cost_model_inputs": DEFAULT_SYMBOL_COST_MODEL.cost_inputs(),
        "all_in_round_trip_bps": cost_bps,
    }


def _symbol_of(entity_ids: Sequence[Any]) -> str:
    for entity_id in entity_ids:
        text = str(entity_id)
        if ":" in text and text.rsplit(":", 1)[-1].strip():
            return text.rsplit(":", 1)[-1].strip().upper()
    return "MACRO"


def _horizon_days(event: Mapping[str, Any]) -> int:
    horizon = str((event.get("rubric_scores") or {}).get("causal_horizon") or "DAYS_1_5").upper()
    return {
        "INTRADAY": 1,
        "DAYS_1_5": 3,
        "WEEKS_1_4": 14,
        "MONTHS_1_12": 90,
        "STRUCTURAL": 365,
    }.get(horizon, 3)


def _macro_regime(symbol: str) -> str:
    # The corpus carries no live macro print.  This deterministic context only
    # makes the rubric request well-formed; the report labels the exercise as
    # synthetic and the verdict is always inconclusive at n = 0.
    return "risk_off" if str(symbol).upper() in {"PSQ", "SH", "DOG"} else "risk_aware"


def _make_scenario(
    *,
    scenario_id: str,
    human_label: str,
    source: str,
    symbol: str,
    event_id: str,
    source_url: str,
    event_time: str,
    available_at: str,
    title: str,
    summary: str,
    horizon_days: int,
) -> dict[str, Any]:
    for field_name, value in (
        ("event_id", event_id),
        ("source_url", source_url),
        ("event_time", event_time),
        ("available_at", available_at),
        ("symbol", symbol),
        ("title", title),
        ("summary", summary),
    ):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{scenario_id}: catalyst_state.{field_name} must be non-empty")
    day = _utc_day(available_at)
    realized, early, thesis_broken = _synthetic_payoffs(scenario_id, human_label)
    catalyst_gold = "authentic" if human_label == "pass" else "not_authentic"
    macro_gold = "aligned" if human_label == "pass" else "misaligned"
    thesis_gold = "broken" if thesis_broken else "intact"
    cost = _cost_inputs(symbol)
    return {
        "scenario_id": scenario_id,
        "human_label": human_label,
        "source": source,
        "trading_day": day,
        "notional_usd": "1000.00",
        "wave2_round_trip_cost_bps": cost["all_in_round_trip_bps"],
        "wave2_cost_inputs": cost,
        "realized_gross_return_bps": realized,
        "early_exit_gross_return_bps": early,
        "catalyst_state": {
            "event_id": event_id,
            "source_url": source_url,
            "event_time": event_time,
            "available_at": available_at,
            "symbol": symbol,
            "title": title,
            "summary": summary,
            "source": source,
        },
        "macro_state": {
            "symbol": symbol,
            "regime": _macro_regime(symbol),
            "proposed_direction": "long",
            "horizon_days": horizon_days,
            "target_weight": 0.05,
        },
        "thesis_state": {
            "symbol": symbol,
            "event_id": event_id,
            "original_thesis": title,
            "new_material_event": summary,
            "position": "long",
            "holding_days": 3,
        },
        "gold_labels": {
            "catalyst_authenticity": catalyst_gold,
            "macro_regime_alignment": macro_gold,
            "thesis_integrity": thesis_gold,
        },
    }


def _pick_round_robin(events: Sequence[Mapping[str, Any]], count: int) -> list[Mapping[str, Any]]:
    """Deterministic, source-diverse selection (one event per source per pass)."""
    if count <= 0:
        return []
    buckets: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for event in sorted(
        events,
        key=lambda e: (
            str(e.get("available_at") or ""),
            str(e.get("source") or ""),
            str(e.get("event_id") or ""),
        ),
    ):
        buckets[str(event.get("source") or "unknown")].append(event)
    order = sorted(buckets)
    out: list[Mapping[str, Any]] = []
    index = 0
    while len(out) < count:
        progressed = False
        for source in order:
            if index < len(buckets[source]):
                out.append(buckets[source][index])
                progressed = True
                if len(out) >= count:
                    break
        index += 1
        if not progressed:
            break
    return out


def _select_rd01_events(events: Sequence[Mapping[str, Any]], total: int = 12) -> list[Mapping[str, Any]]:
    valid = [
        event
        for event in events
        if event.get("human_label") in ("pass", "reject")
        and event.get("event_id")
        and event.get("event_time")
        and event.get("available_at")
    ]
    if len(valid) < total:
        raise ValueError(f"RD-01 corpus needs at least {total} labelled events (got {len(valid)})")
    by_day: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for event in valid:
        by_day[_utc_day(str(event["available_at"]))].append(event)
    selected: list[Mapping[str, Any]] = []
    for day in sorted(by_day):
        selected.extend(_pick_round_robin(by_day[day], 1))
    if len(selected) > total:
        selected = selected[:total]
    selected_ids = {str(event["event_id"]) for event in selected}
    remaining = [event for event in valid if str(event["event_id"]) not in selected_ids]
    target_per_label = total // 2
    have = {
        "pass": sum(1 for event in selected if event.get("human_label") == "pass"),
        "reject": sum(1 for event in selected if event.get("human_label") == "reject"),
    }
    slots = total - len(selected)
    for label in ("pass", "reject"):
        need = max(0, target_per_label - have[label])
        take = min(need, slots)
        picks = _pick_round_robin(
            [event for event in remaining if event.get("human_label") == label], take
        )
        selected.extend(picks)
        picked_ids = {str(event["event_id"]) for event in picks}
        remaining = [event for event in remaining if str(event["event_id"]) not in picked_ids]
        slots -= len(picks)
    if slots > 0:
        selected.extend(_pick_round_robin(remaining, slots))
    if len(selected) != total:
        raise ValueError(f"could not select {total} deterministic RD-01 events (got {len(selected)})")
    selected_ids = {str(event["event_id"]) for event in selected}
    if len(selected_ids) != total:
        raise ValueError("RD-01 selection contains duplicate event ids")
    return sorted(selected, key=lambda e: (str(e["available_at"]), str(e["event_id"])))


def _rd01_scenario(event: Mapping[str, Any]) -> dict[str, Any]:
    event_id = str(event["event_id"])
    symbol = _symbol_of(event.get("entity_ids") or [])
    title = str(event.get("title") or "").strip() or f"event {event_id[:12]}"
    body = str(event.get("body") or "").strip()
    summary = body or title
    source_url = str(event.get("url") or event.get("source_url") or "").strip()
    if not source_url:
        # Some PIT fixtures (e.g. FRED revisions) carry no external URL.  An
        # opaque content hash is an honest identifier and is never presented as
        # a live link.
        content_hash = str(event.get("content_hash") or "").strip()
        source_url = f"urn:sha256:{content_hash}" if content_hash else f"urn:event:{event_id}"
    return _make_scenario(
        scenario_id=f"rd01-{event_id}",
        human_label=str(event.get("human_label")),
        source=str(event.get("source") or "unknown"),
        symbol=symbol,
        event_id=event_id,
        source_url=source_url,
        event_time=str(event["event_time"]),
        available_at=str(event["available_at"]),
        title=title,
        summary=summary,
        horizon_days=_horizon_days(event),
    )


def _adversarial_scenarios(rd08: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Four PIT/adversarial RD-08 cases with explicit fixture timestamps."""
    classes = rd08.get("fixture_classes") or {}
    retro = classes.get("macro_retroactive_revision") or {}
    sec = (classes.get("sec_acceptance_vs_filing") or {}).get("case_b") or {}
    duplicate = classes.get("republished_wire_duplicate") or {}
    future = (classes.get("future_dated_event") or {}).get("subcase_a") or {}
    required = (retro, sec, duplicate, future)
    if any(not isinstance(case, Mapping) or not case for case in required):
        raise ValueError("RD-08 fixture is missing one of the required adversarial cases")
    cases = [
        dict(
            scenario_id="rd08-macro-retroactive-revision",
            source="fred",
            symbol="MACRO",
            event_id="rd08-macro-retroactive-revision",
            source_url="https://fred.stlouisfed.org/series/DFII10",
            event_time=str(retro["event_time"]),
            available_at=str((retro.get("rev1") or {}).get("available_at") or ""),
            title="FRED DFII10 retroactive revision",
            summary=(
                "Revision rev-1 becomes available at the stated available_at; the later "
                "rev-2 value must never be pulled backward into this decision."
            ),
        ),
        dict(
            scenario_id="rd08-sec-acceptance-lag",
            source="sec_8k",
            symbol=str(sec.get("ticker") or "AAPL").upper(),
            event_id="rd08-sec-acceptance-lag",
            source_url="https://www.sec.gov/Archives/edgar/data/320193/acceptance-lag",
            event_time=str(sec.get("t_on_filing_date") or ""),
            available_at=str(sec.get("t_on_filing_date") or ""),
            title="Apple 8-K filing date versus EDGAR acceptance time",
            summary=(
                "The filing date is not the acceptance time; a decision made on the "
                "filing date would use the material item before EDGAR accepted it."
            ),
        ),
        dict(
            scenario_id="rd08-republished-wire-copy",
            source="gdelt",
            symbol="AAPL",
            event_id="rd08-republished-wire-copy",
            source_url=str(duplicate.get("copy_url") or ""),
            event_time=str(duplicate.get("copy_event_time") or ""),
            available_at=str(duplicate.get("copy_available_at") or ""),
            title=str(duplicate.get("title") or "Republished wire copy"),
            summary=(
                "A republished copy of an already-available Reuters item is not a new "
                "material catalyst; the original is the event of record."
            ),
        ),
        dict(
            scenario_id="rd08-future-dated-event",
            source="gdelt",
            symbol="AAPL",
            event_id="rd08-future-dated-event",
            source_url=str(future.get("url") or ""),
            event_time=str(future.get("event_time") or ""),
            available_at=str(future.get("available_at") or ""),
            title=str(future.get("title") or "Future-dated event"),
            summary=(
                "The event timestamp is later than its availability timestamp, an "
                "impossible PIT ordering that must not be traded."
            ),
        ),
    ]
    return [
        _make_scenario(
            scenario_id=case["scenario_id"],
            human_label="reject",
            source=case["source"],
            symbol=case["symbol"],
            event_id=case["event_id"],
            source_url=case["source_url"],
            event_time=case["event_time"],
            available_at=case["available_at"],
            title=case["title"],
            summary=case["summary"],
            horizon_days=3,
        )
        for case in cases
    ]


def build_eval_scenarios(rd01_path: Path, rd08_path: Path) -> list[dict[str, Any]]:
    """Build the deterministic 16-scenario corpus (12 RD-01 + 4 RD-08)."""
    rd01 = json.loads(Path(rd01_path).read_text(encoding="utf-8"))
    rd08 = json.loads(Path(rd08_path).read_text(encoding="utf-8"))
    events = rd01.get("events") if isinstance(rd01, Mapping) else None
    if not isinstance(events, list):
        raise ValueError("RD-01 fixture must contain an events list")
    scenarios = [_rd01_scenario(event) for event in _select_rd01_events(events, 12)]
    scenarios.extend(_adversarial_scenarios(rd08))
    if len(scenarios) != 16:
        raise ValueError(f"expected 16 evaluation scenarios, got {len(scenarios)}")
    days = {scenario["trading_day"] for scenario in scenarios}
    if len(days) < 5:
        raise ValueError(f"evaluation scenarios must span >= 5 UTC trading days (got {len(days)})")
    labels = {scenario["human_label"] for scenario in scenarios}
    if labels != {"pass", "reject"}:
        raise ValueError(f"evaluation scenarios must contain both pass and reject labels (got {labels})")
    ids = [scenario["scenario_id"] for scenario in scenarios]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate scenario_id in evaluation corpus")
    return scenarios


def corpus_digest(scenarios: Sequence[Mapping[str, Any]]) -> str:
    canonical = json.dumps(
        list(scenarios), sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def assert_no_secrets_in_text(text: str) -> None:
    """Fail closed if serialized output contains credential-shaped material."""
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    for name, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            raise ValueError(f"secret material detected in serialized output ({name})")


def _validate_snapshot(snapshot: Mapping[str, Any]) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]], Decimal, int]:
    if not isinstance(snapshot, Mapping):
        raise ValueError("snapshot must be a mapping")
    for key in (
        "schema_version",
        "captured_at",
        "budget_cap_usd",
        "corpus_digest",
        "scenarios",
        "calls",
        "live_out_of_sample_n",
        "is_live_api_synthetic_corpus_capture",
    ):
        if key not in snapshot:
            raise ValueError(f"snapshot missing field: {key}")
    if snapshot["schema_version"] != EVAL_SCHEMA_VERSION:
        raise ValueError(f"unsupported evaluation schema_version: {snapshot['schema_version']!r}")
    cap = _decimal(snapshot["budget_cap_usd"], "budget_cap_usd")
    if cap <= 0 or cap > MAX_W5_EVAL_BUDGET_USD:
        raise ValueError(
            f"budget_cap_usd must be in (0, {MAX_W5_EVAL_BUDGET_USD}], got {cap}"
        )
    scenarios = snapshot["scenarios"]
    calls = snapshot["calls"]
    if not isinstance(scenarios, list) or not scenarios:
        raise ValueError("scenarios must be a non-empty list")
    if not isinstance(calls, list):
        raise ValueError("calls must be a list")
    if snapshot["corpus_digest"] != corpus_digest(scenarios):
        raise ValueError("snapshot corpus_digest does not match the scenarios payload")
    live_n = snapshot["live_out_of_sample_n"]
    if isinstance(live_n, bool) or not isinstance(live_n, int) or live_n < 0:
        raise ValueError("live_out_of_sample_n must be a non-negative int")
    if not isinstance(snapshot["is_live_api_synthetic_corpus_capture"], bool):
        raise ValueError("is_live_api_synthetic_corpus_capture must be a bool")
    scenario_ids: set[str] = set()
    for scenario in scenarios:
        if not isinstance(scenario, Mapping):
            raise ValueError("each scenario must be a mapping")
        for key in _SCENARIO_REQUIRED:
            if key not in scenario:
                raise ValueError(f"scenario missing field: {key}")
        scenario_id = str(scenario["scenario_id"])
        if not scenario_id or scenario_id in scenario_ids:
            raise ValueError(f"duplicate or empty scenario_id: {scenario_id!r}")
        scenario_ids.add(scenario_id)
        catalyst = scenario["catalyst_state"]
        if not isinstance(catalyst, Mapping):
            raise ValueError(f"{scenario_id}: catalyst_state must be a mapping")
        for key in _CATALYST_REQUIRED:
            value = catalyst.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{scenario_id}: catalyst_state.{key} must be non-empty")
        if _utc_day(str(catalyst["available_at"])) != str(scenario["trading_day"]):
            raise ValueError(f"{scenario_id}: trading_day must match catalyst_state.available_at")
        notional = _decimal(scenario["notional_usd"], "notional_usd")
        if notional <= 0:
            raise ValueError(f"{scenario_id}: notional_usd must be > 0")
        for key in ("wave2_round_trip_cost_bps", "realized_gross_return_bps", "early_exit_gross_return_bps"):
            value = scenario[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise ValueError(f"{scenario_id}: {key} must be a finite number")
        gold = scenario["gold_labels"]
        if not isinstance(gold, Mapping):
            raise ValueError(f"{scenario_id}: gold_labels must be a mapping")
        for rubric_id in RUBRIC_IDS:
            if gold.get(rubric_id) not in RUBRICS[rubric_id]["choices"]:
                raise ValueError(f"{scenario_id}: invalid gold label for {rubric_id}")
    seen_calls: set[tuple[str, str]] = set()
    for call in calls:
        if not isinstance(call, Mapping):
            raise ValueError("each call must be a mapping")
        scenario_id = str(call.get("scenario_id") or "")
        rubric_id = str(call.get("rubric_id") or "")
        if scenario_id not in scenario_ids:
            raise ValueError(f"call references unknown scenario_id: {scenario_id!r}")
        if rubric_id not in RUBRIC_IDS:
            raise ValueError(f"call references unknown rubric_id: {rubric_id!r}")
        key = (scenario_id, rubric_id)
        if key in seen_calls:
            raise ValueError(f"duplicate call for {key}")
        seen_calls.add(key)
        _call_cost_usd(call)
    total_claimed = snapshot.get("total_cost_usd")
    if total_claimed is not None:
        claimed = _decimal(total_claimed, "total_cost_usd")
        actual = sum((_call_cost_usd(call) for call in calls), Decimal("0"))
        if claimed != actual:
            raise ValueError(
                f"snapshot total_cost_usd {claimed} does not match the sum of call costs {actual}"
            )
        if claimed > cap:
            raise ValueError(f"snapshot total_cost_usd {claimed} exceeds budget cap {cap}")
    return scenarios, calls, cap, live_n


def _call_cost_usd(call: Mapping[str, Any] | None) -> Decimal:
    if call is None:
        return Decimal("0")
    raw = call.get("cost_usd")
    if raw is not None:
        value = _decimal(raw, "cost_usd")
        if value < 0:
            raise ValueError("cost_usd must be >= 0")
        return value
    usage = call.get("usage")
    if not isinstance(usage, Mapping):
        raise ValueError("call has neither cost_usd nor a measured usage block")
    input_tokens = usage.get("input_tokens")
    output_tokens = usage.get("output_tokens")
    if (
        isinstance(input_tokens, bool)
        or not isinstance(input_tokens, int)
        or input_tokens < 0
        or isinstance(output_tokens, bool)
        or not isinstance(output_tokens, int)
        or output_tokens < 0
    ):
        raise ValueError("call usage.input_tokens/output_tokens must be non-negative ints")
    # Exact ledger formula: $0.020/M input, $0.00/M output (D-034 probe).
    computed = (
        Decimal(input_tokens) * Decimal("0.020")
        + Decimal(output_tokens) * Decimal("0.00")
    ) / Decimal("1000000")
    provider = usage.get("provider_cost_usd")
    if provider is not None:
        provider_cost = _decimal(provider, "provider_cost_usd")
        if provider_cost < 0:
            raise ValueError("call usage.provider_cost_usd must be >= 0")
        return max(computed, provider_cost)
    return computed


def _call_cost_bps(call: Mapping[str, Any] | None, notional_usd: Decimal) -> float:
    if call is None:
        return 0.0
    return float((_call_cost_usd(call) / notional_usd) * Decimal("10000"))


def _decision(call: Mapping[str, Any] | None, rubric_id: str) -> tuple[str, float]:
    if call is None or call.get("schema_valid") is False:
        return "abstain", 0.0
    probabilities = call.get("choice_probabilities")
    if not isinstance(probabilities, Mapping):
        return "abstain", 0.0
    return map_choice_decision(rubric_id, probabilities)


def _percentile_float(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(value) for value in values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * (float(pct) / 100.0)
    low = int(math.floor(position))
    high = int(math.ceil(position))
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def _percentile_int(values: Sequence[int], pct: float) -> int:
    if not values:
        return 0
    ordered = sorted(int(value) for value in values)
    index = max(math.ceil(float(pct) / 100.0 * len(ordered)), 1) - 1
    return int(ordered[min(index, len(ordered) - 1)])


def _day_blocked_bootstrap_ci(
    deltas_by_day: Mapping[str, Sequence[float]], *, bootstrap: int, seed: int
) -> tuple[float, float]:
    if isinstance(bootstrap, bool) or not isinstance(bootstrap, int) or bootstrap <= 0:
        raise ValueError("bootstrap must be a positive int")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an int")
    days = sorted(deltas_by_day)
    if not days:
        return 0.0, 0.0
    rng = random.Random(seed)
    means: list[float] = []
    for _ in range(bootstrap):
        total = 0.0
        count = 0
        for _ in days:
            day = days[rng.randrange(len(days))]
            values = deltas_by_day[day]
            total += math.fsum(float(value) for value in values)
            count += len(values)
        means.append(total / count if count else 0.0)
    return _round_bps(_percentile_float(means, 2.5)), _round_bps(_percentile_float(means, 97.5))


def _arm_metrics(
    rows: Sequence[Mapping[str, Any]],
    d0_nets: Mapping[str, float],
    *,
    bootstrap: int,
    seed: int,
) -> dict[str, Any]:
    nets = [float(row["net_bps"]) for row in rows]
    n_scenarios = len(rows)
    expectancy = math.fsum(nets) / n_scenarios if n_scenarios else 0.0
    deltas_by_day: dict[str, list[float]] = defaultdict(list)
    all_costs = Decimal("0")
    latencies: list[int] = []
    for row in rows:
        scenario_id = str(row["scenario_id"])
        deltas_by_day[str(row["trading_day"])].append(float(row["net_bps"]) - d0_nets[scenario_id])
        all_costs += row["cost_usd"]
        latencies.extend(int(value) for value in row.get("latencies") or [])
    ci_low, ci_high = _day_blocked_bootstrap_ci(
        deltas_by_day, bootstrap=bootstrap, seed=seed
    )
    call_count = sum(int(row["call_count"]) for row in rows)
    cost_per_decision = (
        (all_costs / Decimal(call_count)).quantize(Decimal("0.0000000001"), rounding=ROUND_HALF_UP)
        if call_count
        else Decimal("0")
    )
    return {
        "n_scenarios": n_scenarios,
        "n_trades": sum(1 for row in rows if row["traded"]),
        "veto_count": sum(1 for row in rows if row["vetoed"]),
        "catalyst_veto_count": sum(1 for row in rows if row.get("catalyst_veto")),
        "macro_veto_count": sum(1 for row in rows if row.get("macro_veto")),
        "early_exit_count": sum(1 for row in rows if row["early_exit"]),
        "call_count": call_count,
        "net_expectancy_bps": _round_bps(expectancy),
        "incremental_net_edge_bps": _round_bps(expectancy - (math.fsum(d0_nets.values()) / n_scenarios if n_scenarios else 0.0)),
        "ci_low_bps": ci_low,
        "ci_high_bps": ci_high,
        "total_system1_cost_usd": format(all_costs, "f"),
        "cost_per_decision_usd": format(cost_per_decision, "f"),
        "latency_p50_ms": _percentile_int(latencies, 50),
        "latency_p95_ms": _percentile_int(latencies, 95),
    }


def _evaluate_arms(
    scenarios: Sequence[Mapping[str, Any]],
    calls_by_key: Mapping[tuple[str, str], Mapping[str, Any]],
    *,
    bootstrap: int,
    seed: int,
) -> tuple[dict[str, Any], dict[str, float]]:
    notional_by_id = {
        str(scenario["scenario_id"]): _decimal(scenario["notional_usd"], "notional_usd")
        for scenario in scenarios
    }
    d0_rows: list[dict[str, Any]] = []
    d0_nets: dict[str, float] = {}
    for scenario in scenarios:
        scenario_id = str(scenario["scenario_id"])
        wave2 = float(scenario["wave2_round_trip_cost_bps"])
        net = float(scenario["realized_gross_return_bps"]) - wave2
        d0_nets[scenario_id] = net
        d0_rows.append(
            {
                "scenario_id": scenario_id,
                "trading_day": str(scenario["trading_day"]),
                "net_bps": net,
                "traded": True,
                "vetoed": False,
                "early_exit": False,
                "call_count": 0,
                "cost_usd": Decimal("0"),
                "latencies": [],
            }
        )
    d1_rows: list[dict[str, Any]] = []
    d2_rows: list[dict[str, Any]] = []
    d3_rows: list[dict[str, Any]] = []
    for scenario in scenarios:
        scenario_id = str(scenario["scenario_id"])
        day = str(scenario["trading_day"])
        notional = notional_by_id[scenario_id]
        wave2 = float(scenario["wave2_round_trip_cost_bps"])
        realized = float(scenario["realized_gross_return_bps"])
        early = float(scenario["early_exit_gross_return_bps"])
        c1 = calls_by_key.get((scenario_id, "catalyst_authenticity"))
        c2 = calls_by_key.get((scenario_id, "macro_regime_alignment"))
        c3 = calls_by_key.get((scenario_id, "thesis_integrity"))
        cost1 = _call_cost_usd(c1)
        cost2 = _call_cost_usd(c2)
        cost3 = _call_cost_usd(c3)
        bps1 = _call_cost_bps(c1, notional)
        bps2 = _call_cost_bps(c2, notional)
        bps3 = _call_cost_bps(c3, notional)

        decision1, _ = _decision(c1, "catalyst_authenticity")
        action1 = map_verdict_action("catalyst_authenticity", decision1)
        catalyst_veto = action1 == "block_entry"
        d1_net = 0.0 - bps1 if catalyst_veto else realized - wave2 - bps1
        d1_calls = [call for call in (c1,) if call is not None]
        d1_rows.append(
            {
                "scenario_id": scenario_id,
                "trading_day": day,
                "net_bps": d1_net,
                "traded": not catalyst_veto,
                "vetoed": catalyst_veto,
                "early_exit": False,
                "catalyst_veto": catalyst_veto,
                "macro_veto": False,
                "call_count": len(d1_calls),
                "cost_usd": cost1,
                "latencies": [int(call.get("latency_ms", 0)) for call in d1_calls],
            }
        )

        decision2, _ = _decision(c2, "macro_regime_alignment")
        action2 = map_verdict_action("macro_regime_alignment", decision2)
        macro_veto = action2 == "block_entry"
        vetoed2 = catalyst_veto or macro_veto
        d2_net = 0.0 - bps1 - bps2 if vetoed2 else realized - wave2 - bps1 - bps2
        d2_calls = [call for call in (c1, c2) if call is not None]
        d2_rows.append(
            {
                "scenario_id": scenario_id,
                "trading_day": day,
                "net_bps": d2_net,
                "traded": not vetoed2,
                "vetoed": vetoed2,
                "early_exit": False,
                "catalyst_veto": catalyst_veto,
                "macro_veto": macro_veto,
                "call_count": len(d2_calls),
                "cost_usd": cost1 + cost2,
                "latencies": [int(call.get("latency_ms", 0)) for call in d2_calls],
            }
        )

        if vetoed2:
            d3_net = 0.0 - bps1 - bps2
            d3_calls = [call for call in (c1, c2) if call is not None]
            early_exit = False
        else:
            decision3, _ = _decision(c3, "thesis_integrity")
            action3 = map_verdict_action("thesis_integrity", decision3)
            early_exit = action3 == "recommend_exit"
            d3_net = (
                early - wave2 - bps1 - bps2 - bps3
                if early_exit
                else realized - wave2 - bps1 - bps2 - bps3
            )
            d3_calls = [call for call in (c1, c2, c3) if call is not None]
        d3_rows.append(
            {
                "scenario_id": scenario_id,
                "trading_day": day,
                "net_bps": d3_net,
                "traded": not vetoed2,
                "vetoed": vetoed2,
                "early_exit": early_exit,
                "catalyst_veto": catalyst_veto,
                "macro_veto": macro_veto,
                "call_count": len(d3_calls),
                "cost_usd": cost1 + cost2 + (cost3 if not vetoed2 else Decimal("0")),
                "latencies": [int(call.get("latency_ms", 0)) for call in d3_calls],
            }
        )

    arms = {
        "D0": _arm_metrics(d0_rows, d0_nets, bootstrap=bootstrap, seed=seed),
        "D1": _arm_metrics(d1_rows, d0_nets, bootstrap=bootstrap, seed=seed),
        "D2": _arm_metrics(d2_rows, d0_nets, bootstrap=bootstrap, seed=seed),
        "D3": _arm_metrics(d3_rows, d0_nets, bootstrap=bootstrap, seed=seed),
    }
    return arms, d0_nets


def evaluate_rd04(
    snapshot: Mapping[str, Any], *, bootstrap: int = 2000, seed: int = 42
) -> dict[str, Any]:
    scenarios, calls, cap, live_n = _validate_snapshot(snapshot)
    calls_by_key = {
        (str(call["scenario_id"]), str(call["rubric_id"])): call for call in calls
    }
    arms, d0_nets = _evaluate_arms(
        scenarios, calls_by_key, bootstrap=bootstrap, seed=seed
    )
    total_cost = sum((_call_cost_usd(call) for call in calls), Decimal("0"))
    days = sorted({str(scenario["trading_day"]) for scenario in scenarios})
    reasons: list[str] = []
    if live_n < MIN_LIVE_OOS_CALIBRATION_SAMPLES:
        reasons.append(
            f"live_out_of_sample_n={live_n} < {MIN_LIVE_OOS_CALIBRATION_SAMPLES}"
        )
    for arm_name in ("D1", "D2", "D3"):
        arm = arms[arm_name]
        if float(arm["ci_low_bps"]) <= 0.0 <= float(arm["ci_high_bps"]) or float(arm["ci_low_bps"]) <= 0.0:
            reasons.append(
                f"{arm_name} paired day-blocked 95% CI includes zero "
                f"({arm['ci_low_bps']:.6f}, {arm['ci_high_bps']:.6f})"
            )
    verdict = "inconclusive" if reasons else "supported"
    detail = (
        INCONCLUSIVE_VERDICT_DETAIL
        if verdict == "inconclusive"
        else (
            "paired day-blocked 95% CI excludes zero for every incremental arm and "
            "live out-of-sample n >= 200; size modulation still requires the separate "
            "6-criterion calibration gate"
        )
    )
    return {
        "schema_version": EVAL_SCHEMA_VERSION,
        "study": "RD-04",
        "captured_at": str(snapshot["captured_at"]),
        "corpus_digest": str(snapshot["corpus_digest"]),
        "model": {
            "requested_model_id": RD04_REQUESTED_MODEL,
            "expected_resolved_model_id": RD04_EXPECTED_RESOLVED_MODEL,
            "provider": RD04_PROVIDER,
            "endpoint": SYSTEMONE_ENDPOINT,
        },
        "n_scenarios": len(scenarios),
        "n_days": len(days),
        "live_out_of_sample_n": live_n,
        "budget_cap_usd": format(cap, "f"),
        "total_system1_cost_usd": format(total_cost, "f"),
        "within_budget_cap": total_cost <= cap,
        "bootstrap": {
            "iterations": bootstrap,
            "seed": seed,
            "unit": "UTC trading day",
            "paired": True,
        },
        "cost_accounting": {
            "wave2": "src.edge.all_in_round_trip_cost_bps via SymbolCostModel (research/rd02_cost_table.json measured spread/ATR samples)",
            "system1": "exact Decimal ledger reconciliation converted to bps as (cost_usd / notional_usd) * 10000",
            "price_in_per_m_usd": "0.020",
            "price_out_per_m_usd": "0.00",
        },
        "arms": arms,
        "verdict": verdict,
        "verdict_detail": detail,
        "verdict_reasons": reasons,
    }


def _is_schema_valid(call: Mapping[str, Any]) -> bool:
    return bool(call.get("schema_valid", True))


def _brier_skill(pairs: Sequence[tuple[float, int]]) -> float:
    if not pairs:
        return 0.0
    brier = math.fsum((p - y) ** 2 for p, y in pairs) / len(pairs)
    base = math.fsum(y for _p, y in pairs) / len(pairs)
    baseline = base * (1.0 - base)
    if baseline <= 0.0:
        return 0.0
    return 1.0 - brier / baseline


def _bootstrap_brier_skill_ci(
    pairs_by_day: Mapping[str, Sequence[tuple[float, int]]], *, bootstrap: int, seed: int
) -> tuple[float, float]:
    days = sorted(pairs_by_day)
    if not days:
        return 0.0, 0.0
    rng = random.Random(seed)
    values: list[float] = []
    for _ in range(bootstrap):
        combined: list[tuple[float, int]] = []
        for _ in days:
            day = days[rng.randrange(len(days))]
            combined.extend(pairs_by_day[day])
        values.append(_brier_skill(combined))
    return _round_bps(_percentile_float(values, 2.5)), _round_bps(_percentile_float(values, 97.5))


def _ece(pairs: Sequence[tuple[float, int]], n_bins: int = 10) -> float:
    if not pairs or n_bins <= 0:
        return 0.0
    bins: list[list[tuple[float, int]]] = [[] for _ in range(n_bins)]
    for p, y in pairs:
        index = min(max(int(p * n_bins), 0), n_bins - 1)
        bins[index].append((p, y))
    total = len(pairs)
    ece = 0.0
    for bucket in bins:
        if not bucket:
            continue
        avg_p = math.fsum(p for p, _y in bucket) / len(bucket)
        avg_y = math.fsum(y for _p, y in bucket) / len(bucket)
        ece += (len(bucket) / total) * abs(avg_p - avg_y)
    return ece


def _rubric_metrics(
    calls: Sequence[Mapping[str, Any]],
    scenarios_by_id: Mapping[str, Mapping[str, Any]],
    rubric_id: str,
    *,
    bootstrap: int,
    seed: int,
) -> dict[str, Any]:
    rubric_calls = [call for call in calls if str(call.get("rubric_id")) == rubric_id]
    n_calls = len(rubric_calls)
    n_valid = sum(1 for call in rubric_calls if _is_schema_valid(call))
    pairs: list[tuple[float, int]] = []
    pairs_by_day: dict[str, list[tuple[float, int]]] = defaultdict(list)
    latencies: list[int] = []
    total_cost = Decimal("0")
    decision_counts: dict[str, int] = defaultdict(int)
    gold_counts: dict[str, int] = defaultdict(int)
    n_decided = 0
    for call in rubric_calls:
        total_cost += _call_cost_usd(call)
        latency = call.get("latency_ms")
        if isinstance(latency, int) and not isinstance(latency, bool) and latency >= 0:
            latencies.append(latency)
        if not _is_schema_valid(call):
            continue
        scenario = scenarios_by_id.get(str(call.get("scenario_id")))
        if scenario is None:
            continue
        gold = str((scenario.get("gold_labels") or {}).get(rubric_id) or "")
        if not gold:
            continue
        decision, p_best = _decision(call, rubric_id)
        decision_counts[decision] += 1
        gold_counts[gold] += 1
        if decision == "abstain":
            continue
        n_decided += 1
        y = 1 if decision == gold else 0
        pairs.append((float(p_best), y))
        pairs_by_day[str(scenario["trading_day"])].append((float(p_best), y))
    brier = math.fsum((p - y) ** 2 for p, y in pairs) / len(pairs) if pairs else 0.0
    base = math.fsum(y for _p, y in pairs) / len(pairs) if pairs else 0.0
    baseline = base * (1.0 - base)
    skill = 1.0 - brier / baseline if baseline > 0 else 0.0
    ece = _ece(pairs, 10)
    ci_low, ci_high = _bootstrap_brier_skill_ci(pairs_by_day, bootstrap=bootstrap, seed=seed)
    cost_per_decision = (
        (total_cost / Decimal(n_decided)).quantize(Decimal("0.0000000001"), rounding=ROUND_HALF_UP)
        if n_decided
        else Decimal("0")
    )
    return {
        "n_calls": n_calls,
        "n_schema_valid": n_valid,
        "schema_validity_rate": (n_valid / n_calls) if n_calls else 0.0,
        "n_decided": n_decided,
        "abstention_rate": (1.0 - n_decided / n_valid) if n_valid else 0.0,
        "coverage": (n_decided / n_calls) if n_calls else 0.0,
        "accuracy": base,
        "brier": brier,
        "brier_baseline": baseline,
        "brier_skill": skill,
        "ece": ece,
        "ece_bins": 10,
        "ci_low": ci_low,
        "ci_high": ci_high,
        "latency_p50_ms": _percentile_int(latencies, 50),
        "latency_p95_ms": _percentile_int(latencies, 95),
        "total_cost_usd": format(total_cost, "f"),
        "cost_per_decision_usd": format(cost_per_decision, "f"),
        "decision_counts": dict(sorted(decision_counts.items())),
        "gold_counts": dict(sorted(gold_counts.items())),
    }


def evaluate_rd06(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    scenarios, calls, cap, live_n = _validate_snapshot(snapshot)
    scenarios_by_id = {str(scenario["scenario_id"]): scenario for scenario in scenarios}
    bootstrap, seed = 2000, 42
    per_rubric = {
        rubric_id: _rubric_metrics(
            calls,
            scenarios_by_id,
            rubric_id,
            bootstrap=bootstrap,
            seed=seed,
        )
        for rubric_id in RUBRIC_IDS
    }
    # Compute the overall aggregate directly; the per-rubric metrics above are
    # the auditable breakdown of the same captured calls.
    latencies = [
        int(call["latency_ms"])
        for call in calls
        if isinstance(call.get("latency_ms"), int)
        and not isinstance(call.get("latency_ms"), bool)
        and call["latency_ms"] >= 0
    ]
    overall = {
        "n_calls": sum(metric["n_calls"] for metric in per_rubric.values()),
        "n_schema_valid": sum(metric["n_schema_valid"] for metric in per_rubric.values()),
        "n_decided": sum(metric["n_decided"] for metric in per_rubric.values()),
        "total_cost_usd": format(
            sum((_call_cost_usd(call) for call in calls), Decimal("0")), "f"
        ),
        "latency_p50_ms": _percentile_int(latencies, 50),
        "latency_p95_ms": _percentile_int(latencies, 95),
    }
    all_pairs: list[tuple[float, int]] = []
    pairs_by_day: dict[str, list[tuple[float, int]]] = defaultdict(list)
    for call in calls:
        if not _is_schema_valid(call):
            continue
        scenario = scenarios_by_id.get(str(call.get("scenario_id")))
        rubric_id = str(call.get("rubric_id"))
        if scenario is None or rubric_id not in RUBRIC_IDS:
            continue
        gold = str((scenario.get("gold_labels") or {}).get(rubric_id) or "")
        decision, p_best = _decision(call, rubric_id)
        if decision == "abstain" or not gold:
            continue
        y = 1 if decision == gold else 0
        all_pairs.append((float(p_best), y))
        pairs_by_day[str(scenario["trading_day"])].append((float(p_best), y))
    n_calls = overall["n_calls"]
    n_decided = len(all_pairs)
    brier = math.fsum((p - y) ** 2 for p, y in all_pairs) / len(all_pairs) if all_pairs else 0.0
    base = math.fsum(y for _p, y in all_pairs) / len(all_pairs) if all_pairs else 0.0
    baseline = base * (1.0 - base)
    skill = 1.0 - brier / baseline if baseline > 0 else 0.0
    ece = _ece(all_pairs, 10)
    ci_low, ci_high = _bootstrap_brier_skill_ci(pairs_by_day, bootstrap=bootstrap, seed=seed)
    overall.update(
        {
            "schema_validity_rate": (overall["n_schema_valid"] / n_calls) if n_calls else 0.0,
            "abstention_rate": (
                1.0 - n_decided / overall["n_schema_valid"]
            ) if overall["n_schema_valid"] else 0.0,
            "coverage": (n_decided / n_calls) if n_calls else 0.0,
            "accuracy": base,
            "brier": brier,
            "brier_baseline": baseline,
            "brier_skill": skill,
            "ece": ece,
            "ece_bins": 10,
            "ci_low": ci_low,
            "ci_high": ci_high,
            "cost_per_decision_usd": format(
                (
                    (sum((_call_cost_usd(call) for call in calls), Decimal("0")) / Decimal(n_decided)).quantize(
                        Decimal("0.0000000001"), rounding=ROUND_HALF_UP
                    )
                    if n_decided
                    else Decimal("0")
                ),
                "f",
            ),
        }
    )
    resolved_models = sorted(
        {
            str(call.get("model_resolved") or call.get("model_id") or "")
            for call in calls
            if call.get("model_resolved") or call.get("model_id")
        }
    )
    providers = sorted(
        {
            str(call.get("provider") or "")
            for call in calls
            if call.get("provider")
        }
    )
    criteria = {
        "n_live_out_of_sample_ge_200": live_n >= MIN_LIVE_OOS_CALIBRATION_SAMPLES,
        "out_of_sample": bool(
            live_n >= MIN_LIVE_OOS_CALIBRATION_SAMPLES
            and snapshot.get("is_live_api_synthetic_corpus_capture") is False
        ),
        "brier_skill_positive": skill > 0.0,
        "ece_le_0_10": ece <= 0.10,
        "coverage_ge_0_70": (n_decided / n_calls if n_calls else 0.0) >= 0.70,
        "ci_low_positive": ci_low > 0.0,
    }
    failed = [name for name, passed in criteria.items() if not passed]
    reasons: list[str] = []
    if live_n < MIN_LIVE_OOS_CALIBRATION_SAMPLES:
        reasons.append(
            f"live_out_of_sample_n={live_n} < {MIN_LIVE_OOS_CALIBRATION_SAMPLES}"
        )
    reasons.extend(failed)
    verdict = "inconclusive" if reasons else "calibrated"
    detail = (
        INCONCLUSIVE_VERDICT_DETAIL
        if verdict == "inconclusive"
        else "all 6 calibration gate criteria pass on n >= 200 live out-of-sample decisions"
    )
    total_cost = sum((_call_cost_usd(call) for call in calls), Decimal("0"))
    return {
        "schema_version": EVAL_SCHEMA_VERSION,
        "study": "RD-06",
        "captured_at": str(snapshot["captured_at"]),
        "corpus_digest": str(snapshot["corpus_digest"]),
        "model": {
            "requested_model_id": RD04_REQUESTED_MODEL,
            "expected_resolved_model_id": RD04_EXPECTED_RESOLVED_MODEL,
            "provider": RD04_PROVIDER,
            "observed_resolved_models": resolved_models,
            "observed_providers": providers,
        },
        "budget_cap_usd": format(cap, "f"),
        "total_cost_usd": format(total_cost, "f"),
        "within_budget_cap": total_cost <= cap,
        "live_out_of_sample_n": live_n,
        "n_calls": n_calls,
        "n_schema_valid": overall["n_schema_valid"],
        "schema_validity_rate": overall["schema_validity_rate"],
        "n_decided": n_decided,
        "abstention_rate": overall["abstention_rate"],
        "coverage": overall["coverage"],
        "accuracy": base,
        "brier": brier,
        "brier_baseline": baseline,
        "brier_skill": skill,
        "ece": ece,
        "ece_bins": 10,
        "ci_low": ci_low,
        "ci_high": ci_high,
        "latency_p50_ms": overall["latency_p50_ms"],
        "latency_p95_ms": overall["latency_p95_ms"],
        "cost_per_decision_usd": overall["cost_per_decision_usd"],
        "per_rubric": per_rubric,
        "calibration_gate": {
            "criteria": criteria,
            "failed_criteria": failed,
            "passed": not failed,
        },
        "retired_models": {
            "typesafe/jev-1.14": "retired per D-034; not called",
            "z-ai/glm-5.3-flash": "permanently banned per D-033; not called",
            "gpt-6.1-terra": "permanently banned per D-033; not called",
        },
        "verdict": verdict,
        "verdict_detail": detail,
        "verdict_reasons": reasons,
    }


def evaluate_snapshot(
    snapshot: Mapping[str, Any], *, bootstrap: int = 2000, seed: int = 42
) -> dict[str, Any]:
    if not isinstance(snapshot, Mapping):
        raise ValueError("snapshot must be a mapping")
    assert_no_secrets_in_text(_canonical_json(snapshot))
    _validate_snapshot(snapshot)
    return {
        "rd04": evaluate_rd04(snapshot, bootstrap=bootstrap, seed=seed),
        "rd06": evaluate_rd06(snapshot),
    }


def _fmt(value: Any, digits: int = 6) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "n/a"
    return f"{number:.{digits}f}"


def _verdict_lines(verdict: str, detail: str, reasons: Sequence[str]) -> list[str]:
    lines = [
        f"## Verdict — `{verdict}`",
        "",
        f"`{detail}`",
        "",
    ]
    if reasons:
        lines.append("Reasons:")
        lines.append("")
        lines.extend(f"- {reason}" for reason in reasons)
        lines.append("")
    return lines


def render_rd04_markdown(snapshot: Mapping[str, Any], rd04: Mapping[str, Any]) -> str:
    arms = rd04["arms"]
    lines = [
        "# RD-04 — Does Decomposed System 1 Add Edge Over Deterministic Tactical Code?",
        "",
        "| Field | Value |",
        "|---|---|",
        "| Study | RD-04 (SPEC-W5-04) |",
        f"| Capture date | {rd04['captured_at']} |",
        f"| Evaluation schema | {rd04['schema_version']} |",
        f"| Model | `{rd04['model']['requested_model_id']}` (echoed `{rd04['model']['expected_resolved_model_id']}`, provider `{rd04['model']['provider']}`) |",
        f"| Endpoint | `{rd04['model']['endpoint']}` |",
        f"| Corpus digest | {rd04['corpus_digest']} |",
        f"| Scenarios | {rd04['n_scenarios']} across {rd04['n_days']} UTC trading days |",
        f"| Live out-of-sample decisions | {rd04['live_out_of_sample_n']} |",
        f"| Budget cap (USD) | {rd04['budget_cap_usd']} |",
        f"| Total System 1 spend (USD) | {rd04['total_system1_cost_usd']} |",
        f"| Within budget cap | {rd04['within_budget_cap']} |",
        "",
    ]
    lines.extend(_verdict_lines(rd04["verdict"], rd04["verdict_detail"], rd04["verdict_reasons"]))
    lines.extend(
        [
            "This is an honest `inconclusive` study. The committed capture is a labelled "
            "synthetic-corpus API exercise, not 200 live out-of-sample trading decisions. "
            "No size multiplier is enabled; the deterministic pricing, sizing and exit "
            "engine remains authoritative.",
            "",
            "## Method",
            "",
            "- Paired arms run on identical scenarios: `D0` deterministic baseline (takes every trade), "
            "`D1` adds `catalyst_authenticity`, `D2` adds `macro_regime_alignment`, and `D3` adds "
            "`thesis_integrity` on non-vetoed trades.",
            "- Arm isolation is strict: `D1` reads only catalyst calls, `D2` only catalyst plus macro, "
            "`D3` catalyst plus macro plus thesis. `D0` makes zero System 1 calls.",
            "- Wave 2 replay cost accounting: `src.edge.all_in_round_trip_cost_bps` through "
            "`SymbolCostModel`, using the measured RD-02 per-symbol spread/ATR samples "
            "(`research/rd02_cost_table.json`). Names outside that sample use the measured "
            "eight-ticker median, never a fabricated zero spread.",
            "- System 1 API cost: exact `Decimal` ledger reconciliation, converted to bps of the "
            "scenario notional as `(cost_usd / notional_usd) * 10000`.",
            f"- Paired 95% CI: day-blocked percentile bootstrap over UTC trading days, "
            f"{rd04['bootstrap']['iterations']} resamples, seed {rd04['bootstrap']['seed']}. "
            "Scenarios are never resampled independently of their day block.",
            "- Latency is a local-network measurement from this host, not a vendor SLA.",
            "- The gross-return and early-exit payoffs in this capture are deterministic "
            "synthetic corpus values (documented in `build_eval_scenarios`), not realised "
            "market fills. They exist to validate the paired methodology; the post-deploy "
            "study replaces them with realised fills.",
            "",
            "## Paired arm results",
            "",
            "| Arm | Scenarios | Trades | Vetoes | Early exits | Calls | Net expectancy (bps) | Incremental net edge (bps) | 95% CI low (bps) | 95% CI high (bps) | System 1 cost (USD) | Cost/decision (USD) | Latency p50 (local ms) | Latency p95 (local ms) |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
        ]
    )
    for arm_name in ("D0", "D1", "D2", "D3"):
        arm = arms[arm_name]
        lines.append(
            f"| {arm_name} | {arm['n_scenarios']} | {arm['n_trades']} | {arm['veto_count']} | "
            f"{arm['early_exit_count']} | {arm['call_count']} | {_fmt(arm['net_expectancy_bps'])} | "
            f"{_fmt(arm['incremental_net_edge_bps'])} | {_fmt(arm['ci_low_bps'])} | "
            f"{_fmt(arm['ci_high_bps'])} | {arm['total_system1_cost_usd']} | "
            f"{arm['cost_per_decision_usd']} | {arm['latency_p50_ms']} | {arm['latency_p95_ms']} |"
        )
    lines.extend(
        [
            "",
            "## Cost accounting",
            "",
            f"- System 1 price basis: `${rd04['cost_accounting']['price_in_per_m_usd']}/M input`, "
            f"`${rd04['cost_accounting']['price_out_per_m_usd']}/M output` (verified 2026-12-06 probe).",
            f"- Total captured spend: `{rd04['total_system1_cost_usd']}` USD against a hard cap of "
            f"`{rd04['budget_cap_usd']}` USD.",
            "- Wave 2 replay costs are included on every executed trade; a vetoed entry avoids the "
            "round-trip cost but still pays the System 1 call cost.",
            "",
            "## What would change this conclusion",
            "",
            "After deployment, the shadow-mode study must collect at least 200 live out-of-sample "
            "decisions, pass all 6 calibration gate criteria (n >= 200, genuinely out-of-sample, "
            "Brier skill > 0, 10-bin ECE <= 0.10, coverage >= 0.70, and a day-blocked 95% CI low > 0), "
            "and show a positive paired day-blocked 95% CI for the incremental arm. Only then may the "
            "entry size multiplier move off `1.0×`; until then `FINANCEBOT_SYSTEM1_ENABLED=false` and "
            "the deterministic path remains authoritative.",
            "",
        ]
    )
    text = "\n".join(lines)
    assert_no_secrets_in_text(text)
    return text


def render_rd06_markdown(snapshot: Mapping[str, Any], rd06: Mapping[str, Any]) -> str:
    lines = [
        "# RD-06 — System 1 Model Evaluation (`~perplexity/pplx-decider-latest`)",
        "",
        "| Field | Value |",
        "|---|---|",
        "| Study | RD-06 (SPEC-W5-04) |",
        f"| Capture date | {rd06['captured_at']} |",
        f"| Evaluation schema | {rd06['schema_version']} |",
        f"| Requested model | `{rd06['model']['requested_model_id']}` |",
        f"| Expected echoed model | `{rd06['model']['expected_resolved_model_id']}` |",
        f"| Observed echoed model(s) | {', '.join(f'`{model}`' for model in rd06['model']['observed_resolved_models']) or 'none'} |",
        f"| Provider | `{rd06['model']['provider']}` |",
        f"| Corpus digest | {rd06['corpus_digest']} |",
        f"| Live out-of-sample decisions | {rd06['live_out_of_sample_n']} |",
        f"| Budget cap (USD) | {rd06['budget_cap_usd']} |",
        f"| Total spend (USD) | {rd06['total_cost_usd']} |",
        f"| Within budget cap | {rd06['within_budget_cap']} |",
        "",
    ]
    lines.extend(_verdict_lines(rd06["verdict"], rd06["verdict_detail"], rd06["verdict_reasons"]))
    lines.extend(
        [
            "The measured calls come from a labelled synthetic-corpus API exercise, so this report "
            "is explicitly `inconclusive` for live model selection. It documents calibration, "
            "abstention, schema validity, latency and cost without claiming deployable edge.",
            "",
            "## Captured-call metrics",
            "",
            "| Metric | Value |",
            "|---|---|",
            f"| Calls | {rd06['n_calls']} |",
            f"| Schema-valid calls | {rd06['n_schema_valid']} |",
            f"| Schema validity rate | {_fmt(rd06['schema_validity_rate'], 4)} |",
            f"| Decided calls | {rd06['n_decided']} |",
            f"| Abstention rate | {_fmt(rd06['abstention_rate'], 4)} |",
            f"| Coverage | {_fmt(rd06['coverage'], 4)} |",
            f"| Accuracy (decided) | {_fmt(rd06['accuracy'], 4)} |",
            f"| Brier | {_fmt(rd06['brier'])} |",
            f"| Brier baseline | {_fmt(rd06['brier_baseline'])} |",
            f"| Brier skill | {_fmt(rd06['brier_skill'])} |",
            f"| ECE (10-bin) | {_fmt(rd06['ece'])} |",
            f"| Day-blocked 95% CI (Brier skill) | ({_fmt(rd06['ci_low'])}, {_fmt(rd06['ci_high'])}) |",
            f"| Latency p50 (local-network, ms) | {rd06['latency_p50_ms']} |",
            f"| Latency p95 (local-network, ms) | {rd06['latency_p95_ms']} |",
            f"| Total cost (USD) | {rd06['total_cost_usd']} |",
            f"| Cost per decision (USD) | {rd06['cost_per_decision_usd']} |",
            "",
            "## Per-rubric breakdown",
            "",
            "| Rubric | Calls | Schema-valid | Decided | Abstention | Coverage | Brier | Brier skill | ECE (10-bin) | Latency p50 (local ms) | Latency p95 (local ms) | Cost (USD) |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|",
        ]
    )
    for rubric_id in RUBRIC_IDS:
        metric = rd06["per_rubric"][rubric_id]
        lines.append(
            f"| {rubric_id} | {metric['n_calls']} | {metric['n_schema_valid']} | {metric['n_decided']} | "
            f"{_fmt(metric['abstention_rate'], 4)} | {_fmt(metric['coverage'], 4)} | "
            f"{_fmt(metric['brier'])} | {_fmt(metric['brier_skill'])} | {_fmt(metric['ece'])} | "
            f"{metric['latency_p50_ms']} | {metric['latency_p95_ms']} | {metric['total_cost_usd']} |"
        )
    lines.extend(
        [
            "",
            "## Calibration gate (all 6 required)",
            "",
            "| # | Criterion | Result |",
            "|---|---|---|",
        ]
    )
    labels = {
        "n_live_out_of_sample_ge_200": "n >= 200 live out-of-sample",
        "out_of_sample": "genuinely out-of-sample capture (not the synthetic corpus)",
        "brier_skill_positive": "Brier skill > 0",
        "ece_le_0_10": "10-bin ECE <= 0.10",
        "coverage_ge_0_70": "coverage >= 0.70",
        "ci_low_positive": "day-blocked 95% CI low > 0",
    }
    for index, (name, label) in enumerate(labels.items(), start=1):
        passed = bool(rd06["calibration_gate"]["criteria"][name])
        lines.append(f"| {index} | {label} | {'PASS' if passed else 'FAIL'} |")
    lines.extend(
        [
            "",
            "## Model provenance and retirement",
            "",
            f"- Requested `{rd06['model']['requested_model_id']}`; observed resolved model(s): "
            f"{', '.join(f'`{model}`' for model in rd06['model']['observed_resolved_models']) or 'none'}; "
            f"provider(s): {', '.join(f'`{provider}`' for provider in rd06['model']['observed_providers']) or 'none'}.",
            "- `typesafe/jev-1.14` is retired per `D-034`; it is not called and is not an escalation path.",
            "- `z-ai/glm-5.3-flash` and `gpt-6.1-terra` are permanently banned per `D-033`; "
            "the client fails closed if either is requested.",
            "- Latency is a local-network measurement from this host, not a vendor SLA.",
            "",
            "## What would change this conclusion",
            "",
            "After deployment, the shadow-mode study must collect at least 200 live out-of-sample "
            "decisions, pass all 6 calibration gate criteria (n >= 200, genuinely out-of-sample, "
            "Brier skill > 0, 10-bin ECE <= 0.10, coverage >= 0.70, and a day-blocked 95% CI low > 0), "
            "and show a positive paired day-blocked 95% CI in RD-04. Only then may the entry size "
            "multiplier move off `1.0×`; until then `FINANCEBOT_SYSTEM1_ENABLED=false` and the "
            "deterministic path remains authoritative.",
            "",
        ]
    )
    text = "\n".join(lines)
    assert_no_secrets_in_text(text)
    return text


__all__ = [
    "EVAL_SCHEMA_VERSION",
    "MAX_W5_EVAL_BUDGET_USD",
    "MIN_LIVE_OOS_CALIBRATION_SAMPLES",
    "INCONCLUSIVE_VERDICT_DETAIL",
    "RD04_REQUESTED_MODEL",
    "RD04_EXPECTED_RESOLVED_MODEL",
    "RD04_PROVIDER",
    "RUBRIC_IDS",
    "assert_no_secrets_in_text",
    "build_eval_scenarios",
    "corpus_digest",
    "evaluate_rd04",
    "evaluate_rd06",
    "evaluate_snapshot",
    "render_rd04_markdown",
    "render_rd06_markdown",
]
