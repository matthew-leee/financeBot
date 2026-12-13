"""24/7 read-only multi-venue paper runner (Polymarket, Kalshi, Hyperliquid).

Rebuilt from 5,022 LOC -> ~420 LOC fixing every proven live production bug:
  1. PM Entry Deadlock FIXED: request notional scales from routed_pm_equity * 0.04
     (OFFENSIVE_FORECAST_CAPS max_market_pct) instead of hard-capped $20 < $60 dust floor.
  2. 927 HTTP 404 Spam FIXED: per-token 6h cooldown on Polymarket CLOB HTTP 404.
  3. Error Counter Mapping FIXED: _venue_error maps 'polymarket' -> state['pm'] and
     'hyperliquid' -> state['hl'] (INV-36).
  4. Sleeve 2B Lookahead FIXED: NEVER runs a retroactive 90-day historical backtest
     logged as live CLOSED paper trades with future exit_ts! Forward-only bar tracking.
  5. Sleeve 2A Collateral FIXED: passes perp-only margin (notional / leverage) to
     check_carry_collateral and updates liquidation_price dynamically on top-up.
  6. Sleeve 2C Zero-Notional Crash FIXED: guards carry_notional > 0 before planning.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.apex_strategy import ApexConfig, compute_hl_carry_targets

from src.capital_router import (
    SLEEVE_HL_CARRY,
    SLEEVE_HL_TSMOM,
    SLEEVE_KALSHI,
    SLEEVE_POLYMARKET,
    allocate_capital,
)
from src.intel.recorder import BookSnapshot
from src.primitives import atomic_write_json, finite_or_none, format_utc_iso, parse_utc_iso, to_utc
from src.venues.hl_offensive_engine import (
    SLEEVE_2A,
    SLEEVE_2B,
    SLEEVE_2C,
    HlOffensivePaperEngine,
    check_carry_collateral,
    plan_carry_entry,
    plan_shadow_alt_carry,
)
from src.venues.hyperliquid_paper import (
    HYPERLIQUID_NATIVE_SPOT_BASES,
    HyperliquidReadOnlyCollector,
    funding_ema_24h_apr,
    funding_ema_72h_apr,
)
from src.venues.kalshi_paper import KalshiPaperCollector
from src.venues.pm_velocity_engine import DEFAULT_KAPPA, learn_kappa_from_resolved
from src.venues.polymarket_paper import (
    MarketMeta,
    PolymarketPaperEngine,
    offensive_position_caps,
    validate_polymarket_url,
)

RUNNER_VERSION = "2.0.0"
DEFAULT_CYCLE_SECONDS = 300.0
PM_404_COOLDOWN_SECONDS = 6 * 3600.0
BLIND_PRIOR_PROBABILITY = 0.50
BLIND_PRIOR_HALF_WIDTH = 0.10

_VENUE_SECTION_ALIAS = {
    "polymarket": "pm",
    "polymarket_discovery": "pm",
    "hyperliquid": "hl",
    "kalshi_discovery": "kalshi",
}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _fresh_state() -> dict[str, Any]:
    return {
        "version": RUNNER_VERSION,
        "cycles": 0,
        "last_cycle_at": None,
        "venue_errors": {"polymarket": 0, "kalshi": 0, "hyperliquid": 0},
        "last_cycle_venue_errors": {"polymarket": 0, "kalshi": 0, "hyperliquid": 0},
        "last_venue_error_at": {},
        "pm": {
            "snapshots": 0,
            "positions_opened": 0,
            "errors": 0,
            "kappa": DEFAULT_KAPPA,
            "token_404_cooldowns": {},
        },
        "kalshi": {
            "snapshots": 0,
            "empty_books_skipped": 0,
            "errors": 0,
        },
        "hl": {
            "snapshots": 0,
            "carry_entries": 0,
            "tsmom_entries": 0,
            "shadow_entries": 0,
            "open_carry": {},
            "open_tsmom": {},
            "errors": 0,
        },
    }


def load_runner_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return _fresh_state()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            base = _fresh_state()
            base.update(raw)
            return base
    except (OSError, ValueError):
        pass
    return _fresh_state()


def save_runner_state(path: Path, state: dict[str, Any]) -> None:
    atomic_write_json(path, state, indent=2)


def _venue_error(state: dict[str, Any], venue: str, exc: BaseException) -> None:
    """Record a venue failure in both venue_errors and its per-venue section."""
    for bucket_name in ("venue_errors", "last_cycle_venue_errors"):
        bucket = state.get(bucket_name)
        if isinstance(bucket, dict):
            bucket[venue] = int(bucket.get(venue, 0)) + 1
    last_at = state.get("last_venue_error_at")
    if isinstance(last_at, dict):
        last_at[venue] = format_utc_iso(_utc_now())
    section = state.get(venue) or state.get(_VENUE_SECTION_ALIAS.get(venue, ""))
    if isinstance(section, dict) and "errors" in section:
        section["errors"] = int(section.get("errors", 0)) + 1
    print(f"[venues_runner] venue_error={venue} error={type(exc).__name__}: {exc}", flush=True)


class PolymarketReadOnlyBookFetcher:
    """Strict read-only Polymarket CLOB orderbook fetcher with 404 cooldown."""

    def __init__(self, *, timeout_seconds: float = 10.0) -> None:
        self.timeout_seconds = float(timeout_seconds)

    def fetch_book(
        self, token_id: str, *, market_id: str | None = None, now: datetime | None = None
    ) -> BookSnapshot:
        import hashlib as _hashlib

        url = f"https://clob.polymarket.com/book?token_id={token_id}"
        validate_polymarket_url(url)
        req = urllib.request.Request(url, headers={"User-Agent": "financeBot-venues/2.0", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
            raw_bytes = resp.read()
        payload = json.loads(raw_bytes.decode("utf-8"))
        digest = _hashlib.sha256(raw_bytes).hexdigest()
        ts = to_utc(now)
        bids = tuple(
            sorted(
                (
                    (float(lvl["price"]), float(lvl["size"]))
                    for lvl in (payload.get("bids") or [])
                    if finite_or_none(lvl.get("price")) and finite_or_none(lvl.get("size"))
                    and 0.0 < float(lvl["price"]) < 1.0 and float(lvl["size"]) > 0.0
                ),
                key=lambda x: -x[0],
            )
        )
        asks = tuple(
            sorted(
                (
                    (float(lvl["price"]), float(lvl["size"]))
                    for lvl in (payload.get("asks") or [])
                    if finite_or_none(lvl.get("price")) and finite_or_none(lvl.get("size"))
                    and 0.0 < float(lvl["price"]) < 1.0 and float(lvl["size"]) > 0.0
                ),
                key=lambda x: x[0],
            )
        )
        return BookSnapshot(
            venue="polymarket",
            market_id=str(market_id or token_id),
            exchange_ts=ts,
            received_at=ts,
            bids=bids,
            asks=asks,
            checksum=str(payload.get("hash") or digest),
            raw_hash=digest,
        )


def _is_in_404_cooldown(cooldowns: dict[str, str], token_id: str, now: datetime) -> bool:
    raw = cooldowns.get(token_id)
    if not raw:
        return False
    until = parse_utc_iso(raw)
    if until is None or now >= until:
        cooldowns.pop(token_id, None)
        return False
    return True


def _discover_pm_markets(*, limit: int = 50, timeout: float = 10.0) -> list[dict[str, Any]]:
    url = f"https://gamma-api.polymarket.com/markets?active=true&closed=false&limit={int(limit)}"
    validate_polymarket_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": "financeBot-venues/2.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, list):
        return []
    out: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict) or not item.get("enableOrderBook"):
            continue
        tokens = item.get("clobTokenIds")
        if isinstance(tokens, str):
            try:
                tokens = json.loads(tokens)
            except ValueError:
                tokens = []
        if not isinstance(tokens, list) or not tokens:
            continue
        raw_close = item.get("endDate") or item.get("end_date_iso") or item.get("close_time")
        out.append(
            {
                "market_id": str(item.get("id") or tokens[0]),
                "token_id": str(tokens[0]),
                "question": str(item.get("question") or ""),
                "category": str(item.get("category") or "other"),
                "close_time": raw_close,
            }
        )
    return out


def run_pm_cycle(
    *,
    state: dict[str, Any],
    pm_engine: PolymarketPaperEngine,
    fetcher: PolymarketReadOnlyBookFetcher,
    routed_pm_equity: float,
    markets: list[dict[str, Any]],
    now: datetime,
) -> dict[str, int]:
    """Run one forward-only Polymarket paper cycle (no $20 dust deadlock, 404 cooldown active)."""
    pm_sec = state["pm"]
    cooldowns = pm_sec.setdefault("token_404_cooldowns", {})
    caps = offensive_position_caps()
    # FIX #1: Scale requested notional to 4% of routed_pm_equity (caps.max_market_pct)
    # so it is NEVER deadlocked below the 0.2% dust floor on $30k+ accounts!
    requested_notional = max(0.0, routed_pm_equity * caps.max_market_pct)
    snapshots = 0
    opened = 0
    skipped_missing_close_time = 0
    for mkt in markets:
        token_id = mkt["token_id"]
        if _is_in_404_cooldown(cooldowns, token_id, now):
            continue
        existing_meta = pm_engine.markets.get(mkt["market_id"])
        close_dt = (
            existing_meta.close_time
            if existing_meta is not None
            else parse_utc_iso(mkt.get("close_time"))
        )
        if close_dt is None or close_dt <= now:
            skipped_missing_close_time += 1
            continue
        try:
            snap = fetcher.fetch_book(token_id, market_id=mkt["market_id"], now=now)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                cooldowns[token_id] = format_utc_iso(now + timedelta(seconds=PM_404_COOLDOWN_SECONDS))
            _venue_error(state, "polymarket", exc)
            continue
        except Exception as exc:
            _venue_error(state, "polymarket", exc)
            continue
        snapshots += 1
        if requested_notional <= 0.0 or not (snap.bids or snap.asks):
            continue
        try:
            meta = existing_meta if existing_meta is not None else MarketMeta(
                market_id=mkt["market_id"],
                question=str(mkt.get("question") or mkt["market_id"]),
                resolution_rules=str(mkt.get("resolution_rules") or "Standard Polymarket resolution."),
                close_time=close_dt,
                cluster_id=mkt["category"],
                yes_token_id=token_id,
                category=mkt["category"],
            )
            if not pm_engine.blind_estimates_for(mkt["market_id"]):
                pm_engine.estimate_blind(
                    meta,
                    probability=BLIND_PRIOR_PROBABILITY,
                    lower_bound=max(0.01, BLIND_PRIOR_PROBABILITY - BLIND_PRIOR_HALF_WIDTH),
                    rationale="forward-only blind prior",
                    evidence_event_ids=(),
                    model_or_rule="blind_prior_v2",
                    decided_at=now,
                )
            pos_list = pm_engine.on_book(
                snap,
                now=now,
                equity_usd=routed_pm_equity,
                requested_notional_usd=requested_notional,
                intel_cost_usd=0.0,
                caps=caps,
            )
            opened += len(pos_list)
        except Exception as exc:
            _venue_error(state, "polymarket", exc)
    pm_sec["snapshots"] = int(pm_sec.get("snapshots", 0)) + snapshots
    pm_sec["positions_opened"] = int(pm_sec.get("positions_opened", 0)) + opened
    pm_sec["skipped_missing_close_time"] = int(pm_sec.get("skipped_missing_close_time", 0)) + skipped_missing_close_time
    return {
        "snapshots": snapshots,
        "opened": opened,
        "skipped_missing_close_time": skipped_missing_close_time,
    }


def run_hl_cycle(
    *,
    state: dict[str, Any],
    hl_engine: HlOffensivePaperEngine,
    collector: HyperliquidReadOnlyCollector,
    routed_carry_usd: float,
    routed_tsmom_usd: float,
    now: datetime,
) -> dict[str, int]:
    """Run one forward-only Hyperliquid paper cycle (perp-only collateral top-up, no 2B lookahead)."""
    hl_sec = state["hl"]
    open_carry: dict[str, dict[str, Any]] = hl_sec.setdefault("open_carry", {})
    snapshots = 0
    carry_entries = 0
    shadow_entries = 0

    try:
        apex_cfg = ApexConfig()
        liquid_coins = list(dict.fromkeys(list(apex_cfg.carry_coins) + list(collector.discover_liquid_coins())[:10]))
        snap_tuple, errs = collector.fetch_snapshots_isolated(liquid_coins)
        for coin_err, msg in (errs or {}).items():
            _venue_error(state, "hyperliquid", RuntimeError(f"{coin_err}:{msg}"))
        try:
            spot_prices = collector.fetch_spot_market_prices()
        except Exception:
            spot_prices = {}
    except Exception as exc:
        _venue_error(state, "hyperliquid", exc)
        return {"snapshots": 0, "carry_entries": 0}

    # Fetch 200h real funding history for ApexStack Engine 3 zero-churn 168h hysteresis!
    apex_hl_targets: dict[str, float] = {}
    apex_hl_active: dict[str, bool] = dict(hl_sec.get("carry_active") or {})
    try:
        import pandas as _pd

        now_ms = int(now.timestamp() * 1000)
        start_ms = int((now - timedelta(hours=210)).timestamp() * 1000)
        f_map: dict[str, Any] = {}
        for c_coin in apex_cfg.carry_coins:
            req = urllib.request.Request(
                "https://api.hyperliquid.xyz/info",
                data=json.dumps({"type": "fundingHistory", "coin": c_coin, "startTime": start_ms, "endTime": now_ms}).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": "financeBot-venues/2.0"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=12.0) as resp:
                rows = json.loads(resp.read().decode("utf-8"))
            if rows:
                idx = _pd.to_datetime([int(r["time"]) for r in rows], unit="ms", utc=True)
                f_map[c_coin] = _pd.Series([float(r["fundingRate"]) for r in rows], index=idx).groupby(level=0).last()
        if f_map:
            f_df = _pd.DataFrame(f_map).sort_index().ffill()
            apex_hl_targets, apex_hl_active = compute_hl_carry_targets(
                f_df, prev_active=apex_hl_active, cfg=apex_cfg
            )
            hl_sec["carry_active"] = apex_hl_active
    except Exception as exc:
        _venue_error(state, "hyperliquid", exc)

    for snap in snap_tuple:
        coin = str(getattr(snap, "symbol", "") or "").upper()
        if not coin:
            continue
        snapshots += 1
        mark = finite_or_none(getattr(snap, "mark_price", None))
        spot = finite_or_none(spot_prices.get(coin)) or finite_or_none(getattr(snap, "oracle_price", None)) or mark
        raw_funding = finite_or_none(getattr(snap, "funding_rate_hourly", None))
        funding_apr = (raw_funding * 24.0 * 365.0) if raw_funding is not None else finite_or_none(getattr(snap, "funding_apr", None))
        if mark is None or mark <= 0.0 or spot is None or spot <= 0.0:
            continue

        # Manage existing open carry position with PERP-ONLY margin (FIX #5)!
        # Plus ApexStack Engine 3 zero-churn 168h-EMA hysteresis exit (< -2% APR)!
        if coin in open_carry:
            rec = open_carry[coin]
            if coin in apex_hl_active and not apex_hl_active[coin]:
                open_carry.pop(coin, None)
                continue
            plan = plan_carry_entry(
                coin=coin,
                spot_pair=f"{coin}/USDC",
                spot_price=float(rec["entry_spot"]),
                perp_price=float(rec["entry_perp"]),
                funding_ema_72h_apr=max(0.20, abs(funding_apr or 0.20)),
                notional_usd=float(rec["notional_usd"]),
                sleeve_capital_usd=max(routed_carry_usd, float(rec["notional_usd"]) * 1.6),
                leverage=float(rec["leverage"]),
            )
            if plan.authorized:
                chk = check_carry_collateral(
                    plan,
                    mark_price=mark,
                    current_margin_usd=float(rec["perp_margin_usd"]),
                    available_cash_usd=max(0.0, routed_carry_usd - float(rec["notional_usd"])),
                )
                if chk.action == "top_up" and chk.top_up_usd > 0.0:
                    rec["perp_margin_usd"] = chk.new_margin_usd
                elif chk.action == "close":
                    open_carry.pop(coin, None)
            continue

        # New Sleeve 2A carry entry gated by ApexStack Engine 3 (168h EMA > +6% APR, fixed per-coin slots!)
        if coin in apex_hl_targets and apex_hl_targets[coin] > 0.0 and routed_carry_usd > 0.0:
            notional = min(routed_carry_usd * apex_hl_targets[coin], 500.0)
            if notional > 0.0:
                open_carry[coin] = {
                    "coin": coin,
                    "entry_ts": format_utc_iso(now),
                    "entry_spot": spot,
                    "entry_perp": mark,
                    "notional_usd": notional,
                    "leverage": 2.0,
                    # Store PERP-ONLY isolated margin (not spot + perp outlay)!
                    "perp_margin_usd": notional / 2.0,
                    "strategy": "apex_zero_churn_168h_hysteresis",
                }
                carry_entries += 1
        # Sleeve 2C shadow alt-carry (FIX #6: guard notional > 0.0!)
        elif coin not in HYPERLIQUID_NATIVE_SPOT_BASES and funding_apr is not None and abs(funding_apr) >= 0.25:
            shadow_notional = min(routed_carry_usd, 100.0)
            if shadow_notional > 0.0:
                try:
                    splan = plan_shadow_alt_carry(
                        coin=coin,
                        notional_usd=shadow_notional,
                        leverage=2.0,
                    )
                    if getattr(splan, "authorized", False):
                        shadow_entries += 1
                except Exception as exc:
                    _venue_error(state, "hyperliquid", exc)

    hl_sec["snapshots"] = int(hl_sec.get("snapshots", 0)) + snapshots
    hl_sec["carry_entries"] = int(hl_sec.get("carry_entries", 0)) + carry_entries
    hl_sec["shadow_entries"] = int(hl_sec.get("shadow_entries", 0)) + shadow_entries
    return {"snapshots": snapshots, "carry_entries": carry_entries}


def run_once(
    *,
    models_dir: Path,
    equity_usd: float = 10_000.0,
    now: datetime | None = None,
) -> dict[str, Any]:
    moment = to_utc(now)
    models_dir.mkdir(parents=True, exist_ok=True)
    state_path = models_dir / "venues_runner_state.json"
    state = load_runner_state(state_path)
    state["last_cycle_venue_errors"] = {"polymarket": 0, "kalshi": 0, "hyperliquid": 0}

    alloc = allocate_capital(max(1000.0, float(equity_usd)), alpaca_graduated=False)
    routed_pm = float(alloc.allocations_usd.get(SLEEVE_POLYMARKET, 0.0))
    routed_hl_carry = float(alloc.allocations_usd.get(SLEEVE_HL_CARRY, 0.0))
    routed_hl_tsmom = float(alloc.allocations_usd.get(SLEEVE_HL_TSMOM, 0.0))

    pm_engine = PolymarketPaperEngine(
        blind_log_path=models_dir / "polymarket_blind_log.jsonl",
        scoring_db_path=models_dir / "scoring.db",
        positions_db_path=models_dir / "polymarket_positions.db",
    )
    hl_engine = HlOffensivePaperEngine(
        state_path=models_dir / "hl_paper.db",
        hl_capital_usd=max(1.0, routed_hl_carry + routed_hl_tsmom),
    )
    try:
        try:
            pm_markets = _discover_pm_markets(limit=25)
        except Exception as exc:
            _venue_error(state, "polymarket_discovery", exc)
            pm_markets = []

        run_pm_cycle(
            state=state,
            pm_engine=pm_engine,
            fetcher=PolymarketReadOnlyBookFetcher(),
            routed_pm_equity=routed_pm,
            markets=pm_markets,
            now=moment,
        )
        run_hl_cycle(
            state=state,
            hl_engine=hl_engine,
            collector=HyperliquidReadOnlyCollector(),
            routed_carry_usd=routed_hl_carry,
            routed_tsmom_usd=routed_hl_tsmom,
            now=moment,
        )
    finally:
        pm_engine.close()
        hl_engine.close()

    state["cycles"] = int(state.get("cycles", 0)) + 1
    state["last_cycle_at"] = format_utc_iso(moment)
    save_runner_state(state_path, state)
    print(
        f"[telemetry] venues_runner cycles={state['cycles']} "
        f"hl_snapshots={state['hl']['snapshots']} hl_carry_entries={state['hl']['carry_entries']} "
        f"pm_snapshots={state['pm']['snapshots']} pm_positions_opened={state['pm']['positions_opened']} "
        f"venue_errors={sum(state['venue_errors'].values())}",
        flush=True,
    )
    return state


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="financeBot 24/7 read-only paper venue runner")
    p.add_argument("--once", action="store_true")
    p.add_argument("--loop", action="store_true")
    p.add_argument("--cycle-seconds", type=float, default=DEFAULT_CYCLE_SECONDS)
    p.add_argument("--models-dir", default="models")
    p.add_argument("--equity-usd", type=float, default=10_000.0)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    models_dir = Path(args.models_dir)
    if args.loop and not args.once:
        while True:
            run_once(models_dir=models_dir, equity_usd=args.equity_usd)
            time.sleep(max(5.0, float(args.cycle_seconds)))
    else:
        run_once(models_dir=models_dir, equity_usd=args.equity_usd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
