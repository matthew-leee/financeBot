"""Unified real capped bake-off evaluation (SPEC-W4-03). Pure/offline: re-validates
every call with validate_json_output and recomputes metrics from measured usage."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Mapping

from src.llm.ledger import compute_actual_cost_usd
from src.llm.models import ModelSpec, Role, SchemaValidationError, Usage
from src.llm.prompts import SCHEMA_VERSION, TEMPLATE_VERSION, _SCHEMA_BY_ROLE, validate_json_output
from src.llm.router import BANNED_MODELS, DEFAULT_CATALOG, Router

BAKEOFF_SCHEMA_VERSION = "1.0.0"
MIN_JSON_VALIDITY: float = 0.98
MIN_ENTITY_PRECISION: float = 0.95
MAX_BAKEOFF_BUDGET_USD = Decimal("0.35")
TIER_A_CANDIDATES = ("deepseek/deepseek-v4.1-flash-1017", "meta/muse-ember")
TIER_B_PRIMARY_MODEL = "agy/gemini-4-carbon-high"
TIER_B_OPENROUTER_FALLBACKS = ("google/gemini-4-carbon", "meta/muse-ember", "deepseek/deepseek-v4.1-flash-1017")
_CANONICAL = frozenset({"INTRADAY", "DAYS_1_5", "WEEKS_1_4", "MONTHS_1_12", "STRUCTURAL"})
_ROLES: tuple[Role, ...] = ("digestor", "sentiment", "curator", "strategist")

DEFAULT_BAKEOFF_SNAPSHOT_PATH = Path(__file__).resolve().parent / "data" / "w4_bakeoff_snapshot.json"


def load_default_bakeoff_snapshot(path: Path | None = None) -> dict[str, Any] | None:
    """Load the bundled production bake-off snapshot (fail closed to None)."""
    target = Path(path) if path is not None else DEFAULT_BAKEOFF_SNAPSHOT_PATH
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 -- fail closed to BLOCKED upstream
        return None
    return data if isinstance(data, dict) else None

# Wave 3 horizon cues in filter.py priority order (one alternation per horizon).
_HORIZONS = (
    ("STRUCTURAL", r"structural(?:ly)?|secular|permanent(?:ly)?|bankruptcy|bankrupt|receivership|delist(?:ed|ing)?|regime\s+change|overhaul|transformation|long[- ]term|long[- ]run|multi[- ]years?|decades?|irreversible|paradigm\s+shift"),
    ("MONTHS_1_12", r"months?|next\s+years?|years?\s+ahead|fiscal\s+years?|year[- ]long|over\s+the\s+next\s+year|through\s+next\s+year|annual(?:ly)?|next\s+quarters?"),
    ("WEEKS_1_4", r"weeks?|next\s+weeks?|outlook|guidance|upgrades?|upgraded|upgrading|downgrades?|downgraded|downgrading|price\s+targets?|analysts?|forecasts?|forecasting|overweights?|underweights?|initiates?|initiated"),
    ("DAYS_1_5", r"days?|tomorrow|this\s+weeks?|earnings|quarterly\s+results|earnings\s+results|financial\s+results|annual\s+results|monthly\s+results|announc(?:e|es|ed|ement|ing)?|files\s+(?:its\s+|the\s+)?report|files\s+for\s+(?:chapter|bankruptcy)|filed\s+for\s+(?:chapter|bankruptcy)|sec\s+filing|conference\s+call|within\s+days?"),
    ("INTRADAY", r"today(?:'s)?|intraday|this\s+morning|this\s+afternoon|breaking|flash|live\s+trading|live\s+market|jumps?|jumped|jumping|rall(?:y|ies|ied|ying)|plung(?:e|es|ed|ing)|surge(?:s|d)?|surging|drops?|dropped|dropping|falls?|fell|falling|rises?|rose|rising|tumbles?|tumbled|tumbling|spikes?|spiked|spiking|trading\s+halt|intraday\s+trading|after[- ]hours\s+trading|pre[- ]market\s+trading|minutes?|hours?|immediate(?:ly)?|right\s+now"),
)
_HORIZON_PATTERNS = tuple((h, re.compile(r"(?<![A-Za-z0-9])(?:" + p + r")(?![A-Za-z0-9])", re.IGNORECASE)) for h, p in _HORIZONS)


def _classify_horizon_from_text(text: str) -> str | None:
    for horizon, pattern in _HORIZON_PATTERNS:
        if pattern.search(text):
            return horizon
    return None


def load_wave3_bakeoff_corpus(rd01_path: Path, rd08_path: Path) -> list[dict[str, Any]]:
    """94 RD-01 pass events + 6 RD-08 resolve headlines = 100 deterministic events."""
    rd01 = json.loads(Path(rd01_path).read_text(encoding="utf-8"))
    rd08 = json.loads(Path(rd08_path).read_text(encoding="utf-8"))
    corpus = [{
        "event_id": e["event_id"], "source": e["source"], "available_at": e["available_at"],
        "entity_ids": list(e.get("entity_ids") or []), "title": e.get("title") or "",
        "body": e.get("body") or "", "gold_entities": list(e.get("entity_ids") or []),
        "gold_causal_horizon": (e.get("rubric_scores") or {}).get("causal_horizon") or "UNCLASSIFIED",
    } for e in rd01["events"] if e.get("human_label") == "pass"]
    resolved = [h for h in rd08["fixture_classes"]["psq_vs_psqh"]["headlines"]
                if h.get("expected_outcome") == "resolve"][:6]
    for h in resolved:
        ids = [h["expected_entity_id"]] if h.get("expected_entity_id") else []
        corpus.append({
            "event_id": h["id"], "source": "gdelt", "available_at": rd08.get("as_of") or "2026-04-01T15:00:00+00:00",
            "entity_ids": ids, "title": h.get("text") or "", "body": "", "gold_entities": ids,
            "gold_causal_horizon": _classify_horizon_from_text(h.get("text") or "") or "INTRADAY",
        })
    return corpus


def _symbol_of(entity_id: str) -> str:
    return entity_id.split(":")[-1].upper()


def _ordered_symbols(corpus: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for ev in corpus:
        for ent in ev.get("gold_entities") or []:
            s = _symbol_of(ent)
            if s not in out:
                out.append(s)
    return out


def _titles_for(corpus: list[dict[str, Any]], sym: str) -> list[str]:
    return [ev["title"] for ev in corpus if sym in [_symbol_of(e) for e in (ev.get("gold_entities") or [])]][:3]


def build_sentiment_scenarios(corpus: list[dict[str, Any]]) -> list[dict[str, Any]]:
    distinct = _ordered_symbols(corpus)
    if not distinct:
        raise ValueError("corpus has no symbols")
    extended = [distinct[i % len(distinct)] for i in range(10)]  # cycle: <10 distinct tickers
    return [{"scenario_id": f"sentiment-{i}", "symbols": batch,
             "contexts": [{"symbol": s, "news": _titles_for(corpus, s) or [f"No recent headlines for {s}"]} for s in batch],
             "gold_symbols": list(batch)} for i, batch in enumerate([extended[:5], extended[5:]])]


def build_curator_scenarios(corpus: list[dict[str, Any]]) -> list[dict[str, Any]]:
    distinct = _ordered_symbols(corpus)
    if not distinct:
        raise ValueError("corpus has no symbols")
    digests = [{"event_id": e["event_id"], "title": e["title"], "horizon": e["gold_causal_horizon"]} for e in corpus[:5]]
    return [{"scenario_id": f"curator-{i}", "quant": [{"symbol": s, "sector": f"sector_{j % 3}", "score": float(90 - j * 5)} for j, s in enumerate(distinct)],
             "macro": {"regime": "risk_aware" if i == 0 else "neutral"}, "intel_digests": digests,
             "target_size": t, "max_per_sector": 3, "available_symbols": list(distinct),
             "gold_symbols": list(distinct)} for i, t in enumerate((5, 4))]


def build_strategist_scenarios(corpus: list[dict[str, Any]]) -> list[dict[str, Any]]:
    distinct = _ordered_symbols(corpus)
    if not distinct:
        raise ValueError("corpus has no symbols")
    s0, s1 = distinct[0], distinct[1] if len(distinct) > 1 else distinct[0]
    return [{"scenario_id": "strategist-0", "symbol": s0, "mode": "consult", "research": {"news": _titles_for(corpus, s0)}, "gold_symbol": s0, "gold_symbols": [s0]},
            {"scenario_id": "strategist-1", "symbol": s1, "mode": "reentry", "research": {"news": _titles_for(corpus, s1)}, "gold_symbol": s1, "gold_symbols": [s1]}]


@dataclass(frozen=True)
class ModelMetrics:
    role: Role
    model_id: str
    total_calls: int
    valid_json_calls: int
    total_items: int
    json_validity: float
    entity_precision: float
    entity_recall: float
    causal_horizon_accuracy: float | None
    grounding_rate: float
    hallucination_rate: float
    latency_p50_ms: int
    latency_p95_ms: int
    cache_hit_rate: Decimal
    total_cost_usd: Decimal
    cost_per_successful_decision_usd: Decimal
    cost_per_1k_items_usd: Decimal
    passed_quality_floor: bool
    status: str
    failure_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class RoleEligibility:
    role: Role
    model_id: str
    status: str  # ELIGIBLE | BLOCKED
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class FallbackEconomics:
    model_id: str
    avg_prompt_tokens: int
    avg_completion_tokens: int
    estimated_cost_per_call_usd: Decimal
    price_in_per_m: Decimal
    price_out_per_m: Decimal


@dataclass(frozen=True)
class BakeoffEvaluation:
    schema_version: str
    captured_at: str
    budget_cap_usd: Decimal
    template_version: str
    schema_version_prompts: str
    corpus_digest: str
    metrics: tuple[ModelMetrics, ...]
    role_eligibility: dict[Role, RoleEligibility]
    tier_b_fallback_economics: tuple[FallbackEconomics, ...]
    within_budget_cap: bool
    total_openrouter_spend_usd: Decimal


def _to_decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool) or value is None:
        raise ValueError(f"expected Decimal, got {value!r}")
    return Decimal(str(value)) if isinstance(value, float) else Decimal(value) if isinstance(value, int) else Decimal(str(value))


def _percentile(vals: list[int], pct: float) -> int:
    if not vals:
        return 0
    return int(vals[min(max(math.ceil(pct / 100 * len(vals)), 1), len(vals)) - 1])


def _eligibility_for(role: Role, primary: str, match: ModelMetrics | None) -> RoleEligibility:
    if match is None or match.total_calls == 0:
        return RoleEligibility(role=role, model_id=primary, status="BLOCKED",
                               reasons=(f"role {role!r} not benchmarked: primary {primary!r} has 0 calls",))
    if not match.passed_quality_floor:
        return RoleEligibility(role=role, model_id=primary, status="BLOCKED", reasons=match.failure_reasons or ("quality floor failed",))
    return RoleEligibility(role=role, model_id=primary, status="ELIGIBLE", reasons=())


def evaluate_snapshot(snapshot: Mapping[str, Any], *, catalog: Mapping[str, ModelSpec] | None = None) -> BakeoffEvaluation:
    if not isinstance(snapshot, Mapping):
        raise ValueError("snapshot must be a mapping")
    for key in ("schema_version", "captured_at", "budget_cap_usd", "template_version", "schema_version_prompts", "corpus_digest", "runs"):
        if key not in snapshot:
            raise ValueError(f"snapshot missing field: {key}")
    if snapshot["schema_version"] != BAKEOFF_SCHEMA_VERSION:
        raise ValueError(f"unsupported bakeoff schema_version: {snapshot['schema_version']!r}")
    cap = _to_decimal(snapshot["budget_cap_usd"])
    cats = dict(DEFAULT_CATALOG) if catalog is None else dict(catalog)
    if not isinstance(snapshot["runs"], list):
        raise ValueError("runs must be a list")
    metrics: list[ModelMetrics] = []
    openrouter_total = Decimal("0")
    tb_prompt = tb_completion = tb_calls = 0
    router = Router()
    for run in snapshot["runs"]:
        role, model_id, calls = run["role"], run["model_id"], run.get("calls") or []
        if role not in _ROLES:
            raise ValueError(f"unknown role: {role!r}")
        _mid_lower = str(model_id).lower()
        if model_id in BANNED_MODELS or "glm-5.3-flash" in _mid_lower or "gpt-6.1-terra" in _mid_lower:
            raise ValueError(f"model is permanently banned (D-033): {model_id!r}")
        spec = cats.get(model_id)
        if spec is None:
            raise ValueError(f"model not in verified catalog: {model_id!r}")
        valid, tp, fp, fn = 0, 0, 0, 0
        cited, hits, h_ok, h_total = 0, 0, 0, 0
        latencies: list[int] = []
        p_tokens = c_tokens = cached_tokens = 0
        cost_total = Decimal("0")
        total_items = 0
        for call in calls:
            u = call.get("usage") or {}
            usage = Usage(prompt_tokens=int(u.get("prompt_tokens", 0)), completion_tokens=int(u.get("completion_tokens", 0)),
                          cached_tokens=int(u.get("cached_tokens", 0)), cache_write_tokens=int(u.get("cache_write_tokens", 0)),
                          reasoning_tokens=int(u.get("reasoning_tokens", 0)),
                          provider_cost_usd=(_to_decimal(u["provider_cost_usd"]) if u.get("provider_cost_usd") is not None else None))
            cost = compute_actual_cost_usd(usage, spec)
            cost_total += cost
            if spec.provider == "openrouter":
                openrouter_total += cost
            p_tokens += usage.prompt_tokens
            c_tokens += usage.completion_tokens
            cached_tokens += usage.cached_tokens
            latencies.append(int(call.get("latency_ms", 0)))
            input_ids, input_syms = list(call.get("input_event_ids") or []), list(call.get("input_symbols") or [])
            gold_by_id, gold_h, gold_syms = call.get("gold_entities_by_event_id") or {}, call.get("gold_horizons_by_event_id") or {}, list(call.get("gold_symbols") or [])
            gold_set = set(gold_syms)
            total_items += len(input_ids) if role == "digestor" else len(input_syms)
            try:
                parsed = validate_json_output(call["raw_text"], _SCHEMA_BY_ROLE[role]) if isinstance(call.get("raw_text"), str) else None
            except (SchemaValidationError, ValueError, TypeError, OverflowError, RecursionError):
                parsed = None
            if parsed is None:
                if role == "digestor":
                    for eid in input_ids:
                        fn += len(set(gold_by_id.get(eid) or []))
                else:
                    fn += len(gold_set)
                continue
            valid += 1
            if role == "digestor":
                seen = set()
                for b in parsed.get("briefs") or []:
                    eid, emitted = b.get("event_id"), set(b.get("entities") or [])
                    cited += 1
                    seen.add(eid)
                    if eid not in set(input_ids):
                        fp += len(emitted)
                        continue
                    hits += 1
                    gold = set(gold_by_id.get(eid) or [])
                    tp += len(emitted & gold)
                    fp += len(emitted - gold)
                    fn += len(gold - emitted)
                    if gold_h.get(eid) in _CANONICAL:
                        h_total += 1
                        h_ok += int(_classify_horizon_from_text(b.get("summary") or "") == gold_h.get(eid))
                for eid in input_ids:
                    if eid not in seen:
                        fn += len(set(gold_by_id.get(eid) or []))
            else:
                key = "scores" if role == "sentiment" else "selected" if role == "curator" else None
                items = parsed.get(key) if key else [{"symbol": parsed.get("symbol")}]
                seen = set()
                for it in items:
                    sym = it.get("symbol")
                    cited += 1
                    seen.add(sym)
                    hits += int(sym in set(input_syms))
                    tp += int(sym in gold_set)
                    fp += int(sym not in gold_set)
                fn += len(gold_set - seen)
        jv = valid / len(calls) if calls else 0.0
        precision = tp / (tp + fp) if (tp + fp) else 0.0
        recall = tp / (tp + fn) if (tp + fn) else 0.0
        grounding = hits / cited if cited else 0.0
        horizon = (h_ok / h_total) if (role == "digestor" and h_total) else None
        latencies.sort()
        failures = tuple(f for f, bad in (
            (f"json_validity {jv:.4f} < {MIN_JSON_VALIDITY}", jv < MIN_JSON_VALIDITY),
            (f"entity_precision {precision:.4f} < {MIN_ENTITY_PRECISION}", precision < MIN_ENTITY_PRECISION)) if bad)
        passed = jv >= MIN_JSON_VALIDITY and precision >= MIN_ENTITY_PRECISION
        metrics.append(ModelMetrics(
            role=role, model_id=model_id, total_calls=len(calls), valid_json_calls=valid, total_items=total_items,
            json_validity=jv, entity_precision=precision, entity_recall=recall, causal_horizon_accuracy=horizon,
            grounding_rate=grounding, hallucination_rate=1.0 - grounding, latency_p50_ms=_percentile(latencies, 50),
            latency_p95_ms=_percentile(latencies, 95), cache_hit_rate=(Decimal(cached_tokens) / Decimal(p_tokens)) if p_tokens else Decimal("0"),
            total_cost_usd=cost_total, cost_per_successful_decision_usd=(cost_total / Decimal(valid)) if valid else Decimal("0"),
            cost_per_1k_items_usd=((cost_total / Decimal(total_items)) * Decimal("1000")) if total_items else Decimal("0"),
            passed_quality_floor=passed, status="PASS" if passed else "FAIL", failure_reasons=failures))
        if role in ("curator", "strategist"):
            tb_prompt += p_tokens
            tb_completion += c_tokens
            tb_calls += len(calls)
    metrics.sort(key=lambda m: (m.role, m.model_id))
    eligibility: dict[Role, RoleEligibility] = {}
    for r in _ROLES:
        primary = router.route_for(r).primary.model_id
        eligibility[r] = _eligibility_for(r, primary, next((m for m in metrics if m.role == r and m.model_id == primary), None))
    avg_p = (Decimal(tb_prompt) / Decimal(tb_calls)) if tb_calls else Decimal("0")
    avg_c = (Decimal(tb_completion) / Decimal(tb_calls)) if tb_calls else Decimal("0")
    econ: list[FallbackEconomics] = []
    for mid in (TIER_B_PRIMARY_MODEL, *TIER_B_OPENROUTER_FALLBACKS):
        fs = cats.get(mid)
        if fs is None:
            raise ValueError(f"fallback model not in catalog: {mid!r}")
        econ.append(FallbackEconomics(
            model_id=mid, avg_prompt_tokens=int(avg_p.to_integral_value(rounding=ROUND_HALF_UP)),
            avg_completion_tokens=int(avg_c.to_integral_value(rounding=ROUND_HALF_UP)),
            estimated_cost_per_call_usd=(avg_p * fs.price_in_per_m + avg_c * fs.price_out_per_m) / Decimal("1000000"),
            price_in_per_m=fs.price_in_per_m, price_out_per_m=fs.price_out_per_m))
    economics = tuple(econ)
    return BakeoffEvaluation(schema_version=snapshot["schema_version"], captured_at=snapshot["captured_at"], budget_cap_usd=cap,
                             template_version=snapshot["template_version"], schema_version_prompts=snapshot["schema_version_prompts"],
                             corpus_digest=snapshot["corpus_digest"], metrics=tuple(metrics), role_eligibility=eligibility,
                             tier_b_fallback_economics=economics, within_budget_cap=bool(openrouter_total <= cap), total_openrouter_spend_usd=openrouter_total)


def check_migration_eligible(role: Role, snapshot_or_eval: Any) -> RoleEligibility:
    if role not in _ROLES:
        raise ValueError(f"unknown role: {role!r}")
    ev = snapshot_or_eval if isinstance(snapshot_or_eval, BakeoffEvaluation) else evaluate_snapshot(snapshot_or_eval)
    primary = Router().route_for(role).primary.model_id
    match = next((m for m in ev.metrics if m.role == role and m.model_id == primary), None)
    if match is None:
        return RoleEligibility(role=role, model_id=primary, status="BLOCKED", reasons=(f"role {role!r} not benchmarked: no run for primary {primary!r}",))
    return _eligibility_for(role, primary, match)


def corpus_digest(corpus: list[dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(corpus, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def _fmt(v: Decimal) -> str:
    return f"{v:.6f}"


def _hc(v: float | None) -> str:
    return "n/a" if v is None else f"{v:.4f}"


def render_rd07_markdown(evaluation: BakeoffEvaluation) -> str:
    ev = evaluation
    L = ["# RD-07 — Unified Model Bake-Off", "",
         "| Field | Value |", "|---|---|",
         f"| Capture date | {ev.captured_at} |", f"| Bakeoff schema | {ev.schema_version} |",
         f"| Template version | {ev.template_version} |", f"| Prompt schema version | {ev.schema_version_prompts} |",
         f"| Corpus digest | {ev.corpus_digest} |", f"| Budget cap (USD) | {ev.budget_cap_usd} |",
         f"| Total OpenRouter spend (USD) | {ev.total_openrouter_spend_usd} |", f"| Within budget cap | {ev.within_budget_cap} |",
         f"| Quality floors | json_validity >= {MIN_JSON_VALIDITY}, entity_precision >= {MIN_ENTITY_PRECISION} |",
         "", "Verified catalog prices (per 1M tokens):", "",
         "| Model | Price in (USD) | Price out (USD) | Cache read (USD) |", "|---|---|---|---|"]
    for mid in sorted({m.model_id for m in ev.metrics} | set(TIER_A_CANDIDATES) | {TIER_B_PRIMARY_MODEL, *TIER_B_OPENROUTER_FALLBACKS}):
        s = DEFAULT_CATALOG.get(mid)
        if s is not None:
            L.append(f"| {mid} | {s.price_in_per_m} | {s.price_out_per_m} | {s.price_cache_read_per_m} |")
    L += ["", "Latency below is a local-network measurement (single host, not vendor SLA).", "", "## Metrics per (role, model)", "",
          "| Role | Model | Calls | Valid | JSON validity | Entity precision | Entity recall | Horizon accuracy | Grounding | Hallucination | Latency p50 (local-network, ms) | Latency p95 (local-network, ms) | Cache hit | Total cost (USD) | Cost per success (USD) | Cost per 1k items (USD) | Status | Failure reasons |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for m in ev.metrics:
        L.append(f"| {m.role} | {m.model_id} | {m.total_calls} | {m.valid_json_calls} | {m.json_validity:.4f} | {m.entity_precision:.4f} | {m.entity_recall:.4f} | {_hc(m.causal_horizon_accuracy)} | {m.grounding_rate:.4f} | {m.hallucination_rate:.4f} | {m.latency_p50_ms} | {m.latency_p95_ms} | {_fmt(m.cache_hit_rate)} | {_fmt(m.total_cost_usd)} | {_fmt(m.cost_per_successful_decision_usd)} | {_fmt(m.cost_per_1k_items_usd)} | {m.status} | {'; '.join(m.failure_reasons)} |")
    L += ["", "## Tier-B fallback economics (measured Tier-B token profile, verified prices)", "",
          "| Model | Avg prompt tokens | Avg completion tokens | Est. cost per call (USD) | Price in (USD) | Price out (USD) |", "|---|---|---|---|---|---|"]
    for r in ev.tier_b_fallback_economics:
        L.append(f"| {r.model_id} | {r.avg_prompt_tokens} | {r.avg_completion_tokens} | {_fmt(r.estimated_cost_per_call_usd)} | {r.price_in_per_m} | {r.price_out_per_m} |")
    L += ["", "## Per-role migration eligibility", "", "| Role | Primary model | Status | Reasons |", "|---|---|---|---|"]
    for role in _ROLES:
        e = ev.role_eligibility[role]
        L.append(f"| {role} | {e.model_id} | {e.status} | {'; '.join(e.reasons)} |")
    L.append("")
    return "\n".join(L)


def render_rd05_markdown(evaluation: BakeoffEvaluation) -> str:
    ev = evaluation
    L = ["# RD-05 — Intel Digest Quality (LLM Half)", "",
         "| Field | Value |", "|---|---|",
         f"| Capture date | {ev.captured_at} |", f"| Corpus digest | {ev.corpus_digest} |",
         f"| Template version | {ev.template_version} |", f"| Prompt schema version | {ev.schema_version_prompts} |", "",
         "This document covers only the LLM half of RD-05: Wave 3 intel digestion quality, grounding, entity precision, causal-horizon preservation, cache hit rate, and cost per 1k items. The Polymarket half is explicitly out of scope here and belongs to Wave 6.", "",
         "## Digestion quality (digestor role)", "",
         "| Model | JSON validity | Entity precision | Entity recall | Horizon accuracy | Grounding | Hallucination | Cache hit | Cost per 1k items (USD) | Status |", "|---|---|---|---|---|---|---|---|---|---|"]
    for m in ev.metrics:
        if m.role == "digestor":
            L.append(f"| {m.model_id} | {m.json_validity:.4f} | {m.entity_precision:.4f} | {m.entity_recall:.4f} | {_hc(m.causal_horizon_accuracy)} | {m.grounding_rate:.4f} | {m.hallucination_rate:.4f} | {_fmt(m.cache_hit_rate)} | {_fmt(m.cost_per_1k_items_usd)} | {m.status} |")
    L += ["", "## All-role summary", "",
          "| Role | Model | Grounding | Hallucination | Entity precision | Horizon accuracy | Cache hit | Cost per 1k items (USD) | Status |", "|---|---|---|---|---|---|---|---|---|"]
    for m in ev.metrics:
        L.append(f"| {m.role} | {m.model_id} | {m.grounding_rate:.4f} | {m.hallucination_rate:.4f} | {m.entity_precision:.4f} | {_hc(m.causal_horizon_accuracy)} | {_fmt(m.cache_hit_rate)} | {_fmt(m.cost_per_1k_items_usd)} | {m.status} |")
    L += ["", "Latency, where measured in RD-07, is a local-network measurement. Cost per 1k items is recomputed from measured usage, never sticker price alone.", ""]
    return "\n".join(L)


__all__ = ["BAKEOFF_SCHEMA_VERSION", "MIN_JSON_VALIDITY", "MIN_ENTITY_PRECISION", "MAX_BAKEOFF_BUDGET_USD",
           "TIER_A_CANDIDATES", "TIER_B_PRIMARY_MODEL", "TIER_B_OPENROUTER_FALLBACKS",
           "DEFAULT_BAKEOFF_SNAPSHOT_PATH", "load_default_bakeoff_snapshot",
           "ModelMetrics", "RoleEligibility", "FallbackEconomics", "BakeoffEvaluation", "load_wave3_bakeoff_corpus",
           "build_sentiment_scenarios", "build_curator_scenarios", "build_strategist_scenarios", "evaluate_snapshot",
           "check_migration_eligible", "corpus_digest", "render_rd07_markdown", "render_rd05_markdown"]
