"""
Decoupled, READ-ONLY Streamlit dashboard.

The headline account view reads the broker-activity SQLite ledger through
``src.account_dashboard``; this process never calls Alpaca, writes state, or
routes orders. Legacy CSV/FIFO files are shown only inside a clearly labeled
estimates section. Run it separately:

    streamlit run dashboard.py

Heavy UI imports (streamlit, plotly) are done lazily inside render() so the data
helpers here remain importable in tests without those packages installed.

Pages / sections (top to bottom):
  1. Broker Accounting Ledger -- scope, snapshot age, cash, book cost basis,
     fees, and reconciliation status from the read-only ledger
  2. Ledger Positions -- broker-activity quantities and book cost basis
  3. FinRobot Daily Sentiment summary
  4. Legacy CSV/FIFO Estimates -- explicitly labeled, non-headline fallback
"""

from __future__ import annotations

import config
import pandas as pd
from src.account_dashboard import (
    account_label,
    age_label,
    format_money,
    format_ratio,
    load_account_snapshot,
    verified_performance,
)
from src.analytics import (
    compute_metrics,
    equity_curve,
    load_inventory,
    load_trades,
    open_inventory_summary,
    realized_pnl_breakdown,
)
from src.sentiment import load_sentiment


def _latest_price_lookup(ticker: str) -> float | None:
    """
    Best-effort current price for unrealized PnL.

    Legacy estimates only. Tries the latest Alpaca bar; on ANY failure (no
    creds, network, rate limit) returns None so the caller keeps PnL unknown
    instead of showing a fake zero.
    """
    try:
        from src.data import fetch_bars

        # Inventory is keyed by the traded symbol; crypto keeps its "BTC/USD" form.
        bars = fetch_bars(ticker, lookback_days=2)
        if bars is None or bars.empty:
            return None
        return float(bars["close"].iloc[-1])
    except Exception:  # noqa: BLE001 -- price feed is optional, never fatal
        return None


