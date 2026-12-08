"""SPEC-W4-01 offline tests: router, OpenRouter & AGY clients, prompts.

100% offline: every transport/runner is an injected fake; no real
network or ``agy`` subprocess is ever touched.
"""

from __future__ import annotations

import copy
import json
import subprocess
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from src.llm.agy_client import AgyClient
from src.llm.client import (
    OpenRouterClient,
    compute_idempotency_key,
    resolve_openrouter_api_key,
)
from src.llm.models import (
    AgyClientError,
    BudgetExceededError,
    ChatRequest,
    ModelSpec,
    OpenRouterError,
    ProviderError,
    RateLimitedError,
    RouteConfigError,
    SchemaValidationError,
    Usage,
)
from src.llm.prompts import (
    build_curator_prompt,
    build_digestor_prompt,
    build_repair_messages,
    build_sentiment_prompt,
    build_strategist_prompt,
    cache_hit_rate,
    cache_savings_usd,
    validate_json_output,
)
from src.llm.router import (
    MODEL_VERIFICATION_MAX_AGE_DAYS,
    ROUTER_VERSION,
    Router,
)

UTC = timezone.utc
FIXTURE_PATH = Path(__file__).parent / "fixtures" / "openrouter_catalog_verified.json"
SECRET = "sk-test-SECRET-12345"


def _spec(**overrides) -> ModelSpec:
    base = dict(
        model_id="deepseek/deepseek-v4.1-flash-1017",
        provider="openrouter",
        tier="A",
        price_in_per_m=Decimal("0.045"),
        price_out_per_m=Decimal("0.25"),
        price_cache_read_per_m=Decimal("0.0025"),
        price_cache_write_per_m=Decimal("0"),
        context_window=1048576,
        supports_structured_outputs=True,
        supports_logprobs=True,
        supports_reasoning_effort=True,
        verified_at=datetime(2026, 12, 5, 14, 50, 58, tzinfo=UTC),
        source="https://openrouter.ai/api/v1/models/x/endpoints#sha256=abc",
        canonical_aliases=("deepseek/deepseek-v4.1-flash-20261017",),
        cli_model_arg=None,
    )
    base.update(overrides)
    return ModelSpec(**base)


def _request(**overrides) -> ChatRequest:
    base = dict(
        model_id="deepseek/deepseek-v4.1-flash-1017",
        messages=(
            {"role": "system", "content": "stable prefix"},
            {"role": "user", "content": "volatile data"},
        ),
        max_tokens=256,
        temperature=0.0,
        response_format={"type": "json_object"},
        json_schema={"type": "object"},
        logprobs=False,
        cache_control=(0,),
        idempotency_key="test-idempotency-key",
        reasoning_effort=None,
        timeout_seconds=90.0,
    )
    base.update(overrides)
    return ChatRequest(**base)


def _success_body(model_id: str = "deepseek/deepseek-v4.1-flash-1017", **usage_over) -> str:
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 20,
        "prompt_tokens_details": {"cached_tokens": 80, "cache_write_tokens": 5},
        "completion_tokens_details": {"reasoning_tokens": 3},
        "cost": 0.00123,
    }
    usage.update(usage_over)
    return json.dumps(
        {
            "model": model_id,
            "choices": [
                {
                    "message": {"role": "assistant", "content": '{"briefs": []}'},
                    "logprobs": None,
                }
            ],
            "usage": usage,
        }
    )


class _Clock:
    def __init__(self, start: float = 1000.0, step: float = 0.01) -> None:
        self.t = start
        self.step = step

    def __call__(self) -> float:
        self.t += self.step
        return self.t


class _Sleeper:
    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def _client(transport, **kw) -> OpenRouterClient:
    kw.setdefault("api_key", SECRET)
    kw.setdefault("clock", _Clock())
    kw.setdefault("sleeper", _Sleeper())
    return OpenRouterClient(transport=transport, **kw)


# ---------------------------------------------------------------------------
# 1. Default routes
# ---------------------------------------------------------------------------


def test_default_routes_match_d031_and_no_glm_fallback():
    router = Router()
    assert ROUTER_VERSION == "2.0.0"
    assert MODEL_VERIFICATION_MAX_AGE_DAYS == 30
    for role in ("digestor", "sentiment"):
        route = router.route_for(role)  # type: ignore[arg-type]
        assert route.tier == "A"
        assert route.primary.model_id == "deepseek/deepseek-v4.1-flash-1017"
        assert tuple(s.model_id for s in route.fallbacks) == ("meta/muse-ember",)
    for role, cap in (("curator", 2), ("strategist", 10)):
        route = router.route_for(role)  # type: ignore[arg-type]
        assert route.tier == "B"
        assert route.primary.model_id == "agy/gemini-4-carbon-high"
        assert route.daily_call_cap == cap
        assert route.reasoning_effort == "high"
        assert tuple(s.model_id for s in route.fallbacks) == (
            "google/gemini-4-carbon",
            "meta/muse-ember",
            "deepseek/deepseek-v4.1-flash-1017",
        )
    # No active route may contain GLM anywhere.
    for route in router.routes.values():
        ids = [route.primary.model_id, *(s.model_id for s in route.fallbacks)]
        assert "z-ai/glm-5.3-flash" not in ids


def test_w7_07i_output_token_ceilings():
    router = Router()
    assert router.route_for("curator").max_output_tokens == 24576  # type: ignore[arg-type]
    assert router.route_for("sentiment").max_output_tokens == 12288  # type: ignore[arg-type]
    # Other routes keep their ceilings.
    assert router.route_for("digestor").max_output_tokens == 4096  # type: ignore[arg-type]
    assert router.route_for("strategist").max_output_tokens == 8192  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Catalog parity
# ---------------------------------------------------------------------------


def test_catalog_matches_verified_fixture_verbatim():
    from src.llm.router import DEFAULT_CATALOG

    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    router = Router()
    assert set(router.catalog) == set(fixture["models"])
    assert "z-ai/glm-5.3-flash" not in DEFAULT_CATALOG
    assert "z-ai/glm-5.3-flash" not in router.catalog
    assert set(fixture["models"]) == {
        "agy/gemini-4-carbon-high",
        "deepseek/deepseek-v4.1-flash-1017",
        "google/gemini-4-carbon",
        "meta/muse-ember",
    }
    for model_id, expected in fixture["models"].items():
        spec = router.catalog[model_id]
        assert spec.model_id == expected["model_id"]
        assert spec.provider == expected["provider"]
        assert spec.price_in_per_m == Decimal(expected["price_in_per_m"])
        assert spec.price_out_per_m == Decimal(expected["price_out_per_m"])
        assert spec.price_cache_read_per_m == Decimal(expected["price_cache_read_per_m"])
        assert spec.price_cache_write_per_m == Decimal(expected["price_cache_write_per_m"])
        assert spec.context_window == expected["context_window"]
        assert spec.supports_structured_outputs == expected["supports_structured_outputs"]
        assert spec.supports_logprobs == expected["supports_logprobs"]
        assert spec.supports_reasoning_effort == expected["supports_reasoning_effort"]
        assert spec.verified_at == datetime.fromisoformat(expected["verified_at"])
        assert spec.source == expected["source"]
        assert tuple(spec.canonical_aliases) == tuple(expected["canonical_aliases"])
        assert spec.cli_model_arg == expected.get("cli_model_arg")


# ---------------------------------------------------------------------------
# 3. Capability / unknown role
# ---------------------------------------------------------------------------


