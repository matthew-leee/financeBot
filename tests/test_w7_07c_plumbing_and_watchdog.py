"""SPEC-W7-07c -- Stage 2: news clobber fix, scoped ledger / SGOV sync, watchdog.

Offline-only suite: every broker/venue/HTTP probe is a deterministic double,
every SQLite/JSONL artifact lives under ``tmp_path``, and no test submits,
cancels, or otherwise touches a live/paper order endpoint. The watchdog
dashboard probe is exercised exclusively through an injectable ``http_get``.
"""

from __future__ import annotations

import ast
import configparser
import csv
import importlib.util
import json
import os
import sys
import types
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest

import config
import run_bot
from src.account_sync import (
    AccountActivitySync,
    AccountSyncError,
    discover_scoped_ledger_path,
    namespaced_db_path,
)
from src.accounting import AccountScope, AccountingLedger
from src.broker import Broker
from src.data import (
    NewsEvent,
    PointInTimeFeatureStore,
    _news_event_from_mapping,
    _news_event_payload,
)
from tests.test_tactical_executor import _alloc, _executor, _target

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEPLOY = PROJECT_ROOT / "deploy"
WATCHDOG_PATH = PROJECT_ROOT / "ops" / "watchdog.py"


def _load_watchdog_module():
    spec = importlib.util.spec_from_file_location("financebot_watchdog", WATCHDOG_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["financebot_watchdog"] = module
    spec.loader.exec_module(module)
    return module


watchdog = _load_watchdog_module()
NOW = datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc)
LEDGER_START = datetime(2026, 1, 1, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _event(event_id: str, *, text_hash: str = "hash-1") -> NewsEvent:
    return NewsEvent(
        event_id=event_id,
        event_time=datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc),
        available_at=datetime(2026, 6, 1, 14, 5, tzinfo=timezone.utc),
        source="test-feed",
        text_hash=text_hash,
        tickers=("AAPL", "MSFT"),
        themes=("macro", "earnings"),
        embedding=np.asarray([0.25, -0.5, 1.0], dtype="float64"),
        source_weight=0.75,
        event_weight=1.5,
    )


def _write_news_jsonl(path: Path, events) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(_news_event_payload(ev)) + "\n")


def _ledger(tmp_path: Path, *, account_id: str = "acct-1") -> AccountingLedger:
    return AccountingLedger(
        tmp_path / "ledger.db",
        AccountScope("paper", account_id),
        Decimal("1000"),
        LEDGER_START,
        empty_start_confirmed=True,
    )


def _fill(activity_id: str, at: str, **extra):
    payload = {
        "id": activity_id,
        "type": "FILL",
        "symbol": "AAPL",
        "side": "buy",
        "qty": "1",
        "price": "10",
        "transaction_time": at,
    }
    payload.update(extra)
    return payload


class _FakeAlpacaClient:
    """Read-only Alpaca double: get_account + GET /account/activities only."""

    def __init__(self, account_id: str = "acct-1", activities=None) -> None:
        self._account_id = account_id
        self.activities = list(activities or [])
        self.activity_calls: list[dict] = []
        self.account_calls = 0

    def get_account(self):
        self.account_calls += 1
        return types.SimpleNamespace(id=self._account_id, account_id=self._account_id)

    def get(self, path, data=None):
        assert path == "/account/activities"
        params = dict(data or {})
        self.activity_calls.append(params)
        after = params.get("after")
        if after is None:
            return list(self.activities)
        after_dt = datetime.fromisoformat(str(after).replace("Z", "+00:00"))
        out = []
        for act in self.activities:
            stamp = act.get("transaction_time") or act.get("date") or ""
            parsed = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            if parsed >= after_dt:
                out.append(act)
        return out


def _broker_with_account(payload) -> Broker:
    from collections import deque

    broker = Broker.__new__(Broker)
    broker._client = types.SimpleNamespace(
        get_account=lambda: payload,
        get_orders=lambda filter: [],
    )
    broker._call_log = deque(maxlen=20)
    broker._available = True
    broker._last_call_ts = 0.0
    broker.accounting_ledger = None
    broker._last_open_orders_ok = True
    broker._cached_account_id = None
    return broker


def _unit_keys(path: Path, section: str) -> dict[str, str]:
    parser = configparser.RawConfigParser(strict=False, allow_no_value=True)
    parser.optionxform = str
    parser.read_string(path.read_text(encoding="utf-8"))
    assert parser.has_section(section), f"{path.name} missing [{section}]"
    return dict(parser.items(section))


# ---------------------------------------------------------------------------
# T2.1 -- news.jsonl locked reload-merge persistence
# ---------------------------------------------------------------------------


def test_news_helpers_round_trip_every_field():
    ev = _event("ev-1")
    payload = _news_event_payload(ev)
    restored = _news_event_from_mapping(payload)
    assert restored.event_id == "ev-1"
    assert restored.event_time == ev.event_time
    assert restored.available_at == ev.available_at
    assert restored.source == "test-feed"
    assert restored.text_hash == "hash-1"
    assert restored.tickers == ("AAPL", "MSFT")
    assert restored.themes == ("macro", "earnings")
    assert restored.embedding.tolist() == [0.25, -0.5, 1.0]
    assert restored.source_weight == 0.75
    assert restored.event_weight == 1.5


