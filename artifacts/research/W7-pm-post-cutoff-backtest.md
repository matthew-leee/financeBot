# Post-Cutoff Polymarket Backtest Report (SPEC-W7-06k)

- **Generated (UTC):** `2026-12-07T23:54:12.939930+00:00`
- **Data provenance:** `real_market_history` (dataset SHA-256: `67998b61f9ad670d`)
- **Reproducibility SHA-256:** `be0d7c09975b856f`
- **Models tested:** `deepseek/deepseek-v4.1-flash-1017`, `meta/muse-ember`
- **Modes tested:** `blind_prior`
- **Total OpenRouter spend:** `$0.11591981` / `$0.80` cap (halted on cap: `False`, live ledger untouched: `True`)
- **Anti-leakage audit:** `odds_seen=False` on every call; `0` pre-cutoff/invalid markets blocked; `16` call/parse errors.

## Hard Release-Date Floors (Leakage Prevention)

| Model | OpenRouter Release (UTC) | Hard Cutoff Floor (UTC) |
|---|---|---|
| `deepseek/deepseek-v4.1-flash-1017` | `2026-10-17T08:27:04+00:00` | `2026-10-18T00:00:00+00:00` |
| `meta/muse-ember` | `2026-11-09T18:07:28+00:00` | `2026-11-10T00:00:00+00:00` |

## Mode: `blind_prior`

| Forecaster | N | Bets | Mean Brier (↓) | Market Brier | BSS (↑) | BSS 95% CI | Net Paper PnL ($) | Fees ($) | AI Cost ($) | ECE (↓) |
|---|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|
| `deepseek/deepseek-v4.1-flash-1017` | 155 | 126 | 0.2678 | 0.2406 | -0.1128 | [-0.2806, +0.0308] | +503.04 | 31.71 | 0.05322 | 0.1581 |
| `meta/muse-ember` | 171 | 130 | 0.2336 | 0.2295 | -0.0180 | [-0.1398, +0.0849] | +682.78 | 32.54 | 0.06050 | 0.0875 |
| `naive_50pct` | 171 | 0 | 0.2500 | 0.2295 | -0.0893 | [-0.2703, +0.0502] | +0.00 | 0.00 | 0.00000 | 0.0965 |
| `market_crowd` | 171 | 0 | 0.2295 | 0.2295 | +0.0000 | [+0.0000, +0.0000] | +0.00 | 0.00 | 0.00000 | 0.0998 |

### Paired Day-Blocked Bootstrap: `deepseek/deepseek-v4.1-flash-1017` minus `meta/muse-ember`

- **Matched markets:** `155` across `22` decision day(s)
- **Brier diff (A − B, negative favors A):** `+0.0223` (95% CI `[+0.0039, +0.0405]`, P(A better Brier) = `0.9%`)
- **BSS diff (A − B, positive favors A):** `-0.0925` (95% CI `[-0.1801, -0.0144]`)
- **Net Paper PnL diff (A − B):** `$-208.37` (95% CI `[$-834.85, $+369.44]`, P(A better PnL) = `26.6%`)

### Topic Breakdown

| Topic | Model | N | Bets | Mean Brier | Market Brier | BSS | Net PnL ($) |
|---|---|---:|---:|---:|---:|---:|---:|
| `crypto` | `deepseek/deepseek-v4.1-flash-1017` | 19 | 18 | 0.3442 | 0.3151 | -0.0924 | +384.65 |
| `crypto` | `meta/muse-ember` | 33 | 28 | 0.2223 | 0.2275 | +0.0229 | +248.06 |
| `macro_politics_tech` | `deepseek/deepseek-v4.1-flash-1017` | 8 | 8 | 0.6105 | 0.2777 | -1.1986 | -74.59 |
| `macro_politics_tech` | `meta/muse-ember` | 8 | 7 | 0.5194 | 0.2777 | -0.8706 | +180.60 |
| `other` | `deepseek/deepseek-v4.1-flash-1017` | 9 | 8 | 0.1019 | 0.0940 | -0.0838 | -19.29 |
| `other` | `meta/muse-ember` | 11 | 8 | 0.1068 | 0.1157 | +0.0773 | -20.99 |
| `sports_esports` | `deepseek/deepseek-v4.1-flash-1017` | 119 | 92 | 0.2451 | 0.2373 | -0.0326 | +212.27 |
| `sports_esports` | `meta/muse-ember` | 119 | 87 | 0.2293 | 0.2373 | +0.0339 | +275.10 |

## What Remains Unproven (Honesty Disclosures)

- **L2 Orderbook Depth (`book_depth_reconstructed=False`):** CLOB prices-history provides hourly historical prices, not full L2 orderbook depth; conservative adverse spread haircut (+200 bps) + quadratic taker fees are used as a proxy.
- **Live Graduation Gate (`graduation_gate_bypassed=False`):** Offline historical backtest is research evidence only and cannot bypass live forward paper scoring or src/venues/graduation_gate.py.
- **Regime Generalization:** Post-Nov-10 window reflects recent resolved markets only; edge can decay or flip across market regimes.
