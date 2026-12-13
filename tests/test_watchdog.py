"""Active financeBot dead-man's-switch watchdog tests."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import ops.watchdog as watchdog

UTC = timezone.utc
OPEN_TIME = datetime(2026, 6, 1, 14, 30, tzinfo=UTC)  # Monday 10:30 ET (market open)
CLOSED_TIME = datetime(2026, 12, 12, 19, 15, tzinfo=UTC)  # Saturday (market closed)


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_read_service_active_rejects_activating_and_failed(monkeypatch):
    monkeypatch.setattr(watchdog, "_run", lambda *_a, **_kw: watchdog.CommandResult(0, "activating\n", ""))
    active, detail = watchdog.read_service_active()
    assert active is False and detail == "activating"

    monkeypatch.setattr(watchdog, "_run", lambda *_a, **_kw: watchdog.CommandResult(0, "active\n", ""))
    active2, detail2 = watchdog.read_service_active()
    assert active2 is True and detail2 == "active"

    monkeypatch.setattr(watchdog, "_run", lambda *_a, **_kw: watchdog.CommandResult(3, "failed\n", ""))
    active3, detail3 = watchdog.read_service_active()
    assert active3 is False and detail3 == "failed"


def test_detect_positions_open_handles_long_short_and_flat(tmp_path: Path):
    flat = tmp_path / "flat.json"
    _write_json(flat, {"fifo": {"AAPL": []}, "positions": {}})
    detect_result = watchdog.detect_positions_open([flat])
    assert detect_result[0] is False

    short_pf = tmp_path / "short.json"
    _write_json(short_pf, {"fifo": {"SPY": [[-5.0, 500.0]]}})
    assert watchdog.detect_positions_open([short_pf])[0] is True

    long_pf = tmp_path / "long.json"
    _write_json(long_pf, {"fifo": {"SGOV": [[100.0, 100.5]]}})
    assert watchdog.detect_positions_open([long_pf])[0] is True


def test_evaluate_news_health_missing_corrupt_stale_unhealthy_and_ok(tmp_path: Path):
    p = tmp_path / "live_news_status.json"
    assert watchdog.evaluate_news_health(news_status_path=p, now=OPEN_TIME).exit_code == 2

    p.write_text("{bad json", encoding="utf-8")
    assert watchdog.evaluate_news_health(news_status_path=p, now=OPEN_TIME).exit_code == 2

    _write_json(p, {"updated_at": (OPEN_TIME - timedelta(hours=2)).isoformat(), "healthy": True})
    assert watchdog.evaluate_news_health(news_status_path=p, now=OPEN_TIME).exit_code == 2

    _write_json(p, {"updated_at": (OPEN_TIME - timedelta(minutes=5)).isoformat(), "healthy": False})
    v_bad = watchdog.evaluate_news_health(news_status_path=p, now=OPEN_TIME)
    assert v_bad.exit_code == 2 and "news_pipeline_unhealthy" in v_bad.reasons

    _write_json(p, {"updated_at": (OPEN_TIME - timedelta(minutes=5)).isoformat(), "healthy": True})
    assert watchdog.evaluate_news_health(news_status_path=p, now=OPEN_TIME).exit_code == 0


def test_evaluate_bot_health_distinguishes_market_open_vs_closed_maintenance(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(watchdog, "read_service_active", lambda **_kw: (True, "active"))
    models = tmp_path / "models"
    models.mkdir()
    _write_json(models / "portfolio_state.json", {"fifo": {"SGOV": [[100.0, 100.5]]}})
    _write_json(
        models / "broker_truth_heartbeat.json",
        {"updated_at": (CLOSED_TIME - timedelta(hours=2)).isoformat(), "broker_available": True},
    )
    _write_json(
        models / "bot_loop_heartbeat.json",
        {"updated_at": (CLOSED_TIME - timedelta(seconds=60)).isoformat(), "loop_alive": True, "broker_available": False},
    )

    # Closed NYSE session + active unit + fresh bot_loop_heartbeat => upstream maintenance OK
    v_closed = watchdog.evaluate_bot_health(repo_root=tmp_path, now=CLOSED_TIME)
    assert v_closed.exit_code == 0 and v_closed.healthy is True
    assert "upstream_maintenance_market_closed" in v_closed.reasons

    # Open NYSE session with stale broker truth => critical even if loop is alive
    _write_json(
        models / "bot_loop_heartbeat.json",
        {"updated_at": (OPEN_TIME - timedelta(seconds=60)).isoformat(), "loop_alive": True, "broker_available": False},
    )
    _write_json(
        models / "broker_truth_heartbeat.json",
        {"updated_at": (OPEN_TIME - timedelta(minutes=30)).isoformat(), "broker_available": True},
    )
    v_open = watchdog.evaluate_bot_health(repo_root=tmp_path, now=OPEN_TIME)
    assert v_open.exit_code == 2 and "stale_broker_truth" in v_open.reasons

    # Closed NYSE session but STALE bot_loop_heartbeat (bot process itself hung!) => critical
    _write_json(
        models / "bot_loop_heartbeat.json",
        {"updated_at": (CLOSED_TIME - timedelta(hours=2)).isoformat(), "loop_alive": True, "broker_available": False},
    )
    v_hung = watchdog.evaluate_bot_health(repo_root=tmp_path, now=CLOSED_TIME)
    assert v_hung.exit_code == 2 and "stale_broker_truth" in v_hung.reasons


def test_probe_dashboard_health_and_simulate_silence_cli():
    assert watchdog.probe_dashboard_health(http_get=lambda url, timeout=5: (200, "ok")) == (True, 200, "ok")
    assert watchdog.probe_dashboard_health(http_get=lambda url, timeout=5: (503, "err")) == (False, 503, "err")
    assert watchdog.probe_dashboard_health(http_get=lambda url, timeout=5: (_ for _ in ()).throw(OSError("down"))) == (False, None, "")

    assert watchdog.main(["--once", "--simulate-silence", "31m", "--no-alert"]) == 2
    assert watchdog.main(["--once", "--simulate-silence", "10m", "--no-alert"]) == 0

    proc = subprocess.run(
        [sys.executable, str(Path(watchdog.__file__).resolve()), "--once", "--simulate-silence", "31m", "--no-alert"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 2
