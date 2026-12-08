"""SPEC-W5-01: System 1 client, $0.10/day ledger & kill switch (100% offline)."""

from __future__ import annotations

import copy
import importlib
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

import config
from src.system1.client import (
    BANNED_MODELS,
    SYSTEMONE_ALLOWED_ENDPOINTS,
    SYSTEMONE_DEFAULT_MODEL,
    SYSTEMONE_ENDPOINT,
    SYSTEMONE_PROTOCOL_VERSION,
    SystemOneClient,
    SystemOneError,
    SystemOneRateLimitError,
    SystemOneRequest,
    SystemOneSchemaError,
    SystemOneUnavailableError,
    compute_idempotency_key,
    resolve_openrouter_api_key,
    validate_system1_model,
)
from src.system1.kill_switch import (
    SCHEMA_ERROR_TRIP_THRESHOLD,
    SystemOneKillSwitch,
)
from src.system1.ledger import (
    SYSTEM1_DAILY_LIMIT_USD,
    SYSTEM1_HALT_REFUSAL_THRESHOLD,
    SYSTEM1_LEDGER_SCHEMA_VERSION,
    SYSTEM1_PRICE_IN_PER_M_USD,
    SYSTEM1_PRICE_OUT_PER_M_USD,
    SYSTEM1_RESERVATION_SAFETY_MULTIPLIER,
    SystemOneBudgetExceededError,
    SystemOneBudgetLedger,
    SystemOneMode,
    SystemOneUsage,
)

NOW = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
SECRET = "sk-test-SECRET-12345"
FIXTURE_PATH = Path(__file__).resolve().parents[2] / "tests" / "system1" / "fixtures" / "systemone_protocol_verified.json"


def _clock():
    return NOW


def _ledger(tmp_path, name="system1.db"):
    return SystemOneBudgetLedger(tmp_path / name, clock=_clock)


def _request(**overrides):
    fields = {
        "model_id": SYSTEMONE_DEFAULT_MODEL,
        "question_key": "catalyst_authenticity",
        "instructions": "Is the claimed catalyst a real, material, entity-correct event?",
        "state": ('{"symbol": "NVDA", "event_id": "sec-8k-probe-2026-12-06"}',),
        "choices": ("authentic", "not_authentic", "abstain"),
        "criteria": (
            ("authentic", "Verified primary source."),
            ("not_authentic", "Unverified or immaterial."),
            ("abstain", "Insufficient evidence."),
        ),
    }
    fields.update(overrides)
    return SystemOneRequest(**fields)


def _fixture():
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def _good_payload():
    return copy.deepcopy(_fixture()["response_sample"])


