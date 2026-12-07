"""
financeBot V16 — Offensive Multi-Venue Command Center (read-only).

Streamlit command center with five interactive tabs (Graduation Dyno,
Capital Router Simulator, Venues Telemetry, Alpaca & Replays, Safety),
pairing every technical trading term with plain-English explanations.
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

_ENGINE_LABELS: dict[str, str] = {
    "1A": "1A · PM Structural Arb",
    "1B": "1B · PM Lag + Blind Kelly",
    "2A": "2A · HL Spot+Perp Carry",
    "2B": "2B · HL Carry-Aligned TSMOM",
    "3": "3 · Alpaca Catalysts",
}

_ENGINE_EXPLAINERS: dict[str, dict[str, str]] = {
    "1A": {
        "venue_badge": "Polymarket + Kalshi",
        "plain_title": "Prediction-Market Arbitrage",
        "summary": (
            "Looks for pricing glitches where YES + NO or linked markets "
            "sum to less than $1.00, locking in a mechanical spread."
        ),
    },
    "1B": {
        "venue_badge": "Polymarket",
        "plain_title": "Blind Forecast + Kelly Sizing",
        "summary": (
            "Estimates an event's probability BEFORE seeing market odds, "
            "then sizes small fractional-Kelly bets when market prices lag."
        ),
    },
    "2A": {
        "venue_badge": "Hyperliquid",
        "plain_title": "Delta-Neutral Funding Carry",
        "summary": (
            "Holds spot crypto and shorts the matching perpetual futures "
            "contract to harvest positive funding payments with minimal price risk."
        ),
    },
    "2B": {
        "venue_badge": "Hyperliquid",
        "plain_title": "Carry-Aligned Trend Following",
        "summary": (
            "Rides multi-week crypto price trends (TSMOM) only when funding "
            "rates confirm the market isn't overcrowded."
        ),
    },
    "3": {
        "venue_badge": "Alpaca (US Equities)",
        "plain_title": "Earnings & Catalyst Drift (PEAD)",
        "summary": (
            "Trades post-earnings announcement drift and corporate catalysts "
            "in liquid US stocks with strict point-in-time data."
        ),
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
        "hint": "Share of passive limit orders that genuinely traded through at a later snapshot.",
        "kind": "pct",
    },
    "net_pnl_usd": {
        "label": "Net Paper Profit",
        "hint": "Profit after simulated fees, slippage, and AI intel costs.",
        "kind": "usd",
    },
    "unrecovered_leg_failures": {
        "label": "Broken Arb Legs",
        "hint": "Half-filled two-leg arbs that failed to hedge — must stay strictly 0.",
        "kind": "int",
    },
    "resolved_contracts": {
        "label": "Settled PM Contracts",
        "hint": "Prediction-market contracts that have officially resolved YES or NO.",
        "kind": "int",
    },
    "bss": {
        "label": "Brier Skill Score (BSS)",
        "hint": "Forecast accuracy vs. the market crowd: > 0 beats the market, < 0 trails it.",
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

_VERDICT_META: dict[str, dict[str, str]] = {
    "GRADUATE_LIVE": {
        "plain": "Passed all checks — eligible for live arming",
        "color": "#10B981",
        "bg": "rgba(16, 185, 129, 0.14)",
    },
    "KILL_AND_REBUILD": {
        "plain": "Failed safety or edge bar — halted for redesign",
        "color": "#EF4444",
        "bg": "rgba(239, 68, 68, 0.14)",
    },
    "CONTINUE_PAPER": {
        "plain": "Still testing in paper mode — gathering evidence",
        "color": "#38BDF8",
        "bg": "rgba(56, 189, 248, 0.14)",
    },
}

_SLEEVES: tuple[tuple[str, str, str, str], ...] = (
    (
        "polymarket",
        "Polymarket (PM)",
        "PM",
        "Event contracts (Engines 1A/1B)",
    ),
    (
        "kalshi",
        "Kalshi (PM)",
        "PM",
        "US-regulated event markets (Engine 1A)",
    ),
    (
        "hl_carry",
        "HL Carry 2A",
        "HL",
        "Delta-neutral spot+perp funding harvest",
    ),
    (
        "hl_tsmom",
        "HL TSMOM 2B",
        "HL",
        "Carry-aligned crypto trend following",
    ),
    (
        "alpaca",
        "Alpaca Catalysts",
        "Alpaca",
        "US stock earnings & catalyst drift (Engine 3)",
    ),
)

_LEDGER_EXPLAINERS: dict[str, str] = {
    "account_ledger_paper": "Alpaca paper account fills, snapshots, and cash accounting.",
    "account_ledger_live": "Alpaca live-money ledger (expected missing while paper-only).",
    "account_ledger": "Legacy combined ledger path (unused in split paper/live mode).",
    "scoring": "Settled prediction-market outcomes and Brier Skill Scores (Engine 1B).",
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
    "financebot-watchdog.timer": "Periodic timer checking bot heartbeats and liveness.",
}

JARGON_GLOSSARY: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "Engines & Venues",
        (
            (
                "PM (Polymarket / Kalshi)",
                "Prediction Markets where contracts pay $1.00 if an event happens (YES) or $0.00 if not (NO). A $0.40 price implies a 40% crowd probability.",
            ),
            (
                "PM Structural Arb (Engine 1A)",
                "Arbitrage across mispriced YES/NO bundles or between Polymarket and Kalshi when combined prices lock in a risk-free spread.",
            ),
            (
                "Blind Kelly / odds_seen=False (Engine 1B)",
                "Anti-hindsight rule: the model logs its own probability estimate BEFORE seeing market prices (odds_seen=False), then sizes bets conservatively using fractional Kelly math.",
            ),
            (
                "HL Spot+Perp Carry (Engine 2A)",
                "On Hyperliquid (a crypto exchange), buying spot crypto and shorting its perpetual future cancels out price swings so the bot collects funding-rate interest.",
            ),
            (
                "TSMOM (Engine 2B)",
                "Time-Series Momentum — trend-following that buys coins moving steadily up (or shorts downtrends) when funding rates aren't overcrowded.",
            ),
            (
                "Alpaca Catalysts / PEAD (Engine 3)",
                "Post-Earnings Announcement Drift — stocks often keep drifting in the direction of an earnings surprise for days after the report.",
            ),
            (
                "SGOV Idle-Cash Buffer",
                "An ultra-short US Treasury ETF (0–3 month T-bills). At $25k+ equity, idle reserve cash parks here to earn yield, tracked separately so interest never disguises trading losses.",
            ),
        ),
    ),
    (
        "Metrics & Statistical Tests",
        (
            (
                "Graduation Dyno",
                "Like an engine dynamometer: every strategy must prove safety, sample size, and positive net edge in paper mode before flipping from CONTINUE_PAPER to GRADUATE_LIVE.",
            ),
            (
                "Brier Skill Score (BSS)",
                "Measures how accurate probability forecasts are compared to the market price. BSS > 0 means beating the crowd; 0 means tied; < 0 means worse.",
            ),
            (
                "Maker Fill Integrity / Trade-Through",
                "Checks whether passive limit orders we posted in paper mode would genuinely have filled at a strictly later market price. Must reach ≥ 90% so paper profits aren't fake.",
            ),
            (
                "95% Bootstrap CI (day-blocked)",
                "A statistical stress test that resamples trading days thousands of times. If the interval still crosses $0 (e.g., [-$62, +$269]), the strategy isn't statistically proven yet.",
            ),
            (
                "Sharpe (ann.)",
                "Annualized return divided by volatility (reward per unit of bumpiness). Around 1.0 is decent, 2.0+ is strong, below 0 means losing money.",
            ),
            (
                "Max Drawdown (DD)",
                "The largest peak-to-trough drop from a high point to a subsequent low point.",
            ),
            (
                "Slippage (bps)",
                "Basis points (1 bps = 0.01%). Measures how much worse our fill price is compared to the quoted mid-price.",
            ),
            (
                "C_intel (AI Spend)",
                "Total dollar cost of AI/LLM API calls used for market intelligence, capped tightly at $0.15/day.",
            ),
        ),
    ),
    (
        "Capital Routing & Risk Safety",
        (
            (
                "g_hat (28d growth)",
                "Each sleeve's estimated 28-day growth rate. The Capital Router tilts more money toward stronger sleeves without ever breaching venue safety caps.",
            ),
            (
                "Dual-Horizon Regime Throttle",
                "A 0.70× to 1.20× risk dial based on market conditions. Below 1.0× shifts capital into safe Reserve cash; above 1.0× leans into healthy trends.",
            ),
            (
                "Shadow-Only Demotion",
                "If any sleeve loses 30% or more (drawdown ≤ −30%), the router cuts its capital allocation to 0% so it can only log paper observations.",
            ),
            (
                "Risk State (NORMAL vs FREEZE_NEW_ENTRIES)",
                "NORMAL lets the bot open new positions; FREEZE_NEW_ENTRIES blocks new buys and only allows exits/de-risking.",
            ),
            (
                "High-Watermark & 24h Anchor",
                "High-Watermark is the highest equity ever recorded. The 24h Anchor is the rolling 24-hour baseline used to enforce the −6% daily-loss breaker.",
            ),
            (
                "Breaker Latch & Dual-Latch Live Arm",
                "Breaker Latch permanently halts trading if daily loss hits −6%. Dual-Latch requires BOTH an env flag AND a signed per-engine arm file before real money can ever be used.",
            ),
            (
                "Canonical Receipt SHA-256",
                "A tamper-evident cryptographic fingerprint proving the exact inputs and graduation verdicts haven't been altered.",
            ),
        ),
    ),
)

PALETTE: dict[str, str] = {
    "canvas": "#070B14",
    "surface": "#0F172A",
    "card": "#111A2E",
    "card_elevated": "#162238",
    "border": "rgba(148, 163, 184, 0.16)",
    "border_strong": "rgba(148, 163, 184, 0.28)",
    "emerald": "#10B981",
    "cyan": "#38BDF8",
    "teal": "#06B6D4",
    "amber": "#F59E0B",
    "red": "#EF4444",
    "slate": "#64748B",
    "text": "#F1F5F9",
    "muted": "#94A3B8",
    "dim": "#64748B",
}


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
        return "not yet measured"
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
        return "Yes" if number >= 1.0 else "No"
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
    if text.startswith("incomplete_metrics:"):
        raw_fields = text.split(":", 1)[1].split(",")
        pretty = [
            _METRIC_META.get(f.strip(), {}).get("label", f.strip())
            for f in raw_fields
            if f.strip()
        ]
        return "Waiting for enough data on: " + ", ".join(pretty)
    if text.startswith("missing_metrics:"):
        raw_fields = text.split(":", 1)[1].split(",")
        pretty = [
            _METRIC_META.get(f.strip(), {}).get("label", f.strip())
            for f in raw_fields
            if f.strip()
        ]
        return "Not yet recorded: " + ", ".join(pretty)
    if text.startswith("missing_or_invalid_env:"):
        return "Env live-arm flag not enabled (" + text.split(":", 1)[1] + ")"
    if text.startswith("arm file is not readable:"):
        return "No signed live-arm file on disk (paper safety active)"
    return " ".join(text.split("_"))


def _short_hash(value: object) -> str:
    text = str(value or "")
    return text[:12] + "…" if len(text) > 13 else text or "unknown"


def _verdict_color(verdict: str) -> str:
    meta = _VERDICT_META.get(verdict)
    if meta is not None:
        return meta["color"]
    return PALETTE["cyan"]


def _status_color(status: str) -> str:
    if status in ("ok", "active"):
        return PALETTE["emerald"]
    if status in ("corrupt", "failed"):
        return PALETTE["red"]
    if status == "missing":
        return PALETTE["amber"]
    return PALETTE["muted"]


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
                "Market Question": str(
                    mkt.get("question")
                    or est.get("market_id")
                    or entry.get("entry_type", "entry")
                ),
                "Blind Prob": float(prob) * 100.0 if isinstance(prob, (int, float)) else None,
                "Lower Bound": float(low) * 100.0 if isinstance(low, (int, float)) else None,
                "odds_seen": (
                    "False (Verified Blind)"
                    if odds_seen is False
                    else ("TRUE (Violation!)" if odds_seen is True else "unknown")
                ),
                "Model / Rule": str(est.get("model_or_rule") or "—"),
                "Decided At": _format_timestamp(est.get("decided_at")),
            }
        )
    return rows


def _format_table_counts(counts: dict[str, object]) -> str:
    if not counts:
        return "—"
    parts = [f"{k}: {v}" for k, v in counts.items()]
    summary = " · ".join(parts)
    return summary[:160] + ("…" if len(summary) > 160 else "")


def _dark_layout(title: str, *, height: int = 340) -> dict[str, object]:
    return {
        "title": {
            "text": title,
            "font": {"color": PALETTE["text"], "size": 14, "family": "Inter, system-ui, sans-serif"},
            "x": 0.01,
            "xanchor": "left",
        },
        "height": height,
        "paper_bgcolor": "rgba(17, 26, 46, 0.0)",
        "plot_bgcolor": "rgba(15, 23, 42, 0.55)",
        "font": {
            "color": PALETTE["text"],
            "family": "Inter, system-ui, -apple-system, sans-serif",
            "size": 12,
        },
        "margin": {"l": 54, "r": 24, "t": 50, "b": 44},
        "showlegend": True,
        "legend": {
            "bgcolor": "rgba(0,0,0,0)",
            "font": {"color": PALETTE["muted"], "size": 11},
            "orientation": "h",
            "yanchor": "bottom",
            "y": 1.01,
            "xanchor": "right",
            "x": 1.0,
        },
        "hoverlabel": {
            "bgcolor": "#0F172A",
            "bordercolor": "rgba(148, 163, 184, 0.35)",
            "font": {"color": "#F8FAFC", "size": 12},
        },
        "xaxis": {
            "gridcolor": "rgba(148, 163, 184, 0.08)",
            "zerolinecolor": "rgba(148, 163, 184, 0.14)",
            "tickfont": {"color": PALETTE["muted"]},
            "title_font": {"color": PALETTE["muted"], "size": 11},
        },
        "yaxis": {
            "gridcolor": "rgba(148, 163, 184, 0.08)",
            "zerolinecolor": "rgba(148, 163, 184, 0.14)",
            "tickfont": {"color": PALETTE["muted"]},
            "title_font": {"color": PALETTE["muted"], "size": 11},
        },
    }


def _callout_html(title: str, body: str, *, accent: str = "#38BDF8") -> str:
    return (
        f'<div class="fb-callout" style="border-left-color:{accent};">'
        f'<div class="fb-callout-title">{html.escape(title)}</div>'
        f'<div class="fb-callout-body">{html.escape(body)}</div>'
        f"</div>"
    )


def _badge_html(label: str, color: str, bg: str | None = None, *, dot: bool = False) -> str:
    bg_style = f"background:{bg};" if bg else f"background:rgba(148,163,184,0.10);"
    dot_html = (
        f'<span class="fb-dot" style="background:{color};box-shadow:0 0 8px {color};"></span>'
        if dot
        else ""
    )
    return (
        f'<span class="fb-pill" style="{bg_style}border-color:{color}44;color:{color};">'
        f"{dot_html}{html.escape(label)}</span>"
    )


def _engine_card_html(
    engine_id: str,
    verdict: str,
    item: object,
) -> str:
    label = _ENGINE_LABELS.get(engine_id, engine_id)
    meta = _ENGINE_EXPLAINERS.get(engine_id, {})
    plain_title = meta.get("plain_title", "")
    venue_badge = meta.get("venue_badge", ENGINE_VENUE.get(engine_id, ""))
    summary = meta.get("summary", "")
    vmeta = _VERDICT_META.get(verdict, _VERDICT_META["CONTINUE_PAPER"])
    overall = float(getattr(item, "overall_progress", 0.0) or 0.0) if item is not None else 0.0

    rows_html: list[str] = []
    if item is None:
        rows_html.append('<div class="fb-muted" style="font-size:12px;">No progress computed yet.</div>')
    else:
        for metric in getattr(item, "metrics", ()):
            m_meta = _METRIC_META.get(metric.metric, {})
            friendly = m_meta.get("label", metric.metric)
            hint = m_meta.get("hint", "")
            current_txt = _format_metric_value(metric.metric, metric.current)
            target_txt = _format_threshold(metric.metric, metric.threshold, metric.comparator)
            pct = max(0.0, min(100.0, float(metric.progress) * 100.0))
            bar_color = PALETTE["emerald"] if metric.met else (
                PALETTE["cyan"] if pct > 0 else PALETTE["slate"]
            )
            icon = "✓" if metric.met else "○"
            icon_color = PALETTE["emerald"] if metric.met else PALETTE["muted"]
            title_attr = html.escape(hint)
            rows_html.append(
                f'<div class="fb-metric-row" title="{title_attr}">'
                f'  <div class="fb-metric-head">'
                f'    <span class="fb-metric-name">'
                f'      <span style="color:{icon_color};margin-right:5px;font-weight:700;">{icon}</span>'
                f'      <strong>{html.escape(friendly)}</strong>'
                f'      <span class="fb-jargon-tag">{html.escape(metric.metric)}</span>'
                f"    </span>"
                f'    <span class="fb-metric-vals fb-mono">'
                f'      {html.escape(current_txt)} <span class="fb-dim">/ {html.escape(target_txt)}</span>'
                f"    </span>"
                f"  </div>"
                f'  <div class="fb-bar-track">'
                f'    <div class="fb-bar-fill" style="width:{pct:.1f}%;background:{bar_color};"></div>'
                f"  </div>"
                f'  <div class="fb-metric-hint">{html.escape(hint)}</div>'
                f"</div>"
            )

    reasons = tuple(getattr(item, "reasons", ()) or ()) if item is not None else ()
    reasons_html = ""
    if reasons:
        translated = [_humanize_reason(r) for r in reasons]
        reasons_html = (
            '<div class="fb-card-footer">'
            '<span class="fb-footer-label">Why still in paper?</span> '
            + html.escape(" · ".join(translated))
            + "</div>"
        )

    return (
        '<div class="fb-engine-card">'
        '  <div class="fb-engine-top">'
        "    <div>"
        f'      <div class="fb-engine-venue">{html.escape(venue_badge)}</div>'
        f'      <div class="fb-engine-title">{html.escape(label)}</div>'
        f'      <div class="fb-engine-plain">{html.escape(plain_title)}</div>'
        "    </div>"
        f'    <div class="fb-overall-ring" style="border-color:{vmeta["color"]}66;color:{vmeta["color"]};">'
        f'      <div class="fb-overall-num fb-mono">{overall * 100.0:.0f}%</div>'
        '      <div class="fb-overall-sub">ready</div>'
        "    </div>"
        "  </div>"
        f'  <div class="fb-engine-desc">{html.escape(summary)}</div>'
        f'  <div class="fb-verdict-row">'
        f'    {_badge_html(verdict, vmeta["color"], vmeta["bg"], dot=True)}'
        f'    <span class="fb-verdict-explain">{html.escape(vmeta["plain"])}</span>'
        "  </div>"
        f'  <div class="fb-metrics-list">{"".join(rows_html)}</div>'
        f"  {reasons_html}"
        "</div>"
    )


def render() -> None:
    """Render the full V16 command center. Imports UI libs lazily."""
    import json as _json

    import plotly.graph_objects as go
    import streamlit as st

    st.set_page_config(
        page_title="financeBot V16 — Command Center",
        page_icon="🛡️",
        layout="wide",
        initial_sidebar_state="expanded",
    )

    st.markdown(
        """
