"""24/7 paper-only multi-venue runner loop & live-book collector (SPEC-W7-06b).

Strictly read-only public venue ingestion: Hyperliquid via the allow-listed
public information collector, Polymarket and Kalshi via validated public GET
book endpoints.  There is no order placement, no signing and no credential
handling in this module; every fill below is a local paper simulation driven
by observed books or by explicit dry-run fixtures.

Per-venue exception isolation: one venue raising during a cycle is logged as
``[venues_runner] venue_error=<venue> error=<msg>``, counted in runner state,
and never stops the other venues.  Missing data is never replaced with
fabricated zero prices or synthetic fills.

Graduation export writes ``<models_dir>/graduation_inputs.json`` atomically
(temp file + fsync + ``os.replace``) from the real paper ledgers read through
``ops.offensive_tournament.build_scorecard`` plus this runner's state and an
optional ``--replays-json`` report (SPEC-W7-06c).  Synthetic or unverified
replay data is never promoted to graduation proof.

CLI::

    python ops/venues_paper_runner.py --once --dry-run-fixtures
    python ops/venues_paper_runner.py --loop --interval-seconds 300
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import signal
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

# Bootstrap repo root (same discipline as ops/offensive_tournament.py).
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ops.offensive_tournament import build_scorecard  # noqa: E402
from src.capital_router import (  # noqa: E402
    MIN_EQUITY_USD,
    SLEEVE_ALPACA,
    SLEEVE_HL_CARRY,
    SLEEVE_HL_TSMOM,
    SLEEVE_KALSHI,
    SLEEVE_POLYMARKET,
    SLEEVE_RESERVE,
    VENUE_CAPS,
    allocate_capital,
    venue_totals,
)
from src.intel.recorder import BookSnapshot  # noqa: E402
from src.venues.hl_offensive_engine import (  # noqa: E402
    SLEEVE_2A,
    SLEEVE_2A_ENTRY_FUNDING_APR,
    SLEEVE_2A_EXIT_EMA_HOURS,
    SLEEVE_2A_EXIT_FUNDING_APR,
    SLEEVE_2A_EXIT_NEGATIVE_FUNDING_HOURS,
    SLEEVE_2B,
    SLEEVE_2C,
    HlOffensivePaperEngine,
    ShadowCarryEpisode,
    build_tsmom_context_from_candles,
    plan_shadow_alt_carry,
    simulate_spot_perp_carry,
    simulate_tsmom,
)
from src.venues.hyperliquid_paper import (  # noqa: E402
    HYPERLIQUID_NATIVE_SPOT_BASES,
    HYPERLIQUID_PERP_MAKER_FEE_BPS,
    HYPERLIQUID_PERP_TAKER_FEE_BPS,
    HYPERLIQUID_SPOT_MAKER_FEE_BPS,
    HYPERLIQUID_SPOT_TAKER_FEE_BPS,
    FundingHistoryPoint,
    HlMarketSnapshot,
    HyperliquidReadOnlyCollector,
    canonical_perp_base_for_spot,
    funding_ema_24h_apr,
    funding_ema_72h_apr,
)
from src.venues.kalshi_paper import (  # noqa: E402
    KalshiPaperCollector,
    compute_kalshi_taker_fee_usd,
    validate_kalshi_url,
)
from src.venues.pm_arb_scanner import (  # noqa: E402
    DominatingPair,
    PartitionLeg,
    RuleEquivalenceReceipt,
    evaluate_cross_venue_parity,
    scan_monotonicity_arb,
    scan_negrisk_partition,
)
from src.venues.pm_velocity_engine import DEFAULT_KAPPA, learn_kappa_from_resolved  # noqa: E402
from src.venues.polymarket_paper import (  # noqa: E402
    MarketMeta,
    PolymarketPaperEngine,
    PositionCaps,
    offensive_position_caps,
    poll_resolved_polymarket_positions,
    polymarket_taker_rate_for_category,
    resolve_pm_category_taker_rate,
    simulate_maker_fill,
    validate_polymarket_url,
)

__all__ = [
    "PolymarketReadOnlyBookFetcher",
    "_sanitize_blind_market_payload",
    "build_parser",
    "build_live_pm_rule_auditor",
    "discover_kalshi_markets",
    "discover_kalshi_markets_with_meta",
    "discover_polymarket_markets",
    "export_graduation_inputs",
    "load_runner_state",
    "main",
    "match_polymarket_kalshi_candidates",
    "poll_resolved_polymarket_positions",
    "resolve_venue_capital_allocation",
    "run_hl_cycle",
    "run_loop",
    "run_once",
    "run_pm_cycle",
    "save_runner_state",
]

RUNNER_VERSION = "1.0.0"
RUNNER_STATE_FILENAME = "venues_runner_state.json"
GRADUATION_FILENAME = "graduation_inputs.json"
HL_DB_FILENAME = "hl_paper.db"
PM_POSITIONS_DB_FILENAME = "polymarket_positions.db"
SCORING_DB_FILENAME = "scoring.db"
PM_BLIND_LOG_FILENAME = "polymarket_blind_log.jsonl"

DEFAULT_COINS: tuple[str, ...] = ("BTC", "ETH", "SOL", "HYPE")
HL_CAPITAL_USD = 1000.0
PM_EQUITY_USD = 10000.0
PM_REQUESTED_NOTIONAL_USD = 20.0
CARRY_NOTIONAL_USD = 200.0
FUNDING_FETCH_HOURS = 80
PM_ARB_T_DAYS = 5.0
KALSHI_CONTRACTS = 100.0
ARB_KEYS_CAP = 5000
DEFAULT_MAX_PM_MARKETS = 150
DEFAULT_MAX_KALSHI_MARKETS = 150
DEFAULT_HL_MIN_OI_USD = 5_000_000.0
DISCOVERY_MAX_HORIZON_DAYS = 30
DISCOVERY_TIMEOUT_SECONDS = 15.0
DISCOVERY_RATE_LIMIT_SLEEP_SECONDS = 0.25
DISCOVERY_FETCH_LIMIT_MIN = 100
DISCOVERY_FETCH_LIMIT_MAX = 500
DISCOVERY_FETCH_LIMIT_MULTIPLIER = 5
DISCOVERY_MAX_PAGES = 5
#: Kalshi v3.39+ renamed activity metrics to fixed-point decimal strings
#: (``volume_24h_fp`` / ``open_interest_fp`` / ``volume_fp`` /
#: ``liquidity_dollars``).  Both schemas are read and the larger valid value
#: wins so a venue migration can never silently blind the live liquidity gate.
KALSHI_ACTIVITY_KEYS: dict[str, tuple[str, ...]] = {
    "volume_24h": ("volume_24h", "volume_24h_fp"),
    "volume": ("volume", "volume_fp"),
    "open_interest": ("open_interest", "open_interest_fp"),
    "liquidity": ("liquidity", "liquidity_dollars"),
}
BLIND_PRIOR_MODEL = "blind_prior_v1"
BLIND_PRIOR_PROBABILITY = 0.50
BLIND_PRIOR_HALF_WIDTH = 0.10

_FIXTURE_CLOSE_TIME = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _atomic_write_json(path: str | Path, document: Mapping[str, Any]) -> Path:
    """Atomically replace ``path`` with ``document`` (temp + fsync + replace)."""
    location = Path(path)
    location.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(dict(document), indent=2, sort_keys=True) + "\n"
    tmp_name: str | None = None
    try:
        import tempfile

        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(location.parent),
            prefix=location.name + ".",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_name = handle.name
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, location)
        tmp_name = None
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return location


def _fresh_state() -> dict[str, Any]:
    return {
        "schema_version": RUNNER_VERSION,
        "cycles": 0,
        "first_cycle_at": None,
        "last_cycle_at": None,
        "last_cycle_mode": "live",
        "venue_errors": {"hyperliquid": 0, "polymarket": 0, "kalshi": 0},
        "last_cycle_venue_errors": {"hyperliquid": 0, "polymarket": 0, "kalshi": 0},
        "last_venue_error_at": {"hyperliquid": None, "polymarket": None, "kalshi": None},
        "hl": {
            "cycles": 0,
            "errors": 0,
            "snapshots": 0,
            "funding_points": 0,
            "carry_entries": 0,
            "carry_collateral_checks": 0,
            "tsmom_entries": 0,
            "tsmom_checked": 0,
            "shadow_episodes": 0,
            "last_funding_time_ms_by_coin": {},
            "open_carry_by_coin": {},
            "tsmom_seen_by_coin": {},
            "coin_failures": {},
            "coin_cooldowns": {},
            "skipped_coins": {},
        },
        "pm": {
            "cycles": 0,
            "errors": 0,
            "snapshots": 0,
            "blind_estimates": 0,
            "markets_skipped_no_blind": 0,
            "positions_opened": 0,
            "scores_recorded": 0,
            "maker_fills_checked": 0,
            "maker_fills_trade_through": 0,
            "unrecovered_leg_failures": 0,
            "resolved_market_ids": [],
            "pending_maker_orders": {},
            "learned_kappa": None,
            "arb": {
                "negrisk": 0,
                "cross_venue": 0,
                "monotonicity": 0,
                "verified_total": 0,
                "simulated_net_pnl_usd": 0.0,
                "keys": [],
            },
        },
        "kalshi": {
            "cycles": 0,
            "errors": 0,
            "snapshots": 0,
            "last_best_asks": {},
            "empty_books_skipped": 0,
        },
    }


def _ensure_state_shape(state: dict[str, Any]) -> dict[str, Any]:
    fresh = _fresh_state()
    for key, value in fresh.items():
        if key not in state:
            state[key] = value
        elif isinstance(value, dict) and isinstance(state[key], dict):
            for sub_key, sub_value in value.items():
                state[key].setdefault(sub_key, sub_value)
    # Deeper tables added by the stateful-carry / pending-maker fixes.
    hl = state.get("hl")
    if isinstance(hl, dict):
        hl.setdefault("last_funding_time_ms_by_coin", {})
        hl.setdefault("open_carry_by_coin", {})
        hl.setdefault("tsmom_seen_by_coin", {})
        hl.setdefault("coin_failures", {})
        hl.setdefault("coin_cooldowns", {})
        hl.setdefault("skipped_coins", {})
    kalshi = state.get("kalshi")
    if isinstance(kalshi, dict):
        kalshi.setdefault("empty_books_skipped", 0)
    pm = state.get("pm")
    if isinstance(pm, dict):
        pm.setdefault("pending_maker_orders", {})
        arb = pm.setdefault(
            "arb",
            {"negrisk": 0, "cross_venue": 0, "monotonicity": 0, "verified_total": 0, "keys": []},
        )
        if isinstance(arb, dict):
            arb.setdefault("negrisk", 0)
            arb.setdefault("cross_venue", 0)
            arb.setdefault("monotonicity", 0)
            arb.setdefault("verified_total", 0)
            arb.setdefault("keys", [])
    return state


def load_runner_state(models_dir: str | Path) -> dict[str, Any]:
    """Load durable runner state; a missing/corrupt file starts fresh."""
    location = Path(models_dir) / RUNNER_STATE_FILENAME
    if not location.is_file():
        return _fresh_state()
    try:
        document = json.loads(location.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return _fresh_state()
    if not isinstance(document, dict):
        return _fresh_state()
    return _ensure_state_shape(document)


def save_runner_state(models_dir: str | Path, state: Mapping[str, Any]) -> Path:
    return _atomic_write_json(Path(models_dir) / RUNNER_STATE_FILENAME, state)


def _venue_error(state: dict[str, Any], venue: str, exc: BaseException) -> None:
    """Log + count a venue failure; never fabricate a price or a fill."""
    errors = state.get("venue_errors")
    if isinstance(errors, dict):
        try:
            errors[venue] = int(errors.get(venue, 0)) + 1
        except (TypeError, ValueError):
            errors[venue] = 1
    cycle_errors = state.get("last_cycle_venue_errors")
    if isinstance(cycle_errors, dict):
        try:
            cycle_errors[venue] = int(cycle_errors.get(venue, 0)) + 1
        except (TypeError, ValueError):
            cycle_errors[venue] = 1
    last_error_at = state.get("last_venue_error_at")
    if isinstance(last_error_at, dict):
        last_error_at[venue] = _iso(_utc_now())
    section = state.get(venue)
    if isinstance(section, dict) and "errors" in section:
        try:
            section["errors"] = int(section.get("errors", 0)) + 1
        except (TypeError, ValueError):
            section["errors"] = 1
    print(
        f"[venues_runner] venue_error={venue} "
        f"error={type(exc).__name__}: {exc}",
        flush=True,
    )


def _best_ask(snapshot: BookSnapshot) -> float | None:
    asks = [float(price) for price, _size in snapshot.asks]
    return min(asks) if asks else None


def _sha_key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _best_bid(snapshot: BookSnapshot) -> float | None:
    bids = [float(price) for price, _size in snapshot.bids]
    return max(bids) if bids else None


def _parse_iso_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _tsmom_fingerprint(coin: str, mark_price: float, context: Mapping[str, Any]) -> str:
    # mark_price is accepted for call-site clarity but deliberately excluded:
    # the same bar series must never record a second position for the coin.
    canonical = json.dumps(
        {
            "coin": coin,
            "spread_bps": float(context.get("spread_bps", 2.0)),
            "atr_bps": context.get("atr_bps"),
            "r_20": context.get("r_20"),
            "r_60": context.get("r_60"),
            "sigma_ann": context.get("sigma_ann"),
            "oi_zscore_14d": context.get("oi_zscore_14d"),
            "gpr_shock_z": context.get("gpr_shock_z"),
            "bars": [dict(bar) for bar in (context.get("bars") or ())],
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    )
    return _sha_key(canonical)


def _open_carry_accrued_net(open_record: Mapping[str, Any]) -> float:
    """Conservative round-trip net if an open 2A carry closed at its last mark."""
    try:
        accrued = float(open_record.get("accrued_funding_usd") or 0.0)
        spot_price = float(open_record["spot_price"])
        perp_price = float(open_record["perp_price"])
        spot_qty = float(open_record["spot_qty"])
        perp_qty = float(open_record["perp_qty"])
        notional = float(open_record["notional_usd"])
        last_mark = float(open_record.get("last_mark_price") or perp_price)
        spot_maker = float(open_record.get("spot_maker_fee_bps", HYPERLIQUID_SPOT_MAKER_FEE_BPS))
        perp_maker = float(open_record.get("perp_maker_fee_bps", HYPERLIQUID_PERP_MAKER_FEE_BPS))
    except (KeyError, TypeError, ValueError):
        return 0.0
    gross = spot_qty * (last_mark - spot_price) + perp_qty * (last_mark - perp_price)
    maker_round_trip = notional * (spot_maker + perp_maker) * 2.0 / 1e4
    return gross + accrued - maker_round_trip


def _parse_pm_levels(raw: Any, field: str) -> tuple[tuple[float, float], ...]:
    if raw is None:
        return ()
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        raise ValueError(f"polymarket book {field} must be a list")
    levels: list[tuple[float, float]] = []
    for index, item in enumerate(raw):
        if isinstance(item, Mapping):
            price_raw = item.get("price", item.get("px"))
            size_raw = item.get("size", item.get("quantity", item.get("qty")))
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            price_raw, size_raw = item
        else:
            raise ValueError(f"polymarket book {field}[{index}] is malformed")
        try:
            price = float(price_raw)  # type: ignore[arg-type]
            size = float(size_raw)  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"polymarket book {field}[{index}] has a non-numeric level"
            ) from exc
        if not (0.0 < price < 1.0) or size <= 0.0:
            raise ValueError(f"polymarket book {field}[{index}] is out of range")
        levels.append((price, size))
    return tuple(levels)


def _default_pm_transport(url: str, timeout: float) -> Any:
    """Standard-library GET for a validated public Polymarket URL."""
    request = urllib.request.Request(
        url,
        method="GET",
        headers={"User-Agent": "financebot-venues-runner/1.0"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read()
    if isinstance(body, (bytes, bytearray)):
        text = bytes(body).decode("utf-8")
    else:
        text = str(body)
    return json.loads(text)


class PolymarketReadOnlyBookFetcher:
    """Read-only public Polymarket book fetcher (GET only, URL-validated).

    ``transport`` has the shape ``(url, timeout_seconds) -> decoded JSON``.
    The default transport performs a standard-library GET against the
    allow-listed CLOB book endpoint.  Token ids are supplied per market; a
    market without a token id fails closed rather than guessing an endpoint.
    """

    def __init__(
        self,
        transport: Any | None = None,
        *,
        token_ids: Mapping[str, str] | None = None,
        timeout: float = 10.0,
    ) -> None:
        if transport is not None and not callable(transport):
            raise TypeError("transport must be callable or None")
        self._transport = transport or _default_pm_transport
        self._token_ids = dict(token_ids or {})
        self._timeout = float(timeout)

    def fetch_book(
        self,
        *,
        market_id: str,
        token_id: str,
        received_at: datetime,
        exchange_ts: datetime | None = None,
    ) -> BookSnapshot:
        if not isinstance(token_id, str) or not token_id.strip():
            raise ValueError("token_id must be a non-empty string")
        url = (
            "https://clob.polymarket.com/book?token_id="
            + urllib.parse.quote(token_id.strip(), safe="")
        )
        validate_polymarket_url(url)
        payload = self._transport(url, self._timeout)
        if not isinstance(payload, Mapping):
            raise ValueError("polymarket book payload must be an object")
        bids = sorted(
            _parse_pm_levels(payload.get("bids"), "bids"),
            key=lambda level: level[0],
            reverse=True,
        )
        asks = sorted(
            _parse_pm_levels(payload.get("asks"), "asks"),
            key=lambda level: level[0],
        )
        if not bids and not asks:
            raise ValueError("polymarket book payload has no visible depth")
        if bids and asks and not bids[0][0] < asks[0][0]:
            raise ValueError("polymarket book is crossed")
        seen_bids: dict[float, float] = {}
        for price, size in bids:
            seen_bids.setdefault(price, size)
        seen_asks: dict[float, float] = {}
        for price, size in asks:
            seen_asks.setdefault(price, size)
        bids = tuple(sorted(seen_bids.items(), key=lambda kv: kv[0], reverse=True))
        asks = tuple(sorted(seen_asks.items(), key=lambda kv: kv[0]))
        exch = exchange_ts
        if exch is None:
            stamp = payload.get("timestamp", payload.get("time"))
            if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
                seconds = float(stamp)
                if seconds > 1e12:
                    seconds = seconds / 1000.0
                exch = datetime.fromtimestamp(seconds, tz=timezone.utc)
        return BookSnapshot(
            venue="polymarket",
            market_id=market_id,
            exchange_ts=exch,
            received_at=received_at,
            bids=bids,
            asks=asks,
            checksum=f"polymarket:{market_id}:{_iso(received_at)}",
            raw_hash=f"polymarket:{market_id}:{_iso(received_at)}",
        )

    def __call__(self, market: MarketMeta, *, received_at: datetime) -> BookSnapshot:
        token_id = self._token_ids.get(market.market_id)
        if token_id is None:
            raise ValueError(
                f"no read-only token id configured for market {market.market_id!r}"
            )
        return self.fetch_book(
            market_id=market.market_id,
            token_id=token_id,
            received_at=received_at,
        )


# ---------------------------------------------------------------------------
# Live market discovery (SPEC-W7-06d) — read-only Gamma + Kalshi listing
# ---------------------------------------------------------------------------
#
# Discovery is strictly metadata (question / resolution rules / end date /
# category / token ids).  Prices are never copied into the blind seam: the
# allow-list sanitizer below constructs MarketMeta from whitelisted fields
# only, so market prices cannot leak into the blind estimator.


def _as_utc(value: datetime) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError("now must be a datetime")
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _coerce_limit(value: Any, default: int) -> int:
    if value is None:
        return int(default)
    if isinstance(value, bool):
        raise ValueError("limit must be an integer")
    try:
        number = int(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError("limit must be an integer") from exc
    if number < 0:
        raise ValueError("limit must be non-negative")
    return number


def _coerce_positive_float(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a number")
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field} must be finite")
    return number


def _env_override_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(float(str(raw).strip()))
    except (TypeError, ValueError):
        return default
    return value if value >= 0 else default


def _env_override_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) and value >= 0.0 else default


def resolve_max_pm_markets(value: int | None = None) -> int:
    """Effective PM cap honoring ``FINANCEBOT_MAX_PM_MARKETS``."""
    if value is not None and value != DEFAULT_MAX_PM_MARKETS:
        return int(value)
    return _env_override_int("FINANCEBOT_MAX_PM_MARKETS", int(value or DEFAULT_MAX_PM_MARKETS))


def resolve_max_kalshi_markets(value: int | None = None) -> int:
    """Effective Kalshi cap honoring ``FINANCEBOT_MAX_KALSHI_MARKETS``."""
    if value is not None and value != DEFAULT_MAX_KALSHI_MARKETS:
        return int(value)
    return _env_override_int(
        "FINANCEBOT_MAX_KALSHI_MARKETS", int(value or DEFAULT_MAX_KALSHI_MARKETS)
    )


def resolve_hl_min_oi_usd(value: float | None = None) -> float:
    """Effective HL OI floor honoring ``FINANCEBOT_HL_MIN_OI_USD``."""
    if value is not None and float(value) != DEFAULT_HL_MIN_OI_USD:
        return float(value)
    return _env_override_float(
        "FINANCEBOT_HL_MIN_OI_USD", float(value or DEFAULT_HL_MIN_OI_USD)
    )


def _discovery_fetch_limit(effective_limit: int) -> int:
    """Wider listing page: 5x the selection cap, floored at 100 and capped at 500."""
    return min(
        DISCOVERY_FETCH_LIMIT_MAX,
        max(
            DISCOVERY_FETCH_LIMIT_MIN,
            int(effective_limit) * DISCOVERY_FETCH_LIMIT_MULTIPLIER,
        ),
    )


def _nonnegative_activity(value: Any) -> float:
    """Coerce one activity metric, collapsing missing/odd/negative to 0.0.

    Kalshi v3.39+ serialises metrics as fixed-point decimal strings
    (``"2646.43"``) while older payloads carry JSON numbers; both forms are
    accepted.  Booleans, blanks, non-numeric text, non-finite values and
    negatives fail closed to zero.
    """
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0.0
        try:
            number = float(text)
        except ValueError:
            return 0.0
    elif isinstance(value, (int, float)):
        number = float(value)
    else:
        return 0.0
    if not math.isfinite(number) or number < 0.0:
        return 0.0
    return number


def _market_activity(raw: Mapping[str, Any]) -> dict[str, float]:
    """Read legacy and v3 activity aliases, keeping the larger valid value."""
    return {
        key: max(_nonnegative_activity(raw.get(alias)) for alias in aliases)
        for key, aliases in KALSHI_ACTIVITY_KEYS.items()
    }


def _first_str(raw: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        if key in raw:
            value = raw.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _first_id(raw: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        if key in raw:
            value = raw.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                text = str(value).strip()
                if text:
                    return text
    return None


def _parse_clob_token_ids(value: Any) -> tuple[str, str] | None:
    """Return (yes, no) token ids from JSON-string or list input, else None."""
    if value is None:
        return None
    candidates: Any = value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            candidates = json.loads(text)
        except json.JSONDecodeError:
            return None
    if isinstance(value, (bytes, bytearray)):
        return None
    if not isinstance(candidates, (list, tuple)):
        return None
    if len(candidates) < 2:
        return None
    cleaned: list[str] = []
    for item in candidates[:2]:
        if not isinstance(item, str) or not item.strip():
            return None
        cleaned.append(item.strip())
    if len(cleaned) != 2:
        return None
    return (cleaned[0], cleaned[1])


def _sanitize_blind_market_payload(raw: Any) -> MarketMeta:
    """Build blind metadata from an allow-list of fields only.

    Only ``market_id``, ``question``, ``resolution_rules``, ``category``,
    ``end_date`` and ``yes_token_id`` (plus the structural ``cluster_id`` /
    ``no_token_id`` derived from the same listing payload) are read from
    ``raw``.  Market prices and order-book fields are intentionally never
    read here, so they cannot reach the blind estimator.
    """
    if not isinstance(raw, Mapping):
        raise ValueError("raw market must be a mapping")
    market_id = _first_id(
        raw, ("id", "market_id", "marketId", "conditionId", "condition_id", "slug")
    )
    if market_id is None:
        raise ValueError("market_id is missing")
    question = _first_str(raw, ("question", "title"))
    if question is None:
        raise ValueError("question is missing")
    resolution_rules = _first_str(
        raw,
        (
            "description",
            "resolutionSource",
            "resolution_source",
            "rules",
            "resolutionRules",
            "resolution_rules",
        ),
    )
    if resolution_rules is None:
        raise ValueError("resolution rules are missing")
    category = _first_str(raw, ("category", "market_category", "tag")) or "other"
    end_text = _first_str(
        raw,
        (
            "endDate",
            "end_date",
            "end_date_iso",
            "endDateIso",
            "close_time",
            "closeTime",
            "expiry",
            "expiration_time",
        ),
    )
    end_date = _parse_iso_dt(end_text) if end_text is not None else None
    if end_date is None:
        raise ValueError("end date is missing or unparseable")
    token_value: Any = None
    for key in ("clobTokenIds", "clob_token_ids", "clobTokenIDs"):
        if key in raw:
            token_value = raw.get(key)
            break
    tokens = _parse_clob_token_ids(token_value)
    if tokens is None:
        raise ValueError("clobTokenIds is missing or invalid")
    yes_token_id, no_token_id = tokens
    cluster_id = (
        _first_str(
            raw,
            (
                "negRiskMarketID",
                "neg_risk_market_id",
                "event_id",
                "eventId",
                "groupItemTitle",
                "group_item_title",
                "cluster_id",
                "clusterId",
            ),
        )
        or "polymarket-gamma"
    )
    ambiguous = raw.get("ambiguous_rules", raw.get("ambiguousRules", False)) is True
    return MarketMeta(
        market_id=market_id,
        question=question,
        resolution_rules=resolution_rules,
        close_time=end_date,
        cluster_id=cluster_id,
        yes_token_id=yes_token_id,
        no_token_id=no_token_id,
        category=category,
        ambiguous_rules=ambiguous,
    )


def _neg_risk_group_key(raw: Mapping[str, Any]) -> str | None:
    return _first_str(
        raw,
        (
            "negRiskMarketID",
            "neg_risk_market_id",
            "negRiskMarketId",
            "event_id",
            "eventId",
            "eventID",
            "groupItemTitle",
            "group_item_title",
        ),
    )


def _is_exhaustive_negrisk(raw: Mapping[str, Any]) -> bool:
    is_negrisk: Any = None
    for key in ("negRisk", "neg_risk", "isNegRisk"):
        if key in raw:
            is_negrisk = raw.get(key)
            break
    if is_negrisk is not True:
        return False
    augmented: Any = None
    found = False
    for key in ("negRiskAugmented", "neg_risk_augmented"):
        if key in raw and raw.get(key) is not None:
            augmented = raw.get(key)
            found = True
            break
    if not found:
        events_value = raw.get("events")
        if isinstance(events_value, (list, tuple)) and events_value:
            first_event = events_value[0]
            if isinstance(first_event, Mapping):
                for key in ("negRiskAugmented", "neg_risk_augmented"):
                    if key in first_event and first_event.get(key) is not None:
                        augmented = first_event.get(key)
                        found = True
                        break
    if not found:
        return False
    return augmented is False


_GAMMA_OTHER_EXACT: tuple[str, ...] = (
    "other",
    "other / none",
    "other/none",
    "none of the above",
    "any other",
    "other outcome",
)


def _gamma_title_is_other(title: Any) -> bool:
    if not isinstance(title, str):
        return False
    normalized = title.strip().lower()
    if not normalized:
        return False
    if normalized in _GAMMA_OTHER_EXACT:
        return True
    if normalized.startswith("other "):
        return True
    if normalized.endswith("(other)"):
        return True
    return False


def _is_gamma_other_leg(raw: Mapping[str, Any], market_id: str = "") -> bool:
    """Detect a real Gamma catch-all leg (numeric ids never equal 'other')."""
    if not isinstance(raw, Mapping):
        return isinstance(market_id, str) and market_id.strip().lower() == "other"
    for key in ("negRiskOther", "neg_risk_other"):
        if raw.get(key) is True:
            return True
    for key in ("groupItemTitle", "group_item_title"):
        if key in raw and _gamma_title_is_other(raw.get(key)):
            return True
    if isinstance(market_id, str) and market_id.strip().lower() == "other":
        return True
    return False


def _group_negrisk_partitions(
    survivors: list[tuple[MarketMeta, Mapping[str, Any]]],
) -> tuple[dict[str, Any], ...]:
    grouped: dict[str, list[tuple[MarketMeta, Mapping[str, Any]]]] = {}
    order: list[str] = []
    for market, raw in survivors:
        if not _is_exhaustive_negrisk(raw):
            continue
        key = _neg_risk_group_key(raw)
        if key is None:
            continue
        if key not in grouped:
            order.append(key)
        grouped.setdefault(key, []).append((market, raw))
    partitions: list[dict[str, Any]] = []
    for key in order:
        members = grouped[key]
        if len(members) < 2:
            continue
        legs = tuple(
            {
                "market_id": member.market_id,
                "is_other": _is_gamma_other_leg(raw, member.market_id),
            }
            for member, raw in members
        )
        partitions.append(
            {
                "legs": legs,
                "is_exhaustive": True,
                "exhaustive": True,
                "complete_closed_partition": False,
                "neg_risk_market_id": key,
                "group_key": key,
                "market_ids": tuple(member.market_id for member, _raw in members),
            }
        )
    return tuple(partitions)


def _polymarket_gamma_url(fetch_limit: int, *, offset: int = 0) -> str:
    """Volume-ranked active Gamma page (wider than the final selection cap)."""
    url = (
        "https://gamma-api.polymarket.com/markets?"
        "active=true&closed=false&order=volume24hr&ascending=false"
        f"&limit={int(fetch_limit)}"
    )
    if int(offset) > 0:
        url += f"&offset={int(offset)}"
    validate_polymarket_url(url)
    return url


def _kalshi_markets_url(
    fetch_limit: int,
    *,
    now: datetime,
    max_horizon_days: float,
) -> str:
    """Open short-horizon Kalshi page, excluding multivariate sports combos.

    The unfiltered ``status=open`` page is dominated by brand-new zero-volume
    multivariate parlay markets, so the close-time window and
    ``mve_filter=exclude`` are pushed server-side; liquidity ranking still
    happens client-side.
    """
    moment = _as_utc(now)
    min_close_ts = int(moment.timestamp())
    max_close_ts = int((moment + timedelta(days=max_horizon_days)).timestamp())
    url = (
        "https://api.elections.kalshi.com/trade-api/v2/markets?"
        "status=open&mve_filter=exclude"
        f"&min_close_ts={min_close_ts}"
        f"&max_close_ts={max_close_ts}"
        f"&limit={int(fetch_limit)}"
    )
    validate_kalshi_url(url)
    return url


def _default_gamma_transport(url: str, timeout: float) -> Any:
    """Polite default Gamma GET: validated, rate-limited, stdlib only."""
    validate_polymarket_url(url)
    time.sleep(DISCOVERY_RATE_LIMIT_SLEEP_SECONDS)
    return _default_pm_transport(url, timeout)


def _extract_gamma_candidates(payload: Any) -> list[Any]:
    if isinstance(payload, (list, tuple)):
        return list(payload)
    if isinstance(payload, Mapping):
        for key in ("data", "markets", "results"):
            if key in payload and isinstance(payload.get(key), (list, tuple)):
                return list(payload.get(key))  # type: ignore[arg-type]
    raise ValueError("gamma payload must be a list or mapping with data/markets")


def _extract_kalshi_candidates(payload: Any) -> list[Any]:
    if isinstance(payload, (list, tuple)):
        return list(payload)
    if isinstance(payload, Mapping):
        for key in ("markets", "data", "results"):
            if key in payload and isinstance(payload.get(key), (list, tuple)):
                return list(payload.get(key))  # type: ignore[arg-type]
    raise ValueError("kalshi markets payload must be a list or mapping with markets")


def discover_polymarket_markets(
    transport: Callable[[str, float], Any] | None = None,
    now: datetime | None = None,
    *,
    limit: int = DEFAULT_MAX_PM_MARKETS,
    max_pm_markets: int | None = None,
    max_markets: int | None = None,
    max_horizon_days: float = DISCOVERY_MAX_HORIZON_DAYS,
    blind_estimator: Callable[[MarketMeta], tuple[float, float, str]] | None = None,
    timeout: float = DISCOVERY_TIMEOUT_SECONDS,
    gamma_transport: Callable[[str, float], Any] | None = None,
    max_pages: int = DISCOVERY_MAX_PAGES,
    **_extra: Any,
) -> tuple[
    tuple[MarketMeta, ...], dict[str, dict[str, Any]], tuple[dict[str, Any], ...]
]:
    """Discover active binary Polymarket markets via read-only Gamma GET.

    The Gamma request is ordered by 24h volume descending over a wider
    (100-200 row) active page; only the top ``effective_limit`` markets
    resolving within the horizon survive.  Returns
    ``(markets, blind_estimates, negrisk_partitions)`` where
    ``markets`` is a tuple of sanitized :class:`MarketMeta`,
    ``blind_estimates`` maps ``market_id`` to the ``run_pm_cycle``
    parameter shape, and ``negrisk_partitions`` holds verified exhaustive
    NegRisk groups (``is_exhaustive=True``) only.  ``transport`` has the
    shape ``(url, timeout) -> decoded JSON``; the default performs a
    polite stdlib GET.  ``blind_estimator`` receives only sanitized
    :class:`MarketMeta` and returns ``(p, half_width, model)``; ``None``
    uses the deterministic ``blind_prior_v1`` prior.
    """
    effective_transport = transport if transport is not None else gamma_transport
    if effective_transport is None and "pm_transport" in _extra:
        candidate = _extra.get("pm_transport")
        if candidate is not None:
            effective_transport = candidate  # type: ignore[assignment]
    if effective_transport is not None and not callable(effective_transport):
        raise TypeError("transport must be callable or None")
    if blind_estimator is not None and not callable(blind_estimator):
        raise TypeError("blind_estimator must be callable or None")
    if max_pm_markets is not None:
        effective_limit = _coerce_limit(max_pm_markets, limit)
    elif max_markets is not None:
        effective_limit = _coerce_limit(max_markets, limit)
    else:
        effective_limit = _coerce_limit(limit, DEFAULT_MAX_PM_MARKETS)
    horizon = _coerce_positive_float(max_horizon_days, "max_horizon_days")
    if horizon <= 0.0:
        raise ValueError("max_horizon_days must be greater than zero")
    timeout_value = _coerce_positive_float(timeout, "timeout")
    if timeout_value <= 0.0:
        raise ValueError("timeout must be greater than zero")
    moment = _as_utc(now) if now is not None else _utc_now()
    if effective_limit <= 0:
        return ((), {}, ())
    fetch_limit = _discovery_fetch_limit(effective_limit)
    try:
        pages = int(max_pages)
    except (TypeError, ValueError):
        pages = DISCOVERY_MAX_PAGES
    if pages < 1:
        pages = 1
    if pages > DISCOVERY_MAX_PAGES:
        pages = DISCOVERY_MAX_PAGES
    active_transport = effective_transport or _default_gamma_transport
    deadline = moment + timedelta(days=horizon)
    survivors: list[tuple[MarketMeta, Mapping[str, Any]]] = []
    seen_market_ids: set[str] = set()
    for page_index in range(pages):
        url = _polymarket_gamma_url(fetch_limit, offset=page_index * fetch_limit)
        payload = active_transport(url, timeout_value)
        candidates = _extract_gamma_candidates(payload)
        # The Gamma page is already volume-sorted; re-sorting locally keeps a
        # mocked/unsorted payload deterministic without leaking volume into the
        # blind seam. Missing/non-numeric volume ranks last (stable tie-break).
        ranked_candidates = sorted(
            (raw for raw in candidates if isinstance(raw, Mapping)),
            key=lambda raw: _nonnegative_activity(raw.get("volume24hr")),
            reverse=True,
        )
        for raw in ranked_candidates:
            if not isinstance(raw, Mapping):
                continue
            if raw.get("active") is not True:
                continue
            if raw.get("closed") is True:
                continue
            archived = any(raw.get(key) is True for key in ("archived", "isArchived", "is_archived"))
            if archived:
                continue
            has_order_book = any(
                raw.get(key) is True
                for key in ("enableOrderBook", "enable_order_book", "enableOrderbook")
            )
            if not has_order_book:
                continue
            try:
                market = _sanitize_blind_market_payload(raw)
            except (ValueError, TypeError):
                continue
            if market.market_id in seen_market_ids:
                continue
            if not (moment < market.close_time <= deadline):
                continue
            seen_market_ids.add(market.market_id)
            survivors.append((market, raw))
            if len(survivors) >= effective_limit:
                break
        if len(survivors) >= effective_limit:
            break
        if len(candidates) < 100:
            break
    markets = tuple(market for market, _raw in survivors)
    blind_map: dict[str, dict[str, Any]] = {}
    for market in markets:
        try:
            result: Any = None
            if blind_estimator is None:
                prob = BLIND_PRIOR_PROBABILITY
                half_width = BLIND_PRIOR_HALF_WIDTH
                model = BLIND_PRIOR_MODEL
                rationale = "blind prior (uncalibrated deterministic prior)"
            else:
                result = blind_estimator(market)
                if not isinstance(result, (tuple, list)) or len(result) != 3:
                    raise ValueError("blind_estimator must return (p, half_width, model)")
                prob_raw, half_raw, model_raw = result
                if isinstance(prob_raw, bool) or not isinstance(prob_raw, (int, float)):
                    raise ValueError("blind probability must be a number")
                prob = float(prob_raw)
                import math as _math

                if not _math.isfinite(prob) or not 0.0 <= prob <= 1.0:
                    raise ValueError("blind probability must be in [0, 1]")
                if isinstance(half_raw, bool) or not isinstance(half_raw, (int, float)):
                    raise ValueError("blind half_width must be a number")
                half_width = float(half_raw)
                if not _math.isfinite(half_width) or half_width < 0.0:
                    raise ValueError("blind half_width must be non-negative finite")
                if not isinstance(model_raw, str) or not model_raw.strip():
                    raise ValueError("blind model must be a non-empty string")
                model = model_raw.strip()
                rationale = f"blind estimate via {model}"
            lower_bound = max(0.0, float(prob) - float(half_width))
            if lower_bound > float(prob):
                lower_bound = float(prob)
            intel_cost_value = 0.0
            try:
                intel_cost_value = float(
                    getattr(result, "intel_cost_usd", 0.0)  # type: ignore[arg-type]
                )
            except (TypeError, ValueError, NameError):
                intel_cost_value = 0.0
            if not math.isfinite(intel_cost_value) or intel_cost_value < 0.0:
                intel_cost_value = 0.0
            blind_map[market.market_id] = {
                "probability": float(prob),
                "lower_bound": float(lower_bound),
                "rationale": rationale,
                "evidence_event_ids": [],
                "model_or_rule": model,
                "intel_cost_usd": float(intel_cost_value),
            }
        except Exception:  # noqa: BLE001 - per-market fail-closed
            continue
    partitions = _group_negrisk_partitions(survivors)
    return (markets, blind_map, partitions)


def _discover_kalshi_market_metas(
    transport: Callable[[str, float], Any] | None = None,
    now: datetime | None = None,
    *,
    limit: int = DEFAULT_MAX_KALSHI_MARKETS,
    max_kalshi_markets: int | None = None,
    max_markets: int | None = None,
    max_horizon_days: float = DISCOVERY_MAX_HORIZON_DAYS,
    timeout: float = DISCOVERY_TIMEOUT_SECONDS,
    collector: Any | None = None,
    kalshi_collector: Any | None = None,
    kalshi_transport: Callable[[str, float], Any] | None = None,
    require_liquidity: bool = True,
    **_extra: Any,
) -> tuple[dict[str, Any], ...]:
    """Discover liquid open Kalshi markets via allow-listed read-only listing.

    Returns a tuple of tickers resolving within ``max_horizon_days``, ranked
    by ``(volume_24h, open_interest, volume, liquidity)`` descending.
    ``transport`` / ``collector`` inject a callable ``(url, timeout)`` or
    a :class:`KalshiPaperCollector` exposing ``get_json``.  With
    ``require_liquidity`` (the live default), markets whose four activity
    fields are all zero/missing are dropped fail-closed.
    """
    effective_transport = transport if transport is not None else kalshi_transport
    if effective_transport is None and "kalshi_markets_transport" in _extra:
        candidate = _extra.get("kalshi_markets_transport")
        if candidate is not None:
            effective_transport = candidate  # type: ignore[assignment]
    if effective_transport is not None and not callable(effective_transport):
        raise TypeError("transport must be callable or None")
    active_collector = collector if collector is not None else kalshi_collector
    if max_kalshi_markets is not None:
        effective_limit = _coerce_limit(max_kalshi_markets, limit)
    elif max_markets is not None:
        effective_limit = _coerce_limit(max_markets, limit)
    else:
        effective_limit = _coerce_limit(limit, DEFAULT_MAX_KALSHI_MARKETS)
    horizon = _coerce_positive_float(max_horizon_days, "max_horizon_days")
    if horizon <= 0.0:
        raise ValueError("max_horizon_days must be greater than zero")
    timeout_value = _coerce_positive_float(timeout, "timeout")
    if timeout_value <= 0.0:
        raise ValueError("timeout must be greater than zero")
    moment = _as_utc(now) if now is not None else _utc_now()
    if effective_limit <= 0:
        return ()
    url = _kalshi_markets_url(
        _discovery_fetch_limit(effective_limit),
        now=moment,
        max_horizon_days=horizon,
    )
    validate_kalshi_url(url)
    using_default = active_collector is None and effective_transport is None
    if active_collector is not None:
        getter = getattr(active_collector, "get_json", None)
        if not callable(getter):
            raise ValueError("kalshi collector must provide get_json")
    else:
        active_collector = KalshiPaperCollector(
            transport=effective_transport, timeout=timeout_value
        )
    if using_default:
        time.sleep(DISCOVERY_RATE_LIMIT_SLEEP_SECONDS)
    payload = active_collector.get_json(url)
    candidates = _extract_kalshi_candidates(payload)
    deadline = moment + timedelta(days=horizon)
    ranked: list[tuple[float, float, float, float, str, dict[str, Any]]] = []
    seen: set[str] = set()
    for raw in candidates:
        if not isinstance(raw, Mapping):
            continue
        status = raw.get("status")
        if not isinstance(status, str) or status.strip().lower() not in ("open", "active"):
            continue
        ticker = _first_str(raw, ("ticker",))
        if ticker is None:
            continue
        title = _first_str(raw, ("title", "rules_primary", "rules", "name"))
        if title is None:
            continue
        close_text = _first_str(
            raw,
            (
                "close_time",
                "expiration_time",
                "closeTime",
                "expirationTime",
                "expiry",
                "close_at",
            ),
        )
        close_time = _parse_iso_dt(close_text) if close_text is not None else None
        if close_time is None:
            continue
        if not (moment < close_time <= deadline):
            continue
        if ticker in seen:
            continue
        activity = _market_activity(raw)
        if require_liquidity and max(activity.values()) <= 0.0:
            continue
        seen.add(ticker)
        ranked.append(
            (
                activity["volume_24h"],
                activity["open_interest"],
                activity["volume"],
                activity["liquidity"],
                ticker,
                {
                    "ticker": ticker,
                    "title": title,
                    "rules_primary": _first_str(
                        raw, ("rules_primary", "rules", "title")
                    ) or title,
                    "close_time": close_time,
                    "series_ticker": _first_str(
                        raw, ("series_ticker", "seriesTicker", "series")
                    ),
                    "event_ticker": _first_str(
                        raw, ("event_ticker", "eventTicker", "event")
                    ),
                },
            )
        )
    # Descending 24h volume / OI / total volume / liquidity; ticker ascending
    # keeps the cap deterministic when all activity values tie.
    ranked.sort(
        key=lambda item: (-item[0], -item[1], -item[2], -item[3], item[4])
    )
    return tuple(item[5] for item in ranked[:effective_limit])


def discover_kalshi_markets(
    transport: Callable[[str, float], Any] | None = None,
    now: datetime | None = None,
    *,
    limit: int = DEFAULT_MAX_KALSHI_MARKETS,
    max_kalshi_markets: int | None = None,
    max_markets: int | None = None,
    max_horizon_days: float = DISCOVERY_MAX_HORIZON_DAYS,
    timeout: float = DISCOVERY_TIMEOUT_SECONDS,
    collector: Any | None = None,
    kalshi_collector: Any | None = None,
    kalshi_transport: Callable[[str, float], Any] | None = None,
    require_liquidity: bool = True,
    **_extra: Any,
) -> tuple[str, ...]:
    """Discover liquid open Kalshi tickers (ticker-only wrapper)."""
    metas = _discover_kalshi_market_metas(
        transport,
        now,
        limit=limit,
        max_kalshi_markets=max_kalshi_markets,
        max_markets=max_markets,
        max_horizon_days=max_horizon_days,
        timeout=timeout,
        collector=collector,
        kalshi_collector=kalshi_collector,
        kalshi_transport=kalshi_transport,
        require_liquidity=require_liquidity,
        **_extra,
    )
    return tuple(str(meta["ticker"]) for meta in metas)


def discover_kalshi_markets_with_meta(
    transport: Callable[[str, float], Any] | None = None,
    now: datetime | None = None,
    *,
    limit: int = DEFAULT_MAX_KALSHI_MARKETS,
    max_kalshi_markets: int | None = None,
    max_markets: int | None = None,
    max_horizon_days: float = DISCOVERY_MAX_HORIZON_DAYS,
    timeout: float = DISCOVERY_TIMEOUT_SECONDS,
    collector: Any | None = None,
    kalshi_collector: Any | None = None,
    kalshi_transport: Callable[[str, float], Any] | None = None,
    require_liquidity: bool = True,
    **_extra: Any,
) -> tuple[dict[str, Any], ...]:
    """Discover liquid open Kalshi markets preserving title/rules/close/series."""
    return _discover_kalshi_market_metas(
        transport,
        now,
        limit=limit,
        max_kalshi_markets=max_kalshi_markets,
        max_markets=max_markets,
        max_horizon_days=max_horizon_days,
        timeout=timeout,
        collector=collector,
        kalshi_collector=kalshi_collector,
        kalshi_transport=kalshi_transport,
        require_liquidity=require_liquidity,
        **_extra,
    )


_MATCH_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "will", "for", "with", "from", "that", "this",
        "whether", "before", "after", "above", "below",
    }
)


def _match_tokens(text: Any) -> set[str]:
    if not isinstance(text, str):
        return set()
    import re as _re

    return {
        token.lower()
        for token in _re.findall(r"[A-Za-z][A-Za-z0-9]{2,}", text)
        if token.lower() not in _MATCH_STOPWORDS
    }


def match_polymarket_kalshi_candidates(
    pm_markets: Any,
    kalshi_markets: Any,
    *,
    now: datetime | None = None,
    min_overlap: int = 1,
    max_pairs: int = 50,
) -> tuple[dict[str, Any], ...]:
    """Score Polymarket <-> Kalshi candidate pairs by token overlap + deadline.

    Deterministic and fail-closed: pairs with zero shared content tokens
    are dropped.  Returns candidate dicts sorted by score descending.
    """
    moment = _as_utc(now) if now is not None else _utc_now()
    pm_items: list[tuple[str, set[str], datetime | None]] = []
    if isinstance(pm_markets, (list, tuple)):
        for item in pm_markets:
            if isinstance(item, Mapping):
                market_id = _first_id(item, ("market_id", "id", "ticker"))
                question = _first_str(item, ("question", "title")) or ""
                close_value = item.get("close_time", item.get("closeTime"))
                close_dt = _parse_iso_dt(close_value) if isinstance(close_value, str) else close_value
                if not isinstance(close_dt, datetime):
                    close_dt = None
            else:
                market_id = getattr(item, "market_id", None)
                question = getattr(item, "question", "") or ""
                close_dt = getattr(item, "close_time", None)
                if not isinstance(close_dt, datetime):
                    close_dt = None
            if not isinstance(market_id, str) or not market_id.strip():
                continue
            pm_items.append((market_id.strip(), _match_tokens(question), close_dt))
    kalshi_items: list[tuple[str, set[str], datetime | None]] = []
    if isinstance(kalshi_markets, (list, tuple)):
        for item in kalshi_markets:
            if isinstance(item, Mapping):
                ticker = _first_str(item, ("ticker",))
                title = _first_str(item, ("title", "rules_primary", "rules")) or ""
                close_value = item.get("close_time", item.get("closeTime"))
                close_dt = _parse_iso_dt(close_value) if isinstance(close_value, str) else close_value
                if not isinstance(close_dt, datetime):
                    close_dt = None
            elif isinstance(item, str):
                ticker = item
                title = item
                close_dt = None
            else:
                continue
            if ticker is None:
                continue
            kalshi_items.append((str(ticker).strip(), _match_tokens(title), close_dt))
    candidates: list[dict[str, Any]] = []
    for pm_id, pm_tokens, pm_close in pm_items:
        for kalshi_id, kalshi_tokens, kalshi_close in kalshi_items:
            if not pm_tokens or not kalshi_tokens:
                continue
            overlap = len(pm_tokens & kalshi_tokens)
            if overlap < max(1, int(min_overlap)):
                continue
            union = len(pm_tokens | kalshi_tokens) or 1
            deadline_days: float | None = None
            proximity = 0.0
            if pm_close is not None and kalshi_close is not None:
                delta_days = abs(
                    (pm_close - kalshi_close).total_seconds()
                ) / 86400.0
                deadline_days = delta_days
                proximity = max(0.0, 1.0 - delta_days / 30.0)
            score = float(overlap) * (1.0 + proximity)
            candidates.append(
                {
                    "pm_market_id": pm_id,
                    "kalshi_ticker": kalshi_id,
                    "score": float(score),
                    "token_overlap": int(overlap),
                    "token_union": int(union),
                    "deadline_days": deadline_days,
                }
            )
    candidates.sort(
        key=lambda item: (-float(item["score"]), item["pm_market_id"], item["kalshi_ticker"])
    )
    try:
        cap = int(max_pairs)
    except (TypeError, ValueError):
        cap = 50
    if cap < 0:
        cap = 0
    return tuple(candidates[:cap])


def _enrich_negrisk_partitions(
    partitions: Any | None, books: Mapping[str, BookSnapshot]
) -> list[Any]:
    """Enrich market-id-only discovered partitions with real book asks.

    Partitions that already carry venue asks are returned unchanged.
    Market-id-only partitions (from discovery, which runs before books)
    are hydrated from ``books`` best asks; any missing book fails closed
    (the partition is dropped, never fabricated).
    """
    if partitions is None:
        return []
    if isinstance(partitions, Mapping):
        candidates: list[Any] = [partitions]
    elif isinstance(partitions, (list, tuple)):
        candidates = list(partitions)
    else:
        return []
    enriched: list[Any] = []
    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            enriched.append(candidate)
            continue
        legs_raw = candidate.get("legs")
        needs_enrich = False
        leg_rows: list[tuple[str, bool]] = []
        if isinstance(legs_raw, (list, tuple)) and legs_raw:
            for leg in legs_raw:
                if isinstance(leg, Mapping):
                    market_id = leg.get("market_id", leg.get("id"))
                    member_id = str(market_id) if market_id is not None else ""
                    leg_rows.append((member_id, bool(leg.get("is_other", False))))
                    if not any(key in leg for key in ("vwap_ask", "vwap", "ask")):
                        needs_enrich = True
                elif isinstance(leg, PartitionLeg):
                    leg_rows.append((leg.market_id, bool(leg.is_other)))
                else:
                    leg_rows.append(("", False))
        elif isinstance(candidate.get("market_ids"), (list, tuple)):
            needs_enrich = True
            leg_rows = [
                (str(item), False) for item in candidate.get("market_ids")  # type: ignore[union-attr]
            ]
        else:
            enriched.append(candidate)
            continue
        if not needs_enrich:
            enriched.append(candidate)
            continue
        legs: list[dict[str, Any]] = []
        ok = True
        for member_id, member_is_other in leg_rows:
            if not member_id.strip():
                ok = False
                break
            snapshot = books.get(member_id)
            if snapshot is None:
                ok = False
                break
            ask = _best_ask(snapshot)
            if ask is None or not 0.0 < float(ask) < 1.0:
                ok = False
                break
            legs.append(
                {
                    "market_id": member_id,
                    "vwap_ask": float(ask),
                    "is_other": bool(member_is_other),
                }
            )
        if not ok or len(legs) < 2:
            continue
        flag = candidate.get("is_exhaustive") is True or candidate.get("exhaustive") is True
        enriched.append(
            {
                "legs": tuple(legs),
                "is_exhaustive": flag,
                "exhaustive": flag,
                "complete_closed_partition": candidate.get(
                    "complete_closed_partition", False
                ),
            }
        )
    return enriched


# ---------------------------------------------------------------------------
# Hyperliquid cycle (2A carry + 2B TSMOM)
# ---------------------------------------------------------------------------


def _refresh_hl_sleeve_aggregates(engine: HlOffensivePaperEngine, moment: datetime) -> None:
    positions = engine.store.load_positions()
    capitals = {
        SLEEVE_2A: engine.sleeve_2a_capital_usd,
        SLEEVE_2B: engine.sleeve_2b_capital_usd,
    }
    for sleeve, capital in capitals.items():
        closed = [row for row in positions if row.get("sleeve") == sleeve and row.get("status") == "CLOSED"]
        realized = sum(float(row.get("net_pnl_usd") or 0.0) for row in closed)
        fees = sum(float(row.get("fee_usd") or 0.0) for row in closed)
        funding = sum(float(row.get("funding_usd") or 0.0) for row in closed)
        equity = capital + realized
        drawdown = max(0.0, -realized / capital) if capital > 0 else 0.0
        engine.store.record_sleeve_state(
            sleeve=sleeve,
            capital_usd=capital,
            live_eligible=True,
            live_weight=0.5,
            realized_pnl_usd=realized,
            unrealized_pnl_usd=0.0,
            fees_usd=max(0.0, fees),
            funding_usd=funding,
            max_drawdown_pct=drawdown,
            round_trips=len(closed),
            updated_at=moment,
        )
        engine.store.record_equity_point(
            sleeve=sleeve,
            equity_usd=max(0.0, equity),
            ts=moment,
            realized_pnl_usd=realized,
            unrealized_pnl_usd=0.0,
            drawdown_pct=drawdown,
        )


def _is_real_broker_credentials() -> bool:
    """True only for non-dummy Alpaca credentials (never logs secrets)."""
    key_id = (os.environ.get("APCA_API_KEY_ID") or "").strip()
    secret = (os.environ.get("APCA_API_SECRET_KEY") or "").strip()
    if not key_id or not secret:
        return False
    lowered = f"{key_id} {secret}".lower()
    if any(token in lowered for token in ("test-key", "test-secret", "test-dummy", "dummy", "test")):
        return False
    return len(key_id) >= 8 and len(secret) >= 8


def resolve_venue_capital_allocation(
    *,
    models_dir: str | Path,
    state: dict[str, Any] | None = None,
    now: datetime | None = None,
    equity_usd: Any = None,
    g_hat_28d: Mapping[str, Any] | None = None,
    drawdowns: Mapping[str, Any] | None = None,
    capacities: Mapping[str, Any] | None = None,
    regime_throttle: float = 1.0,
    alpaca_graduated: bool = False,
    allow_live_broker_equity: bool = False,
) -> dict[str, Any]:
    """Discover paper equity and run the live capital router (fail-closed).

    Equity order: explicit ``equity_usd`` -> owner
    ``FINANCEBOT_VIRTUAL_EQUITY_USD`` -> read-only Alpaca paper ledger ->
    state files -> optional live broker equity -> baseline paper bankroll.
    Invalid explicit/env equity raises ``ValueError`` via
    :func:`src.capital_router.allocate_capital`.
    """
    del state  # reserved for future state-derived tilts; router inputs are explicit
    models = Path(models_dir)
    moment = now or _utc_now()
    resolved_equity: Any = None
    equity_source: str = ""

    if equity_usd is not None:
        resolved_equity = equity_usd
        equity_source = "explicit"
    else:
        _virtual_raw = os.environ.get("FINANCEBOT_VIRTUAL_EQUITY_USD")
        if _virtual_raw is not None and str(_virtual_raw).strip() != "":
            try:
                resolved_equity = float(str(_virtual_raw).strip())
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"FINANCEBOT_VIRTUAL_EQUITY_USD must be a number (got {_virtual_raw!r})"
                ) from exc
            equity_source = "virtual_equity_env"

    if resolved_equity is None:
        # Read-only Alpaca paper ledger discovery.
        try:
            from src.accounting import AccountingLedger

            _candidates: list[Path] = []
            _candidates.extend(sorted(models.glob("account_ledger.paper-*.db")))
            _candidates.append(models / "account_ledger.paper.db")
            _candidates.append(models / "account_ledger.db")
            for _candidate in _candidates:
                if not _candidate.is_file():
                    continue
                try:
                    with AccountingLedger.open_readonly(_candidate) as _ledger:
                        _balances = _ledger.balances()
                except Exception:  # noqa: BLE001 -- try next ledger candidate
                    continue
                if not isinstance(_balances, Mapping):
                    continue
                _equity_basis = _finite_or_none(_balances.get("equity_basis"))
                _cash = _finite_or_none(_balances.get("cash"))
                _value = _equity_basis if (_equity_basis is not None and _equity_basis > 0.0) else _cash
                if _value is not None and _value >= MIN_EQUITY_USD:
                    resolved_equity = float(_value)
                    equity_source = "alpaca_ledger"
                    break
        except Exception:  # noqa: BLE001 -- ledger discovery is best-effort
            pass

    if resolved_equity is None:
        # State-file discovery (read-only JSON, corrupt files skipped).
        _state_candidates: list[tuple[Path, tuple[str, ...]]] = [
            (models / "portfolio_state.json", ("equity",)),
            (models / "risk_state.json", ("__risk_equity__",)),
            (models / "bot_state.json", ("anchor_equity",)),
        ]
        for _path, _keys in _state_candidates:
            if not _path.is_file():
                continue
            try:
                _doc = json.loads(_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(_doc, Mapping):
                continue
            _value: float | None = None
            if _keys == ("__risk_equity__",):
                _anchor = _doc.get("equity_anchor")
                if isinstance(_anchor, Mapping):
                    _value = _finite_or_none(_anchor.get("equity"))
                if _value is None:
                    for _hwm_key in ("hwm", "high_water_mark", "hwm_equity"):
                        _value = _finite_or_none(_doc.get(_hwm_key))
                        if _value is not None:
                            break
            else:
                for _key in _keys:
                    _value = _finite_or_none(_doc.get(_key))
                    if _value is not None:
                        break
            if _value is not None and _value >= MIN_EQUITY_USD:
                resolved_equity = float(_value)
                equity_source = "state_file"
                break

    if resolved_equity is None and bool(allow_live_broker_equity) and _is_real_broker_credentials():
        try:
            from src.broker import Broker

            _broker_equity = Broker().get_equity()
            _value = _finite_or_none(_broker_equity)
            if _value is not None and _value >= MIN_EQUITY_USD:
                resolved_equity = float(_value)
                equity_source = "alpaca_broker"
        except Exception:  # noqa: BLE001 -- fall through to transparent default
            pass

    if resolved_equity is None:
        resolved_equity = float(PM_EQUITY_USD + HL_CAPITAL_USD)
        equity_source = "default_paper_bankroll"

    if drawdowns is None:
        _detail = _readonly_hl_detail(models)
        _effective_drawdowns: dict[str, float] = {}
        _dd_2a = _finite_or_none(_detail.get("max_drawdown_2a"))
        if _dd_2a is not None and _dd_2a > 0.0:
            _effective_drawdowns[SLEEVE_HL_CARRY] = -abs(_dd_2a)
        _dd_2b = _finite_or_none(_detail.get("max_drawdown_2b"))
        if _dd_2b is not None and _dd_2b > 0.0:
            _effective_drawdowns[SLEEVE_HL_TSMOM] = -abs(_dd_2b)
        effective_drawdowns: Mapping[str, Any] | None = _effective_drawdowns
    else:
        effective_drawdowns = drawdowns

    allocation = allocate_capital(
        resolved_equity,
        g_hat_28d=g_hat_28d,
        drawdowns=effective_drawdowns,
        capacities=capacities,
        regime_throttle=regime_throttle,
        alpaca_graduated=alpaca_graduated,
    )
    return {
        "computed_at": _iso(moment),
        "equity_usd": float(allocation.equity_usd),
        "equity_source": equity_source,
        "tier": str(allocation.tier),
        "weights": {str(k): float(v) for k, v in dict(allocation.weights).items()},
        "allocations_usd": {str(k): float(v) for k, v in dict(allocation.allocations_usd).items()},
        "venue_totals": {str(k): float(v) for k, v in venue_totals(allocation.weights).items()},
        "demoted_sleeves": [str(s) for s in allocation.demoted_sleeves],
        "alpaca_paper_active": bool(allocation.alpaca_paper_active),
        "alpaca_live_active": bool(allocation.alpaca_live_active),
        "sgov_idle_cash_enabled": bool(allocation.sgov_idle_cash_enabled),
        "regime_throttle": float(allocation.regime_throttle),
    }


def run_hl_cycle(
    *,
    models_dir: str | Path,
    state: dict[str, Any] | None = None,
    collector: Any | None = None,
    now: datetime | None = None,
    coins: tuple[str, ...] = DEFAULT_COINS,
    hl_capital_usd: float = HL_CAPITAL_USD,
    carry_notional_usd: float = CARRY_NOTIONAL_USD,
    hl_tsmom_capital_usd: float | None = None,
    tsmom_contexts: Mapping[str, Mapping[str, Any]] | None = None,
    hl_min_oi_usd: float | None = None,
) -> dict[str, Any]:
    """Run one Hyperliquid paper cycle; venue errors are isolated, not raised."""
    moment = now or _utc_now()
    models = Path(models_dir)
    models.mkdir(parents=True, exist_ok=True)
    runner_state = state if state is not None else load_runner_state(models)
    summary: dict[str, Any] = {
        "venue": "hyperliquid",
        "status": "ok",
        "snapshots": 0,
        "funding_points": 0,
        "carry_entries": 0,
        "tsmom_entries": 0,
        "tsmom_checked": 0,
        "shadow_episodes": 0,
        "coins": list(coins),
    }
    active_collector = collector or HyperliquidReadOnlyCollector()
    # Live broad discovery: all liquid coins when the collector supports it.
    # Hyperliquid wire coin names are preserved verbatim (never .upper()).
    active_coins = tuple(str(c).strip() for c in coins)
    discover_method = getattr(active_collector, "discover_liquid_coins", None)
    if callable(discover_method) and tuple(coins) == tuple(DEFAULT_COINS):
        try:
            discovered = discover_method(min_oi_usd=resolve_hl_min_oi_usd(hl_min_oi_usd))
            cleaned: list[str] = []
            for item in discovered or ():
                if isinstance(item, str) and item.strip():
                    candidate = item.strip()
                    if candidate not in cleaned:
                        cleaned.append(candidate)
            if cleaned:
                active_coins = tuple(cleaned)
        except Exception as exc:  # noqa: BLE001 - discovery falls back to defaults
            _venue_error(runner_state, "hyperliquid", exc)
    summary["coins"] = list(active_coins)
    # True spot-perp basis: real observed spot prices, never the perp mark.
    spot_prices: dict[str, float] = {}
    spot_method = getattr(active_collector, "fetch_spot_market_prices", None)
    has_spot_method = callable(spot_method)
    if has_spot_method:
        try:
            raw_spot = spot_method()
            if isinstance(raw_spot, Mapping):
                for key, value in raw_spot.items():
                    if isinstance(key, str) and key.strip() and not isinstance(
                        value, bool
                    ):
                        try:
                            price_value = float(value)  # type: ignore[arg-type]
                        except (TypeError, ValueError):
                            continue
                        if math.isfinite(price_value) and price_value > 0.0:
                            spot_prices[key.strip().upper()] = price_value
        except Exception as exc:  # noqa: BLE001 - per-venue isolation
            _venue_error(runner_state, "hyperliquid", exc)
    # Per-coin 1-hour cooldown (SPEC-W7-07k): coins with >=3 consecutive
    # snapshot failures stay out for one hour, then auto-reprobe.
    hl_section = runner_state.get("hl")
    if not isinstance(hl_section, dict):
        hl_section = _fresh_state()["hl"]
        runner_state["hl"] = hl_section
    coin_failures = hl_section.setdefault("coin_failures", {})
    if not isinstance(coin_failures, dict):
        coin_failures = {}
        hl_section["coin_failures"] = coin_failures
    coin_cooldowns = hl_section.setdefault("coin_cooldowns", {})
    if not isinstance(coin_cooldowns, dict):
        coin_cooldowns = {}
        hl_section["coin_cooldowns"] = coin_cooldowns
    skipped_counts = hl_section.setdefault("skipped_coins", {})
    if not isinstance(skipped_counts, dict):
        skipped_counts = {}
        hl_section["skipped_coins"] = skipped_counts
    attempted_coins: list[str] = []
    skipped_this_cycle: list[str] = []
    for coin_name in active_coins:
        active_expiry = _parse_iso_dt(coin_cooldowns.get(coin_name))
        if active_expiry is not None and active_expiry > moment:
            skipped_this_cycle.append(coin_name)
            try:
                skipped_counts[coin_name] = int(skipped_counts.get(coin_name) or 0) + 1
            except (TypeError, ValueError):
                skipped_counts[coin_name] = 1
            continue
        if active_expiry is not None:
            coin_cooldowns.pop(coin_name, None)
        attempted_coins.append(coin_name)
    summary["skipped_coins"] = list(skipped_this_cycle)
    attempted_tuple = tuple(attempted_coins)
    # Live 2B contexts: fetch 1d candles when not explicitly supplied.
    effective_tsmom_contexts: dict[str, Any] = {}
    if tsmom_contexts is not None:
        effective_tsmom_contexts = dict(tsmom_contexts)
    else:
        candle_method = getattr(active_collector, "fetch_candles", None)
        if callable(candle_method):
            end_ms = int(moment.timestamp() * 1000)
            start_ms = end_ms - 90 * 24 * 3_600_000
            for coin_name in attempted_tuple:
                try:
                    candles = candle_method(
                        coin_name, interval="1d", start_ms=start_ms, end_ms=end_ms
                    )
                except Exception as exc:  # noqa: BLE001 - per-coin isolation
                    _venue_error(runner_state, "hyperliquid", exc)
                    continue
                context = build_tsmom_context_from_candles(candles)
                if context is not None:
                    effective_tsmom_contexts[coin_name] = context
    isolated_method = getattr(active_collector, "fetch_snapshots_isolated", None)
    if callable(isolated_method):
        try:
            isolated_snapshots, isolated_errors = isolated_method(
                symbols=attempted_tuple
            )
            snapshots = tuple(isolated_snapshots or ())
            if isinstance(isolated_errors, dict):
                coin_errors = {
                    str(key).strip(): str(value)
                    for key, value in isolated_errors.items()
                }
            else:
                coin_errors = {}
        except Exception as exc:  # noqa: BLE001 - isolation is the contract
            _venue_error(runner_state, "hyperliquid", exc)
            summary["status"] = "error"
            summary["error"] = f"{type(exc).__name__}: {exc}"
            return summary
        attempted_by_fold = {c.casefold(): c for c in attempted_tuple}
        for fail_key in coin_errors:
            matched = attempted_by_fold.get(
                str(fail_key).strip().casefold(), str(fail_key).strip()
            )
            try:
                previous = int(coin_failures.get(matched) or 0)
            except (TypeError, ValueError):
                previous = 0
            coin_failures[matched] = previous + 1
            if coin_failures[matched] >= 3:
                coin_cooldowns[matched] = _iso(moment + timedelta(hours=1))
        for snap in snapshots:
            healthy = str(snap.symbol).strip()
            matched_h = attempted_by_fold.get(healthy.casefold(), healthy)
            coin_failures[matched_h] = 0
            coin_cooldowns.pop(matched_h, None)
        summary["coin_errors"] = dict(coin_errors)
        if not snapshots:
            exc = ValueError("hyperliquid collector returned no snapshots")
            _venue_error(runner_state, "hyperliquid", exc)
            summary["status"] = "error"
            summary["error"] = str(exc)
            return summary
        failed_count = len(coin_errors)
        attempted_count = len(attempted_tuple)
        if attempted_count > 0 and failed_count / attempted_count >= 0.25:
            _venue_error(
                runner_state,
                "hyperliquid",
                ValueError(
                    f"hyperliquid isolated snapshots: "
                    f"{failed_count}/{attempted_count} coins failed"
                ),
            )
    else:
        try:
            snapshots = active_collector.fetch_snapshots(symbols=attempted_tuple)
        except Exception as exc:  # noqa: BLE001 - isolation is the contract
            _venue_error(runner_state, "hyperliquid", exc)
            summary["status"] = "error"
            summary["error"] = f"{type(exc).__name__}: {exc}"
            return summary
        if not snapshots:
            exc = ValueError("hyperliquid collector returned no snapshots")
            _venue_error(runner_state, "hyperliquid", exc)
            summary["status"] = "error"
            summary["error"] = str(exc)
            return summary
        attempted_by_fold = {c.casefold(): c for c in attempted_tuple}
        healthy_folds = {
            str(snap.symbol).strip().casefold() for snap in snapshots
        }
        for snap in snapshots:
            healthy = str(snap.symbol).strip()
            matched_h = attempted_by_fold.get(healthy.casefold(), healthy)
            coin_failures[matched_h] = 0
            coin_cooldowns.pop(matched_h, None)
        for coin_name in attempted_tuple:
            if coin_name.casefold() not in healthy_folds:
                try:
                    previous = int(coin_failures.get(coin_name) or 0)
                except (TypeError, ValueError):
                    previous = 0
                coin_failures[coin_name] = previous + 1
                if coin_failures[coin_name] >= 3:
                    coin_cooldowns[coin_name] = _iso(moment + timedelta(hours=1))

    engine = HlOffensivePaperEngine(
        state_path=models / HL_DB_FILENAME,
        hl_capital_usd=hl_capital_usd,
        clock=lambda: moment,
    )
    # SPEC-W7-07f T5.2: routed per-sleeve capital overrides the engine's
    # default 50/50 split so a demoted sleeve is sized at $0.00 (never
    # at the fallback default). Invalid values fail closed with no new
    # entries (treated as $0 below via the coerced guards).
    try:
        _carry_notional_value = float(carry_notional_usd)
        if not math.isfinite(_carry_notional_value) or _carry_notional_value < 0.0:
            _carry_notional_value = 0.0
    except (TypeError, ValueError):
        _carry_notional_value = 0.0
    try:
        _hl_capital_value = float(hl_capital_usd)
        if not math.isfinite(_hl_capital_value) or _hl_capital_value < 0.0:
            _hl_capital_value = 0.0
    except (TypeError, ValueError):
        _hl_capital_value = 0.0
    if hl_tsmom_capital_usd is not None:
        try:
            _tsmom_value = float(hl_tsmom_capital_usd)
            if not math.isfinite(_tsmom_value) or _tsmom_value < 0.0:
                _tsmom_value = 0.0
        except (TypeError, ValueError):
            _tsmom_value = 0.0
        engine.sleeve_2b_capital_usd = _tsmom_value
        engine.sleeve_2a_capital_usd = max(0.0, _hl_capital_value - _tsmom_value)
        engine.store.record_sleeve_state(
            sleeve=SLEEVE_2A,
            capital_usd=engine.sleeve_2a_capital_usd,
            live_eligible=True,
            live_weight=0.5,
            updated_at=moment,
        )
        engine.store.record_sleeve_state(
            sleeve=SLEEVE_2B,
            capital_usd=engine.sleeve_2b_capital_usd,
            live_eligible=True,
            live_weight=0.5,
            updated_at=moment,
        )
    try:
        end_ms = int(moment.timestamp() * 1000)
        start_ms = end_ms - FUNDING_FETCH_HOURS * 3_600_000
        for snapshot in snapshots:
            coin = str(snapshot.symbol).strip()
            summary["snapshots"] += 1
            runner_state["hl"]["snapshots"] += 1
            try:
                points = active_collector.fetch_funding_history(
                    coin=coin, start_ms=start_ms, end_ms=end_ms
                )
            except Exception as exc:  # noqa: BLE001 - per-coin isolation
                _venue_error(runner_state, "hyperliquid", exc)
                continue
            ema_72h = funding_ema_72h_apr(points)
            ema_24h = funding_ema_24h_apr(points)
            # Distinct-hour accounting: only funding points strictly newer
            # than the highest time_ms already seen for this coin count as
            # new hourly_ticks and are eligible for carry accrual. Repeating
            # a cycle with the same funding history adds zero ticks / zero PnL.
            last_seen_map = runner_state["hl"].setdefault(
                "last_funding_time_ms_by_coin", {}
            )
            last_seen_raw = last_seen_map.get(coin)
            try:
                last_seen_ms = (
                    int(last_seen_raw) if last_seen_raw is not None else None
                )
            except (TypeError, ValueError):
                last_seen_ms = None
            ordered_points = sorted(points, key=lambda point: point.time_ms)
            if last_seen_ms is None:
                new_points = list(ordered_points)
            else:
                new_points = [
                    point
                    for point in ordered_points
                    if point.time_ms > last_seen_ms
                ]
            if ordered_points:
                last_seen_map[coin] = int(ordered_points[-1].time_ms)
            summary["funding_points"] += len(new_points)
            runner_state["hl"]["funding_points"] += len(new_points)
            mark = float(snapshot.mark_price)
            engine.store.record_telemetry(
                sleeve=SLEEVE_2A,
                metric="mark_price",
                value=mark,
                ts=moment,
                meta={"coin": coin},
            )
            engine.store.record_telemetry(
                sleeve=SLEEVE_2A,
                metric="funding_apr",
                value=float(snapshot.funding_apr),
                ts=moment,
                meta={"coin": coin, "funding_points": len(new_points)},
            )
            if ema_72h is not None:
                engine.store.record_telemetry(
                    sleeve=SLEEVE_2A,
                    metric="funding_ema_72h_apr",
                    value=float(ema_72h),
                    ts=moment,
                    meta={"coin": coin},
                )
            if ema_24h is not None:
                engine.store.record_telemetry(
                    sleeve=SLEEVE_2A,
                    metric="funding_ema_24h_apr",
                    value=float(ema_24h),
                    ts=moment,
                    meta={"coin": coin},
                )
            # --- Sleeve 2A: stateful spot+perp carry ------------------------
            # Entry once per coin only while no position is open; funding is
            # accrued incrementally from strictly newer funding timestamps;
            # exits happen only on liquidation or exit hysteresis. Repeating
            # a cycle with the same funding history adds zero ticks/PnL.
            open_map = runner_state["hl"].setdefault("open_carry_by_coin", {})
            open_record = open_map.get(coin)
            if open_record is not None:
                # Accrue only strictly newer funding points into the open leg.
                try:
                    spot_qty = float(open_record.get("spot_qty") or 0.0)
                    perp_qty = float(open_record.get("perp_qty") or 0.0)
                except (TypeError, ValueError):
                    spot_qty = 0.0
                    perp_qty = 0.0
                accrual = 0.0
                for point in new_points:
                    accrual += -perp_qty * mark * float(point.funding_rate)
                    if float(point.funding_rate) < 0.0:
                        open_record["negative_hours"] = float(
                            open_record.get("negative_hours") or 0.0
                        ) + 1.0
                    else:
                        open_record["negative_hours"] = 0.0
                open_record["accrued_funding_usd"] = float(
                    open_record.get("accrued_funding_usd") or 0.0
                ) + accrual
                open_record["accrued_hours"] = int(
                    open_record.get("accrued_hours") or 0
                ) + len(new_points)
                open_record["last_mark_price"] = mark
                if ema_24h is not None:
                    if float(ema_24h) < SLEEVE_2A_EXIT_FUNDING_APR:
                        open_record["low_ema_hours"] = float(
                            open_record.get("low_ema_hours") or 0.0
                        ) + len(new_points)
                    else:
                        open_record["low_ema_hours"] = 0.0
                # Collateral health check against the persisted entry plan.
                try:
                    rebuild_plan = engine.plan_carry_entry(
                        coin=coin,
                        spot_pair=f"{coin}/USDC",
                        spot_price=float(open_record["spot_price"]),
                        perp_price=float(open_record["perp_price"]),
                        funding_ema_72h_apr=float(
                            open_record.get("funding_ema_72h_apr") or 0.0
                        ),
                        notional_usd=float(open_record["notional_usd"]),
                        leverage=float(open_record.get("leverage") or 2.0),
                        margin_mode=str(
                            open_record.get("margin_mode") or "isolated"
                        ),
                    )
                except (KeyError, TypeError, ValueError):
                    rebuild_plan = None
                close_reason: str | None = None
                liquidated = False
                try:
                    liquidation_price = float(open_record["liquidation_price"])
                except (KeyError, TypeError, ValueError):
                    liquidation_price = float("inf")
                if mark >= liquidation_price:
                    close_reason = "liquidation"
                    liquidated = True
                elif rebuild_plan is not None:
                    check = engine.auto_rebalance_carry_collateral(
                        rebuild_plan,
                        mark_price=mark,
                        current_margin_usd=float(
                            open_record.get("margin_required_usd")
                            or rebuild_plan.margin_required_usd
                        ),
                        available_cash_usd=engine.sleeve_2a_capital_usd,
                    )
                    runner_state["hl"]["carry_collateral_checks"] += 1
                    engine.store.record_telemetry(
                        sleeve=SLEEVE_2A,
                        metric="carry_collateral_buffer_pct",
                        value=float(check.current_buffer_pct),
                        ts=moment,
                        meta={"coin": coin, "action": check.action},
                    )
                    if check.action == "top_up":
                        open_record["margin_required_usd"] = float(
                            check.new_margin_usd
                        )
                    elif check.action == "close":
                        close_reason = str(
                            check.reasons[0]
                            if check.reasons
                            else "liquidation"
                        )
                        liquidated = "liquidation" in close_reason
                if close_reason is None:
                    if float(open_record.get("low_ema_hours") or 0.0) >= float(
                        SLEEVE_2A_EXIT_EMA_HOURS
                    ):
                        close_reason = "funding_ema_below_5pct_24h"
                    elif float(
                        open_record.get("negative_hours") or 0.0
                    ) >= float(SLEEVE_2A_EXIT_NEGATIVE_FUNDING_HOURS):
                        close_reason = "six_consecutive_negative_funding_hours"
                live_spot = spot_prices.get(coin.upper())
                if live_spot is not None:
                    open_record["last_spot_price"] = float(live_spot)
                if (
                    close_reason is not None
                    and not liquidated
                    and live_spot is None
                ):
                    # Never fabricate exit_spot from the perp mark: without
                    # a live spot print, defer the (non-liquidation) close.
                    close_reason = None
                    engine.store.record_telemetry(
                        sleeve=SLEEVE_2A,
                        metric="carry_close_deferred_no_live_spot",
                        value=1.0,
                        ts=moment,
                        meta={"coin": coin},
                    )
                if close_reason is not None:
                    spot_price = float(open_record["spot_price"])
                    perp_price = float(open_record["perp_price"])
                    entry_fee = float(open_record.get("entry_fee_usd") or 0.0)
                    notional = float(open_record["notional_usd"])
                    if live_spot is not None:
                        exit_spot = float(live_spot)
                    elif liquidated:
                        exit_spot = float(
                            open_record.get("last_spot_price") or open_record["spot_price"]
                        )
                    else:
                        exit_spot = float(open_record["spot_price"])
                    exit_perp = (
                        liquidation_price if liquidated else mark
                    )
                    gross = spot_qty * (exit_spot - spot_price) + perp_qty * (
                        exit_perp - perp_price
                    )
                    if liquidated:
                        exit_fee = (
                            abs(spot_qty) * exit_spot * HYPERLIQUID_SPOT_TAKER_FEE_BPS
                            + abs(perp_qty)
                            * exit_perp
                            * HYPERLIQUID_PERP_TAKER_FEE_BPS
                        ) / 1e4
                        exit_fee_bps = (
                            HYPERLIQUID_SPOT_TAKER_FEE_BPS
                            + HYPERLIQUID_PERP_TAKER_FEE_BPS
                        )
                    else:
                        exit_fee = (
                            abs(spot_qty) * exit_spot * float(open_record.get("spot_maker_fee_bps", HYPERLIQUID_SPOT_MAKER_FEE_BPS))
                            + abs(perp_qty) * exit_perp * float(open_record.get("perp_maker_fee_bps", HYPERLIQUID_PERP_MAKER_FEE_BPS))
                        ) / 1e4
                        exit_fee_bps = float(
                            open_record.get("spot_maker_fee_bps", HYPERLIQUID_SPOT_MAKER_FEE_BPS)
                        ) + float(
                            open_record.get("perp_maker_fee_bps", HYPERLIQUID_PERP_MAKER_FEE_BPS)
                        )
                    total_fees = entry_fee + exit_fee
                    funding_total = float(
                        open_record.get("accrued_funding_usd") or 0.0
                    )
                    net = gross + funding_total - total_fees
                    entry_ts = _parse_iso_dt(open_record.get("entry_ts")) or moment
                    engine.store.record_position(
                        position_id=str(open_record["position_id"]),
                        sleeve=SLEEVE_2A,
                        coin=coin,
                        side="LONG",
                        status="CLOSED",
                        live_eligible=True,
                        entry_ts=entry_ts,
                        exit_ts=moment,
                        entry_price=spot_price,
                        exit_price=exit_spot,
                        quantity=spot_qty,
                        notional_usd=notional,
                        leverage=float(open_record.get("leverage") or 2.0),
                        margin_mode=str(
                            open_record.get("margin_mode") or "isolated"
                        ),
                        entry_fee_bps=float(
                            open_record.get("spot_maker_fee_bps", HYPERLIQUID_SPOT_MAKER_FEE_BPS)
                        )
                        + float(
                            open_record.get("perp_maker_fee_bps", HYPERLIQUID_PERP_MAKER_FEE_BPS)
                        ),
                        exit_fee_bps=exit_fee_bps,
                        fee_usd=max(0.0, total_fees),
                        funding_usd=funding_total,
                        gross_pnl_usd=gross,
                        net_pnl_usd=net,
                        exit_reason=close_reason,
                        meta={
                            "perp_qty": perp_qty,
                            "accrued_hours": int(
                                open_record.get("accrued_hours") or 0
                            ),
                        },
                    )
                    open_map.pop(coin, None)
                else:
                    # Keep the open ledger row's accrued funding observable.
                    entry_ts_open = _parse_iso_dt(
                        open_record.get("entry_ts")
                    ) or moment
                    engine.store.record_position(
                        position_id=str(open_record["position_id"]),
                        sleeve=SLEEVE_2A,
                        coin=coin,
                        side="LONG",
                        status="OPEN",
                        live_eligible=True,
                        entry_ts=entry_ts_open,
                        entry_price=float(open_record["spot_price"]),
                        quantity=spot_qty,
                        notional_usd=float(open_record["notional_usd"]),
                        leverage=float(open_record.get("leverage") or 2.0),
                        margin_mode=str(
                            open_record.get("margin_mode") or "isolated"
                        ),
                        entry_fee_bps=float(
                            open_record.get("spot_maker_fee_bps", HYPERLIQUID_SPOT_MAKER_FEE_BPS)
                        )
                        + float(
                            open_record.get("perp_maker_fee_bps", HYPERLIQUID_PERP_MAKER_FEE_BPS)
                        ),
                        fee_usd=float(open_record.get("entry_fee_usd") or 0.0),
                        funding_usd=float(
                            open_record.get("accrued_funding_usd") or 0.0
                        ),
                        gross_pnl_usd=0.0,
                        net_pnl_usd=0.0,
                        exit_reason=None,
                        meta={
                            "perp_qty": perp_qty,
                            "accrued_hours": int(
                                open_record.get("accrued_hours") or 0
                            ),
                        },
                    )
            elif (
                ema_72h is not None
                and float(ema_72h) >= float(SLEEVE_2A_ENTRY_FUNDING_APR)
                # SPEC-W7-07f T5.2: demoted hl_carry ($0 notional) opens
                # zero new entries; exits/management above still run.
                and _carry_notional_value > 0.0
            ):
                # True 2A basis: a real observed spot price is mandatory when
                # the collector exposes one; coins without a real spot market
                # are skipped, never priced at the perp mark.
                observed_spot = spot_prices.get(coin.upper())
                if has_spot_method and observed_spot is None:
                    engine.store.record_telemetry(
                        sleeve=SLEEVE_2A,
                        metric="carry_skipped_no_real_spot",
                        value=1.0,
                        ts=moment,
                        meta={"coin": coin},
                    )
                    plan = None
                else:
                    entry_spot_price = (
                        float(observed_spot) if observed_spot is not None else mark
                    )
                    plan = engine.plan_carry_entry(
                        coin=coin,
                        spot_pair=f"{coin}/USDC",
                        spot_price=entry_spot_price,
                        perp_price=mark,
                        funding_ema_72h_apr=float(ema_72h),
                        notional_usd=carry_notional_usd,
                        leverage=2.0,
                        margin_mode="isolated",
                    )
                if plan is not None:
                    engine.store.record_telemetry(
                        sleeve=SLEEVE_2A,
                        metric="carry_authorized",
                        value=1.0 if plan.authorized else 0.0,
                        ts=moment,
                        meta={"coin": coin, "reasons": list(plan.reasons)},
                    )
                if plan is not None and plan.authorized:
                    check = engine.auto_rebalance_carry_collateral(
                        plan,
                        mark_price=mark,
                        current_margin_usd=plan.margin_required_usd,
                        available_cash_usd=engine.sleeve_2a_capital_usd,
                    )
                    runner_state["hl"]["carry_collateral_checks"] += 1
                    engine.store.record_telemetry(
                        sleeve=SLEEVE_2A,
                        metric="carry_collateral_buffer_pct",
                        value=float(check.current_buffer_pct),
                        ts=moment,
                        meta={"coin": coin, "action": check.action},
                    )
                    # Open one durable position; this cycle's funding window
                    # is an observation, not retroactive income (accrual
                    # starts with strictly newer funding on later cycles).
                    entry_fee = (
                        plan.notional_usd
                        * (plan.spot_maker_fee_bps + plan.perp_maker_fee_bps)
                        / 1e4
                    )
                    stamp = moment.strftime("%Y%m%dT%H%M%SZ")
                    position_id = f"hl-carry-{coin}-{stamp}"
                    engine.store.record_position(
                        position_id=position_id,
                        sleeve=SLEEVE_2A,
                        coin=coin,
                        side="LONG",
                        status="OPEN",
                        live_eligible=True,
                        entry_ts=moment,
                        entry_price=plan.spot_price,
                        quantity=plan.spot_qty,
                        notional_usd=plan.notional_usd,
                        leverage=plan.leverage,
                        margin_mode=plan.margin_mode,
                        entry_fee_bps=(
                            plan.spot_maker_fee_bps + plan.perp_maker_fee_bps
                        ),
                        fee_usd=entry_fee,
                        funding_usd=0.0,
                        gross_pnl_usd=0.0,
                        net_pnl_usd=0.0,
                        exit_reason=None,
                        meta={
                            "perp_qty": plan.perp_qty,
                            "funding_ema_72h_apr": plan.funding_ema_72h_apr,
                        },
                    )
                    open_map[coin] = {
                        "position_id": position_id,
                        "entry_ts": _iso(moment),
                        "spot_price": float(plan.spot_price),
                        "last_spot_price": float(plan.spot_price),
                        "perp_price": float(plan.perp_price),
                        "spot_qty": float(plan.spot_qty),
                        "perp_qty": float(plan.perp_qty),
                        "notional_usd": float(plan.notional_usd),
                        "leverage": float(plan.leverage),
                        "margin_mode": str(plan.margin_mode),
                        "maintenance_margin_rate": float(
                            plan.maintenance_margin_rate
                        ),
                        "margin_required_usd": float(plan.margin_required_usd),
                        "liquidation_price": float(plan.liquidation_price),
                        "funding_ema_72h_apr": float(plan.funding_ema_72h_apr),
                        "spot_maker_fee_bps": float(plan.spot_maker_fee_bps),
                        "perp_maker_fee_bps": float(plan.perp_maker_fee_bps),
                        "entry_fee_usd": float(entry_fee),
                        "accrued_funding_usd": 0.0,
                        "accrued_hours": 0,
                        "low_ema_hours": 0.0,
                        "negative_hours": 0.0,
                        "last_mark_price": mark,
                    }
                    summary["carry_entries"] += 1
                    runner_state["hl"]["carry_entries"] += 1
            # --- Sleeve 2C: stateful shadow alt-carry (non-major liquid) --
            if coin.casefold() not in {
                base.casefold() for base in HYPERLIQUID_NATIVE_SPOT_BASES
            }:
                try:
                    open_shadow_map = runner_state["hl"].setdefault(
                        "open_shadow_2c_by_coin", {}
                    )
                    open_shadow = open_shadow_map.get(coin)
                    funding_apr_now = float(snapshot.funding_apr)
                    if open_shadow is None:
                        if abs(funding_apr_now) >= 0.25:
                            shadow_plan = plan_shadow_alt_carry(
                                coin=coin,
                                notional_usd=min(
                                    float(carry_notional_usd), 100.0
                                ),
                                leverage=1.25,
                                direction=-1 if funding_apr_now > 0 else 1,
                                margin_mode="isolated",
                            )
                            if shadow_plan.authorized:
                                entry_fee_2c = (
                                    float(shadow_plan.notional_usd)
                                    * HYPERLIQUID_PERP_MAKER_FEE_BPS
                                    / 1e4
                                )
                                stop_distance_pct = 0.08
                                entry_context = effective_tsmom_contexts.get(coin)
                                if isinstance(entry_context, Mapping):
                                    try:
                                        atr_bps_2c = float(
                                            entry_context.get("atr_bps") or 0.0
                                        )
                                    except (TypeError, ValueError):
                                        atr_bps_2c = 0.0
                                    if atr_bps_2c > 0.0:
                                        stop_distance_pct = 3.0 * atr_bps_2c / 1e4
                                open_shadow_map[coin] = {
                                    "episode_id": (
                                        f"shadow-{coin}-"
                                        f"{moment.strftime('%Y%m%dT%H%M%SZ')}"
                                    ),
                                    "coin": coin,
                                    "direction": int(shadow_plan.direction),
                                    "entry_mark": mark,
                                    "qty": float(shadow_plan.notional_usd) / mark,
                                    "notional_usd": float(
                                        shadow_plan.notional_usd
                                    ),
                                    "margin_required_usd": float(
                                        shadow_plan.margin_required_usd
                                    ),
                                    "entry_fee_usd": float(entry_fee_2c),
                                    "entry_ts": _iso(moment),
                                    "accrued_funding_usd": 0.0,
                                    "peak_equity_usd": float(
                                        shadow_plan.margin_required_usd
                                    ),
                                    "max_drawdown_pct": 0.0,
                                    "worst_stop_multiple": 0.0,
                                    "stop_distance_pct": float(
                                        stop_distance_pct
                                    ),
                                    "last_mark_price": mark,
                                }
                                engine.store.record_telemetry(
                                    sleeve=SLEEVE_2C,
                                    metric="shadow_2c_open",
                                    value=1.0,
                                    ts=moment,
                                    meta={
                                        "coin": coin,
                                        "direction": int(shadow_plan.direction),
                                    },
                                )
                    else:
                        entry_ts_dt = _parse_iso_dt(open_shadow.get("entry_ts"))
                        if entry_ts_dt is not None and moment > entry_ts_dt:
                            direction = int(open_shadow.get("direction") or -1)
                            qty_2c = float(open_shadow.get("qty") or 0.0)
                            entry_mark = float(
                                open_shadow.get("entry_mark") or mark
                            )
                            margin_req_2c = float(
                                open_shadow.get("margin_required_usd") or 0.0
                            )
                            entry_fee_2c = float(
                                open_shadow.get("entry_fee_usd") or 0.0
                            )
                            accrual_2c = 0.0
                            for point in new_points:
                                accrual_2c += (
                                    -direction
                                    * qty_2c
                                    * mark
                                    * float(point.funding_rate)
                                )
                            accrued_2c = float(
                                open_shadow.get("accrued_funding_usd") or 0.0
                            ) + accrual_2c
                            open_shadow["accrued_funding_usd"] = accrued_2c
                            unrealized_2c = (
                                direction * qty_2c * (mark - entry_mark)
                                + accrued_2c
                                - entry_fee_2c
                            )
                            equity_now = margin_req_2c + unrealized_2c
                            peak_equity = max(
                                float(
                                    open_shadow.get("peak_equity_usd")
                                    or margin_req_2c
                                ),
                                equity_now,
                            )
                            open_shadow["peak_equity_usd"] = peak_equity
                            drawdown_now = (
                                (peak_equity - equity_now) / peak_equity
                                if peak_equity > 0.0
                                else 0.0
                            )
                            max_drawdown = max(
                                float(
                                    open_shadow.get("max_drawdown_pct") or 0.0
                                ),
                                drawdown_now,
                            )
                            open_shadow["max_drawdown_pct"] = max_drawdown
                            if direction < 0:
                                adverse_pct = (
                                    max(0.0, (mark - entry_mark) / entry_mark)
                                    if entry_mark > 0.0
                                    else 0.0
                                )
                            else:
                                adverse_pct = (
                                    max(0.0, (entry_mark - mark) / entry_mark)
                                    if entry_mark > 0.0
                                    else 0.0
                                )
                            stop_distance_pct = float(
                                open_shadow.get("stop_distance_pct") or 0.08
                            )
                            stop_multiple_now = (
                                max(0.0, adverse_pct / stop_distance_pct)
                                if stop_distance_pct > 0.0
                                else 0.0
                            )
                            worst_stop = max(
                                float(
                                    open_shadow.get("worst_stop_multiple") or 0.0
                                ),
                                stop_multiple_now,
                            )
                            open_shadow["worst_stop_multiple"] = worst_stop
                            open_shadow["last_mark_price"] = mark
                            stop_breach = adverse_pct >= stop_distance_pct
                            funding_normalized = (
                                direction * funding_apr_now > -0.05
                            ) or (abs(funding_apr_now) < 0.05)
                            window_elapsed = (moment - entry_ts_dt) >= timedelta(
                                hours=24
                            )
                            if (
                                stop_breach
                                or funding_normalized
                                or window_elapsed
                            ):
                                exit_fee_bps = (
                                    HYPERLIQUID_PERP_TAKER_FEE_BPS
                                    if stop_breach
                                    else HYPERLIQUID_PERP_MAKER_FEE_BPS
                                )
                                exit_fee_2c = qty_2c * mark * float(exit_fee_bps) / 1e4
                                final_pnl_2c = (
                                    direction * qty_2c * (mark - entry_mark)
                                    + accrued_2c
                                    - entry_fee_2c
                                    - exit_fee_2c
                                )
                                engine.record_shadow_episode(
                                    ShadowCarryEpisode(
                                        episode_id=str(
                                            open_shadow.get("episode_id")
                                            or f"shadow-{coin}-close"
                                        ),
                                        coin=coin,
                                        worst_stop_multiple=float(worst_stop),
                                        max_drawdown_pct=float(max_drawdown),
                                        net_pnl_usd=float(final_pnl_2c),
                                        squeeze_label=(
                                            "alt_short_squeeze"
                                            if direction < 0
                                            else "alt_long_squeeze"
                                        ),
                                        entry_ts=entry_ts_dt,
                                        exit_ts=moment,
                                    )
                                )
                                summary["shadow_episodes"] += 1
                                runner_state["hl"]["shadow_episodes"] = (
                                    int(
                                        runner_state["hl"].get("shadow_episodes")
                                        or 0
                                    )
                                    + 1
                                )
                                open_shadow_map.pop(coin, None)
                except Exception as exc:  # noqa: BLE001 - shadow is non-fatal
                    _venue_error(runner_state, "hyperliquid", exc)
            # --- Sleeve 2B: carry-aligned TSMOM (deduplicated) -------------
            # SPEC-W7-07f T5.2: demoted hl_tsmom ($0 capital) opens zero
            # new entries; eligible capital still plans normally.
            _tsmom_allowed = _hl_capital_value > 0.0 and (
                hl_tsmom_capital_usd is None
                or getattr(engine, "sleeve_2b_capital_usd", 0.0) > 0.0
            )
            context = effective_tsmom_contexts.get(coin)
            if context is not None and _tsmom_allowed:
                summary["tsmom_checked"] += 1
                runner_state["hl"]["tsmom_checked"] += 1
                fingerprint = _tsmom_fingerprint(coin, mark, context)
                seen_map = runner_state["hl"].setdefault(
                    "tsmom_seen_by_coin", {}
                )
                if seen_map.get(coin) == fingerprint:
                    continue
                seen_map[coin] = fingerprint
                plan_2b = engine.plan_tsmom_entry(
                    coin=coin,
                    reference_price=mark,
                    spread_bps=float(context.get("spread_bps", 2.0)),
                    atr_bps=float(context["atr_bps"]),
                    r_20=context.get("r_20"),
                    r_60=context.get("r_60"),
                    sigma_ann=context.get("sigma_ann"),
                    funding_apr=float(snapshot.funding_apr),
                    oi_zscore_14d=context.get("oi_zscore_14d"),
                    gpr_shock_z=context.get("gpr_shock_z"),
                    allowed_coins=active_coins,
                )
                engine.store.record_telemetry(
                    sleeve=SLEEVE_2B,
                    metric="tsmom_authorized",
                    value=1.0 if plan_2b.authorized else 0.0,
                    ts=moment,
                    meta={"coin": coin, "reasons": list(plan_2b.reasons)},
                )
                if plan_2b.authorized:
                    result_2b = simulate_tsmom(
                        plan_2b,
                        bars=list(context["bars"]),
                        equity_usd=engine.sleeve_2b_capital_usd,
                    )
                    if result_2b.entered:
                        stamp = moment.strftime("%Y%m%dT%H%M%SZ")
                        engine.record_tsmom_result(
                            position_id=f"hl-tsmom-{coin}-{stamp}",
                            plan=plan_2b,
                            result=result_2b,
                            entry_ts=moment,
                            exit_ts=moment + timedelta(hours=max(1, result_2b.bars_held)),
                        )
                        summary["tsmom_entries"] += 1
                        runner_state["hl"]["tsmom_entries"] += 1
        _refresh_hl_sleeve_aggregates(engine, moment)
    finally:
        engine.close()
    runner_state["hl"]["cycles"] += 1
    return summary


# ---------------------------------------------------------------------------
# Polymarket + Kalshi cycle (1A arb + 1B blind-Kelly)
# ---------------------------------------------------------------------------


def _fetch_kalshi_snapshot(
    *,
    kalshi_fetcher: Any | None,
    kalshi_collector: Any | None,
    ticker: str,
    received_at: datetime,
) -> BookSnapshot:
    url = (
        "https://api.elections.kalshi.com/trade-api/v2/markets/"
        + urllib.parse.quote(ticker, safe="")
        + "/orderbook"
    )
    validate_kalshi_url(url)
    if kalshi_fetcher is not None:
        return kalshi_fetcher(ticker)
    collector = kalshi_collector or KalshiPaperCollector()
    return collector.fetch_orderbook_snapshot(ticker, received_at=received_at)


def _record_arb_key(
    state: dict[str, Any], kind: str, key_text: str, net_pnl_usd: float = 0.0
) -> bool:
    """Record one verified arb key; credit simulated PnL only on first sight."""
    arb = state["pm"]["arb"]
    arb[kind] = int(arb.get(kind, 0)) + 1
    keys = arb.setdefault("keys", [])
    digest = _sha_key(f"{kind}:{key_text}")
    is_new = digest not in keys
    if is_new:
        keys.append(digest)
        arb["verified_total"] = int(arb.get("verified_total", 0) or 0) + 1
        try:
            pnl_value = float(net_pnl_usd)
        except (TypeError, ValueError):
            pnl_value = 0.0
        if math.isfinite(pnl_value):
            arb["simulated_net_pnl_usd"] = float(
                arb.get("simulated_net_pnl_usd") or 0.0
            ) + pnl_value
    # Rolling window: state must never grow unbounded.
    if len(keys) > ARB_KEYS_CAP:
        remaining = keys[-ARB_KEYS_CAP:]
        keys[:] = remaining
    return is_new


def _coerce_negrisk_partitions(
    partitions: Any | None,
) -> list[tuple[tuple[PartitionLeg, ...], bool, bool]]:
    """Normalize explicit NegRisk partitions, failing closed (empty) on junk."""
    if partitions is None:
        return []
    candidates: list[Any]
    if isinstance(partitions, Mapping):
        candidates = [partitions]
    elif isinstance(partitions, (list, tuple)):
        candidates = list(partitions)
    else:
        return []
    normalized: list[tuple[tuple[PartitionLeg, ...], bool, bool]] = []
    for candidate in candidates:
        legs_value: Any = None
        exhaustive = False
        complete_closed = False
        if isinstance(candidate, Mapping):
            legs_value = candidate.get("legs")
            exhaustive = candidate.get("is_exhaustive") is True
            if "exhaustive" in candidate and "is_exhaustive" not in candidate:
                exhaustive = candidate.get("exhaustive") is True
            complete_closed = candidate.get("complete_closed_partition") is True
        elif isinstance(candidate, (list, tuple)) and len(candidate) == 2:
            legs_value, exhaustive_value = candidate
            exhaustive = exhaustive_value is True
        else:
            continue
        if not isinstance(legs_value, (list, tuple)):
            continue
        legs: list[PartitionLeg] = []
        valid = True
        for item in legs_value:
            if isinstance(item, PartitionLeg):
                legs.append(item)
            elif isinstance(item, Mapping):
                market_id = item.get("market_id") or item.get("id")
                ask = item.get("vwap_ask", item.get("ask", item.get("vwap")))
                is_other = bool(item.get("is_other", market_id == "Other"))
                try:
                    if not isinstance(market_id, str) or not market_id.strip():
                        raise ValueError("market_id")
                    leg = PartitionLeg(
                        market_id=market_id.strip(),
                        vwap_ask=float(ask),  # type: ignore[arg-type]
                        is_other=is_other,
                    )
                except (TypeError, ValueError):
                    valid = False
                    break
                legs.append(leg)
            else:
                valid = False
                break
        if not valid or len(legs) < 2:
            continue
        normalized.append((tuple(legs), exhaustive, complete_closed))
    return normalized


def _cached_pm_ai_cost(models_dir: Path, market_id: str) -> float:
    """Real recorded AI spend for ``market_id`` from the estimator cache."""
    location = Path(models_dir) / "pm_ai_estimates_cache.json"
    if not location.is_file():
        return 0.0
    try:
        loaded = json.loads(location.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0.0
    if not isinstance(loaded, dict):
        return 0.0
    entry = loaded.get(market_id)
    if not isinstance(entry, dict):
        return 0.0
    raw = entry.get("intel_cost_usd", entry.get("cost_usd", 0.0))
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) and value >= 0.0 else 0.0


def _pm_intel_cost_usd(
    models_dir: Path,
    market_id: str,
    params: Mapping[str, Any] | None,
) -> float:
    """Intel cost for booking: explicit params win, then estimator cache."""
    if isinstance(params, Mapping):
        for key in ("intel_cost_usd", "cost_usd"):
            if key in params:
                try:
                    value = float(params.get(key))  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    continue
                if math.isfinite(value) and value >= 0.0:
                    return float(value)
    return _cached_pm_ai_cost(models_dir, market_id)


def run_pm_cycle(
    *,
    models_dir: str | Path,
    state: dict[str, Any] | None = None,
    now: datetime | None = None,
    pm_markets: tuple[MarketMeta, ...] | list[MarketMeta] = (),
    pm_blind_estimates: Mapping[str, Mapping[str, Any]] | None = None,
    pm_fetcher: Any | None = None,
    pm_token_ids: Mapping[str, str] | None = None,
    kalshi_tickers: tuple[str, ...] | list[str] = (),
    kalshi_fetcher: Any | None = None,
    kalshi_collector: Any | None = None,
    resolve_outcomes: Mapping[str, int] | None = None,
    pm_equity_usd: float = PM_EQUITY_USD,
    pm_requested_notional_usd: float = PM_REQUESTED_NOTIONAL_USD,
    pm_other_ask: float | None = None,
    pm_monotonicity_pairs: tuple[DominatingPair, ...] | list[DominatingPair] = (),
    pm_receipt: RuleEquivalenceReceipt | None = None,
    pm_t_days: float = PM_ARB_T_DAYS,
    negrisk_partitions: Any | None = None,
    resolution_transport: Any | None = None,
    poll_resolutions: bool = False,
    poll_all_open: bool = False,
    kalshi_markets_meta: Any | None = None,
    pm_rule_auditor: Any | None = None,
) -> dict[str, Any]:
    """Run one Polymarket + Kalshi paper cycle with per-venue isolation."""
    moment = now or _utc_now()
    models = Path(models_dir)
    models.mkdir(parents=True, exist_ok=True)
    runner_state = state if state is not None else load_runner_state(models)
    summary: dict[str, Any] = {
        "venue": "polymarket+kalshi",
        "status": "ok",
        "pm_snapshots": 0,
        "kalshi_snapshots": 0,
        "blind_estimates": 0,
        "positions_opened": 0,
        "scores_recorded": 0,
        "arb_negrisk": 0,
        "arb_cross_venue": 0,
        "arb_monotonicity": 0,
        "arb_simulated_net_pnl_usd": 0.0,
        "learned_kappa": None,
    }
    engine = PolymarketPaperEngine(
        blind_log_path=models / PM_BLIND_LOG_FILENAME,
        scoring_db_path=models / SCORING_DB_FILENAME,
        positions_db_path=models / PM_POSITIONS_DB_FILENAME,
    )
    # SPEC-W7-07f T5.2: demoted polymarket ($0 equity/notional) opens zero
    # new 1B positions; resolutions/scoring below still run. Invalid values
    # fail closed like engine.on_book does (no new positions).
    try:
        _pm_equity_value = float(pm_equity_usd)
        if not math.isfinite(_pm_equity_value) or _pm_equity_value < 0.0:
            _pm_equity_value = 0.0
    except (TypeError, ValueError):
        _pm_equity_value = 0.0
    try:
        _pm_notional_value = float(pm_requested_notional_usd)
        if not math.isfinite(_pm_notional_value) or _pm_notional_value < 0.0:
            _pm_notional_value = 0.0
    except (TypeError, ValueError):
        _pm_notional_value = 0.0
    try:
        try:
            learned_kappa = learn_kappa_from_resolved(
                engine.scoring_ledger.all_scores(), initial_kappa=DEFAULT_KAPPA
            )
        except Exception:  # noqa: BLE001 - kappa falls back to the default
            learned_kappa = float(DEFAULT_KAPPA)
        runner_state["pm"]["learned_kappa"] = float(learned_kappa)
        summary["learned_kappa"] = float(learned_kappa)
        books: dict[str, BookSnapshot] = {}
        decided: set[str] = set()
        resolved_early = set(runner_state["pm"].get("resolved_market_ids") or [])
        # Phase 1: blind estimates are persisted BEFORE any odds are seen.
        # At most one estimate per (market_id, model_version) is ever written;
        # repeat cycles with the same markets reuse the persisted estimate.
        for market in pm_markets:
            if market.market_id in resolved_early:
                continue
            params = (pm_blind_estimates or {}).get(market.market_id)
            if params is None:
                runner_state["pm"]["markets_skipped_no_blind"] += 1
                continue
            desired_model = str(
                params.get("model_or_rule", params.get("model", "venues-runner"))
            )
            existing = engine.blind_estimates_for(market.market_id)
            if any(
                getattr(est, "model_or_rule", None) == desired_model
                for est in existing
            ):
                decided.add(market.market_id)
                continue
            try:
                engine.estimate_blind(
                    market,
                    probability=float(params["probability"]),
                    lower_bound=float(params["lower_bound"]),
                    rationale=str(params.get("rationale", "runner blind estimate")),
                    evidence_event_ids=list(
                        params.get("evidence_event_ids", params.get("evidence", []))
                    ),
                    model_or_rule=desired_model,
                    decided_at=moment - timedelta(hours=1),
                )
            except Exception as exc:  # noqa: BLE001 - per-market isolation
                _venue_error(runner_state, "polymarket", exc)
                continue
            decided.add(market.market_id)
            summary["blind_estimates"] += 1
            runner_state["pm"]["blind_estimates"] += 1
        # Phase 2: fetch books, evaluate pending maker orders strictly
        # trade-through on strictly later snapshots only, then book (once).
        default_fetcher: PolymarketReadOnlyBookFetcher | None = None
        pending_orders = runner_state["pm"].setdefault(
            "pending_maker_orders", {}
        )
        for _resolved_mid in resolved_early:
            pending_orders.pop(_resolved_mid, None)
        for market in pm_markets:
            if market.market_id not in decided:
                continue
            try:
                if pm_fetcher is not None:
                    snapshot = pm_fetcher(market)
                else:
                    if default_fetcher is None:
                        default_fetcher = PolymarketReadOnlyBookFetcher(
                            token_ids=pm_token_ids or {}
                        )
                    snapshot = default_fetcher(market, received_at=moment)
            except Exception as exc:  # noqa: BLE001 - per-market isolation
                _venue_error(runner_state, "polymarket", exc)
                continue
            books[market.market_id] = snapshot
            summary["pm_snapshots"] += 1
            runner_state["pm"]["snapshots"] += 1
            # Maker fill integrity: evaluate only a strictly later book.
            pending = pending_orders.get(market.market_id)
            evaluated = False
            if isinstance(pending, dict):
                posted_ts = _parse_iso_dt(pending.get("posted_snapshot_ts"))
                order_price_raw = pending.get("order_price")
                try:
                    order_price = float(order_price_raw)
                except (TypeError, ValueError):
                    order_price = None
                if (
                    posted_ts is not None
                    and order_price is not None
                    and 0.0 < order_price < 1.0
                    and snapshot.received_at > posted_ts
                ):
                    maker = simulate_maker_fill(
                        order_price=order_price,
                        next_book=snapshot,
                        side="buy",
                    )
                    runner_state["pm"]["maker_fills_checked"] += 1
                    if maker.filled:
                        runner_state["pm"]["maker_fills_trade_through"] += 1
                    pending_orders.pop(market.market_id, None)
                    evaluated = True
                elif (
                    posted_ts is None
                    or order_price is None
                    or not (0.0 < order_price < 1.0)
                ):
                    pending_orders.pop(market.market_id, None)
                    pending = None
            # Post (or refresh after evaluation) a passive order at best bid.
            if evaluated or pending is None or not isinstance(pending, dict):
                passive = _best_bid(snapshot)
                ask_now = _best_ask(snapshot)
                if passive is not None and ask_now is not None and passive < ask_now:
                    pending_orders[market.market_id] = {
                        "market_id": market.market_id,
                        "side": "buy",
                        "order_price": float(passive),
                        "posted_snapshot_ts": _iso(snapshot.received_at),
                    }
            open_market = any(
                position.market_id == market.market_id
                for position in engine.open_positions
            )
            if open_market:
                continue
            if _pm_equity_value <= 0.0 or _pm_notional_value <= 0.0:
                continue
            blind_params = (pm_blind_estimates or {}).get(market.market_id)
            positions = engine.on_book(
                snapshot,
                now=moment,
                equity_usd=pm_equity_usd,
                requested_notional_usd=pm_requested_notional_usd,
                intel_cost_usd=_pm_intel_cost_usd(
                    models, market.market_id, blind_params
                ),
                fee_bps=0.0,
                taker_fee_rate=resolve_pm_category_taker_rate(market.category),
                buffer_bps=25.0,
                kelly_fraction=0.25,
                caps=offensive_position_caps("forecast"),
                kappa=float(learned_kappa),
            )
            summary["positions_opened"] += len(positions)
            runner_state["pm"]["positions_opened"] += len(positions)
        # Phase 3: resolutions for markets with open positions (once each).
        resolved_ids = set(runner_state["pm"].get("resolved_market_ids") or [])
        open_market_ids = {position.market_id for position in engine.open_positions}
        for market_id, outcome in (resolve_outcomes or {}).items():
            if market_id in resolved_ids or market_id not in open_market_ids:
                continue
            try:
                scores = engine.on_resolution(
                    market_id, int(outcome), resolved_at=moment
                )
            except Exception as exc:  # noqa: BLE001 - per-market isolation
                _venue_error(runner_state, "polymarket", exc)
                continue
            resolved_ids.add(market_id)
            summary["scores_recorded"] += len(scores)
            runner_state["pm"]["scores_recorded"] += len(scores)
        # Live Gamma resolution poll: settle finished open bets that are no
        # longer confirmed active-open in this cycle's discovery response.
        if poll_resolutions or resolution_transport is not None:
            active_ids = {market.market_id for market in pm_markets}
            if poll_all_open:
                poll_candidates = sorted(open_market_ids - resolved_ids)
            else:
                poll_candidates = sorted(
                    open_market_ids - resolved_ids - active_ids
                )
            if poll_candidates:
                poll_transport = (
                    resolution_transport
                    if resolution_transport is not None
                    else _default_gamma_transport
                )
                try:
                    polled = poll_resolved_polymarket_positions(
                        poll_candidates, transport=poll_transport
                    )
                except Exception as exc:  # noqa: BLE001 - poll isolation
                    _venue_error(runner_state, "polymarket", exc)
                    polled = {}
                for market_id, (outcome, resolved_at) in polled.items():
                    if market_id in resolved_ids or market_id not in open_market_ids:
                        continue
                    try:
                        scores = engine.on_resolution(
                            market_id,
                            int(outcome),
                            resolved_at=resolved_at or moment,
                        )
                    except Exception as exc:  # noqa: BLE001 - per-market isolation
                        _venue_error(runner_state, "polymarket", exc)
                        continue
                    resolved_ids.add(market_id)
                    summary["scores_recorded"] += len(scores)
                    runner_state["pm"]["scores_recorded"] += len(scores)
        runner_state["pm"]["resolved_market_ids"] = sorted(resolved_ids)
        # Phase 4: Kalshi read-only books (isolated from Polymarket).
        kalshi_books: dict[str, BookSnapshot] = {}
        for ticker in kalshi_tickers:
            try:
                snapshot = _fetch_kalshi_snapshot(
                    kalshi_fetcher=kalshi_fetcher,
                    kalshi_collector=kalshi_collector,
                    ticker=ticker,
                    received_at=moment,
                )
            except ValueError as exc:
                if "no visible depth" in str(exc).lower():
                    kalshi_section = runner_state.get("kalshi")
                    if not isinstance(kalshi_section, dict):
                        kalshi_section = _fresh_state()["kalshi"]
                        runner_state["kalshi"] = kalshi_section
                    try:
                        kalshi_section["empty_books_skipped"] = (
                            int(kalshi_section.get("empty_books_skipped") or 0) + 1
                        )
                    except (TypeError, ValueError):
                        kalshi_section["empty_books_skipped"] = 1
                    continue
                _venue_error(runner_state, "kalshi", exc)
                continue
            except Exception as exc:  # noqa: BLE001 - per-ticker isolation
                _venue_error(runner_state, "kalshi", exc)
                continue
            kalshi_books[ticker] = snapshot
            summary["kalshi_snapshots"] += 1
            runner_state["kalshi"]["snapshots"] += 1
            best_ask = _best_ask(snapshot)
            if best_ask is not None:
                runner_state["kalshi"]["last_best_asks"][ticker] = float(best_ask)
                compute_kalshi_taker_fee_usd(
                    contracts=KALSHI_CONTRACTS, price=float(best_ask)
                )
        runner_state["kalshi"]["cycles"] += 1
        # Phase 5: deterministic arb scans (fail-closed, never raising).
        # NegRisk is scanned ONLY for caller-supplied verified exhaustive
        # partitions; arbitrary fetched books are never treated as a partition.
        for partition in _coerce_negrisk_partitions(
            _enrich_negrisk_partitions(negrisk_partitions, books)
        ):
            legs, exhaustive, complete_closed = partition
            if not exhaustive:
                continue
            try:
                if complete_closed:
                    negrisk = (
                        scan_negrisk_partition(
                            legs, t_days=float(pm_t_days), require_other=False
                        )
                        if len(legs) >= 2
                        else None
                    )
                else:
                    negrisk = (
                        scan_negrisk_partition(legs, t_days=float(pm_t_days))
                        if len(legs) >= 2
                        else None
                    )
            except ValueError:
                negrisk = None
            if negrisk is not None:
                _record_arb_key(
                    runner_state,
                    "negrisk",
                    ",".join(f"{leg.market_id}@{leg.vwap_ask}" for leg in negrisk.legs),
                    net_pnl_usd=float(
                        (negrisk.payoff - negrisk.total_cost) * negrisk.contracts
                    ),
                )
                summary["arb_negrisk"] += 1
        try:
            monotonic = scan_monotonicity_arb(list(pm_monotonicity_pairs))
        except ValueError:
            monotonic = ()
        for opportunity in monotonic:
            pair = opportunity.pair
            _record_arb_key(
                runner_state,
                "monotonicity",
                f"{pair.subset_id}<={pair.superset_id}",
                net_pnl_usd=float(opportunity.margin),
            )
            summary["arb_monotonicity"] += 1

        def _evaluate_cross_pair(
            pm_id: str,
            kalshi_id: str,
            receipt: RuleEquivalenceReceipt,
        ) -> None:
            pm_snapshot = books.get(pm_id)
            kalshi_snapshot = kalshi_books.get(kalshi_id)
            if pm_snapshot is None or kalshi_snapshot is None:
                return
            pm_market = next(
                (m for m in pm_markets if m.market_id == pm_id), None
            )
            category = pm_market.category if pm_market is not None else "economics"
            rate = resolve_pm_category_taker_rate(category)
            # Opposite-side hedged legs only: same-side pairs (YES+YES or
            # NO+NO) are NOT hedges and must never be evaluated.
            pm_yes_ask = _best_ask(pm_snapshot)
            kalshi_yes_bid = _best_bid(kalshi_snapshot)
            pm_yes_bid = _best_bid(pm_snapshot)
            kalshi_yes_ask = _best_ask(kalshi_snapshot)
            directions: list[tuple[str, float | None, float | None]] = []
            if pm_yes_ask is not None and kalshi_yes_bid is not None:
                hedged_b = 1.0 - float(kalshi_yes_bid)
                directions.append(("pmYES+kNO", float(pm_yes_ask), hedged_b))
            if pm_yes_bid is not None and kalshi_yes_ask is not None:
                hedged_a = 1.0 - float(pm_yes_bid)
                directions.append(("pmNO+kYES", hedged_a, float(kalshi_yes_ask)))
            for direction_label, price_a, price_b in directions:
                if price_a is None or price_b is None:
                    continue
                if not (0.0 < float(price_a) < 1.0 and 0.0 < float(price_b) < 1.0):
                    continue
                fee_a = (
                    rate
                    * KALSHI_CONTRACTS
                    * float(price_a)
                    * (1.0 - float(price_a))
                )
                fee_b = compute_kalshi_taker_fee_usd(
                    contracts=KALSHI_CONTRACTS, price=float(price_b)
                )
                try:
                    cross = evaluate_cross_venue_parity(
                        vwap_a=float(price_a),
                        fee_a=float(fee_a),
                        vwap_b=float(price_b),
                        fee_b=float(fee_b),
                        contracts=KALSHI_CONTRACTS,
                        t_days=float(pm_t_days),
                        receipt=receipt,
                        market_a_id=pm_id,
                        market_b_id=kalshi_id,
                    )
                except ValueError:
                    cross = None
                if cross is not None:
                    _record_arb_key(
                        runner_state,
                        "cross_venue",
                        f"{pm_id}~{kalshi_id}:{direction_label}",
                        net_pnl_usd=float(
                            cross.edge * cross.contracts
                        ),
                    )
                    summary["arb_cross_venue"] += 1

        if pm_receipt is not None and books and kalshi_books:
            pm_market_id, _pm_snapshot = next(iter(sorted(books.items())))
            kalshi_ticker, _kalshi_snapshot = next(
                iter(sorted(kalshi_books.items()))
            )
            _evaluate_cross_pair(pm_market_id, kalshi_ticker, pm_receipt)
        # Matched Poly<->Kalshi pairs through the cached rule auditor.
        if pm_rule_auditor is not None and books and kalshi_books:
            meta_items: list[dict[str, Any]] = []
            if kalshi_markets_meta is not None:
                if isinstance(kalshi_markets_meta, Mapping):
                    meta_items = [dict(kalshi_markets_meta)]
                elif isinstance(kalshi_markets_meta, (list, tuple)):
                    meta_items = [
                        dict(item)
                        for item in kalshi_markets_meta
                        if isinstance(item, Mapping)
                    ]
            else:
                meta_items = [
                    {"ticker": ticker} for ticker in sorted(kalshi_books)
                ]
            meta_by_ticker = {
                str(item.get("ticker")): item
                for item in meta_items
                if item.get("ticker")
            }
            market_by_id = {market.market_id: market for market in pm_markets}
            for candidate in match_polymarket_kalshi_candidates(
                pm_markets, meta_items, now=moment
            ):
                pm_id = str(candidate.get("pm_market_id") or "")
                kalshi_id = str(candidate.get("kalshi_ticker") or "")
                if pm_id not in books or kalshi_id not in kalshi_books:
                    continue
                pm_market = market_by_id.get(pm_id)
                kalshi_meta = meta_by_ticker.get(kalshi_id)
                if pm_market is None or kalshi_meta is None:
                    continue
                try:
                    audited_receipt = pm_rule_auditor(pm_market, kalshi_meta)
                except Exception:  # noqa: BLE001 - auditor fails closed
                    audited_receipt = None
                if not isinstance(audited_receipt, RuleEquivalenceReceipt):
                    continue
                _evaluate_cross_pair(pm_id, kalshi_id, audited_receipt)
        arb_section = runner_state["pm"].get("arb")
        if isinstance(arb_section, dict):
            summary["arb_simulated_net_pnl_usd"] = float(
                arb_section.get("simulated_net_pnl_usd") or 0.0
            )
    finally:
        engine.close()
    runner_state["pm"]["cycles"] += 1
    return summary


# ---------------------------------------------------------------------------
# Graduation metrics export (fail closed)
# ---------------------------------------------------------------------------


def _readonly_hl_detail(models_dir: Path) -> dict[str, Any]:
    """Read HL detail aggregates read-only; missing/corrupt yields defaults."""
    detail: dict[str, Any] = {
        "liquidations": 0,
        "closed_2a": 0,
        "closed_2b": 0,
        "pnl_2a": 0.0,
        "pnl_2b": 0.0,
        "mean_pnl_2b": 0.0,
        "max_drawdown_2a": 0.0,
        "max_drawdown_2b": 0.0,
    }
    location = models_dir / HL_DB_FILENAME
    if not location.is_file():
        return detail
    quoted = str(location.resolve()).replace('"', '""')
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(f"file:{quoted}?mode=ro", uri=True, timeout=5.0)
        connection.row_factory = sqlite3.Row
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "hl_positions" in tables:
            row = connection.execute(
                "SELECT COUNT(*) FROM hl_positions "
                "WHERE status='CLOSED' AND exit_reason='liquidation'"
            ).fetchone()
            detail["liquidations"] = int(row[0]) if row is not None else 0
            for sleeve, key in ((SLEEVE_2A, "closed_2a"), (SLEEVE_2B, "closed_2b")):
                row = connection.execute(
                    "SELECT COUNT(*), COALESCE(SUM(net_pnl_usd),0.0) "
                    "FROM hl_positions WHERE sleeve=? AND status='CLOSED'",
                    (sleeve,),
                ).fetchone()
                if row is not None:
                    detail[key] = int(row[0])
            for sleeve, key in ((SLEEVE_2A, "pnl_2a"), (SLEEVE_2B, "pnl_2b")):
                row = connection.execute(
                    "SELECT COALESCE(SUM(net_pnl_usd),0.0) FROM hl_positions "
                    "WHERE sleeve=? AND status='CLOSED'",
                    (sleeve,),
                ).fetchone()
                if row is not None:
                    detail[key] = float(row[0])
            if detail["closed_2b"] > 0:
                detail["mean_pnl_2b"] = float(detail["pnl_2b"]) / detail["closed_2b"]
        if "hl_equity_curve" in tables:
            for sleeve, key in (
                (SLEEVE_2A, "max_drawdown_2a"),
                (SLEEVE_2B, "max_drawdown_2b"),
            ):
                row = connection.execute(
                    "SELECT COALESCE(MAX(drawdown_pct),0.0) FROM hl_equity_curve "
                    "WHERE sleeve=?",
                    (sleeve,),
                ).fetchone()
                if row is not None:
                    detail[key] = float(row[0])
    except sqlite3.Error:
        return {
            "liquidations": 0,
            "closed_2a": 0,
            "closed_2b": 0,
            "pnl_2a": 0.0,
            "pnl_2b": 0.0,
            "mean_pnl_2b": 0.0,
            "max_drawdown_2a": 0.0,
            "max_drawdown_2b": 0.0,
        }
    finally:
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass
    return detail


def _days_observed(state: Mapping[str, Any]) -> float:
    first = state.get("first_cycle_at")
    last = state.get("last_cycle_at")
    if not isinstance(first, str) or not isinstance(last, str):
        return 0.0
    try:
        start = datetime.fromisoformat(first)
        end = datetime.fromisoformat(last)
    except ValueError:
        return 0.0
    seconds = (end - start).total_seconds()
    return max(0.0, seconds) / 86400.0


def _replay_section(document: Any, engine_id: str) -> Mapping[str, Any] | None:
    if not isinstance(document, Mapping):
        return None
    candidates: list[Any] = []
    engines = document.get("engines")
    if isinstance(engines, Mapping):
        candidates.append(engines.get(engine_id))
    candidates.append(document.get(engine_id))
    candidates.append(document.get(f"replay_{engine_id.lower()}"))
    candidates.append(document.get(f"engine_{engine_id.lower()}"))
    reports = document.get("reports")
    if isinstance(reports, (list, tuple)):
        for report in reports:
            if isinstance(report, Mapping) and (
                str(report.get("engine_id", report.get("engine", ""))) == engine_id
            ):
                candidates.append(report)
    for candidate in candidates:
        if isinstance(candidate, Mapping):
            return candidate
    return None


def _replay_fields(section: Mapping[str, Any]) -> dict[str, Any]:
    fields = dict(section)
    nested = section.get("graduation_replay_fields")
    if isinstance(nested, Mapping):
        fields.update(dict(nested))
    return fields


def _replay_is_verified(section: Mapping[str, Any], document: Any) -> bool:
    provenance = section.get(
        "data_provenance",
        document.get("data_provenance") if isinstance(document, Mapping) else None,
    )
    verified = section.get(
        "real_market_verified",
        document.get("real_market_verified") if isinstance(document, Mapping) else None,
    )
    return provenance == "real_market_history" and verified is True


def _finite_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return None
    else:
        # Decimal (accounting balances) and other finite numeric types.
        try:
            number = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
    import math

    return number if math.isfinite(number) else None


_REPLAY_ENGINE_ALIASES: dict[str, str] = {
    "hl_tsmom": "2B",
    "alpaca_catalyst": "3",
}


def _discover_replay_documents(models_dir: Path) -> list[Any]:
    """Auto-discover ``W7-replays-*.json`` under artifacts/research."""
    research_dir = Path(models_dir).parent / "artifacts" / "research"
    documents: list[Any] = []
    if not research_dir.is_dir():
        return documents
    candidates = sorted(research_dir.glob("W7-replays-*.json"))
    base_file = research_dir / "W7-replays.json"
    if base_file.is_file() and base_file not in candidates:
        candidates.append(base_file)
    for candidate in candidates:
        try:
            documents.append(
                json.loads(candidate.read_text(encoding="utf-8"))
            )
        except (OSError, ValueError):
            continue
    return documents


def _merge_discovered_replays(documents: list[Any]) -> dict[str, Any] | None:
    """Merge discovered replay docs; verified real sections always win."""
    merged: dict[str, dict[str, Any]] = {}
    merged_verified: dict[str, bool] = {}
    for document in documents:
        if not isinstance(document, Mapping):
            continue
        engines_value = document.get("engines")
        engine_ids: list[str] = []
        if isinstance(engines_value, Mapping):
            engine_ids.extend(str(key) for key in engines_value)
        for key in ("2B", "3", "hl_tsmom", "alpaca_catalyst"):
            if key in document and key not in engine_ids:
                engine_ids.append(key)
        for engine_id in engine_ids:
            canonical_id = _REPLAY_ENGINE_ALIASES.get(engine_id, engine_id)
            section = _replay_section(document, engine_id)
            if section is None:
                continue
            verified = _replay_is_verified(section, document)
            section_copy = dict(section)
            if (
                "data_provenance" not in section_copy
                and isinstance(document, Mapping)
                and document.get("data_provenance") is not None
            ):
                section_copy["data_provenance"] = document.get("data_provenance")
            if (
                "real_market_verified" not in section_copy
                and isinstance(document, Mapping)
                and document.get("real_market_verified") is not None
            ):
                section_copy["real_market_verified"] = document.get(
                    "real_market_verified"
                )
            if canonical_id not in merged:
                merged[canonical_id] = section_copy
                merged_verified[canonical_id] = verified
            elif verified and not merged_verified[canonical_id]:
                merged[canonical_id] = section_copy
                merged_verified[canonical_id] = True
            # Synthetic fixtures never overwrite a verified section.
    if not merged:
        return None
    return {"engines": merged}


def _engine3_ledger_metrics(
    ledger_path: str | Path | None,
    *,
    now: datetime,
) -> tuple[int, float | None, float]:
    """Real Engine 3 metrics from the Alpaca paper ledger (read-only).

    Returns ``(live_paper_round_trips, slippage_bps, net_pnl_usd)``,
    failing closed to ``(0, None, 0.0)`` when no valid ledger exists.
    """
    if ledger_path is None:
        return (0, None, 0.0)
    location = Path(ledger_path)
    if not location.is_file():
        return (0, None, 0.0)
    try:
        from src.accounting import AccountingLedger
    except Exception:  # noqa: BLE001 - missing module fails closed
        return (0, None, 0.0)
    ledger: Any = None
    try:
        ledger = AccountingLedger.open_readonly(location)
        evidence = ledger.trading_evidence(now=now)
        try:
            slippage = evidence.slippage_bps_p95
        except AttributeError:
            slippage = None
        try:
            pnl_value = float(evidence.trading_pnl)
        except (TypeError, ValueError, AttributeError):
            pnl_value = 0.0
        if not math.isfinite(pnl_value):
            pnl_value = 0.0
        round_trips = 0
        try:
            replay = ledger._replay()
            balances = replay.get("balances", {}) if isinstance(replay, dict) else {}
            carry_symbol = str(balances.get("carry_symbol") or "")
            rows = ledger._load_transactions()
            for row in rows:
                try:
                    activity_type = row["activity_type"]
                    side_value = row["side"]
                    symbol_value = row["canonical_symbol"] or ""
                except (KeyError, IndexError, TypeError):
                    continue
                if activity_type != "FILL" or side_value != "sell":
                    continue
                if carry_symbol and symbol_value == carry_symbol:
                    continue
                round_trips += 1
        except Exception:  # noqa: BLE001 - round trips stay fail-closed
            round_trips = 0
        slippage_value: float | None = None
        if slippage is not None:
            try:
                candidate = float(slippage)
            except (TypeError, ValueError):
                candidate = None
            if candidate is not None and math.isfinite(candidate):
                slippage_value = candidate
        return (int(round_trips), slippage_value, float(pnl_value))
    except Exception:  # noqa: BLE001 - corrupt/missing ledger fails closed
        return (0, None, 0.0)
    finally:
        if ledger is not None:
            try:
                ledger.close()
            except Exception:  # noqa: BLE001 - close is best-effort
                pass


def export_graduation_inputs(
    *,
    models_dir: str | Path,
    replays_json: str | Path | None = None,
    state: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Export honest graduation metrics from the real paper ledgers.

    Missing or incomplete evidence exports ``0`` / ``None`` / ``False`` so
    the graduation gate stays on ``CONTINUE_PAPER``.  A replay document is
    only propagated when it carries ``data_provenance ==
    "real_market_history"`` and ``real_market_verified is True``; anything
    else is recorded as an explicit rejection note.
    """
    moment = now or _utc_now()
    models = Path(models_dir)
    models.mkdir(parents=True, exist_ok=True)
    runner_state = state if state is not None else load_runner_state(models)
    scorecard = build_scorecard(models)
    by_key = {ledger.key: ledger for ledger in scorecard.ledgers}
    notes: list[str] = []

    scoring = by_key.get("scoring")
    scores_count = int(scoring.extra.get("scores_count", 0)) if scoring is not None else 0
    scores_pnl = float(scoring.extra.get("scores_sum_pnl", 0.0)) if scoring is not None else 0.0
    bss_value = (
        _finite_or_none(scoring.extra.get("scores_avg_brier_skill"))
        if scoring is not None and scores_count > 0
        else None
    )

    days_observed = _days_observed(runner_state)
    hl_section = runner_state.get("hl") if isinstance(runner_state.get("hl"), dict) else {}
    hourly_ticks = int(hl_section.get("funding_points", 0) or 0)
    pm_section = runner_state.get("pm") if isinstance(runner_state.get("pm"), dict) else {}
    arb_section = pm_section.get("arb") if isinstance(pm_section.get("arb"), dict) else {}
    verified_opportunities = int(arb_section.get("verified_total", 0) or 0)
    maker_checked = int(pm_section.get("maker_fills_checked", 0) or 0)
    maker_through = int(pm_section.get("maker_fills_trade_through", 0) or 0)
    fill_integrity = (maker_through / maker_checked) if maker_checked > 0 else None
    unrecovered = int(pm_section.get("unrecovered_leg_failures", 0) or 0)

    # SPEC-W7-07f T5.2: routed capital allocation (state first, else compute).
    _capital_allocation: Any = runner_state.get("capital_allocation")
    if not isinstance(_capital_allocation, Mapping):
        _capital_allocation = resolve_venue_capital_allocation(
            models_dir=models, state=runner_state, now=moment
        )
    hl_detail = _readonly_hl_detail(models)
    capital_2a = HL_CAPITAL_USD / 2.0
    try:
        _allocs_for_2a = _capital_allocation.get("allocations_usd") if isinstance(_capital_allocation, Mapping) else None
        _routed_carry = _finite_or_none(_allocs_for_2a.get("hl_carry")) if isinstance(_allocs_for_2a, Mapping) else None
        if _routed_carry is not None and _routed_carry > 0.0:
            capital_2a = float(_routed_carry)
    except Exception:  # noqa: BLE001 -- keep legacy fallback on corrupt snapshot
        capital_2a = HL_CAPITAL_USD / 2.0
    open_carry = hl_section.get("open_carry_by_coin")
    accrued_open_net = 0.0
    if isinstance(open_carry, Mapping):
        for record in open_carry.values():
            if isinstance(record, Mapping):
                accrued_open_net += _open_carry_accrued_net(record)
    total_carry_net = float(hl_detail["pnl_2a"]) + accrued_open_net
    if days_observed > 0:
        annualized_yield = total_carry_net / capital_2a * (365.0 / days_observed)
    else:
        annualized_yield = 0.0

    replay_document: Any = None
    if replays_json is not None:
        replay_path = Path(replays_json)
        if replay_path.is_file():
            try:
                replay_document = json.loads(replay_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                notes.append(f"replays_json unreadable; replay metrics withheld: {exc}")
                replay_document = None
        else:
            notes.append("replays_json missing; replay metrics withheld")
    else:
        discovered = _discover_replay_documents(models)
        if discovered:
            replay_document = _merge_discovered_replays(discovered)

    account_paper = by_key.get("account_ledger_paper")
    engine3_round_trips, engine3_slippage, engine3_pnl = _engine3_ledger_metrics(
        account_paper.path if account_paper is not None else None,
        now=moment,
    )
    try:
        simulated_arb_pnl = float(arb_section.get("simulated_net_pnl_usd") or 0.0)
    except (TypeError, ValueError):
        simulated_arb_pnl = 0.0
    if not math.isfinite(simulated_arb_pnl):
        simulated_arb_pnl = 0.0

    def replay_values(engine_id: str) -> tuple[float | None, bool, int]:
        """Return (replay_ci_low, replay_completed, replay_events), fail-closed."""
        if replay_document is None:
            return None, False, 0
        section = _replay_section(replay_document, engine_id)
        if section is None:
            notes.append(f"replay for engine {engine_id} not found; replay metrics withheld")
            return None, False, 0
        if not _replay_is_verified(section, replay_document):
            notes.append(
                f"replay for engine {engine_id} rejected "
                "(requires data_provenance=real_market_history and "
                "real_market_verified=true); replay metrics withheld"
            )
            return None, False, 0
        fields = _replay_fields(section)
        ci_low = _finite_or_none(fields.get("replay_ci_low"))
        completed = fields.get("replay_completed") is True
        events_raw = _finite_or_none(fields.get("replay_events"))
        events = int(events_raw) if events_raw is not None else 0
        return ci_low, completed, events

    replay_2b_ci, replay_2b_completed, _replay_2b_events = replay_values("2B")
    replay_3_ci, _replay_3_completed, replay_3_events = replay_values("3")

    if runner_state.get("last_cycle_mode") == "dry_run_fixtures":
        notes.append(
            "dry_run_fixtures: paper rows are deterministic smoke-fixture "
            "observations, not market proof; graduation also requires verified "
            "real-market replay evidence."
        )

    engines: dict[str, Any] = {
        "1A": {
            "verified_opportunities": verified_opportunities,
            "days_observed": days_observed,
            "unrecovered_leg_failures": unrecovered,
            "fill_integrity": fill_integrity,
            "net_pnl_usd": float(simulated_arb_pnl),
        },
        "1B": {
            "resolved_contracts": scores_count,
            "bss": bss_value,
            "net_pnl_usd": scores_pnl,
        },
        "2A": {
            "days_observed": days_observed,
            "hourly_ticks": hourly_ticks,
            "net_annualized_yield": annualized_yield,
            "liquidations": int(hl_detail["liquidations"]),
            "max_drawdown": float(hl_detail["max_drawdown_2a"]),
        },
        "2B": {
            "replay_ci_low": replay_2b_ci,
            "replay_completed": replay_2b_completed,
            "live_paper_round_trips": int(hl_detail["closed_2b"]),
            "net_expectancy": float(hl_detail["mean_pnl_2b"]),
            "max_drawdown": float(hl_detail["max_drawdown_2b"]),
        },
        "3": {
            "replay_events": int(replay_3_events),
            "replay_ci_low": replay_3_ci,
            "live_paper_round_trips": int(engine3_round_trips),
            "days_observed": days_observed,
            "slippage_bps": engine3_slippage,
            "net_pnl_usd": float(engine3_pnl),
        },
    }
    document: dict[str, Any] = {
        "engines": engines,
        "generated_at": _iso(moment),
        "notes": notes,
        "capital_allocation": dict(_capital_allocation) if isinstance(_capital_allocation, Mapping) else _capital_allocation,
        "source": {
            "venues_runner_state": RUNNER_STATE_FILENAME,
            "scorecard_sha256": scorecard.scorecard_sha256,
            "replays_json": str(replays_json) if replays_json is not None else None,
        },
    }
    _atomic_write_json(models / GRADUATION_FILENAME, document)
    return document


# ---------------------------------------------------------------------------
# Dry-run fixtures (zero network calls, deterministic smoke data)
# ---------------------------------------------------------------------------


class _FixtureHlCollector:
    """Deterministic offline Hyperliquid collector for smoke verification."""

    def __init__(self, now: datetime) -> None:
        self._now = now

    def fetch_snapshots(
        self, symbols: tuple[str, ...] = ("BTC", "ETH", "SOL", "HYPE")
    ) -> tuple[HlMarketSnapshot, ...]:
        snapshots: list[HlMarketSnapshot] = []
        for index, symbol in enumerate(symbols):
            book = BookSnapshot(
                venue="hyperliquid",
                market_id=symbol,
                exchange_ts=self._now,
                received_at=self._now,
                bids=((99.0, 1000.0),),
                asks=((101.0, 1000.0),),
                checksum=f"fixture:{symbol}",
                raw_hash=f"fixture:{symbol}",
            )
            snapshots.append(
                HlMarketSnapshot(
                    symbol=symbol,
                    exchange_ts=self._now,
                    received_at=self._now,
                    clock_skew_seconds=0.0,
                    clock_skew_flagged=False,
                    mark_price=100.0 + index,
                    mid_price=100.0,
                    bid=99.0,
                    ask=101.0,
                    funding_hourly=0.25 / 8760.0,
                    funding_apr=0.25,
                    open_interest=100000.0,
                    book=book,
                )
            )
        return tuple(snapshots)

    def fetch_spot_market_prices(self) -> dict[str, float]:
        """Distinct fixture spot prices (never equal to the perp mark)."""
        prices: dict[str, float] = {}
        for index, symbol in enumerate(("BTC", "ETH", "SOL", "HYPE")):
            prices[symbol] = 99.5 + float(index) * 0.75
        return prices

    def fetch_funding_history(
        self, coin: str, start_ms: int, end_ms: int
    ) -> tuple[FundingHistoryPoint, ...]:
        return tuple(
            FundingHistoryPoint(
                coin=coin,
                time_ms=end_ms - (79 - index) * 3_600_000,
                funding_rate=0.25 / 8760.0,
            )
            for index in range(80)
        )


class _FixturePmFetcher:
    def __init__(self, now: datetime) -> None:
        self._now = now
        self._books = {
            "fixture-m1": (((0.35, 1000.0),), ((0.40, 1000.0),)),
            "fixture-m2": (((0.25, 1000.0),), ((0.30, 1000.0),)),
        }

    def __call__(self, market: MarketMeta) -> BookSnapshot:
        bids, asks = self._books[market.market_id]
        return BookSnapshot(
            venue="polymarket",
            market_id=market.market_id,
            exchange_ts=self._now,
            received_at=self._now,
            bids=bids,
            asks=asks,
            checksum=f"fixture:{market.market_id}",
            raw_hash=f"fixture:{market.market_id}",
        )


class _FixtureKalshiCollector:
    def __init__(self, now: datetime) -> None:
        self._now = now

    def fetch_orderbook_snapshot(
        self, ticker: str, *, received_at: datetime
    ) -> BookSnapshot:
        return BookSnapshot(
            venue="kalshi",
            market_id=ticker,
            exchange_ts=self._now,
            received_at=received_at,
            bids=((0.40, 500.0),),
            asks=((0.45, 500.0),),
            checksum=f"fixture:{ticker}",
            raw_hash=f"fixture:{ticker}",
        )


def _fixture_tsmom_contexts() -> dict[str, dict[str, Any]]:
    contexts: dict[str, dict[str, Any]] = {}
    for index, coin in enumerate(DEFAULT_COINS):
        base = 100.0 + index
        bars = [
            {
                "high": close + 0.5,
                "low": close - 0.5,
                "close": close,
            }
            for close in (base, base + 0.2, base + 0.5, base + 1.0, base + 1.5)
        ]
        contexts[coin] = {
            "spread_bps": 2.0,
            "atr_bps": 50.0,
            "r_20": 0.06,
            "r_60": 0.09,
            "sigma_ann": 0.45,
            "bars": bars,
        }
    return contexts


def _fixture_pm_inputs(now: datetime) -> dict[str, Any]:
    markets = (
        MarketMeta(
            market_id="fixture-m1",
            question="Fixture market 1?",
            resolution_rules="YES if the fixture resolves yes.",
            close_time=_FIXTURE_CLOSE_TIME,
            cluster_id="fixture-cluster",
            yes_token_id="yes-fixture-1",
            no_token_id="no-fixture-1",
            category="economics",
        ),
        MarketMeta(
            market_id="fixture-m2",
            question="Fixture market 2?",
            resolution_rules="YES if the fixture resolves yes.",
            close_time=_FIXTURE_CLOSE_TIME,
            cluster_id="fixture-cluster",
            yes_token_id="yes-fixture-2",
            no_token_id="no-fixture-2",
            category="economics",
        ),
    )
    blind = {
        "fixture-m1": {
            "probability": 0.90,
            "lower_bound": 0.80,
            "rationale": "fixture blind estimate",
            "evidence_event_ids": ["fixture-e1"],
            "model_or_rule": "fixture-model",
        },
        "fixture-m2": {
            "probability": 0.85,
            "lower_bound": 0.75,
            "rationale": "fixture blind estimate",
            "evidence_event_ids": ["fixture-e2"],
            "model_or_rule": "fixture-model",
        },
    }
    pairs = (
        DominatingPair(
            subset_id="fixture-m2",
            superset_id="fixture-m1",
            subset_outcomes=frozenset({"a"}),
            superset_outcomes=frozenset({"a", "b"}),
            ask_superset=0.40,
            ask_not_subset=0.10,
            fees_per_contract=0.0,
            delta_leg=0.01,
        ),
    )
    receipt = RuleEquivalenceReceipt(
        market_a_id="fixture-m1",
        market_b_id="FIXTURE-K1",
        source_a="fixture-source",
        source_b="fixture-source",
        deadline_a="fixture-deadline",
        deadline_b="fixture-deadline",
        threshold_a="fixture-threshold",
        threshold_b="fixture-threshold",
        auditor_match=False,
        resolution_equivalence="same",
    )
    return {
        "pm_markets": markets,
        "pm_blind_estimates": blind,
        "pm_fetcher": _FixturePmFetcher(now),
        "kalshi_tickers": ("FIXTURE-K1",),
        "kalshi_collector": _FixtureKalshiCollector(now),
        "resolve_outcomes": {"fixture-m1": 1},
        "pm_other_ask": 0.10,
        "pm_monotonicity_pairs": pairs,
        "pm_receipt": receipt,
        "negrisk_partitions": (
            {
                "legs": (
                    {"market_id": "fixture-m1", "vwap_ask": 0.40},
                    {"market_id": "fixture-m2", "vwap_ask": 0.30},
                    {"market_id": "Other", "vwap_ask": 0.10, "is_other": True},
                ),
                "is_exhaustive": True,
            },
        ),
        "tsmom_contexts": _fixture_tsmom_contexts(),
    }


# ---------------------------------------------------------------------------
# Orchestration + CLI
# ---------------------------------------------------------------------------


def _load_recent_live_headlines(
    news_jsonl_path: Path,
    *,
    now: datetime,
    max_age_hours: float = 48.0,
    max_items: int = 80,
) -> list[dict[str, str]]:
    """Read recent live headlines from news.jsonl for blind Polymarket context (SPEC-W7-06l)."""
    if not news_jsonl_path.exists():
        return []
    try:
        if news_jsonl_path.stat().st_size <= 0:
            return []
        lines = news_jsonl_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    max_age_s = float(max_age_hours) * 3600.0
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in reversed(lines):
        raw = line.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        title = str(rec.get("title") or "").strip()
        ts_raw = rec.get("available_at") or rec.get("timestamp")
        if not title or not isinstance(ts_raw, str):
            continue
        try:
            dt = datetime.fromisoformat(ts_raw.strip().replace("Z", "+00:00")).astimezone(timezone.utc)
        except ValueError:
            continue
        age_s = (now - dt).total_seconds()
        if age_s < -60.0 or age_s > max_age_s:
            continue
        key = title.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "timestamp": dt.isoformat(),
                "source": str(rec.get("source") or "live_news"),
                "title": title[:200],
            }
        )
        if len(out) >= max_items:
            break
    return out


