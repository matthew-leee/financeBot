"""Wave 3 intel digestor + benchmark-gated migration helpers (SPEC-W4-04)."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import config
from src.llm.agy_client import AgyClient
from src.llm.bakeoff import RoleEligibility, check_migration_eligible
from src.llm.client import OpenRouterClient
from src.llm.ledger import BudgetLedger, DegradationMode
from src.llm.models import Role
from src.llm.prompts import build_digestor_prompt
from src.llm.router import Router, default_routes
from src.llm.service import LLMService

logger = logging.getLogger(__name__)
DEFAULT_BAKEOFF_SNAPSHOT_PATH = (
    Path(__file__).resolve().parents[2] / "tests" / "llm" / "fixtures" / "w4_bakeoff_snapshot.json"
)


def load_bakeoff_snapshot(path: Path | None = None) -> dict[str, Any] | None:
    target = Path(path) if path is not None else DEFAULT_BAKEOFF_SNAPSHOT_PATH
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 -- fail closed to BLOCKED upstream
        return None
    return data if isinstance(data, dict) else None


def is_role_migration_eligible(role: Role, bakeoff_snapshot: Any = None) -> RoleEligibility:
    try:
        primary = Router().route_for(role).primary.model_id
    except Exception as exc:  # noqa: BLE001
        return RoleEligibility(role=role, model_id="", status="BLOCKED", reasons=(f"unknown role {role!r}: {exc}",))
    snapshot = load_bakeoff_snapshot() if bakeoff_snapshot is None else bakeoff_snapshot
    if snapshot is None:
        return RoleEligibility(role=role, model_id=primary, status="BLOCKED", reasons=("bakeoff snapshot missing or unreadable",))
    try:
        return check_migration_eligible(role, snapshot)
    except Exception as exc:  # noqa: BLE001
        return RoleEligibility(role=role, model_id=primary, status="BLOCKED", reasons=(f"bakeoff snapshot invalid: {exc}",))


def build_default_llm_service(
    *, ledger_path: str | Path | None = None, daily_budget_usd: Decimal | None = None,
    agy_enabled: bool | None = None, agy_bin: str | None = None,
) -> LLMService:
    routes = dict(default_routes())
    routes["curator"] = replace(routes["curator"], daily_call_cap=int(getattr(config, "MAX_CURATOR_CALLS_PER_DAY", 2)))
    routes["strategist"] = replace(routes["strategist"], daily_call_cap=int(getattr(config, "MAX_STRATEGIST_CALLS_PER_DAY", 10)))
    path = str(ledger_path) if ledger_path is not None else str(getattr(config, "LLM_LEDGER_PATH", "models/llm_budget_ledger.db"))
    parent = Path(path).parent
    if str(parent) not in ("", "."):
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except Exception:  # noqa: BLE001 -- ledger init fails closed below
            pass
    cap = daily_budget_usd if daily_budget_usd is not None else getattr(config, "LLM_DAILY_BUDGET_USD", Decimal("0.50"))
    if not isinstance(cap, Decimal):
        cap = Decimal(str(cap))
    enabled = bool(getattr(config, "AGY_ENABLED", True)) if agy_enabled is None else bool(agy_enabled)
    agy = AgyClient(agy_bin=agy_bin if agy_bin is not None else str(getattr(config, "AGY_CLI_BIN", "agy"))) if enabled else None
    return LLMService(router=Router(routes=routes), ledger=BudgetLedger(path, daily_limit_usd=cap),
                      openrouter_client=OpenRouterClient(), agy_client=agy)


@dataclass(frozen=True)
class DigestBrief:
    event_id: str
    summary: str
    relevance: float
    entities: tuple[str, ...]
    direction: int = 0
    catalyst_type: str = ""

    def __post_init__(self) -> None:
        if isinstance(self.direction, bool) or self.direction not in (-1, 0, 1):
            raise ValueError("direction must be one of -1, 0, 1")
        if not isinstance(self.catalyst_type, str):
            raise ValueError("catalyst_type must be a string")


@dataclass(frozen=True)
class DigestResult:
    briefs: tuple[DigestBrief, ...]
    source: str
    llm_used: bool
    degraded: bool
    mode: DegradationMode
    rejected_event_ids: tuple[str, ...]
    batches: int
    cost_usd: Decimal
    reason: str | None = None


def _event_payload(event: Any) -> dict[str, Any]:
    get = event.get if isinstance(event, dict) else lambda k, d=None: getattr(event, k, d)
    available = get("available_at")
    entities, seen = [], set()
    for entity in get("entity_ids") or ():
        if str(entity) not in seen:
            seen.add(str(entity)); entities.append(str(entity))
    return {"event_id": str(get("event_id") or ""), "source": str(get("source") or ""),
            "available_at": available.isoformat() if isinstance(available, datetime) else str(available or ""),
            "entity_ids": entities, "title": str(get("title") or ""), "body": str(get("body") or "")}


def _parse_direction(value: Any) -> int:
    """Coerce LLM direction to -1/0/1 (missing/invalid -> 0, never raise)."""
    if isinstance(value, bool):
        return 0
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number in (-1, 0, 1) else 0


def _parse_catalyst_type(value: Any) -> str:
    """Coerce LLM catalyst_type to a short token (missing -> "")."""
    if not isinstance(value, str):
        return ""
    return value.strip()[:64]


def deterministic_digest_batch(events: Sequence[Any]) -> tuple[DigestBrief, ...]:
    out = []
    for event in events:
        payload = _event_payload(event)
        summary = f"{payload['source']}: {payload['title']}".strip(": ").strip()
        if not summary or summary == payload["source"]:
            summary = f"{payload['source']}: {payload['body'][:120]}".strip(": ").strip()
        relevance = 0.2 + (int(hashlib.sha256(payload["event_id"].encode()).hexdigest()[:8], 16) % 71) / 100.0
        out.append(DigestBrief(event_id=payload["event_id"], summary=summary[:200] or payload["event_id"],
                               relevance=round(relevance, 2), entities=tuple(payload["entity_ids"])))
    return tuple(out)


class IntelDigestor:
    def __init__(self, service: LLMService, *, batch_size: int = 10, bakeoff_snapshot: Any = None) -> None:
        self._service, self._batch_size, self._bakeoff_snapshot = service, max(1, int(batch_size)), bakeoff_snapshot

    def digest(self, events: Sequence[Any], *, as_of: datetime | str | None = None) -> DigestResult:
        items = list(events)
        if not items:
            return DigestResult((), "deterministic", False, False, DegradationMode.NORMAL, (), 0, Decimal("0"))
        chunks = [items[i:i + self._batch_size] for i in range(0, len(items), self._batch_size)]
        eligibility = is_role_migration_eligible("digestor", self._bakeoff_snapshot)
        if eligibility.status != "ELIGIBLE":
            return DigestResult(deterministic_digest_batch(items), "deterministic", False, True,
                                DegradationMode.DETERMINISTIC, (), len(chunks), Decimal("0"),
                                f"digestor migration BLOCKED: {'; '.join(eligibility.reasons) or 'blocked'}")
        when = as_of if as_of is not None else datetime.now(timezone.utc).isoformat()
        briefs: list[DigestBrief] = []
        rejected: list[str] = []
        llm_used = degraded = False
        mode, reason, cost = DegradationMode.NORMAL, None, Decimal("0")
        for chunk in chunks:
            payloads = [_event_payload(e) for e in chunk]
            input_ids = {p["event_id"] for p in payloads}
            rendered = build_digestor_prompt(payloads, as_of=when)
            def _fallback(chunk=chunk):  # noqa: B008
                return {"briefs": [{"event_id": b.event_id, "summary": b.summary, "relevance": b.relevance,
                                    "entities": list(b.entities), "direction": b.direction,
                                    "catalyst_type": b.catalyst_type} for b in deterministic_digest_batch(chunk)]}
            try:
                res = self._service.call("digestor", rendered, deterministic_fallback=_fallback)
            except Exception as exc:  # noqa: BLE001 -- degrade, never crash
                briefs.extend(deterministic_digest_batch(chunk)); degraded = True
                mode, reason = DegradationMode.DETERMINISTIC, str(exc) or type(exc).__name__
                continue
            cost += res.cost_usd if isinstance(res.cost_usd, Decimal) else Decimal(str(res.cost_usd))
            if res.ok and res.source == "llm" and res.data and isinstance(res.data.get("briefs"), list):
                llm_used, mode = True, res.mode
                seen = set()
                for raw in res.data["briefs"]:
                    if not isinstance(raw, dict):
                        continue
                    event_id = str(raw.get("event_id") or "")
                    if event_id not in input_ids:
                        logger.warning("[digestor] rejecting hallucinated event_id=%s", event_id)
                        if event_id and event_id not in rejected:
                            rejected.append(event_id)
                        continue
                    if event_id in seen:
                        continue
                    seen.add(event_id)
                    try:
                        relevance = min(1.0, max(0.0, float(raw.get("relevance", 0.5))))
                    except (TypeError, ValueError):
                        relevance = 0.5
                    briefs.append(DigestBrief(event_id, str(raw.get("summary") or "")[:200] or event_id,
                                              relevance, tuple(str(e) for e in (raw.get("entities") or [])),
                                              direction=_parse_direction(raw.get("direction", 0)),
                                              catalyst_type=_parse_catalyst_type(raw.get("catalyst_type", ""))))
            else:
                briefs.extend(deterministic_digest_batch(chunk)); degraded = True
                mode, reason = res.mode, res.reason or "digestor LLM degraded"
        return DigestResult(tuple(briefs), "deterministic" if degraded else "llm", llm_used, degraded,
                            mode, tuple(rejected), len(chunks), cost, reason)


__all__ = ["DEFAULT_BAKEOFF_SNAPSHOT_PATH", "DigestBrief", "DigestResult", "IntelDigestor",
           "build_default_llm_service", "deterministic_digest_batch", "is_role_migration_eligible",
           "load_bakeoff_snapshot"]