<style>
/* Global canvas & typography */
html, body, [data-testid="stAppViewContainer"] {
  background:
    radial-gradient(ellipse 85% 40% at 50% -12%, rgba(16, 185, 129, 0.12), transparent 62%),
    radial-gradient(ellipse 60% 35% at 88% 0%, rgba(56, 189, 248, 0.08), transparent 55%),
    #070B14 !important;
  color: #F1F5F9 !important;
  font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
}
[data-testid="stHeader"] {
  background: rgba(7, 11, 20, 0.72) !important;
  backdrop-filter: blur(10px);
}
[data-testid="stSidebar"] {
  background: #0B1120 !important;
  border-right: 1px solid rgba(148, 163, 184, 0.14);
}
[data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p {
  color: #CBD5E1;
}
.block-container {
  padding-top: 1.4rem !important;
  padding-bottom: 3rem !important;
  max-width: 1460px;
}
#MainMenu, footer, [data-testid="stDecoration"] {
  visibility: hidden;
  height: 0;
}

/* Native Streamlit widgets polish */
[data-testid="stMetric"] {
  background: linear-gradient(180deg, rgba(22, 34, 56, 0.82), rgba(15, 23, 42, 0.92));
  border: 1px solid rgba(148, 163, 184, 0.16);
  border-radius: 14px;
  padding: 14px 16px !important;
  box-shadow: 0 6px 24px rgba(0, 0, 0, 0.22);
}
[data-testid="stMetricLabel"] {
  color: #94A3B8 !important;
  font-size: 12px !important;
  font-weight: 600 !important;
  letter-spacing: 0.02em;
}
[data-testid="stMetricValue"] {
  color: #F8FAFC !important;
  font-variant-numeric: tabular-nums;
  font-size: 24px !important;
  font-weight: 700 !important;
}
[data-testid="stMetricDelta"] {
  font-size: 12px !important;
}

