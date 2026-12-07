"""Read-only post-cutoff Polymarket historical PIT dataset fetcher (SPEC-W7-06k).

Fetches genuinely resolved binary Polymarket markets strictly AFTER verified
OpenRouter model release dates so post-cutoff LLM backtesting is leakage-proof:

- ``deepseek/deepseek-v4.1-flash-1017``: released 2026-10-17T08:27:04Z -> hard
  floor ``2026-10-18T00:00:00+00:00``.
- ``meta/muse-ember``: released 2026-11-09T18:07:28Z -> hard floor
  ``2026-11-10T00:00:00+00:00``.

Strictly read-only: validates every Polymarket URL against
``src.venues.polymarket_paper.validate_polymarket_url``, uses zero signing or
order-submission code, and optionally attaches strictly point-in-time GDELT
headlines (``published_at <= decision_time`` and ``available_at <= decision_time``).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from src.intel.connectors.gdelt import (
    GDELT_MIN_REQUEST_INTERVAL_SECONDS,
    TRUSTED_GDELT_DOMAINS,
    GdeltFetchResult,
    fetch_events as fetch_gdelt_events,
)
from src.venues.polymarket_paper import (
    POLYMARKET_GLOBAL_CATEGORY_RATES,
    validate_polymarket_url,
)

DATASET_SCHEMA_VERSION = "1.0.0"
DATA_PROVENANCE_REAL = "real_market_history"
GAMMA_MARKETS_URL = "https://gamma-api.polymarket.com/markets"
CLOB_PRICES_HISTORY_URL = "https://clob.polymarket.com/prices-history"

_UTC = timezone.utc

#: Hard leakage-free floor timestamps derived from verified OpenRouter public
#: ``created`` release timestamps (never self-reported model cutoff claims).
MODEL_HARD_CUTOFF_UTC: dict[str, datetime] = {
    "deepseek/deepseek-v4.1-flash-1017": datetime(2026, 10, 18, 0, 0, 0, tzinfo=_UTC),
    "meta/muse-ember": datetime(2026, 11, 10, 0, 0, 0, tzinfo=_UTC),
}

MODEL_RELEASE_METADATA: dict[str, dict[str, str]] = {
    "deepseek/deepseek-v4.1-flash-1017": {
        "openrouter_created_utc": "2026-10-17T08:27:04+00:00",
        "openrouter_created_unix": "1792225624",
        "hard_cutoff_utc": "2026-10-18T00:00:00+00:00",
        "evidence": "OpenRouter public model catalog `created` timestamp; day-after UTC floor.",
    },
    "meta/muse-ember": {
        "openrouter_created_utc": "2026-11-09T18:07:28+00:00",
        "openrouter_created_unix": "1794247648",
        "hard_cutoff_utc": "2026-11-10T00:00:00+00:00",
        "evidence": "OpenRouter public model catalog `created` timestamp; day-after UTC floor.",
    },
}

VALID_TOPICS: frozenset[str] = frozenset(
    {"macro_politics_tech", "crypto", "sports_esports", "other"}
)

_STOPWORDS: frozenset[str] = frozenset(
    {
        "will", "the", "a", "an", "of", "in", "on", "at", "to", "for", "by",
        "be", "is", "are", "was", "were", "has", "have", "had", "do", "does",
        "did", "before", "after", "between", "under", "over", "above", "below",
        "or", "and", "not", "this", "that", "from", "with", "into", "than",
        "more", "less", "any", "all", "what", "who", "when", "where", "which",
        "november", "december", "october", "january", "february", "march",
        "april", "june", "july", "august", "september", "2025", "2026", "2027",
        "yes", "no", "win", "beat", "end", "day", "week", "month", "year",
        "market", "price", "reach", "hit", "close", "resolve", "polymarket",
    }
)

_SPORTS_RE = re.compile(
    r"(?:\bvs\.?\b|\bnba\b|\bnfl\b|\bnhl\b|\bmlb\b|\bufc\b|\bmma\b|\bfifa\b|"
    r"\buefa\b|\bepl\b|\bpremier league\b|\bchampions league\b|\bla liga\b|"
    r"\bserie a\b|\bbundesliga\b|\bncaa\b|\bcollege football\b|\bsuper bowl\b|"
    r"\bworld cup\b|\btennis\b|\batp\b|\bwta\b|\bgolf\b|\bpga\b|\bf1\b|"
    r"\bformula 1\b|\bgrand prix\b|\besports?\b|\bcounter-strike\b|\bcs2\b|"
    r"\bdota\b|\bvalorant\b|\bleague of legends\b|\boverwatch\b|\bplayoffs?\b|"
    r"\bspread:\b|\bo/u\b|\bmoneyline\b|\bboxing\b|\bcricket\b|\brugby\b|"
    r"\bmls\b|\bwnba\b|\bnascar\b|\bstanley cup\b|\bworld series\b|"
    r"\bfc\b|\blakers\b|\bceltics\b|\bwarriors\b|\bchiefs\b|\beagles\b|"
    r"\bpatriots\b|\bsteelers\b|\bpackers\b|\bcowboys\b|\bknicks\b|"
    r"\bmap [1-5]\b|\bgame [1-7]\b|\bbo3\b|\bbo5\b)",
    re.IGNORECASE,
)

_CRYPTO_RE = re.compile(
    r"(?:\bbitcoin\b|\bbtc\b|\bethereum\b|\beth\b|\bsolana\b|\bsol\b|\bxrp\b|"
    r"\bripple\b|\bdogecoin\b|\bdoge\b|\bcrypto\b|\bblockchain\b|\bdefi\b|"
    r"\bstablecoin\b|\busdc\b|\busdt\b|\btether\b|\bcoinbase\b|\bbinance\b|"
    r"\bhyperliquid\b|\bpolymarket\b|\bairdrop\b|\btoken\b|\bmemecoin\b|"
    r"\bcardano\b|\bada\b|\bavax\b|\bchainlink\b|\bmonad\b|\bsui\b|\btoncoin\b|"
    r"\blitecoin\b|\bltc\b|\bsatoshi\b|\bhalving\b|\bspot etf\b)",
    re.IGNORECASE,
)

_MACRO_POLITICS_TECH_RE = re.compile(
    r"(?:\bfed\b|\bfederal reserve\b|\bfomc\b|\binterest rate\b|\brate cut\b|"
    r"\brate hike\b|\bcpi\b|\binflation\b|\bgdp\b|\bunemployment\b|\bpayroll\b|"
    r"\bjobs report\b|\btariff\b|\brecession\b|\btreasury\b|\byield\b|"
    r"\bs&p 500\b|\bnasdaq\b|\bdow jones\b|\bstock\b|\bearnings\b|\bipo\b|"
    r"\btrump\b|\bbiden\b|\bharris\b|\bcongress\b|\bsenate\b|\bhouse\b|"
    r"\belection\b|\bpresident\b|\bprime minister\b|\bparliament\b|\bgovernor\b|"
    r"\bmayor\b|\bsupreme court\b|\bwhite house\b|\bshutdown\b|\bbill\b|"
    r"\bceasefire\b|\bsanction\b|\bnato\b|\bukraine\b|\brussia\b|\bchina\b|"
    r"\btaiwan\b|\bisrael\b|\biran\b|\bgaza\b|\bopenai\b|\banthropic\b|"
    r"\bgoogle\b|\bmeta\b|\bapple\b|\bnvidia\b|\bmicrosoft\b|\bamazon\b|"
    r"\btesla\b|\bspacex\b|\bstarship\b|\bgemini\b|\bclaude\b|\bgpt\b|"
    r"\bdeepseek\b|\bllm\b|\bai model\b|\bsemiconductor\b|\bsec\b|\bdoj\b)",
    re.IGNORECASE,
)

_GEOPOLITICS_RE = re.compile(
    r"(?:\bwar\b|\bceasefire\b|\binvasion\b|\bsanction\b|\bnato\b|\bukraine\b|"
    r"\brussia\b|\btaiwan\b|\bisrael\b|\biran\b|\bgaza\b|\bmilitary\b|\bstrike\b)",
    re.IGNORECASE,
)
_ECONOMICS_RE = re.compile(
    r"(?:\bfed\b|\bfederal reserve\b|\bfomc\b|\binterest rate\b|\brate cut\b|"
    r"\bcpi\b|\binflation\b|\bgdp\b|\bunemployment\b|\bpayroll\b|\brecession\b|"
    r"\btariff\b|\bjobs report\b)",
    re.IGNORECASE,
)
_TECH_RE = re.compile(
    r"(?:\bopenai\b|\banthropic\b|\bgoogle\b|\bmeta\b|\bapple\b|\bnvidia\b|"
    r"\bmicrosoft\b|\bamazon\b|\btesla\b|\bspacex\b|\bstarship\b|\bgemini\b|"
    r"\bclaude\b|\bgpt\b|\bdeepseek\b|\bllm\b|\bai\b|\bsoftware\b|\biphone\b)",
    re.IGNORECASE,
)
_FINANCE_RE = re.compile(
    r"(?:\bs&p 500\b|\bnasdaq\b|\bdow jones\b|\bstock\b|\bearnings\b|\bipo\b|"
    r"\bmarket cap\b|\btreasury\b|\byield\b|\boil\b|\bgold\b|\bcrude\b)",
    re.IGNORECASE,
)


def parse_utc_timestamp(value: Any, field_name: str = "timestamp") -> datetime:
    """Parse an ISO-8601 / Gamma UTC timestamp strictly (fail closed on naive)."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"{field_name} must be timezone-aware")
        return value.astimezone(_UTC)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty timestamp string")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    elif re.search(r"[+-]\d{2}$", raw):
        raw = raw + ":00"
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field_name} must carry a timezone offset: {value!r}")
    return parsed.astimezone(_UTC)


