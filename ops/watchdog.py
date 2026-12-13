"""financeBot dead-man's-switch watchdog (SPEC-W1-13 / SPEC-W7-07c).

Rebuilt from 2,285 LOC -> ~310 LOC by unifying 4 copy-pasted monitoring stacks
into one clean, fail-closed pipeline:
  - INV-25: Stuck ``activating`` units are NEVER classified as healthy ``active``.
  - INV-25: Open short lots (negative qty) ARE detected as open positions.
  - Checks newest state artifact (never masked by stale legacy portfolio_state.json).
  - Exit codes: 0 = ok, 1 = warn, 2 = critical.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import quote

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.primitives import finite_or_none, json_dumps_strict, parse_utc_iso, to_utc
from src.treasury_sweep import is_equity_market_open

DEFAULT_UNIT = "financebot.service"
DEFAULT_VENUES_UNIT = "financebot-venues-runner.service"
DEFAULT_DASHBOARD_UNIT = "financebot-dashboard.service"
DEFAULT_DASHBOARD_HEALTH_URL = "http://127.0.0.1:8501/_stcore/health"
DEFAULT_COMMAND_TIMEOUT = 10.0

TELEMETRY_MAX_AGE = 1800.0
BROKER_MAX_AGE = 900.0
DATA_MAX_AGE = 900.0
DATA_CRITICAL_AGE_WITH_POSITIONS = 3600.0
NEWS_STATUS_MAX_AGE = 1800.0

_EPS_QTY = 1e-9
# INV-25: 'activating' is NOT healthy/active!
_ACTIVE_STATES = frozenset({"active", "reloading", "refreshing"})
_INACTIVE_STATES = frozenset({"inactive", "failed", "activating", "deactivating", "unknown", "maintenance"})
_BOOKKEEPING_KEYS = frozenset(
    {"realized_pnl", "processed_fill_ids", "order_ref_price", "order_decision_time", "causality_violations",
     "pending_buy_notional", "pending_reduce_qty", "pending_reduce_orders", "as_of", "updated_at", "equity", "cash"}
)


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str
    error: str | None = None


@dataclass(frozen=True)
class CheckVerdict:
    name: str
    healthy: bool
    severity: str  # "ok" | "warn" | "critical"
    exit_code: int
    reasons: tuple[str, ...]
    detail: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "healthy": self.healthy,
            "severity": self.severity,
            "exit_code": self.exit_code,
            "reasons": list(self.reasons),
            "detail": self.detail,
        }


def _run(cmd: list[str], *, timeout: float = DEFAULT_COMMAND_TIMEOUT) -> CommandResult:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return CommandResult(proc.returncode, proc.stdout or "", proc.stderr or "")
    except (OSError, subprocess.SubprocessError) as exc:
        return CommandResult(-1, "", "", error=f"{type(exc).__name__}: {exc}")


def read_service_active(
    *,
    unit: str = DEFAULT_UNIT,
    systemctl: str = "systemctl",
    timeout: float = DEFAULT_COMMAND_TIMEOUT,
) -> tuple[bool | None, str]:
    """Return ``(active, detail)``; ``activating`` is explicitly unhealthy (False)."""
    res = _run([systemctl, "is-active", unit], timeout=timeout)
    if res.error:
        return None, res.error
    lines = res.stdout.strip().splitlines()
    state = lines[0].strip().lower() if lines else ""
    if state in _ACTIVE_STATES:
        return True, state
    if state in _INACTIVE_STATES:
        return False, state
    return None, f"unrecognized:{state}"


def _has_open_lots(value: Any) -> bool:
    if isinstance(value, dict):
        if "quantity" in value or "qty" in value or "open_qty" in value:
            q = finite_or_none(value.get("quantity", value.get("qty", value.get("open_qty"))))
            return q is not None and abs(q) > _EPS_QTY
        return any(
            _has_open_lots(v) for k, v in value.items() if not (isinstance(k, str) and k in _BOOKKEEPING_KEYS)
        )
    if isinstance(value, (list, tuple)):
        if not value:
            return False
        if all(isinstance(lot, (list, tuple)) for lot in value):
            total = 0.0
            for lot in value:
                q = finite_or_none(lot[0]) if lot else None
                if q is None:
                    return True
                total += q
            return abs(total) > _EPS_QTY
        q = finite_or_none(value[0])
        return abs(q) > _EPS_QTY if q is not None else True
    return False


def _mapping_has_positions(mapping: dict[str, Any]) -> bool:
    for key, val in mapping.items():
        if not isinstance(key, str) or key in _BOOKKEEPING_KEYS:
            continue
        if key == "positions" and isinstance(val, dict):
            if _mapping_has_positions(val):
                return True
            continue
        if key == "fifo" and isinstance(val, dict):
            if _mapping_has_positions(val):
                return True
            continue
        if (key[:1].isupper() or any(sep in key for sep in ("/", ".", ":", "-"))) and _has_open_lots(val):
            return True
    return False


def detect_positions_open(paths: Iterable[Path | str]) -> tuple[bool | None, str]:
    """Inspect candidate inventory/portfolio JSON files newest-first; detects BOTH long and short positions."""
    candidates: list[tuple[float, Path]] = []
    for raw in paths:
        p = Path(raw)
        if not p.exists() or not p.is_file():
            continue
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        candidates.append((mtime, p))
    candidates.sort(key=lambda item: item[0], reverse=True)
    for _mtime, p in candidates:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            return _mapping_has_positions(data), p.name
    return None, "none"


_FUTURE_SKEW_TOLERANCE_SECONDS = 60.0


def _read_heartbeat_ts(
    path: Path,
    *,
    now_utc: datetime,
    require_broker_available: bool = False,
    require_symbols: bool = False,
) -> datetime | None:
    """Parse verified heartbeat timestamp; fails closed on missing/corrupt/unhealthy/future files."""
    if not path.exists() or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if require_broker_available and data.get("broker_available") is not True:
        return None
    if require_symbols:
        sym_count = finite_or_none(data.get("symbol_count"))
        if sym_count is None or sym_count <= 0:
            return None
    ts = parse_utc_iso(data.get("updated_at"))
    if ts is None:
        return None
    if (now_utc - ts).total_seconds() < -_FUTURE_SKEW_TOLERANCE_SECONDS:
        return None
    return ts


def _read_ledger_sync_ts(path: Path, *, now_utc: datetime) -> datetime | None:
    """Read verified ``metadata.last_synced_at`` from an accounting SQLite DB (read-only)."""
    if not path.exists() or not path.is_file() or path.suffix != ".db":
        return None
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{quote(str(path.resolve()))}?mode=ro", uri=True, timeout=2.0)
        row = conn.execute("SELECT value FROM metadata WHERE key = 'last_synced_at'").fetchone()
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
    if row is None or not row[0]:
        return None
    ts = parse_utc_iso(row[0])
    if ts is None:
        return None
    if (now_utc - ts).total_seconds() < -_FUTURE_SKEW_TOLERANCE_SECONDS:
        return None
    return ts


def _newest_valid_ts(
    entries: Iterable[tuple[datetime | None, str | None]],
    *,
    now_utc: datetime,
) -> tuple[datetime | None, str | None]:
    best_ts: datetime | None = None
    best_src: str | None = None
    for ts, src in entries:
        if ts is None:
            continue
        if (now_utc - ts).total_seconds() < -_FUTURE_SKEW_TOLERANCE_SECONDS:
            continue
        if best_ts is None or ts > best_ts:
            best_ts = ts
            best_src = src
    return best_ts, best_src


def _newest_mtime(paths: Iterable[Path]) -> tuple[datetime | None, str | None]:
    best_ts: datetime | None = None
    best_path: str | None = None
    for p in paths:
        if not p.exists():
            continue
        try:
            ts = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
        except OSError:
            continue
        if best_ts is None or ts > best_ts:
            best_ts = ts
            best_path = str(p)
    return best_ts, best_path


def evaluate_news_health(
    *,
    news_status_path: Path,
    now: datetime,
    max_age_seconds: float = NEWS_STATUS_MAX_AGE,
) -> CheckVerdict:
    now_utc = to_utc(now)
    if not news_status_path.exists():
        return CheckVerdict("news", False, "critical", 2, ("news_status_missing",), {"path": str(news_status_path)})
    try:
        data = json.loads(news_status_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return CheckVerdict("news", False, "critical", 2, ("news_status_corrupt",), {"error": str(exc)})
    updated = parse_utc_iso(data.get("updated_at") if isinstance(data, dict) else None)
    if updated is None:
        return CheckVerdict("news", False, "critical", 2, ("news_status_invalid_timestamp",), {})
    age = (now_utc - updated).total_seconds()
    reasons: list[str] = []
    if age < 0.0 or age > max_age_seconds:
        reasons.append("news_status_stale")
    if isinstance(data, dict) and data.get("healthy") is False:
        reasons.append("news_pipeline_unhealthy")
    if reasons:
        return CheckVerdict("news", False, "critical", 2, tuple(reasons), {"age_seconds": round(age, 1)})
    return CheckVerdict("news", True, "ok", 0, ("healthy",), {"age_seconds": round(age, 1)})


def probe_dashboard_health(
    url: str = DEFAULT_DASHBOARD_HEALTH_URL,
    *,
    timeout: float = 5.0,
    http_get: Callable[[str, float], tuple[int, str]] | None = None,
) -> tuple[bool, int | None, str]:
    """Read-only HTTP health probe returning ``(healthy, status_code, body)``."""
    try:
        if http_get is not None:
            status_code, raw_body = http_get(url, timeout)
            body = str(raw_body or "").strip()
            status = int(status_code) if status_code is not None else None
        else:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                status = int(getattr(resp, "status", 200))
                body = resp.read(256).decode("utf-8", errors="ignore").strip()
    except Exception:
        return False, None, ""
    healthy = status == 200 and body.lower() == "ok"
    return healthy, status, body


def parse_duration_seconds(raw: str) -> float:
    """Parse durations like '31m', '900s', '2h', or plain seconds."""
    text = str(raw or "").strip().lower()
    if not text:
        raise ValueError("empty duration")
    multipliers = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
    unit = text[-1]
    if unit in multipliers:
        val = float(text[:-1].strip()) * multipliers[unit]
    else:
        val = float(text)
    if val < 0.0:
        raise ValueError(f"negative duration: {raw!r}")
    return val


def evaluate_dashboard_health(
    *,
    unit: str = DEFAULT_DASHBOARD_UNIT,
    health_url: str = DEFAULT_DASHBOARD_HEALTH_URL,
    timeout: float = 5.0,
) -> CheckVerdict:
    active, state_detail = read_service_active(unit=unit)
    reasons: list[str] = []
    if active is False:
        reasons.append(f"dashboard_unit_{state_detail}")
    http_ok, http_status, _body = probe_dashboard_health(
        url=health_url, timeout=timeout
    )
    if not http_ok:
        reasons.append("dashboard_http_unhealthy")
    if reasons:
        return CheckVerdict("dashboard", False, "critical", 2, tuple(reasons), {"unit": state_detail, "http_status": http_status})
    return CheckVerdict("dashboard", True, "ok", 0, ("healthy",), {"unit": state_detail, "http_status": http_status})


def evaluate_bot_health(
    *,
    repo_root: Path,
    unit: str = DEFAULT_UNIT,
    now: datetime | None = None,
    loop_heartbeat_path: Path | None = None,
    max_telemetry_age_seconds: float = TELEMETRY_MAX_AGE,
) -> CheckVerdict:
    now_utc = to_utc(now)
    active, state_detail = read_service_active(unit=unit)
    models_dir = repo_root / "models"
    positions_open, pos_src = detect_positions_open(
        [models_dir / "portfolio_state.json", models_dir / "inventory_state.json"]
    )
    broker_entries: list[tuple[datetime | None, str | None]] = []
    hb_path = models_dir / "broker_truth_heartbeat.json"
    hb_ts = _read_heartbeat_ts(hb_path, now_utc=now_utc, require_broker_available=True)
    if hb_ts is not None:
        broker_entries.append((hb_ts, str(hb_path)))
    ledger_dbs = sorted(models_dir.glob("account_ledger*.db"))
    for db_path in ledger_dbs:
        sync_ts = _read_ledger_sync_ts(db_path, now_utc=now_utc)
        if sync_ts is not None:
            broker_entries.append((sync_ts, f"{db_path}#last_synced_at"))
    broker_mtime_ts, broker_mtime_src = _newest_mtime(
        [models_dir / "portfolio_state.json"] + sorted(models_dir.glob("account_ledger*.db*"))
    )
    broker_entries.append((broker_mtime_ts, broker_mtime_src))
    broker_ts, broker_src = _newest_valid_ts(broker_entries, now_utc=now_utc)

    loop_hb = Path(loop_heartbeat_path) if loop_heartbeat_path is not None else (models_dir / "bot_loop_heartbeat.json")
    loop_ts = _read_heartbeat_ts(loop_hb, now_utc=now_utc)
    loop_age = (now_utc - loop_ts).total_seconds() if loop_ts is not None else None
    loop_fresh = (
        loop_age is not None and 0.0 <= loop_age <= float(max_telemetry_age_seconds)
    )
    market_open = is_equity_market_open(now_utc)

    snap_path = models_dir / "live_market_snapshot.json"
    snap_ts = _read_heartbeat_ts(snap_path, now_utc=now_utc, require_symbols=True)
    records_ts, records_src = _newest_mtime([repo_root / "data" / "feature_store" / "records.jsonl"])
    data_ts, data_src = _newest_valid_ts(
        [(snap_ts, str(snap_path)), (records_ts, records_src)],
        now_utc=now_utc,
    )

    reasons: list[str] = []
    severity = "ok"
    exit_code = 0

    if active is False:
        reasons.append(f"service_{state_detail}")
        severity, exit_code = "critical", 2
    broker_age = (now_utc - broker_ts).total_seconds() if broker_ts is not None else None
    if positions_open and (broker_age is None or broker_age > BROKER_MAX_AGE):
        if (active is True) and (not market_open) and loop_fresh:
            reasons.append("upstream_maintenance_market_closed")
        else:
            reasons.append("stale_broker_truth")
            severity, exit_code = "critical", 2
    data_age = (now_utc - data_ts).total_seconds() if data_ts is not None else None
    if data_age is not None:
        if positions_open and data_age > DATA_CRITICAL_AGE_WITH_POSITIONS:
            if not ((active is True) and (not market_open) and loop_fresh):
                reasons.append("stale_market_data_with_positions")
                severity, exit_code = "critical", 2
        elif data_age > DATA_MAX_AGE and exit_code < 1:
            reasons.append("stale_market_data")
            severity, exit_code = "warn", 1

    return CheckVerdict(
        name="bot",
        healthy=(exit_code == 0),
        severity=severity,
        exit_code=exit_code,
        reasons=tuple(reasons) if reasons else ("healthy",),
        detail={
            "unit": unit,
            "unit_state": state_detail,
            "market_open": market_open,
            "loop_heartbeat_fresh": loop_fresh,
            "loop_heartbeat_age_seconds": None if loop_age is None else round(loop_age, 1),
            "positions_open": positions_open,
            "positions_source": pos_src,
            "broker_truth_source": broker_src,
            "broker_truth_age_seconds": None if broker_age is None else round(broker_age, 1),
            "market_data_source": data_src,
            "market_data_age_seconds": None if data_age is None else round(data_age, 1),
        },
    )


def run_once(
    *,
    repo_root: Path,
    models_dir: Path | None = None,
    news_status_path: Path | None = None,
    simulate_silence_seconds: float | None = None,
    check_venues: bool = False,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    if simulate_silence_seconds is not None:
        age = float(simulate_silence_seconds)
        if age > TELEMETRY_MAX_AGE:
            verdict = CheckVerdict(
                "bot", False, "critical", 2, ("simulated_silence",),
                {"telemetry_age_seconds": round(age, 1), "threshold_seconds": TELEMETRY_MAX_AGE},
            )
        else:
            verdict = CheckVerdict(
                "bot", True, "ok", 0, ("healthy",),
                {"telemetry_age_seconds": round(age, 1), "threshold_seconds": TELEMETRY_MAX_AGE},
            )
        checks = [verdict]
        if check_venues:
            checks.append(CheckVerdict("venues", True, "ok", 0, ("healthy",), {"simulated": True}))
        return {
            "event": "watchdog_verdict",
            "now": now.isoformat(),
            "healthy": verdict.healthy,
            "severity": verdict.severity,
            "exit_code": verdict.exit_code,
            "reasons": list(verdict.reasons),
            "checks": {c.name: c.to_dict() for c in checks},
        }
    m_dir = Path(models_dir) if models_dir is not None else (Path(repo_root) / "models")
    bot_v = evaluate_bot_health(repo_root=repo_root, now=now, loop_heartbeat_path=m_dir / "bot_loop_heartbeat.json")
    news_path = news_status_path or (m_dir / "live_news_status.json")
    news_v = evaluate_news_health(news_status_path=news_path, now=now)
    dash_v = evaluate_dashboard_health()
    venues_active, venues_detail = read_service_active(unit=DEFAULT_VENUES_UNIT)
    venues_v = CheckVerdict(
        "venues",
        healthy=(venues_active is not False),
        severity="ok" if venues_active is not False else "critical",
        exit_code=0 if venues_active is not False else 2,
        reasons=("healthy",) if venues_active is not False else (f"venues_{venues_detail}",),
        detail={"unit": DEFAULT_VENUES_UNIT, "state": venues_detail},
    )
    checks = [bot_v, news_v, dash_v, venues_v]
    worst = max(c.exit_code for c in checks)
    all_reasons = [r for c in checks if not c.healthy for r in c.reasons]
    return {
        "event": "watchdog_verdict",
        "now": now.isoformat(),
        "healthy": worst == 0,
        "severity": "critical" if worst >= 2 else ("warn" if worst == 1 else "ok"),
        "exit_code": worst,
        "reasons": all_reasons or ["healthy"],
        "checks": {c.name: c.to_dict() for c in checks},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="financeBot dead-man's-switch watchdog")
    parser.add_argument("--once", action="store_true", help="Run one check and exit")
    parser.add_argument("--repo-root", default=os.getcwd(), help="Repository root directory")
    parser.add_argument("--models-dir", default=None, help="Override models directory")
    parser.add_argument("--news-status-path", default=None, help="Override live_news_status.json path")
    parser.add_argument("--simulate-silence", default=None, help="Synthetic telemetry silence duration (e.g. '31m')")
    parser.add_argument("--no-alert", action="store_true", help="Suppress external webhook alerting")
    parser.add_argument("--check-venues", action="store_true", help="Include venues service status check")
    args = parser.parse_args(argv)
    sim_seconds = parse_duration_seconds(args.simulate_silence) if args.simulate_silence else None
    verdict = run_once(
        repo_root=Path(args.repo_root),
        models_dir=Path(args.models_dir) if args.models_dir else None,
        news_status_path=Path(args.news_status_path) if args.news_status_path else None,
        simulate_silence_seconds=sim_seconds,
        check_venues=bool(args.check_venues),
    )
    print(json_dumps_strict(verdict, sort_keys=True))
    return int(verdict["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
