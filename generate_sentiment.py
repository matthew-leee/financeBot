"""
Daily sentiment generator: the "morning helper" behind daily_sentiment.json.

Reads the active universe, builds a compact momentum context per symbol from
recent bars, asks an OpenAI-compatible LLM (default: OpenRouter / Gemini 3.7
Flash) for a strict-JSON mood report, and atomically writes the EXACT schema
the trading loop already consumes via src.sentiment.load_sentiment():

    {"SPY": {"date": "2026-08-26", "score": 7.2, "summary": "..."}, ...}

Hard rules (AGENTS.md):
  * API key from environment only (config.LLM_API_KEY_ENV -> OPENAI_API_KEY).
    Missing key -> fail closed BEFORE any network call.
  * Failure never corrupts the existing report: write is atomic (tmp+replace)
    and only attempted after a fully valid report exists in memory.
  * Rate limited like every other network path.
  * Symbols the LLM omits are simply absent -> the loop's neutral-pass
    semantics decide their fate (config.SENTIMENT_MISSING_IS_PASS).

Run manually or via deploy/financebot-sentiment.timer (weekdays 10:30 UTC).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from datetime import datetime, timezone

import numpy as np

import config


def _http_post_json(url: str, *, headers: dict, body: dict) -> dict:
    """Injected transport seam: real POST used only outside tests."""
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=config.LLM_TIMEOUT_SECONDS) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8"))


def _momentum_context(symbol: str, lookback_days: int) -> dict | None:
    """Compact, numeric context for one symbol; None when data unusable."""
    import pandas as pd

    from src.data import annualization_factor, fetch_bars, observed_day_closes

    try:
        bars = fetch_bars(symbol, lookback_days=lookback_days)
    except Exception as exc:  # noqa: BLE001 -- one bad symbol must not kill run
        print(f"[sentgen] {symbol}: fetch failed ({exc})")
        return None
    if bars is None or bars.empty or len(bars) < 6:
        print(f"[sentgen] {symbol}: insufficient bars")
        return None

    close = observed_day_closes(bars)
    if len(close) < 6:
        print(f"[sentgen] {symbol}: fewer than 6 observed daily closes")
        return None
    last = float(close.iloc[-1])
    ret_5d = float(close.iloc[-1] / close.iloc[-6] - 1.0)
    ret_20d = float(close.iloc[-1] / close.iloc[-21] - 1.0) if len(close) >= 21 else 0.0
    daily_ret = close.pct_change().dropna()
    periods_per_year = annualization_factor(symbol, bars)
    vol_20d = (
        float(daily_ret.iloc[-20:].std(ddof=1) * np.sqrt(periods_per_year))
        if len(daily_ret) >= 3
        else 0.0
    )
    if not all(_finite(x) for x in (last, ret_5d, ret_20d, vol_20d)):
        return None
    return {
        "last_close": round(last, 4),
        "ret_5d_pct": round(ret_5d * 100.0, 2),
        "ret_20d_pct": round(ret_20d * 100.0, 2),
        "ann_vol_pct": round(vol_20d * 100.0, 2),
    }


def _finite(x: float) -> bool:
    return x == x and abs(x) != float("inf")


def _load_live_news_for_sentiment(
    universe: list[str],
    *,
    news_jsonl_path: str | None = None,
    max_age_hours: float = 72.0,
    allow_live_fetch: bool = False,
    now: datetime | None = None,
) -> tuple[dict[str, list[str]], list[str]]:
    """Load real live per-symbol + macro/GDELT headlines (SPEC-W7-06l)."""
    from pathlib import Path as _Path

    now_utc = now or datetime.now(timezone.utc)
    default_fs = _Path(getattr(config, "FEATURE_STORE_PATH", "data/feature_store"))
    path = _Path(news_jsonl_path) if news_jsonl_path else (default_fs / "live_headlines.jsonl")
    if not news_jsonl_path and (not path.exists() or path.stat().st_size <= 0):
        path = default_fs / "news.jsonl"
    bases = {sym.split("/")[0].upper() for sym in universe}
    per_symbol: dict[str, list[str]] = {}
    macro: list[str] = []
    seen_macro: set[str] = set()
    max_age_s = float(max_age_hours) * 3600.0

    if path.exists() and path.stat().st_size > 0:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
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
            age_s = (now_utc - dt).total_seconds()
            if age_s < -60.0 or age_s > max_age_s:
                continue
            src = str(rec.get("source") or "news")
            stamp = dt.strftime("%Y-%m-%d %H:%MZ")
            formatted = f"[{stamp} {src}] {title[:160]}"
            matched = False
            for rs in rec.get("symbols") or []:
                raw_s = str(rs).upper()
                base = "BTC" if raw_s in {"BTCUSD", "BTC/USD"} else ("ETH" if raw_s in {"ETHUSD", "ETH/USD"} else raw_s.split("/")[0])
                if base in bases:
                    matched = True
                    bucket = per_symbol.setdefault(base, [])
                    if len(bucket) < 4 and formatted not in bucket:
                        bucket.append(formatted)
            if not matched and (src.startswith("gdelt") or src.startswith("policy") or src == "gpr"):
                key = title.casefold()
                if key not in seen_macro and len(macro) < 6:
                    seen_macro.add(key)
                    macro.append(formatted)

    if allow_live_fetch and not per_symbol:
        try:
            from src.intel.connectors.alpaca_news import fetch_alpaca_news

            res_alp = fetch_alpaca_news(symbols=list(universe), limit=50)
            for it in res_alp.items:
                stamp = it.created_at.strftime("%Y-%m-%d %H:%MZ")
                formatted = f"[{stamp} alpaca_news:{it.source}] {it.headline[:160]}"
                for rs in it.symbols:
                    base = "BTC" if rs == "BTCUSD" else ("ETH" if rs == "ETHUSD" else rs)
                    if base in bases:
                        bucket = per_symbol.setdefault(base, [])
                        if len(bucket) < 4:
                            bucket.append(formatted)
        except Exception as exc:  # noqa: BLE001
            print(f"[sentgen] live alpaca_news warning: {exc}")

    if allow_live_fetch and not macro:
        try:
            from datetime import timedelta as _td
            from src.intel.connectors.gdelt import fetch_events as gdelt_fetch

            res_g = gdelt_fetch(
                query="Federal Reserve",
                start=now_utc - _td(days=3),
                end=now_utc,
                max_records=6,
                delay=0.0,
                sleeper=lambda _: None,
            )
            for ev in res_g.events[:5]:
                stamp = ev.event_time.strftime("%Y-%m-%d %H:%MZ")
                macro.append(f"[{stamp} gdelt] {ev.title[:160]}")
        except Exception as exc:  # noqa: BLE001
            print(f"[sentgen] live gdelt warning: {exc}")

    return per_symbol, macro


def _attach_news_to_contexts(
    contexts: dict[str, dict],
    per_symbol: dict[str, list[str]],
    macro: list[str],
) -> int:
    total_headlines = len(macro)
    for base, ctx in contexts.items():
        hl = per_symbol.get(base, [])
        total_headlines += len(hl)
        ctx["recent_headlines"] = hl
        if macro:
            ctx["macro_headlines"] = macro[:4]
    return total_headlines


def _build_prompt(contexts: dict[str, dict]) -> tuple[str, str]:
    system = (
        "You are a cautious markets sentiment analyst for a micro-size "
        "algorithmic trader. Score each symbol's CURRENT short-term outlook "
        "(next ~5-10 sessions) from 0 (very bearish) to 10 (very bullish), "
        "weighing the provided LIVE NEWS HEADLINES (company + macro/geopolitical) "
        "together with momentum and volatility. Cite real news catalysts when "
        "present. Be conservative near extremes. Respond with STRICT JSON only: "
        'an object mapping each given symbol to {"score": <number 0-10>, '
        '"summary": <=12 words}. No extra keys, no commentary.'
    )
    user = json.dumps({"as_of": _today(), "contexts": contexts})
    return system, user


def _extract_json(text: str) -> dict:
    """Layered parse: strict, then sanitize pass (trailing commas etc.)."""
    text = text.strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object found in model output")
    blob = text[start : end + 1]
    try:
        return json.loads(blob)
    except json.JSONDecodeError as first_err:
        sanitized = _sanitize_json(blob)
        return json.loads(sanitized)  # may raise with clearer context


def _sanitize_json(blob: str) -> str:
    """Repair the most common LLM JSON slips without changing semantics.

    Handles trailing commas before } or ], stray control characters inside
    strings (except \n and \t which we escape), and smart-quote substitutes.
    """
    import re

    cleaned = re.sub(r",\s*([}\]])", r"\1", blob)
    cleaned = "".join(
        ch if ch >= " " or ch in "\n\t" else " " for ch in cleaned
    )
    cleaned = cleaned.replace("“", '"').replace("”", '"').replace("’", "'")
    return cleaned


_SALVAGE_RE = None  # compiled lazily


def _salvage_entries(blob: str) -> dict:
    """
    Last-resort extraction of well-formed {SYM: {"score": x, ...}} fragments
    from otherwise-unparseable output. Returns whatever valid pieces exist --
    partial coverage is acceptable because neutral-pass semantics govern gaps.
    """
    import re

    out: dict[str, tuple[float, str]] = {}
    pattern = re.compile(
        r'"([A-Za-z]{2,10})"\s*:\s*\{[^{}]*?"score"\s*:\s*'
        r'"?([0-9]+(?:\.[0-9]+)?)"?[^{}]*?(?:"summary"\s*:\s*"([^"]*)")?[^{}]*?\}',
        re.DOTALL,
    )
    for sym, score_raw, summary in pattern.findall(blob):
        try:
            score = max(0.0, min(10.0, float(score_raw)))
        except ValueError:
            continue
        if not _finite(score):
            continue
        out[sym.upper()] = (score, (summary or "")[:140])
    return {sym: {"score": score, "summary": summary} for sym, (score, summary) in out.items()}


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _coerce_report(
    raw_scores: dict,
    *,
    contexts: dict[str, dict],
    today: str,
) -> dict[str, dict]:
    """Filter/clamp model scores into the on-disk report schema."""
    report: dict[str, dict] = {}
    for base, entry in raw_scores.items():
        base_key = str(base).upper()
        if isinstance(entry, dict):
            score_raw = entry.get("score")
            summary = str(entry.get("summary", ""))[:140]
        else:
            score_raw, summary = entry, ""
        try:
            score = max(0.0, min(10.0, float(score_raw)))
        except (TypeError, ValueError):
            continue  # omit malformed entries rather than fabricate
        if base_key not in contexts or not _finite(score):
            continue  # ignore hallucinated symbols / non-finite numbers
        report[base_key] = {"date": today, "score": round(score, 2), "summary": summary}
    return report


def _write_report(report: dict, out_path: str) -> None:
    tmp_path = f"{out_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)
    os.replace(tmp_path, out_path)


def generate(
    *,
    universe: list[str],
    out_path: str,
    transport=None,
    llm_service=None,
    bakeoff_snapshot=None,
    news_jsonl_path: str | None = None,
    require_news: bool | None = None,
    allow_live_news_fetch: bool | None = None,
) -> dict:
    """Generate + atomically write the report. Returns the written mapping."""
    is_live_run = transport is None and llm_service is None
    enforce_news = is_live_run if require_news is None else bool(require_news)
    fetch_live = is_live_run if allow_live_news_fetch is None else bool(allow_live_news_fetch)

    per_sym_news, macro_news = _load_live_news_for_sentiment(
        universe,
        news_jsonl_path=news_jsonl_path,
        allow_live_fetch=fetch_live,
    )
    if enforce_news and not per_sym_news and not macro_news:
        raise RuntimeError(
            "Refusing to generate sentiment with ZERO live news headlines "
            "(SPEC-W7-06l fail-closed). Run `python ops/intel_collector.py --once` first."
        )

    # SPEC-W4-04: legacy transport wins; otherwise migrate only when the
    # bake-off gate clears the sentiment role (never silently migrate).
    use_llm_service = False
    if transport is None:
        try:
            from src.llm.digestor import is_role_migration_eligible

            use_llm_service = (
                is_role_migration_eligible("sentiment", bakeoff_snapshot).status
                == "ELIGIBLE"
            )
        except Exception:  # noqa: BLE001 -- gate failure stays legacy
            use_llm_service = False

    if use_llm_service:
        contexts: dict[str, dict] = {}
        for symbol in universe:
            ctx = _momentum_context(symbol, lookback_days=30)
            if ctx is None:
                continue
            contexts[symbol.split("/")[0].upper()] = ctx
        if not contexts:
            raise RuntimeError("No usable market context for any universe symbol.")
        _attach_news_to_contexts(contexts, per_sym_news, macro_news)
        today = _today()
        try:
            from src.llm.digestor import build_default_llm_service
            from src.llm.prompts import build_sentiment_prompt

            rendered = build_sentiment_prompt(contexts, as_of=today)
            service = llm_service or build_default_llm_service()
            res = service.call("sentiment", rendered)
        except RuntimeError:
            raise
        except Exception as exc:  # noqa: BLE001 -- preserve prior file
            raise RuntimeError(f"sentiment LLM service failed: {exc}") from exc
        if not res.ok or res.source != "llm" or not res.data:
            raise RuntimeError(
                f"sentiment LLM service degraded (source={getattr(res, 'source', None)}, "
                f"reason={getattr(res, 'reason', None)}); keeping previous report."
            )
        raw_scores: dict = {}
        for item in res.data.get("scores") or []:
            if isinstance(item, dict) and item.get("symbol"):
                raw_scores[str(item["symbol"]).upper()] = {
                    "score": item.get("score"),
                    "summary": str(item.get("rationale") or item.get("summary") or ""),
                }
        report = _coerce_report(raw_scores, contexts=contexts, today=today)
        if not report:
            raise RuntimeError(
                "sentiment LLM service returned no usable scores; keeping previous report."
            )
        _write_report(report, out_path)
        print(f"[sentgen] wrote {len(report)}/{len(universe)} scores -> {out_path}")
        return report

    api_key = os.environ.get(config.LLM_API_KEY_ENV, "").strip()
    if not api_key:
        raise RuntimeError(
            f"Missing {config.LLM_API_KEY_ENV} in environment; refusing to "
            f"generate sentiment (fail-closed)."
        )

    contexts: dict[str, dict] = {}
    ticker_of: dict[str, str] = {}
    for symbol in universe:
        ctx = _momentum_context(symbol, lookback_days=30)
        if ctx is None:
            continue
        base = symbol.split("/")[0].upper()
        contexts[base] = ctx
        ticker_of[base] = symbol
    if not contexts:
        raise RuntimeError("No usable market context for any universe symbol.")
    _attach_news_to_contexts(contexts, per_sym_news, macro_news)

    if config.API_CALL_DELAY_SECONDS > 0:
        import time

        time.sleep(min(config.API_CALL_DELAY_SECONDS, 2.0))

    system, user = _build_prompt(contexts)
    post = transport or _http_post_json
    url = f"{config.LLM_BASE_URL}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        # OpenRouter attribution (optional but polite).
        "X-Title": "financeBot",
    }

    today = _today()
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]

    max_attempts = max(int(config.SENTIMENT_LLM_MAX_ATTEMPTS), 1)
    report: dict[str, dict] | None = None
    raw_content = ""
    last_err: Exception | None = None

    for attempt in range(1, max_attempts + 1):
        if attempt > 1 and last_err is not None:
            # Self-correction round: show the model its own mistake.
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Your previous response was invalid JSON "
                        f"({type(last_err).__name__}: {last_err}). Respond again "
                        f"with ONLY the valid JSON object mapping every given "
                        f'symbol to {{"score": <number 0-10>, "summary": '
                        f'"<=12 words"}}.'
                    ),
                }
            )
        try:
            payload = post(
                url,
                headers=headers,
                body={
                    "model": config.LLM_MODEL,
                    "messages": messages,
                    "response_format": {"type": "json_object"},
                    "temperature": 0.2,
                    "max_tokens": int(config.LLM_MAX_TOKENS),
                    # Minimize invisible reasoning-token burn (the Monday
                    # truncation class). effort=low is the universally
                    # supported shape (DeepSeek/Gemini); "enabled:false" is
                    # rejected by some hybrids with HTTP 400.
                    "reasoning_effort": "low",
                },
            )
            raw_content = str(payload["choices"][0]["message"]["content"])
            raw_scores = _extract_json(raw_content)
            candidate = _coerce_report(raw_scores, contexts=contexts, today=today)
            if candidate:
                report = candidate
                break
            last_err = ValueError("no usable scores in parsed object")
            print(f"[sentgen] attempt {attempt}/{max_attempts}: {last_err}")
        except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
            last_err = exc
            print(f"[sentgen] attempt {attempt}/{max_attempts} failed: {exc}")
            if raw_content:
                # Diagnostic breadcrumb; never includes secrets.
                print(f"[sentgen] raw output head: {raw_content[:400]!r}")

    if report is None and raw_content:
        # Salvage: pull whatever well-formed fragments survive in bad output.
        salvaged_raw = _salvage_entries(raw_content)
        salvaged = _coerce_report(salvaged_raw, contexts=contexts, today=today)
        if salvaged:
            report = salvaged
            print(
                f"[sentgen] SALVAGED {len(report)} valid entries from malformed "
                f"output after {max_attempts} attempt(s); uncovered symbols fall "
                f"back to neutral-pass semantics."
            )

    if not report:
        raise RuntimeError(
            f"Unparseable model output after {max_attempts} attempt(s) "
            f"({last_err}); keeping previous report."
        )

    if len(report) < len(contexts):
        print(
            f"[sentgen] note: {len(contexts) - len(report)} symbol(s) omitted -> "
            f"neutral-pass semantics will govern them."
        )

    # Atomic replace: readers never observe a partial file.
    tmp_path = f"{out_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)
    os.replace(tmp_path, out_path)
    print(f"[sentgen] wrote {len(report)}/{len(universe)} scores -> {out_path}")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", default=config.DAILY_SENTIMENT_PATH)
    args = parser.parse_args()

    from src.universe import resolve_live_universe

    universe = resolve_live_universe()
    print(f"[sentgen] universe={universe}")
    print(f"[sentgen] model={config.LLM_MODEL} @ {config.LLM_BASE_URL}")

    try:
        report = generate(universe=universe, out_path=args.out)
    except Exception as exc:  # noqa: BLE001 -- fail-closed, keep old report
        print(f"[sentgen] FAILED: {exc}")
        print("[sentgen] previous daily_sentiment.json left untouched.")
        return 1

    for sym, entry in sorted(report.items()):
        print(f"[sentgen]   {sym}: {entry['score']:.1f} - {entry['summary']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