def classify_topic(
    question: str,
    slug: str = "",
    description: str = "",
    category: str = "",
) -> str:
    """Deterministic topic bucket classifier (never relies solely on empty Gamma category)."""
    primary_text = f"{question} {slug} {category}".strip()
    full_text = f"{primary_text} {description[:300]}".strip()

    if _SPORTS_RE.search(primary_text):
        return "sports_esports"
    if _CRYPTO_RE.search(primary_text):
        return "crypto"
    if _MACRO_POLITICS_TECH_RE.search(primary_text):
        return "macro_politics_tech"
    if _SPORTS_RE.search(full_text):
        return "sports_esports"
    if _CRYPTO_RE.search(full_text):
        return "crypto"
    if _MACRO_POLITICS_TECH_RE.search(full_text):
        return "macro_politics_tech"
    return "other"


def map_fee_category(topic: str, question: str, slug: str = "") -> str:
    """Map market metadata onto a valid Polymarket Global fee category."""
    text = f"{question} {slug}".strip()
    if topic == "sports_esports":
        cat = "sports"
    elif topic == "crypto":
        cat = "crypto"
    elif topic == "macro_politics_tech":
        if _GEOPOLITICS_RE.search(text):
            cat = "geopolitics"
        elif _ECONOMICS_RE.search(text):
            cat = "economics"
        elif _TECH_RE.search(text):
            cat = "tech"
        elif _FINANCE_RE.search(text):
            cat = "finance"
        else:
            cat = "politics"
    else:
        cat = "culture"
    if cat not in POLYMARKET_GLOBAL_CATEGORY_RATES:
        raise ValueError(f"mapped fee category {cat!r} is not in POLYMARKET_GLOBAL_CATEGORY_RATES")
    return cat


