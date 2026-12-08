"""Native System 1 Decisions client (SPEC-W5-01 / D-034). Reserves once,
reuses the reservation across a bounded 429 retry, fails closed on drift.
Secrets never appear in exceptions or logs; broker/order types never imported."""
from __future__ import annotations
import hashlib, json, logging, math, os, time, urllib.error, urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from src.system1.kill_switch import SystemOneKillSwitch
from src.system1.ledger import SystemOneBudgetLedger, SystemOneLedgerError, SystemOneUsage

logger = logging.getLogger(__name__)
SYSTEMONE_PROTOCOL_VERSION = "2026-12-06-verified"
SYSTEMONE_ENDPOINT = "https://openrouter.ai/api/alpha/decisions"
SYSTEMONE_ALLOWED_ENDPOINTS: frozenset[str] = frozenset({SYSTEMONE_ENDPOINT})
SYSTEMONE_DEFAULT_MODEL = "~perplexity/pplx-decider-latest"
SYSTEMONE_ALLOWED_MODEL_PREFIX = "perplexity/pplx-decider-"
BANNED_MODELS: frozenset[str] = frozenset({"z-ai/glm-5.3-flash", "gpt-6.1-terra"})


class SystemOneError(RuntimeError):
    """Base class for all System 1 client failures."""


class SystemOneSchemaError(SystemOneError):
    """Response violated the strict 3-way choice schema."""


class SystemOneUnavailableError(SystemOneError):
    """Killed, drift, transport or HTTP failure."""


class SystemOneRateLimitError(SystemOneError):
    """HTTP 429 persisted past the bounded retry."""


@dataclass(frozen=True)
class SystemOneRequest:
    model_id: str
    question_key: str
    instructions: str
    state: tuple[str, ...]
    choices: tuple[str, str, str]
    criteria: tuple[tuple[str, str], ...]
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SystemOneResponse:
    requested_model_id: str
    model_id: str
    question_key: str
    choice: str
    choice_probabilities: dict[str, float]
    confidence: float | None
    usage: SystemOneUsage
    latency_ms: int
    idempotency_key: str
    provider: str | None
    raw: dict[str, Any]


def resolve_openrouter_api_key(env: Mapping[str, str] | None = None) -> str:
    src: Mapping[str, str] = os.environ if env is None else env
    primary = src.get("OPENROUTER_API_KEY")
    if isinstance(primary, str) and primary.strip():
        return primary.strip()
    fallback_name = "OPENAI_API_KEY"
    try:
        import config  # type: ignore[import-not-found]
        if isinstance(getattr(config, "LLM_API_KEY_ENV", None), str) and config.LLM_API_KEY_ENV.strip():
            fallback_name = config.LLM_API_KEY_ENV.strip()
    except Exception:
        pass
    fallback = src.get(fallback_name)
    if isinstance(fallback, str) and fallback.strip():
        return fallback.strip()
    # Explicit OPENAI_API_KEY fallback when the configured name differs.
    if fallback_name != "OPENAI_API_KEY":
        explicit = src.get("OPENAI_API_KEY")
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip()
    raise SystemOneError("OpenRouter API key not configured: set OPENROUTER_API_KEY (preferred) or the configured fallback environment variable")


