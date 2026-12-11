"""financeBot Apex Command Center — 60fps Interactive Read-Only Trading Desk.

Rethought from 5,609 LOC (original V16) -> 1,292 LOC -> ~580 LOC total
(deleted static/dashboard_v16.css completely, zero sluggish Streamlit reruns).
Answers the 4 questions a trader needs in 3 seconds:
  1. Am I safe?        (Live trust ribbon + real systemd/watchdog/risk pulse)
  2. How am I doing?   (Live equity, MTM PnL, drawdown, interactive curve)
  3. What is it doing? (ApexStack v1 targets vs actual holdings + 3 live engines)
  4. Can I verify it?  (Instant 60fps tabs: Positions, Venues & Budget, Intel)
"""

from __future__ import annotations

import json
from pathlib import Path

from src.dashboard_v16_data import load_dashboard_snapshot

_REPO_ROOT = Path(__file__).resolve().parent


def build_command_center_html(snap: dict) -> str:
    """Render a self-contained, zero-CDN, 60fps interactive HTML5/SVG command center."""
    data_json = json.dumps(snap, allow_nan=False).replace("</", "<\\/")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<style>
  :root {{
    --bg: #070a10; --panel: #0e131d; --panel2: #131a27; --border: rgba(148,163,184,.14);
    --text: #f1f5f9; --muted: #8b9bb4; --green: #10b981; --green-bg: rgba(16,185,129,.12);
    --amber: #f59e0b; --amber-bg: rgba(245,158,11,.13); --red: #ef4444; --red-bg: rgba(239,68,68,.13);
    --cyan: #38bdf8; --violet: #8b5cf6; --mono: ui-monospace, 'SFMono-Regular', Menlo, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', sans-serif;
  }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ background: radial-gradient(1200px 600px at 15% -10%, rgba(56,189,248,.07), transparent 60%),
          radial-gradient(900px 500px at 85% 0%, rgba(16,185,129,.06), transparent 55%), var(--bg);
         color: var(--text); font-family: var(--sans); font-size: 13px; line-height: 1.45; padding: 14px 18px 24px; }}
  .mono {{ font-family: var(--mono); font-variant-numeric: tabular-nums; }}
  .ribbon {{ display:flex; align-items:center; justify-content:space-between; gap:12px; padding:10px 16px;
    background: linear-gradient(180deg, rgba(19,26,39,.95), rgba(14,19,29,.95));
    border:1px solid var(--border); border-radius:12px; margin-bottom:14px; flex-wrap:wrap; }}
  .brand {{ display:flex; align-items:center; gap:10px; font-weight:700; letter-spacing:.03em; font-size:14px; }}
  .brand span.sub {{ color:var(--muted); font-weight:500; font-size:11px; text-transform:uppercase; letter-spacing:.08em; }}
  .pill {{ display:inline-flex; align-items:center; gap:7px; padding:5px 11px; border-radius:999px;
    font-size:11px; font-weight:600; letter-spacing:.04em; border:1px solid transparent; }}
  .pill.ok {{ background:var(--green-bg); color:#34d399; border-color:rgba(16,185,129,.35); }}
  .pill.warn {{ background:var(--amber-bg); color:#fbbf24; border-color:rgba(245,158,11,.35); }}
  .pill.bad {{ background:var(--red-bg); color:#f87171; border-color:rgba(239,68,68,.4); }}
  .pill.info {{ background:rgba(56,189,248,.1); color:#7dd3fc; border-color:rgba(56,189,248,.28); }}
  .dot {{ width:7px; height:7px; border-radius:50%; background:currentColor; box-shadow:0 0 8px currentColor; animation:pulse 2s infinite; }}
  @keyframes pulse {{ 0%,100% {{ opacity:1; transform:scale(1); }} 50% {{ opacity:.45; transform:scale(.85); }} }}
  .ribbon-right {{ display:flex; align-items:center; gap:8px; flex-wrap:wrap; }}
  .kbd-hint {{ color:var(--muted); font-size:11px; }}
  kbd {{ background:#1b2436; border:1px solid var(--border); border-radius:4px; padding:1px 5px; font-family:var(--mono); font-size:10px; color:var(--text); }}
  .alerts {{ display:flex; flex-direction:column; gap:6px; margin-bottom:12px; }}
  .alert-row {{ padding:8px 12px; border-radius:8px; font-size:12px; display:flex; align-items:center; gap:8px; }}
  .alert-row.critical {{ background:var(--red-bg); border:1px solid rgba(239,68,68,.4); color:#fca5a5; }}
  .alert-row.warn {{ background:var(--amber-bg); border:1px solid rgba(245,158,11,.4); color:#fde68a; }}
  .hero {{ display:grid; grid-template-columns: 1.62fr 1fr; gap:14px; margin-bottom:14px; }}
  @media (max-width: 1020px) {{ .hero {{ grid-template-columns:1fr; }} }}
  .card {{ background:var(--panel); border:1px solid var(--border); border-radius:12px; padding:15px 16px; position:relative; }}
  .card-hd {{ display:flex; align-items:center; justify-content:space-between; gap:8px; margin-bottom:10px; }}
  .label {{ color:var(--muted); font-size:10.5px; text-transform:uppercase; letter-spacing:.09em; font-weight:600; }}
  .eq-row {{ display:flex; align-items:baseline; gap:14px; flex-wrap:wrap; margin-bottom:8px; }}
  .eq-num {{ font-size:34px; font-weight:700; letter-spacing:-.02em; }}
  .delta {{ font-size:14px; font-weight:600; padding:3px 9px; border-radius:6px; }}
  .delta.pos {{ color:#34d399; background:var(--green-bg); }}
  .delta.neg {{ color:#f87171; background:var(--red-bg); }}
  .mini-stats {{ display:grid; grid-template-columns:repeat(4,1fr); gap:8px; margin-bottom:12px; }}
  .ms {{ background:var(--panel2); border:1px solid var(--border); border-radius:8px; padding:7px 10px; }}
  .ms .v {{ font-size:14px; font-weight:600; margin-top:2px; }}
  .seg {{ display:inline-flex; background:#0a0e16; border:1px solid var(--border); border-radius:7px; padding:2px; gap:2px; }}
  .seg button {{ background:transparent; border:none; color:var(--muted); font-size:11px; font-weight:600;
    padding:4px 9px; border-radius:5px; cursor:pointer; transition:.15s; }}
  .seg button.active {{ background:#1d283d; color:var(--text); }}
  .chart-wrap {{ position:relative; height:158px; width:100%; background:#090d14; border:1px solid var(--border); border-radius:9px; overflow:hidden; margin-bottom:12px; }}
  .chart-tip {{ position:absolute; pointer-events:none; background:rgba(10,14,22,.94); border:1px solid rgba(56,189,248,.45);
    border-radius:7px; padding:5px 9px; font-size:11px; display:none; z-index:5; white-space:nowrap; }}
  .alloc-box {{ background:var(--panel2); border:1px solid var(--border); border-radius:9px; padding:10px 12px; }}
  .bar-row {{ display:flex; align-items:center; gap:10px; margin-top:6px; }}
  .bar-lbl {{ width:104px; font-size:11px; color:var(--muted); font-weight:600; flex-shrink:0; }}
  .bar-track {{ flex:1; height:16px; background:#090d14; border-radius:5px; overflow:hidden; display:flex; }}
  .bar-seg {{ height:100%; transition:width .3s ease; position:relative; cursor:pointer; }}
  .bar-seg:hover {{ filter:brightness(1.22); }}
  .legend {{ display:flex; flex-wrap:wrap; gap:10px; margin-top:8px; font-size:11px; color:var(--muted); }}
  .legend i {{ display:inline-block; width:8px; height:8px; border-radius:2px; margin-right:4px; vertical-align:middle; }}
  .engines {{ display:flex; flex-direction:column; gap:9px; }}
  .eng {{ background:var(--panel2); border:1px solid var(--border); border-radius:10px; padding:11px 13px; cursor:pointer; transition:.15s; }}
  .eng:hover, .eng.sel {{ border-color:rgba(56,189,248,.55); background:#162033; }}
  .eng-top {{ display:flex; align-items:center; justify-content:space-between; margin-bottom:5px; }}
  .eng-title {{ font-weight:700; font-size:12.5px; display:flex; align-items:center; gap:7px; }}
  .tag {{ font-size:10px; font-weight:700; padding:2px 6px; border-radius:4px; text-transform:uppercase; letter-spacing:.05em; }}
  .tag.on {{ background:var(--green-bg); color:#34d399; }}
  .tag.off {{ background:rgba(148,163,184,.12); color:var(--muted); }}
  .tag.cyan {{ background:rgba(56,189,248,.14); color:#7dd3fc; }}
  .chips {{ display:flex; flex-wrap:wrap; gap:5px; margin-top:6px; }}
  .chip {{ font-family:var(--mono); font-size:10.5px; padding:2px 7px; border-radius:5px; background:#0b1019; border:1px solid var(--border); }}
  .chip.hot {{ border-color:rgba(16,185,129,.45); color:#6ee7b7; background:rgba(16,185,129,.08); }}
  .chip.sig {{ border-color:rgba(56,189,248,.5); color:#7dd3fc; background:rgba(56,189,248,.1); }}
  .drawer {{ margin-top:8px; padding-top:8px; border-top:1px dashed var(--border); font-size:11.5px; color:#cbd5e1; display:none; }}
  .eng.sel .drawer {{ display:block; }}
  .tabs {{ display:flex; align-items:center; justify-content:space-between; gap:10px; margin-bottom:10px; flex-wrap:wrap; }}
  .tab-btns {{ display:flex; gap:6px; }}
  .tab-btn {{ background:var(--panel); border:1px solid var(--border); color:var(--muted); padding:7px 14px;
    border-radius:8px; font-size:12px; font-weight:600; cursor:pointer; transition:.15s; }}
  .tab-btn.active {{ background:linear-gradient(180deg,#1a263b,#141d2e); color:var(--text); border-color:rgba(56,189,248,.5); }}
  .tab-pane {{ display:none; }}
  .tab-pane.active {{ display:block; }}
  .grid2 {{ display:grid; grid-template-columns: 1.35fr 1fr; gap:14px; }}
  .grid3 {{ display:grid; grid-template-columns: repeat(3,1fr); gap:12px; }}
  @media (max-width: 960px) {{ .grid2,.grid3 {{ grid-template-columns:1fr; }} }}
  table {{ width:100%; border-collapse:collapse; font-size:12px; }}
  th {{ text-align:left; color:var(--muted); font-size:10.5px; text-transform:uppercase; letter-spacing:.07em;
    padding:7px 8px; border-bottom:1px solid var(--border); cursor:pointer; user-select:none; }}
  td {{ padding:7px 8px; border-bottom:1px solid rgba(148,163,184,.07); }}
  tr:hover td {{ background:rgba(56,189,248,.04); }}
  .num {{ text-align:right; font-family:var(--mono); }}
  .toggle {{ display:inline-flex; align-items:center; gap:6px; font-size:11.5px; color:var(--muted); cursor:pointer; }}
  .toggle input {{ accent-color:var(--cyan); cursor:pointer; }}
  .pnl-row {{ display:flex; align-items:center; gap:8px; margin:5px 0; font-size:11.5px; }}
  .pnl-sym {{ width:64px; font-family:var(--mono); font-weight:600; }}
  .pnl-bar-wrap {{ flex:1; height:10px; background:#090d14; border-radius:4px; overflow:hidden; }}
  .pnl-bar {{ height:100%; border-radius:4px; }}
  .gauge {{ height:10px; background:#090d14; border-radius:99px; overflow:hidden; margin:8px 0 6px; border:1px solid var(--border); }}
  .gauge-fill {{ height:100%; border-radius:99px; background:linear-gradient(90deg,var(--green),var(--cyan)); }}
  .unit-grid {{ display:grid; grid-template-columns:repeat(3,1fr); gap:8px; margin-bottom:12px; }}
  .unit {{ background:var(--panel2); border:1px solid var(--border); border-radius:8px; padding:8px 10px; display:flex; justify-content:space-between; align-items:center; }}
  .search {{ background:#090d14; border:1px solid var(--border); color:var(--text); border-radius:7px; padding:6px 10px; font-size:12px; width:240px; outline:none; }}
  .search:focus {{ border-color:var(--cyan); }}
  .news-list {{ max-height:270px; overflow-y:auto; display:flex; flex-direction:column; gap:6px; }}
  .news-item {{ background:var(--panel2); border:1px solid var(--border); border-radius:8px; padding:8px 11px; display:flex; justify-content:space-between; gap:10px; align-items:flex-start; }}
  .news-item a {{ color:var(--text); text-decoration:none; font-weight:500; }}
  .news-item a:hover {{ color:var(--cyan); }}
</style>
</head>
<body>
<div id="app"></div>
<script>
const S = {data_json};
const fmtUSD = (v, sign=false) => {{
  const n = Number(v || 0);
  const s = (sign && n > 0 ? '+' : '') + (n < 0 ? '-' : '') + '$' + Math.abs(n).toLocaleString('en-US', {{minimumFractionDigits:2, maximumFractionDigits:2}});
  return s;
}};
const fmtPct = (v, d=2, sign=false) => {{
  const n = Number(v || 0);
  return (sign && n > 0 ? '+' : '') + n.toFixed(d) + '%';
}};
const esc = s => String(s ?? '').replace(/[&<>"']/g, m => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[m]));

let state = {{ chartMode: 'equity', tab: 'positions', hideDust: true, sortKey: 'cost_basis_usd', sortDir: -1, selEngine: 'e1', newsQ: '', newsSrc: 'ALL' }};

function marketCountdown() {{
  const now = new Date();
  const parts = new Intl.DateTimeFormat('en-US', {{timeZone:'America/New_York', hour12:false, weekday:'short', hour:'2-digit', minute:'2-digit', second:'2-digit'}}).formatToParts(now);
  const g = t => parts.find(p => p.type === t)?.value || '';
  const wd = g('weekday'), h = +g('hour'), m = +g('minute'), sec = +g('second');
  const mins = h * 60 + m + sec / 60;
  const openM = 9 * 60 + 30, closeM = 16 * 60;
  const isWknd = wd === 'Sat' || wd === 'Sun';
  const pad = n => String(Math.floor(n)).padStart(2, '0');
  if (!isWknd && mins >= openM && mins < closeM) {{
    const rem = (closeM - mins) * 60;
    return {{ cls: 'ok', text: `NYSE OPEN · CLOSES IN ${{pad(rem/3600)}}:${{pad((rem%3600)/60)}}:${{pad(rem%60)}}` }};
  }}
  if (!isWknd && mins < openM) {{
    const rem = (openM - mins) * 60;
    return {{ cls: 'info', text: `PRE-MARKET · OPENS IN ${{pad(rem/3600)}}:${{pad((rem%3600)/60)}}:${{pad(rem%60)}}` }};
  }}
  return {{ cls: 'warn', text: `NYSE CLOSED · ${{wd}} ${{pad(h)}}:${{pad(m)}} ET` }};
}}

function renderChart() {{
  const wrap = document.getElementById('chart-wrap');
  if (!wrap) return;
  const pts = S.equity_curve || [];
  if (pts.length < 2) {{ wrap.innerHTML = '<div style="padding:55px;text-align:center;color:var(--muted)">Awaiting equity curve samples...</div>'; return; }}
  let peak = S.account.opening || pts[0].equity;
  const vals = pts.map(p => {{
    if (p.equity > peak) peak = p.equity;
    return state.chartMode === 'equity' ? p.equity : 100 * (p.equity - peak) / peak;
  }});
  const W = 760, H = 156, P = 14;
  const minV = Math.min(...vals), maxV = Math.max(...vals);
  const span = Math.max(1e-6, maxV - minV);
  const xy = vals.map((v, i) => [P + (i / (vals.length - 1)) * (W - 2*P), H - P - ((v - minV) / span) * (H - 2*P)]);
  const line = xy.map((p, i) => (i ? 'L' : 'M') + p[0].toFixed(1) + ',' + p[1].toFixed(1)).join(' ');
  const area = line + ` L${{xy[xy.length-1][0].toFixed(1)}},${{H-P}} L${{xy[0][0].toFixed(1)}},${{H-P}} Z`;
  const stroke = state.chartMode === 'dd' ? '#f59e0b' : (vals[vals.length-1] >= vals[0] ? '#10b981' : '#38bdf8');
  const gradId = 'g_' + state.chartMode;
  wrap.innerHTML = `
    <svg id="eq-svg" viewBox="0 0 ${{W}} ${{H}}" preserveAspectRatio="none" style="width:100%;height:100%;display:block">
      <defs><linearGradient id="${{gradId}}" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="${{stroke}}" stop-opacity="0.30"/>
        <stop offset="100%" stop-color="${{stroke}}" stop-opacity="0.01"/>
      </linearGradient></defs>
      <line x1="${{P}}" y1="${{H/2}}" x2="${{W-P}}" y2="${{H/2}}" stroke="rgba(148,163,184,.1)" stroke-dasharray="3,4"/>
      <path d="${{area}}" fill="url(#${{gradId}})"/>
      <path d="${{line}}" fill="none" stroke="${{stroke}}" stroke-width="2.2" stroke-linejoin="round"/>
      <line id="xhair" x1="0" y1="${{P}}" x2="0" y2="${{H-P}}" stroke="rgba(241,245,249,.35)" stroke-dasharray="3,3" style="display:none"/>
      <circle id="xdot" cx="0" cy="0" r="4.2" fill="${{stroke}}" stroke="#070a10" stroke-width="2" style="display:none"/>
    </svg>
    <div id="chart-tip" class="chart-tip mono"></div>
    <div style="position:absolute;top:6px;left:10px;font-size:10px;color:var(--muted)" class="mono">High: ${{state.chartMode==='equity'?fmtUSD(maxV):fmtPct(maxV,2)}} · Low: ${{state.chartMode==='equity'?fmtUSD(minV):fmtPct(minV,2)}}</div>`;
  const svg = document.getElementById('eq-svg'), tip = document.getElementById('chart-tip');
  const xh = document.getElementById('xhair'), xd = document.getElementById('xdot');
  svg.onmousemove = e => {{
    const r = svg.getBoundingClientRect();
    const frac = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));
    const idx = Math.round(frac * (pts.length - 1));
    const [cx, cy] = xy[idx];
    xh.setAttribute('x1', cx); xh.setAttribute('x2', cx); xh.style.display = 'block';
    xd.setAttribute('cx', cx); xd.setAttribute('cy', cy); xd.style.display = 'block';
    const label = state.chartMode === 'equity' ? fmtUSD(vals[idx]) : fmtPct(vals[idx], 3);
    tip.innerHTML = `<div style="color:var(--muted)">${{esc(pts[idx].ts.slice(0,19).replace('T',' '))}} UTC</div><div style="font-weight:700;color:${{stroke}}">${{label}}</div>`;
    tip.style.display = 'block';
    tip.style.left = Math.min(r.width - 155, Math.max(8, e.clientX - r.left + 12)) + 'px';
    tip.style.top = '10px';
  }};
  svg.onmouseleave = () => {{ xh.style.display='none'; xd.style.display='none'; tip.style.display='none'; }};
}}

function render() {{
  const a = S.account, ap = S.apex, v = S.venues, clk = marketCountdown();
  const vCls = S.verdict === 'NOMINAL' ? 'ok' : (S.verdict === 'DEGRADED' ? 'warn' : 'bad');
  const vTxt = S.verdict === 'NOMINAL' ? 'ALL SYSTEMS NOMINAL' : `${{S.alerts.length}} ACTION REQUIRED`;

  // Target vs Actual allocation segments
  const palette = {{ XLF:'#38bdf8', IEF:'#8b5cf6', XLE:'#f59e0b', SPY:'#22c55e', QQQ:'#ec4899', GLD:'#eab308', SGOV:'#10b981', CASH:'#475569', OTHER:'#64748b' }};
  const tgtSegs = Object.entries(ap.blended_targets || {{}}).filter(([,w]) => w > 0.005).map(([k,w]) => ({{k, pct: w*100, c: palette[k] || '#38bdf8'}}));
  if ((ap.sgov_weight || 0) > 0.005) tgtSegs.push({{k:'SGOV', pct: ap.sgov_weight*100, c: palette.SGOV}});
  const actEq = Math.max(1, a.equity);
  const realPos = (S.positions || []).filter(p => !p.is_dust);
  const actSegs = realPos.slice(0,4).map(p => ({{k:p.symbol, pct: 100*p.cost_basis_usd/actEq, c: palette[p.symbol] || '#a78bfa'}}));
  if (a.cash_pct > 0.5) actSegs.push({{k:'CASH (0%)', pct: a.cash_pct, c: palette.CASH}});

  // Positions filtered + sorted
  const posRows = (S.positions || []).filter(p => !state.hideDust || !p.is_dust).slice().sort((x,y) => {{
    const k = state.sortKey;
    return (x[k] > y[k] ? 1 : x[k] < y[k] ? -1 : 0) * state.sortDir;
  }});
  const dustCount = (S.positions || []).filter(p => p.is_dust).length;

  // Top winners + losers realized PnL
  const pnlAll = S.pnl_by_symbol || [];
  const winners = pnlAll.slice(-5).reverse(), losers = pnlAll.slice(0,5);
  const maxAbsPnl = Math.max(1, ...[...winners, ...losers].map(x => Math.abs(x.pnl)));

  // Headlines filter
  const srcs = ['ALL', ...new Set((S.headlines || []).map(h => h.source))];
  const hFiltered = (S.headlines || []).filter(h =>
    (state.newsSrc === 'ALL' || h.source === state.newsSrc) &&
    (!state.newsQ || (h.title + ' ' + h.source).toLowerCase().includes(state.newsQ.toLowerCase()))
  );

  const e1Chips = Object.entries(ap.e1_weights || {{}}).map(([k,w]) => `<span class="chip ${{w>0?'hot':''}}">${{esc(k)}} ${{(w*100).toFixed(1)}}%</span>`).join('');
  const e2Chips = Object.entries(ap.mr_held_days || {{}}).map(([k,d]) => `<span class="chip ${{d>0?'sig':''}}">${{esc(k)}} ${{d>0?'DAY '+d+'/5':'WAIT'}}</span>`).join('');
  const e3Chips = Object.entries(v.hl.carry_active || {{}}).map(([k,on]) => `<span class="chip ${{on?'hot':''}}">${{esc(k)}} ${{on?'ACTIVE':'FLAT'}}</span>`).join('');

  document.getElementById('app').innerHTML = `
  <div class="ribbon">
    <div class="brand">
      <span style="color:var(--cyan)">◆</span> FINANCEBOT APEX <span class="sub">Live Quant Desk</span>
      <span class="pill ${{vCls}}"><span class="dot"></span>${{vTxt}}</span>
    </div>
    <div class="ribbon-right">
      <span id="mkt-clk" class="pill ${{clk.cls}} mono">${{clk.text}}</span>
      <span class="pill ${{S.risk_state==='NORMAL'?'ok':'bad'}} mono">RISK: ${{esc(S.risk_state)}}</span>
      <span class="pill info mono">DD: ${{fmtPct(a.dd_pct,2)}}</span>
      <span class="kbd-hint"><kbd>1</kbd> Desk <kbd>2</kbd> Venues <kbd>3</kbd> Intel</span>
    </div>
  </div>

  ${{S.alerts.length ? `<div class="alerts">${{S.alerts.map(al => `<div class="alert-row ${{esc(al.severity)}}"><strong>[${{esc(al.code)}}]</strong> ${{esc(al.title)}}</div>`).join('')}}</div>` : ''}}

  <div class="hero">
    <div class="card">
      <div class="card-hd">
        <span class="label">Capital & Performance · Paper Scoped Ledger</span>
        <div class="seg">
          <button class="${{state.chartMode==='equity'?'active':''}}" onclick="setChart('equity')">Equity</button>
          <button class="${{state.chartMode==='dd'?'active':''}}" onclick="setChart('dd')">Drawdown</button>
        </div>
      </div>
      <div class="eq-row">
        <div class="eq-num mono">${{fmtUSD(a.equity)}}</div>
        <div class="delta mono ${{a.mtm_pnl>=0?'pos':'neg'}}">${{fmtUSD(a.mtm_pnl, true)}} (${{fmtPct(a.mtm_pct,2,true)}})</div>
      </div>
      <div class="mini-stats">
        <div class="ms"><div class="label">Idle Cash</div><div class="v mono">${{fmtUSD(a.cash)}} <span style="color:var(--muted);font-size:11px">(${{a.cash_pct}}%)</span></div></div>
        <div class="ms"><div class="label">Realized PnL</div><div class="v mono" style="color:${{a.realized_pnl>=0?'#34d399':'#f87171'}}">${{fmtUSD(a.realized_pnl,true)}}</div></div>
        <div class="ms"><div class="label">Fees Paid</div><div class="v mono" style="color:#fbbf24">${{fmtUSD(a.fees_paid)}}</div></div>
        <div class="ms"><div class="label">SGOV Yield</div><div class="v mono" style="color:#34d399">${{fmtUSD(a.dividends,true)}}</div></div>
      </div>
      <div id="chart-wrap" class="chart-wrap"></div>
      <div class="alloc-box">
        <div class="label">ApexStack v1 Target vs Live Holdings (Next Rebalance @ Market Open)</div>
        <div class="bar-row"><div class="bar-lbl">TARGET (Apex)</div><div class="bar-track">${{tgtSegs.map(s=>`<div class="bar-seg" title="${{s.k}}: ${{s.pct.toFixed(1)}}%" style="width:${{s.pct}}%;background:${{s.c}}"></div>`).join('')}}</div></div>
        <div class="bar-row"><div class="bar-lbl">ACTUAL (Now)</div><div class="bar-track">${{actSegs.map(s=>`<div class="bar-seg" title="${{s.k}}: ${{s.pct.toFixed(1)}}%" style="width:${{s.pct}}%;background:${{s.c}}"></div>`).join('')}}</div></div>
        <div class="legend">${{tgtSegs.map(s=>`<span><i style="background:${{s.c}}"></i>${{esc(s.k)}} <b class="mono">${{s.pct.toFixed(1)}}%</b></span>`).join('')}} · <span><i style="background:#475569"></i>Uninvested Cash <b class="mono">${{a.cash_pct}}%</b></span></div>
      </div>
    </div>

    <div class="card">
      <div class="card-hd"><span class="label">3-Engine Orthogonal Alpha Matrix</span><span class="label mono">Click to inspect</span></div>
      <div class="engines">
        <div class="eng ${{state.selEngine==='e1'?'sel':''}}" onclick="selEng('e1')">
          <div class="eng-top"><div class="eng-title">Engine 1 · All-Weather RP Trend</div><span class="tag on">55% ALPACA</span></div>
          <div class="chips">${{e1Chips || '<span class="chip">Warming up</span>'}}</div>
          <div class="drawer">6 orthogonal macro pillars weighted by inverse 60d vol × Dual-SMA trend (100d/200d). Risk-off pillars flow strictly to <b>SGOV</b> — zero inverse ETFs. Last bar: <span class="mono">${{esc(ap.bar_date || '—')}}</span> · Rebal: <span class="mono">${{esc(ap.rebalance_date || '—')}}</span>.</div>
        </div>
        <div class="eng ${{state.selEngine==='e2'?'sel':''}}" onclick="selEng('e2')">
          <div class="eng-top"><div class="eng-title">Engine 2 · Index Liquidity MR</div><span class="tag cyan">45% ALPACA</span></div>
          <div class="chips">${{e2Chips || '<span class="chip">Standby</span>'}}</div>
          <div class="drawer">Harvests institutional panic pullbacks inside uptrends (<code>Close &gt; SMA200</code>, <code>IBS &lt; 0.18</code>, <code>RSI(2) &lt; 15</code>). Exits on <code>Close &gt; High[t-1]</code> or <code>IBS &gt; 0.75</code> or 5d max hold.</div>
        </div>
        <div class="eng ${{state.selEngine==='e3'?'sel':''}}" onclick="selEng('e3')">
          <div class="eng-top"><div class="eng-title">Engine 3 · HL Zero-Churn Carry</div><span class="tag ${{v.hl.errors===0?'on':'off'}}">35% MULTI-VENUE</span></div>
          <div class="chips">${{e3Chips || '<span class="chip">Syncing</span>'}}</div>
          <div class="drawer">Delta-neutral 1x Spot + 2x Isolated Short Perp with 168h-EMA hysteresis (<code>&gt; +6%</code> enter, <code>&lt; -2%</code> exit). Fixed per-coin slots eliminate churn. Live: <span class="mono">${{v.hl.carry_entries}} entries · ${{v.hl.snapshots.toLocaleString()}} snaps · ${{v.hl.errors}} errors</span>.</div>
        </div>
      </div>
    </div>
  </div>

  <div class="tabs">
    <div class="tab-btns">
      <button class="tab-btn ${{state.tab==='positions'?'active':''}}" onclick="setTab('positions')">1 · Portfolio & Realized PnL</button>
      <button class="tab-btn ${{state.tab==='venues'?'active':''}}" onclick="setTab('venues')">2 · Multi-Venue & LLM Budget</button>
      <button class="tab-btn ${{state.tab==='intel'?'active':''}}" onclick="setTab('intel')">3 · Intel Pulse & System Health</button>
    </div>
    <div class="label mono">Snapshot: ${{esc(S.generated_at.slice(0,19).replace('T',' '))}} UTC · Read-Only</div>
  </div>

  <div class="tab-pane ${{state.tab==='positions'?'active':''}}">
    <div class="grid2">
      <div class="card">
        <div class="card-hd">
          <span class="label">Open Positions (Real Scoped Ledger)</span>
          <label class="toggle"><input type="checkbox" ${{state.hideDust?'checked':''}} onchange="toggleDust(this.checked)"/> Hide dust &lt; $1 (${{dustCount}})</label>
        </div>
        <table>
          <thead><tr>
            <th onclick="sortPos('symbol')">Symbol</th><th>Side</th>
            <th class="num" onclick="sortPos('qty')">Qty</th>
            <th class="num" onclick="sortPos('avg_price')">Avg Cost</th>
            <th class="num" onclick="sortPos('cost_basis_usd')">Basis ($)</th>
            <th class="num">Apex Target</th>
          </tr></thead>
          <tbody>
            ${{posRows.length ? posRows.map(p => {{
              const tw = (ap.blended_targets || {{}})[p.symbol] || 0;
              return `<tr><td class="mono" style="font-weight:700">${{esc(p.symbol)}}</td>
                <td><span class="tag ${{p.side==='LONG'?'on':'off'}}">${{esc(p.side)}}</span></td>
                <td class="num">${{p.qty}}</td><td class="num">${{fmtUSD(p.avg_price)}}</td>
                <td class="num">${{fmtUSD(p.cost_basis_usd)}}</td>
                <td class="num" style="color:${{tw>0?'#34d399':'var(--muted)'}}">${{tw>0?fmtPct(tw*100,1):'EXIT → 0%'}}</td></tr>`;
            }}).join('') : '<tr><td colspan="6" style="color:var(--muted);padding:14px">No non-dust open positions.</td></tr>'}}
          </tbody>
        </table>
      </div>
      <div class="card">
        <div class="card-hd"><span class="label">Realized PnL Attribution (Top Winners & Losers)</span></div>
        ${{[...winners, ...losers].map(r => {{
          const pct = Math.min(100, 100 * Math.abs(r.pnl) / maxAbsPnl);
          const col = r.pnl >= 0 ? '#10b981' : '#ef4444';
          return `<div class="pnl-row"><span class="pnl-sym">${{esc(r.symbol)}}</span>
            <div class="pnl-bar-wrap"><div class="pnl-bar" style="width:${{pct}}%;background:${{col}}"></div></div>
            <span class="mono" style="width:76px;text-align:right;color:${{col}}">${{fmtUSD(r.pnl,true)}}</span></div>`;
        }}).join('')}}
      </div>
    </div>
  </div>

  <div class="tab-pane ${{state.tab==='venues'?'active':''}}">
    <div class="grid3">
      <div class="card">
        <div class="card-hd"><span class="label">Polymarket Paper Engine</span><span class="tag ${{v.pm.errors<=1?'on':'off'}}">LIVE</span></div>
        <div class="mini-stats" style="grid-template-columns:1fr 1fr;margin-bottom:0">
          <div class="ms"><div class="label">Positions Opened</div><div class="v mono" style="color:#34d399">${{v.pm.positions_opened}}</div></div>
          <div class="ms"><div class="label">Books Scanned</div><div class="v mono">${{v.pm.snapshots.toLocaleString()}}</div></div>
          <div class="ms"><div class="label">Blind Estimates</div><div class="v mono">${{v.pm.blind_estimates.toLocaleString()}}</div></div>
          <div class="ms"><div class="label">Resolved / Scored</div><div class="v mono">${{v.pm.resolved}}</div></div>
        </div>
      </div>
      <div class="card">
        <div class="card-hd"><span class="label">Hyperliquid Paper Engine</span><span class="tag ${{v.hl.errors===0?'on':'off'}}">${{v.hl.errors}} ERR</span></div>
        <div class="mini-stats" style="grid-template-columns:1fr 1fr;margin-bottom:8px">
          <div class="ms"><div class="label">Carry Entries</div><div class="v mono" style="color:#34d399">${{v.hl.carry_entries}}</div></div>
          <div class="ms"><div class="label">Snapshots</div><div class="v mono">${{v.hl.snapshots.toLocaleString()}}</div></div>
        </div>
        ${{v.hl.open_carry.map(c => `<div style="font-size:11.5px;display:flex;justify-content:space-between;padding:5px 0;border-top:1px solid var(--border)" class="mono">
          <span><b>${{esc(c.coin)}}</b> $${{c.notional}}</span><span style="color:#34d399">+${{c.funding_usd.toFixed(4)}} (${{c.hours}}h · ${{c.apr}}% APR)</span></div>`).join('')}}
      </div>
      <div class="card">
        <div class="card-hd"><span class="label">LLM Spend Guardrails (Today UTC)</span><span class="tag on">${{esc((S.llm_s2.mode||'normal').toUpperCase())}}</span></div>
        <div style="margin-bottom:10px">
          <div style="display:flex;justify-content:space-between;font-size:12px" class="mono"><span>System 2 (${{S.llm_s2.calls||0}} calls)</span><b>$${{Number(S.llm_s2.spent_usd||0).toFixed(4)}} / $${{Number(S.llm_s2.limit_usd||2).toFixed(2)}}</b></div>
          <div class="gauge"><div class="gauge-fill" style="width:${{Math.min(100,100*(S.llm_s2.spent_usd||0)/Math.max(0.01,S.llm_s2.limit_usd||2))}}%"></div></div>
          <div style="font-size:11px;color:var(--muted)" class="mono">In-flight reserved: $${{Number(S.llm_s2.reserved_usd||0).toFixed(4)}}</div>
        </div>
        <div>
          <div style="display:flex;justify-content:space-between;font-size:12px" class="mono"><span>System 1 (${{S.llm_s1.calls||0}} calls)</span><b>$${{Number(S.llm_s1.spent_usd||0).toFixed(4)}} / $${{Number(S.llm_s1.limit_usd||1).toFixed(2)}}</b></div>
          <div class="gauge"><div class="gauge-fill" style="width:${{Math.min(100,100*(S.llm_s1.spent_usd||0)/Math.max(0.01,S.llm_s1.limit_usd||1))}}%"></div></div>
        </div>
      </div>
    </div>
  </div>

  <div class="tab-pane ${{state.tab==='intel'?'active':''}}">
    <div class="card" style="margin-bottom:12px">
      <div class="card-hd"><span class="label">Systemd Services & Watchdog Health</span><span class="label mono">Intel Events: ${{(S.intel_health.events||0).toLocaleString()}} · News Age: ${{Math.round((S.news_health.detail||{{}}).age_seconds||0)}}s</span></div>
      <div class="unit-grid">${{(S.systemd_units||[]).map(u => `<div class="unit"><div><div class="mono" style="font-size:11.5px;font-weight:600">${{esc(u.unit.replace('.service',''))}}</div><div style="font-size:10px;color:var(--muted)">${{esc(u.kind)}}</div></div><span class="tag ${{u.healthy?'on':'off'}}">${{esc(u.state)}}</span></div>`).join('')}}</div>
    </div>
    <div class="card">
      <div class="card-hd">
        <span class="label">Live Intelligence & Headline Feed (${{hFiltered.length}})</span>
        <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">
          <div class="seg">${{srcs.map(s=>`<button class="${{state.newsSrc===s?'active':''}}" onclick="setNewsSrc('${{esc(s)}}')">${{esc(s)}}</button>`).join('')}}</div>
          <input class="search" placeholder="Filter headlines..." value="${{esc(state.newsQ)}}" oninput="setNewsQ(this.value)" />
        </div>
      </div>
      <div class="news-list">${{hFiltered.slice(0,30).map(h => `<div class="news-item"><div><span class="tag cyan" style="margin-right:6px">${{esc(h.source)}}</span>${{h.url?`<a href="${{esc(h.url)}}" target="_blank" rel="noopener">${{esc(h.title)}}</a>`:esc(h.title)}}</div><span class="mono" style="font-size:10.5px;color:var(--muted);white-space:nowrap">${{esc(h.ts.slice(5,16).replace('T',' '))}}</span></div>`).join('') || '<div style="color:var(--muted);padding:12px">No matching headlines.</div>'}}</div>
    </div>
  </div>`;
  renderChart();
}}

window.setChart = m => {{ state.chartMode = m; render(); }};
window.setTab = t => {{ state.tab = t; render(); }};
window.selEng = e => {{ state.selEngine = e; render(); }};
window.toggleDust = v => {{ state.hideDust = v; render(); }};
window.sortPos = k => {{ state.sortDir = state.sortKey === k ? -state.sortDir : -1; state.sortKey = k; render(); }};
window.setNewsSrc = s => {{ state.newsSrc = s; render(); }};
window.setNewsQ = q => {{ state.newsQ = q; render(); }};
window.addEventListener('keydown', e => {{
  if (document.activeElement?.tagName === 'INPUT') return;
  if (e.key === '1') setTab('positions');
  if (e.key === '2') setTab('venues');
  if (e.key === '3') setTab('intel');
}});
setInterval(() => {{ const el = document.getElementById('mkt-clk'); if (el) {{ const c = marketCountdown(); el.className = 'pill ' + c.cls + ' mono'; el.textContent = c.text; }} }}, 1000);
render();
</script>
</body>
</html>"""


def render() -> None:
    import streamlit as st
    import streamlit.components.v1 as components

    st.set_page_config(
        page_title="financeBot Apex // Live Desk",
        page_icon="◆",
        layout="wide",
        initial_sidebar_state="collapsed",
    )
    st.markdown(
        "<style>#MainMenu,header,footer,[data-testid='stToolbar'],[data-testid='stDecoration']{display:none!important}"
        ".block-container{padding:0!important;max-width:100%!important}"
        "html,body,[data-testid='stAppViewContainer']{background:#070a10!important;overflow-x:hidden}</style>",
        unsafe_allow_html=True,
    )
    snap = load_dashboard_snapshot(_REPO_ROOT)
    components.html(build_command_center_html(snap), height=980, scrolling=True)


if __name__ == "__main__":
    render()
