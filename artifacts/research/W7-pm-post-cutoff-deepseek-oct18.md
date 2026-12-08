# Post-Cutoff Polymarket Backtest Report (SPEC-W7-06k)

- **Generated (UTC):** `2026-12-07T23:54:17.832341+00:00`
- **Data provenance:** `real_market_history` (dataset SHA-256: `15a5bd6352234b53`)
- **Reproducibility SHA-256:** `0c1ecfb8b095cbc1`
- **Models tested:** `deepseek/deepseek-v4.1-flash-1017`
- **Modes tested:** `blind_prior`
- **Total OpenRouter spend:** `$0.00494770` / `$0.15` cap (halted on cap: `False`, live ledger untouched: `True`)
- **Anti-leakage audit:** `odds_seen=False` on every call; `0` pre-cutoff/invalid markets blocked; `1` call/parse errors.

## Hard Release-Date Floors (Leakage Prevention)

| Model | OpenRouter Release (UTC) | Hard Cutoff Floor (UTC) |
|---|---|---|
| `deepseek/deepseek-v4.1-flash-1017` | `2026-10-17T08:27:04+00:00` | `2026-10-18T00:00:00+00:00` |

## Mode: `blind_prior`

| Forecaster | N | Bets | Mean Brier (↓) | Market Brier | BSS (↑) | BSS 95% CI | Net Paper PnL ($) | Fees ($) | AI Cost ($) | ECE (↓) |
|---|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|
| `deepseek/deepseek-v4.1-flash-1017` | 21 | 17 | 0.2534 | 0.2174 | -0.1657 | [-0.4500, +0.0422] | -103.47 | 4.01 | 0.00495 | 0.2052 |
| `naive_50pct` | 21 | 0 | 0.2500 | 0.2174 | -0.1500 | [-0.5360, +0.1186] | +0.00 | 0.00 | 0.00000 | 0.0714 |
| `market_crowd` | 21 | 0 | 0.2174 | 0.2174 | +0.0000 | [+0.0000, +0.0000] | +0.00 | 0.00 | 0.00000 | 0.2662 |

### Topic Breakdown

| Topic | Model | N | Bets | Mean Brier | Market Brier | BSS | Net PnL ($) |
|---|---|---:|---:|---:|---:|---:|---:|
| `other` | `deepseek/deepseek-v4.1-flash-1017` | 9 | 8 | 0.2652 | 0.1614 | -0.6427 | -106.13 |
| `sports_esports` | `deepseek/deepseek-v4.1-flash-1017` | 12 | 9 | 0.2446 | 0.2594 | +0.0569 | +2.66 |

## What Remains Unproven (Honesty Disclosures)

- **L2 Orderbook Depth (`book_depth_reconstructed=False`):** CLOB prices-history provides hourly historical prices, not full L2 orderbook depth; conservative adverse spread haircut (+200 bps) + quadratic taker fees are used as a proxy.
- **Live Graduation Gate (`graduation_gate_bypassed=False`):** Offline historical backtest is research evidence only and cannot bypass live forward paper scoring or src/venues/graduation_gate.py.
- **Regime Generalization:** Post-Nov-10 window reflects recent resolved markets only; edge can decay or flip across market regimes.
