"""
financeBot V16 — Offensive Multi-Venue Command Center (read-only).

Streamlit command center with five interactive tabs (Graduation Dyno,
Capital Router Simulator, Venues Telemetry, Alpaca & Replays, Safety).
Heavy UI imports are lazy inside :func:`render` so this module stays
importable in offline tests without starting Streamlit.

Run it separately:

    streamlit run dashboard_v16.py

This process never mutates state: it reads SQLite ledgers in read-only
mode, JSON artifacts, and local logs through ``src.dashboard_v16_data``.
"""

from __future__ import annotations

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

_SLEEVES: tuple[tuple[str, str], ...] = (
    ("polymarket", "Polymarket (PM)"),
    ("kalshi", "Kalshi (PM)"),
    ("hl_carry", "HL Carry 2A"),
    ("hl_tsmom", "HL TSMOM 2B"),
    ("alpaca", "Alpaca Catalysts"),
)

PALETTE: dict[str, str] = {
    "canvas": "#0B0F19",
    "card": "#121826",
    "border": "rgba(148,163,184,0.16)",
    "emerald": "#10B981",
    "cyan": "#06B6D4",
    "amber": "#F59E0B",
    "red": "#EF4444",
    "text": "#E5E7EB",
    "muted": "#94A3B8",
}


def _format_usd(value: object) -> str:
    try:
        if value is None or isinstance(value, bool):
            return "unknown"
        number = float(value)  # type: ignore[arg-type]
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
        return f"{number:,.4f}"
    except (TypeError, ValueError):
        return "unknown"


def _short_hash(value: object) -> str:
    text = str(value or "")
    return text[:12] + "…" if len(text) > 13 else text or "unknown"


def _verdict_color(verdict: str) -> str:
    if verdict == "GRADUATE_LIVE":
        return PALETTE["emerald"]
    if verdict == "KILL_AND_REBUILD":
        return PALETTE["red"]
    return PALETTE["cyan"]


def _status_color(status: str) -> str:
    if status == "ok" or status == "active":
        return PALETTE["emerald"]
    if status == "corrupt" or status == "failed":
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
            row: dict[str, object] = {"key": str(key)}
            row.update({str(k): v for k, v in value.items()})
            rows.append(row)
        else:
            rows.append({"key": str(key), "value": value})
    return rows


def _dark_layout(title: str) -> dict[str, object]:
    return {
        "title": {"text": title, "font": {"color": PALETTE["text"], "size": 13}},
        "paper_bgcolor": PALETTE["card"],
        "plot_bgcolor": PALETTE["card"],
        "font": {"color": PALETTE["text"], "family": "ui-monospace, monospace"},
        "margin": {"l": 48, "r": 24, "t": 48, "b": 40},
        "showlegend": True,
    }