def build_live_pm_blind_estimator(
    *,
    models_dir: Path,
    now: datetime,
    news_jsonl_path: Path | None = None,
    openrouter_client: Any | None = None,
) -> Callable[[MarketMeta], tuple[float, float, str]] | None:
    """Optional live AI + live-news Polymarket blind estimator (SPEC-W7-06l).

    Activated only when ``FINANCEBOT_PM_LLM_ENABLED=true``. Uses cached
    per-market blind estimates in ``models/pm_ai_estimates_cache.json`` so each
    market is forecasted at most once, feeding ONLY sanitized market metadata
    plus relevant live headlines (zero odds ever passed).
    """
    flag = os.environ.get("FINANCEBOT_PM_LLM_ENABLED", "").strip().lower()
    if flag not in {"1", "true", "yes"}:
        return None

    import re as _re
    from decimal import Decimal as _Decimal

    import config
    from src.llm.client import OpenRouterClient
    from src.llm.ledger import BudgetLedger, estimate_max_cost_usd
    from src.llm.models import ChatRequest
    from src.llm.router import _default_catalog

    default_fs = Path(getattr(config, "FEATURE_STORE_PATH", "data/feature_store"))
    news_path = news_jsonl_path or (default_fs / "live_headlines.jsonl")
    if news_jsonl_path is None and not news_path.exists():
        news_path = default_fs / "news.jsonl"
    headlines = _load_recent_live_headlines(news_path, now=now)
    cache_path = models_dir / "pm_ai_estimates_cache.json"
    cache: dict[str, dict[str, Any]] = {}
    if cache_path.exists():
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cache = loaded
        except (OSError, ValueError):
            cache = {}

    catalog = _default_catalog()
    model_id = "meta/muse-ember"
    spec = catalog[model_id]
    ledger_path = models_dir / "llm_budget_ledger.db"
    client = openrouter_client if openrouter_client is not None else OpenRouterClient()
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["probability", "lower_bound", "rationale"],
        "properties": {
            "probability": {"type": "number", "minimum": 0.01, "maximum": 0.99},
            "lower_bound": {"type": "number", "minimum": 0.01, "maximum": 0.99},
            "rationale": {"type": "string", "minLength": 1, "maxLength": 300},
        },
    }
    resp_fmt = {
        "type": "json_schema",
        "json_schema": {"name": "pm_live_blind", "strict": True, "schema": schema},
    }

    def _estimate(market: MarketMeta) -> tuple[float, float, str]:
        cached = cache.get(market.market_id)
        if isinstance(cached, dict) and isinstance(cached.get("probability"), (int, float)):
            return (
                float(cached["probability"]),
                float(cached.get("half_width", 0.08)),
                str(cached.get("model", f"{model_id}+live_news")),
            )

        q_tokens = {
            t.lower()
            for t in _re.findall(r"[A-Za-z][A-Za-z0-9]{2,}", market.question)
            if len(t) >= 3
        }
        matched_hl = [
            h for h in headlines
            if any(tok in h["title"].lower() for tok in q_tokens)
        ][:5]
        if not matched_hl:
            matched_hl = [h for h in headlines if h["source"].startswith("gdelt")][:3]

        news_block = "\n".join(
            f"- [{h['timestamp']} {h['source']}] {h['title']}" for h in matched_hl
        ) or "None matching."
        messages = (
            {
                "role": "system",
                "content": (
                    "You are a calibrated forecaster estimating a binary YES/NO event "
                    "BLIND (no market odds). Return ONLY JSON with probability (0.01..0.99), "
                    "lower_bound (0.01..probability), and concise rationale."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"As of (UTC): {now.isoformat()}\n"
                    f"Question: {market.question}\n"
                    f"Resolution rules: {market.resolution_rules[:1200]}\n"
                    f"Recent live headlines:\n{news_block}"
                ),
            },
        )
        try:
            ledger = BudgetLedger(ledger_path, daily_limit_usd=config.LLM_DAILY_BUDGET_USD)
            est_max = estimate_max_cost_usd(messages, 1024, spec)
            resv = ledger.reserve(
                role="pm_forecaster",
                provider="openrouter",
                model_id=model_id,
                max_cost_usd=est_max,
                call_id=f"pm-live-{market.market_id}-{int(now.timestamp())}",
            )
            try:
                req = ChatRequest(
                    model_id=model_id,
                    messages=messages,
                    max_tokens=1024,
                    temperature=0.0,
                    response_format=resp_fmt,
                    json_schema=schema,
                    logprobs=False,
                    cache_control=(0,),
                    idempotency_key=f"pm-live-{market.market_id}",
                    reasoning_effort="low",
                    timeout_seconds=45.0,
                )
                resp = client.chat(req, allowed_model_aliases=spec.canonical_aliases)
                reconciled = ledger.reconcile(resv, usage=resp.usage, model=spec)
                try:
                    real_cost_usd = float(reconciled.cost_usd)
                except (TypeError, ValueError, AttributeError):
                    real_cost_usd = 0.0
                if not math.isfinite(real_cost_usd) or real_cost_usd < 0.0:
                    real_cost_usd = 0.0
                parsed = json.loads(resp.content)
                prob = min(0.99, max(0.01, float(parsed["probability"])))
                lb = min(prob, max(0.01, float(parsed.get("lower_bound", prob - 0.08))))
                half_width = max(0.02, round(prob - lb, 4))
                tag = f"{model_id}+live_news({len(matched_hl)})"
                cache[market.market_id] = {
                    "probability": prob,
                    "half_width": half_width,
                    "model": tag,
                    "ts": now.isoformat(),
                    "cost_usd": real_cost_usd,
                    "intel_cost_usd": real_cost_usd,
                }
                _atomic_write_json(cache_path, cache)
                return (prob, half_width, tag)
            except Exception:
                ledger.release(resv, reason="pm_live_error")
                raise
        except Exception as exc:  # noqa: BLE001
            print(
                f"[pm_live_ai] warning market={market.market_id} "
                f"{type(exc).__name__}: {exc}; degrading to blind_prior_v1",
                file=sys.stderr,
            )
            return (BLIND_PRIOR_PROBABILITY, BLIND_PRIOR_HALF_WIDTH, BLIND_PRIOR_MODEL)

    return _estimate


