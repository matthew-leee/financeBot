"""
Live bot entrypoint.

Run:  python run_bot.py                 # engine from FINANCEBOT_ENGINE or legacy
      python run_bot.py --engine legacy # explicit legacy engine
      python run_bot.py --engine dual   # new dual-horizon engine (strategist +
                                         # tactical executor + risk state machine)

Requires a trained model (run `python train.py` first) and the Windows env vars
APCA_API_KEY_ID / APCA_API_SECRET_KEY.

The dual engine additionally verifies the LIVE STARTUP CONTRACT before any
broker is constructed (SPEC-W1-07): the required model role (`expected_return`)
must be registered and loadable, and enough of the live universe must have a
fresh price plus a complete interday feature row
(`src/startup_contract.py`, thresholds in `config.py`). On failure it prints the
remediation (`python build_feature_store.py`, `python train_dual.py`) and exits
with `SystemExit(1)` before capital is ever reachable.

The safe default remains the legacy engine unless FINANCEBOT_ENGINE=dual or
--engine dual is provided. Paper trading remains the default unless
FINANCEBOT_PAPER=false (or ALPACA_PAPER=false) is explicitly set.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone

import config
from src.execution import run as run_legacy


def _build_live_account_sync(broker) -> object | None:
    """Build the live incremental account-activity sync (SPEC-W7-07c T2.2).

    Obtains the broker's scoped accounting ledger (fail closed with a clear
    log when it is unavailable, so the SGOV sweep keeps failing closed on
    unproven settlement) and binds a read-only ``AccountActivitySync`` to
    the broker's own client. Returns ``None`` when no sync can be built;
    the caller then runs without periodic sync rather than crashing boot.
    The initial startup ``sync_once()`` itself lives in ``run_dual()`` so
    its success can stamp the executor's sync cursor.
    """
    try:
        ledger = broker.get_accounting_ledger()
    except Exception as exc:  # noqa: BLE001 -- RuntimeError or any ledger failure
        print(
            f"[startup] WARNING: account ledger unavailable for periodic "
            f"account sync; SGOV sweep will fail closed: {exc}"
        )
        return None
    if ledger is None:
        print(
            "[startup] WARNING: account ledger is None; periodic account "
            "sync disabled and the SGOV sweep will fail closed."
        )
        return None
    try:
        from src.account_sync import AccountActivitySync

        client = getattr(broker, "_client", None)
        return AccountActivitySync(
            client=client,
            paper=bool(getattr(config, "PAPER", True)),
            ledger=ledger,
            min_delay_seconds=0.25,
        )
    except Exception as exc:  # noqa: BLE001 -- scope mismatch etc. fail closed
        print(f"[startup] WARNING: could not build account sync: {exc}")
        return None


def _resolve_dual_universe() -> tuple[str, ...]:
    """Resolve the live dual-engine universe (T3.3).

    Loads ``active_universe.json`` via ``src.universe.resolve_live_universe()``
    when ``FINANCEBOT_UNIVERSE_FILE`` or ``config.ACTIVE_UNIVERSE_PATH``
    exists on disk; otherwise falls back cleanly to
    ``tuple(config.CORE_UNIVERSE)`` (missing/stale/empty file never raises
    here -- startup-contract / non-strict paths keep existing behaviour).
    """
    import os

    env_file = os.environ.get("FINANCEBOT_UNIVERSE_FILE", "").strip()
    default_path = str(getattr(config, "ACTIVE_UNIVERSE_PATH", "active_universe.json"))
    candidates = [env_file] if env_file else [default_path]
    if not any(os.path.exists(p) for p in candidates if p):
        return tuple(config.CORE_UNIVERSE)
    try:
        from src.universe import resolve_live_universe

        symbols = list(resolve_live_universe())
        if symbols:
            return tuple(symbols)
    except Exception as exc:  # noqa: BLE001 -- paper fallback, never crash here
        print(f"[startup] WARNING: dual universe resolution failed: {exc}; "
              "using config.CORE_UNIVERSE.")
    return tuple(config.CORE_UNIVERSE)


def _build_catalyst_scanner():
    """Build the live ``CatalystScanner`` for ``run_dual()`` (T3.3)."""
    try:
        from src.catalyst_scanner import CatalystScanner

        return CatalystScanner()
    except Exception as exc:  # noqa: BLE001 -- executor runs without catalysts if unavailable
        print(f"[startup] WARNING: could not build CatalystScanner: {exc}")
        return None


def build_system1_gate(
    *,
    feature_store=None,
    enabled=None,
    kill_switch_env=None,
    ledger_path=None,
    kill_file_path=None,
    daily_budget_usd=None,
    model_id=None,
    calibration_store_path=None,
    client=None,
    clock=None,
    events_loader=None,
):
    """Build the production System 1 entry gate (SPEC-W7-07f T5.1).

    Returns ``None`` cleanly when System 1 is disabled (zero DB files
    created, zero API calls).  When enabled, assembles the budget ledger,
    kill switch, client, trigger controller and reliability calibrator
    under exception isolation: any failure logs only the exception type
    (never secrets) and fails closed to ``None``.
    """
    is_enabled = bool(getattr(config, "SYSTEM1_ENABLED", False)) if enabled is None else bool(enabled)
    if not is_enabled:
        return None
    try:
        from src.system1.calibration import ReliabilityCalibrator
        from src.system1.client import SystemOneClient
        from src.system1.kill_switch import SystemOneKillSwitch
        from src.system1.ledger import SystemOneBudgetLedger
        from src.system1.rubrics import SystemOneEntryGate
        from src.system1.triggers import TriggerController

        effective_ledger_path = ledger_path if ledger_path is not None else config.SYSTEM1_LEDGER_PATH
        effective_kill_file_path = kill_file_path if kill_file_path is not None else config.SYSTEM1_KILL_FILE_PATH
        effective_model_id = model_id if model_id is not None else config.SYSTEM1_MODEL
        effective_kill_switch_env = (
            bool(getattr(config, "SYSTEM1_KILL_SWITCH", False))
            if kill_switch_env is None
            else bool(kill_switch_env)
        )
        if daily_budget_usd is None:
            effective_budget = config.SYSTEM1_DAILY_BUDGET_USD
        else:
            effective_budget = config.parse_system1_daily_budget_usd(daily_budget_usd)

        ledger_kwargs = {"daily_limit_usd": effective_budget}
        if clock is not None:
            ledger_kwargs["clock"] = clock
        ledger = SystemOneBudgetLedger(effective_ledger_path, **ledger_kwargs)

        kill_kwargs = {
            "kill_file_path": effective_kill_file_path,
            "ledger": ledger,
            "enabled": True,
            "env_kill_switch": effective_kill_switch_env,
        }
        if clock is not None:
            kill_kwargs["clock"] = clock
        kill_switch = SystemOneKillSwitch(**kill_kwargs)

        if client is not None:
            s1_client = client
        else:
            client_kwargs = {"ledger": ledger, "kill_switch": kill_switch}
            if clock is not None:
                client_kwargs["clock"] = clock
            s1_client = SystemOneClient(**client_kwargs)

        trigger_controller = TriggerController(
            store=feature_store,
            events_loader=events_loader,
            max_calls_per_symbol_per_hour=int(
                getattr(config, "SYSTEM1_MAX_CALLS_PER_SYMBOL_PER_HOUR", 3)
            ),
            max_calls_per_day=int(getattr(config, "SYSTEM1_MAX_CALLS_PER_DAY", 100)),
        )
        # SPEC-W7-07f T5.2: default to the operator calibration store
        # (read-only; creates nothing when missing, auto-loads when present).
        effective_calibration_store_path = (
            calibration_store_path
            if calibration_store_path is not None
            else getattr(
                config, "SYSTEM1_CALIBRATION_STORE_PATH", "models/system1_calibration.jsonl"
            )
        )
        calibrator = ReliabilityCalibrator(
            store_path=effective_calibration_store_path,
            model_id=effective_model_id,
        )
        return SystemOneEntryGate(
            client=s1_client,
            kill_switch=kill_switch,
            triggers_provider=trigger_controller,
            calibrator=calibrator,
            model_id=effective_model_id,
        )
    except Exception as exc:  # noqa: BLE001 -- fail closed, never crash boot
        print(f"[startup] WARNING: System 1 gate unavailable; failing closed: {type(exc).__name__}")
        return None


def run_dual() -> None:
    """Boot the dual-horizon engine: strategist -> executor -> portfolio manager."""
    # Imported lazily so the legacy path never pays for the new engine''s deps.
    from src.broker import Broker
    from src.data import PointInTimeFeatureStore
    from src.guardrails import (
        PromotionEvidenceError,
        RiskLimits,
        RiskStateMachine,
        resolve_effective_slots,
        resolve_risk_policy,
        verify_promotion_evidence,
    )
    from src.model_io import ModelArtifactError, ModelRegistry
    from src.portfolio_manager import PortfolioManager
    from src.startup_contract import (
        StartupContractError,
        verify_live_startup_contract,
    )
    from src.strategist import InterdayStrategist, StrategistConfig
    from src.tactical_executor import TacticalExecutor

    # SPEC-W7-01 item 3: resolve the IMMUTABLE risk policy once, before any
    # broker exists, and enforce the evidence gate. The dual engine previously
    # handed raw config defaults ($5 order cap / -$10 daily loss) to the risk
    # machine even when an offensive/growth profile was selected.
    policy = resolve_risk_policy()
    try:
        verify_promotion_evidence(policy.profile)
    except PromotionEvidenceError as exc:
        print(f"[startup] ABORT -- {exc}")
        raise SystemExit(1)
    # SPEC-W7-07b T1.2: uncapped universe-following slots (explicit owner
    # FINANCEBOT_MAX_OPEN_POSITIONS wins via resolve_effective_slots).
    import dataclasses as _dataclasses

    startup_core_universe = _resolve_dual_universe()
    active_core_universe = startup_core_universe
    if bool(getattr(config, "APEX_STRATEGY_ENABLED", True)):
        from src.apex_strategy import DEFAULT_MACRO_PILLARS, DEFAULT_MR_SYMBOLS, is_banned_alpaca_symbol

        apex_syms = list(dict.fromkeys(list(DEFAULT_MACRO_PILLARS) + list(DEFAULT_MR_SYMBOLS)))
        merged_u = list(
            dict.fromkeys(
                apex_syms + [s for s in startup_core_universe if not is_banned_alpaca_symbol(s)]
            )
        )
        active_core_universe = tuple(merged_u)
    _universe_size = len(active_core_universe)
    effective_slots = resolve_effective_slots(policy, _universe_size)
    if effective_slots != int(policy.max_open_positions):
        policy = _dataclasses.replace(policy, max_open_positions=effective_slots)
    print(
        f"[startup] Risk profile '{policy.profile}': order cap "
        f"{policy.max_position_size_abs:.2f}, daily loss "
        f"-{policy.daily_loss_limit_abs:.2f}, slots {policy.max_open_positions}."
    )
    if effective_slots == _universe_size and not bool(
        getattr(policy, "max_open_positions_explicit", False)
    ):
        print(
            f"[startup] slots follow universe -> max_open_positions={effective_slots}"
        )
    if getattr(policy, "virtual_equity_usd", None) is not None:
        print(f"[startup] virtual equity configured: {policy.virtual_equity_usd}")

    feature_store = PointInTimeFeatureStore(config.FEATURE_STORE_PATH)

    # Hydrate the persisted point-in-time state produced by
    # build_feature_store.py / research ingestion. A missing or corrupt file
    # fails closed: the store stays empty and the gate below aborts.
    loader = getattr(feature_store, "load_from_disk", None)
    loaded_records = 0
    if callable(loader):
        try:
            loaded_records = int(loader() or 0)
        except Exception as exc:  # noqa: BLE001 -- never boot on a broken store
            print(f"[startup] Feature store load failed: {exc}")
            loaded_records = 0

    # Fail closed BEFORE constructing a broker or an order loop: an empty feature
    # store can only emit empty allocations. Refuse to run rather than trade on
    # nothing.
    if feature_store.is_empty():
        print(
            "[startup] ABORT -- dual execution requires a populated persisted "
            "point-in-time feature store, but it is empty. Run "
            "`python build_feature_store.py` first (then `python train_dual.py`), "
            "or run with FINANCEBOT_ENGINE=legacy."
        )
        raise SystemExit(1)
    print(f"[startup] Dual engine: {loaded_records} PIT records loaded.")

    # Fail closed BEFORE any capital is reachable: prove the required live model
    # roles are registered/loadable AND that enough of the universe has a fresh
    # price plus a complete interday feature row (SPEC-W1-07). Registry failures
    # (missing/corrupt artifact, unreadable directory) and contract failures all
    # abort here, while no Broker object exists yet.
    try:
        from pathlib import Path as _Path

        model_registry = ModelRegistry(config.MODEL_REGISTRY_DIR)
        contract = verify_live_startup_contract(
            feature_store=feature_store,
            model_registry=model_registry,
            symbols=list(startup_core_universe) + list(config.HEDGE_UNIVERSE),
            as_of=datetime.now(timezone.utc),
            allow_closed_market_equity_close=True,
            hourly_bar_grace_seconds=3600,
            require_live_news=True,
            news_jsonl_path=_Path(config.FEATURE_STORE_PATH) / "news.jsonl",
            live_news_status_path=_Path("models/live_news_status.json"),
        )
    except (StartupContractError, ModelArtifactError, OSError) as exc:
        print(f"[startup] ABORT -- live startup contract failed: {exc}")
        print(
            "[startup] ABORT -- no broker was constructed and no order loop was "
            "started. Remedy: run `python ops/intel_collector.py --once` (live "
            "news), `python build_feature_store.py` (fresh point-in-time data), "
            "and `python train_dual.py` (required model roles), then re-run "
            "`python run_bot.py --engine dual`."
        )
        raise SystemExit(1)
    coverage = contract.coverage
    print(
        "[startup] Live contract OK -- roles "
        f"{list(contract.registry_roles)}; price coverage "
        f"{coverage.price_coverage:.0%} "
        f"({len(coverage.symbols_with_price)}/{len(coverage.symbols_required)}), "
        f"feature coverage {coverage.feature_coverage:.0%}, stalest price "
        f"{coverage.stalest_seconds:.0f}s."
    )

    broker = Broker()
    # Boot equity resolves the percentage legs of the policy (e.g.
    # offensive_micro: min(0.25 * equity, $1,250) per order and a -6% daily
    # breaker capped at -$600). An unknown equity keeps the ABSOLUTE caps and
    # the pre-trade exposure gate still refuses risk increases on unknown
    # equity.
    boot_equity = broker.get_equity()
    # T3.3: always pass the active universe through. The signature check
    # keeps legacy test doubles exposing a zero-arg ``from_config()``
    # working (production ``from_config`` accepts ``core_universe``).
    try:
        import inspect as _inspect

        _params = _inspect.signature(StrategistConfig.from_config).parameters
        _supports_core = "core_universe" in _params or any(
            p.kind == _inspect.Parameter.VAR_KEYWORD for p in _params.values()
        )
    except (TypeError, ValueError):
        _supports_core = True
    if _supports_core:
        strategist_cfg = StrategistConfig.from_config(core_universe=active_core_universe)
    else:
        strategist_cfg = StrategistConfig.from_config()  # type: ignore[call-arg]
    if bool(getattr(config, "APEX_STRATEGY_ENABLED", True)):
        from src.apex_strategy import ApexStrategist

        strategist = ApexStrategist(
            config=strategist_cfg,
            feature_store=feature_store,
            model_registry=model_registry,
        )
        print("[startup] Strategy engine: ApexStack v1 (All-Weather RP Trend + Liquidity MR + SGOV floor)")
    else:
        strategist = InterdayStrategist(
            config=strategist_cfg,
            feature_store=feature_store,
            model_registry=model_registry,
        )
    portfolio_manager = PortfolioManager(broker=broker)
    risk_machine = RiskStateMachine(
        limits=RiskLimits.from_policy(
            policy, equity=boot_equity, universe_size=len(active_core_universe)
        )
    )
    # SPEC-W7-07c T2.2: live scoped-ledger sync. Startup sync runs inside
    # exception isolation (a transient broker failure must not kill boot);
    # on success its timestamp is stamped on the executor so pass 1 does
    # not immediately double-sync.
    account_sync = _build_live_account_sync(broker)
    startup_sync_at = None
    if account_sync is not None:
        try:
            account_sync.sync_once()  # type: ignore[attr-defined]
            startup_sync_at = datetime.now(timezone.utc)
        except Exception as exc:  # noqa: BLE001 -- periodic sync will retry
            print(
                f"[startup] WARNING: initial account ledger sync failed; "
                f"periodic sync will retry: {exc}"
            )
    system1_gate = build_system1_gate(feature_store=feature_store)
    executor = TacticalExecutor(
        strategist=strategist,
        portfolio_manager=portfolio_manager,
        feature_store=feature_store,
        risk_machine=risk_machine,
        broker=broker,
        system1_gate=system1_gate,
        loop_interval_seconds=config.LOOP_INTERVAL_SECONDS,
        allocation_refresh_interval=timedelta(seconds=config.ALLOCATION_STALE_SECONDS),
        live_market_data_refresh=True,
        account_sync=account_sync,
        account_sync_interval_seconds=config.ACCOUNT_SYNC_INTERVAL_SECONDS,
        risk_policy=policy,
        enable_universe_hot_reload=True,
        sentiment_path=config.DAILY_SENTIMENT_PATH,
        catalyst_scanner=_build_catalyst_scanner(),
    )
    if startup_sync_at is not None:
        executor._last_account_sync_at = startup_sync_at
    executor.run_forever()


def _gate_legacy_profile() -> None:
    """
    Startup gate: promotion-gated risk profiles must show earned evidence.

    Resolves the immutable policy (also validating all env overrides) and, for
    evidence-gated profiles like growth_live, verifies the operator-local
    trade logs prove a qualifying track record BEFORE any broker is built.
    Fails closed with SystemExit(1) -- identical philosophy to the dual
    engine's empty-store gate.
    """
    from src.guardrails import (
        PromotionEvidenceError,
        resolve_risk_policy,
        verify_promotion_evidence,
    )

    policy = resolve_risk_policy()
    try:
        verify_promotion_evidence(policy.profile)
    except PromotionEvidenceError as exc:
        print(f"[startup] ABORT -- {exc}")
        raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description="financeBot live entrypoint")
    parser.add_argument(
        "--engine",
        choices=("legacy", "dual"),
        default=config.ENGINE,
        help="Which trading engine to run (default: FINANCEBOT_ENGINE or legacy).",
    )
    args = parser.parse_args()

    if args.engine == "dual":
        run_dual()
    else:
        _gate_legacy_profile()
        run_legacy()


if __name__ == "__main__":
    main()