def compute_idempotency_key(req: SystemOneRequest) -> str:
    if not isinstance(req, SystemOneRequest):
        raise SystemOneError(f"req must be a SystemOneRequest (got {type(req).__name__})")
    canon = json.dumps({"model_id": req.model_id, "question_key": req.question_key, "instructions": req.instructions, "state": list(req.state), "choices": list(req.choices), "criteria": [list(p) for p in req.criteria], "metadata": req.metadata}, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def validate_system1_model(model_id: str) -> str:
    if not isinstance(model_id, str) or not model_id.strip():
        raise SystemOneError("model_id must be a non-empty string")
    lowered = model_id.strip().lower()
    if lowered in BANNED_MODELS or "glm-5.3-flash" in lowered or "gpt-6.1-terra" in lowered:
        raise SystemOneError(f"model {model_id!r} is permanently banned (D-033)")
    cand = model_id.strip()
    if cand == SYSTEMONE_DEFAULT_MODEL or cand.startswith(SYSTEMONE_ALLOWED_MODEL_PREFIX):
        return cand
    raise SystemOneError(f"model {model_id!r} is not the allowed System 1 model {SYSTEMONE_DEFAULT_MODEL!r} / {SYSTEMONE_ALLOWED_MODEL_PREFIX}*")


def _default_transport(url: str, headers: Mapping[str, str], body: str, timeout: float) -> tuple[int, Mapping[str, str], str]:
    req = urllib.request.Request(url, data=body.encode("utf-8"), headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return int(resp.getcode()), {str(k): str(v) for k, v in resp.headers.items()}, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read().decode("utf-8", errors="replace")
        except Exception:
            text = ""
        return int(exc.code), ({str(k): str(v) for k, v in exc.headers.items()} if exc.headers else {}), text


def _secs(v: Any) -> float:
    if isinstance(v, datetime):
        return v.timestamp()
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
        return float(v)
    raise SystemOneError("clock must return a datetime or finite number")


def _retry_after(headers: Any) -> float | None:
    for k, v in (headers.items() if isinstance(headers, Mapping) else []):
        if str(k).lower() == "retry-after":
            try:
                s = float(str(v).strip())
            except (TypeError, ValueError):
                return None
            return s if math.isfinite(s) and s >= 0 else None
    return None


class SystemOneClient:
    """Single-model Decisions client with kill-switch + ledger gating."""

    def __init__(self, *, endpoint: str = SYSTEMONE_ENDPOINT, api_key: str | None = None, ledger: SystemOneBudgetLedger, kill_switch: SystemOneKillSwitch | None = None, transport: Callable[..., Any] | None = None, clock: Callable[[], Any] | None = None, sleeper: Callable[[float], None] | None = None, max_retries: int = 1, timeout_seconds: float = 30.0) -> None:
        if endpoint not in SYSTEMONE_ALLOWED_ENDPOINTS:
            raise SystemOneError(f"endpoint {endpoint!r} is not in the System 1 allow-list")
        if api_key is not None and not isinstance(api_key, str):
            raise SystemOneError("api_key must be a string or None")
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
            raise SystemOneError("max_retries must be an int >= 0")
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or not math.isfinite(float(timeout_seconds)) or float(timeout_seconds) <= 0:
            raise SystemOneError("timeout_seconds must be finite and > 0")
        for name, fn in (("transport", transport), ("clock", clock), ("sleeper", sleeper)):
            if fn is not None and not callable(fn):
                raise SystemOneError(f"{name} must be callable")
        self._endpoint, self._api_key, self._ledger, self._kill_switch = endpoint, api_key, ledger, kill_switch
        self._transport, self._clock, self._sleeper = transport or _default_transport, clock or time.monotonic, sleeper or time.sleep
        self._max_retries, self._timeout_seconds = max_retries, float(timeout_seconds)

    @staticmethod
    def _scrub(text: str, key: str | None) -> str:
        return text.replace(key, "[REDACTED]") if key and text else text

    def _key(self) -> str:
        return self._api_key.strip() if self._api_key is not None and self._api_key.strip() else resolve_openrouter_api_key()

    @staticmethod
    def _validate(req: SystemOneRequest) -> tuple[str, str, tuple[str, ...], tuple[str, str, str], dict[str, str]]:
        if not isinstance(req, SystemOneRequest):
            raise SystemOneError(f"req must be a SystemOneRequest (got {type(req).__name__})")
        model = validate_system1_model(req.model_id)
        if not isinstance(req.question_key, str) or not req.question_key.strip():
            raise SystemOneError("question_key must be a non-empty string")
        if not isinstance(req.instructions, str) or not req.instructions.strip():
            raise SystemOneError("instructions must be a non-empty string")
        if isinstance(req.state, (str, bytes)) or not isinstance(req.state, (tuple, list)) or any(not isinstance(s, str) for s in req.state):
            raise SystemOneError("state must be a tuple of strings")
        if isinstance(req.choices, (str, bytes)) or not isinstance(req.choices, (tuple, list)):
            raise SystemOneError("choices must be a tuple of 3 strings")
        choices = tuple(req.choices)
        if len(choices) != 3 or any(not isinstance(c, str) or not c for c in choices) or len(set(choices)) != 3:
            raise SystemOneError("choices must be exactly 3 distinct non-empty strings")
        criteria: dict[str, str] = {}
        pairs = req.criteria.items() if isinstance(req.criteria, Mapping) else req.criteria
        if not isinstance(req.criteria, (tuple, list, Mapping)):
            raise SystemOneError("criteria must be (label, text) pairs")
        for pair in pairs:  # type: ignore[union-attr]
            if not isinstance(pair, (tuple, list)) or len(pair) != 2 or not isinstance(pair[0], str) or not isinstance(pair[1], str):
                raise SystemOneError("criteria must be (label, text) pairs")
            criteria[pair[0]] = pair[1]
        if criteria and set(criteria) != set(choices):
            raise SystemOneError("criteria keys must exactly match choices")
        return model, req.question_key.strip(), tuple(req.state), choices, criteria  # type: ignore[return-value]

    def _release(self, reservation: Any, reason: str) -> None:
        try:
            self._ledger.release(reservation, reason=reason)
        except Exception:
            pass

    def _schema(self, reservation: Any, msg: str, key: str) -> SystemOneSchemaError:
        if self._kill_switch is not None:
            try:
                self._kill_switch.record_schema_error(msg)
            except Exception:
                pass
        self._release(reservation, "schema_error")
        return SystemOneSchemaError(self._scrub(msg, key))

    def _drift(self, reservation: Any, key: str) -> SystemOneUnavailableError:
        if self._kill_switch is not None:
            try:
                self._kill_switch.engage("protocol_drift")
            except Exception:
                pass
        self._release(reservation, "protocol_drift")
        return SystemOneUnavailableError(self._scrub("System 1 protocol drift: response does not match the verified choice contract", key))

    def decide(self, req: SystemOneRequest) -> SystemOneResponse:
        key: str | None = None
        reservation: Any = None
        try:
            if self._endpoint not in SYSTEMONE_ALLOWED_ENDPOINTS:
                raise SystemOneError(f"endpoint {self._endpoint!r} is not in the System 1 allow-list")
            _m, qkey, state, choices, criteria = self._validate(req)
            kill = self._kill_switch
            if kill is not None and kill.is_engaged():
                raise SystemOneUnavailableError("System 1 kill switch is engaged; no call was made")
            key = self._key()
            body = json.dumps({"model": req.model_id, "state": list(state), "questions": {qkey: {"type": "choice", "instructions": req.instructions, "criteria": criteria}}}, ensure_ascii=False)
            idem = compute_idempotency_key(req)
            reservation = self._ledger.reserve(model_id=req.model_id, rubric_id=qkey, idempotency_key=idem, payload_bytes=len(body.encode("utf-8")))
            headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "Idempotency-Key": idem}
            start, attempt = _secs(self._clock()), 0
            while True:
                try:
                    status, resp_headers, resp_body = self._transport(self._endpoint, headers, body, self._timeout_seconds)
                except Exception as exc:
                    self._release(reservation, "transport_error")
                    reservation = None
                    raise SystemOneUnavailableError(self._scrub(f"System 1 transport error: {type(exc).__name__}", key)) from None
                if status == 429:
                    if attempt >= self._max_retries:
                        self._release(reservation, "rate_limited_429")
                        reservation = None
                        raise SystemOneRateLimitError(self._scrub("System 1 rate limited (HTTP 429)", key))
                    delay = _retry_after(resp_headers)
                    self._sleeper(delay if delay is not None else min(0.5, 0.05 * (2**attempt)))
                    attempt += 1
                    continue
                if not (200 <= status < 300):
                    self._release(reservation, f"http_{status}")
                    reservation = None
                    raise SystemOneUnavailableError(self._scrub(f"System 1 request failed (status {status}): {resp_body[:200] if isinstance(resp_body, str) else ''}", key))
                break
            latency = max(0, int((_secs(self._clock()) - start) * 1000))
            try:
                data = resp_body if isinstance(resp_body, dict) else json.loads(resp_body.decode("utf-8", errors="replace") if isinstance(resp_body, (bytes, bytearray)) else resp_body)
            except (ValueError, TypeError):
                raise self._drift(reservation, key) from None
            if not isinstance(data, dict):
                raise self._drift(reservation, key)
            answers = data.get("answers")
            if not isinstance(answers, dict) or qkey not in answers:
                raise self._drift(reservation, key)
            answer = answers[qkey]
            if not isinstance(answer, dict) or answer.get("type") != "choice":
                raise self._drift(reservation, key)
            try:
                echoed = validate_system1_model(data.get("model")) if isinstance(data.get("model"), str) else (_ for _ in ()).throw(SystemOneError("missing model"))
            except SystemOneError:
                raise self._schema(reservation, "System 1 echoed model is not the allowed Decider model", key) from None
            probs = answer.get("probabilities")
            if not isinstance(probs, dict) or set(probs) != set(choices) or len(probs) != 3:
                raise self._schema(reservation, "System 1 probabilities keys must exactly match the 3 choices", key)
            choice = answer.get("choice")
            if not isinstance(choice, str) or choice not in choices:
                raise self._schema(reservation, "System 1 choice is not one of the requested choices", key)
            clean: dict[str, float] = {}
            for label in choices:
                raw = probs[label]
                if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)) or not (0.0 <= float(raw) <= 1.0):
                    raise self._schema(reservation, "System 1 probabilities must be finite numbers in [0, 1]", key)
                clean[label] = float(raw)
            if not (0.99 <= sum(clean.values()) <= 1.01):
                raise self._schema(reservation, "System 1 probabilities must sum to [0.99, 1.01]", key)
            conf = answer.get("confidence")
            if conf is not None and (isinstance(conf, bool) or not isinstance(conf, (int, float)) or not math.isfinite(float(conf)) or not (0.0 <= float(conf) <= 1.0)):
                raise self._schema(reservation, "System 1 confidence must be a finite number in [0, 1]", key)
            usage_raw = data.get("usage")
            if not isinstance(usage_raw, dict) or "input_tokens" not in usage_raw or "output_tokens" not in usage_raw:
                raise self._schema(reservation, "System 1 usage with input_tokens/output_tokens is mandatory", key)
            def _intf(v: Any, n: str) -> int:
                if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                    raise self._schema(reservation, f"System 1 usage.{n} must be a non-negative int", key)
                return v
            in_tok, out_tok = _intf(usage_raw["input_tokens"], "input_tokens"), _intf(usage_raw["output_tokens"], "output_tokens")
            prov_cost: Decimal | None = None
            if usage_raw.get("cost") is not None:
                rc = usage_raw["cost"]
                if isinstance(rc, bool):
                    raise self._schema(reservation, "System 1 usage.cost must be numeric", key)
                try:
                    prov_cost = rc if isinstance(rc, Decimal) else Decimal(str(rc))
                except (InvalidOperation, ValueError, TypeError):
                    raise self._schema(reservation, "System 1 usage.cost must be numeric", key) from None
                if not prov_cost.is_finite() or prov_cost < 0:
                    raise self._schema(reservation, "System 1 usage.cost must be finite and >= 0", key)
            usage = SystemOneUsage(in_tok, out_tok, prov_cost)
            self._ledger.reconcile(reservation, usage=usage, resolved_model=echoed)
            reservation = None
            if kill is not None:
                try:
                    kill.record_success()
                except Exception:
                    pass
            logger.info("[system1] decide model=%s question=%s choice=%s", echoed, qkey, choice)
            return SystemOneResponse(req.model_id, echoed, qkey, choice, clean, float(conf) if conf is not None else None, usage, latency, idem, data.get("provider") if isinstance(data.get("provider"), str) else None, data)
        except (SystemOneError, SystemOneLedgerError):
            raise
        except Exception as exc:
            if reservation is not None:
                self._release(reservation, "internal_error")
            raise SystemOneError(self._scrub(f"System 1 request failed: {type(exc).__name__}", key)) from None


__all__ = ["SYSTEMONE_PROTOCOL_VERSION", "SYSTEMONE_ENDPOINT", "SYSTEMONE_ALLOWED_ENDPOINTS", "SYSTEMONE_DEFAULT_MODEL", "SYSTEMONE_ALLOWED_MODEL_PREFIX", "BANNED_MODELS", "SystemOneError", "SystemOneSchemaError", "SystemOneUnavailableError", "SystemOneRateLimitError", "SystemOneRequest", "SystemOneResponse", "resolve_openrouter_api_key", "compute_idempotency_key", "validate_system1_model", "SystemOneClient"]