/* Tabs */
.stTabs [data-baseweb="tab-list"] {
  gap: 8px;
  background: rgba(15, 23, 42, 0.75);
  border: 1px solid rgba(148, 163, 184, 0.14);
  border-radius: 14px;
  padding: 6px;
  margin-bottom: 18px;
}
.stTabs [data-baseweb="tab"] {
  height: 42px;
  border-radius: 10px;
  padding: 0 16px;
  color: #94A3B8 !important;
  font-weight: 600;
  font-size: 13.5px;
  border: none !important;
  background: transparent;
  transition: all 140ms ease;
}
.stTabs [data-baseweb="tab"]:hover {
  color: #F8FAFC !important;
  background: rgba(148, 163, 184, 0.08);
}
.stTabs [aria-selected="true"] {
  background: linear-gradient(135deg, rgba(16, 185, 129, 0.20), rgba(56, 189, 248, 0.16)) !important;
  color: #F8FAFC !important;
  border: 1px solid rgba(16, 185, 129, 0.35) !important;
}
.stTabs [data-baseweb="tab-highlight"] {
  display: none;
}

/* Expanders & dataframes */
[data-testid="stExpander"] {
  background: rgba(15, 23, 42, 0.65);
  border: 1px solid rgba(148, 163, 184, 0.15);
  border-radius: 12px;
}
[data-testid="stDataFrame"] {
  border: 1px solid rgba(148, 163, 184, 0.15);
  border-radius: 12px;
  overflow: hidden;
}

/* Custom components */
.fb-hero {
  background: linear-gradient(135deg, rgba(17, 26, 46, 0.92), rgba(11, 17, 32, 0.96));
  border: 1px solid rgba(148, 163, 184, 0.18);
  border-radius: 18px;
  padding: 20px 24px 18px 24px;
  margin-bottom: 16px;
  box-shadow: 0 14px 36px rgba(0, 0, 0, 0.28);
}
.fb-hero-kicker {
  font-size: 11px;
  text-transform: uppercase;
  letter-spacing: 0.12em;
  color: #10B981;
  font-weight: 700;
  margin-bottom: 4px;
}
.fb-hero-title {
  font-size: 28px;
  font-weight: 800;
  letter-spacing: -0.02em;
  color: #F8FAFC;
  margin: 0 0 6px 0;
  line-height: 1.2;
}
.fb-hero-sub {
  font-size: 14px;
  color: #94A3B8;
  margin: 0 0 14px 0;
  line-height: 1.5;
}
.fb-pills-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}
.fb-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 11px;
  border-radius: 999px;
  border: 1px solid rgba(148, 163, 184, 0.22);
  font-size: 12px;
  font-weight: 600;
  white-space: nowrap;
}
.fb-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  display: inline-block;
}
.fb-glance-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
  margin: 0 0 18px 0;
}
@media (max-width: 900px) {
  .fb-glance-grid { grid-template-columns: 1fr; }
}
.fb-glance-card {
  background: rgba(15, 23, 42, 0.78);
  border: 1px solid rgba(148, 163, 184, 0.14);
  border-radius: 14px;
  padding: 13px 16px;
}
.fb-glance-q {
  font-size: 11.5px;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: #94A3B8;
  font-weight: 700;
  margin-bottom: 4px;
}
.fb-glance-a {
  font-size: 14.5px;
  font-weight: 700;
  color: #F8FAFC;
  margin-bottom: 3px;
}
.fb-glance-d {
  font-size: 12px;
  color: #94A3B8;
  line-height: 1.4;
}

.fb-callout {
  background: rgba(15, 23, 42, 0.74);
  border: 1px solid rgba(148, 163, 184, 0.14);
  border-left: 3px solid #38BDF8;
  border-radius: 12px;
  padding: 12px 16px;
  margin: 4px 0 18px 0;
}
.fb-callout-title {
  font-size: 13px;
  font-weight: 700;
  color: #F8FAFC;
  margin-bottom: 3px;
}
.fb-callout-body {
  font-size: 13px;
  color: #CBD5E1;
  line-height: 1.5;
}

.fb-section-hdr {
  margin: 18px 0 6px 0;
  font-size: 18px;
  font-weight: 700;
  color: #F8FAFC;
  letter-spacing: -0.01em;
}
.fb-section-sub {
  margin: 0 0 12px 0;
  font-size: 13px;
  color: #94A3B8;
  line-height: 1.45;
}

