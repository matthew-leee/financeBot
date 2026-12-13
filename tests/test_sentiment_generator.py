"""Sentiment generator tests: strict JSON parsing, score validation, and LLMService wiring."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from generate_sentiment import (
    _extract_json,
    _parse_score,
    generate_daily_sentiment,
    validate_sentiment_payload,
)


def test_extract_json_strips_surrounding_prose():
    raw = 'Here is the JSON:\n{"sentiments": [{"symbol": "SPY", "score": 6.5, "reason": "ok"}]}\nDone.'
    parsed = _extract_json(raw)
    assert parsed["sentiments"][0]["symbol"] == "SPY"

    with pytest.raises(ValueError):
        _extract_json("### no json ###")


def test_parse_score_rejects_bool_nan_and_out_of_range():
    assert _parse_score(True) is None
    assert _parse_score(False) is None
    assert _parse_score(float("nan")) is None
    assert _parse_score(float("inf")) is None
    assert _parse_score(0.5) is None
    assert _parse_score(10.5) is None
    assert _parse_score("7.25") == pytest.approx(7.25)


def test_validate_sentiment_payload_canonicalizes_and_filters():
    raw = {
        "sentiments": [
            {"symbol": "aapl", "score": 7.5, "reason": "earnings beat"},
            {"symbol": "FAKE", "score": 8.0, "reason": "not allowed"},
            {"symbol": "SPY", "score": True, "reason": "bool rejected"},
            {"symbol": "QQQ", "score": 4.2, "reason": "rates"},
        ]
    }
    validated = validate_sentiment_payload(raw, {"AAPL", "SPY", "QQQ"})
    assert set(validated.keys()) == {"AAPL", "QQQ"}
    assert validated["AAPL"]["score"] == pytest.approx(7.5)


def test_generate_daily_sentiment_preserves_existing_file_on_fallback(tmp_path: Path, monkeypatch):
    headlines = tmp_path / "live_headlines.jsonl"
    headlines.write_text(
        json.dumps({"id": "h1", "title": "SPY rallies on cool CPI", "source": "alpaca"}) + "\n",
        encoding="utf-8",
    )
    out_path = tmp_path / "daily_sentiment.json"
    prior = {"SPY": {"score": 6.0, "reason": "prior"}}
    out_path.write_text(json.dumps(prior), encoding="utf-8")

    class _FakeSvc:
        def __init__(self, **_kwargs):
            pass

        def call(self, role, rendered, deterministic_fallback=None):
            assert role == "sentiment"
            return SimpleNamespace(ok=False, source="deterministic_fallback", data=deterministic_fallback())

    monkeypatch.setattr("generate_sentiment.LLMService", _FakeSvc)
    res = generate_daily_sentiment(
        symbols=["SPY"],
        headlines_path=headlines,
        output_path=out_path,
        ledger_path=tmp_path / "llm_budget_ledger.db",
    )
    assert res == {}
    assert json.loads(out_path.read_text(encoding="utf-8")) == prior


def test_generate_daily_sentiment_writes_atomically_when_llm_succeeds(tmp_path: Path, monkeypatch):
    headlines = tmp_path / "live_headlines.jsonl"
    headlines.write_text(
        json.dumps({"id": "h1", "title": "SPY strong breadth", "source": "alpaca"}) + "\n",
        encoding="utf-8",
    )
    out_path = tmp_path / "daily_sentiment.json"

    class _FakeSvc:
        def __init__(self, **_kwargs):
            pass

        def call(self, role, rendered, deterministic_fallback=None):
            return SimpleNamespace(
                ok=True,
                source="live_llm",
                data={"sentiments": [{"symbol": "SPY", "score": 8.1, "reason": "breadth"}]},
            )

    monkeypatch.setattr("generate_sentiment.LLMService", _FakeSvc)
    res = generate_daily_sentiment(
        symbols=["SPY"],
        headlines_path=headlines,
        output_path=out_path,
        ledger_path=tmp_path / "llm_budget_ledger.db",
    )
    assert res == {"SPY": {"score": 8.1, "reason": "breadth"}}
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["SPY"]["score"] == pytest.approx(8.1)
    assert "updated_at" in written
