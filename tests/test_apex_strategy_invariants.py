"""Formal Hypothesis Property & Live-Data Invariant Tests for ApexStack Strategy.

Proves every structural invariant of ``src/apex_strategy.py``:
  APEX-INV-1: Exact weight & SGOV conservation (w_i >= 0, sum(w_risk) + w_sgov == 1.0).
  APEX-INV-2: Strict causality / zero lookahead (mutating future bars t > T changes nothing at T).
  APEX-INV-3: Hard ban on daily-resetting inverse ETFs & Alpaca retail crypto.
  APEX-INV-4: Total finiteness (NaN / ±Inf / <= 0 prices fail closed to 0.0 -> SGOV).
  APEX-INV-5: Fixed risk-budget non-concentration (risk-off pillar flows strictly to SGOV).
  APEX-INV-6: Zero-churn hysteresis stability on Hyperliquid funding carry.
  APEX-INV-7: Scale invariance of signals under stock splits / price rescaling.
  APEX-INV-8: Live-data end-to-end execution on real Alpaca bars + real Hyperliquid funding.
"""

from __future__ import annotations

import json
import math
import os
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from hypothesis import given, settings, strategies as st

from src.apex_strategy import (
    BANNED_INVERSE_ETFS,
    ApexConfig,
    blend_multi_venue_budgets,
    compute_all_weather_rp_trend,
    compute_apex_alpaca_target,
    compute_hl_carry_targets,
    compute_liquidity_mean_reversion,
    is_banned_alpaca_symbol,
)


