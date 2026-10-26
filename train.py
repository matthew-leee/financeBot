"""
Training entrypoint.

Pipeline:
  fetch history -> build (X, y, timestamps) -> calendar walk-forward validate
    -> fit final -> save JSON

Run:  python train.py

Correctness note: rows from every symbol are stacked into ONE frame but the
walk-forward split is performed on the decision TIMESTAMP, never on row index.
Splitting the stacked frame by row index would put late-symbol rows in the
training set of an early fold, leaking the future across assets (see
``src.validation.calendar_walk_forward_validate``).
"""

from __future__ import annotations

import pandas as pd

import config
from src.data import fetch_bars, make_dataset
from src.model_io import save_model
from src.validation import calendar_walk_forward_validate, fit_final_model


def build_training_frame(
    include_timestamps: bool = False,
    include_label_end: bool = False,
) -> (
    tuple[pd.DataFrame, pd.Series]
    | tuple[pd.DataFrame, pd.Series, pd.Series]
    | tuple[pd.DataFrame, pd.Series, pd.Series, pd.Series]
):
    """
    Fetch every symbol, build per-symbol datasets, and stack them.

    When ``include_timestamps`` is True a parallel Series of decision timestamps
    (taken from each symbol's bar index) is returned as the third element, so the
    caller can split folds on calendar time instead of row order.
    """
    symbols = config.EQUITY_SYMBOLS + config.CRYPTO_SYMBOLS
    x_parts: list[pd.DataFrame] = []
    y_parts: list[pd.Series] = []
    ts_parts: list[pd.Series] = []
    end_parts: list[pd.Series] = []

    for symbol in symbols:
        print(f"[train] Fetching {symbol} ...")
        bars = fetch_bars(symbol)
        if bars.empty or len(bars) < 60:
            print(f"[train] Skipping {symbol}: not enough data.")
            continue
        if include_label_end:
            x, y, label_end = make_dataset(
                bars, include_label_end=True, label_horizon_bars=1, bar_duration="1h"
            )
            end_parts.append(label_end.reset_index(drop=True))
        else:
            x, y = make_dataset(bars)
        x_parts.append(x)
        y_parts.append(y)
        x_index = pd.DatetimeIndex(x.index)
        if x_index.tz is None:
            x_index = x_index.tz_localize("UTC")
        else:
            x_index = x_index.tz_convert("UTC")
        ts_parts.append(pd.Series(x_index, name="timestamp"))

    if not x_parts:
        raise RuntimeError("No training data assembled. Check symbols/credentials.")

    x_all = pd.concat(x_parts, ignore_index=True)
    y_all = pd.concat(y_parts, ignore_index=True)
    print(f"[train] Assembled dataset: {x_all.shape[0]} rows, {x_all.shape[1]} features.")

    if include_timestamps:
        ts_all = pd.concat(ts_parts, ignore_index=True)
        if len(ts_all) != len(x_all):
            raise RuntimeError(
                f"Timestamp/feature misalignment: {len(ts_all)} vs {len(x_all)}."
            )
        if include_label_end:
            end_all = pd.concat(end_parts, ignore_index=True)
            if len(end_all) != len(x_all):
                raise RuntimeError(
                    f"Label-end/feature misalignment: {len(end_all)} vs {len(x_all)}."
                )
            return x_all, y_all, ts_all, end_all
        return x_all, y_all, ts_all
    return x_all, y_all


def main() -> None:
    x, y, timestamps, label_end_times = build_training_frame(
        include_timestamps=True, include_label_end=True
    )
    horizon = 1

    print("[train] Running calendar-time walk-forward validation ...")
    report = calendar_walk_forward_validate(
        x,
        y,
        timestamps,
        n_splits=5,
        embargo_bars=1,
        label_end_times=label_end_times,
        horizon=horizon,
    )
    summary = report.summary()
    if summary.get("folds", 0) == 0:
        raise RuntimeError(
            "Walk-forward validation produced zero valid folds; refusing to fit "
            "or save an unvalidated model."
        )
    training_meta = {
        "train_start": str(pd.to_datetime(timestamps).min()),
        "train_end": str(pd.to_datetime(timestamps).max()),
        "feature_columns": list(x.columns),
        "horizon_bars": horizon,
    }
    summary = {**summary, **training_meta}
    print(f"[train] Walk-forward summary: {summary}")

    print("[train] Fitting final model on all history ...")
    model = fit_final_model(x, y)

    save_model(model, summary)
    print("[train] Done.")


if __name__ == "__main__":
    main()
