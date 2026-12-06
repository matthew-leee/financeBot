from __future__ import annotations

import sys
import types
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from src.data import (
    FEATURE_COLUMNS,
    build_features,
    fetch_bars,
    forward_label_end_times,
    make_dataset,
    observed_day_closes,
    observed_day_returns,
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
        # Alternate gains/losses so RSI and rolling volatility are well-defined.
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


def test_make_dataset_excludes_future_values_from_features() -> None:
    bars = _sample_bars(40)
    x, y = make_dataset(bars)

    feature_frame = build_features(bars).dropna()
    expected_rows = len(feature_frame) - 1  # the final row has no future label

    assert list(x.columns) == FEATURE_COLUMNS
    assert "close" not in x.columns
    assert "y" not in x.columns
    assert len(x) == expected_rows
    assert len(y) == expected_rows

    first_feature_ts = x.index[0]
    current_close = bars.loc[first_feature_ts, "close"]
    previous_close = bars.shift(1).loc[first_feature_ts, "close"]
    next_close = bars.shift(-1).loc[first_feature_ts, "close"]

    assert x.iloc[0]["ret_1"] == (current_close / previous_close) - 1.0
    assert y.iloc[0] == int(next_close > current_close)


def test_fetch_bars_excludes_unfinished_hourly_bar(monkeypatch) -> None:
    base = _sample_bars(4)
    _install_fake_crypto_alpaca(monkeypatch, base)
    monkeypatch.setattr("time.sleep", lambda _: None)

    now = base.index[-1].to_pydatetime() + timedelta(minutes=30)
    result = fetch_bars("BTC/USD", lookback_days=1, now=now)

    assert len(result) == 3
    assert result.index[-1] == base.index[-2]


def test_observed_day_helpers_sort_before_daily_last() -> None:
    index = pd.DatetimeIndex(
        ["2026-01-02 15:00", "2026-01-02 14:00", "2026-01-03 16:00"], tz="UTC"
    )
    bars = pd.DataFrame({"close": [200.0, 100.0, 300.0]}, index=index)

    closes = observed_day_closes(bars)

    assert closes.iloc[0] == 200.0
    assert list(closes.index) == list(
        pd.to_datetime(["2026-01-02", "2026-01-03"], utc=True)
    )
    returns = observed_day_returns(bars)
    assert returns.iloc[0] == 0.5


def test_observed_day_helpers_reject_ambiguous_or_invalid_prices() -> None:
    index = pd.DatetimeIndex(["2026-01-02 14:00", "2026-01-02 14:00"], tz="UTC")
    duplicate = pd.DataFrame({"close": [100.0, 101.0]}, index=index)
    with pytest.raises(ValueError):
        observed_day_closes(duplicate)

    invalid = pd.DataFrame(
        {"close": [100.0, float("inf")]},
        index=pd.date_range("2026-01-02", periods=2, freq="h", tz="UTC"),
    )
    with pytest.raises(ValueError):
        observed_day_closes(invalid)


def test_forward_label_end_uses_completed_future_bar() -> None:
    index = pd.date_range("2026-01-02 14:00", periods=2, freq="h", tz="UTC")
    ends = forward_label_end_times(index, horizon=1, bar_duration="1h")
    assert ends.iloc[0] == pd.Timestamp("2026-01-02 16:00", tz="UTC")
    assert pd.isna(ends.iloc[1])


def test_make_dataset_label_end_requires_known_horizon() -> None:
    bars = _sample_bars(40)
    with pytest.raises(ValueError):
        make_dataset(bars, include_label_end=True)
    x, y, ends = make_dataset(
        bars, include_label_end=True, label_horizon_bars=1, bar_duration="1h"
    )
    assert len(x) == len(y) == len(ends)
    assert (ends > pd.Series(x.index, index=x.index)).all()


# ---------------------------------------------------------------------------
# SPEC-W1-02: label end times must never be lost to index alignment
# ---------------------------------------------------------------------------
#
# The original bug: `pd.Series(index).shift(-h).reindex(...)` collapses to
# all-NaT whenever the index is not a unique, monotonic DatetimeIndex. Every
# invariant below is positional, so duplicate / unsorted timestamps are legal.


def test_forward_label_end_times_preserves_datetime_index() -> None:
    # Deliberately tz-aware, non-monotonic AND containing a duplicate timestamp.
    index = pd.DatetimeIndex(
        [
            "2026-01-02 15:00",
            "2026-01-02 14:00",
            "2026-01-02 14:00",
            "2026-01-03 16:00",
        ],
        tz="UTC",
        name="timestamp",
    )
    ends = forward_label_end_times(index, horizon=1, bar_duration="1h")

    assert len(ends) == len(index)
    assert ends.index.equals(index)  # same order, same tz, same name
    assert ends.index.name == "timestamp"
    assert str(ends.dtype) == "datetime64[ns, UTC]"
    # Values are positional: row i uses row i+1's start, not a label lookup.
    assert ends.iloc[0] == index[1] + pd.Timedelta("1h")
    assert ends.iloc[1] == index[2] + pd.Timedelta("1h")
    assert ends.iloc[2] == index[3] + pd.Timedelta("1h")
    assert pd.isna(ends.iloc[3])


def test_forward_label_end_times_never_crosses_rows() -> None:
    bars = _sample_bars(20)
    for horizon in (1, 2, 5):
        ends = forward_label_end_times(bars.index, horizon=horizon, bar_duration="1h")
        for i in range(len(bars) - horizon):
            # I5: row i's label always ends at row i+horizon's bar completion.
            assert ends.iloc[i] == bars.index[i + horizon] + pd.Timedelta("1h")
        # I3: strictly after the decision time, and at least horizon bars later.
        valid = ends.dropna()
        starts = pd.Series(bars.index[: len(valid)], index=valid.index)
        assert (valid > starts).all()
        assert ((valid - starts) >= horizon * pd.Timedelta("1h")).all()


def test_forward_label_end_times_last_horizon_rows_are_nat() -> None:
    bars = _sample_bars(12)
    for horizon in (1, 3, 12, 25):
        ends = forward_label_end_times(bars.index, horizon=horizon, bar_duration="1h")
        assert len(ends) == len(bars)
        assert int(ends.isna().sum()) == min(horizon, len(bars))
        assert int(ends.notna().sum()) == max(0, len(bars) - horizon)


def test_forward_label_end_times_naive_index_is_normalized_to_utc() -> None:
    naive = pd.DatetimeIndex(["2026-01-02 14:00", "2026-01-02 15:00", "2026-01-02 16:00"])
    ends = forward_label_end_times(naive, horizon=1, bar_duration="1h")

    assert ends.index.equals(naive)  # caller's index is returned verbatim
    assert str(ends.dtype) == "datetime64[ns, UTC]"
    assert ends.iloc[0] == pd.Timestamp("2026-01-02 16:00", tz="UTC")
    assert pd.isna(ends.iloc[-1])


def test_forward_label_end_times_keeps_duplicate_timestamps() -> None:
    duplicate = pd.DatetimeIndex(
        ["2026-01-02 14:00", "2026-01-02 14:00", "2026-01-02 15:00"], tz="UTC"
    )
    ends = forward_label_end_times(duplicate, horizon=1)

    assert len(ends) == len(duplicate) == 3  # no accidental dedupe
    assert ends.index.equals(duplicate)


def test_forward_label_end_times_rejects_bad_input() -> None:
    with pytest.raises(TypeError):
        forward_label_end_times(pd.Index([1, 2, 3]))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        forward_label_end_times(
            pd.date_range("2026-01-02", periods=3, freq="h", tz="UTC"), horizon=0
        )
    with pytest.raises(ValueError):
        forward_label_end_times(
            pd.date_range("2026-01-02", periods=3, freq="h", tz="UTC"), horizon=1, bar_duration="0s"
        )


def test_make_dataset_all_nat_label_end_raises_precise_error(monkeypatch) -> None:
    import src.data as data_module

    def all_nat(*args, **kwargs):
        index = args[0]
        return pd.Series(
            pd.array([pd.NaT] * len(index), dtype="datetime64[ns, UTC]"), index=index
        )

    monkeypatch.setattr(data_module, "forward_label_end_times", all_nat)
    bars = _sample_bars(40)
    with pytest.raises(ValueError, match="label_end_time is all-NaT"):
        make_dataset(bars, include_label_end=True, label_horizon_bars=1)


def test_make_dataset_label_end_index_and_dtype() -> None:
    bars = _sample_bars(40)
    x, y, ends = make_dataset(
        bars, include_label_end=True, label_horizon_bars=1, bar_duration="1h"
    )

    assert len(x) == len(y) == len(ends)
    assert ends.index.equals(x.index)
    assert str(ends.dtype) == "datetime64[ns, UTC]"
    assert not ends.isna().any()
    assert (ends > pd.Series(x.index, index=x.index)).all()


def test_make_dataset_label_end_survives_duplicate_timestamps() -> None:
    bars = _sample_bars(40)
    duplicated = pd.concat([bars, bars.iloc[[10, 11]]])
    duplicated = duplicated.sort_index(kind="mergesort")

    x, _y, ends = make_dataset(
        duplicated, include_label_end=True, label_horizon_bars=1, bar_duration="1h"
    )

    assert len(ends) == len(x)
    assert ends.index.equals(x.index)
    assert not ends.isna().any()


def test_interday_snapshot_500d_lookback_populates_ret_252_for_sparse_etf(tmp_path):
    """SPEC-W6-07: thinly traded ETFs with ~260 closes over 460 calendar days
    must populate ret_252 (requiring >= 253 closes) under the 500d lookback.
    """
    from datetime import datetime, timedelta, timezone
    from src.data import PointInTimeFeatureStore, PointInTimeRecord

    as_of = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    store = PointInTimeFeatureStore(str(tmp_path / "fs"))
    records = []
    # Emit 260 closes spread over 460 calendar days (~1.77d spacing -> <253 in 400d, >=253 in 500d)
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
    import math

    assert math.isfinite(float(snap.frame.loc["DOG", "ret_252"]))