def test_capability_mismatch_and_unknown_role_rejected():
    no_structured = _spec(
        model_id="x/no-structured", supports_structured_outputs=False
    )
    from src.llm.models import RoleRoute

    route = RoleRoute(
        role="digestor",
        tier="A",
        primary=no_structured,
        fallbacks=(),
        max_output_tokens=128,
        temperature=0.0,
        require_structured=True,
    )
    with pytest.raises(RouteConfigError):
        Router(routes={"digestor": route})
    no_logprobs = _spec(model_id="x/no-logprobs", supports_logprobs=False)
    route2 = RoleRoute(
        role="digestor",
        tier="A",
        primary=no_logprobs,
        fallbacks=(),
        max_output_tokens=128,
        temperature=0.0,
        require_logprobs=True,
    )
    with pytest.raises(RouteConfigError):
        Router(routes={"digestor": route2})
    # Fallback capability mismatch is also rejected.
    route3 = RoleRoute(
        role="digestor",
        tier="A",
        primary=_spec(),
        fallbacks=(no_structured,),
        max_output_tokens=128,
        temperature=0.0,
        require_structured=True,
    )
    with pytest.raises(RouteConfigError):
        Router(routes={"digestor": route3})
    router = Router()
    with pytest.raises(RouteConfigError):
        router.route_for("verifier")  # type: ignore[arg-type]
    with pytest.raises(RouteConfigError):
        router.route_for("unknown-role")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 4. Unverified / aged
# ---------------------------------------------------------------------------


def test_unverified_spec_rejected_and_aged_spec_warns_without_crashing():
    # Empty source is rejected at ModelSpec construction and at Router init.
    with pytest.raises(RouteConfigError):
        _spec(source="")
    # Naive verified_at is rejected.
    with pytest.raises(RouteConfigError):
        _spec(verified_at=datetime(2026, 12, 5, 14, 50, 58))
    # Non-UTC tz is rejected.
    with pytest.raises(RouteConfigError):
        _spec(verified_at=datetime(2026, 12, 5, 14, 50, 58, tzinfo=timezone(timedelta(hours=2))))
    # Aged catalog: fresh check returns False + warnings, never raises.
    router = Router()
    old_now = datetime(2026, 12, 5, 14, 50, 58, tzinfo=UTC)
    is_fresh, warnings = router.check_catalog_freshness(now=old_now)
    assert is_fresh is True and warnings == []
    far_future = old_now + timedelta(days=31)
    is_fresh, warnings = router.check_catalog_freshness(now=far_future)
    assert is_fresh is False
    assert len(warnings) == len(router.catalog)
    assert all("STALE" in w for w in warnings)
    # resolve_route still works on a stale catalog (clean degradation).
    resolved = router.resolve_route("digestor", reason="test")
    assert resolved.route.primary.model_id == "deepseek/deepseek-v4.1-flash-1017"
    assert resolved.reason == "test"


# ---------------------------------------------------------------------------
# 5. Decimal prices
# ---------------------------------------------------------------------------


def test_prices_require_decimal():
    for bad in (0.045, 1, True, Decimal("-0.01"), Decimal("NaN"), Decimal("Infinity")):
        with pytest.raises(RouteConfigError):
            _spec(price_in_per_m=bad)  # type: ignore[arg-type]
    for field_name in (
        "price_in_per_m",
        "price_out_per_m",
        "price_cache_read_per_m",
        "price_cache_write_per_m",
    ):
        with pytest.raises(RouteConfigError):
            _spec(**{field_name: 0.1})  # type: ignore[arg-type]
    # Router rejects a float-priced spec even if smuggled past __post_init__.
    good = _spec()
    object.__setattr__(good, "price_in_per_m", 0.045)  # type: ignore[arg-type]
    with pytest.raises(RouteConfigError):
        Router(catalog={"bad": good}, routes={})


# ---------------------------------------------------------------------------
# 6. API key resolution
# ---------------------------------------------------------------------------


def test_api_key_resolution_openrouter_then_openai_fail_closed():
    assert resolve_openrouter_api_key(
        {"OPENROUTER_API_KEY": "or-key", "OPENAI_API_KEY": "oa-key"}
    ) == "or-key"
    assert resolve_openrouter_api_key({"OPENAI_API_KEY": "oa-key"}) == "oa-key"
    assert resolve_openrouter_api_key(
        {"OPENROUTER_API_KEY": "   ", "OPENAI_API_KEY": "oa-key"}
    ) == "oa-key"
    with pytest.raises(OpenRouterError) as excinfo:
        resolve_openrouter_api_key({})
    assert "or-key" not in str(excinfo.value)
    with pytest.raises(OpenRouterError):
        resolve_openrouter_api_key({"OPENROUTER_API_KEY": "", "OPENAI_API_KEY": "  "})
    # Custom fallback env name via config.LLM_API_KEY_ENV is honored.
    assert resolve_openrouter_api_key({"OPENAI_API_KEY": "from-config-name"}) == (
        "from-config-name"
    )


# ---------------------------------------------------------------------------
# 7. 429 retry
# ---------------------------------------------------------------------------


def test_openrouter_429_retry_after_and_retry_cap():
    calls: list = []

    def transport(url, headers, body, timeout):
        calls.append((url, headers, body, timeout))
        if len(calls) < 3:
            return 429, {"Retry-After": "2"}, '{"error": "rate limited"}'
        return 200, {}, _success_body()

    sleeper = _Sleeper()
    client = _client(transport, sleeper=sleeper)
    resp = client.chat(_request())
    assert resp.content == '{"briefs": []}'
    assert len(calls) == 3
    assert sleeper.calls == [2.0, 2.0]  # Retry-After honored exactly, clamped

    # Retry cap: persistent 429 raises RateLimitedError after 1 + 2 attempts.
    calls2: list = []

    def always_429(url, headers, body, timeout):
        calls2.append(1)
        return 429, {"Retry-After": "1"}, '{"error": "rate limited"}'

    sleeper2 = _Sleeper()
    client2 = _client(always_429, sleeper=sleeper2)
    with pytest.raises(RateLimitedError) as excinfo:
        client2.chat(_request())
    assert excinfo.value.retry_after_seconds == 1.0
    assert excinfo.value.retryable is True
    assert isinstance(excinfo.value, OpenRouterError)
    assert isinstance(excinfo.value, ProviderError)
    assert len(calls2) == 3
    assert len(sleeper2.calls) == 2
    # Non-numeric Retry-After falls back to bounded jitter and still retries.
    calls3: list = []

    def date_retry(url, headers, body, timeout):
        calls3.append(1)
        if len(calls3) == 1:
            return 429, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, "x"
        return 200, {}, _success_body()

    client3 = _client(date_retry, sleeper=_Sleeper())
    assert client3.chat(_request()).content == '{"briefs": []}'
    assert len(calls3) == 2


# ---------------------------------------------------------------------------
# 8. No retry on 400/401/402/403
# ---------------------------------------------------------------------------


def test_openrouter_no_retry_on_400_401_402_403():
    for status, exc_type in (
        (400, ProviderError),
        (401, ProviderError),
        (403, ProviderError),
        (402, BudgetExceededError),
    ):
        calls: list = []

        def transport(url, headers, body, timeout, _s=status):
            calls.append(1)
            return _s, {}, '{"error": "nope"}'

        client = _client(transport)
        with pytest.raises(exc_type) as excinfo:
            client.chat(_request())
        assert len(calls) == 1  # never retried
        if status == 402:
            assert not isinstance(excinfo.value, ProviderError) or isinstance(
                excinfo.value, BudgetExceededError
            )
        else:
            assert excinfo.value.status_code == status  # type: ignore[attr-defined]
            assert excinfo.value.retryable is False  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# 9. Alias-safe echo
