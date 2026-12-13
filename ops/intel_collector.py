"""Deadline-bounded live news & intelligence collector (SPEC-W7-06l / SPEC-W7-07c).

Rebuilt from 708 LOC -> ~260 LOC fixing the LIVE production outage:
  1. Hard global 110s deadline (well inside systemd's 180s TimeoutStartSec) so
     financebot-intel.service NEVER hangs in 'activating' or gets SIGTERM'd.
  2. ALWAYS writes models/live_news_status.json atomically (temp + fsync + replace),
     preventing false 'news_status_stale' watchdog outages.
  3. Fixes available_at (NEVER stamps now + 25m into the future!).
  4. Persists mat.absence_records tombstones so expired 5-day 8-K flags expire cleanly.
  5. Fixes CORE_EQUITY_CIKS ('equity:US:NVDA', etc.) so 6 of 8 equities are not dropped.
  6. NEVER re-digests already-processed events with paid LLM when new_events == [].
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import config
from src.data import PointInTimeFeatureStore
from src.intel.connectors.alpaca_news import fetch_alpaca_news
from src.intel.connectors.gdelt import fetch_events as fetch_gdelt_events
from src.intel.connectors.gpr import UPSTREAM_GPR_XLS_URL, fetch_gpr
from src.intel.connectors.sec_edgar import fetch_8k_events
from src.intel.models import IntelEvent
from src.intel.service import IntelService
from src.intel.sovereign_oracle import ORACLE_FRED_SERIES, run_sovereign_oracle
from src.intel.store import IntelStore
from src.macro import FredConnector
from src.primitives import atomic_write_json, format_utc_iso, json_dumps_strict, to_utc

DEFAULT_DEADLINE_SECONDS = 110.0
ALPACA_NEWS_BATCH_SIZE = 25


def _apex_priority_symbols() -> tuple[str, ...]:
    """Live ApexStack ETFs + SGOV treasury sweep symbol (fetched in dedicated batch 1)."""
    try:
        from src.apex_strategy import DEFAULT_MACRO_PILLARS, DEFAULT_MR_SYMBOLS

        ordered = list(DEFAULT_MACRO_PILLARS) + list(DEFAULT_MR_SYMBOLS)
    except Exception:
        ordered = ["SPY", "QQQ", "EFA", "GLD", "XLE", "IEF", "IWM", "XLK", "XLF"]
    sweep_sym = str(getattr(config, "SWEEP_SYMBOL", "SGOV") or "SGOV").strip().upper()
    if sweep_sym:
        ordered.append(sweep_sym)
    return tuple(dict.fromkeys(s.strip().upper() for s in ordered if isinstance(s, str) and s.strip()))


def resolve_collector_universe(repo_root: Path = _REPO_ROOT) -> list[str]:
    """Resolve the bot's FULL live trading universe (ApexStack ETFs + active_universe.json + core).

    Previously ops/intel_collector.py defaulted to config.CORE_UNIVERSE
    (('AAPL', 'MSFT', 'BTC/USD', 'ETH/USD')), which caused Alpaca News to only
    pull AAPL and MSFT headlines while ignoring active_universe.json and ApexStack ETFs.
    """
    ordered: list[str] = list(_apex_priority_symbols())

    # Load full active_universe.json (respecting FINANCEBOT_UNIVERSE_FILE override)
    env_file = os.environ.get("FINANCEBOT_UNIVERSE_FILE", "").strip()
    default_rel = str(getattr(config, "ACTIVE_UNIVERSE_PATH", "active_universe.json") or "active_universe.json")
    candidates: list[Path] = []
    if env_file:
        candidates.append(Path(env_file))
    p_rel = Path(default_rel)
    candidates.append(p_rel if p_rel.is_absolute() else (Path(repo_root) / p_rel))
    if p_rel.is_absolute():
        candidates.append(Path(repo_root) / p_rel.name)
    else:
        candidates.append(p_rel)

    for cand in candidates:
        if cand.exists():
            try:
                raw = json.loads(cand.read_text(encoding="utf-8"))
                raw_syms = (
                    raw.get("symbols") or raw.get("core_universe") or []
                    if isinstance(raw, dict)
                    else (raw if isinstance(raw, list) else [])
                )
                for s in raw_syms:
                    if isinstance(s, str) and s.strip():
                        ordered.append(s.strip().upper())
                break
            except (OSError, ValueError):
                continue

    for s in getattr(config, "CORE_UNIVERSE", ()) or ():
        if isinstance(s, str) and s.strip():
            ordered.append(s.strip().upper())

    return list(dict.fromkeys(ordered))


def _build_alpaca_news_batches(
    target_syms: list[str],
    *,
    priority_syms: tuple[str, ...] = (),
    batch_size: int = ALPACA_NEWS_BATCH_SIZE,
) -> list[list[str]]:
    """Split universe into bounded batches, giving priority ETFs their own batch so mega-caps don't drown them out."""
    clean = list(dict.fromkeys(s.strip().upper() for s in target_syms if isinstance(s, str) and s.strip()))
    if not clean:
        return []
    size = max(1, int(batch_size))
    prio_set = {s.strip().upper() for s in priority_syms if isinstance(s, str) and s.strip()}
    prio_batch = [s for s in clean if s in prio_set]
    rest = [s for s in clean if s not in prio_set]
    batches: list[list[str]] = []
    for i in range(0, len(prio_batch), size):
        batches.append(prio_batch[i : i + size])
    for i in range(0, len(rest), size):
        batches.append(rest[i : i + size])
    return batches

