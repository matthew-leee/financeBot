# RD-07 — Unified Model Bake-Off

| Field | Value |
|---|---|
| Capture date | 2026-12-06T00:56:43.301168+00:00 |
| Bakeoff schema | 1.0.0 |
| Template version | 1.0.0 |
| Prompt schema version | 1.0.0 |
| Corpus digest | ba928c3bd25300621dc87c57384e33209bf0851f5ec30ee089bbe8c780cbe848 |
| Budget cap (USD) | 0.35 |
| Total OpenRouter spend (USD) | 0.01902202492 |
| Within budget cap | True |
| Quality floors | json_validity >= 0.98, entity_precision >= 0.95 |

Verified catalog prices (per 1M tokens):

| Model | Price in (USD) | Price out (USD) | Cache read (USD) |
|---|---|---|---|
| agy/gemini-4-carbon-high | 0 | 0 | 0 |
| deepseek/deepseek-v4.1-flash-1017 | 0.045 | 0.25 | 0.0025 |
| google/gemini-4-carbon | 2 | 10 | 0.1 |
| meta/muse-ember | 0.1 | 0.5 | 0.004 |
| z-ai/glm-5.3-flash | 0.0356 | 0.0815 | 0.03 |

Latency below is a local-network measurement (single host, not vendor SLA).

## Metrics per (role, model)

| Role | Model | Calls | Valid | JSON validity | Entity precision | Entity recall | Horizon accuracy | Grounding | Hallucination | Latency p50 (local-network, ms) | Latency p95 (local-network, ms) | Cache hit | Total cost (USD) | Cost per success (USD) | Cost per 1k items (USD) | Status | Failure reasons |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| curator | agy/gemini-4-carbon-high | 2 | 2 | 1.0000 | 1.0000 | 0.5625 | n/a | 1.0000 | 0.0000 | 36728 | 177423 | 0.000000 | 0.000000 | 0.000000 | 0.000000 | PASS |  |
| digestor | deepseek/deepseek-v4.1-flash-1017 | 10 | 10 | 1.0000 | 1.0000 | 1.0000 | 0.4646 | 1.0000 | 0.0000 | 4444 | 12410 | 0.037680 | 0.005981 | 0.000598 | 0.059806 | PASS |  |
| digestor | meta/muse-ember | 10 | 10 | 1.0000 | 1.0000 | 1.0000 | 0.5253 | 1.0000 | 0.0000 | 2562 | 3675 | 0.036601 | 0.006961 | 0.000696 | 0.069615 | PASS |  |
| digestor | z-ai/glm-5.3-flash | 10 | 10 | 1.0000 | 1.0000 | 1.0000 | 0.4646 | 1.0000 | 0.0000 | 2658 | 5793 | 0.000000 | 0.004296 | 0.000430 | 0.042960 | PASS |  |
| sentiment | deepseek/deepseek-v4.1-flash-1017 | 2 | 2 | 1.0000 | 1.0000 | 1.0000 | n/a | 1.0000 | 0.0000 | 2566 | 4015 | 0.000000 | 0.000825 | 0.000413 | 0.082542 | PASS |  |
| sentiment | meta/muse-ember | 2 | 2 | 1.0000 | 1.0000 | 1.0000 | n/a | 1.0000 | 0.0000 | 2624 | 2995 | 0.237817 | 0.000784 | 0.000392 | 0.078368 | PASS |  |
| sentiment | z-ai/glm-5.3-flash | 2 | 2 | 1.0000 | 1.0000 | 1.0000 | n/a | 1.0000 | 0.0000 | 1316 | 3282 | 0.000000 | 0.000175 | 0.000087 | 0.017488 | PASS |  |
| strategist | agy/gemini-4-carbon-high | 2 | 2 | 1.0000 | 1.0000 | 1.0000 | n/a | 1.0000 | 0.0000 | 30829 | 131356 | 0.000000 | 0.000000 | 0.000000 | 0.000000 | PASS |  |

## Tier-B fallback economics (measured Tier-B token profile, verified prices)

| Model | Avg prompt tokens | Avg completion tokens | Est. cost per call (USD) | Price in (USD) | Price out (USD) |
|---|---|---|---|---|---|
| agy/gemini-4-carbon-high | 10611 | 7837 | 0.000000 | 0 | 0 |
| google/gemini-4-carbon | 10611 | 7837 | 0.099588 | 2 | 10 |
| meta/muse-ember | 10611 | 7837 | 0.004979 | 0.1 | 0.5 |
| deepseek/deepseek-v4.1-flash-1017 | 10611 | 7837 | 0.002437 | 0.045 | 0.25 |

## Per-role migration eligibility

| Role | Primary model | Status | Reasons |
|---|---|---|---|
| digestor | deepseek/deepseek-v4.1-flash-1017 | ELIGIBLE |  |
| sentiment | deepseek/deepseek-v4.1-flash-1017 | ELIGIBLE |  |
| curator | agy/gemini-4-carbon-high | ELIGIBLE |  |
| strategist | agy/gemini-4-carbon-high | ELIGIBLE |  |
