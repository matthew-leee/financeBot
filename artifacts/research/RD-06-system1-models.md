# RD-06 — System 1 Model Evaluation (`~perplexity/pplx-decider-latest`)

| Field | Value |
|---|---|
| Study | RD-06 (SPEC-W5-04) |
| Capture date | 2026-12-06T04:23:09.407616+00:00 |
| Evaluation schema | 1.0.0 |
| Requested model | `~perplexity/pplx-decider-latest` |
| Expected echoed model | `perplexity/pplx-decider-v1.2-20261016` |
| Observed echoed model(s) | `perplexity/pplx-decider-v1.2-20261016` |
| Provider | `Perplexity` |
| Corpus digest | aea17085fc672d7939f435e5484a1393ac468a6589c7de935af1d43d2be6e001 |
| Live out-of-sample decisions | 0 |
| Budget cap (USD) | 0.08 |
| Total spend (USD) | 0.00023260 |
| Within budget cap | True |

## Verdict — `inconclusive`

`inconclusive (not calibrated; n < 200 live out-of-sample; size multiplier locked at 1.0×; FINANCEBOT_SYSTEM1_ENABLED=false)`

Reasons:

- live_out_of_sample_n=0 < 200
- n_live_out_of_sample_ge_200
- out_of_sample
- brier_skill_positive
- ece_le_0_10
- coverage_ge_0_70
- ci_low_positive

The measured calls come from a labelled synthetic-corpus API exercise, so this report is explicitly `inconclusive` for live model selection. It documents calibration, abstention, schema validity, latency and cost without claiming deployable edge.

## Captured-call metrics

| Metric | Value |
|---|---|
| Calls | 48 |
| Schema-valid calls | 48 |
| Schema validity rate | 1.0000 |
| Decided calls | 17 |
| Abstention rate | 0.6458 |
| Coverage | 0.3542 |
| Accuracy (decided) | 0.5882 |
| Brier | 0.310390 |
| Brier baseline | 0.242215 |
| Brier skill | -0.281469 |
| ECE (10-bin) | 0.214876 |
| Day-blocked 95% CI (Brier skill) | (-1.034282, 0.000000) |
| Latency p50 (local-network, ms) | 275 |
| Latency p95 (local-network, ms) | 301 |
| Total cost (USD) | 0.00023260 |
| Cost per decision (USD) | 0.0000136824 |

## Per-rubric breakdown

| Rubric | Calls | Schema-valid | Decided | Abstention | Coverage | Brier | Brier skill | ECE (10-bin) | Latency p50 (local ms) | Latency p95 (local ms) | Cost (USD) |
|---|---|---|---|---|---|---|---|---|---|---|---|
| catalyst_authenticity | 16 | 16 | 9 | 0.4375 | 0.5625 | 0.202756 | 0.087599 | 0.153672 | 279 | 459 | 0.00010718 |
| macro_regime_alignment | 16 | 16 | 3 | 0.8125 | 0.1875 | 0.283473 | -0.275629 | 0.344279 | 275 | 301 | 0.00005224 |
| thesis_integrity | 16 | 16 | 5 | 0.6875 | 0.3125 | 0.520283 | -1.167847 | 0.657709 | 267 | 293 | 0.00007318 |

## Calibration gate (all 6 required)

| # | Criterion | Result |
|---|---|---|
| 1 | n >= 200 live out-of-sample | FAIL |
| 2 | genuinely out-of-sample capture (not the synthetic corpus) | FAIL |
| 3 | Brier skill > 0 | FAIL |
| 4 | 10-bin ECE <= 0.10 | FAIL |
| 5 | coverage >= 0.70 | FAIL |
| 6 | day-blocked 95% CI low > 0 | FAIL |

## Model provenance and retirement

- Requested `~perplexity/pplx-decider-latest`; observed resolved model(s): `perplexity/pplx-decider-v1.2-20261016`; provider(s): `Perplexity`.
- `typesafe/jev-1.14` is retired per `D-034`; it is not called and is not an escalation path.
- `z-ai/glm-5.3-flash` and `gpt-6.1-terra` are permanently banned per `D-033`; the client fails closed if either is requested.
- Latency is a local-network measurement from this host, not a vendor SLA.

## What would change this conclusion

After deployment, the shadow-mode study must collect at least 200 live out-of-sample decisions, pass all 6 calibration gate criteria (n >= 200, genuinely out-of-sample, Brier skill > 0, 10-bin ECE <= 0.10, coverage >= 0.70, and a day-blocked 95% CI low > 0), and show a positive paired day-blocked 95% CI in RD-04. Only then may the entry size multiplier move off `1.0×`; until then `FINANCEBOT_SYSTEM1_ENABLED=false` and the deterministic path remains authoritative.
