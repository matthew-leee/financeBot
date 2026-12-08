"""
financeBot V16 — Offensive Multi-Venue Command Center (read-only).

1980s VHS / TDK-Cassette / Swiss-Japanese Graphic Print edition.
Five interactive tabs (Graduation Dyno, Capital Router Simulator,
Venues Telemetry, Alpaca & Replays, Safety & Ledgers), preserving every
exact quant/engineering term with crisp plain-English explanations.

Heavy UI imports are lazy inside :func:`render` so this module stays
importable in offline tests without starting Streamlit.

Run it separately:

    streamlit run dashboard_v16.py

This process never mutates state: it reads SQLite ledgers in read-only
mode, JSON artifacts, and local logs through ``src.dashboard_v16_data``.
"""

from __future__ import annotations

from datetime import datetime
import html
from pathlib import Path

from src.dashboard_v16_data import (
    DEFAULT_SYSTEMD_UNITS,
    ENGINE_VENUE,
    load_v16_dashboard_snapshot,
    resolve_dashboard_dir,
    simulate_capital_allocation,
)

ENGINE_ORDER: tuple[str, ...] = ("1A", "1B", "2A", "2B", "3")

_ENGINE_CATALOG: dict[str, str] = {
    "1A": "01 / 05",
    "1B": "02 / 05",
    "2A": "03 / 05",
    "2B": "04 / 05",
    "3": "05 / 05",
}

_ENGINE_LABELS: dict[str, str] = {
    "1A": "1A · PM Structural Arb",
    "1B": "1B · PM Lag + Blind Kelly",
    "2A": "2A · HL Spot+Perp Carry",
    "2B": "2B · HL Carry-Aligned TSMOM",
    "3": "3 · Alpaca Catalysts (PEAD)",
}

_ENGINE_EXPLAINERS: dict[str, dict[str, str]] = {
    "1A": {
        "venue_badge": "POLYMARKET + KALSHI",
        "accent": "#E62B1E",
        "plain_title": "Prediction-Market Arbitrage",
        "summary": "Locks mechanical spreads when YES+NO or linked books sum under $1.00.",
    },
    "1B": {
        "venue_badge": "POLYMARKET",
        "accent": "#F05A1A",
        "plain_title": "Blind Forecast + Kelly Sizing",
        "summary": "Logs probability BEFORE seeing odds (odds_seen=False), sizes via Blind Kelly.",
    },
    "2A": {
        "venue_badge": "HYPERLIQUID",
        "accent": "#29A8DF",
        "plain_title": "Delta-Neutral Funding Carry",
        "summary": "Long spot + short perp to harvest positive funding with minimal price swing.",
    },
    "2B": {
        "venue_badge": "HYPERLIQUID",
        "accent": "#29A8DF",
        "plain_title": "Carry-Aligned Trend Following",
        "summary": "Rides multi-week crypto trends (TSMOM) only when funding isn't overcrowded.",
    },
    "3": {
        "venue_badge": "ALPACA · US EQUITIES",
        "accent": "#F2C200",
        "plain_title": "Earnings & Catalyst Drift (PEAD)",
        "summary": "Trades post-earnings drift in liquid US stocks using point-in-time filings.",
    },
}

_METRIC_META: dict[str, dict[str, str]] = {
    "verified_opportunities": {
        "label": "Confirmed Arb Chances",
        "hint": "Real cross-book or NegRisk mispricings verified on live order books.",
        "kind": "int",
    },
    "days_observed": {
        "label": "Paper Days Observed",
        "hint": "Calendar days of continuous paper observation required before graduating.",
        "kind": "days",
    },
    "fill_integrity": {
        "label": "Maker Fill Integrity",
        "hint": "Share of passive limit orders that genuinely traded through at a later snapshot (>=90% required).",
        "kind": "pct",
    },
    "net_pnl_usd": {
        "label": "Net Paper Profit",
        "hint": "Simulated profit after fees, slippage, and AI intel costs (C_intel).",
        "kind": "usd",
    },
    "unrecovered_leg_failures": {
        "label": "Broken Arb Legs",
        "hint": "Half-filled two-leg arbs that failed to hedge — must stay strictly 0.",
        "kind": "int",
    },
    "resolved_contracts": {
        "label": "Settled PM Contracts",
        "hint": "Prediction-market contracts officially resolved YES or NO.",
        "kind": "int",
    },
    "bss": {
        "label": "Brier Skill Score (BSS)",
        "hint": "Forecast accuracy vs. the market crowd: > 0 beats market, < 0 trails it.",
        "kind": "num",
    },
    "hourly_ticks": {
        "label": "Hourly Funding Ticks",
        "hint": "Distinct hourly Hyperliquid funding observations (500 ticks ≈ 21 days).",
        "kind": "int",
    },
    "net_annualized_yield": {
        "label": "Net Annualized Yield",
        "hint": "Yearly return rate from funding payments minus fees and basis drift.",
        "kind": "pct",
    },
    "liquidations": {
        "label": "Liquidations",
        "hint": "Forced margin closures — must stay strictly 0.",
        "kind": "int",
    },
    "max_drawdown": {
        "label": "Max Drawdown",
        "hint": "Worst peak-to-trough drop experienced; lower is safer.",
        "kind": "pct",
    },
    "replay_ci_low": {
        "label": "Replay 95% CI Lower Bound",
        "hint": "Conservative bottom of the 95% bootstrap confidence interval; must exceed $0.",
        "kind": "usd",
    },
    "replay_completed": {
        "label": "Real-History Replay Done",
        "hint": "Confirms a verified historical backtest finished on real market data.",
        "kind": "bool_num",
    },
    "live_paper_round_trips": {
        "label": "Live Paper Round-Trips",
        "hint": "Completed buy-then-sell paper trades observed in real time.",
        "kind": "int",
    },
    "net_expectancy": {
        "label": "Net Expectancy / Trade",
        "hint": "Average net profit per completed trade after all costs.",
        "kind": "usd",
    },
    "replay_events": {
        "label": "Historical Replay Events",
        "hint": "Real earnings/catalyst events tested in the 2-year historical backtest.",
        "kind": "int",
    },
    "slippage_bps": {
        "label": "Mean Slippage (bps)",
        "hint": "Execution price drift in basis points (10 bps = 0.10%); lower is better.",
        "kind": "bps",
    },
}

PALETTE: dict[str, str] = {
    "black": "#0D0D0D",
    "surface": "#131311",
    "surface_alt": "#1A1916",
    "rule": "#2E2C26",
    "cream": "#F3EED9",
    "parchment": "#B8B19C",
    "ash": "#7A7465",
    "red": "#E62B1E",
    "orange": "#F05A1A",
    "yellow": "#F2C200",
    "cyan": "#29A8DF",
    "green": "#1FB870",
}

_VERDICT_META: dict[str, dict[str, str]] = {
    "GRADUATE_LIVE": {
        "plain": "All hurdles cleared — eligible for live arming",
        "fg": "#0D0D0D",
        "bg": "#F2C200",
        "accent": "#F2C200",
    },
    "KILL_AND_REBUILD": {
        "plain": "Failed safety or edge bar — halted for redesign",
        "fg": "#F3EED9",
        "bg": "#E62B1E",
        "accent": "#E62B1E",
    },
    "CONTINUE_PAPER": {
        "plain": "Paper soak active — gathering live evidence",
        "fg": "#0D0D0D",
        "bg": "#29A8DF",
        "accent": "#29A8DF",
    },
}

_SLEEVES: tuple[tuple[str, str, str, str], ...] = (
    ("polymarket", "Polymarket (PM)", "PM", "Event contracts (Engines 1A/1B)"),
    ("kalshi", "Kalshi (PM)", "PM", "US-regulated event markets (Engine 1A)"),
    ("hl_carry", "HL Carry 2A", "HL", "Delta-neutral spot+perp funding harvest"),
    ("hl_tsmom", "HL TSMOM 2B", "HL", "Carry-aligned crypto trend following"),
    ("alpaca", "Alpaca Catalysts", "Alpaca", "US stock earnings & catalyst drift (PEAD · Engine 3)"),
)

_LEDGER_EXPLAINERS: dict[str, str] = {
    "account_ledger_paper": "Alpaca paper account fills, snapshots, and cash accounting.",
    "account_ledger_live": "Alpaca live-money ledger (expected missing while paper-only).",
    "account_ledger": "Legacy combined ledger path (unused in split paper/live mode).",
    "scoring": "Settled prediction-market outcomes and Brier Skill Scores (BSS · Engine 1B).",
    "positions": "Legacy equity positions DB (superseded by portfolio_state.json).",
    "polymarket_positions": "Open Polymarket paper bets linked to blind estimates.",
    "hl_paper": "Hyperliquid paper sleeves, funding telemetry, positions, and equity curve.",
    "llm_budget": "Daily cap ledger for general LLM calls ($0.50/day ceiling).",
    "system1_budget": "Daily cap ledger for fast System 1 rubric calls ($0.10/day ceiling).",
}

_SYSTEMD_EXPLAINERS: dict[str, str] = {
    "financebot": "Main Alpaca dual-horizon equities trading loop (paper mode).",
    "financebot-venues-runner": "Background paper runner for Hyperliquid, Polymarket & Kalshi.",
    "financebot-venues": "Venue health monitor & connectivity watchdog.",
    "financebot-intel.timer": "10-minute timer that triggers the live news & economic data collector.",
    "financebot-intel.service": "Actual pass/fail verdict of the latest 10-minute live news collection pass.",
    "financebot-watchdog.timer": "5-minute timer schedule that triggers the health check.",
    "financebot-watchdog.service": "Actual pass/fail verdict of the latest 5-minute health check.",
    "financebot-curate.service": "Weekly Sunday stock-picker (universe curation + AI macro check).",
    "financebot-sentiment.service": "Weekday daily market-mood scorer.",
}

JARGON_GLOSSARY: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "01 // ENGINES & VENUES",
        (
            (
                "PM Structural Arb (Engine 1A)",
                "Arbitrage across mispriced YES/NO bundles or between Polymarket and Kalshi when combined prices lock in a mechanical spread below $1.00.",
            ),
            (
                "Blind Kelly & odds_seen=False (Engine 1B)",
                "Anti-hindsight discipline: the model logs its own probability BEFORE seeing market odds (odds_seen=False), then sizes bets conservatively via fractional Kelly math.",
            ),
            (
                "HL Spot+Perp Carry (Engine 2A)",
                "On Hyperliquid, buying spot crypto and shorting its perpetual future neutralizes price swings to harvest positive funding-rate interest.",
            ),
            (
                "TSMOM (Engine 2B)",
                "Time-Series Momentum — rides multi-week crypto price trends only when funding rates confirm the trade is not overcrowded.",
            ),
            (
                "PEAD / Alpaca Catalysts (Engine 3)",
                "Post-Earnings Announcement Drift — stocks tend to keep drifting in the direction of an earnings surprise for days after the report.",
            ),
            (
                "SGOV Idle-Cash Buffer",
                "Ultra-short US Treasury ETF (0–3 month T-bills). Activates at $25k+ equity so reserve cash earns yield, tracked strictly separate from trading PnL.",
            ),
        ),
    ),
    (
        "02 // METRICS & STATISTICAL TESTS",
        (
            (
                "CONTINUE_PAPER / GRADUATE_LIVE",
                "Binary graduation gate verdicts. Every engine stays in CONTINUE_PAPER until 100% of safety, sample-size, and net-edge hurdles pass for GRADUATE_LIVE.",
            ),
            (
                "Brier Skill Score (BSS)",
                "Measures probability forecast accuracy versus the crowd's market price: > 0 beats the market, 0 ties, < 0 trails it.",
            ),
            (
                "Maker Fill Integrity",
                "Share of passive paper limit quotes that genuinely traded through at a strictly later snapshot. Must reach >= 90% so paper profits are real.",
            ),
            (
                "95% Bootstrap CI",
                "Day-blocked statistical stress test resampling historical days thousands of times. If the 95% interval still crosses $0, edge is not yet proven.",
            ),
            (
                "Sharpe (ann.) & Max Drawdown",
                "Sharpe is annualized reward per unit of volatility (> 1.0 solid, > 2.0 strong). Max Drawdown is the worst peak-to-trough drop.",
            ),
            (
                "Slippage (bps) & C_intel",
                "Slippage measures fill drift in basis points (10 bps = 0.10%). C_intel is daily AI/LLM research spend, hard-capped at $0.15/day.",
            ),
        ),
    ),
    (
        "03 // CAPITAL ROUTING & SAFETY",
        (
            (
                "g_hat (28d growth)",
                "Estimated 28-day growth rate per sleeve. The Capital Router tilts weight toward stronger sleeves without breaching venue caps (PM<=60%, HL<=45%, Alpaca<=50%).",
            ),
            (
                "Dual-Horizon Regime Throttle",
                "0.70x–1.20x market-regime risk dial. Below 1.00x moves funds into Reserve cash; above 1.00x leans into healthy trend regimes.",
            ),
            (
                "Shadow-Only Demotion",
                "If any sleeve hits -30% drawdown or worse, the router automatically cuts its capital allocation to 0% (observation only).",
            ),
            (
                "High-Watermark & 24h Anchor",
                "High-Watermark is peak equity ever reached. 24h Anchor is the rolling 24-hour baseline used to enforce the -6% daily-loss limit.",
            ),
            (
                "Breaker Latch & Dual-Latch",
                "Breaker Latch halts the bot durably if 24h loss hits -6%. Dual-Latch blocks live money unless BOTH an env flag AND a signed per-engine arm file exist.",
            ),
            (
                "Canonical Receipt SHA-256",
                "Tamper-evident cryptographic hash proving the exact inputs and graduation verdicts have not been altered.",
            ),
            (
                "Live News Query Pipeline",
                "24/7 background collector running every 10 minutes to fetch real-time GDELT, Alpaca News, SEC 8-K filings, Geopolitical Risk (GPR), FRED macro data, and Fed/BLS/SEC policy feeds for all AI decision engines.",
            ),
        ),
    ),
)


def _format_usd(value: object) -> str:
    try:
        if value is None or isinstance(value, bool):
            return "unknown"
        number = float(value)  # type: ignore[arg-type]
        if number < 0:
            return f"-${abs(number):,.2f}"
        return f"${number:,.2f}"
    except (TypeError, ValueError):
        return "unknown"


def _format_usd_precise(value: object) -> str:
    """Format sub-dollar non-zero amounts to 4 decimals so $0.0077 never rounds to $0.00."""
    try:
        if value is None or isinstance(value, bool):
            return "unknown"
        number = float(value)  # type: ignore[arg-type]
        if 0.0 < abs(number) < 1.0:
            if number < 0:
                return f"-${abs(number):,.4f}"
            return f"${number:,.4f}"
        if number < 0:
            return f"-${abs(number):,.2f}"
        return f"${number:,.2f}"
    except (TypeError, ValueError):
        return "unknown"


def _format_qty(value: object) -> str:
    """Format fractional stock share quantities cleanly (up to 4 decimals)."""
    try:
        if value is None or isinstance(value, bool):
            return "unknown"
        number = float(value)  # type: ignore[arg-type]
        if number == int(number):
            return f"{int(number):,}"
        return f"{number:,.4f}"
    except (TypeError, ValueError):
        return "unknown"


def _format_pct(value: object) -> str:
    try:
        if value is None or isinstance(value, bool):
            return "unknown"
        number = float(value)  # type: ignore[arg-type]
        return f"{number * 100.0:.1f}%"
    except (TypeError, ValueError):
        return "unknown"


def _format_number(value: object) -> str:
    try:
        if value is None or isinstance(value, bool):
            return "unknown"
        number = float(value)  # type: ignore[arg-type]
        if number == int(number):
            return f"{int(number):,}"
        if abs(number) >= 10:
            return f"{number:,.2f}"
        return f"{number:,.4f}"
    except (TypeError, ValueError):
        return "unknown"


def _format_metric_value(metric_name: str, value: object) -> str:
    if value is None or isinstance(value, bool):
        return "pending"
    kind = _METRIC_META.get(metric_name, {}).get("kind", "num")
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "unknown"
    if kind == "usd":
        return _format_usd(number)
    if kind == "pct":
        return f"{number * 100.0:.1f}%"
    if kind == "int":
        return f"{int(round(number)):,}"
    if kind == "days":
        return f"{number:.2f}d" if number < 1.0 else f"{number:.1f}d"
    if kind == "bps":
        return f"{number:.1f} bps"
    if kind == "bool_num":
        return "YES" if number >= 1.0 else "NO"
    return _format_number(number)


def _format_threshold(metric_name: str, threshold: float, comparator: str) -> str:
    comp_map = {"ge": "≥", "gt": ">", "le": "≤", "lt": "<", "eq": "="}
    symbol = comp_map.get(comparator, comparator)
    target = _format_metric_value(metric_name, threshold)
    return f"{symbol} {target}"


def _format_timestamp(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return "unknown"
    try:
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso)
        return dt.strftime("%Y-%m-%d %H:%M UTC")
    except ValueError:
        return text[:19]