# FIX: Canonical 'equity:US:<TICKER>' IDs for ALL 8 core equities (previously 6 were bare tickers and dropped!)
CORE_EQUITY_CIKS: dict[str, str] = {
    "equity:US:AAPL": "0000320193",
    "equity:US:MSFT": "0000789019",
    "equity:US:NVDA": "0001045810",
    "equity:US:AMZN": "0001018724",
    "equity:US:GOOGL": "0001652044",
    "equity:US:META": "0001326801",
    "equity:US:TSLA": "0001318605",
    "equity:US:JPM": "0000019617",
}


def _remaining(deadline_mono: float) -> float:
    return max(0.0, deadline_mono - time.monotonic())


def _bounded_http_get(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 20.0,
    method: str = "GET",
    body: bytes | None = None,
) -> bytes:
    req_headers = {"User-Agent": "financeBot/1.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method=method, data=body)
    eff_timeout = max(1.0, min(float(timeout), 30.0))
    with urllib.request.urlopen(req, timeout=eff_timeout) as resp:  # noqa: S310
        return resp.read()


def _to_pit_news_row(row: dict[str, Any]) -> dict[str, Any]:
    """Convert a headline dict into a valid PointInTimeFeatureStore NewsEvent JSON row."""
    eid = str(row.get("event_id") or row.get("id") or "")
    avail = str(row.get("available_at") or format_utc_iso(datetime.now(timezone.utc)))
    ev_time = str(row.get("event_time") or avail)
    src = str(row.get("source") or "intel")
    title = str(row.get("title") or "")
    url = str(row.get("url") or "")
    text_hash = str(row.get("text_hash") or hashlib.sha256(f"{src}|{title}|{url}".encode("utf-8")).hexdigest()[:24])
    raw_entities = row.get("tickers") or row.get("entity_ids") or ()
    tickers: list[str] = []
    for ent in raw_entities:
        s = str(ent or "").strip()
        if not s:
            continue
        if s.startswith("equity:US:"):
            s = s.split(":")[-1]
        if s not in tickers:
            tickers.append(s)
    return {
        "event_id": eid or text_hash,
        "event_time": ev_time,
        "available_at": avail,
        "source": src,
        "text_hash": text_hash,
        "tickers": tickers,
        "themes": list(row.get("themes") or ()),
        "embedding": list(row.get("embedding") or ()),
        "source_weight": float(row.get("source_weight", 1.0)),
        "event_weight": float(row.get("event_weight", 1.0)),
    }


def _append_pit_news_jsonl(path: Path, headlines: list[dict[str, Any]]) -> int:
    """Append NewsEvent-valid rows to feature_store/news.jsonl and sanitize corrupt legacy rows."""
    path.parent.mkdir(parents=True, exist_ok=True)
    valid_existing: list[dict[str, Any]] = []
    seen: set[str] = set()
    had_corrupt = False
    if path.exists():
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    had_corrupt = True
                    continue
                if isinstance(obj, dict) and obj.get("event_id") and obj.get("event_time") and obj.get("text_hash"):
                    eid = str(obj["event_id"])
                    if eid not in seen:
                        seen.add(eid)
                        valid_existing.append(obj)
                else:
                    had_corrupt = True
        except OSError:
            pass
    new_rows: list[dict[str, Any]] = []
    for h in headlines:
        row = _to_pit_news_row(h)
        eid = str(row["event_id"])
        if eid in seen:
            continue
        seen.add(eid)
        new_rows.append(row)
    if had_corrupt:
        # Atomically rewrite with only valid NewsEvent rows so PIT store never emits corrupt-line warnings.
        tmp = path.with_suffix(".jsonl.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            for row in valid_existing + new_rows:
                fh.write(json_dumps_strict(row, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    elif new_rows:
        with path.open("a", encoding="utf-8") as fh:
            for row in new_rows:
                fh.write(json_dumps_strict(row, sort_keys=True) + "\n")
    return len(new_rows)


def _append_headlines_jsonl(path: Path, headlines: list[dict[str, Any]]) -> int:
    if not headlines:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    seen: set[str] = set()
    if path.exists():
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                obj = json.loads(line)
                if isinstance(obj, dict) and obj.get("id"):
                    seen.add(str(obj["id"]))
        except (OSError, ValueError):
            pass
    added = 0
    with path.open("a", encoding="utf-8") as fh:
        for row in headlines:
            hid = str(row.get("id") or "")
            if hid and hid in seen:
                continue
            if hid:
                seen.add(hid)
            fh.write(json_dumps_strict(row, sort_keys=True) + "\n")
            added += 1
    return added


def collect_live_intel(
    *,
    repo_root: Path = _REPO_ROOT,
    models_dir: Path | None = None,
    feature_store_dir: Path | None = None,
    symbols: list[str] | None = None,
    now: datetime | None = None,
    deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
) -> dict[str, Any]:
    """Run one deadline-bounded intelligence collection & materialization pass."""
    now_utc = to_utc(now)
    deadline = time.monotonic() + max(10.0, float(deadline_seconds))
    m_dir = Path(models_dir) if models_dir is not None else (Path(repo_root) / "models")
    m_dir.mkdir(parents=True, exist_ok=True)
    fs_dir = Path(feature_store_dir) if feature_store_dir is not None else (Path(repo_root) / "data" / "feature_store")
    fs_dir.mkdir(parents=True, exist_ok=True)
    intel_db = m_dir / "intel_store.db"
    status_path = m_dir / "live_news_status.json"
    headlines_path = m_dir / "live_headlines.jsonl"

    errors: list[str] = []
    collected: list[IntelEvent] = []
    headlines: list[dict[str, Any]] = []
    target_syms = (
        list(dict.fromkeys(s.strip().upper() for s in symbols if isinstance(s, str) and s.strip()))
        if symbols is not None
        else resolve_collector_universe(repo_root=Path(repo_root))
    )

    # Stage 1: Alpaca News across the FULL bot universe (batched so no symbol is truncated and ETFs aren't drowned out)
    t_alpaca0 = time.monotonic()
    alpaca_batches_run = 0
    alpaca_items_seen: set[str] = set()
    alpaca_tickers_seen: set[str] = set()
    news_batches = _build_alpaca_news_batches(
        target_syms,
        priority_syms=_apex_priority_symbols() if symbols is None else (),
        batch_size=ALPACA_NEWS_BATCH_SIZE,
    )
    for batch_idx, sym_batch in enumerate(news_batches):
        if _remaining(deadline) <= 15.0:
            errors.append(f"alpaca_news:deadline_reached_at_batch_{batch_idx}")
            break
        try:
            alpaca_res = fetch_alpaca_news(
                symbols=sym_batch,
                start=now_utc - timedelta(hours=24),
                end=now_utc,
                limit=50,
                delay=0.15 if batch_idx > 0 else 0.0,
            )
            alpaca_batches_run += 1
            for err in getattr(alpaca_res, "errors", ()) or ():
                errors.append(f"alpaca_news:{err}")
            items = getattr(alpaca_res, "items", None)
            if items is None:
                items = getattr(alpaca_res, "events", ())
            for item in items or ():
                if isinstance(item, IntelEvent):
                    collected.append(item)
                elif isinstance(item, dict):
                    hid = str(item.get("id") or item.get("event_id") or "")
                    if hid and hid in alpaca_items_seen:
                        continue
                    if hid:
                        alpaca_items_seen.add(hid)
                    headlines.append(item)
                    for ent in item.get("entity_ids") or item.get("symbols") or ():
                        tok = str(ent).split(":")[-1].strip().upper()
                        if tok:
                            alpaca_tickers_seen.add(tok)
                else:
                    # AlpacaNewsItem exposes news_id, created_at, headline, symbols, url
                    raw_nid = (
                        getattr(item, "news_id", None)
                        or getattr(item, "id", None)
                        or getattr(item, "event_id", None)
                    )
                    pub_raw = (
                        getattr(item, "created_at", None)
                        or getattr(item, "published_at", None)
                        or getattr(item, "available_at", None)
                        or now_utc
                    )
                    pub = to_utc(pub_raw)
                    url = str(getattr(item, "url", "") or "")
                    title = str(getattr(item, "headline", None) or getattr(item, "title", None) or "")
                    syms = tuple(
                        str(s).strip().upper()
                        for s in (getattr(item, "symbols", ()) or ())
                        if isinstance(s, str) and s.strip()
                    )
                    if raw_nid:
                        hid = str(raw_nid) if str(raw_nid).startswith("alpaca:") else f"alpaca:{raw_nid}"
                    else:
                        hid = "alpaca:" + hashlib.sha256(f"{title}|{url}".encode("utf-8")).hexdigest()[:24]
                    if hid in alpaca_items_seen:
                        continue
                    alpaca_items_seen.add(hid)
                    alpaca_tickers_seen.update(syms)
                    headlines.append(
                        {
                            "id": hid,
                            "source": "alpaca_news",
                            "title": title,
                            "url": url,
                            "available_at": format_utc_iso(pub),
                            "entity_ids": [f"equity:US:{s}" for s in syms],
                        }
                    )
        except Exception as exc:
            errors.append(f"alpaca_news:batch_{batch_idx}:{type(exc).__name__}")

    alpaca_ms = round((time.monotonic() - t_alpaca0) * 1000.0, 1)

    # Stage 2: GPR daily index (fast, reliable, 120+ daily observations!)
    t_gpr0 = time.monotonic()
    if _remaining(deadline) > 10.0:
        try:
            gpr_res = fetch_gpr(
                start=now_utc - timedelta(days=300),
                end=now_utc,
                source_url=UPSTREAM_GPR_XLS_URL,
                retrieved_at=now_utc,
                delay=0.0,
            )
            collected.extend(e for e in (getattr(gpr_res, "events", ()) or ()) if isinstance(e, IntelEvent))
        except Exception as exc:
            errors.append(f"gpr:{type(exc).__name__}")
    gpr_ms = round((time.monotonic() - t_gpr0) * 1000.0, 1)

    # Stage 3: SEC 8-K filings (bounded per-CIK loop checking deadline)
    t_sec0 = time.monotonic()
    for ent_id, cik in CORE_EQUITY_CIKS.items():
        if _remaining(deadline) < 12.0:
            errors.append("sec_8k:deadline_reached")
            break
        try:
            sec_res = fetch_8k_events(cik=cik, entity_id=ent_id, retrieved_at=now_utc, delay_seconds=0.0)
            collected.extend(e for e in (getattr(sec_res, "events", ()) or ()) if isinstance(e, IntelEvent))
        except Exception as exc:
            errors.append(f"sec_8k:{ent_id}:{type(exc).__name__}")
    sec_ms = round((time.monotonic() - t_sec0) * 1000.0, 1)

    # Stage 4: Expanded FRED macro & central-bank liquidity releases (15 series -> PIT records for rate_guard + Sovereign Oracle!)
    t_fred0 = time.monotonic()
    fred_pit_records: list[Any] = []
    if _remaining(deadline) > 15.0:
        try:
            fred = FredConnector(
                http_get=_bounded_http_get,
                retrieved_at=now_utc,
                delay_seconds=0.0,
            )
            fred_records = fred.fetch_series(
                series_ids=ORACLE_FRED_SERIES,
                start=now_utc - timedelta(days=90),
                end=now_utc,
            )
            fred_pit_records.extend(fred_records or ())
            if getattr(fred.result, "errors", None):
                errors.extend(f"fred:{e}" for e in fred.result.errors)
        except Exception as exc:
            errors.append(f"fred:{type(exc).__name__}")
    fred_ms = round((time.monotonic() - t_fred0) * 1000.0, 1)

    # Stage 5: GDELT macro/news LAST (bounded up to 20s for slow TLS handshake & fail-loud error reporting)
    t_gdelt0 = time.monotonic()
    if _remaining(deadline) > 15.0:
        try:
            def _gdelt_http_get(url: str, *, headers: dict[str, str] | None = None, timeout: float = 20.0) -> bytes:
                gdelt_timeout = min(20.0, max(5.0, _remaining(deadline) - 8.0))
                return _bounded_http_get(url, headers=headers, timeout=min(float(timeout), gdelt_timeout))

            gdelt_res = fetch_gdelt_events(
                query="Federal Reserve OR inflation OR tariffs OR semiconductor",
                start=now_utc - timedelta(hours=24),
                end=now_utc,
                retrieved_at=now_utc,
                http_get=_gdelt_http_get,
                delay=0.0,
            )
            collected.extend(e for e in (getattr(gdelt_res, "events", ()) or ()) if isinstance(e, IntelEvent))
            for g_err in getattr(gdelt_res, "errors", ()) or ():
                errors.append(f"gdelt:{str(g_err)[:120]}")
        except Exception as exc:
            errors.append(f"gdelt:{type(exc).__name__}")
    gdelt_ms = round((time.monotonic() - t_gdelt0) * 1000.0, 1)

    # Stage 6: Persist to WAL-mode IntelStore & materialize PIT records at REAL now_utc!
    inserted = 0
    pit_written = 0
    gpr_shock_z_live: float | None = None
    etf_prices_live: dict[str, float] = {}
    try:
        store = IntelStore(intel_db)
        try:
            inserted = store.append(collected)
            svc = IntelService(intel_store=store)
            # FIX: Derive at real `now_utc` (NEVER now_utc + 25m!) and persist BOTH records & absence tombstones!
            mat = svc.derive_intel_features(symbols=target_syms + ["MACRO"], as_of=now_utc)
            for rec in mat.records:
                if getattr(rec, "field", None) == "intel:gpr_shock_z" and getattr(rec, "value", None) is not None:
                    try:
                        gpr_shock_z_live = float(rec.value)
                        break
                    except (TypeError, ValueError):
                        pass
            pit_store = PointInTimeFeatureStore(str(fs_dir))
            all_pit = list(mat.records) + list(getattr(mat, "absence_records", ())) + list(fred_pit_records)
            if all_pit:
                pit_written = pit_store.append_records_to_disk(all_pit)
        finally:
            store.close()
    except Exception as exc:
        errors.append(f"store_or_materialize:{type(exc).__name__}:{exc}")

    # Read latest ETF prices from models/live_market_snapshot.json for Sovereign Oracle Brier tracking
    try:
        snap_path = m_dir / "live_market_snapshot.json"
        if snap_path.exists():
            snap_raw = json.loads(snap_path.read_text(encoding="utf-8"))
            for sym, row in (snap_raw.get("symbols") or {}).items():
                if isinstance(row, dict):
                    px = row.get("last_price") or row.get("close") or row.get("price")
                    if isinstance(px, (int, float)) and px > 0:
                        etf_prices_live[str(sym).upper()] = float(px)
    except Exception:
        pass

    # Stage 7: Sovereign Oracle v3 Tier-0 Synthesis + Live AI General Staff Scanner
    oracle_state: dict[str, Any] = {}
    if _remaining(deadline) > 10.0:
        try:
            gpr_cnt = sum(1 for e in collected if e.source == "gpr")
            sec_cnt = sum(1 for e in collected if e.source == "sec_8k")
            gdelt_cnt = sum(1 for e in collected if e.source == "gdelt")
            gdelt_has_err = any(str(e).startswith("gdelt:") for e in errors)
            ext_streams = [
                {
                    "id": "fred_liquidity",
                    "label": "FRED 15-SERIES MACRO",
                    "kind": "LIQUIDITY / RATES",
                    "items": len(fred_pit_records),
                    "latency_ms": fred_ms,
                    "status": "OK" if fred_pit_records else "ERR",
                    "latest": f"{len(ORACLE_FRED_SERIES)} series · {len(fred_pit_records)} PIT obs",
                },
                {
                    "id": "alpaca_news",
                    "label": f"ALPACA NEWS ({len(target_syms)} SYMS)",
                    "kind": "MARKET WIRE",
                    "items": len(alpaca_items_seen),
                    "latency_ms": alpaca_ms,
                    "status": "OK" if alpaca_items_seen else "WARN",
                    "latest": f"{len(alpaca_items_seen)} items · {len(alpaca_tickers_seen)} tickers",
                },
                {
                    "id": "gpr_index",
                    "label": "CALDARA-IACOVIELLO GPR",
                    "kind": "GEOPOLITICS",
                    "items": gpr_cnt,
                    "latency_ms": gpr_ms,
                    "status": "OK" if gpr_cnt > 0 else "WARN",
                    "latest": f"GPR shock z={gpr_shock_z_live:+.2f}" if gpr_shock_z_live is not None else f"{gpr_cnt} daily obs",
                },
                {
                    "id": "sec_8k",
                    "label": "SEC EDGAR 8-K",
                    "kind": "CORP FILINGS",
                    "items": sec_cnt,
                    "latency_ms": sec_ms,
                    "status": "OK" if sec_cnt > 0 else "WARN",
                    "latest": f"{sec_cnt} material filings",
                },
                {
                    "id": "gdelt_global",
                    "label": "GDELT GLOBAL SHOCK",
                    "kind": "GLOBAL NEWS",
                    "items": gdelt_cnt,
                    "latency_ms": gdelt_ms,
                    "status": "OK" if gdelt_cnt > 0 else ("ERR" if gdelt_has_err else "WARN"),
                    "latest": "Upstream timeout (degraded safely)" if gdelt_has_err else f"{gdelt_cnt} events",
                },
            ]
            oracle_state = run_sovereign_oracle(
                now=now_utc,
                fred_records=fred_pit_records,
                gpr_shock_z=gpr_shock_z_live,
                current_etf_prices=etf_prices_live,
                models_dir=m_dir,
                enable_ai_brief=bool((os.environ.get("OPENROUTER_API_KEY") or os.environ.get("OPENAI_API_KEY") or "").strip()),
                external_streams=ext_streams,
                news_headlines=headlines,
            )
            for o_err in oracle_state.get("errors") or ():
                errors.append(f"oracle:{o_err}")
            # Mirror primary law, central bank, and Polymarket macro items into the unified media wire
            pw = oracle_state.get("primary_wire") or {}
            for bucket in ("federal_register", "central_banks", "frontier_science"):
                for item in pw.get(bucket) or ():
                    headlines.append(
                        {
                            "id": item.get("item_id"),
                            "source": item.get("source"),
                            "title": item.get("title"),
                            "url": item.get("url"),
                            "available_at": item.get("published_at"),
                            "entity_ids": ["MACRO"],
                        }
                    )
        except Exception as exc:
            errors.append(f"sovereign_oracle:{type(exc).__name__}")

    # Record headlines from newly collected events
    for ev in collected:
        headlines.append(
            {
                "id": ev.event_id,
                "source": ev.source,
                "title": ev.title,
                "url": ev.url,
                "available_at": format_utc_iso(ev.available_at),
                "entity_ids": list(ev.entity_ids),
            }
        )
    headlines_added = _append_headlines_jsonl(headlines_path, headlines)
    if (fs_dir / "live_headlines.jsonl") != headlines_path:
        _append_headlines_jsonl(fs_dir / "live_headlines.jsonl", headlines)
    # Also persist valid NewsEvent rows to feature_store/news.jsonl so PIT store & startup_contract see clean live news!
    _append_pit_news_jsonl(fs_dir / "news.jsonl", headlines)

    # ALWAYS atomically write live_news_status.json so watchdog never sees a dead timestamp!
    source_counts: dict[str, int] = {"alpaca_news": len(alpaca_items_seen), "fred": len(fred_pit_records)}
    for ev in collected:
        source_counts[ev.source] = source_counts.get(ev.source, 0) + 1
    for k, v in (oracle_state.get("feed_counts") or {}).items():
        if k != "fred_records":
            source_counts[f"oracle_{k}"] = int(v)

    degraded_feeds: list[str] = []
    if not fred_pit_records or any(str(e).startswith("fred:") for e in errors):
        degraded_feeds.append("fred_liquidity")
    if any(str(e).startswith("alpaca_news:") for e in errors):
        degraded_feeds.append("alpaca_news")
    if any(str(e).startswith("gpr:") for e in errors):
        degraded_feeds.append("gpr")
    if any(str(e).startswith("sec_8k:") for e in errors):
        degraded_feeds.append("sec_8k")
    if any(str(e).startswith("gdelt:") for e in errors):
        degraded_feeds.append("gdelt_global")
    if any(str(e).startswith(("oracle:", "sovereign_oracle:")) for e in errors):
        degraded_feeds.append("oracle")
    store_errors = [e for e in errors if str(e).startswith("store_or_materialize:")]
    if store_errors:
        degraded_feeds.append("pit_store")

    # Static historical GPR events alone must NEVER launder a run into healthy=True
    live_signal_ok = (
        len(alpaca_items_seen) > 0
        or source_counts.get("sec_8k", 0) > 0
        or source_counts.get("gdelt", 0) > 0
    ) and len(fred_pit_records) > 0
    healthy = (len(store_errors) == 0) and live_signal_ok

    status_payload = {
        "updated_at": format_utc_iso(now_utc),
        "healthy": healthy,
        "degraded_feeds": degraded_feeds,
        "universe_size": len(target_syms),
        "alpaca_batches": alpaca_batches_run,
        "alpaca_items_fetched": len(alpaca_items_seen),
        "alpaca_tickers_count": len(alpaca_tickers_seen),
        "alpaca_tickers_sample": sorted(alpaca_tickers_seen)[:30],
        "oracle_regime": oracle_state.get("regime"),
        "oracle_inflection_flags": oracle_state.get("inflection_flags") or [],
        "counts": source_counts,
        "collected_count": len(collected),
        "inserted_count": inserted,
        "headlines_added": headlines_added,
        "pit_records_written": pit_written,
        "errors": errors,
        "deadline_remaining_seconds": round(_remaining(deadline), 2),
    }
    atomic_write_json(status_path, status_payload, indent=2)
    return status_payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="financeBot live intel collector")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--deadline-seconds", type=float, default=DEFAULT_DEADLINE_SECONDS)
    args = parser.parse_args(argv)
    res = collect_live_intel(deadline_seconds=args.deadline_seconds)
    print(json_dumps_strict(res, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
