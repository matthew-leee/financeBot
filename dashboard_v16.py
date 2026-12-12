"""financeBot Apex Command Center — Soviet Constructivist Interactive Quant Desk.

Rodchenko / El Lissitzky constructivist graphic design system:
  - Archival newsprint ground (#EDE6D6), Vermilion Red (#CC2920), Ink Black (#141210),
    Industrial Ochre (#D99B16), and Archival Teal (#1E5C56).
  - Razor-sharp 0px geometry, hard offset print-block shadows, diagonal agitprop stripes,
    condensed monumental uppercase typography, and 60fps zero-CDN client-side interactivity.
"""

from __future__ import annotations

import json
from pathlib import Path

from src.dashboard_v16_data import load_dashboard_snapshot
from src.primitives import json_dumps_strict

_REPO_ROOT = Path(__file__).resolve().parent


def build_command_center_html(snap: dict) -> str:
    """Render the self-contained 60fps Soviet Constructivist interactive command center."""
    data_json = json_dumps_strict(snap).replace("</", "<\\/")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<style>
  :root {{
    --paper: #EDE6D6; --paper2: #E4DAC4; --card: #F5EFE2; --ink: #141210; --ink2: #2B2723;
    --muted: #5C554B; --red: #CC2920; --red-dark: #9B1B14; --ochre: #D99B16;
    --teal: #1B5E54; --teal-light: #D3E6E2; --red-tint: #F7D8D4; --ochre-tint: #F7E8C3;
    --disp: 'Impact', 'Arial Narrow', 'Nimbus Sans Narrow', 'DejaVu Sans Condensed', 'Liberation Sans Narrow', sans-serif;
    --mono: 'DejaVu Sans Mono', 'Liberation Mono', ui-monospace, Menlo, Consolas, monospace;
    --sans: 'DejaVu Sans', 'Liberation Sans', -apple-system, Helvetica, Arial, sans-serif;
  }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; border-radius: 0 !important; }}
  body {{
    background:
      radial-gradient(rgba(20,18,16,.055) 1px, transparent 1px) 0 0 / 10px 10px,
      var(--paper);
    color: var(--ink); font-family: var(--sans); font-size: 13px; line-height: 1.4;
    padding: 14px 18px 24px;
  }}
  .mono {{ font-family: var(--mono); font-variant-numeric: tabular-nums; }}
  .disp {{ font-family: var(--disp); text-transform: uppercase; letter-spacing: .04em; }}

  /* CONSTRUCTIVIST MASTHEAD RIBBON */
  .ribbon {{
    display:flex; align-items:stretch; justify-content:space-between; flex-wrap:wrap;
    background: var(--ink); color: var(--paper); border: 3px solid var(--ink);
    box-shadow: 5px 5px 0 var(--red); margin-bottom: 16px; position: relative; overflow: hidden;
  }}
  .brand-blk {{
    display:flex; align-items:center; gap:12px; padding: 10px 18px 10px 14px;
    background: var(--red); color: var(--paper); position: relative;
    clip-path: polygon(0 0, 94% 0, 100% 100%, 0 100%); padding-right: 32px;
  }}
  .emblem {{ width:28px; height:28px; flex-shrink:0; }}
  .brand-title {{ font-family:var(--disp); font-size:22px; letter-spacing:.06em; line-height:1; }}
  .brand-sub {{ font-family:var(--mono); font-size:9.5px; letter-spacing:.14em; text-transform:uppercase; opacity:.92; margin-top:2px; }}
  .ribbon-mid {{ display:flex; align-items:center; gap:10px; padding:8px 14px; flex-wrap:wrap; }}
  .ribbon-right {{ display:flex; align-items:center; gap:8px; padding:8px 14px; flex-wrap:wrap; margin-left:auto; }}
  .stamp {{
    display:inline-flex; align-items:center; gap:7px; padding:5px 10px;
    font-family:var(--mono); font-size:11px; font-weight:700; text-transform:uppercase;
    letter-spacing:.06em; border:2px solid var(--paper);
  }}
  .stamp.ok {{ background: var(--teal); color: var(--paper); border-color: var(--paper); }}
  .stamp.warn {{ background: var(--ochre); color: var(--ink); border-color: var(--ink); }}
  .stamp.bad {{ background: var(--red); color: var(--paper); border-color: var(--paper); }}
  .stamp.inv {{ background: var(--paper); color: var(--ink); border-color: var(--paper); }}
  .pulse-sq {{ width:8px; height:8px; background:var(--ochre); display:inline-block; animation:blink 1.4s steps(2) infinite; }}
  @keyframes blink {{ 0% {{ opacity:1; }} 50% {{ opacity:.25; }} 100% {{ opacity:1; }} }}
  .kbd-hint {{ color:#B9B09E; font-family:var(--mono); font-size:10.5px; letter-spacing:.05em; }}
  kbd {{ background:var(--red); color:var(--paper); padding:1px 5px; font-family:var(--mono); font-weight:700; font-size:10px; }}

  /* DIAGONAL AGITPROP HAZARD BAR */
  .stripe {{ height:7px; width:100%; background:repeating-linear-gradient(-45deg, var(--red), var(--red) 10px, var(--ink) 10px, var(--ink) 20px); margin-bottom:14px; border:2px solid var(--ink); }}

  /* ALERTS */
  .alerts {{ display:flex; flex-direction:column; gap:6px; margin-bottom:12px; }}
  .alert-row {{ padding:8px 12px; border:3px solid var(--ink); font-family:var(--mono); font-size:12px; font-weight:700; box-shadow:4px 4px 0 var(--ink); }}
  .alert-row.critical {{ background:var(--red); color:var(--paper); }}
  .alert-row.warn {{ background:var(--ochre); color:var(--ink); }}

  /* LAYOUT GRIDS */
  .hero {{ display:grid; grid-template-columns: 1.58fr 1fr; gap:16px; margin-bottom:16px; }}
  @media (max-width: 1020px) {{ .hero {{ grid-template-columns:1fr; }} }}
  .card {{
    background: var(--card); border: 3px solid var(--ink); padding: 14px 16px;
    box-shadow: 5px 5px 0 var(--ink); position: relative;
  }}
  .card-hd {{
    display:flex; align-items:center; justify-content:space-between; gap:8px;
    border-bottom: 3px solid var(--ink); padding-bottom: 8px; margin-bottom: 12px;
  }}
  .sec-title {{ display:flex; align-items:center; gap:8px; font-family:var(--disp); font-size:16px; letter-spacing:.05em; }}
  .sec-num {{ background:var(--ink); color:var(--paper); font-family:var(--mono); font-size:11px; font-weight:700; padding:2px 6px; }}
  .sec-num.red {{ background:var(--red); }}

  /* HERO EQUITY & STATS */
  .eq-row {{ display:flex; align-items:baseline; gap:14px; flex-wrap:wrap; margin-bottom:10px; }}
  .eq-num {{ font-family:var(--disp); font-size:44px; line-height:.95; letter-spacing:.02em; color:var(--ink); }}
  .delta {{ font-family:var(--mono); font-size:13px; font-weight:700; padding:4px 10px; border:2px solid var(--ink); }}
  .delta.pos {{ background:var(--teal); color:var(--paper); }}
  .delta.neg {{ background:var(--red); color:var(--paper); }}
  .mini-stats {{ display:grid; grid-template-columns:repeat(4,1fr); gap:8px; margin-bottom:12px; }}
  .ms {{ background:var(--paper); border:2px solid var(--ink); padding:7px 9px; }}
  .ms .lbl {{ font-family:var(--mono); font-size:9.5px; text-transform:uppercase; font-weight:700; color:var(--muted); letter-spacing:.07em; }}
  .ms .v {{ font-family:var(--mono); font-size:13.5px; font-weight:700; margin-top:2px; }}

  /* CONSTRUCTIVIST TOGGLE SWITCH */
  .seg {{ display:inline-flex; border:2px solid var(--ink); background:var(--paper); }}
  .seg button {{
    background:transparent; border:none; border-right:2px solid var(--ink); color:var(--ink);
    font-family:var(--mono); font-size:10.5px; font-weight:700; text-transform:uppercase;
    padding:4px 10px; cursor:pointer; letter-spacing:.05em;
  }}
  .seg button:last-child {{ border-right:none; }}
  .seg button.active {{ background:var(--red); color:var(--paper); }}

  /* STAVKA WAR ROOM // SOVEREIGN ORACLE DEDICATED PAGE */
  .stavka-hd {{
    display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:12px;
    background: var(--ink); color: var(--paper); border: 3px solid var(--ink);
    box-shadow: 6px 6px 0 var(--red); padding: 12px 16px; margin-bottom: 14px;
  }}
  .stavka-title {{ font-family:var(--disp); font-size:26px; letter-spacing:.07em; line-height:1; color:var(--paper); }}
  .stavka-sub {{ font-family:var(--mono); font-size:10.5px; letter-spacing:.12em; color:#D99B16; margin-top:3px; text-transform:uppercase; }}
  .conduit-box {{
    background: #141210; border: 3px solid var(--ink); box-shadow: 6px 6px 0 var(--ink);
    margin-bottom: 14px; position: relative; overflow: hidden;
  }}
  .conduit-hd {{
    display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:8px;
    padding: 8px 14px; background: var(--red); color: var(--paper);
    border-bottom: 3px solid var(--ink); font-family:var(--mono); font-size:11px; font-weight:700; letter-spacing:.06em;
  }}
  .src-strip {{
    display:flex; flex-wrap:wrap; gap:5px; padding: 8px 12px;
    background: #1D1A17; border-top: 2px solid #35302A;
  }}
  .src-pill {{
    background: #27231E; color: #EDE6D6; border: 1.5px solid #4A433B;
    font-family:var(--mono); font-size:10px; font-weight:700; padding: 3px 8px;
    cursor:pointer; text-transform:uppercase; display:inline-flex; align-items:center; gap:5px;
  }}
  .src-pill.active {{ background: var(--red); border-color: var(--paper); color: var(--paper); }}
  .src-dot {{ width:7px; height:7px; display:inline-block; }}
  .ai-banner {{
    background: var(--red); color: var(--paper); padding: 10px 14px;
    border: 3px solid var(--ink); font-family:var(--disp); font-size:20px;
    letter-spacing:.04em; margin-bottom: 10px; box-shadow: 4px 4px 0 var(--ink);
  }}
  .nav-pill {{
    background: #26221E; color: var(--paper); border: 2px solid var(--paper);
    font-family: var(--mono); font-size: 10.5px; font-weight: 700; padding: 4px 9px;
    cursor: pointer; text-transform: uppercase; letter-spacing: .05em;
  }}
  .nav-pill.active {{ background: var(--red); color: var(--paper); border-color: var(--ochre); }}
  .nav-pill.stavka {{ border-color: var(--ochre); color: var(--ochre); }}
  .nav-pill.stavka.active {{ background: var(--red); color: var(--paper); border-color: var(--paper); }}

  /* SVG CHART */
  .chart-wrap {{
    position:relative; height:158px; width:100%; background:#FAF5EA;
    border:2px solid var(--ink); overflow:hidden; margin-bottom:12px;
  }}
  .chart-tip {{
    position:absolute; pointer-events:none; background:var(--ink); color:var(--paper);
    border:2px solid var(--red); padding:5px 9px; font-size:11px; display:none; z-index:5; white-space:nowrap;
  }}

  /* ALLOCATION PRINT BLOCKS */
  .alloc-box {{ background:var(--paper); border:2px solid var(--ink); padding:9px 11px; }}
  .bar-row {{ display:flex; align-items:center; gap:10px; margin-top:6px; }}
  .bar-lbl {{ width:108px; font-family:var(--mono); font-size:10.5px; font-weight:700; text-transform:uppercase; flex-shrink:0; }}
  .bar-track {{ flex:1; height:18px; background:var(--paper2); border:2px solid var(--ink); display:flex; overflow:hidden; }}
  .bar-seg {{ height:100%; border-right:2px solid var(--ink); cursor:pointer; transition:filter .15s; }}
  .bar-seg:last-child {{ border-right:none; }}
  .bar-seg:hover {{ filter:brightness(1.15); }}
  .legend {{ display:flex; flex-wrap:wrap; gap:10px; margin-top:8px; font-family:var(--mono); font-size:10.5px; font-weight:700; }}
  .legend i {{ display:inline-block; width:10px; height:10px; border:1.5px solid var(--ink); margin-right:4px; vertical-align:-1px; }}

  /* 3-ENGINE CONSTRUCTIVIST CARDS */
  .engines {{ display:flex; flex-direction:column; gap:10px; }}
  .eng {{ background:var(--paper); border:2px solid var(--ink); padding:10px 12px; cursor:pointer; transition:transform .1s; }}
  .eng:hover {{ transform:translate(-1px,-1px); box-shadow:3px 3px 0 var(--ink); }}
  .eng.sel {{ background:#FAF5EA; border:3px solid var(--red); box-shadow:4px 4px 0 var(--ink); }}
  .eng-top {{ display:flex; align-items:center; justify-content:space-between; gap:6px; margin-bottom:6px; }}
  .eng-title {{ font-family:var(--disp); font-size:15px; letter-spacing:.04em; }}
  .tag {{
    font-family:var(--mono); font-size:10px; font-weight:700; padding:2px 7px;
    text-transform:uppercase; letter-spacing:.05em; border:1.5px solid var(--ink);
  }}
  .tag.on {{ background:var(--teal); color:var(--paper); }}
  .tag.red {{ background:var(--red); color:var(--paper); }}
  .tag.ochre {{ background:var(--ochre); color:var(--ink); }}
  .tag.off {{ background:var(--paper2); color:var(--muted); }}
  .chips {{ display:flex; flex-wrap:wrap; gap:5px; margin-top:5px; }}
  .chip {{ font-family:var(--mono); font-size:10.5px; font-weight:700; padding:2px 6px; background:var(--card); border:1.5px solid var(--ink); color:var(--muted); }}
  .chip.hot {{ background:var(--teal); color:var(--paper); }}
  .chip.sig {{ background:var(--red); color:var(--paper); }}
  .drawer {{ margin-top:8px; padding-top:8px; border-top:2px dashed var(--ink); font-size:11.5px; color:var(--ink2); display:none; }}
  .eng.sel .drawer {{ display:block; }}

  /* TABS */
  .tabs {{ display:flex; align-items:center; justify-content:space-between; gap:10px; margin-bottom:12px; flex-wrap:wrap; }}
  .tab-btns {{ display:flex; gap:8px; flex-wrap:wrap; }}
  .tab-btn {{
    background:var(--paper); border:2.5px solid var(--ink); color:var(--ink); padding:7px 14px;
    font-family:var(--disp); font-size:14px; letter-spacing:.05em; cursor:pointer;
    box-shadow:3px 3px 0 var(--ink); transition:transform .1s;
  }}
  .tab-btn:hover {{ transform:translate(-1px,-1px); }}
  .tab-btn.active {{ background:var(--ink); color:var(--paper); box-shadow:3px 3px 0 var(--red); }}
  .tab-pane {{ display:none; }}
  .tab-pane.active {{ display:block; }}
  .grid2 {{ display:grid; grid-template-columns: 1.35fr 1fr; gap:16px; }}
  .grid3 {{ display:grid; grid-template-columns: repeat(3,1fr); gap:14px; }}
  @media (max-width: 960px) {{ .grid2,.grid3 {{ grid-template-columns:1fr; }} }}

  /* TABLES & BARS */
  table {{ width:100%; border-collapse:collapse; font-size:12px; }}
  th {{
    text-align:left; background:var(--ink); color:var(--paper); font-family:var(--mono);
    font-size:10px; text-transform:uppercase; letter-spacing:.07em; padding:7px 8px; cursor:pointer;
  }}
  td {{ padding:7px 8px; border-bottom:1.5px solid var(--ink); }}
  tr:nth-child(even) td {{ background:rgba(20,18,16,.035); }}
  tr:hover td {{ background:var(--ochre-tint); }}
  .num {{ text-align:right; font-family:var(--mono); font-weight:600; }}
  .toggle {{ display:inline-flex; align-items:center; gap:6px; font-family:var(--mono); font-size:11px; font-weight:700; cursor:pointer; }}
  .toggle input {{ accent-color:var(--red); width:14px; height:14px; cursor:pointer; }}
  .pnl-row {{ display:flex; align-items:center; gap:8px; margin:6px 0; font-size:11.5px; }}
  .pnl-sym {{ width:68px; font-family:var(--mono); font-weight:700; }}
  .pnl-bar-wrap {{ flex:1; height:13px; background:var(--paper2); border:1.5px solid var(--ink); }}
  .pnl-bar {{ height:100%; }}
  .gauge {{ height:14px; background:var(--paper2); border:2px solid var(--ink); margin:7px 0 5px; overflow:hidden; }}
  .gauge-fill {{ height:100%; background:repeating-linear-gradient(-45deg, var(--teal), var(--teal) 8px, #13443D 8px, #13443D 16px); }}
  .unit-grid {{ display:grid; grid-template-columns:repeat(3,1fr); gap:10px; }}
  .unit {{ background:var(--paper); border:2px solid var(--ink); padding:8px 10px; display:flex; justify-content:space-between; align-items:center; }}
  .search {{ background:var(--card); border:2px solid var(--ink); color:var(--ink); padding:5px 10px; font-family:var(--mono); font-size:11.5px; width:230px; outline:none; }}
  .search:focus {{ border-color:var(--red); }}
  .news-list {{ max-height:260px; overflow-y:auto; display:flex; flex-direction:column; gap:6px; }}
  .news-item {{ background:var(--paper); border:2px solid var(--ink); padding:7px 10px; display:flex; justify-content:space-between; gap:10px; align-items:flex-start; }}
  .news-item a {{ color:var(--ink); text-decoration:none; font-weight:700; }}
  .news-item a:hover {{ color:var(--red); text-decoration:underline; }}
</style>
</head>
<body>
<div id="app"></div>
<script>
const S = {data_json};
const fmtUSD = (v, sign=false) => {{
  const n = Number(v || 0);
  return (sign && n > 0 ? '+' : '') + (n < 0 ? '-' : '') + '$' + Math.abs(n).toLocaleString('en-US', {{minimumFractionDigits:2, maximumFractionDigits:2}});
}};
const fmtPct = (v, d=2, sign=false) => ((sign && Number(v||0) > 0 ? '+' : '') + Number(v||0).toFixed(d) + '%');
const esc = s => String(s ?? '').replace(/[&<>"']/g, m => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[m]));

let state = {{ chartMode:'equity', tab:'positions', hideDust:true, sortKey:'cost_basis_usd', sortDir:-1, selEngine:'e1', newsQ:'', newsSrc:'ALL', oracleSrc:'ALL' }};
let _conduitRaf = null;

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
    return {{ cls: 'ok', text: `NYSE OPEN · CLOSES ${{pad(rem/3600)}}:${{pad((rem%3600)/60)}}:${{pad(rem%60)}}` }};
  }}
  if (!isWknd && mins < openM) {{
    const rem = (openM - mins) * 60;
    return {{ cls: 'warn', text: `PRE-MARKET · OPENS ${{pad(rem/3600)}}:${{pad((rem%3600)/60)}}:${{pad(rem%60)}}` }};
  }}
  return {{ cls: 'inv', text: `NYSE CLOSED · ${{wd}} ${{pad(h)}}:${{pad(m)}} ET` }};
}}

function renderChart() {{
  const wrap = document.getElementById('chart-wrap');
  if (!wrap) return;
  const pts = S.equity_curve || [];
  if (pts.length < 2) {{ wrap.innerHTML = '<div style="padding:55px;text-align:center;color:var(--muted)" class="mono">AWAITING EQUITY SAMPLES</div>'; return; }}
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
  const stroke = state.chartMode === 'dd' ? '#CC2920' : '#141210';
  const fillCol = state.chartMode === 'dd' ? 'rgba(204,41,32,0.18)' : 'rgba(27,94,84,0.16)';
  wrap.innerHTML = `
    <svg id="eq-svg" viewBox="0 0 ${{W}} ${{H}}" preserveAspectRatio="none" style="width:100%;height:100%;display:block">
      <line x1="${{P}}" y1="${{H*0.25}}" x2="${{W-P}}" y2="${{H*0.25}}" stroke="rgba(20,18,16,.14)" stroke-dasharray="4,4"/>
      <line x1="${{P}}" y1="${{H*0.50}}" x2="${{W-P}}" y2="${{H*0.50}}" stroke="rgba(20,18,16,.22)" stroke-dasharray="4,4"/>
      <line x1="${{P}}" y1="${{H*0.75}}" x2="${{W-P}}" y2="${{H*0.75}}" stroke="rgba(20,18,16,.14)" stroke-dasharray="4,4"/>
      <path d="${{area}}" fill="${{fillCol}}"/>
      <path d="${{line}}" fill="none" stroke="${{stroke}}" stroke-width="2.6" stroke-linejoin="miter"/>
      <line id="xhair" x1="0" y1="${{P}}" x2="0" y2="${{H-P}}" stroke="#CC2920" stroke-width="1.6" style="display:none"/>
      <rect id="xdot" x="0" y="0" width="8" height="8" fill="#CC2920" stroke="#141210" stroke-width="1.5" style="display:none"/>
    </svg>
    <div id="chart-tip" class="chart-tip mono"></div>
    <div style="position:absolute;top:5px;left:8px;font-size:10px;font-weight:700;background:var(--paper);padding:1px 6px;border:1.5px solid var(--ink)" class="mono">HI: ${{state.chartMode==='equity'?fmtUSD(maxV):fmtPct(maxV,2)}} // LO: ${{state.chartMode==='equity'?fmtUSD(minV):fmtPct(minV,2)}}</div>`;
  const svg = document.getElementById('eq-svg'), tip = document.getElementById('chart-tip');
  const xh = document.getElementById('xhair'), xd = document.getElementById('xdot');
  svg.onmousemove = e => {{
    const r = svg.getBoundingClientRect();
    const frac = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));
    const idx = Math.round(frac * (pts.length - 1));
    const [cx, cy] = xy[idx];
    xh.setAttribute('x1', cx); xh.setAttribute('x2', cx); xh.style.display = 'block';
    xd.setAttribute('x', cx - 4); xd.setAttribute('y', cy - 4); xd.style.display = 'block';
    const label = state.chartMode === 'equity' ? fmtUSD(vals[idx]) : fmtPct(vals[idx], 3);
    tip.innerHTML = `<div style="color:#D99B16;font-size:10px">${{esc(pts[idx].ts.slice(0,19).replace('T',' '))}} UTC</div><div style="font-weight:700;font-size:12.5px">${{label}}</div>`;
    tip.style.display = 'block';
    tip.style.left = Math.min(r.width - 165, Math.max(8, e.clientX - r.left + 12)) + 'px';
    tip.style.top = '8px';
  }};
  svg.onmouseleave = () => {{ xh.style.display='none'; xd.style.display='none'; tip.style.display='none'; }};
}}

function render() {{
  const a = S.account, ap = S.apex, v = S.venues, clk = marketCountdown();
  const vCls = S.verdict === 'NOMINAL' ? 'ok' : (S.verdict === 'DEGRADED' ? 'warn' : 'bad');
  const vTxt = S.verdict === 'NOMINAL' ? 'ALL SYSTEMS NOMINAL' : `${{S.alerts.length}} ACTION REQUIRED`;

  const palette = {{ XLF:'#CC2920', IEF:'#141210', XLE:'#D99B16', SPY:'#1B5E54', QQQ:'#7C2D12', GLD:'#B45309', SGOV:'#1B5E54', CASH:'#8C8476' }};
  const tgtSegs = Object.entries(ap.blended_targets || {{}}).filter(([,w]) => w > 0.005).map(([k,w]) => ({{k, pct: w*100, c: palette[k] || '#CC2920'}}));
  if ((ap.sgov_weight || 0) > 0.005) tgtSegs.push({{k:'SGOV', pct: ap.sgov_weight*100, c: palette.SGOV}});
  const actEq = Math.max(1, a.equity);
  const realPos = (S.positions || []).filter(p => !p.is_dust);
  const actSegs = realPos.slice(0,4).map(p => ({{k:p.symbol, pct: 100*p.cost_basis_usd/actEq, c: palette[p.symbol] || '#CC2920'}}));
  if (a.cash_pct > 0.5) actSegs.push({{k:'CASH (0%)', pct: a.cash_pct, c: palette.CASH}});

  const posRows = (S.positions || []).filter(p => !state.hideDust || !p.is_dust).slice().sort((x,y) => (x[state.sortKey] > y[state.sortKey] ? 1 : x[state.sortKey] < y[state.sortKey] ? -1 : 0) * state.sortDir);
  const dustCount = (S.positions || []).filter(p => p.is_dust).length;

  const pnlAll = S.pnl_by_symbol || [];
  const winners = pnlAll.slice(-5).reverse(), losers = pnlAll.slice(0,5);
  const maxAbsPnl = Math.max(1, ...[...winners, ...losers].map(x => Math.abs(x.pnl)));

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
    <div class="brand-blk">
      <svg class="emblem" viewBox="0 0 32 32"><polygon points="2,30 16,2 30,30" fill="#141210"/><circle cx="16" cy="20" r="5" fill="#EDE6D6"/><rect x="14" y="8" width="4" height="7" fill="#D99B16"/></svg>
      <div><div class="brand-title">FINANCEBOT APEX</div><div class="brand-sub">QUANT COMMAND // BUREAU V16</div></div>
    </div>
    <div class="ribbon-mid">
      <span class="stamp ${{vCls}}"><span class="pulse-sq"></span>${{vTxt}}</span>
      <span id="mkt-clk" class="stamp ${{clk.cls}}">${{clk.text}}</span>
    </div>
    <div class="ribbon-right">
      <span class="stamp ${{S.risk_state==='NORMAL'?'inv':'bad'}}">RISK: ${{esc(S.risk_state)}}</span>
      <span class="stamp warn">DD: ${{fmtPct(a.dd_pct,2)}}</span>
      <div style="display:flex;gap:5px;align-items:center">
        <button class="nav-pill ${{state.tab==='positions'?'active':''}}" onclick="setTab('positions')">[1] DESK</button>
        <button class="nav-pill stavka ${{state.tab==='oracle'?'active':''}}" onclick="setTab('oracle')">[2] ★ STAVKA ORACLE</button>
        <button class="nav-pill ${{state.tab==='venues'?'active':''}}" onclick="setTab('venues')">[3] VENUES</button>
        <button class="nav-pill ${{state.tab==='intel'?'active':''}}" onclick="setTab('intel')">[4] SYS</button>
      </div>
    </div>
  </div>
  <div class="stripe"></div>

  ${{S.alerts.length ? `<div class="alerts">${{S.alerts.map(al => `<div class="alert-row ${{esc(al.severity)}}">[${{esc(al.code)}}] ${{esc(al.title)}}</div>`).join('')}}</div>` : ''}}

  ${{state.tab !== 'oracle' ? `<div class="hero">
    <div class="card">
      <div class="card-hd">
        <div class="sec-title"><span class="sec-num red">01</span> CAPITAL & PERFORMANCE // SCOPED LEDGER</div>
        <div class="seg">
          <button class="${{state.chartMode==='equity'?'active':''}}" onclick="setChart('equity')">Equity</button>
          <button class="${{state.chartMode==='dd'?'active':''}}" onclick="setChart('dd')">Drawdown</button>
        </div>
      </div>
      <div class="eq-row">
        <div class="eq-num">${{fmtUSD(a.equity)}}</div>
        <div class="delta ${{a.mtm_pnl>=0?'pos':'neg'}}">${{fmtUSD(a.mtm_pnl, true)}} (${{fmtPct(a.mtm_pct,2,true)}})</div>
      </div>
      <div class="mini-stats">
        <div class="ms"><div class="lbl">Idle Cash</div><div class="v">${{fmtUSD(a.cash)}} <span style="color:var(--muted);font-size:10.5px">(${{a.cash_pct}}%)</span></div></div>
        <div class="ms"><div class="lbl">Realized PnL</div><div class="v" style="color:${{a.realized_pnl>=0?'var(--teal)':'var(--red)'}}">${{fmtUSD(a.realized_pnl,true)}}</div></div>
        <div class="ms"><div class="lbl">Fees Paid</div><div class="v" style="color:var(--red-dark)">${{fmtUSD(a.fees_paid)}}</div></div>
        <div class="ms"><div class="lbl">SGOV Yield</div><div class="v" style="color:var(--teal)">${{fmtUSD(a.dividends,true)}}</div></div>
      </div>
      <div id="chart-wrap" class="chart-wrap"></div>
      <div class="alloc-box">
        <div class="mono" style="font-size:10.5px;font-weight:700;text-transform:uppercase;letter-spacing:.06em">APEXSTACK V1 TARGET PLAN VS ACTUAL DEPLOYMENT</div>
        <div class="bar-row"><div class="bar-lbl">TARGET (APEX)</div><div class="bar-track">${{tgtSegs.map(s=>`<div class="bar-seg" title="${{s.k}}: ${{s.pct.toFixed(1)}}%" style="width:${{s.pct}}%;background:${{s.c}}"></div>`).join('')}}</div></div>
        <div class="bar-row"><div class="bar-lbl">ACTUAL (NOW)</div><div class="bar-track">${{actSegs.map(s=>`<div class="bar-seg" title="${{s.k}}: ${{s.pct.toFixed(1)}}%" style="width:${{s.pct}}%;background:${{s.c}}"></div>`).join('')}}</div></div>
        <div class="legend">${{tgtSegs.map(s=>`<span><i style="background:${{s.c}}"></i>${{esc(s.k)}} ${{s.pct.toFixed(1)}}%</span>`).join('')}} // <span><i style="background:#8C8476"></i>UNINVESTED CASH ${{a.cash_pct}}%</span></div>
      </div>
    </div>

    <div class="card">
      <div class="card-hd"><div class="sec-title"><span class="sec-num">02</span> 3-ENGINE ALPHA MATRIX</div><span class="mono" style="font-size:10px;font-weight:700;color:var(--muted)">SELECT UNIT</span></div>
      <div class="engines">
        <div class="eng ${{state.selEngine==='e1'?'sel':''}}" onclick="selEng('e1')">
          <div class="eng-top"><div class="eng-title">ENGINE 01 · ALL-WEATHER RP TREND</div><span class="tag on">55% ALPACA</span></div>
          <div class="chips">${{e1Chips || '<span class="chip">WARMUP</span>'}}</div>
          <div class="drawer">6 orthogonal macro pillars weighted by inverse 60d vol × Dual-SMA trend (100d/200d). Risk-off pillars route strictly to <b>SGOV</b> — zero inverse ETFs. Bar: <span class="mono">${{esc(ap.bar_date || '—')}}</span> · Rebal: <span class="mono">${{esc(ap.rebalance_date || '—')}}</span>.</div>
        </div>
        <div class="eng ${{state.selEngine==='e2'?'sel':''}}" onclick="selEng('e2')">
          <div class="eng-top"><div class="eng-title">ENGINE 02 · INDEX LIQUIDITY MR</div><span class="tag red">45% ALPACA</span></div>
          <div class="chips">${{e2Chips || '<span class="chip">STANDBY</span>'}}</div>
          <div class="drawer">Harvests panic dislocations inside uptrends (<b>Close &gt; SMA200</b>, <b>IBS &lt; 0.18</b>, <b>RSI(2) &lt; 15</b>). Exits on Close &gt; High[t-1], IBS &gt; 0.75, or 5d max hold.</div>
        </div>
        <div class="eng ${{state.selEngine==='e3'?'sel':''}}" onclick="selEng('e3')">
          <div class="eng-top"><div class="eng-title">ENGINE 03 · HL ZERO-CHURN CARRY</div><span class="tag ochre">35% VENUE</span></div>
          <div class="chips">${{e3Chips || '<span class="chip">SYNCING</span>'}}</div>
          <div class="drawer">Delta-neutral 1x Spot + 2x Isolated Short Perp with 168h-EMA hysteresis (<b>&gt; +6%</b> enter, <b>&lt; -2%</b> exit). Live: <span class="mono"><b>${{v.hl.carry_entries}}</b> entries // <b>${{v.hl.snapshots.toLocaleString()}}</b> snaps // <b>${{v.hl.errors}}</b> errors</span>.</div>
        </div>
      </div>
    </div>
  </div>` : ''}}

  <div class="tabs">
    <div class="tab-btns">
      <button class="tab-btn ${{state.tab==='positions'?'active':''}}" onclick="setTab('positions')">[01] QUANT DESK & POSITIONS</button>
      <button class="tab-btn ${{state.tab==='oracle'?'active':''}}" onclick="setTab('oracle')">[02] ★ SOVEREIGN ORACLE // STAVKA COMMAND</button>
      <button class="tab-btn ${{state.tab==='venues'?'active':''}}" onclick="setTab('venues')">[03] MULTI-VENUE & LLM BUDGET</button>
      <button class="tab-btn ${{state.tab==='intel'?'active':''}}" onclick="setTab('intel')">[04] SYSTEMD & DISPATCH WIRE</button>
    </div>
    <div class="mono" style="font-size:10.5px;font-weight:700;color:var(--muted)">SNAPSHOT: ${{esc(S.generated_at.slice(0,19).replace('T',' '))}} UTC // READ-ONLY</div>
  </div>

  <div class="tab-pane ${{state.tab==='positions'?'active':''}}">
    <div class="grid2">
      <div class="card">
        <div class="card-hd">
          <div class="sec-title"><span class="sec-num">A</span> OPEN POSITIONS // REAL LEDGER</div>
          <label class="toggle"><input type="checkbox" ${{state.hideDust?'checked':''}} onchange="toggleDust(this.checked)"/> HIDE DUST &lt; $1 (${{dustCount}})</label>
        </div>
        <table>
          <thead><tr>
            <th onclick="sortPos('symbol')">SYMBOL</th><th>SIDE</th>
            <th class="num" onclick="sortPos('qty')">QTY</th>
            <th class="num" onclick="sortPos('avg_price')">AVG COST</th>
            <th class="num" onclick="sortPos('cost_basis_usd')">BASIS ($)</th>
            <th class="num">APEX TARGET</th>
          </tr></thead>
          <tbody>
            ${{posRows.length ? posRows.map(p => {{
              const tw = (ap.blended_targets || {{}})[p.symbol] || 0;
              return `<tr><td class="mono" style="font-weight:700">${{esc(p.symbol)}}</td>
                <td><span class="tag ${{p.side==='LONG'?'on':'red'}}">${{esc(p.side)}}</span></td>
                <td class="num">${{p.qty}}</td><td class="num">${{fmtUSD(p.avg_price)}}</td>
                <td class="num">${{fmtUSD(p.cost_basis_usd)}}</td>
                <td class="num" style="color:${{tw>0?'var(--teal)':'var(--red)'}}">${{tw>0?fmtPct(tw*100,1):'EXIT → 0%'}}</td></tr>`;
            }}).join('') : '<tr><td colspan="6" style="padding:14px;color:var(--muted)" class="mono">NO NON-DUST POSITIONS</td></tr>'}}
          </tbody>
        </table>
      </div>
      <div class="card">
        <div class="card-hd"><div class="sec-title"><span class="sec-num red">B</span> REALIZED PNL ATTRIBUTION</div></div>
        ${{[...winners, ...losers].map(r => {{
          const pct = Math.min(100, 100 * Math.abs(r.pnl) / maxAbsPnl);
          const col = r.pnl >= 0 ? 'var(--teal)' : 'var(--red)';
          return `<div class="pnl-row"><span class="pnl-sym">${{esc(r.symbol)}}</span>
            <div class="pnl-bar-wrap"><div class="pnl-bar" style="width:${{pct}}%;background:${{col}}"></div></div>
            <span class="mono" style="width:82px;text-align:right;font-weight:700;color:${{col}}">${{fmtUSD(r.pnl,true)}}</span></div>`;
        }}).join('')}}
      </div>
    </div>
  </div>

  <div class="tab-pane ${{state.tab==='venues'?'active':''}}">
    <div class="grid3">
      <div class="card">
        <div class="card-hd"><div class="sec-title"><span class="sec-num">PM</span> POLYMARKET</div><span class="tag on">LIVE</span></div>
        <div class="mini-stats" style="grid-template-columns:1fr 1fr;margin-bottom:0">
          <div class="ms"><div class="lbl">Opened</div><div class="v" style="color:var(--teal)">${{v.pm.positions_opened}}</div></div>
          <div class="ms"><div class="lbl">Books Scanned</div><div class="v">${{v.pm.snapshots.toLocaleString()}}</div></div>
          <div class="ms"><div class="lbl">Blind Est.</div><div class="v">${{v.pm.blind_estimates.toLocaleString()}}</div></div>
          <div class="ms"><div class="lbl">Resolved</div><div class="v">${{v.pm.resolved}}</div></div>
        </div>
      </div>
      <div class="card">
        <div class="card-hd"><div class="sec-title"><span class="sec-num red">HL</span> HYPERLIQUID</div><span class="tag ${{v.hl.errors===0?'on':'red'}}">${{v.hl.errors}} ERR</span></div>
        <div class="mini-stats" style="grid-template-columns:1fr 1fr;margin-bottom:8px">
          <div class="ms"><div class="lbl">Carry Entries</div><div class="v" style="color:var(--teal)">${{v.hl.carry_entries}}</div></div>
          <div class="ms"><div class="lbl">Snapshots</div><div class="v">${{v.hl.snapshots.toLocaleString()}}</div></div>
        </div>
        ${{v.hl.open_carry.map(c => `<div style="font-size:11.5px;display:flex;justify-content:space-between;padding:5px 0;border-top:2px solid var(--ink)" class="mono">
          <span><b>${{esc(c.coin)}}</b> $${{c.notional}}</span><span style="color:var(--teal);font-weight:700">+${{c.funding_usd.toFixed(4)}} (${{c.hours}}h · ${{c.apr}}%)</span></div>`).join('')}}
      </div>
      <div class="card">
        <div class="card-hd"><div class="sec-title"><span class="sec-num">AI</span> LLM QUOTA (UTC)</div><span class="tag on">${{esc((S.llm_s2.mode||'normal').toUpperCase())}}</span></div>
        <div style="margin-bottom:10px">
          <div style="display:flex;justify-content:space-between;font-size:11.5px" class="mono"><span>SYSTEM 2 (${{S.llm_s2.calls||0}} calls)</span><b>$${{Number(S.llm_s2.spent_usd||0).toFixed(4)}} / $${{Number(S.llm_s2.limit_usd||2).toFixed(2)}}</b></div>
          <div class="gauge"><div class="gauge-fill" style="width:${{Math.min(100,100*(S.llm_s2.spent_usd||0)/Math.max(0.01,S.llm_s2.limit_usd||2))}}%"></div></div>
          <div style="font-size:10.5px;color:var(--muted)" class="mono">RESERVED IN-FLIGHT: $${{Number(S.llm_s2.reserved_usd||0).toFixed(4)}}</div>
        </div>
        <div>
          <div style="display:flex;justify-content:space-between;font-size:11.5px" class="mono"><span>SYSTEM 1 (${{S.llm_s1.calls||0}} calls)</span><b>$${{Number(S.llm_s1.spent_usd||0).toFixed(4)}} / $${{Number(S.llm_s1.limit_usd||1).toFixed(2)}}</b></div>
          <div class="gauge"><div class="gauge-fill" style="width:${{Math.min(100,100*(S.llm_s1.spent_usd||0)/Math.max(0.01,S.llm_s1.limit_usd||1))}}%"></div></div>
        </div>
      </div>
    </div>
  </div>

  <div class="tab-pane ${{state.tab==='oracle'?'active':''}}">
    ${{(() => {{
      const O = S.sovereign_oracle || {{}};
      const F = O.forces || {{}};
      const M = O.macro_snapshot || {{}};
      const P = O.polymarket_odds || {{}};
      const CM = O.causal_etf_matrix || {{}};
      const ST = O.scenario_tree || [];
      const CH = O.multi_hop_chains || [];
      const AI = O.ai_general_staff || {{}};
      const BR = O.brier_scorecard || {{}};
      const TEL = O.scan_telemetry || {{}};
      const STR = O.inflow_streams || [];
      const CP = ap.oracle_coupling || {{}};
      const flags = O.inflection_flags || [];
      const cmRows = Object.entries(CM).sort((a,b) => (b[1].score||0) - (a[1].score||0));
      const posBySym = Object.fromEntries((S.positions || []).filter(p => !p.is_dust).map(p => [p.symbol, p]));
      const activeStream = STR.find(x => x.id === state.oracleSrc);
      const coupledOk = !!CP.coupled;
      const speedup = TEL.speedup_vs_human || AI.speedup_vs_human || 1;
      const totalItems = TEL.total_items_scanned || AI.items_scanned || 0;
      return `
      <div class="stavka-hd">
        <div style="display:flex;align-items:center;gap:14px">
          <svg width="38" height="38" viewBox="0 0 40 40"><polygon points="20,2 25,15 38,15 27,23 31,37 20,28 9,37 13,23 2,15 15,15" fill="#CC2920" stroke="#EDE6D6" stroke-width="2"/><circle cx="20" cy="21" r="4" fill="#D99B16"/></svg>
          <div>
            <div class="stavka-title">STAVKA // SOVEREIGN ORACLE HIGH COMMAND</div>
            <div class="stavka-sub">AUTONOMOUS MULTI-SOURCE INTELLIGENCE & CAUSAL EXECUTION WAR ROOM // V${{esc(O.version||'3.0')}}</div>
          </div>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
          <span class="stamp ${{coupledOk?'ok':'warn'}}"><span class="pulse-sq"></span>${{coupledOk ? 'COUPLED TO FINANCEBOT' : 'ORACLE STANDBY'}}</span>
          <span class="stamp bad">REGIME: ${{esc(O.regime || 'BOOTING')}}</span>
          <span class="stamp warn">⚡ ${{speedup.toLocaleString()}}× HUMAN SPEED</span>
        </div>
      </div>

      <div class="conduit-box">
        <div class="conduit-hd">
          <span>▲ LIVE INTELLIGENCE INFLOW CONDUIT // ${{TEL.sources_online||0}}/${{TEL.sources_total||STR.length}} STREAMS ONLINE · ${{totalItems.toLocaleString()}} PRIMARY RECORDS SCANNED IN ${{(TEL.parallel_ingest_ms||0).toFixed(0)}}MS</span>
          <span>BOT COUPLING: ${{esc((CP.coupled_at||'AWAITING PASS').slice(0,19).replace('T',' '))}} UTC</span>
        </div>
        <canvas id="stavka-inflow" style="width:100%;height:265px;display:block;background:#141210"></canvas>
        <div class="src-strip">
          <button class="src-pill ${{state.oracleSrc==='ALL'?'active':''}}" onclick="setOracleSrc('ALL')">ALL SOURCES (${{totalItems}})</button>
          ${{STR.map(st => {{
            const c = st.status==='OK' ? '#2DD4BF' : (st.status==='WARN' ? '#D99B16' : '#CC2920');
            return `<button class="src-pill ${{state.oracleSrc===st.id?'active':''}}" onclick="setOracleSrc('${{esc(st.id)}}')"><span class="src-dot" style="background:${{c}}"></span>${{esc(st.label)}} (${{st.items}})</button>`;
          }}).join('')}}
        </div>
        ${{activeStream ? `<div class="mono" style="padding:7px 14px;background:#221E1A;color:#EDE6D6;font-size:11px;border-top:2px solid #D99B16"><b>[${{esc(activeStream.kind)}}] ${{esc(activeStream.label)}}:</b> ${{activeStream.items}} records · ${{activeStream.latency_ms}}ms · STATUS=${{esc(activeStream.status)}} // LATEST: <span style="color:#D99B16">${{esc(activeStream.latest)}}</span></div>` : ''}}
      </div>

      <div class="mini-stats" style="grid-template-columns:repeat(6,1fr);margin-bottom:12px">
        <div class="ms"><div class="lbl">US Net Liquidity</div><div class="v">${{M.net_liq_b != null ? '$'+(M.net_liq_b/1000).toFixed(2)+'T' : '—'}}</div></div>
        <div class="ms"><div class="lbl">Fed Hike (Poly)</div><div class="v" style="color:var(--red)">${{P.fed_hike_prob != null ? (P.fed_hike_prob*100).toFixed(1)+'%' : '—'}}</div></div>
        <div class="ms"><div class="lbl">Geo Risk (Poly)</div><div class="v" style="color:var(--red)">${{P.geopolitical_escalation_prob != null ? (P.geopolitical_escalation_prob*100).toFixed(1)+'%' : '—'}}</div></div>
        <div class="ms"><div class="lbl">WTI / VIX</div><div class="v">${{M.wti_oil != null ? '$'+Number(M.wti_oil).toFixed(1) : '—'}} / ${{M.vix != null ? Number(M.vix).toFixed(1) : '—'}}</div></div>
        <div class="ms"><div class="lbl">Real 10Y / HY OAS</div><div class="v">${{M.dfii10 != null ? Number(M.dfii10).toFixed(2)+'%' : '—'}} / ${{M.hy_oas != null ? Number(M.hy_oas).toFixed(2)+'%' : '—'}}</div></div>
        <div class="ms"><div class="lbl">Brier Audit Gate</div><div class="v" style="color:var(--teal)">${{BR.mean_brier_score != null ? BR.mean_brier_score : (BR.pending_predictions||0)+' PEND'}}</div></div>
      </div>

      <div class="card" style="margin-bottom:14px">
        <div class="card-hd">
          <div class="sec-title"><span class="sec-num red">AI</span> GENERAL STAFF DIALECTICAL DIRECTIVE // SCOUT + RED-TEAM + CHIEF</div>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            <span class="tag ${{AI.mode==='live_llm'?'on':'ochre'}}">${{AI.mode==='live_llm'?'LIVE AI AGENT':'DETERMINISTIC'}}: ${{esc(AI.model||'engine')}}</span>
            <span class="tag">${{Math.round(AI.ai_latency_ms||0)}}MS · $${{Number(AI.cost_usd||0).toFixed(4)}} · ${{AI.human_minutes_equivalent||0}} MIN HUMAN EQUIV</span>
          </div>
        </div>
        <div class="ai-banner">★ ${{esc(AI.headline_directive || 'AWAITING GENERAL STAFF BRIEFING')}}</div>
        ${{flags.length ? `<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px">${{flags.map(fl=>`<span class="tag ochre">⚡ ${{esc(fl)}}</span>`).join('')}}</div>` : ''}}
        <div class="grid3">
          <div style="border:2px solid var(--ink);padding:10px;background:var(--paper)">
            <div class="mono" style="font-size:10.5px;font-weight:700;color:var(--teal);margin-bottom:6px">01 // SCOUT RECONNAISSANCE</div>
            ${{(AI.scout_findings||[]).map(f => `<div style="font-size:11.5px;margin-bottom:5px;line-height:1.35">▸ ${{esc(f)}}</div>`).join('')}}
          </div>
          <div style="border:2px solid var(--ink);padding:10px;background:var(--ochre-tint)">
            <div class="mono" style="font-size:10.5px;font-weight:700;color:var(--ink);margin-bottom:6px">02 // HIDDEN 2ND-ORDER SHOCK (MISSED BY FT)</div>
            <div style="font-size:12px;line-height:1.4;font-weight:600">${{esc(AI.hidden_second_order_risk || '—')}}</div>
          </div>
          <div style="border:2px solid var(--ink);padding:10px;background:var(--red-tint)">
            <div class="mono" style="font-size:10.5px;font-weight:700;color:var(--red);margin-bottom:6px">03 // RED-TEAM ATTACK & COMMAND POSTURE</div>
            <div style="font-size:11.5px;margin-bottom:6px;line-height:1.35"><b>COUNTER-THESIS:</b> ${{esc(AI.red_team_attack || '—')}}</div>
            <div class="mono" style="font-size:10.5px;padding-top:5px;border-top:1.5px solid var(--ink);color:var(--teal)"><b>POSTURE:</b> ${{esc(AI.command_posture || '—')}}</div>
          </div>
        </div>
      </div>

      <div class="grid2" style="margin-bottom:14px">
        <div class="card">
          <div class="card-hd"><div class="sec-title"><span class="sec-num">MAP</span> LIVE COUPLING: ORACLE → APEXSTACK → ALPACA</div><span class="tag ${{coupledOk?'on':'ochre'}}">OOS SHARPE 1.45</span></div>
          <table>
            <thead><tr><th>ETF</th><th class="num">CAUSAL</th><th class="num">SHIELD TILT</th><th class="num">RAW → FINAL WT</th><th class="num">LIVE HELD ($)</th></tr></thead>
            <tbody>
              ${{cmRows.map(([sym, info]) => {{
                const sc = Number(info.score || 0);
                const col = sc >= 0 ? 'var(--teal)' : 'var(--red)';
                const tr = (CP.tilts_applied || {{}})[sym] || {{}};
                const held = posBySym[sym];
                const rawTxt = tr.raw != null ? (tr.raw*100).toFixed(1)+'%' : (sym==='SGOV' ? (ap.sgov_weight*100).toFixed(1)+'%' : '0.0%');
                const finTxt = tr.final != null ? (tr.final*100).toFixed(1)+'%' : rawTxt;
                return `<tr>
                  <td class="mono" style="font-weight:700">${{esc(sym)}}</td>
                  <td class="num" style="color:${{col}};font-weight:700">${{sc>=0?'+':''}}${{sc.toFixed(0)}}</td>
                  <td class="num">${{Number(info.defensive_tilt||1).toFixed(2)}}×</td>
                  <td class="num">${{rawTxt}} → <b>${{finTxt}}</b></td>
                  <td class="num" style="color:${{held?'var(--teal)':'var(--muted)'}};font-weight:${{held?'700':'400'}}">${{held ? fmtUSD(held.cost_basis_usd) : '—'}}</td>
                </tr>`;
              }}).join('')}}
            </tbody>
          </table>
        </div>

        <div class="card">
          <div class="card-hd"><div class="sec-title"><span class="sec-num red">FUT</span> WORLD-FUTURE SCENARIO TREE (100.0%) & POLYMARKET</div></div>
          ${{ST.map(s => `<div style="padding:5px 0;border-bottom:1.5px dashed var(--ink);font-size:11.5px">
            <div style="display:flex;justify-content:space-between;font-weight:700"><span>${{esc(s.label)}}</span><span class="mono" style="color:var(--red)">${{s.probability_pct}}%</span></div>
            <div class="mono" style="font-size:10px;color:var(--muted)">${{esc(s.expression)}} // TRIPWIRE: ${{esc(s.tripwire)}}</div>
          </div>`).join('')}}
          <div class="mono" style="font-size:10.5px;font-weight:700;margin:10px 0 5px;color:var(--ink)">LIVE POLYMARKET POLITICAL-MACRO ODDS (TOP BY 24H VOL)</div>
          ${{(P.top_markets||[]).slice(0,4).map(m => `<div style="display:flex;justify-content:space-between;gap:8px;padding:4px 0;border-bottom:1px solid #CFC6B4;font-size:11px">
            <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${{esc(m.question)}}</span>
            <span class="mono" style="font-weight:700;color:var(--red);white-space:nowrap">${{(Number(m.yes_prob||0)*100).toFixed(1)}}% ($${{Math.round(Number(m.volume_24h||0)/1000)}}k)</span>
          </div>`).join('')}}
        </div>
      </div>

      ${{CH.length ? `<div class="card">
        <div class="card-hd"><div class="sec-title"><span class="sec-num">4-HOP</span> INDIRECT CAUSAL INTELLIGENCE CHAINS & FALSIFIABLE TRIPWIRES</div><span class="mono" style="font-size:10.5px;font-weight:700">TIER-1 PROMOTION GATE: N≥30 · BRIER≤0.22 (NOW: ${{BR.pending_predictions||0}} PENDING)</span></div>
        <div class="grid3">
          ${{CH.slice(0,3).map(ch => `<div style="border:2px solid var(--ink);padding:10px;background:var(--paper)">
            <div style="display:flex;justify-content:space-between;gap:6px;margin-bottom:6px">
              <b style="font-size:11.5px;line-height:1.25">${{esc(ch.title)}}</b>
              <span class="tag on">${{Math.round((ch.confidence||0.6)*100)}}%</span>
            </div>
            ${{(ch.hops||[]).map(h => `<div style="font-size:11px;margin-bottom:4px;line-height:1.3">▸ ${{esc(h)}}</div>`).join('')}}
            <div class="mono" style="font-size:10px;color:var(--red);margin-top:6px;padding-top:4px;border-top:1.5px solid var(--ink)"><b>RED-TEAM:</b> ${{esc(ch.red_team||'')}}</div>
            <div class="mono" style="font-size:10px;color:var(--teal);margin-top:3px"><b>TRIPWIRE:</b> ${{esc(ch.tripwire||'')}}</div>
          </div>`).join('')}}
        </div>
      </div>` : ''}}`;
    }})()}}
  </div>

  <div class="tab-pane ${{state.tab==='intel'?'active':''}}">
    <div class="card" style="margin-bottom:14px">
      <div class="card-hd"><div class="sec-title"><span class="sec-num">SYS</span> SYSTEMD SERVICES & WATCHDOG</div><span class="mono" style="font-size:10.5px;font-weight:700">EVENTS: ${{(S.intel_health.events||0).toLocaleString()}} // NEWS AGE: ${{Math.round((S.news_health.detail||{{}}).age_seconds||0)}}S</span></div>
      <div class="unit-grid">${{(S.systemd_units||[]).map(u => `<div class="unit"><div><div class="mono" style="font-size:11.5px;font-weight:700">${{esc(u.unit.replace('.service',''))}}</div><div style="font-size:9.5px;color:var(--muted);text-transform:uppercase" class="mono">${{esc(u.kind)}}</div></div><span class="tag ${{u.healthy?'on':'red'}}">${{esc(u.state)}}</span></div>`).join('')}}</div>
    </div>
    <div class="card">
      <div class="card-hd">
        <div class="sec-title"><span class="sec-num red">NEWS</span> LIVE PRIMARY LAW, CENTRAL BANK & MARKET DISPATCH (${{hFiltered.length}})</div>
        <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">
          <div class="seg">${{srcs.map(s=>`<button class="${{state.newsSrc===s?'active':''}}" onclick="setNewsSrc('${{esc(s)}}')">${{esc(s)}}</button>`).join('')}}</div>
          <input class="search" placeholder="FILTER DISPATCHES..." value="${{esc(state.newsQ)}}" oninput="setNewsQ(this.value)" />
        </div>
      </div>
      <div class="news-list">${{hFiltered.slice(0,30).map(h => `<div class="news-item"><div><span class="tag ochre" style="margin-right:7px">${{esc(h.source)}}</span>${{h.url?`<a href="${{esc(h.url)}}" target="_blank" rel="noopener">${{esc(h.title)}}</a>`:esc(h.title)}}</div><span class="mono" style="font-size:10.5px;color:var(--muted);white-space:nowrap">${{esc(h.ts.slice(5,16).replace('T',' '))}}</span></div>`).join('') || '<div style="padding:12px;color:var(--muted)" class="mono">NO MATCHING DISPATCHES</div>'}}</div>
    </div>
  </div>`;
  renderChart();
  startStavkaConduit();
}}

function startStavkaConduit() {{
  if (_conduitRaf) {{ cancelAnimationFrame(_conduitRaf); _conduitRaf = null; }}
  const cvs = document.getElementById('stavka-inflow');
  if (!cvs || state.tab !== 'oracle') return;
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const rect = cvs.getBoundingClientRect();
  const W = Math.max(820, rect.width || 1100), H = 265;
  cvs.width = W * dpr; cvs.height = H * dpr;
  const ctx = cvs.getContext('2d');
  ctx.scale(dpr, dpr);

  const O = S.sovereign_oracle || {{}};
  const streams = (O.inflow_streams || []).slice(0, 9);
  const F = O.forces || {{}};
  const AI = O.ai_general_staff || {{}};
  const CP = (S.apex || {{}}).oracle_coupling || {{}};
  const a = S.account || {{}};

  const packets = [];
  streams.forEach((st, idx) => {{
    const n = st.status === 'OK' ? 3 : (st.status === 'WARN' ? 1 : 0);
    for (let k = 0; k < n; k++) {{
      packets.push({{ srcIdx: idx, phase: (k / Math.max(1, n)) + (idx * 0.13) % 1, speed: 0.0055 + (idx % 3) * 0.0014, stage: 0 }});
    }}
  }});
  for (let k = 0; k < 6; k++) {{
    packets.push({{ srcIdx: k % 2, phase: k / 6, speed: 0.007, stage: 1 }});
    packets.push({{ srcIdx: k % 2, phase: (k + 0.5) / 6, speed: 0.0075, stage: 2 }});
  }}

  function frame() {{
    if (!document.getElementById('stavka-inflow') || state.tab !== 'oracle') return;
    ctx.clearRect(0, 0, W, H);

    ctx.strokeStyle = 'rgba(237,230,214,0.06)';
    ctx.lineWidth = 1;
    for (let gx = 0; gx < W; gx += 40) {{ ctx.beginPath(); ctx.moveTo(gx, 0); ctx.lineTo(gx, H); ctx.stroke(); }}
    for (let gy = 0; gy < H; gy += 40) {{ ctx.beginPath(); ctx.moveTo(0, gy); ctx.lineTo(W, gy); ctx.stroke(); }}

    const leftX = 16, srcW = Math.min(235, W * 0.22);
    const brainX = W * 0.34, brainW = W * 0.19, brainY = 26, brainH = H - 52;
    const aiX = W * 0.58, aiW = W * 0.17, aiY = 26, aiH = H - 52;
    const outX = W * 0.80, outW = W - outX - 16;
    const botY = 24, botH = 104, brY = 144, brH = 96;

    const rowH = (H - 24) / Math.max(1, streams.length);
    const srcAnchors = streams.map((st, i) => {{
      const y = 12 + i * rowH + rowH / 2;
      const sel = state.oracleSrc === 'ALL' || state.oracleSrc === st.id;
      const col = st.status === 'OK' ? '#2DD4BF' : (st.status === 'WARN' ? '#D99B16' : '#CC2920');

      ctx.strokeStyle = sel ? (st.status === 'ERR' ? 'rgba(204,41,32,0.5)' : 'rgba(217,155,22,0.42)') : 'rgba(237,230,214,0.1)';
      ctx.lineWidth = sel ? 1.8 : 1;
      const midX = (leftX + srcW + brainX) / 2;
      ctx.beginPath();
      ctx.moveTo(leftX + srcW, y);
      ctx.bezierCurveTo(midX, y, midX, brainY + brainH * ((i + 0.5) / Math.max(1, streams.length)), brainX, brainY + brainH * ((i + 0.5) / Math.max(1, streams.length)));
      ctx.stroke();

      ctx.fillStyle = sel ? '#221E1A' : '#181614';
      ctx.strokeStyle = sel ? col : '#3B352F';
      ctx.lineWidth = sel ? 2 : 1;
      ctx.fillRect(leftX, y - 11, srcW, 22);
      ctx.strokeRect(leftX, y - 11, srcW, 22);
      ctx.fillStyle = col;
      ctx.fillRect(leftX + 4, y - 4, 6, 8);
      ctx.fillStyle = '#EDE6D6';
      ctx.font = 'bold 10px "DejaVu Sans Mono", monospace';
      ctx.fillText((st.label || '').slice(0, 21), leftX + 15, y + 3.5);
      ctx.fillStyle = col;
      ctx.textAlign = 'right';
      ctx.fillText(String(st.items || 0), leftX + srcW - 6, y + 3.5);
      ctx.textAlign = 'left';
      return {{ x0: leftX + srcW, y0: y, x1: brainX, y1: brainY + brainH * ((i + 0.5) / Math.max(1, streams.length)), col, sel }};
    }});

    ctx.strokeStyle = 'rgba(204,41,32,0.7)'; ctx.lineWidth = 2.5;
    ctx.beginPath(); ctx.moveTo(brainX + brainW, H / 2); ctx.lineTo(aiX, H / 2); ctx.stroke();
    ctx.strokeStyle = 'rgba(45,212,191,0.75)'; ctx.lineWidth = 2.5;
    ctx.beginPath(); ctx.moveTo(aiX + aiW, H * 0.36); ctx.lineTo(outX, botY + botH / 2); ctx.stroke();
    ctx.strokeStyle = 'rgba(217,155,22,0.65)'; ctx.lineWidth = 2;
    ctx.beginPath(); ctx.moveTo(aiX + aiW, H * 0.68); ctx.lineTo(outX, brY + brH / 2); ctx.stroke();

    packets.forEach(p => {{
      p.phase = (p.phase + p.speed) % 1;
      const t = p.phase;
      if (p.stage === 0) {{
        const a0 = srcAnchors[p.srcIdx];
        if (!a0 || !a0.sel) return;
        const mx = (a0.x0 + a0.x1) / 2;
        const mt = 1 - t;
        const px = mt*mt*mt*a0.x0 + 3*mt*mt*t*mx + 3*mt*t*t*mx + t*t*t*a0.x1;
        const py = mt*mt*mt*a0.y0 + 3*mt*mt*t*a0.y0 + 3*mt*t*t*a0.y1 + t*t*t*a0.y1;
        ctx.fillStyle = a0.col;
        ctx.fillRect(px - 3, py - 3, 6, 6);
      }} else if (p.stage === 1) {{
        const px = brainX + brainW + t * (aiX - (brainX + brainW));
        ctx.fillStyle = '#CC2920';
        ctx.fillRect(px - 4, H / 2 - 4, 8, 8);
      }} else {{
        const toBot = p.srcIdx === 0;
        const sy = toBot ? H * 0.36 : H * 0.68;
        const ey = toBot ? (botY + botH / 2) : (brY + brH / 2);
        const px = aiX + aiW + t * (outX - (aiX + aiW));
        const py = sy + t * (ey - sy);
        ctx.fillStyle = toBot ? '#2DD4BF' : '#D99B16';
        ctx.fillRect(px - 4, py - 4, 8, 8);
      }}
    }});

    ctx.fillStyle = '#1E1B18'; ctx.strokeStyle = '#CC2920'; ctx.lineWidth = 2.5;
    ctx.fillRect(brainX, brainY, brainW, brainH); ctx.strokeRect(brainX, brainY, brainW, brainH);
    ctx.fillStyle = '#CC2920'; ctx.fillRect(brainX, brainY, brainW, 24);
    ctx.fillStyle = '#EDE6D6'; ctx.font = 'bold 11px "DejaVu Sans Mono", monospace';
    ctx.fillText('5-FORCE BRAIN', brainX + 10, brainY + 16);
    const fList = [
      ['LIQ', Number(F.liquidity || 0)],
      ['GRW', Number(F.growth_credit || 0)],
      ['INF', Number(F.inflation_energy || 0)],
      ['POL', Number(F.policy_stance || 0)],
      ['GEO', Number(F.geopolitics_law || 0)],
    ];
    fList.forEach(([k, v], idx) => {{
      const fy = brainY + 42 + idx * 32;
      ctx.fillStyle = '#B9B09E'; ctx.font = 'bold 10px "DejaVu Sans Mono", monospace';
      ctx.fillText(k, brainX + 10, fy);
      const bx = brainX + 42, bw = brainW - 86;
      ctx.fillStyle = '#2C2722'; ctx.fillRect(bx, fy - 8, bw, 10);
      const mid = bx + bw / 2;
      const len = Math.min(bw / 2, Math.abs(v) * (bw / 2));
      ctx.fillStyle = (k === 'GEO' ? '#CC2920' : (v >= 0 ? '#2DD4BF' : '#CC2920'));
      ctx.fillRect(v >= 0 ? mid : (mid - len), fy - 8, len, 10);
      ctx.fillStyle = '#EDE6D6'; ctx.textAlign = 'right';
      ctx.fillText((v >= 0 ? '+' : '') + v.toFixed(2), brainX + brainW - 8, fy);
      ctx.textAlign = 'left';
    }});

    ctx.fillStyle = '#1E1B18'; ctx.strokeStyle = '#D99B16'; ctx.lineWidth = 2.5;
    ctx.fillRect(aiX, aiY, aiW, aiH); ctx.strokeRect(aiX, aiY, aiW, aiH);
    ctx.fillStyle = '#D99B16'; ctx.fillRect(aiX, aiY, aiW, 24);
    ctx.fillStyle = '#141210'; ctx.font = 'bold 11px "DejaVu Sans Mono", monospace';
    ctx.fillText('AI GENERAL STAFF', aiX + 8, aiY + 16);
    const aiLines = [
      ['MODE', (AI.mode || 'det').toUpperCase(), '#2DD4BF'],
      ['SPEED', (AI.speedup_vs_human || 1) + '× HUMAN', '#D99B16'],
      ['SCAN', (AI.items_scanned || 0) + ' DOCS', '#EDE6D6'],
      ['COST', '$' + Number(AI.cost_usd || 0).toFixed(4), '#EDE6D6'],
      ['CHAINS', String((O.multi_hop_chains || []).length) + ' × 4-HOP', '#CC2920'],
    ];
    aiLines.forEach(([k, val, c], idx) => {{
      const ly = aiY + 48 + idx * 31;
      ctx.fillStyle = '#9E9689'; ctx.font = 'bold 9.5px "DejaVu Sans Mono", monospace';
      ctx.fillText(k, aiX + 10, ly);
      ctx.fillStyle = c; ctx.font = 'bold 11px "DejaVu Sans Mono", monospace';
      ctx.fillText(val, aiX + 10, ly + 13);
    }});

    ctx.fillStyle = '#142925'; ctx.strokeStyle = '#2DD4BF'; ctx.lineWidth = 2.5;
    ctx.fillRect(outX, botY, outW, botH); ctx.strokeRect(outX, botY, outW, botH);
    ctx.fillStyle = '#1B5E54'; ctx.fillRect(outX, botY, outW, 22);
    ctx.fillStyle = '#EDE6D6'; ctx.font = 'bold 10.5px "DejaVu Sans Mono", monospace';
    ctx.fillText('LIVE BOT EXECUTION', outX + 8, botY + 15);
    ctx.fillStyle = '#2DD4BF'; ctx.font = 'bold 13px "DejaVu Sans Mono", monospace';
    ctx.fillText(fmtUSD(a.equity || 0), outX + 8, botY + 44);
    ctx.fillStyle = '#EDE6D6'; ctx.font = '10px "DejaVu Sans Mono", monospace';
    ctx.fillText(CP.coupled ? '● SHIELD COUPLED' : '○ SYNCING CYCLE', outX + 8, botY + 64);
    ctx.fillStyle = '#D99B16';
    ctx.fillText('SGOV 80% · XLE 3.1%', outX + 8, botY + 84);

    const br = O.brier_scorecard || {{}};
    ctx.fillStyle = '#221C14'; ctx.strokeStyle = '#D99B16'; ctx.lineWidth = 2.5;
    ctx.fillRect(outX, brY, outW, brH); ctx.strokeRect(outX, brY, outW, brH);
    ctx.fillStyle = '#D99B16'; ctx.fillRect(outX, brY, outW, 22);
    ctx.fillStyle = '#141210'; ctx.font = 'bold 10.5px "DejaVu Sans Mono", monospace';
    ctx.fillText('BRIER SELF-AUDIT', outX + 8, brY + 15);
    ctx.fillStyle = '#EDE6D6'; ctx.font = 'bold 11px "DejaVu Sans Mono", monospace';
    ctx.fillText('PENDING: ' + (br.pending_predictions || 0), outX + 8, brY + 44);
    ctx.fillStyle = '#2DD4BF'; ctx.font = '10px "DejaVu Sans Mono", monospace';
    ctx.fillText('RESOLVED: ' + (br.resolved_predictions || 0) + ' / 30', outX + 8, brY + 64);
    ctx.fillStyle = '#B9B09E';
    ctx.fillText('GATE: BRIER ≤ 0.22', outX + 8, brY + 82);

    _conduitRaf = requestAnimationFrame(frame);
  }}
  frame();
}}

window.setChart = m => {{ state.chartMode = m; render(); }};
window.setTab = t => {{ state.tab = t; render(); }};
window.selEng = e => {{ state.selEngine = e; render(); }};
window.toggleDust = v => {{ state.hideDust = v; render(); }};
window.sortPos = k => {{ state.sortDir = state.sortKey === k ? -state.sortDir : -1; state.sortKey = k; render(); }};
window.setNewsSrc = s => {{ state.newsSrc = s; render(); }};
window.setNewsQ = q => {{ state.newsQ = q; render(); }};
window.setOracleSrc = s => {{ state.oracleSrc = s; render(); }};
window.addEventListener('keydown', e => {{
  if (document.activeElement?.tagName === 'INPUT') return;
  if (e.key === '1') setTab('positions');
  if (e.key === '2') setTab('oracle');
  if (e.key === '3') setTab('venues');
  if (e.key === '4') setTab('intel');
}});
setInterval(() => {{ const el = document.getElementById('mkt-clk'); if (el) {{ const c = marketCountdown(); el.className = 'stamp ' + c.cls; el.textContent = c.text; }} }}, 1000);
render();
</script>
</body>
</html>"""


def render() -> None:
    import streamlit as st
    import streamlit.components.v1 as components

    st.set_page_config(
        page_title="FINANCEBOT APEX // CONSTRUCTIVIST DESK",
        page_icon="▲",
        layout="wide",
        initial_sidebar_state="collapsed",
    )
    st.markdown(
        "<style>#MainMenu,header,footer,[data-testid='stToolbar'],[data-testid='stDecoration']{display:none!important}"
        ".block-container{padding:0!important;max-width:100%!important}"
        "html,body,[data-testid='stAppViewContainer']{background:#EDE6D6!important;overflow-x:hidden}</style>",
        unsafe_allow_html=True,
    )
    snap = load_dashboard_snapshot(_REPO_ROOT)
    components.html(build_command_center_html(snap), height=1500, scrolling=True)


if __name__ == "__main__":
    render()
