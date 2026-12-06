# Wave 6 — Pre-Registered Forward-Paper Report

Evaluator version: `1.0.0`
Evidence source: `accounting_ledger_readonly`

## Pre-registration (verbatim)

| Field | Value |
| --- | --- |
| window_start | `2026-12-07T00:00:00+00:00` |
| window_end | `2027-02-01T00:00:00+00:00` |
| min_additional_fills | `100` |
| max_drawdown_budget_pct | `0.08` |
| kill_expectancy_threshold_bps | `0.0` |
| pre_registered_at | `2026-12-06T09:47:54+00:00` |
| git_commit | `f2e01a3` |
| pre_reg_sha256 | `421f2c0f24424a1c602190dd7ba99dd944ca443373dbfff56bd3b95213086a60` |

## Fill progress

Forward fills: **0 / 100**

Fill gate passed: `false`
Status: **STAY_SOAK** — the pre-registered fill gate is not met.

## PnL separation

| Track | PnL (USD) |
| --- | ---: |
| Equities Alpha | $0.00 |
| SGOV Carry | $0.00 |
| Total Equities + Carry | $0.00 |
| Polymarket Paper | $0.00 |
| Hyperliquid Paper | $0.00 |

SGOV carry is reported on its own line and is never counted as equities alpha.

## Reconciliation

Reconciled: `true`
Unreconciled activities: `0`
Integrity gaps: none

## Day-blocked bootstrap 95% CI

| Metric | Value |
| --- | ---: |
| net_expectancy_bps | n/a |
| ci_95_low_bps | n/a |
| ci_95_high_bps | n/a |
| bootstrap_resamples | `1000` |
| block_days | `5` |
| seed | `42` |

## Drawdown budget

Observed max drawdown: `0.0`
Pre-registered budget: `0.08`
Drawdown gate passed: `true`

## Report hash

```text
592d0fa973620eadd555fcc0f99ded22a21ff5a1298f1c97eee8b7a49eb39189
```

## What remains unproven

- Only 0 / 100 live forward fills are recorded; the pre-registered minimum is 100.
- No profitability, positive expectancy, or statistically significant edge is claimed by this report.
- Polymarket and Hyperliquid results are paper-only and are not evidence of real-capital performance.
- The pre-registered forward window is not complete; the strategy remains in soak until the fill gate and decision gate both pass.
