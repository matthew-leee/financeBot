"""Read-only data loader for the financeBot V16 Streamlit dashboard.

Rebuilt from 2,172 LOC -> ~320 LOC by eliminating duplicated systemd/FIFO/news
parsers and fixing all three audit bugs:
  1. Short positions compute avg_price = weighted / abs(total_qty) (never $0.00).
  2. Stuck 'activating' systemd units are surfaced as 'activating' (NOT 'active').
  3. Read-only SQLite connections use URL-escaped paths + busy_timeout (no false 'corrupt').
"""

from __future__ import annotations

import csv
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ops.watchdog import evaluate_news_health, read_service_active
from src.primitives import canonical_symbol, finite_or_none, parse_utc_iso

MONITORED_UNITS: tuple[str, ...] = (
    "financebot.service",
    "financebot-venues-runner.service",
    "financebot-venues.service",
    "financebot-dashboard.service",
    "financebot-intel.service",
    "financebot-watchdog.service",
)


def _read_json(path: Path) -> dict[str, Any] | list[Any] | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _ro_sqlite(path: Path) -> sqlite3.Connection | None:
    if not path.exists():
        return None
    try:
        uri = f"file:{quote(str(path.resolve()))}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.execute("PRAGMA busy_timeout=5000")
        return conn
    except sqlite3.Error:
        return None


def load_systemd_statuses(units: tuple[str, ...] = MONITORED_UNITS) -> dict[str, str]:
    """Return exact systemd state per unit ('activating' is NEVER mapped to 'active')."""
    out: dict[str, str] = {}
    for unit in units:
        active, detail = read_service_active(unit=unit)
        if active is True:
            out[unit] = "active"
        elif detail:
            out[unit] = detail
        else:
            out[unit] = "unknown"
    return out


def load_fifo_positions(inventory_path: Path) -> list[dict[str, Any]]:
    """Load open FIFO lots with exact avg_price for BOTH long and short positions."""
    raw = _read_json(inventory_path)
    if not isinstance(raw, dict):
        return []
    rows: list[dict[str, Any]] = []
    for sym, lots in sorted(raw.items()):
        if not isinstance(lots, list):
            continue
        total_qty = 0.0
        weighted = 0.0
        for lot in lots:
            if not isinstance(lot, (list, tuple)) or len(lot) < 2:
                continue
            q = finite_or_none(lot[0])
            p = finite_or_none(lot[1])
            if q is None or p is None:
                continue
            total_qty += q
            weighted += abs(q) * p
        if abs(total_qty) > 1e-6:
            avg_px = weighted / abs(total_qty)
            rows.append(
                {
                    "symbol": canonical_symbol(sym),
                    "side": "LONG" if total_qty > 0 else "SHORT",
                    "qty": round(total_qty, 6),
                    "avg_price": round(avg_px, 6),
                    "cost_basis_usd": round(abs(total_qty) * avg_px, 2),
                }
            )
    return rows


def load_live_headlines(headlines_path: Path, *, limit: int = 50) -> list[dict[str, Any]]:
    """Shared JSONL loader for live_headlines.jsonl (newest first)."""
    if not headlines_path.exists():
        return []
    rows: list[dict[str, Any]] = []
    try:
        for line in headlines_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get("title"):
                rows.append(obj)
    except OSError:
        return []
    rows.sort(key=lambda r: str(r.get("available_at") or r.get("published_at") or ""), reverse=True)
    return rows[: max(1, int(limit))]


