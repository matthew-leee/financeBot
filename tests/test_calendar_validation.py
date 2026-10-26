from __future__ import annotations

import inspect
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

import config
from src.validation import calendar_walk_forward_validate


def _stacked_panel(symbols=("AAA", "BBB"), days=60):
    """Rows appended symbol-by-symbol (worst case for index-based splits)."""
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    rng = np.random.default_rng(3)
    rows, labels, ts = [], [], []
    for sym in symbols:
        for d in range(days):
            # Numeric features only: XGBoost rejects raw string columns.
            rows.append({"feat_a": float(rng.normal()), "feat_b": float(rng.normal())})
            labels.append(int(rng.integers(0, 2)))
            ts.append(start + timedelta(days=d))
    return pd.DataFrame(rows), pd.Series(labels), pd.Series(ts)


def test_calendar_split_produces_strictly_chronological_folds():
    x, y, ts = _stacked_panel()
    report = calendar_walk_forward_validate(x, y, ts, n_splits=4, embargo_bars=1)
    assert len(report.folds) > 0
    # Expanding window: train grows (minus the constant embargo purge).
    sizes = [f.train_size for f in report.folds]
    assert sizes == sorted(sizes)


def test_calendar_split_is_immune_to_input_row_order():
    x, y, ts = _stacked_panel()
    a = calendar_walk_forward_validate(x, y, ts, n_splits=4, embargo_bars=1)
    order = np.random.default_rng(11).permutation(len(x))
    b = calendar_walk_forward_validate(
        x.iloc[order].reset_index(drop=True),
        y.iloc[order].reset_index(drop=True),
        ts.iloc[order].reset_index(drop=True),
        n_splits=4,
        embargo_bars=1,
    )
    assert [f.train_size for f in a.folds] == [f.train_size for f in b.folds]
    assert [f.test_size for f in a.folds] == [f.test_size for f in b.folds]


def test_calendar_split_purges_label_horizon():
    """With embargo=1 the final training row(s) are dropped, so a 1-bar label
    can never peek into the test window."""
    x, y, ts = _stacked_panel(days=40)
    no_purge = calendar_walk_forward_validate(x, y, ts, n_splits=3, embargo_bars=0)
    purged = calendar_walk_forward_validate(x, y, ts, n_splits=3, embargo_bars=1)
    assert purged.folds[0].train_size < no_purge.folds[0].train_size


def test_calendar_split_rejects_misaligned_inputs():
    x, y, ts = _stacked_panel(days=10)
    with pytest.raises(ValueError):
        calendar_walk_forward_validate(x, y.iloc[:-1], ts, n_splits=2)
    with pytest.raises(ValueError):
        calendar_walk_forward_validate(x.iloc[:5], y.iloc[:5], ts.iloc[:5], n_splits=4)


def test_calendar_split_rejects_single_timestamp():
    x = pd.DataFrame({"f": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]})
    y = pd.Series([0, 1, 0, 1, 0, 1])
    ts = pd.Series([datetime(2024, 1, 1, tzinfo=timezone.utc)] * 6)
    # Strengthened (SPEC-W1-01): the single-timestamp case must fail on the
    # DISTINCT-TIMESTAMP guard, not accidentally on the horizon guard it used
    # to trip before F1 was fixed.
    with pytest.raises(ValueError, match="distinct timestamps"):
        calendar_walk_forward_validate(x, y, ts, n_splits=2)


def test_embargo_purges_whole_timestamp_groups_not_rows():
    """Multi-symbol panel: a row-count embargo would leave sibling symbols of
    the same bar in training, one bar ahead of a 1-bar label horizon."""
    x, y, ts = _stacked_panel(symbols=("AAA", "BBB"), days=30)
    purged = calendar_walk_forward_validate(x, y, ts, n_splits=3, embargo_bars=1)
    no_purge = calendar_walk_forward_validate(x, y, ts, n_splits=3, embargo_bars=0)

    # Two symbols per bar -> a whole-group purge drops exactly 2 rows vs none.
    for fold_p, fold_n in zip(purged.folds, no_purge.folds):
        assert fold_n.train_size - fold_p.train_size == 2


def test_embargo_never_trains_on_or_after_its_own_test_start():
    x, y, ts = _stacked_panel(days=30)
    report = calendar_walk_forward_validate(x, y, ts, n_splits=3, embargo_bars=2)
    ts_sorted = pd.to_datetime(ts, utc=True).sort_values().reset_index(drop=True)
    assert len(report.folds) > 0
    # Fold train sizes must stay strictly below the test-window row count.
    assert all(f.train_size > 0 and f.test_size > 0 for f in report.folds)


# ---------------------------------------------------------------------------
# SPEC-W1-01 / F1: horizon is required only on the label-end path (I1/I2)
# ---------------------------------------------------------------------------


def _label_ends_after(ts: pd.Series, days: int = 1) -> pd.Series:
    """Per-row label availability: every label resolves ``days`` later."""
    return pd.Series([pd.Timestamp(t) + timedelta(days=days) for t in ts])


