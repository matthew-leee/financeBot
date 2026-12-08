"""
Guardrail enforcement -- the non-negotiable safety layer.

Nothing in the signal/model path is allowed to bypass these functions. They are
deliberately simple and boring: clamp size, count positions, and trip the daily
loss circuit breaker with a hard sys.exit().
"""

from __future__ import annotations

import json
import math
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone

import config


def clamp_position_size(
    desired_notional: float,
    price: float,
    *,
    max_notional: float | None = None,
) -> float:
    """
    Return an order quantity whose notional never exceeds the effective cap.

    The clamp is applied to notional first (the thing we actually care about),
    then converted to quantity. AI/model logic can *request* anything; it gets
    capped here, full stop.

    ``max_notional`` is an additive, backward-compatible override: when omitted
    the hard-coded ``config.MAX_POSITION_SIZE`` is used, so existing callers keep
    their exact behavior. The hardened live loop passes a resolved risk-policy
    position cap instead.
    """
    if price <= 0:
        return 0.0
    cap = config.MAX_POSITION_SIZE if max_notional is None else float(max_notional)
    capped_notional = min(float(desired_notional), cap)
    if capped_notional <= 0:
        return 0.0
    raw_qty = capped_notional / price
    # Floor instead of round: rounding up can exceed the hard notional cap by a
    # few micros, which violates the guardrail in exactly the wrong direction.
    return math.floor(raw_qty * 1_000_000) / 1_000_000


def can_open_new_position(
    open_position_count: int,
    *,
    max_positions: int | None = None,
) -> bool:
    """Refuse to exceed the hard cap on concurrent positions.

    ``max_positions`` is an additive override; omitting it preserves the legacy
    ``config.MAX_OPEN_POSITIONS`` behavior exactly.
    """
    cap = config.MAX_OPEN_POSITIONS if max_positions is None else int(max_positions)
    return open_position_count < cap


# ---------------------------------------------------------------------------
# Daily loss circuit breaker (rolling 24h)
# ---------------------------------------------------------------------------

class LegacyStateFileError(RuntimeError):
    """``config.STATE_PATH`` exists but cannot be trusted (fail closed).

    The legacy rolling-24h breaker anchors its window in ``bot_state.json``. An
    unreadable/corrupt anchor file used to be swallowed and treated as "no state
    yet", which silently restarted the loss window from *today's* equity -- i.e.
    a loss that already happened could never fire the breaker (SPEC-W1-10).
    Callers must treat this exactly like a tripped breaker, never as a fresh
    window.
    """


def _atomic_write_json(path: str | os.PathLike[str], payload: dict) -> None:
    """Durably replace ``path`` with ``payload``: temp + ``fsync`` + ``os.replace``.

    A reader (or a ``kill -9``) therefore sees either the previous complete file
    or the new complete file, never a truncated one. Raises on any failure, and
    the temp file is always cleaned up.
    """
    target = os.fspath(path)
    directory = os.path.dirname(target)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp_path = f"{target}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _parse_anchor_ts(value: object) -> datetime:
    """Parse a persisted legacy anchor timestamp; raise ``ValueError`` on doubt."""
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"anchor_ts must be timezone-aware: {value!r}")
    return parsed


# SPEC-W1-10: the legacy window is a *rolling series* of equity samples, not a
# single scalar that gets reset the moment it turns 24h old. A reset-before-check
# ordering silently discarded a real breach exactly at the window boundary.
LEGACY_WINDOW = timedelta(hours=24)
# Retention floor: samples older than 25h are pruned, except the one anchoring
# the live window (pruning must never move the anchor, invariant I3).
LEGACY_SAMPLE_FLOOR = timedelta(hours=25)


def _as_utc(moment: datetime | None) -> datetime:
    """Return ``moment`` as an aware UTC datetime (``None`` = now, naive = UTC)."""
    if moment is None:
        return datetime.now(timezone.utc)
    if moment.tzinfo is None or moment.utcoffset() is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _coerce_equity(value: object) -> float | None:
    """Return ``value`` as a finite float, or ``None`` when it is unusable."""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _load_state() -> dict:
    """Read ``config.STATE_PATH``; never silently degrade a corrupt file.

    Returns ``{}`` only when the file genuinely does not exist (a fresh boot
    where an anchor is legitimately written for the first time). An existing
    file that is unreadable, not valid JSON, not a JSON object, or that carries
    a non-numeric/non-finite ``anchor_equity``, an unparseable ``anchor_ts``, or
    a malformed ``equity_samples`` series raises :class:`LegacyStateFileError`
    so the breaker fails closed instead of restarting the loss window from
    today's equity.
    """
    path = config.STATE_PATH
    if not os.path.exists(path):
        return {}
    try:
        if os.path.isdir(path):
            raise IsADirectoryError(f"{path} is a directory")
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:  # noqa: BLE001 -- every read failure is corruption
        raise LegacyStateFileError(
            f"{path} is unreadable or not valid JSON "
            f"({type(exc).__name__}: {exc})"
        ) from exc
    if not isinstance(data, dict):
        raise LegacyStateFileError(
            f"{path} must contain a JSON object, got {type(data).__name__}"
        )
    raw_anchor = data.get("anchor_equity")
    if raw_anchor is not None:
        try:
            anchor = float(raw_anchor)
        except (TypeError, ValueError) as exc:
            raise LegacyStateFileError(
                f"{path} has a non-numeric anchor_equity: {raw_anchor!r}"
            ) from exc
        if not math.isfinite(anchor):
            raise LegacyStateFileError(
                f"{path} has a non-finite anchor_equity: {raw_anchor!r}"
            )
    raw_ts = data.get("anchor_ts")
    if raw_ts is not None:
        try:
            _parse_anchor_ts(raw_ts)
        except (TypeError, ValueError) as exc:
            raise LegacyStateFileError(
                f"{path} has an invalid anchor_ts: {raw_ts!r}"
            ) from exc
    raw_samples = data.get("equity_samples")
    if raw_samples is not None:
        if not isinstance(raw_samples, list):
            raise LegacyStateFileError(
                f"{path} has a non-list equity_samples: "
                f"{type(raw_samples).__name__}"
            )
        for index, item in enumerate(raw_samples):
            if not isinstance(item, dict):
                raise LegacyStateFileError(
                    f"{path} equity_samples[{index}] is not an object: {item!r}"
                )
            try:
                _parse_anchor_ts(item.get("ts"))
            except (TypeError, ValueError) as exc:
                raise LegacyStateFileError(
                    f"{path} equity_samples[{index}] has an invalid ts: "
                    f"{item.get('ts')!r}"
                ) from exc
            if _coerce_equity(item.get("equity")) is None:
                raise LegacyStateFileError(
                    f"{path} equity_samples[{index}] has a non-finite equity: "
                    f"{item.get('equity')!r}"
                )
    return data


def _save_state(state: dict) -> None:
    """Atomically persist the legacy anchor state (temp + fsync + replace).

    Raises on failure: callers must treat an unwritable anchor file as a
    fail-closed condition rather than an untracked loss window.
    """
    _atomic_write_json(config.STATE_PATH, state)


def _equity_samples(state: dict) -> list[dict]:
    """Copy of the persisted rolling samples (never mutate the loaded state)."""
    raw = state.get("equity_samples")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _sample_ts(item: object) -> datetime | None:
    """Parse one persisted sample's timestamp (``None`` when unusable)."""
    if not isinstance(item, dict):
        return None
    try:
        return _as_utc(_parse_anchor_ts(item.get("ts")))
    except (TypeError, ValueError):
        return None


def _window_candidates(state: dict) -> list[tuple[datetime, float]]:
    """Every persisted ``(ts, equity)`` pair the 24h window may anchor on.

    Both the rolling ``equity_samples`` series and the scalar
    ``anchor_ts``/``anchor_equity`` pair are candidates: a fixture (or an older
    deployment) that only wrote the scalar anchor must still anchor the window
    correctly, and a fixture that only wrote samples works the same way.
    """
    candidates: list[tuple[datetime, float]] = []
    for item in _equity_samples(state):
        ts = _sample_ts(item)
        equity = _coerce_equity(item.get("equity"))
        if ts is not None and equity is not None:
            candidates.append((ts, equity))
    raw_ts = state.get("anchor_ts")
    if raw_ts is not None:
        try:
            anchor_ts = _as_utc(_parse_anchor_ts(raw_ts))
        except (TypeError, ValueError):
            anchor_ts = None
        anchor_equity = _coerce_equity(state.get("anchor_equity"))
        if anchor_ts is not None and anchor_equity is not None:
            candidates.append((anchor_ts, anchor_equity))
    return candidates


def _select_anchor(
    state: dict, now: datetime
) -> tuple[datetime, float, bool] | None:
    """Return ``(anchor_ts, anchor_equity, window_complete)`` for ``now``.

    Contract (SPEC-W1-10, identical to the dual engine):

    * the GREATEST sample with ``ts <= now - 24h`` -> complete window;
    * else the OLDEST sample with ``now - 24h < ts <= now`` -> partial window
      (``window_complete=False``: the loss limit is still evaluated, but the
      pass may not open new exposure);
    * else ``None`` -> no history at all, so there is nothing to compare
      against and new entries must be denied.

    Samples stamped in the future (a backwards clock step) are ignored rather
    than trusted, so skew can never fabricate a complete window.
    """
    cutoff = now - LEGACY_WINDOW
    prior = [pair for pair in _window_candidates(state) if pair[0] <= now]
    at_or_before_cutoff = [pair for pair in prior if pair[0] <= cutoff]
    if at_or_before_cutoff:
        ts, equity = max(at_or_before_cutoff, key=lambda pair: pair[0])
        return ts, equity, True
    if prior:
        ts, equity = min(prior, key=lambda pair: pair[0])
        return ts, equity, False
    return None


def resolve_window_anchor(state: dict, now: datetime) -> tuple[float | None, bool]:
    """Resolve ``(anchor_equity, window_complete)`` from loaded state."""
    selected = _select_anchor(state, now)
    if selected is None:
        return None, False
    return float(selected[1]), selected[2]


def load_equity_window(*, now: datetime | None = None) -> tuple[float | None, bool]:
    """Load ``config.STATE_PATH`` and resolve the 24h anchor WITHOUT writing.

    This is the SPEC-W1-10 ordering fix: callers must evaluate the loss limit
    against the anchor returned here *before* :func:`record_equity_sample`
    advances the series. Rotating the anchor first is what used to turn a real
    ``1000 -> 900`` breach at a 25h-old anchor into ``PnL = 0``.

    Raises :class:`LegacyStateFileError` when the artifact is corrupt (fail
    closed) and ``OSError``/``ValueError``/``TypeError`` for any other read
    failure; callers must treat all of them as "the limit cannot be evaluated".
    """
    return resolve_window_anchor(_load_state(), _as_utc(now))


def record_equity_sample(current_equity: float, *, now: datetime | None = None) -> None:
    """Append the current equity to the rolling series and advance the anchor.

    Called only AFTER the 24h loss limit has been evaluated
    (:func:`check_circuit_breaker`, ``execution._enforce_circuit_breaker``), so
    advancing the window can never erase a breach.

    Samples older than 25h are pruned, except the sample that anchors the live
    window, which is always kept so pruning can never lengthen or void the
    window (invariant I3). A sample already stored at exactly ``now`` is
    replaced (a retried loop pass), so retries cannot fabricate history.

    Raises :class:`LegacyStateFileError` when the persisted file exists but is
    corrupt (the file is left untouched for forensics) and propagates any write
    failure. Callers must fail closed: an anchor that cannot be read or written
    means the 24h loss limit cannot be evaluated at all.
    """
    moment = _as_utc(now)
    equity = _coerce_equity(current_equity)
    state = _load_state()
    samples = _equity_samples(state)

    if equity is not None:
        stamp = moment.isoformat()
        samples = [item for item in samples if _sample_ts(item) != moment]
        samples.append({"ts": stamp, "equity": equity})

    stamped: list[tuple[datetime, dict]] = []
    for item in samples:
        ts = _sample_ts(item)
        if ts is not None:  # unusable entries are dropped, never trusted
            stamped.append((ts, item))
    stamped.sort(key=lambda pair: pair[0])

    merged = dict(state)
    merged["equity_samples"] = [item for _ts, item in stamped]
    selected = _select_anchor(merged, moment)
    anchor_ts = None if selected is None else selected[0]

    floor = moment - LEGACY_SAMPLE_FLOOR
    kept = [
        item
        for ts, item in stamped
        if ts >= floor or (anchor_ts is not None and ts == anchor_ts)
    ]
    merged["equity_samples"] = kept
    if selected is not None:
        # Keep the scalar pair in sync for operators/backwards compatibility: it
        # mirrors the sample the next evaluation will anchor on, never a freshly
        # invented "today" anchor that would hide a loss.
        merged["anchor_ts"] = selected[0].isoformat()
        merged["anchor_equity"] = float(selected[1])
    _save_state(merged)


def record_equity_anchor(current_equity: float) -> None:
    """Record one equity sample and (re)anchor the rolling 24h window.

    Legacy entry point kept for existing callers/tests. It no longer blindly
    resets a 24h-old anchor: it appends to the rolling series
    (:func:`record_equity_sample`), so repeated calls build real history and a
    window boundary can never erase a breach.
    """
    record_equity_sample(current_equity)


def _persist_trip_before_exit(
    pnl: float | None, limit: float, *, reason: str | None = None
) -> None:
    """Durably persist a breaker trip, then ``sys.exit(1)`` (SPEC-W1-14 I1).

    A persistence failure must never block the stop order: if neither the
    primary risk state nor the companion latch could be written, the emergency
    sentinel remains, and the exit still happens.
    """
    try:
        breaker = persist_breaker_trip(pnl=pnl, limit=limit, trip_reason=reason)
        print(
            f"[risk] breaker trip #{breaker.get('trip_count')} persisted "
            f"(quarantine_until={breaker.get('quarantine_until')}, "
            f"profile -> {breaker.get('step_down_profile')})."
        )
    except Exception as exc:  # noqa: BLE001 -- never block the stop order
        print(
            f"[CIRCUIT BREAKER] WARNING: breaker trip state NOT persisted "
            f"({exc}); quarantine cannot be guaranteed for the next boot."
        )
    sys.exit(1)


def check_circuit_breaker(
    current_equity: float,
    *,
    loss_limit: float | None = None,
    now: datetime | None = None,
) -> None:
    """
    Compare current equity to the rolling 24h anchor. If the drawdown breaches
    the loss limit, shut the whole process down immediately.

    sys.exit() is intentional and required by the guardrail spec: a tripped
    breaker means "stop trading NOW", not "log and keep going".

    ``loss_limit`` is an additive override (a NEGATIVE threshold). Omitting it
    preserves the legacy ``config.DAILY_LOSS_LIMIT`` behavior exactly. The
    hardened live loop passes a dynamically resolved, anchor-relative threshold.
    ``now`` is injectable so the 24h boundary can be tested deterministically.

    Ordering is part of the contract (SPEC-W1-10):

    1. load the persisted state and resolve the comparison anchor FIRST;
    2. evaluate the limit against it -- for a complete *and* a partial window;
    3. only then append today's sample and advance the anchor.

    Doing (3) first is what used to rotate a 25h-old ``1000`` anchor into a
    fresh ``900 -> 900`` "no loss" window, letting the process keep trading
    straight through a real breach at the boundary.

    A corrupt/unreadable anchor file is NOT a fresh window: the trip is
    persisted (so the next boot stays quarantined) and the process exits.
    """
    limit = config.DAILY_LOSS_LIMIT if loss_limit is None else float(loss_limit)
    moment = _as_utc(now)

    try:
        anchor_equity, _window_complete = load_equity_window(now=moment)
    except (LegacyStateFileError, OSError, ValueError, TypeError) as exc:
        print(
            f"[CIRCUIT BREAKER] legacy anchor state at {config.STATE_PATH} cannot "
            f"be trusted ({exc}). The rolling 24h loss limit cannot be evaluated, "
            f"so this is treated as a breach. Shutting down."
        )
        _persist_trip_before_exit(
            None, limit, reason=f"legacy anchor state unreadable/corrupt: {exc}"
        )

    if anchor_equity is not None:
        pnl = float(current_equity) - float(anchor_equity)
        if pnl <= limit:
            print(
                f"[CIRCUIT BREAKER] 24h PnL {pnl:.2f} <= limit "
                f"{limit:.2f}. Shutting down."
            )
            # SPEC-W1-14 / invariant I1: the trip is DURABLE before the process
            # dies. Without this the deploy unit's ``Restart=on-failure`` re-arms
            # the same profile on every boot and the account re-trips in a loop.
            _persist_trip_before_exit(pnl, limit)

    # The limit held (or no anchor exists yet): advance the rolling series.
    try:
        record_equity_sample(current_equity, now=moment)
    except (LegacyStateFileError, OSError, ValueError, TypeError) as exc:
        # A window that cannot be advanced is a window the NEXT pass cannot
        # evaluate either: fail closed now instead of trading on a frozen anchor.
        print(
            f"[CIRCUIT BREAKER] rolling 24h anchor state at {config.STATE_PATH} "
            f"cannot be advanced ({exc}). Shutting down."
        )
        _persist_trip_before_exit(
            None, limit, reason=f"legacy anchor state unwritable: {exc}"
        )


# ===========================================================================
# ADDITIVE: Multi-tier Risk State Machine for the Dual-Horizon Engine
# ===========================================================================
# The legacy check_circuit_breaker() above is a blunt, single-trigger sys.exit()
# and is intentionally preserved for existing tests and the legacy loop. The
# state machine below adds graduated risk states and per-order permissions so
# the dual engine can freeze, de-risk, liquidate, or kill instead of only dying.

import dataclasses
from datetime import timedelta
from enum import Enum
from typing import Literal


class RiskState(str, Enum):
    """Risk state controlling permitted trading behavior."""

    NORMAL = "NORMAL"
    FREEZE_NEW_ENTRIES = "FREEZE_NEW_ENTRIES"
    REDUCE_RISK = "REDUCE_RISK"
    LIQUIDATE_ONLY = "LIQUIDATE_ONLY"
    KILL_PROCESS = "KILL_PROCESS"

    # SPEC-W1-10: a named "halt trading" posture for "the 24h loss limit cannot
    # be evaluated at all" (no PnL history and no trustworthy equity). It is an
    # ALIAS of LIQUIDATE_ONLY on purpose: the same permission matrix applies
    # (no new entries, no exposure increases, reductions always allowed), and
    # keeping one value means persisted states, the severity ladder and every
    # existing comparison stay valid. ``RiskState.HALT_TRADING is
    # RiskState.LIQUIDATE_ONLY`` -> True.
    HALT_TRADING = "LIQUIDATE_ONLY"


# Severity order used for escalation and one-step-at-a-time recovery.
_SEVERITY: list[RiskState] = [
    RiskState.NORMAL,
    RiskState.FREEZE_NEW_ENTRIES,
    RiskState.REDUCE_RISK,
    RiskState.LIQUIDATE_ONLY,
    RiskState.KILL_PROCESS,
]