def test_save_merges_disk_headlines_written_by_another_writer(tmp_path):
    store = PointInTimeFeatureStore(str(tmp_path))
    other = _event("ev-other", text_hash="other-hash")
    _write_news_jsonl(tmp_path / "news.jsonl", [other])
    # The saving store holds nothing in memory (the intel_collector case).
    assert store._news == {}
    store.save_to_disk()
    on_disk = (tmp_path / "news.jsonl").read_text(encoding="utf-8")
    assert "ev-other" in on_disk and "other-hash" in on_disk
    # Merged view is published back into memory.
    assert "ev-other" in store._news
    assert (tmp_path / "news.jsonl.lock").exists()


def test_save_preserves_sequential_additions_from_two_stores(tmp_path):
    store_a = PointInTimeFeatureStore(str(tmp_path))
    store_a.upsert_news([_event("ev-a")])
    store_a.save_to_disk()
    store_b = PointInTimeFeatureStore(str(tmp_path))
    store_b.upsert_news([_event("ev-b")])
    store_b.save_to_disk()
    assert set(store_b._news) == {"ev-a", "ev-b"}
    fresh = PointInTimeFeatureStore(str(tmp_path))
    fresh.load_from_disk()
    assert set(fresh._news) == {"ev-a", "ev-b"}


def test_save_in_memory_wins_on_same_event_id(tmp_path):
    _write_news_jsonl(tmp_path / "news.jsonl", [_event("ev-x", text_hash="disk")])
    store = PointInTimeFeatureStore(str(tmp_path))
    store.upsert_news([_event("ev-x", text_hash="memory")])
    store.save_to_disk()
    assert store._news["ev-x"].text_hash == "memory"
    fresh = PointInTimeFeatureStore(str(tmp_path))
    fresh.load_from_disk()
    assert fresh._news["ev-x"].text_hash == "memory"


def test_save_tolerates_corrupt_line_and_keeps_valid_rows(tmp_path):
    path = tmp_path / "news.jsonl"
    good = _event("ev-good")
    path.write_text(
        json.dumps(_news_event_payload(good)) + "\n{not json\n\n",
        encoding="utf-8",
    )
    store = PointInTimeFeatureStore(str(tmp_path))
    store.save_to_disk()
    assert set(store._news) == {"ev-good"}
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1 and json.loads(lines[0])["event_id"] == "ev-good"


def test_save_refuses_to_wipe_corrupt_nonempty_file_when_memory_empty(tmp_path):
    path = tmp_path / "news.jsonl"
    path.write_text("{corrupt garbage\n", encoding="utf-8")
    before = path.read_bytes()
    assert len(before) > 0
    store = PointInTimeFeatureStore(str(tmp_path))
    store.save_to_disk()
    assert path.read_bytes() == before
    assert path.stat().st_size != 0


def test_load_from_disk_round_trips_every_field(tmp_path):
    store = PointInTimeFeatureStore(str(tmp_path))
    ev = _event("ev-full")
    store.upsert_news([ev])
    store.save_to_disk()
    fresh = PointInTimeFeatureStore(str(tmp_path))
    fresh.load_from_disk()
    got = fresh._news["ev-full"]
    assert got.event_time == ev.event_time
    assert got.available_at == ev.available_at
    assert got.source == ev.source
    assert got.text_hash == ev.text_hash
    assert got.tickers == ev.tickers
    assert got.themes == ev.themes
    assert got.embedding.tolist() == ev.embedding.tolist()
    assert got.source_weight == ev.source_weight
    assert got.event_weight == ev.event_weight


# ---------------------------------------------------------------------------
# T2.2 -- scoped ledger discovery, broker binding, sync cursor, executor
# ---------------------------------------------------------------------------


def test_discover_exact_scoped_path_with_account_id(tmp_path):
    base = str(tmp_path / "account_ledger.db")
    got = discover_scoped_ledger_path(base, paper=True, account_id="acct-9")
    assert got == str(tmp_path / "account_ledger.paper-acct-9.db")
    assert got == namespaced_db_path(base, AccountScope("paper", "acct-9"))
    live = discover_scoped_ledger_path(base, paper=False, account_id="acct-9")
    assert live == str(tmp_path / "account_ledger.live-acct-9.db")


def test_discover_single_unambiguous_scoped_db(tmp_path):
    (tmp_path / "account_ledger.paper-acct-1.db").touch()
    got = discover_scoped_ledger_path(str(tmp_path / "account_ledger.db"), paper=True)
    assert got == str(tmp_path / "account_ledger.paper-acct-1.db")


def test_discover_fails_closed_on_multiple_or_zero(tmp_path):
    base = str(tmp_path / "account_ledger.db")
    assert discover_scoped_ledger_path(base, paper=True) is None
    (tmp_path / "account_ledger.paper-a.db").touch()
    (tmp_path / "account_ledger.paper-b.db").touch()
    assert discover_scoped_ledger_path(base, paper=True) is None


def test_discover_never_cross_mixes_paper_and_live(tmp_path):
    base = str(tmp_path / "account_ledger.db")
    (tmp_path / "account_ledger.paper-1.db").touch()
    (tmp_path / "account_ledger.live-2.db").touch()
    assert discover_scoped_ledger_path(base, paper=True) == str(
        tmp_path / "account_ledger.paper-1.db"
    )
    assert discover_scoped_ledger_path(base, paper=False) == str(
        tmp_path / "account_ledger.live-2.db"
    )


