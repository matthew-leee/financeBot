"""Property & live-integration invariant tests for SOVEREIGN ORACLE v3 (src/intel/sovereign_oracle.py)."""

from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from hypothesis import given, settings, strategies as st

from src.intel.sovereign_oracle import (
    ETF_CAUSAL_SENSITIVITY,
    OracleFeedItem,
    OraclePredictionLedger,
    build_scenario_tree,
    compute_causal_etf_matrix,
    compute_five_force_state,
    compute_net_liquidity_billions,
    run_sovereign_oracle,
)

VALID_REGIMES = {
    "CREDIT_CRUNCH",
    "STAGFLATION_SHOCK",
    "HAWKISH_ENERGY_SHOCK",
    "HAWKISH_TIGHTENING",
    "LIQUIDITY_EXPANSION",
    "REFLATION_BOOM",
    "NEUTRAL_TRANSITION",
}


@given(
    walcl=st.floats(min_value=1e5, max_value=2e7, allow_nan=False, allow_infinity=False),
    tga=st.floats(min_value=0.0, max_value=5e6, allow_nan=False, allow_infinity=False),
    rrp=st.floats(min_value=0.0, max_value=3000.0, allow_nan=False, allow_infinity=False),
)
@settings(max_examples=100, deadline=None)
def test_inv_net_liquidity_exact_conservation(walcl: float, tga: float, rrp: float):
    nl = compute_net_liquidity_billions(walcl_millions=walcl, tga_millions=tga, rrp_billions=rrp)
    assert nl is not None and math.isfinite(nl)
    assert nl == pytest.approx((walcl / 1000.0) - (tga / 1000.0) - rrp, abs=1e-2)
    assert compute_net_liquidity_billions(walcl_millions=float("nan"), tga_millions=tga, rrp_billions=rrp) is None


@given(
    net_liq_chg=st.one_of(st.none(), st.floats(-600.0, 600.0, allow_nan=False, allow_infinity=False)),
    nfci=st.one_of(st.none(), st.floats(-2.0, 4.0, allow_nan=False, allow_infinity=False)),
    hy_oas=st.one_of(st.none(), st.floats(1.5, 14.0, allow_nan=False, allow_infinity=False)),
    vix=st.one_of(st.none(), st.floats(9.0, 85.0, allow_nan=False, allow_infinity=False)),
    wti=st.one_of(st.none(), st.floats(20.0, 180.0, allow_nan=False, allow_infinity=False)),
    t10yie=st.one_of(st.none(), st.floats(0.5, 5.0, allow_nan=False, allow_infinity=False)),
    dfii10=st.one_of(st.none(), st.floats(-1.5, 5.0, allow_nan=False, allow_infinity=False)),
    hike_p=st.one_of(st.none(), st.floats(0.0, 1.0, allow_nan=False, allow_infinity=False)),
    cut_p=st.one_of(st.none(), st.floats(0.0, 1.0, allow_nan=False, allow_infinity=False)),
    geo_p=st.one_of(st.none(), st.floats(0.0, 1.0, allow_nan=False, allow_infinity=False)),
    gpr_z=st.one_of(st.none(), st.floats(-3.0, 6.0, allow_nan=False, allow_infinity=False)),
)
@settings(max_examples=100, deadline=None)
def test_inv_five_forces_causal_matrix_and_scenario_tree_conservation(
    net_liq_chg, nfci, hy_oas, vix, wti, t10yie, dfii10, hike_p, cut_p, geo_p, gpr_z
):
    macro = {
        "net_liq_chg_20d_b": net_liq_chg,
        "nfci": nfci,
        "hy_oas": hy_oas,
        "vix": vix,
        "wti_oil": wti,
        "t10yie": t10yie,
        "dfii10": dfii10,
    }
    odds = {"fed_hike_prob": hike_p, "fed_cut_prob": cut_p, "geopolitical_escalation_prob": geo_p}
    ff = compute_five_force_state(macro=macro, polymarket_odds=odds, gpr_shock_z=gpr_z, policy_shock_count=3)
    assert ff["regime"] in VALID_REGIMES
    for k, v in ff["forces"].items():
        assert math.isfinite(v)
        if k == "geopolitics_law":
            assert 0.0 <= v <= 1.0
        else:
            assert -1.0 <= v <= 1.0

    # Causal ETF Matrix strict bounds
    cm = compute_causal_etf_matrix(ff)
    assert set(cm.keys()) == set(ETF_CAUSAL_SENSITIVITY.keys())
    for sym, info in cm.items():
        assert -100.0 <= info["score"] <= 100.0
        assert 0.50 <= info["tilt"] <= 1.25

    # Scenario Tree strict 100.0% conservation
    tree = build_scenario_tree(ff, odds)
    assert len(tree) == 5
    assert all(s["probability_pct"] > 0.0 for s in tree)
    assert abs(sum(s["probability_pct"] for s in tree) - 100.0) < 1e-6