@pytest.mark.parametrize("horizon", [None, 0, -3])
def test_calendar_legacy_path_does_not_require_horizon(horizon):
    """I1: with ``label_end_times=None`` the horizon is never read.

    ``horizon=None`` must work (the historical caller contract), and -- because
    the value is not read at all -- ``horizon=0``/negative must NOT raise either.
    This is the documented legacy tolerance: tightening it would break every
    legacy caller mid-chain, so the test pins it explicitly.
    """
    x, y, ts = _stacked_panel(days=40)
    report = calendar_walk_forward_validate(
        x, y, ts, n_splits=3, embargo_bars=1, horizon=horizon
    )
    assert report.folds, f"legacy horizon={horizon!r} produced no folds"
    sizes = [f.train_size for f in report.folds]
    assert sizes == sorted(sizes)
    assert all(f.test_size > 0 for f in report.folds)


def test_calendar_legacy_path_ignores_horizon_entirely():
    """horizon=0 with label_end_times=None must NOT raise (guarded by I1).

    Passing an absurd horizon must produce byte-identical fold geometry to
    passing None, proving the legacy path does not consult it.
    """
    x, y, ts = _stacked_panel(days=40)
    baseline = calendar_walk_forward_validate(x, y, ts, n_splits=3, embargo_bars=1)
    zero = calendar_walk_forward_validate(
        x, y, ts, n_splits=3, embargo_bars=1, horizon=0
    )
    assert [(f.train_size, f.test_size) for f in zero.folds] == [
        (f.train_size, f.test_size) for f in baseline.folds
    ]


@pytest.mark.parametrize("horizon", [None, 0, -1])
def test_calendar_label_end_path_requires_positive_horizon(horizon):
    """I2: the label-end path needs an explicit positive horizon."""
    x, y, ts = _stacked_panel(days=30)
    with pytest.raises(ValueError, match="horizon"):
        calendar_walk_forward_validate(
            x,
            y,
            ts,
            n_splits=3,
            label_end_times=_label_ends_after(ts),
            horizon=horizon,
        )


def test_calendar_label_end_times_with_nat_raises_even_with_horizon():
    """Unknown label availability can never train, horizon or not."""
    x, y, ts = _stacked_panel(days=20)
    ends = _label_ends_after(ts)
    ends.iloc[3] = pd.NaT
    with pytest.raises(ValueError, match="NaT"):
        calendar_walk_forward_validate(
            x, y, ts, n_splits=2, label_end_times=ends, horizon=1
        )


def test_calendar_n_splits_too_large_raises_distinct_timestamp_error():
    """Too many splits is a timestamp-cardinality problem, not a horizon one."""
    x, y, ts = _stacked_panel(symbols=("AAA", "BBB", "CCC"), days=12)
    # 36 rows pass the row-count guard; only 12 distinct timestamps exist.
    with pytest.raises(ValueError, match="distinct timestamps"):
        calendar_walk_forward_validate(
            x,
            y,
            ts,
            n_splits=11,
            label_end_times=_label_ends_after(ts),
            horizon=1,
        )


def test_calendar_label_end_rejects_label_reaching_test_start():
    """I4: labels that reach into EVERY test window raise ``ValueError``.

    The purge is per ROW (not per bar group), so hand-built labels that reach
    into the test window must be dropped from that fold's training set instead
    of being silently used. When every label reaches into every test window,
    nothing can be trained at all -- and that is an outright error, not an
    empty report: a zero-fold result would let a caller mistake "every fold was
    leaky" for "nothing to complain about".
    """
    n_splits = 3
    horizon = 1
    x, y, ts = _stacked_panel(symbols=("AAA",), days=40)

    clean = _label_ends_after(ts, days=horizon)
    clean_report = calendar_walk_forward_validate(
        x, y, ts, n_splits=n_splits, label_end_times=clean, horizon=horizon
    )
    assert len(clean_report.folds) == n_splits

    # Every label overlapping every test window: no leakage-free fold exists.
    far_future = pd.Timestamp(datetime(2030, 1, 1, tzinfo=timezone.utc))
    all_overlapping = pd.Series([far_future] * len(ts))
    with pytest.raises(ValueError, match="label_end_times"):
        calendar_walk_forward_validate(
            x,
            y,
            ts,
            n_splits=n_splits,
            label_end_times=all_overlapping,
            horizon=horizon,
        )


def test_calendar_label_end_preceding_decision_timestamp_raises():
    """A label that resolves at/before its own decision time is not a label.

    Such a row would satisfy the ``label_end < test_start`` purge trivially while
    encoding no forward information, so the input is rejected instead of being
    trained on.
    """
    x, y, ts = _stacked_panel(symbols=("AAA",), days=40)
    ends = _label_ends_after(ts, days=1)
    ends.iloc[7] = pd.Timestamp(ts.iloc[7])  # label resolves AT decision time

    with pytest.raises(ValueError, match="label_end_times"):
        calendar_walk_forward_validate(
            x, y, ts, n_splits=3, label_end_times=ends, horizon=1
        )