_RISK_EPS = 1e-9


@dataclasses.dataclass(frozen=True)
class RiskLimits:
    """Hard and soft portfolio risk limits."""

    max_symbol_weight: float
    max_gross_exposure: float
    max_net_exposure: float
    warn_drawdown: float
    reduce_drawdown: float
    liquidate_drawdown: float
    kill_drawdown: float
    max_spread_bps: float
    max_data_staleness_seconds: int
    max_reconciliation_qty_diff: float
    cooldown: timedelta
    # NEGATIVE rolling-24h loss threshold. Defaulted so every existing caller
    # keeps working while the dual risk machine still evaluates the same hard
    # daily loss limit the legacy breaker uses (SPEC-W1-10).
    daily_loss_limit: float = config.DAILY_LOSS_LIMIT
    # SPEC-W7-01: the resolved per-order cap and slot count travel WITH the
    # risk limits so ``run_dual()`` can construct one object from the policy
    # instead of re-reading raw config defaults. Defaults preserve every
    # legacy caller (research: $5 / 3 slots).
    max_position_size_abs: float = config.MAX_POSITION_SIZE
    max_position_pct: float | None = None
    max_open_positions: int = config.MAX_OPEN_POSITIONS
    drawdown_ladder: DrawdownLadder | None = None
    # SPEC-W7-07b T1.2: Option 2A virtual bankroll (backwards compatible).
    virtual_equity_usd: float | None = None

    @classmethod
    def from_config(cls) -> "RiskLimits":
        return cls(
            max_symbol_weight=config.MAX_SYMBOL_WEIGHT,
            max_gross_exposure=config.MAX_GROSS_EXPOSURE,
            max_net_exposure=config.MAX_NET_EXPOSURE,
            warn_drawdown=config.RISK_WARN_DRAWDOWN,
            reduce_drawdown=config.RISK_REDUCE_DRAWDOWN,
            liquidate_drawdown=config.RISK_LIQUIDATE_DRAWDOWN,
            kill_drawdown=config.RISK_KILL_DRAWDOWN,
            max_spread_bps=config.MAX_SPREAD_BPS,
            max_data_staleness_seconds=config.MAX_DATA_STALENESS_SECONDS,
            max_reconciliation_qty_diff=config.MAX_RECONCILIATION_QTY_DIFF,
            cooldown=timedelta(seconds=config.RISK_COOLDOWN_SECONDS),
            daily_loss_limit=config.DAILY_LOSS_LIMIT,
            max_position_size_abs=config.MAX_POSITION_SIZE,
            max_position_pct=None,
            max_open_positions=config.MAX_OPEN_POSITIONS,
            drawdown_ladder=None,
        )

    @classmethod
    def from_policy(
        cls,
        policy: "RiskPolicy",
        *,
        equity: float | None = None,
        universe_size: int | None = None,
    ) -> "RiskLimits":
        """Resolve the risk machine's limits from an immutable risk POLICY.

        This is the dual-engine counterpart to :meth:`from_config`: the raw
        ``$5`` / ``-$10`` research defaults are never silently reused for an
        offensive/growth profile. ``equity`` (when known at boot) resolves the
        percentage-based daily-loss threshold; the pre-trade gate still
        re-checks exposure on live equity.
        """
        ladder = getattr(policy, "drawdown_ladder", None)
        # Per-profile ceilings. A missing percentage keeps the legacy config
        # value; a present one is authoritative (and was already clamped by
        # resolve_risk_policy against env escalation).
        symbol_weight = (
            float(policy.max_position_pct)
            if policy.max_position_pct is not None
            else float(config.MAX_SYMBOL_WEIGHT)
        )
        gross = (
            float(policy.max_gross_exposure_pct)
            if policy.max_gross_exposure_pct is not None
            else float(config.MAX_GROSS_EXPOSURE)
        )
        if ladder is not None:
            warn_drawdown = float(ladder.half_kelly_drawdown)
            reduce_drawdown = float(ladder.directional_cut_drawdown)
            liquidate_drawdown = float(ladder.directional_cut_drawdown)
            kill_drawdown = float(ladder.kill_drawdown)
        else:
            warn_drawdown = float(config.RISK_WARN_DRAWDOWN)
            reduce_drawdown = float(config.RISK_REDUCE_DRAWDOWN)
            liquidate_drawdown = float(config.RISK_LIQUIDATE_DRAWDOWN)
            kill_drawdown = float(config.RISK_KILL_DRAWDOWN)
        # SPEC-W7-07b T1.2: uncapped universe-following slots (explicit owner
        # FINANCEBOT_MAX_OPEN_POSITIONS wins via resolve_effective_slots).
        if universe_size is not None:
            effective_slots = resolve_effective_slots(policy, universe_size)
        else:
            effective_slots = int(policy.max_open_positions)
        return cls(
            max_symbol_weight=symbol_weight,
            max_gross_exposure=gross,
            max_net_exposure=float(config.MAX_NET_EXPOSURE),
            warn_drawdown=warn_drawdown,
            reduce_drawdown=reduce_drawdown,
            liquidate_drawdown=liquidate_drawdown,
            kill_drawdown=kill_drawdown,
            max_spread_bps=float(config.MAX_SPREAD_BPS),
            max_data_staleness_seconds=int(config.MAX_DATA_STALENESS_SECONDS),
            max_reconciliation_qty_diff=float(config.MAX_RECONCILIATION_QTY_DIFF),
            cooldown=timedelta(seconds=config.RISK_COOLDOWN_SECONDS),
            daily_loss_limit=resolve_daily_loss_threshold(policy, equity),
            max_position_size_abs=float(policy.max_position_size_abs),
            max_position_pct=policy.max_position_pct,
            max_open_positions=effective_slots,
            drawdown_ladder=ladder,
            virtual_equity_usd=getattr(policy, "virtual_equity_usd", None),
        )

    def position_cap(self, equity: float | None) -> float:
        """Per-order TOTAL notional cap resolved for this book.

        ``min(max_position_size_abs, equity * max_position_pct)`` exactly as
        :func:`resolve_position_cap`; an unknown/zero equity falls back to the
        absolute cap (the pre-trade gate independently blocks exposure
        increases on unknown equity).
        """
        abs_cap = float(self.max_position_size_abs)
        pct = self.max_position_pct
        if pct is None:
            return abs_cap
        # SPEC-W7-07b T1.2: Option 2A effective equity (virtual bankroll).
        effective = resolve_effective_equity(self, equity)
        if effective is None:
            return abs_cap
        return min(abs_cap, effective * float(pct))

    def ladder_action(
        self,
        *,
        drawdown: float,
        trailing_7d_loss_pct: float | None = None,
    ) -> DrawdownAction:
        """Return this book's ladder rung (``NONE`` without a ladder)."""
        ladder = self.drawdown_ladder
        if ladder is None:
            return DrawdownAction.NONE
        return ladder.action(
            drawdown=drawdown, trailing_7d_loss_pct=trailing_7d_loss_pct
        )


@dataclasses.dataclass(frozen=True)
class RiskMetrics:
    """Current risk telemetry fed to the state machine."""

    as_of: datetime
    equity: float
    high_watermark_equity: float
    # ``None`` means "unknown" (no equity history yet) and fails closed: an
    # unknown rolling PnL can never be evaluated as a healthy NORMAL state.
    rolling_24h_pnl: float | None
    drawdown: float
    gross_exposure: float
    net_exposure: float
    largest_symbol_weight: float
    data_staleness_seconds: int
    major_reconciliation_breaks: int
    open_order_count: int
    api_error_rate: float
    model_artifacts_valid: bool
    broker_available: bool
    positions_open: bool = False
    # False == the 24h anchor is younger than 24h, i.e. the window is partial.
    # A partial window must still be evaluated (deny new entries) instead of
    # being silently treated as a complete, healthy window.
    rolling_window_complete: bool = True
    # SPEC-W7-01 item 10: trailing 7-day return, when the operator's durable
    # history makes it knowable. ``None`` = unknown; unknown trailing data
    # cannot fire the -12% freeze rung (it never suppresses the drawdown rungs).
    trailing_7d_loss_pct: float | None = None


@dataclasses.dataclass(frozen=True)
class RiskDecision:
    """Risk-state output consumed by the tactical executor."""

    state: RiskState
    previous_state: RiskState
    reason: str
    allow_new_entries: bool
    allow_increase_exposure: bool
    allow_reduce_exposure: bool
    force_liquidation: bool
    kill_process: bool
    # SPEC-W7-01 offensive drawdown ladder. Defaults (1.0 / 1.0) leave every
    # non-offensive profile byte-identical; the executor only ever TIGHTENS
    # entry size/hurdle from these, never loosens them.
    kelly_multiplier: float = 1.0
    edge_hurdle_multiplier: float = 1.0
    directional_cap_multiplier: float = 1.0
    carry_arb_only: bool = False


def _severity_index(state: RiskState) -> int:
    return _SEVERITY.index(state)


def _utc_or_none(value: object) -> datetime | None:
    """Coerce a datetime to timezone-aware UTC; anything else is ``None``.

    Naive datetimes are interpreted as UTC (the same convention the executor
    uses for persisted telemetry), never as local time. Unlike ``_as_utc``
    (``None`` means *now* for the legacy rolling-PnL helpers), ``None`` here
    means "not a timestamp" and callers must fail closed.
    """
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


# Additive risk-state file schema (SPEC-W1-10 / SPEC-W1-14). The Wave 7
# equity_history / freeze_until fields are OPTIONAL additive keys, so the
# version stays 2: older readers ignore them and older files load as "no
# history yet" (which fails closed under an offensive ladder).
RISK_STATE_SCHEMA_VERSION = 2

# SPEC-W7-01 item 10 / reviewer B3: bounded durable equity history for the
# trailing 7-day loss metric.
#
# 512 samples over the 14-day retention window preserves the EXACT 7-day peak:
# bucketing keeps the highest-equity sample in each time bucket, and the
# maximum over bucket maxima is the true maximum. The metric only needs the
# peak (plus the current equity, passed separately), so dropping intermediate
# samples costs no accuracy while keeping risk_state.json small enough to
# rewrite every loop.
EQUITY_HISTORY_MAX_SAMPLES = 512
EQUITY_HISTORY_RETENTION = timedelta(days=14)
TRAILING_LOSS_WINDOW = timedelta(days=7)


class RiskStateFileError(RuntimeError):
    """The persisted risk-state file exists but cannot be trusted.

    Raised only by :func:`load_risk_state_file`; callers must treat it exactly
    like a corrupt file (``KILL_PROCESS``), never as "no state yet".
    """


def _parse_state_datetime(value: object, field: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} is not an ISO-8601 timestamp: {value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware: {value!r}")
    return parsed


def _validate_risk_state_payload(data: object) -> dict:
    """Validate a decoded risk-state payload; raise on anything suspicious.

    Every rejection reason is surfaced to the operator by the caller, and every
    rejection maps to ``KILL_PROCESS`` (invariant I1: corrupt risk state is
    never mapped to NORMAL/FREEZE/REDUCE).
    """
    if not isinstance(data, dict):
        raise ValueError(
            f"risk state must be a JSON object, got {type(data).__name__}"
        )

    # SPEC-W1-10: ``state`` is REQUIRED. Defaulting a missing key to NORMAL let
    # an empty ``{}`` (a truncated/foreign/attacker-written file) read as a
    # healthy trading state, i.e. fail OPEN. An absent/!str state is corruption.
    if "state" not in data:
        raise ValueError("missing required 'state' key")
    raw_state = data["state"]
    if not isinstance(raw_state, str):
        raise ValueError(
            f"risk state must be a string, got {type(raw_state).__name__}"
        )
    try:
        state = RiskState(raw_state)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"unknown risk state {raw_state!r}") from exc

    raw_hwm = data.get("high_watermark_equity")
    high_watermark: float | None = None
    if raw_hwm is not None:
        try:
            high_watermark = float(raw_hwm)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"high_watermark_equity is not a number: {raw_hwm!r}") from exc
        if not math.isfinite(high_watermark) or high_watermark < 0:
            raise ValueError(f"high_watermark_equity is invalid: {raw_hwm!r}")

    raw_ts = data.get("last_change_ts")
    last_change_ts = _parse_state_datetime(raw_ts, "last_change_ts") if raw_ts else None

    equity_anchor = data.get("equity_anchor")
    if equity_anchor is not None and not isinstance(equity_anchor, dict):
        raise ValueError("equity_anchor must be a JSON object")

    breaker = data.get("breaker")
    if breaker is not None:
        if not isinstance(breaker, dict):
            raise ValueError("breaker must be a JSON object")
        raw_count = breaker.get("trip_count")
        if raw_count is not None:
            # bool is an int subclass in Python: ``True`` is not a trip count.
            if isinstance(raw_count, bool) or not isinstance(raw_count, int):
                raise ValueError(f"breaker.trip_count is not an integer: {raw_count!r}")
            if raw_count < 0:
                raise ValueError(f"breaker.trip_count is negative: {raw_count!r}")
        for field in (
            "tripped_at",
            "quarantine_until",
            "last_trip_window_start",
            "cleared_at",
        ):
            raw_ts = breaker.get(field)
            if raw_ts is not None:
                # An unparseable timestamp would silently disable the quarantine
                # ladder, so it is treated as corruption (fail closed, SPEC-W1-14).
                _parse_state_datetime(raw_ts, f"breaker.{field}")
        for field in ("last_pnl", "last_limit"):
            raw_number = breaker.get(field)
            if raw_number is None:
                continue
            try:
                number = float(raw_number)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"breaker.{field} is not a number: {raw_number!r}") from exc
            if not math.isfinite(number):
                raise ValueError(f"breaker.{field} is not finite: {raw_number!r}")
        raw_profile = breaker.get("step_down_profile")
        if raw_profile is not None and not isinstance(raw_profile, str):
            raise ValueError(
                f"breaker.step_down_profile must be a string: {raw_profile!r}"
            )
        raw_reason = breaker.get("trip_reason")
        if raw_reason is not None and not isinstance(raw_reason, str):
            raise ValueError(f"breaker.trip_reason must be a string: {raw_reason!r}")

    # SPEC-W7-01 item 10 / reviewer B3: durable rolling equity history + the
    # 72h trailing-loss freeze latch.
    #
    # History corruption is isolated from the rest of the file ON PURPOSE: the
    # trailing metric is the only consumer, and an unreadable history must map
    # to "trailing loss unknown" -> FREEZE_NEW_ENTRIES (under an offensive
    # ladder), never erase a real KILL_PROCESS / LIQUIDATE_ONLY signal. The
    # corrupt flag is persisted so a routine save cannot silently launder a
    # partial history into a healthy-looking 0% trailing loss.
    raw_flag = data.get("equity_history_corrupt")
    if raw_flag is None:
        equity_history_corrupt = False
    elif isinstance(raw_flag, bool):
        equity_history_corrupt = raw_flag
    else:
        # A flag we cannot read is not "clean".
        equity_history_corrupt = True

    raw_history = data.get("equity_history")
    equity_history: list[dict] | None = None
    if raw_history is not None:
        if not isinstance(raw_history, list):
            equity_history = []
            equity_history_corrupt = True
        else:
            parsed_history: list[dict] = []
            for item in raw_history:
                if not isinstance(item, dict):
                    equity_history_corrupt = True
                    continue
                try:
                    item_ts = _parse_state_datetime(
                        item.get("ts"), "equity_history.ts"
                    )
                    item_equity = float(item.get("equity"))
                except (TypeError, ValueError):
                    equity_history_corrupt = True
                    continue
                if not math.isfinite(item_equity) or item_equity <= 0.0:
                    equity_history_corrupt = True
                    continue
                parsed_history.append(
                    {"ts": item_ts.isoformat(), "equity": item_equity}
                )
            equity_history = parsed_history

    raw_freeze = data.get("freeze_until")
    # A freeze timestamp we cannot parse could silently release a live 72h
    # freeze, so -- like the breaker timestamps -- it is file corruption.
    freeze_until = (
        _parse_state_datetime(raw_freeze, "freeze_until")
        if raw_freeze is not None
        else None
    )

    return {
        "state": state,
        "high_watermark_equity": high_watermark,
        "last_change_ts": last_change_ts,
        "equity_anchor": dict(equity_anchor) if equity_anchor is not None else None,
        "breaker": dict(breaker) if breaker is not None else None,
        "schema_version": data.get("schema_version"),
        "equity_history": equity_history,
        "equity_history_corrupt": equity_history_corrupt,
        "freeze_until": freeze_until,
    }


BREAKER_LATCH_FILENAME = "breaker_state.json"
# Emergency sentinel written when NEITHER the primary state nor the latch could
# be written (disk full / read-only filesystem): a restart must not re-arm.
BREAKER_EMERGENCY_SUFFIX = ".EMERGENCY"


def companion_breaker_path(state_path: str | os.PathLike[str] | None = None) -> str:
    """Resolve the independent breaker-latch path for a risk-state path.

    The shipped layout (``models/risk_state.json``) uses
    ``config.BREAKER_STATE_PATH`` (``models/breaker_state.json``). When the risk
    state lives in another directory -- a test/drill temp dir, or an
    operator-relocated state directory -- the latch keeps the configured
    basename *beside* it, so a redirected state directory can never write into
    (or silently lose) the production latch.
    """
    configured = str(
        getattr(config, "BREAKER_STATE_PATH", f"models/{BREAKER_LATCH_FILENAME}")
    )
    resolved_state = str(state_path or config.RISK_STATE_PATH)
    state_dir = os.path.dirname(os.path.abspath(resolved_state))
    configured_dir = os.path.dirname(os.path.abspath(configured))
    if state_dir == configured_dir:
        return configured
    directory = os.path.dirname(resolved_state)
    basename = os.path.basename(configured) or BREAKER_LATCH_FILENAME
    return os.path.join(directory, basename) if directory else basename


def emergency_breaker_path(
    state_path: str | os.PathLike[str] | None = None,
) -> str:
    """Path of the emergency sentinel for a risk-state path."""
    return f"{companion_breaker_path(state_path)}{BREAKER_EMERGENCY_SUFFIX}"


def load_risk_state_file(path: str | os.PathLike[str]) -> dict:
    """Read and validate the persisted risk state; never silently degrade.

    Raises :class:`RiskStateFileError` for a missing file, an unreadable file
    (permissions, directory), malformed JSON, a non-object payload, an unknown
    ``state`` enum value, or an invalid/negative/NaN ``high_watermark_equity``.
    """
    try:
        if os.path.isdir(path):
            raise IsADirectoryError(f"{path} is a directory")
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:  # noqa: BLE001 -- every read failure is corruption
        raise RiskStateFileError(f"{type(exc).__name__}: {exc}") from exc
    try:
        return _validate_risk_state_payload(data)
    except Exception as exc:  # noqa: BLE001 -- every validation failure is corruption
        raise RiskStateFileError(str(exc)) from exc