def _humanize_reason(reason: str) -> str:
    text = str(reason or "").strip()
    if not text:
        return ""
    friendly_exact = {
        "otherwise": "Still collecting observation days, funding ticks, or positive net edge",
        "insufficient days/opportunities": "Need more paper observation days and confirmed arb opportunities",
        "invalid/missing required numeric fields (fail closed)": "Waiting for resolved contracts / replay metrics to be recorded",
    }
    if text in friendly_exact:
        return friendly_exact[text]
    if text.startswith("incomplete_metrics:"):
        raw_fields = text.split(":", 1)[1].split(",")
        pretty = [
            _METRIC_META.get(f.strip(), {}).get("label", f.strip())
            for f in raw_fields
            if f.strip()
        ]
        return "Need data: " + ", ".join(pretty)
    if text.startswith("missing_metrics:"):
        raw_fields = text.split(":", 1)[1].split(",")
        pretty = [
            _METRIC_META.get(f.strip(), {}).get("label", f.strip())
            for f in raw_fields
            if f.strip()
        ]
        return "Not recorded: " + ", ".join(pretty)
    if text.startswith("missing_or_invalid_env:"):
        return "Env flag off (" + text.split(":", 1)[1] + ")"
    if text.startswith("arm file is not readable:"):
        return "No signed arm file on disk (paper safety active)"
    return " ".join(text.split("_"))


def _verdict_color(verdict: str) -> str:
    meta = _VERDICT_META.get(verdict)
    if meta is not None:
        return meta["accent"]
    return PALETTE["cyan"]


def _status_color(status: str) -> str:
    if status in ("ok", "active"):
        return PALETTE["green"]
    if status in ("corrupt", "failed"):
        return PALETTE["red"]
    if status == "missing":
        return PALETTE["yellow"]
    return PALETTE["parchment"]


def _equity_from_snapshot(snapshot: object) -> float | None:
    """Return latest equity from the rolling curve, if provable."""
    curve = getattr(snapshot, "equity_curve", ()) or ()
    for point in reversed(tuple(curve)):
        equity = point.get("equity") if isinstance(point, dict) else None
        if equity is not None:
            try:
                return float(equity)
            except (TypeError, ValueError):
                continue
    portfolio_equity = getattr(snapshot, "portfolio_equity", None)
    if portfolio_equity is not None:
        try:
            return float(portfolio_equity)
        except (TypeError, ValueError):
            return None
    high_watermark = getattr(snapshot, "high_watermark_equity", None)
    if high_watermark is not None:
        try:
            return float(high_watermark)
        except (TypeError, ValueError):
            return None
    return None


def _dict_rows(mapping: object) -> list[dict[str, object]]:
    if not isinstance(mapping, dict):
        return []
    rows: list[dict[str, object]] = []
    for key, value in mapping.items():
        if isinstance(value, dict):
            row: dict[str, object] = {"market_id": str(key)}
            row.update({str(k): v for k, v in value.items()})
            rows.append(row)
        else:
            rows.append({"key": str(key), "value": value})
    return rows


def _extract_market_questions(blind_log_tail: object) -> dict[str, str]:
    """Map Polymarket market_id -> human-readable question from the blind diary."""
    questions: dict[str, str] = {}
    if not isinstance(blind_log_tail, (list, tuple)):
        return questions
    for entry in blind_log_tail:
        if not isinstance(entry, dict):
            continue
        market = entry.get("market")
        if isinstance(market, dict):
            market_id = str(market.get("market_id", "")).strip()
            question = str(market.get("question", "")).strip()
            if market_id and question:
                questions[market_id] = question
    return questions


def _flatten_blind_log(blind_log_tail: object) -> list[dict[str, object]]:
    """Turn nested blind-log JSON entries into crisp, readable table rows."""
    rows: list[dict[str, object]] = []
    if not isinstance(blind_log_tail, (list, tuple)):
        return rows
    for entry in reversed(tuple(blind_log_tail)):
        if not isinstance(entry, dict):
            continue
        est = entry.get("estimate") if isinstance(entry.get("estimate"), dict) else {}
        mkt = entry.get("market") if isinstance(entry.get("market"), dict) else {}
        prob = est.get("probability")
        low = est.get("lower_bound")
        odds_seen = est.get("odds_seen")
        rows.append(
            {
                "question": str(
                    mkt.get("question")
                    or est.get("market_id")
                    or entry.get("entry_type", "entry")
                ),
                "prob": f"{float(prob) * 100.0:.1f}%" if isinstance(prob, (int, float)) else "—",
                "low": f"{float(low) * 100.0:.1f}%" if isinstance(low, (int, float)) else "—",
                "odds_seen": odds_seen,
                "model": str(est.get("model_or_rule") or "—"),
                "decided_at": _format_timestamp(est.get("decided_at")),
            }
        )
    return rows


def _format_table_counts(counts: dict[str, object]) -> str:
    if not counts:
        return "—"
    parts = [f"{k}:{v}" for k, v in counts.items()]
    summary = " · ".join(parts)
    return summary[:150] + ("…" if len(summary) > 150 else "")


def _format_age_short(age_seconds: object) -> str:
    if not isinstance(age_seconds, (int, float)) or isinstance(age_seconds, bool):
        return "unknown"
    sec = max(0.0, float(age_seconds))
    if sec < 90.0:
        return f"{int(round(sec))}s ago"
    if sec < 3600.0:
        return f"{int(round(sec / 60.0))}m ago"
    return f"{sec / 3600.0:.1f}h ago"


def _format_bytes_short(num_bytes: object) -> str:
    try:
        n = int(num_bytes)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "0 B"
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024.0:.1f} KB"
    return f"{n / (1024.0 * 1024.0):.1f} MB"


def _news_pipeline_badge_state(snapshot: object) -> tuple[str, str, str, str]:
    """Return ``(label, subtitle, accent_color, tooltip)`` for the live news pipeline."""
    status = str(getattr(snapshot, "news_pipeline_status", "missing") or "missing")
    healthy = bool(getattr(snapshot, "news_pipeline_healthy", False))
    fresh = bool(getattr(snapshot, "news_pipeline_fresh", False))
    age_sec = getattr(snapshot, "news_pipeline_age_seconds", None)
    age_txt = _format_age_short(age_sec)
    counts = dict(getattr(snapshot, "news_pipeline_counts", {}) or {})
    errors = tuple(getattr(snapshot, "news_pipeline_errors", ()) or ())
    news_bytes = int(getattr(snapshot, "news_jsonl_bytes", 0) or 0)
    gdelt_n = int(counts.get("gdelt", 0))
    alpaca_n = int(counts.get("alpaca_news", 0))
    tip = (
        "Health of the 24/7 live news query pipeline (Real-Time GDELT, Alpaca News, "
        "SEC 8-K, Geopolitical Risk, FRED, Fed/BLS/SEC Policy RSS). Runs every 10 minutes; "
        "open Tab 05D for per-source counts and recent headlines."
    )
    if status == "corrupt":
        return ("CORRUPT", "status file unreadable", PALETTE["red"], tip)
    if status == "missing":
        return ("MISSING", "no collector run yet", PALETTE["red"], tip)
    if healthy:
        return ("HEALTHY", f"{age_txt} · GDELT {gdelt_n} · Alpaca {alpaca_n}", PALETTE["green"], tip)
    if news_bytes <= 0:
        return ("EMPTY STORE", f"news.jsonl 0 B · {age_txt}", PALETTE["red"], tip)
    if not fresh:
        return ("STALE", f"{age_txt} (limit 30m)", PALETTE["orange"], tip)
    err_note = f"{len(errors)} feed error(s)" if errors else "required feed returned 0"
    return ("UNHEALTHY", f"{err_note} · {age_txt}", PALETTE["red"], tip)


def _retro_chart_layout(title: str, *, height: int = 330) -> dict[str, object]:
    """1980s Swiss-Japanese print & CRT oscilloscope chart layout."""
    return {
        "title": {
            "text": title.upper(),
            "font": {
                "color": PALETTE["cream"],
                "size": 13,
                "family": "IBM Plex Mono, Space Mono, monospace",
            },
            "x": 0.02,
            "xanchor": "left",
        },
        "height": height,
        "paper_bgcolor": PALETTE["black"],
        "plot_bgcolor": "#0A0A09",
        "font": {
            "color": PALETTE["cream"],
            "family": "IBM Plex Mono, Space Mono, monospace",
            "size": 11,
        },
        "margin": {"l": 56, "r": 24, "t": 44, "b": 70},
        "showlegend": True,
        "legend": {
            "bgcolor": "rgba(13, 13, 13, 0.92)",
            "bordercolor": PALETTE["rule"],
            "borderwidth": 1,
            "font": {"color": PALETTE["cream"], "size": 10},
            "orientation": "h",
            "yanchor": "top",
            "y": -0.22,
            "xanchor": "left",
            "x": 0.0,
        },
        "hoverlabel": {
            "bgcolor": PALETTE["cream"],
            "bordercolor": PALETTE["black"],
            "font": {
                "color": PALETTE["black"],
                "size": 11,
                "family": "IBM Plex Mono, monospace",
            },
        },
        "xaxis": {
            "showline": True,
            "mirror": True,
            "linecolor": PALETTE["cream"],
            "linewidth": 1.2,
            "gridcolor": "rgba(243, 238, 217, 0.08)",
            "zerolinecolor": "rgba(243, 238, 217, 0.22)",
            "tickfont": {"color": PALETTE["parchment"], "size": 10},
            "title_font": {"color": PALETTE["parchment"], "size": 10},
        },
        "yaxis": {
            "showline": True,
            "mirror": True,
            "linecolor": PALETTE["cream"],
            "linewidth": 1.2,
            "gridcolor": "rgba(243, 238, 217, 0.08)",
            "zerolinecolor": "rgba(243, 238, 217, 0.22)",
            "tickfont": {"color": PALETTE["parchment"], "size": 10},
            "title_font": {"color": PALETTE["parchment"], "size": 10},
        },
    }


def _pill_html(
    label: str,
    *,
    border: str = "#F3EED9",
    color: str = "#F3EED9",
    bg: str = "transparent",
) -> str:
    return (
        f'<span class="vhs-pill" style="border-color:{border};color:{color};background:{bg};">'
        f"{html.escape(label)}</span>"
    )


def _stamp_html(label: str, *, bg: str = "#E62B1E", fg: str = "#F3EED9") -> str:
    return (
        f'<span class="vhs-stamp" style="background:{bg};color:{fg};">'
        f"{html.escape(label)}</span>"
    )


def _section_band_html(code: str, title: str, subtitle: str, *, accent: str = "#E62B1E") -> str:
    return (
        '<div class="vhs-sec">'
        f'<div class="vhs-sec-bar" style="border-left:6px solid {accent};">'
        f'<span class="vhs-sec-code">{html.escape(code)}</span>'
        f'<span class="vhs-sec-title">{html.escape(title)}</span>'
        "</div>"
        f'<div class="vhs-sec-sub">{html.escape(subtitle)}</div>'
        "</div>"
    )


def _tape_strip_html(cells: list[tuple[str, str, str, str, str]]) -> str:
    """Render a crisp architectural N-cell KPI tape strip.

    Each tuple is (label, value, sub, value_color, tooltip).
    """
    n = max(1, len(cells))
    items: list[str] = []
    for label, value, sub, color, tip in cells:
        sub_html = f'<div class="vhs-cell-sub">{html.escape(sub)}</div>' if sub else ""
        val_cls = "vhs-cell-val vhs-cell-val-sm" if len(value) > 14 else "vhs-cell-val"
        items.append(
            f'<div class="vhs-cell" title="{html.escape(tip)}">'
            f'<div class="vhs-cell-lbl">{html.escape(label)} <span class="vhs-qmark">?</span></div>'
            f'<div class="{val_cls}" style="color:{color};">{html.escape(value)}</div>'
            f"{sub_html}"
            "</div>"
        )
    return (
        f'<div class="vhs-strip" style="grid-template-columns:repeat({n},minmax(0,1fr));">'
        + "".join(items)
        + "</div>"
    )


def _table_html(
    headers: list[str],
    rows: list[list[str]],
    *,
    raw_cols: set[int] | None = None,
    right_cols: set[int] | None = None,
    empty_msg: str = "NO RECORDS YET.",
) -> str:
    """Render a high-contrast Swiss-Japanese print HTML table.

    ``raw_cols`` indicates column indices whose cell strings are already
    safe pre-escaped HTML fragments (e.g., badges/bars). All other cells
    are strictly escaped with ``html.escape``.
    """
    if not rows:
        return f'<div class="vhs-empty">{html.escape(empty_msg)}</div>'
    raw_set = raw_cols or set()
    right_set = right_cols or set()
    th_parts = []
    for idx, head in enumerate(headers):
        cls = ' class="vhs-num"' if idx in right_set else ""
        th_parts.append(f"<th{cls}>{html.escape(head)}</th>")
    body_parts = []
    for row in rows:
        td_parts = []
        for idx, cell in enumerate(row):
            cls = ' class="vhs-num"' if idx in right_set else ""
            content = cell if idx in raw_set else html.escape(str(cell))
            td_parts.append(f"<td{cls}>{content}</td>")
        body_parts.append("<tr>" + "".join(td_parts) + "</tr>")
    return (
        '<div class="vhs-table-wrap"><table class="vhs-table">'
        "<thead><tr>"
        + "".join(th_parts)
        + "</tr></thead><tbody>"
        + "".join(body_parts)
        + "</tbody></table></div>"
    )


def _engine_card_html(engine_id: str, verdict: str, item: object, *, row_group: str = "top") -> str:
    """Render one 1980s cassette-spec poster card for an engine."""
    label = _ENGINE_LABELS.get(engine_id, engine_id)
    cat_code = _ENGINE_CATALOG.get(engine_id, "00 / 05")
    meta = _ENGINE_EXPLAINERS.get(engine_id, {})
    venue_badge = meta.get("venue_badge", ENGINE_VENUE.get(engine_id, "").upper())
    accent = meta.get("accent", PALETTE["red"])
    plain_title = meta.get("plain_title", "")
    summary = meta.get("summary", "")
    vmeta = _VERDICT_META.get(verdict, _VERDICT_META["CONTINUE_PAPER"])
    overall = float(getattr(item, "overall_progress", 0.0) or 0.0) if item is not None else 0.0
    overall_pct = int(round(overall * 100.0))

    rows_html: list[str] = []
    if item is None:
        rows_html.append('<div class="vhs-empty-inline">NO TELEMETRY COMPUTED YET.</div>')
    else:
        for metric in getattr(item, "metrics", ()):
            m_meta = _METRIC_META.get(metric.metric, {})
            friendly = m_meta.get("label", metric.metric)
            hint = m_meta.get("hint", "")
            current_txt = _format_metric_value(metric.metric, metric.current)
            target_txt = _format_threshold(metric.metric, metric.threshold, metric.comparator)
            pct = max(0.0, min(100.0, float(metric.progress) * 100.0))
            bar_color = (
                PALETTE["yellow"]
                if metric.met
                else (PALETTE["cyan"] if pct > 0 else PALETTE["rule"])
            )
            box_char = "■" if metric.met else "□"
            box_col = PALETTE["yellow"] if metric.met else PALETTE["ash"]
            rows_html.append(
                f'<div class="vhs-mrow" title="{html.escape(hint)}">'
                '<div class="vhs-mhead">'
                f'<span class="vhs-mname"><span style="color:{box_col};margin-right:5px;">{box_char}</span>'
                f'<strong>{html.escape(friendly)}</strong>'
                f'<span class="vhs-mcode">{html.escape(metric.metric)}</span></span>'
                f'<span class="vhs-mval">{html.escape(current_txt)}'
                f'<span class="vhs-mtarget"> / {html.escape(target_txt)}</span></span>'
                "</div>"
                '<div class="vhs-mtrack">'
                f'<div class="vhs-mfill" style="width:{pct:.1f}%;background:{bar_color};"></div>'
                "</div>"
                "</div>"
            )

    reasons = tuple(getattr(item, "reasons", ()) or ()) if item is not None else ()
    footer_html = ""
    if reasons:
        translated = [_humanize_reason(r) for r in reasons]
        footer_html = (
            '<div class="vhs-card-foot">'
            '<span class="vhs-foot-tag">PENDING //</span> '
            + html.escape(" · ".join(translated))
            + "</div>"
        )

    row_cls = "vhs-ecard vhs-ecard-top" if row_group == "top" else "vhs-ecard vhs-ecard-bot"
    return (
        f'<div class="{row_cls}" style="border-top:4px solid {accent};">'
        '<div class="vhs-ecard-reg">'
        '<div class="vhs-reg-left">'
        f'<span class="vhs-reg-sq" style="background:{accent};"><span class="vhs-reg-dot"></span></span>'
        '<div class="vhs-reg-meta">'
        f'<div>ENGINE {html.escape(engine_id)} // {html.escape(venue_badge)}</div>'
        f'<div>{html.escape(plain_title.upper())}</div>'
        "</div>"
        "</div>"
        f'<span class="vhs-cat-num">{html.escape(cat_code)}</span>'
        "</div>"
        '<div class="vhs-ecard-hero">'
        '<div class="vhs-ecard-titles">'
        f'<div class="vhs-ecard-name">{html.escape(label)}</div>'
        f'<div class="vhs-ecard-desc">{html.escape(summary)}</div>'
        "</div>"
        '<div class="vhs-ecard-pct-box">'
        f'<div class="vhs-outline-num">{overall_pct}<span class="vhs-outline-sym">%</span></div>'
        '<div class="vhs-pct-cap">GATE READY</div>'
        "</div>"
        "</div>"
        '<div class="vhs-ecard-verdict">'
        f'{_stamp_html(verdict, bg=vmeta["bg"], fg=vmeta["fg"])}'
        f'<span class="vhs-vplain">{html.escape(vmeta["plain"])}</span>'
        "</div>"
        f'<div class="vhs-mlist">{"".join(rows_html)}</div>'
        f"{footer_html}"
        '<div class="vhs-ecard-stripe"></div>'
        "</div>"
    )


