"""Offline research replay from local bar and target CSVs.

This command never imports or calls Alpaca. It replays archived target weights
against local bars so a target-producing strategy can be evaluated with honest
next-open execution and explicit costs.

Run:
    python research_replay.py --bars bars.csv --targets targets.csv \
        --initial-cash 100000 --commission-bps 10 --slippage-bps 5 \
        --periods-per-year 252 --output-dir replay-output
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

import pandas as pd

from src.replay import (
    CostModel,
    SymbolRules,
    buy_and_hold_comparator,
    cash_baseline,
    replay_portfolio,
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_bars(path: Path) -> dict[str, pd.DataFrame]:
    try:
        frame = pd.read_csv(path)
    except (FileNotFoundError, pd.errors.EmptyDataError, pd.errors.ParserError, OSError) as exc:
        raise ValueError(f"Unable to read bars CSV {path}: {exc}") from exc
    required = {"timestamp", "symbol", "open", "close"}
    missing = required - set(frame.columns)
    if missing:
        raise ValueError(f"Bars CSV is missing columns: {sorted(missing)}.")
    if frame.empty:
        raise ValueError("Bars CSV is empty.")
    timestamps = pd.to_datetime(frame["timestamp"], utc=True, errors="coerce")
    if timestamps.isna().any():
        raise ValueError("Bars CSV contains invalid timestamps.")
    symbols = frame["symbol"].astype(str)
    if (symbols.str.strip() == "").any():
        raise ValueError("Bars CSV contains an empty symbol.")
    frame = frame.assign(timestamp=timestamps, symbol=symbols).sort_values(["symbol", "timestamp"])
    if "volume" not in frame.columns:
        frame["volume"] = float("nan")
    bars: dict[str, pd.DataFrame] = {}
    for symbol, group in frame.groupby("symbol", sort=True):
        if group["timestamp"].duplicated().any():
            raise ValueError(f"Bars CSV has duplicate timestamps for {symbol}.")
        bars[symbol] = group.set_index("timestamp")[["open", "close", "volume"]].copy()
    return bars


def _load_targets(path: Path) -> pd.DataFrame:
    try:
        frame = pd.read_csv(path)
    except (FileNotFoundError, pd.errors.EmptyDataError, pd.errors.ParserError, OSError) as exc:
        raise ValueError(f"Unable to read targets CSV {path}: {exc}") from exc
    if "timestamp" not in frame.columns:
        raise ValueError("Targets CSV must contain a timestamp column.")
    if frame.empty:
        raise ValueError("Targets CSV is empty.")
    timestamps = pd.to_datetime(frame["timestamp"], utc=True, errors="coerce")
    if timestamps.isna().any():
        raise ValueError("Targets CSV contains invalid timestamps.")
    if timestamps.duplicated().any():
        raise ValueError("Targets CSV contains duplicate decision timestamps. Keep decisions unique.")
    frame = frame.drop(columns=["timestamp"]).set_index(timestamps)
    if frame.columns.empty:
        raise ValueError("Targets CSV must contain at least one symbol column.")
    return frame


def _parse_allocation(value: str | None, symbols: list[str]) -> dict[str, float] | None:
    if value is None:
        return None
    allocation: dict[str, float] = {}
    for item in value.split(","):
        if not item.strip():
            continue
        if "=" not in item:
            raise ValueError(f"Invalid --allocation entry {item!r}; expected SYMBOL=WEIGHT.")
        symbol, weight = item.split("=", 1)
        symbol = symbol.strip()
        if symbol not in symbols:
            raise ValueError(f"--allocation references unknown symbol {symbol!r}.")
        try:
            allocation[symbol] = float(weight)
        except ValueError as exc:
            raise ValueError(f"Invalid allocation weight in {item!r}.") from exc
    return allocation


def _parse_symbol_commissions(value: list[str] | None) -> dict[str, float]:
    fees: dict[str, float] = {}
    for item in value or []:
        if "=" not in item:
            raise ValueError(f"Invalid --symbol-commission-bps entry {item!r}; expected SYMBOL=BPS.")
        symbol, bps = item.split("=", 1)
        symbol = symbol.strip()
        try:
            fees[symbol] = float(bps)
        except ValueError as exc:
            raise ValueError(f"Invalid commission bps in {item!r}.") from exc
    return fees


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Offline target-weight replay over local CSV bars.")
    parser.add_argument("--bars", required=True, help="Long CSV with timestamp,symbol,open,close[,volume].")
    parser.add_argument("--targets", required=True, help="CSV with timestamp plus one column per target symbol.")
    parser.add_argument("--initial-cash", type=float, required=True)
    parser.add_argument("--commission-bps", type=float, required=True)
    parser.add_argument("--slippage-bps", type=float, required=True)
    parser.add_argument("--periods-per-year", type=float, required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--min-trade-notional", type=float, default=1.0)
    parser.add_argument("--max-gross-exposure", type=float, default=1.0)
    parser.add_argument("--allocation", default=None, help="Buy-and-hold allocation, e.g. SPY=0.6,BTC/USD=0.4.")
    parser.add_argument("--symbol-commission-bps", action="append", default=[], metavar="SYMBOL=BPS")
    parser.add_argument("--whole-share-symbols", default=None, help="Comma-separated symbols requiring whole shares.")
    parser.add_argument("--skip-buy-and-hold", action="store_true", help="Do not emit the comparator results.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    bars_path = Path(args.bars)
    targets_path = Path(args.targets)
    output_dir = Path(args.output_dir)

    try:
        bars = _load_bars(bars_path)
        targets = _load_targets(targets_path)
        unknown = [column for column in targets.columns if column not in bars]
        if unknown:
            raise ValueError(f"Targets reference symbols absent from bars: {unknown}.")
        symbol_commissions = _parse_symbol_commissions(args.symbol_commission_bps)
        unknown_fee_symbols = sorted(set(symbol_commissions) - set(bars))
        if unknown_fee_symbols:
            raise ValueError(f"--symbol-commission-bps references unknown symbols: {unknown_fee_symbols}.")
        whole_share_symbols = {
            item.strip() for item in (args.whole_share_symbols or "").split(",") if item.strip()
        }
        unknown_whole_share = sorted(whole_share_symbols - set(bars))
        if unknown_whole_share:
            raise ValueError(
                f"--whole-share-symbols references unknown symbols: {unknown_whole_share}."
            )
        cost_model = CostModel(
            commission_bps=args.commission_bps,
            slippage_bps=args.slippage_bps,
            per_symbol_commission_bps=symbol_commissions,
        )
        rules = {
            symbol: SymbolRules(fractional=symbol not in whole_share_symbols)
            for symbol in bars
        }

        result = replay_portfolio(
            bars,
            targets,
            initial_cash=args.initial_cash,
            cost_model=cost_model,
            periods_per_year=args.periods_per_year,
            min_trade_notional=args.min_trade_notional,
            max_gross_exposure=args.max_gross_exposure,
            symbol_rules=rules,
        )
        index = next(iter(bars.values())).index
        for frame in bars.values():
            index = index.union(frame.index)
        index = index.sort_values()
        all_cash = cash_baseline(
            index,
            initial_cash=args.initial_cash,
            periods_per_year=args.periods_per_year,
        )
        benchmark = None
        if not args.skip_buy_and_hold:
            allocation = _parse_allocation(args.allocation, sorted(bars))
            benchmark = buy_and_hold_comparator(
                bars,
                initial_cash=args.initial_cash,
                allocation=allocation,
                cost_model=cost_model,
                periods_per_year=args.periods_per_year,
                min_trade_notional=args.min_trade_notional,
                max_gross_exposure=args.max_gross_exposure,
                symbol_rules=rules,
            )
    except (ValueError, TypeError) as exc:
        print(f"[research-replay] ABORT: {exc}", file=sys.stderr)
        return 2

    output_dir.mkdir(parents=True, exist_ok=True)
    result.trades.to_csv(output_dir / "trades.csv", index=False)
    result.orders.to_csv(output_dir / "orders.csv", index=False)
    result.equity_curve.to_csv(output_dir / "equity_curve.csv", index=False)
    if benchmark is not None:
        benchmark.trades.to_csv(output_dir / "buy_and_hold_trades.csv", index=False)
        benchmark.equity_curve.to_csv(output_dir / "buy_and_hold_equity.csv", index=False)

    metadata = {
        "inputs": {
            "bars": str(bars_path),
            "bars_sha256": _sha256(bars_path),
            "targets": str(targets_path),
            "targets_sha256": _sha256(targets_path),
            "symbols": sorted(bars),
            "whole_share_symbols": sorted(whole_share_symbols),
            "bar_start": str(index[0]),
            "bar_end": str(index[-1]),
            "bar_rows": int(sum(len(frame) for frame in bars.values())),
            "target_events": int(len(targets)),
        },
        "timing": {
            "decision": "target rows are known at their stamped timestamps",
            "execution": "first bar open strictly after the decision timestamp",
            "missing_open": "defer to the next available open; never fill at a close",
            "rebalance": "only when a new target event changes the active decision",
        },
        "costs": {
            "commission_bps": args.commission_bps,
            "slippage_bps": args.slippage_bps,
            "per_symbol_commission_bps": symbol_commissions,
            "min_trade_notional": args.min_trade_notional,
            "max_gross_exposure": args.max_gross_exposure,
            "note": "No defaults are claimed to be realistic; these values are inputs.",
        },
        "strategy_metrics": result.metrics,
        "buy_and_hold_metrics": benchmark.metrics if benchmark is not None else None,
        "all_cash_metrics": all_cash.metrics,
        "diagnostics": result.diagnostics,
        "scope": "Archived targets or a causal strategy adapter only; not a replay of the live LLM strategy.",
    }
    (output_dir / "metadata.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")

    print(f"[research-replay] trades={result.metrics['total_trades']} final_equity={result.metrics['final_equity']}")
    print(f"[research-replay] total_costs={result.metrics['total_costs']} output={output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
