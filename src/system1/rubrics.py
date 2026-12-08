"""Three-way System 1 rubrics, veto-only decisions, and the entry-gate adapter
(SPEC-W5-02).

The deterministic engine owns price, size, exits and risk.  This module may only
answer three-way classification questions and turn a low-confidence or negative
answer into ``block_entry`` / ``recommend_exit`` / ``abstain``.  It must never
import ``src.broker``, construct ``OrderIntent``, or mutate any sizing input.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from .client import SystemOneRequest
from .triggers import Trigger, TriggerCollectionResult

RUBRIC_VERSION = "1.0.0"
DECISION_MIN_PROB = 0.60
ABSTAIN_MAX_PROB = 0.25


RUBRICS: dict[str, dict[str, Any]] = {
    "catalyst_authenticity": {
        "choices": ("authentic", "not_authentic", "abstain"),
        "evidence_required": ("event_id", "source_url", "event_time", "available_at"),
        "instructions": (
            "Is the claimed catalyst a real, material, entity-correct event that "
            "is new within its causal horizon?"
        ),
        "criteria": {
            "authentic": "Verified primary source, correct entity, material economic impact, new within causal horizon.",
            "not_authentic": "Unverified rumor, wrong entity, immaterial noise, or stale/already-priced event.",
            "abstain": "Insufficient or contradictory evidence to classify reliably.",
        },
    },
    "macro_regime_alignment": {
        "choices": ("aligned", "misaligned", "abstain"),
        "evidence_required": (),
        "instructions": (
            "Does the proposed exposure direction align with the current macro "
            "regime and the allocation's stated horizon?"
        ),
        "criteria": {
            "aligned": "Direction and horizon are consistent with the observed macro regime.",
            "misaligned": "Direction or horizon contradicts the observed macro regime.",
            "abstain": "Macro regime evidence is insufficient or contradictory.",
        },
    },
    "thesis_integrity": {
        "choices": ("intact", "broken", "abstain"),
        "evidence_required": (),
        "instructions": (
            "Is the held position's original thesis still intact after the new "
            "material event or invalidation signal?"
        ),
        "criteria": {
            "intact": "The original catalyst and causal chain remain valid.",
            "broken": "The catalyst is refuted, the regime flipped, or the stop premise failed.",
            "abstain": "The thesis cannot be classified reliably from available evidence.",
        },
    },
    "entity_disambiguation": {
        "choices": ("entity_a", "entity_b", "abstain"),
        "evidence_required": ("text", "candidates"),
        "instructions": (
            "Resolve the ambiguous mention to at most two canonical candidates; "
            "abstain when the text does not pin exactly one candidate."
        ),
        "criteria": {
            "entity_a": "The text unambiguously refers to candidate A.",
            "entity_b": "The text unambiguously refers to candidate B.",
            "abstain": "Candidates are indistinguishable, missing, or the text is insufficient.",
        },
    },
}

# -- SPEC-W7-05 signed offensive rubrics ------------------------------------
# Kept separate from ``RUBRICS`` (which stays exactly the four Wave 5
# rubrics pinned by test_rubric_three_way_decision_margins_and_abstain_
# boundaries).  All rubric helpers below resolve through ``_rubric_spec``,
# so the offensive rubrics are first-class while ``RUBRICS`` stays intact.
OFFENSIVE_RUBRICS: dict[str, dict[str, Any]] = {
    "catalyst_direction": {
        "choices": ("bullish_catalyst", "bearish_catalyst", "abstain"),
        "evidence_required": (),
        "instructions": (
            "Given the verified catalyst evidence, does it point bullish or "
            "bearish for the traded venue over its stated horizon? Abstain when "
            "the evidence is insufficient or equally balanced."
        ),
        "criteria": {
            "bullish_catalyst": "The catalyst credibly pressures price upward.",
            "bearish_catalyst": "The catalyst credibly pressures price downward.",
            "abstain": "The directional evidence is insufficient or contradictory.",
        },
    },
    "pm_resolution_signal": {
        "choices": ("resolves_yes", "resolves_no", "abstain"),
        "instructions": (
            "Given the primary-source evidence only (never market odds), does "
            "the event resolve toward YES or NO under the stated rules? "
            "Abstain when the evidence cannot pin the resolution direction."
        ),
        "criteria": {
            "resolves_yes": "The evidence points toward resolution on YES.",
            "resolves_no": "The evidence points toward resolution on NO.",
            "abstain": "The resolution direction cannot be classified reliably.",
        },
    },
    "crypto_crowding_regime": {
        "choices": ("squeeze_up", "squeeze_down", "abstain"),
        "evidence_required": (),
        "instructions": (
            "Classify the current crypto perpetual crowding regime from the "
            "positioning evidence: crowded shorts (squeeze-up risk) versus "
            "crowded longs (squeeze-down risk). Abstain when positioning is "
            "balanced or unknown."
        ),
        "criteria": {
            "squeeze_up": "Shorts are crowded; a squeeze upward is the dominant risk.",
            "squeeze_down": "Longs are crowded; a squeeze downward is the dominant risk.",
            "abstain": "Positioning evidence is balanced, missing, or contradictory.",
        },
    },
    "resolution_equivalence": {
        "choices": ("same", "different", "abstain"),
        "instructions": (
            "Compare the Polymarket and Kalshi resolution rules for the same "
            "event: source, deadline, and threshold must all match exactly for "
            "'same'. Abstain on any ambiguity; never infer equivalence."
        ),
        "criteria": {
            "same": "Source, deadline, and threshold all match exactly.",
            "different": "Any rule element differs or contradicts.",
            "abstain": "Rules are incomplete or ambiguous; equivalence unproven.",
        },
    },
}

ALL_RUBRICS: dict[str, dict[str, Any]] = {**RUBRICS, **OFFENSIVE_RUBRICS}


def _rubric_spec(rubric_id: str) -> dict[str, Any] | None:
    """Resolve a Wave 5 or offensive rubric spec; ``None`` when unknown."""
    return RUBRICS.get(rubric_id) or OFFENSIVE_RUBRICS.get(rubric_id)

# Rubrics whose first two choices carry an economically signed direction
# (positive / negative) and whose third choice is ``"abstain"``.
SIGNED_RUBRICS: dict[str, tuple[str, str, str]] = {
    "catalyst_direction": ("bullish_catalyst", "bearish_catalyst", "abstain"),
    "pm_resolution_signal": ("resolves_yes", "resolves_no", "abstain"),
    "crypto_crowding_regime": ("squeeze_up", "squeeze_down", "abstain"),
}


@dataclass(frozen=True)
class RubricVerdict:
    rubric_id: str
    rubric_version: str
    decision: str
    raw_choice: str | None
    probabilities: dict[str, float]
    p_best: float
    action: Literal["allow", "block_entry", "recommend_exit", "abstain", "resolve_entity"]
    resolved_entity_id: str | None
    model_id: str | None
    event_id: str | None
    reason: str


def _abstain_verdict(
    rubric_id: str,
    reason: str,
    *,
    event_id: str | None = None,
    model_id: str | None = None,
    raw_choice: str | None = None,
    probabilities: dict[str, float] | None = None,
    p_best: float = 0.0,
) -> RubricVerdict:
    return RubricVerdict(
        rubric_id=rubric_id,
        rubric_version=RUBRIC_VERSION,
        decision="abstain",
        raw_choice=raw_choice,
        probabilities=dict(probabilities or {}),
        p_best=float(p_best),
        action="abstain",
        resolved_entity_id=None,
        model_id=model_id,
        event_id=event_id,
        reason=reason,
    )


def _kill_engaged(kill_switch: object | None) -> bool:
    if kill_switch is None:
        return False
    try:
        return bool(kill_switch.is_engaged())
    except Exception:  # pragma: no cover - hostile double
        return True  # fail closed


def _canonical_state(state: object) -> tuple[str, ...]:
    if state is None:
        return ()
    if isinstance(state, str):
        return (state,)
    if isinstance(state, Mapping):
        return (json.dumps(dict(state), sort_keys=True, default=str, separators=(",", ":")),)
    if isinstance(state, (bytes, bytearray)):
        raise TypeError("state must be text or a mapping, not bytes")
    try:
        items = tuple(state)  # type: ignore[arg-type]
    except TypeError as exc:
        raise TypeError("state must be a string, mapping, or iterable") from exc
    rendered: list[str] = []
    for item in items:
        if isinstance(item, Mapping):
            rendered.append(json.dumps(dict(item), sort_keys=True, default=str, separators=(",", ":")))
        else:
            rendered.append(str(item))
    return tuple(rendered)


def build_rubric_request(
    rubric_id: str,
    state: object,
    *,
    model_id: str = "~perplexity/pplx-decider-latest",
    metadata: Mapping[str, Any] | None = None,
) -> SystemOneRequest:
    rubric = _rubric_spec(rubric_id)
    if rubric is None:
        raise ValueError(f"unknown rubric_id {rubric_id!r}")
    choices = tuple(rubric["choices"])
    if len(choices) != 3:
        raise ValueError(f"rubric {rubric_id!r} must define exactly 3 choices")
    criteria = tuple((choice, str(rubric["criteria"][choice])) for choice in choices)
    request_metadata: dict[str, Any] = {
        "rubric_id": rubric_id,
        "rubric_version": RUBRIC_VERSION,
    }
    request_metadata.update(dict(metadata or {}))
    return SystemOneRequest(
        model_id=model_id,
        question_key=rubric_id,
        instructions=str(rubric["instructions"]),
        state=_canonical_state(state),
        choices=choices,  # type: ignore[arg-type]
        criteria=criteria,
        metadata=request_metadata,
    )


def map_choice_decision(
    rubric_id: str,
    choice_probabilities: Mapping[str, float],
    *,
    min_prob: float = DECISION_MIN_PROB,
    max_abstain_prob: float = ABSTAIN_MAX_PROB,
) -> tuple[str, float]:
    """Apply the calibrated 3-way margin; any malformed input abstains."""
    rubric = _rubric_spec(rubric_id)
    if rubric is None or not isinstance(choice_probabilities, Mapping):
        return "abstain", 0.0
    choices = tuple(rubric["choices"])
    probabilities: dict[str, float] = {}
    for choice in choices:
        value = choice_probabilities.get(choice)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return "abstain", 0.0
        number = float(value)
        if not math.isfinite(number) or not 0.0 <= number <= 1.0:
            return "abstain", 0.0
        probabilities[choice] = number
    if not 0.99 <= sum(probabilities.values()) <= 1.01:
        return "abstain", 0.0  # not a 3-way distribution: fail closed
    best = max(choices, key=lambda choice: (probabilities[choice], -choices.index(choice)))
    p_best = probabilities[best]
    if (
        best != "abstain"
        and p_best >= float(min_prob)
        and probabilities["abstain"] <= float(max_abstain_prob)
    ):
        return best, p_best
    return "abstain", p_best


def map_verdict_action(rubric_id: str, decision: str) -> Literal[
    "allow", "block_entry", "recommend_exit", "abstain", "resolve_entity"
]:
    """Veto-only action map: no label can enlarge an entry."""
    rubric = _rubric_spec(rubric_id)
    if rubric is not None and decision not in rubric["choices"]:
        return "abstain"  # label does not belong to this rubric: fail closed
    if decision in ("not_authentic", "misaligned"):
        return "block_entry"
    if decision == "broken":
        return "recommend_exit"
    if decision in ("authentic", "aligned", "intact"):
        return "allow"
    if decision in ("entity_a", "entity_b"):
        return "resolve_entity"
    # SPEC-W7-05 signed offensive labels: positive -> allow, negative ->
    # block_entry.  Crowding and parity rubrics veto symmetrically: an
    # adverse regime / mismatched rules never permit an entry.
    if decision in ("bullish_catalyst", "resolves_yes", "squeeze_up", "same"):
        return "allow"
    if decision in ("bearish_catalyst", "resolves_no", "squeeze_down", "different"):
        return "block_entry"
    return "abstain"


def signed_conviction_score(verdict: object) -> float:
    """Signed directional conviction in ``[-1.0, +1.0]`` (SPEC-W7-05).

    Returns ``p_pos - p_neg`` for the signed rubrics (``catalyst_direction``,
    ``pm_resolution_signal``, ``crypto_crowding_regime``) when
    ``p_abstain <= 0.25`` and ``max(p_pos, p_neg) >= 0.60``; otherwise
    ``0.0``.  Missing/invalid probabilities and non-signed rubrics (the four
    Wave 5 rubrics and the cross-venue ``resolution_equivalence`` parity
    rubric) always fail closed to ``0.0`` — never a directional lean.
    """
    if isinstance(verdict, Mapping):
        rubric_id = verdict.get("rubric_id")
        probabilities = verdict.get("probabilities")
        if probabilities is None:
            probabilities = verdict.get("choice_probabilities")
    else:
        rubric_id = getattr(verdict, "rubric_id", None)
        probabilities = getattr(verdict, "probabilities", None)
        if probabilities is None:
            probabilities = getattr(verdict, "choice_probabilities", None)
    if rubric_id not in SIGNED_RUBRICS or not isinstance(probabilities, Mapping):
        return 0.0
    pos, neg, abstain = SIGNED_RUBRICS[rubric_id]  # type: ignore[index]
    values: dict[str, float] = {}
    for choice in (pos, neg, abstain):
        value = probabilities.get(choice)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0.0
        number = float(value)
        if not math.isfinite(number) or not 0.0 <= number <= 1.0:
            return 0.0
        values[choice] = number
    if not 0.99 <= sum(values.values()) <= 1.01:
        return 0.0  # not a 3-way distribution: fail closed
    p_pos, p_neg, p_abstain = values[pos], values[neg], values[abstain]
    if p_abstain > ABSTAIN_MAX_PROB or max(p_pos, p_neg) < DECISION_MIN_PROB:
        return 0.0
    score = p_pos - p_neg
    if not math.isfinite(score):
        return 0.0
    return float(min(1.0, max(-1.0, score)))


def _evidence_value(state: object, field_name: str) -> object:
    if isinstance(state, Mapping):
        return state.get(field_name)
    return getattr(state, field_name, None)


def _missing_evidence(state: object, fields: Sequence[str]) -> tuple[str, ...]:
    missing: list[str] = []
    for field_name in fields:
        value = _evidence_value(state, field_name)
        if value is None or (isinstance(value, str) and not value.strip()):
            missing.append(field_name)
    return tuple(missing)


def _response_fields(response: object) -> tuple[dict[str, float] | None, str | None, str | None]:
    if isinstance(response, Mapping):
        probabilities = response.get("choice_probabilities")
        choice = response.get("choice")
        model_id = response.get("model_id")
    else:
        probabilities = getattr(response, "choice_probabilities", None)
        choice = getattr(response, "choice", None)
        model_id = getattr(response, "model_id", None)
    if not isinstance(probabilities, Mapping):
        return None, choice if isinstance(choice, str) else None, (
            model_id if isinstance(model_id, str) else None
        )
    return (
        {str(key): value for key, value in probabilities.items()},
        choice if isinstance(choice, str) else None,
        model_id if isinstance(model_id, str) else None,
    )


def _decision_reason(
    best: str,
    p_best: float,
    probabilities: Mapping[str, float],
    *,
    min_prob: float,
    max_abstain_prob: float,
) -> str:
    if best == "abstain":
        return "model_abstain"
    if p_best < float(min_prob):
        return "below_min_prob"
    if probabilities.get("abstain", 0.0) > float(max_abstain_prob):
        return "abstain_probability_too_high"
    return f"decision:{best}"


def evaluate_rubric(
    rubric_id: str,
    state: object,
    *,
    client: object,
    kill_switch: object | None = None,
    model_id: str = "~perplexity/pplx-decider-latest",
) -> RubricVerdict:
    """Evaluate one rubric; all failures collapse to ``abstain`` (zero raises)."""
    if _kill_engaged(kill_switch):
        return _abstain_verdict(rubric_id, "kill_switch")
    rubric = _rubric_spec(rubric_id)
    if rubric is None:
        return _abstain_verdict(rubric_id, "unknown_rubric")
    event_id: str | None = None
    if rubric_id == "catalyst_authenticity":
        missing = _missing_evidence(state, rubric["evidence_required"])
        if missing:
            return _abstain_verdict(
                rubric_id, f"missing_evidence:{','.join(missing)}"
            )
        raw_event_id = _evidence_value(state, "event_id")
        event_id = str(raw_event_id).strip()
        if not event_id:
            return _abstain_verdict(rubric_id, "missing_evidence:event_id")
    try:
        request = build_rubric_request(rubric_id, state, model_id=model_id)
        response = client.decide(request)
    except Exception as exc:  # never crash the trading loop
        return _abstain_verdict(
            rubric_id, f"client_error:{type(exc).__name__}", event_id=event_id
        )
    probabilities, raw_choice, response_model = _response_fields(response)
    if probabilities is None:
        return _abstain_verdict(
            rubric_id, "invalid_response", event_id=event_id, model_id=response_model
        )
    best, p_best = map_choice_decision(rubric_id, probabilities)
    decision = best
    reason = _decision_reason(
        best,
        p_best,
        probabilities,
        min_prob=DECISION_MIN_PROB,
        max_abstain_prob=ABSTAIN_MAX_PROB,
    )
    action = map_verdict_action(rubric_id, decision)
    if rubric_id == "entity_disambiguation" and action == "resolve_entity":
        # A bare label cannot name a candidate; the typed seam owns that.
        decision, action, reason = "abstain", "abstain", "requires_disambiguate_entity"
    return RubricVerdict(
        rubric_id=rubric_id,
        rubric_version=RUBRIC_VERSION,
        decision=decision,
        raw_choice=raw_choice,
        probabilities=probabilities,
        p_best=p_best,
        action=action,
        resolved_entity_id=None,
        model_id=response_model or model_id,
        event_id=event_id,
        reason=reason,
    )


def _candidate_field(candidate: object, field_name: str) -> object:
    if isinstance(candidate, Mapping):
        return candidate.get(field_name)
    return getattr(candidate, field_name, None)


def disambiguate_entity(
    text: str,
    candidates: Sequence[object],
    *,
    client: object,
    kill_switch: object | None = None,
    event_id: str | None = None,
    cache: MutableMapping[object, RubricVerdict] | None = None,
    model_id: str = "~perplexity/pplx-decider-latest",
) -> RubricVerdict:
    """Optional 4th rubric over Wave 3 ``AmbiguousEntity.candidates``."""
    if _kill_engaged(kill_switch):
        return _abstain_verdict("entity_disambiguation", "kill_switch", event_id=event_id)
    if not isinstance(text, str) or not text.strip():
        return _abstain_verdict(
            "entity_disambiguation", "missing_evidence:text", event_id=event_id
        )
    try:
        items = tuple(candidates)
    except TypeError:
        return _abstain_verdict(
            "entity_disambiguation", "invalid_candidates", event_id=event_id
        )
    if len(items) < 1 or len(items) > 2:
        return _abstain_verdict(
            "entity_disambiguation",
            f"candidate_count:{len(items)}",
            event_id=event_id,
        )
    ordered = sorted(
        items,
        key=lambda candidate: (
            str(_candidate_field(candidate, "entity_id") or ""),
            str(_candidate_field(candidate, "ticker") or ""),
            str(_candidate_field(candidate, "legal_name") or ""),
        ),
    )
    entity_ids = [str(_candidate_field(candidate, "entity_id") or "").strip() for candidate in ordered]
    if any(not entity_id for entity_id in entity_ids):
        return _abstain_verdict(
            "entity_disambiguation", "invalid_candidates", event_id=event_id
        )
    cache_key = (event_id, RUBRIC_VERSION) if event_id else None
    if cache is not None and cache_key is not None:
        cached = cache.get(cache_key)
        if isinstance(cached, RubricVerdict):
            return cached
    state = {
        "text": text,
        "candidates": tuple(
            {
                "label": "entity_a" if index == 0 else "entity_b",
                "entity_id": entity_id,
                "ticker": _candidate_field(candidate, "ticker"),
                "legal_name": _candidate_field(candidate, "legal_name"),
            }
            for index, (candidate, entity_id) in enumerate(zip(ordered, entity_ids))
        ),
    }
    try:
        request = build_rubric_request("entity_disambiguation", state, model_id=model_id)
        response = client.decide(request)
    except Exception as exc:  # never crash the trading loop
        verdict = _abstain_verdict(
            "entity_disambiguation",
            f"client_error:{type(exc).__name__}",
            event_id=event_id,
        )
        if cache is not None and cache_key is not None:
            cache[cache_key] = verdict
        return verdict
    probabilities, raw_choice, response_model = _response_fields(response)
    if probabilities is None:
        return _abstain_verdict(
            "entity_disambiguation", "invalid_response", event_id=event_id
        )
    best, p_best = map_choice_decision("entity_disambiguation", probabilities)
    decision = best
    reason = _decision_reason(
        best,
        p_best,
        probabilities,
        min_prob=DECISION_MIN_PROB,
        max_abstain_prob=ABSTAIN_MAX_PROB,
    )
    resolved: str | None = None
    action: Literal["abstain", "resolve_entity"] = "abstain"
    if decision == "entity_a":
        resolved, action = entity_ids[0], "resolve_entity"
    elif decision == "entity_b":
        if len(entity_ids) < 2:
            decision, reason = "abstain", "candidate_count:1"
        else:
            resolved, action = entity_ids[1], "resolve_entity"
    verdict = RubricVerdict(
        rubric_id="entity_disambiguation",
        rubric_version=RUBRIC_VERSION,
        decision=decision,
        raw_choice=raw_choice,
        probabilities=probabilities,
        p_best=p_best,
        action=action,
        resolved_entity_id=resolved,
        model_id=response_model or model_id,
        event_id=event_id,
        reason=reason,
    )
    if cache is not None and cache_key is not None:
        cache[cache_key] = verdict
    return verdict


class SystemOneEntryGate:
    """Thin entry-only adapter; may veto, never size, price, or exit.

    ``triggers_provider`` is optional but required to enable evaluation: when
    supplied, it is called with the entry context and must return a
    ``TriggerCollectionResult``, an iterable of ``Trigger`` objects, or
    ``None``/an empty result to mean "no trigger".  When it is omitted the gate
    is INERT (returns ``None`` with zero model calls) -- it can never turn the
    executor's periodic entry attempt into per-symbol polling.  A caller that
    wants a manual evaluation supplies a provider returning a ``MANUAL`` trigger.
    """

    def __init__(
        self,
        *,
        client: object,
        kill_switch: object | None = None,
        triggers_provider: object | None = None,
        model_id: str = "~perplexity/pplx-decider-latest",
        calibrator: object | None = None,
    ) -> None:
        self.client = client
        self.kill_switch = kill_switch
        self.triggers_provider = triggers_provider
        self.model_id = model_id
        self.calibrator = calibrator
        self._catalyst_cache: dict[tuple[str, str], RubricVerdict] = {}

    def _provider_triggers(self, context: Mapping[str, Any]) -> tuple[Trigger, ...]:
        provider = self.triggers_provider
        if provider is None:
            return ()  # no trigger source configured: stay inert, never poll
        try:
            if callable(provider):
                result = provider(**dict(context))
            else:
                collect = getattr(provider, "collect_triggers", None)
                if not callable(collect):
                    return ()
                result = collect(**dict(context))
        except Exception:
            return ()
        if result is None:
            return ()
        if isinstance(result, TriggerCollectionResult):
            return result.triggers
        if isinstance(result, Trigger):
            return (result,)
        try:
            return tuple(trigger for trigger in result if isinstance(trigger, Trigger))
        except TypeError:
            return ()

    def evaluate_entry(
        self,
        *,
        symbol: str,
        target: object,
        allocation: object,
        breakdown: object | None,
        now: object,
        current_weight: float,
        desired_delta_weight: float,
    ) -> RubricVerdict | None:
        if _kill_engaged(self.kill_switch):
            return _abstain_verdict("catalyst_authenticity", "kill_switch")
        context = {
            "symbol": symbol,
            "target": target,
            "allocation": allocation,
            "breakdown": breakdown,
            "now": now,
            "current_weight": current_weight,
            "desired_delta_weight": desired_delta_weight,
        }
        triggers = self._provider_triggers(context)
        wanted = str(symbol).strip().upper()
        triggers = tuple(
            trigger for trigger in triggers
            if str(trigger.symbol).strip().upper() == wanted
        )
        if not triggers:
            return None  # no trigger for this symbol: never poll the model
        metadata: dict[str, Any] = {}
        for trigger in triggers:
            for key in ("event_id", "source_url", "event_time", "available_at"):
                if key in trigger.detail and key not in metadata:
                    metadata[key] = trigger.detail[key]
            if trigger.event_id and "event_id" not in metadata:
                metadata["event_id"] = trigger.event_id
        catalyst_state = dict(metadata)
        catalyst_state.update({
            "symbol": symbol,
            "current_weight": current_weight,
            "desired_delta_weight": desired_delta_weight,
        })
        macro_state = {
            "symbol": symbol,
            "regime": getattr(allocation, "regime", None) or getattr(target, "regime", None),
            "target_weight": getattr(target, "target_weight", None),
            "horizon_days": getattr(target, "horizon_days", None),
            "expected_return": getattr(target, "expected_return", None),
            "current_weight": current_weight,
            "desired_delta_weight": desired_delta_weight,
            "breakdown": (
                breakdown.to_dict()
                if hasattr(breakdown, "to_dict")
                else dict(breakdown) if isinstance(breakdown, Mapping) else None
            ),
        }
        verdicts = [
            evaluate_rubric(
                "catalyst_authenticity",
                catalyst_state,
                client=self.client,
                kill_switch=self.kill_switch,
                model_id=self.model_id,
            ),
            evaluate_rubric(
                "macro_regime_alignment",
                macro_state,
                client=self.client,
                kill_switch=self.kill_switch,
                model_id=self.model_id,
            ),
        ]
        for verdict in verdicts:
            if verdict.action == "block_entry":
                return verdict
        for verdict in verdicts:
            if verdict.action in ("abstain", "recommend_exit"):
                return verdict
        if verdicts:
            return verdicts[0]
        return _abstain_verdict("macro_regime_alignment", "no_applicable_rubric")

    def evaluate_catalyst(
        self,
        *,
        rubric_id: str,
        state: Mapping[str, Any],
        event_id: str | None = None,
        now: object = None,
    ) -> RubricVerdict:
        """Evaluate one catalyst rubric with kill-switch + verdict caching.

        Kill-switch first (zero API calls), then in-memory cache by
        ``(rubric_id, event_id.strip())`` when ``event_id`` is a non-empty
        string.  Only real model verdicts are cached -- transient
        ``client_error:*`` and ``kill_switch`` abstentions are never cached
        so a later pass can retry.
        """
        del now  # accepted for call-site symmetry; verdicts are PIT state-driven
        if _kill_engaged(self.kill_switch):
            return _abstain_verdict(rubric_id, "kill_switch", event_id=event_id)
        cache_key: tuple[str, str] | None = None
        if isinstance(event_id, str) and event_id.strip():
            cache_key = (rubric_id, event_id.strip())
            cached = self._catalyst_cache.get(cache_key)
            if isinstance(cached, RubricVerdict):
                return cached
        verdict = evaluate_rubric(
            rubric_id,
            state,
            client=self.client,
            kill_switch=self.kill_switch,
            model_id=self.model_id,
        )
        if cache_key is not None:
            reason = str(getattr(verdict, "reason", "") or "")
            if reason != "kill_switch" and not reason.startswith("client_error:"):
                # Bounded cache: evict oldest entries past 2048.
                while len(self._catalyst_cache) >= 2048:
                    oldest = next(iter(self._catalyst_cache))
                    del self._catalyst_cache[oldest]
                self._catalyst_cache[cache_key] = verdict
        return verdict

    def entry_size_multiplier(
        self,
        verdict: RubricVerdict | None,
        *,
        now: object,
        is_exit: bool = False,
    ) -> float:
        """Calibrated entry-size multiplier, fail-closed to ``1.0``."""
        if bool(is_exit) or self.calibrator is None or verdict is None:
            return 1.0
        if getattr(verdict, "action", None) != "allow":
            return 1.0
        try:
            raw = self.calibrator.entry_size_multiplier(  # type: ignore[attr-defined]
                rubric_id=getattr(verdict, "rubric_id", None),
                p_best=getattr(verdict, "p_best", 0.0),
                now=now,
                is_exit=is_exit,
                model_id=getattr(verdict, "model_id", None) or self.model_id,
            )
        except Exception:
            return 1.0
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return 1.0
        value = float(raw)
        if not math.isfinite(value):
            return 1.0
        return float(min(1.5, max(0.5, value)))


__all__ = [
    "ABSTAIN_MAX_PROB",
    "DECISION_MIN_PROB",
    "RUBRICS",
    "RUBRIC_VERSION",
    "ALL_RUBRICS",
    "OFFENSIVE_RUBRICS",
    "SIGNED_RUBRICS",
    "RubricVerdict",
    "SystemOneEntryGate",
    "build_rubric_request",
    "disambiguate_entity",
    "evaluate_rubric",
    "map_choice_decision",
    "map_verdict_action",
    "signed_conviction_score",
]