def test_latest_activity_timestamp_empty_then_latest(tmp_path):
    ledger = _ledger(tmp_path)
    try:
        assert ledger.latest_activity_timestamp() is None
        ledger.ingest_activities(
            [
                _fill("a1", "2026-01-03T10:00:00Z"),
                _fill("a0", "2026-01-02T09:00:00Z"),
            ]
        )
        latest = ledger.latest_activity_timestamp()
        assert latest == datetime(2026, 1, 3, 10, 0, tzinfo=timezone.utc)
        assert latest.tzinfo is not None
    finally:
        ledger.close()


def test_broker_get_account_id_object_dict_cached_and_unavailable():
    broker = _broker_with_account(types.SimpleNamespace(id="acct-obj"))
    assert broker.get_account_id() == "acct-obj"
    assert broker._cached_account_id == "acct-obj"

    broker2 = _broker_with_account({"account_number": "acct-dict"})
    assert broker2.get_account_id() == "acct-dict"

    class _Counting:
        def __init__(self):
            self.calls = 0

        def get_account(self):
            self.calls += 1
            return types.SimpleNamespace(account_id="acct-c")

    broker3 = _broker_with_account(types.SimpleNamespace())
    broker3._client = _Counting()
    assert broker3.get_account_id() == "acct-c"
    assert broker3.get_account_id() == "acct-c"
    assert broker3._client.calls == 1

    broker4 = _broker_with_account(types.SimpleNamespace(cash="1"))
    assert broker4.get_account_id() is None

    class _Raising:
        def get_account(self):
            raise RuntimeError("down")

    broker5 = _broker_with_account(types.SimpleNamespace())
    broker5._client = _Raising()
    assert broker5.get_account_id() is None


def _broker_env(monkeypatch, tmp_path, *, paper=True):
    base = tmp_path / "models" / "account_ledger.db"
    monkeypatch.setattr(config, "ACCOUNT_LEDGER_PATH", str(base), raising=False)
    monkeypatch.delattr(config, "ACCOUNTING_DB_PATH", raising=False)
    monkeypatch.delenv("FINANCEBOT_ACCOUNT_LEDGER_PATH", raising=False)
    monkeypatch.delenv("FINANCEBOT_AUTO_INIT_LEDGER", raising=False)
    monkeypatch.setattr(config, "PAPER", paper, raising=False)
    monkeypatch.setattr(config, "API_CALL_DELAY_SECONDS", 0.0, raising=False)
    return base


def test_broker_prefers_real_scoped_ledger_over_empty_mode_db(monkeypatch, tmp_path):
    base = _broker_env(monkeypatch, tmp_path)
    base.parent.mkdir(parents=True, exist_ok=True)
    (base.parent / "account_ledger.paper.db").touch()  # empty shadow file
    (base.parent / "account_ledger.paper-acct-9.db").touch()
    broker = _broker_with_account(types.SimpleNamespace(id="acct-9", cash="1"))
    assert broker._resolve_accounting_ledger_path() == str(
        base.parent / "account_ledger.paper-acct-9.db"
    )


def test_broker_preserves_explicit_env_and_config_paths(monkeypatch, tmp_path):
    base = _broker_env(monkeypatch, tmp_path)
    base.parent.mkdir(parents=True, exist_ok=True)
    (base.parent / "account_ledger.paper-acct-9.db").touch()
    broker = _broker_with_account(types.SimpleNamespace(id="acct-9", cash="1"))
    explicit_env = tmp_path / "env.db"
    monkeypatch.setenv("FINANCEBOT_ACCOUNT_LEDGER_PATH", str(explicit_env))
    assert broker._resolve_accounting_ledger_path() == str(explicit_env)
    monkeypatch.delenv("FINANCEBOT_ACCOUNT_LEDGER_PATH")
    explicit_cfg = tmp_path / "cfg.db"
    monkeypatch.setattr(config, "ACCOUNTING_DB_PATH", str(explicit_cfg), raising=False)
    assert broker._resolve_accounting_ledger_path() == str(explicit_cfg)


def test_broker_legacy_and_mode_fallbacks(monkeypatch, tmp_path):
    base = _broker_env(monkeypatch, tmp_path)
    broker = _broker_with_account(types.SimpleNamespace(cash="1"))
    # No files at all, no id: canonical mode fallback.
    assert broker._resolve_accounting_ledger_path() == str(
        tmp_path / "models" / "account_ledger.paper.db"
    )
    # Single discovered scoped file wins when the id is unknown.
    base.parent.mkdir(parents=True, exist_ok=True)
    (base.parent / "account_ledger.paper-only.db").touch()
    broker2 = _broker_with_account(types.SimpleNamespace(cash="1"))
    assert broker2._resolve_accounting_ledger_path() == str(
        base.parent / "account_ledger.paper-only.db"
    )
    # Legacy: base itself exists (a different base name) and nothing else.
    legacy = tmp_path / "legacy_ledger.db"
    legacy.touch()
    monkeypatch.setattr(config, "ACCOUNT_LEDGER_PATH", str(legacy), raising=False)
    broker3 = _broker_with_account(types.SimpleNamespace(cash="1"))
    assert broker3._resolve_accounting_ledger_path() == str(legacy)


