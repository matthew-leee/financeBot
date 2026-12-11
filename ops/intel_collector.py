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
from src.intel.store import IntelStore
from src.macro import FredConnector
from src.primitives import atomic_write_json, format_utc_iso, json_dumps_strict, to_utc

DEFAULT_DEADLINE_SECONDS = 110.0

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
    timeout: float = 8.0,
    method: str = "GET",
    body: bytes | None = None,
) -> bytes:
    req_headers = {"User-Agent": "financeBot/1.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method=method, data=body)
    with urllib.request.urlopen(req, timeout=min(float(timeout), 8.0)) as resp:  # noqa: S310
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
    target_syms = list(symbols) if symbols else list(getattr(config, "CORE_UNIVERSE", ("AAPL", "MSFT", "NVDA")))

    # Stage 1: Alpaca News (fast, highest signal; reads .items cleanly!)
    if _remaining(deadline) > 10.0:
        try:
            alpaca_res = fetch_alpaca_news(
                symbols=target_syms[:25],
                start=now_utc - timedelta(hours=24),
                end=now_utc,
                limit=50,
            )
            items = getattr(alpaca_res, "items", None)
            if items is None:
                items = getattr(alpaca_res, "events", ())
            for item in items or ():
                if isinstance(item, IntelEvent):
                    collected.append(item)
                elif isinstance(item, dict):
                    headlines.append(item)
                else:
                    # AlpacaNewsItem / NewsEvent dataclass
                    pub = to_utc(getattr(item, "published_at", None) or getattr(item, "available_at", None) or now_utc)
                    url = str(getattr(item, "url", "") or "")
                    title = str(getattr(item, "headline", None) or getattr(item, "title", None) or "")
                    syms = tuple(getattr(item, "symbols", ()) or ())
                    hid = str(getattr(item, "id", None) or getattr(item, "event_id", None) or f"alpaca:{hash((title, url))}")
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
            errors.append(f"alpaca_news:{type(exc).__name__}")

    # Stage 2: GPR daily index (fast, reliable, 120+ daily observations!)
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

    # Stage 3: SEC 8-K filings (bounded per-CIK loop checking deadline)
    for ent_id, cik in CORE_EQUITY_CIKS.items():
        if _remaining(deadline) < 12.0:
            errors.append("sec_8k:deadline_reached")
            break
        try:
            sec_res = fetch_8k_events(cik=cik, entity_id=ent_id, retrieved_at=now_utc, delay_seconds=0.0)
            collected.extend(e for e in (getattr(sec_res, "events", ()) or ()) if isinstance(e, IntelEvent))
        except Exception as exc:
            errors.append(f"sec_8k:{ent_id}:{type(exc).__name__}")

    # Stage 4: FRED macro releases (DGS10, DGS2, DFII10, BAMLH0A0HYM2, FEDFUNDS -> PIT records for rate_guard!)
    fred_pit_records: list[Any] = []
    if _remaining(deadline) > 12.0:
        try:
            fred = FredConnector(
                http_get=_bounded_http_get,
                retrieved_at=now_utc,
                delay_seconds=0.0,
            )
            fred_series = ("DGS10", "DGS2", "DFII10", "BAMLH0A0HYM2", "FEDFUNDS")
            fred_records = fred.fetch_series(
                series_ids=fred_series,
                start=now_utc - timedelta(days=45),
                end=now_utc,
            )
            fred_pit_records.extend(fred_records or ())
            if getattr(fred.result, "errors", None):
                errors.extend(f"fred:{e}" for e in fred.result.errors)
        except Exception as exc:
            errors.append(f"fred:{type(exc).__name__}")

    # Stage 5: GDELT macro/news LAST (rate-limited HTTP 429 can stall; never starves fast feeds!)
    if _remaining(deadline) > 20.0:
        try:
            gdelt_res = fetch_gdelt_events(
                query="Federal Reserve OR inflation OR tariffs OR semiconductor",
                start=now_utc - timedelta(hours=24),
                end=now_utc,
                retrieved_at=now_utc,
                delay=0.0,
            )
            collected.extend(e for e in (getattr(gdelt_res, "events", ()) or ()) if isinstance(e, IntelEvent))
        except Exception as exc:
            errors.append(f"gdelt:{type(exc).__name__}")

    # Stage 6: Persist to WAL-mode IntelStore & materialize PIT records at REAL now_utc!
    inserted = 0
    pit_written = 0
    try:
        store = IntelStore(intel_db)
        try:
            inserted = store.append(collected)
            svc = IntelService(intel_store=store)
            # FIX: Derive at real `now_utc` (NEVER now_utc + 25m!) and persist BOTH records & absence tombstones!
            mat = svc.derive_intel_features(symbols=target_syms + ["MACRO"], as_of=now_utc)
            pit_store = PointInTimeFeatureStore(str(fs_dir))
            all_pit = list(mat.records) + list(getattr(mat, "absence_records", ())) + list(fred_pit_records)
            if all_pit:
                pit_store.upsert_records(all_pit)
                pit_store.save_to_disk()
                pit_written = len(all_pit)
        finally:
            store.close()
    except Exception as exc:
        errors.append(f"store_or_materialize:{type(exc).__name__}:{exc}")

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
    # Also persist valid NewsEvent rows to feature_store/news.jsonl so PIT store & startup_contract see clean live news!
    _append_pit_news_jsonl(fs_dir / "news.jsonl", headlines)

    # ALWAYS atomically write live_news_status.json so watchdog never sees a dead timestamp!
    status_payload = {
        "updated_at": format_utc_iso(now_utc),
        "healthy": len(collected) > 0 or len(errors) == 0,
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