# ---------------------------------------------------------------------------


def test_openrouter_alias_safe_model_echo_and_cross_model_rejection():
    def alias_transport(url, headers, body, timeout):
        return 200, {}, _success_body(model_id="deepseek/deepseek-v4.1-flash-20261017")

    client = _client(alias_transport)
    resp = client.chat(
        _request(),
        allowed_model_aliases=("deepseek/deepseek-v4.1-flash-20261017",),
    )
    assert resp.model_id == "deepseek/deepseek-v4.1-flash-20261017"
    assert resp.requested_model_id == "deepseek/deepseek-v4.1-flash-1017"
    # Same alias without declaration is rejected (cross-model substitution).
    client2 = _client(alias_transport)
    with pytest.raises(ProviderError):
        client2.chat(_request())

    def cross_transport(url, headers, body, timeout):
        return 200, {}, _success_body(model_id="meta/muse-ember")

    client3 = _client(cross_transport)
    with pytest.raises(ProviderError) as excinfo:
        client3.chat(
            _request(),
            allowed_model_aliases=("deepseek/deepseek-v4.1-flash-20261017",),
        )
    assert excinfo.value.retryable is False
    # Missing model echo fails closed.
    missing = json.loads(_success_body())
    del missing["model"]

    def missing_transport(url, headers, body, timeout):
        return 200, {}, json.dumps(missing)

    with pytest.raises(ProviderError):
        _client(missing_transport).chat(_request())


# ---------------------------------------------------------------------------
# 10. Usage parsing
# ---------------------------------------------------------------------------


def test_openrouter_missing_usage_raises_and_parses_cache_and_provider_cost():
    # Missing usage -> ProviderError.
    no_usage = json.loads(_success_body())
    del no_usage["usage"]

    def t1(url, headers, body, timeout):
        return 200, {}, json.dumps(no_usage)

    with pytest.raises(ProviderError):
        _client(t1).chat(_request())
    # bool prompt_tokens is rejected (bool is not int here).
    bad = json.loads(_success_body())
    bad["usage"]["prompt_tokens"] = True

    def t2(url, headers, body, timeout):
        return 200, {}, json.dumps(bad)

    with pytest.raises(ProviderError):
        _client(t2).chat(_request())
    # Full cache + cost parsing.
    resp = _client(lambda u, h, b, t: (200, {}, _success_body())).chat(_request())
    assert resp.usage.prompt_tokens == 100
    assert resp.usage.completion_tokens == 20
    assert resp.usage.cached_tokens == 80
    assert resp.usage.cache_write_tokens == 5
    assert resp.usage.reasoning_tokens == 3
    assert resp.usage.provider_cost_usd == Decimal("0.00123")
    assert resp.provider == "openrouter"
    # Empty / non-string content fails closed without retry.
    empty = json.loads(_success_body())
    empty["choices"][0]["message"]["content"] = "   "

    def t3(url, headers, body, timeout):
        return 200, {}, json.dumps(empty)

    with pytest.raises(ProviderError):
        _client(t3).chat(_request())


# ---------------------------------------------------------------------------
# 11. Secret scrubbing
# ---------------------------------------------------------------------------


def test_openrouter_secret_never_leaks_in_errors():
    def leaky(url, headers, body, timeout):
        # Transport echoes the secret back in the error body.
        return 400, {}, f'{{"error": "bad key {SECRET} in request"}}'

    with pytest.raises(ProviderError) as excinfo:
        _client(leaky).chat(_request())
    assert SECRET not in str(excinfo.value)
    assert "[REDACTED]" in str(excinfo.value)

    def leaky_500(url, headers, body, timeout):
        return 500, {}, f"oops {SECRET}"

    with pytest.raises(ProviderError) as excinfo2:
        _client(leaky_500).chat(_request())
    assert SECRET not in str(excinfo2.value)

    def raising(url, headers, body, timeout):
        raise ConnectionError(f"dial failed for {SECRET}")

    with pytest.raises(ProviderError) as excinfo3:
        _client(raising).chat(_request())
    assert SECRET not in str(excinfo3.value)
    # resolve_openrouter_api_key errors never contain a key either.
    with pytest.raises(OpenRouterError) as excinfo4:
        resolve_openrouter_api_key({})
    assert SECRET not in str(excinfo4.value)


# ---------------------------------------------------------------------------
# 12. AGY happy path
# ---------------------------------------------------------------------------


def test_agy_client_invokes_readonly_plan_mode_and_parses_json():
    seen: dict = {}

    class FakeResult:
        returncode = 0
        stdout = json.dumps({"result": {"briefs": [{"event_id": "e1"}]}})
        stderr = ""

    def runner(cmd, capture_output=True, text=True, timeout=None):
        seen["cmd"] = cmd
        seen["timeout"] = timeout
        # Schema file must exist at call time and be valid JSON.
        schema_idx = cmd.index("--json-schema")
        seen["schema"] = json.loads(Path(cmd[schema_idx + 1]).read_text())
        return FakeResult()

    req = _request(
        model_id="agy/gemini-4-carbon-high",
        json_schema={"type": "object", "properties": {"briefs": {"type": "array"}}},
    )
    client = AgyClient(runner=runner, clock=_Clock(), timeout_seconds=180)
    resp = client.chat(req)
    cmd = seen["cmd"]
    assert cmd[0] == "agy"
    assert cmd[1] == "-p"
    assert "stable prefix" in cmd[2]  # deterministic prompt from messages
    assert cmd[cmd.index("--model") + 1] == "gemini-4-carbon-high"
    assert cmd[cmd.index("--mode") + 1] == "plan"
    assert cmd[cmd.index("--output-format") + 1] == "json"
    assert "--disable-slash-commands" in cmd
    assert cmd[cmd.index("--print-timeout") + 1] == "180s"
    assert seen["timeout"] == 180
    assert seen["schema"] == req.json_schema
    assert resp.provider == "antigravity"
    assert resp.usage.provider_cost_usd == Decimal("0")
    assert resp.usage.prompt_tokens > 0 and resp.usage.completion_tokens > 0
    assert json.loads(resp.content) == {"briefs": [{"event_id": "e1"}]}
    # Direct (non-envelope) JSON output also parses.
    class DirectResult:
        returncode = 0
        stdout = '{"scores": []}'
        stderr = ""

    client2 = AgyClient(runner=lambda *a, **k: DirectResult(), clock=_Clock())
    resp2 = client2.chat(req)
    assert json.loads(resp2.content) == {"scores": []}
    # String envelope containing JSON parses too.
    class StrResult:
        returncode = 0
        stdout = json.dumps({"response": '{"selected": []}'})
        stderr = ""

    client3 = AgyClient(runner=lambda *a, **k: StrResult(), clock=_Clock())
    assert json.loads(client3.chat(req).content) == {"selected": []}
    # Real agy CLI v1.5.25 envelope with structured_output + input_tokens / output_tokens.
    class RealAgyResult:
        returncode = 0
        stdout = json.dumps(
            {
                "status": "SUCCESS",
                "response": "Here is the JSON:\n```json\n{\"selected\": []}\n```",
                "structured_output": {"selected": []},
                "usage": {
                    "input_tokens": 1200,
                    "output_tokens": 80,
                    "thinking_tokens": 40,
                    "cache_read_tokens": 0,
                    "total_tokens": 1280,
                },
            }
        )
        stderr = ""

    client4 = AgyClient(runner=lambda *a, **k: RealAgyResult(), clock=_Clock())
    resp4 = client4.chat(req)
    assert json.loads(resp4.content) == {"selected": []}
    assert resp4.usage.prompt_tokens == 1200
    assert resp4.usage.completion_tokens == 80
    assert resp4.usage.provider_cost_usd == Decimal("0")