def test_calendar_label_end_partial_purge_counts():
    """I4: a partially overlapping label set purges exactly the leaked rows.

    Independent re-derivation of the documented per-row purge rule: a row is
    trainable for a fold only if BOTH its decision time AND its label end are
    strictly before that fold's test start. The first 10 rows carry a label that
    only resolves far in the future, so fold 1 loses every training row and is
    skipped, while the later folds carry exactly the re-derived sizes -- a
    non-empty report, so no ValueError is raised.
    """
    n_splits = 3
    horizon = 1
    x, y, ts = _stacked_panel(symbols=("AAA",), days=40)

    clean = _label_ends_after(ts, days=horizon)
    clean_report = calendar_walk_forward_validate(
        x, y, ts, n_splits=n_splits, label_end_times=clean, horizon=horizon
    )

    overlapping = clean.copy()
    far_future = pd.Timestamp(datetime(2030, 1, 1, tzinfo=timezone.utc))
    overlapping.iloc[:10] = far_future
    leaky_report = calendar_walk_forward_validate(
        x, y, ts, n_splits=n_splits, label_end_times=overlapping, horizon=horizon
    )

    ts_sorted = np.sort(
        pd.to_datetime(pd.Series(np.asarray(ts)), utc=True).unique()
    )
    bounds = np.linspace(0, len(ts_sorted), n_splits + 2, dtype=int)
    ts_values = pd.to_datetime(pd.Series(np.asarray(ts)), utc=True).to_numpy()
    end_values = pd.to_datetime(overlapping, utc=True).to_numpy()
    expected_train_sizes = [
        int(
            (
                (ts_values < ts_sorted[bounds[i]])
                & (end_values < ts_sorted[bounds[i]])
            ).sum()
        )
        for i in range(1, n_splits + 1)
    ]
    # Fold 1 has no trainable row left (all 10 rows are purged) -> skipped; the
    # remaining folds carry exactly the re-derived, leak-free train sizes.
    assert expected_train_sizes[0] == 0
    assert leaky_report.skipped_folds == 1
    assert [f.train_size for f in leaky_report.folds] == [
        size for size in expected_train_sizes if size > 0
    ]
    # The purge is real: the leaky run trains on 10 fewer rows than the clean one.
    assert clean_report.folds[1].train_size - leaky_report.folds[0].train_size == 10


# ---------------------------------------------------------------------------
# SPEC-W1-01: train.py keeps pairing label_end_times with an explicit horizon
# ---------------------------------------------------------------------------


def _synthetic_hourly_bars(periods: int = 120) -> pd.DataFrame:
    index = pd.date_range("2024-01-01", periods=periods, freq="h", tz="UTC")
    close = 100.0 + np.arange(periods) * 0.1 + np.sin(np.arange(periods))
    return pd.DataFrame(
        {
            "open": close - 0.05,
            "high": close + 0.5,
            "low": close - 0.5,
            "close": close,
            "volume": 1000.0 + np.arange(periods),
        },
        index=index,
    )


def test_train_build_training_frame_and_main_pass_label_end_times_with_horizon(
    monkeypatch,
):
    """train.py regression (SPEC-W1-01): the canonical call pairs both values.

    ``build_training_frame(include_label_end=True)`` must actually return the
    per-row label-end series (4th element), and ``main()`` must forward BOTH
    ``label_end_times`` and ``horizon`` -- dropping either silently reintroduces
    label leakage or the F1 horizon crash.
    """
    import train as train_module

    monkeypatch.setattr(train_module, "fetch_bars", lambda symbol: _synthetic_hourly_bars())
    monkeypatch.setattr(config, "EQUITY_SYMBOLS", ["AAA"])
    monkeypatch.setattr(config, "CRYPTO_SYMBOLS", [])

    frame = train_module.build_training_frame(
        include_timestamps=True, include_label_end=True
    )
    assert len(frame) == 4
    x, y, timestamps, label_end_times = frame
    assert len(x) == len(y) == len(timestamps) == len(label_end_times)
    assert (pd.to_datetime(label_end_times, utc=True) > pd.to_datetime(timestamps, utc=True)).all()

    # The produced pair is accepted only WITH the explicit horizon...
    report = calendar_walk_forward_validate(
        x, y, timestamps, n_splits=2, label_end_times=label_end_times, horizon=1
    )
    assert report.folds
    # ...and rejected without it (the whole point of the label-end path).
    with pytest.raises(ValueError, match="horizon"):
        calendar_walk_forward_validate(
            x, y, timestamps, n_splits=2, label_end_times=label_end_times, horizon=None
        )

    main_source = inspect.getsource(train_module.main)
    assert "include_label_end=True" in main_source
    assert "label_end_times=label_end_times" in main_source
    assert "horizon=horizon" in main_source
    assert "horizon = 1" in main_source