def build_live_pm_rule_auditor(
    *,
    models_dir: str | Path,
    now: datetime | None = None,
    cache_path: str | Path | None = None,
    llm_caller: Any | None = None,
    openrouter_client: Any | None = None,
) -> Callable[[Any, Any], Any] | None:
    """Cached Polymarket<->Kalshi rule auditor (SPEC-W7-07e).

    Returns a callable ``audit(pm_market, kalshi_meta)`` producing a
    scanner :class:`RuleEquivalenceReceipt` or ``None`` (fail closed).
    Verdicts persist in ``models/pm_rule_auditor_cache.json`` so each
    ``(pm_id, kalshi_ticker)`` pair is audited at most once across
    cycles.  ``llm_caller`` may be injected offline with shape
    ``(rendered_prompt) -> raw_text``; without it, the live path uses the
    shared LLM client/budget ledger only when
    ``FINANCEBOT_PM_LLM_ENABLED=true``.
    """

    from src.llm.prompts import (
        build_pm_rule_auditor_prompt,
        validate_rule_equivalence_receipt,
    )

    models = Path(models_dir)
    models.mkdir(parents=True, exist_ok=True)
    moment = now or _utc_now()
    location = Path(cache_path) if cache_path is not None else models / "pm_rule_auditor_cache.json"
    cache: dict[str, dict[str, Any]] = {}
    if location.exists():
        try:
            loaded = json.loads(location.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cache = {
                    str(key): dict(value)
                    for key, value in loaded.items()
                    if isinstance(value, dict)
                }
        except (OSError, ValueError):
            cache = {}

    def _pm_fields(pm_market: Any) -> tuple[str, str, str, str]:
        if isinstance(pm_market, Mapping):
            market_id = _first_id(pm_market, ("market_id", "id")) or ""
            question = _first_str(pm_market, ("question", "title")) or ""
            rules = (
                _first_str(
                    pm_market,
                    ("resolution_rules", "description", "rules", "rules_primary"),
                )
                or question
            )
            close_value = pm_market.get("close_time", pm_market.get("closeTime"))
            deadline = (
                close_value.isoformat()
                if isinstance(close_value, datetime)
                else str(close_value or "")
            )
        else:
            market_id = str(getattr(pm_market, "market_id", "") or "")
            question = str(getattr(pm_market, "question", "") or "")
            rules = str(getattr(pm_market, "resolution_rules", "") or question)
            close_value = getattr(pm_market, "close_time", None)
            deadline = (
                close_value.isoformat()
                if isinstance(close_value, datetime)
                else str(close_value or "")
            )
        return market_id, question, rules, deadline

    def _kalshi_fields(kalshi_meta: Any) -> tuple[str, str, str, str]:
        if isinstance(kalshi_meta, Mapping):
            ticker = _first_str(kalshi_meta, ("ticker",)) or ""
            title = _first_str(kalshi_meta, ("title", "rules_primary")) or ""
            rules = (
                _first_str(kalshi_meta, ("rules_primary", "rules", "title"))
                or title
            )
            close_value = kalshi_meta.get("close_time", kalshi_meta.get("closeTime"))
            deadline = (
                close_value.isoformat()
                if isinstance(close_value, datetime)
                else str(close_value or "")
            )
        else:
            ticker = str(kalshi_meta or "")
            title = ticker
            rules = ticker
            deadline = ""
        return ticker, title, rules, deadline

    def _receipt_from_verdict(
        verdict: Mapping[str, Any],
        pm_id: str,
        kalshi_id: str,
        pm_rules: str,
        kalshi_rules: str,
        pm_deadline: str,
        kalshi_deadline: str,
    ) -> RuleEquivalenceReceipt | None:
        try:
            return RuleEquivalenceReceipt.from_auditor_output(
                dict(verdict),
                market_a_id=pm_id,
                market_b_id=kalshi_id,
                source_a=pm_rules,
                source_b=kalshi_rules,
                deadline_a=pm_deadline or pm_rules,
                deadline_b=kalshi_deadline or kalshi_rules,
                threshold_a=pm_rules,
                threshold_b=kalshi_rules,
            )
        except (TypeError, ValueError):
            return None

    def _audit(pm_market: Any, kalshi_meta: Any) -> RuleEquivalenceReceipt | None:
        pm_id, _pm_question, pm_rules, pm_deadline = _pm_fields(pm_market)
        kalshi_id, _kalshi_title, kalshi_rules, kalshi_deadline = _kalshi_fields(
            kalshi_meta
        )
        if not pm_id or not kalshi_id or not pm_rules or not kalshi_rules:
            return None
        key = f"{pm_id}|{kalshi_id}"
        cached = cache.get(key)
        if isinstance(cached, dict) and cached:
            return _receipt_from_verdict(
                cached, pm_id, kalshi_id, pm_rules, kalshi_rules,
                pm_deadline, kalshi_deadline,
            )
        try:
            rendered = build_pm_rule_auditor_prompt(
                pm_rules, kalshi_rules, as_of=moment
            )
        except (TypeError, ValueError):
            return None
        raw_text: Any = None
        try:
            if llm_caller is not None:
                raw_text = llm_caller(rendered)
            else:
                flag = os.environ.get("FINANCEBOT_PM_LLM_ENABLED", "").strip().lower()
                if flag not in {"1", "true", "yes"}:
                    return None
                import config
                from src.llm.client import OpenRouterClient
                from src.llm.ledger import BudgetLedger, estimate_max_cost_usd
                from src.llm.models import ChatRequest
                from src.llm.router import _default_catalog

                catalog = _default_catalog()
                model_id = "meta/muse-ember"
                spec = catalog[model_id]
                ledger = BudgetLedger(
                    models / "llm_budget_ledger.db",
                    daily_limit_usd=config.LLM_DAILY_BUDGET_USD,
                )
                messages = list(rendered.messages)
                est_max = estimate_max_cost_usd(messages, 1024, spec)
                resv = ledger.reserve(
                    role="pm_rule_auditor",
                    provider="openrouter",
                    model_id=model_id,
                    max_cost_usd=est_max,
                    call_id=f"pm-audit-{pm_id}-{kalshi_id}-{int(moment.timestamp())}",
                )
                try:
                    client = (
                        openrouter_client
                        if openrouter_client is not None
                        else OpenRouterClient()
                    )
                    req = ChatRequest(
                        model_id=model_id,
                        messages=messages,
                        max_tokens=1024,
                        temperature=0.0,
                        response_format=rendered.response_format,
                        json_schema=rendered.json_schema,
                        logprobs=False,
                        cache_control=(0,),
                        idempotency_key=f"pm-audit-{pm_id}-{kalshi_id}",
                        reasoning_effort="low",
                        timeout_seconds=45.0,
                    )
                    resp = client.chat(req, allowed_model_aliases=spec.canonical_aliases)
                    ledger.reconcile(resv, usage=resp.usage, model=spec)
                    raw_text = resp.content
                except Exception:
                    try:
                        ledger.release(resv, reason="pm_audit_error")
                    except Exception:  # noqa: BLE001 - fail closed
                        pass
                    return None
        except Exception:  # noqa: BLE001 - budget/API failure fails closed
            return None
        try:
            verdict = validate_rule_equivalence_receipt(str(raw_text))
        except Exception:  # noqa: BLE001 - schema failure fails closed
            return None
        cache[key] = dict(verdict)
        try:
            _atomic_write_json(location, cache)
        except OSError:
            return None
        return _receipt_from_verdict(
            verdict, pm_id, kalshi_id, pm_rules, kalshi_rules,
            pm_deadline, kalshi_deadline,
        )

    return _audit


def run_once(
    *,
    models_dir: str | Path,
    replays_json: str | Path | None = None,
    dry_run_fixtures: bool = False,
    now: datetime | None = None,
    hl_collector: Any | None = None,
    pm_fetcher: Any | None = None,
    pm_markets: Any | None = None,
    pm_blind_estimates: Any | None = None,
    pm_token_ids: Any | None = None,
    kalshi_collector: Any | None = None,
    kalshi_fetcher: Any | None = None,
    kalshi_tickers: Any | None = None,
    resolve_outcomes: Any | None = None,
    tsmom_contexts: Any | None = None,
    pm_other_ask: Any | None = None,
    pm_monotonicity_pairs: Any | None = None,
    pm_receipt: Any | None = None,
    negrisk_partitions: Any | None = None,
    max_pm_markets: int = DEFAULT_MAX_PM_MARKETS,
    max_kalshi_markets: int = DEFAULT_MAX_KALSHI_MARKETS,
    disable_discovery: bool = False,
    gamma_transport: Any | None = None,
    kalshi_markets_transport: Any | None = None,
    blind_estimator: Any | None = None,
    resolution_transport: Any | None = None,
    kalshi_markets_meta: Any | None = None,
    pm_rule_auditor: Any | None = None,
    hl_min_oi_usd: float | None = None,
    equity_usd: Any = None,
    router_g_hat_28d: Mapping[str, Any] | None = None,
    router_drawdowns: Mapping[str, Any] | None = None,
    router_capacities: Mapping[str, Any] | None = None,
    regime_throttle: float = 1.0,
    alpaca_graduated: bool = False,
    **_run_extra: Any,
) -> dict[str, Any]:
    """Run one HL cycle, one PM/Kalshi cycle, then export graduation inputs."""
    moment = now or _utc_now()
    models = Path(models_dir)
    models.mkdir(parents=True, exist_ok=True)
    max_pm_markets = resolve_max_pm_markets(max_pm_markets)
    max_kalshi_markets = resolve_max_kalshi_markets(max_kalshi_markets)
    fixture_inputs: dict[str, Any] = {}
    if dry_run_fixtures:
        fixture_inputs = _fixture_pm_inputs(moment)
    # SPEC-W7-06d: live discovery aliases.
    if gamma_transport is None:
        gamma_transport = _run_extra.get("pm_discovery_transport", _run_extra.get("pm_gamma_transport"))
    if kalshi_markets_transport is None:
        kalshi_markets_transport = _run_extra.get("kalshi_discovery_transport")
    if blind_estimator is None and "blind_estimator" in _run_extra:
        blind_estimator = _run_extra.get("blind_estimator")
    if resolution_transport is None:
        resolution_transport = _run_extra.get("resolution_transport")
    if kalshi_markets_meta is None:
        kalshi_markets_meta = _run_extra.get("kalshi_markets_meta", _run_extra.get("kalshi_markets"))
    if pm_rule_auditor is None:
        pm_rule_auditor = _run_extra.get("pm_rule_auditor", _run_extra.get("rule_auditor"))

    def pick(name: str, explicit: Any) -> Any:
        return explicit if explicit is not None else fixture_inputs.get(name)

    state = load_runner_state(models)
    if state.get("first_cycle_at") is None:
        state["first_cycle_at"] = _iso(moment)
    state["last_cycle_at"] = _iso(moment)
    state["last_cycle_mode"] = "dry_run_fixtures" if dry_run_fixtures else "live"
    # SPEC-W7-06i: reset per-cycle venue error counters at the start of every
    # cycle so operators and the dashboard can distinguish live cycle errors
    # from historical lifetime counts.
    state["last_cycle_venue_errors"] = {
        "hyperliquid": 0,
        "polymarket": 0,
        "kalshi": 0,
    }

    # SPEC-W7-07f T5.2: live capital router before any venue cycle, so
    # invalid explicit/env equity fails closed immediately (ValueError).
    if equity_usd is None and "equity_usd" in _run_extra:
        equity_usd = _run_extra.get("equity_usd")
    if router_g_hat_28d is None:
        router_g_hat_28d = _run_extra.get("g_hat_28d", _run_extra.get("router_g_hat"))
    if router_drawdowns is None:
        router_drawdowns = _run_extra.get("drawdowns", _run_extra.get("router_drawdown_pct"))
    if router_capacities is None:
        router_capacities = _run_extra.get("capacities", _run_extra.get("router_capacities"))
    if "regime_throttle" in _run_extra and regime_throttle == 1.0:
        regime_throttle = _run_extra.get("regime_throttle", regime_throttle)  # type: ignore[assignment]
    if "alpaca_graduated" in _run_extra and alpaca_graduated is False:
        alpaca_graduated = bool(_run_extra.get("alpaca_graduated"))
    capital_allocation = resolve_venue_capital_allocation(
        models_dir=models,
        state=state,
        now=moment,
        equity_usd=equity_usd,
        g_hat_28d=router_g_hat_28d,
        drawdowns=router_drawdowns,
        capacities=router_capacities,
        regime_throttle=regime_throttle,
        alpaca_graduated=alpaca_graduated,
        # Live cycles may discover real broker equity; fixture cycles
        # must stay fully offline (ledger/state/default only).
        allow_live_broker_equity=not dry_run_fixtures,
    )
    state["capital_allocation"] = capital_allocation
    _allocs = capital_allocation.get("allocations_usd") if isinstance(capital_allocation.get("allocations_usd"), Mapping) else {}
    routed_hl_carry = float(_allocs.get("hl_carry", 0.0) or 0.0)
    routed_hl_tsmom = float(_allocs.get("hl_tsmom", 0.0) or 0.0)
    routed_hl_capital = routed_hl_carry + routed_hl_tsmom
    routed_carry_notional = (
        min(float(CARRY_NOTIONAL_USD), routed_hl_carry) if routed_hl_carry > 0.0 else 0.0
    )
    routed_pm_equity = float(_allocs.get("polymarket", 0.0) or 0.0)
    routed_pm_notional = (
        min(float(PM_REQUESTED_NOTIONAL_USD), routed_pm_equity) if routed_pm_equity > 0.0 else 0.0
    )

    # SPEC-W7-06d / SPEC-W7-06l: live Gamma + Kalshi discovery (fail-closed, isolated).
    if not dry_run_fixtures and not disable_discovery:
        if pm_markets is None:
            try:
                effective_estimator = blind_estimator
                if effective_estimator is None:
                    effective_estimator = build_live_pm_blind_estimator(
                        models_dir=models,
                        now=moment,
                    )
                disc_markets, disc_blinds, disc_partitions = discover_polymarket_markets(
                    gamma_transport,
                    moment,
                    limit=max_pm_markets,
                    blind_estimator=effective_estimator,  # type: ignore[arg-type]
                )
                pm_markets = disc_markets
                if pm_blind_estimates is None:
                    enriched_blinds: dict[str, Any] = {}
                    for blind_id, blind_entry in disc_blinds.items():
                        enriched_entry = dict(blind_entry)
                        cached_cost = _cached_pm_ai_cost(models, blind_id)
                        if cached_cost > 0.0 and float(
                            enriched_entry.get("intel_cost_usd") or 0.0
                        ) <= 0.0:
                            enriched_entry["intel_cost_usd"] = cached_cost
                        enriched_blinds[blind_id] = enriched_entry
                    pm_blind_estimates = enriched_blinds
                if negrisk_partitions is None:
                    negrisk_partitions = disc_partitions
                if pm_token_ids is None:
                    pm_token_ids = {
                        market.market_id: market.yes_token_id
                        for market in disc_markets
                    }
            except Exception as exc:  # noqa: BLE001 - discovery isolation
                _venue_error(state, "polymarket_discovery", exc)
                pm_markets = ()
        if kalshi_tickers is None:
            try:
                if kalshi_collector is not None and callable(
                    getattr(kalshi_collector, "get_json", None)
                ):
                    disc_metas = discover_kalshi_markets_with_meta(
                        None,
                        moment,
                        limit=max_kalshi_markets,
                        collector=kalshi_collector,
                        require_liquidity=True,
                    )
                else:
                    disc_metas = discover_kalshi_markets_with_meta(
                        kalshi_markets_transport,
                        moment,
                        limit=max_kalshi_markets,
                        require_liquidity=True,
                    )
                kalshi_tickers = tuple(
                    str(meta["ticker"]) for meta in disc_metas
                )
                if kalshi_markets_meta is None:
                    kalshi_markets_meta = disc_metas
            except Exception as exc:  # noqa: BLE001 - discovery isolation
                _venue_error(state, "kalshi_discovery", exc)
                kalshi_tickers = ()

    effective_hl_collector = hl_collector
    if effective_hl_collector is None and dry_run_fixtures:
        effective_hl_collector = _FixtureHlCollector(moment)
    if pm_rule_auditor is None and not dry_run_fixtures:
        try:
            pm_rule_auditor = build_live_pm_rule_auditor(
                models_dir=models, now=moment
            )
        except Exception:  # noqa: BLE001 - auditor is optional live wiring
            pm_rule_auditor = None
    try:
        # SPEC-W7-07f T5.2: always pass routed capital (including $0.0
        # for demoted sleeves) so a drawdown demotion cannot silently
        # fall back to the default HL_CAPITAL_USD / CARRY_NOTIONAL_USD.
        hl_summary = run_hl_cycle(
            models_dir=models,
            state=state,
            collector=effective_hl_collector,
            now=moment,
            tsmom_contexts=pick("tsmom_contexts", tsmom_contexts),
            hl_min_oi_usd=hl_min_oi_usd,
            hl_capital_usd=routed_hl_capital,
            carry_notional_usd=routed_carry_notional,
            hl_tsmom_capital_usd=routed_hl_tsmom,
        )
    except Exception as exc:  # noqa: BLE001 - venue isolation at orchestration
        _venue_error(state, "hyperliquid", exc)
        hl_summary = {
            "venue": "hyperliquid",
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
        }
    try:
        # SPEC-W7-07f T5.2: always pass routed PM capital (including $0.0
        # for a demoted sleeve) so demotion cannot silently fall back
        # to the default PM_EQUITY_USD / PM_REQUESTED_NOTIONAL_USD.
        pm_summary = run_pm_cycle(
            models_dir=models,
            state=state,
            now=moment,
            pm_markets=pick("pm_markets", pm_markets) or (),
            pm_blind_estimates=pick("pm_blind_estimates", pm_blind_estimates),
            pm_fetcher=pick("pm_fetcher", pm_fetcher),
            pm_token_ids=pm_token_ids,
            kalshi_tickers=pick("kalshi_tickers", kalshi_tickers) or (),
            kalshi_fetcher=pick("kalshi_fetcher", kalshi_fetcher),
            kalshi_collector=pick("kalshi_collector", kalshi_collector),
            resolve_outcomes=pick("resolve_outcomes", resolve_outcomes),
            pm_other_ask=pick("pm_other_ask", pm_other_ask),
            pm_monotonicity_pairs=pick("pm_monotonicity_pairs", pm_monotonicity_pairs) or (),
            pm_receipt=pick("pm_receipt", pm_receipt),
            negrisk_partitions=pick("negrisk_partitions", negrisk_partitions),
            resolution_transport=resolution_transport,
            poll_resolutions=not dry_run_fixtures,
            kalshi_markets_meta=kalshi_markets_meta,
            pm_rule_auditor=pm_rule_auditor,
            pm_equity_usd=routed_pm_equity,
            pm_requested_notional_usd=routed_pm_notional,
        )
    except Exception as exc:  # noqa: BLE001 - venue isolation at orchestration
        _venue_error(state, "polymarket", exc)
        pm_summary = {
            "venue": "polymarket+kalshi",
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
        }
    state["cycles"] = int(state.get("cycles", 0) or 0) + 1
    save_runner_state(models, state)
    graduation = export_graduation_inputs(
        models_dir=models,
        replays_json=replays_json,
        state=state,
        now=moment,
    )
    total_errors = sum(
        int(value or 0)
        for value in (state.get("venue_errors") or {}).values()
        if isinstance(value, (int, float))
    )
    cycle_errors = sum(
        int(value or 0)
        for value in (state.get("last_cycle_venue_errors") or {}).values()
        if isinstance(value, (int, float))
    )
    arb = state["pm"]["arb"] if isinstance(state.get("pm"), dict) else {}
    print(
        "[telemetry] venues_runner "
        f"cycles={state['cycles']} "
        f"hl_snapshots={hl_summary.get('snapshots', 0)} "
        f"hl_carry_entries={hl_summary.get('carry_entries', 0)} "
        f"hl_tsmom_entries={hl_summary.get('tsmom_entries', 0)} "
        f"pm_snapshots={pm_summary.get('pm_snapshots', 0)} "
        f"kalshi_snapshots={pm_summary.get('kalshi_snapshots', 0)} "
        f"pm_positions_opened={pm_summary.get('positions_opened', 0)} "
        f"arb_verified={arb.get('verified_total', 0) if isinstance(arb, dict) else 0} "
        f"cycle_errors={cycle_errors} "
        f"venue_errors={total_errors} "
        f"graduation_inputs={models / GRADUATION_FILENAME}",
        flush=True,
    )
    return {
        "models_dir": str(models),
        "cycles": state["cycles"],
        "hl": hl_summary,
        "pm": pm_summary,
        "graduation_inputs": str(models / GRADUATION_FILENAME),
        "graduation": graduation,
        "capital_allocation": capital_allocation,
    }


def run_loop(
    *,
    models_dir: str | Path,
    interval_seconds: float = 300.0,
    replays_json: str | Path | None = None,
    dry_run_fixtures: bool = False,
    max_pm_markets: int = DEFAULT_MAX_PM_MARKETS,
    max_kalshi_markets: int = DEFAULT_MAX_KALSHI_MARKETS,
    disable_discovery: bool = False,
    gamma_transport: Any | None = None,
    kalshi_markets_transport: Any | None = None,
    blind_estimator: Any | None = None,
    hl_collector: Any | None = None,
    pm_fetcher: Any | None = None,
    kalshi_collector: Any | None = None,
    hl_min_oi_usd: float | None = None,
    **_loop_extra: Any,
) -> int:
    """Loop until SIGTERM/SIGINT; returns 0."""
    interval = max(0.05, float(interval_seconds))
    stop = {"requested": False}

    def _request_stop(_signum: int, _frame: Any) -> None:
        stop["requested"] = True

    previous_term = signal.getsignal(signal.SIGTERM)
    previous_int = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    try:
        while not stop["requested"]:
            try:
                run_once(
                    models_dir=models_dir,
                    replays_json=replays_json,
                    dry_run_fixtures=dry_run_fixtures,
                    max_pm_markets=max_pm_markets,
                    max_kalshi_markets=max_kalshi_markets,
                    disable_discovery=disable_discovery,
                    gamma_transport=gamma_transport,
                    kalshi_markets_transport=kalshi_markets_transport,
                    blind_estimator=blind_estimator,
                    hl_collector=hl_collector,
                    pm_fetcher=pm_fetcher,
                    kalshi_collector=kalshi_collector,
                    hl_min_oi_usd=hl_min_oi_usd,
                )
            except Exception as exc:  # noqa: BLE001 - loop stays alive
                print(
                    f"[venues_runner] venue_error=runner "
                    f"error={type(exc).__name__}: {exc}",
                    flush=True,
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
            "24/7 paper-only multi-venue runner loop & live-book collector "
            "(SPEC-W7-06b). Strictly read-only public venue ingestion."
        )
    )
    parser.add_argument("--once", action="store_true", help="Run one cycle.")
    parser.add_argument("--loop", action="store_true", help="Run until SIGTERM/SIGINT.")
    parser.add_argument(
        "--interval-seconds",
        type=float,
        default=300.0,
        help="Loop interval in seconds (default 300).",
    )
    parser.add_argument("--models-dir", default="models")
    parser.add_argument("--replays-json", default=None)
    parser.add_argument(
        "--dry-run-fixtures",
        action="store_true",
        help="Deterministic offline smoke fixtures (zero network calls).",
    )
    parser.add_argument(
        "--max-pm-markets",
        type=int,
        default=DEFAULT_MAX_PM_MARKETS,
        help="Max discovered Polymarket markets per cycle (default 150).",
    )
    parser.add_argument(
        "--max-kalshi-markets",
        type=int,
        default=DEFAULT_MAX_KALSHI_MARKETS,
        help="Max discovered Kalshi markets per cycle (default 150).",
    )
    parser.add_argument(
        "--hl-min-oi-usd",
        type=float,
        default=DEFAULT_HL_MIN_OI_USD,
        help="Minimum Hyperliquid OI USD for liquid discovery (default 5000000).",
    )
    parser.add_argument(
        "--disable-discovery",
        action="store_true",
        help="Opt out of live Gamma/Kalshi discovery (no explicit markets).",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    hl_collector: Any | None = None,
    pm_fetcher: Any | None = None,
    kalshi_collector: Any | None = None,
    pm_markets: Any | None = None,
    pm_blind_estimates: Any | None = None,
    gamma_transport: Any | None = None,
    kalshi_markets_transport: Any | None = None,
    blind_estimator: Any | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    if args.loop:
        return run_loop(
            models_dir=args.models_dir,
            interval_seconds=args.interval_seconds,
            replays_json=args.replays_json,
            dry_run_fixtures=args.dry_run_fixtures,
            max_pm_markets=args.max_pm_markets,
            max_kalshi_markets=args.max_kalshi_markets,
            disable_discovery=args.disable_discovery,
            gamma_transport=gamma_transport,
            kalshi_markets_transport=kalshi_markets_transport,
            blind_estimator=blind_estimator,
            hl_collector=hl_collector,
            pm_fetcher=pm_fetcher,
            kalshi_collector=kalshi_collector,
            hl_min_oi_usd=args.hl_min_oi_usd,
        )
    run_once(
        models_dir=args.models_dir,
        replays_json=args.replays_json,
        dry_run_fixtures=args.dry_run_fixtures,
        hl_collector=hl_collector,
        pm_fetcher=pm_fetcher,
        kalshi_collector=kalshi_collector,
        pm_markets=pm_markets,
        pm_blind_estimates=pm_blind_estimates,
        max_pm_markets=args.max_pm_markets,
        max_kalshi_markets=args.max_kalshi_markets,
        disable_discovery=args.disable_discovery,
        gamma_transport=gamma_transport,
        kalshi_markets_transport=kalshi_markets_transport,
        blind_estimator=blind_estimator,
        hl_min_oi_usd=args.hl_min_oi_usd,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