def _make_ohlc(
    symbols: tuple[str, ...],
    n: int = 230,
    seed: int = 42,
    drifts: dict[str, float] | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2025-01-01", periods=n, freq="B", tz="UTC")
    c_map, h_map, l_map = {}, {}, {}
    for sym in symbols:
        mu = (drifts or {}).get(sym, 0.0005)
        r = rng.normal(mu, 0.012, size=n)
        c = 100.0 * np.cumprod(1.0 + r)
        spread = np.abs(rng.normal(0.008, 0.003, size=n))
        c_map[sym] = c
        h_map[sym] = c * (1.0 + spread)
        l_map[sym] = np.maximum(0.01, c * (1.0 - spread))
    return pd.DataFrame(c_map, index=idx), pd.DataFrame(h_map, index=idx), pd.DataFrame(l_map, index=idx)


class TestApexStrategyInvariants:
    @given(
        seed=st.integers(min_value=1, max_value=10_000),
        rebal=st.booleans(),
        e1_share=st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=40, deadline=None)
    def test_apex_inv1_exact_weight_and_sgov_conservation(self, seed: int, rebal: bool, e1_share: float):
        """APEX-INV-1: w_i >= 0, all finite, sum(w_risk) <= 1.0, sum(w_risk) + sgov_weight == 1.0."""
        cfg = ApexConfig(alpaca_e1_share=e1_share, alpaca_e2_share=1.0 - e1_share)
        syms = tuple(sorted(set(cfg.macro_pillars) | set(cfg.mr_symbols)))
        c, h, l = _make_ohlc(syms, n=225, seed=seed)
        alloc = compute_apex_alpaca_target(c, h, l, is_rebalance_day=rebal, cfg=cfg)
        assert math.isfinite(alloc.sgov_weight) and 0.0 <= alloc.sgov_weight <= 1.0 + 1e-12
        for sym, w in alloc.risk_weights.items():
            assert math.isfinite(w) and 0.0 <= w <= 1.0 + 1e-12, f"Bad weight {sym}={w}"
        assert alloc.gross_risk_exposure <= 1.0 + 1e-12
        assert abs(alloc.total_allocation - 1.0) <= 1e-12, (
            f"Conservation violated: gross={alloc.gross_risk_exposure}, sgov={alloc.sgov_weight}"
        )

    def test_apex_inv2_strict_causality_zero_lookahead(self):
        """APEX-INV-2: Mutating any future bars (t > T) never changes decisions at t = T."""
        cfg = ApexConfig()
        syms = tuple(sorted(set(cfg.macro_pillars) | set(cfg.mr_symbols)))
        c, h, l = _make_ohlc(syms, n=240, seed=7)
        T = 220

        a1 = compute_apex_alpaca_target(c.iloc[:T], h.iloc[:T], l.iloc[:T], is_rebalance_day=True, cfg=cfg)

        c2, h2, l2 = c.copy(), h.copy(), l.copy()
        c2.iloc[T:] *= 5.0
        h2.iloc[T:] *= 5.0
        l2.iloc[T:] *= 5.0
        a2 = compute_apex_alpaca_target(c2.iloc[:T], h2.iloc[:T], l2.iloc[:T], is_rebalance_day=True, cfg=cfg)

        assert a1.risk_weights == a2.risk_weights
        assert a1.sgov_weight == a2.sgov_weight

        # Same causality check for Engine 3 HL Carry
        idx_h = pd.date_range("2026-01-01", periods=220, freq="h", tz="UTC")
        f1 = pd.DataFrame({coin: np.full(220, 0.00002) for coin in cfg.carry_coins}, index=idx_h)
        f2 = f1.copy()
        f2.iloc[200:] = -0.01  # Crash future funding
        t1, act1 = compute_hl_carry_targets(f1.iloc[:200], cfg=cfg)
        t2, act2 = compute_hl_carry_targets(f2.iloc[:200], cfg=cfg)
        assert t1 == t2 and act1 == act2

    @pytest.mark.parametrize("bad_sym", ["SH", "PSQ", "BITI", "SARK", "SQQQ", "BTC/USD", "ETHUSD"])
    def test_apex_inv3_hard_ban_on_inverse_etfs_and_retail_crypto(self, bad_sym: str):
        """APEX-INV-3: Inverse ETFs and retail Alpaca crypto are permanently banned."""
        assert is_banned_alpaca_symbol(bad_sym)
        cfg = ApexConfig(macro_pillars=("SPY", bad_sym), mr_symbols=("SPY", bad_sym))
        c, h, l = _make_ohlc(("SPY", bad_sym), n=225, seed=11, drifts={bad_sym: 0.02})
        alloc = compute_apex_alpaca_target(c, h, l, is_rebalance_day=True, cfg=cfg)
        assert bad_sym not in alloc.risk_weights or alloc.risk_weights[bad_sym] == 0.0
        assert abs(alloc.total_allocation - 1.0) <= 1e-12

    @given(
        bad_val=st.sampled_from([float("nan"), float("inf"), float("-inf"), 0.0, -50.0]),
    )
    @settings(max_examples=15, deadline=None)
    def test_apex_inv4_total_finiteness_fails_closed_to_sgov(self, bad_val: float):
        """APEX-INV-4: Corrupt prices (NaN/±Inf/<=0) fail closed to 0.0 weight -> SGOV."""
        cfg = ApexConfig()
        syms = tuple(sorted(set(cfg.macro_pillars) | set(cfg.mr_symbols)))
        c, h, l = _make_ohlc(syms, n=225, seed=19)
        c.loc[c.index[-1], "SPY"] = bad_val
        alloc = compute_apex_alpaca_target(c, h, l, is_rebalance_day=True, cfg=cfg)
        assert alloc.risk_weights.get("SPY", 0.0) == 0.0, f"Corrupt SPY got weight {alloc.risk_weights.get('SPY')}"
        assert all(math.isfinite(w) and w >= 0.0 for w in alloc.risk_weights.values())
        assert abs(alloc.total_allocation - 1.0) <= 1e-12

    def test_apex_inv5_fixed_risk_budget_non_concentration(self):
        """APEX-INV-5: Turning a pillar risk-off sends its weight to SGOV, NEVER increases other pillars."""
        cfg = ApexConfig(e1_deadband=0.0)
        c_all_up, _, _ = _make_ohlc(cfg.macro_pillars, n=230, seed=3, drifts={s: 0.002 for s in cfg.macro_pillars})
        w_up = compute_all_weather_rp_trend(c_all_up, is_rebalance_day=True, cfg=cfg)

        # Force XLE strictly below SMA100 & SMA200 while keeping its trailing 60d return vol BIT-FOR-BIT IDENTICAL
        c_xle_down = c_all_up.copy()
        c_xle_down.iloc[:-65, c_xle_down.columns.get_loc("XLE")] *= 3.0
        w_down = compute_all_weather_rp_trend(c_xle_down, is_rebalance_day=True, cfg=cfg)

        assert w_down["XLE"] == 0.0
        for s in cfg.macro_pillars:
            if s != "XLE":
                assert w_down[s] <= w_up[s] + 1e-6, (
                    f"Risk-off XLE concentrated into {s}: {w_up[s]:.6f} -> {w_down[s]:.6f}!"
                )

    def test_apex_inv6_hl_carry_zero_churn_hysteresis_and_rank_stability(self):
        """APEX-INV-6: Funding inside (-2%, +6%) hysteresis band causes ZERO flips; rank swaps cause ZERO churn."""
        cfg = ApexConfig()
        idx = pd.date_range("2026-01-01", periods=200, freq="h", tz="UTC")
        # Start with +10% APR on all 4 coins -> all enter
        r_10 = 0.10 / (24.0 * 365.0)
        f = pd.DataFrame({c: np.full(200, r_10) for c in cfg.carry_coins}, index=idx)
        w0, act0 = compute_hl_carry_targets(f, prev_active=None, cfg=cfg)
        assert all(act0.values())

        # Now drop funding to +2% APR (inside hysteresis band (-2%, +6%)) AND flip relative rankings!
        r_2 = 0.02 / (24.0 * 365.0)
        f_mid = pd.DataFrame(
            {
                "BTC": np.full(200, r_2 * 0.5),
                "ETH": np.full(200, r_2 * 1.5),
                "HYPE": np.full(200, r_2 * 0.2),
                "LINK": np.full(200, r_2 * 2.0),
            },
            index=idx,
        )
        w1, act1 = compute_hl_carry_targets(f_mid, prev_active=act0, cfg=cfg)
        assert act1 == act0, "Hysteresis band failed — flipped active coin inside (-2%, +6%)!"
        assert w1 == w0, f"Rank swap caused churn! {w0} -> {w1}"

        # When funding drops to -5% APR (< -2% exit), coin MUST exit!
        f_neg = f_mid.copy()
        f_neg["BTC"] = -0.05 / (24.0 * 365.0)
        w2, act2 = compute_hl_carry_targets(f_neg, prev_active=act1, cfg=cfg)
        assert act2["BTC"] is False and w2["BTC"] == 0.0
        assert w2["ETH"] == w1["ETH"], "Exiting BTC must not churn ETH!"

    @given(scale=st.floats(min_value=0.05, max_value=50.0, allow_nan=False, allow_infinity=False))
    @settings(max_examples=20, deadline=None)
    def test_apex_inv7_scale_invariance_under_splits(self, scale: float):
        """APEX-INV-7: Rescaling all prices of any symbol by k > 0 leaves weights identical."""
        cfg = ApexConfig()
        syms = tuple(sorted(set(cfg.macro_pillars) | set(cfg.mr_symbols)))
        c, h, l = _make_ohlc(syms, n=225, seed=23)
        a1 = compute_apex_alpaca_target(c, h, l, is_rebalance_day=True, cfg=cfg)

        c2, h2, l2 = c.copy(), h.copy(), l.copy()
        c2["SPY"] *= scale
        h2["SPY"] *= scale
        l2["SPY"] *= scale
        a2 = compute_apex_alpaca_target(c2, h2, l2, is_rebalance_day=True, cfg=cfg)

        for sym in a1.risk_weights:
            assert abs(a1.risk_weights[sym] - a2.risk_weights[sym]) <= 1e-10
        assert abs(a1.sgov_weight - a2.sgov_weight) <= 1e-10

    def test_apex_inv8_multi_venue_budget_conservation(self):
        """APEX-INV-8: Venue budget split conserves equity exactly and rejects non-finite/non-positive."""
        b = blend_multi_venue_budgets(100_000.0)
        assert abs(sum(b.values()) - 100_000.0) <= 1e-9
        for bad in (0.0, -10.0, float("nan"), float("inf")):
            with pytest.raises(ValueError):
                blend_multi_venue_budgets(bad)

    @pytest.mark.live_data
    def test_apex_live_end_to_end_real_alpaca_and_hyperliquid(self):
        """LIVE DATA (zero mocks): Run ApexStack on live Alpaca daily bars + live Hyperliquid funding."""
        from alpaca.data.enums import DataFeed
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        api_key = os.environ.get("ALPACA_API_KEY") or os.environ.get("APCA_API_KEY_ID")
        api_sec = os.environ.get("ALPACA_SECRET_KEY") or os.environ.get("APCA_API_SECRET_KEY")
        assert api_key and api_sec, "Alpaca credentials required for live_data test"

        cfg = ApexConfig()
        syms = sorted(set(cfg.macro_pillars) | set(cfg.mr_symbols))
        now = datetime.now(timezone.utc)
        dc = StockHistoricalDataClient(api_key, api_sec)
        bars = dc.get_stock_bars(
            StockBarsRequest(
                symbol_or_symbols=syms,
                timeframe=TimeFrame.Day,
                start=now - timedelta(days=360),
                end=now - timedelta(minutes=30),
                adjustment="all",
                feed=DataFeed.IEX,
            )
        ).df
        c = bars["close"].unstack(level=0).sort_index().ffill()
        h = bars["high"].unstack(level=0).sort_index().ffill()
        l = bars["low"].unstack(level=0).sort_index().ffill()

        alloc = compute_apex_alpaca_target(c, h, l, is_rebalance_day=True, cfg=cfg)
        assert abs(alloc.total_allocation - 1.0) <= 1e-12
        assert all(not is_banned_alpaca_symbol(s) for s in alloc.risk_weights)
        assert all(math.isfinite(w) and w >= 0.0 for w in alloc.risk_weights.values())

        # Fetch live 200h Hyperliquid funding history (read-only /info)
        now_ms = int(now.timestamp() * 1000)
        start_ms = int((now - timedelta(hours=220)).timestamp() * 1000)
        f_map = {}
        for coin in cfg.carry_coins:
            req = urllib.request.Request(
                "https://api.hyperliquid.xyz/info",
                data=json.dumps({"type": "fundingHistory", "coin": coin, "startTime": start_ms, "endTime": now_ms}).encode(),
                headers={"Content-Type": "application/json", "User-Agent": "financeBot-live-test/2.0"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                rows = json.loads(resp.read().decode("utf-8"))
            idx = pd.to_datetime([int(r["time"]) for r in rows], unit="ms", utc=True)
            f_map[coin] = pd.Series([float(r["fundingRate"]) for r in rows], index=idx).groupby(level=0).last()
        f_df = pd.DataFrame(f_map).sort_index().ffill()
        hl_targets, hl_active = compute_hl_carry_targets(f_df, cfg=cfg)
        assert set(hl_targets.keys()) == set(cfg.carry_coins)
        assert all(math.isfinite(v) and 0.0 <= v <= 1.0 for v in hl_targets.values())


# ---------------------------------------------------------------------------
# Live Regular-Hours Regression Tests (Caught on First Live Market Open)
# ---------------------------------------------------------------------------


def test_sweep_uses_broker_get_quote_with_timestamp_contract():
    """Live Broker exposes get_quote(symbol) -> {'bid','ask','timestamp'} (not get_latest_quote)."""
    from datetime import datetime, timedelta, timezone
    from src.treasury_sweep import execute_sweep_after_entries

    now = datetime(2026, 12, 11, 15, 5, 0, tzinfo=timezone.utc)

    class _ProdContractBroker:
        def get_equity(self):
            return 100_000.0

        def get_withdrawable_cash(self):
            return 95_000.0

        def get_all_positions(self):
            return {}

        def list_open_orders(self):
            return []

        def get_quote(self, symbol: str):
            assert symbol == "SGOV"
            return {"bid": 100.54, "ask": 100.55, "timestamp": now - timedelta(seconds=2)}

    submitted = []

    def _submit(intent):
        submitted.append(intent)
        return "order-sgov-live-1"

    res = execute_sweep_after_entries(
        broker=_ProdContractBroker(),
        now=now,
        submit=_submit,
        equity=100_000.0,
        positions={},
        open_order_notional=29_500.0,
        market_open=True,
    )
    assert res.submitted is True
    assert res.order_id == "order-sgov-live-1"
    assert res.plan.action == "buy"
    assert res.plan.quantity > 500
    assert len(submitted) == 1
    assert submitted[0].symbol == "SGOV"


def test_apex_executor_universe_excludes_legacy_120_stocks_but_keeps_held_positions():
    """ApexStrategist keeps processing & live-refresh universes tight while still unwinding legacy holdings."""
    from types import SimpleNamespace
    from src.apex_strategy import ApexStrategist
    from src.tactical_executor import TacticalExecutor

    ex = object.__new__(TacticalExecutor)
    ex.strategist = SimpleNamespace(
        is_apex=True,
        config=SimpleNamespace(core_universe=("SPY", "QQQ", "XLF", "XLE", "IEF")),
    )
    ex.portfolio_manager = SimpleNamespace(
        current_position_symbols=lambda: {"GOOGL", "SGOV"},
        internal_fifo_symbols=lambda: set(),
    )
    ex._allocation = None

    proc = ex.build_processing_universe(allocation=None)
    assert {"SPY", "QQQ", "XLF", "XLE", "IEF", "GOOGL"} == proc
    assert "SH" not in proc
    assert "BITI" not in proc
    assert "SGOV" not in proc
    assert "NVDA" not in proc

    snap = SimpleNamespace(positions={"GOOGL": object()})
    refresh = set(ex._live_refresh_symbols(snap))
    assert {"SPY", "QQQ", "XLF", "XLE", "IEF", "GOOGL", "SGOV"}.issubset(refresh)
    assert "BITI" not in refresh
    assert "NVDA" not in refresh
    assert getattr(ApexStrategist, "is_apex", False) is True


def test_intel_collector_writes_clean_pit_news_events_and_sanitizes_corrupt_lines(tmp_path):
    """feature_store/news.jsonl must parse cleanly in PointInTimeFeatureStore with zero warnings."""
    import json
    from ops.intel_collector import _append_pit_news_jsonl
    from src.data import PointInTimeFeatureStore

    fs_dir = tmp_path / "feature_store"
    fs_dir.mkdir()
    news_path = fs_dir / "news.jsonl"
    # Seed legacy corrupt row lacking event_id/event_time/text_hash
    news_path.write_text(json.dumps({"id": "bad-legacy", "title": "old"}) + "\n", encoding="utf-8")

    added = _append_pit_news_jsonl(
        news_path,
        [
            {
                "id": "alpaca-123",
                "source": "alpaca_news",
                "title": "Fed holds rates steady",
                "url": "https://example.com/1",
                "available_at": "2026-12-11T15:00:00+00:00",
                "entity_ids": ["equity:US:SPY", "equity:US:IEF"],
            }
        ],
    )
    assert added == 1
    store = PointInTimeFeatureStore(str(fs_dir))
    store.load_from_disk()
    lines = [json.loads(l) for l in news_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(lines) == 1
    assert lines[0]["event_id"] == "alpaca-123"
    assert lines[0]["tickers"] == ["SPY", "IEF"]


@given(
    price=st.floats(min_value=1.0, max_value=10_000.0, allow_nan=False, allow_infinity=False),
    side=st.sampled_from(["buy", "sell"]),
)
@settings(max_examples=100, deadline=None)
def test_sec_rule_612_equity_limit_price_quantization_property(price: float, side: str):
    """No US equity limit order >= $1.00 may ever emit a sub-penny price (Alpaca 42210000)."""
    from src.broker import _quantize_equity_limit_price

    q = _quantize_equity_limit_price(price, side)
    assert math.isfinite(q) and q >= 0.01
    assert abs(q * 100.0 - round(q * 100.0)) < 1e-9
    if side == "buy":
        assert q <= price + 1e-9
    else:
        assert q >= price - 1e-9


def test_sgov_plan_sweep_emits_valid_penny_limit_price():
    """Live SGOV plan_sweep must emit a valid SEC Rule 612 $0.01 limit price."""
    from datetime import datetime, timezone
    from src.treasury_sweep import plan_sweep

    plan = plan_sweep(
        settled_cash=96_644.02,
        open_order_notional=3_115.0,
        equity=99_349.46,
        sgov_position_value=0.0,
        sgov_position_qty=0,
        market_open=True,
        now=datetime(2026, 12, 11, 15, 14, 0, tzinfo=timezone.utc),
        sgov_bid=100.54,
        sgov_ask=100.55,
        quote_age_seconds=2.0,
    )
    assert plan.action == "buy"
    assert plan.limit_price is not None
    assert abs(plan.limit_price * 100.0 - round(plan.limit_price * 100.0)) < 1e-9
    assert plan.limit_price == 100.55


def test_intel_collector_resolves_full_universe_not_only_aapl_msft(tmp_path):
    """Media engine must pull from the bot's full universe (ApexStack ETFs + active_universe.json), not only AAPL/MSFT."""
    import json
    from ops.intel_collector import resolve_collector_universe

    (tmp_path / "active_universe.json").write_text(
        json.dumps({"symbols": ["NVDA", "TSLA", "JPM", "AMZN", "XLE", "AAPL", "MSFT"]}),
        encoding="utf-8",
    )
    universe = resolve_collector_universe(repo_root=tmp_path)
    assert len(universe) > 10
    for required in ("SPY", "QQQ", "XLE", "IEF", "SGOV", "NVDA", "TSLA", "JPM", "AMZN", "AAPL", "MSFT"):
        assert required in universe


def test_intel_collector_batches_alpaca_news_across_full_universe(tmp_path, monkeypatch):
    """Stage 1 must batch >25 tickers (no [:25] truncation), preserve real news_id/created_at, and dedupe cleanly."""
    import json
    from datetime import datetime, timezone
    import ops.intel_collector as ic
    from src.intel.connectors.alpaca_news import AlpacaNewsFetchResult, AlpacaNewsItem

    syms = [f"SYM{i:02d}" for i in range(60)]
    seen_batches: list[list[str]] = []
    pub_time = datetime(2026, 12, 11, 18, 30, 0, tzinfo=timezone.utc)

    def _fake_fetch_alpaca_news(*, symbols=None, **kwargs):
        batch = list(symbols or ())
        seen_batches.append(batch)
        # Return one unique item per batch + one shared duplicate across batches
        items = [
            AlpacaNewsItem(
                news_id=f"nid-{batch[0]}",
                headline=f"Headline for {batch[0]} and {batch[-1]}",
                summary="summary",
                source="benzinga",
                author="wire",
                url=f"https://example.com/{batch[0]}",
                symbols=(batch[0], batch[-1]),
                created_at=pub_time,
                updated_at=pub_time,
            ),
            AlpacaNewsItem(
                news_id="nid-shared-dup",
                headline="Market wrap",
                summary="summary",
                source="benzinga",
                author="wire",
                url="https://example.com/shared",
                symbols=("SPY",),
                created_at=pub_time,
                updated_at=pub_time,
            ),
        ]
        return AlpacaNewsFetchResult(items=tuple(items), errors=())

    class _EmptyRes:
        events = ()
        records = ()
        errors = ()

    monkeypatch.setattr(ic, "fetch_alpaca_news", _fake_fetch_alpaca_news)
    monkeypatch.setattr(ic, "fetch_gpr", lambda **kw: _EmptyRes())
    monkeypatch.setattr(ic, "fetch_8k_events", lambda **kw: _EmptyRes())
    monkeypatch.setattr(ic, "fetch_gdelt_events", lambda **kw: _EmptyRes())
    monkeypatch.setattr(ic, "FredConnector", lambda **kw: type("_F", (), {"fetch_series": lambda self, **k: [], "result": _EmptyRes()})())

    status = ic.collect_live_intel(
        repo_root=tmp_path,
        models_dir=tmp_path / "models",
        feature_store_dir=tmp_path / "data" / "feature_store",
        symbols=syms,
        now=datetime(2026, 12, 12, 1, 0, 0, tzinfo=timezone.utc),
    )
    # 60 symbols at batch_size=25 -> 3 batches covering ALL 60 symbols (zero truncation!)
    assert len(seen_batches) == 3
    assert sum(len(b) for b in seen_batches) == 60
    assert status["universe_size"] == 60
    assert status["alpaca_batches"] == 3
    # 3 unique batch items + 1 deduped shared item = 4 total
    assert status["alpaca_items_fetched"] == 4
    assert status["alpaca_tickers_count"] >= 6

    # Verify deterministic alpaca:<news_id> & true created_at timestamp in live_headlines.jsonl
    rows = [json.loads(l) for l in (tmp_path / "models" / "live_headlines.jsonl").read_text().splitlines() if l.strip()]
    ids = {r["id"] for r in rows}
    assert "alpaca:nid-SYM00" in ids
    assert "alpaca:nid-SYM25" in ids
    assert "alpaca:nid-SYM50" in ids
    assert "alpaca:nid-shared-dup" in ids
    assert all(r["available_at"] == "2026-12-11T18:30:00.000000Z" for r in rows)