def test_broker_auto_init_binds_real_account_id(monkeypatch, tmp_path):
    base = _broker_env(monkeypatch, tmp_path)
    monkeypatch.setenv("FINANCEBOT_AUTO_INIT_LEDGER", "true")
    broker = _broker_with_account(types.SimpleNamespace(id="real-9", cash="1"))
    ledger = broker.get_accounting_ledger()
    try:
        assert ledger.scope.account_id == "real-9"
        assert ledger.scope.mode == "paper"
        assert ledger.path == tmp_path / "models" / "account_ledger.paper-real-9.db"
    finally:
        ledger.close()

    base2 = tmp_path / "other" / "account_ledger.db"
    monkeypatch.setattr(config, "ACCOUNT_LEDGER_PATH", str(base2), raising=False)
    broker2 = _broker_with_account(types.SimpleNamespace(cash="1"))
    ledger2 = broker2.get_accounting_ledger()
    try:
        assert ledger2.scope.account_id == "paper-auto-init"
    finally:
        ledger2.close()


def test_sync_once_requires_ledger(tmp_path):
    sync = AccountActivitySync(client=_FakeAlpacaClient(), paper=True, ledger=None)
    with pytest.raises(AccountSyncError):
        sync.sync_once()


def test_sync_once_initial_backfill_and_incremental_cursor(tmp_path):
    ledger = _ledger(tmp_path)
    client = _FakeAlpacaClient(activities=[_fill("a1", "2026-01-02T15:00:00Z")])
    sync = AccountActivitySync(
        client=client, paper=True, ledger=ledger, min_delay_seconds=0.0
    )
    try:
        first = sync.sync_once()
        assert first.inserted == 1 and first.since is None
        assert client.activity_calls[-1].get("after") is None
        assert ledger.latest_activity_timestamp() == datetime(
            2026, 1, 2, 15, 0, tzinfo=timezone.utc
        )
        # Incremental: cursor is latest - 300s overlap, deduped by id.
        second = sync.sync_once()
        assert client.activity_calls[-1]["after"] == "2026-01-02T14:55:00Z"
        assert second.duplicates == 1 and second.inserted == 0
        assert second.since == datetime(2026, 1, 2, 14, 55, tzinfo=timezone.utc)
        # Explicit since wins over the ledger cursor.
        sync.sync_once(since=datetime(2026, 1, 1, tzinfo=timezone.utc))
        assert client.activity_calls[-1]["after"] == "2026-01-01T00:00:00Z"
    finally:
        ledger.close()


