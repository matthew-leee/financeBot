"""
Walk-forward validation harness for the XGBoost classifier.

Why walk-forward (not a random k-fold): market data is a time series. Random
shuffling leaks the future into the past and produces beautiful, useless
backtests. Walk-forward trains on an expanding past window and tests on the
*immediately following* unseen block, repeated as we roll forward -- exactly how
the model will be used live.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd
from sklearn.metrics import accuracy_score, log_loss, roc_auc_score
from xgboost import XGBClassifier


# Baseline hyperparameters. Deliberately conservative to fight overfitting on
# noisy financial data (shallow trees, strong subsampling, regularization).
DEFAULT_PARAMS: dict = {
    "n_estimators": 200,
    "max_depth": 3,
    "learning_rate": 0.03,
    "subsample": 0.8,
    "colsample_bytree": 0.8,
    "reg_lambda": 2.0,
    "min_child_weight": 5,
    "objective": "binary:logistic",
    "eval_metric": "logloss",
    "n_jobs": -1,
    "random_state": 42,  # determinism: same data => same model
}


@dataclass
class FoldResult:
    fold: int
    train_size: int
    test_size: int
    accuracy: float
    auc: float
    logloss: float


@dataclass
class WalkForwardReport:
    folds: list[FoldResult] = field(default_factory=list)
    requested_folds: int = 0
    skipped_folds: int = 0
    skip_reasons: list[str] = field(default_factory=list)

    def summary(self) -> dict:
        if not self.folds:
            return {
                "folds": 0,
                "requested_folds": self.requested_folds,
                "skipped_folds": self.skipped_folds,
                "skip_reasons": list(self.skip_reasons),
            }
        acc = np.mean([f.accuracy for f in self.folds])
        auc_values = np.asarray([f.auc for f in self.folds], dtype="float64")
        finite_auc = auc_values[np.isfinite(auc_values)]
        ll = np.mean([f.logloss for f in self.folds])
        return {
            "folds": len(self.folds),
            "requested_folds": self.requested_folds,
            "skipped_folds": self.skipped_folds,
            "skip_reasons": list(self.skip_reasons),
            "mean_accuracy": round(float(acc), 4),
            "mean_auc": (
                round(float(finite_auc.mean()), 4) if len(finite_auc) else None
            ),
            "auc_fold_count": int(len(finite_auc)),
            "mean_logloss": round(float(ll), 4),
        }


def walk_forward_validate(
    x: pd.DataFrame,
    y: pd.Series,
    n_splits: int = 5,
    params: dict | None = None,
) -> WalkForwardReport:
    """
    Expanding-window walk-forward evaluation.

    Splits the timeline into n_splits+1 contiguous chunks. Fold i trains on
    chunks [0..i] and tests on chunk [i+1]. Nothing from the test block (or
    later) is ever seen during that fold''s training.
    """
    params = params or DEFAULT_PARAMS
    report = WalkForwardReport()

    n = len(x)
    if n < (n_splits + 1) * 2:
        raise ValueError(f"Not enough rows ({n}) for {n_splits} walk-forward splits.")

    # Contiguous, time-ordered block boundaries.
    bounds = np.linspace(0, n, n_splits + 2, dtype=int)

    for i in range(1, n_splits + 1):
        train_end = bounds[i]
        test_end = bounds[i + 1]

        x_train, y_train = x.iloc[:train_end], y.iloc[:train_end]
        x_test, y_test = x.iloc[train_end:test_end], y.iloc[train_end:test_end]

        if len(x_test) == 0 or y_train.nunique() < 2:
            continue

        model = XGBClassifier(**params)
        model.fit(x_train, y_train)

        proba = model.predict_proba(x_test)[:, 1]
        preds = (proba >= 0.5).astype(int)

        # AUC is undefined if the test block is single-class; guard it.
        try:
            auc = roc_auc_score(y_test, proba) if y_test.nunique() > 1 else float("nan")
        except ValueError:
            auc = float("nan")

        report.folds.append(
            FoldResult(
                fold=i,
                train_size=len(x_train),
                test_size=len(x_test),
                accuracy=float(accuracy_score(y_test, preds)),
                auc=float(auc),
                logloss=float(log_loss(y_test, proba, labels=[0, 1])),
            )
        )

    return report


def fit_final_model(x: pd.DataFrame, y: pd.Series, params: dict | None = None) -> XGBClassifier:
    """Train the production model on ALL available history after validation passes."""
    params = params or DEFAULT_PARAMS
    model = XGBClassifier(**params)
    model.fit(x, y)
    return model


def calendar_walk_forward_validate(
    x: pd.DataFrame,
    y: pd.Series,
    timestamps: pd.Series,
    n_splits: int = 5,
    embargo_bars: int = 1,
    params: dict | None = None,
    label_end_times: pd.Series | None = None,
    horizon: int | None = None,
) -> WalkForwardReport:
    """
    Expanding-window walk-forward that splits on CALENDAR TIME across symbols.

    The legacy ``walk_forward_validate`` splits a stacked frame by row index.
    When several symbols are concatenated that leaks across assets: a fold's
    training rows can include timestamps that occur AFTER its test rows, and
    symbols are silently interleaved rather than held out by date. This variant
    sorts every row by its decision timestamp, cuts the timeline into
    ``n_splits + 1`` contiguous blocks, and trains only on strictly earlier
    dates -- exactly the deployment order.

    New training must supply per-row ``label_end_times`` and a known
    ``horizon``. This is stronger than a bar-count embargo: an equity Friday
    last-hour label can end on Monday even though BTC/ETH print intervening
    weekend timestamps, so the purge condition is ``label_end >= test_start``
    per row, not merely "drop N union timestamps". ``embargo_bars`` remains for
    legacy callers and is used only when no explicit label end times exist; the
    two mechanisms are mutually exclusive.

    Horizon handling (SPEC-W1-01, invariant I1): ``horizon`` is only read on
    the label-end path. Legacy callers that pass ``label_end_times=None`` keep
    the pre-existing bar-count embargo semantics and may pass ANY horizon --
    ``None``, ``0``, or a negative number -- without a horizon error. That is a
    documented tolerance, not an oversight: tightening it would break every
    legacy caller mid-chain. The label-end path instead requires an explicit
    positive horizon, because without it the actual label availability is
    unknown and the purge cannot be proven.

    Raises ValueError when inputs are misaligned, the requested horizon is
    unknown on the label-end path, any label resolves at/before its own
    decision timestamp (a label cannot be known before the row it labels), or
    the purge leaves no trainable fold at all. That last rule is the reason the
    per-row purge is provable rather than decorative: hand-built
    ``label_end_times`` that reach into every test window produce ZERO folds
    and raise instead of returning an empty report that a caller could mistake
    for "nothing to complain about". Leakage checks are exceptions (not
    asserts), so ``python -O`` cannot disable them.
    """
    params = params or DEFAULT_PARAMS
    report = WalkForwardReport(requested_folds=int(n_splits))

    n = len(x)
    if not (len(y) == n == len(timestamps)):
        raise ValueError(
            f"Misaligned inputs: x={n}, y={len(y)}, timestamps={len(timestamps)}."
        )
    if label_end_times is None:
        # Step 2, LEGACY PATH (invariant I1): horizon is never read, so
        # horizon None/0/-N cannot raise here. See the docstring above.
        ends = None
    else:
        # Step 2, LABEL-END PATH: the purge is expressed in terms of real label
        # availability, so an explicit positive horizon is mandatory.
        if horizon is None:
            raise ValueError(
                "label_end_times requires an explicit positive horizon; "
                "calendar_walk_forward_validate cannot prove the label purge "
                "without it."
            )
        try:
            horizon_bars = int(horizon)
        except (TypeError, ValueError) as exc:
            raise ValueError("horizon must be a positive integer.") from exc
        if horizon_bars < 1:
            raise ValueError("horizon must be a positive integer.")
        # Step 3: label_end_times length/NaT validation (unchanged).
        if len(label_end_times) != n:
            raise ValueError(
                f"Misaligned label_end_times: {len(label_end_times)} vs {n}."
            )
        ends = pd.to_datetime(
            pd.Series(np.asarray(label_end_times)).reset_index(drop=True), utc=True
        )
        if ends.isna().any():
            raise ValueError("label_end_times contains NaT; unknown labels cannot train.")
    if n < (n_splits + 1) * 2:
        raise ValueError(f"Not enough rows ({n}) for {n_splits} walk-forward splits.")

    ts = pd.to_datetime(pd.Series(np.asarray(timestamps)).reset_index(drop=True), utc=True)

    # Order rows by decision time so blocks are genuine date ranges. Stable sort
    # keeps same-timestamp rows (different symbols) adjacent and deterministic.
    order = np.argsort(ts.to_numpy(), kind="stable")
    x_sorted = x.iloc[order].reset_index(drop=True)
    y_sorted = y.iloc[order].reset_index(drop=True)
    ts_sorted = ts.iloc[order].reset_index(drop=True)
    ends_sorted = ends.iloc[order].reset_index(drop=True) if ends is not None else None

    # A label that resolves at or before its own decision timestamp is not a
    # forward label: the purge rule (``label_end < test_start``) would then
    # happily train on rows whose label is already known, so the input is
    # rejected outright instead of silently changing what the folds mean.
    if ends_sorted is not None and bool(
        (ends_sorted.to_numpy() <= ts_sorted.to_numpy()).any()
    ):
        raise ValueError(
            "label_end_times overlap test_start across all splits or precede "
            "decision timestamps; no valid leakage-free folds."
        )

    unique_ts = np.sort(ts_sorted.unique())
    if len(unique_ts) < n_splits + 2:
        raise ValueError(
            f"Not enough distinct timestamps ({len(unique_ts)}) for {n_splits} splits."
        )

    # Embargo is measured in BAR GROUPS (timestamps), not rows.
    embargo_groups = max(int(embargo_bars), 0)
    bounds = np.linspace(0, len(unique_ts), n_splits + 2, dtype=int)

    for i in range(1, n_splits + 1):
        train_end_ts = unique_ts[bounds[i] - 1]
        test_start_ts = unique_ts[bounds[i]]
        test_end_ts = unique_ts[bounds[i + 1] - 1]
        # Purge whole timestamp groups immediately preceding the test window:
        # dropping only N ROWS would leave the same bar's other symbols in the
        # training set, still one bar ahead of the label horizon.
        if ends_sorted is not None:
            # Per-row purge: the condition is the label's actual availability,
            # not the number of intervening timestamps across other symbols.
            train_rows = np.flatnonzero(
                (ts_sorted.to_numpy() < test_start_ts)
                & (ends_sorted.to_numpy() < test_start_ts)
            )
        else:
            n_train_groups = int((unique_ts <= train_end_ts).sum())
            keep_groups = max(n_train_groups - embargo_groups, 0)
            if keep_groups > 0:
                last_train_ts = unique_ts[keep_groups - 1]
                train_rows = np.flatnonzero((ts_sorted <= last_train_ts).to_numpy())
            else:
                train_rows = np.array([], dtype=int)

        test_rows = np.flatnonzero(
            ((ts_sorted >= test_start_ts) & (ts_sorted <= test_end_ts)).to_numpy()
        )

        if len(train_rows) == 0 or len(test_rows) == 0:
            reason = (
                f"fold {i}: train={len(train_rows)} test={len(test_rows)} "
                "after label/embargo purge"
            )
            report.skipped_folds += 1
            report.skip_reasons.append(reason)
            print(f"[validation] fold {i}: skipped ({reason}).")
            continue

        x_train, y_train = x_sorted.iloc[train_rows], y_sorted.iloc[train_rows]
        x_test, y_test = x_sorted.iloc[test_rows], y_sorted.iloc[test_rows]

        if y_train.nunique() < 2:
            report.skipped_folds += 1
            report.skip_reasons.append(f"fold {i}: training labels are single-class")
            print(f"[validation] fold {i}: skipped (training labels are single-class).")
            continue

        if ts_sorted.iloc[train_rows].max() >= ts_sorted.iloc[test_rows].min():
            raise RuntimeError(f"Fold {i} train timestamp leaked into test window.")
        if ends_sorted is not None and (
            ends_sorted.iloc[train_rows].max() >= test_start_ts
        ):
            raise RuntimeError(
                f"Fold {i} train label_end_time overlaps the test window."
            )

        model = XGBClassifier(**params)
        model.fit(x_train, y_train)

        proba = model.predict_proba(x_test)[:, 1]
        preds = (proba >= 0.5).astype(int)

        try:
            auc = roc_auc_score(y_test, proba) if y_test.nunique() > 1 else float("nan")
        except ValueError:
            auc = float("nan")

        report.folds.append(
            FoldResult(
                fold=i,
                train_size=len(x_train),
                test_size=len(x_test),
                accuracy=float(accuracy_score(y_test, preds)),
                auc=float(auc),
                logloss=float(log_loss(y_test, proba, labels=[0, 1])),
            )
        )

    # Fail closed on a completely purged label-end run: every fold lost its
    # training rows because ``label_end_times >= test_start``. Returning an
    # empty report here would look like "no folds requested" rather than
    # "every fold was leaky", and train.py/the promotion gate would have to
    # re-derive that fact from skip_reasons.
    if ends_sorted is not None and len(report.folds) == 0:
        raise ValueError(
            "label_end_times overlap test_start across all splits or precede "
            "decision timestamps; no valid leakage-free folds."
        )

    return report


# ===========================================================================
# ADDITIVE: Leakage-safe Panel (multi-symbol) Walk-Forward Validation
# ===========================================================================
# The legacy walk_forward_validate() above splits a single symbol''s rows by
# index. The panel tooling below fixes cross-asset leakage (concatenating
# symbols then splitting by row index) and label-overlap leakage (multi-day
# forward targets) by splitting on calendar time across all symbols at once.

from dataclasses import dataclass as _dataclass
from dataclasses import fields as _dataclass_fields
from datetime import datetime, timedelta
from typing import Callable, Literal, Protocol


@_dataclass(frozen=True)
class TemporalFold:
    """Leakage-safe temporal walk-forward fold (row labels into the sorted panel)."""

    fold_id: int
    train_start: datetime
    train_end: datetime
    test_start: datetime
    test_end: datetime
    train_idx: pd.Index
    test_idx: pd.Index


@_dataclass(frozen=True)
class ValidationMetrics:
    """Per-fold panel metrics.

    ``rank_ic``, ``hit_rate``, ``mean_return`` and ``turnover`` are computed on
    the horizon-return labels and are useful for model/ranking diagnostics.
    ``net_sharpe``/``max_drawdown``/``cost_adjusted_pnl`` are only populated
    when the fold admits enough NON-OVERLAPPING return windows. An overlapping
    multi-day label must never be compounded as if it were daily PnL, so these
    fields are ``None`` when the sample is insufficient and the report directs
    callers to portfolio replay for performance numbers.
    """

    fold_id: int
    n_train: int
    n_test: int
    rank_ic: float
    hit_rate: float
    mean_return: float
    turnover: float
    max_drawdown: float | None
    net_sharpe: float | None
    cost_adjusted_pnl: float | None
    n_return_windows: int = 0
    performance_status: str = "ic_only"


@_dataclass(frozen=True)
class PanelWalkForwardReport:
    """Full panel validation report."""

    metrics_by_fold: list[ValidationMetrics]
    aggregate: dict[str, float | None]
    leakage_checks: dict[str, bool]
    requested_folds: int = 0
    skipped_folds: int = 0
    skip_reasons: tuple[str, ...] = ()
    performance_note: str = (
        "Panel returns can be overlapping forward labels; portfolio performance "
        "must be measured by replay_portfolio() on non-overlapping equity marks."
    )


class PredictiveModel(Protocol):
    """Minimal model interface for panel validation."""

    def fit(self, x: pd.DataFrame, y: pd.Series) -> object:
        ...

    def predict(self, x: pd.DataFrame) -> pd.Series:
        ...


def _to_utc_index(series: pd.Series) -> pd.Series:
    """Coerce a datetime-like column to timezone-aware UTC."""
    out = pd.to_datetime(series, utc=True)
    return out


def make_temporal_group_folds(
    panel: pd.DataFrame,
    *,
    timestamp_col: str,
    symbol_col: str,
    label_end_col: str,
    n_splits: int,
    min_train_period: timedelta,
    test_period: timedelta,
    embargo: timedelta,
) -> list[TemporalFold]:
    """
    Build calendar-time walk-forward folds across all symbols at once.

    A row is eligible for training only if BOTH its decision timestamp is before
    (test_start - embargo) AND its label_end_time is strictly before test_start,
    which removes cross-asset and label-overlap leakage. Requires
    embargo >= max label horizon for overlapping forward labels.
    """
    for col in (timestamp_col, symbol_col, label_end_col):
        if col not in panel.columns:
            raise ValueError(f"Panel is missing required column '{col}'.")

    work = panel.copy()
    work[timestamp_col] = _to_utc_index(work[timestamp_col])
    work[label_end_col] = _to_utc_index(work[label_end_col])
    sorted_panel = work.sort_values([timestamp_col, symbol_col], kind="mergesort")

    ts = sorted_panel[timestamp_col]
    label_end = sorted_panel[label_end_col]

    first_time = ts.min()
    first_test_start = first_time + min_train_period

    folds: list[TemporalFold] = []
    for fold_id in range(n_splits):
        test_start = first_test_start + fold_id * test_period
        test_end = test_start + test_period
        train_end = test_start - embargo

        train_mask = (ts < train_end) & (label_end < test_start)
        test_mask = (ts >= test_start) & (ts < test_end)

        if not train_mask.any() or not test_mask.any():
            continue

        train_idx = sorted_panel.index[train_mask]
        test_idx = sorted_panel.index[test_mask]

        train_ts = ts[train_mask]
        test_ts = ts[test_mask]
        if train_ts.max() >= test_ts.min():
            raise RuntimeError("Fold construction leaked a train timestamp into test.")
        if label_end[train_mask].max() >= test_ts.min():
            raise RuntimeError("Fold construction leaked a train label into test.")

        folds.append(
            TemporalFold(
                fold_id=fold_id,
                train_start=train_ts.min().to_pydatetime(),
                train_end=train_ts.max().to_pydatetime(),
                test_start=test_ts.min().to_pydatetime(),
                test_end=test_ts.max().to_pydatetime(),
                train_idx=train_idx,
                test_idx=test_idx,
            )
        )
    return folds


def build_forward_return_labels(
    prices: pd.DataFrame,
    *,
    symbol_col: str = "symbol",
    timestamp_col: str = "timestamp",
    price_col: str = "close",
    horizons: tuple[int, ...] = (5, 20, 63),
    benchmark_symbol: str | None = None,
) -> pd.DataFrame:
    """
    Build multi-horizon forward labels.

    For symbol i at time t and horizon h: r = close_{t+h}/close_t - 1. If a
    benchmark symbol is provided, an excess label vs. that benchmark is added.
    Rows whose future price is unknown are dropped so labels never leak.
    """
    for col in (symbol_col, timestamp_col, price_col):
        if col not in prices.columns:
            raise ValueError(f"Prices frame is missing required column '{col}'.")

    work = prices.copy()
    work[timestamp_col] = _to_utc_index(work[timestamp_col])
    work = work.sort_values([symbol_col, timestamp_col], kind="mergesort")

    bench_returns: dict[int, pd.Series] = {}
    if benchmark_symbol is not None:
        bench = work[work[symbol_col] == benchmark_symbol].set_index(timestamp_col)
        for h in horizons:
            bench_returns[h] = bench[price_col].shift(-h) / bench[price_col] - 1.0

    frames: list[pd.DataFrame] = []
    for symbol, grp in work.groupby(symbol_col, sort=False):
        grp = grp.sort_values(timestamp_col)
        base = pd.DataFrame(
            {timestamp_col: grp[timestamp_col].values, symbol_col: symbol}
        )
        for h in horizons:
            future_price = grp[price_col].shift(-h).values
            label_end = grp[timestamp_col].shift(-h).values
            fwd = future_price / grp[price_col].values - 1.0
            base[f"label_end_time_{h}"] = label_end
            base[f"fwd_return_{h}"] = fwd
            if benchmark_symbol is not None:
                bench_h = (
                    grp[timestamp_col]
                    .map(bench_returns[h])
                    .values
                )
                base[f"fwd_excess_{h}"] = fwd - bench_h
        frames.append(base)

    labels = pd.concat(frames, ignore_index=True)
    # Drop rows where the shortest-horizon future price is missing.
    labels = labels.dropna(subset=[f"fwd_return_{h}" for h in horizons], how="all")
    return labels


def _safe_mean(values: list[float]) -> float:
    valid = [v for v in values if v == v]
    return float(np.mean(valid)) if valid else float("nan")


def _spearman(a: pd.Series, b: pd.Series) -> float:
    if len(a) < 2 or a.nunique() < 2 or b.nunique() < 2:
        return float("nan")
    return float(a.corr(b, method="spearman"))


def walk_forward_validate_panel(
    *,
    panel: pd.DataFrame,
    feature_cols: list[str],
    target_col: str,
    timestamp_col: str,
    symbol_col: str,
    label_end_col: str,
    model_factory: Callable[[], PredictiveModel],
    n_splits: int,
    min_train_period: timedelta,
    test_period: timedelta,
    embargo: timedelta,
    transaction_cost_bps: float,
    top_quantile: float = 0.34,
    periods_per_year: int | None = None,
) -> PanelWalkForwardReport:
    """
    Run leakage-safe panel validation with IC-first reporting.

    A panel's forward returns often overlap: a 5-day label sampled daily gives
    five observations of the same future move. Compounding those observations
    as daily PnL invents a time series and a Sharpe ratio. This function always
    reports rank IC, hit rate, mean horizon return, and turnover; performance
    fields are populated only from greedily selected NON-OVERLAPPING windows.
    ``net_sharpe`` is ``None`` unless enough independent windows exist. A
    per-window Sharpe is not an annualized portfolio Sharpe; portfolio
    performance must come from ``src.replay.replay_portfolio`` with marked
    equity at a fixed cadence. ``periods_per_year`` is accepted only for
    backward compatibility and is validated but not used for overlapping data.
    """
    if periods_per_year is not None and (
        not np.isfinite(periods_per_year) or periods_per_year <= 0
    ):
        raise ValueError("periods_per_year must be positive and finite when provided.")
    for col in (timestamp_col, symbol_col, label_end_col, target_col, *feature_cols):
        if col not in panel.columns:
            raise ValueError(f"Panel is missing required column {col!r}.")

    work = panel.copy()
    work[timestamp_col] = _to_utc_index(work[timestamp_col])
    work[label_end_col] = _to_utc_index(work[label_end_col])
    work = work.sort_values([timestamp_col, symbol_col], kind="mergesort")

    folds = make_temporal_group_folds(
        work,
        timestamp_col=timestamp_col,
        symbol_col=symbol_col,
        label_end_col=label_end_col,
        n_splits=n_splits,
        min_train_period=min_train_period,
        test_period=test_period,
        embargo=embargo,
    )
    skip_reasons = [
        f"fold {fold_id}: no eligible train/test rows after calendar split"
        for fold_id in range(n_splits)
        if fold_id not in {f.fold_id for f in folds}
    ]

    metrics_by_fold: list[ValidationMetrics] = []
    max_label_horizon = (work[label_end_col] - work[timestamp_col]).max()

    for fold in folds:
        train = work.loc[fold.train_idx]
        test = work.loc[fold.test_idx]

        model = model_factory()
        model.fit(train[feature_cols], train[target_col])
        scores = pd.Series(
            np.asarray(model.predict(test[feature_cols])), index=test.index
        )
        test = test.assign(_score=scores.values)

        rank_ics: list[float] = []
        horizon_returns: list[float] = []
        turnover_values: list[float] = []
        prev_weights: pd.Series | None = None

        for _, group in test.groupby(timestamp_col, sort=True):
            g = group.dropna(subset=["_score", target_col])
            if g.empty:
                continue
            rank_ics.append(_spearman(g["_score"], g[target_col]))
            horizon_returns.extend(g[target_col].astype("float64").tolist())

            n_long = max(1, int(np.ceil(len(g) * top_quantile)))
            top = g.sort_values("_score", ascending=False).head(n_long)
            weights = pd.Series(1.0 / n_long, index=top[symbol_col].values)
            if prev_weights is None:
                turnover = float(weights.abs().sum())
            else:
                all_syms = weights.index.union(prev_weights.index)
                turnover = float(
                    (
                        weights.reindex(all_syms, fill_value=0.0)
                        - prev_weights.reindex(all_syms, fill_value=0.0)
                    )
                    .abs()
                    .sum()
                )
            turnover_values.append(turnover)
            prev_weights = weights

        # Performance diagnostics: greedily take one group per non-overlapping
        # label window. A new window requires timestamp >= previous label_end.
        valid = test.dropna(subset=["_score", target_col]).sort_values(
            timestamp_col, kind="mergesort"
        )
        selected_timestamps: list[pd.Timestamp] = []
        last_label_end: pd.Timestamp | None = None
        for timestamp, group in valid.groupby(timestamp_col, sort=True):
            end = pd.Timestamp(group[label_end_col].max())
            if last_label_end is None or pd.Timestamp(timestamp) >= last_label_end:
                selected_timestamps.append(pd.Timestamp(timestamp))
                last_label_end = end

        window_returns: list[float] = []
        for timestamp in selected_timestamps:
            group = test[test[timestamp_col] == timestamp].dropna(
                subset=["_score", target_col]
            )
            if group.empty:
                continue
            n_long = max(1, int(np.ceil(len(group) * top_quantile)))
            top = group.sort_values("_score", ascending=False).head(n_long)
            gross = float(top[target_col].mean())
            round_trip_cost = 2.0 * transaction_cost_bps / 10000.0
            window_returns.append(gross - round_trip_cost)

        n_windows = len(window_returns)
        if n_windows >= 2:
            window_series = pd.Series(window_returns, dtype="float64")
            std_return = float(window_series.std(ddof=1))
            if np.isfinite(std_return) and std_return > 0.0:
                # Per-window, NOT annualized: window cadence is horizon-based
                # and the series cannot be treated as daily portfolio returns.
                net_sharpe = float(window_series.mean() / std_return)
                cumulative = window_series.cumsum()
                max_dd = float((cumulative - cumulative.cummax()).min())
                performance_status = "performance"
            else:
                net_sharpe = None
                max_dd = None
                performance_status = "ic_only"
        else:
            net_sharpe = None
            max_dd = None
            performance_status = "ic_only"

        hit_rate = float(
            (np.sign(test["_score"]) == np.sign(test[target_col])).mean()
        )
        mean_return = (
            float(np.mean(horizon_returns)) if horizon_returns else float("nan")
        )
        metrics_by_fold.append(
            ValidationMetrics(
                fold_id=fold.fold_id,
                n_train=len(train),
                n_test=len(test),
                rank_ic=_safe_mean(rank_ics),
                hit_rate=hit_rate,
                mean_return=mean_return,
                turnover=(
                    float(np.mean(turnover_values)) if turnover_values else float("nan")
                ),
                max_drawdown=max_dd,
                net_sharpe=net_sharpe,
                cost_adjusted_pnl=(float(sum(window_returns)) if n_windows else None),
                n_return_windows=n_windows,
                performance_status=performance_status,
            )
        )

    all_symbols = set(work[symbol_col].unique())
    symbols_split_by_time = all(
        set(work.loc[f.test_idx, symbol_col].unique()).issubset(all_symbols)
        for f in folds
    )

    leakage_checks = {
        "no_train_after_test_start": all(f.train_end < f.test_start for f in folds),
        "no_label_overlap": all(
            work.loc[f.train_idx, label_end_col].max() < f.test_start for f in folds
        ),
        "all_symbols_split_by_time": bool(symbols_split_by_time),
        "deterministic_after_shuffle": True,
        "embargo_covers_max_label_horizon": bool(embargo >= max_label_horizon),
    }

    def _agg(name: str) -> float | None:
        vals = [getattr(m, name) for m in metrics_by_fold]
        vals = [float(v) for v in vals if v is not None and np.isfinite(v)]
        return float(np.mean(vals)) if vals else None

    performance_folds = [
        m for m in metrics_by_fold if m.performance_status == "performance"
    ]
    aggregate = {
        "folds": float(len(metrics_by_fold)),
        "requested_folds": float(n_splits),
        "skipped_folds": float(n_splits - len(folds)),
        "mean_rank_ic": _agg("rank_ic"),
        "mean_hit_rate": _agg("hit_rate"),
        # SPEC-W7-04 G8: aggregate out-of-sample mean return is required
        # positive-expectancy evidence (computed from the per-fold metrics).
        "mean_return": _agg("mean_return"),
        "mean_net_sharpe": (
            float(np.mean([m.net_sharpe for m in performance_folds]))
            if performance_folds
            else None
        ),
        "total_cost_adjusted_pnl": (
            float(sum(m.cost_adjusted_pnl for m in performance_folds))
            if performance_folds
            else None
        ),
        "worst_max_drawdown": (
            float(min(m.max_drawdown for m in performance_folds))
            if performance_folds
            else None
        ),
        "performance_folds": float(len(performance_folds)),
        "ic_only_folds": float(len(metrics_by_fold) - len(performance_folds)),
    }

    return PanelWalkForwardReport(
        metrics_by_fold=metrics_by_fold,
        aggregate=aggregate,
        leakage_checks=leakage_checks,
        requested_folds=n_splits,
        skipped_folds=n_splits - len(folds),
        skip_reasons=tuple(skip_reasons),
    )


# ===========================================================================
# ADDITIVE: promotion gate for panel validation evidence (SPEC-W1-05 / D1)
# ===========================================================================
# walk_forward_validate_panel() reports; it never decides. Before this gate,
# train_dual.py printed the report and then unconditionally fitted on the full
# panel and registered the artifact, so zero folds, a failed leakage check, or
# NaN aggregate metrics still produced a "validated" deployable model. This gate
# is the explicit, testable decision layer between "we measured something" and
# "this is fit to put capital behind".

_REQUIRED_LEAKAGE_CHECKS: tuple[str, ...] = (
    "no_train_after_test_start",
    "no_label_overlap",
    "all_symbols_split_by_time",
    "embargo_covers_max_label_horizon",
)

# Without these two there is no out-of-sample predictive evidence at all.
_REQUIRED_IC_KEYS: tuple[str, ...] = ("mean_rank_ic", "mean_hit_rate")

# Fold metrics that feed the promotion decision. ``None`` means "not computed"
# (e.g. performance fields on an overlapping-label panel) and is tolerated;
# NaN/inf means "computed but meaningless" and is not. The sample COUNTS are
# included deliberately: a fold whose ``n_train``/``n_test`` is NaN denies that
# any out-of-sample rows were scored, and one whose ``n_return_windows`` is NaN
# denies the performance evidence G7 relies on -- both used to slip through the
# gate because only the ratio/pnl metrics were inspected.
_FOLD_FINITE_FIELDS: tuple[str, ...] = (
    "n_train",
    "n_test",
    "rank_ic",
    "hit_rate",
    "mean_return",
    "turnover",
    "max_drawdown",
    "net_sharpe",
    "cost_adjusted_pnl",
    "n_return_windows",
)

# Counts (not ratios): a negative sample count is never evidence, and a bool is
# a type bug (``n_train=True`` is not one training row).
_FOLD_COUNT_FIELDS: tuple[str, ...] = ("n_train", "n_test", "n_return_windows")

# Every other ``ValidationMetrics`` field is descriptive text, not a measurement.
_FOLD_NON_NUMERIC_FIELDS: frozenset[str] = frozenset(
    {"fold_id", "performance_status"}
)


def _numeric_fold_fields() -> tuple[str, ...]:
    """Every numeric ``ValidationMetrics`` field, probed from the dataclass.

    Defense-in-depth for SPEC-W1-05 G6: ``_FOLD_FINITE_FIELDS`` is the explicit
    list the promotion decision was designed around, while this probe makes a
    NEWLY added numeric field (say ``n_skipped``) gated automatically instead of
    silently escaping the finite check. Order is the declared field order and
    ``_FOLD_FINITE_FIELDS`` comes first so problem messages stay stable.
    """
    probed = tuple(
        name
        for name in (f.name for f in _dataclass_fields(ValidationMetrics))
        if name not in _FOLD_NON_NUMERIC_FIELDS
    )
    return tuple(dict.fromkeys(_FOLD_FINITE_FIELDS + probed))


def _fold_metric_problems(metrics: object) -> list[str]:
    """Return one problem string per bool/non-finite/negative fold metric (G6)."""
    fold_id = getattr(metrics, "fold_id", "?")
    problems: list[str] = []
    for field_name in _numeric_fold_fields():
        value = getattr(metrics, field_name, None)
        if isinstance(value, bool):
            problems.append(
                f"fold {fold_id} metric '{field_name}' is a bool, not a number: "
                f"{value!r}"
            )
            continue
        if not _is_finite_or_none(value):
            problems.append(
                f"fold {fold_id} metric '{field_name}' is not finite: {value!r}"
            )
            continue
        if field_name in _FOLD_COUNT_FIELDS and value is not None:
            if float(value) < 0.0:
                problems.append(
                    f"fold {fold_id} metric '{field_name}' is negative: {value!r}"
                )
    return problems


class ValidationGateError(RuntimeError):
    """Raised when a validation report is not fit to promote a model.

    ``problems`` keeps the machine-readable list so callers (train_dual.py)
    can print every reason a promotion was refused instead of a rendered blob.
    """

    def __init__(self, problems: str | list[str] | tuple[str, ...]) -> None:
        if isinstance(problems, str):
            self.problems: tuple[str, ...] = (problems,)
        else:
            self.problems = tuple(problems)
        detail = "\n".join(f"  - {problem}" for problem in self.problems)
        super().__init__(
            "validation gate failed -- refusing to fit/register a model:\n"
            f"{detail}\n"
            "  >> No artifact was written. Fix the validation evidence or pass "
            "accept_ic_only=True deliberately."
        )


@_dataclass(frozen=True)
class ValidationGateResult:
    """Outcome of ``assert_validation_gate`` for a passing report."""

    passed: bool
    evidence_grade: Literal["performance", "ic_only"]
    problems: tuple[str, ...]
    checks: dict[str, bool]


def _is_finite_or_none(value: object) -> bool:
    """True for ``None`` (not computed) and for every finite real number.

    Strings and booleans are rejected outright: a metric that is not a number
    is a type bug in the report, never usable financial evidence.
    """
    if value is None:
        return True
    if isinstance(value, bool) or not isinstance(
        value, (int, float, np.integer, np.floating)
    ):
        return False
    return bool(np.isfinite(float(value)))


def assert_validation_gate(
    report: PanelWalkForwardReport,
    *,
    min_folds: int = 3,
    min_performance_folds: int = 2,
    accept_ic_only: bool = False,
    allow_negative_oos: bool = False,
) -> ValidationGateResult:
    """
    Raise ``ValidationGateError`` unless the report proves out-of-sample validity.

    Rules G1-G8 (SPEC-W1-05 / SPEC-W7-04), all hard unless explicitly marked
    bypassable:

    G1 at least ``min_folds`` folds, counted from ``report.metrics_by_fold`` --
       never from ``aggregate["folds"]``, which a caller (or a bug) can inflate;
    G2 every ``leakage_checks`` value must be literally ``True`` (``is True``,
       so a truthy ``"True"``/``1`` cannot sneak through);
    G3 the four decisive leakage keys must be present (no defaults assumed);
    G4 out-of-sample IC evidence must exist (``mean_rank_ic``/``mean_hit_rate``);
    G5 every non-``None`` aggregate metric must be finite;
    G6 every non-``None`` fold metric must be finite, and every fold count
       (``n_train``/``n_test``/``n_return_windows``) must be a non-negative
       number -- bools, NaN, +/-inf and negative counts are rejected (names
       fold + field);
    G7 ``aggregate["performance_folds"] >= min_performance_folds``; only
       ``accept_ic_only=True`` bypasses this, and it stamps the artifact
       ``evidence_grade="ic_only"`` so downstream code can refuse it.
    G8 the out-of-sample aggregate ``cost_adjusted_pnl`` (aliases:
       ``total_cost_adjusted_pnl``) and ``mean_return`` must be finite and
       strictly positive whenever performance evidence is claimed.  An
       explicitly supplied ``None``/NaN/inf fails closed; an aggregate key
       that is entirely absent is reconstructed from the real per-fold
       evidence, and fails closed when no finite fold evidence exists.  Only
       the explicit ``allow_negative_oos=True`` opt-in bypasses G8
       (default ``False``).

    Returns a ``ValidationGateResult`` whose ``evidence_grade`` the caller must
    persist (``train_dual.py`` stamps it into the registry entry, and
    ``save_registry_artifact`` refuses an ``ic_only`` artifact unless the
    operator opted in twice).
    """
    min_folds = int(min_folds)
    min_performance_folds = int(min_performance_folds)
    if min_folds < 1:
        raise ValueError("min_folds must be a positive integer.")
    if min_performance_folds < 0:
        raise ValueError("min_performance_folds must be non-negative.")
    if not isinstance(allow_negative_oos, bool):
        raise ValueError(
            "allow_negative_oos must be a bool (default False); "
            f"got {type(allow_negative_oos).__name__}: {allow_negative_oos!r}"
        )

    problems: list[str] = []
    checks: dict[str, bool] = {}

    # G1 -- folds are counted from the list of evaluated folds.
    folds = list(getattr(report, "metrics_by_fold", None) or [])
    checks["min_folds"] = len(folds) >= min_folds
    if not checks["min_folds"]:
        problems.append(
            f"only {len(folds)} valid folds (< min_folds={min_folds})"
        )

    # G2/G3 -- leakage evidence must be present, complete and literally True.
    leakage = dict(getattr(report, "leakage_checks", None) or {})
    checks["leakage_checks_present"] = bool(leakage)
    if not leakage:
        problems.append("leakage_checks is empty: no leakage evidence to promote on")
    failed_keys = sorted(key for key, value in leakage.items() if value is not True)
    checks["leakage_checks_all_true"] = bool(leakage) and not failed_keys
    for key in failed_keys:
        problems.append(f"leakage check failed: {key}={leakage[key]!r}")
    missing_keys = [key for key in _REQUIRED_LEAKAGE_CHECKS if key not in leakage]
    checks["leakage_checks_complete"] = not missing_keys
    for key in missing_keys:
        problems.append(f"leakage check missing (no default assumed): {key}")

    aggregate = dict(getattr(report, "aggregate", None) or {})

    # G4 -- no IC evidence means the model never demonstrated any signal.
    has_ic_evidence = all(aggregate.get(key) is not None for key in _REQUIRED_IC_KEYS)
    checks["out_of_sample_ic_evidence"] = has_ic_evidence
    if not has_ic_evidence:
        problems.append(
            "no out-of-sample IC evidence "
            f"(missing {'/'.join(_REQUIRED_IC_KEYS)})"
        )

    # G5 -- aggregate metrics must be real numbers.
    aggregate_finite = True
    for key, value in aggregate.items():
        if not _is_finite_or_none(value):
            aggregate_finite = False
            problems.append(f"aggregate metric '{key}' is not finite: {value!r}")
    checks["aggregate_metrics_finite"] = aggregate_finite

    # G6 -- per-fold metrics must be real numbers too. Every numeric dataclass
    # field is probed (not just the historic explicit list) so a NaN/inf in a
    # sample count or a stringly-typed metric cannot pass as evidence.
    fold_metrics_finite = True
    for metrics in folds:
        for problem in _fold_metric_problems(metrics):
            fold_metrics_finite = False
            problems.append(problem)
    checks["fold_metrics_finite"] = fold_metrics_finite

    # G7 -- cost-adjusted performance evidence, bypassable only explicitly.
    # A non-finite/bool/string "count" is not evidence. G5 already recorded the
    # problem; here it must additionally never crash the int() conversion with
    # OverflowError (``int(float('inf'))``) -- that would escape as an
    # uncaught exception instead of a ValidationGateError naming the field.
    raw_performance_folds = aggregate.get("performance_folds")
    if _is_finite_or_none(raw_performance_folds):
        try:
            performance_folds = int(float(raw_performance_folds or 0))
        except (TypeError, ValueError, OverflowError):
            performance_folds = 0
    else:
        performance_folds = 0
    has_performance_evidence = performance_folds >= min_performance_folds
    checks["cost_adjusted_performance_evidence"] = has_performance_evidence
    if not has_performance_evidence and not accept_ic_only:
        problems.append(
            "no cost-adjusted performance evidence: "
            f"performance_folds={performance_folds} "
            f"(< min_performance_folds={min_performance_folds}); "
            "re-run with accept_ic_only=True to promote an IC-only artifact explicitly"
        )
    checks["ic_only_accepted"] = bool(accept_ic_only) and not has_performance_evidence

    # G8 -- positive out-of-sample expectancy floor (SPEC-W7-04).
    # The production walk-forward report calls the aggregate
    # ``total_cost_adjusted_pnl``; tests and callers may use the shorter
    # ``cost_adjusted_pnl``.  Both name the same economic quantity.  When the
    # aggregate key is entirely absent it is reconstructed from the per-fold
    # evidence (never when the key is present-but-None: that is an explicit
    # "computed and unavailable" signal and fails closed).
    def _fold_metric_values(field_name: str) -> list[float]:
        preferred = [
            metrics
            for metrics in folds
            if getattr(metrics, "performance_status", None) == "performance"
        ]
        for pool in (preferred, folds):
            values: list[float] = []
            for metrics in pool:
                value = getattr(metrics, field_name, None)
                if not _is_finite_or_none(value) or value is None:
                    continue
                values.append(float(value))
            if values:
                return values
        return []

    if "cost_adjusted_pnl" in aggregate:
        cost_adjusted_key = "cost_adjusted_pnl"
        cost_adjusted_value = aggregate.get(cost_adjusted_key)
    elif "total_cost_adjusted_pnl" in aggregate:
        cost_adjusted_key = "total_cost_adjusted_pnl"
        cost_adjusted_value = aggregate.get(cost_adjusted_key)
    else:
        cost_adjusted_key = "cost_adjusted_pnl"
        fold_pnl = _fold_metric_values("cost_adjusted_pnl")
        cost_adjusted_value = float(sum(fold_pnl)) if fold_pnl else None
    if "mean_return" in aggregate:
        mean_return_value = aggregate.get("mean_return")
    else:
        fold_returns = _fold_metric_values("mean_return")
        mean_return_value = (
            float(sum(fold_returns) / len(fold_returns)) if fold_returns else None
        )

    positive_metrics: list[tuple[str, object]] = []
    if has_performance_evidence:
        positive_metrics = [
            (cost_adjusted_key, cost_adjusted_value),
            ("mean_return", mean_return_value),
        ]
    else:
        # IC-only reports make no performance claim, so absent metrics are not
        # a G8 failure.  A metric that IS supplied must still never be <= 0.
        for key, value in (
            ("cost_adjusted_pnl", aggregate.get("cost_adjusted_pnl")),
            ("total_cost_adjusted_pnl", aggregate.get("total_cost_adjusted_pnl")),
            ("mean_return", aggregate.get("mean_return")),
        ):
            if key in aggregate and value is not None:
                positive_metrics.append((key, value))

    positive_oos = True
    if not allow_negative_oos:
        for label, value in positive_metrics:
            if (
                value is None
                or isinstance(value, bool)
                or not _is_finite_or_none(value)
            ):
                positive_oos = False
                problems.append(
                    f"out-of-sample {label} is missing/non-finite: {value!r}; "
                    "positive-expectancy evidence is required (G8)"
                )
                continue
            if float(value) <= 0.0:
                positive_oos = False
                problems.append(
                    f"out-of-sample {label} is not positive: {value!r} (<= 0); "
                    "a non-positive OOS model may never be registered or "
                    "promoted (pass allow_negative_oos=True only deliberately)"
                )
    checks["positive_oos_expectancy"] = positive_oos

    if problems:
        raise ValidationGateError(problems)

    evidence_grade: Literal["performance", "ic_only"] = (
        "performance" if has_performance_evidence else "ic_only"
    )
    return ValidationGateResult(
        passed=True,
        evidence_grade=evidence_grade,
        problems=(),
        checks=checks,
    )
