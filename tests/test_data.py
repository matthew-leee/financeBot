from __future__ import annotations

import math
import sys
import types
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from src.data import (
    PointInTimeFeatureStore,
    PointInTimeRecord,
    fetch_bars,
)


def _install_fake_crypto_alpaca(monkeypatch, bars_df: pd.DataFrame) -> None:
    """Install just enough fake alpaca-py modules for fetch_bars() to import."""

    class FakeBars:
        df = bars_df

    class FakeCryptoHistoricalDataClient:
        def get_crypto_bars(self, request):  # noqa: ANN001 - mirrors SDK call shape
            assert request.symbol_or_symbols == "BTC/USD"
            return FakeBars()

    class FakeCryptoBarsRequest:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    alpaca = types.ModuleType("alpaca")
    data_pkg = types.ModuleType("alpaca.data")
    historical = types.ModuleType("alpaca.data.historical")
    requests = types.ModuleType("alpaca.data.requests")
    timeframe = types.ModuleType("alpaca.data.timeframe")

    historical.CryptoHistoricalDataClient = FakeCryptoHistoricalDataClient
    requests.CryptoBarsRequest = FakeCryptoBarsRequest
    timeframe.TimeFrame = types.SimpleNamespace(Hour="1Hour")

    monkeypatch.setitem(sys.modules, "alpaca", alpaca)
    monkeypatch.setitem(sys.modules, "alpaca.data", data_pkg)
    monkeypatch.setitem(sys.modules, "alpaca.data.historical", historical)
    monkeypatch.setitem(sys.modules, "alpaca.data.requests", requests)
    monkeypatch.setitem(sys.modules, "alpaca.data.timeframe", timeframe)


def _sample_bars(rows: int = 40) -> pd.DataFrame:
    index = pd.date_range(
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        periods=rows,
        freq="h",
    )
    price = 100.0
    closes: list[float] = []
    for i in range(rows):
        price += 0.8 if i % 3 else -0.6
        closes.append(price)
    close = pd.Series(closes, index=index, dtype="float64")
    return pd.DataFrame(
        {
            "open": close - 0.5,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "volume": [1000 + (i % 7) * 25 for i in range(rows)],
        },
        index=index,
    )


def test_fetch_bars_normalizes_mocked_crypto_multiindex(monkeypatch) -> None:
    base = _sample_bars(3)
    multi_index = pd.MultiIndex.from_product(
        [["BTC/USD"], base.index], names=["symbol", "timestamp"]
    )
    mocked_df = base.copy()
    mocked_df.index = multi_index

    _install_fake_crypto_alpaca(monkeypatch, mocked_df)
    monkeypatch.setattr("time.sleep", lambda _: None)

    now = base.index[-1].to_pydatetime() + timedelta(hours=1)
    result = fetch_bars("BTC/USD", lookback_days=1, now=now)

    assert list(result.columns) == ["open", "high", "low", "close", "volume"]
    assert not isinstance(result.index, pd.MultiIndex)
    assert result.index.is_monotonic_increasing
    assert result.iloc[-1]["close"] == base.iloc[-1]["close"]


def test_fetch_bars_excludes_unfinished_hourly_bar(monkeypatch) -> None:
    base = _sample_bars(4)
    _install_fake_crypto_alpaca(monkeypatch, base)
    monkeypatch.setattr("time.sleep", lambda _: None)

    now = base.index[-1].to_pydatetime() + timedelta(minutes=30)
    result = fetch_bars("BTC/USD", lookback_days=1, now=now)

    assert len(result) == 3
    assert result.index[-1] == base.index[-2]


def test_interday_snapshot_500d_lookback_populates_ret_252_for_sparse_etf(tmp_path):
    """SPEC-W6-07: thinly traded ETFs with ~260 closes over 460 calendar days
    must populate ret_252 (requiring >= 253 closes) under the 500d lookback.
    """
    as_of = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    store = PointInTimeFeatureStore(str(tmp_path / "fs"))
    records = []
    for idx in range(260):
        day_offset = int(round((259 - idx) * (460.0 / 259.0)))
        ts = as_of - timedelta(days=day_offset, hours=2)
        records.append(
            PointInTimeRecord(
                event_time=ts,
                available_at=ts,
                source="test",
                entity_id="DOG",
                field="close",
                value=20.0 + idx * 0.05,
            )
        )
    store.upsert_records(records)
    snap = store.build_interday_snapshot(
        universe=["DOG"], as_of=as_of, news_tau=timedelta(days=7)
    )
    assert float(snap.frame.loc["DOG", "ret_252_missing"]) == 0.0
    assert math.isfinite(float(snap.frame.loc["DOG", "ret_252"]))
