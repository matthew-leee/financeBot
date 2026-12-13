"""Universe curator tests: NaN fail-closed filters, adaptive sizing, and LLMService wiring."""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from curate_universe import (
    curate_universe,
    filter_quant_candidates,
    validate_selection,
)


def test_filter_quant_candidates_rejects_nan_inf_illiquid_and_wide_spread():
    metrics = {
        "SPY": {"avg_dollar_vol": 1_000_000_000.0, "last_price": 500.0, "spread_bps": 2.0},
        "ILLIQ": {"avg_dollar_vol": 100_000.0, "last_price": 50.0, "spread_bps": 5.0},
        "PENNY": {"avg_dollar_vol": 20_000_000.0, "last_price": 2.5, "spread_bps": 5.0},
        "WIDE": {"avg_dollar_vol": 20_000_000.0, "last_price": 50.0, "spread_bps": 80.0},
        "NANVOL": {"avg_dollar_vol": math.nan, "last_price": 50.0, "spread_bps": 5.0},
        "INFSP": {"avg_dollar_vol": 20_000_000.0, "last_price": 50.0, "spread_bps": math.inf},
    }
    passing = filter_quant_candidates(metrics)
    assert passing == ["SPY"]


def test_validate_selection_enforces_pool_and_adaptive_small_size():
    allowed = {"SPY", "QQQ", "IWM", "XLE", "GLD", "IEF"}
    picked = validate_selection(
        ["SPY", "FAKE", "spy", "QQQ", "IWM", "XLE"],
        allowed_pool=allowed,
        target_size=6,
    )
    assert picked == ["SPY", "QQQ", "IWM", "XLE"]

    with pytest.raises(RuntimeError, match="Curated universe too small"):
        validate_selection(["SPY"], allowed_pool=allowed, target_size=6)


def test_curate_universe_calls_llm_service_without_router_from_config_crash(
    tmp_path: Path, monkeypatch
):
    headlines = tmp_path / "live_headlines.jsonl"
    headlines.write_text(
        json.dumps({"id": "h1", "title": "SPY XLE lead market", "source": "alpaca"}) + "\n",
        encoding="utf-8",
    )
    out_path = tmp_path / "active_universe.json"
    calls: list[str] = []

    class _FakeSvc:
        def __init__(self, *, router, ledger, openrouter_client=None):
            assert router is not None
            assert ledger is not None
            assert openrouter_client is not None

        def call(self, role, rendered, deterministic_fallback=None):
            calls.append(role)
            return SimpleNamespace(
                ok=True,
                source="live_llm",
                data={"symbols": ["XLE", "SPY", "QQQ", "IWM"]},
            )

    monkeypatch.setattr("curate_universe.LLMService", _FakeSvc)
    res = curate_universe(
        size=4,
        candidates=["SPY", "QQQ", "IWM", "XLE", "GLD"],
        headlines_path=headlines,
        output_path=out_path,
        ledger_path=tmp_path / "llm_budget_ledger.db",
    )
    assert calls == ["curator"]
    assert res["source"] == "live_llm"
    assert res["symbols"] == ["XLE", "SPY", "QQQ", "IWM"]
    assert json.loads(out_path.read_text(encoding="utf-8"))["symbols"] == res["symbols"]