def test_sync_once_refreshes_ack_references(tmp_path):
    ledger = _ledger(tmp_path)
    ack_csv = tmp_path / "order_acks_log.csv"
    client = _FakeAlpacaClient(
        activities=[_fill("a1", "2026-01-02T15:00:00Z", broker_order_id="b-1")]
    )
    sync = AccountActivitySync(
        client=client,
        paper=True,
        ledger=ledger,
        min_delay_seconds=0.0,
        order_ack_path=str(ack_csv),
    )
    try:
        sync.sync_once()
        assert ledger.fill_references() == {}
        with open(ack_csv, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(
                ["status", "reference_price", "ticker", "side", "timestamp",
                 "client_order_id", "broker_order_id", "size"]
            )
            writer.writerow(
                ["accepted", "99.50", "AAPL", "buy", "2026-01-02T15:00:00Z", "", "b-1", "1"]
            )
        sync.sync_once()
        refs = ledger.fill_references()
        assert "a1" in refs
        assert refs["a1"]["reference_price"] == Decimal("99.50")
    finally:
        ledger.close()


class _FakeSync:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail

    def sync_once(self):
        self.calls += 1
        if self.fail:
            raise RuntimeError("broker down")
        return object()


def _flat_executor(tmp_path, **executor_kwargs):
    matrix = _alloc({"AAA": _target("AAA", 0.0)})
    from tests.test_tactical_executor import _TelemetryBroker

    broker = _TelemetryBroker(equity=1000.0)
    broker.set_positions([])
    executor, _pm, _risk = _executor(tmp_path, broker, matrix, {"AAA": 100.0})
    for key, value in executor_kwargs.items():
        setattr(executor, key, value)
    return executor


def test_executor_maybe_sync_schedule_and_defaults(tmp_path):
    executor = _flat_executor(tmp_path)
    assert executor.account_sync is None
    assert executor._maybe_sync_account_ledger(now=NOW) is False

    fake = _FakeSync()
    executor.account_sync = fake
    executor.account_sync_interval_seconds = 900.0
    executor._last_account_sync_at = None
    assert executor._maybe_sync_account_ledger(now=NOW) is True
    assert fake.calls == 1
    assert executor._last_account_sync_at == NOW
    # Not due yet.
    assert executor._maybe_sync_account_ledger(now=NOW + timedelta(seconds=60)) is False
    assert fake.calls == 1
    # Due again after the interval.
    assert executor._maybe_sync_account_ledger(now=NOW + timedelta(seconds=901)) is True
    assert fake.calls == 2


def test_executor_sync_isolated_and_runs_before_sweep(tmp_path):
    executor = _flat_executor(tmp_path)
    order: list[str] = []
    fake = _FakeSync()
    orig_sync = fake.sync_once

    def _sync():
        order.append("sync")
        return orig_sync()

    fake.sync_once = _sync  # type: ignore[method-assign]
    executor.account_sync = fake
    executor.account_sync_interval_seconds = 900.0
    executor._last_account_sync_at = None
    original_sweep = executor._sweep_idle_cash

    def _sweep(**kwargs):
        order.append("sweep")
        return original_sweep(**kwargs)

    executor._sweep_idle_cash = _sweep  # type: ignore[method-assign]
    executor.run_once(now=NOW)
    assert order == ["sync", "sweep"]

    # Transient failure: run_once still completes, sweep still runs, and the
    # failure stamp prevents hammering the endpoint on the next pass.
    second_dir = tmp_path / "second"
    second_dir.mkdir()
    executor2 = _flat_executor(second_dir)
    failing = _FakeSync(fail=True)
    executor2.account_sync = failing
    executor2.account_sync_interval_seconds = 900.0
    executor2._last_account_sync_at = None
    swept: list[str] = []
    orig2 = executor2._sweep_idle_cash

    def _sweep2(**kwargs):
        swept.append("sweep")
        return orig2(**kwargs)

    executor2._sweep_idle_cash = _sweep2  # type: ignore[method-assign]
    result = executor2.run_once(now=NOW)
    assert isinstance(result, list)
    assert swept == ["sweep"]
    assert failing.calls == 1
    assert executor2._last_account_sync_at == NOW
    executor2.run_once(now=NOW + timedelta(seconds=10))
    assert failing.calls == 1


def test_executor_init_accepts_account_sync_kwargs(tmp_path):
    import inspect

    from src.tactical_executor import TacticalExecutor

    sig = inspect.signature(TacticalExecutor.__init__)
    assert "account_sync" in sig.parameters
    assert "account_sync_interval_seconds" in sig.parameters
    assert sig.parameters["account_sync"].default is None
    assert sig.parameters["account_sync_interval_seconds"].default == 900.0


def test_config_account_sync_interval_default():
    assert config.ACCOUNT_SYNC_INTERVAL_SECONDS == 900.0
    assert isinstance(config.ACCOUNT_SYNC_INTERVAL_SECONDS, float)


def test_build_live_account_sync_success_and_fail_closed(monkeypatch, tmp_path):
    ledger = _ledger(tmp_path)
    fake_client = _FakeAlpacaClient()
    broker = types.SimpleNamespace(
        _client=fake_client,
        get_accounting_ledger=lambda: ledger,
    )
    monkeypatch.setattr(config, "PAPER", True, raising=False)
    try:
        sync = run_bot._build_live_account_sync(broker)
        assert isinstance(sync, AccountActivitySync)
        assert sync.ledger is ledger
        assert sync.paper is True
        assert sync.min_delay_seconds == 0.25
    finally:
        ledger.close()

    def _boom():
        raise RuntimeError("no ledger")

    broker2 = types.SimpleNamespace(_client=fake_client, get_accounting_ledger=_boom)
    assert run_bot._build_live_account_sync(broker2) is None


def test_run_dual_wires_startup_sync_and_periodic_executor(monkeypatch, tmp_path):
    """run_dual: _build_live_account_sync -> startup sync_once -> executor stamp."""
    import run_bot as rb
    import src.broker as broker_mod
    import src.data as data_mod
    import src.guardrails as guard_mod
    import src.model_io as model_mod
    import src.portfolio_manager as pm_mod
    import src.startup_contract as contract_mod
    import src.strategist as strat_mod
    import src.tactical_executor as exec_mod

    fake_sync = _FakeSync()
    fake_broker = types.SimpleNamespace(get_equity=lambda: 1000.0)

    class _FakeStore:
        def load_from_disk(self):
            return 1

        def is_empty(self):
            return False

    class _FakePolicy:
        profile = "micro_live"
        max_position_size_abs = 1250.0
        daily_loss_limit_abs = 600.0
        max_open_positions = 3
        max_open_positions_explicit = True
        virtual_equity_usd = None

    coverage = types.SimpleNamespace(
        price_coverage=1.0,
        symbols_with_price=["AAPL"],
        symbols_required=["AAPL"],
        feature_coverage=1.0,
        stalest_seconds=0.0,
    )
    captured: dict = {}

    class _FakeExecutor:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self._last_account_sync_at = None
            for key, value in kwargs.items():
                setattr(self, key, value)

        def run_forever(self):
            captured["stamped_at"] = self._last_account_sync_at
            captured["ran"] = True

    class _FakeStratConfig:
        @classmethod
        def from_config(cls):
            return object()

    class _FakeRiskLimits:
        @classmethod
        def from_policy(cls, policy, equity=None, universe_size=None):
            return object()

    monkeypatch.setattr(rb, "_build_live_account_sync", lambda broker: fake_sync)
    monkeypatch.setattr(guard_mod, "resolve_risk_policy", lambda: _FakePolicy())
    monkeypatch.setattr(guard_mod, "verify_promotion_evidence", lambda profile: None)
    monkeypatch.setattr(guard_mod, "resolve_effective_slots", lambda policy, size: 3)
    monkeypatch.setattr(guard_mod, "RiskStateMachine", lambda **kwargs: object())
    monkeypatch.setattr(guard_mod, "RiskLimits", _FakeRiskLimits)
    monkeypatch.setattr(data_mod, "PointInTimeFeatureStore", lambda path: _FakeStore())
    monkeypatch.setattr(model_mod, "ModelRegistry", lambda *a, **k: object())
    monkeypatch.setattr(
        contract_mod,
        "verify_live_startup_contract",
        lambda **kwargs: types.SimpleNamespace(
            registry_roles=("expected_return",), coverage=coverage
        ),
    )
    monkeypatch.setattr(broker_mod, "Broker", lambda: fake_broker)
    monkeypatch.setattr(strat_mod, "InterdayStrategist", lambda **kwargs: object())
    monkeypatch.setattr(strat_mod, "StrategistConfig", _FakeStratConfig)
    monkeypatch.setattr(pm_mod, "PortfolioManager", lambda **kwargs: object())
    monkeypatch.setattr(exec_mod, "TacticalExecutor", _FakeExecutor)

    rb.run_dual()
    assert fake_sync.calls == 1  # startup sync_once ran exactly once
    assert captured["account_sync"] is fake_sync
    assert captured["account_sync_interval_seconds"] == config.ACCOUNT_SYNC_INTERVAL_SECONDS
    assert captured["ran"] is True
    assert captured["stamped_at"] is not None  # stamped on successful startup sync


# ---------------------------------------------------------------------------
# T2.3 -- watchdog news / dashboard / venues-runner / scoped truth
# ---------------------------------------------------------------------------


def test_watchdog_is_stdlib_only():
    tree = ast.parse((PROJECT_ROOT / "ops" / "watchdog.py").read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.split(".")[0])
    stdlib = set(sys.stdlib_module_names)
    assert "config" not in imported
    assert "src" not in imported
    assert imported <= stdlib, f"non-stdlib imports: {imported - stdlib}"


def test_watchdog_defaults():
    assert watchdog.DEFAULT_VENUES_UNIT == "financebot-venues-runner.service"
    assert watchdog.DEFAULT_NEWS_STATUS_FILE == "live_news_status.json"
    assert str(watchdog.NEWS_STATUS_MAX_AGE) == "0:30:00"
    assert watchdog.DEFAULT_DASHBOARD_UNIT == "financebot-dashboard.service"
    assert watchdog.DEFAULT_DASHBOARD_HEALTH_URL == "http://127.0.0.1:8501/_stcore/health"
    assert watchdog.DEFAULT_DASHBOARD_HEALTH_TIMEOUT == 5.0


def _news_snap(**overrides):
    base = {
        "now": NOW,
        "status_present": True,
        "status_valid": True,
        "healthy_flag": True,
        "updated_at": NOW - timedelta(minutes=5),
        "news_jsonl_bytes": 100,
        "errors": (),
    }
    base.update(overrides)
    return watchdog.NewsHealthSnapshot(**base)


def test_evaluate_news_health_pass_and_fail_closed():
    ok = watchdog.evaluate_news_health(_news_snap())
    assert ok.severity == "ok" and ok.exit_code == 0 and ok.healthy is True

    cases = [
        (_news_snap(status_present=False, status_valid=False, healthy_flag=None, updated_at=None, news_jsonl_bytes=100), "news_status_missing"),
        (_news_snap(status_valid=False, healthy_flag=None, updated_at=None), "news_status_corrupt"),
        (_news_snap(healthy_flag=False), "news_pipeline_unhealthy"),
        (_news_snap(healthy_flag=None), "news_pipeline_unhealthy"),
        (_news_snap(updated_at=NOW - timedelta(minutes=31)), "news_status_stale"),
        (_news_snap(news_jsonl_bytes=0), "news_jsonl_empty"),
    ]
    for snap, reason in cases:
        verdict = watchdog.evaluate_news_health(snap)
        assert verdict.severity == "critical", (reason, verdict)
        assert verdict.exit_code == 2
        assert reason in verdict.reasons

    future = watchdog.evaluate_news_health(_news_snap(updated_at=NOW + timedelta(minutes=5)))
    assert future.severity == "warn" and future.exit_code == 1
    assert "news_future_timestamp" in future.reasons


def _write_news_status(models: Path, *, healthy=True, updated=None, raw=None):
    models.mkdir(parents=True, exist_ok=True)
    status = models / "live_news_status.json"
    if raw is not None:
        status.write_text(raw, encoding="utf-8")
    else:
        status.write_text(
            json.dumps(
                {
                    "updated_at": (updated or NOW).isoformat(),
                    "healthy": healthy,
                    "errors": [],
                    "counts": {},
                }
            ),
            encoding="utf-8",
        )
    return status


def test_collect_news_snapshot_pass_missing_corrupt_stale_empty(tmp_path):
    models = tmp_path / "models"
    news_dir = tmp_path / "data" / "feature_store"
    news_dir.mkdir(parents=True)
    (news_dir / "news.jsonl").write_bytes(b'{"event_id":"x"}\n')
    _write_news_status(models, updated=NOW - timedelta(minutes=2))
    snap, diag = watchdog.collect_news_snapshot(now=NOW, models_dir=models)
    assert snap.status_present and snap.status_valid and snap.healthy_flag is True
    assert snap.news_jsonl_bytes > 0
    assert watchdog.evaluate_news_health(snap).severity == "ok"
    assert diag["mode"] == "live"

    # Stale
    _write_news_status(models, updated=NOW - timedelta(minutes=45))
    snap2, _ = watchdog.collect_news_snapshot(now=NOW, models_dir=models)
    assert "news_status_stale" in watchdog.evaluate_news_health(snap2).reasons

    # Corrupt
    _write_news_status(models, raw="{oops")
    snap3, _ = watchdog.collect_news_snapshot(now=NOW, models_dir=models)
    assert snap3.status_valid is False
    assert "news_status_corrupt" in watchdog.evaluate_news_health(snap3).reasons

    # Missing
    (models / "live_news_status.json").unlink()
    snap4, _ = watchdog.collect_news_snapshot(now=NOW, models_dir=models)
    assert snap4.status_present is False
    assert "news_status_missing" in watchdog.evaluate_news_health(snap4).reasons

    # Empty news.jsonl with an otherwise fresh healthy status
    _write_news_status(models, updated=NOW - timedelta(minutes=2))
    (news_dir / "news.jsonl").write_bytes(b"")
    snap5, _ = watchdog.collect_news_snapshot(now=NOW, models_dir=models)
    assert snap5.news_jsonl_bytes == 0
    assert "news_jsonl_empty" in watchdog.evaluate_news_health(snap5).reasons

    # Drill-safe silence
    snap6, diag6 = watchdog.collect_news_snapshot(
        now=NOW, models_dir=models, simulate_silence=timedelta(minutes=31)
    )
    assert diag6["mode"] == "drill"
    assert "news_status_stale" in watchdog.evaluate_news_health(snap6).reasons


def _dash_snap(**overrides):
    base = {
        "now": NOW,
        "service_active": True,
        "http_ok": True,
        "http_status": 200,
        "http_body": "ok",
        "service_state_known": True,
    }
    base.update(overrides)
    return watchdog.DashboardHealthSnapshot(**base)


def test_evaluate_dashboard_health_pass_and_fail_closed():
    ok = watchdog.evaluate_dashboard_health(_dash_snap())
    assert ok.severity == "ok" and ok.exit_code == 0

    cases = [
        (_dash_snap(service_active=None, service_state_known=False), "dashboard_cannot_determine_service_state"),
        (_dash_snap(service_active=None), "dashboard_cannot_determine_service_state"),
        (_dash_snap(service_active=False), "dashboard_service_inactive"),
        (_dash_snap(http_ok=False, http_status=503, http_body="error"), "dashboard_health_check_failed"),
        (_dash_snap(http_ok=True, http_status=500, http_body="ok"), "dashboard_health_check_failed"),
        (_dash_snap(http_ok=True, http_status=200, http_body="not ok"), "dashboard_health_check_failed"),
        (_dash_snap(http_ok=False, http_status=None, http_body=""), "dashboard_health_check_failed"),
    ]
    for snap, reason in cases:
        verdict = watchdog.evaluate_dashboard_health(snap)
        assert verdict.severity == "critical", (reason, verdict)
        assert verdict.exit_code == 2
        assert reason in verdict.reasons


def test_probe_dashboard_health_injectable_zero_network():
    assert watchdog.probe_dashboard_health(http_get=lambda url, timeout=5: (200, "ok")) == (True, 200, "ok")
    assert watchdog.probe_dashboard_health(http_get=lambda url, timeout=5: (503, "error")) == (False, 503, "error")
    assert watchdog.probe_dashboard_health(http_get=lambda url, timeout=5: (200, "nope")) == (False, 200, "nope")

    def _boom(url, timeout=5):
        raise TimeoutError("timed out")

    assert watchdog.probe_dashboard_health(http_get=_boom) == (False, None, "")


def _fake_systemctl(tmp_path: Path, state: str) -> str:
    script = tmp_path / "systemctl-fake"
    script.write_text(f"#!/bin/sh\necho {state}\n", encoding="utf-8")
    script.chmod(0o755)
    return str(script)


def test_collect_dashboard_snapshot_live_pass_and_inactive(tmp_path):
    snap, diag = watchdog.collect_dashboard_snapshot(
        now=NOW,
        systemctl=_fake_systemctl(tmp_path, "active"),
        http_get=lambda url, timeout=5: (200, "ok"),
    )
    assert snap.service_active is True and snap.http_ok is True
    assert watchdog.evaluate_dashboard_health(snap).severity == "ok"
    assert diag["mode"] == "live"

    snap2, _ = watchdog.collect_dashboard_snapshot(
        now=NOW,
        systemctl=_fake_systemctl(tmp_path, "inactive"),
        http_get=lambda url, timeout=5: (200, "ok"),
    )
    assert "dashboard_service_inactive" in watchdog.evaluate_dashboard_health(snap2).reasons

    snap3, diag3 = watchdog.collect_dashboard_snapshot(
        now=NOW, systemctl=_fake_systemctl(tmp_path, "active"), simulate_silence=timedelta(minutes=31)
    )
    assert diag3["mode"] == "drill"
    assert watchdog.evaluate_dashboard_health(snap3).severity == "critical"


def test_read_state_files_discovers_scoped_ledger_when_unscoped_absent(tmp_path):
    models = tmp_path / "models"
    models.mkdir(parents=True)
    scoped = models / "account_ledger.paper-acct-7.db"
    scoped.write_bytes(b"db")
    stamp = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    os.utime(scoped, (stamp.timestamp(), stamp.timestamp()))
    reading = watchdog.read_state_files(models_dir=models)
    assert reading.broker_truth_last is not None
    assert abs(reading.broker_truth_last.timestamp() - stamp.timestamp()) < 1.0
    assert any("account_ledger.paper-acct-7.db" in item for item in reading.detail)


def test_watchdog_cli_defaults_and_env_toggles(monkeypatch):
    for name in (
        "FINANCEBOT_WATCHDOG_CHECK_VENUES",
        "FINANCEBOT_WATCHDOG_CHECK_NEWS",
        "FINANCEBOT_WATCHDOG_CHECK_DASHBOARD",
    ):
        monkeypatch.delenv(name, raising=False)
    args = watchdog.build_parser().parse_args(["--once"])
    assert args.check_venues is False
    assert args.check_news is False
    assert args.check_dashboard is False
    assert args.venues_unit == "financebot-venues-runner.service"
    assert args.dashboard_unit == "financebot-dashboard.service"
    assert args.dashboard_health_url == "http://127.0.0.1:8501/_stcore/health"
    assert args.dashboard_timeout == 5.0
    assert args.news_max_age == timedelta(minutes=30)
    assert args.news_status_path is None

    monkeypatch.setenv("FINANCEBOT_WATCHDOG_CHECK_NEWS", "true")
    monkeypatch.setenv("FINANCEBOT_WATCHDOG_CHECK_DASHBOARD", "true")
    monkeypatch.setenv("FINANCEBOT_WATCHDOG_NEWS_STATUS_PATH", "/tmp/custom.json")
    args2 = watchdog.build_parser().parse_args(["--once"])
    assert args2.check_news is True
    assert args2.check_dashboard is True
    assert args2.news_status_path == "/tmp/custom.json"


def test_watchdog_cli_merges_all_checks_and_bare_preserves_defaults(tmp_path, capsys):
    models = tmp_path / "models"
    models.mkdir(parents=True)
    # Drill mode keeps every collector offline and deterministic.
    code = watchdog.main(
        [
            "--once", "--simulate-silence", "31m",
            "--check-venues", "--check-news", "--check-dashboard",
            "--models-dir", str(models), "--no-alert",
        ]
    )
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 2
    assert payload["venues"] is not None and payload["venues"]["severity"] == "critical"
    assert payload["news"] is not None and payload["news"]["severity"] == "critical"
    assert payload["dashboard"] is not None and payload["dashboard"]["severity"] == "critical"
    assert payload["thresholds"]["news_max_age_seconds"] == 1800.0

    code2 = watchdog.main(
        ["--once", "--simulate-silence", "10m", "--models-dir", "nonexistent", "--no-alert"]
    )
    payload2 = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code2 == 0
    assert payload2["venues"] is None
    assert payload2["news"] is None
    assert payload2["dashboard"] is None
    assert payload2["reasons"] == ["healthy"]


def test_systemd_units_carry_required_directives():
    bot = (DEPLOY / "financebot.service").read_text(encoding="utf-8")
    assert "ExecStart=/opt/financebot/.venv/bin/python /opt/financebot/run_bot.py --engine dual" in bot
    assert "FINANCEBOT_ENGINE=dual" in bot
    assert _unit_keys(DEPLOY / "financebot.service", "Unit")["OnFailure"] == "financebot-alert@%n.service"
    assert _unit_keys(DEPLOY / "financebot.service", "Service")["Restart"] == "on-failure"
    assert "SPEC-W1-13" in bot and "SPEC-W1-14" in bot and "quarantin" in bot.lower()

    for name in ("financebot-curate.service", "financebot-sentiment.service"):
        assert _unit_keys(DEPLOY / name, "Unit")["OnFailure"] == "financebot-alert@%n.service"

    venues = _unit_keys(DEPLOY / "financebot-venues.service", "Service")
    assert venues["ExecStart"] == (
        "/opt/financebot/.venv/bin/python /opt/financebot/ops/offensive_tournament.py "
        "--loop --output-json /opt/financebot/models/tournament_scorecard.json"
    )

    watchdog_text = (DEPLOY / "financebot-watchdog.service").read_text(encoding="utf-8")
    lines = watchdog_text.splitlines()
    env_idx = next(
        i for i, line in enumerate(lines) if "FINANCEBOT_WATCHDOG_CHECK_VENUES=true" in line
    )
    assert "Environment=FINANCEBOT_WATCHDOG_CHECK_VENUES=true" in watchdog_text
    assert "Environment=FINANCEBOT_WATCHDOG_CHECK_NEWS=true" in watchdog_text
    assert "Environment=FINANCEBOT_WATCHDOG_CHECK_DASHBOARD=true" in watchdog_text
    envfile_idx = next(i for i, line in enumerate(lines) if line.startswith("EnvironmentFile="))
    assert env_idx < envfile_idx
    exec_start = _unit_keys(DEPLOY / "financebot-watchdog.service", "Service")["ExecStart"]
    assert exec_start.endswith("/ops/watchdog.py --once")

    for unit in sorted(DEPLOY.glob("*.service")):
        text = unit.read_text(encoding="utf-8")
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            assert stripped != "Restart=always", (unit.name, line)
        # Unescaped %s in a systemd *directive* line (comments explaining the
        # specifier, e.g. in the alert template, are not directives).
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            assert "%s" not in stripped.replace("%%s", ""), (unit.name, line)


def test_ops_and_changelog_record_spec_w7_07c():
    ops = (PROJECT_ROOT / "OPERATIONS.md").read_text(encoding="utf-8")
    changelog = (PROJECT_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "SPEC-W7-07c" in changelog
    assert "SPEC-W7-07c" in ops
    assert "Landed in dev" in ops
    assert "Planned (Phase 1)" not in ops
    assert "run_bot.py --engine dual" in ops
    # Zero hardcoded model names in the new changelog entry (first bullet).
    entry = next(
        line for line in changelog.splitlines() if line.startswith("- **`SPEC-W7-07c`")
    ).lower()
    for banned in ("deepseek/", "muse-ember", "openai/", "gpt-"):
        assert banned not in entry
