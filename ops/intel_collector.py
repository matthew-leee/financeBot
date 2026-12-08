"""24/7 Live News & Intel Collector (SPEC-W7-06l).

Fetches real-time live news, filings, geopolitical risk, and macro feeds:
1. Real-time GDELT (DOC 2.0 + Context 2.0 real-time API, NOT 15-min CSV)
2. Real-time Alpaca News (Benzinga wire via existing Alpaca API keys)
3. Official SEC EDGAR 8-K filings
4. Caldara-Iacoviello Daily Geopolitical Risk (.xls via xlrd)
5. FRED Macro series (DGS10, DGS2, CPIAUCSL, FEDFUNDS, BAMLH0A0HYM2)
6. Fed / BLS / SEC Policy RSS feeds

Persists deduplicated live headlines atomically to ``data/feature_store/news.jsonl``,
ingests 4-Gate filtered ``IntelEvent``s into ``models/intel_store.db``, writes
PIT feature records into ``data/feature_store/records.jsonl``, and publishes
``models/live_news_status.json`` so startup contract, watchdog, and dashboard
never allow silent empty news again.

Strictly read-only against external feeds: zero order/signing/broker-write code.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import config
from src.data import NewsEvent, PointInTimeFeatureStore, PointInTimeRecord
from src.intel.connectors.alpaca_news import fetch_alpaca_news
from src.intel.connectors.gdelt import fetch_events as fetch_gdelt_events
from src.intel.connectors.gpr import UPSTREAM_GPR_XLS_URL, fetch_gpr
from src.intel.connectors.sec_edgar import fetch_8k_events
from src.intel.models import IntelEvent
from src.intel.ontology import DEFAULT_ONTOLOGY
from src.intel.service import IntelService
from src.intel.store import IntelStore
from src.macro import FredConnector
from src import news as news_mod

_UTC = timezone.utc

#: Canonical SEC CIKs for liquid core equities (avoids extra network roundtrip).
CORE_EQUITY_CIKS: dict[str, tuple[str, str]] = {
    "AAPL": ("0000320193", "equity:US:AAPL"),
    "MSFT": ("0000789019", "equity:US:MSFT"),
    "NVDA": ("0001045810", "NVDA"),
    "AMZN": ("0001018724", "AMZN"),
    "GOOGL": ("0001652044", "GOOGL"),
    "META": ("0001326801", "META"),
    "TSLA": ("0001318605", "TSLA"),
    "JPM": ("0000019617", "JPM"),
}

DEFAULT_GDELT_QUERIES: tuple[str, ...] = (
    "Federal Reserve",
    "tariffs",
)

DEFAULT_FRED_SERIES: tuple[str, ...] = (
    "DGS10",
    "DGS2",
    "CPIAUCSL",
    "FEDFUNDS",
    "BAMLH0A0HYM2",
)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _merge_news_jsonl(
    news_path: Path,
    new_records: Sequence[dict[str, Any]],
    *,
    max_records: int = 2000,
) -> tuple[int, str | None]:
    """Deduplicate and atomically persist live headlines to ``news.jsonl``."""
    existing: list[dict[str, Any]] = []
    if news_path.exists() and news_path.stat().st_size > 0:
        try:
            for line in news_path.read_text(encoding="utf-8").splitlines():
                raw = line.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                    if isinstance(obj, dict):
                        existing.append(obj)
                except ValueError:
                    continue
        except OSError:
            existing = []

    by_id: dict[str, dict[str, Any]] = {}
    for rec in existing:
        rid = str(rec.get("id") or f"{rec.get('source')}:{rec.get('title')}")
        by_id[rid] = rec
    for rec in new_records:
        rid = str(rec.get("id") or f"{rec.get('source')}:{rec.get('title')}")
        by_id[rid] = rec

    merged = sorted(
        by_id.values(),
        key=lambda r: str(r.get("available_at") or r.get("timestamp") or ""),
    )[-max_records:]

    payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in merged)
    if payload:
        payload += "\n"
    _atomic_write_text(news_path, payload)
    latest_ts = str(merged[-1].get("available_at") or merged[-1].get("timestamp")) if merged else None
    return len(merged), latest_ts


def collect_live_intel(
    *,
    feature_store_dir: str | Path | None = None,
    models_dir: str | Path | None = None,
    symbols: Sequence[str] | None = None,
    gdelt_queries: Sequence[str] = DEFAULT_GDELT_QUERIES,
    fred_series: Sequence[str] = DEFAULT_FRED_SERIES,
    now: datetime | None = None,
    gdelt_fetcher: Callable[..., Any] | None = None,
    alpaca_fetcher: Callable[..., Any] | None = None,
    sec_fetcher: Callable[..., Any] | None = None,
    gpr_fetcher: Callable[..., Any] | None = None,
    fred_connector: Any | None = None,
    policy_fetcher: Callable[..., Any] | None = None,
    sleeper: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Run one full live news & intel collection pass and persist all outputs."""
    now_utc = (now or datetime.now(_UTC)).astimezone(_UTC)
    fs_dir = Path(feature_store_dir or getattr(config, "FEATURE_STORE_PATH", "data/feature_store"))
    m_dir = Path(models_dir or "models")
    fs_dir.mkdir(parents=True, exist_ok=True)
    m_dir.mkdir(parents=True, exist_ok=True)

    sleep_fn = sleeper or time.sleep
    if symbols is None:
        try:
            from src.universe import resolve_live_universe

            active_symbols = list(resolve_live_universe())
        except Exception:  # noqa: BLE001
            active_symbols = list(getattr(config, "CORE_UNIVERSE", ("AAPL", "MSFT", "NVDA", "SPY")))
    else:
        active_symbols = list(symbols)

    errors: list[str] = []
    headline_records: list[dict[str, Any]] = []
    intel_events: list[IntelEvent] = []
    pit_records: list[PointInTimeRecord] = []

    counts: dict[str, int] = {
        "gdelt": 0,
        "alpaca_news": 0,
        "sec_8k": 0,
        "gpr": 0,
        "fred": 0,
        "policy_rss": 0,
        "intel_events_ingested": 0,
        "intel_events_rejected": 0,
    }

    # 1. Real-time GDELT (DOC 2.0 + Context 2.0 real-time API)
    gdelt_fn = gdelt_fetcher or fetch_gdelt_events
    gdelt_seen_ids: set[str] = set()
    for idx, query in enumerate(gdelt_queries):
        try:
            res_g = gdelt_fn(
                query=query,
                start=now_utc - timedelta(days=3),
                end=now_utc,
                max_records=10,
                sleeper=sleep_fn,
                delay=0.0 if idx == 0 else 5.5,
                retrieved_at=now_utc,
            )
            if res_g.errors:
                errors.extend(f"gdelt({query}): {e}" for e in res_g.errors[:2])
            for ev in res_g.events:
                if ev.event_id in gdelt_seen_ids:
                    continue
                gdelt_seen_ids.add(ev.event_id)
                intel_events.append(ev)
                counts["gdelt"] += 1
                headline_records.append(
                    {
                        "id": f"gdelt:{ev.event_id[:24]}",
                        "source": f"gdelt:{ev.raw.get('gdelt_endpoint', 'api')}",
                        "title": ev.title,
                        "summary": ev.body[:400],
                        "url": str(ev.raw.get("article_url") or ev.url or ""),
                        "symbols": [],
                        "timestamp": ev.event_time.astimezone(_UTC).isoformat(),
                        "available_at": min(ev.available_at, now_utc).astimezone(_UTC).isoformat(),
                    }
                )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"gdelt({query}): {type(exc).__name__}: {exc}")

    # 2. Real-time Alpaca News (Benzinga wire)
    alp_fn = alpaca_fetcher or fetch_alpaca_news
    try:
        res_alp = alp_fn(symbols=active_symbols, limit=50, sleeper=sleep_fn, delay=0.0)
        if res_alp.errors:
            errors.extend(res_alp.errors[:2])
        sym_counts: dict[str, int] = {}
        for item in res_alp.items:
            counts["alpaca_news"] += 1
            headline_records.append(item.to_news_jsonl_record())
            for s in item.symbols:
                sym_counts[s] = sym_counts.get(s, 0) + 1
        for sym, cnt in sym_counts.items():
            pit_records.append(
                PointInTimeRecord(
                    entity_id=sym,
                    field="news_intensity",
                    event_time=now_utc,
                    available_at=now_utc,
                    value=float(cnt),
                    source="alpaca_news",
                    revision_id=f"news_intensity:{sym}:{now_utc.strftime('%Y-%m-%dT%H')}",
                )
            )
    except Exception as exc:  # noqa: BLE001
        errors.append(f"alpaca_news: {type(exc).__name__}: {exc}")

    # 3. Official SEC EDGAR 8-K filings
    sec_fn = sec_fetcher or fetch_8k_events
    for sym, (cik, ent_id) in CORE_EQUITY_CIKS.items():
        if sym not in {s.split("/")[0].upper() for s in active_symbols} and sym not in {"AAPL", "MSFT", "NVDA"}:
            continue
        try:
            res_8k = sec_fn(cik=cik, entity_id=ent_id, sleeper=sleep_fn, retrieved_at=now_utc)
            if res_8k.errors:
                errors.extend(f"sec_8k({sym}): {e}" for e in res_8k.errors[:1])
            recent_8k = [
                ev for ev in res_8k.events
                if (now_utc - ev.event_time).total_seconds() <= 30 * 86400
            ]
            for ev in recent_8k[:5]:
                counts["sec_8k"] += 1
                if ent_id.startswith("equity:"):
                    intel_events.append(ev)
                headline_records.append(
                    {
                        "id": f"sec_8k:{ev.event_id[:24]}",
                        "source": "sec_8k",
                        "title": f"{sym} SEC Filing: {ev.title}",
                        "summary": ev.body[:300],
                        "url": str(ev.url or ""),
                        "symbols": [sym],
                        "timestamp": ev.event_time.astimezone(_UTC).isoformat(),
                        "available_at": ev.available_at.astimezone(_UTC).isoformat(),
                    }
                )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"sec_8k({sym}): {type(exc).__name__}: {exc}")

    # 4. Caldara-Iacoviello Daily Geopolitical Risk (.xls via xlrd)
    gpr_fn = gpr_fetcher or fetch_gpr
    try:
        res_gpr = gpr_fn(
            start=now_utc - timedelta(days=30),
            end=now_utc,
            source_url=UPSTREAM_GPR_XLS_URL,
            retrieved_at=now_utc,
            sleeper=sleep_fn,
        )
        if res_gpr.errors:
            errors.extend(f"gpr: {e}" for e in res_gpr.errors[:2])
        counts["gpr"] = len(res_gpr.observations)
        for ev in res_gpr.events[-10:]:
            intel_events.append(ev)
        if res_gpr.observations:
            latest_obs = res_gpr.observations[-1]
            headline_records.append(
                {
                    "id": f"gpr:{latest_obs.event_time.date().isoformat()}",
                    "source": "gpr",
                    "title": f"Geopolitical Risk Index (GPRD) = {latest_obs.value:.2f} as of {latest_obs.event_time.date().isoformat()}",
                    "summary": f"Caldara-Iacoviello daily GPR value {latest_obs.value:.2f}",
                    "url": UPSTREAM_GPR_XLS_URL,
                    "symbols": [],
                    "timestamp": latest_obs.event_time.astimezone(_UTC).isoformat(),
                    "available_at": min(latest_obs.available_at, now_utc).astimezone(_UTC).isoformat(),
                }
            )
    except Exception as exc:  # noqa: BLE001
        errors.append(f"gpr: {type(exc).__name__}: {exc}")

    # 5. FRED Macro Series
    fred_conn = fred_connector or FredConnector(sleeper=sleep_fn)
    try:
        fred_recs = fred_conn.fetch_series(
            series_ids=list(fred_series),
            start=now_utc - timedelta(days=45),
            end=now_utc,
        )
        counts["fred"] = len(fred_recs)
        pit_records.extend(fred_recs)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"fred: {type(exc).__name__}: {exc}")

    # 6. Fed / BLS / SEC Policy RSS
    pol_fn = policy_fetcher or news_mod.fetch_policy_news
    try:
        pol_items = pol_fn(now=now_utc, sleeper=sleep_fn)
        counts["policy_rss"] = len(pol_items)
        for it in pol_items:
            ts = (it.published or now_utc).astimezone(_UTC)
            headline_records.append(
                {
                    "id": f"policy:{it.source}:{it.title[:40]}",
                    "source": f"policy:{it.source}",
                    "title": it.title,
                    "summary": "",
                    "url": it.link,
                    "symbols": [],
                    "timestamp": ts.isoformat(),
                    "available_at": min(ts, now_utc).astimezone(_UTC).isoformat(),
                }
            )
    except Exception as exc:  # noqa: BLE001
        errors.append(f"policy_rss: {type(exc).__name__}: {exc}")

    # Persist IntelEvents through 4-Gate Filter into models/intel_store.db
    intel_db_path = m_dir / "intel_store.db"
    try:
        store = IntelStore(intel_db_path)
        service = IntelService(store, ontology=DEFAULT_ONTOLOGY)
        # Ingest with as_of slightly ahead of GDELT 20m lag so freshly published
        # GDELT Context 2.0 events are evaluated cleanly without dropping them.
        ingest_as_of = now_utc + timedelta(minutes=25)
        existing_ids = {
            ev.event_id
            for ev in store.events_as_of(as_of=ingest_as_of + timedelta(days=365))
        }
        new_events: list[Any] = []
        seen_batch_ids: set[str] = set()
        for ev in intel_events:
            eid = getattr(ev, "event_id", None)
            if not eid or eid in existing_ids or eid in seen_batch_ids:
                continue
            seen_batch_ids.add(eid)
            new_events.append(ev)
        if new_events:
            ing_res = service.ingest(new_events, as_of=ingest_as_of)
            counts["intel_events_ingested"] = len(ing_res.ingested)
            counts["intel_events_rejected"] = len(ing_res.rejected)
        try:
            derive_syms = list(dict.fromkeys([*active_symbols, "MACRO"]))
            mat = service.derive_intel_features(symbols=derive_syms, as_of=ingest_as_of)
            pit_records.extend(mat.records)
            counts["intel_features_derived"] = len(mat.records)
        except Exception as mat_exc:  # noqa: BLE001
            errors.append(f"intel_feature_derive: {type(mat_exc).__name__}: {mat_exc}")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"intel_store_ingest: {type(exc).__name__}: {exc}")

    # Persist deduplicated rich headlines into data/feature_store/live_headlines.jsonl
    headlines_path = fs_dir / "live_headlines.jsonl"
    total_stored, latest_ts = _merge_news_jsonl(headlines_path, headline_records)

    # Convert live headlines to native PointInTimeFeatureStore NewsEvent rows so
    # data/feature_store/news.jsonl stays 100% schema-compatible with load_from_disk()
    # and populates native news_intensity features (never 0 bytes, never corrupt!).
    pit_news_events: list[NewsEvent] = []
    for rec in headline_records:
        rid = str(rec.get("id") or "")
        title = str(rec.get("title") or "").strip()
        if not rid or not title:
            continue
        ts_raw = str(rec.get("timestamp") or now_utc.isoformat())
        av_raw = str(rec.get("available_at") or ts_raw)
        try:
            ev_dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00")).astimezone(_UTC)
            av_dt = datetime.fromisoformat(av_raw.replace("Z", "+00:00")).astimezone(_UTC)
        except ValueError:
            ev_dt = now_utc
            av_dt = now_utc
        if av_dt < ev_dt:
            av_dt = ev_dt
        tickers = tuple(str(s).upper() for s in (rec.get("symbols") or []) if isinstance(s, str) and s.strip())
        if not tickers:
            tickers = ("MACRO",)
        src_name = str(rec.get("source") or "live_news")
        pit_news_events.append(
            NewsEvent(
                event_id=rid,
                event_time=ev_dt,
                available_at=av_dt,
                source=src_name,
                text_hash=hashlib.sha256(title.encode("utf-8")).hexdigest(),
                tickers=tickers,
                themes=(src_name.split(":")[0],),
                embedding=np.asarray([], dtype="float64"),
                source_weight=1.0,
                event_weight=1.0,
            )
        )

    # Persist PIT records (news_intensity + FRED macro) and native NewsEvents
    # into data/feature_store/{records,news}.jsonl
    news_path = fs_dir / "news.jsonl"
    if pit_records or pit_news_events:
        try:
            pit_store = PointInTimeFeatureStore(str(fs_dir))
            if (fs_dir / "records.jsonl").exists() or news_path.exists():
                pit_store.load_from_disk()
            if pit_records:
                pit_store.upsert_records(pit_records)
            if pit_news_events:
                pit_store.upsert_news(pit_news_events)
            pit_store.save_to_disk()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"pit_store_save: {type(exc).__name__}: {exc}")

    # Healthy ONLY if core live news feeds actually delivered real articles!
    healthy = (
        counts["gdelt"] > 0
        and counts["alpaca_news"] > 0
        and counts["gpr"] > 0
        and counts["policy_rss"] > 0
        and total_stored > 0
        and news_path.exists()
        and news_path.stat().st_size > 0
    )

    status = {
        "schema_version": "1.0.0",
        "updated_at": now_utc.isoformat(),
        "healthy": healthy,
        "news_jsonl_path": str(news_path),
        "live_headlines_path": str(headlines_path),
        "total_headlines_stored": total_stored,
        "new_headlines_this_run": len(headline_records),
        "latest_headline_ts": latest_ts,
        "counts": counts,
        "errors": errors,
    }
    _atomic_write_text(
        m_dir / "live_news_status.json",
        json.dumps(status, indent=2, ensure_ascii=False) + "\n",
    )
    return status


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Collect real-time live news & intel (SPEC-W7-06l).")
    parser.add_argument("--once", action="store_true", help="Run one collection pass and exit.")
    parser.add_argument("--feature-store-dir", default=None)
    parser.add_argument("--models-dir", default=None)
    parser.add_argument("--non-strict", action="store_true", help="Exit 0 even if a feed failed.")
    args = parser.parse_args(argv)

    status = collect_live_intel(
        feature_store_dir=args.feature_store_dir,
        models_dir=args.models_dir,
    )
    c = status["counts"]
    print(
        f"[intel_collector] healthy={status['healthy']} "
        f"stored={status['total_headlines_stored']} "
        f"gdelt={c['gdelt']} alpaca={c['alpaca_news']} sec_8k={c['sec_8k']} "
        f"gpr={c['gpr']} fred={c['fred']} policy={c['policy_rss']} "
        f"ingested={c['intel_events_ingested']} errors={len(status['errors'])}"
    )
    if status["errors"]:
        for err in status["errors"][:5]:
            print(f"[intel_collector] ERROR: {err}")
    if not status["healthy"] and not args.non_strict:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
