# Wave 6 — Final Go/No-Go Decision

<!-- final-decision-record-json
{"ablation_report_sha256":"c306bd02388c0508c0323c5d38ac6608f224a3b6c6ba119bd56098521d6f4b9f","ci_95_low_bps":null,"decision_sha256":"afd4e2644a9158ab260b4acf730e9e7db6a28c0e399de3c81bc9ebb7da18ed76","fill_count":0,"forward_report_sha256":"592d0fa973620eadd555fcc0f99ded22a21ff5a1298f1c97eee8b7a49eb39189","git_commit":"f2e01a3","max_drawdown_pct":0.0,"min_additional_fills":100,"net_expectancy_bps":null,"pre_reg_sha256":"421f2c0f24424a1c602190dd7ba99dd944ca443373dbfff56bd3b95213086a60","real_capital_path_detected":false,"reasons":["forward fills 0 / 100: minimum not reached; remain in STAY_SOAK","Wave 6 closure gate is PENDING; STAY_SOAK is required"],"verdict":"STAY_SOAK","wave_gate_notes":{"W1":"Wave 1 closure gate @ efa0c91","W2":"Wave 2 closure gate @ acf3302","W3":"Wave 3 closure gate @ 05ec15f","W4":"Wave 4 closure gate @ 2fead7b","W5":"Wave 5 closure gate @ 8e63db1","W6":"SPEC-W6-01 @ fc10deb PASS; SPEC-W6-02 @ f2e01a3 PASS; SPEC-W6-03..05 pending closure gate"},"wave_reviewer_gates":{"W1":"PASS","W2":"PASS","W3":"PASS","W4":"PASS","W5":"PASS","W6":"PENDING"},"window_end":"2027-02-01T00:00:00+00:00","window_start":"2026-12-07T00:00:00+00:00"}
-->

## Verdict: **STAY_SOAK**

## Inputs and hashes

| Field | Value |
| --- | --- |
| git_commit | `f2e01a3` |
| ablation_report_sha256 | `c306bd02388c0508c0323c5d38ac6608f224a3b6c6ba119bd56098521d6f4b9f` |
| forward_report_sha256 | `592d0fa973620eadd555fcc0f99ded22a21ff5a1298f1c97eee8b7a49eb39189` |
| pre_reg_sha256 | `421f2c0f24424a1c602190dd7ba99dd944ca443373dbfff56bd3b95213086a60` |
| decision_sha256 | `afd4e2644a9158ab260b4acf730e9e7db6a28c0e399de3c81bc9ebb7da18ed76` |
| window_start | `2026-12-07T00:00:00+00:00` |
| window_end | `2027-02-01T00:00:00+00:00` |
| fill_count | `0` |
| min_additional_fills | `100` |
| max_drawdown_pct | `0.0` |
| net_expectancy_bps | `n/a` |
| ci_95_low_bps | `n/a` |
| real_capital_path_detected | `false` |

## Wave 1-6 reviewer gates

| Wave | Status | Evidence |
| --- | --- | --- |
| W1 | PASS | Wave 1 closure gate @ efa0c91 |
| W2 | PASS | Wave 2 closure gate @ acf3302 |
| W3 | PASS | Wave 3 closure gate @ 05ec15f |
| W4 | PASS | Wave 4 closure gate @ 2fead7b |
| W5 | PASS | Wave 5 closure gate @ 8e63db1 |
| W6 | PENDING | SPEC-W6-01 @ fc10deb PASS; SPEC-W6-02 @ f2e01a3 PASS; SPEC-W6-03..05 pending closure gate |

## Decision reasons

- forward fills 0 / 100: minimum not reached; remain in STAY_SOAK
- Wave 6 closure gate is PENDING; STAY_SOAK is required

## What remains unproven

- Only 0 / 100 live forward fills are recorded; the pre-registered sample is not complete.
- No profitability or statistically significant edge is claimed while the strategy remains in soak.
- Polymarket and Hyperliquid figures, when present, are paper-only and are not real-capital evidence.