class Transport:
    """Scripted mock transport; records every call."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def __call__(self, url, headers, body, timeout):
        self.calls.append({"url": url, "headers": dict(headers), "body": body, "timeout": timeout})
        item = self.script.pop(0) if self.script else (500, {}, "no scripted response")
        if isinstance(item, BaseException):
            raise item
        status, hdrs, payload = item
        body_text = payload if isinstance(payload, str) else json.dumps(payload)
        return status, hdrs, body_text


def _client(tmp_path, transport, *, ledger=None, kill=None, name="system1.db", **kw):
    ledger = ledger or _ledger(tmp_path, name)
    if kill is None:
        kill = SystemOneKillSwitch(kill_file_path=tmp_path / "system1_kill", ledger=ledger, enabled=True, env_kill_switch=False, clock=_clock)
    kw.setdefault("clock", lambda: 1000.0)
    kw.setdefault("sleeper", lambda s: None)
    return SystemOneClient(api_key=SECRET, ledger=ledger, kill_switch=kill, transport=transport, **kw), ledger, kill


def test_verified_protocol_fixture_parses_cleanly(tmp_path):
    fixture = _fixture()
    assert fixture["protocol_version"] == SYSTEMONE_PROTOCOL_VERSION == "2026-12-06-verified"
    assert fixture["endpoint"] == SYSTEMONE_ENDPOINT
    assert SYSTEMONE_ALLOWED_ENDPOINTS == frozenset({SYSTEMONE_ENDPOINT})
    assert SYSTEM1_LEDGER_SCHEMA_VERSION == 1
    assert SYSTEM1_DAILY_LIMIT_USD == Decimal("0.25")
    assert SYSTEM1_RESERVATION_SAFETY_MULTIPLIER == Decimal("1.10")
    assert SYSTEM1_HALT_REFUSAL_THRESHOLD == 3
    assert SYSTEM1_PRICE_IN_PER_M_USD == Decimal("0.020")
    assert SYSTEM1_PRICE_OUT_PER_M_USD == Decimal("0.00")
    assert "z-ai/glm-5.3-flash" in BANNED_MODELS and "gpt-6.1-terra" in BANNED_MODELS
    transport = Transport([(200, {}, fixture["response_sample"])])
    client, ledger, kill = _client(tmp_path, transport)
    req = _request(state=tuple(fixture["request_sample"]["state"]))
    resp = client.decide(req)
    assert resp.choice == "authentic"
    assert resp.model_id == "perplexity/pplx-decider-v1.2-20261016"
    assert resp.requested_model_id == SYSTEMONE_DEFAULT_MODEL
    assert resp.provider == "Perplexity"
    assert resp.usage.input_tokens == 300 and resp.usage.output_tokens == 1
    assert resp.usage.provider_cost_usd == Decimal("0.000006")
    assert abs(sum(resp.choice_probabilities.values()) - 1.0) < 1e-9
    assert resp.idempotency_key == compute_idempotency_key(req)
    assert len(transport.calls) == 1
    sent = json.loads(transport.calls[0]["body"])
    assert sent["model"] == SYSTEMONE_DEFAULT_MODEL
    assert sent["state"] == list(fixture["request_sample"]["state"])
    assert sent["questions"]["catalyst_authenticity"]["type"] == "choice"
    assert transport.calls[0]["url"] == SYSTEMONE_ENDPOINT
    totals = ledger.day_totals()
    assert totals.spent_usd == Decimal("0.000006") and totals.reserved_usd == Decimal("0")
    assert totals.call_count == 1 and totals.mode is SystemOneMode.NORMAL
    assert not kill.is_engaged()


def test_endpoint_allowlist_rejects_other_urls(tmp_path):
    ledger = _ledger(tmp_path)
    for bad in (
        "https://openrouter.ai/api/v1/systemone",
        "https://openrouter.ai/api/alpha/decisions/",
        "http://openrouter.ai/api/alpha/decisions",
        "https://evil.example/api/alpha/decisions",
        "",
    ):
        with pytest.raises(SystemOneError):
            SystemOneClient(endpoint=bad, api_key=SECRET, ledger=ledger, transport=Transport([]))
    assert ledger.day_totals().spent_usd == Decimal("0")


def test_model_validation_allows_pplx_decider_and_rejects_banned_or_other_models(tmp_path):
    for ok in (SYSTEMONE_DEFAULT_MODEL, "perplexity/pplx-decider-latest", "perplexity/pplx-decider-v1.2-20261016"):
        assert validate_system1_model(ok) == ok
        assert config.validate_system1_model_config(ok) == ok
    for bad in ("z-ai/glm-5.3-flash", "gpt-6.1-terra", "typesafe/jev-1.14", "openai/gpt-4o", "perplexity/sonar", "", None, 42):
        with pytest.raises((SystemOneError, ValueError)):
            validate_system1_model(bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            config.validate_system1_model_config(bad)  # type: ignore[arg-type]
    # Banned request model fails before reserve/transport.
    transport = Transport([(200, {}, _good_payload())])
    client, ledger, _kill = _client(tmp_path, transport)
    with pytest.raises(SystemOneError):
        client.decide(_request(model_id="z-ai/glm-5.3-flash"))
    assert transport.calls == [] and ledger.day_totals().spent_usd == Decimal("0")
    # Banned echoed model is rejected after the call.
    payload = _good_payload()
    payload["model"] = "typesafe/jev-1.14"
    transport2 = Transport([(200, {}, payload)])
    client2, _l2, _k2 = _client(tmp_path, transport2, name="s2.db")
    with pytest.raises(SystemOneError):
        client2.decide(_request())
    assert len(transport2.calls) == 1


def test_choice_probability_validation_and_schema_errors(tmp_path):
    cases = []
    p = _good_payload(); del p["answers"]["catalyst_authenticity"]["probabilities"]["abstain"]; cases.append(p)
    p = _good_payload(); p["answers"]["catalyst_authenticity"]["probabilities"]["extra"] = 0.0; cases.append(p)
    p = _good_payload(); p["answers"]["catalyst_authenticity"]["choice"] = "bogus"; cases.append(p)
    p = _good_payload(); p["answers"]["catalyst_authenticity"]["probabilities"]["authentic"] = float("nan"); cases.append(p)
    p = _good_payload(); p["answers"]["catalyst_authenticity"]["probabilities"]["authentic"] = float("inf"); cases.append(p)
    p = _good_payload(); p["answers"]["catalyst_authenticity"]["probabilities"]["authentic"] = 1.5; cases.append(p)
    p = _good_payload(); p["answers"]["catalyst_authenticity"]["probabilities"]["authentic"] = -0.1; cases.append(p)
    p = _good_payload(); p["answers"]["catalyst_authenticity"]["probabilities"] = {"authentic": 0.5, "not_authentic": 0.2, "abstain": 0.1}; cases.append(p)
    p = _good_payload(); del p["usage"]; cases.append(p)
    p = _good_payload(); del p["usage"]["input_tokens"]; cases.append(p)
    for i, payload in enumerate(cases):
        transport = Transport([(200, {}, payload)])
        client, ledger, kill = _client(tmp_path, transport, name=f"schema{i}.db")
        with pytest.raises(SystemOneSchemaError):
            client.decide(_request())
        assert kill.status().consecutive_schema_errors == 1
        assert not kill.is_engaged()
        assert ledger.day_totals().reserved_usd == Decimal("0")
        assert ledger.day_totals().spent_usd == Decimal("0")


def test_protocol_drift_trips_kill_switch_and_raises_unavailable(tmp_path):
    payloads = [
        {},
        {"model": "perplexity/pplx-decider-v1.2-20261016", "answers": {}},
        {"answers": {"catalyst_authenticity": {"type": "ranking", "choice": "authentic"}}},
        {"answers": {"other_question": {"type": "choice"}}},
    ]
    for i, payload in enumerate(payloads):
        transport = Transport([(200, {}, payload)])
        client, ledger, kill = _client(tmp_path, transport, name=f"drift{i}.db")
        with pytest.raises(SystemOneUnavailableError):
            client.decide(_request())
        assert kill.is_engaged()
        assert "protocol_drift" in (kill.status().reason or "")
        assert (tmp_path / "system1_kill").exists() or kill.status().in_memory_latched
        assert ledger.day_totals().reserved_usd == Decimal("0")
        # Engaged kill blocks the next call before transport.
        before = len(transport.calls)
        with pytest.raises(SystemOneUnavailableError):
            client.decide(_request())
        assert len(transport.calls) == before


def test_429_retry_after_reuses_reservation_without_double_charge(tmp_path):
    sleeps = []
    ticks = iter([1000.0, 1000.0, 1000.05])
    transport = Transport([(429, {"Retry-After": "2"}, "rate limited"), (200, {}, _good_payload())])
    client, ledger, _kill = _client(tmp_path, transport, sleeper=sleeps.append, clock=lambda: next(ticks, 1000.05))
    resp = client.decide(_request())
    assert resp.choice == "authentic"
    assert len(transport.calls) == 2
    assert sleeps == [2.0]
    assert transport.calls[0]["headers"]["Idempotency-Key"] == transport.calls[1]["headers"]["Idempotency-Key"]
    totals = ledger.day_totals()
    assert totals.spent_usd == Decimal("0.000006") and totals.reserved_usd == Decimal("0")
    assert totals.call_count == 1
    # Exhausted 429 releases and raises RateLimit.
    transport2 = Transport([(429, {"Retry-After": "0"}, "rl"), (429, {"Retry-After": "0"}, "rl")])
    client2, ledger2, _k2 = _client(tmp_path, transport2, name="rl.db")
    with pytest.raises(SystemOneRateLimitError):
        client2.decide(_request())
    assert len(transport2.calls) == 2 and ledger2.day_totals().reserved_usd == Decimal("0")


def test_secret_never_leaks_in_errors(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    # Transport exception containing the secret.
    t1 = Transport([RuntimeError(f"boom {SECRET}")])
    c1, _l1, _k1 = _client(tmp_path, t1, name="leak1.db")
    with pytest.raises(SystemOneError) as e1:
        c1.decide(_request())
    assert SECRET not in str(e1.value)
    # HTTP error body containing the secret.
    t2 = Transport([(500, {}, f"provider echo {SECRET}")])
    c2, _l2, _k2 = _client(tmp_path, t2, name="leak2.db")
    with pytest.raises(SystemOneError) as e2:
        c2.decide(_request())
    assert SECRET not in str(e2.value)
    # Schema error body containing the secret.
    payload = _good_payload()
    payload["answers"]["catalyst_authenticity"]["probabilities"]["authentic"] = 9.9
    payload["secret_echo"] = SECRET
    t3 = Transport([(200, {}, payload)])
    c3, _l3, _k3 = _client(tmp_path, t3, name="leak3.db")
    with pytest.raises(SystemOneError) as e3:
        c3.decide(_request())
    assert SECRET not in str(e3.value)
    assert SECRET not in caplog.text


def test_ledger_enforces_twenty_five_cent_ceiling_and_reconciles_provider_cost(tmp_path):
    for bad in (Decimal("0"), Decimal("-0.01"), Decimal("25.01"), Decimal("50"), 0.25, True, "0.25", Decimal("NaN"), Decimal("Infinity")):
        with pytest.raises(ValueError, match="daily_limit_usd"):
            SystemOneBudgetLedger(tmp_path / "bad.db", daily_limit_usd=bad, clock=_clock)  # type: ignore[arg-type]
    ledger = _ledger(tmp_path)
    assert ledger.daily_limit_usd == Decimal("0.25")
    expected = (Decimal(628) * Decimal("0.020") / Decimal("1000000")) * Decimal("1.10")
    assert ledger.estimate_max_cost_usd(1000) == expected
    # max(computed, provider): provider wins when larger.
    usage = SystemOneUsage(input_tokens=300, output_tokens=1, provider_cost_usd=Decimal("0.001"))
    assert ledger.compute_actual_cost_usd(usage) == Decimal("0.001")
    # Computed wins when provider is smaller.
    small = SystemOneUsage(input_tokens=300, output_tokens=1, provider_cost_usd=Decimal("0.000001"))
    assert ledger.compute_actual_cost_usd(small) == Decimal("0.000006")
    res = ledger.reserve(model_id=SYSTEMONE_DEFAULT_MODEL, rubric_id="catalyst_authenticity", idempotency_key="k1", payload_bytes=100)
    actual = ledger.reconcile(res, usage=usage, resolved_model="perplexity/pplx-decider-v1.2-20261016")
    assert actual == Decimal("0.001")
    totals = ledger.day_totals()
    assert totals.spent_usd == Decimal("0.001") and totals.remaining_usd == Decimal("0.249")
    report = ledger.daily_report()
    assert report["spent_usd"] == Decimal("0.001") and report["call_count"] == 1


def test_ledger_concurrent_threads_never_overspend(tmp_path):
    ledger = _ledger(tmp_path)
    per_reserve = ledger.estimate_max_cost_usd(2_000_000)
    assert per_reserve > 0
    successes, failures = [], []
    lock = threading.Lock()

    def attempt(i):
        try:
            res = ledger.reserve(model_id=SYSTEMONE_DEFAULT_MODEL, rubric_id="catalyst_authenticity", idempotency_key=f"t{i}", payload_bytes=2_000_000)
            with lock:
                successes.append(res)
        except SystemOneBudgetExceededError:
            with lock:
                failures.append(i)

    with ThreadPoolExecutor(max_workers=10) as pool:
        list(pool.map(attempt, range(20)))
    totals = ledger.day_totals()
    assert totals.spent_usd + totals.reserved_usd <= Decimal("0.25")
    assert totals.reserved_usd == per_reserve * len(successes)
    assert 1 <= len(successes) < 20
    for res in successes:
        ledger.reconcile(res, usage=SystemOneUsage(input_tokens=10, output_tokens=1))
    assert ledger.day_totals().spent_usd <= Decimal("0.25")


def test_ledger_release_on_error_and_orphan_expiry(tmp_path):
    ledger = _ledger(tmp_path)
    res = ledger.reserve(model_id=SYSTEMONE_DEFAULT_MODEL, rubric_id="r", idempotency_key="rel1", payload_bytes=100)
    assert ledger.day_totals().reserved_usd > 0
    ledger.release(res, reason="transport_error")
    assert ledger.day_totals().reserved_usd == Decimal("0")
    with pytest.raises(ValueError):
        ledger.release(res, reason="again")
    old = NOW - timedelta(days=2)
    ledger.reserve(model_id=SYSTEMONE_DEFAULT_MODEL, rubric_id="r", idempotency_key="old1", payload_bytes=100, now=old)
    fresh = ledger.reserve(model_id=SYSTEMONE_DEFAULT_MODEL, rubric_id="r", idempotency_key="fresh1", payload_bytes=100, now=NOW)
    # Old reservation belongs to an old day; expiry is by created_at cutoff.
    assert ledger.expire_orphans(older_than=timedelta(hours=1), now=NOW) == 1
    totals = ledger.day_totals()
    assert totals.reserved_usd == fresh.reserved_usd
    # Client releases its reservation on transport error.
    transport = Transport([ConnectionError("down")])
    client, cledger, _kill = _client(tmp_path, transport, name="release.db")
    with pytest.raises(SystemOneUnavailableError):
        client.decide(_request())
    assert cledger.day_totals().reserved_usd == Decimal("0")


def test_ledger_overrun_and_three_refusals_trip_system1_halt_without_touching_wave4(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    wave4_path = Path("models/llm_budget_ledger.db")
    before = wave4_path.read_bytes() if wave4_path.exists() else None
    ledger = _ledger(tmp_path)
    res = ledger.reserve(model_id=SYSTEMONE_DEFAULT_MODEL, rubric_id="r", idempotency_key="over1", payload_bytes=100)
    actual = ledger.reconcile(res, usage=SystemOneUsage(input_tokens=10, output_tokens=1, provider_cost_usd=Decimal("0.30")))
    assert actual == Decimal("0.30")
    totals = ledger.day_totals()
    assert totals.spent_usd == Decimal("0.30") and totals.remaining_usd == Decimal("0")
    assert totals.mode is SystemOneMode.SYSTEM1_HALT and ledger.is_halted()
    assert "[system1] OVERRUN" in caplog.text
    # Three refusals trip halt on a fresh ledger.
    ledger2 = _ledger(tmp_path, "refusals.db")
    for i in range(3):
        with pytest.raises(SystemOneBudgetExceededError):
            ledger2.reserve(model_id=SYSTEMONE_DEFAULT_MODEL, rubric_id="r", idempotency_key=f"big{i}", payload_bytes=25_000_000)
    assert ledger2.is_halted() and ledger2.day_totals().refusal_count == 3
    assert ledger2.day_totals().mode is SystemOneMode.SYSTEM1_HALT
    with pytest.raises(SystemOneBudgetExceededError):
        ledger2.reserve(model_id=SYSTEMONE_DEFAULT_MODEL, rubric_id="r", idempotency_key="big3", payload_bytes=100)
    # Wave 4 untouched: distinct paths/limits, no Wave 4 file created/modified.
    assert config.SYSTEM1_LEDGER_PATH != config.LLM_LEDGER_PATH
    assert config.SYSTEM1_DAILY_BUDGET_USD == Decimal("0.25") != config.LLM_DAILY_BUDGET_USD
    after = wave4_path.read_bytes() if wave4_path.exists() else None
    assert before == after
    src = (Path(__file__).resolve().parents[2] / "src" / "system1" / "ledger.py").read_text(encoding="utf-8")
    assert "from src.llm" not in src and "import src.llm" not in src


def test_kill_switch_flags_file_persistence_and_in_memory_fallback_on_io_error(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    assert SystemOneKillSwitch(enabled=False, clock=_clock).is_engaged()
    assert SystemOneKillSwitch(env_kill_switch=True, clock=_clock).is_engaged()
    kill_file = tmp_path / "system1_kill"
    kill = SystemOneKillSwitch(kill_file_path=kill_file, enabled=True, clock=_clock)
    assert not kill.is_engaged()
    kill.engage("manual_test")
    assert kill.is_engaged() and kill.status().reason == "manual_test"
    assert kill.status().engagement_count == 1
    assert kill_file.exists() and json.loads(kill_file.read_text())["reason"] == "manual_test"
    assert "[system1] KILL SWITCH manual_test" in caplog.text
    reopened = SystemOneKillSwitch(kill_file_path=kill_file, enabled=True, clock=_clock)
    assert reopened.is_engaged() and reopened.status().file_latched
    reopened.clear(remove_file=True)
    assert not reopened.is_engaged() and not kill_file.exists()
    # record_success does not clear an engaged latch.
    kill2 = SystemOneKillSwitch(enabled=True, clock=_clock)
    kill2.engage("latched")
    kill2.record_success()
    assert kill2.is_engaged()
    # OSError persisting the file: in-memory latch still fails closed, no raise.
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    broken = SystemOneKillSwitch(kill_file_path=blocker / "system1_kill", enabled=True, clock=_clock)
    broken.engage("io_failure")
    assert broken.is_engaged() and broken.status().in_memory_latched


def test_kill_switch_auto_engages_after_three_consecutive_schema_errors(tmp_path):
    assert SCHEMA_ERROR_TRIP_THRESHOLD == 3
    kill = SystemOneKillSwitch(kill_file_path=tmp_path / "kill", enabled=True, clock=_clock)
    assert kill.record_schema_error("bad1") is False
    assert kill.record_schema_error("bad2") is False
    assert not kill.is_engaged()
    assert kill.record_schema_error("bad3") is True
    assert kill.is_engaged() and (tmp_path / "kill").exists()
    assert kill.status().consecutive_schema_errors == 3
    # Success resets the consecutive counter.
    kill2 = SystemOneKillSwitch(enabled=True, clock=_clock)
    kill2.record_schema_error(); kill2.record_schema_error(); kill2.record_success()
    assert kill2.status().consecutive_schema_errors == 0
    kill2.record_schema_error(); kill2.record_schema_error()
    assert not kill2.is_engaged()
    kill2.record_schema_error()
    assert kill2.is_engaged()
    # Ledger halt engages the switch.
    ledger = _ledger(tmp_path, "halted.db")
    ledger.trip_halt(reason="test_halt")
    kill3 = SystemOneKillSwitch(ledger=ledger, enabled=True, clock=_clock)
    assert kill3.is_engaged() and kill3.status().ledger_halted


def test_config_system1_defaults_and_fail_closed_guards(monkeypatch):
    assert config.SYSTEM1_ENABLED is False
    assert config.SYSTEM1_KILL_SWITCH is False
    assert config.SYSTEM1_ENDPOINT == "https://openrouter.ai/api/alpha/decisions"
    assert config.SYSTEM1_MODEL == "~perplexity/pplx-decider-latest"
    assert config.SYSTEM1_DAILY_BUDGET_USD == Decimal("0.25")
    assert isinstance(config.SYSTEM1_DAILY_BUDGET_USD, Decimal)
    # _isolated_runtime_state points this at a tmp_path file; verify the
    # basename only here so isolation is not weakened.
    assert Path(config.SYSTEM1_LEDGER_PATH).name == "system1_budget_ledger.db"
    assert config.SYSTEM1_KILL_FILE_PATH == "models/system1_kill"
    assert config.SYSTEM1_MAX_CALLS_PER_SYMBOL_PER_HOUR >= 1
    assert config.SYSTEM1_MAX_CALLS_PER_DAY >= 1
    assert config.parse_system1_daily_budget_usd("0.25") == Decimal("0.25")
    assert config.parse_system1_daily_budget_usd(Decimal("0.05")) == Decimal("0.05")
    for bad in ("25.01", "0", "-1", "abc", None, True, "NaN", "Infinity"):
        with pytest.raises(ValueError):
            config.parse_system1_daily_budget_usd(bad)  # type: ignore[arg-type]
    # Env-driven fail-closed guards via reload.
    monkeypatch.setenv("FINANCEBOT_SYSTEM1_DAILY_BUDGET_USD", "25.01")
    with pytest.raises(ValueError):
        importlib.reload(config)
    monkeypatch.delenv("FINANCEBOT_SYSTEM1_DAILY_BUDGET_USD")
    importlib.reload(config)
    assert config.SYSTEM1_DAILY_BUDGET_USD == Decimal("0.25")
    monkeypatch.setenv("FINANCEBOT_SYSTEM1_MODEL", "z-ai/glm-5.3-flash")
    with pytest.raises(ValueError):
        importlib.reload(config)
    monkeypatch.delenv("FINANCEBOT_SYSTEM1_MODEL")
    importlib.reload(config)
    assert config.SYSTEM1_MODEL == "~perplexity/pplx-decider-latest"
    # Clean reload restores the exact real default (no isolation leakage:
    # conftest's monkeypatch restores its tmp_path value on teardown and
    # re-patches it for the next test).
    monkeypatch.delenv("FINANCEBOT_SYSTEM1_LEDGER_PATH", raising=False)
    importlib.reload(config)
    assert config.SYSTEM1_LEDGER_PATH == "models/system1_budget_ledger.db"
    # Key resolution never leaks / fails closed without a key.
    assert resolve_openrouter_api_key({"OPENROUTER_API_KEY": "k"}) == "k"
    with pytest.raises(SystemOneError):
        resolve_openrouter_api_key({})