def _css_block() -> str:
    return """<style>
@import url('https://fonts.googleapis.com/css2?family=Archivo+Black&family=IBM+Plex+Mono:wght@400;500;600;700&family=Space+Grotesk:wght@400;500;600;700&display=swap');

:root {
  --vhs-black: #0D0D0D;
  --vhs-surface: #131311;
  --vhs-alt: #1A1916;
  --vhs-rule: #2E2C26;
  --vhs-cream: #F3EED9;
  --vhs-parchment: #B8B19C;
  --vhs-ash: #7A7465;
  --vhs-red: #E62B1E;
  --vhs-orange: #F05A1A;
  --vhs-yellow: #F2C200;
  --vhs-cyan: #29A8DF;
  --vhs-green: #1FB870;
}

/* Global Blueprint / CRT Drafting Canvas */
html, body, [data-testid="stAppViewContainer"] {
  background-color: #0D0D0D !important;
  background-image:
    linear-gradient(to right, rgba(243, 238, 217, 0.045) 1px, transparent 1px),
    linear-gradient(to bottom, rgba(243, 238, 217, 0.045) 1px, transparent 1px) !important;
  background-size: 28px 28px !important;
  color: #F3EED9 !important;
  font-family: 'Space Grotesk', 'Helvetica Neue', Arial, sans-serif !important;
}

[data-testid="stHeader"] {
  background: rgba(13, 13, 13, 0.94) !important;
  border-bottom: 1px solid #2E2C26 !important;
  height: 2.6rem !important;
}

/* Sidebar — Cassette Spine Aesthetic */
[data-testid="stSidebar"] {
  background: #0A0A09 !important;
  border-right: 2px solid #F3EED9 !important;
  box-shadow: inset 6px 0 0 #E62B1E;
}
[data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p,
[data-testid="stSidebar"] label {
  color: #F3EED9 !important;
  font-family: 'IBM Plex Mono', monospace !important;
  font-size: 12px !important;
}
[data-testid="stSidebar"] input {
  background: #141412 !important;
  color: #F3EED9 !important;
  border: 1.5px solid #F3EED9 !important;
  border-radius: 0 !important;
  font-family: 'IBM Plex Mono', monospace !important;
  font-size: 12px !important;
}

.block-container {
  padding-top: 3.1rem !important;
  padding-bottom: 3rem !important;
  max-width: 1460px;
}

#MainMenu, footer, [data-testid="stDecoration"] {
  visibility: hidden;
  height: 0;
}

/* Buttons — Sharp Swiss Print */
.stButton > button {
  border-radius: 0 !important;
  border: 1.5px solid #F3EED9 !important;
  background: #E62B1E !important;
  color: #F3EED9 !important;
  font-family: 'IBM Plex Mono', monospace !important;
  font-weight: 700 !important;
  text-transform: uppercase !important;
  letter-spacing: 0.08em !important;
  font-size: 12px !important;
  box-shadow: 3px 3px 0 #F3EED9 !important;
  transition: transform 90ms ease !important;
}
.stButton > button:hover {
  background: #F2C200 !important;
  color: #0D0D0D !important;
  border-color: #F3EED9 !important;
  transform: translate(-1px, -1px);
}

/* Tabs — Cassette Catalog Index Bar */
.stTabs [data-baseweb="tab-list"] {
  gap: 0 !important;
  background: #0D0D0D !important;
  border: 1.5px solid #F3EED9 !important;
  border-radius: 0 !important;
  padding: 0 !important;
  margin-bottom: 20px !important;
  overflow-x: auto;
}
.stTabs [data-baseweb="tab"] {
  height: 46px !important;
  border-radius: 0 !important;
  padding: 0 18px !important;
  color: #B8B19C !important;
  font-family: 'IBM Plex Mono', monospace !important;
  font-weight: 700 !important;
  font-size: 12px !important;
  letter-spacing: 0.06em !important;
  text-transform: uppercase !important;
  border-right: 1px solid #2E2C26 !important;
  border-top: 4px solid transparent !important;
  background: #0D0D0D !important;
}
.stTabs [data-baseweb="tab"]:hover {
  color: #F3EED9 !important;
  background: #1A1916 !important;
}
.stTabs [aria-selected="true"] {
  background: #F3EED9 !important;
  color: #0D0D0D !important;
  border-top: 4px solid #E62B1E !important;
}
.stTabs [aria-selected="true"] p {
  color: #0D0D0D !important;
}
.stTabs [data-baseweb="tab-highlight"] {
  display: none !important;
}

/* Expanders — Sharp Matte Catalog Drawers */
[data-testid="stExpander"] {
  background: #111110 !important;
  border: 1.5px solid #F3EED9 !important;
  border-radius: 0 !important;
  margin-bottom: 14px !important;
}
[data-testid="stExpander"] summary {
  font-family: 'IBM Plex Mono', monospace !important;
  font-size: 12px !important;
  font-weight: 700 !important;
  text-transform: uppercase !important;
  letter-spacing: 0.06em !important;
  color: #F3EED9 !important;
}
[data-testid="stCodeBlock"] pre {
  background: #080807 !important;
  border: 1px solid #2E2C26 !important;
  border-radius: 0 !important;
  color: #F3EED9 !important;
}

/* Sliders & Checkboxes */
[data-testid="stSlider"] label,
[data-testid="stCheckbox"] label {
  font-family: 'IBM Plex Mono', monospace !important;
  font-size: 12px !important;
  color: #F3EED9 !important;
  font-weight: 600 !important;
}

/* Alerts & Captions */
[data-testid="stAlert"] {
  border-radius: 0 !important;
  border: 1.5px solid #F3EED9 !important;
  background: #131311 !important;
  color: #F3EED9 !important;
}

/* =========================================================
   1980s RETRO VHS / SWISS-JAPANESE PRINT COMPONENTS
   ========================================================= */

/* 1. Masthead Poster (Card 01 aesthetic) */
.vhs-masthead {
  position: relative;
  overflow: hidden;
  background: #0D0D0D;
  border: 2px solid #F3EED9;
  padding: 22px 26px 20px 26px;
  margin-bottom: 16px;
}
.vhs-masthead-ribbon {
  position: absolute;
  right: -46px;
  bottom: -24px;
  width: 240px;
  height: 78px;
  transform: rotate(-38deg);
  background: linear-gradient(
    to bottom,
    #E62B1E 0%, #E62B1E 33.3%,
    #F05A1A 33.3%, #F05A1A 66.6%,
    #F2C200 66.6%, #F2C200 100%
  );
  pointer-events: none;
}
.vhs-mh-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
  margin-bottom: 14px;
}
.vhs-reg-left {
  display: flex;
  align-items: center;
  gap: 10px;
}
.vhs-reg-sq {
  width: 20px;
  height: 20px;
  background: #E62B1E;
  display: inline-flex;
  align-items: flex-end;
  justify-content: flex-start;
  padding: 3px;
  flex-shrink: 0;
}
.vhs-reg-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #F3EED9;
  display: block;
}
.vhs-reg-meta {
  font-family: 'IBM Plex Mono', monospace;
  font-size: 10px;
  line-height: 1.35;
  letter-spacing: 0.06em;
  color: #B8B19C;
  text-transform: uppercase;
}
.vhs-mh-flag-wrap {
  display: flex;
  align-items: center;
  gap: 12px;
}
.vhs-flag {
  width: 48px;
  height: 24px;
  background: linear-gradient(
    to bottom,
    #E62B1E 0%, #E62B1E 33.3%,
    #F05A1A 33.3%, #F05A1A 66.6%,
    #F2C200 66.6%, #F2C200 100%
  );
}
.vhs-outline-mark {
  font-family: 'Archivo Black', 'Arial Black', Impact, sans-serif;
  font-size: 30px;
  line-height: 0.9;
  color: transparent;
  -webkit-text-stroke: 1.6px #F3EED9;
  letter-spacing: -0.02em;
}
.vhs-mh-title {
  font-family: 'Archivo Black', 'Arial Black', Impact, sans-serif;
  font-size: clamp(28px, 4vw, 44px);
  line-height: 0.96;
  letter-spacing: -0.02em;
  color: #F3EED9;
  text-transform: uppercase;
  margin: 0 0 8px 0;
}
.vhs-mh-title-out {
  color: transparent;
  -webkit-text-stroke: 1.8px #F3EED9;
  margin-left: 8px;
}
.vhs-mh-sub {
  font-family: 'Space Grotesk', 'Helvetica Neue', Arial, sans-serif !important;
  font-size: 14px;
  color: #B8B19C;
  max-width: 780px;
  margin: 0 0 16px 0;
  line-height: 1.48;
}
.vhs-mh-foot {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  position: relative;
  z-index: 2;
}
.vhs-cat-num {
  font-family: 'IBM Plex Mono', monospace;
  font-size: 11.5px;
  font-weight: 700;
  letter-spacing: 0.08em;
  color: #F3EED9;
  white-space: nowrap;
  flex-shrink: 0;
}
.vhs-pill {
  display: inline-block;
  font-family: 'IBM Plex Mono', monospace;
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.05em;
  text-transform: uppercase;
  padding: 2px 10px;
  border: 1px solid #F3EED9;
  border-radius: 999px;
  white-space: nowrap;
}
.vhs-stamp {
  display: inline-block;
  font-family: 'IBM Plex Mono', monospace;
  font-size: 10.5px;
  font-weight: 700;
  letter-spacing: 0.07em;
  text-transform: uppercase;
  padding: 3px 9px;
  border-radius: 0;
  white-space: nowrap;
}

/* 2. 3-Column Executive Poster Cards (Cards 04, 02, 03 homages) */
.vhs-poster-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 14px;
  margin-bottom: 16px;
}
@media (max-width: 960px) {
  .vhs-poster-grid { grid-template-columns: 1fr; }
}
.vhs-poster {
  position: relative;
  overflow: hidden;
  border: 1.5px solid #F3EED9;
  padding: 16px 18px 14px 18px;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  min-height: 174px;
}
/* Card A: Cadmium Yellow Poster (Card 04 homage) */
.vhs-poster-yellow {
  background: #F2C200;
  color: #0D0D0D;
  border-color: #F2C200;
}
.vhs-poster-yellow.vhs-poster-danger {
  background: #E62B1E;
  color: #F3EED9;
  border-color: #F3EED9;
}
.vhs-barcode {
  height: 14px;
  margin: 8px 0 10px 0;
  background: repeating-linear-gradient(
    90deg,
    #E62B1E 0px, #E62B1E 2px,
    transparent 2px, transparent 5px
  );
}
.vhs-poster-danger .vhs-barcode {
  background: repeating-linear-gradient(
    90deg,
    #0D0D0D 0px, #0D0D0D 2px,
    transparent 2px, transparent 5px
  );
}
/* Card B: Graph-Paper + Cream Band + Cerulean Corner (Card 02 homage) */
.vhs-poster-gridbg {
  background-color: #0D0D0D;
  background-image:
    linear-gradient(to right, rgba(41, 168, 223, 0.14) 1px, transparent 1px),
    linear-gradient(to bottom, rgba(41, 168, 223, 0.14) 1px, transparent 1px);
  background-size: 18px 18px;
}
.vhs-cream-band {
  background: #F3EED9;
  color: #0D0D0D;
  font-family: 'Archivo Black', 'Arial Black', sans-serif;
  font-size: 11px;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  padding: 4px 10px;
  margin: 8px -18px 10px -18px;
}
.vhs-cyan-wedge {
  position: absolute;
  right: -32px;
  bottom: -20px;
  width: 115px;
  height: 42px;
  transform: rotate(-38deg);
  background: linear-gradient(
    to bottom,
    #29A8DF 0%, #29A8DF 50%,
    #F3EED9 50%, #F3EED9 100%
  );
  pointer-events: none;
}
/* Card C: Scanlines + Double Cream Rule (Card 03 homage) */
.vhs-poster-scan {
  background-color: #0D0D0D;
  background-image: repeating-linear-gradient(
    to bottom,
    #0D0D0D 0px, #0D0D0D 5px,
    #171715 5px, #171715 6px
  );
}
.vhs-double-rule {
  border-top: 2px solid #F3EED9;
  border-bottom: 2px solid #F3EED9;
  padding: 6px 0;
  margin: 8px 0 8px 0;
}
.vhs-poster-kicker {
  font-family: 'IBM Plex Mono', monospace;
  font-size: 10px;
  font-weight: 700;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.vhs-poster-big {
  font-family: 'Archivo Black', 'Arial Black', sans-serif;
  font-size: 27px;
  line-height: 1.02;
  letter-spacing: -0.02em;
  text-transform: uppercase;
}
.vhs-poster-copy {
  font-family: 'Space Grotesk', 'Helvetica Neue', Arial, sans-serif !important;
  font-size: 12.5px;
  line-height: 1.42;
  margin-top: 6px;
}
.vhs-poster-foot {
  margin-top: 10px;
  display: flex;
  align-items: center;
  gap: 8px;
  position: relative;
  z-index: 2;
}

/* 3. Architectural KPI Tape Strip */
.vhs-strip {
  display: grid;
  border: 1.5px solid #F3EED9;
  background: #0D0D0D;
  margin-bottom: 16px;
}
@media (max-width: 960px) {
  .vhs-strip { grid-template-columns: repeat(2, minmax(0, 1fr)) !important; }
}
.vhs-cell {
  padding: 12px 14px;
  border-right: 1px solid #2E2C26;
  border-bottom: 1px solid #2E2C26;
  cursor: help;
}
.vhs-cell:last-child {
  border-right: none;
}
.vhs-cell-lbl {
  font-family: 'IBM Plex Mono', monospace;
  font-size: 10px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.07em;
  color: #B8B19C;
  margin-bottom: 5px;
}
.vhs-qmark {
  display: inline-block;
  width: 13px;
  height: 13px;
  line-height: 12px;
  text-align: center;
  border: 1px solid #7A7465;
  color: #B8B19C;
  font-size: 9px;
  margin-left: 3px;
}
.vhs-cell-val {
  font-family: 'IBM Plex Mono', monospace;
  font-size: 18px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  line-height: 1.18;
  white-space: nowrap;
}
.vhs-cell-val-sm {
  font-size: 13.5px;
  letter-spacing: -0.02em;
  padding-top: 3px;
}
.vhs-cell-sub {
  font-family: 'IBM Plex Mono', monospace;
  font-size: 10.5px;
  color: #7A7465;
  margin-top: 3px;
}

/* 4. Cream Section Header Band */
.vhs-sec {
  margin: 14px 0 14px 0;
}
.vhs-sec-bar {
  background: #F3EED9;
  color: #0D0D0D;
  padding: 7px 14px;
  display: flex;
  align-items: baseline;
  gap: 12px;
  flex-wrap: wrap;
}
.vhs-sec-code {
  font-family: 'IBM Plex Mono', monospace;
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.08em;
  color: #E62B1E;
}
.vhs-sec-title {
  font-family: 'Archivo Black', 'Arial Black', sans-serif;
  font-size: 14px;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  color: #0D0D0D;
}
.vhs-sec-sub {
  font-family: 'Space Grotesk', 'Helvetica Neue', Arial, sans-serif !important;
  font-size: 13px;
  color: #B8B19C;
  padding: 6px 0 0 2px;
  line-height: 1.45;
}

/* 5. Engine Cassette Spec Cards (Tab 1) */
.vhs-ecard {
  position: relative;
  overflow: hidden;
  background: #111110;
  border: 1.5px solid #F3EED9;
  padding: 16px 18px 20px 18px;
  margin-bottom: 16px;
  display: flex;
  flex-direction: column;
}
.vhs-ecard-top {
  min-height: 585px;
}
.vhs-ecard-bot {
  min-height: 435px;
}
.vhs-ecard-reg {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 8px;
  padding-bottom: 10px;
  margin-bottom: 10px;
  border-bottom: 1px solid #2E2C26;
}
.vhs-ecard-hero {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
  margin-bottom: 10px;
}
.vhs-ecard-name {
  font-family: 'Archivo Black', 'Arial Black', sans-serif;
  font-size: 15.5px;
  color: #F3EED9;
  text-transform: uppercase;
  line-height: 1.18;
  margin-bottom: 4px;
}
.vhs-ecard-desc {
  font-family: 'Space Grotesk', 'Helvetica Neue', Arial, sans-serif !important;
  font-size: 12.5px;
  color: #B8B19C;
  line-height: 1.4;
}
.vhs-ecard-pct-box {
  text-align: right;
  flex-shrink: 0;
}
.vhs-outline-num {
  font-family: 'Archivo Black', 'Arial Black', Impact, sans-serif;
  font-size: 38px;
  line-height: 0.92;
  color: transparent;
  -webkit-text-stroke: 1.7px #F3EED9;
  letter-spacing: -0.03em;
  font-variant-numeric: tabular-nums;
}
.vhs-outline-sym {
  font-size: 18px;
  -webkit-text-stroke: 1.2px #F3EED9;
  margin-left: 1px;
}
.vhs-pct-cap {
  font-family: 'IBM Plex Mono', monospace;
  font-size: 9px;
  letter-spacing: 0.1em;
  color: #7A7465;
  margin-top: 3px;
}
.vhs-ecard-verdict {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 8px 0;
  margin-bottom: 10px;
  border-top: 1px solid #2E2C26;
  border-bottom: 1px solid #2E2C26;
}
.vhs-vplain {
  font-family: 'Space Grotesk', 'Helvetica Neue', Arial, sans-serif !important;
  font-size: 12px;
  color: #B8B19C;
}
.vhs-mlist {
  display: flex;
  flex-direction: column;
  gap: 9px;
}
.vhs-mrow {
  cursor: help;
}
.vhs-mhead {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 6px;
  flex-wrap: wrap;
  margin-bottom: 4px;
}
.vhs-mname {
  font-family: 'Space Grotesk', 'Helvetica Neue', Arial, sans-serif !important;
  font-size: 12.5px;
  color: #F3EED9;
}
.vhs-mcode {
  font-family: 'IBM Plex Mono', monospace;
  font-size: 10px;
  color: #B8B19C;
  border: 1px solid #2E2C26;
  padding: 0 5px;
  margin-left: 5px;
}
.vhs-mval {
  font-family: 'IBM Plex Mono', monospace;
  font-size: 11.5px;
  font-weight: 700;
  color: #F3EED9;
  font-variant-numeric: tabular-nums;
}
.vhs-mtarget {
  color: #7A7465;
  font-weight: 400;
}
.vhs-mtrack {
  width: 100%;
  height: 5px;
  background: #22211D;
}
.vhs-mfill {
  height: 100%;
}
.vhs-card-foot {
  margin-top: auto;
  padding-top: 10px;
  border-top: 1px dashed #3A372F;
  font-family: 'IBM Plex Mono', monospace;
  font-size: 10.5px;
  color: #B8B19C;
  line-height: 1.4;
}
.vhs-foot-tag {
  color: #F05A1A;
  font-weight: 700;
}
.vhs-ecard-stripe {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  height: 4px;
  background: linear-gradient(
    to right,
    #E62B1E 0%, #E62B1E 33.3%,
    #F05A1A 33.3%, #F05A1A 66.6%,
    #F2C200 66.6%, #F2C200 100%
  );
}

/* 6. Swiss-Grid HTML Tables */
.vhs-table-wrap {
  width: 100%;
  overflow-x: auto;
  border: 1.5px solid #F3EED9;
  background: #0D0D0D;
  margin-bottom: 14px;
}
.vhs-table {
  width: 100%;
  border-collapse: collapse;
  font-family: 'IBM Plex Mono', monospace;
  font-size: 11.5px;
}
.vhs-table thead th {
  background: #F3EED9;
  color: #0D0D0D;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  text-align: left;
  padding: 8px 10px;
  border-right: 1px solid #C8C1A8;
  white-space: nowrap;
}
.vhs-table thead th:last-child {
  border-right: none;
}
.vhs-table tbody td {
  color: #F3EED9;
  padding: 8px 10px;
  border-bottom: 1px solid #24231E;
  border-right: 1px solid #1C1B18;
  vertical-align: middle;
  font-variant-numeric: tabular-nums;
}
.vhs-table tbody td:last-child {
  border-right: none;
}
.vhs-table tbody tr:hover {
  background: rgba(242, 194, 0, 0.07);
}
.vhs-table .vhs-num {
  text-align: right;
  white-space: nowrap;
}
.vhs-inline-bar {
  display: inline-block;
  width: 72px;
  height: 6px;
  background: #24231E;
  vertical-align: middle;
  margin-right: 7px;
}
.vhs-inline-fill {
  height: 100%;
  background: #F2C200;
}
.vhs-empty {
  border: 1.5px dashed #3A372F;
  background: #111110;
  padding: 14px 16px;
  font-family: 'IBM Plex Mono', monospace;
  font-size: 12px;
  color: #B8B19C;
  margin-bottom: 14px;
}
.vhs-empty-inline {
  font-family: 'IBM Plex Mono', monospace;
  font-size: 11px;
  color: #7A7465;
}

/* 7. Replay & Safety Poster Blocks */
.vhs-replay-box {
  background: #111110;
  border: 1.5px solid #F3EED9;
  padding: 16px 18px;
  margin-bottom: 12px;
}
.vhs-ci-bar {
  margin-top: 10px;
  padding: 8px 11px;
  font-family: 'IBM Plex Mono', monospace;
  font-size: 11.5px;
  font-weight: 700;
  border-left: 5px solid #F2C200;
  background: #0A0A09;
}
.vhs-stat-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  border: 1.5px solid #2E2C26;
  background: #0D0D0D;
  margin: 10px 0 8px 0;
}
.vhs-stat-cell {
  padding: 10px 12px;
  border-right: 1px solid #2E2C26;
  border-bottom: 1px solid #2E2C26;
  cursor: help;
}
.vhs-stat-cell:nth-child(2n) {
  border-right: none;
}
.vhs-stat-k {
  font-family: 'IBM Plex Mono', monospace;
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: #B8B19C;
}
.vhs-stat-v {
  font-family: 'IBM Plex Mono', monospace;
  font-size: 17px;
  font-weight: 700;
  color: #F3EED9;
  margin-top: 3px;
}

/* 8. Safety Split Poster (Card 04 / 05 homage) */
.vhs-safety-poster {
  display: grid;
  grid-template-columns: 1fr 22px 240px;
  border: 2px solid #F3EED9;
  margin-bottom: 18px;
  overflow: hidden;
}
@media (max-width: 820px) {
  .vhs-safety-poster { grid-template-columns: 1fr; }
}
.vhs-safety-main {
  padding: 18px 22px;
}
.vhs-safety-rib {
  background: repeating-linear-gradient(
    to bottom,
    #E62B1E 0px, #E62B1E 4px,
    #0D0D0D 4px, #0D0D0D 8px
  );
}
.vhs-safety-side {
  background: #0D0D0D;
  color: #F3EED9;
  padding: 18px 18px;
  display: flex;
  flex-direction: column;
  justify-content: center;
  align-items: flex-start;
  gap: 8px;
}

/* 9. Glossary Cards & Sidebar */
.vhs-gloss-cat {
  background: #F3EED9;
  color: #0D0D0D;
  font-family: 'IBM Plex Mono', monospace;
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.07em;
  padding: 5px 9px;
  margin-bottom: 8px;
}
.vhs-gloss-item {
  border-left: 3px solid #E62B1E;
  background: #0D0D0D;
  border-top: 1px solid #24231E;
  border-right: 1px solid #24231E;
  border-bottom: 1px solid #24231E;
  padding: 8px 10px;
  margin-bottom: 7px;
}
.vhs-gloss-term {
  font-family: 'IBM Plex Mono', monospace;
  font-size: 11.5px;
  font-weight: 700;
  color: #F2C200;
  margin-bottom: 2px;
}
.vhs-gloss-def {
  font-size: 12px;
  color: #F3EED9;
  line-height: 1.4;
}
.vhs-sb-unit {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 6px 8px;
  margin-bottom: 5px;
  background: #131311;
  border: 1px solid #2E2C26;
  font-family: 'IBM Plex Mono', monospace;
  font-size: 11px;
}
.vhs-footer {
  border-top: 2px solid #F3EED9;
  margin-top: 24px;
  padding-top: 10px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  font-family: 'IBM Plex Mono', monospace;
  font-size: 10.5px;
  color: #B8B19C;
}
</style>"""


