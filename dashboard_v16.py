"""Read-only Streamlit V16 command center for financeBot.

Run:
    streamlit run dashboard_v16.py

Rebuilt from 3,437 LOC -> ~160 LOC:
  - 913-line retro CSS moved to static/dashboard_v16.css.
  - All data loading & operational alerts delegated to src/dashboard_v16_data.py.
  - Strictly read-only: never submits orders, never writes state files.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from src.dashboard_v16_data import load_dashboard_snapshot

_REPO_ROOT = Path(__file__).resolve().parent


def _css_block() -> str:
    css_path = _REPO_ROOT / "static" / "dashboard_v16.css"
    if not css_path.exists():
        return ""
    return "<style>\n" + css_path.read_text(encoding="utf-8") + "\n</style>"


def _render_overview(st: Any, snap: dict[str, Any]) -> None:
    alerts = snap.get("alerts") or []
    if alerts:
        for alert in alerts:
            if alert.get("severity") == "critical":
                st.error(f"[{alert.get('code')}] {alert.get('title')}")
            else:
                st.warning(f"[{alert.get('code')}] {alert.get('title')}")
    else:
        st.success("All monitored systems and live news feeds are healthy.")

    c1, c2, c3, c4 = st.columns(4)
    risk = snap.get("risk_state") or {}
    c1.metric("Risk State", str(risk.get("state", "UNKNOWN")))
    c2.metric("Open Positions", str(len(snap.get("positions") or [])))
    s2 = snap.get("llm_s2") or {}
    c3.metric("S2 LLM Spend Today", f"${float(s2.get('spent_usd') or 0.0):.4f}")
    news = snap.get("news_health") or {}
    c4.metric("Live News", "HEALTHY" if news.get("healthy") else "STALE/UNHEALTHY")

    st.subheader("Systemd Services")
    svc_rows = [{"unit": k, "state": v} for k, v in (snap.get("systemd") or {}).items()]
    st.dataframe(svc_rows, use_container_width=True, hide_index=True)


def _render_portfolio(st: Any, snap: dict[str, Any]) -> None:
    st.subheader("Open FIFO Positions")
    positions = snap.get("positions") or []
    if positions:
        st.dataframe(positions, use_container_width=True, hide_index=True)
    else:
        st.info("No open FIFO positions.")

    st.subheader("Recent Trades")
    trades = snap.get("recent_trades") or []
    if trades:
        st.dataframe(trades, use_container_width=True, hide_index=True)
    else:
        st.info("No trades logged yet.")


def _render_venues(st: Any, snap: dict[str, Any]) -> None:
    st.subheader("Multi-Venue Paper Runner")
    vs = snap.get("venues_state") or {}
    c1, c2, c3 = st.columns(3)
    c1.metric("Cycles", str(vs.get("cycles", 0)))
    c2.metric("PM Positions Opened", str((vs.get("pm") or {}).get("positions_opened", 0)))
    c3.metric("HL Carry Entries", str((vs.get("hl") or {}).get("carry_entries", 0)))
    if vs:
        st.json(vs)
    st.subheader("Tournament Scorecard")
    sc = snap.get("scorecard") or {}
    if sc:
        st.json(sc)
    else:
        st.info("No tournament scorecard found.")


def _render_intel(st: Any, snap: dict[str, Any]) -> None:
    st.subheader("Intel Store & News Health")
    st.json({"intel_store": snap.get("intel_health"), "news_health": snap.get("news_health")})
    st.subheader("Latest Headlines")
    headlines = snap.get("headlines") or []
    if headlines:
        st.dataframe(
            [
                {
                    "available_at": h.get("available_at", ""),
                    "source": h.get("source", ""),
                    "title": h.get("title", ""),
                }
                for h in headlines
            ],
            use_container_width=True,
            hide_index=True,
        )
    else:
        st.info("No headlines captured yet.")


def render() -> None:
    import streamlit as st

    st.set_page_config(
        page_title="financeBot V16 // Command Center",
        page_icon="📊",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    css = _css_block()
    if css:
        st.markdown(css, unsafe_allow_html=True)

    st.title("financeBot V16 // Command Center (Read-Only)")
    snap = load_dashboard_snapshot(_REPO_ROOT)
    st.caption(f"Snapshot generated at {snap['generated_at']}")

    tab_overview, tab_portfolio, tab_venues, tab_intel = st.tabs(
        ["Overview & Health", "Portfolio & Trades", "Multi-Venue Paper", "Intel & News"]
    )
    with tab_overview:
        _render_overview(st, snap)
    with tab_portfolio:
        _render_portfolio(st, snap)
    with tab_venues:
        _render_venues(st, snap)
    with tab_intel:
        _render_intel(st, snap)


if __name__ == "__main__":
    render()