def test_inv_brier_ledger_append_only_idempotent_and_no_lookahead(tmp_path):
    db = tmp_path / "oracle_predictions.db"
    ledger = OraclePredictionLedger(db)
    t0 = datetime(2026, 12, 1, 15, 0, 0, tzinfo=timezone.utc)

    # Idempotent same-day recording
    assert ledger.record_prediction(
        now=t0, thesis_key="causal:HAWKISH:inflation_energy", symbol="XLE",
        direction="up", probability=0.70, horizon_days=10, regime="HAWKISH_ENERGY_SHOCK",
        entry_price=58.0, tripwire="WTI < 72",
    ) is True
    assert ledger.record_prediction(
        now=t0 + timedelta(minutes=10), thesis_key="causal:HAWKISH:inflation_energy", symbol="XLE",
        direction="up", probability=0.70, horizon_days=10, regime="HAWKISH_ENERGY_SHOCK",
        entry_price=58.0, tripwire="WTI < 72",
    ) is False

    # Cannot delete (append-only trigger)
    conn = sqlite3.connect(str(db))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM predictions")
    conn.close()

    # Zero lookahead: resolving before resolve_after does nothing
    assert ledger.resolve_matured(now=t0 + timedelta(days=5), current_prices={"XLE": 65.0}) == 0

    # Resolves cleanly once matured and computes exact Brier score (0.70 - 1)^2 = 0.09
    assert ledger.resolve_matured(now=t0 + timedelta(days=11), current_prices={"XLE": 62.0}) == 1
    card = ledger.scorecard()
    assert card["total_predictions"] == 1
    assert card["resolved_predictions"] == 1
    assert card["mean_brier_score"] == pytest.approx(0.09, abs=1e-4)
    assert card["hit_rate"] == pytest.approx(1.0, abs=1e-4)


def test_inv_fail_loud_degradation_and_tier1_plugin_seam(tmp_path):
    def _failing_http(url: str, timeout: float = 6.0) -> bytes:
        raise TimeoutError("simulated upstream outage")

    class _MockTier1AisPlugin:
        name = "tier1_ais_tankers"

        def collect(self, *, now: datetime):
            return (
                [
                    OracleFeedItem(
                        item_id="ais:hormuz:1",
                        source="plugin:ais",
                        category="plugin",
                        title="Hormuz tanker rerouting +42%",
                        url="https://ais.example/1",
                        published_at=now.isoformat(),
                    )
                ],
                {"wti_oil": 98.0, "wti_oil_chg_20d_pct": 0.22},
            )

    state = run_sovereign_oracle(
        now=datetime(2026, 12, 12, 3, 0, 0, tzinfo=timezone.utc),
        models_dir=tmp_path,
        http_get=_failing_http,
        plugins=[_MockTier1AisPlugin()],
    )
    # Upstream timeouts MUST be surfaced loudly (never hidden!)
    assert len(state["errors"]) >= 4
    # Tier-1 plugin metrics still drove the 5-Force brain & causal matrix!
    assert state["macro_snapshot"]["wti_oil"] == 98.0
    assert state["causal_etf_matrix"]["XLE"]["score"] > 0.0
    assert state["feed_counts"]["plugins"] == 1


@pytest.mark.live_data
def test_live_tier0_sovereign_oracle_real_primary_apis(tmp_path):
    """Real live network verification of Tier-0 primary APIs (Federal Register, Fed/ECB/BoJ/SEC RSS, Polymarket, arXiv)."""
    state = run_sovereign_oracle(
        now=datetime.now(timezone.utc),
        models_dir=tmp_path,
        current_etf_prices={"XLE": 58.98, "GLD": 245.0, "SPY": 703.0, "IEF": 91.9},
    )
    assert state["feed_counts"]["federal_register"] > 0
    assert state["feed_counts"]["central_banks"] > 0
    assert state["feed_counts"]["polymarket_macro"] > 0
    assert state["feed_counts"]["frontier_science"] > 0
    assert abs(sum(s["probability_pct"] for s in state["scenario_tree"]) - 100.0) < 1e-6
    assert (tmp_path / "sovereign_oracle_state.json").exists()
    assert (tmp_path / "oracle_predictions.db").exists()
