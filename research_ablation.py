"""Four-way paired ablation CLI (SPEC-W2-08 / FBOT-07).

Run the offline fixture (no network, no vendor files, no Alpaca):

    .venv/bin/python research_ablation.py \
        --variants V0,V1,V2 --window 2024-01-01:2025-12-31

The CLI writes ``artifacts/ablation/<YYYYMMDD-HHMMSS>/report.{json,md}`` and
refreshes ``artifacts/ablation/latest/`` so the deploy gate can point at a stable
path. Reports are generated evidence and the directory is gitignored
(SPEC-W2-08 I5).

External long-CSV bars may be supplied with ``--bars``; without it the
deterministic synthetic fixture in :mod:`src.ablation` is used.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

import config
from src.ablation import (
    AblationError,
    DEFAULT_SEED,
    DEFAULT_WINDOW,
    Fixture,
    build_fixture,
    parse_window,
    run_ablation,
    write_report,
)


def _load_bars_csv(path: Path) -> dict[str, pd.DataFrame]:
    """Load a long bars CSV (timestamp,symbol,open,close[,volume])."""
    try:
        frame = pd.read_csv(path)
    except (FileNotFoundError, pd.errors.EmptyDataError, pd.errors.ParserError, OSError) as exc:
        raise AblationError(f"unable to read bars CSV {path}: {exc}") from exc
    required = {"timestamp", "symbol", "open", "close"}
    missing = required - set(frame.columns)
    if missing:
        raise AblationError(f"bars CSV is missing columns: {sorted(missing)}.")
    if frame.empty:
        raise AblationError("bars CSV is empty.")
    timestamps = pd.to_datetime(frame["timestamp"], utc=True, errors="coerce")
    if timestamps.isna().any():
        raise AblationError("bars CSV contains invalid timestamps.")
    symbols = frame["symbol"].astype(str)
    if (symbols.str.strip() == "").any():
        raise AblationError("bars CSV contains an empty symbol.")
    frame = frame.assign(timestamp=timestamps, symbol=symbols)
    if "volume" not in frame.columns:
        frame["volume"] = float("nan")
    bars: dict[str, pd.DataFrame] = {}
    for symbol, group in frame.groupby("symbol", sort=True):
        if group["timestamp"].duplicated().any():
            raise AblationError(f"bars CSV has duplicate timestamps for {symbol}.")
        ordered = group.sort_values("timestamp").set_index("timestamp")
        bars[str(symbol)] = ordered[["open", "close", "volume"]].astype(float)
    return bars


def _external_fixture(
    bars_path: Path,
    *,
    window: tuple[str, str],
    symbols: list[str] | None,
    seed: int,
) -> Fixture:
    bars = _load_bars_csv(bars_path)
    requested = tuple(symbols) if symbols else tuple(sorted(bars))
    missing = tuple(symbol for symbol in requested if symbol not in bars)
    provided = {symbol: frame for symbol, frame in bars.items() if symbol in requested}
    if not provided:
        raise AblationError(
            "external bars contain none of the requested symbols: "
            f"requested={list(requested)} available={sorted(bars)}"
        )
    return Fixture(
        bars=provided,
        requested_symbols=requested,
        symbols=tuple(sorted(provided)),
        missing_symbols=missing,
        delisted_symbols=(),
        macro_records=(),
        macro={},
        window=window,
        seed=int(seed),
        source="external_bars_csv",
        notes=(
            f"External long-CSV panel loaded from {bars_path}; no synthetic fixture.",
            "No macro fixture is available for an external panel, so the real "
            "rate guard fails CLOSED (duration/credit targets blocked in V1/V2).",
        ),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="FBOT-07 four-way paired ablation over causal replay.",
    )
    parser.add_argument(
        "--variants",
        default="V0,V1,V2",
        help="Comma list of V0,V1,V2,V3 (V3 is always recorded unavailable).",
    )
    parser.add_argument(
        "--window",
        default=f"{DEFAULT_WINDOW[0]}:{DEFAULT_WINDOW[1]}",
        help="Inclusive START:END trading window.",
    )
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument(
        "--bootstrap-resamples",
        type=int,
        default=config.ABLATION_BOOTSTRAP_RESAMPLES,
    )
    parser.add_argument(
        "--bootstrap-block-days",
        type=int,
        default=config.ABLATION_BOOTSTRAP_BLOCK_DAYS,
    )
    parser.add_argument(
        "--min-trades",
        type=int,
        default=config.MIN_TRADES_FOR_CLAIM,
    )
    parser.add_argument("--initial-cash", type=float, default=100_000.0)
    parser.add_argument(
        "--output-root",
        default=config.ABLATION_ARTIFACTS_DIR,
        help="Must resolve inside config.ABLATION_ARTIFACTS_DIR (default artifacts/ablation).",
    )
    parser.add_argument(
        "--bars",
        default=None,
        help="Optional long CSV (timestamp,symbol,open,close[,volume]); omit for the deterministic fixture.",
    )
    parser.add_argument(
        "--symbols",
        default=None,
        help="Optional comma list of symbols to include (missing symbols are reported).",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Repository root used for git provenance and Wave 3-5 artifact discovery.",
    )
    return parser


def _validate_output_root(candidate: Path) -> Path:
    """Enforce SPEC-W2-08 I5: no report writes outside artifacts/ablation."""
    allowed = Path(config.ABLATION_ARTIFACTS_DIR).resolve()
    resolved = candidate.resolve()
    if resolved != allowed and allowed not in resolved.parents:
        raise AblationError(
            f"--output-root {resolved} is outside {allowed}; SPEC-W2-08 I5 forbids "
            "writing ablation reports outside artifacts/ablation/."
        )
    return resolved


def _parse_symbols(value: str | None) -> list[str] | None:
    if value is None:
        return None
    symbols = [part.strip() for part in value.split(",") if part.strip()]
    return symbols or None


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        window = parse_window(args.window)
        output_root = _validate_output_root(Path(args.output_root))
        repo_root = Path(args.repo_root).resolve() if args.repo_root else None
        symbols = _parse_symbols(args.symbols)
        if args.bars:
            fixture = _external_fixture(
                Path(args.bars),
                window=window,
                symbols=symbols,
                seed=args.seed,
            )
        else:
            fixture = build_fixture(window=window, symbols=symbols, seed=args.seed)
        report = run_ablation(
            variants=args.variants,
            window=window,
            symbols=symbols,
            seed=args.seed,
            fixture=fixture,
            repo_root=repo_root or Path(__file__).resolve().parent,
            initial_cash=args.initial_cash,
            min_trades=args.min_trades,
            bootstrap_resamples=args.bootstrap_resamples,
            bootstrap_block_days=args.bootstrap_block_days,
        )
        paths = write_report(
            report,
            output_root,
            timestamp=str(report.get("run_id")),
        )
    except (AblationError, ValueError, TypeError, OSError) as exc:
        print(f"[ablation] ABORT: {exc}", file=sys.stderr)
        return 2

    for variant_id in ("V0", "V1", "V2", "V3"):
        entry = report.get("variants", {}).get(variant_id, {})
        status = entry.get("status")
        metrics = entry.get("metrics") or {}
        if status == "unavailable":
            print(f"[ablation] {variant_id} unavailable: {entry.get('reason', '')}")
        elif status == "ok":
            print(
                f"[ablation] {variant_id} trades={metrics.get('trade_count')} "
                f"net_expectancy_bps={metrics.get('net_expectancy_bps')} "
                f"ci95=[{metrics.get('bootstrap_ci_95', {}).get('ci_95_low')}, "
                f"{metrics.get('bootstrap_ci_95', {}).get('ci_95_high')}]"
            )
        else:
            print(f"[ablation] {variant_id} status={status}")
    for label in ("V1_vs_V0", "V2_vs_V1", "V3_vs_V2"):
        entry = report.get("paired_comparisons", {}).get(label, {})
        print(
            f"[ablation] {label} available={entry.get('available')} "
            f"delta_bps={entry.get('paired_delta_bps')} "
            f"ci95=[{entry.get('ci_95_low')}, {entry.get('ci_95_high')}] "
            f"prob_positive={entry.get('p_value_or_prob_positive')} "
            f"significant={entry.get('significant')}"
        )
    provenance = report.get("production_provenance") or {}
    for variant_id in ("V0", "V1", "V2"):
        entry = provenance.get(variant_id)
        if not entry:
            continue
        print(
            f"[ablation] {variant_id} production calls: "
            f"strategist={entry.get('strategist_generate_allocation_calls')} "
            f"rate_guard={entry.get('evaluate_rate_guard_calls')} "
            f"net_edge={entry.get('evaluate_net_edge_calls')} "
            f"(blocked={entry.get('evaluate_net_edge_blocked')}) "
            f"sweep={entry.get('plan_sweep_calls')} "
            f"hedge_selector={entry.get('select_hedge_asset_calls')}"
        )
    invariants = report.get("paired_invariants") or {}
    print(
        "[ablation] paired invariants: "
        + ", ".join(f"{key}={value}" for key, value in invariants.items())
    )
    print(f"[ablation] report={paths['report_md']}")
    print(f"[ablation] latest={paths.get('latest_json')}")
    # SPEC-W2-09 I5: a report generated from a dirty tree is NOT deployable
    # evidence (it cannot be attributed to the recorded commit). Generating it
    # is still useful -- the audit needs to see the numbers -- so this is a loud
    # warning, not a failure. Re-run on the clean committed candidate before
    # `ops/deploy_gate.py` will allow a deploy.
    if report.get("git_dirty") is not False:
        print(
            "[ablation] WARNING: git_dirty="
            f"{report.get('git_dirty')!r} at commit {report.get('git_commit')}. "
            "This report is NOT deployable evidence: ops/deploy_gate.py blocks a "
            "report whose git_dirty is not False. Commit the candidate and re-run "
            "research_ablation.py on the clean tree for the deployable artifact.",
            file=sys.stderr,
        )
    print(
        "[ablation] what remains unproven: "
        + " | ".join(report.get("what_remains_unproven", [])[:2])
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