# ---------------------------------------------------------------------------
# 13. AGY failures
# ---------------------------------------------------------------------------


def test_agy_client_missing_binary_permission_timeout_raise_retryable_error():
    req = _request(model_id="agy/gemini-4-carbon-high", json_schema={"type": "object"})

    def missing(cmd, **kwargs):
        raise FileNotFoundError("no such file")

    with pytest.raises(AgyClientError) as e1:
        AgyClient(runner=missing).chat(req)
    assert e1.value.retryable is True
    assert isinstance(e1.value, ProviderError)

    def perm(cmd, **kwargs):
        raise PermissionError("denied")

    with pytest.raises(AgyClientError) as e2:
        AgyClient(runner=perm).chat(req)
    assert e2.value.retryable is True

    def timeout_runner(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 180)

    with pytest.raises(AgyClientError) as e3:
        AgyClient(runner=timeout_runner).chat(req)
    assert e3.value.retryable is True

    class NonZero:
        returncode = 1
        stdout = ""
        stderr = "quota exceeded for today"

    with pytest.raises(AgyClientError) as e4:
        AgyClient(runner=lambda *a, **k: NonZero()).chat(req)
    assert e4.value.retryable is True
    # Empty / malformed stdout fails closed.
    class Empty:
        returncode = 0
        stdout = "   "
        stderr = ""

    with pytest.raises(AgyClientError):
        AgyClient(runner=lambda *a, **k: Empty()).chat(req)

    class Garbage:
        returncode = 0
        stdout = "not json at all"
        stderr = ""

    with pytest.raises(AgyClientError):
        AgyClient(runner=lambda *a, **k: Garbage()).chat(req)

    class ErrorEnv:
        returncode = 0
        stdout = json.dumps({"error": "quota exhausted"})
        stderr = ""

    with pytest.raises(AgyClientError):
        AgyClient(runner=lambda *a, **k: ErrorEnv()).chat(req)


# ---------------------------------------------------------------------------
# 14. Prompt hashes / strict schema
# ---------------------------------------------------------------------------


def test_prompt_prefix_hash_stable_volatile_last_and_schema_strict():
    events_a = [{"event_id": "e1", "text": "alpha"}]
    events_b = [{"event_id": "e2", "text": "beta"}]
    rendered_a = build_digestor_prompt(events_a, as_of="2026-12-05T00:00:00+00:00")
    rendered_b = build_digestor_prompt(events_b, as_of="2026-12-05T00:00:00+00:00")
    assert rendered_a.prefix_hash == rendered_b.prefix_hash  # stable prefix
    assert rendered_a.prompt_hash != rendered_b.prompt_hash  # volatile differs
    assert rendered_a.cache_control == (0,)
    assert rendered_a.messages[0]["role"] == "system"
    assert rendered_a.messages[1]["role"] == "user"
    assert "alpha" not in rendered_a.messages[0]["content"]
    assert "alpha" in rendered_a.messages[1]["content"]  # volatile last
    # Deterministic serialization: key order in input dicts does not matter.
    r1 = build_digestor_prompt([{"b": 2, "a": 1}], as_of="2026-12-05")
    r2 = build_digestor_prompt([{"a": 1, "b": 2}], as_of="2026-12-05")
    assert r1.prompt_hash == r2.prompt_hash
    assert json.loads(r1.messages[1]["content"])["events"] == [{"a": 1, "b": 2}]
    # Versions.
    for builder, role in (
        (build_digestor_prompt, "digestor"),
        (build_sentiment_prompt, "sentiment"),
    ):
        r = builder([], as_of="2026-12-05") if role == "digestor" else builder([], as_of="2026-12-05")  # type: ignore[operator]
        assert (r.template_id, r.template_version) == (role, "1.0.0")
        assert r.schema_version == "1.0.0"
    curator = build_curator_prompt({}, {}, [], target_size=32, max_per_sector=6, as_of="2026-12-05")
    assert (curator.template_id, curator.template_version) == ("curator", "1.0.0")
    strategist = build_strategist_prompt("AAPL", {"note": "hi"}, as_of="2026-12-05")
    assert (strategist.template_id, strategist.template_version) == ("strategist", "1.0.0")
    # Every schema is strict at every object level.
    for rendered in (rendered_a, curator, strategist):
        assert rendered.json_schema["additionalProperties"] is False
        assert rendered.json_schema["required"]
        assert rendered.json_schema["type"] == "object"

        def walk(node):
            if isinstance(node, dict):
                if node.get("type") == "object":
                    assert node.get("additionalProperties") is False
                    assert "required" in node
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)

        walk(rendered.json_schema)
    # Schema validation: valid passes, extra/missing/wrong-type fail.
    valid = json.dumps(
        {"briefs": [{"event_id": "e1", "summary": "s", "relevance": 0.5, "entities": ["x"]}]}
    )
    assert validate_json_output(valid, rendered_a.json_schema)["briefs"][0]["event_id"] == "e1"
    with pytest.raises(SchemaValidationError):
        validate_json_output('{"briefs": [], "extra": 1}', rendered_a.json_schema)
    with pytest.raises(SchemaValidationError):
        validate_json_output('{"briefs": [{"event_id": "e1"}]}', rendered_a.json_schema)
    with pytest.raises(SchemaValidationError):
        validate_json_output("```json\n" + valid + "\n```", rendered_a.json_schema)
    with pytest.raises(SchemaValidationError):
        validate_json_output("[1,2,3]", rendered_a.json_schema)


# ---------------------------------------------------------------------------
# 15. Cache math
# ---------------------------------------------------------------------------


def test_cache_hit_rate_and_savings_math():
    usage = Usage(prompt_tokens=1000, completion_tokens=100, cached_tokens=250)
    assert cache_hit_rate(usage) == Decimal("0.25")
    zero = Usage(prompt_tokens=0, completion_tokens=0, cached_tokens=0)
    assert cache_hit_rate(zero) == Decimal("0")
    assert cache_savings_usd(zero, Router().catalog["deepseek/deepseek-v4.1-flash-1017"]) == Decimal("0")
    deepseek = Router().catalog["deepseek/deepseek-v4.1-flash-1017"]
    # 250 * (0.045 - 0.0025) / 1e6 = 250 * 0.0425 / 1e6 = 0.000010625
    assert cache_savings_usd(usage, deepseek) == Decimal("0.000010625")
    assert cache_savings_usd(Usage(prompt_tokens=10, completion_tokens=1), deepseek) == Decimal("0")


# ---------------------------------------------------------------------------
# Additional negative / adversarial coverage
# ---------------------------------------------------------------------------