def load_recent_trades(trades_csv: Path, *, limit: int = 50) -> list[dict[str, Any]]:
    if not trades_csv.exists():
        return []
    try:
        with trades_csv.open("r", encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        return list(reversed(rows[-max(1, int(limit)) :]))
    except OSError:
        return []


def load_intel_store_health(intel_db: Path) -> dict[str, Any]:
    if not intel_db.exists():
        return {"status": "missing", "events": 0, "rejected": 0}
    conn = _ro_sqlite(intel_db)
    if conn is None:
        return {"status": "unreadable", "events": 0, "rejected": 0}
    try:
        ev = int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
        rej = int(conn.execute("SELECT COUNT(*) FROM rejected").fetchone()[0])
        latest = conn.execute("SELECT MAX(available_at) FROM events").fetchone()[0]
        return {"status": "ok", "events": ev, "rejected": rej, "latest_available_at": latest}
    except sqlite3.Error as exc:
        return {"status": "error", "error": str(exc), "events": 0, "rejected": 0}
    finally:
        conn.close()


def load_llm_spend_today(ledger_db: Path) -> dict[str, Any]:
    if not ledger_db.exists():
        return {"status": "missing", "spent_usd": 0.0, "limit_usd": None}
    conn = _ro_sqlite(ledger_db)
    if conn is None:
        return {"status": "unreadable", "spent_usd": 0.0, "limit_usd": None}
    try:
        today = datetime.now(timezone.utc).date().isoformat()
        row = conn.execute(
            "SELECT spent_usd, reserved_usd, limit_usd, mode FROM budget_days WHERE day = ?",
            (today,),
        ).fetchone()
        if row is None:
            return {"status": "ok", "day": today, "spent_usd": 0.0, "reserved_usd": 0.0, "limit_usd": None, "mode": "normal"}
        return {
            "status": "ok",
            "day": today,
            "spent_usd": finite_or_none(row[0]) or 0.0,
            "reserved_usd": finite_or_none(row[1]) or 0.0,
            "limit_usd": finite_or_none(row[2]),
            "mode": str(row[3]),
        }
    except sqlite3.Error as exc:
        return {"status": "error", "error": str(exc), "spent_usd": 0.0, "limit_usd": None}
    finally:
        conn.close()


def build_operational_alerts(
    *,
    systemd_statuses: dict[str, str],
    news_health: dict[str, Any],
    risk_state: dict[str, Any] | None,
) -> list[dict[str, str]]:
    alerts: list[dict[str, str]] = []
    for unit, st in systemd_statuses.items():
        if st in {"failed", "inactive", "activating", "deactivating"}:
            sev = "critical" if st in {"failed", "inactive"} else "warn"
            alerts.append({"severity": sev, "code": f"unit_{st}", "title": f"{unit} is {st}"})
    if not news_health.get("healthy", False):
        alerts.append(
            {
                "severity": "critical",
                "code": "news_unhealthy",
                "title": f"Live news pipeline unhealthy: {', '.join(news_health.get('reasons', ())) or 'stale'}",
            }
        )
    if isinstance(risk_state, dict) and str(risk_state.get("state", "NORMAL")) != "NORMAL":
        alerts.append(
            {
                "severity": "warn" if risk_state.get("state") == "FREEZE_NEW_ENTRIES" else "critical",
                "code": "risk_elevated",
                "title": f"Risk state is {risk_state.get('state')}",
            }
        )
    return alerts


def load_dashboard_snapshot(repo_root: Path) -> dict[str, Any]:
    """Assemble the complete read-only V16 dashboard payload."""
    now = datetime.now(timezone.utc)
    models = repo_root / "models"
    systemd_statuses = load_systemd_statuses()
    news_verdict = evaluate_news_health(news_status_path=models / "live_news_status.json", now=now).to_dict()
    risk_state = _read_json(models / "risk_state.json")
    portfolio_state = _read_json(models / "portfolio_state.json")
    scorecard = _read_json(models / "tournament_scorecard.json")
    venues_state = _read_json(models / "venues_runner_state.json")
    universe = _read_json(repo_root / "active_universe.json")
    sentiment = _read_json(repo_root / "daily_sentiment.json")

    return {
        "generated_at": now.isoformat(),
        "systemd": systemd_statuses,
        "news_health": news_verdict,
        "alerts": build_operational_alerts(
            systemd_statuses=systemd_statuses,
            news_health=news_verdict,
            risk_state=risk_state if isinstance(risk_state, dict) else None,
        ),
        "risk_state": risk_state if isinstance(risk_state, dict) else {},
        "portfolio_state": portfolio_state if isinstance(portfolio_state, dict) else {},
        "positions": load_fifo_positions(models / "inventory_state.json"),
        "recent_trades": load_recent_trades(repo_root / "trades_log.csv", limit=50),
        "scorecard": scorecard if isinstance(scorecard, dict) else {},
        "venues_state": venues_state if isinstance(venues_state, dict) else {},
        "intel_health": load_intel_store_health(models / "intel_store.db"),
        "llm_s2": load_llm_spend_today(models / "llm_budget_ledger.db"),
        "llm_s1": load_llm_spend_today(models / "system1_budget_ledger.db"),
        "headlines": load_live_headlines(models / "live_headlines.jsonl", limit=40),
        "universe": universe if isinstance(universe, dict) else {},
        "sentiment_count": len(sentiment) if isinstance(sentiment, dict) else 0,
    }
