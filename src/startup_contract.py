"""
Live startup contract: prove we can actually trade BEFORE any capital exists.

The dual-horizon engine must never construct a ``Broker`` (i.e. reach live
capital) on a registry or a feature store that cannot support a decision. This
module is the single, testable gate that runs first:

    1. the REQUIRED live model roles are registered AND loadable,
    2. enough of the universe has a FRESH price to look at, and
    3. enough of the universe has a COMPLETE interday feature row to decide on.

Anything short of that raises ``StartupContractError`` with an actionable
remediation list; ``run_bot.run_dual`` turns that into ``SystemExit(1)`` while
the broker object does not yet exist.

Model role contract (SPEC-W1-07 / FBOT-01 D3)
---------------------------------------------
``REQUIRED_LIVE_MODEL_ROLES`` is the *only* artifact contract the live path
depends on. ``regime`` is NOT a model artifact: it is computed deterministically
from the feature snapshot by ``src/strategist.py::_classify_regime``. It is
declared explicitly in ``DETERMINISTIC_ROLE_CONTRACT`` below so the role is
neither silently required (which would block every live start, because
``train_dual.py`` never registers it) nor silently ignored.

Freshness semantics (anti-lookahead, invariant I3)
--------------------------------------------------
A price only counts as coverage when ALL of the following hold:

  * ``available_at <= as_of`` -- a revised/late-published value can never leak
    backward in time, and
  * ``age = as_of - available_at <= max_staleness_seconds`` -- a historical
    record is never "fresh" merely because it exists.

Stale prices therefore contribute 0.0 coverage, exactly like missing prices.

Feature-completeness semantics (invariant I5)
---------------------------------------------
The interday snapshot fills absent inputs with ``0.0`` and records that fact in
``<column>_missing`` indicators (see ``src/data.py::_add_missing_indicators``).
A symbol's row is "complete" only when every required feature is present,
finite, and carries a zero ``<column>_missing`` indicator. Features derived from
optional macro/SEC/news sources (``OPTIONAL_INTERDAY_FEATURE_COLUMNS``) are
excluded from the requirement: they are legitimately absent for an operator who
has not ingested that source yet, and their absence is already surfaced to the
model through the ``_missing`` indicators.

Naive datetimes
---------------
``as_of`` may be naive; a naive datetime is interpreted as UTC (documented,
pinned by ``tests/test_startup_contract.py``) so a caller cannot accidentally
shift the freshness window by the host's local offset.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

import pandas as pd

import config

__all__ = [
    "DETERMINISTIC_ROLE_CONTRACT",
    "OPTIONAL_INTERDAY_FEATURE_COLUMNS",
    "REQUIRED_LIVE_MODEL_ROLES",
    "CoverageReport",
    "StartupContractError",
    "StartupContractReport",
    "verify_live_startup_contract",
]


# The required live model roles. `train_dual.py` registers `expected_return`;
# demanding anything else would make every live start abort.
REQUIRED_LIVE_MODEL_ROLES: tuple[str, ...] = ("expected_return",)

# Roles that are resolved WITHOUT an artifact, declared so they can never be
# silently required (which would block startup) or silently dropped (which would
# hide where the value comes from).
DETERMINISTIC_ROLE_CONTRACT: dict[str, str] = {
    "regime": "deterministic: src/strategist.py _classify_regime(features); no artifact",
}

# Interday feature columns that are allowed to be absent without failing the
# contract: each one depends on an optional upstream source (FRED/BLS/SEC/news)
# whose absence is already encoded in the `<column>_missing` indicator.
OPTIONAL_INTERDAY_FEATURE_COLUMNS: frozenset[str] = frozenset(
    {
        "curve_10y_2y",
        "curve_10y_3m",
        "curve_curvature",
        "cpi_yoy",
        "cpi_yoy_chg_3m",
        "unemployment",
        "unemployment_chg_3m",
        "fed_funds_rate",
        "filing_age_days",
        "news_intensity",
        # SPEC-W3-10 Intel v2 features (like news/macro above): each is an
        # optional upstream source whose absence is encoded in the
        # ``intel:<field>_missing`` indicator. Stored cells for absent
        # intel are NaN pre-indicator, so they must stay OFF the required
        # set or every no-intel snapshot would fail feature coverage.
        "intel:entity_precision",
        "intel:novelty_weighted_count",
        "intel:material_8k_count_5d",
        "intel:insider_cluster_score_14d",
        "intel:gpr_shock_z",
        "intel:gdelt_shock_intensity",
        "intel:causal_horizon_mode",
    }
)

# Remedy commands quoted in the abort message. Kept as constants so the tests
# can assert the message stays actionable if the text is ever refactored.
_REMEDY_FEATURE_STORE = "python build_feature_store.py"
_REMEDY_TRAIN = "python train_dual.py"
_REMEDY_RERUN = "python run_bot.py --engine dual"

# Off-hours equity freshness window (SPEC-W6-06): 4 calendar days of
# staleness covers Fri 16:00 ET -> Mon 09:30 ET plus 3-day holiday weekends.
CLOSED_MARKET_EQUITY_MAX_STALENESS_SECONDS: int = 4 * 24 * 3600


class StartupContractError(RuntimeError):
    """Raised when the live startup contract is not satisfied.

    Carries the structured evidence so callers (and tests) can assert on the
    numbers, not just the message:

      * ``problems`` -- every independent failure, as human-readable text.
      * ``coverage`` -- the :class:`CoverageReport` that was computed.
    """

    def __init__(
        self,
        message: str,
        *,
        problems: tuple[str, ...] = (),
        coverage: "CoverageReport | None" = None,
    ) -> None:
        super().__init__(message)
        self.problems = tuple(problems)
        self.coverage = coverage


@dataclass(frozen=True)
class CoverageReport:
    """Per-universe data coverage evidence gathered at one ``as_of``.

    Attributes:
        symbols_required: The normalized (deduped) live universe.
        symbols_with_price: Symbols with a FRESH numeric close at ``as_of``.
        price_coverage: ``len(symbols_with_price) / len(symbols_required)``.
        feature_coverage: Fraction of the universe with a COMPLETE interday
            feature row at ``as_of``.
        stalest_seconds: Age of the oldest *newest-price* among the required
            symbols; ``math.inf`` when no symbol has any eligible price at all.
        missing_symbols: ``symbols_required`` minus ``symbols_with_price``
            (order preserved), i.e. the symbols we would trade blind.
        as_of: The decision timestamp, normalized to timezone-aware UTC.
    """

    symbols_required: tuple[str, ...]
    symbols_with_price: tuple[str, ...]
    price_coverage: float
    feature_coverage: float
    stalest_seconds: float
    missing_symbols: tuple[str, ...]
    as_of: datetime


@dataclass(frozen=True)
class StartupContractReport:
    """Successful contract verification evidence.

    ``problems`` is empty for a returned report by construction: any problem
    raises :class:`StartupContractError` instead. It is kept so callers can log
    the verified-empty state uniformly with the failure path.
    """

    registry_roles: tuple[str, ...]
    coverage: CoverageReport
    problems: tuple[str, ...]


# ---------------------------------------------------------------------------
# Public entrypoint
# ---------------------------------------------------------------------------


def verify_live_startup_contract(
    *,
    feature_store: Any,
    model_registry: Any,
    symbols: Iterable[str],
    as_of: datetime,
    required_roles: tuple[str, ...] = REQUIRED_LIVE_MODEL_ROLES,
    min_price_coverage: float = config.MIN_PRICE_COVERAGE,
    min_feature_coverage: float = config.MIN_FEATURE_COVERAGE,
    max_staleness_seconds: int = config.STARTUP_MAX_DATA_STALENESS_SECONDS,
    allow_closed_market_equity_close: bool = False,
    hourly_bar_grace_seconds: int = 0,
    require_live_news: bool = False,
    news_jsonl_path: str | Path | None = None,
    live_news_status_path: str | Path | None = None,
    max_news_age_hours: float = 24.0,
) -> StartupContractReport:
    """Verify the live model/price/feature contract, or raise.

    Runs synchronously and side-effect free: nothing is written, no broker is
    built, no retry loop is entered (so a failing start can never race
    ``Broker()``).

    Args:
        feature_store: A ``PointInTimeFeatureStore`` (or duck-typed equivalent)
            exposing ``coverage_report`` and ``build_interday_snapshot``.
        model_registry: A ``ModelRegistry`` (or duck-typed equivalent) exposing
            ``verify(required_roles)``. Missing/invalid artifacts are reported,
            never retried.
        symbols: The live universe to verify. Normalized by stripping
            whitespace, dropping empties, and de-duplicating in order (the
            active universe is ``CORE_UNIVERSE + HEDGE_UNIVERSE``, which can
            legitimately overlap).
        as_of: Decision timestamp. A naive datetime is treated as UTC.
        required_roles: Model roles that must be registered and loadable.
        min_price_coverage: Minimum fresh-price fraction (``config``).
        min_feature_coverage: Minimum complete-feature-row fraction (``config``).
        max_staleness_seconds: Freshness window for prices.
        allow_closed_market_equity_close: When ``True`` AND ``as_of`` is
            outside XNYS regular hours, non-crypto equity symbols accept a
            completed close with ``age <=
            CLOSED_MARKET_EQUITY_MAX_STALENESS_SECONDS`` (4 calendar days).
            Crypto symbols always strictly use ``max_staleness_seconds``.
            Defaults to ``False`` (all symbols strict).

    Returns:
        StartupContractReport: on full success (``problems == ()``).

    Raises:
        StartupContractError: listing every problem, the blind symbols, and the
            remediation commands.
    """
    if (
        isinstance(hourly_bar_grace_seconds, bool)
        or not isinstance(hourly_bar_grace_seconds, int)
        or hourly_bar_grace_seconds < 0
    ):
        raise ValueError(
            "hourly_bar_grace_seconds must be a non-negative integer, "
            f"got {hourly_bar_grace_seconds!r}."
        )
    as_of_utc = _as_utc(as_of)
    symbol_tuple = _normalize_symbols(symbols)
    max_staleness = float(max_staleness_seconds) + float(hourly_bar_grace_seconds)

    problems: list[str] = []

    if not symbol_tuple:
        problems.append(
            "No live symbols were supplied, so coverage cannot be verified. "
            "Check CORE_UNIVERSE / HEDGE_UNIVERSE (or the active-universe file)."
        )

    registry_roles = _registry_roles(model_registry)
    problems.extend(_model_role_problems(model_registry, required_roles))

    priced, stalest_seconds, price_problems = _scan_prices(
        feature_store=feature_store,
        symbols=symbol_tuple,
        as_of=as_of_utc,
        max_staleness_seconds=max_staleness,
        allow_closed_market_equity_close=allow_closed_market_equity_close,
    )
    problems.extend(price_problems)

    complete, feature_problems = _scan_features(
        feature_store=feature_store,
        symbols=symbol_tuple,
        as_of=as_of_utc,
    )
    problems.extend(feature_problems)

    if require_live_news:
        news_path = (
            Path(news_jsonl_path)
            if news_jsonl_path is not None
            else Path(getattr(config, "FEATURE_STORE_PATH", "data/feature_store")) / "news.jsonl"
        )
        status_path = (
            Path(live_news_status_path)
            if live_news_status_path is not None
            else Path("models/live_news_status.json")
        )
        problems.extend(
            _scan_live_news(
                news_jsonl_path=news_path,
                live_news_status_path=status_path,
                as_of=as_of_utc,
                max_news_age_hours=max_news_age_hours,
            )
        )

    universe_size = len(symbol_tuple)
    priced_set = set(priced)
    complete_set = set(complete)
    price_coverage = (len(priced) / universe_size) if universe_size else 0.0
    feature_coverage = (len(complete) / universe_size) if universe_size else 0.0
    missing_price_symbols = tuple(s for s in symbol_tuple if s not in priced_set)
    feature_blind_symbols = tuple(s for s in symbol_tuple if s not in complete_set)

    coverage = CoverageReport(
        symbols_required=symbol_tuple,
        symbols_with_price=priced,
        price_coverage=price_coverage,
        feature_coverage=feature_coverage,
        stalest_seconds=stalest_seconds,
        missing_symbols=missing_price_symbols,
        as_of=as_of_utc,
    )

    if universe_size and price_coverage < float(min_price_coverage):
        problems.append(
            f"Price coverage {price_coverage:.0%} ({len(priced)}/{universe_size}) is "
            f"below the required {float(min_price_coverage):.0%}: no fresh close "
            f"(available_at <= {as_of_utc.isoformat()} and age <= "
            f"{int(max_staleness)}s) for {', '.join(missing_price_symbols) or '<none>'}. "
            f"Stalest symbol's newest price is {_format_age(stalest_seconds)} old."
        )
    if universe_size and feature_coverage < float(min_feature_coverage):
        problems.append(
            f"Feature coverage {feature_coverage:.0%} "
            f"({len(complete)}/{universe_size}) is below the required "
            f"{float(min_feature_coverage):.0%}: incomplete interday feature rows "
            f"(missing/NaN required columns) for "
            f"{', '.join(feature_blind_symbols) or '<none>'}."
        )

    if problems:
        raise StartupContractError(
            _format_failure(problems=problems, coverage=coverage),
            problems=tuple(problems),
            coverage=coverage,
        )

    return StartupContractReport(
        registry_roles=registry_roles,
        coverage=coverage,
        problems=(),
    )


def _scan_live_news(
    *,
    news_jsonl_path: Path,
    live_news_status_path: Path | None,
    as_of: datetime,
    max_news_age_hours: float,
) -> list[str]:
    """Fail-closed live news contract (SPEC-W7-06l): never allow silent empty news."""
    problems: list[str] = []
    if not news_jsonl_path.exists():
        return [
            f"Live news store missing ({news_jsonl_path}). "
            "Run `python ops/intel_collector.py --once` before starting the bot."
        ]
    try:
        size = news_jsonl_path.stat().st_size
    except OSError as exc:
        return [f"Live news store unreadable ({news_jsonl_path}): {exc}"]
    if size <= 0:
        return [
            f"Live news store is empty (0 bytes at {news_jsonl_path}). "
            "Run `python ops/intel_collector.py --once` before starting the bot."
        ]

    max_age_s = float(max_news_age_hours) * 3600.0
    fresh_count = 0
    newest_age_s: float | None = None
    try:
        with news_jsonl_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                ts_raw = rec.get("available_at") or rec.get("timestamp")
                if not isinstance(ts_raw, str) or not ts_raw.strip():
                    continue
                try:
                    ts_dt = datetime.fromisoformat(ts_raw.strip().replace("Z", "+00:00"))
                    if ts_dt.tzinfo is None or ts_dt.utcoffset() is None:
                        continue
                    ts_utc = ts_dt.astimezone(timezone.utc)
                except ValueError:
                    continue
                age_s = (as_of - ts_utc).total_seconds()
                if age_s < -60.0:
                    continue
                if newest_age_s is None or age_s < newest_age_s:
                    newest_age_s = age_s
                if age_s <= max_age_s:
                    fresh_count += 1
    except OSError as exc:
        return [f"Failed reading live news store ({news_jsonl_path}): {exc}"]

    if fresh_count == 0:
        age_note = (
            f"newest headline is {_format_age(newest_age_s)} old"
            if newest_age_s is not None
            else "no timestamped headlines found"
        )
        problems.append(
            f"Live news store has 0 fresh headlines within {max_news_age_hours:.1f}h "
            f"at {news_jsonl_path} ({age_note}). Run `python ops/intel_collector.py --once`."
        )

    if live_news_status_path is not None and live_news_status_path.exists():
        try:
            st = json.loads(live_news_status_path.read_text(encoding="utf-8"))
            if isinstance(st, dict) and st.get("healthy") is False:
                errs = st.get("errors") or []
                problems.append(
                    f"Live news collector reported unhealthy status in {live_news_status_path}: "
                    f"{'; '.join(str(e) for e in errs[:3]) or 'collector unhealthy'}"
                )
        except (OSError, ValueError) as exc:
            problems.append(f"Live news status file unreadable ({live_news_status_path}): {exc}")

    return problems


# ---------------------------------------------------------------------------
# Model role verification
# ---------------------------------------------------------------------------


def _model_role_problems(
    model_registry: Any, required_roles: tuple[str, ...]
) -> list[str]:
    """Verify every required role, converting ANY failure into a problem.

    ``ModelRegistry.verify`` raises ``ModelArtifactError`` for missing, empty,
    mismatched-objective or unloadable artifacts; a filesystem problem surfaces
    as ``OSError``. Both must abort startup, so every exception is caught here
    and turned into an actionable problem -- never a retry loop.
    """
    problems: list[str] = []

    deterministic_required = [
        role for role in required_roles if role in DETERMINISTIC_ROLE_CONTRACT
    ]
    if deterministic_required:
        details = "; ".join(
            f"{role}: {DETERMINISTIC_ROLE_CONTRACT[role]}"
            for role in deterministic_required
        )
        problems.append(
            f"Required live model roles {deterministic_required} are declared "
            f"deterministic and must never demand an artifact ({details}). "
            "Remove them from required_roles."
        )

    if model_registry is None:
        problems.append(
            "No model registry was supplied, so the live model role contract "
            f"cannot be verified. Remedy: {_REMEDY_TRAIN}."
        )
        return problems

    verify = getattr(model_registry, "verify", None)
    if not callable(verify):
        problems.append(
            "The model registry does not expose verify(required_roles), so the "
            f"live model role contract cannot be verified. Remedy: {_REMEDY_TRAIN}."
        )
        return problems

    try:
        verify(tuple(required_roles))
    except Exception as exc:  # noqa: BLE001 -- ANY verify failure must abort
        problems.append(
            "Required live model role(s) "
            f"{list(required_roles)} failed registry verification: "
            f"{type(exc).__name__}: {exc} "
            f"(remedy: {_REMEDY_TRAIN})."
        )
    return problems


def _registry_roles(model_registry: Any) -> tuple[str, ...]:
    """Best-effort list of registered roles (evidence only, never a gate)."""
    roles = getattr(model_registry, "roles", None)
    if not callable(roles):
        return ()
    try:
        return tuple(str(role) for role in roles())
    except Exception:  # noqa: BLE001 -- telemetry only; verify() is the gate
        return ()


# ---------------------------------------------------------------------------
# Price coverage (fresh only, invariant I3)
# ---------------------------------------------------------------------------


def _is_us_equity_regular_hours(as_of_utc: datetime) -> bool:
    """True iff ``as_of_utc`` falls in XNYS regular hours (Mon-Fri 09:30-16:00 ET)."""
    if not isinstance(as_of_utc, datetime):
        return False
    as_of_norm = _as_utc(as_of_utc)
    local = as_of_norm.astimezone(ZoneInfo("America/New_York"))
    if local.weekday() > 4:
        return False
    local_time = local.time()
    return time(9, 30) <= local_time < time(16, 0)


def _is_crypto_symbol(symbol: str) -> bool:
    """True for crypto symbols; equities are False (delegates when available)."""
    checker = getattr(config, "is_crypto_asset", None)
    if callable(checker):
        try:
            return bool(checker(symbol))
        except Exception:  # noqa: BLE001 -- fall through to structural check
            pass
    text = str(symbol or "").strip().upper()
    if not text:
        return False
    if "/" in text:
        return True
    crypto_symbols = {
        str(entry).strip().upper()
        for entry in (getattr(config, "CRYPTO_SYMBOLS", ()) or ())
    }
    return text in crypto_symbols


def _scan_prices(
    *,
    feature_store: Any,
    symbols: tuple[str, ...],
    as_of: datetime,
    max_staleness_seconds: float,
    allow_closed_market_equity_close: bool = False,
) -> tuple[tuple[str, ...], float, list[str]]:
    """Return ``(fresh_symbols, stalest_seconds, problems)`` for closes.

    Delegates the point-in-time filtering to
    ``PointInTimeFeatureStore.coverage_report`` (which enforces
    ``available_at <= as_of``) and applies the age window on top, so a
    historical record can never masquerade as a fresh price.
    """
    coverage_fn = getattr(feature_store, "coverage_report", None)
    if not callable(coverage_fn):
        return (
            (),
            math.inf,
            [
                "The feature store cannot report per-symbol price freshness "
                "(coverage_report(symbols=..., as_of=..., fields=('close',), "
                "max_staleness_seconds=...) is missing), so price coverage is "
                f"unverifiable. Remedy: {_REMEDY_FEATURE_STORE}."
            ],
        )

    if not symbols:
        return (), math.inf, []

    relaxed_equities = bool(allow_closed_market_equity_close) and not (
        _is_us_equity_regular_hours(as_of)
    )
    requested_max_staleness = (
        max(max_staleness_seconds, float(CLOSED_MARKET_EQUITY_MAX_STALENESS_SECONDS))
        if relaxed_equities
        else max_staleness_seconds
    )

    try:
        report = coverage_fn(
            symbols=list(symbols),
            as_of=as_of,
            fields=("close",),
            max_staleness_seconds=requested_max_staleness,
        )
    except Exception as exc:  # noqa: BLE001 -- unreadable store is fatal
        return (
            (),
            math.inf,
            [
                "Price coverage could not be computed from the feature store "
                f"({type(exc).__name__}: {exc}). Remedy: {_REMEDY_FEATURE_STORE}."
            ],
        )

    if not isinstance(report, Mapping):
        return (
            (),
            math.inf,
            [
                "Price coverage could not be computed: coverage_report returned "
                f"{type(report).__name__} instead of a symbol -> info mapping. "
                f"Remedy: {_REMEDY_FEATURE_STORE}."
            ],
        )

    fresh: list[str] = []
    ages: list[float] = []
    for symbol in symbols:
        info = report.get(symbol)
        if not isinstance(info, Mapping):
            continue
        age = info.get("age_seconds")
        age_seconds: float | None
        try:
            age_seconds = None if age is None else float(age)
        except (TypeError, ValueError):
            age_seconds = None
        if age_seconds is not None and math.isfinite(age_seconds):
            ages.append(max(age_seconds, 0.0))
        has_price = bool(info.get("has_price", False))
        if relaxed_equities and not _is_crypto_symbol(symbol):
            effective_max_staleness = max(
                max_staleness_seconds,
                float(CLOSED_MARKET_EQUITY_MAX_STALENESS_SECONDS),
            )
        else:
            effective_max_staleness = max_staleness_seconds
        if (
            has_price
            and age_seconds is not None
            and math.isfinite(age_seconds)
            and age_seconds <= effective_max_staleness
        ):
            fresh.append(symbol)

    stalest_seconds = max(ages) if ages else math.inf
    return tuple(fresh), stalest_seconds, []


# ---------------------------------------------------------------------------
# Feature coverage (complete rows, invariant I5)
# ---------------------------------------------------------------------------


def _scan_features(
    *,
    feature_store: Any,
    symbols: tuple[str, ...],
    as_of: datetime,
) -> tuple[tuple[str, ...], list[str]]:
    """Return ``(symbols_with_complete_rows, problems)``.

    Builds the SAME interday snapshot the strategist consumes at decision time,
    so the contract measures exactly what the live model will see.
    """
    builder = getattr(feature_store, "build_interday_snapshot", None)
    if not callable(builder):
        return (
            (),
            [
                "The feature store cannot build an interday feature snapshot "
                "(build_interday_snapshot(universe=..., as_of=..., news_tau=...) "
                "is missing), so feature coverage is unverifiable. "
                f"Remedy: {_REMEDY_FEATURE_STORE}."
            ],
        )

    if not symbols:
        return (), []

    news_tau_days = float(getattr(config, "NEWS_TAU_DAYS", 7.0))
    try:
        snapshot = builder(
            universe=list(symbols),
            as_of=as_of,
            news_tau=timedelta(days=news_tau_days),
        )
    except Exception as exc:  # noqa: BLE001 -- unbuildable snapshot is fatal
        return (
            (),
            [
                "The interday feature snapshot failed at "
                f"{as_of.isoformat()} ({type(exc).__name__}: {exc}), so feature "
                f"coverage is unverifiable. Remedy: {_REMEDY_FEATURE_STORE}."
            ],
        )

    frame = getattr(snapshot, "frame", None)
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return (
            (),
            [
                "The interday feature snapshot produced no rows at "
                f"{as_of.isoformat()}. Remedy: {_REMEDY_FEATURE_STORE}."
            ],
        )

    required_columns = _required_feature_columns(frame)
    if not required_columns:
        return (
            (),
            [
                "The interday feature snapshot exposed no required feature "
                "columns, so completeness cannot be judged. "
                f"Remedy: {_REMEDY_FEATURE_STORE}."
            ],
        )

    complete: list[str] = []
    for symbol in symbols:
        if symbol not in frame.index:
            continue
        row = frame.loc[symbol]
        if isinstance(row, pd.DataFrame):  # duplicated index rows -> take first
            row = row.iloc[0]
        if _row_is_complete(row, required_columns):
            complete.append(symbol)
    return tuple(complete), []


def _required_feature_columns(frame: pd.DataFrame) -> tuple[str, ...]:
    """Feature columns a live interday row must populate.

    Derived from the snapshot itself (minus ``_missing`` indicators and the
    documented optional macro/SEC/news features), so new price/volatility
    features are covered automatically. Any ``config.FEATURE_COLUMNS`` entry
    that the snapshot actually produces is folded in too, which keeps this
    contract honest if the canonical column list ever becomes config-owned.
    """
    required: list[str] = []
    seen: set[str] = set()
    for column in frame.columns:
        name = str(column)
        if name.endswith("_missing") or name in OPTIONAL_INTERDAY_FEATURE_COLUMNS:
            continue
        if name in seen:
            continue
        required.append(name)
        seen.add(name)
    for name in tuple(getattr(config, "FEATURE_COLUMNS", ()) or ()):
        name = str(name)
        if name in frame.columns and name not in seen:
            required.append(name)
            seen.add(name)
    return tuple(required)


def _row_is_complete(row: Any, required_columns: tuple[str, ...]) -> bool:
    """True when every required feature is present, finite and not flagged.

    ``<column>_missing == 1.0`` marks an input the snapshot had to fill, so the
    row is incomplete even though the stored value is (synthetically) ``0.0``.
    """
    for name in required_columns:
        try:
            value = float(row[name])
        except (KeyError, TypeError, ValueError):
            return False
        if not math.isfinite(value):
            return False
        try:
            indicator = row[f"{name}_missing"]
        except KeyError:
            continue
        try:
            missing = float(indicator)
        except (TypeError, ValueError):
            return False
        if math.isfinite(missing) and missing != 0.0:
            return False
    return True


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _as_utc(moment: datetime) -> datetime:
    """Normalize to timezone-aware UTC; a naive datetime is assumed UTC.

    Documented behavior (module docstring): naive means UTC, never the host
    local zone, so the freshness window cannot silently shift by an offset.
    """
    if not isinstance(moment, datetime):
        raise StartupContractError(
            f"as_of must be a datetime, got {type(moment).__name__}."
        )
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _normalize_symbols(symbols: Iterable[str]) -> tuple[str, ...]:
    """Strip, drop empties and de-duplicate the universe in order."""
    if isinstance(symbols, str):
        symbols = (symbols,)
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in symbols or ():
        symbol = str(raw).strip()
        if not symbol or symbol in seen:
            continue
        normalized.append(symbol)
        seen.add(symbol)
    return tuple(normalized)


def _format_age(seconds: float) -> str:
    """Human-readable age for the abort message."""
    if not math.isfinite(seconds):
        return "an unknown time (no eligible price at all)"
    if seconds >= 86400:
        return f"{seconds / 86400.0:.1f}d"
    if seconds >= 3600:
        return f"{seconds / 3600.0:.1f}h"
    return f"{seconds:.0f}s"


def _format_failure(*, problems: list[str], coverage: CoverageReport) -> str:
    """Compose the operator-facing abort message (all problems + remedies)."""
    lines = [
        "Live startup contract FAILED -- refusing to construct a broker or "
        "start trading.",
        "",
        f"as_of: {coverage.as_of.isoformat()}",
        (
            f"coverage: price {coverage.price_coverage:.0%} "
            f"({len(coverage.symbols_with_price)}/{len(coverage.symbols_required)}), "
            f"features {coverage.feature_coverage:.0%}, "
            f"stalest price {_format_age(coverage.stalest_seconds)}"
        ),
        "",
        "Problems:",
    ]
    lines.extend(f"  - {problem}" for problem in problems)
    if coverage.missing_symbols:
        lines.append(
            f"  - Symbols without a fresh price: {', '.join(coverage.missing_symbols)}"
        )
    lines.extend(
        [
            "",
            "Remediation:",
            f"  1. {_REMEDY_FEATURE_STORE}   # re-ingest PIT prices/macro "
            "(fresh available_at <= now)",
            f"  2. {_REMEDY_TRAIN}            # retrain + register the required "
            "live model role(s)",
            f"  3. {_REMEDY_RERUN}",
        ]
    )
    return "\n".join(lines)