def build_gdelt_query(question: str) -> str:
    """Derive a concise, valid GDELT DOC 2.0 search query from a market question."""
    tokens = re.findall(r"[A-Za-z][A-Za-z0-9]{2,}", question)
    keywords: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        low = tok.lower()
        if low in _STOPWORDS or low in seen:
            continue
        seen.add(low)
        keywords.append(tok)
        if len(keywords) >= 4:
            break
    if not keywords:
        fallback = [t for t in tokens if len(t) >= 3][:3]
        keywords = fallback
    if not keywords:
        return ""
    return " ".join(keywords)


def _parse_json_list(raw: Any) -> list[Any] | None:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        return parsed if isinstance(parsed, list) else None
    return None


def _default_http_get_json(url: str, timeout: float = 30.0) -> Any:
    validate_polymarket_url(url)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "financeBot-post-cutoff-research/1.0 (read-only)",
            "Accept": "application/json",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        raw = resp.read().decode("utf-8")
    return json.loads(raw)


def _extract_binary_market_candidate(
    raw: Mapping[str, Any],
    *,
    cutoff_floor: datetime,
    end_before: datetime,
    min_volume_usd: float,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate and normalize one Gamma market dict; return (candidate, reject_reason)."""
    market_id = str(raw.get("id") or raw.get("conditionId") or "").strip()
    question = str(raw.get("question") or "").strip()
    if not market_id or not question:
        return None, "missing_id_or_question"

    try:
        volume_usd = float(raw.get("volumeNum") if raw.get("volumeNum") is not None else raw.get("volume", 0.0))
    except (TypeError, ValueError):
        return None, "invalid_volume"
    if not math.isfinite(volume_usd) or volume_usd < min_volume_usd:
        return None, "below_min_volume"

    outcomes = _parse_json_list(raw.get("outcomes"))
    outcome_prices = _parse_json_list(raw.get("outcomePrices"))
    clob_tokens = _parse_json_list(raw.get("clobTokenIds"))
    if (
        not outcomes
        or not outcome_prices
        or not clob_tokens
        or len(outcomes) != 2
        or len(outcome_prices) != 2
        or len(clob_tokens) != 2
    ):
        return None, "non_binary_market"

    labels = [str(o).strip().lower() for o in outcomes]
    if set(labels) != {"yes", "no"}:
        return None, "non_yes_no_outcomes"
    yes_idx = labels.index("yes")
    no_idx = labels.index("no")

    try:
        yes_final = float(outcome_prices[yes_idx])
        no_final = float(outcome_prices[no_idx])
    except (TypeError, ValueError):
        return None, "invalid_outcome_prices"
    if not (math.isfinite(yes_final) and math.isfinite(no_final)):
        return None, "invalid_outcome_prices"

    if yes_final >= 0.99 and no_final <= 0.01:
        outcome = 1
    elif no_final >= 0.99 and yes_final <= 0.01:
        outcome = 0
    else:
        return None, "ambiguous_or_unresolved_outcome"

    yes_token_id = str(clob_tokens[yes_idx]).strip()
    no_token_id = str(clob_tokens[no_idx]).strip()
    if not yes_token_id or not no_token_id:
        return None, "missing_token_ids"

    created_raw = raw.get("createdAt")
    resolved_raw = raw.get("closedTime") or raw.get("endDate")
    try:
        created_at = parse_utc_timestamp(created_raw, "createdAt")
        resolved_at = parse_utc_timestamp(resolved_raw, "resolved_at")
    except ValueError:
        return None, "invalid_or_missing_timestamps"

    if created_at < cutoff_floor:
        return None, "created_before_cutoff"
    if resolved_at <= created_at:
        return None, "resolved_not_after_created"
    if resolved_at > end_before:
        return None, "resolved_after_end_before"

    slug = str(raw.get("slug") or "").strip()
    description = str(raw.get("description") or "").strip()
    gamma_category = str(raw.get("category") or "").strip()
    topic = classify_topic(question, slug=slug, description=description, category=gamma_category)
    fee_category = map_fee_category(topic, question, slug=slug)

    return (
        {
            "market_id": market_id,
            "condition_id": str(raw.get("conditionId") or "").strip(),
            "slug": slug,
            "question": question,
            "resolution_rules": description or question,
            "gamma_category": gamma_category,
            "topic": topic,
            "fee_category": fee_category,
            "yes_token_id": yes_token_id,
            "no_token_id": no_token_id,
            "created_at": created_at,
            "resolved_at": resolved_at,
            "volume_usd": round(volume_usd, 2),
            "outcome": outcome,
        },
        None,
    )


def parse_price_history(
    payload: Any,
    *,
    created_at: datetime,
    resolved_at: datetime,
) -> list[dict[str, Any]]:
    """Extract clean strictly pre-resolution price points from CLOB ``prices-history``."""
    if not isinstance(payload, Mapping):
        return []
    raw_history = payload.get("history")
    if not isinstance(raw_history, list):
        return []

    by_ts: dict[int, float] = {}
    created_ts = int(created_at.timestamp())
    resolved_ts = int(resolved_at.timestamp())
    for item in raw_history:
        if not isinstance(item, Mapping):
            continue
        raw_t = item.get("t")
        raw_p = item.get("p")
        if isinstance(raw_t, bool) or isinstance(raw_p, bool):
            continue
        try:
            ts_int = int(raw_t)
            price = float(raw_p)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(price) or not (0.0 <= price <= 1.0):
            continue
        if ts_int < created_ts or ts_int >= resolved_ts:
            continue
        by_ts[ts_int] = price

    return [
        {
            "t": ts_int,
            "ts_utc": datetime.fromtimestamp(ts_int, tz=_UTC).isoformat(),
            "p": round(by_ts[ts_int], 6),
        }
        for ts_int in sorted(by_ts)
    ]


def select_decision_point(
    history: Sequence[Mapping[str, Any]],
    *,
    created_at: datetime,
    resolved_at: datetime,
    min_history_points: int = 6,
    min_price: float = 0.05,
    max_price: float = 0.95,
    min_hours_before_resolution: float = 1.0,
) -> tuple[dict[str, Any] | None, str | None]:
    """Select a strictly pre-resolution decision bar without lookahead or terminal prices."""
    if len(history) < min_history_points:
        return None, "insufficient_history_points"

    lifetime_s = (resolved_at - created_at).total_seconds()
    if lifetime_s <= 0:
        return None, "invalid_lifetime"

    target_ts = created_at.timestamp() + 0.25 * lifetime_s
    buffer_s = min(min_hours_before_resolution * 3600.0, 0.25 * lifetime_s)
    latest_allowed_ts = resolved_at.timestamp() - max(buffer_s, 1.0)

    eligible: list[dict[str, Any]] = []
    for bar in history:
        bar_t = int(bar["t"])
        bar_p = float(bar["p"])
        if bar_t < int(created_at.timestamp()) or bar_t >= int(resolved_at.timestamp()):
            continue
        if bar_t > latest_allowed_ts:
            continue
        if not (min_price <= bar_p <= max_price):
            continue
        eligible.append({"t": bar_t, "ts_utc": str(bar["ts_utc"]), "p": bar_p})

    if not eligible:
        return None, "already_decided_or_no_pre_resolution_bar"

    after_or_at_target = [b for b in eligible if b["t"] >= target_ts]
    if after_or_at_target:
        chosen = after_or_at_target[0]
    else:
        chosen = eligible[-1]

    decision_dt = datetime.fromtimestamp(int(chosen["t"]), tz=_UTC)
    if not (created_at <= decision_dt < resolved_at):
        return None, "decision_time_out_of_bounds"

    return (
        {
            "decision_time": decision_dt.isoformat(),
            "decision_ts": int(chosen["t"]),
            "market_prob_at_decision": round(float(chosen["p"]), 6),
        },
        None,
    )


def filter_pit_headlines(
    result: GdeltFetchResult,
    *,
    decision_time: datetime,
    max_headlines: int = 5,
) -> list[dict[str, Any]]:
    """Fail-closed PIT filter: reject any GDELT article with event_time or available_at > decision_time."""
    decision_utc = parse_utc_timestamp(decision_time, "decision_time")
    accepted: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    for ev in result.events:
        if ev.event_time > decision_utc:
            continue
        if ev.available_at > decision_utc:
            continue
        title = ev.title.strip()
        if not title:
            continue
        norm = title.casefold()
        if norm in seen_titles:
            continue
        seen_titles.add(norm)
        accepted.append(
            {
                "event_id": ev.event_id,
                "published_at": ev.event_time.astimezone(_UTC).isoformat(),
                "available_at": ev.available_at.astimezone(_UTC).isoformat(),
                "title": title,
                "domain": str(ev.raw.get("domain") or ""),
            }
        )
        if len(accepted) >= max_headlines:
            break
    accepted.sort(key=lambda item: item["published_at"], reverse=True)
    return accepted


def compute_dataset_sha256(dataset: Mapping[str, Any]) -> str:
    """Deterministic SHA-256 over dataset contents excluding ``dataset_sha256`` and ``fetched_at_utc``."""
    canonical_copy = {
        k: v
        for k, v in dataset.items()
        if k not in {"dataset_sha256", "fetched_at_utc"}
    }
    encoded = json.dumps(canonical_copy, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def fetch_post_cutoff_dataset(
    *,
    cutoff_floor: datetime,
    end_before: datetime | None = None,
    max_markets: int = 120,
    min_volume_usd: float = 10_000.0,
    min_history_points: int = 6,
    min_price: float = 0.05,
    max_price: float = 0.95,
    page_size: int = 100,
    max_gamma_pages: int = 10,
    include_gdelt: bool = False,
    gdelt_lookback_days: int = 7,
    gdelt_max_headlines: int = 5,
    gdelt_delay_seconds: float = GDELT_MIN_REQUEST_INTERVAL_SECONDS,
    gdelt_allowed_domains: frozenset[str] | None = None,
    clob_delay_seconds: float = 0.15,
    gamma_transport: Callable[[str], Any] | None = None,
    clob_transport: Callable[[str], Any] | None = None,
    gdelt_fetcher: Callable[..., GdeltFetchResult] | None = None,
    sleeper: Callable[[float], None] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Fetch and screen a verified post-cutoff Polymarket PIT dataset (read-only)."""
    cutoff_utc = parse_utc_timestamp(cutoff_floor, "cutoff_floor")
    now = parse_utc_timestamp(now_utc, "now_utc") if now_utc is not None else datetime.now(_UTC)
    end_utc = parse_utc_timestamp(end_before, "end_before") if end_before is not None else now
    if end_utc <= cutoff_utc:
        raise ValueError("end_before must be strictly after cutoff_floor")
    if max_markets <= 0:
        raise ValueError("max_markets must be positive")
    if min_volume_usd < 0 or not math.isfinite(min_volume_usd):
        raise ValueError("min_volume_usd must be finite and >= 0")
    if min_history_points < 1:
        raise ValueError("min_history_points must be >= 1")
    if not (0.0 < min_price < max_price < 1.0):
        raise ValueError("min_price and max_price must satisfy 0 < min_price < max_price < 1")

    gamma_get = gamma_transport or _default_http_get_json
    clob_get = clob_transport or _default_http_get_json
    gdelt_fn = gdelt_fetcher or fetch_gdelt_events
    sleep_fn = sleeper or time.sleep

    screened_out: dict[str, int] = {}
    seen_ids: set[str] = set()
    candidates: list[dict[str, Any]] = []
    gamma_pages_fetched = 0

    for page_idx in range(max_gamma_pages):
        offset = page_idx * page_size
        params = urlencode(
            {
                "closed": "true",
                "limit": str(page_size),
                "offset": str(offset),
                "order": "volumeNum",
                "ascending": "false",
                "end_date_min": cutoff_utc.isoformat(),
                "end_date_max": end_utc.isoformat(),
            }
        )
        gamma_url = f"{GAMMA_MARKETS_URL}?{params}"
        validate_polymarket_url(gamma_url)
        page_data = gamma_get(gamma_url)
        gamma_pages_fetched += 1
        if not isinstance(page_data, list) or not page_data:
            break

        for raw in page_data:
            if not isinstance(raw, Mapping):
                screened_out["malformed_gamma_row"] = screened_out.get("malformed_gamma_row", 0) + 1
                continue
            cand, reason = _extract_binary_market_candidate(
                raw,
                cutoff_floor=cutoff_utc,
                end_before=end_utc,
                min_volume_usd=min_volume_usd,
            )
            if reason is not None or cand is None:
                key = reason or "rejected"
                screened_out[key] = screened_out.get(key, 0) + 1
                continue
            if cand["market_id"] in seen_ids:
                screened_out["duplicate_market_id"] = screened_out.get("duplicate_market_id", 0) + 1
                continue
            seen_ids.add(cand["market_id"])
            candidates.append(cand)

        if len(page_data) < page_size:
            break
        # Stop paginating once we have generous candidate headroom over max_markets
        if len(candidates) >= max_markets * 3:
            break
        if clob_delay_seconds > 0:
            sleep_fn(clob_delay_seconds)

    markets: list[dict[str, Any]] = []
    gdelt_errors_count = 0
    gdelt_markets_with_news = 0

    for cand in candidates:
        if len(markets) >= max_markets:
            break
        clob_params = urlencode(
            {
                "market": cand["yes_token_id"],
                "interval": "max",
                "fidelity": "60",
            }
        )
        clob_url = f"{CLOB_PRICES_HISTORY_URL}?{clob_params}"
        validate_polymarket_url(clob_url)
        if clob_delay_seconds > 0:
            sleep_fn(clob_delay_seconds)
        try:
            hist_payload = clob_get(clob_url)
        except Exception:  # noqa: BLE001
            screened_out["clob_fetch_error"] = screened_out.get("clob_fetch_error", 0) + 1
            continue

        history = parse_price_history(
            hist_payload,
            created_at=cand["created_at"],
            resolved_at=cand["resolved_at"],
        )
        selected, sel_reason = select_decision_point(
            history,
            created_at=cand["created_at"],
            resolved_at=cand["resolved_at"],
            min_history_points=min_history_points,
            min_price=min_price,
            max_price=max_price,
        )
        if sel_reason is not None or selected is None:
            key = sel_reason or "decision_point_rejected"
            screened_out[key] = screened_out.get(key, 0) + 1
            continue

        decision_dt = parse_utc_timestamp(selected["decision_time"], "decision_time")
        pit_headlines: list[dict[str, Any]] = []
        gdelt_query = build_gdelt_query(cand["question"])
        if include_gdelt and gdelt_query:
            gdelt_res = gdelt_fn(
                query=gdelt_query,
                start=decision_dt - timedelta(days=gdelt_lookback_days),
                end=decision_dt,
                max_records=max(25, gdelt_max_headlines * 5),
                sleeper=sleep_fn,
                delay=gdelt_delay_seconds,
                allowed_domains=(
                    TRUSTED_GDELT_DOMAINS
                    if gdelt_allowed_domains is None
                    else gdelt_allowed_domains
                ),
            )
            if gdelt_res.errors:
                gdelt_errors_count += len(gdelt_res.errors)
            pit_headlines = filter_pit_headlines(
                gdelt_res,
                decision_time=decision_dt,
                max_headlines=gdelt_max_headlines,
            )
            if pit_headlines:
                gdelt_markets_with_news += 1

        markets.append(
            {
                "market_id": cand["market_id"],
                "condition_id": cand["condition_id"],
                "slug": cand["slug"],
                "question": cand["question"],
                "resolution_rules": cand["resolution_rules"],
                "gamma_category": cand["gamma_category"],
                "topic": cand["topic"],
                "fee_category": cand["fee_category"],
                "yes_token_id": cand["yes_token_id"],
                "no_token_id": cand["no_token_id"],
                "created_at": cand["created_at"].isoformat(),
                "decision_time": selected["decision_time"],
                "resolved_at": cand["resolved_at"].isoformat(),
                "volume_usd": cand["volume_usd"],
                "market_prob_at_decision": selected["market_prob_at_decision"],
                "outcome": cand["outcome"],
                "history_points_count": len(history),
                "price_history": history,
                "gdelt_query": gdelt_query,
                "pit_headlines": pit_headlines,
            }
        )

    markets.sort(key=lambda m: (m["created_at"], m["market_id"]))
    topic_counts: dict[str, int] = {}
    for m in markets:
        t = str(m["topic"])
        topic_counts[t] = topic_counts.get(t, 0) + 1

    dataset: dict[str, Any] = {
        "schema_version": DATASET_SCHEMA_VERSION,
        "data_provenance": DATA_PROVENANCE_REAL,
        "real_market_verified": True,
        "fetched_at_utc": now.isoformat(),
        "cutoff_floor_utc": cutoff_utc.isoformat(),
        "end_before_utc": end_utc.isoformat(),
        "model_cutoffs": MODEL_RELEASE_METADATA,
        "filters": {
            "max_markets": max_markets,
            "min_volume_usd": min_volume_usd,
            "min_history_points": min_history_points,
            "min_price": min_price,
            "max_price": max_price,
            "include_gdelt": include_gdelt,
            "gdelt_lookback_days": gdelt_lookback_days,
            "gdelt_max_headlines": gdelt_max_headlines,
        },
        "gamma_pages_fetched": gamma_pages_fetched,
        "candidates_passed_gamma": len(candidates),
        "markets_accepted": len(markets),
        "topic_counts": topic_counts,
        "gdelt_markets_with_news": gdelt_markets_with_news,
        "gdelt_errors_count": gdelt_errors_count,
        "screened_out": dict(sorted(screened_out.items())),
        "markets": markets,
    }
    dataset["dataset_sha256"] = compute_dataset_sha256(dataset)
    return dataset


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fetch read-only post-cutoff Polymarket historical PIT dataset (SPEC-W7-06k)."
    )
    parser.add_argument(
        "--cutoff-floor",
        default="2026-11-10T00:00:00+00:00",
        help="Minimum UTC ISO-8601 market createdAt timestamp (default: 2026-11-10T00:00:00+00:00 for DeepSeek+Muse parity).",
    )
    parser.add_argument(
        "--end-before",
        default=None,
        help="Maximum UTC ISO-8601 resolved_at timestamp (default: current UTC time).",
    )
    parser.add_argument("--max-markets", type=int, default=120)
    parser.add_argument("--min-volume", type=float, default=10_000.0)
    parser.add_argument("--min-history-points", type=int, default=6)
    parser.add_argument("--min-price", type=float, default=0.05)
    parser.add_argument("--max-price", type=float, default=0.95)
    parser.add_argument("--max-gamma-pages", type=int, default=10)
    parser.add_argument("--include-gdelt", action="store_true")
    parser.add_argument("--gdelt-lookback-days", type=int, default=7)
    parser.add_argument("--gdelt-max-headlines", type=int, default=5)
    parser.add_argument(
        "--out",
        required=True,
        help="Output JSON path for the canonical PIT dataset.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    cutoff_floor = parse_utc_timestamp(args.cutoff_floor, "cutoff_floor")
    end_before = (
        parse_utc_timestamp(args.end_before, "end_before")
        if args.end_before
        else None
    )
    dataset = fetch_post_cutoff_dataset(
        cutoff_floor=cutoff_floor,
        end_before=end_before,
        max_markets=args.max_markets,
        min_volume_usd=args.min_volume,
        min_history_points=args.min_history_points,
        min_price=args.min_price,
        max_price=args.max_price,
        max_gamma_pages=args.max_gamma_pages,
        include_gdelt=args.include_gdelt,
        gdelt_lookback_days=args.gdelt_lookback_days,
        gdelt_max_headlines=args.gdelt_max_headlines,
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(dataset, indent=2, sort_keys=False, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(
        f"[pm_pit_fetch] accepted={dataset['markets_accepted']} "
        f"topics={dataset['topic_counts']} "
        f"gdelt_with_news={dataset['gdelt_markets_with_news']} "
        f"sha256={dataset['dataset_sha256'][:16]} "
        f"out={out_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
