# RD-05 — Intel Digest Quality (LLM Half)

| Field | Value |
|---|---|
| Capture date | 2026-12-06T00:56:43.301168+00:00 |
| Corpus digest | ba928c3bd25300621dc87c57384e33209bf0851f5ec30ee089bbe8c780cbe848 |
| Template version | 1.0.0 |
| Prompt schema version | 1.0.0 |

This document covers only the LLM half of RD-05: Wave 3 intel digestion quality, grounding, entity precision, causal-horizon preservation, cache hit rate, and cost per 1k items. The Polymarket half is explicitly out of scope here and belongs to Wave 6.

## Digestion quality (digestor role)

| Model | JSON validity | Entity precision | Entity recall | Horizon accuracy | Grounding | Hallucination | Cache hit | Cost per 1k items (USD) | Status |
|---|---|---|---|---|---|---|---|---|---|
| deepseek/deepseek-v4.1-flash-1017 | 1.0000 | 1.0000 | 1.0000 | 0.4646 | 1.0000 | 0.0000 | 0.037680 | 0.059806 | PASS |
| meta/muse-ember | 1.0000 | 1.0000 | 1.0000 | 0.5253 | 1.0000 | 0.0000 | 0.036601 | 0.069615 | PASS |
| z-ai/glm-5.3-flash | 1.0000 | 1.0000 | 1.0000 | 0.4646 | 1.0000 | 0.0000 | 0.000000 | 0.042960 | PASS |

## All-role summary

| Role | Model | Grounding | Hallucination | Entity precision | Horizon accuracy | Cache hit | Cost per 1k items (USD) | Status |
|---|---|---|---|---|---|---|---|---|
| curator | agy/gemini-4-carbon-high | 1.0000 | 0.0000 | 1.0000 | n/a | 0.000000 | 0.000000 | PASS |
| digestor | deepseek/deepseek-v4.1-flash-1017 | 1.0000 | 0.0000 | 1.0000 | 0.4646 | 0.037680 | 0.059806 | PASS |
| digestor | meta/muse-ember | 1.0000 | 0.0000 | 1.0000 | 0.5253 | 0.036601 | 0.069615 | PASS |
| digestor | z-ai/glm-5.3-flash | 1.0000 | 0.0000 | 1.0000 | 0.4646 | 0.000000 | 0.042960 | PASS |
| sentiment | deepseek/deepseek-v4.1-flash-1017 | 1.0000 | 0.0000 | 1.0000 | n/a | 0.000000 | 0.082542 | PASS |
| sentiment | meta/muse-ember | 1.0000 | 0.0000 | 1.0000 | n/a | 0.237817 | 0.078368 | PASS |
| sentiment | z-ai/glm-5.3-flash | 1.0000 | 0.0000 | 1.0000 | n/a | 0.000000 | 0.017488 | PASS |
| strategist | agy/gemini-4-carbon-high | 1.0000 | 0.0000 | 1.0000 | n/a | 0.000000 | 0.000000 | PASS |

Latency, where measured in RD-07, is a local-network measurement. Cost per 1k items is recomputed from measured usage, never sticker price alone.