def render() -> None:
    """Render the full dashboard. Imports UI libs lazily."""
    import plotly.graph_objects as go
    import streamlit as st

    st.set_page_config(page_title="financeBot Dashboard", layout="wide")
    st.title("financeBot -- Hybrid Strategy Monitor")
    st.caption("Read-only viewer. Does not interact with the live execution loop.")

    st.header("Broker Accounting Ledger")
    st.caption(
        "Read-only SQLite projection. Cash and quantities are broker-activity "
        "truth only when reconciliation is clean."
    )
    snapshot = load_account_snapshot()
    if not snapshot.available:
        st.error(f"Account snapshot unavailable: {snapshot.reason}")
    else:
        acol1, acol2, acol3, acol4 = st.columns(4)
        acol1.metric("Account Scope", account_label(snapshot))
        acol2.metric("Cash", format_money(snapshot.cash))
        acol3.metric("Current Equity", "unavailable (no broker mark)")
        acol4.metric("Snapshot Age", age_label(snapshot.snapshot_age_seconds))

        rcol1, rcol2, rcol3 = st.columns(3)
        rcol1.metric(
            "Reconciliation",
            "verified"
            if snapshot.reconciliation_ok is True
            else ("not verified" if snapshot.reconciliation_ok is False else "unavailable"),
        )
        rcol2.metric("Fees Paid", format_money(snapshot.fees_paid))
        rcol3.metric(
            "Unreconciled Activities",
            "unavailable" if snapshot.unreconciled_count is None else snapshot.unreconciled_count,
        )
        st.caption(
            "Book cost basis: "
            + format_money(snapshot.book_cost_basis)
            + ". This is not current market equity."
        )
        if snapshot.reconciliation_ok is not True:
            st.warning("Broker reconciliation is unavailable or not clean.")
        if snapshot.reconciliation_issues:
            st.warning("Reconciliation issues: " + "; ".join(snapshot.reconciliation_issues))

        performance = verified_performance(snapshot)
        st.subheader("Validated Equity Performance")
        if performance.available:
            pcol1, pcol2, pcol3 = st.columns(3)
            pcol1.metric("Total Return", format_ratio(performance.total_return, percent=True))
            pcol2.metric("Max Drawdown", format_ratio(performance.max_drawdown, percent=True))
            pcol3.metric("Sharpe", format_ratio(performance.sharpe))
            st.caption(
                f"{performance.observations} fixed-cadence, cash-flow-adjusted "
                "observations; annualization follows the ledger cadence."
            )
        else:
            st.info(f"Performance unavailable: {performance.reason}")

        st.subheader("Ledger Positions")
        if snapshot.positions.empty:
            st.info("The reconciled ledger reports no open positions.")
        else:
            st.dataframe(snapshot.positions, use_container_width=True)

    st.divider()

    # -- FinRobot Daily Sentiment summary -----------------------------------
    st.header("FinRobot Daily Sentiment")
    report = load_sentiment(config.DAILY_SENTIMENT_PATH)
    if not report:
        st.warning("No daily sentiment report found.")
    else:
        for symbol, entry in report.items():
            if isinstance(entry, dict):
                score = entry.get("score")
                summary = entry.get("summary", "")
            else:
                score, summary = entry, ""
            passed = score is not None and float(score) >= config.SENTIMENT_MIN_SCORE
            badge = "PASS" if passed else "BLOCK"
            st.write(f"**{symbol}** -- score {score} [{badge}]")
            if summary:
                st.caption(summary)

    st.divider()

    # -- Legacy CSV/FIFO estimates (never headline truth) -------------------
    st.header("Legacy CSV/FIFO Estimates")
    st.warning(
        "These files are not broker truth. They can lag fills, omit fees, or "
        "contain stale prices; use them for debugging only."
    )
    trades = load_trades(config.TRADES_LOG_PATH)
    metrics = compute_metrics(trades)
    col1, col2, col3, col4 = st.columns(4)
    col1.metric("Estimated Trades", metrics["total_trades"])
    col2.metric("Estimated Win Rate", f"{metrics['win_rate'] * 100:.1f}%")
    col3.metric("Estimated Realized PnL", f"{metrics['total_pnl']:.2f}")
    col4.metric("Estimated Max Drawdown", f"{metrics['max_drawdown']:.2f}")

    st.subheader("Legacy FIFO Positions")
    inventory = load_inventory(config.INVENTORY_STATE_PATH)
    price_marks = {
        ticker: _latest_price_lookup(ticker) for ticker in inventory.positions()
    }
    positions = open_inventory_summary(inventory, price_lookup=price_marks.get)
    unavailable_tickers = {
        ticker for ticker, price in price_marks.items() if price is None
    }
    if unavailable_tickers:
        unknown = positions["ticker"].isin(unavailable_tickers)
        positions.loc[unknown, ["last_price", "unrealized_pnl"]] = pd.NA
    if positions.empty:
        st.info("No open positions. Inventory is flat.")
    else:
        hedge_count = int((positions["position_type"] == "Hedge").sum())
        direct_count = int((positions["position_type"] == "Direct Hold").sum())

        mcol1, mcol2 = st.columns(2)
        mcol1.metric("Legacy Direct Holds", direct_count)
        mcol2.metric("Legacy Hedges", hedge_count)
        if unavailable_tickers:
            st.warning("Unrealized PnL is unavailable for at least one position (no price mark).")

        # Prefix the type with a badge glyph so it is scannable at a glance.
        display = positions.copy()
        badges = {"Hedge": "🛡️ Hedge", "Direct Hold": "📈 Direct Hold"}
        display["position_type"] = display["position_type"].map(
            lambda t: badges.get(t, t)
        )
        st.dataframe(
            display.rename(
                columns={
                    "ticker": "Ticker",
                    "position_type": "Type",
                    "open_qty": "Open Inventory",
                    "avg_price": "Avg Entry Price",
                    "last_price": "Last Price",
                    "unrealized_pnl": "Unrealized PnL",
                }
            ),
            use_container_width=True,
        )

    st.divider()

    # -- Legacy realized PnL / past trades ----------------------------------
    st.header("Legacy Realized PnL / Past Trades")

    st.subheader("Cumulative Realized PnL")
    curve = equity_curve(trades)
    if curve.empty:
        st.info("No trades logged yet. The equity curve will appear here.")
    else:
        fig = go.Figure()
        fig.add_trace(
            go.Scatter(
                x=curve["timestamp"],
                y=curve["cumulative_pnl"],
                mode="lines+markers",
                name="Cumulative PnL",
            )
        )
        fig.update_layout(xaxis_title="Time", yaxis_title="Cumulative Realized PnL")
        st.plotly_chart(fig, use_container_width=True)

    st.subheader("Hedge vs Direct Performance")
    breakdown = realized_pnl_breakdown(trades)
    if breakdown.empty:
        st.info("No realized PnL yet to break down.")
    else:
        by_type = {row["position_type"]: row for _, row in breakdown.iterrows()}
        direct = by_type.get("Direct Hold")
        hedge = by_type.get("Hedge")

        bcol1, bcol2 = st.columns(2)
        bcol1.metric(
            "📈 Direct Realized PnL",
            f"{(direct['realized_pnl'] if direct is not None else 0.0):.2f}",
            help="Realized PnL from primary target assets.",
        )
        bcol2.metric(
            "🛡️ Hedge Realized PnL",
            f"{(hedge['realized_pnl'] if hedge is not None else 0.0):.2f}",
            help="Realized PnL from Active Pivot inverse-ETF hedges.",
        )

        st.dataframe(
            breakdown.rename(
                columns={
                    "position_type": "Type",
                    "realized_pnl": "Realized PnL",
                    "trades": "Trades",
                    "wins": "Wins",
                    "win_rate": "Win Rate",
                }
            ),
            use_container_width=True,
        )

    st.subheader("Legacy Recent Executions")
    if trades.empty:
        st.info("trades_log.csv is empty.")
    else:
        st.dataframe(trades.tail(25), use_container_width=True)


if __name__ == "__main__":
    render()
