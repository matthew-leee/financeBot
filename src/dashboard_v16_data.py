"""Read-only data loader for the financeBot Apex Command Center.

Strictly read-only (ProtectSystem=strict safe), URI-escaped SQLite reads,
zero NaN/Inf leaks, accurate production v1 LLM schema, and honest oneshot
systemd timer health (no false red alerts when timers finish Result=success).
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ops.watchdog import evaluate_news_health
from src.primitives import canonical_symbol, finite_or_none

DAEMON_UNITS: tuple[str, ...] = (
    "financebot.service",
    "financebot-venues-runner.service",
    "financebot-venues.service",
    "financebot-dashboard.service",
)
ONESHOT_UNITS: tuple[str, ...] = (
    "financebot-intel.service",
    "financebot-watchdog.service",
)
MONITORED_UNITS: tuple[str, ...] = DAEMON_UNITS + ONESHOT_UNITS


def _read_json(path: Path) -> Any:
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
        conn = sqlite3.connect(f"file:{quote(str(path.resolve()))}?mode=ro", uri=True, timeout=5.0)
        conn.execute("PRAGMA busy_timeout=5000")
        return conn
    except sqlite3.Error:
        return None


def _unit_info(unit: str) -> dict[str, Any]:
    is_oneshot = unit in ONESHOT_UNITS
    try:
        out = subprocess.check_output(
            ["systemctl", "show", "-p", "ActiveState,SubState,Result", unit],
            text=True,
            timeout=3.0,
            stderr=subprocess.DEVNULL,
        )
        props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        active = props.get("ActiveState", "unknown")
        sub = props.get("SubState", "unknown")
        res = props.get("Result", "unknown")
        if is_oneshot:
            healthy = (active == "active") or (active == "inactive" and res == "success")
            state = "ok (timer)" if (active == "inactive" and res == "success") else active
        else:
            healthy = active == "active"
            state = active
        return {"unit": unit, "kind": "timer" if is_oneshot else "daemon", "state": state, "sub": sub, "result": res, "healthy": healthy}
    except Exception:
        return {"unit": unit, "kind": "timer" if is_oneshot else "daemon", "state": "unknown", "sub": "unknown", "result": "unknown", "healthy": False}


def load_systemd_statuses(units: tuple[str, ...] = MONITORED_UNITS) -> dict[str, str]:
    """Compatibility helper returning state strings per unit."""
    return {u: _unit_info(u)["state"] for u in units}


def load_equity_curve(path: Path, *, limit: int = 240) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    pts: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines()[-max(1, int(limit)) :]:
            if not line.strip():
                continue
            obj = json.loads(line)
            eq = finite_or_none(obj.get("equity"))
            if eq is not None and eq > 0:
                pts.append({"ts": str(obj.get("ts", "")), "equity": round(eq, 2)})
    except (OSError, ValueError):
        return []
    return pts


def load_accounting_summary(models_dir: Path) -> dict[str, Any]:
    """Read real open positions, cash, realized PnL, and fees from the live scoped ledger."""
    dbs = sorted(models_dir.glob("account_ledger.paper-*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not dbs:
        dbs = sorted(models_dir.glob("account_ledger*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not dbs:
        return {"available": False, "positions": [], "pnl_by_symbol": [], "opening_cash": 100000.0, "cash": 0.0}
    try:
        from src.accounting import AccountingLedger

        led = AccountingLedger.open_readonly(dbs[0])
        try:
            s = led.summary()
        finally:
            led.close()
        b = s.get("balances") or {}
        pos_map = s.get("positions") or {}
        positions: list[dict[str, Any]] = []
        for sym, info in sorted(pos_map.items()):
            qty = finite_or_none(info.get("qty")) or 0.0
            avg_px = finite_or_none(info.get("avg_price")) or 0.0
            cb = finite_or_none(info.get("cost_basis")) or (abs(qty) * avg_px)
            if abs(qty) > 1e-9:
                positions.append(
                    {
                        "symbol": canonical_symbol(sym),
                        "side": "LONG" if qty > 0 else "SHORT",
                        "qty": round(qty, 6),
                        "avg_price": round(avg_px, 4),
                        "cost_basis_usd": round(cb, 2),
                        "is_dust": abs(cb) < 1.0,
                    }
                )
        positions.sort(key=lambda r: -r["cost_basis_usd"])
        pnl_raw = b.get("realized_pnl_by_symbol") or {}
        pnl_list = sorted(
            ({"symbol": canonical_symbol(k), "pnl": round(finite_or_none(v) or 0.0, 2)} for k, v in pnl_raw.items()),
            key=lambda x: x["pnl"],
        )
        return {
            "available": True,
            "db": dbs[0].name,
            "opening_cash": round(finite_or_none(b.get("opening_cash")) or 100000.0, 2),
            "cash": round(finite_or_none(b.get("cash")) or 0.0, 2),
            "positions_cost_basis": round(finite_or_none(b.get("positions_cost_basis")) or 0.0, 2),
            "realized_pnl": round(finite_or_none(b.get("realized_pnl")) or 0.0, 2),
            "fees_paid": round(finite_or_none(b.get("fees_paid")) or 0.0, 2),
            "dividends": round(finite_or_none(b.get("dividends")) or 0.0, 2),
            "total_pnl": round(finite_or_none(b.get("total_pnl")) or 0.0, 2),
            "positions": positions,
            "pnl_by_symbol": pnl_list,
        }
    except Exception as exc:
        return {"available": False, "error": type(exc).__name__, "positions": [], "pnl_by_symbol": [], "opening_cash": 100000.0, "cash": 0.0}


def load_llm_spend_today(ledger_db: Path) -> dict[str, Any]:
    """Read real daily LLM spend from production v1 schema (`budget_days` + `day_state` + `calls`)."""
    if not ledger_db.exists():
        return {"status": "missing", "spent_usd": 0.0, "reserved_usd": 0.0, "limit_usd": 2.0, "mode": "normal", "calls": 0}
    conn = _ro_sqlite(ledger_db)
    if conn is None:
        return {"status": "unreadable", "spent_usd": 0.0, "reserved_usd": 0.0, "limit_usd": 2.0, "mode": "unknown", "calls": 0}
    try:
        today = datetime.now(timezone.utc).date().isoformat()
        row = conn.execute("SELECT spent_usd, reserved_usd, limit_usd FROM budget_days WHERE day = ?", (today,)).fetchone()
        st_row = conn.execute("SELECT mode FROM day_state WHERE day = ?", (today,)).fetchone()
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        call_tbl = "calls" if "calls" in tables else ("reservations" if "reservations" in tables else None)
        calls = int(conn.execute(f"SELECT COUNT(*) FROM {call_tbl} WHERE day = ? AND status IN ('reserved','reconciled')", (today,)).fetchone()[0]) if call_tbl else 0
        if row is None:
            return {"status": "ok", "day": today, "spent_usd": 0.0, "reserved_usd": 0.0, "limit_usd": 2.0, "mode": "normal", "calls": calls}
        return {
            "status": "ok",
            "day": today,
            "spent_usd": round(finite_or_none(row[0]) or 0.0, 6),
            "reserved_usd": round(finite_or_none(row[1]) or 0.0, 6),
            "limit_usd": round(finite_or_none(row[2]) or 2.0, 4),
            "mode": str(st_row[0]) if st_row else "normal",
            "calls": calls,
        }
    except sqlite3.Error as exc:
        return {"status": "error", "error": str(exc), "spent_usd": 0.0, "reserved_usd": 0.0, "limit_usd": 2.0, "mode": "unknown", "calls": 0}
    finally:
        conn.close()


def load_intel_store_health(intel_db: Path) -> dict[str, Any]:
    conn = _ro_sqlite(intel_db)
    if conn is None:
        return {"status": "missing", "events": 0, "rejected": 0, "sources": {}}
    try:
        ev = int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
        rej = int(conn.execute("SELECT COUNT(*) FROM rejected").fetchone()[0])
        latest = conn.execute("SELECT MAX(available_at) FROM events").fetchone()[0]
        src_rows = conn.execute("SELECT source, COUNT(*) FROM events GROUP BY source").fetchall()
        return {"status": "ok", "events": ev, "rejected": rej, "latest_available_at": latest, "sources": {str(k): int(v) for k, v in src_rows}}
    except sqlite3.Error as exc:
        return {"status": "error", "error": str(exc), "events": 0, "rejected": 0, "sources": {}}
    finally:
        conn.close()


def load_live_headlines(headlines_path: Path, *, limit: int = 60) -> list[dict[str, Any]]:
    if not headlines_path.exists():
        return []
    rows: list[dict[str, Any]] = []
    try:
        for line in headlines_path.read_text(encoding="utf-8").splitlines()[-600:]:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if isinstance(obj, dict) and obj.get("title"):
                rows.append(
                    {
                        "ts": str(obj.get("available_at") or obj.get("published_at") or ""),
                        "source": str(obj.get("source") or "news"),
                        "title": str(obj.get("title") or "")[:180],
                        "url": str(obj.get("url") or ""),
                    }
                )
    except (OSError, ValueError):
        return []
    rows.sort(key=lambda r: r["ts"], reverse=True)
    return rows[: max(1, int(limit))]


def load_dashboard_snapshot(repo_root: Path) -> dict[str, Any]:
    """Assemble the complete, 100% real-data read-only Command Center snapshot."""
    now = datetime.now(timezone.utc)
    models = repo_root / "models"
    units = [_unit_info(u) for u in MONITORED_UNITS]
    news = evaluate_news_health(news_status_path=models / "live_news_status.json", now=now).to_dict()
    risk = _read_json(models / "risk_state.json") or {}
    apex = _read_json(models / "apex_state.json") or {}
    venues = _read_json(models / "venues_runner_state.json") or {}
    acct = load_accounting_summary(models)
    eq_curve = load_equity_curve(models / "equity_curve.jsonl", limit=240)
    latest_eq = eq_curve[-1]["equity"] if eq_curve else round(acct["cash"] + acct.get("positions_cost_basis", 0.0), 2)
    opening_eq = acct["opening_cash"] or 100000.0
    mtm_pnl = round(latest_eq - opening_eq, 2)
    mtm_pct = round(100.0 * mtm_pnl / opening_eq, 3) if opening_eq > 0 else 0.0
    peak_eq = max([opening_eq] + [p["equity"] for p in eq_curve]) if eq_curve else max(opening_eq, latest_eq)
    dd_pct = round(100.0 * (latest_eq - peak_eq) / peak_eq, 3) if peak_eq > 0 else 0.0

    # Honest operational alerts (NO false positives on healthy oneshot timers!)
    alerts: list[dict[str, str]] = []
    for u in units:
        if not u["healthy"]:
            alerts.append({"severity": "critical", "code": f"unit_{u['state']}", "title": f"{u['unit']} is {u['state']} (result={u['result']})"})
    if not news.get("healthy", False):
        alerts.append({"severity": "critical", "code": "news_unhealthy", "title": f"Intel/News feed unhealthy: {', '.join(news.get('reasons', ()))}"})
    r_state = str((risk if isinstance(risk, dict) else {}).get("state", "NORMAL"))
    if r_state != "NORMAL":
        alerts.append({"severity": "warn" if r_state == "FREEZE_NEW_ENTRIES" else "critical", "code": "risk_state", "title": f"Risk engine in {r_state}"})

    # Compute ApexStack target breakdown from live models/apex_state.json
    e1 = apex.get("prev_e1_weights") if isinstance(apex, dict) else {}
    e1 = {k: round(float(v), 4) for k, v in (e1 or {}).items() if finite_or_none(v) is not None}
    mr_held = apex.get("mr_held_days") if isinstance(apex, dict) else {}
    mr_active = [k for k, d in (mr_held or {}).items() if int(d or 0) > 0]
    targets: dict[str, float] = {}
    for sym, w in e1.items():
        if w > 1e-4:
            targets[sym] = round(targets.get(sym, 0.0) + 0.55 * w, 4)
    if mr_active:
        per_mr = min(0.35, 1.0 / len(mr_active))
        for sym in mr_active:
            targets[sym] = round(targets.get(sym, 0.0) + 0.45 * per_mr, 4)
    sgov_w = round(finite_or_none((apex or {}).get("sgov_weight")) or max(0.0, 1.0 - sum(targets.values())), 4)

    pm = venues.get("pm") if isinstance(venues, dict) else {}
    hl = venues.get("hl") if isinstance(venues, dict) else {}
    hl_carry_open = []
    for coin, rec in ((hl or {}).get("open_carry_by_coin") or {}).items():
        if isinstance(rec, dict):
            hl_carry_open.append(
                {
                    "coin": coin,
                    "notional": round(finite_or_none(rec.get("notional_usd")) or 0.0, 2),
                    "funding_usd": round(finite_or_none(rec.get("accrued_funding_usd")) or 0.0, 4),
                    "hours": int(rec.get("accrued_hours") or 0),
                    "apr": round(100.0 * (finite_or_none(rec.get("funding_ema_72h_apr")) or 0.0), 2),
                    "liq": round(finite_or_none(rec.get("liquidation_price")) or 0.0, 2),
                }
            )

    return {
        "generated_at": now.isoformat(),
        "verdict": "NOMINAL" if not alerts else ("DEGRADED" if all(a["severity"] == "warn" for a in alerts) else "ALERT"),
        "alerts": alerts,
        "risk_state": r_state,
        "account": {
            "equity": latest_eq,
            "opening": opening_eq,
            "cash": acct["cash"],
            "cash_pct": round(100.0 * acct["cash"] / latest_eq, 1) if latest_eq > 0 else 0.0,
            "mtm_pnl": mtm_pnl,
            "mtm_pct": mtm_pct,
            "dd_pct": dd_pct,
            "realized_pnl": acct.get("realized_pnl", 0.0),
            "fees_paid": acct.get("fees_paid", 0.0),
            "dividends": acct.get("dividends", 0.0),
        },
        "equity_curve": eq_curve,
        "positions": acct["positions"],
        "pnl_by_symbol": acct["pnl_by_symbol"],
        "apex": {
            "bar_date": str((apex or {}).get("last_bar_date") or ""),
            "rebalance_date": str((apex or {}).get("last_rebalance_date") or ""),
            "e1_weights": e1,
            "mr_held_days": mr_held or {},
            "blended_targets": targets,
            "sgov_weight": sgov_w,
            "oracle_coupling": (apex or {}).get("oracle_coupling") or {},
        },
        "venues": {
            "cycles": int((venues or {}).get("cycles") or 0),
            "last_cycle_at": str((venues or {}).get("last_cycle_at") or ""),
            "last_cycle_errors": (venues or {}).get("last_cycle_venue_errors") or {},
            "pm": {
                "snapshots": int((pm or {}).get("snapshots") or 0),
                "positions_opened": int((pm or {}).get("positions_opened") or 0),
                "resolved": len(pm["resolved_market_ids"]) if isinstance((pm or {}).get("resolved_market_ids"), list) else int((pm or {}).get("resolved_market_ids") or 0),
                "blind_estimates": int((pm or {}).get("blind_estimates") or 0),
                "errors": int((pm or {}).get("errors") or 0),
            },
            "hl": {
                "snapshots": int((hl or {}).get("snapshots") or 0),
                "carry_entries": int((hl or {}).get("carry_entries") or 0),
                "carry_active": (hl or {}).get("carry_active") or {},
                "funding_points": int((hl or {}).get("funding_points") or 0),
                "errors": int((hl or {}).get("errors") or 0),
                "open_carry": hl_carry_open,
            },
        },
        "llm_s2": load_llm_spend_today(models / "llm_budget_ledger.db"),
        "llm_s1": load_llm_spend_today(models / "system1_budget_ledger.db"),
        "systemd_units": units,
        "systemd": {u["unit"]: u["state"] for u in units},
        "news_health": news,
        "intel_health": load_intel_store_health(models / "intel_store.db"),
        "headlines": load_live_headlines(models / "live_headlines.jsonl", limit=60),
        "sovereign_oracle": _read_json(models / "sovereign_oracle_state.json") or {},
    }