def render() -> None:
    """Render the full V16 command center. Imports UI libs lazily."""
    import json as _json

    import plotly.graph_objects as go
    import streamlit as st

    st.set_page_config(
        page_title="financeBot V16 — Command Center",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    st.markdown(
        """
<style>
.block-container { background: #0B0F19; color: #E5E7EB; }
.fb-card { background: #121826; border: 1px solid rgba(148,163,184,0.16);
  border-radius: 12px; padding: 12px 14px; }
.fb-pill { display: inline-block; padding: 4px 10px; border-radius: 999px;
  border: 1px solid rgba(148,163,184,0.16); margin-right: 8px; font-size: 12px; }
.fb-pill-glow { background: rgba(16,185,129,0.12); color: #10B981; }
.fb-pill-cyan { background: rgba(6,182,212,0.12); color: #06B6D4; }
.fb-pill-amber { background: rgba(245,158,11,0.12); color: #F59E0B; }
.fb-mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.fb-muted { color: #94A3B8; }
</style>
""",
        unsafe_allow_html=True,
    )

    st.sidebar.header("Command Center")
    st.sidebar.caption("Read-only viewer. Nothing here places orders or writes state.")
    default_dir = str(resolve_dashboard_dir())
    data_dir_text = st.sidebar.text_input(
        "Data Directory", value=default_dir, help="Base dir containing models/."
    )
    refresh = st.sidebar.button("Refresh", use_container_width=True)
    auto_refresh = st.sidebar.checkbox("Auto-refresh", value=False)
    check_systemd = st.sidebar.checkbox(
        "Check systemd (read-only)",
        value=False,
        help="Runs systemctl is-active with a 2s timeout.",
    )
    if auto_refresh:
        st.sidebar.caption(
            "Auto-refresh is ON in this view — reload the page to fetch a "
            "fresh snapshot. The underlying snapshot is always read-only."
        )
    if refresh:
        st.sidebar.caption("Snapshot reloaded.")

    base_dir = Path(data_dir_text.strip()) if data_dir_text.strip() else resolve_dashboard_dir()
    snapshot = load_v16_dashboard_snapshot(
        base_dir, check_systemd=bool(check_systemd)
    )

    st.markdown(
        "## financeBot V16 — Offensive Multi-Venue Command Center"
    )
    st.markdown(
        '<span class="fb-pill fb-pill-glow">PAPER-ONLY · ZERO REAL MONEY</span>'
        '<span class="fb-pill fb-pill-cyan">profile: offensive_micro</span>'
        f'<span class="fb-pill fb-pill-amber">data: {html.escape(str(snapshot.base_dir))}</span>'
        f'<span class="fb-pill">snapshot: {html.escape(str(snapshot.generated_at))}</span>',
        unsafe_allow_html=True,
    )
    st.caption(
        "Read-only command center. All figures come from local paper ledgers "
        "and the live graduation gate — missing evidence is shown as unknown, "
        "never fabricated."
    )

    st.sidebar.subheader("Systemd")
    if snapshot.systemd_statuses:
        for unit in DEFAULT_SYSTEMD_UNITS:
            status = snapshot.systemd_statuses.get(unit, "unknown")
            color = _status_color(status)
            st.sidebar.markdown(
                f"- `{unit}`: <b style='color:{color}'>{html.escape(str(status))}</b>",
                unsafe_allow_html=True,
            )
    else:
        st.sidebar.caption(
            "Enable “Check systemd” to probe is-active (read-only, 2s timeout)."
        )

    equity = _equity_from_snapshot(snapshot)
    risk_name = snapshot.risk_state_name or "unknown"
    daily_cap = 0.15
    spend_pct = (
        snapshot.c_intel_usd / daily_cap if daily_cap > 0 else 0.0
    )
    kpi1, kpi2, kpi3, kpi4, kpi5 = st.columns(5)
    kpi1.metric(
        "Alpaca Paper Equity",
        _format_usd(equity) if equity is not None else "unknown",
        help="Latest rolling-curve equity (or portfolio/HWM fallback).",
    )
    kpi2.metric(
        "Risk State",
        risk_name,
        help="NORMAL vs FREEZE_NEW_ENTRIES from risk_state.json.",
    )
    kpi3.metric(
        "Runner Cycles · HL Ticks",
        f"{snapshot.runner_cycles} cycles · {snapshot.hourly_ticks} ticks",
        help="Distinct hourly ticks vs 500-tick graduation bar.",
    )
    kpi4.metric("Open PM Positions", len(snapshot.pm_positions))
    kpi5.metric(
        "AI Spend (C_intel)",
        f"{_format_usd(snapshot.c_intel_usd)} / ${daily_cap:.2f}/day",
        f"{spend_pct * 100.0:.1f}% of daily cap",
    )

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
        st.subheader("V16 Graduation Dyno (1A / 1B / 2A / 2B / 3)")
        st.caption(
            f"Graduation inputs: {snapshot.graduation_status}"
            + (
                f" — {snapshot.graduation_error}"
                if snapshot.graduation_error
                else ""
            )
        )
        progress_by_engine = {
            item.engine_id: item for item in snapshot.engine_progress
        }
        prog_cols = st.columns(5)
        for col, engine_id in zip(prog_cols, ENGINE_ORDER):
            item = progress_by_engine.get(engine_id)
            verdict = (
                snapshot.verdicts.get(engine_id, "CONTINUE_PAPER")
                if snapshot.verdicts
                else "CONTINUE_PAPER"
            )
            color = _verdict_color(verdict)
            label = _ENGINE_LABELS.get(engine_id, engine_id)
            col.markdown(
                f"### {label}<br>"
                f"<span class='fb-pill' style='border-color:{color};color:{color}'>{html.escape(str(verdict))}</span>",
                unsafe_allow_html=True,
            )
            if item is None:
                col.caption("No progress computed.")
                continue
            for metric in item.metrics:
                current_text = (
                    _format_number(metric.current)
                    if metric.current is not None
                    else "unknown"
                )
                col.caption(
                    f"{metric.metric}: {current_text} vs {metric.threshold:g} "
                    f"({metric.comparator}) · {metric.progress * 100.0:.0f}%"
                )
                col.progress(float(metric.progress))
            col.caption(
                f"Overall: {item.overall_progress * 100.0:.0f}%"
            )
            if item.reasons:
                col.caption(" · ".join(item.reasons))

        progress_fig = go.Figure()
        engines_list = list(ENGINE_ORDER)
        overall_values = [
            float(progress_by_engine[e].overall_progress)
            if e in progress_by_engine
            else 0.0
            for e in engines_list
        ]
        progress_fig.add_trace(
            go.Bar(
                x=engines_list,
                y=overall_values,
                orientation="v",
                marker_color=[
                    _verdict_color(snapshot.verdicts.get(e, "CONTINUE_PAPER"))
                    if snapshot.verdicts
                    else PALETTE["cyan"]
                    for e in engines_list
                ],
                hovertemplate="%{x}: %{y:.2%} overall progress<extra></extra>",
            )
        )
        progress_fig.update_layout(
            **_dark_layout("Overall graduation progress by engine (0–1)"),
            yaxis={"range": [0, 1], "title": "progress"},
            xaxis_title="engine",
        )
        st.plotly_chart(progress_fig, use_container_width=True)

        st.markdown("Canonical receipt hash")
        st.code(snapshot.receipt_sha256 or "unknown", language="text")
        st.caption(
            "Copy this hash for audit. It is the canonical SHA-256 of the "
            "live graduation-gate verdicts on this snapshot."
        )

    # ------------------------------------------------------------------
    # Tab 2 — Capital Router Simulator
    # ------------------------------------------------------------------
    with tab2:
        st.subheader("Interactive Capital Router Simulator")
        st.caption(
            "Pure simulation wired to src.capital_router.allocate_capital(). "
            "Hard venue caps: PM ≤ 60% · HL ≤ 45% · Alpaca ≤ 50%. "
            "Sleeve drawdown ≤ −30% demotes to shadow-only."
        )
        default_equity = int(equity) if equity is not None else 3000
        default_equity = max(1000, min(30000, default_equity))
        sim_equity = st.slider(
            "Equity (USD)", 1000, 30000, default_equity, step=500
        )
        sim_throttle = st.slider(
            "Dual-Horizon Regime Throttle", 0.70, 1.20, 1.0, step=0.01
        )
        sim_graduated = st.checkbox("Alpaca Graduated (live)", value=False)

        with st.expander("Per-sleeve 28d growth (g_hat) & drawdown stress"):
            g_hat: dict[str, float] = {}
            drawdowns: dict[str, float] = {}
            for sleeve_key, sleeve_label in _SLEEVES:
                g_slider = st.slider(
                    f"g_hat · {sleeve_label}",
                    -0.20,
                    0.20,
                    0.0,
                    step=0.01,
                    key=f"g_{sleeve_key}",
                )
                d_slider = st.slider(
                    f"Drawdown · {sleeve_label} (down to −35%)",
                    -0.35,
                    0.0,
                    0.0,
                    step=0.01,
                    key=f"d_{sleeve_key}",
                )
                g_hat[sleeve_key] = float(g_slider)
                # Only pass non-zero stress so default view stays clean,
                # but -30% demotion is still reachable live in the UI.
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
            st.error(f"Router refused: {exc}")
            simulation = None

        if simulation is not None:
            if simulation["sgov_idle_cash_enabled"]:
                st.success("SGOV idle-cash buffer ACTIVE ($25k+).")
            else:
                st.info("SGOV idle-cash buffer inactive (active at $25k+).")
            if simulation["demoted_sleeves"]:
                st.warning(
                    "Demoted sleeves (shadow-only): "
                    + ", ".join(simulation["demoted_sleeves"])
                )
            col_a, col_b = st.columns(2)
            with col_a:
                totals = simulation["venue_totals"]
                donut = go.Figure()
                donut.add_trace(
                    go.Pie(
                        labels=["PM", "HL", "Alpaca", "Reserve"],
                        values=[
                            totals.get("PM", 0.0),
                            totals.get("HL", 0.0),
                            totals.get("Alpaca", 0.0),
                            totals.get("Reserve", 0.0),
                        ],
                        hole=0.42,
                        marker_colors=[
                            PALETTE["emerald"],
                            PALETTE["cyan"],
                            PALETTE["amber"],
                            "#64748B",
                        ],
                        hovertemplate="%{label}: %{value:.2%} of equity<extra></extra>",
                    )
                )
                donut.update_layout(
                    **_dark_layout("Allocation donut (venue totals)"),
                )
                st.plotly_chart(donut, use_container_width=True)
            with col_b:
                caps_venue = ["PM", "HL", "Alpaca"]
                cap_values = [
                    float(simulation["venue_caps"].get(v, 0.0)) for v in caps_venue
                ]
                used_values = [float(totals.get(v, 0.0)) for v in caps_venue]
                cap_fig = go.Figure()
                cap_fig.add_trace(
                    go.Bar(
                        y=caps_venue,
                        x=used_values,
                        orientation="h",
                        name="Used",
                        marker_color=PALETTE["cyan"],
                    )
                )
                for idx, cap in enumerate(cap_values):
                    cap_fig.add_shape(
                        type="line",
                        x0=cap,
                        x1=cap,
                        y0=idx - 0.4,
                        y1=idx + 0.4,
                        line={"color": PALETTE["red"], "width": 3, "dash": "dash"},
                    )
                    cap_fig.add_trace(
                        go.Scatter(
                            x=[cap],
                            y=[caps_venue[idx]],
                            mode="markers",
                            marker={"color": PALETTE["red"], "size": 10},
                            name=f"Cap {caps_venue[idx]} {cap:.0%}",
                            showlegend=False,
                        )
                    )
                cap_fig.update_layout(
                    **_dark_layout("Venue cap utilization (dashed red = hard cap)"),
                    xaxis={"range": [0, 0.7], "title": "fraction of equity"},
                )
                st.plotly_chart(cap_fig, use_container_width=True)

            table_rows = [
                {
                    "sleeve": sleeve,
                    "weight": float(simulation["weights"].get(sleeve, 0.0)),
                    "usd": float(simulation["allocations_usd"].get(sleeve, 0.0)),
                }
                for sleeve in (
                    "polymarket",
                    "kalshi",
                    "hl_carry",
                    "hl_tsmom",
                    "alpaca",
                    "reserve",
                )
            ]
            st.dataframe(table_rows, use_container_width=True, hide_index=True)
            st.caption(
                f"Tier: {simulation['tier']} · throttle: "
                f"{simulation['regime_throttle']:.2f} · caps: "
                f"PM {simulation['venue_caps'].get('PM', 0):.0%}, "
                f"HL {simulation['venue_caps'].get('HL', 0):.0%}, "
                f"Alpaca {simulation['venue_caps'].get('Alpaca', 0):.0%}"
            )

    # ------------------------------------------------------------------
    # Tab 3 — Venues Telemetry
    # ------------------------------------------------------------------
    with tab3:
        st.subheader("Hyperliquid — sleeves, curve & positions")
        hl_status_text = f"hl_paper.db: {snapshot.hl_status}"
        if snapshot.hl_error:
            hl_status_text += f" ({snapshot.hl_error})"
        st.caption(hl_status_text)
        if snapshot.hl_sleeve_state:
            sleeve_rows = [
                {
                    "sleeve": str(r.get("sleeve", "")),
                    "capital_usd": r.get("capital_usd"),
                    "realized_pnl_usd": r.get("realized_pnl_usd"),
                    "fees_usd": r.get("fees_usd"),
                    "funding_usd": r.get("funding_usd"),
                    "round_trips": r.get("round_trips"),
                    "updated_at": r.get("updated_at"),
                }
                for r in snapshot.hl_sleeve_state
            ]
            st.dataframe(sleeve_rows, use_container_width=True, hide_index=True)
        else:
            st.info("No HL sleeve rows yet (missing or empty hl_paper.db).")

        if snapshot.hl_equity_curve:
            hl_curve_fig = go.Figure()
            sleeves_seen: list[str] = []
            for row in snapshot.hl_equity_curve:
                sleeve = str(row.get("sleeve", "ALL"))
                if sleeve not in sleeves_seen:
                    sleeves_seen.append(sleeve)
            for sleeve in sleeves_seen:
                pts = [
                    r
                    for r in snapshot.hl_equity_curve
                    if str(r.get("sleeve", "ALL")) == sleeve
                ]
                pts = sorted(pts, key=lambda r: str(r.get("ts", "")))
                xs = [str(r.get("ts", "")) for r in pts]
                ys: list[float] = []
                for r in pts:
                    try:
                        ys.append(float(r.get("equity_usd", 0.0)))
                    except (TypeError, ValueError):
                        ys.append(0.0)
                hl_curve_fig.add_trace(
                    go.Scatter(
                        x=xs,
                        y=ys,
                        mode="lines+markers",
                        name=f"Sleeve {sleeve}",
                        fill="tozeroy",
                    )
                )
            hl_curve_fig.update_layout(
                **_dark_layout("HL equity curve by sleeve"),
                xaxis_title="timestamp",
                yaxis_title="equity (USD)",
            )
            st.plotly_chart(hl_curve_fig, use_container_width=True)
        else:
            st.info("HL equity curve is empty — no points recorded yet.")

        if snapshot.hl_positions:
            st.dataframe(
                [dict(r) for r in snapshot.hl_positions],
                use_container_width=True,
                hide_index=True,
            )
        else:
            st.info("No HL positions (open or closed) recorded.")

        tick_ratio = min(1.0, snapshot.hourly_ticks / 500.0) if 500 else 0.0
        st.metric(
            "Hourly ticks (graduation bar: 500)",
            f"{snapshot.hourly_ticks} / 500",
        )
        st.progress(float(tick_ratio))

        st.subheader("Polymarket & Kalshi — positions, blind log & maker")
        st.caption(
            f"polymarket_positions.db: {snapshot.pm_positions_status} · "
            f"scoring.db: {snapshot.scoring_status} · "
            f"blind log: {snapshot.blind_log_status} · "
            f"runner: {snapshot.venues_runner_status}"
        )
        if snapshot.pm_positions:
            st.dataframe(
                [dict(r) for r in snapshot.pm_positions],
                use_container_width=True,
                hide_index=True,
            )
        else:
            st.info("No open Polymarket positions recorded.")

        if snapshot.blind_log_tail:
            st.markdown("Blind-before-odds diary (must show `odds_seen=False`)")
            st.dataframe(
                [dict(r) for r in snapshot.blind_log_tail],
                use_container_width=True,
                hide_index=True,
            )
        else:
            st.info("Blind log is empty — no estimates recorded yet.")

        fill_text = (
            f"{snapshot.fill_integrity:.2%}"
            if snapshot.fill_integrity is not None
            else "unknown (no maker fills checked yet)"
        )
        mk1, mk2, mk3 = st.columns(3)
        mk1.metric("Maker fill integrity", fill_text)
        mk2.metric(
            "Maker checked / through",
            f"{snapshot.maker_fills_checked} / {snapshot.maker_fills_trade_through}",
        )
        mk3.metric("Arb verified", snapshot.arb_telemetry.get("verified_total", 0))
        pending_rows = _dict_rows(dict(snapshot.pending_maker_orders))
        if pending_rows:
            st.markdown("Pending maker orders")
            st.dataframe(pending_rows, use_container_width=True, hide_index=True)
        else:
            st.caption("No pending maker orders.")

        scoring_summary = dict(snapshot.scoring_summary)
        sc1, sc2, sc3, sc4 = st.columns(4)
        sc1.metric("Scores", scoring_summary.get("scores_count", 0))
        sc2.metric(
            "Sum paper PnL", _format_usd(scoring_summary.get("scores_sum_pnl", 0.0))
        )
        sc3.metric(
            "Avg Brier skill", _format_number(scoring_summary.get("scores_avg_brier_skill", 0.0))
        )
        sc4.metric(
            "Sum intel cost", _format_usd(scoring_summary.get("scores_sum_intel_cost", 0.0))
        )
        if snapshot.scoring_scores:
            st.dataframe(
                [dict(r) for r in snapshot.scoring_scores],
                use_container_width=True,
                hide_index=True,
            )
        err1, err2, err3 = st.columns(3)
        err1.metric("Hyperliquid errors", dict(snapshot.venue_errors).get("hyperliquid", snapshot.hl_errors))
        err2.metric("Polymarket errors", dict(snapshot.venue_errors).get("polymarket", snapshot.pm_errors))
        err3.metric("Kalshi errors", dict(snapshot.venue_errors).get("kalshi", snapshot.kalshi_errors))

    # ------------------------------------------------------------------
    # Tab 4 — Alpaca & Replays
    # ------------------------------------------------------------------
    with tab4:
        st.subheader("Alpaca Dual-Horizon — risk & rolling equity")
        st.caption(
            f"risk_state.json: {snapshot.risk_state_status} · "
            f"portfolio_state.json: {snapshot.portfolio_status} · "
            f"equity_curve.jsonl: {snapshot.equity_curve_status}"
        )
        risk_cols = st.columns(4)
        risk_cols[0].metric("Risk state", risk_name)
        risk_cols[1].metric(
            "High-watermark", _format_usd(snapshot.high_watermark_equity)
        )
        anchor_text = "unknown"
        if isinstance(snapshot.equity_anchor, dict):
            anchor_text = (
                f"{_format_usd(snapshot.equity_anchor.get('equity'))} @ "
                f"{snapshot.equity_anchor.get('ts', snapshot.equity_anchor.get('anchor_ts', ''))}"
            )
        elif snapshot.equity_anchor is not None:
            anchor_text = str(snapshot.equity_anchor)
        risk_cols[2].metric("24h anchor", anchor_text)
        breaker_text = (
            "tripped" if snapshot.breaker else "clear / unknown"
        )
        risk_cols[3].metric("Breaker latch", breaker_text)
        if snapshot.risk_state:
            st.code(_json.dumps(dict(snapshot.risk_state), indent=2, default=str), language="json")
        else:
            st.info("No risk state file found.")

        curve_pts = [
            p
            for p in snapshot.equity_curve
            if isinstance(p, dict) and p.get("equity") is not None
        ]
        if curve_pts:
            curve_fig = go.Figure()
            curve_fig.add_trace(
                go.Scatter(
                    x=[str(p.get("ts", "")) for p in curve_pts],
                    y=[float(p.get("equity", 0.0) or 0.0) for p in curve_pts],
                    mode="lines+markers",
                    name="Rolling equity",
                    fill="tozeroy",
                    line={"color": PALETTE["cyan"]},
                )
            )
            curve_fig.update_layout(
                **_dark_layout("Alpaca rolling equity curve"),
                xaxis_title="timestamp",
                yaxis_title="equity (USD)",
            )
            st.plotly_chart(curve_fig, use_container_width=True)
        else:
            st.info("Rolling equity curve is empty.")

        if snapshot.portfolio_positions:
            st.dataframe(
                [dict(p) for p in snapshot.portfolio_positions],
                use_container_width=True,
                hide_index=True,
            )
        else:
            st.info("No portfolio holdings recorded (flat or missing state).")

        st.subheader("Real Historical Replay Evidence (2B & 3)")
        st.caption(
            f"Replay artifacts: {snapshot.replays_status}"
        )
        replay_cols = st.columns(2)
        for col, engine_id, title in (
            (replay_cols[0], "2B", "Engine 2B · 1-yr HL TSMOM"),
            (replay_cols[1], "3", "Engine 3 · 2-yr Alpaca Catalysts"),
        ):
            replay = dict(snapshot.replays).get(engine_id)
            col.markdown(f"### {title}")
            if not isinstance(replay, dict):
                col.info("No replay artifact found for this engine.")
                continue
            provenance = str(replay.get("data_provenance", "unknown"))
            verified = replay.get("real_market_verified") is True
            prov_color = (
                PALETTE["emerald"] if provenance == "real_market_history" else PALETTE["amber"]
            )
            col.markdown(
                f"<span class='fb-pill' style='border-color:{prov_color};color:{prov_color}'>"
                f"provenance: {html.escape(provenance)}</span>"
                + (
                    "<span class='fb-pill fb-pill-glow'>real_market_verified: True</span>"
                    if verified
                    else "<span class='fb-pill fb-pill-amber'>real_market_verified: False</span>"
                ),
                unsafe_allow_html=True,
            )
            if engine_id == "2B":
                col.metric("Trades", replay.get("trade_count", "unknown"))
                col.metric(
                    "Net expectancy",
                    _format_usd(replay.get("net_expectancy_usd")),
                )
                col.metric("Sharpe (ann.)", _format_number(replay.get("sharpe_annualized")))
                col.metric(
                    "Max drawdown", _format_pct(replay.get("max_drawdown"))
                )
                col.caption(
                    "95% bootstrap CI (day-blocked, seed=42): "
                    f"[{_format_number(replay.get('replay_ci_low'))}, "
                    f"{_format_number(replay.get('replay_ci_high'))}] · "
                    f"completed: {replay.get('replay_completed', False)}"
                )
            else:
                col.metric("Replay events", replay.get("replay_events", "unknown"))
                col.metric(
                    "Trading net PnL",
                    _format_usd(replay.get("trading_net_pnl_usd")),
                )
                col.metric(
                    "SGOV carry (separated)",
                    _format_usd(replay.get("sgov_carry_usd")),
                )
                col.metric("Sharpe (ann.)", _format_number(replay.get("sharpe_annualized")))
                col.caption(
                    "95% bootstrap CI: "
                    f"[{_format_number(replay.get('replay_ci_low'))}, "
                    f"{_format_number(replay.get('replay_ci_high'))}] · "
                    f"max DD {_format_pct(replay.get('max_drawdown'))} · "
                    f"slippage {_format_number(replay.get('mean_slippage_bps'))} bps"
                )
            if replay.get("reproducibility_sha256"):
                col.code(str(replay["reproducibility_sha256"]), language="text")

    # ------------------------------------------------------------------
    # Tab 5 — Safety & Ledgers
    # ------------------------------------------------------------------
    with tab5:
        st.subheader("Safety, Dual-Latch & Ledger Audit")
        st.markdown("Dual-Latch Wave 7B live-arm verification (must stay DISARMED)")
        arm_rows = [
            {
                "engine": str(a.engine_id),
                "venue": str(a.venue),
                "status": "ARMED" if a.armed else "DISARMED",
                "reasons": "; ".join(a.reasons),
            }
            for a in snapshot.live_arms
        ]
        st.dataframe(arm_rows, use_container_width=True, hide_index=True)
        if any(a.armed for a in snapshot.live_arms):
            st.error("A live arm reports ARMED — investigate immediately.")
        else:
            st.success("All 5 engines are DISARMED (Wave 7 paper safety).")

        st.markdown("Read-only tournament ledger health")
        st.code(snapshot.scorecard_sha256 or "unknown", language="text")
        ledger_rows = []
        for ledger in snapshot.ledgers:
            counts = dict(getattr(ledger, "table_counts", {}) or {})
            ledger_rows.append(
                {
                    "ledger": str(getattr(ledger, "key", "")),
                    "status": str(getattr(ledger, "status", "")),
                    "present": bool(getattr(ledger, "present", False)),
                    "tables": str(counts)[:200],
                    "error": str(getattr(ledger, "error", "") or ""),
                }
            )
        if ledger_rows:
            st.dataframe(ledger_rows, use_container_width=True, hide_index=True)
        else:
            st.info("No ledgers discovered.")

        st.markdown("Systemd service status (read-only)")
        if snapshot.systemd_statuses:
            systemd_rows = [
                {"unit": unit, "status": status}
                for unit, status in dict(snapshot.systemd_statuses).items()
            ]
            st.dataframe(systemd_rows, use_container_width=True, hide_index=True)
        else:
            st.info(
                "Systemd checks are disabled — enable “Check systemd” in the "
                "sidebar for a bounded is-active probe."
            )

    st.divider()
    st.caption(
        "V16 command center is strictly read-only. It never writes state, "
        "never routes orders, and never fabricates missing evidence."
    )


if __name__ == "__main__":
    render()