/* Engine Dyno Cards */
.fb-engine-card {
  background: linear-gradient(180deg, rgba(20, 30, 51, 0.92), rgba(13, 20, 36, 0.96));
  border: 1px solid rgba(148, 163, 184, 0.16);
  border-radius: 16px;
  padding: 18px 18px 16px 18px;
  margin-bottom: 16px;
  box-shadow: 0 10px 28px rgba(0, 0, 0, 0.24);
  height: 100%;
}
.fb-engine-top {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
  margin-bottom: 8px;
}
.fb-engine-venue {
  font-size: 11px;
  text-transform: uppercase;
  letter-spacing: 0.08em;
  color: #38BDF8;
  font-weight: 700;
  margin-bottom: 2px;
}
.fb-engine-title {
  font-size: 16.5px;
  font-weight: 800;
  color: #F8FAFC;
  line-height: 1.25;
}
.fb-engine-plain {
  font-size: 12.5px;
  color: #CBD5E1;
  font-weight: 600;
  margin-top: 2px;
}
.fb-overall-ring {
  min-width: 58px;
  padding: 6px 8px;
  border-radius: 12px;
  border: 1.5px solid rgba(56, 189, 248, 0.4);
  background: rgba(7, 11, 20, 0.55);
  text-align: center;
}
.fb-overall-num {
  font-size: 16px;
  font-weight: 800;
  line-height: 1.1;
}
.fb-overall-sub {
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: #94A3B8;
}
.fb-engine-desc {
  font-size: 12.5px;
  color: #94A3B8;
  line-height: 1.45;
  margin-bottom: 12px;
}
.fb-verdict-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding-bottom: 12px;
  margin-bottom: 12px;
  border-bottom: 1px solid rgba(148, 163, 184, 0.12);
}
.fb-verdict-explain {
  font-size: 12px;
  color: #CBD5E1;
}
.fb-metrics-list {
  display: flex;
  flex-direction: column;
  gap: 11px;
}
.fb-metric-row {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.fb-metric-head {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 8px;
  flex-wrap: wrap;
}
.fb-metric-name {
  font-size: 12.5px;
  color: #E2E8F0;
}
.fb-jargon-tag {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 10.5px;
  color: #94A3B8;
  background: rgba(148, 163, 184, 0.10);
  padding: 1px 6px;
  border-radius: 5px;
  margin-left: 5px;
}
.fb-metric-vals {
  font-size: 12px;
  font-weight: 700;
  color: #F8FAFC;
  font-variant-numeric: tabular-nums;
}
.fb-bar-track {
  width: 100%;
  height: 6px;
  border-radius: 999px;
  background: rgba(148, 163, 184, 0.14);
  overflow: hidden;
}
.fb-bar-fill {
  height: 100%;
  border-radius: 999px;
  transition: width 260ms ease;
}
.fb-metric-hint {
  font-size: 11px;
  color: #64748B;
  line-height: 1.35;
}
.fb-card-footer {
  margin-top: 13px;
  padding-top: 10px;
  border-top: 1px dashed rgba(148, 163, 184, 0.16);
  font-size: 11.5px;
  color: #94A3B8;
  line-height: 1.45;
}
.fb-footer-label {
  color: #F59E0B;
  font-weight: 700;
}

/* Replay & Safety cards */
.fb-replay-card {
  background: linear-gradient(180deg, rgba(20, 30, 51, 0.90), rgba(13, 20, 36, 0.96));
  border: 1px solid rgba(148, 163, 184, 0.16);
  border-radius: 16px;
  padding: 18px 20px;
  margin-bottom: 12px;
}
.fb-safety-banner {
  border-radius: 16px;
  padding: 16px 20px;
  margin-bottom: 18px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
}
.fb-glossary-item {
  background: rgba(15, 23, 42, 0.70);
  border: 1px solid rgba(148, 163, 184, 0.13);
  border-radius: 10px;
  padding: 10px 13px;
  margin-bottom: 8px;
}
.fb-glossary-term {
  font-size: 13px;
  font-weight: 700;
  color: #38BDF8;
  margin-bottom: 3px;
}
.fb-glossary-def {
  font-size: 12.5px;
  color: #CBD5E1;
  line-height: 1.45;
}
.fb-mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.fb-muted { color: #94A3B8; }
.fb-dim { color: #64748B; font-weight: 500; }
</style>
""",
        unsafe_allow_html=True,
    )

    # ------------------------------------------------------------------
    # Sidebar — Controls, Live Services, Quick Help
    # ------------------------------------------------------------------
    st.sidebar.markdown(
        '<div style="padding:4px 0 8px 0;">'
        '<div style="font-size:11px;letter-spacing:0.12em;text-transform:uppercase;color:#10B981;font-weight:700;">financeBot V16</div>'
        '<div style="font-size:19px;font-weight:800;color:#F8FAFC;">Command Center</div>'
        '<div style="font-size:12px;color:#94A3B8;margin-top:3px;">100% read-only viewer — cannot place trades or edit files.</div>'
        "</div>",
        unsafe_allow_html=True,
    )

    refresh = st.sidebar.button("↻ Refresh Snapshot", type="primary", width="stretch")
    default_dir = str(resolve_dashboard_dir())
    data_dir_text = st.sidebar.text_input(
        "Data Directory",
        value=default_dir,
        help="Folder containing models/ and artifacts/research/ (default: /opt/financebot).",
    )
    check_systemd = st.sidebar.checkbox(
        "Check live systemd services",
        value=True,
        help="Runs a read-only `systemctl is-active` probe (2s timeout) to show whether background bots are running.",
    )
    auto_refresh = st.sidebar.checkbox(
        "Auto-refresh note",
        value=False,
        help="Reminds you that reloading the browser fetches a fresh read-only snapshot.",
    )
    if auto_refresh:
        st.sidebar.caption(
            "Reload the page anytime to pull fresh ledger numbers — this dashboard never mutates state."
        )
    if refresh:
        st.sidebar.success("Snapshot reloaded.")

    base_dir = Path(data_dir_text.strip()) if data_dir_text.strip() else resolve_dashboard_dir()
    snapshot = load_v16_dashboard_snapshot(
        base_dir, check_systemd=bool(check_systemd)
    )

    st.sidebar.divider()
    st.sidebar.markdown("**Background Services (`systemd`)**")
    if snapshot.systemd_statuses:
        for unit in DEFAULT_SYSTEMD_UNITS:
            status = snapshot.systemd_statuses.get(unit, "unknown")
            color = _status_color(status)
            desc = _SYSTEMD_EXPLAINERS.get(unit, "")
            st.sidebar.markdown(
                f'<div style="display:flex;justify-content:space-between;align-items:center;'
                f'padding:5px 8px;margin-bottom:5px;border-radius:8px;background:rgba(15,23,42,0.7);'
                f'border:1px solid rgba(148,163,184,0.12);" title="{html.escape(desc)}">'
                f'<span class="fb-mono" style="font-size:11.5px;color:#E2E8F0;">{html.escape(unit)}</span>'
                f'<span style="font-size:11.5px;font-weight:700;color:{color};">● {html.escape(str(status))}</span>'
                f"</div>",
                unsafe_allow_html=True,
            )
    else:
        st.sidebar.caption("Enable “Check live systemd services” above to inspect background daemons.")

    st.sidebar.divider()
    st.sidebar.markdown("**Quick Jargon Decoder**")
    st.sidebar.caption(
        "**PM** = Prediction Markets (Polymarket & Kalshi)\n\n"
        "**HL** = Hyperliquid (crypto spot + perps)\n\n"
        "**TSMOM** = Time-Series Momentum (trend following)\n\n"
        "**PEAD** = Post-Earnings Announcement Drift\n\n"
        "**BSS** = Brier Skill Score (> 0 beats the market)\n\n"
        "**SGOV** = Short-term US Treasury ETF for idle cash"
    )

    # ------------------------------------------------------------------
    # Hero Header + Executive "At a Glance" Summary + Glossary
    # ------------------------------------------------------------------
    equity = _equity_from_snapshot(snapshot)
    risk_name = snapshot.risk_state_name or "unknown"
    daily_cap = 0.15
    spend_pct = snapshot.c_intel_usd / daily_cap if daily_cap > 0 else 0.0
    graduated_count = sum(
        1 for v in dict(snapshot.verdicts).values() if v == "GRADUATE_LIVE"
    )
    armed_count = sum(1 for a in snapshot.live_arms if a.armed)
    friendly_time = _format_timestamp(snapshot.generated_at)

    hero_pills = (
        _badge_html("PAPER-ONLY · ZERO REAL MONEY", PALETTE["emerald"], "rgba(16,185,129,0.14)", dot=True)
        + _badge_html("profile: offensive_micro", PALETTE["cyan"], "rgba(56,189,248,0.12)")
        + _badge_html(f"data: {snapshot.base_dir}", PALETTE["amber"], "rgba(245,158,11,0.12)")
        + _badge_html(f"updated: {friendly_time}", PALETTE["muted"], "rgba(148,163,184,0.10)")
    )
    st.markdown(
        '<div class="fb-hero">'
        '  <div class="fb-hero-kicker">Wave 7 · Multi-Venue Paper Control Room</div>'
        '  <div class="fb-hero-title">financeBot V16 — Command Center</div>'
        '  <div class="fb-hero-sub">'
        '    Watch all 5 automated strategies prove themselves on live paper data before risking real capital. '
        '    Every technical term stays visible and is explained in plain English below.'
        "  </div>"
        f'  <div class="fb-pills-row">{hero_pills}</div>'
        "</div>",
        unsafe_allow_html=True,
    )

    # Plain-English 3-question executive summary strip
    safety_headline = (
        f"No — all {len(snapshot.live_arms)} engines are DISARMED"
        if armed_count == 0
        else f"WARNING — {armed_count} engine(s) report ARMED!"
    )
    safety_color = PALETTE["emerald"] if armed_count == 0 else PALETTE["red"]
    grad_headline = (
        f"{graduated_count} of 5 engines ready for live"
        if graduated_count > 0
        else "0 of 5 graduated (all in paper test)"
    )
    pulse_headline = (
        f"{snapshot.runner_cycles} cycles · {snapshot.hourly_ticks}/500 HL ticks"
    )
    st.markdown(
        '<div class="fb-glance-grid">'
        '  <div class="fb-glance-card">'
        '    <div class="fb-glance-q">1 · Is real money at risk?</div>'
        f'    <div class="fb-glance-a" style="color:{safety_color};">{html.escape(safety_headline)}</div>'
        '    <div class="fb-glance-d">Dual-Latch lock prevents live orders until you explicitly arm an engine.</div>'
        "  </div>"
        '  <div class="fb-glance-card">'
        '    <div class="fb-glance-q">2 · Are strategies proven yet?</div>'
        f'    <div class="fb-glance-a" style="color:{PALETTE["cyan"]};">{html.escape(grad_headline)}</div>'
        '    <div class="fb-glance-d">Each engine must clear sample-size, fill-integrity, and profit bars in Tab 1.</div>'
        "  </div>"
        '  <div class="fb-glance-card">'
        '    <div class="fb-glance-q">3 · Is data flowing right now?</div>'
        f'    <div class="fb-glance-a">{html.escape(pulse_headline)}</div>'
        f'    <div class="fb-glance-d">{len(snapshot.pm_positions)} open paper PM bets · Alpaca risk state: {html.escape(risk_name)}.</div>'
        "  </div>"
        "</div>",
        unsafe_allow_html=True,
    )

    # Interactive Jargon Glossary right under the summary
    with st.expander("📖 Plain-English Glossary — decode every trading term & acronym on this page", expanded=False):
        st.caption(
            "We keep all exact engineering & quant jargon on the dashboard so nothing gets lost in translation. "
            "Use this guide whenever a label looks unfamiliar."
        )
        g_cols = st.columns(3)
        for col, (cat_name, entries) in zip(g_cols, JARGON_GLOSSARY):
            with col:
                st.markdown(f"**{cat_name}**")
                for term, definition in entries:
                    st.markdown(
                        '<div class="fb-glossary-item">'
                        f'<div class="fb-glossary-term">{html.escape(term)}</div>'
                        f'<div class="fb-glossary-def">{html.escape(definition)}</div>'
                        "</div>",
                        unsafe_allow_html=True,
                    )

    # Top KPI row with helpful tooltips
    risk_explain = (
        "NORMAL = buying & selling allowed; FREEZE_NEW_ENTRIES = new buys paused (exits only) by risk guardrails."
    )
    kpi1, kpi2, kpi3, kpi4, kpi5 = st.columns(5)
    kpi1.metric(
        "Alpaca Paper Equity",
        _format_usd(equity) if equity is not None else "unknown",
        help="Latest simulated US-stock account value from Alpaca paper mode (from equity_curve.jsonl / high-watermark).",
    )
    kpi2.metric(
        "Risk State",
        risk_name,
        help=risk_explain,
    )
    kpi3.metric(
        "Runner Cycles · HL Ticks",
        f"{snapshot.runner_cycles} · {snapshot.hourly_ticks}/500",
        help="Background paper-runner loops completed, plus distinct hourly Hyperliquid funding snapshots toward the 500-tick (~21 day) graduation bar.",
    )
    kpi4.metric(
        "Open PM Positions",
        f"{len(snapshot.pm_positions)}",
        help="Currently open paper prediction-market bets logged in polymarket_positions.db.",
    )
    kpi5.metric(
        "AI Spend (C_intel)",
        f"{_format_usd(snapshot.c_intel_usd)} / ${daily_cap:.2f}",
        f"{spend_pct * 100.0:.1f}% of daily cap",
        help="Daily AI/LLM intelligence spend (C_intel). Hard-capped at $0.15/day so API bills stay tiny.",
    )

    st.markdown("<div style='height:8px;'></div>", unsafe_allow_html=True)

    tab1, tab2, tab3, tab4, tab5 = st.tabs(
        [
            "1 · Graduation Dyno",
            "2 · Capital Router Simulator",
            "3 · Venues Telemetry",
            "4 · Alpaca & Replays",
            "5 · Safety & Ledgers",
        ]
    )

    # ------------------------------------------------------------------
    # Tab 1 — Graduation Dyno
    # ------------------------------------------------------------------
    with tab1:
        st.markdown(
            _callout_html(
                "What am I looking at? — The 5-Engine Driving Test (Graduation Dyno)",
                "Think of this tab as a report card for our 5 automated trading engines (1A, 1B, 2A, 2B, 3). "
                "Every engine starts in paper mode (CONTINUE_PAPER) and must pass 100% of its safety, sample-size, "
                "and net-profit bars before the gate allows GRADUATE_LIVE. Hover or read beneath any metric to see what the jargon means.",
                accent=PALETTE["emerald"],
            ),
            unsafe_allow_html=True,
        )

        gate_color = _status_color(snapshot.graduation_status)
        gate_err = f" — {snapshot.graduation_error}" if snapshot.graduation_error else ""
        st.markdown(
            f'<div style="margin-bottom:14px;font-size:12.5px;color:#94A3B8;">'
            f'Gate source (`models/graduation_inputs.json`): '
            f'<strong style="color:{gate_color};">{html.escape(snapshot.graduation_status)}</strong>'
            f'{html.escape(gate_err)}</div>',
            unsafe_allow_html=True,
        )

        progress_by_engine = {
            item.engine_id: item for item in snapshot.engine_progress
        }

        # Responsive 3 + 2 card layout so cards never look squished!
        top_row = st.columns(3, gap="medium")
        for col, engine_id in zip(top_row, ("1A", "1B", "2A")):
            item = progress_by_engine.get(engine_id)
            verdict = (
                snapshot.verdicts.get(engine_id, "CONTINUE_PAPER")
                if snapshot.verdicts
                else "CONTINUE_PAPER"
            )
            col.markdown(
                _engine_card_html(engine_id, verdict, item),
                unsafe_allow_html=True,
            )

        bot_row = st.columns(2, gap="medium")
        for col, engine_id in zip(bot_row, ("2B", "3")):
            item = progress_by_engine.get(engine_id)
            verdict = (
                snapshot.verdicts.get(engine_id, "CONTINUE_PAPER")
                if snapshot.verdicts
                else "CONTINUE_PAPER"
            )
            col.markdown(
                _engine_card_html(engine_id, verdict, item),
                unsafe_allow_html=True,
            )

        st.markdown(
            '<div class="fb-section-hdr">Overall Graduation Readiness by Engine</div>'
            '<div class="fb-section-sub">Average completion across each engine’s required metrics (0% = just started, 100% = every hurdle cleared).</div>',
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
                    "line": {"width": 0},
                },
                text=[f"{v:.1f}%" for v in reversed(overall_values)],
                textposition="outside",
                textfont={"color": PALETTE["text"], "size": 12},
                hovertemplate="<b>%{y}</b><br>Overall progress: %{x:.1f}%<extra></extra>",
                showlegend=False,
            )
        )
        layout = _dark_layout("Graduation Gate Completion (%)", height=290)
        layout["xaxis"] = {
            "range": [0, 112],
            "title": "Readiness (%)",
            "ticksuffix": "%",
            "gridcolor": "rgba(148, 163, 184, 0.08)",
            "tickfont": {"color": PALETTE["muted"]},
        }
        layout["yaxis"] = {
            "gridcolor": "rgba(0,0,0,0)",
            "tickfont": {"color": PALETTE["text"], "size": 12},
        }
        layout["margin"] = {"l": 210, "r": 50, "t": 46, "b": 42}
        progress_fig.update_layout(**layout)
        st.plotly_chart(progress_fig, width="stretch")

        with st.expander("🔐 Canonical Receipt Hash (SHA-256 audit fingerprint)", expanded=False):
            st.caption(
                "A cryptographic SHA-256 fingerprint of this exact snapshot's graduation verdicts. "
                "When an engine eventually qualifies for live trading, this hash proves the verdict wasn't hand-edited."
            )
            st.code(snapshot.receipt_sha256 or "unknown", language="text")

    # ------------------------------------------------------------------
    # Tab 2 — Capital Router Simulator
    # ------------------------------------------------------------------
    with tab2:
        st.markdown(
            _callout_html(
                "What am I looking at? — Money-Split What-If Sandbox (Capital Router)",
                "Drag the sliders to see how `src.capital_router.allocate_capital()` divides a bankroll across venues. "
                "It enforces hard exposure ceilings (Polymarket+Kalshi ≤ 60%, Hyperliquid ≤ 45%, Alpaca ≤ 50%) "
                "and automatically demotes any strategy with a −30% drawdown to shadow-only (0% capital). Pure simulation — nothing moves real money.",
                accent=PALETTE["cyan"],
            ),
            unsafe_allow_html=True,
        )

        default_equity = int(equity) if equity is not None else 3000
        default_equity = max(1000, min(30000, default_equity))

        ctrl1, ctrl2, ctrl3 = st.columns([2, 2, 1.3], gap="medium")
        with ctrl1:
            sim_equity = st.slider(
                "Simulated Bankroll — Equity (USD)",
                1000,
                30000,
                default_equity,
                step=500,
                help="Controls capital tier: Tier 1 ($1k–$3k), Tier 2 ($3k–$10k), Tier 3 ($10k–$25k), Tier 4 ($25k+, enables SGOV T-bill idle cash).",
            )
        with ctrl2:
            sim_throttle = st.slider(
                "Dual-Horizon Regime Throttle (0.70×–1.20×)",
                0.70,
                1.20,
                1.0,
                step=0.01,
                help="Market-regime risk dial: below 1.00× reduces exposure in stormy markets (more Reserve cash); above 1.00× leans into healthy trends.",
            )
        with ctrl3:
            st.markdown("<div style='height:8px;'></div>", unsafe_allow_html=True)
            sim_graduated = st.checkbox(
                "Alpaca Graduated (live)",
                value=False,
                help="Check this to preview how the router unlocks Engine 3 (US stocks) once it passes its graduation gate.",
            )
            st.caption(
                "Unlocks live Alpaca allocation above $3k."
                if not sim_graduated
                else "Alpaca live sleeve unlocked."
            )

        with st.expander(
            "🎛️ Stress-test per-sleeve 28d growth (g_hat) & drawdown demotion",
            expanded=False,
        ):
            st.caption(
                "**g_hat** = estimated 28-day growth rate (higher tilts more weight to that sleeve, capped by venue ceilings). "
                "**Drawdown** = simulated peak-to-trough loss (at **−30% or worse**, the sleeve is demoted to shadow-only with **0% capital**)."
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
                        help=f"{sleeve_desc} — simulated 28-day growth estimate.",
                    )
                with scol2:
                    d_slider = st.slider(
                        f"Drawdown · {sleeve_label}",
                        -0.35,
                        0.0,
                        0.0,
                        step=0.01,
                        key=f"d_{sleeve_key}",
                        help="Slide to −0.30 or lower to trigger automatic shadow-only demotion.",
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
                "tier_1": "Tier 1 ($1k–$3k · PM + HL focus)",
                "tier_2": "Tier 2 ($3k–$10k · Adds Alpaca once graduated)",
                "tier_3": "Tier 3 ($10k–$25k · Balanced multi-venue)",
                "tier_4": "Tier 4 ($25k+ · Full multi-venue + SGOV T-bill buffer)",
            }
            tier_desc = tier_map.get(str(simulation["tier"]), str(simulation["tier"]))
            sgov_active = bool(simulation["sgov_idle_cash_enabled"])
            demoted = tuple(simulation["demoted_sleeves"])

            status_pills = (
                _badge_html(f"Tier: {tier_desc}", PALETTE["cyan"], "rgba(56,189,248,0.12)")
                + _badge_html(
                    "SGOV T-Bill Buffer: ACTIVE ($25k+)"
                    if sgov_active
                    else "SGOV T-Bill Buffer: Inactive (activates at $25k+)",
                    PALETTE["emerald"] if sgov_active else PALETTE["muted"],
                    "rgba(16,185,129,0.14)" if sgov_active else "rgba(148,163,184,0.10)",
                    dot=sgov_active,
                )
                + (
                    _badge_html(
                        "Demoted to shadow-only: " + ", ".join(demoted),
                        PALETTE["amber"],
                        "rgba(245,158,11,0.15)",
                        dot=True,
                    )
                    if demoted
                    else _badge_html(
                        "0 Sleeves Demoted", PALETTE["emerald"], "rgba(16,185,129,0.12)"
                    )
                )
            )
            st.markdown(
                f'<div class="fb-pills-row" style="margin:6px 0 16px 0;">{status_pills}</div>',
                unsafe_allow_html=True,
            )

            col_a, col_b = st.columns(2, gap="medium")
            with col_a:
                totals = simulation["venue_totals"]
                donut_labels = [
                    "PM (Polymarket + Kalshi)",
                    "HL (Hyperliquid)",
                    "Alpaca (US Stocks)",
                    "Cash Reserve",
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
                        hole=0.58,
                        marker={
                            "colors": [
                                PALETTE["emerald"],
                                PALETTE["cyan"],
                                PALETTE["amber"],
                                "#475569",
                            ],
                            "line": {"color": "#070B14", "width": 2},
                        },
                        textinfo="percent",
                        textfont={"color": "#F8FAFC", "size": 12},
                        hovertemplate="<b>%{label}</b><br>Share: %{value:.1%}<extra></extra>",
                    )
                )
                d_layout = _dark_layout("Bankroll Split by Venue", height=350)
                d_layout["annotations"] = [
                    {
                        "text": f"<b>${sim_equity:,.0f}</b><br><span style='font-size:11px;color:#94A3B8;'>simulated</span>",
                        "x": 0.5,
                        "y": 0.5,
                        "font": {"size": 17, "color": PALETTE["text"]},
                        "showarrow": False,
                    }
                ]
                donut.update_layout(**d_layout)
                st.plotly_chart(donut, width="stretch")

            with col_b:
                caps_venue = ["PM", "HL", "Alpaca"]
                caps_labels = [
                    "PM (Polymarket+Kalshi)",
                    "HL (Hyperliquid)",
                    "Alpaca (US Stocks)",
                ]
                cap_values = [
                    float(simulation["venue_caps"].get(v, 0.0)) * 100.0
                    for v in caps_venue
                ]
                used_values = [float(totals.get(v, 0.0)) * 100.0 for v in caps_venue]
                cap_fig = go.Figure()
                cap_fig.add_trace(
                    go.Bar(
                        y=caps_labels,
                        x=cap_values,
                        orientation="h",
                        name="Hard Cap Ceiling",
                        marker_color="rgba(148, 163, 184, 0.14)",
                        hovertemplate="%{y} Hard Cap: %{x:.0f}%<extra></extra>",
                    )
                )
                cap_fig.add_trace(
                    go.Bar(
                        y=caps_labels,
                        x=used_values,
                        orientation="h",
                        name="Simulated Allocation",
                        marker_color=[PALETTE["emerald"], PALETTE["cyan"], PALETTE["amber"]],
                        text=[f"{u:.1f}% / {c:.0f}% cap" for u, c in zip(used_values, cap_values)],
                        textposition="outside",
                        textfont={"color": PALETTE["text"], "size": 11.5},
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
                c_layout = _dark_layout("Venue Cap Utilization (red dashed = hard ceiling)", height=350)
                c_layout["barmode"] = "overlay"
                c_layout["xaxis"] = {
                    "range": [0, 82],
                    "title": "% of total equity",
                    "ticksuffix": "%",
                    "gridcolor": "rgba(148, 163, 184, 0.08)",
                    "tickfont": {"color": PALETTE["muted"]},
                }
                c_layout["yaxis"] = {
                    "gridcolor": "rgba(0,0,0,0)",
                    "tickfont": {"color": PALETTE["text"], "size": 12},
                }
                c_layout["margin"] = {"l": 165, "r": 30, "t": 50, "b": 44}
                cap_fig.update_layout(**c_layout)
                st.plotly_chart(cap_fig, width="stretch")

            sleeve_meta = {
                "polymarket": ("Polymarket (PM)", "PM", "Event contracts — Engines 1A & 1B"),
                "kalshi": ("Kalshi (PM)", "PM", "Regulated US event markets — Engine 1A"),
                "hl_carry": ("HL Carry 2A", "HL", "Market-neutral spot+perp funding harvest"),
                "hl_tsmom": ("HL TSMOM 2B", "HL", "Carry-aligned crypto trend following"),
                "alpaca": ("Alpaca Catalysts", "Alpaca", "US stock earnings & catalyst drift — Engine 3"),
                "reserve": ("Cash / SGOV Reserve", "Reserve", "Dry powder & safety buffer (earns T-bill yield at $25k+)"),
            }
            table_rows = []
            for sleeve in ("polymarket", "kalshi", "hl_carry", "hl_tsmom", "alpaca", "reserve"):
                s_name, s_venue, s_role = sleeve_meta[sleeve]
                w = float(simulation["weights"].get(sleeve, 0.0))
                usd = float(simulation["allocations_usd"].get(sleeve, 0.0))
                table_rows.append(
                    {
                        "Sleeve": s_name,
                        "Key": sleeve,
                        "Venue": s_venue,
                        "Weight (%)": round(w * 100.0, 2),
                        "Allocation ($)": round(usd, 2),
                        "What this sleeve does": s_role,
                    }
                )
            st.markdown(
                '<div class="fb-section-hdr">Exact Sleeve-by-Sleeve Breakdown</div>',
                unsafe_allow_html=True,
            )
            st.dataframe(
                table_rows,
                width="stretch",
                hide_index=True,
                column_config={
                    "Weight (%)": st.column_config.ProgressColumn(
                        "Weight (%)", format="%.1f%%", min_value=0.0, max_value=100.0
                    ),
                    "Allocation ($)": st.column_config.NumberColumn(
                        "Allocation ($)", format="$%,.2f"
                    ),
                },
            )

    # ------------------------------------------------------------------
    # Tab 3 — Venues Telemetry
    # ------------------------------------------------------------------
    with tab3:
        st.markdown(
            _callout_html(
                "What am I looking at? — Live Paper Runner Telemetry (HL, Polymarket & Kalshi)",
                "Real-time observations collected by our background paper daemon (`financebot-venues-runner`). "
                "Top half tracks Hyperliquid crypto funding carry & trend sleeves; bottom half tracks Polymarket & Kalshi "
                "open paper bets, our anti-hindsight blind-estimate diary (`odds_seen=False`), and passive maker fill realism.",
                accent=PALETTE["teal"],
            ),
            unsafe_allow_html=True,
        )

        # Section A — Hyperliquid
        hl_col = _status_color(snapshot.hl_status)
        hl_err = f" ({snapshot.hl_error})" if snapshot.hl_error else ""
        st.markdown(
            '<div class="fb-section-hdr">Hyperliquid (HL) — Crypto Sleeves, Curve & Funding Ticks</div>'
            f'<div class="fb-section-sub">Source `hl_paper.db`: '
            f'<strong style="color:{hl_col};">{html.escape(snapshot.hl_status)}</strong>{html.escape(hl_err)} · '
            'Sleeve <b>2A</b> = Spot+Perp Carry, <b>2B</b> = Carry-Aligned TSMOM, <b>2C</b> = Shadow Experimental (0% live weight).</div>',
            unsafe_allow_html=True,
        )

        hl_top1, hl_top2 = st.columns([2.2, 1], gap="medium")
        with hl_top1:
            if snapshot.hl_sleeve_state:
                hl_role_map = {
                    "2A": "Spot+Perp Carry (funding harvest)",
                    "2B": "Carry-Aligned TSMOM (trend)",
                    "2C": "Shadow experimental (0% weight)",
                }
                sleeve_rows = [
                    {
                        "Sleeve": str(r.get("sleeve", "")),
                        "Strategy": hl_role_map.get(str(r.get("sleeve", "")), "Hyperliquid sleeve"),
                        "Paper Capital ($)": r.get("capital_usd"),
                        "Realized PnL ($)": r.get("realized_pnl_usd"),
                        "Fees ($)": r.get("fees_usd"),
                        "Funding ($)": r.get("funding_usd"),
                        "Round Trips": r.get("round_trips"),
                        "Updated": _format_timestamp(r.get("updated_at")),
                    }
                    for r in snapshot.hl_sleeve_state
                ]
                st.dataframe(
                    sleeve_rows,
                    width="stretch",
                    hide_index=True,
                    column_config={
                        "Paper Capital ($)": st.column_config.NumberColumn(format="$%,.2f"),
                        "Realized PnL ($)": st.column_config.NumberColumn(format="$%,.2f"),
                        "Fees ($)": st.column_config.NumberColumn(format="$%,.2f"),
                        "Funding ($)": st.column_config.NumberColumn(format="$%,.2f"),
                    },
                )
            else:
                st.info("No HL sleeve rows yet (`hl_paper.db` is empty or missing).")

        with hl_top2:
            tick_ratio = min(1.0, snapshot.hourly_ticks / 500.0)
            st.metric(
                "Hourly Funding Ticks (2A Gate)",
                f"{snapshot.hourly_ticks} / 500",
                f"{tick_ratio * 100.0:.1f}% of ~21-day sample",
                help="Engine 2A requires 500 distinct hourly funding snapshots before it can be evaluated for live graduation.",
            )
            st.progress(float(tick_ratio))
            st.caption(
                f"{max(0, 500 - snapshot.hourly_ticks)} more hourly ticks needed to clear the 500-tick sample bar."
            )

        if snapshot.hl_equity_curve:
            hl_curve_fig = go.Figure()
            sleeves_seen: list[str] = []
            for row in snapshot.hl_equity_curve:
                sleeve = str(row.get("sleeve", "ALL"))
                if sleeve not in sleeves_seen:
                    sleeves_seen.append(sleeve)
            sleeve_colors = [PALETTE["emerald"], PALETTE["cyan"], PALETTE["amber"], "#A78BFA"]
            for idx, sleeve in enumerate(sleeves_seen):
                pts = sorted(
                    (
                        r
                        for r in snapshot.hl_equity_curve
                        if str(r.get("sleeve", "ALL")) == sleeve
                    ),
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
                        name=f"Sleeve {sleeve}",
                        line={"color": line_color, "width": 2.2},
                        marker={"size": 5},
                        hovertemplate=f"<b>Sleeve {sleeve}</b><br>%{{x}}<br>Equity: $%{{y:,.2f}}<extra></extra>",
                    )
                )
            hl_layout = _dark_layout("Hyperliquid Paper Equity Curve by Sleeve", height=310)
            hl_layout["hovermode"] = "x unified"
            hl_layout["yaxis"]["tickprefix"] = "$"
            hl_layout["yaxis"]["autorange"] = True
            hl_curve_fig.update_layout(**hl_layout)
            st.plotly_chart(hl_curve_fig, width="stretch")
        else:
            st.info("HL equity curve is empty — waiting for runner snapshots.")

        if snapshot.hl_positions:
            st.markdown("**Hyperliquid Positions (Open & Closed)**")
            st.dataframe(
                [dict(r) for r in snapshot.hl_positions],
                width="stretch",
                hide_index=True,
            )
        else:
            st.caption("No open or closed Hyperliquid paper positions yet — waiting for entry triggers (funding carry / TSMOM signals).")

        st.divider()

        # Section B — Polymarket & Kalshi
        st.markdown(
            '<div class="fb-section-hdr">Polymarket & Kalshi (PM) — Paper Bets, Blind Diary & Maker Realism</div>'
            '<div class="fb-section-sub">'
            f'Sources: `polymarket_positions.db` ({html.escape(snapshot.pm_positions_status)}) · '
            f'`scoring.db` ({html.escape(snapshot.scoring_status)}) · '
            f'`blind_log` ({html.escape(snapshot.blind_log_status)}) · '
            f'`runner` ({html.escape(snapshot.venues_runner_status)})</div>',
            unsafe_allow_html=True,
        )

        fill_text = (
            f"{snapshot.fill_integrity:.1%}"
            if snapshot.fill_integrity is not None
            else "No fills yet"
        )
        mk1, mk2, mk3, mk4 = st.columns(4)
        mk1.metric(
            "Maker Fill Integrity",
            fill_text,
            "Target: ≥ 90%",
            delta_color="off",
            help="Percentage of our passive paper limit orders that actually traded through at a strictly later snapshot (proves fills aren't illusory).",
        )
        mk2.metric(
            "Maker Checked / Through",
            f"{snapshot.maker_fills_checked} / {snapshot.maker_fills_trade_through}",
            help="Total passive maker quotes audited vs. how many experienced a genuine trade-through.",
        )
        mk3.metric(
            "Arb Verified (1A)",
            snapshot.arb_telemetry.get("verified_total", 0),
            help="Confirmed NegRisk or cross-venue Polymarket/Kalshi arbitrage bundles seen on live order books.",
        )
        mk4.metric(
            "Pending Maker Orders",
            len(snapshot.pending_maker_orders),
            help="Resting paper limit quotes currently waiting to be checked on future order-book snapshots.",
        )

        market_questions = _extract_market_questions(snapshot.blind_log_tail)

        st.markdown("**Open Paper Polymarket Positions**")
        st.caption(
            "Each row is a simulated bet (`Entry VWAP` = volume-weighted average entry price, e.g., $0.04 = 4¢ per $1.00 payout; `Market Prob` = crowd implied odds at entry)."
        )
        if snapshot.pm_positions:
            pm_rows = []
            for pos in snapshot.pm_positions:
                mid = str(pos.get("market_id", ""))
                question = market_questions.get(mid, f"Market #{mid}")
                vwap = pos.get("entry_vwap")
                mprob = pos.get("market_prob_at_entry")
                pm_rows.append(
                    {
                        "Market Question": question,
                        "Side": str(pos.get("side", "")),
                        "Contracts": round(float(pos.get("contracts", 0.0) or 0.0), 2),
                        "Notional ($)": round(float(pos.get("notional_usd", 0.0) or 0.0), 2),
                        "Entry VWAP": round(float(vwap), 4) if isinstance(vwap, (int, float)) else None,
                        "Market Prob (%)": round(float(mprob) * 100.0, 2) if isinstance(mprob, (int, float)) else None,
                        "Opened": _format_timestamp(pos.get("opened_at")),
                        "Market ID": mid,
                    }
                )
            st.dataframe(
                pm_rows,
                width="stretch",
                hide_index=True,
                column_config={
                    "Notional ($)": st.column_config.NumberColumn(format="$%,.2f"),
                    "Entry VWAP": st.column_config.NumberColumn(format="$%.4f"),
                    "Market Prob (%)": st.column_config.NumberColumn(format="%.1f%%"),
                },
            )
        else:
            st.info("No open Polymarket paper positions recorded yet.")

        st.markdown("**Blind-Before-Odds Diary (`odds_seen=False` audit trail)**")
        st.caption(
            "Proof against hindsight bias: before looking at Polymarket odds, the bot must cryptographically log its own probability guess (`odds_seen=False`)."
        )
        blind_rows = _flatten_blind_log(snapshot.blind_log_tail)
        if blind_rows:
            st.dataframe(
                blind_rows,
                width="stretch",
                hide_index=True,
                column_config={
                    "Blind Prob": st.column_config.NumberColumn("Blind Prob (%)", format="%.1f%%"),
                    "Lower Bound": st.column_config.NumberColumn("Lower Bound (%)", format="%.1f%%"),
                },
            )
        else:
            st.info("Blind diary is empty — no estimates logged yet.")

        pending_rows = _dict_rows(dict(snapshot.pending_maker_orders))
        if pending_rows:
            with st.expander(f"Inspect {len(pending_rows)} pending maker orders", expanded=False):
                st.dataframe(pending_rows, width="stretch", hide_index=True)

        st.markdown("**Settled Forecast Scoring (`scoring.db`) & Venue Health**")
        scoring_summary = dict(snapshot.scoring_summary)
        sc1, sc2, sc3, sc4 = st.columns(4)
        sc1.metric(
            "Resolved Scores",
            scoring_summary.get("scores_count", 0),
            help="Prediction-market bets that have already settled YES/NO and been graded.",
        )
        sc2.metric(
            "Settled Paper PnL",
            _format_usd(scoring_summary.get("scores_sum_pnl", 0.0)),
            help="Total simulated profit/loss across resolved prediction markets.",
        )
        sc3.metric(
            "Avg Brier Skill (BSS)",
            _format_number(scoring_summary.get("scores_avg_brier_skill", 0.0)),
            help="Average Brier Skill Score: > 0 means our blind forecasts beat market prices.",
        )
        sc4.metric(
            "Total Intel Cost",
            _format_usd(scoring_summary.get("scores_sum_intel_cost", 0.0)),
            help="Cumulative AI research cost spent on settled markets.",
        )
        if snapshot.scoring_scores:
            st.dataframe(
                [dict(r) for r in snapshot.scoring_scores],
                width="stretch",
                hide_index=True,
            )

        err1, err2, err3 = st.columns(3)
        err1.metric(
            "Hyperliquid API Errors",
            dict(snapshot.venue_errors).get("hyperliquid", snapshot.hl_errors),
            help="Cumulative network/parse errors recorded by the runner for Hyperliquid.",
        )
        err2.metric(
            "Polymarket API Errors",
            dict(snapshot.venue_errors).get("polymarket", snapshot.pm_errors),
            help="Cumulative network/parse errors recorded by the runner for Polymarket.",
        )
        err3.metric(
            "Kalshi API Errors",
            dict(snapshot.venue_errors).get("kalshi", snapshot.kalshi_errors),
            help="Cumulative network/parse errors recorded by the runner for Kalshi.",
        )

    # ------------------------------------------------------------------
    # Tab 4 — Alpaca & Replays
    # ------------------------------------------------------------------
    with tab4:
        st.markdown(
            _callout_html(
                "What am I looking at? — US Stocks Engine (Alpaca) & Real Historical Replays",
                "Top half monitors the live Alpaca paper equities account, its rolling equity curve, and its `-6%` daily-loss "
                "guardrails. Bottom half shows our real historical backtests (Engine 2B 1-year crypto TSMOM and Engine 3 "
                "2-year US stock earnings drift) — kept strictly separate from live paper balances.",
                accent=PALETTE["amber"],
            ),
            unsafe_allow_html=True,
        )

        st.markdown(
            '<div class="fb-section-hdr">Alpaca Dual-Horizon — Risk Guardrails & Rolling Equity</div>'
            '<div class="fb-section-sub">'
            f'Sources: `risk_state.json` ({html.escape(snapshot.risk_state_status)}) · '
            f'`portfolio_state.json` ({html.escape(snapshot.portfolio_status)}) · '
            f'`equity_curve.jsonl` ({html.escape(snapshot.equity_curve_status)})</div>',
            unsafe_allow_html=True,
        )

        risk_cols = st.columns(4)
        risk_cols[0].metric(
            "Risk State",
            risk_name,
            "Entries paused" if risk_name == "FREEZE_NEW_ENTRIES" else "Active",
            delta_color="off",
            help="NORMAL = new entries allowed; FREEZE_NEW_ENTRIES = no new buys allowed, exits/de-risking only.",
        )
        risk_cols[1].metric(
            "High-Watermark (HWM)",
            _format_usd(snapshot.high_watermark_equity),
            help="Highest peak equity ever reached by the Alpaca paper account — used to track drawdowns.",
        )
        anchor_val = "unknown"
        anchor_sub = ""
        if isinstance(snapshot.equity_anchor, dict):
            anchor_val = _format_usd(snapshot.equity_anchor.get("equity"))
            anchor_ts = _format_timestamp(
                snapshot.equity_anchor.get("ts", snapshot.equity_anchor.get("anchor_ts", ""))
            )
            anchor_sub = f"since {anchor_ts}"
        elif snapshot.equity_anchor is not None:
            anchor_val = str(snapshot.equity_anchor)
        risk_cols[2].metric(
            "24h Breaker Anchor",
            anchor_val,
            anchor_sub or None,
            delta_color="off",
            help="Rolling 24-hour starting equity baseline. Dropping −6% below this trips the emergency circuit breaker.",
        )
        breaker_text = "TRIPPED" if snapshot.breaker else "Clear"
        risk_cols[3].metric(
            "Daily-Loss Breaker Latch",
            breaker_text,
            "No −6% trip" if not snapshot.breaker else "Halted",
            delta_color="off",
            help="Durable emergency stop: if triggered, persists quarantine to disk and halts the bot immediately.",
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
                    name="Alpaca Paper Equity",
                    line={"color": PALETTE["cyan"], "width": 2.4},
                    hovertemplate="<b>%{x}</b><br>Equity: $%{y:,.2f}<extra></extra>",
                )
            )
            if snapshot.high_watermark_equity is not None:
                curve_fig.add_hline(
                    y=float(snapshot.high_watermark_equity),
                    line_dash="dot",
                    line_color=PALETTE["emerald"],
                    annotation_text=f"High-Watermark ({_format_usd(snapshot.high_watermark_equity)})",
                    annotation_font_color=PALETTE["emerald"],
                    annotation_position="top left",
                )
            eq_layout = _dark_layout("Alpaca Paper Rolling Equity Curve (zoomed to real range)", height=320)
            eq_layout["hovermode"] = "x unified"
            eq_layout["yaxis"]["tickprefix"] = "$"
            eq_layout["yaxis"]["range"] = [y_min - pad, y_max + pad]
            curve_fig.update_layout(**eq_layout)
            st.plotly_chart(curve_fig, width="stretch")
        else:
            st.info("Rolling equity curve is empty.")

        if snapshot.portfolio_positions:
            st.markdown("**Open Alpaca Paper Holdings**")
            st.dataframe(
                [dict(p) for p in snapshot.portfolio_positions],
                width="stretch",
                hide_index=True,
            )
        else:
            st.caption("No open US stock holdings right now (100% cash / flat).")

        if snapshot.risk_state:
            with st.expander("Inspect raw `risk_state.json`", expanded=False):
                st.code(
                    _json.dumps(dict(snapshot.risk_state), indent=2, default=str),
                    language="json",
                )

        st.divider()

        st.markdown(
            '<div class="fb-section-hdr">Real Historical Replay Evidence (Engines 2B & 3)</div>'
            '<div class="fb-section-sub">'
            f'Replay artifacts: <strong>{html.escape(snapshot.replays_status)}</strong> · '
            'Backtests run on real market history (zero synthetic shortcuts). A strategy is only statistically proven '
            'when its <b>95% Bootstrap CI</b> stays strictly above $0.'
            "</div>",
            unsafe_allow_html=True,
        )

        replay_cols = st.columns(2, gap="medium")
        for col, engine_id, title, subtitle in (
            (
                replay_cols[0],
                "2B",
                "Engine 2B · 1-yr HL TSMOM",
                "Crypto trend-following across BTC, ETH, SOL, HYPE on 1 year of real Hyperliquid history.",
            ),
            (
                replay_cols[1],
                "3",
                "Engine 3 · 2-yr Alpaca Catalysts (PEAD)",
                "Post-earnings announcement drift on 2 years of real Alpaca US stock bars + SEC filings.",
            ),
        ):
            with col:
                replay = dict(snapshot.replays).get(engine_id)
                if not isinstance(replay, dict):
                    st.markdown(f"#### {title}")
                    st.info("No replay artifact found for this engine.")
                    continue

                provenance = str(replay.get("data_provenance", "unknown"))
                verified = replay.get("real_market_verified") is True
                prov_color = (
                    PALETTE["emerald"]
                    if provenance == "real_market_history"
                    else PALETTE["amber"]
                )
                ver_color = PALETTE["emerald"] if verified else PALETTE["amber"]
                ci_low = replay.get("replay_ci_low")
                ci_high = replay.get("replay_ci_high")
                sig = str(replay.get("significance", "unknown"))
                if isinstance(ci_low, (int, float)) and ci_low > 0:
                    ci_verdict = "95% CI strictly above $0 — statistically positive edge."
                    ci_color = PALETTE["emerald"]
                else:
                    ci_verdict = (
                        f"95% CI crosses $0 ({sig}) — promising or inconclusive, keep in paper."
                    )
                    ci_color = PALETTE["amber"]

                window_txt = ""
                if replay.get("window_start") and replay.get("window_end"):
                    window_txt = (
                        f"{str(replay['window_start'])[:10]} → {str(replay['window_end'])[:10]}"
                    )

                badges = (
                    _badge_html(f"provenance: {provenance}", prov_color, f"{prov_color}1f", dot=True)
                    + _badge_html(
                        "real_market_verified: True" if verified else "real_market_verified: False",
                        ver_color,
                        f"{ver_color}1f",
                    )
                    + (
                        _badge_html(f"window: {window_txt}", PALETTE["muted"], "rgba(148,163,184,0.10)")
                        if window_txt
                        else ""
                    )
                )

                st.markdown(
                    '<div class="fb-replay-card">'
                    f'  <div style="font-size:16px;font-weight:800;color:#F8FAFC;margin-bottom:3px;">{html.escape(title)}</div>'
                    f'  <div style="font-size:12.5px;color:#94A3B8;margin-bottom:10px;">{html.escape(subtitle)}</div>'
                    f'  <div class="fb-pills-row" style="margin-bottom:12px;">{badges}</div>'
                    f'  <div style="font-size:12.5px;color:{ci_color};font-weight:600;padding:8px 11px;'
                    f'       border-radius:10px;background:rgba(7,11,20,0.5);border:1px solid {ci_color}33;">'
                    f"    {html.escape(ci_verdict)}"
                    "  </div>"
                    "</div>",
                    unsafe_allow_html=True,
                )

                if engine_id == "2B":
                    r1, r2 = st.columns(2)
                    r1.metric(
                        "Trades",
                        replay.get("trade_count", "unknown"),
                        help="Completed round-trip trend trades over the 1-year replay.",
                    )
                    r2.metric(
                        "Net Expectancy / Trade",
                        _format_usd(replay.get("net_expectancy_usd")),
                        help="Average net profit per trade after simulated fees and stops.",
                    )
                    r3, r4 = st.columns(2)
                    r3.metric(
                        "Sharpe (ann.)",
                        _format_number(replay.get("sharpe_annualized")),
                        help="Annualized risk-adjusted return (> 1.0 is solid, > 2.0 is strong).",
                    )
                    r4.metric(
                        "Max Drawdown",
                        _format_pct(replay.get("max_drawdown")),
                        help="Worst peak-to-trough drop during the 1-year replay.",
                    )
                    st.caption(
                        f"**95% Bootstrap CI (day-blocked, seed=42):** "
                        f"[{_format_usd(ci_low)}, {_format_usd(ci_high)}] · "
                        f"Net return: {float(replay.get('net_return_pct', 0.0) or 0.0):+.2f}% · "
                        f"Completed: {replay.get('replay_completed', False)}"
                    )
                else:
                    r1, r2 = st.columns(2)
                    r1.metric(
                        "Replay Events",
                        replay.get("replay_events", "unknown"),
                        help="Historical earnings/catalyst events tested (graduation requires ≥ 100).",
                    )
                    r2.metric(
                        "Trading Net PnL",
                        _format_usd(replay.get("trading_net_pnl_usd")),
                        help="Pure strategy profit/loss excluding SGOV T-bill interest.",
                    )
                    r3, r4 = st.columns(2)
                    r3.metric(
                        "SGOV Carry (separated)",
                        _format_usd(replay.get("sgov_carry_usd")),
                        help="US Treasury yield earned on idle cash — intentionally kept separate so it never hides trading losses.",
                    )
                    r4.metric(
                        "Sharpe (ann.) · Max DD",
                        f"{_format_number(replay.get('sharpe_annualized'))} · {_format_pct(replay.get('max_drawdown'))}",
                        help="Risk-adjusted return and worst peak-to-trough drop.",
                    )
                    st.caption(
                        f"**95% Bootstrap CI:** [{_format_usd(ci_low)}, {_format_usd(ci_high)}] · "
                        f"Mean slippage: {_format_number(replay.get('mean_slippage_bps'))} bps"
                    )

                caveats = replay.get("what_remains_unproven")
                if isinstance(caveats, (list, tuple)) and caveats:
                    with st.expander(f"Honesty notes — what remains unproven ({len(caveats)})", expanded=False):
                        for note in caveats:
                            st.markdown(f"- {note}")

                if replay.get("reproducibility_sha256"):
                    with st.expander("Reproducibility SHA-256 hash", expanded=False):
                        st.code(str(replay["reproducibility_sha256"]), language="text")

    # ------------------------------------------------------------------
    # Tab 5 — Safety & Ledgers
    # ------------------------------------------------------------------
    with tab5:
        st.markdown(
            _callout_html(
                "What am I looking at? — Safety Locks, Paper Databases & Daemon Health",
                "Real-money execution is blocked by a two-key **Dual-Latch**: an engine stays DISARMED unless BOTH "
                "a live environment variable AND a signed per-engine arm file exist. Below you can also inspect every "
                "local SQLite ledger (opened strictly read-only) and live systemd daemon status.",
                accent=PALETTE["emerald"],
            ),
            unsafe_allow_html=True,
        )

        if any(a.armed for a in snapshot.live_arms):
            st.markdown(
                '<div class="fb-safety-banner" style="background:rgba(239,68,68,0.14);border:1px solid rgba(239,68,68,0.45);">'
                '  <div>'
                '    <div style="font-size:16px;font-weight:800;color:#FCA5A5;">⚠️ LIVE ARM DETECTED — INVESTIGATE IMMEDIATELY</div>'
                '    <div style="font-size:13px;color:#FECACA;">One or more engines passed Dual-Latch verification as ARMED.</div>'
                '  </div>'
                '</div>',
                unsafe_allow_html=True,
            )
        else:
            st.markdown(
                '<div class="fb-safety-banner" style="background:rgba(16,185,129,0.12);border:1px solid rgba(16,185,129,0.35);">'
                '  <div>'
                '    <div style="font-size:16px;font-weight:800;color:#34D399;">🛡️ ALL 5 ENGINES DISARMED — ZERO REAL MONEY AT RISK</div>'
                '    <div style="font-size:13px;color:#A7F3D0;">Wave 7 paper-only safety is fully enforced across Polymarket, Hyperliquid, and Alpaca.</div>'
                '  </div>'
                f'  {_badge_html("Dual-Latch: LOCKED", PALETTE["emerald"], "rgba(16,185,129,0.18)", dot=True)}'
                '</div>',
                unsafe_allow_html=True,
            )

        st.markdown(
            '<div class="fb-section-hdr">Dual-Latch Live-Arm Audit</div>'
            '<div class="fb-section-sub">Every engine must show <b>DISARMED</b> during paper soak. Both safety latches are listed per engine.</div>',
            unsafe_allow_html=True,
        )
        arm_rows = [
            {
                "Engine": _ENGINE_LABELS.get(str(a.engine_id), str(a.engine_id)),
                "Venue": str(a.venue).capitalize(),
                "Status": "ARMED" if a.armed else "DISARMED (Safe)",
                "Why (Dual-Latch Check)": " · ".join(_humanize_reason(r) for r in a.reasons),
            }
            for a in snapshot.live_arms
        ]
        st.dataframe(arm_rows, width="stretch", hide_index=True)

        st.markdown(
            '<div class="fb-section-hdr">Read-Only Tournament Ledger Health</div>'
            '<div class="fb-section-sub">Local SQLite databases storing paper trades, scores, and AI budget caps. Expected missing files (like live-money DBs) are normal during paper mode.</div>',
            unsafe_allow_html=True,
        )
        ledger_rows = []
        for ledger in snapshot.ledgers:
            key = str(getattr(ledger, "key", ""))
            counts = dict(getattr(ledger, "table_counts", {}) or {})
            ledger_rows.append(
                {
                    "Ledger": key,
                    "Status": str(getattr(ledger, "status", "")),
                    "What it stores": _LEDGER_EXPLAINERS.get(key, "Local telemetry ledger"),
                    "Rows per table": _format_table_counts(counts),
                    "Error": str(getattr(ledger, "error", "") or "—"),
                }
            )
        if ledger_rows:
            st.dataframe(ledger_rows, width="stretch", hide_index=True)
        else:
            st.info("No ledgers discovered.")

        with st.expander("Scorecard SHA-256 fingerprint", expanded=False):
            st.code(snapshot.scorecard_sha256 or "unknown", language="text")

        st.markdown(
            '<div class="fb-section-hdr">Background Services (`systemd`)</div>',
            unsafe_allow_html=True,
        )
        if snapshot.systemd_statuses:
            systemd_rows = [
                {
                    "Service Unit": unit,
                    "Status": status,
                    "Role": _SYSTEMD_EXPLAINERS.get(unit, "Background service"),
                }
                for unit, status in dict(snapshot.systemd_statuses).items()
            ]
            st.dataframe(systemd_rows, width="stretch", hide_index=True)
        else:
            st.info(
                "Systemd checks are disabled — enable “Check live systemd services” in the "
                "sidebar for a bounded 2-second read-only probe."
            )

    st.divider()
    st.caption(
        "financeBot V16 Command Center is strictly read-only (`ProtectSystem=strict`, `?mode=ro` SQLite). "
        "It never writes state, never places orders, and never fabricates missing evidence."
    )


if __name__ == "__main__":
    render()
