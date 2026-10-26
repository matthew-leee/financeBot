"""SPEC-W1-02: the assembled training frame must keep row-aligned label ends.

``train.build_training_frame`` stacks per-symbol ``make_dataset`` outputs
positionally, so the label-end Series is only meaningful if (a) its length
matches the feature rows, and (b) its index equals the feature index. A silent
``reindex`` inside ``forward_label_end_times`` used to produce an all-NaT column
that then vanished inside ``dropna`` -- these tests pin the contract.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

import config
import train


def _deterministic_bars(*, periods: int = 80, freq: str = "1h", tz: str | None = "UTC"):
    index = pd.date_range(
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        periods=periods,
        freq=freq,
        tz=tz,
    )
    # Alternate direction so RSI / rolling volatility stay well-defined (a
    # monotonic series makes every loss zero and RSI NaN, which would drop every
    # row as "warm-up" and test nothing).
    price = 100.0
    closes: list[float] = []
    for i in range(periods):
        price += 0.35 if i % 3 else -0.25
        closes.append(price)
    close = pd.Series(closes, index=index, dtype="float64")
    return pd.DataFrame(
        {
            "open": close - 0.25,
            "high": close + 0.5,
            "low": close - 0.5,
            "close": close,
            "volume": pd.Series(
                [1000.0 + (i % 5) * 10.0 for i in range(periods)], index=index
            ),
        },
        index=index,
    )


@pytest.fixture
def small_universe(monkeypatch):
    """Two symbols via config, with a deterministic (offline) bar feed."""
    monkeypatch.setattr(config, "EQUITY_SYMBOLS", ["AAPL"])
    monkeypatch.setattr(config, "CRYPTO_SYMBOLS", ["BTC/USD"])

    def fake_fetch(symbol, *args, **kwargs):
        return _deterministic_bars()

    monkeypatch.setattr(train, "fetch_bars", fake_fetch)
    return ["AAPL", "BTC/USD"]


def test_build_training_frame_label_end_matches_x_index(small_universe) -> None:
    result = train.build_training_frame(include_timestamps=True, include_label_end=True)

    assert isinstance(result, tuple) and len(result) == 4
    x, y, timestamps, label_end_times = result

    assert len(x) == len(y) == len(timestamps) == len(label_end_times)
    # Label end must be strictly after the decision timestamp for every row:
    # a label that ends "before" the decision is the look-ahead bug in reverse.
    assert (pd.to_datetime(label_end_times) > pd.to_datetime(timestamps)).all()
    assert not label_end_times.isna().any()  # zero NaT after row dropping
    assert label_end_times.index.equals(x.index)
    # Stacking must not gain or lose rows relative to a single-symbol dataset.
    from src.data import make_dataset

    expected_per_symbol = len(
        make_dataset(
            _deterministic_bars(), include_label_end=True, label_horizon_bars=1
        )[0]
    )
    assert len(x) == 2 * expected_per_symbol


def test_build_training_frame_label_end_dtype_is_utc(small_universe) -> None:
    _x, _y, _timestamps, label_end_times = train.build_training_frame(
        include_timestamps=True, include_label_end=True
    )

    assert str(label_end_times.dtype) == "datetime64[ns, UTC]"


def test_build_training_frame_naive_bar_index_yields_utc_label_end(monkeypatch) -> None:
    monkeypatch.setattr(config, "EQUITY_SYMBOLS", ["AAPL"])
    monkeypatch.setattr(config, "CRYPTO_SYMBOLS", [])
    monkeypatch.setattr(
        train,
        "fetch_bars",
        lambda symbol, *a, **kw: _deterministic_bars(tz=None),
    )

    x, _y, timestamps, label_end_times = train.build_training_frame(
        include_timestamps=True, include_label_end=True
    )

    assert str(label_end_times.dtype) == "datetime64[ns, UTC]"
    # Timestamps are UTC-tz-aware (pandas may resolve them at us/ns precision).
    assert str(pd.Series(timestamps).dtype).endswith(", UTC]")
    assert (pd.to_datetime(label_end_times) > pd.to_datetime(timestamps)).all()
    assert len(label_end_times) == len(x)


def test_build_training_frame_drops_rows_whose_label_leaves_the_frame(
    small_universe,
) -> None:
    """I4: rows whose label would exceed the frame are dropped, never backfilled."""

    x, _y, timestamps, label_end_times = train.build_training_frame(
        include_timestamps=True, include_label_end=True
    )
    horizon_end = pd.Timedelta(hours=1)
    last_bar_start = pd.Timestamp(datetime(2026, 1, 1, tzinfo=timezone.utc)) + timedelta(
        hours=79
    )
    frame_end = last_bar_start + horizon_end

    assert pd.to_datetime(label_end_times).max() <= frame_end
    assert pd.to_datetime(label_end_times).min() > pd.to_datetime(timestamps).min()
    assert len(x) == len(label_end_times)