# ---------------------------------------------------------------------------
# SPEC-W1-14: durable circuit-breaker quarantine ladder
# ---------------------------------------------------------------------------
# A trip is not "log and die": it persists the trip, the PnL/limit that fired,
# an escalating quarantine window and a step-down profile, so the deploy unit's
# `Restart=on-failure` cannot re-arm a bigger profile on the next boot.

BREAKER_STEP_DOWN_PROFILE = "soak"
# Profiles that must never be honored while a quarantine is active. The
# offensive tier steps down to soak exactly like the larger live tiers: a
# breaker trip may never re-arm a bigger profile on the next boot.
_QUARANTINE_STEP_DOWN_PROFILES: frozenset[str] = frozenset(
    {"growth_live", "small_live", "offensive_micro", "offensive_paper"}
)
# Trips at/above this count inside one window need an explicit operator clear.
BREAKER_OPERATOR_CLEAR_TRIP_COUNT = 3
# Filesystem timestamps have sub-second granularity; ignore noise-level skew when
# deciding whether the wall clock actually rolled back (NTP step).
_CLOCK_TOLERANCE = timedelta(seconds=1)


def breaker_cap_seconds() -> int:
    """Normalised escalation cap / clean-window length in seconds."""
    cap = getattr(config, "BREAKER_QUARANTINE_MAX_SECONDS", 7 * 24 * 3600)
    try:
        cap_f = float(cap)
    except (TypeError, ValueError):
        cap_f = float(7 * 24 * 3600)
    if not math.isfinite(cap_f) or cap_f <= 0:
        cap_f = float(7 * 24 * 3600)
    return int(cap_f)


def breaker_base_seconds() -> int:
    """Normalised first-rung quarantine length in seconds (24h by default)."""
    base = getattr(config, "BREAKER_QUARANTINE_SECONDS", 24 * 3600)
    try:
        base_f = float(base)
    except (TypeError, ValueError):
        base_f = float(24 * 3600)
    if not math.isfinite(base_f) or base_f <= 0:
        base_f = float(24 * 3600)
    return int(base_f)


def breaker_max_seconds() -> int:
    """The clean-window / escalation cap in seconds (never below the first rung)."""
    return max(breaker_cap_seconds(), breaker_base_seconds())


def breaker_quarantine_seconds(trip_count: int) -> int:
    """Quarantine length for the Nth consecutive trip (24h, 48h, 96h, ... cap 7d).

        quarantine = min(BASE * MULTIPLIER ** (trip_count - 1), MAX)

    A malformed/invalid config can only ever *lengthen* the quarantine: every
    fallback below uses the spec floor rather than a shorter window.
    """
    try:
        count = int(trip_count)
    except (TypeError, ValueError):
        count = 1
    if count < 1:
        count = 1

    base_f = float(breaker_base_seconds())
    multiplier = getattr(config, "BREAKER_QUARANTINE_MULTIPLIER", 2.0)
    try:
        multiplier_f = float(multiplier)
    except (TypeError, ValueError):
        multiplier_f = 2.0
    if not math.isfinite(multiplier_f) or multiplier_f < 1.0:
        multiplier_f = 1.0

    cap_f = float(breaker_max_seconds())
    try:
        seconds = base_f * (multiplier_f ** (count - 1))
    except OverflowError:
        # A huge trip_count saturates at the cap instead of crashing a trip.
        seconds = math.inf
    if not math.isfinite(seconds):
        seconds = cap_f
    return int(min(seconds, cap_f))