def render() -> None:
    """Render the full V16 1980s retro command center. Imports UI libs lazily."""
    import json as _json

    import plotly.graph_objects as go
    import streamlit as st

    st.set_page_config(
        page_title="financeBot V16 // VHS Command Center",
        page_icon="📼",
        layout="wide",
        initial_sidebar_state="expanded",
    )

    st.markdown(_css_block(), unsafe_allow_html=True)

    # ------------------------------------------------------------------
    # Sidebar — Cassette Spine Control Deck
    # ------------------------------------------------------------------
    st.sidebar.markdown(
        '<div style="border:1.5px solid #F3EED9;padding:12px 12px 10px 12px;margin-bottom:12px;background:#0D0D0D;">'
        '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">'
        '<span class="vhs-reg-sq" style="background:#E62B1E;width:16px;height:16px;"><span class="vhs-reg-dot" style="width:5px;height:5px;"></span></span>'
        '<span class="vhs-flag" style="width:36px;height:16px;"></span>'
        "</div>"
        '<div style="font-family:\'Archivo Black\',sans-serif;font-size:18px;color:#F3EED9;line-height:1.05;letter-spacing:-0.01em;">FINANCEBOT V16</div>'
        '<div style="font-family:\'IBM Plex Mono\',monospace;font-size:10px;color:#F2C200;margin-top:4px;letter-spacing:0.06em;">READ-ONLY CONTROL DECK</div>'
        '<div style="font-size:11px;color:#B8B19C;margin-top:4px;line-height:1.35;">Cannot place trades or mutate disk state.</div>'
        "</div>",
        unsafe_allow_html=True,
    )

    refresh = st.sidebar.button("↻ REFRESH SNAPSHOT", type="primary", width="stretch")
    default_dir = str(resolve_dashboard_dir())
    data_dir_text = st.sidebar.text_input(
        "DATA DIRECTORY",
        value=default_dir,
        help="Folder containing models/ and artifacts/research/ (default: /opt/financebot).",
    )
    check_systemd = st.sidebar.checkbox(
        "CHECK LIVE SYSTEMD",
        value=True,
        help="Bounded 2-second read-only systemctl is-active check.",
    )
    auto_refresh = st.sidebar.checkbox(
        "SHOW RELOAD NOTE",
        value=False,
        help="Displays a reminder that browser reload pulls a fresh read-only snapshot.",
    )
    if auto_refresh:
        st.sidebar.caption("Reload browser anytime to fetch a fresh read-only ledger snapshot.")
    if refresh:
        st.sidebar.markdown(
            '<div style="background:#F2C200;color:#0D0D0D;font-family:\'IBM Plex Mono\',monospace;'
            'font-size:11px;font-weight:700;padding:5px 8px;margin-bottom:8px;">SNAPSHOT RELOADED.</div>',
            unsafe_allow_html=True,
        )

    base_dir = Path(data_dir_text.strip()) if data_dir_text.strip() else resolve_dashboard_dir()
    snapshot = load_v16_dashboard_snapshot(base_dir, check_systemd=bool(check_systemd))

    st.sidebar.markdown(
        '<div style="background:#F3EED9;color:#0D0D0D;font-family:\'IBM Plex Mono\',monospace;'
        'font-size:10.5px;font-weight:700;padding:4px 8px;margin:12px 0 7px 0;letter-spacing:0.07em;">'
        "SYSTEMD DAEMONS</div>",
        unsafe_allow_html=True,
    )
    if snapshot.systemd_statuses:
        unit_cards: list[str] = []
        for unit in DEFAULT_SYSTEMD_UNITS:
            status = snapshot.systemd_statuses.get(unit, "unknown")
            color = _status_color(status)
            desc = _SYSTEMD_EXPLAINERS.get(unit, "")
            unit_cards.append(
                f'<div class="vhs-sb-unit" title="{html.escape(desc)}">'
                f'<span style="color:#F3EED9;">{html.escape(unit)}</span>'
                f'<span style="color:{color};font-weight:700;">■ {html.escape(str(status).upper())}</span>'
                "</div>"
            )
        st.sidebar.markdown("".join(unit_cards), unsafe_allow_html=True)
    else:
        st.sidebar.caption("Enable CHECK LIVE SYSTEMD above to inspect background units.")

    st.sidebar.markdown(
        '<div style="background:#F3EED9;color:#0D0D0D;font-family:\'IBM Plex Mono\',monospace;'
        'font-size:10.5px;font-weight:700;padding:4px 8px;margin:12px 0 7px 0;letter-spacing:0.07em;">'
        "QUICK DECODER</div>"
        '<div style="border:1px solid #2E2C26;background:#0D0D0D;padding:8px 9px;'
        'font-family:\'IBM Plex Mono\',monospace;font-size:10.5px;color:#B8B19C;line-height:1.55;">'
        '<strong style="color:#F2C200;">PM</strong> = Polymarket & Kalshi<br>'
        '<strong style="color:#29A8DF;">HL</strong> = Hyperliquid crypto<br>'
        '<strong style="color:#F3EED9;">TSMOM</strong> = Trend following<br>'
        '<strong style="color:#F3EED9;">PEAD</strong> = Post-earnings drift<br>'
        '<strong style="color:#F3EED9;">BSS</strong> = Forecast skill (&gt;0 beats mkt)<br>'
        '<strong style="color:#F3EED9;">SGOV</strong> = US T-bill cash ETF'
        "</div>",
        unsafe_allow_html=True,
    )

    # ------------------------------------------------------------------
    # Shared Telemetry Metrics
    # ------------------------------------------------------------------
    equity = _equity_from_snapshot(snapshot)
    risk_name = snapshot.risk_state_name or "unknown"
    daily_cap = float(getattr(snapshot, "c_intel_daily_cap_usd", 0.50) or 0.50)
    today_spend = float(getattr(snapshot, "c_intel_today_usd", snapshot.c_intel_usd) or 0.0)
    spend_pct = today_spend / daily_cap if daily_cap > 0 else 0.0
    equity_sub = "simulated US stocks"
    if equity is not None and isinstance(snapshot.equity_anchor, dict):
        anchor_eq = snapshot.equity_anchor.get("equity")
        if isinstance(anchor_eq, (int, float)) and anchor_eq > 0:
            delta_24h = equity - float(anchor_eq)
            sign = "+" if delta_24h >= 0 else "-"
            equity_sub = f"24h: {sign}${abs(delta_24h):,.2f}"
    graduated_count = sum(
        1 for v in dict(snapshot.verdicts).values() if v == "GRADUATE_LIVE"
    )
    armed_count = sum(1 for a in snapshot.live_arms if a.armed)
    friendly_time = _format_timestamp(snapshot.generated_at)

    # ------------------------------------------------------------------
    # Masthead Poster (Card 01 Homage)
    # ------------------------------------------------------------------
    news_label, news_sub, news_col, news_tip = _news_pipeline_badge_state(snapshot)
    news_age_short = _format_age_short(getattr(snapshot, "news_pipeline_age_seconds", None))
    news_pill_text = (
        f"NEWS: {news_label} · {news_age_short}"
        if getattr(snapshot, "news_pipeline_age_seconds", None) is not None
        else f"NEWS: {news_label}"
    )
    masthead_pills = (
        _pill_html(
            "PAPER-ONLY · $0 AT RISK" if armed_count == 0 else f"ALERT · {armed_count} ARMED",
            border=PALETTE["yellow"] if armed_count == 0 else PALETTE["red"],
            color=PALETTE["black"] if armed_count == 0 else PALETTE["cream"],
            bg=PALETTE["yellow"] if armed_count == 0 else PALETTE["red"],
        )
        + _pill_html("PROFILE: OFFENSIVE_MICRO", border=PALETTE["cyan"], color=PALETTE["cyan"])
        + _pill_html(news_pill_text, border=news_col, color=news_col)
        + _pill_html(f"DIR: {snapshot.base_dir}", border=PALETTE["cream"], color=PALETTE["cream"])
        + _pill_html(f"SNAP: {friendly_time}", border=PALETTE["ash"], color=PALETTE["parchment"])
    )
    st.markdown(
        '<div class="vhs-masthead">'
        '<div class="vhs-masthead-ribbon"></div>'
        '<div class="vhs-mh-top">'
        '<div class="vhs-reg-left">'
        '<span class="vhs-reg-sq"><span class="vhs-reg-dot"></span></span>'
        '<div class="vhs-reg-meta">'
        "<div>FEED #01 // WAVE 7 MULTI-VENUE PAPER CONTROL ROOM</div>"
        "<div>FINANCE.LICKJAI.DATE // READ-ONLY TELEMETRY</div>"
        "</div>"
        "</div>"
        '<div class="vhs-mh-flag-wrap">'
        '<div class="vhs-flag"></div>'
        '<div class="vhs-outline-mark">V16</div>'
        "</div>"
        "</div>"
        '<div class="vhs-mh-title">FINANCEBOT<span class="vhs-mh-title-out">COMMAND</span></div>'
        '<div class="vhs-mh-sub">'
        "Five automated trading engines proving safety, sample size, and net edge on live paper feeds before risking real capital. "
        "Hover any metric or open the Decoder below for plain-English translations."
        "</div>"
        '<div class="vhs-mh-foot">'
        '<span class="vhs-cat-num">00 / 05</span>'
        f"{masthead_pills}"
        "</div>"
        "</div>",
        unsafe_allow_html=True,
    )

    # ------------------------------------------------------------------
    # 3-Column Editorial Poster Strip (Cards 04, 02, 03 Homages)
    # ------------------------------------------------------------------
    if armed_count == 0:
        c1_cls = "vhs-poster vhs-poster-yellow"
        c1_headline = "DISARMED"
        c1_copy = f"All {len(snapshot.live_arms)} engines locked in paper mode. Dual-Latch blocks live orders until env + signed arm file both exist."
        c1_tag = _pill_html("DUAL-LATCH: LOCKED", border="#0D0D0D", color="#0D0D0D")
        c1_sq_bg = "#E62B1E"
    else:
        c1_cls = "vhs-poster vhs-poster-yellow vhs-poster-danger"
        c1_headline = f"{armed_count} ARMED!"
        c1_copy = "WARNING: Live Dual-Latch verification passed on one or more engines. Inspect Tab 05 immediately."
        c1_tag = _pill_html("INVESTIGATE NOW", border="#F3EED9", color="#F3EED9")
        c1_sq_bg = "#0D0D0D"

    c2_sub = "ELIGIBLE FOR LIVE" if graduated_count > 0 else "ALL IN PAPER SOAK"
    c3_risk_stamp = (
        _stamp_html(risk_name, bg=PALETTE["orange"], fg=PALETTE["black"])
        if risk_name == "FREEZE_NEW_ENTRIES"
        else _stamp_html(risk_name, bg=PALETTE["green"], fg=PALETTE["black"])
    )

    # ------------------------------------------------------------------
    # Plain-English Operational Health Banner (SPEC-W7-06i — no blind spots)
    # ------------------------------------------------------------------
    alerts = getattr(snapshot, "operational_alerts", ()) or ()
    if alerts:
        has_critical = any(str(a.get("severity", "")) == "critical" for a in alerts)
        banner_bg = "#2A0F0E" if has_critical else "#271A0A"
        banner_border = PALETTE["red"] if has_critical else PALETTE["orange"]
        banner_badge = (
            _stamp_html("ACTION NEEDED", bg=PALETTE["red"], fg=PALETTE["cream"])
            if has_critical
            else _stamp_html("ATTENTION", bg=PALETTE["orange"], fg=PALETTE["black"])
        )
        items_html = "".join(
            f'<div style="margin-top:6px;font-size:13px;color:#F3EED9;">'
            f'<strong style="color:{PALETTE["red"] if a.get("severity") == "critical" else PALETTE["orange"]};">'
            f'[{html.escape(str(a.get("severity", "warn")).upper())}]</strong> '
            f'<strong>{html.escape(str(a.get("title", "")))}</strong> — '
            f'<span style="color:#B8B19C;">{html.escape(str(a.get("detail", "")))}</span></div>'
            for a in alerts
        )
        st.markdown(
            f'<div style="background:{banner_bg};border:2px solid {banner_border};'
            'padding:12px 16px;margin-bottom:14px;">'
            '<div style="display:flex;align-items:center;justify-content:space-between;gap:12px;">'
            '<span style="font-family:\'Archivo Black\',sans-serif;font-size:14px;letter-spacing:0.06em;color:#F3EED9;">'
            f'OPERATIONAL HEALTH ALERTS ({len(alerts)})</span>{banner_badge}</div>'
            f"{items_html}</div>",
            unsafe_allow_html=True,
        )
    else:
        st.markdown(
            '<div style="background:#102218;border:2px solid #1FB870;padding:10px 16px;margin-bottom:14px;'
            'display:flex;align-items:center;justify-content:space-between;gap:12px;">'
            '<span style="font-family:\'Archivo Black\',sans-serif;font-size:13px;letter-spacing:0.06em;color:#F3EED9;">'
            'OPERATIONAL HEALTH // ALL CHECKS PASSING</span>'
            f'{_stamp_html("HEALTHY", bg=PALETTE["green"], fg=PALETTE["black"])}</div>',
            unsafe_allow_html=True,
        )

    st.markdown(
        '<div class="vhs-poster-grid">'
        # Card 01: Full-Bleed Cadmium Yellow (Card 04 homage)
        f'<div class="{c1_cls}">'
        '<div>'
        '<div class="vhs-poster-kicker">'
        f'<span><span style="display:inline-block;width:10px;height:10px;background:{c1_sq_bg};margin-right:6px;vertical-align:middle;"></span>REAL MONEY AT RISK?</span>'
        "<span>01 / 03</span>"
        "</div>"
        '<div class="vhs-barcode"></div>'
        f'<div class="vhs-poster-big">{html.escape(c1_headline)}</div>'
        f'<div class="vhs-poster-copy">{html.escape(c1_copy)}</div>'
        "</div>"
        f'<div class="vhs-poster-foot">{c1_tag}</div>'
        "</div>"
        # Card 02: Graph Grid + Cream Header + Outlined Numeral (Card 02 homage)
        '<div class="vhs-poster vhs-poster-gridbg">'
        '<div class="vhs-cyan-wedge"></div>'
        "<div>"
        '<div class="vhs-poster-kicker" style="color:#29A8DF;">'
        '<span><span style="display:inline-block;width:10px;height:10px;background:#29A8DF;margin-right:6px;vertical-align:middle;"></span>STRATEGIES PROVEN?</span>'
        "<span>02 / 03</span>"
        "</div>"
        '<div class="vhs-cream-band">GRADUATION DYNO GATE</div>'
        '<div style="display:flex;align-items:baseline;gap:12px;">'
        f'<div class="vhs-outline-num" style="font-size:44px;">{graduated_count}/5</div>'
        f'<div style="font-family:\'Archivo Black\',sans-serif;font-size:15px;color:#29A8DF;line-height:1.1;">{html.escape(c2_sub)}</div>'
        "</div>"
        '<div class="vhs-poster-copy" style="color:#B8B19C;">Every engine stays CONTINUE_PAPER until sample size, fill integrity, and net edge pass.</div>'
        "</div>"
        '<div class="vhs-poster-foot">'
        f'{_pill_html("TAB 01 // DYNO", border="#F3EED9", color="#F3EED9")}'
        "</div>"
        "</div>"
        # Card 03: CRT Scanlines + Double Cream Rule (Card 03 homage)
        '<div class="vhs-poster vhs-poster-scan">'
        "<div>"
        '<div class="vhs-poster-kicker" style="color:#F3EED9;">'
        '<span><span style="display:inline-block;width:10px;height:10px;background:#E62B1E;margin-right:6px;vertical-align:middle;"></span>LIVE DATA PULSE</span>'
        "<span>03 / 03</span>"
        "</div>"
        '<div class="vhs-double-rule">'
        f'<div class="vhs-poster-big" style="font-size:19px;color:#F3EED9;white-space:nowrap;">{snapshot.runner_cycles} CYCLES // {snapshot.hourly_ticks}/500 HL</div>'
        "</div>"
        f'<div class="vhs-poster-copy" style="color:#B8B19C;">{len(snapshot.pm_positions)} open paper PM bets · {len(snapshot.blind_log_tail)} blind-diary entries logged (odds_seen=False).</div>'
        "</div>"
        '<div class="vhs-poster-foot">'
        f"{c3_risk_stamp}"
        f'{_pill_html("ALPACA GUARDRAIL", border="#7A7465", color="#B8B19C")}'
        "</div>"
        "</div>"
        "</div>",
        unsafe_allow_html=True,
    )

    # ------------------------------------------------------------------
    # Architectural 5-Cell KPI Tape Strip (replaces default st.metric)
    # ------------------------------------------------------------------
    risk_explain = (
        "NORMAL = buys & sells allowed; FREEZE_NEW_ENTRIES = new buys paused by risk guardrails (exits/de-risking only)."
    )
    risk_col = PALETTE["orange"] if risk_name == "FREEZE_NEW_ENTRIES" else PALETTE["green"]
    st.markdown(
        _tape_strip_html(
            [
                (
                    "ALPACA PAPER EQUITY",
                    _format_usd(equity) if equity is not None else "unknown",
                    equity_sub,
                    PALETTE["cream"],
                    "Latest simulated US-stock account value from Alpaca paper mode (equity_curve.jsonl / high-watermark).",
                ),
                (
                    "RISK STATE",
                    risk_name,
                    "exits only" if risk_name == "FREEZE_NEW_ENTRIES" else "entries allowed",
                    risk_col,
                    risk_explain,
                ),
                (
                    "CYCLES // HL TICKS",
                    f"{snapshot.runner_cycles} // {snapshot.hourly_ticks}/500",
                    f"{min(100.0, snapshot.hourly_ticks / 5.0):.1f}% of 21d sample",
                    PALETTE["cyan"],
                    "Background paper-runner loops plus distinct hourly Hyperliquid funding observations toward the 500-tick gate.",
                ),
                (
                    "OPEN PM POSITIONS",
                    f"{len(snapshot.pm_positions)}",
                    "paper event contracts",
                    PALETTE["yellow"],
                    "Currently open paper prediction-market bets logged in polymarket_positions.db.",
                ),
                (
                    "AI SPEND TODAY (C_INTEL)",
                    f"{_format_usd_precise(today_spend)} / ${daily_cap:.2f}",
                    f"{spend_pct * 100.0:.1f}% of cap · total {_format_usd_precise(snapshot.c_intel_usd)}",
                    PALETTE["green"] if spend_pct < 0.8 else PALETTE["red"],
                    "Today's real OpenRouter/LLM spend from llm_budget_ledger.db vs the daily spending cap.",
                ),
                (
                    "LIVE NEWS PIPELINE",
                    f"{news_label} · {int(getattr(snapshot, 'news_pipeline_total_headlines', 0))} HL"
                    if news_label == "HEALTHY"
                    else news_label,
                    news_sub,
                    news_col,
                    news_tip,
                ),
            ]
        ),
        unsafe_allow_html=True,
    )

    # ------------------------------------------------------------------
    # Collapsible Retro Decoder / Full Jargon Glossary
    # ------------------------------------------------------------------
    with st.expander("DECODER // PLAIN-ENGLISH JARGON GLOSSARY (EVERY TERM EXPLAINED)", expanded=False):
        g_cols = st.columns(3, gap="medium")
        for col, (cat_name, entries) in zip(g_cols, JARGON_GLOSSARY):
            items_html = [f'<div class="vhs-gloss-cat">{html.escape(cat_name)}</div>']
            for term, definition in entries:
                items_html.append(
                    '<div class="vhs-gloss-item">'
                    f'<div class="vhs-gloss-term">{html.escape(term)}</div>'
                    f'<div class="vhs-gloss-def">{html.escape(definition)}</div>'
                    "</div>"
                )
            col.markdown("".join(items_html), unsafe_allow_html=True)

    # ------------------------------------------------------------------
    # Five Cassette Index Tabs
    # ------------------------------------------------------------------
    tab1, tab2, tab3, tab4, tab5 = st.tabs(
        [
            "01 // GRADUATION DYNO",
            "02 // CAPITAL ROUTER",
            "03 // VENUES TELEMETRY",
            "04 // ALPACA & REPLAYS",
            "05 // SAFETY & LEDGERS",
        ]
    )

    # ==================================================================
    # TAB 01 — GRADUATION DYNO
    # ==================================================================
    with tab1:
        gate_color = _status_color(snapshot.graduation_status)
        gate_err = f" — {snapshot.graduation_error}" if snapshot.graduation_error else ""
        replay_note_html = ""
        if snapshot.replays:
            has_replays_in_gate = False
            for ep in snapshot.engine_progress:
                if ep.engine_id in ("2B", "3"):
                    for m in ep.metrics:
                        if m.metric in ("replay_completed", "replay_events") and (m.current or 0) > 0:
                            has_replays_in_gate = True
            if not has_replays_in_gate:
                replay_note_html = (
                    '<div style="font-family:\'IBM Plex Mono\',monospace;font-size:11px;'
                    'color:#F2C200;margin:-8px 0 12px 2px;">'
                    "NOTE: Historical replay reports for Engines 2B &amp; 3 are available on Tab 04; "
                    "graduation_inputs.json has not been wired with --replays-json yet.</div>"
                )
        st.markdown(
            _section_band_html(
                "01 // DYNO",
                "5-ENGINE PAPER DRIVING TEST",
                "Each strategy starts in CONTINUE_PAPER and must clear 100% of safety, sample-size, and net-profit hurdles to earn GRADUATE_LIVE. Hover any metric bar for its plain-English definition.",
                accent=PALETTE["red"],
            )
            + f'<div style="font-family:\'IBM Plex Mono\',monospace;font-size:11px;color:#B8B19C;margin:-6px 0 14px 2px;">'
            f'SOURCE: models/graduation_inputs.json → <strong style="color:{gate_color};">'
            f"{html.escape(snapshot.graduation_status.upper())}</strong>{html.escape(gate_err)}</div>"
            + replay_note_html,
            unsafe_allow_html=True,
        )

        progress_by_engine = {item.engine_id: item for item in snapshot.engine_progress}

        top_row = st.columns(3, gap="medium")
        for col, engine_id in zip(top_row, ("1A", "1B", "2A")):
            item = progress_by_engine.get(engine_id)
            verdict = (
                snapshot.verdicts.get(engine_id, "CONTINUE_PAPER")
                if snapshot.verdicts
                else "CONTINUE_PAPER"
            )
            col.markdown(_engine_card_html(engine_id, verdict, item, row_group="top"), unsafe_allow_html=True)

        bot_row = st.columns(2, gap="medium")
        for col, engine_id in zip(bot_row, ("2B", "3")):
            item = progress_by_engine.get(engine_id)
            verdict = (
                snapshot.verdicts.get(engine_id, "CONTINUE_PAPER")
                if snapshot.verdicts
                else "CONTINUE_PAPER"
            )
            col.markdown(_engine_card_html(engine_id, verdict, item, row_group="bot"), unsafe_allow_html=True)

        st.markdown(
            _section_band_html(
                "01B // CHART",
                "OVERALL GRADUATION READINESS BY ENGINE",
                "Average completion across each engine's required gate metrics (0% = just started, 100% = every hurdle met).",
                accent=PALETTE["yellow"],
            ),
            unsafe_allow_html=True,
        )

        engines_list = list(ENGINE_ORDER)
        engine_names = [_ENGINE_LABELS.get(e, e) for e in engines_list]
        overall_values = [
            float(progress_by_engine[e].overall_progress) * 100.0
            if e in progress_by_engine
            else 0.0
            for e in engines_list
        ]
        bar_colors = [
            _verdict_color(snapshot.verdicts.get(e, "CONTINUE_PAPER"))
            if snapshot.verdicts
            else PALETTE["cyan"]
            for e in engines_list
        ]
        progress_fig = go.Figure()
        progress_fig.add_trace(
            go.Bar(
                y=list(reversed(engine_names)),
                x=list(reversed(overall_values)),
                orientation="h",
                marker={
                    "color": list(reversed(bar_colors)),
                    "line": {"color": PALETTE["cream"], "width": 1},
                },
                text=[f"{v:.1f}%" for v in reversed(overall_values)],
                textposition="outside",
                textfont={"color": PALETTE["cream"], "size": 11, "family": "IBM Plex Mono, monospace"},
                hovertemplate="<b>%{y}</b><br>Readiness: %{x:.1f}%<extra></extra>",
                showlegend=False,
            )
        )
        p_layout = _retro_chart_layout("GRADUATION GATE COMPLETION (%)", height=290)
        p_layout["xaxis"].update({"range": [0, 114], "title": "READINESS (%)", "ticksuffix": "%"})
        p_layout["yaxis"].update({"gridcolor": "rgba(0,0,0,0)", "tickfont": {"color": PALETTE["cream"], "size": 11}})
        p_layout["margin"] = {"l": 235, "r": 50, "t": 44, "b": 46}
        progress_fig.update_layout(**p_layout)
        st.plotly_chart(progress_fig, width="stretch", config={"displayModeBar": False})

        with st.expander("CANONICAL RECEIPT SHA-256 // AUDIT FINGERPRINT", expanded=False):
            st.caption(
                "Cryptographic SHA-256 hash proving the exact inputs and graduation verdicts in this snapshot have not been altered."
            )
            st.code(snapshot.receipt_sha256 or "unknown", language="text")

    # ==================================================================
    # TAB 02 — CAPITAL ROUTER SIMULATOR
    # ==================================================================
    with tab2:
        st.markdown(
            _section_band_html(
                "02 // ROUTER",
                "CAPITAL ROUTER WHAT-IF SIMULATOR",
                "Live sandbox for src.capital_router.allocate_capital(). Enforces hard venue ceilings (PM ≤ 60%, HL ≤ 45%, Alpaca ≤ 50%) and automatic -30% Shadow-Only Demotion. Zero real money moves.",
                accent=PALETTE["cyan"],
            ),
            unsafe_allow_html=True,
        )

        default_equity = int(equity) if equity is not None else 3000
        default_equity = max(1000, min(30000, default_equity))

        ctrl1, ctrl2, ctrl3 = st.columns([2, 2, 1.3], gap="medium")
        with ctrl1:
            sim_equity = st.slider(
                "SIMULATED BANKROLL — EQUITY (USD)",
                1000,
                30000,
                default_equity,
                step=500,
                help="Controls capital tier: Tier 1 ($1k–$3k), Tier 2 ($3k–$10k), Tier 3 ($10k–$25k), Tier 4 ($25k+, activates SGOV T-bill buffer).",
            )
        with ctrl2:
            sim_throttle = st.slider(
                "DUAL-HORIZON REGIME THROTTLE (0.70x–1.20x)",
                0.70,
                1.20,
                1.0,
                step=0.01,
                help="Market-regime risk dial: <1.00x moves capital into Reserve cash; >1.00x leans into healthy trends.",
            )
        with ctrl3:
            st.markdown("<div style='height:6px;'></div>", unsafe_allow_html=True)
            sim_graduated = st.checkbox(
                "ALPACA GRADUATED (LIVE)",
                value=False,
                help="Unlocks Engine 3 (US stocks) live allocation above $3k once it clears Tab 01.",
            )
            st.caption(
                "Unlocks Alpaca above $3k." if not sim_graduated else "Alpaca sleeve unlocked."
            )

        with st.expander("STRESS-TEST // PER-SLEEVE 28D GROWTH (g_hat) & DRAWDOWN DEMOTION", expanded=False):
            st.caption(
                "g_hat = estimated 28-day growth rate (higher tilts weight toward that sleeve within caps). "
                "Drawdown <= -30% triggers automatic Shadow-Only Demotion (0% capital)."
            )
            g_hat: dict[str, float] = {}
            drawdowns: dict[str, float] = {}
            for sleeve_key, sleeve_label, _venue, sleeve_desc in _SLEEVES:
                scol1, scol2 = st.columns(2, gap="medium")
                with scol1:
                    g_slider = st.slider(
                        f"g_hat · {sleeve_label}",
                        -0.20,
                        0.20,
                        0.0,
                        step=0.01,
                        key=f"g_{sleeve_key}",
                        help=f"{sleeve_desc} — simulated 28-day growth rate.",
                    )
                with scol2:
                    d_slider = st.slider(
                        f"Drawdown · {sleeve_label}",
                        -0.35,
                        0.0,
                        0.0,
                        step=0.01,
                        key=f"d_{sleeve_key}",
                        help="Slide to -0.30 or lower to trigger automatic Shadow-Only Demotion.",
                    )
                g_hat[sleeve_key] = float(g_slider)
                if float(d_slider) != 0.0:
                    drawdowns[sleeve_key] = float(d_slider)

        try:
            simulation = simulate_capital_allocation(
                sim_equity,
                regime_throttle=float(sim_throttle),
                alpaca_graduated=bool(sim_graduated),
                g_hat_28d=g_hat,
                drawdowns=drawdowns if drawdowns else None,
            )
        except ValueError as exc:
            st.error(f"Router refused inputs: {exc}")
            simulation = None

        if simulation is not None:
            tier_map = {
                "tier_1": "TIER 1 ($1k–$3k · PM + HL FOCUS)",
                "tier_2": "TIER 2 ($3k–$10k · ADDS ALPACA WHEN GRADUATED)",
                "tier_3": "TIER 3 ($10k–$25k · BALANCED MULTI-VENUE)",
                "tier_4": "TIER 4 ($25k+ · FULL MULTI-VENUE + SGOV T-BILLS)",
            }
            tier_desc = tier_map.get(str(simulation["tier"]), str(simulation["tier"]).upper())
            sgov_active = bool(simulation["sgov_idle_cash_enabled"])
            demoted = tuple(simulation["demoted_sleeves"])

            st.markdown(
                _tape_strip_html(
                    [
                        (
                            "ACTIVE TIER",
                            str(simulation["tier"]).upper(),
                            tier_desc,
                            PALETTE["yellow"],
                            "Bankroll tier governing which venues and cash buffers are enabled.",
                        ),
                        (
                            "SGOV IDLE-CASH BUFFER",
                            "ACTIVE ($25k+)" if sgov_active else "INACTIVE (<$25k)",
                            "US 0-3m T-bill ETF sweep",
                            PALETTE["green"] if sgov_active else PALETTE["parchment"],
                            "At $25k+ equity, idle reserve cash parks in SGOV T-bills and is accounted separately from trading PnL.",
                        ),
                        (
                            "SHADOW-ONLY DEMOTION",
                            ", ".join(demoted) if demoted else "0 SLEEVES DEMOTED",
                            "Triggers at drawdown <= -30%",
                            PALETTE["red"] if demoted else PALETTE["cyan"],
                            "Any sleeve experiencing a -30% drawdown is cut to 0% capital allocation automatically.",
                        ),
                    ]
                ),
                unsafe_allow_html=True,
            )

            col_a, col_b = st.columns(2, gap="medium")
            with col_a:
                totals = simulation["venue_totals"]
                donut_labels = [
                    "PM (Polymarket+Kalshi)",
                    "HL (Hyperliquid)",
                    "Alpaca (US Stocks)",
                    "Cash / SGOV Reserve",
                ]
                donut_vals = [
                    totals.get("PM", 0.0),
                    totals.get("HL", 0.0),
                    totals.get("Alpaca", 0.0),
                    totals.get("Reserve", 0.0),
                ]
                donut = go.Figure()
                donut.add_trace(
                    go.Pie(
                        labels=donut_labels,
                        values=donut_vals,
                        hole=0.56,
                        marker={
                            "colors": [
                                PALETTE["red"],
                                PALETTE["cyan"],
                                PALETTE["yellow"],
                                "#4A473E",
                            ],
                            "line": {"color": PALETTE["black"], "width": 2.5},
                        },
                        textinfo="percent",
                        textposition="inside",
                        insidetextorientation="horizontal",
                        textfont={"color": PALETTE["cream"], "size": 11, "family": "IBM Plex Mono, monospace"},
                        hovertemplate="<b>%{label}</b><br>Share: %{value:.1%}<extra></extra>",
                    )
                )
                d_layout = _retro_chart_layout("BANKROLL SPLIT BY VENUE", height=370)
                d_layout["margin"] = {"l": 20, "r": 20, "t": 44, "b": 72}
                d_layout["legend"].update({"y": -0.06, "x": 0.0})
                d_layout["annotations"] = [
                    {
                        "text": f"<b>${sim_equity:,.0f}</b><br><span style='font-size:10px;color:#B8B19C;'>SIMULATED</span>",
                        "x": 0.5,
                        "y": 0.5,
                        "font": {"size": 16, "color": PALETTE["cream"], "family": "IBM Plex Mono, monospace"},
                        "showarrow": False,
                    }
                ]
                donut.update_layout(**d_layout)
                st.plotly_chart(donut, width="stretch", config={"displayModeBar": False})

            with col_b:
                caps_venue = ["PM", "HL", "Alpaca"]
                caps_labels = ["PM (POLY+KALSHI)", "HL (HYPERLIQUID)", "ALPACA (STOCKS)"]
                cap_values = [
                    float(simulation["venue_caps"].get(v, 0.0)) * 100.0 for v in caps_venue
                ]
                used_values = [float(totals.get(v, 0.0)) * 100.0 for v in caps_venue]
                cap_fig = go.Figure()
                cap_fig.add_trace(
                    go.Bar(
                        y=caps_labels,
                        x=cap_values,
                        orientation="h",
                        name="HARD CAP CEILING",
                        marker={
                            "color": "rgba(243, 238, 217, 0.09)",
                            "line": {"color": PALETTE["rule"], "width": 1},
                        },
                        hovertemplate="%{y} Hard Cap: %{x:.0f}%<extra></extra>",
                    )
                )
                cap_fig.add_trace(
                    go.Bar(
                        y=caps_labels,
                        x=used_values,
                        orientation="h",
                        name="ALLOCATED",
                        marker={
                            "color": [PALETTE["red"], PALETTE["cyan"], PALETTE["yellow"]],
                            "line": {"color": PALETTE["cream"], "width": 1},
                        },
                        text=[f"{u:.1f}% / {c:.0f}%" for u, c in zip(used_values, cap_values)],
                        textposition="outside",
                        textfont={"color": PALETTE["cream"], "size": 11, "family": "IBM Plex Mono, monospace"},
                        hovertemplate="<b>%{y}</b><br>Allocated: %{x:.1f}%<extra></extra>",
                    )
                )
                for idx, cap in enumerate(cap_values):
                    cap_fig.add_shape(
                        type="line",
                        x0=cap,
                        x1=cap,
                        y0=idx - 0.38,
                        y1=idx + 0.38,
                        line={"color": PALETTE["red"], "width": 2.5, "dash": "dash"},
                    )
                c_layout = _retro_chart_layout("VENUE CAP UTILIZATION (DASHED = CEILING)", height=370)
                c_layout["barmode"] = "overlay"
                c_layout["xaxis"].update({"range": [0, 84], "title": "% OF EQUITY", "ticksuffix": "%"})
                c_layout["yaxis"].update({"gridcolor": "rgba(0,0,0,0)", "tickfont": {"color": PALETTE["cream"], "size": 11}})
                c_layout["margin"] = {"l": 155, "r": 30, "t": 44, "b": 78}
                c_layout["legend"].update({"y": -0.26, "x": 0.0})
                cap_fig.update_layout(**c_layout)
                st.plotly_chart(cap_fig, width="stretch", config={"displayModeBar": False})

            sleeve_meta = {
                "polymarket": ("Polymarket (PM)", "PM", "Event contracts — Engines 1A & 1B"),
                "kalshi": ("Kalshi (PM)", "PM", "US-regulated event markets — Engine 1A"),
                "hl_carry": ("HL Carry 2A", "HL", "Market-neutral spot+perp funding harvest"),
                "hl_tsmom": ("HL TSMOM 2B", "HL", "Carry-aligned crypto trend following"),
                "alpaca": ("Alpaca Catalysts", "Alpaca", "US stock earnings & catalyst drift — Engine 3"),
                "reserve": ("Cash / SGOV Reserve", "Reserve", "Dry powder buffer (earns SGOV T-bill yield at $25k+)"),
            }
            s_rows: list[list[str]] = []
            for sleeve in ("polymarket", "kalshi", "hl_carry", "hl_tsmom", "alpaca", "reserve"):
                s_name, s_venue, s_role = sleeve_meta[sleeve]
                w = float(simulation["weights"].get(sleeve, 0.0)) * 100.0
                usd = float(simulation["allocations_usd"].get(sleeve, 0.0))
                bar_html = (
                    f'<span class="vhs-inline-bar"><span class="vhs-inline-fill" '
                    f'style="width:{min(100.0, max(0.0, w)):.1f}%;"></span></span>'
                    f"<strong>{w:.1f}%</strong>"
                )
                s_rows.append([s_name, sleeve, s_venue, bar_html, _format_usd(usd), s_role])

            st.markdown(
                _section_band_html(
                    "02B // SPEC",
                    "EXACT SLEEVE-BY-SLEEVE BREAKDOWN",
                    "Dollar and percentage allocations produced by the router for your current slider settings.",
                    accent=PALETTE["yellow"],
                )
                + _table_html(
                    ["SLEEVE", "KEY", "VENUE", "WEIGHT", "ALLOCATION", "PLAIN-ENGLISH ROLE"],
                    s_rows,
                    raw_cols={3},
                    right_cols={4},
                ),
                unsafe_allow_html=True,
            )

    # ==================================================================
    # TAB 03 — VENUES TELEMETRY
    # ==================================================================
    with tab3:
        hl_col = _status_color(snapshot.hl_status)
        hl_err = f" ({snapshot.hl_error})" if snapshot.hl_error else ""
        st.markdown(
            _section_band_html(
                "03A // HYPERLIQUID",
                "CRYPTO SLEEVES, EQUITY CURVE & FUNDING TICKS",
                "Live paper telemetry from financebot-venues-runner (hl_paper.db). 2A = Spot+Perp Carry, 2B = Carry-Aligned TSMOM, 2C = Shadow Experimental (0% weight).",
                accent=PALETTE["cyan"],
            )
            + f'<div style="font-family:\'IBM Plex Mono\',monospace;font-size:11px;color:#B8B19C;margin:-6px 0 12px 2px;">'
            f'DB STATUS: <strong style="color:{hl_col};">{html.escape(snapshot.hl_status.upper())}</strong>{html.escape(hl_err)}</div>',
            unsafe_allow_html=True,
        )

        hl_top1, hl_top2 = st.columns([2.2, 1], gap="medium")
        with hl_top1:
            hl_role_map = {
                "2A": "Spot+Perp Carry (funding harvest)",
                "2B": "Carry-Aligned TSMOM (trend)",
                "2C": "Shadow experimental (0% weight)",
            }
            hl_rows: list[list[str]] = []
            for r in snapshot.hl_sleeve_state:
                sl = str(r.get("sleeve", ""))
                hl_rows.append(
                    [
                        sl,
                        hl_role_map.get(sl, "Hyperliquid sleeve"),
                        _format_usd(r.get("capital_usd")),
                        _format_usd(r.get("realized_pnl_usd")),
                        _format_usd(r.get("fees_usd")),
                        _format_usd(r.get("funding_usd")),
                        str(r.get("round_trips", 0)),
                        _format_timestamp(r.get("updated_at")),
                    ]
                )
            st.markdown(
                _table_html(
                    ["SLEEVE", "STRATEGY", "CAPITAL", "REALIZED PNL", "FEES", "FUNDING", "TRIPS", "UPDATED"],
                    hl_rows,
                    right_cols={2, 3, 4, 5, 6},
                    empty_msg="NO HL SLEEVE ROWS YET (hl_paper.db EMPTY OR MISSING).",
                ),
                unsafe_allow_html=True,
            )

        with hl_top2:
            tick_pct = min(100.0, (snapshot.hourly_ticks / 500.0) * 100.0)
            ticks_left = max(0, 500 - snapshot.hourly_ticks)
            st.markdown(
                '<div class="vhs-poster vhs-poster-gridbg" style="min-height:152px;">'
                '<div class="vhs-cyan-wedge"></div>'
                "<div>"
                '<div class="vhs-poster-kicker" style="color:#29A8DF;">'
                "<span>2A SAMPLE GATE</span><span>500 TICKS ≈ 21D</span></div>"
                '<div style="display:flex;align-items:baseline;justify-content:space-between;margin:8px 0 6px 0;">'
                f'<div class="vhs-outline-num" style="font-size:38px;">{tick_pct:.0f}<span class="vhs-outline-sym">%</span></div>'
                f'<div style="font-family:\'IBM Plex Mono\',monospace;font-size:15px;font-weight:700;color:#F3EED9;">{snapshot.hourly_ticks} / 500</div>'
                "</div>"
                '<div class="vhs-mtrack" style="height:8px;margin-bottom:8px;">'
                f'<div class="vhs-mfill" style="width:{tick_pct:.1f}%;background:#29A8DF;"></div></div>'
                f'<div style="font-family:\'IBM Plex Mono\',monospace;font-size:10.5px;color:#B8B19C;">{ticks_left} more hourly funding ticks needed.</div>'
                "</div></div>",
                unsafe_allow_html=True,
            )

        if snapshot.hl_equity_curve:
            hl_curve_fig = go.Figure()
            sleeves_seen: list[str] = []
            for row in snapshot.hl_equity_curve:
                sleeve = str(row.get("sleeve", "ALL"))
                if sleeve not in sleeves_seen:
                    sleeves_seen.append(sleeve)
            sleeve_colors = [PALETTE["yellow"], PALETTE["cyan"], PALETTE["red"], PALETTE["orange"]]
            for idx, sleeve in enumerate(sleeves_seen):
                pts = sorted(
                    (r for r in snapshot.hl_equity_curve if str(r.get("sleeve", "ALL")) == sleeve),
                    key=lambda r: str(r.get("ts", "")),
                )
                xs = [str(r.get("ts", "")) for r in pts]
                ys: list[float] = []
                for r in pts:
                    try:
                        ys.append(float(r.get("equity_usd", 0.0)))
                    except (TypeError, ValueError):
                        ys.append(0.0)
                line_color = sleeve_colors[idx % len(sleeve_colors)]
                hl_curve_fig.add_trace(
                    go.Scatter(
                        x=xs,
                        y=ys,
                        mode="lines+markers",
                        name=f"SLEEVE {sleeve}",
                        line={"color": line_color, "width": 2.2},
                        marker={"size": 5, "symbol": "square"},
                        hovertemplate=f"<b>Sleeve {sleeve}</b><br>%{{x}}<br>Equity: $%{{y:,.2f}}<extra></extra>",
                    )
                )
            hl_layout = _retro_chart_layout("HYPERLIQUID PAPER EQUITY CURVE BY SLEEVE", height=320)
            hl_layout["hovermode"] = "x unified"
            hl_layout["yaxis"]["tickprefix"] = "$"
            hl_layout["yaxis"]["autorange"] = True
            hl_curve_fig.update_layout(**hl_layout)
            st.plotly_chart(hl_curve_fig, width="stretch", config={"displayModeBar": False})
        else:
            st.markdown('<div class="vhs-empty">HL EQUITY CURVE EMPTY — WAITING FOR RUNNER SNAPSHOTS.</div>', unsafe_allow_html=True)

        if snapshot.hl_positions:
            hl_pos_rows = [
                [
                    str(r.get("sleeve", "")),
                    str(r.get("coin", "")),
                    str(r.get("side", "")),
                    str(r.get("status", "")),
                    _format_usd(r.get("notional_usd")),
                    _format_usd(r.get("entry_price")),
                    _format_usd_precise(r.get("funding_usd")),
                    _format_usd_precise(r.get("fee_usd")),
                    _format_usd_precise(r.get("net_pnl_usd")),
                    _format_timestamp(r.get("entry_ts")),
                ]
                for r in snapshot.hl_positions
            ]
            st.markdown(
                _table_html(
                    ["SLEEVE", "COIN", "SIDE", "STATUS", "NOTIONAL", "ENTRY", "FUNDING", "FEES", "NET PNL", "OPENED"],
                    hl_pos_rows,
                    right_cols={4, 5, 6, 7, 8},
                ),
                unsafe_allow_html=True,
            )
        else:
            st.markdown(
                '<div class="vhs-empty">0 OPEN/CLOSED HYPERLIQUID POSITIONS — WAITING FOR FUNDING CARRY OR TSMOM ENTRY TRIGGERS.</div>',
                unsafe_allow_html=True,
            )

        # Section B — Polymarket & Kalshi
        st.markdown(
            _section_band_html(
                "03B // POLYMARKET & KALSHI",
                "PAPER BETS, BLIND DIARY (odds_seen=False) & MAKER INTEGRITY",
                f"Sources: polymarket_positions.db ({snapshot.pm_positions_status}) · scoring.db ({snapshot.scoring_status}) · blind_log ({snapshot.blind_log_status}) · runner ({snapshot.venues_runner_status}).",
                accent=PALETTE["red"],
            ),
            unsafe_allow_html=True,
        )

        fill_text = f"{snapshot.fill_integrity:.1%}" if snapshot.fill_integrity is not None else "NO FILLS YET"
        st.markdown(
            _tape_strip_html(
                [
                    (
                        "MAKER FILL INTEGRITY",
                        fill_text,
                        "Target: >= 90%",
                        PALETTE["yellow"],
                        "Share of passive paper limit quotes that genuinely traded through at a strictly later snapshot.",
                    ),
                    (
                        "CHECKED / TRADE-THROUGH",
                        f"{snapshot.maker_fills_checked} / {snapshot.maker_fills_trade_through}",
                        "audited passive quotes",
                        PALETTE["cream"],
                        "Total passive maker quotes audited vs. how many experienced a genuine trade-through.",
                    ),
                    (
                        "ARB VERIFIED (1A)",
                        str(snapshot.arb_telemetry.get("verified_total", 0)),
                        "live-book bundles",
                        PALETTE["cyan"],
                        "Confirmed NegRisk or cross-venue Polymarket/Kalshi arbitrage bundles seen on live order books.",
                    ),
                    (
                        "PENDING MAKER ORDERS",
                        str(len(snapshot.pending_maker_orders)),
                        "resting paper quotes",
                        PALETTE["orange"],
                        "Resting passive limit quotes awaiting trade-through verification on future snapshots.",
                    ),
                ]
            ),
            unsafe_allow_html=True,
        )

        market_questions = dict(getattr(snapshot, "pm_market_questions", {}) or {})
        market_questions.update(_extract_market_questions(snapshot.blind_log_tail))

        st.markdown(
            '<div style="font-family:\'IBM Plex Mono\',monospace;font-size:11.5px;font-weight:700;color:#F3EED9;margin:8px 0 4px 0;">'
            "OPEN PAPER POLYMARKET POSITIONS "
            '<span style="color:#B8B19C;font-weight:400;">— Entry VWAP = avg entry price per $1 payout · Market Prob = crowd odds at entry</span></div>',
            unsafe_allow_html=True,
        )
        pm_rows: list[list[str]] = []
        for pos in snapshot.pm_positions:
            mid = str(pos.get("market_id", ""))
            question = market_questions.get(mid, f"Market #{mid}")
            side = str(pos.get("side", "")).upper()
            side_html = _stamp_html(
                side,
                bg=PALETTE["green"] if side == "YES" else PALETTE["red"],
                fg=PALETTE["black"] if side == "YES" else PALETTE["cream"],
            )
            vwap = pos.get("entry_vwap")
            mprob = pos.get("market_prob_at_entry")
            pm_rows.append(
                [
                    question,
                    side_html,
                    f"{float(pos.get('contracts', 0.0) or 0.0):,.1f}",
                    _format_usd(pos.get("notional_usd")),
                    f"${float(vwap):.4f}" if isinstance(vwap, (int, float)) else "—",
                    f"{float(mprob) * 100.0:.1f}%" if isinstance(mprob, (int, float)) else "—",
                    _format_timestamp(pos.get("opened_at")),
                ]
            )
        st.markdown(
            _table_html(
                ["MARKET QUESTION", "SIDE", "CONTRACTS", "NOTIONAL", "ENTRY VWAP", "MKT PROB", "OPENED"],
                pm_rows,
                raw_cols={1},
                right_cols={2, 3, 4, 5},
                empty_msg="NO OPEN POLYMARKET PAPER POSITIONS RECORDED YET.",
            ),
            unsafe_allow_html=True,
        )

        st.markdown(
            '<div style="font-family:\'IBM Plex Mono\',monospace;font-size:11.5px;font-weight:700;color:#F3EED9;margin:10px 0 4px 0;">'
            "BLIND-BEFORE-ODDS DIARY (odds_seen=False AUDIT TRAIL) "
            '<span style="color:#B8B19C;font-weight:400;">— anti-hindsight log recorded strictly BEFORE inspecting market prices</span></div>',
            unsafe_allow_html=True,
        )
        blind_flat = _flatten_blind_log(snapshot.blind_log_tail)
        blind_rows: list[list[str]] = []
        for entry in blind_flat:
            os_val = entry["odds_seen"]
            if os_val is False:
                os_badge = _stamp_html("FALSE · VERIFIED BLIND", bg=PALETTE["yellow"], fg=PALETTE["black"])
            elif os_val is True:
                os_badge = _stamp_html("TRUE · VIOLATION!", bg=PALETTE["red"], fg=PALETTE["cream"])
            else:
                os_badge = _stamp_html("UNKNOWN", bg=PALETTE["rule"], fg=PALETTE["cream"])
            blind_rows.append(
                [
                    str(entry["question"]),
                    str(entry["prob"]),
                    str(entry["low"]),
                    os_badge,
                    str(entry["model"]),
                    str(entry["decided_at"]),
                ]
            )
        st.markdown(
            _table_html(
                ["MARKET QUESTION", "BLIND PROB", "LOWER BND", "ODDS_SEEN", "MODEL / RULE", "DECIDED AT"],
                blind_rows,
                raw_cols={3},
                right_cols={1, 2},
                empty_msg="BLIND DIARY EMPTY — NO ESTIMATES LOGGED YET.",
            ),
            unsafe_allow_html=True,
        )

        pending_rows = _dict_rows(dict(snapshot.pending_maker_orders))
        if pending_rows:
            with st.expander(f"PENDING MAKER ORDERS ({len(pending_rows)} RESTING QUOTES)", expanded=False):
                keys = list(pending_rows[0].keys())[:6]
                p_tbl = [[str(r.get(k, "—")) for k in keys] for r in pending_rows]
                st.markdown(_table_html([k.upper() for k in keys], p_tbl), unsafe_allow_html=True)

        scoring_summary = dict(snapshot.scoring_summary)
        st.markdown(
            _section_band_html(
                "03C // SCORING & ERRORS",
                "SETTLED FORECAST SCORING (scoring.db) & VENUE API HEALTH",
                "Resolved prediction-market grades (BSS > 0 beats market crowd) plus cumulative venue connectivity errors.",
                accent=PALETTE["orange"],
            )
            + _tape_strip_html(
                [
                    (
                        "RESOLVED SCORES",
                        str(scoring_summary.get("scores_count", 0)),
                        "settled YES/NO",
                        PALETTE["cream"],
                        "Prediction-market bets that have officially settled and been graded.",
                    ),
                    (
                        "SETTLED PAPER PNL",
                        _format_usd(scoring_summary.get("scores_sum_pnl", 0.0)),
                        "net resolved",
                        PALETTE["yellow"],
                        "Cumulative simulated profit/loss across resolved markets.",
                    ),
                    (
                        "AVG BRIER SKILL (BSS)",
                        _format_number(scoring_summary.get("scores_avg_brier_skill", 0.0)),
                        "> 0 beats market",
                        PALETTE["cyan"],
                        "Average Brier Skill Score across resolved contracts.",
                    ),
                    (
                        "VENUE API ERRORS (LAST / TOTAL)",
                        f"NOW HL:{dict(snapshot.last_cycle_venue_errors).get('hyperliquid', 0)} · "
                        f"PM:{dict(snapshot.last_cycle_venue_errors).get('polymarket', 0)} · "
                        f"K:{dict(snapshot.last_cycle_venue_errors).get('kalshi', 0)}",
                        f"lifetime HL:{dict(snapshot.venue_errors).get('hyperliquid', snapshot.hl_errors)} · "
                        f"PM:{dict(snapshot.venue_errors).get('polymarket', snapshot.pm_errors)} · "
                        f"K:{dict(snapshot.venue_errors).get('kalshi', snapshot.kalshi_errors)}",
                        PALETTE["orange"]
                        if any(
                            int(v or 0) > 0
                            for v in dict(snapshot.last_cycle_venue_errors).values()
                        )
                        else PALETTE["green"],
                        "Errors on the most recent runner cycle (NOW) versus cumulative lifetime history.",
                    ),
                ]
            ),
            unsafe_allow_html=True,
        )

    # ==================================================================
    # TAB 04 — ALPACA & REPLAYS
    # ==================================================================
    with tab4:
        st.markdown(
            _section_band_html(
                "04A // ALPACA EQUITIES",
                "DUAL-HORIZON RISK GUARDRAILS & ROLLING EQUITY",
                f"Sources: risk_state.json ({snapshot.risk_state_status}) · portfolio_state.json ({snapshot.portfolio_status}) · equity_curve.jsonl ({snapshot.equity_curve_status}).",
                accent=PALETTE["yellow"],
            ),
            unsafe_allow_html=True,
        )

        anchor_val = "unknown"
        anchor_sub = "rolling 24h baseline"
        if isinstance(snapshot.equity_anchor, dict):
            anchor_val = _format_usd(snapshot.equity_anchor.get("equity"))
            anchor_ts = _format_timestamp(
                snapshot.equity_anchor.get("ts", snapshot.equity_anchor.get("anchor_ts", ""))
            )
            anchor_sub = f"since {anchor_ts}"
        elif snapshot.equity_anchor is not None:
            anchor_val = str(snapshot.equity_anchor)
        breaker_text = "TRIPPED" if snapshot.breaker else "CLEAR"

        md_age = getattr(snapshot, "market_data_age_seconds", None)
        md_fresh = bool(getattr(snapshot, "market_data_fresh", False))
        if isinstance(md_age, (int, float)):
            md_val = f"{int(md_age)}s" if md_age < 120 else (f"{md_age / 60.0:.1f}m" if md_age < 3600 else f"{md_age / 3600.0:.1f}h")
            md_val = f"{md_val} · {'FRESH' if md_fresh else 'STALE'}"
        else:
            md_val = "UNKNOWN"
        md_src = getattr(snapshot, "market_data_source", None) or "no live price snapshot"

        st.markdown(
            _tape_strip_html(
                [
                    (
                        "RISK STATE",
                        risk_name,
                        "new buys paused" if risk_name == "FREEZE_NEW_ENTRIES" else "active entries",
                        PALETTE["orange"] if risk_name == "FREEZE_NEW_ENTRIES" else PALETTE["green"],
                        "NORMAL allows new entries; FREEZE_NEW_ENTRIES blocks new buys and allows exits/de-risking only.",
                    ),
                    (
                        "STOCK PRICE FRESHNESS",
                        md_val,
                        str(md_src),
                        PALETTE["green"] if md_fresh else PALETTE["red"],
                        "Age of the latest live stock price feed (must stay under 15 minutes for new trades).",
                    ),
                    (
                        "HIGH-WATERMARK (HWM)",
                        _format_usd(snapshot.high_watermark_equity),
                        "peak recorded equity",
                        PALETTE["cream"],
                        "Highest peak equity ever reached by the Alpaca paper account — used to measure drawdowns.",
                    ),
                    (
                        "24H BREAKER ANCHOR",
                        anchor_val,
                        anchor_sub,
                        PALETTE["cyan"],
                        "Rolling 24-hour baseline equity. Dropping -6% below this anchor trips the emergency breaker.",
                    ),
                    (
                        "DAILY-LOSS BREAKER LATCH",
                        breaker_text,
                        "-6% durable halt latch",
                        PALETTE["red"] if snapshot.breaker else PALETTE["green"],
                        "Durable emergency stop: if tripped, persists quarantine to disk and halts the bot immediately.",
                    ),
                ]
            ),
            unsafe_allow_html=True,
        )

        curve_pts = [
            p
            for p in snapshot.equity_curve
            if isinstance(p, dict) and p.get("equity") is not None
        ]
        if curve_pts:
            xs = [str(p.get("ts", "")) for p in curve_pts]
            ys = [float(p.get("equity", 0.0) or 0.0) for p in curve_pts]
            y_min, y_max = min(ys), max(ys)
            pad = max(10.0, (y_max - y_min) * 0.25)
            curve_fig = go.Figure()
            curve_fig.add_trace(
                go.Scatter(
                    x=xs,
                    y=ys,
                    mode="lines",
                    name="ALPACA PAPER EQUITY",
                    line={"color": PALETTE["yellow"], "width": 2.4},
                    hovertemplate="<b>%{x}</b><br>Equity: $%{y:,.2f}<extra></extra>",
                )
            )
            if snapshot.high_watermark_equity is not None:
                curve_fig.add_hline(
                    y=float(snapshot.high_watermark_equity),
                    line_dash="dot",
                    line_color=PALETTE["red"],
                    annotation_text=f"HIGH-WATERMARK ({_format_usd(snapshot.high_watermark_equity)})",
                    annotation_font_color=PALETTE["red"],
                    annotation_position="top left",
                )
            eq_layout = _retro_chart_layout("ALPACA PAPER ROLLING EQUITY CURVE (ZOOMED)", height=330)
            eq_layout["hovermode"] = "x unified"
            eq_layout["yaxis"]["tickprefix"] = "$"
            eq_layout["yaxis"]["range"] = [y_min - pad, y_max + pad]
            eq_layout["showlegend"] = False
            eq_layout["margin"] = {"l": 64, "r": 24, "t": 44, "b": 44}
            curve_fig.update_layout(**eq_layout)
            st.plotly_chart(curve_fig, width="stretch", config={"displayModeBar": False})
        else:
            st.markdown('<div class="vhs-empty">ROLLING EQUITY CURVE EMPTY.</div>', unsafe_allow_html=True)

        if snapshot.portfolio_positions:
            p_rows = [
                [
                    str(p.get("symbol", "")),
                    _format_qty(p.get("quantity")),
                    _format_usd(p.get("avg_price")),
                ]
                for p in snapshot.portfolio_positions
            ]
            st.markdown(
                _table_html(["SYMBOL", "QUANTITY", "AVG PRICE"], p_rows, right_cols={1, 2}),
                unsafe_allow_html=True,
            )
        else:
            st.markdown(
                '<div class="vhs-empty">0 OPEN US STOCK HOLDINGS — PORTFOLIO IS 100% CASH / FLAT.</div>',
                unsafe_allow_html=True,
            )

        if snapshot.risk_state:
            with st.expander("RAW ARTIFACT // models/risk_state.json", expanded=False):
                st.code(_json.dumps(dict(snapshot.risk_state), indent=2, default=str), language="json")

        # Section B — Historical Replays
        st.markdown(
            _section_band_html(
                "04B // REAL-HISTORY REPLAYS",
                "HISTORICAL BACKTEST EVIDENCE (ENGINES 2B & 3)",
                f"Artifacts: {snapshot.replays_status.upper()} · Verified on real market history (zero synthetic shortcuts). Edge is only statistically proven when the 95% Bootstrap CI stays strictly above $0.",
                accent=PALETTE["red"],
            ),
            unsafe_allow_html=True,
        )

        replay_cols = st.columns(2, gap="medium")
        for col, engine_id, cat_id, title, subtitle in (
            (
                replay_cols[0],
                "2B",
                "REPLAY 01 / 02",
                "ENGINE 2B · 1-YR HL TSMOM",
                "Crypto trend-following (BTC, ETH, SOL, HYPE) on 1 year of real Hyperliquid history.",
            ),
            (
                replay_cols[1],
                "3",
                "REPLAY 02 / 02",
                "ENGINE 3 · 2-YR ALPACA PEAD",
                "Post-earnings announcement drift on 2 years of real Alpaca stock bars + SEC filings.",
            ),
        ):
            with col:
                replay = dict(snapshot.replays).get(engine_id)
                if not isinstance(replay, dict):
                    st.markdown(
                        f'<div class="vhs-empty">{html.escape(title)} — NO REPLAY ARTIFACT FOUND.</div>',
                        unsafe_allow_html=True,
                    )
                    continue

                provenance = str(replay.get("data_provenance", "unknown"))
                verified = replay.get("real_market_verified") is True
                ci_low = replay.get("replay_ci_low")
                ci_high = replay.get("replay_ci_high")
                sig = str(replay.get("significance", "unknown"))
                if isinstance(ci_low, (int, float)) and ci_low > 0:
                    ci_verdict = f"95% BOOTSTRAP CI STRICTLY > $0 [{_format_usd(ci_low)}, {_format_usd(ci_high)}] — STATISTICALLY POSITIVE."
                    ci_col = PALETTE["green"]
                else:
                    ci_verdict = f"95% BOOTSTRAP CI CROSSES $0 [{_format_usd(ci_low)}, {_format_usd(ci_high)}] ({sig}) — KEEP IN PAPER."
                    ci_col = PALETTE["yellow"]

                window_txt = ""
                if replay.get("window_start") and replay.get("window_end"):
                    window_txt = f"{str(replay['window_start'])[:10]} -> {str(replay['window_end'])[:10]}"

                stamps = (
                    _stamp_html(
                        f"PROVENANCE: {provenance}",
                        bg=PALETTE["green"] if provenance == "real_market_history" else PALETTE["orange"],
                        fg=PALETTE["black"],
                    )
                    + " "
                    + _stamp_html(
                        "REAL_MARKET_VERIFIED: TRUE" if verified else "REAL_MARKET_VERIFIED: FALSE",
                        bg=PALETTE["yellow"] if verified else PALETTE["red"],
                        fg=PALETTE["black"] if verified else PALETTE["cream"],
                    )
                )
                if window_txt:
                    stamps += " " + _pill_html(window_txt, border=PALETTE["ash"], color=PALETTE["parchment"])

                if engine_id == "2B":
                    stats = [
                        ("TRADES", str(replay.get("trade_count", "unknown")), "Completed round-trip trend trades over 1-year replay."),
                        ("NET EXPECTANCY / TRADE", _format_usd(replay.get("net_expectancy_usd")), "Average net profit per trade after simulated fees and stops."),
                        ("SHARPE (ANN.)", _format_number(replay.get("sharpe_annualized")), "Annualized risk-adjusted return (> 1.0 solid, > 2.0 strong)."),
                        ("MAX DRAWDOWN", _format_pct(replay.get("max_drawdown")), "Worst peak-to-trough drop during 1-year replay."),
                    ]
                    foot_line = (
                        f"Net return: {float(replay.get('net_return_pct', 0.0) or 0.0):+.2f}% · "
                        f"Completed: {replay.get('replay_completed', False)}"
                    )
                else:
                    stats = [
                        ("REPLAY EVENTS", str(replay.get("replay_events", "unknown")), "Historical earnings/catalyst events tested (gate requires >= 100)."),
                        ("TRADING NET PNL", _format_usd(replay.get("trading_net_pnl_usd")), "Pure strategy PnL strictly excluding SGOV T-bill carry."),
                        ("SGOV CARRY (SEPARATED)", _format_usd(replay.get("sgov_carry_usd")), "US T-bill yield on idle cash — never mixed with trading alpha."),
                        ("SHARPE · MAX DD", f"{_format_number(replay.get('sharpe_annualized'))} · {_format_pct(replay.get('max_drawdown'))}", "Annualized Sharpe ratio and worst peak-to-trough drawdown."),
                    ]
                    foot_line = f"Mean slippage (bps): {_format_number(replay.get('mean_slippage_bps'))} bps"

                stat_cells = "".join(
                    f'<div class="vhs-stat-cell" title="{html.escape(tip)}">'
                    f'<div class="vhs-stat-k">{html.escape(k)}</div>'
                    f'<div class="vhs-stat-v">{html.escape(v)}</div></div>'
                    for k, v, tip in stats
                )

                st.markdown(
                    '<div class="vhs-replay-box">'
                    '<div class="vhs-ecard-reg">'
                    '<div class="vhs-reg-left">'
                    f'<span class="vhs-reg-sq" style="background:{PALETTE["cyan"] if engine_id == "2B" else PALETTE["yellow"]};"><span class="vhs-reg-dot"></span></span>'
                    f'<div class="vhs-reg-meta"><div>{html.escape(cat_id)}</div><div>VERIFIED MARKET HISTORY</div></div>'
                    "</div>"
                    "</div>"
                    f'<div class="vhs-ecard-name" style="font-size:17px;">{html.escape(title)}</div>'
                    f'<div class="vhs-ecard-desc" style="margin-bottom:10px;">{html.escape(subtitle)}</div>'
                    f'<div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">{stamps}</div>'
                    f'<div class="vhs-ci-bar" style="border-left-color:{ci_col};color:{ci_col};">{html.escape(ci_verdict)}</div>'
                    f'<div class="vhs-stat-grid">{stat_cells}</div>'
                    f'<div style="font-family:\'IBM Plex Mono\',monospace;font-size:10.5px;color:#B8B19C;">{html.escape(foot_line)}</div>'
                    "</div>",
                    unsafe_allow_html=True,
                )

                caveats = replay.get("what_remains_unproven")
                if isinstance(caveats, (list, tuple)) and caveats:
                    with st.expander(f"HONESTY NOTES // WHAT REMAINS UNPROVEN ({len(caveats)})", expanded=False):
                        for note in caveats:
                            st.markdown(f"- {note}")

                if replay.get("reproducibility_sha256"):
                    with st.expander("REPRODUCIBILITY SHA-256 HASH", expanded=False):
                        st.code(str(replay["reproducibility_sha256"]), language="text")

    # ==================================================================
    # TAB 05 — SAFETY & LEDGERS
    # ==================================================================
    with tab5:
        if any(a.armed for a in snapshot.live_arms):
            st.markdown(
                '<div class="vhs-safety-poster">'
                '<div class="vhs-safety-main" style="background:#E62B1E;color:#F3EED9;">'
                '<div style="font-family:\'IBM Plex Mono\',monospace;font-size:10.5px;font-weight:700;letter-spacing:0.1em;">EMERGENCY AUDIT // DUAL-LATCH BREACH</div>'
                '<div style="font-family:\'Archivo Black\',sans-serif;font-size:26px;line-height:1.05;margin-top:4px;">LIVE ARM DETECTED — INVESTIGATE NOW</div>'
                '<div style="font-size:13px;margin-top:6px;">One or more engines passed Dual-Latch verification as ARMED.</div>'
                "</div>"
                '<div class="vhs-safety-rib"></div>'
                '<div class="vhs-safety-side">'
                f'{_stamp_html("DUAL-LATCH: OPEN", bg=PALETTE["red"], fg=PALETTE["cream"])}'
                '<div style="font-family:\'IBM Plex Mono\',monospace;font-size:11px;color:#F3EED9;">Verify env flags & signed arm files immediately.</div>'
                "</div></div>",
                unsafe_allow_html=True,
            )
        else:
            st.markdown(
                '<div class="vhs-safety-poster">'
                '<div class="vhs-safety-main" style="background:#F2C200;color:#0D0D0D;">'
                '<div style="font-family:\'IBM Plex Mono\',monospace;font-size:10.5px;font-weight:700;letter-spacing:0.1em;">WAVE 7 PAPER-ONLY SAFETY AUDIT</div>'
                '<div style="font-family:\'Archivo Black\',sans-serif;font-size:26px;line-height:1.05;margin-top:4px;">ALL 5 ENGINES DISARMED // $0 AT RISK</div>'
                '<div style="font-size:13px;margin-top:6px;">Real-money orders are blocked by two independent keys (Dual-Latch) across Polymarket, Hyperliquid, and Alpaca.</div>'
                "</div>"
                '<div class="vhs-safety-rib"></div>'
                '<div class="vhs-safety-side">'
                f'{_stamp_html("DUAL-LATCH: LOCKED", bg=PALETTE["green"], fg=PALETTE["black"])}'
                '<div style="font-family:\'IBM Plex Mono\',monospace;font-size:11px;color:#B8B19C;">Requires BOTH env live flag + signed per-engine arm file.</div>'
                "</div></div>",
                unsafe_allow_html=True,
            )

        st.markdown(
            _section_band_html(
                "05A // DUAL-LATCH",
                "LIVE-ARM SAFETY AUDIT",
                "Every engine must stay DISARMED during paper soak. Both missing latches are displayed per engine.",
                accent=PALETTE["yellow"],
            ),
            unsafe_allow_html=True,
        )
        arm_rows = [
            [
                _ENGINE_LABELS.get(str(a.engine_id), str(a.engine_id)),
                str(a.venue).upper(),
                _stamp_html("ARMED", bg=PALETTE["red"], fg=PALETTE["cream"])
                if a.armed
                else _stamp_html("DISARMED · SAFE", bg=PALETTE["green"], fg=PALETTE["black"]),
                " · ".join(_humanize_reason(r) for r in a.reasons),
            ]
            for a in snapshot.live_arms
        ]
        st.markdown(
            _table_html(
                ["ENGINE", "VENUE", "STATUS", "DUAL-LATCH CHECK"],
                arm_rows,
                raw_cols={2},
            ),
            unsafe_allow_html=True,
        )

        st.markdown(
            _section_band_html(
                "05B // LEDGERS",
                "READ-ONLY TOURNAMENT SQLITE LEDGER HEALTH",
                "Opened strictly read-only (?mode=ro). Missing live-money DBs are expected and healthy while paper-only.",
                accent=PALETTE["cyan"],
            ),
            unsafe_allow_html=True,
        )
        ledger_rows: list[list[str]] = []
        for ledger in snapshot.ledgers:
            key = str(getattr(ledger, "key", ""))
            status = str(getattr(ledger, "status", ""))
            counts = dict(getattr(ledger, "table_counts", {}) or {})
            st_bg = (
                PALETTE["green"]
                if status == "ok"
                else (PALETTE["red"] if status == "corrupt" else PALETTE["rule"])
            )
            st_fg = PALETTE["black"] if status == "ok" else PALETTE["cream"]
            ledger_rows.append(
                [
                    key,
                    _stamp_html(status.upper(), bg=st_bg, fg=st_fg),
                    _LEDGER_EXPLAINERS.get(key, "Local telemetry ledger"),
                    _format_table_counts(counts),
                    str(getattr(ledger, "error", "") or "—"),
                ]
            )
        st.markdown(
            _table_html(
                ["LEDGER", "STATUS", "WHAT IT STORES", "ROWS PER TABLE", "ERROR"],
                ledger_rows,
                raw_cols={1},
                empty_msg="NO LEDGERS DISCOVERED.",
            ),
            unsafe_allow_html=True,
        )

        with st.expander("SCORECARD SHA-256 FINGERPRINT", expanded=False):
            st.code(snapshot.scorecard_sha256 or "unknown", language="text")

        st.markdown(
            _section_band_html(
                "05C // DAEMONS",
                "BACKGROUND SERVICES & SCHEDULED JOBS (SYSTEMD)",
                "Read-only status for always-on daemons (is-active) and scheduled oneshot jobs (actual pass/fail result via systemctl show).",
                accent=PALETTE["red"],
            ),
            unsafe_allow_html=True,
        )
        if snapshot.systemd_statuses:
            sd_rows = []
            for unit, status in dict(snapshot.systemd_statuses).items():
                st_str = str(status)
                is_healthy_unit = st_str in ("active", "ok")
                sd_bg = PALETTE["green"] if is_healthy_unit else (PALETTE["red"] if st_str == "failed" else PALETTE["rule"])
                sd_fg = PALETTE["black"] if is_healthy_unit else PALETTE["cream"]
                sd_rows.append(
                    [
                        unit,
                        _stamp_html(st_str.upper(), bg=sd_bg, fg=sd_fg),
                        _SYSTEMD_EXPLAINERS.get(unit, "Background service"),
                    ]
                )
            st.markdown(
                _table_html(["SERVICE UNIT", "STATUS", "ROLE"], sd_rows, raw_cols={1}),
                unsafe_allow_html=True,
            )
        else:
            st.markdown(
                '<div class="vhs-empty">SYSTEMD CHECKS DISABLED — ENABLE "CHECK LIVE SYSTEMD" IN SIDEBAR.</div>',
                unsafe_allow_html=True,
            )

        st.markdown(
            _section_band_html(
                "05D // LIVE NEWS PIPELINE",
                "REAL-TIME NEWS QUERY PIPELINE HEALTH",
                "Monitors the 10-minute background news collector (Real-Time GDELT, Alpaca News, SEC 8-K, Geopolitical Risk, FRED, and Policy RSS) feeding sentiment, stock curation, and Polymarket AI.",
                accent=news_col,
            ),
            unsafe_allow_html=True,
        )
        np_counts = dict(getattr(snapshot, "news_pipeline_counts", {}) or {})
        np_errors = tuple(getattr(snapshot, "news_pipeline_errors", ()) or ())
        np_total = int(getattr(snapshot, "news_pipeline_total_headlines", 0) or 0)
        np_new = int(getattr(snapshot, "news_pipeline_new_headlines", 0) or 0)
        np_updated = _format_timestamp(getattr(snapshot, "news_pipeline_updated_at", None))
        np_pm_cached = int(getattr(snapshot, "news_pipeline_pm_ai_cached", 0) or 0)
        np_news_bytes = _format_bytes_short(getattr(snapshot, "news_jsonl_bytes", 0))
        np_hl_bytes = _format_bytes_short(getattr(snapshot, "live_headlines_bytes", 0))
        intel_st = str(getattr(snapshot, "intel_store_status", "missing") or "missing").upper()
        intel_ev = int(getattr(snapshot, "intel_store_events_count", 0) or 0)
        intel_rej = int(getattr(snapshot, "intel_store_rejected_count", 0) or 0)

        st.markdown(
            _tape_strip_html(
                [
                    (
                        "PIPELINE STATUS",
                        news_label,
                        f"{len(np_errors)} error(s) on last pass",
                        news_col,
                        "Healthy ONLY when live_news_status.json reports healthy=true, is under 30 minutes old, and news.jsonl is non-empty.",
                    ),
                    (
                        "LAST COLLECTED",
                        news_age_short,
                        np_updated,
                        PALETTE["green"] if getattr(snapshot, "news_pipeline_fresh", False) else PALETTE["orange"],
                        "Time elapsed since the last completed financebot-intel.service pass (10-minute cadence; 30-minute alert limit).",
                    ),
                    (
                        "STORED HEADLINES",
                        f"{np_total:,} (+{np_new:,})",
                        f"news.jsonl {np_news_bytes} · headlines {np_hl_bytes}",
                        PALETTE["cyan"] if np_total > 0 else PALETTE["red"],
                        "Deduplicated real headlines saved on disk for the trading bot startup check, mood scorer, weekly stock picker, and Polymarket AI.",
                    ),
                    (
                        "AI & INTEL STORE",
                        f"{intel_st} · {intel_ev:,} EV",
                        f"{intel_rej:,} filtered · PM AI cached: {np_pm_cached:,}",
                        PALETTE["green"] if intel_st == "OK" else PALETTE["orange"],
                        "Read-only count of quality-filtered events in models/intel_store.db plus cached Polymarket AI+news probability estimates.",
                    ),
                ]
            ),
            unsafe_allow_html=True,
        )

        if np_errors:
            err_lines = "".join(
                f'<div style="margin-top:4px;font-family:\'IBM Plex Mono\',monospace;font-size:11.5px;color:#F3EED9;">• {html.escape(e)}</div>'
                for e in np_errors[:8]
            )
            st.markdown(
                '<div style="background:#2A0F0E;border:1.5px solid #E62B1E;padding:10px 14px;margin:10px 0;">'
                '<div style="font-family:\'IBM Plex Mono\',monospace;font-size:11px;font-weight:700;color:#E62B1E;">'
                f'NEWS COLLECTOR ERRORS ({len(np_errors)})</div>{err_lines}</div>',
                unsafe_allow_html=True,
            )

        feed_specs = (
            ("Real-Time GDELT (Context 2.0)", "gdelt", True, "Real-time global macro, policy, and geopolitical breaking articles."),
            ("Alpaca Live News", "alpaca_news", True, "Real-time Wall Street & crypto headlines for active tickers."),
            ("SEC EDGAR 8-K Filings", "sec_8k", False, "Official US corporate material-event filings (may be 0 overnight/weekends)."),
            ("Geopolitical Risk Index (GPR)", "gpr", True, "Daily Caldara-Iacoviello global conflict & geopolitical tension readings."),
            ("US Economic Data (FRED)", "fred", False, "Treasury yields, CPI inflation, Fed funds rate, and high-yield credit spreads."),
            ("Gov Policy Feeds (Fed / BLS / SEC)", "policy_rss", True, "Official central-bank, labor-statistics, and regulatory press releases."),
        )
        feed_rows: list[list[str]] = []
        has_status_doc = getattr(snapshot, "news_pipeline_status", "missing") == "ok"
        for feed_name, feed_key, required, desc in feed_specs:
            cnt = int(np_counts.get(feed_key, 0))
            if not has_status_doc:
                st_badge = _stamp_html("UNKNOWN", bg=PALETTE["rule"], fg=PALETTE["cream"])
            elif cnt > 0:
                st_badge = _stamp_html("OK", bg=PALETTE["green"], fg=PALETTE["black"])
            elif required:
                st_badge = _stamp_html("FAILED · 0", bg=PALETTE["red"], fg=PALETTE["cream"])
            else:
                st_badge = _stamp_html("QUIET · 0", bg=PALETTE["rule"], fg=PALETTE["cream"])
            feed_rows.append([feed_name, st_badge, f"{cnt:,}" if has_status_doc else "—", desc])

        st.markdown(
            _table_html(
                ["NEWS / DATA SOURCE", "STATUS", "ITEMS LAST RUN", "WHAT IT FETCHES"],
                feed_rows,
                raw_cols={1},
                right_cols={2},
            ),
            unsafe_allow_html=True,
        )

        recent_hl = tuple(getattr(snapshot, "news_pipeline_recent_headlines", ()) or ())
        with st.expander(f"RECENT LIVE HEADLINES (LATEST {len(recent_hl)})", expanded=False):
            if recent_hl:
                hl_rows = [
                    [
                        _format_timestamp(h.get("timestamp")),
                        str(h.get("source") or "unknown"),
                        str(h.get("title") or "")[:140],
                    ]
                    for h in recent_hl
                ]
                st.markdown(
                    _table_html(["PUBLISHED", "SOURCE", "HEADLINE"], hl_rows),
                    unsafe_allow_html=True,
                )
            else:
                st.markdown(
                    '<div class="vhs-empty">NO LIVE HEADLINES RECORDED ON DISK YET.</div>',
                    unsafe_allow_html=True,
                )

    st.markdown(
        '<div class="vhs-footer">'
        "<span>FINANCEBOT V16 // READ-ONLY COMMAND CENTER (ProtectSystem=strict · ?mode=ro)</span>"
        "<span>ZERO WRITES · ZERO LIVE ORDERS · ZERO FABRICATED EVIDENCE</span>"
        "</div>",
        unsafe_allow_html=True,
    )


if __name__ == "__main__":
    render()