def test_usage_and_model_validation_adversarial():
    with pytest.raises(ValueError):
        Usage(prompt_tokens=True, completion_tokens=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        Usage(prompt_tokens=-1, completion_tokens=1)
    with pytest.raises(ValueError):
        Usage(prompt_tokens=10, completion_tokens=1, cached_tokens=11)
    with pytest.raises(ValueError):
        Usage(prompt_tokens=10, completion_tokens=1, provider_cost_usd=0.01)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        Usage(prompt_tokens=10, completion_tokens=1, provider_cost_usd=Decimal("-1"))
    with pytest.raises(RouteConfigError):
        _spec(context_window=True)  # type: ignore[arg-type]
    with pytest.raises(RouteConfigError):
        _spec(provider="unknown")  # type: ignore[arg-type]


def test_validate_json_output_type_and_bounds_adversarial():
    schema = {
        "type": "object",
        "properties": {
            "n": {"type": "integer", "minimum": 0, "maximum": 5},
            "s": {"type": "string", "minLength": 2, "maxLength": 3},
            "a": {"type": "array", "minItems": 1, "maxItems": 2, "items": {"type": "number"}},
            "e": {"type": "string", "enum": ["x", "y"]},
        },
        "required": ["n", "s", "a", "e"],
        "additionalProperties": False,
    }
    ok = validate_json_output('{"n": 3, "s": "ab", "a": [1.5], "e": "x"}', schema)
    assert ok["n"] == 3
    for bad in (
        '{"n": true, "s": "ab", "a": [1], "e": "x"}',  # bool as int
        '{"n": 99, "s": "ab", "a": [1], "e": "x"}',  # above maximum
        '{"n": -1, "s": "ab", "a": [1], "e": "x"}',  # below minimum
        '{"n": 1, "s": "a", "a": [1], "e": "x"}',  # too short
        '{"n": 1, "s": "abcd", "a": [1], "e": "x"}',  # too long
        '{"n": 1, "s": "ab", "a": [], "e": "x"}',  # too few items
        '{"n": 1, "s": "ab", "a": [1, 2, 3], "e": "x"}',  # too many items
        '{"n": 1, "s": "ab", "a": [1], "e": "z"}',  # enum
        '{"n": 1, "s": "ab", "a": [1], "e": "x", "zz": 0}',  # extra key
        '{"n": 1.5, "s": "ab", "a": [1], "e": "x"}',  # float as int
        "not json",
    ):
        with pytest.raises(SchemaValidationError):
            validate_json_output(bad, schema)


def test_openrouter_cache_control_does_not_mutate_and_payload_fields():
    captured: dict = {}

    def transport(url, headers, body, timeout):
        captured["url"] = url
        captured["headers"] = headers
        captured["body"] = json.loads(body)
        return 200, {}, _success_body()

    req = _request(
        logprobs=True,
        reasoning_effort="high",
        response_format={"type": "json_schema", "json_schema": {"name": "x", "schema": {}, "strict": True}},
    )
    original_messages = copy.deepcopy(req.messages)
    _client(transport).chat(req)
    assert req.messages == original_messages  # caller dicts untouched
    body = captured["body"]
    assert captured["url"].endswith("/chat/completions")
    assert captured["headers"]["Authorization"] == f"Bearer {SECRET}"
    assert body["usage"] == {"include": True}
    assert body["logprobs"] is True
    assert body["reasoning_effort"] == "high"
    assert body["reasoning"] == {"effort": "high"}
    assert body["max_tokens"] == 256 and body["temperature"] == 0.0
    assert body["response_format"]["type"] == "json_schema"
    # cache_control breakpoint landed on message 0's content blocks.
    first = body["messages"][0]["content"]
    assert isinstance(first, list) and first[0]["cache_control"] == {"type": "ephemeral"}
    # List-shaped content also gets breakpoints.
    req2 = _request(
        messages=(
            {
                "role": "system",
                "content": [{"type": "text", "text": "prefix"}],
            },
            {"role": "user", "content": "hi"},
        ),
        cache_control=(0,),
    )
    captured2: dict = {}

    def t2(url, headers, body, timeout):
        captured2["body"] = json.loads(body)
        return 200, {}, _success_body()

    _client(t2).chat(req2)
    assert captured2["body"]["messages"][0]["content"][0]["cache_control"] == {
        "type": "ephemeral"
    }


def test_openrouter_5xx_and_transient_retry_then_success():
    calls: list = []

    def transport(url, headers, body, timeout):
        calls.append(1)
        if len(calls) == 1:
            return 503, {}, "unavailable"
        return 200, {}, _success_body()

    sleeper = _Sleeper()
    client = _client(transport, sleeper=sleeper)
    assert client.chat(_request()).content == '{"briefs": []}'
    assert len(calls) == 2 and len(sleeper.calls) == 1 and sleeper.calls[0] > 0

    calls2: list = []

    def flaky(url, headers, body, timeout):
        calls2.append(1)
        if len(calls2) == 1:
            raise TimeoutError("timed out")
        return 200, {}, _success_body()

    assert _client(flaky).chat(_request()).content == '{"briefs": []}'
    assert len(calls2) == 2
    # Persistent 5xx exhausts retries into retryable ProviderError.
    def always_500(url, headers, body, timeout):
        return 500, {}, "boom"

    with pytest.raises(ProviderError) as excinfo:
        _client(always_500).chat(_request())
    assert excinfo.value.status_code == 500 and excinfo.value.retryable is True


def test_idempotency_key_deterministic_and_sensitive():
    a = compute_idempotency_key("digestor", {"b": 2, "a": 1})
    b = compute_idempotency_key("digestor", {"a": 1, "b": 2})
    c = compute_idempotency_key("digestor", {"a": 1, "b": 3})
    d = compute_idempotency_key("sentiment", {"a": 1, "b": 2})
    assert a == b and len(a) == 64 and all(ch in "0123456789abcdef" for ch in a)
    assert a != c and a != d
    # req_payload keyword alias is accepted too.
    assert compute_idempotency_key("digestor", req_payload={"a": 1}) == (
        compute_idempotency_key("digestor", {"a": 1})
    )


def test_error_hierarchy():
    assert issubclass(RateLimitedError, OpenRouterError)
    assert issubclass(RateLimitedError, ProviderError)
    assert issubclass(AgyClientError, ProviderError)
    assert issubclass(OpenRouterError, ProviderError) is False
    assert issubclass(ProviderError, Exception)
    assert issubclass(RouteConfigError, ValueError)
    err = RateLimitedError("x", retry_after_seconds=2.5)
    assert err.retry_after_seconds == 2.5 and err.retryable is True
    assert err.status_code == 429
    perr = ProviderError("y", status_code=400, retryable=False)
    assert perr.status_code == 400 and perr.retryable is False


def test_repair_messages_carry_error_and_invalid_output():
    rendered = build_sentiment_prompt([{"symbol": "AAPL"}], as_of="2026-12-05")
    err = SchemaValidationError("missing required key 'scores'")
    repair = build_repair_messages(rendered, '{"bad": 1}', err)
    assert repair[0] == rendered.messages[0]  # stable prefix preserved
    assert repair[-1]["role"] == "user"
    joined = " ".join(str(m.get("content", "")) for m in repair)
    assert "missing required key" in joined
    assert '{"bad": 1}' in joined
    assert "scores" in joined  # schema included for the retry


def test_builders_reject_invalid_inputs():
    with pytest.raises(ValueError):
        build_curator_prompt({}, {}, [], target_size=0, max_per_sector=6, as_of="2026-12-05")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        build_strategist_prompt("", {}, as_of="2026-12-05")
    with pytest.raises(ValueError):
        build_strategist_prompt("AAPL", {}, mode="bogus", as_of="2026-12-05")
    with pytest.raises(ValueError):
        build_digestor_prompt([], as_of=None)


def test_prefix_hash_stable_for_all_roles():
    # F1: messages[0] must be constant per role (no volatile interpolation).
    d1 = build_digestor_prompt([{"event_id": "e1"}], as_of="2026-12-05")
    d2 = build_digestor_prompt([{"event_id": "zzz"}, {"event_id": "e2"}], as_of="2026-12-06")
    assert d1.prefix_hash == d2.prefix_hash
    assert d1.messages[0] == d2.messages[0]
    s1 = build_sentiment_prompt([{"symbol": "AAPL"}], as_of="2026-12-05")
    s2 = build_sentiment_prompt([{"symbol": "MSFT"}], as_of="2026-12-06")
    assert s1.prefix_hash == s2.prefix_hash
    assert s1.messages[0] == s2.messages[0]
    c1 = build_curator_prompt({}, {}, [], target_size=32, max_per_sector=6, as_of="2026-12-05")
    c2 = build_curator_prompt({"a": 1}, {"b": 2}, [{"x": 1}], target_size=10, max_per_sector=2, as_of="2026-12-06")
    assert c1.prefix_hash == c2.prefix_hash  # different target_size/max_per_sector
    assert c1.messages[0] == c2.messages[0]
    assert "32" not in c1.messages[0]["content"] and "target_size" in c1.messages[0]["content"]
    assert json.loads(c2.messages[1]["content"])["target_size"] == 10
    g1 = build_strategist_prompt("AAPL", {"note": 1}, mode="consult", as_of="2026-12-05")
    g2 = build_strategist_prompt("MSFT", {"note": 2}, mode="reentry", as_of="2026-12-06")
    g3 = build_strategist_prompt("TSLA", {"note": 3}, mode="negotiate", as_of="2026-12-07")
    assert g1.prefix_hash == g2.prefix_hash == g3.prefix_hash  # symbol+mode stable
    assert g1.messages[0] == g2.messages[0] == g3.messages[0]
    for sym in ("AAPL", "MSFT", "TSLA"):
        assert sym not in g1.messages[0]["content"]
    assert "symbol" in g1.messages[0]["content"] and "mode" in g1.messages[0]["content"]
    payload2 = json.loads(g2.messages[1]["content"])
    assert payload2["symbol"] == "MSFT" and payload2["mode"] == "reentry"
    assert g1.prefix_hash != d1.prefix_hash  # distinct per role


def test_validate_json_output_adversarial_huge_and_deep_and_duplicate():
    # F2: all must raise SchemaValidationError, never raw ValueError/OverflowError.
    schema = {
        "type": "object",
        "properties": {"n": {"type": "integer", "minimum": 0, "maximum": 5}},
        "required": ["n"],
        "additionalProperties": False,
    }
    with pytest.raises(SchemaValidationError):
        validate_json_output('{"n": ' + "9" * 400 + "}", schema)  # OverflowError territory
    with pytest.raises(SchemaValidationError):
        validate_json_output('{"n": ' + "9" * 5000 + "}", schema)  # int digit-limit ValueError
    with pytest.raises(SchemaValidationError):
        validate_json_output("[" * 5000 + "]" * 5000, schema)  # RecursionError territory
    with pytest.raises(SchemaValidationError):
        validate_json_output('{"n": 1, "n": 2}', schema)  # duplicate key
    with pytest.raises(SchemaValidationError):
        validate_json_output('{"n": 1, "nested": {"a": 1, "a": 2}}', schema)  # nested duplicate


def test_agy_usage_hint_strict_and_estimated_label():
    # F3: negative/bool/float hints rejected; estimated counts labeled.
    req = _request(model_id="agy/gemini-4-carbon-high", json_schema={"type": "object"})

    def make_runner(stdout_text):
        class R:
            returncode = 0
            stdout = stdout_text
            stderr = ""

        return lambda *a, **k: R()

    for bad in (
        {"prompt_tokens": -1, "completion_tokens": 1},
        {"prompt_tokens": True, "completion_tokens": 1},
        {"prompt_tokens": 1.9, "completion_tokens": 1},
        {"prompt_tokens": 1, "completion_tokens": -5},
        {"prompt_tokens": 1, "completion_tokens": 2.5},
    ):
        envelope = json.dumps({"result": {"x": 1}, "usage": bad})
        with pytest.raises(AgyClientError) as excinfo:
            AgyClient(runner=make_runner(envelope)).chat(req)
        assert excinfo.value.retryable is True
    # Estimated path: no usage hint -> usage_estimated True.
    resp = AgyClient(runner=make_runner('{"result": {"x": 1}}')).chat(req)
    assert resp.raw["usage_estimated"] is True
    # Hint path: valid usage -> usage_estimated False.
    good = json.dumps({"result": {"x": 1}, "usage": {"prompt_tokens": 10, "completion_tokens": 5}})
    resp2 = AgyClient(runner=make_runner(good)).chat(req)
    assert resp2.raw["usage_estimated"] is False
    assert resp2.usage.prompt_tokens == 10 and resp2.usage.completion_tokens == 5


def test_openrouter_secret_not_in_cause_or_traceback():
    # F4: secret in neither str(exc) nor __cause__ nor formatted traceback.
    import traceback as tb

    def raising(url, headers, body, timeout):
        raise ConnectionError(f"dial failed for {SECRET}")

    with pytest.raises(ProviderError) as excinfo:
        _client(raising).chat(_request())
    exc = excinfo.value
    assert SECRET not in str(exc)
    assert exc.__cause__ is None
    assert SECRET not in repr(exc.__cause__)
    formatted = "".join(tb.format_exception(type(exc), exc, exc.__traceback__))
    assert SECRET not in formatted


def test_openrouter_429_retry_after_exceeding_deadline_raises_fast():
    # F5: Retry-After beyond deadline -> immediate RateLimitedError, no sleep.
    calls: list = []

    def transport(url, headers, body, timeout):
        calls.append(1)
        return 429, {"Retry-After": "3600"}, '{"error": "rate limited"}'

    sleeper = _Sleeper()
    client = _client(transport, sleeper=sleeper)
    with pytest.raises(RateLimitedError) as excinfo:
        client.chat(_request(timeout_seconds=90.0))
    assert excinfo.value.retry_after_seconds == 3600.0
    assert excinfo.value.retryable is True
    assert sleeper.calls == []  # zero wasted deadline sleep
    assert len(calls) == 1


def test_openrouter_hardening_cache_control_https_and_cost():
    # F6 + Finding-2: out-of-range cache_control, http base_url, huge cost.
    with pytest.raises(OpenRouterError) as cc:
        _client(lambda u, h, b, t: (200, {}, _success_body())).chat(
            _request(cache_control=(99,))
        )
    assert cc.value.retryable is False
    with pytest.raises((ValueError, OpenRouterError)):
        OpenRouterClient(api_key=SECRET, base_url="http://openrouter.ai/api/v1")
    huge = json.loads(_success_body())
    huge["usage"]["cost"] = "1e999"

    def t_huge(url, headers, body, timeout):
        return 200, {}, json.dumps(huge)

    with pytest.raises(ProviderError):
        _client(t_huge).chat(_request())
    # Sane guard: 1500.25 passes; high precision preserved losslessly.
    ok_body = _success_body() .replace('"cost": 0.00123', '"cost": 1500.25')
    resp = _client(lambda u, h, b, t: (200, {}, ok_body)).chat(_request())
    assert resp.usage.provider_cost_usd == Decimal("1500.25")
    hi_body = _success_body().replace(
        '"cost": 0.00123', '"cost": 0.012345678901234567890123456789'
    )
    hi_resp = _client(lambda u, h, b, t: (200, {}, hi_body)).chat(_request())
    assert hi_resp.usage.provider_cost_usd == Decimal(
        "0.012345678901234567890123456789"
    )
    over_body = _success_body().replace('"cost": 0.00123', '"cost": 1001')
    resp_over = _client(lambda u, h, b, t: (200, {}, over_body)).chat(_request())
    assert resp_over.usage.provider_cost_usd == Decimal("1001")


def test_router_catalog_binding_glm_ban_and_freshness():
    # Finding-1: runnable specs must be listed+matching; GLM banned; freshness on routes.
    from src.llm.models import RoleRoute as _RoleRoute
    from src.llm.router import BANNED_MODELS, default_catalog

    assert BANNED_MODELS == frozenset(
        {"z-ai/glm-5.3-flash", "z-ai/glm-5.3-flash-20260826", "openai/gpt-6.1-terra"}
    )
    assert "z-ai/glm-5.3-flash" not in default_catalog()
    # Unlisted primary rejected.
    unlisted = _spec(model_id="x/unlisted-model")
    route_unlisted = _RoleRoute(
        role="digestor", tier="A", primary=unlisted, fallbacks=(),
        max_output_tokens=128, temperature=0.0, require_structured=True,
    )
    with pytest.raises(RouteConfigError):
        Router(routes={"digestor": route_unlisted})
    # Empty catalog + default routes fails closed (never falls back).
    with pytest.raises(RouteConfigError):
        Router(catalog={}, routes=None)
    # Custom route containing GLM rejected (banned in catalog and routes).
    glm_spec = _spec(
        model_id="z-ai/glm-5.3-flash",
        canonical_aliases=("z-ai/glm-5.3-flash-20260826",),
    )
    # A catalog containing a banned spec is rejected outright.
    with pytest.raises(RouteConfigError):
        Router(catalog={glm_spec.model_id: glm_spec})
    # A banned canonical alias on an otherwise clean spec is also rejected.
    alias_spec = _spec(
        model_id="x/alias-ban",
        canonical_aliases=("z-ai/glm-5.3-flash-20260826",),
    )
    with pytest.raises(RouteConfigError):
        Router(catalog={alias_spec.model_id: alias_spec})
    route_glm_fb = _RoleRoute(
        role="digestor", tier="A", primary=default_catalog()["deepseek/deepseek-v4.1-flash-1017"],
        fallbacks=(glm_spec,), max_output_tokens=128, temperature=0.0,
        require_structured=True,
    )
    with pytest.raises(RouteConfigError):
        Router(routes={"digestor": route_glm_fb})
    route_glm_primary = _RoleRoute(
        role="digestor", tier="A", primary=glm_spec, fallbacks=(),
        max_output_tokens=128, temperature=0.0, require_structured=True,
    )
    with pytest.raises(RouteConfigError):
        Router(routes={"digestor": route_glm_primary})
    # Stale runnable spec: catalog fresh but route stale -> reported stale.
    # Construct via catalog-default + stale route spec object (bypass binding
    # by verifying freshness inspects routes: catalog entry fresh, route stale).
    stale_at = datetime(2026, 12, 5, 14, 50, 58, tzinfo=UTC)
    fresh_router = Router()
    assert fresh_router.check_catalog_freshness(now=stale_at)[0] is True
    # Build a router where one route uses a stale spec distinct from catalog:
    # use a custom catalog that mirrors the route spec (binding holds) but
    # contains a stale entry only reachable via the route.
    stale_spec = _spec(
        model_id="deepseek/deepseek-v4.1-flash-1017",
        verified_at=stale_at - timedelta(days=100),
    )
    cat = dict(default_catalog())
    cat[stale_spec.model_id] = stale_spec
    stale_route = _RoleRoute(
        role="digestor", tier="A", primary=stale_spec,
        fallbacks=(default_catalog()["meta/muse-ember"],),
        max_output_tokens=128, temperature=0.0, require_structured=True,
    )
    stale_router = Router(catalog=cat, routes={"digestor": stale_route})
    is_fresh, warns = stale_router.check_catalog_freshness(now=stale_at)
    assert is_fresh is False and len(warns) >= 1
    # Route-only staleness: catalog fresh, injected stale route -> stale.
    router_route_only = Router()
    assert router_route_only.check_catalog_freshness(now=stale_at)[0] is True
    router_route_only.routes["digestor"] = stale_route  # type: ignore[assignment]
    assert router_route_only.check_catalog_freshness(now=stale_at)[0] is False
    # Mismatched (same id, different price) also rejected.
    mismatch = _spec(
        model_id="deepseek/deepseek-v4.1-flash-1017",
        price_in_per_m=Decimal("999"),
    )
    route_mm = _RoleRoute(
        role="digestor", tier="A", primary=mismatch, fallbacks=(),
        max_output_tokens=128, temperature=0.0, require_structured=True,
    )
    with pytest.raises(RouteConfigError):
        Router(routes={"digestor": route_mm})


def test_openrouter_duplicate_keys_rejected():
    # Finding-2: duplicate model/usage keys -> ProviderError.
    dup_model = (
        '{"model": "deepseek/deepseek-v4.1-flash-1017", '
        '"model": "meta/muse-ember", "choices": [{"message": {"content": "x"}}], '
        '"usage": {"prompt_tokens": 1, "completion_tokens": 1}}'
    )
    with pytest.raises(ProviderError):
        _client(lambda u, h, b, t: (200, {}, dup_model)).chat(_request())
    dup_usage = (
        '{"model": "deepseek/deepseek-v4.1-flash-1017", '
        '"choices": [{"message": {"content": "x"}}], '
        '"usage": {"prompt_tokens": 1, "completion_tokens": 1}, '
        '"usage": {"prompt_tokens": 1, "completion_tokens": 1}}'
    )
    with pytest.raises(ProviderError):
        _client(lambda u, h, b, t: (200, {}, dup_usage)).chat(_request())


def test_openrouter_secret_straddling_truncation_and_context():
    # Finding-3: key straddling char 500 fully redacted; __context__ cleared.
    padding = "a" * 490
    body = f"{padding} {SECRET}" + "b" * 100

    def leaky(url, headers, body_text, timeout):
        return 400, {}, body

    with pytest.raises(ProviderError) as excinfo:
        _client(leaky).chat(_request())
    exc = excinfo.value
    assert SECRET not in str(exc)
    assert SECRET[:8] not in str(exc)  # prefix must not leak either
    assert exc.__context__ is None
    assert exc.__cause__ is None
    import traceback as tb

    formatted = "".join(tb.format_exception(type(exc), exc, exc.__traceback__))
    assert SECRET not in formatted
    assert SECRET[:8] not in formatted


def test_resolve_key_blank_llm_env_fails_closed(monkeypatch):
    # Finding-3: blank/non-string config.LLM_API_KEY_ENV fails closed.
    import config

    for bad in ("", "   ", None, 123):
        monkeypatch.setattr(config, "LLM_API_KEY_ENV", bad)
        with pytest.raises(OpenRouterError):
            resolve_openrouter_api_key({"OPENAI_API_KEY": "oa-key"})
    # Primary still wins when present even with blank fallback name.
    monkeypatch.setattr(config, "LLM_API_KEY_ENV", "")
    assert resolve_openrouter_api_key(
        {"OPENROUTER_API_KEY": "or-key", "OPENAI_API_KEY": "oa-key"}
    ) == "or-key"


def test_agy_strict_output_and_usage_edges():
    # Finding-4: scalar/{ } usage, plain-text result, dup keys, huge ints.
    req = _request(model_id="agy/gemini-4-carbon-high", json_schema={"type": "object"})

    def run_text(text):
        class R:
            returncode = 0
            stdout = text
            stderr = ""

        return AgyClient(runner=lambda *a, **k: R()).chat(req)

    # Scalar usage rejected.
    with pytest.raises(AgyClientError) as e_scalar:
        run_text(json.dumps({"result": {"x": 1}, "usage": 5}))
    assert e_scalar.value.retryable is True
    # Empty-dict usage rejected.
    with pytest.raises(AgyClientError):
        run_text(json.dumps({"result": {"x": 1}, "usage": {}}))
    # List usage rejected.
    with pytest.raises(AgyClientError):
        run_text(json.dumps({"result": {"x": 1}, "usage": [1, 2]}))
    # Absent usage estimates; explicit null usage is malformed and rejected.
    assert run_text('{"result": {"x": 1}}').raw["usage_estimated"] is True
    with pytest.raises(AgyClientError) as e_null:
        run_text('{"result": {"x": 1}, "usage": null}')
    assert e_null.value.retryable is True
    # Plain-text result rejected (must be strict JSON).
    with pytest.raises(AgyClientError):
        run_text(json.dumps({"result": "just plain text"}))
    # Duplicate keys inside result string rejected.
    dup_inner = json.dumps({"result": '{"a": 1, "a": 2}'})
    with pytest.raises(AgyClientError):
        run_text(dup_inner)
    # 5000-digit int inside result rejected.
    huge_inner = json.dumps({"result": '{"n": ' + "9" * 5000 + "}"})
    with pytest.raises(AgyClientError):
        run_text(huge_inner)
    # Valid inner JSON still passes.
    assert json.loads(run_text(json.dumps({"result": '{"a": 1}'})).content) == {"a": 1}


def test_validate_json_output_lossless_bounds():
    # Finding-5: Decimal bounds reject 1.00000000000000001 and -1e-999.
    schema = {
        "type": "object",
        "properties": {"r": {"type": "number", "minimum": 0, "maximum": 1}},
        "required": ["r"],
        "additionalProperties": False,
    }
    assert validate_json_output('{"r": 0.5}', schema)["r"] == 0.5
    with pytest.raises(SchemaValidationError):
        validate_json_output('{"r": 1.00000000000000001}', schema)
    with pytest.raises(SchemaValidationError):
        validate_json_output('{"r": -1e-999}', schema)
    # Valid Decimals convert to float on return.
    out = validate_json_output('{"r": 0.25}', schema)
    assert isinstance(out["r"], float) and out["r"] == 0.25


def test_agy_nan_infinity_and_surrogate_rejected():
    # Final polish: non-standard constants and lone surrogates fail closed.
    req = _request(model_id="agy/gemini-4-carbon-high", json_schema={"type": "object"})

    def run_text(text):
        class R:
            returncode = 0
            stdout = text
            stderr = ""

        return AgyClient(runner=lambda *a, **k: R()).chat(req)

    # NaN inside string result (inner JSON) rejected.
    with pytest.raises(AgyClientError) as e_nan:
        run_text('{"result": "{\\"x\\": NaN}"}')
    assert e_nan.value.retryable is True
    # Infinity in structured result rejected (outer parse_constant).
    with pytest.raises(AgyClientError) as e_inf:
        run_text('{"result": {"x": Infinity}}')
    assert e_inf.value.retryable is True
    # -Infinity in outer envelope rejected.
    with pytest.raises(AgyClientError):
        run_text('{"result": {"x": -Infinity}}')
    # Lone surrogate inside structured result rejected (not raw UnicodeEncodeError).
    with pytest.raises(AgyClientError) as e_sur:
        run_text('{"result": {"a": "\\ud800"}}')
    assert e_sur.value.retryable is True
    assert "AGY response contains invalid UTF-8 / lone surrogate" in str(e_sur.value)
    # Consistency: NaN rejected in OpenRouter bodies and prompt validation.
    nan_body = (
        '{"model": "deepseek/deepseek-v4.1-flash-1017", '
        '"choices": [{"message": {"content": "x"}}], '
        '"usage": {"prompt_tokens": 1, "completion_tokens": 1, "cost": NaN}}'
    )
    with pytest.raises(ProviderError):
        _client(lambda u, h, b, t: (200, {}, nan_body)).chat(_request())
    with pytest.raises(SchemaValidationError):
        validate_json_output('{"r": Infinity}', {
            "type": "object",
            "properties": {"r": {"type": "number"}},
            "required": ["r"],
            "additionalProperties": False,
        })


def test_agy_escaped_lone_surrogate_all_forms():
    # Round-4: JSON-escaped \\ud800 rejected; valid pair \\ud83d\\ude00 accepted.
    req = _request(model_id="agy/gemini-4-carbon-high", json_schema={"type": "object"})

    def run_text(text):
        class R:
            returncode = 0
            stdout = text
            stderr = ""

        return AgyClient(runner=lambda *a, **k: R()).chat(req)

    usage = '"usage": {"prompt_tokens": 10, "completion_tokens": 5}'
    lone_cases = [
        # (a) string-wrapped result, without/with usage
        '{"result": "{\\"a\\": \\"\\ud800\\"}"}',
        '{"result": "{\\"a\\": \\"\\ud800\\"}", ' + usage + "}",
        # (b) direct JSON object, without/with usage
        '{"a": "\\ud800"}',
        '{"a": "\\ud800", ' + usage + "}",
        # (c) structured dict result
        '{"result": {"a": "\\ud800"}}',
    ]
    for text in lone_cases:
        with pytest.raises(AgyClientError) as excinfo:
            run_text(text)
        assert excinfo.value.retryable is True
    valid_cases = [
        '{"result": "{\\"a\\": \\"\\ud83d\\ude00\\"}"}',
        '{"result": "{\\"a\\": \\"\\ud83d\\ude00\\"}", ' + usage + "}",
        '{"a": "\\ud83d\\ude00"}',
        '{"a": "\\ud83d\\ude00", ' + usage + "}",
        '{"result": {"a": "\\ud83d\\ude00"}}',
    ]
    for text in valid_cases:
        resp = run_text(text)
        assert json.loads(resp.content)["a"] == "😀"


def test_client_fails_closed_without_key():
    def transport(url, headers, body, timeout):  # pragma: no cover - must not run
        raise AssertionError("transport must not be called without a key")

    client = OpenRouterClient(
        api_key=None, transport=transport, clock=_Clock(), sleeper=_Sleeper()
    )
    # Ensure env has no keys for this check.
    import os

    saved = {k: os.environ.get(k) for k in ("OPENROUTER_API_KEY", "OPENAI_API_KEY")}
    os.environ.pop("OPENROUTER_API_KEY", None)
    os.environ.pop("OPENAI_API_KEY", None)
    try:
        with pytest.raises(OpenRouterError):
            client.chat(_request())
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
