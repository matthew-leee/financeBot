# RD-04 — Does Decomposed System 1 Add Edge Over Deterministic Tactical Code?

| Field | Value |
|---|---|
| Study | RD-04 (SPEC-W5-04) |
| Capture date | 2026-12-06T04:23:09.407616+00:00 |
| Evaluation schema | 1.0.0 |
| Model | `~perplexity/pplx-decider-latest` (echoed `perplexity/pplx-decider-v1.2-20261016`, provider `Perplexity`) |
| Endpoint | `https://openrouter.ai/api/alpha/decisions` |
| Corpus digest | aea17085fc672d7939f435e5484a1393ac468a6589c7de935af1d43d2be6e001 |
| Scenarios | 16 across 7 UTC trading days |
| Live out-of-sample decisions | 0 |
| Budget cap (USD) | 0.08 |
| Total System 1 spend (USD) | 0.00023260 |
| Within budget cap | True |

## Verdict — `inconclusive`

`inconclusive (not calibrated; n < 200 live out-of-sample; size multiplier locked at 1.0×; FINANCEBOT_SYSTEM1_ENABLED=false)`

Reasons:

- live_out_of_sample_n=0 < 200
- D1 paired day-blocked 95% CI includes zero (-0.000066, 107.644100)

This is an honest `inconclusive` study. The committed capture is a labelled synthetic-corpus API exercise, not 200 live out-of-sample trading decisions. No size multiplier is enabled; the deterministic pricing, sizing and exit engine remains authoritative.

## Method

- Paired arms run on identical scenarios: `D0` deterministic baseline (takes every trade), `D1` adds `catalyst_authenticity`, `D2` adds `macro_regime_alignment`, and `D3` adds `thesis_integrity` on non-vetoed trades.
- Arm isolation is strict: `D1` reads only catalyst calls, `D2` only catalyst plus macro, `D3` catalyst plus macro plus thesis. `D0` makes zero System 1 calls.
- Wave 2 replay cost accounting: `src.edge.all_in_round_trip_cost_bps` through `SymbolCostModel`, using the measured RD-02 per-symbol spread/ATR samples (`research/rd02_cost_table.json`). Names outside that sample use the measured eight-ticker median, never a fabricated zero spread.
- System 1 API cost: exact `Decimal` ledger reconciliation, converted to bps of the scenario notional as `(cost_usd / notional_usd) * 10000`.
- Paired 95% CI: day-blocked percentile bootstrap over UTC trading days, 2000 resamples, seed 42. Scenarios are never resampled independently of their day block.
- Latency is a local-network measurement from this host, not a vendor SLA.
- The gross-return and early-exit payoffs in this capture are deterministic synthetic corpus values (documented in `build_eval_scenarios`), not realised market fills. They exist to validate the paired methodology; the post-deploy study replaces them with realised fills.

## Paired arm results

| Arm | Scenarios | Trades | Vetoes | Early exits | Calls | Net expectancy (bps) | Incremental net edge (bps) | 95% CI low (bps) | 95% CI high (bps) | System 1 cost (USD) | Cost/decision (USD) | Latency p50 (local ms) | Latency p95 (local ms) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| D0 | 16 | 16 | 0 | 0 | 0 | -70.141919 | 0.000000 | 0.000000 | 0.000000 | 0 | 0 | 0 | 0 |
| D1 | 16 | 11 | 5 | 0 | 16 | -40.310673 | 29.831246 | -0.000066 | 107.644100 | 0.00010718 | 0.0000066988 | 279 | 459 |
| D2 | 16 | 9 | 7 | 0 | 32 | -35.520993 | 34.620925 | 7.335850 | 107.644068 | 0.00015942 | 0.0000049819 | 278 | 316 |
| D3 | 16 | 9 | 7 | 0 | 41 | -35.521020 | 34.620899 | 7.335818 | 107.644058 | 0.00020132 | 0.0000049102 | 278 | 301 |

## Cost accounting

- System 1 price basis: `$0.020/M input`, `$0.00/M output` (verified 2026-12-06 probe).
- Total captured spend: `0.00023260` USD against a hard cap of `0.08` USD.
- Wave 2 replay costs are included on every executed trade; a vetoed entry avoids the round-trip cost but still pays the System 1 call cost.

## What would change this conclusion

After deployment, the shadow-mode study must collect at least 200 live out-of-sample decisions, pass all 6 calibration gate criteria (n >= 200, genuinely out-of-sample, Brier skill > 0, 10-bin ECE <= 0.10, coverage >= 0.70, and a day-blocked 95% CI low > 0), and show a positive paired day-blocked 95% CI for the incremental arm. Only then may the entry size multiplier move off `1.0×`; until then `FINANCEBOT_SYSTEM1_ENABLED=false` and the deterministic path remains authoritative.
