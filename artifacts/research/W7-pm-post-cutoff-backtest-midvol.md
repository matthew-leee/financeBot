# Post-Cutoff Polymarket Backtest Report (SPEC-W7-06k)

- **Generated (UTC):** `2026-12-08T00:22:03.624037+00:00`
- **Data provenance:** `real_market_history` (dataset SHA-256: `d8c907f81e46e0b5`)
- **Reproducibility SHA-256:** `18696cba142d1a35`
- **Models tested:** `deepseek/deepseek-v4.1-flash-1017`, `meta/muse-ember`
- **Modes tested:** `blind_prior`
- **Total OpenRouter spend:** `$0.12573213` / `$0.45` cap (halted on cap: `False`, live ledger untouched: `True`)
- **Anti-leakage audit:** `odds_seen=False` on every call; `0` pre-cutoff/invalid markets blocked; `15` call/parse errors.

## Hard Release-Date Floors (Leakage Prevention)

| Model | OpenRouter Release (UTC) | Hard Cutoff Floor (UTC) |
|---|---|---|
| `deepseek/deepseek-v4.1-flash-1017` | `2026-10-17T08:27:04+00:00` | `2026-10-18T00:00:00+00:00` |
| `meta/muse-ember` | `2026-11-09T18:07:28+00:00` | `2026-11-10T00:00:00+00:00` |

## Mode: `blind_prior`

| Forecaster | N | Bets | Mean Brier (↓) | Market Brier | BSS (↑) | BSS 95% CI | Net Paper PnL ($) | Fees ($) | AI Cost ($) | ECE (↓) |
|---|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|
| `deepseek/deepseek-v4.1-flash-1017` | 145 | 111 | 0.2679 | 0.2854 | +0.0614 | [-0.0779, +0.1887] | +2242.46 | 23.43 | 0.06684 | 0.1619 |
| `meta/muse-ember` | 160 | 124 | 0.2424 | 0.2718 | +0.1079 | [+0.0127, +0.1971] | +2378.37 | 24.79 | 0.05889 | 0.1326 |
| `naive_50pct` | 160 | 0 | 0.2500 | 0.2718 | +0.0801 | [-0.0924, +0.2192] | +0.00 | 0.00 | 0.00000 | 0.1000 |
| `market_crowd` | 160 | 0 | 0.2718 | 0.2718 | +0.0000 | [+0.0000, +0.0000] | +0.00 | 0.00 | 0.00000 | 0.1719 |

### Paired Day-Blocked Bootstrap: `deepseek/deepseek-v4.1-flash-1017` minus `meta/muse-ember`

- **Matched markets:** `145` across `24` decision day(s)
- **Brier diff (A − B, negative favors A):** `+0.0159` (95% CI `[-0.0013, +0.0330]`, P(A better Brier) = `3.1%`)
- **BSS diff (A − B, positive favors A):** `-0.0558` (95% CI `[-0.1157, +0.0044]`)
- **Net Paper PnL diff (A − B):** `$-47.87` (95% CI `[$-487.05, $+360.58]`, P(A better PnL) = `43.6%`)

### Topic Breakdown

| Topic | Model | N | Bets | Mean Brier | Market Brier | BSS | Net PnL ($) |
|---|---|---:|---:|---:|---:|---:|---:|
| `crypto` | `deepseek/deepseek-v4.1-flash-1017` | 34 | 33 | 0.2853 | 0.3713 | +0.2317 | +1864.86 |
| `crypto` | `meta/muse-ember` | 47 | 46 | 0.2673 | 0.3130 | +0.1460 | +1621.54 |
| `macro_politics_tech` | `deepseek/deepseek-v4.1-flash-1017` | 3 | 2 | 0.2364 | 0.1063 | -1.2246 | -17.86 |
| `macro_politics_tech` | `meta/muse-ember` | 3 | 3 | 0.1507 | 0.1063 | -0.4176 | -25.24 |
| `other` | `deepseek/deepseek-v4.1-flash-1017` | 36 | 25 | 0.2272 | 0.2484 | +0.0853 | +214.68 |
| `other` | `meta/muse-ember` | 38 | 27 | 0.2079 | 0.2355 | +0.1173 | +288.65 |
| `sports_esports` | `deepseek/deepseek-v4.1-flash-1017` | 72 | 51 | 0.2814 | 0.2709 | -0.0386 | +180.78 |
| `sports_esports` | `meta/muse-ember` | 72 | 48 | 0.2483 | 0.2709 | +0.0834 | +493.42 |

## What Remains Unproven (Honesty Disclosures)

- **L2 Orderbook Depth (`book_depth_reconstructed=False`):** CLOB prices-history provides hourly historical prices, not full L2 orderbook depth; conservative adverse spread haircut (+200 bps) + quadratic taker fees are used as a proxy.
- **Live Graduation Gate (`graduation_gate_bypassed=False`):** Offline historical backtest is research evidence only and cannot bypass live forward paper scoring or src/venues/graduation_gate.py.
- **Regime Generalization:** Post-Nov-10 window reflects recent resolved markets only; edge can decay or flip across market regimes.
