"""Offline research replay from local bar and target CSVs.

This command never imports or calls Alpaca. It replays archived target weights
against local bars so a target-producing strategy can be evaluated with honest
next-open execution and explicit costs.

Cost honesty (SPEC-W2-07):

* every cost input is recorded in ``metadata.json`` (plus the live rate-guard
  thresholds that were in force, SPEC-W2-03 I5);
* a cost model can be supplied as flags or as a JSON file/object
  (``--cost-model``);
* an ALL-ZERO cost model is REFUSED unless ``--allow-zero-costs`` is passed
  explicitly, and a run that opts in is stamped ``evidence_valid=false`` -- no
  research output may accidentally claim free trading.

Run:
    python research_replay.py --bars bars.csv --targets targets.csv \
        --initial-cash 100000 --spread-bps 4 --commission-bps 0 \
        --slippage-bps 2 --periods-per-year 252 --output-dir replay-output
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

import config
import pandas as pd

from src.rate_guard import rate_guard_thresholds_dict
from src.replay import (
    CostModel,
    SymbolRules,
    buy_and_hold_comparator,
    cash_baseline,
    replay_portfolio,
)

# CostModel fields a --cost-model document may set. Anything else is a typo and
# is rejected instead of silently ignored.
_COST_MODEL_FIELDS: tuple[str, ...] = (
    "spread_bps",
    "commission_bps",
    "slippage_bps",
    "venue_fee_bps",
    "ai_cost_per_decision_usd",
    "borrow_bps_per_day",
    "per_symbol_commission_bps",
    "allow_zero_costs",
    "safety_margin_bps",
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


def _load_cost_model_document(value: str | None) -> dict:
    """Parse ``--cost-model``: inline JSON, or a path to a JSON document."""
    if value is None or not str(value).strip():
        return {}
    raw = str(value).strip()
    text = raw
    if not raw.startswith("{"):
        path = Path(raw)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"Unable to read --cost-model document {raw}: {exc}") from exc
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"--cost-model is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise ValueError("--cost-model must be a JSON object of CostModel fields.")
    unknown = sorted(set(document) - set(_COST_MODEL_FIELDS))
    if unknown:
        raise ValueError(
            f"--cost-model contains unknown fields: {unknown}; allowed: "
            f"{list(_COST_MODEL_FIELDS)}"
        )
    return dict(document)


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
    # Every cost flag is OPTIONAL: omitted values fall back to the JSON cost
    # document and then to the single source of truth in ``config.py``.
    parser.add_argument(
        "--commission-bps", type=float, default=None, help="Per-side commission in bps."
    )
    parser.add_argument(
        "--slippage-bps", type=float, default=None, help="Per-side slippage in bps."
    )
    parser.add_argument(
        "--spread-bps", type=float, default=None, help="Full quoted spread in bps."
    )
    parser.add_argument(
        "--venue-fee-bps", type=float, default=None, help="Per-side venue fee in bps."
    )
    parser.add_argument(
        "--ai-cost-per-decision-usd",
        type=float,
        default=None,
        help="Fixed AI/LLM spend per decision (not per fill), in USD.",
    )
    parser.add_argument(
        "--allow-zero-costs",
        action="store_true",
        help=(
            "Explicitly permit an all-zero cost model. The report is then "
            "stamped evidence_valid=false (SPEC-W2-07 I1)."
        ),
    )
    parser.add_argument(
        "--cost-model",
        default=None,
        metavar="JSON_OR_PATH",
        help=(
            "CostModel as inline JSON or a path to a JSON document. Keys: "
            + ", ".join(_COST_MODEL_FIELDS)
        ),
    )
    parser.add_argument("--periods-per-year", type=float, required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--min-trade-notional", type=float, default=1.0)
    parser.add_argument("--max-gross-exposure", type=float, default=1.0)
    parser.add_argument("--allocation", default=None, help="Buy-and-hold allocation, e.g. SPY=0.6,BTC/USD=0.4.")
    parser.add_argument("--symbol-commission-bps", action="append", default=[], metavar="SYMBOL=BPS")
    parser.add_argument("--whole-share-symbols", default=None, help="Comma-separated symbols requiring whole shares.")
    parser.add_argument("--skip-buy-and-hold", action="store_true", help="Do not emit the comparator results.")
    return parser


def _build_cost_model(args: argparse.Namespace, symbol_commissions: dict[str, float]) -> CostModel:
    """Assemble the CostModel: JSON document -> CLI flags -> config defaults."""
    document = _load_cost_model_document(args.cost_model)
    fields: dict = {
        "spread_bps": document.get("spread_bps", config.DEFAULT_SPREAD_BPS),
        "commission_bps": document.get("commission_bps", config.EQUITY_COMMISSION_BPS),
        "slippage_bps": document.get("slippage_bps", config.SLIPPAGE_MIN_BPS),
        "venue_fee_bps": document.get("venue_fee_bps", config.DEFAULT_VENUE_FEE_BPS),
        "ai_cost_per_decision_usd": document.get(
            "ai_cost_per_decision_usd", config.AI_COST_PER_DECISION_USD
        ),
        "borrow_bps_per_day": document.get("borrow_bps_per_day", 0.0),
        "safety_margin_bps": document.get("safety_margin_bps", 0.0),
        "per_symbol_commission_bps": document.get("per_symbol_commission_bps", {}),
        "allow_zero_costs": bool(document.get("allow_zero_costs", False))
        or bool(args.allow_zero_costs),
    }
    for name in (
        "spread_bps",
        "commission_bps",
        "slippage_bps",
        "venue_fee_bps",
        "ai_cost_per_decision_usd",
    ):
        override = getattr(args, name)
        if override is not None:
            fields[name] = float(override)
    if symbol_commissions:
        merged = dict(fields["per_symbol_commission_bps"])
        merged.update(symbol_commissions)
        fields["per_symbol_commission_bps"] = merged
    all_zero = not any(
        (
            fields["spread_bps"],
            fields["commission_bps"],
            fields["slippage_bps"],
            fields["venue_fee_bps"],
            fields["ai_cost_per_decision_usd"],
            fields["borrow_bps_per_day"],
            fields["safety_margin_bps"],
            *dict(fields["per_symbol_commission_bps"]).values(),
        )
    )
    if all_zero and not fields["allow_zero_costs"]:
        raise ValueError(
            "refusing to run with an ALL-ZERO cost model; pass explicit "
            "--spread-bps/--commission-bps/--slippage-bps (or --cost-model), "
            "or opt in with --allow-zero-costs (the report is then marked "
            "evidence_valid=false)"
        )
    return CostModel(**fields)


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
        cost_model = _build_cost_model(args, symbol_commissions)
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
        # Cost-validity veto. It runs AFTER the replay so a genuine input error
        # (bad target, unknown symbol, duplicate decision) is still reported as
        # such instead of being masked by the cost check. Nothing has been
        # written yet, so an all-zero run produces no artifacts.
        if cost_model.is_zero_cost and not cost_model.allow_zero_costs:
            raise ValueError(
                "refusing to run with an ALL-ZERO cost model; pass explicit "
                "--spread-bps/--commission-bps/--slippage-bps (or --cost-model) "
                "or opt in with --allow-zero-costs (report marked evidence_valid=false)"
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
            # Full additive cost inputs (SPEC-W2-07): no report may hide one.
            **cost_model.cost_inputs(),
            "per_symbol_commission_bps": symbol_commissions
            or cost_model.cost_inputs()["per_symbol_commission_bps"],
            "min_trade_notional": args.min_trade_notional,
            "max_gross_exposure": args.max_gross_exposure,
            "note": "No defaults are claimed to be realistic; these values are inputs.",
        },
        # SPEC-W2-07 I1: any run that needed the zero-cost opt-in is not
        # evidence, even if some component happens to be non-zero (the flag is
        # itself the tell that the run is a fixture, not a measurement).
        "evidence_valid": bool(cost_model.evidence_valid and not args.allow_zero_costs),
        "rate_guard_thresholds": rate_guard_thresholds_dict(),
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
