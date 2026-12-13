"""24/7 live-paper tournament scorecard (SPEC-W7-06, FBOT-07).

Read-only aggregation of SQLite ledgers into a reproducible daily
tournament scorecard.  Every database is opened with
``sqlite3.connect("file:...?mode=ro", uri=True)`` so the CLI never
creates or mutates a ``.db`` file.  Missing databases report
``present=False``; corrupt databases report an explicit corrupt status
(zeros are never fabricated as if healthy).

CLI::

    python ops/offensive_tournament.py --once
    python ops/offensive_tournament.py --once --output-json card.json
    python ops/offensive_tournament.py --loop --interval-seconds 300
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping
from urllib.parse import quote

# Bootstrap repo root (same discipline as ops/final_decision.py).
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.primitives import json_dumps_strict

__all__ = [
    "LedgerStatus",
    "TournamentScorecard",
    "build_scorecard",
    "canonical_json",
    "collect_ledger",
    "discover_ledgers",
    "main",
    "render_markdown",
    "run_loop",
]

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MODELS_DIR = REPO_ROOT / "models"

# (key, filename, engine mapping)
_LEDGER_SPECS: tuple[tuple[str, str, str], ...] = (
    ("account_ledger_paper", "account_ledger.paper.db", "3"),
    ("account_ledger_live", "account_ledger.live.db", "3"),
    ("account_ledger", "account_ledger.db", "3"),
    ("scoring", "scoring.db", "1B"),
    ("positions", "positions.db", "1A"),
    ("polymarket_positions", "polymarket_positions.db", "1A"),
    ("hl_paper", "hl_paper.db", "2A"),
    ("llm_budget", "llm_budget.db", "C_intel"),
    ("system1_budget", "system1_budget.db", "C_intel"),
)


def canonical_json(payload: Any) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def _sha256(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _readonly_connect(path: Path) -> sqlite3.Connection:
    quoted = quote(str(path.resolve()))
    uri = f"file:{quoted}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=5.0)
    connection.row_factory = sqlite3.Row
    return connection


def _table_names(connection: sqlite3.Connection) -> list[str]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()
    return sorted(str(row[0]) for row in rows)


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@dataclass(frozen=True)
class LedgerStatus:
    """One ledger read; ``status`` is ok | missing | corrupt."""

    key: str
    path: str
    present: bool
    status: str
    table_counts: Mapping[str, int] = field(default_factory=dict)
    error: str | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "table_counts", MappingProxyType(dict(self.table_counts)))
        object.__setattr__(self, "extra", MappingProxyType(dict(self.extra)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "path": self.path,
            "present": self.present,
            "status": self.status,
            "table_counts": dict(self.table_counts),
            "error": self.error,
            "extra": dict(self.extra),
        }


def _has_ledger_rows(path: Path) -> bool:
    """Read-only check whether an account ledger has any activities/transactions."""
    if not path.is_file():
        return False
    try:
        conn = _readonly_connect(path)
    except sqlite3.Error:
        return False
    try:
        for table in ("transactions", "activities"):
            try:
                row = conn.execute(
                    f"SELECT COUNT(*) FROM {_quote_ident(table)}"
                ).fetchone()
                if row is not None and int(row[0]) > 0:
                    return True
            except sqlite3.Error:
                continue
        return False
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def discover_ledgers(
    models_dir: Path | str = DEFAULT_MODELS_DIR,
    *,
    paper_mode: bool | None = None,
) -> list[tuple[str, Path]]:
    """Map ledger keys to candidate paths (stable order, SPEC-W7-06j).

    Prefers live canonical filenames (`llm_budget_ledger.db`,
    `system1_budget_ledger.db`, populated scoped `account_ledger.paper-*.db`)
    while preserving legacy filename fallbacks (`llm_budget.db`,
    `system1_budget.db`, `account_ledger.paper.db`) for existing fixtures.

    In paper mode, uncreated live/legacy DBs (`account_ledger.live.db`,
    unscoped `account_ledger.db`, retired `positions.db`) are omitted unless
    those files already exist on disk, preventing chronic `ledgers_missing`
    noise on live paper nodes.
    """
    if paper_mode is None:
        try:
            import config as _config

            paper_mode = bool(getattr(_config, "PAPER", True))
        except Exception:
            paper_mode = True
    models = Path(models_dir)
    resolved: list[tuple[str, Path]] = []
    for key, filename, _ in _LEDGER_SPECS:
        default_path = models / filename
        chosen = default_path
        if key == "account_ledger_live":
            if paper_mode and not default_path.is_file():
                continue
        elif key in ("account_ledger", "positions"):
            if not default_path.is_file():
                continue
        elif key == "llm_budget":
            preferred = models / "llm_budget_ledger.db"
            if preferred.is_file():
                chosen = preferred
        elif key == "system1_budget":
            preferred = models / "system1_budget_ledger.db"
            if preferred.is_file():
                chosen = preferred
        elif key == "account_ledger_paper":
            if not _has_ledger_rows(default_path):
                scoped = sorted(models.glob("account_ledger.paper-*.db"))
                populated = [p for p in scoped if _has_ledger_rows(p)]
                if populated:
                    chosen = populated[-1]
                elif not default_path.is_file() and scoped:
                    chosen = scoped[-1]
        resolved.append((key, chosen))
    return resolved


def collect_ledger(key: str, path: Path | str) -> LedgerStatus:
    """Read one ledger read-only; never creates or mutates the file."""
    location = Path(path)
    if not location.is_file():
        return LedgerStatus(
            key=key,
            path=str(location),
            present=False,
            status="missing",
            table_counts={},
            error=None,
            extra={"observations": 0},
        )
    try:
        connection = _readonly_connect(location)
    except sqlite3.Error as exc:
        return LedgerStatus(
            key=key,
            path=str(location),
            present=True,
            status="corrupt",
            table_counts={},
            error=f"sqlite open failed: {type(exc).__name__}: {exc}",
            extra={"observations": 0},
        )
    try:
        try:
            tables = _table_names(connection)
        except sqlite3.Error as exc:
            return LedgerStatus(
                key=key,
                path=str(location),
                present=True,
                status="corrupt",
                table_counts={},
                error=f"sqlite read failed: {type(exc).__name__}: {exc}",
                extra={"observations": 0},
            )
        counts: dict[str, int] = {}
        extra: dict[str, Any] = {"observations": 0}
        for table in tables:
            try:
                row = connection.execute(
                    f"SELECT COUNT(*) FROM {_quote_ident(table)}"
                ).fetchone()
                counts[table] = int(row[0]) if row is not None else 0
            except sqlite3.Error as exc:
                return LedgerStatus(
                    key=key,
                    path=str(location),
                    present=True,
                    status="corrupt",
                    table_counts=counts,
                    error=f"count failed for {table!r}: {type(exc).__name__}",
                    extra={"observations": 0},
                )
        extra["observations"] = sum(counts.values())
        # Targeted aggregates (best-effort; missing columns keep empty extra).
        if "scores" in tables and counts.get("scores", 0) > 0:
            try:
                agg = connection.execute(
                    "SELECT COUNT(*), COALESCE(SUM(paper_pnl),0.0), "
                    "COALESCE(AVG(brier_model),0.0), COALESCE(AVG(brier_market),0.0), "
                    "COALESCE(SUM(intel_cost),0.0) "
                    "FROM scores"
                ).fetchone()
                if agg is not None:
                    avg_model = float(agg[2])
                    avg_market = float(agg[3])
                    portfolio_bss = (
                        0.0 if avg_market == 0.0 else 1.0 - (avg_model / avg_market)
                    )
                    extra["scores_count"] = int(agg[0])
                    extra["scores_sum_pnl"] = float(agg[1])
                    extra["scores_avg_brier_model"] = avg_model
                    extra["scores_avg_brier_market"] = avg_market
                    extra["scores_avg_brier_skill"] = portfolio_bss
                    extra["scores_sum_intel_cost"] = float(agg[4])
            except sqlite3.Error:
                pass
        if "hl_positions" in tables:
            try:
                rows = connection.execute(
                    "SELECT sleeve, status, COUNT(*) FROM hl_positions "
                    "GROUP BY sleeve, status ORDER BY sleeve, status"
                ).fetchall()
                breakdown: dict[str, int] = {}
                for sleeve, status, count in rows:
                    breakdown[f"{sleeve}:{status}"] = int(count)
                extra["hl_positions_breakdown"] = breakdown
            except sqlite3.Error:
                pass
        if "hl_sleeve_state" in tables:
            try:
                rows = connection.execute(
                    "SELECT sleeve, realized_pnl_usd, fees_usd, funding_usd, "
                    "round_trips FROM hl_sleeve_state ORDER BY sleeve"
                ).fetchall()
                sleeves: dict[str, Any] = {}
                for sleeve, pnl, fees, funding, trips in rows:
                    sleeves[str(sleeve)] = {
                        "realized_pnl_usd": float(pnl or 0.0),
                        "fees_usd": float(fees or 0.0),
                        "funding_usd": float(funding or 0.0),
                        "round_trips": int(trips or 0),
                    }
                if sleeves:
                    extra["hl_sleeves"] = sleeves
            except sqlite3.Error:
                pass
        if "transactions" in tables and counts.get("transactions", 0) > 0:
            try:
                agg = connection.execute(
                    "SELECT COUNT(*) FROM transactions"
                ).fetchone()
                if agg is not None:
                    extra["transactions_count"] = int(agg[0])
            except sqlite3.Error:
                pass
        # AI budget: parse TEXT money columns defensively.
        c_intel = 0.0
        c_intel_known = False
        # INV-34: Prefer authoritative `budget_days.spent_usd`; only fall back to
        # `reservations.cost_usd` when `budget_days` is absent (never sum BOTH tables!).
        if "budget_days" in tables:
            try:
                cols = [
                    str(r[1])
                    for r in connection.execute("PRAGMA table_info(budget_days)").fetchall()
                ]
            except sqlite3.Error:
                cols = []
            if "spent_usd" in cols:
                try:
                    if "day" in cols and "limit_usd" in cols:
                        rows = connection.execute(
                            "SELECT day, spent_usd, limit_usd FROM budget_days ORDER BY day ASC"
                        ).fetchall()
                        for day_val, amount, limit_val in rows:
                            try:
                                amt = float(str(amount))
                                c_intel += amt
                                c_intel_known = True
                                extra["latest_budget_day"] = str(day_val)
                                extra["latest_day_spent_usd"] = amt
                            except (TypeError, ValueError):
                                pass
                            try:
                                if limit_val is not None:
                                    extra["daily_limit_usd"] = float(str(limit_val))
                            except (TypeError, ValueError):
                                pass
                    else:
                        rows = connection.execute("SELECT spent_usd FROM budget_days").fetchall()
                        for (amount,) in rows:
                            try:
                                c_intel += float(str(amount))
                                c_intel_known = True
                            except (TypeError, ValueError):
                                pass
                except sqlite3.Error:
                    pass
        if not c_intel_known and "reservations" in tables:
            try:
                cols = [
                    str(r[1])
                    for r in connection.execute("PRAGMA table_info(reservations)").fetchall()
                ]
            except sqlite3.Error:
                cols = []
            if "cost_usd" in cols:
                try:
                    rows = connection.execute("SELECT cost_usd FROM reservations").fetchall()
                    for (amount,) in rows:
                        if amount is None:
                            continue
                        try:
                            c_intel += float(str(amount))
                            c_intel_known = True
                        except (TypeError, ValueError):
                            pass
                except sqlite3.Error:
                    pass
        if c_intel_known:
            extra["c_intel_usd"] = c_intel
        return LedgerStatus(
            key=key,
            path=str(location),
            present=True,
            status="ok",
            table_counts=counts,
            error=None,
            extra=extra,
        )
    finally:
        try:
            connection.close()
        except sqlite3.Error:
            pass


@dataclass(frozen=True)
class TournamentScorecard:
    """Deterministic daily scorecard + canonical hash (excludes generated_at)."""

    ledgers: tuple[LedgerStatus, ...] = ()
    generated_at: str = ""
    scorecard_sha256: str = ""

    def _stable_payload(self) -> dict[str, Any]:
        return {
            "ledgers": [ledger.to_dict() for ledger in self.ledgers],
            "c_intel_usd": self.c_intel_usd,
            "engines": self.engines,
        }

    @property
    def c_intel_usd(self) -> float:
        total = 0.0
        for ledger in self.ledgers:
            value = ledger.extra.get("c_intel_usd")
            if value is not None:
                try:
                    total += float(value)
                except (TypeError, ValueError):
                    pass
        return total

    @property
    def engines(self) -> dict[str, Any]:
        def observations(key: str) -> int:
            for ledger in self.ledgers:
                if ledger.key == key:
                    if ledger.status != "ok":
                        return 0
                    value = ledger.extra.get("observations", 0)
                    return int(value) if isinstance(value, (int, float)) else 0
            return 0

        def status(key: str) -> str:
            for ledger in self.ledgers:
                if ledger.key == key:
                    return ledger.status
            return "missing"

        hl_breakdown: dict[str, int] = {}
        hl_2a_pnl = 0.0
        hl_2b_pnl = 0.0
        for ledger in self.ledgers:
            if ledger.key == "hl_paper" and ledger.status == "ok":
                breakdown = ledger.extra.get("hl_positions_breakdown")
                if isinstance(breakdown, Mapping):
                    hl_breakdown = dict(breakdown)
                sleeves = ledger.extra.get("hl_sleeves")
                if isinstance(sleeves, Mapping):
                    s2a = sleeves.get("2A")
                    if isinstance(s2a, Mapping):
                        hl_2a_pnl = float(s2a.get("realized_pnl_usd", 0.0) or 0.0)
                    s2b = sleeves.get("2B")
                    if isinstance(s2b, Mapping):
                        hl_2b_pnl = float(s2b.get("realized_pnl_usd", 0.0) or 0.0)
        return {
            "1A": {
                "observations": observations("polymarket_positions")
                or observations("positions"),
                "status": status("polymarket_positions"),
            },
            "1B": {
                "observations": observations("scoring"),
                "status": status("scoring"),
            },
            "2A": {
                "observations": hl_breakdown.get("2A:CLOSED", 0)
                + hl_breakdown.get("2A:OPEN", 0),
                "status": status("hl_paper"),
                "realized_pnl_usd": hl_2a_pnl,
            },
            "2B": {
                "observations": hl_breakdown.get("2B:CLOSED", 0)
                + hl_breakdown.get("2B:OPEN", 0),
                "status": status("hl_paper"),
                "realized_pnl_usd": hl_2b_pnl,
            },
            "3": {
                "observations": observations("account_ledger_paper")
                or observations("account_ledger_live")
                or observations("account_ledger"),
                "status": status("account_ledger_paper"),
            },
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "ledgers": [ledger.to_dict() for ledger in self.ledgers],
            "engines": self.engines,
            "c_intel_usd": self.c_intel_usd,
            "generated_at": self.generated_at,
            "scorecard_sha256": self.scorecard_sha256,
        }

    def compute_hash(self) -> str:
        return _sha256(self._stable_payload())


def build_scorecard(
    models_dir: Path | str = DEFAULT_MODELS_DIR,
    *,
    now: datetime | None = None,
) -> TournamentScorecard:
    """Build one read-only scorecard snapshot."""
    moment = now or datetime.now(timezone.utc).replace(microsecond=0)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    ledgers = tuple(
        collect_ledger(key, path) for key, path in discover_ledgers(models_dir)
    )
    draft = TournamentScorecard(
        ledgers=ledgers, generated_at=moment.isoformat(), scorecard_sha256=""
    )
    digest = draft.compute_hash()
    return TournamentScorecard(
        ledgers=ledgers, generated_at=moment.isoformat(), scorecard_sha256=digest
    )


def render_markdown(scorecard: TournamentScorecard) -> str:
    lines = [
        "# Offensive Tournament Scorecard",
        "",
        f"- generated_at: `{scorecard.generated_at}`",
        f"- scorecard_sha256: `{scorecard.scorecard_sha256}`",
        f"- c_intel_usd: `{scorecard.c_intel_usd}`",
        "",
        "## Ledgers",
        "",
        "| Ledger | Present | Status | Observations |",
        "| --- | --- | --- | --- |",
    ]
    for ledger in scorecard.ledgers:
        observations = ledger.extra.get("observations", 0)
        lines.append(
            f"| {ledger.key} | {ledger.present} | {ledger.status} | {observations} |"
        )
    lines.extend(["", "## Engines", "", "| Engine | Observations | Status |", "| --- | --- | --- |"])
    for engine, info in sorted(scorecard.engines.items()):
        if isinstance(info, Mapping):
            lines.append(
                f"| {engine} | {info.get('observations', 0)} | {info.get('status', '')} |"
            )
    lines.append("")
    return "\n".join(lines)


def _loop_once(models_dir: Path | str, *, now: datetime | None = None) -> TournamentScorecard:
    scorecard = build_scorecard(models_dir, now=now)
    print(
        f"[telemetry] venues_tournament scorecard_sha256={scorecard.scorecard_sha256} "
        f"c_intel_usd={scorecard.c_intel_usd:.6f} "
        f"ledgers_ok={sum(1 for l in scorecard.ledgers if l.status == 'ok')} "
        f"ledgers_missing={sum(1 for l in scorecard.ledgers if l.status == 'missing')} "
        f"ledgers_corrupt={sum(1 for l in scorecard.ledgers if l.status == 'corrupt')}",
        flush=True,
    )
    return scorecard


def run_loop(
    models_dir: Path | str,
    *,
    interval_seconds: float,
    output_json: str | None = None,
) -> int:
    """Run the tournament loop until SIGTERM/SIGINT; returns 0."""
    interval = max(1.0, float(interval_seconds))
    stop = {"requested": False}

    def _request_stop(_signum: int, _frame: Any) -> None:
        stop["requested"] = True

    previous_term = signal.getsignal(signal.SIGTERM)
    previous_int = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    try:
        while not stop["requested"]:
            scorecard = _loop_once(models_dir)
            if output_json:
                Path(output_json).write_text(
                    json_dumps_strict(scorecard.to_dict(), indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
            deadline = time.monotonic() + interval
            while not stop["requested"] and time.monotonic() < deadline:
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
    finally:
        signal.signal(signal.SIGTERM, previous_term)
        signal.signal(signal.SIGINT, previous_int)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only multi-venue paper tournament scorecard "
            "(SPEC-W7-06). Never creates or mutates SQLite ledgers."
        )
    )
    parser.add_argument("--once", action="store_true", help="Run one snapshot cycle.")
    parser.add_argument("--loop", action="store_true", help="Run until SIGTERM/SIGINT.")
    parser.add_argument(
        "--interval-seconds",
        type=float,
        default=300.0,
        help="Loop interval in seconds (default 300).",
    )
    parser.add_argument("--models-dir", default=str(DEFAULT_MODELS_DIR))
    parser.add_argument("--output-json", default=None)
    parser.add_argument("--output-md", default=None)
    parser.add_argument("--format", choices=("json", "markdown"), default="json")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.loop:
        return run_loop(
            args.models_dir,
            interval_seconds=args.interval_seconds,
            output_json=args.output_json,
        )
    scorecard = build_scorecard(args.models_dir)
    if args.output_json:
        Path(args.output_json).write_text(
            json_dumps_strict(scorecard.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    if args.output_md:
        Path(args.output_md).write_text(render_markdown(scorecard), encoding="utf-8")
    if args.format == "markdown":
        print(render_markdown(scorecard), end="")
    else:
        print(json_dumps_strict(scorecard.to_dict(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