def _parse_breaker_ts(value: object) -> datetime | None:
    """Tolerant, UTC-normalised parse of a breaker timestamp (``None`` on doubt)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _breaker_int(value: object, default: int) -> int:
    try:
        if isinstance(value, bool):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _breaker_float(value: object) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _iso_or_none(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _merge_two_breakers(a: dict, b: dict) -> dict:
    """Merge two persisted breaker blocks into the MORE RESTRICTIVE one.

    A lost trip is unforgivable while a stale one is merely inconvenient, so
    every field resolves conservatively: the higher ``trip_count``, the later
    ``quarantine_until``/``tripped_at``/window start, and the ``soak`` step-down
    profile. Nothing here can shorten a quarantine.
    """
    count = max(_breaker_int(a.get("trip_count"), 0), _breaker_int(b.get("trip_count"), 0))
    tripped_a = _parse_breaker_ts(a.get("tripped_at"))
    tripped_b = _parse_breaker_ts(b.get("tripped_at"))
    tripped = max(
        [value for value in (tripped_a, tripped_b) if value is not None], default=None
    )
    until_a = _parse_breaker_ts(a.get("quarantine_until"))
    until_b = _parse_breaker_ts(b.get("quarantine_until"))
    until = max(
        [value for value in (until_a, until_b) if value is not None], default=None
    )
    window_a = _parse_breaker_ts(a.get("last_trip_window_start"))
    window_b = _parse_breaker_ts(b.get("last_trip_window_start"))
    window = max(
        [value for value in (window_a, window_b) if value is not None], default=None
    )

    # Forensics (pnl/limit/reason) come from the most recent trip record.
    if tripped_a is not None and (tripped_b is None or tripped_a >= tripped_b):
        source, other = a, b
    elif tripped_b is not None:
        source, other = b, a
    else:
        source, other = (a, b) if count == _breaker_int(a.get("trip_count"), 0) else (b, a)

    profiles = {str(block.get("step_down_profile") or "") for block in (a, b)}
    if BREAKER_STEP_DOWN_PROFILE in profiles or not source.get("step_down_profile"):
        profile = BREAKER_STEP_DOWN_PROFILE
    else:
        profile = str(source.get("step_down_profile"))

    merged = dict(source)
    merged.update(
        {
            "trip_count": count,
            "tripped_at": _iso_or_none(tripped) or source.get("tripped_at"),
            "quarantine_until": (
                _iso_or_none(until) if until is not None else source.get("quarantine_until")
            ),
            "step_down_profile": profile,
            "last_trip_window_start": (
                _iso_or_none(window) or source.get("last_trip_window_start")
            ),
        }
    )
    for field in ("last_pnl", "last_limit", "trip_reason"):
        if merged.get(field) is None and other.get(field) is not None:
            merged[field] = other.get(field)
    # An operator clear only survives when BOTH copies agree that it happened.
    if _breaker_int(a.get("trip_count"), 0) > 0 or _breaker_int(b.get("trip_count"), 0) > 0:
        for field in ("cleared_at", "cleared_by", "clear_reason"):
            merged.pop(field, None)
    return merged


def _most_restrictive_breaker(*blocks: dict | None) -> dict | None:
    """Combine every persisted copy of the breaker block (primary + latch)."""
    merged: dict | None = None
    for block in blocks:
        if not isinstance(block, dict) or not block:
            continue
        merged = dict(block) if merged is None else _merge_two_breakers(merged, block)
    return merged


def _file_mtime_utc(path: str | os.PathLike[str] | None) -> datetime | None:
    if not path:
        return None
    try:
        stat = os.stat(path)
    except OSError:
        return None
    try:
        return datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _load_operator_clear(
    clear_path: str | None,
    *,
    tripped_at: datetime | None,
) -> tuple[dict | None, str | None, bool]:
    """Validate the operator clear file (``config.BREAKER_TRIP_RESET_PATH``).

    Returns ``(payload, rejection_reason, stale)``:

    * ``(None, None, False)`` -- no clear file, nothing requested.
    * ``(payload, None, False)`` -- a valid clear for the current trip.
    * ``(None, reason, False)`` -- the file exists but is **invalid**: missing or
      unparseable ``cleared_at``, a naive timestamp, an empty/non-string
      ``operator`` or ``reason``. Invalid clears are rejected loudly and never
      reset the ladder (a refused start is the correct outcome).
    * ``(None, None, True)`` -- a well-formed clear that predates the latest
      trip, so it is stale and must be rewritten by the operator.
    """ 
    if not clear_path:
        return None, None, False
    if not os.path.exists(clear_path):
        return None, None, False
    try:
        with open(clear_path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except Exception as exc:  # noqa: BLE001 -- unreadable/malformed => rejected
        return (
            None,
            f"{clear_path} is unreadable or not valid JSON "
            f"({type(exc).__name__}: {exc})",
            False,
        )
    if not isinstance(payload, dict):
        return None, f"{clear_path} must contain a JSON object", False

    raw_cleared_at = payload.get("cleared_at")
    cleared_at = _parse_breaker_ts(raw_cleared_at)
    if cleared_at is None:
        return (
            None,
            f"{clear_path} has a missing or invalid 'cleared_at' timestamp "
            f"({raw_cleared_at!r}); it must be an ISO-8601 timestamp with a UTC "
            f"offset (e.g. {datetime.now(timezone.utc).isoformat()})",
            False,
        )
    for field in ("operator", "reason"):
        value = payload.get(field)
        if not isinstance(value, str) or not value.strip():
            return (
                None,
                f"{clear_path} has a missing/empty {field!r} string",
                False,
            )
    if tripped_at is not None and cleared_at < tripped_at:
        return None, None, True
    return (
        {
            "cleared_at": cleared_at,
            "operator": payload["operator"].strip(),
            "reason": payload["reason"].strip(),
        },
        None,
        False,
    )


class RiskStateMachine:
    """Multi-tier risk guardrail engine with graduated states and cooldown."""

    def __init__(self, *, limits: RiskLimits, state_path: str | None = None) -> None:
        self.limits = limits
        self.state_path = state_path or config.RISK_STATE_PATH
        # SPEC-W1-14: independent companion latch + emergency sentinel. The
        # latch is a second, separately-written copy of the breaker block, so a
        # failed/corrupt primary write cannot lose the quarantine.
        self.breaker_state_path = companion_breaker_path(self.state_path)
        self.emergency_path = f"{self.breaker_state_path}{BREAKER_EMERGENCY_SUFFIX}"
        self.state = RiskState.NORMAL
        self.high_watermark_equity: float | None = None
        self._last_change_ts: datetime | None = None
        # Additive, durable state blocks (SPEC-W1-10 / SPEC-W1-14).
        self.equity_anchor: dict | None = None
        self.breaker: dict | None = None
        # SPEC-W7-01 item 10 / reviewer B3: durable rolling equity history and
        # the trailing-loss freeze latch. Both survive restarts via
        # ``risk_state.json``; the latch deliberately outlives a recovery in
        # the underlying trailing return.
        self.equity_history: list[tuple[datetime, float]] = []
        self.freeze_until: datetime | None = None
        self._equity_history_corrupt: bool = False
        # When True the on-disk file is known-corrupt: it is never overwritten
        # (forensics preserved) and every evaluation stays KILL_PROCESS.
        self._state_corrupt: bool = False
        # The companion latch is corrupt/unreadable: equally fail closed, but the
        # primary may still be written (a trip repairs the latch).
        self._latch_corrupt: bool = False
        self._latch_problem: str | None = None
        # Emergency sentinel: a trip whose durable writes ALL failed.
        self._emergency: dict | None = None
        # Which durable copies the last trip actually landed in (log truth).
        self._last_trip_targets: list[str] = []
        # What each durable copy currently says (used to repair a hand-edited /
        # softer copy back up to KILL_PROCESS while a quarantine is active).
        self._primary_state_on_disk: RiskState | None = None
        self._latch_state_on_disk: RiskState | None = None
        # SPEC-W1-14 / invariant I6: one trip event per process lifetime. Set by
        # record_breaker_trip(); a real restart re-reads the persisted count and
        # therefore increments it.
        self._tripped_in_this_process: bool = False
        self._load()

    # -- persistence ---------------------------------------------------------

    def _corrupt(self) -> bool:
        """True when ANY durable risk artifact is untrustworthy (fail closed)."""
        return bool(self._state_corrupt or self._latch_corrupt or self._emergency)

    def corruption_reason(self) -> str | None:
        """Operator-facing description of the untrusted artifact, if any."""
        if self._emergency is not None:
            return (
                f"emergency sentinel {self.emergency_path} present "
                f"({self._emergency.get('reason') or 'breaker trip not durable'})"
            )
        if self._state_corrupt:
            return f"corrupt risk state at {self.state_path}"
        if self._latch_corrupt:
            return f"corrupt breaker latch at {self.breaker_state_path} ({self._latch_problem})"
        return None

    def _load(self) -> None:
        self._state_corrupt = False
        self._latch_corrupt = False
        self._latch_problem = None
        self._emergency = None
        self._primary_state_on_disk = None
        self._latch_state_on_disk = None
        self.equity_anchor = None
        self.breaker = None
        self.equity_history = []
        self._equity_history_corrupt = False
        self.freeze_until = None
        self.high_watermark_equity = None
        self._last_change_ts = None
        self.state = RiskState.NORMAL

        # (0) Emergency sentinel: the last trip could not be persisted at all.
        # It is never auto-cleared -- only an operator can resolve it.
        emergency = self._load_emergency()
        if emergency is not None:
            self._emergency = emergency
            self.breaker = _most_restrictive_breaker(emergency.get("breaker"))

        # (1) Primary risk state.
        primary_state: RiskState | None = None
        primary_history: list[dict] | None = None
        primary_history_corrupt = False
        primary_freeze: datetime | None = None
        if self.state_path and os.path.exists(self.state_path):
            try:
                data = load_risk_state_file(self.state_path)
            except RiskStateFileError as exc:
                self._state_corrupt = True
                print(f"[risk] CORRUPT RISK STATE at {self.state_path}: {exc}")
            else:
                primary_state = data["state"]
                self._primary_state_on_disk = primary_state
                self.high_watermark_equity = data["high_watermark_equity"]
                self._last_change_ts = data["last_change_ts"]
                self.equity_anchor = data["equity_anchor"]
                self.breaker = _most_restrictive_breaker(self.breaker, data["breaker"])
                primary_history = data.get("equity_history")
                primary_history_corrupt = bool(
                    data.get("equity_history_corrupt", False)
                )
                primary_freeze = data.get("freeze_until")

        # (2) Companion latch: an independent copy of the breaker block that
        # survives a failed/corrupt primary write (SPEC-W1-14). It also carries
        # the trailing-loss freeze latch / history when the primary is torn.
        latch_state: RiskState | None = None
        latch_history: list[dict] | None = None
        latch_history_corrupt = False
        latch_freeze: datetime | None = None
        if self.breaker_state_path and os.path.exists(self.breaker_state_path):
            try:
                latch = load_risk_state_file(self.breaker_state_path)
            except RiskStateFileError as exc:
                self._latch_corrupt = True
                self._latch_problem = str(exc)
                print(
                    f"[risk] CORRUPT BREAKER LATCH at {self.breaker_state_path}: {exc}"
                )
            else:
                latch_state = latch["state"]
                self._latch_state_on_disk = latch_state
                self.breaker = _most_restrictive_breaker(self.breaker, latch["breaker"])
                if self.equity_anchor is None:
                    self.equity_anchor = latch["equity_anchor"]
                if self.high_watermark_equity is None:
                    self.high_watermark_equity = latch["high_watermark_equity"]
                if self._last_change_ts is None:
                    self._last_change_ts = latch["last_change_ts"]
                latch_history = latch.get("equity_history")
                latch_history_corrupt = bool(
                    latch.get("equity_history_corrupt", False)
                )
                latch_freeze = latch.get("freeze_until")

        raw_history = (
            primary_history if primary_history is not None else latch_history
        )
        for item in raw_history or []:
            try:
                stamp = datetime.fromisoformat(str(item["ts"]))
                value = float(item["equity"])
            except (TypeError, ValueError, KeyError):
                self._equity_history_corrupt = True
                continue
            if stamp.tzinfo is None or stamp.utcoffset() is None:
                self._equity_history_corrupt = True
                continue
            self.equity_history.append((stamp, value))
        self._equity_history_corrupt = bool(
            self._equity_history_corrupt
            or primary_history_corrupt
            or latch_history_corrupt
        )
        # Two copies may disagree after a partial write: the LATER freeze is
        # the stricter one, so it wins (same rule as the state severity merge).
        freeze_candidates = [
            stamp for stamp in (primary_freeze, latch_freeze) if stamp is not None
        ]
        self.freeze_until = max(freeze_candidates) if freeze_candidates else None

        if self._corrupt():
            self.state = RiskState.KILL_PROCESS
            return
        # Two copies may disagree after a partial write: the stricter wins.
        candidates = [
            value for value in (primary_state, latch_state) if value is not None
        ]
        self.state = max(candidates, key=_severity_index) if candidates else RiskState.NORMAL

    def _state_payload(self) -> dict:
        return {
            "state": self.state.value,
            "high_watermark_equity": self.high_watermark_equity,
            "last_change_ts": (
                self._last_change_ts.isoformat() if self._last_change_ts else None
            ),
            "schema_version": RISK_STATE_SCHEMA_VERSION,
            "equity_anchor": self.equity_anchor,
            "breaker": self.breaker,
            # SPEC-W7-01 item 10 / reviewer B3: history + 72h freeze latch.
            # ``equity_history_corrupt`` is persisted so a routine save cannot
            # launder a partial history into a healthy-looking 0% trailing loss
            # on the next restart.
            "equity_history": [
                {"ts": stamp.isoformat(), "equity": float(value)}
                for stamp, value in self.equity_history
            ],
            "equity_history_corrupt": bool(self._equity_history_corrupt),
            "freeze_until": (
                self.freeze_until.isoformat() if self.freeze_until else None
            ),
        }

    def _save(self) -> bool:
        """Atomically persist risk state: temp file + fsync + os.replace.

        A single ``os.replace`` on the same filesystem means a reader (or a
        ``kill -9``) sees either the previous complete file or the new complete
        file, never a truncated one (invariant I6).  While the file is known to
        be corrupt it is left untouched so the failure stays inspectable.

        Returns ``True`` when the file was replaced. Persistence is best-effort
        here: a failed *routine* save must not crash the trading loop, but a
        circuit-breaker trip uses :meth:`_persist_trip` instead, which raises.
        """
        if self._state_corrupt:
            print(
                f"[risk] WARNING: refusing to overwrite corrupt risk state at "
                f"{self.state_path}; resolve KILL_PROCESS and reset the file "
                f"manually (forensics preserved)."
            )
            return False
        payload = self._state_payload()
        written = True
        try:
            self._atomic_write(payload)
        except Exception as exc:  # noqa: BLE001 -- persistence must not crash run
            print(f"[risk] Failed to persist risk state: {exc}")
            written = False
        if written:
            self._primary_state_on_disk = self.state
        # SPEC-W1-14: keep the companion latch in step (and still write it when
        # the primary failed) so a restart can never read a trip-free state.
        if self._mirror_latch(payload):
            self._latch_state_on_disk = self.state
        return written

    def _mirror_latch(self, payload: dict) -> bool:
        """Mirror ``payload`` to the companion breaker latch (best effort).

        Only written when a breaker block exists (or a latch is already on disk):
        a state file with no trip has nothing that needs the fallback copy, so a
        routine evaluation that carries no quarantine information does not pay an
        extra ``fsync``. A corrupt latch is preserved for forensics and then
        repaired, because the trip is authoritative (invariant I1).
        """
        if not self.breaker_state_path:
            return False
        if (
            payload.get("breaker") is None
            and payload.get("freeze_until") is None
            and not os.path.exists(self.breaker_state_path)
        ):
            return False
        if self._latch_corrupt and os.path.exists(self.breaker_state_path):
            self._preserve_corrupt(self.breaker_state_path)
        try:
            self._atomic_write(payload, path=self.breaker_state_path)
        except Exception as exc:  # noqa: BLE001 -- primary already attempted
            print(
                f"[risk] WARNING: could not mirror the breaker latch to "
                f"{self.breaker_state_path}: {exc}"
            )
            return False
        self._latch_corrupt = False
        self._latch_problem = None
        return True

    def _preserve_corrupt(self, path: str) -> None:
        """Copy a corrupt artifact aside so the trip can overwrite it safely."""
        backup = (
            f"{path}.corrupt."
            f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}."
            f"{os.getpid()}"
        )
        try:
            shutil.copy2(path, backup)
            print(
                f"[risk] preserved corrupt risk artifact at {backup} before "
                f"recording the breaker trip (forensics kept)."
            )
        except OSError as exc:
            print(
                f"[risk] WARNING: could not preserve the corrupt risk artifact "
                f"at {path} before recording the breaker trip: {exc}"
            )

    def _atomic_write(self, payload: dict, *, path: str | None = None) -> None:
        """Write ``payload`` durably via temp file + ``fsync`` + ``os.replace``.

        Raises on any failure (the temp file is always cleaned up), so callers
        that MUST be durable can tell the difference between "written" and
        "silently dropped". ``path`` defaults to the primary risk state and is
        overridden for the companion breaker latch.
        """
        _atomic_write_json(path or self.state_path, payload)

    # -- circuit-breaker quarantine (SPEC-W1-14) -----------------------------

    def _load_emergency(self) -> dict | None:
        """Load the emergency sentinel written when no trip write succeeded."""
        path = self.emergency_path
        if not path or not os.path.exists(path):
            return None
        payload: object = {}
        try:
            with open(path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
        except Exception as exc:  # noqa: BLE001 -- an unreadable sentinel is still a halt
            print(
                f"[risk] EMERGENCY SENTINEL at {path} is unreadable ({exc}); "
                f"failing closed to KILL_PROCESS with a quarantine."
            )
        written_at = None
        reason = None
        breaker = None
        if isinstance(payload, dict):
            written_at = payload.get("written_at")
            reason = payload.get("reason")
            raw_breaker = payload.get("breaker")
            if isinstance(raw_breaker, dict) and raw_breaker:
                breaker = raw_breaker
        if breaker is None:
            stamp = (
                written_at
                if _parse_breaker_ts(written_at) is not None
                else datetime.now(timezone.utc).isoformat()
            )
            breaker = {
                "tripped_at": stamp,
                "trip_count": 1,
                "last_pnl": None,
                "last_limit": None,
                "quarantine_until": None,
                "step_down_profile": BREAKER_STEP_DOWN_PROFILE,
                "last_trip_window_start": stamp,
                "trip_reason": "emergency sentinel: breaker trip could not be persisted",
            }
        print(
            f"[risk] EMERGENCY SENTINEL present at {path}: the last breaker trip "
            f"could not be persisted. Staying in KILL_PROCESS -- resolve the disk/"
            f"filesystem problem, preserve evidence, then remove {path}."
        )
        return {"written_at": written_at, "reason": reason, "breaker": dict(breaker)}

    def _write_emergency_sentinel(self, reason: str) -> None:
        """Last-resort durable halt when neither the primary nor the latch wrote.

        Deliberately NOT an ``os.replace`` (that may be the broken operation): a
        plain, fsync'd write of a sentinel that every subsequent boot reads as
        ``KILL_PROCESS`` + quarantine, so a clean unquarantined re-arm is
        impossible even when the atomic write path is broken.
        """
        now = datetime.now(timezone.utc)
        breaker = dict(self.breaker or {})
        if not breaker:
            breaker = {
                "tripped_at": now.isoformat(),
                "trip_count": 1,
                "last_pnl": None,
                "last_limit": None,
                "quarantine_until": (
                    now + timedelta(seconds=breaker_quarantine_seconds(1))
                ).isoformat(),
                "step_down_profile": BREAKER_STEP_DOWN_PROFILE,
                "last_trip_window_start": now.isoformat(),
            }
        breaker = dict(breaker)
        breaker["trip_reason"] = f"emergency sentinel: {reason}"[:2000]
        payload = {
            "state": RiskState.KILL_PROCESS.value,
            "schema_version": RISK_STATE_SCHEMA_VERSION,
            "emergency": True,
            "written_at": now.isoformat(),
            "reason": str(reason)[:2000],
            "breaker": breaker,
        }
        path = self.emergency_path
        try:
            directory = os.path.dirname(path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
        except Exception as exc:  # noqa: BLE001 -- nothing left to try
            print(
                f"[risk] EMERGENCY: the breaker trip is NOT durable and the "
                f"emergency sentinel {path} could not be written ({exc}). HALT "
                f"and investigate before any restart."
            )
            return
        print(
            f"[risk] EMERGENCY: the breaker trip could not be persisted to either "
            f"risk-state file; wrote {path} so a restart stays KILL_PROCESS. "
            f"Resolve the disk/filesystem problem and remove the sentinel "
            f"deliberately."
        )

    def record_breaker_trip(
        self,
        *,
        now: datetime,
        pnl: float | None,
        limit: float | None,
        step_down_profile: str = BREAKER_STEP_DOWN_PROFILE,
        trip_reason: str | None = None,
    ) -> dict:
        """Durably record a circuit-breaker trip; the caller exits afterwards.

        Trip ladder (invariant I3)::

            quarantine = min(BASE * MULTIPLIER ** (trip_count - 1), MAX)

        so trip 1 -> 24h, trip 2 -> 48h, trip 3 -> 96h, ... capped at 7 days.
        ``trip_count`` is only reset by a valid operator clear file
        (``config.BREAKER_TRIP_RESET_PATH``) or a full
        ``BREAKER_QUARANTINE_MAX_SECONDS`` clean window.

        Idempotency (I6): a second call on the same instance is the *same* trip
        event and must not inflate the ladder; a real restart re-reads the
        persisted count and increments it. Sequential trips across restarts
        therefore produce 1, 2, 3, ... exactly once each.

        The trip (with the PnL and limit that fired, invariant I5) is written
        with ``fsync`` + ``os.replace`` to BOTH the primary risk state and the
        independent companion latch BEFORE returning (I1), so ``kill -9`` -- or a
        failing primary ``os.replace`` -- right after this call cannot lose it.
        A corrupt artifact is copied aside (``<path>.corrupt.<utc-ts>``) first:
        the trip is authoritative, but the forensics stay inspectable.

        ``pnl``/``limit`` may be ``None`` for a trip that was triggered by an
        unreadable anchor state rather than by a numeric breach (nothing is
        fabricated into the forensics).``trip_reason`` records why.
        """
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("record_breaker_trip(now=...) must be timezone-aware")
        now = now.astimezone(timezone.utc)
        pnl_value = self._finite_or_none(pnl, "pnl")
        limit_value = self._finite_or_none(limit, "limit")

        if self._tripped_in_this_process:
            # Same trip event, observed twice in one process (e.g. a monkeypatched
            # sys.exit in tests, or a second call site): never double count.
            print(
                "[risk] breaker trip already recorded in this process; "
                "not incrementing trip_count again."
            )
            return dict(self.breaker or {})

        previous = dict(self.breaker or {})
        previous_count = _breaker_int(previous.get("trip_count"), 0)
        previous_tripped_at = _parse_breaker_ts(previous.get("tripped_at"))
        window_start = _parse_breaker_ts(previous.get("last_trip_window_start"))

        reset_window = previous_tripped_at is None or previous_count <= 0
        if not reset_window:
            # I3: a full clean window resets the ladder back to the first rung.
            age = (now - previous_tripped_at).total_seconds()
            if age > breaker_max_seconds():
                reset_window = True
                print(
                    f"[risk] breaker ladder reset: previous trip at "
                    f"{previous_tripped_at.isoformat()} is older than the "
                    f"{breaker_max_seconds()}s clean window."
                )
        if reset_window:
            previous_count = 0
            window_start = now
        if window_start is None:
            window_start = now

        trip_count = previous_count + 1
        quarantine_seconds = breaker_quarantine_seconds(trip_count)
        breaker = {
            "tripped_at": now.isoformat(),
            "trip_count": trip_count,
            "last_pnl": pnl_value,
            "last_limit": limit_value,
            "quarantine_until": (
                now + timedelta(seconds=quarantine_seconds)
            ).isoformat(),
            "step_down_profile": str(step_down_profile or BREAKER_STEP_DOWN_PROFILE),
            "last_trip_window_start": window_start.isoformat(),
            # Always present (``None`` when the caller had no reason to give) so
            # the forensics block is self-describing: ``last_pnl: null`` says
            # the PnL was unknown and ``trip_reason`` says why it fired.
            "trip_reason": str(trip_reason) if trip_reason else None,
        }
        self.breaker = breaker
        self.state = RiskState.KILL_PROCESS
        self._last_change_ts = now
        self._tripped_in_this_process = True
        self._persist_trip()

        pnl_text = "n/a" if pnl_value is None else f"{pnl_value:.2f}"
        limit_text = "n/a" if limit_value is None else f"{limit_value:.2f}"
        targets = self._last_trip_targets or [self.state_path, self.breaker_state_path]
        if len(targets) == 1:
            target_text = f"{targets[0]} ONLY (the other copy could not be written)"
        else:
            target_text = " and ".join(targets)
        print(
            f"[risk] breaker trip #{trip_count} persisted to {target_text}: "
            f"pnl={pnl_text} limit={limit_text} "
            f"quarantine={quarantine_seconds}s "
            f"until={breaker['quarantine_until']} profile -> "
            f"{breaker['step_down_profile']}"
            + (f" ({breaker['trip_reason']})" if breaker.get("trip_reason") else "")
        )
        return dict(breaker)

    @staticmethod
    def _finite_or_none(value: object, field: str) -> float | None:
        """Validate an optional forensic number (``None`` == not evaluable)."""
        if value is None:
            return None
        try:
            number = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"record_breaker_trip needs a numeric {field} or None, got {value!r}"
            ) from exc
        if not math.isfinite(number):
            raise ValueError(
                f"record_breaker_trip needs a finite {field}, got {value!r}"
            )
        return number

    def _persist_trip(self) -> None:
        """Persist a trip durably to BOTH the primary state and the latch.

        Order: the independent latch is written FIRST, so a ``kill -9`` or a
        failing primary ``os.replace`` still leaves the trip on disk; the primary
        follows, and readers prefer it. Raises :class:`RuntimeError` only when
        NEITHER copy could be written -- in that case an emergency sentinel is
        written as well, so a restart cannot re-arm with a clean slate and the
        caller must surface the failure loudly before exiting.
        """
        if self._state_corrupt and self.state_path and os.path.exists(self.state_path):
            self._preserve_corrupt(self.state_path)
        if self._latch_corrupt and os.path.exists(self.breaker_state_path):
            self._preserve_corrupt(self.breaker_state_path)

        payload = self._state_payload()
        errors: list[str] = []

        latch_written = False
        try:
            self._atomic_write(payload, path=self.breaker_state_path)
            latch_written = True
            self._latch_corrupt = False
            self._latch_problem = None
        except Exception as exc:  # noqa: BLE001 -- the primary write is still attempted
            errors.append(f"latch {self.breaker_state_path}: {exc}")
            print(
                f"[risk] WARNING: could not persist the breaker trip to the "
                f"latch {self.breaker_state_path}: {exc}"
            )

        primary_written = False
        try:
            self._atomic_write(payload)
            primary_written = True
        except Exception as exc:  # noqa: BLE001 -- surfaced below when nothing wrote
            errors.append(f"primary {self.state_path}: {exc}")
            print(
                f"[risk] WARNING: could not persist the breaker trip to "
                f"{self.state_path}: {exc}"
            )

        if latch_written:
            self._latch_state_on_disk = self.state
        if primary_written:
            self._primary_state_on_disk = self.state
        if primary_written or latch_written:
            # Recorded so the caller's success line names only the copies that
            # really landed (a failed primary must not be reported as written).
            self._last_trip_targets = [
                path
                for path, wrote in (
                    (self.state_path, primary_written),
                    (self.breaker_state_path, latch_written),
                )
                if wrote
            ]
            return

        detail = "; ".join(errors)
        self._write_emergency_sentinel(detail)
        raise RuntimeError(
            f"failed to durably persist the breaker trip to {self.state_path} "
            f"or {self.breaker_state_path}: {detail}"
        )

    def breaker_status(
        self,
        now: datetime | None = None,
        *,
        clear_path: str | None = None,
    ) -> dict:
        """Evaluate the durable breaker quarantine at ``now``.

        Side effects are limited to *safety-positive* persisted transitions:

        * a quarantined boot whose state is softer than ``KILL_PROCESS`` is
          escalated to ``KILL_PROCESS`` and persisted;
        * quarantine expiry steps ``KILL_PROCESS`` down to
          ``FREEZE_NEW_ENTRIES`` (never ``NORMAL``) and persists;
        * a full clean window resets the ladder (trip_count 0) and persists;
        * a valid operator clear file resets the ladder/quarantine, sets
          ``FREEZE_NEW_ENTRIES`` (never ``NORMAL``) and persists.

        Returned keys: ``state``, ``kill_process``, ``quarantined``,
        ``quarantine_until``, ``quarantine_seconds``, ``trip_count``,
        ``tripped_at``, ``last_pnl``, ``last_limit``, ``step_down_profile``,
        ``last_trip_window_start``, ``requires_operator_clear``, ``cleared``,
        ``clear_path``, ``clear_rejection``, ``clear_stale``, ``clock_rollback``,
        ``effective_trip_reference``, ``trip_reason``, ``corrupt``,
        ``corruption_reason``, ``breaker_state_path`` and ``emergency``.

        The status is the MORE RESTRICTIVE merge of the primary risk state and
        the independent companion latch (SPEC-W1-14): a trip recorded in only one
        of the two files is still a trip. A corrupt/unreadable copy of either
        fails closed (``KILL_PROCESS``, an operator clear cannot be applied by a
        file the machine cannot trust).

        Wall-clock rollback (an NTP step backwards) never shortens a quarantine:
        the scheduled duration is always measured from the LATER of the persisted
        trip time and the risk-state files' mtimes, and never below the persisted
        ``quarantine_until``.
        """
        current = now or datetime.now(timezone.utc)
        if (
            not isinstance(current, datetime)
            or current.tzinfo is None
            or current.utcoffset() is None
        ):
            raise ValueError("breaker_status(now=...) must be a timezone-aware datetime")
        current = current.astimezone(timezone.utc)
        clear_path = clear_path or config.BREAKER_TRIP_RESET_PATH

        breaker = dict(self.breaker or {})
        trip_count = _breaker_int(breaker.get("trip_count"), 0)
        tripped_at = _parse_breaker_ts(breaker.get("tripped_at"))
        persisted_until = _parse_breaker_ts(breaker.get("quarantine_until"))
        window_start = _parse_breaker_ts(breaker.get("last_trip_window_start"))
        last_pnl = _breaker_float(breaker.get("last_pnl"))
        last_limit = _breaker_float(breaker.get("last_limit"))
        step_down_profile = breaker.get("step_down_profile") or None
        trip_reason = breaker.get("trip_reason") or None
        window_seconds = breaker_max_seconds()

        # -- wall-clock rollback guard --------------------------------------
        # Either durable copy can be the witness (the latch is written first).
        mtime = max(
            [
                value
                for value in (
                    _file_mtime_utc(self.state_path),
                    _file_mtime_utc(self.breaker_state_path),
                )
                if value is not None
            ],
            default=None,
        )
        durable_reference = tripped_at
        if mtime is not None and (durable_reference is None or mtime > durable_reference):
            durable_reference = mtime
        clock_rollback = (
            durable_reference is not None
            and (current + _CLOCK_TOLERANCE) < durable_reference
        )
        effective_reference = durable_reference if clock_rollback else tripped_at

        scheduled = breaker_quarantine_seconds(trip_count) if trip_count > 0 else 0
        effective_until = persisted_until
        if effective_reference is not None and scheduled > 0:
            # Never trust a shortened/persisted window: the scheduled duration from
            # the durable trip reference is a hard floor (fail closed).
            floor = effective_reference + timedelta(seconds=scheduled)
            effective_until = floor if effective_until is None else max(effective_until, floor)

        quarantined = effective_until is not None and current < effective_until
        window_expired = window_start is not None and (
            (current - window_start).total_seconds() > window_seconds
        )

        clear_payload, clear_rejection, clear_stale = _load_operator_clear(
            clear_path, tripped_at=tripped_at
        )
        if clear_rejection:
            print(f"[risk] OPERATOR CLEAR REJECTED -- {clear_rejection}")
        if clear_stale:
            print(
                f"[risk] operator clear file {clear_path} predates the latest trip "
                f"({tripped_at.isoformat() if tripped_at else 'unknown'}); it is "
                f"ignored -- 'cleared_at' must be >= 'tripped_at'. Rewrite it with "
                f"a fresh UTC clock (date -u +%Y-%m-%dT%H:%M:%S+00:00); if the "
                f"host clock rolled back, re-sync NTP first."
            )

        can_clear = (
            clear_payload is not None
            and not self._corrupt()
            and (quarantined or trip_count > 0)
        )
        cleared = False
        if can_clear:
            cleared = True
            quarantined = False
            effective_until = None
            scheduled = 0
            window_expired = False
            now_iso = current.isoformat()
            self.breaker = {
                "tripped_at": tripped_at.isoformat() if tripped_at else now_iso,
                "trip_count": 0,
                "last_pnl": last_pnl,
                "last_limit": last_limit,
                "quarantine_until": None,
                "step_down_profile": BREAKER_STEP_DOWN_PROFILE,
                "last_trip_window_start": (
                    window_start.isoformat() if window_start else now_iso
                ),
                # Additive forensics for the clear itself.
                "cleared_at": clear_payload["cleared_at"].isoformat(),
                "cleared_by": clear_payload["operator"],
                "clear_reason": clear_payload["reason"],
            }
            self.state = RiskState.FREEZE_NEW_ENTRIES
            self._last_change_ts = current
            trip_count = 0
            step_down_profile = BREAKER_STEP_DOWN_PROFILE
            window_start = _parse_breaker_ts(self.breaker["last_trip_window_start"])
            if not self._save():
                print(
                    "[risk] WARNING: operator clear could not be persisted; the "
                    "clear file remains authoritative for this boot."
                )
            print(
                f"[risk] OPERATOR CLEAR applied ({clear_payload['operator']}: "
                f"{clear_payload['reason']}) -- trip ladder reset, state -> "
                f"FREEZE_NEW_ENTRIES (never NORMAL)."
            )

        # ``cleared`` is idempotent/observable: a valid clear file keeps reporting
        # the cleared ladder on later calls (trip_count 0, nothing quarantined),
        # so an operator/status probe sees the same answer as the boot did.
        cleared = (
            clear_payload is not None
            and not self._corrupt()
            and trip_count == 0
            and not quarantined
        )

        requires_operator_clear = (
            not cleared
            and trip_count >= BREAKER_OPERATOR_CLEAR_TRIP_COUNT
            and not window_expired
        )

        if not cleared and quarantined:
            step_down_profile = BREAKER_STEP_DOWN_PROFILE
            # A softer state -- in memory OR in either durable copy -- is
            # escalated to KILL_PROCESS and re-persisted (a hand-edited file or a
            # half-updated pair must never outlive a boot).
            softer_on_disk = any(
                value is not None and value is not RiskState.KILL_PROCESS
                for value in (self._primary_state_on_disk, self._latch_state_on_disk)
            )
            if self.state is not RiskState.KILL_PROCESS or softer_on_disk:
                print(
                    f"[risk] breaker quarantine active until "
                    f"{effective_until.isoformat()} but state was "
                    f"{self.state.value}"
                    + (
                        f" (on disk: {self._primary_state_on_disk}, "
                        f"{self._latch_state_on_disk})"
                        if softer_on_disk
                        else ""
                    )
                    + "; escalating to KILL_PROCESS (fail closed)."
                )
                self.state = RiskState.KILL_PROCESS
                self._last_change_ts = current
                self._save()
            if self.breaker is not None and breaker.get("step_down_profile") != BREAKER_STEP_DOWN_PROFILE:
                self.breaker["step_down_profile"] = BREAKER_STEP_DOWN_PROFILE
                self._save()

        elif not cleared and not quarantined and trip_count > 0 and effective_until is not None:
            # Quarantine over. A >=3-trip requirement (I3) still refuses to start
            # until the operator clears it, so the state stays KILL_PROCESS.
            if not requires_operator_clear:
                changed = False
                if self.state is RiskState.KILL_PROCESS:
                    print(
                        f"[risk] breaker quarantine expired at "
                        f"{effective_until.isoformat()}; KILL_PROCESS -> "
                        f"FREEZE_NEW_ENTRIES (never NORMAL). A fresh promotion "
                        f"decision is required before new entries."
                    )
                    self.state = RiskState.FREEZE_NEW_ENTRIES
                    self._last_change_ts = current
                    changed = True
                if window_expired and self.breaker is not None:
                    print(
                        f"[risk] breaker clean window elapsed since "
                        f"{window_start.isoformat() if window_start else 'unknown'}; "
                        f"trip ladder reset (was trip_count={trip_count})."
                    )
                    self.breaker["trip_count"] = 0
                    self.breaker["quarantine_until"] = None
                    self.breaker["last_trip_window_start"] = current.isoformat()
                    self.breaker["step_down_profile"] = BREAKER_STEP_DOWN_PROFILE
                    trip_count = 0
                    trip_reason = None
                    scheduled = 0
                    window_start = current
                    changed = True
                if changed:
                    self._save()

        return {
            "schema_version": RISK_STATE_SCHEMA_VERSION,
            "state": self.state.value,
            "kill_process": self.state is RiskState.KILL_PROCESS,
            "quarantined": bool(quarantined),
            "quarantine_until": effective_until.isoformat() if effective_until else None,
            "quarantine_seconds": int(scheduled),
            "trip_count": int(trip_count),
            "tripped_at": tripped_at.isoformat() if tripped_at else None,
            "last_pnl": last_pnl,
            "last_limit": last_limit,
            "step_down_profile": step_down_profile,
            "last_trip_window_start": (
                window_start.isoformat() if window_start else None
            ),
            "requires_operator_clear": bool(requires_operator_clear),
            "cleared": bool(cleared),
            "clear_path": str(clear_path) if clear_path else None,
            "clear_rejection": clear_rejection,
            "clear_stale": bool(clear_stale),
            "clock_rollback": bool(clock_rollback),
            "effective_trip_reference": (
                effective_reference.isoformat() if effective_reference else None
            ),
            "trip_reason": trip_reason,
            "corrupt": bool(self._corrupt()),
            "corruption_reason": self.corruption_reason(),
            "breaker_state_path": str(self.breaker_state_path),
            "emergency": self._emergency is not None,
        }

    # -- trailing 7d loss / 72h freeze latch (SPEC-W7-01 item 10) ------------

    def record_equity_snapshot(
        self, equity: float, *, now: datetime | None = None
    ) -> bool:
        """Append one valid equity sample to the durable, bounded history.

        Returns ``False`` for an invalid equity/clock (nothing is appended; the
        trailing metric then stays unknown and fails closed under a ladder).
        The history is pruned to :data:`EQUITY_HISTORY_RETENTION` and capped at
        :data:`EQUITY_HISTORY_MAX_SAMPLES` without losing the window PEAK.
        """
        now_utc = _utc_or_none(now if now is not None else datetime.now(timezone.utc))
        if now_utc is None:
            return False
        try:
            value = float(equity)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(value) or value <= 0.0:
            return False
        self.equity_history.append((now_utc, value))
        self._prune_equity_history(now_utc)
        return True

    def _prune_equity_history(self, now: datetime) -> None:
        cutoff = now - EQUITY_HISTORY_RETENTION
        history = [(stamp, value) for stamp, value in self.equity_history if stamp >= cutoff]
        if len(history) > EQUITY_HISTORY_MAX_SAMPLES:
            # Bucket by time and keep each bucket's HIGHEST equity. The maximum
            # over bucket maxima is the true peak, so trailing-loss accuracy is
            # unchanged while the persisted file stays bounded.
            first_stamp = history[0][0]
            span = max((history[-1][0] - first_stamp).total_seconds(), 1.0)
            top_bucket = EQUITY_HISTORY_MAX_SAMPLES - 1
            buckets: dict[int, tuple[datetime, float]] = {}
            for stamp, value in history:
                index = min(
                    top_bucket,
                    int((stamp - first_stamp).total_seconds() / span * top_bucket),
                )
                current = buckets.get(index)
                if current is None or value > current[1]:
                    buckets[index] = (stamp, value)
            history = [buckets[index] for index in sorted(buckets)]
        self.equity_history = history

    def compute_trailing_7d_loss_pct(
        self, current_equity: float, *, now: datetime | None = None
    ) -> float | None:
        """Trailing 7-day return vs the window peak, or ``None`` if unknown.

        ``(current_equity - peak) / peak`` over valid persisted samples in
        ``[now - 7d, now]``. ``None`` means the metric CANNOT be evaluated
        (invalid current equity, no sample in the window, or corrupt/unreadable
        persisted history) and the offensive ladder must fail closed to
        ``FREEZE_NEW_ENTRIES``. It is never flattened to ``0.0``.
        """
        now_utc = _utc_or_none(now if now is not None else datetime.now(timezone.utc))
        if now_utc is None:
            return None
        try:
            current = float(current_equity)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(current) or current <= 0.0:
            return None
        if self._equity_history_corrupt:
            return None
        window_start = now_utc - TRAILING_LOSS_WINDOW
        samples = [
            value
            for stamp, value in self.equity_history
            if window_start <= stamp <= now_utc
        ]
        if not samples:
            return None
        peak = max(max(samples), current)
        if not math.isfinite(peak) or peak <= 0.0:
            return None
        return (current - peak) / peak

    def _latch_trailing_freeze(
        self, now: datetime, ladder: "DrawdownLadder"
    ) -> None:
        """Durably latch the 72h entry freeze (never shortens a live latch)."""
        until = now + timedelta(hours=int(ladder.freeze_hours))
        if self.freeze_until is None or until > self.freeze_until:
            self.freeze_until = until
            print(
                f"[risk] trailing 7d loss breached "
                f"{ladder.trailing_freeze_drawdown:.3f}; durable "
                f"{int(ladder.freeze_hours)}h freeze latched until "
                f"{until.isoformat()}"
            )

    # -- evaluation ----------------------------------------------------------

    def _fail_closed_reason(self, m: RiskMetrics) -> tuple[RiskState, str] | None:
        """Return the deny-new-entries state for unknown/critical telemetry.

        Unknown inputs must never look healthy (invariant I5): a missing or
        non-finite rolling PnL, an incomplete 24h window, the ``-1`` "unknown"
        open-order sentinel, and an unknown/critical API error rate all deny new
        entries at minimum, while stronger signals (drawdown, reconciliation)
        are still allowed to escalate further in ``_required_state``.
        """
        pnl = m.rolling_24h_pnl
        try:
            pnl_known = pnl is not None and math.isfinite(float(pnl))
        except (TypeError, ValueError):
            pnl_known = False
        if not pnl_known:
            # SPEC-W1-10: ``rolling_pnl is None`` (no history/equity) => deny new
            # entries, ``HALT_TRADING`` when the loss limit cannot be evaluated
            # at all, and never NORMAL. The limit is anchor-relative, so a
            # zero/unknown equity means there is nothing to evaluate: that is a
            # halt (LIQUIDATE_ONLY -- reductions stay allowed), not merely a
            # freeze. This is a FLOOR, not a ceiling: every worse signal above
            # (drawdown, reconciliation) already returned before reaching here.
            try:
                equity_value = None if m.equity is None else float(m.equity)
            except (TypeError, ValueError):
                equity_value = None
            if (
                equity_value is None
                or not math.isfinite(equity_value)
                or equity_value <= 0
            ):
                return RiskState.HALT_TRADING, (
                    "HALT_TRADING: rolling 24h PnL and equity unknown; "
                    "loss limit cannot be evaluated"
                )
            return RiskState.FREEZE_NEW_ENTRIES, (
                "HALT_TRADING (freeze new entries): rolling 24h PnL unknown"
            )
        if getattr(m, "rolling_window_complete", True) is False:
            return RiskState.FREEZE_NEW_ENTRIES, "rolling 24h window incomplete"

        try:
            unknown_order_count = int(m.open_order_count) < 0
        except (TypeError, ValueError):
            unknown_order_count = True
        if unknown_order_count:
            return RiskState.FREEZE_NEW_ENTRIES, "open order count unknown (limit_reached)"

        try:
            api_error_rate = float(m.api_error_rate)
        except (TypeError, ValueError):
            api_error_rate = 1.0
        if not math.isfinite(api_error_rate) or api_error_rate >= 1.0:
            return RiskState.FREEZE_NEW_ENTRIES, "api error rate unknown/critical"
        return None

    def _required_state(self, m: RiskMetrics) -> tuple[RiskState, str]:
        lim = self.limits
        # Corrupt persisted state (primary, companion latch, or an emergency
        # sentinel): only KILL_PROCESS, never anything softer.
        if self._corrupt():
            return RiskState.KILL_PROCESS, "corrupt risk state file"

        # SPEC-W1-10: the rolling 24h loss limit is evaluated for BOTH complete
        # and partial windows -- a breach is a breach no matter how much history
        # backs the anchor, so it escalates straight to KILL_PROCESS. This runs
        # before the "window incomplete => FREEZE_NEW_ENTRIES" fail-closed path
        # so a partial window can never soften an actual limit breach.
        pnl_value: float | None
        try:
            pnl_value = None if m.rolling_24h_pnl is None else float(m.rolling_24h_pnl)
        except (TypeError, ValueError):
            pnl_value = None
        try:
            daily_limit = float(lim.daily_loss_limit)
        except (TypeError, ValueError, AttributeError):
            daily_limit = float(config.DAILY_LOSS_LIMIT)
        if not math.isfinite(daily_limit):
            daily_limit = float(config.DAILY_LOSS_LIMIT)
        if pnl_value is not None and math.isfinite(pnl_value) and pnl_value <= daily_limit:
            return RiskState.KILL_PROCESS, (
                f"rolling 24h PnL {pnl_value:.2f} <= limit {daily_limit:.2f} "
                f"(window_complete={getattr(m, 'rolling_window_complete', True)})"
            )

        fail_closed = self._fail_closed_reason(m)

        # SPEC-W7-01 item 4: staleness is parsed ONCE, and an UNKNOWN or
        # unreadable value is treated exactly like critically stale data. Stale
        # data is a "stop adding risk" signal, never a "dump the book" signal:
        # blind LIQUIDATE_ONLY would market-sell every position on a telemetry
        # glitch. Only a verified catastrophic loss/reconciliation break may
        # force liquidation.
        try:
            staleness_seconds = float(m.data_staleness_seconds)
        except (TypeError, ValueError):
            staleness_seconds = float("nan")
        staleness_unknown = not math.isfinite(staleness_seconds) or staleness_seconds < 0.0

        # KILL_PROCESS: catastrophic / integrity failures (evaluated BEFORE the
        # softer telemetry failures, so an unknown staleness reading can never
        # soften a verified kill condition).
        if m.drawdown <= lim.kill_drawdown:
            return RiskState.KILL_PROCESS, f"drawdown {m.drawdown:.3f} <= kill"
        if not m.model_artifacts_valid:
            return RiskState.KILL_PROCESS, "model artifacts invalid during live trading"
        if not m.broker_available and m.positions_open:
            return RiskState.KILL_PROCESS, "broker unavailable while positions open"

        ladder = getattr(lim, "drawdown_ladder", None)

        # LIQUIDATE_ONLY: VERIFIED catastrophic/integrity failures. These are
        # evaluated BEFORE the softer telemetry gates on purpose (reviewer B2):
        # an unknown/unreadable staleness reading is a "stop adding risk"
        # signal and must never DOWNGRADE a real liquidation rung.
        if ladder is None and m.drawdown <= lim.liquidate_drawdown:
            return RiskState.LIQUIDATE_ONLY, f"drawdown {m.drawdown:.3f} <= liquidate"
        if m.major_reconciliation_breaks > 0:
            return RiskState.LIQUIDATE_ONLY, "unresolved major reconciliation break"
        if m.api_error_rate >= 0.5 and m.positions_open:
            return RiskState.LIQUIDATE_ONLY, "api error rate critically high"

        # Telemetry staleness: UNKNOWN is treated exactly like CRITICALLY
        # stale (never "fresh"). Both freeze NEW entries only -- telemetry
        # glitches must not market-sell the book.
        if staleness_unknown:
            return RiskState.FREEZE_NEW_ENTRIES, "data staleness unknown"
        if staleness_seconds > lim.max_data_staleness_seconds * 3:
            return RiskState.FREEZE_NEW_ENTRIES, "data critically stale (freeze entries)"

        if ladder is not None:
            # The offensive ladder REPLACES the legacy -3/-5/-8/-12 rungs; its
            # own -10/-12(7d)/-18/-25 thresholds already cover them. A
            # directional cut / 72h freeze is FREEZE_NEW_ENTRIES: the books are
            # not dumped, new directional risk is refused, reductions remain.
            now = _utc_or_none(getattr(m, "as_of", None))
            if now is None:
                # Without a trustworthy evaluation instant the latch cannot be
                # evaluated -> fail closed.
                return RiskState.FREEZE_NEW_ENTRIES, (
                    "risk evaluation time unknown; trailing 7d gate cannot run"
                )

            raw_trailing = getattr(m, "trailing_7d_loss_pct", None)
            try:
                trailing = (
                    None if raw_trailing is None else float(raw_trailing)  # type: ignore[arg-type]
                )
            except (TypeError, ValueError):
                trailing = None
            if trailing is None or not math.isfinite(trailing):
                # Incomplete/corrupt durable history. An offensive profile may
                # not trade blind to its trailing-loss rung.
                return RiskState.FREEZE_NEW_ENTRIES, (
                    "trailing 7d loss unknown (incomplete/corrupt history)"
                )

            if trailing <= float(ladder.trailing_freeze_drawdown):
                self._latch_trailing_freeze(now, ladder)
                return RiskState.FREEZE_NEW_ENTRIES, (
                    f"trailing 7d loss {trailing:.4f} <= "
                    f"{ladder.trailing_freeze_drawdown:.3f} (freeze "
                    f"{ladder.freeze_hours}h)"
                )
            if self.freeze_until is not None:
                if now < self.freeze_until:
                    # The latch outlives a recovery: the trigger may have
                    # cleared, but the book stays frozen until the 72h expires.
                    return RiskState.FREEZE_NEW_ENTRIES, (
                        "trailing 7d freeze latch active until "
                        f"{self.freeze_until.isoformat()}"
                    )
                print(
                    "[risk] trailing 7d freeze latch expired at "
                    f"{self.freeze_until.isoformat()}; trigger has cleared."
                )
                self.freeze_until = None

            action = ladder.action(
                drawdown=m.drawdown,
                trailing_7d_loss_pct=trailing,
            )
            if action is DrawdownAction.DIRECTIONAL_CUT:
                return RiskState.FREEZE_NEW_ENTRIES, (
                    f"drawdown {m.drawdown:.3f} <= directional cut "
                    f"{ladder.directional_cut_drawdown:.3f} (carry/arb only)"
                )

        # REDUCE_RISK.
        if ladder is None and m.drawdown <= lim.reduce_drawdown:
            return RiskState.REDUCE_RISK, f"drawdown {m.drawdown:.3f} <= reduce"
        if m.gross_exposure > lim.max_gross_exposure + _RISK_EPS:
            return RiskState.REDUCE_RISK, "gross exposure over limit"
        if abs(m.net_exposure) > lim.max_net_exposure + _RISK_EPS:
            return RiskState.REDUCE_RISK, "net exposure over limit"
        if m.largest_symbol_weight > lim.max_symbol_weight + _RISK_EPS:
            return RiskState.REDUCE_RISK, "symbol weight over limit"

        # FREEZE_NEW_ENTRIES.
        if ladder is None and m.drawdown <= lim.warn_drawdown:
            return RiskState.FREEZE_NEW_ENTRIES, f"drawdown {m.drawdown:.3f} <= warn"
        if staleness_seconds > lim.max_data_staleness_seconds:
            return RiskState.FREEZE_NEW_ENTRIES, "data stale (non-critical)"

        if fail_closed is not None:
            return fail_closed
        return RiskState.NORMAL, "all clear"

    def evaluate(self, metrics: RiskMetrics) -> RiskDecision:
        """Evaluate state transitions with escalate-now / recover-slowly rules."""
        previous = self.state

        # Track high-watermark equity for observability.
        if self.high_watermark_equity is None:
            self.high_watermark_equity = metrics.high_watermark_equity
        else:
            self.high_watermark_equity = max(
                self.high_watermark_equity, metrics.high_watermark_equity
            )

        required, reason = self._required_state(metrics)
        now = metrics.as_of

        if previous == RiskState.KILL_PROCESS:
            # Terminal state -- never auto-recovers.
            new_state = RiskState.KILL_PROCESS
            reason = "kill state is terminal"
        elif _severity_index(required) >= _severity_index(previous):
            new_state = required  # escalate immediately
        else:
            # Recovery: at most one severity level down, and only after cooldown.
            cooldown_ok = (
                self._last_change_ts is None
                or (now - self._last_change_ts) >= self.limits.cooldown
            )
            if cooldown_ok:
                new_state = _SEVERITY[max(0, _severity_index(previous) - 1)]
                reason = f"recovering toward {required.value}"
            else:
                new_state = previous
                reason = "cooldown active; holding state"

        if new_state != previous:
            self._last_change_ts = now
        self.state = new_state
        self._save()

        decision = self.permissions_for_state(new_state)
        # SPEC-W7-01 item 10: publish the ladder's sizing/hurdle multipliers on
        # the decision. ``evaluate`` is the only production path, so the
        # executor always sees them; ``permissions_for_state`` keeps the
        # neutral defaults used by direct/unit callers.
        kelly_multiplier = 1.0
        edge_hurdle_multiplier = 1.0
        directional_cap_multiplier = 1.0
        carry_arb_only = False
        ladder = getattr(self.limits, "drawdown_ladder", None)
        if ladder is not None:
            action = ladder.action(
                drawdown=metrics.drawdown,
                trailing_7d_loss_pct=getattr(metrics, "trailing_7d_loss_pct", None),
            )
            if action in (
                DrawdownAction.HALF_KELLY,
                DrawdownAction.DIRECTIONAL_CUT,
                DrawdownAction.KILL_PROCESS,
            ):
                kelly_multiplier = float(ladder.kelly_multiplier)
                edge_hurdle_multiplier = float(ladder.edge_hurdle_multiplier)
            if action is DrawdownAction.DIRECTIONAL_CUT:
                directional_cap_multiplier = float(
                    ladder.directional_cap_multiplier
                )
                carry_arb_only = True
        return dataclasses.replace(
            decision,
            previous_state=previous,
            reason=reason,
            kelly_multiplier=kelly_multiplier,
            edge_hurdle_multiplier=edge_hurdle_multiplier,
            directional_cap_multiplier=directional_cap_multiplier,
            carry_arb_only=carry_arb_only,
        )

    def permissions_for_state(self, state: RiskState) -> RiskDecision:
        """Return the permission matrix for a state (previous_state == state)."""
        flags = {
            RiskState.NORMAL: (True, True, True, False, False),
            RiskState.FREEZE_NEW_ENTRIES: (False, False, True, False, False),
            RiskState.REDUCE_RISK: (False, False, True, False, False),
            RiskState.LIQUIDATE_ONLY: (False, False, True, True, False),
            RiskState.KILL_PROCESS: (False, False, False, False, True),
        }[state]
        allow_new, allow_inc, allow_red, force_liq, kill = flags
        return RiskDecision(
            state=state,
            previous_state=state,
            reason=state.value,
            allow_new_entries=allow_new,
            allow_increase_exposure=allow_inc,
            allow_reduce_exposure=allow_red,
            force_liquidation=force_liq,
            kill_process=kill,
        )

    def is_order_allowed(
        self,
        *,
        state: RiskState,
        current_weight: float,
        target_weight_after: float,
        side: Literal["buy", "sell"],
        reduce_only: bool,
    ) -> bool:
        """Validate a single order against the current risk state."""
        if state == RiskState.KILL_PROCESS:
            return False

        exposure_before = abs(current_weight)
        exposure_after = abs(target_weight_after)
        increases = exposure_after > exposure_before + _RISK_EPS

        if state == RiskState.NORMAL:
            return True
        if state == RiskState.FREEZE_NEW_ENTRIES:
            return not increases
        if state == RiskState.REDUCE_RISK:
            return exposure_after < exposure_before - _RISK_EPS
        if state == RiskState.LIQUIDATE_ONLY:
            # Must reduce exposure AND move toward zero (no side flips).
            moves_toward_zero = (
                abs(target_weight_after) < abs(current_weight)
                and current_weight * target_weight_after >= -_RISK_EPS
            )
            return exposure_after < exposure_before - _RISK_EPS and moves_toward_zero
        return False


def load_breaker_status(
    *,
    risk_state_path: str | None = None,
    clear_path: str | None = None,
    now: datetime | None = None,
    limits: "RiskLimits | None" = None,
) -> dict:
    """Module-level convenience wrapper around ``RiskStateMachine.breaker_status``.

    Reads (and, where safety-positive, persists the transition of) the durable
    quarantine in ``risk_state_path or config.RISK_STATE_PATH`` together with
    its independent companion latch (``companion_breaker_path``).
    """
    machine = RiskStateMachine(
        limits=limits or RiskLimits.from_config(),
        state_path=risk_state_path or config.RISK_STATE_PATH,
    )
    return machine.breaker_status(now, clear_path=clear_path)


def persist_breaker_trip(
    *,
    pnl: float | None,
    limit: float | None,
    now: datetime | None = None,
    step_down_profile: str = BREAKER_STEP_DOWN_PROFILE,
    state_path: str | None = None,
    trip_reason: str | None = None,
) -> dict:
    """Durably record a trip before the caller exits (SPEC-W1-14 I1).

    A fresh machine instance is used on purpose: the persisted ``trip_count`` is
    the source of truth, so each real restart (or each trip event) increments
    once. The trip is written to the primary risk state AND the companion latch;
    raises only when neither could be written -- callers must log that loudly and
    still stop trading.
    """
    machine = RiskStateMachine(
        limits=RiskLimits.from_config(),
        state_path=state_path or config.RISK_STATE_PATH,
    )
    return machine.record_breaker_trip(
        now=now or datetime.now(timezone.utc),
        pnl=pnl,
        limit=limit,
        step_down_profile=step_down_profile,
        trip_reason=trip_reason,
    )


# ===========================================================================
# ADDITIVE: Immutable runtime risk policy (legacy constants above unchanged)
# ===========================================================================
# The legacy MAX_POSITION_SIZE / DAILY_LOSS_LIMIT / MAX_OPEN_POSITIONS constants
# remain the authoritative hard floor for the "research" profile. This layer adds
# named, immutable profiles that an operator can select (and only ever TIGHTEN)
# via environment variables. It is resolved ONCE at process startup and never
# re-read per order.

_RISK_PCT_FIELDS = ("max_position_pct", "max_gross_exposure_pct", "daily_loss_pct")


class RiskConfigurationError(Exception):
    """Raised when the risk profile/config is unknown, invalid, or loosening."""


class DrawdownAction(str, Enum):
    """The rung of the per-profile drawdown ladder that currently applies."""

    NONE = "NONE"
    HALF_KELLY = "HALF_KELLY"
    FREEZE_NEW_ENTRIES = "FREEZE_NEW_ENTRIES"
    DIRECTIONAL_CUT = "DIRECTIONAL_CUT"
    KILL_PROCESS = "KILL_PROCESS"


@dataclasses.dataclass(frozen=True)
class DrawdownLadder:
    """Immutable peak-to-trough / trailing-loss ladder for an offensive tier.

    SPEC-W7-01 item 10. Thresholds are NEGATIVE fractions of equity. The one
    exception is :attr:`trailing_freeze_drawdown`, which is compared against a
    TRAILING 7-day return (a different metric from peak-to-trough drawdown), so
    a calm-but-bleeding week cannot masquerade as a healthy book.

    The ladder is deliberately data, not free-form model logic: AI/model output
    has no field that can alter, skip or re-order a rung.
    """

    half_kelly_drawdown: float = -0.10
    trailing_freeze_drawdown: float = -0.12
    freeze_hours: int = 72
    directional_cut_drawdown: float = -0.18
    directional_cap_multiplier: float = 0.50
    kill_drawdown: float = -0.25
    sleeve_demote_drawdown: float = -0.30
    kelly_multiplier: float = 0.50
    edge_hurdle_multiplier: float = 1.50

    def __post_init__(self) -> None:
        thresholds = (
            self.half_kelly_drawdown,
            self.trailing_freeze_drawdown,
            self.directional_cut_drawdown,
            self.kill_drawdown,
            self.sleeve_demote_drawdown,
        )
        if any(not math.isfinite(float(t)) or float(t) >= 0.0 for t in thresholds):
            raise ValueError("drawdown ladder thresholds must be finite negatives.")
        if not (self.kill_drawdown <= self.directional_cut_drawdown <= self.half_kelly_drawdown):
            raise ValueError("drawdown ladder must escalate monotonically.")
        if not (0.0 < self.directional_cap_multiplier <= 1.0):
            raise ValueError("directional_cap_multiplier must be in (0, 1].")
        if not (0.0 < self.kelly_multiplier <= 1.0):
            raise ValueError("kelly_multiplier must be in (0, 1].")
        if self.edge_hurdle_multiplier < 1.0:
            raise ValueError("edge_hurdle_multiplier must be >= 1.0 (tighten only).")
        if int(self.freeze_hours) < 1:
            raise ValueError("freeze_hours must be >= 1.")

    def action(
        self,
        *,
        drawdown: float,
        trailing_7d_loss_pct: float | None = None,
    ) -> DrawdownAction:
        """Return the strictest rung this book state has reached.

        ``drawdown`` is peak-to-trough; ``trailing_7d_loss_pct`` (when known)
        is the trailing 7-day return. Unknown trailing data simply cannot fire
        the -12% freeze rung -- it never suppresses the drawdown rungs.
        """
        try:
            dd = float(drawdown)
        except (TypeError, ValueError):
            dd = float("nan")
        if math.isfinite(dd):
            if dd <= float(self.kill_drawdown):
                return DrawdownAction.KILL_PROCESS
            if dd <= float(self.directional_cut_drawdown):
                return DrawdownAction.DIRECTIONAL_CUT
        if trailing_7d_loss_pct is not None:
            try:
                trailing = float(trailing_7d_loss_pct)
            except (TypeError, ValueError):
                trailing = float("nan")
            if math.isfinite(trailing) and trailing <= float(
                self.trailing_freeze_drawdown
            ):
                return DrawdownAction.FREEZE_NEW_ENTRIES
        if math.isfinite(dd) and dd <= float(self.half_kelly_drawdown):
            return DrawdownAction.HALF_KELLY
        return DrawdownAction.NONE


# SPEC-W7-07b T1.2: hard ceilings that no owner override may loosen past.
HARD_MAX_DAILY_LOSS_PCT: float = 0.06
_MAX_OPEN_POSITIONS_SANITY_CAP: int = 5000


@dataclasses.dataclass(frozen=True)
class RiskPolicy:
    """Immutable resolved risk policy for a single process lifetime."""

    profile: str
    max_position_pct: float | None
    max_gross_exposure_pct: float | None
    daily_loss_pct: float | None
    max_position_size_abs: float
    daily_loss_limit_abs: float
    max_open_positions: int
    # Additive per-profile drawdown ladder (SPEC-W7-01). ``None`` keeps the
    # legacy fixed ladder exactly as it was.
    drawdown_ladder: DrawdownLadder | None = None
    # SPEC-W7-07b T1.2: Option 2A virtual bankroll + explicit-slot flag
    # (backwards compatible).
    virtual_equity_usd: float | None = None
    max_open_positions_explicit: bool = False


# Code-defined profiles. "research" resolves to the exact legacy $5 / -$10 / 3
# behavior. Absolute values are POSITIVE magnitudes here (sign applied later).
_RISK_PROFILES: dict[str, RiskPolicy] = {
    "research": RiskPolicy(
        profile="research",
        max_position_pct=None,
        max_gross_exposure_pct=None,
        daily_loss_pct=None,
        max_position_size_abs=5.00,
        daily_loss_limit_abs=10.00,
        max_open_positions=3,
    ),
    "micro_live": RiskPolicy(
        profile="micro_live",
        max_position_pct=0.02,
        max_gross_exposure_pct=0.25,
        daily_loss_pct=0.005,
        max_position_size_abs=100.00,
        daily_loss_limit_abs=50.00,
        max_open_positions=3,
    ),
    "small_live": RiskPolicy(
        profile="small_live",
        max_position_pct=0.05,
        max_gross_exposure_pct=0.50,
        daily_loss_pct=0.01,
        max_position_size_abs=1000.00,
        daily_loss_limit_abs=250.00,
        max_open_positions=5,
    ),
    # Sized for ~$10k-30k equity. At a $25k anchor: order cap
    # min($5000, 0.12*$25k)=$3000, daily loss -min($750, 0.03*$25k)=-$750.
    # ARMING IS EVIDENCE-GATED: see verify_promotion_evidence() below -- this
    # profile refuses to start without a qualifying prior-tier track record
    # unless the operator explicitly overrides (loudly, in the logs).
    "growth_live": RiskPolicy(
        profile="growth_live",
        max_position_pct=0.12,
        max_gross_exposure_pct=0.85,
        daily_loss_pct=0.03,
        max_position_size_abs=5000.00,
        daily_loss_limit_abs=750.00,
        max_open_positions=8,
    ),
    # SPEC-W7-01 / D-037: offensive micro-capital tier (~$1k-$5k). The
    # per-order cap is min(0.25 * equity, $1,250.00), the hard 24h breaker is
    # -6% (capped at $600 absolute), and the drawdown ladder is explicit data
    # (never AI/env-overridable). At a $1k book that is a $250 order cap and a
    # -$60 daily loss; at $5k it is $1,250 and -$300.
    "offensive_micro": RiskPolicy(
        profile="offensive_micro",
        max_position_pct=0.25,
        max_gross_exposure_pct=1.00,
        daily_loss_pct=0.06,
        max_position_size_abs=1250.00,
        daily_loss_limit_abs=600.00,
        max_open_positions=6,
        drawdown_ladder=DrawdownLadder(),
    ),
    # Extended-throughput paper-soak tier: research sizing ($5/order, $10/day)
    # with 12 concurrent slots so the soak accumulates statistically useful
    # fill counts in days instead of months. Risk is unchanged (order cap +
    # daily breaker bound the blast radius; slots gate data volume only).
    "soak": RiskPolicy(
        profile="soak",
        max_position_pct=None,
        max_gross_exposure_pct=0.05,
        daily_loss_pct=None,
        max_position_size_abs=5.00,
        daily_loss_limit_abs=10.00,
        # Effective slots = active universe size when SLOTS_FOLLOW_UNIVERSE
        # is on (execution replaces this field with the startup pool count);
        # 50 is the hard ceiling the pool itself can never exceed.
        max_open_positions=50,
    ),
    # SPEC-W7-07b T1.2: Option 2A paper-only profile. % -of-equity sizing on
    # the full paper balance (15% per stock, 100% gross, -6% 24h breaker);
    # paper-only (fails closed when config.PAPER is False).
    "offensive_paper": RiskPolicy(
        profile="offensive_paper",
        max_position_pct=0.15,
        max_gross_exposure_pct=1.00,
        daily_loss_pct=0.06,
        max_position_size_abs=25000.00,
        daily_loss_limit_abs=10000.00,
        max_open_positions=500,
        drawdown_ladder=DrawdownLadder(),
    ),
}


def _env_raw(name: str) -> str | None:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return None
    return raw.strip()


def _parse_pct_override(name: str, profile_value: float | None) -> float | None:
    """Parse a percentage override (0 < v <= 1). Reject invalid; clamp loosening."""
    raw = _env_raw(name)
    if raw is None:
        return profile_value
    try:
        value = float(raw)
    except ValueError as exc:
        raise RiskConfigurationError(f"{name} is not a number: {raw!r}") from exc
    if not math.isfinite(value) or not (0.0 < value <= 1.0):
        raise RiskConfigurationError(f"{name} must be a fraction in (0, 1], got {raw!r}.")
    if profile_value is not None and value > profile_value:
        # Loosening a defined ceiling: clamp down to the profile with a warning.
        print(
            f"[risk] WARNING: {name}={value} loosens profile ({profile_value}); "
            f"clamping to {profile_value}."
        )
        return profile_value
    return value


def _parse_abs_override(name: str, profile_value: float) -> float:
    """Parse a positive absolute override. Reject invalid; clamp loosening."""
    raw = _env_raw(name)
    if raw is None:
        return profile_value
    try:
        value = float(raw)
    except ValueError as exc:
        raise RiskConfigurationError(f"{name} is not a number: {raw!r}") from exc
    if not math.isfinite(value) or value <= 0:
        raise RiskConfigurationError(f"{name} must be a positive magnitude, got {raw!r}.")
    if value > profile_value:
        print(
            f"[risk] WARNING: {name}={value} loosens profile ({profile_value}); "
            f"clamping to {profile_value}."
        )
        return profile_value
    return value


def _parse_int_override(name: str, profile_value: int) -> int:
    """Parse a positive integer override. Reject invalid; clamp loosening."""
    raw = _env_raw(name)
    if raw is None:
        return profile_value
    try:
        value = int(raw)
    except ValueError as exc:
        raise RiskConfigurationError(f"{name} is not an integer: {raw!r}") from exc
    if value < 1:
        raise RiskConfigurationError(f"{name} must be >= 1, got {raw!r}.")
    if value > profile_value:
        print(
            f"[risk] WARNING: {name}={value} loosens profile ({profile_value}); "
            f"clamping to {profile_value}."
        )
        return profile_value
    return value


# ---------------------------------------------------------------------------
# SPEC-W7-07b T1.2: owner-authority parsers (normal, non-quarantined startup).
# Valid /etc/financebot.env overrides are honored directly (never clamped
# down to profile defaults), but invalid values still fail closed and the
# -6% daily-loss ceiling is never loosened.
# ---------------------------------------------------------------------------


def _parse_virtual_equity_override(
    name: str = "FINANCEBOT_VIRTUAL_EQUITY_USD",
) -> float | None:
    """Parse the optional virtual bankroll; unset/empty -> None."""
    raw = _env_raw(name)
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise RiskConfigurationError(f"{name} is not a number: {raw!r}") from exc
    if not math.isfinite(value) or value <= 0:
        raise RiskConfigurationError(
            f"{name} must be finite and > 0 (got {raw!r})."
        )
    return value


def _parse_pct_override_owner(name: str, profile_value: float | None) -> float | None:
    """Parse a (0, 1] owner override; invalid -> error, valid honored directly."""
    raw = _env_raw(name)
    if raw is None:
        return profile_value
    try:
        value = float(raw)
    except ValueError as exc:
        raise RiskConfigurationError(f"{name} is not a number: {raw!r}") from exc
    if not math.isfinite(value) or not (0.0 < value <= 1.0):
        raise RiskConfigurationError(f"{name} must be a fraction in (0, 1], got {raw!r}.")
    return value


def _parse_daily_loss_pct_owner(name: str, profile_value: float | None) -> float | None:
    """Parse the daily-loss pct owner override, capped at the -6% hard ceiling."""
    raw = _env_raw(name)
    if raw is None:
        # No override: the profile value itself must never exceed the hard cap
        # (defense in depth against a future profile edit).
        if profile_value is not None and profile_value > HARD_MAX_DAILY_LOSS_PCT:
            return HARD_MAX_DAILY_LOSS_PCT
        return profile_value
    try:
        value = float(raw)
    except ValueError as exc:
        raise RiskConfigurationError(f"{name} is not a number: {raw!r}") from exc
    if not math.isfinite(value) or not (0.0 < value <= 1.0):
        raise RiskConfigurationError(f"{name} must be a fraction in (0, 1], got {raw!r}.")
    if value > HARD_MAX_DAILY_LOSS_PCT:
        print(
            f"[risk] WARNING: {name}={value} exceeds hard ceiling "
            f"{HARD_MAX_DAILY_LOSS_PCT}; clamping to {HARD_MAX_DAILY_LOSS_PCT}."
        )
        return HARD_MAX_DAILY_LOSS_PCT
    return value


def _parse_abs_override_owner(name: str, profile_value: float) -> float:
    """Parse a positive owner override; invalid -> error, valid honored directly."""
    raw = _env_raw(name)
    if raw is None:
        return profile_value
    try:
        value = float(raw)
    except ValueError as exc:
        raise RiskConfigurationError(f"{name} is not a number: {raw!r}") from exc
    if not math.isfinite(value) or value <= 0:
        raise RiskConfigurationError(f"{name} must be a positive magnitude, got {raw!r}.")
    return value


def _parse_int_override_owner(name: str, profile_value: int) -> int:
    """Parse a 1..5000 owner int override; invalid -> error, valid honored directly."""
    raw = _env_raw(name)
    if raw is None:
        return profile_value
    try:
        value = int(raw)
    except ValueError as exc:
        raise RiskConfigurationError(f"{name} is not an integer: {raw!r}") from exc
    if value < 1 or value > _MAX_OPEN_POSITIONS_SANITY_CAP:
        raise RiskConfigurationError(
            f"{name} must be in 1..{_MAX_OPEN_POSITIONS_SANITY_CAP} (got {raw!r})."
        )
    return value


def resolve_effective_equity(
    policy: RiskPolicy | RiskLimits, equity: float | None
) -> float | None:
    """Option 2A effective equity; fail closed (None) on invalid real equity.

    When ``virtual_equity_usd`` is set and positive/finite, returns
    ``min(real, virtual)`` so a paper balance can be sized down to a smaller
    virtual bankroll and can never exceed actual account equity. Otherwise
    returns the real equity.
    """
    if equity is None or isinstance(equity, bool):
        return None
    try:
        real_eq = float(equity)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(real_eq) or real_eq <= 0:
        return None
    virt = getattr(policy, "virtual_equity_usd", None)
    if virt is not None:
        try:
            virt_f = float(virt)
        except (TypeError, ValueError):
            virt_f = None
        if virt_f is not None and math.isfinite(virt_f) and virt_f > 0:
            return min(real_eq, virt_f)
    return real_eq


def resolve_effective_slots(
    policy: RiskPolicy,
    universe_size: int | None = None,
    *,
    slots_follow_universe: bool | None = None,
) -> int:
    """Effective slot count; explicit owner slots win, else follow universe."""
    if bool(getattr(policy, "max_open_positions_explicit", False)):
        return int(policy.max_open_positions)
    follow = (
        bool(config.SLOTS_FOLLOW_UNIVERSE)
        if slots_follow_universe is None
        else bool(slots_follow_universe)
    )
    if follow and universe_size is not None:
        try:
            size = int(universe_size)
        except (TypeError, ValueError):
            size = 0
        if size >= 1:
            return size
    return int(policy.max_open_positions)


def resolve_risk_policy(
    *,
    risk_state_path: str | None = None,
    clear_path: str | None = None,
    now: datetime | None = None,
) -> RiskPolicy:
    """
    Resolve the immutable risk policy ONCE at startup.

    Selects ``FINANCEBOT_RISK_PROFILE`` (default ``research``) then applies
    owner ``/etc/financebot.env`` overrides. Unknown profiles and invalid/
    non-finite/out-of-range overrides raise :class:`RiskConfigurationError`
    and must stop startup before broker initialization.

    SPEC-W7-07b T1.2: normal (non-quarantined) startup honors valid owner
    overrides directly (no clamping down to profile defaults); the -6%
    daily-loss ceiling is never loosened past ``HARD_MAX_DAILY_LOSS_PCT``.
    Quarantine step-down (SPEC-W1-14) still tightens-only clamps to ``soak``.

    SPEC-W1-14: the durable circuit-breaker quarantine is consulted here, i.e.
    on every boot, **before** any broker exists:

    * ``requires_operator_clear`` (>= 3 trips inside one 7-day window, no valid
      ``models/breaker_clear.json``) raises ``SystemExit(1)`` even for ``soak`` --
      a restart loop can never re-arm the bot;
    * an active quarantine steps ``growth_live``/``small_live`` down to ``soak``
      and logs that ``FINANCEBOT_ALLOW_UNEARNED_PROMOTION`` is ignored;
    * the stepped-down profile's own ceilings and env overrides still apply.

    ``risk_state_path`` / ``clear_path`` / ``now`` are injectable for tests and
    operator drills; production always uses the config paths and the wall clock.
    """
    name = _env_raw("FINANCEBOT_RISK_PROFILE") or "research"
    name = name.lower()
    original_name = name
    base = _RISK_PROFILES.get(name)
    if base is None:
        raise RiskConfigurationError(
            f"Unknown risk profile {name!r}. Choose one of "
            f"{sorted(_RISK_PROFILES)}."
        )
    if name == "offensive_paper" and not bool(getattr(config, "PAPER", True)):
        raise RiskConfigurationError(
            "Profile 'offensive_paper' is paper-only (FINANCEBOT_PAPER must be true)."
        )

    status = load_breaker_status(
        risk_state_path=risk_state_path, clear_path=clear_path, now=now
    )
    if status["requires_operator_clear"]:
        print(
            f"[risk] ABORT -- breaker tripped >= "
            f"{BREAKER_OPERATOR_CLEAR_TRIP_COUNT} times within one window "
            f"(trip_count={status['trip_count']}, last_pnl={status['last_pnl']}, "
            f"last_limit={status['last_limit']}, "
            f"tripped_at={status['tripped_at']}); refusing to start profile "
            f"'{name}' -- every profile (including 'soak') needs an operator "
            f"clear file at {status['clear_path']} with "
            '{"cleared_at": "<ISO-8601>", "operator": "<name>", '
            '"reason": "<why>"}. See OPERATIONS.md (breaker operator reset).'
        )
        raise SystemExit(1)

    if status["quarantined"]:
        if name in _QUARANTINE_STEP_DOWN_PROFILES:
            print(
                f"[risk] STEP-DOWN -- circuit-breaker quarantine active until "
                f"{status['quarantine_until']} (trip_count={status['trip_count']}, "
                f"last_pnl={status['last_pnl']}, "
                f"last_limit={status['last_limit']}): requested profile "
                f"'{name}' is stepped down to '{BREAKER_STEP_DOWN_PROFILE}'. "
                f"{ALLOW_UNEARNED_PROMOTION_ENV} is ignored during quarantine."
            )
            name = BREAKER_STEP_DOWN_PROFILE
            base = _RISK_PROFILES[name]
        elif name == BREAKER_STEP_DOWN_PROFILE:
            print(
                f"[risk] breaker quarantine active until "
                f"{status['quarantine_until']} (trip_count={status['trip_count']}): "
                f"running requested profile '{name}' (already at/below soak sizing)."
            )

    # SPEC-W1-14 / SPEC-W7-07b: ANY active breaker quarantine (whether stepped
    # down to soak OR already requesting soak/research/micro_live) enforces
    # tighten-only clamping to base so normal-operation env overrides can never
    # weaken a durable breaker quarantine.
    quarantined_tighten_only = bool(status["quarantined"])
    virtual_equity_usd = _parse_virtual_equity_override()
    slots_raw = _env_raw("FINANCEBOT_MAX_OPEN_POSITIONS")
    slots_explicit = slots_raw is not None
    if quarantined_tighten_only:
        # SPEC-W1-14: tighten-only clamping to base still applies.
        daily_loss_pct_val = _parse_pct_override(
            "FINANCEBOT_DAILY_LOSS_LIMIT_PCT", base.daily_loss_pct
        )
        if daily_loss_pct_val is not None and daily_loss_pct_val > HARD_MAX_DAILY_LOSS_PCT:
            print(
                f"[risk] WARNING: FINANCEBOT_DAILY_LOSS_LIMIT_PCT={daily_loss_pct_val} "
                f"exceeds hard ceiling {HARD_MAX_DAILY_LOSS_PCT}; "
                f"clamping to {HARD_MAX_DAILY_LOSS_PCT}."
            )
            daily_loss_pct_val = HARD_MAX_DAILY_LOSS_PCT
        return RiskPolicy(
            profile=base.profile,
            max_position_pct=_parse_pct_override(
                "FINANCEBOT_MAX_POSITION_PCT", base.max_position_pct
            ),
            max_gross_exposure_pct=_parse_pct_override(
                "FINANCEBOT_MAX_GROSS_EXPOSURE_PCT", base.max_gross_exposure_pct
            ),
            daily_loss_pct=daily_loss_pct_val,
            max_position_size_abs=_parse_abs_override(
                "FINANCEBOT_MAX_POSITION_SIZE_ABS", base.max_position_size_abs
            ),
            daily_loss_limit_abs=_parse_abs_override(
                "FINANCEBOT_DAILY_LOSS_LIMIT_ABS", base.daily_loss_limit_abs
            ),
            max_open_positions=_parse_int_override(
                "FINANCEBOT_MAX_OPEN_POSITIONS", base.max_open_positions
            ),
            # The drawdown ladder is CODE-DEFINED data, never an env/AI field: it
            # travels with the selected profile verbatim.
            drawdown_ladder=base.drawdown_ladder,
            virtual_equity_usd=virtual_equity_usd,
            max_open_positions_explicit=slots_explicit,
        )
    # Normal (non-quarantined) startup: honor valid owner overrides directly.
    return RiskPolicy(
        profile=base.profile,
        max_position_pct=_parse_pct_override_owner(
            "FINANCEBOT_MAX_POSITION_PCT", base.max_position_pct
        ),
        max_gross_exposure_pct=_parse_pct_override_owner(
            "FINANCEBOT_MAX_GROSS_EXPOSURE_PCT", base.max_gross_exposure_pct
        ),
        daily_loss_pct=_parse_daily_loss_pct_owner(
            "FINANCEBOT_DAILY_LOSS_LIMIT_PCT", base.daily_loss_pct
        ),
        max_position_size_abs=_parse_abs_override_owner(
            "FINANCEBOT_MAX_POSITION_SIZE_ABS", base.max_position_size_abs
        ),
        daily_loss_limit_abs=_parse_abs_override_owner(
            "FINANCEBOT_DAILY_LOSS_LIMIT_ABS", base.daily_loss_limit_abs
        ),
        max_open_positions=_parse_int_override_owner(
            "FINANCEBOT_MAX_OPEN_POSITIONS", base.max_open_positions
        ),
        drawdown_ladder=base.drawdown_ladder,
        virtual_equity_usd=virtual_equity_usd,
        max_open_positions_explicit=slots_explicit,
    )


def resolve_position_cap(policy: RiskPolicy, equity: float | None) -> float:
    """
    Resolve the per-symbol TOTAL position notional cap.

        position_cap = min(max_position_size_abs, equity * max_position_pct)

    When ``max_position_pct`` is None the cap is the absolute magnitude. When
    equity is unavailable/invalid we fall back to the absolute magnitude (the
    pre-trade gate independently blocks exposure increases on unknown equity).
    Spec W7-07b: Option 2A effective equity (virtual bankroll) scales the pct
    leg; exits are never clamped elsewhere.
    """
    abs_cap = float(policy.max_position_size_abs)
    if policy.max_position_pct is None:
        return abs_cap
    effective = resolve_effective_equity(policy, equity)
    if effective is None:
        return abs_cap
    return min(abs_cap, effective * float(policy.max_position_pct))


def resolve_daily_loss_threshold(
    policy: RiskPolicy,
    anchor_equity: float | None,
) -> float:
    """
    Resolve the NEGATIVE rolling-24h daily-loss threshold.

        daily_loss_threshold = -min(daily_loss_limit_abs, anchor_equity * daily_loss_pct)

    When ``daily_loss_pct`` is None the threshold is ``-daily_loss_limit_abs``.
    The result is always negative (stricter-limit = negative min of positive
    magnitudes -- never max() on negatives).
    Spec W7-07b: Option 2A effective equity scales the pct leg.
    """
    abs_limit = float(policy.daily_loss_limit_abs)
    if policy.daily_loss_pct is None:
        return -abs_limit
    effective = resolve_effective_equity(policy, anchor_equity)
    if effective is None:
        return -abs_limit
    return -min(abs_limit, effective * float(policy.daily_loss_pct))


# ===========================================================================
# ADDITIVE: Promotion evidence gate (growth_live and future tiers)
# ===========================================================================
# Bigger allowance must be EARNED. A tier listed in _EVIDENCE_GATED_PROFILES
# refuses to arm unless *reconciled accounting-ledger fill truth* proves a
# qualifying prior-tier track record: enough fills, positive net realized PnL in
# exact Decimal arithmetic, and contained arrival-reference slippage. The check
# runs once at startup, before any broker initialization, and fails closed
# (caller exits) -- same philosophy as the model-artifact gate. An explicit
# operator override exists but shouts about itself, and NEVER bypasses a corrupt
# risk state, KILL_PROCESS, or an active breaker quarantine (SPEC-W1-14).

_EVIDENCE_GATED_PROFILES: frozenset[str] = frozenset({"growth_live"})

ALLOW_UNEARNED_PROMOTION_ENV = "FINANCEBOT_ALLOW_UNEARNED_PROMOTION"

# Gap names that only restate the fill_count verdict; reported once, not twice.
_FILL_COUNT_GAPS = frozenset({"no_fills", "insufficient_fills"})
_UNRECONCILED_GAP_PREFIX = "unreconciled_activity:"
_DEFAULT_ACCOUNT_LEDGER_PATH = "models/account_ledger.db"


class PromotionEvidenceError(RuntimeError):
    """Raised when a promotion-gated profile lacks qualifying track record."""


def _promotion_env_flag(name: str) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _format_decimal(value) -> str:
    """Render a Decimal as a plain (non-exponent) string for operator messages."""
    return format(value, "f")


def _finite_decimal(value: object):
    """Exact ``Decimal`` copy of ``value``, or ``None`` when it is not finite.

    Promotion evidence must be decided in exact arithmetic, so a float is only
    accepted through its shortest decimal spelling (``Decimal(str(value))``),
    and NaN/Infinity -- which ``Decimal`` happily represents -- are refused. A
    missing value (``None``) and a bool are never coerced into a number: an
    unverified PnL split must fail the gate, not default to zero (F6).
    """
    from decimal import Decimal, InvalidOperation

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        candidate = value
    else:
        try:
            candidate = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            return None
    return candidate if candidate.is_finite() else None


def _ledger_build_hint(db_path: str, paper: bool) -> str:
    """The exact operator command that (re)builds the artifact the gate reads."""
    mode_flag = "--paper" if paper else "--no-paper"
    return (
        f"      .venv/bin/python audit_account.py --db {db_path} "
        f"--since <ISO-8601-start> --opening-cash <cash> --confirm-empty-start "
        f"{mode_flag}"
    )


def _risk_state_reset_hint(state_path: str) -> str:
    """Operator command that clears a kill state into FREEZE, never NORMAL."""
    quoted = json.dumps(str(state_path))
    return (
        "      .venv/bin/python -c \"import json,pathlib; "
        f"p=pathlib.Path({quoted}); "
        "d=json.loads(p.read_text()); d['state']='FREEZE_NEW_ENTRIES'; "
        "p.write_text(json.dumps(d, indent=2))\""
    )


def _csv_fill_count_cross_check(
    trades_log_path: str | None,
    fills_log_path: str | None,
    ledger_fill_count: int,
) -> str | None:
    """Advisory CSV row-count comparison. A CSV is NEVER a PnL source.

    Returns a warning string (printed, never fatal) or ``None`` when the counts
    agree / no CSV exists. The accounting ledger remains the sole evidence
    source; a fabricated ``trades_log.csv`` can only ever produce this warning.
    """
    import csv as _csv

    for candidate, label in (
        (fills_log_path or config.FILLS_LOG_PATH, "fills_log"),
        (trades_log_path or config.TRADES_LOG_PATH, "trades_log"),
    ):
        try:
            if not candidate or not os.path.exists(candidate):
                continue
            with open(candidate, "r", newline="", encoding="utf-8") as fh:
                rows = sum(1 for _ in _csv.DictReader(fh))
        except Exception as exc:  # noqa: BLE001 -- advisory only, never fatal
            return (
                f"[risk] WARNING: could not read {label} at {candidate} for the "
                f"count cross-check ({exc}); it was NOT used as promotion evidence."
            )
        if rows != ledger_fill_count:
            return (
                f"[risk] WARNING: {label} at {candidate} has {rows} row(s) but the "
                f"accounting ledger has {ledger_fill_count} fill(s). CSV rows are "
                f"advisory only and were NOT used as promotion evidence."
            )
        return None
    return None


def verify_promotion_evidence(
    profile: str,
    *,
    trades_log_path: str | None = None,
    fills_log_path: str | None = None,
    risk_state_path: str | None = None,
    clear_path: str | None = None,
    min_trades: int = 50,
    max_slippage_bps_p95: float = 25.0,
    accounting_db_path: str | None = None,
) -> None:
    """
    Gate promotion-gated profiles behind reconciled fill truth.

    Order of checks (each fails closed):
      1. Profile not gated (research/micro_live/small_live/soak) -> return.
      2. Persisted risk state: unreadable/corrupt -> fail; ``KILL_PROCESS`` ->
         fail; breaker quarantine active, or >= 3 trips needing an operator
         clear, or an invalid operator clear file -> fail. These checks run
         FIRST and are never bypassed by the operator override (invariants I1 /
         SPEC-W1-14 I2). The breaker block is evaluated through
         ``load_breaker_status()`` -- i.e. the primary ``risk_state.json``, the
         companion ``breaker_state.json`` latch AND the
         ``breaker_state.json.EMERGENCY`` sentinel (written when NEITHER trip
         write succeeded) -- so a latch-only or sentinel-only halt also blocks
         the promotion, and the operator clear file (``clear_path``, default
         ``config.BREAKER_TRIP_RESET_PATH``) plus the wall-clock rollback guard
         behave exactly like a boot.
      3. Operator override ``FINANCEBOT_ALLOW_UNEARNED_PROMOTION`` truthy ->
         loud banner + return (steps 2 already passed).
      4. Accounting ledger (opened strictly read-only): unavailable, corrupt,
         schema-mismatched, or wrong account mode -> fail.
      5. Ledger fill truth: unreconciled activities -> fail; reconciliation gaps
         (e.g. clock-traveled fills) -> fail; fill_count < min_trades -> fail;
         realized PnL <= 0 (exact Decimal) -> fail; ANY fill without a recorded
         order-arrival reference price -> fail (slippage p95 is then unverified,
         never reported as `n/a`); p95 arrival-reference slippage > budget -> fail.

    ``trades_log.csv`` / ``fills_log.csv`` are used ONLY for an advisory row
    count cross-check warning: they can no longer supply fills or PnL, so a
    fabricated CSV with ``+$10k`` PnL cannot pass this gate.

    Raises PromotionEvidenceError with a human-readable report naming the exact
    missing/invalid artifact and the command that builds it.
    """
    if profile not in _EVIDENCE_GATED_PROFILES:
        return

    now = datetime.now(timezone.utc)
    override_requested = _promotion_env_flag(ALLOW_UNEARNED_PROMOTION_ENV)
    state_path = risk_state_path or config.RISK_STATE_PATH
    problems: list[str] = []

    # (2) Risk state FIRST: corrupt state / KILL / quarantine beat the override.
    # The companion breaker latch is consulted too: a trip recorded only in
    # models/breaker_state.json (because the primary write failed) must still
    # block a promotion (SPEC-W1-14).
    latch_path = companion_breaker_path(state_path) if state_path else None
    emergency_path = emergency_breaker_path(state_path) if state_path else None
    state_present = bool(state_path) and os.path.exists(state_path)
    latch_present = bool(latch_path) and os.path.exists(latch_path)
    # The emergency sentinel is the ONLY durable witness when both trip writes
    # failed, so its presence alone must open the fail-closed branch below.
    emergency_present = bool(emergency_path) and os.path.exists(emergency_path)
    if state_present or latch_present or emergency_present:
        if state_present:
            try:
                state_data = load_risk_state_file(state_path)
            except RiskStateFileError as exc:
                problems.append(
                    f"  - risk state artifact INVALID at {state_path}: {exc}. Promotion "
                    f"evidence cannot be trusted while the risk state is corrupt; back the "
                    f"file up, repair or remove it, then re-run this gate."
                )
            else:
                if state_data["state"] is RiskState.KILL_PROCESS:
                    problems.append(
                        f"  - risk state is KILL_PROCESS ({state_path}); resolve the kill "
                        f"condition and reset the file into FREEZE_NEW_ENTRIES (never "
                        f"NORMAL) before promoting, e.g.\n"
                        + _risk_state_reset_hint(state_path)
                    )
        # SPEC-W1-14: evaluate the durable quarantine exactly like a boot would
        # (operator clear file honoured, wall-clock rollback safe, latch merged).
        # The status call may escalate a softer state to KILL_PROCESS; that is
        # fail-closed.
        try:
            breaker = load_breaker_status(
                risk_state_path=state_path, clear_path=clear_path, now=now
            )
        except Exception as exc:  # noqa: BLE001 -- never let the gate pass
            problems.append(
                f"  - breaker quarantine status could not be evaluated from "
                f"{state_path} / {latch_path} / {emergency_path}: {exc}. "
                f"Promotion evidence cannot be trusted while the risk state is "
                f"unreadable."
            )
        else:
            if breaker["emergency"]:
                problems.append(
                    f"  - EMERGENCY SENTINEL present at {emergency_path}: the last "
                    f"breaker trip could not be persisted to either risk-state "
                    f"file (trip_count={breaker['trip_count']}, last_pnl="
                    f"{breaker['last_pnl']}, last_limit={breaker['last_limit']}). "
                    f"The bot is halted until an operator resolves the disk/"
                    f"filesystem problem, preserves the evidence and deliberately "
                    f"removes the sentinel (operator procedure: OPERATIONS.md)."
                )
            if breaker["corrupt"]:
                problems.append(
                    f"  - risk artifact UNTRUSTWORTHY: "
                    f"{breaker['corruption_reason']}. Promotion evidence cannot be "
                    f"trusted while the risk state or its breaker latch is corrupt "
                    f"or an emergency sentinel is present; resolve it (operator "
                    f"procedure: OPERATIONS.md), then re-run this gate."
                )
            if breaker["clear_rejection"]:
                problems.append(
                    f"  - operator clear file {breaker['clear_path']} was REJECTED: "
                    f"{breaker['clear_rejection']}. A clear file needs a valid "
                    f"ISO-8601 'cleared_at' (>= the trip time), a non-empty "
                    f"'operator' and a non-empty 'reason'."
                )
            if breaker["requires_operator_clear"]:
                problems.append(
                    f"  - circuit breaker requires an OPERATOR CLEAR: trip_count="
                    f"{breaker['trip_count']} within one window (last_pnl="
                    f"{breaker['last_pnl']}, last_limit={breaker['last_limit']}, "
                    f"tripped_at={breaker['tripped_at']}). Write "
                    f"{breaker['clear_path']} with "
                    f'{{"cleared_at": "<ISO-8601>", "operator": "<name>", '
                    f'"reason": "<why>"}} (operator procedure: OPERATIONS.md), '
                    f"which resets the ladder into FREEZE_NEW_ENTRIES (never "
                    f"NORMAL), then re-run this gate on fresh fill truth."
                )
            # A KILL_PROCESS state that is not already explained by corruption,
            # a quarantine or an operator-clear gate (e.g. the companion latch
            # says KILL_PROCESS but carries no breaker block) is still a halt.
            if breaker["kill_process"] and not (
                breaker["corrupt"]
                or breaker["quarantined"]
                or breaker["requires_operator_clear"]
                or breaker["clear_rejection"]
            ):
                problems.append(
                    f"  - risk state is KILL_PROCESS ({state_path} / "
                    f"{breaker['breaker_state_path']}); the kill state is terminal "
                    f"and is never auto-recovered. Resolve the kill condition and "
                    f"reset the file into FREEZE_NEW_ENTRIES (never NORMAL) before "
                    f"promoting, e.g.\n"
                    + _risk_state_reset_hint(state_path)
                )
            if breaker["quarantined"]:
                problems.append(
                    f"  - circuit breaker QUARANTINE active in {state_path} / "
                    f"{breaker['breaker_state_path']} until "
                    f"{breaker['quarantine_until']} (trip_count="
                    f"{breaker['trip_count']}, last_pnl="
                    f"{breaker['last_pnl']}, last_limit="
                    f"{breaker['last_limit']}). "
                    f"{ALLOW_UNEARNED_PROMOTION_ENV}=true does NOT bypass an active "
                    f"quarantine; wait for expiry, then re-run this gate on fresh "
                    f"fill truth (operator clear procedure: OPERATIONS.md)."
                )

    if problems:
        if override_requested:
            tail = (
                f"\n\n  >> {ALLOW_UNEARNED_PROMOTION_ENV}=true was IGNORED: an active "
                f"quarantine or an invalid/KILL risk state is never overridable. "
                f"Resolve the artifact above, then re-run this gate."
            )
        else:
            tail = (
                f"\n\n  >> Earn the promotion in a lower tier first, or set "
                f"{ALLOW_UNEARNED_PROMOTION_ENV}=true explicitly (logged)."
            )
        raise PromotionEvidenceError(
            f"Evidence gate for profile '{profile}' FAILED:\n"
            + "\n".join(problems)
            + tail
        )

    # (3) Operator override: evidence only -- never risk state or quarantine.
    if override_requested:
        print(
            f"[risk] OVERRIDE ACTIVE -- {ALLOW_UNEARNED_PROMOTION_ENV}=true: "
            f"arming '{profile}' WITHOUT earned evidence. This is logged "
            f"every startup on purpose."
        )
        return

    # Validate the gate's own thresholds before touching any artifact: a
    # non-finite budget or negative fill requirement must never silently
    # disable a check.
    try:
        required_fills = int(min_trades)
    except (TypeError, ValueError) as exc:
        raise PromotionEvidenceError(
            f"Evidence gate for profile '{profile}' FAILED:\n"
            f"  - min_trades is not an integer: {min_trades!r}. Fix the promotion "
            f"configuration and re-run."
        ) from exc
    if required_fills < 0:
        raise PromotionEvidenceError(
            f"Evidence gate for profile '{profile}' FAILED:\n"
            f"  - min_trades must be >= 0 (got {required_fills})."
        )
    try:
        slippage_budget = float(max_slippage_bps_p95)
    except (TypeError, ValueError) as exc:
        raise PromotionEvidenceError(
            f"Evidence gate for profile '{profile}' FAILED:\n"
            f"  - max_slippage_bps_p95 is not a number: {max_slippage_bps_p95!r}. "
            f"Fix the promotion configuration and re-run."
        ) from exc
    if not math.isfinite(slippage_budget) or slippage_budget < 0:
        raise PromotionEvidenceError(
            f"Evidence gate for profile '{profile}' FAILED:\n"
            f"  - max_slippage_bps_p95 must be finite and >= 0 "
            f"(got {max_slippage_bps_p95!r}); a NaN/negative budget would silently "
            f"disable the slippage check."
        )

    # (4) Ledger availability / scope. Imported lazily so the legacy guardrail
    # surface keeps working if the accounting module is unavailable.
    from decimal import Decimal

    from src.accounting import AccountingError, AccountingLedger

    db_path = accounting_db_path or getattr(
        config, "ACCOUNT_LEDGER_PATH", _DEFAULT_ACCOUNT_LEDGER_PATH
    )
    paper = bool(getattr(config, "PAPER", True))
    expected_mode = "paper" if paper else "live"

    try:
        ledger = AccountingLedger.open_readonly(db_path)
    except AccountingError as exc:
        raise PromotionEvidenceError(
            f"Evidence gate for profile '{profile}' FAILED:\n"
            f"  - accounting ledger unavailable at {db_path}: {exc}\n"
            f"    The ledger is the only accepted source of fill truth (CSV logs are "
            f"never used for PnL). Build it from broker activities with:\n"
            f"{_ledger_build_hint(db_path, paper)}\n"
        ) from exc

    try:
        if ledger.scope.mode != expected_mode:
            raise PromotionEvidenceError(
                f"Evidence gate for profile '{profile}' FAILED:\n"
                f"  - accounting ledger {db_path} is bound to '{ledger.scope.mode}' "
                f"scope (account {ledger.scope.account_id}) but this process is "
                f"configured for '{expected_mode}' (config.PAPER={paper}). Point "
                f"accounting_db_path / ACCOUNT_LEDGER_PATH at the {expected_mode} "
                f"ledger (use a {{scope}} placeholder for side-by-side paper/live DBs) "
                f"and rebuild it with:\n"
                f"{_ledger_build_hint(db_path, paper)}"
            )
        try:
            evidence = ledger.trading_evidence(min_trades=required_fills)
        except AccountingError as exc:
            raise PromotionEvidenceError(
                f"Evidence gate for profile '{profile}' FAILED:\n"
                f"  - accounting ledger at {db_path} could not be replayed: {exc}\n"
                f"    Rebuild it from broker activities with:\n"
                f"{_ledger_build_hint(db_path, paper)}"
            ) from exc
    finally:
        ledger.close()

    # (5) Evidence conditions, in the SPEC-W1-11 decision-table order.

    # (5a) SPEC-W2-05 I3 -- carry != alpha. ``TradingEvidence.realized_pnl`` is
    # the trading-only figure and sweep fills are not promotion fills. Verify
    # the split instead of trusting a field name: if a future refactor folds
    # SGOV dividends/interest/realized PnL back into "trading" PnL, promotion
    # must FAIL rather than silently count rate income as alpha.
    #
    # F6: ALL THREE of carry_pnl / trading_pnl / total_pnl must be PRESENT and
    # FINITE. The old defaults (``carry_pnl -> 0``, ``trading_pnl ->
    # realized_pnl``) and the ``total_pnl is not None`` guard meant an evidence
    # object that simply omitted the split passed the gate: unverified was
    # silently treated as "no carry".
    raw_carry = getattr(evidence, "carry_pnl", None)
    raw_trading = getattr(evidence, "trading_pnl", None)
    raw_total = getattr(evidence, "total_pnl", None)
    carry_pnl = _finite_decimal(raw_carry)
    trading_pnl = _finite_decimal(raw_trading)
    total_pnl = _finite_decimal(raw_total)
    if carry_pnl is None or trading_pnl is None or total_pnl is None:
        problems.append(
            f"  - carry/trading PnL split is unverified in {db_path}: "
            f"carry_pnl={raw_carry!r}, trading_pnl={raw_trading!r}, "
            f"total_pnl={raw_total!r}; all three must be present and finite so "
            f"SGOV carry is provably excluded from promotion evidence "
            f"(SPEC-W2-05 I3)."
        )
    else:
        if trading_pnl != evidence.realized_pnl:
            problems.append(
                f"  - promotion PnL is not trading-only: realized_pnl="
                f"{_format_decimal(evidence.realized_pnl)} but trading_pnl="
                f"{_format_decimal(trading_pnl)} in {db_path}. SGOV carry must "
                f"never be counted as trading alpha (SPEC-W2-05 I3)."
            )
        if (trading_pnl + carry_pnl) != total_pnl:
            problems.append(
                f"  - carry/trading PnL split is inconsistent in {db_path}: "
                f"total={_format_decimal(total_pnl)}, trading="
                f"{_format_decimal(trading_pnl)}, carry="
                f"{_format_decimal(carry_pnl)}; total must equal trading + "
                f"carry (SPEC-W2-05 I3)."
            )
    # Display value for the later operator messages: a verified Decimal is
    # formatted; an unverified one is shown as its RAW repr (never "0").
    carry_text = (
        _format_decimal(carry_pnl) if carry_pnl is not None else repr(raw_carry)
    )

    unreconciled_ids = [
        gap[len(_UNRECONCILED_GAP_PREFIX):]
        for gap in evidence.reconciliation_gaps
        if gap.startswith(_UNRECONCILED_GAP_PREFIX)
    ]
    if evidence.unreconciled_count:
        problems.append(
            f"  - unreconciled broker activities: {evidence.unreconciled_count} "
            f"activity record(s) in {db_path} could not be replayed into fill truth "
            f"(ids: {', '.join(unreconciled_ids[:5]) or 'unknown'}). Resolve them, "
            f"then re-sync the ledger with:\n{_ledger_build_hint(db_path, paper)}"
        )

    hard_gaps = [
        gap
        for gap in evidence.reconciliation_gaps
        if gap not in _FILL_COUNT_GAPS
        and not gap.startswith(_UNRECONCILED_GAP_PREFIX)
    ]
    if hard_gaps:
        problems.append(
            f"  - reconciliation gaps in {db_path}: {', '.join(hard_gaps)}. A "
            f"clock-traveled or otherwise inconsistent fill window cannot earn a "
            f"promotion; fix the clock/source and re-sync with:\n"
            f"{_ledger_build_hint(db_path, paper)}"
        )

    if evidence.fill_count < required_fills:
        carry_fill_count = int(getattr(evidence, "carry_fill_count", 0) or 0)
        problems.append(
            f"  - accounting ledger {db_path} holds {evidence.fill_count} executed "
            f"fill(s) (need >= {required_fills}); {evidence.reference_price_count} "
            f"fill(s) carried an arrival reference price. Order submissions are not "
            f"fills, and {carry_fill_count} SGOV sweep fill(s) are reported as "
            f"carry (never as trading fills). Accumulate real fills in a lower "
            f"tier, then rebuild with:\n"
            f"{_ledger_build_hint(db_path, paper)}"
        )

    # SPEC-W1-11 (I4) / spec §7 known limitation: a fill whose order-arrival
    # reference price was never recorded makes the slippage distribution
    # UNVERIFIED. Excluding it (the old behaviour) let a promotion pass with
    # ``slippage p95 = n/a``, i.e. exactly the silent 0bps assumption the spec
    # forbids -- so a single missing reference now blocks promotion.
    missing_references = max(
        int(getattr(evidence, "missing_reference_price_count", 0) or 0),
        int(evidence.fill_count) - int(evidence.reference_price_count),
    )
    if evidence.fill_count > 0 and (
        evidence.slippage_bps_p95 is None
        or evidence.reference_price_count < evidence.fill_count
        or missing_references > 0
    ):
        problems.append(
            f"  - slippage p95 is unverified: missing arrival reference_price on "
            f"fills -- {missing_references} of {evidence.fill_count} fill(s) in "
            f"{db_path} have no order-arrival reference price "
            f"(reference_price_count={evidence.reference_price_count}, "
            f"p95={'n/a' if evidence.slippage_bps_p95 is None else f'{evidence.slippage_bps_p95:.1f}bps'}). "
            f"Slippage cannot be measured, and an unmeasured fill is never assumed "
            f"0bps. Record the arrival reference for every submitted order "
            f"(order_acks_log.csv is matched to broker fills during account sync / "
            f"audit_account.py), then rebuild the ledger with:\n"
            f"{_ledger_build_hint(db_path, paper)}"
        )

    if evidence.realized_pnl <= Decimal("0"):
        problems.append(
            f"  - ledger net realized PnL is "
            f"{_format_decimal(evidence.realized_pnl)}"
            f" (pnl_source={evidence.pnl_source}, {db_path}); it must be > 0. This "
            f"is TRADING PnL only: SGOV carry "
            f"{carry_text} is reported separately and excluded "
            f"(SPEC-W2-05 I3), so sweeping idle cash can never earn a promotion. "
            f"Feed truth is ledger-only -- a positive 'pnl' column in a CSV is not "
            f"evidence. Inspect the ledger by rebuilding it with:\n"
            f"{_ledger_build_hint(db_path, paper)}"
        )

    if (
        evidence.slippage_bps_p95 is not None
        and evidence.slippage_bps_p95 > slippage_budget
    ):
        problems.append(
            f"  - p95 arrival-reference fill slippage "
            f"{evidence.slippage_bps_p95:.1f}bps exceeds the "
            f"{slippage_budget:.1f}bps budget "
            f"({evidence.reference_price_count} fill(s) with a recorded reference "
            f"price in {db_path}; fills without one are excluded, never assumed 0bps). "
            f"Reduce slippage and re-measure; evidence is rebuilt with:\n"
            f"{_ledger_build_hint(db_path, paper)}"
        )

    if problems:
        raise PromotionEvidenceError(
            f"Evidence gate for profile '{profile}' FAILED:\n"
            + "\n".join(problems)
            + f"\n\n  >> Earn the promotion in a lower tier first, or set "
            f"{ALLOW_UNEARNED_PROMOTION_ENV}=true explicitly (logged)."
        )

    csv_warning = _csv_fill_count_cross_check(
        trades_log_path, fills_log_path, evidence.fill_count
    )
    if csv_warning:
        print(csv_warning)

    p95_text = (
        "n/a (no fill carried a reference price)"
        if evidence.slippage_bps_p95 is None
        else f"{evidence.slippage_bps_p95:.1f}bps"
    )
    print(
        f"[risk] Evidence gate PASSED for '{profile}': {evidence.fill_count} "
        f"accountable fill(s) from {db_path} "
        f"[{evidence.window_start.isoformat() if evidence.window_start else 'n/a'} .. "
        f"{evidence.window_end.isoformat() if evidence.window_end else 'n/a'}], "
        f"net realized trading PnL {_format_decimal(evidence.realized_pnl)} "
        f"(pnl_source={evidence.pnl_source}; SGOV carry "
        f"{carry_text} excluded, "
        f"{getattr(evidence, 'carry_fill_count', 0)} sweep fill(s)), "
        f"p95 slippage {p95_text}."
    )
