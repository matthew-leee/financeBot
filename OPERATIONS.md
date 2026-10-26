# OPERATIONS.md — financeBot live-run runbook & handoff

> **Final goal (verbatim from `Vision.md:8`):** Final goal: production-ready,
> risk-adjusted net-profitable autonomous multi-asset trading and
> prediction-market platform (financeBot)—combining a leakage-safe Dual-Horizon
> quantitative engine, a Political-Economical & Asymmetric Primary Intelligence
> Engine v2 powered by Xiaomi MiMo v2.6 (xiaomi/mimo-v2.6-flash and
> xiaomi/mimo-v2.6-pro), an event-driven calibrated System 1 tactical rubric over
> OpenRouter's native /api/v1/systemone endpoint (perplexity/pplx-decider-v1.1-27b
> and typesafe/jev-1.14), idle-cash Treasury yield sweep (SGOV), and parallel
> evidence-gated paper-trading tracks for Polymarket CLOB and Hyperliquid
> perpetuals/funding-rate arbitrage.

This runbook is the **operating layer for that destination, never a narrower
one.** Every gate, drill and fail-closed rule below exists so the platform can
run with real capital; "paper trading" is the current *evidence stage*, not the
goal. Hardening operations is a milestone on the way to the destination, not a
smaller destination (`Vision.md`).

Read this file **before** touching the live bot. `AGENTS.md` holds the
engineering discipline (tests → commit → changelog → both READMEs); this file
holds what only an operator knows.

**Last verified:** 2026-10-25 (America/UTC, via server inspection; runtime/env
posture unchanged). Wave-1 ops drills, unit/journald validation and the full
test suite were re-verified 2026-10-26 — see §3, §4b and §5b.

---

## 1. Two-tree layout (the #1 gotcha)

| Tree | Role | Rule |
|---|---|---|
| `/root/financeBot` | **Development copy** (git repo, agent workspace) | Edit here, run tests here, commit/push here |
| `/opt/financebot` | **Live deployment** (owned by `financebot`, run by systemd) | **Deploy target only — never edit or commit here.** It carries a stale `.git` copy; ignore it |

Editing `/root` alone changes nothing in production. Deploy explicitly:

```bash
# From /root/financeBot after tests pass and the commit is pushed:
rsync -a --exclude '.venv' --exclude 'models/' \
  --exclude 'active_universe.json' --exclude 'daily_sentiment.json' \
  --exclude '*.csv' --exclude '__pycache__' \
  /root/financeBot/ /opt/financebot/
chown -R financebot:financebot /opt/financebot
systemctl restart financebot
journalctl -u financebot -n 15 --output=cat
```

Verify the restart log shows:
`[risk] Evidence gate …` / `OVERRIDE ACTIVE` (if growth_live), `slots follow
universe -> max_open_positions=N`, `[startup] risk profile=… active_targets=N`,
then `[telemetry]` lines.

---

## 2. Secrets & environment

- All secrets live in **`/etc/financebot.env`** (mode `600`, root-owned):
  `APCA_API_KEY_ID`, `APCA_API_SECRET_KEY` (Alpaca paper), `OPENAI_API_KEY`
  (OpenRouter key used by the sentiment/strategist/curator LLMs), plus
  `FINANCEBOT_*` runtime knobs.
- **Never `cat` / `echo` that file.** To inspect variable *names* only:
  `grep -oE '^[A-Z_]+' /etc/financebot.env`
- Shell sessions do not inherit it. For manual runs:
  `set -a && source /etc/financebot.env && set +a`
- `sudo -u financebot …` **loses the environment** (and `financebot` cannot read
  the root-only env file). For one-off live-tree scripts, run as root and then
  `chown financebot:financebot` any files you touched under `/opt/financebot`.
- Paper trading is the default: `FINANCEBOT_PAPER=true`. Live requires an
  explicit `FINANCEBOT_PAPER=false` — never set it without a decision record.

---

## 3. Services & timers

| Unit | Schedule | Purpose |
|---|---|---|
| `financebot.service` | continuous (loop every 150 s) | trading loop (legacy engine) |
| `financebot-sentiment.timer` → `.service` | weekdays ~10:30 UTC (+0–5 min jitter) | daily mood card (`daily_sentiment.json`) via OpenRouter LLM |
| `financebot-curate.timer` → `.service` | Sundays 22:00 UTC (+0–5 min jitter) | weekly universe curation (`active_universe.json` + `models/universe_rationale.json`) |

Notes:
- The live loop **hot-refreshes** its universe when `active_universe.json`
  changes (fingerprint check per pass, swapped between passes, `[universe]
  REFRESHED` line). Curator runs therefore need **no restart**.
- `Restart=on-failure` + `StartLimitIntervalSec/Burst` are in the unit's
  `[Unit]` section. A circuit-breaker `sys.exit(1)` is an *intentional* exit,
  and since `SPEC-W1-14` the trip is **durable before the process dies**: the
  restart re-reads `models/risk_state.json`, so it boots into the quarantine
  (stepped down to `soak`) instead of re-arming `growth_live`. After 5 rapid
  trips the unit parks in `failed` and stays down (see §6); a sixth manual start
  is refused until the operator writes `models/breaker_clear.json` (§4b).
- **Restarting is only safe because of that quarantine.** Never lenient-ize the
  unit (`Restart=always`) and never delete `models/risk_state.json` to "get it
  going again" — that is exactly the 2026-10-14 re-arm loop.
- The bot has also been observed receiving **graceful external restarts** of
  unknown origin (user/hermes?). State files reload cleanly; do not be
  surprised by `ActiveEnterTimestamp` changes.

### Silent-death alerting and log retention (`SPEC-W1-13`)

A dead bot is worse than a stopped bot: from Oct 14 to Oct 23 the process was
simply **not running** and nobody noticed (positions unmanaged through the AI
selloff). Four artifacts now cover that blind spot (all in this tree, verified
2026-10-26): `deploy/financebot.service` (`OnFailure=`), its alert target
`deploy/financebot-alert@.service`, the independent dead-man's-switch
`deploy/financebot-watchdog.service` + `.timer` (loop: `ops/watchdog.py`), and
the persistent-journal drop-in `deploy/journald-financebot.conf`. Tests:
`tests/test_watchdog.py`.

**Host install (one-time; the units are not enabled by the repo):**

```bash
cd /opt/financebot   # deploy tree, after the rsync in §1
sudo cp deploy/financebot-alert@.service \
        deploy/financebot-watchdog.service deploy/financebot-watchdog.timer \
        /etc/systemd/system/
sudo install -D -m 0644 deploy/journald-financebot.conf \
     /etc/systemd/journald.conf.d/50-financebot.conf
sudo cp deploy/financebot.service /etc/systemd/system/   # carries OnFailure=
sudo systemctl daemon-reload
sudo systemctl restart systemd-journald
sudo systemctl enable --now financebot-watchdog.timer
chown -R financebot:financebot /opt/financebot
systemctl list-timers financebot-watchdog.timer          # next tick <= 5 min
```

1. **`OnFailure=` on the bot unit** (fires for *any* non-zero exit, including a
   breaker `sys.exit(1)` and an OOM kill):

   ```ini
   [Unit]
   OnFailure=financebot-alert@%n.service
   ```

2. **Alert unit** (`financebot-alert@.service`, template keyed by the failed
   unit): always writes a structured `[ALERT] unit=… severity=critical …` line to
   the journal (tag `financebot-alert`), and *optionally* POSTs to
   `$FINANCEBOT_ALERT_WEBHOOK` with `--max-time 5` and no retries. The webhook is
   non-fatal by construction, so a timeout/DNS/5xx can never suppress the journal
   line, change the exit code, or cause a retry storm. No paid SaaS is required:
   the journal is the alert of record.

   ```bash
   sudo systemctl start financebot-alert@drill.service   # safe drill
   journalctl -t financebot-alert -n 5                    # expect one [ALERT] line
   ```

3. **Independent watchdog** (`financebot-watchdog.timer` → `ops/watchdog.py
   --once` every 5 minutes, own unit with `MemoryMax=256M`, so the bot's `2G` cap
   can never starve it). It is healthy only while the bot keeps emitting
   telemetry:

   | Signal | Threshold | Verdict / exit code |
   |---|---|---|
   | `[telemetry]` age | > 30 min (in an active window) | critical → 2 (`missing_telemetry`) |
   | broker-truth age | > 15 min | critical → 2 (`stale_broker_truth`) |
   | broker-truth artifact absent while holding / exposure unknown | — | critical → 2 (`stale_broker_truth`) |
   | market-data age | > 15 min | warn → 1 (`stale_market_data`); critical → 2 (`stale_market_data_with_positions`) if positions are open and > 60 min **or** exposure is unknown |
   | market-data artifact absent | — | warn → 1 (`missing_market_data`) when the book is provably flat; critical → 2 when positions are open or exposure is unknown |
   | position state unreadable/corrupt | — | at least warn → 1 (`unknown_position_exposure`); missing/stale market data or missing broker truth escalate it to critical → 2 |
   | service inactive in-window | — | critical → 2 (`service_inactive`) |
   | service state unknown (`systemctl` missing / timed out / unparseable) | — | critical → 2 (`cannot_determine_service_state`), never `ok` |
   | `telemetry_last` in the future (clock skew) | — | warn → 1 (`future_timestamp`), never a crash |
   | journald unreadable / permission denied | — | critical → 2 (`cannot_read_journal`), never `ok` |

   **Fail-closed tri-state rules (reviewer-audit findings, fixed 2026-10-26).**
   Three watchdog signals are deliberately tri-state; `None`/unknown never means
   healthy:

   - `service_active is None`: `systemctl is-active` missing, timing out or
     printing an unrecognised state is `critical/cannot_determine_service_state`.
     Previously `active is None` was converted to `True`, so a host without a
     readable systemd bus could report green over a stopped unit.
   - `market_data_last is None`: this is **not** "nothing to age". With capital
     deployed (or exposure unknown) the bot cannot price an exit, so the verdict
     is `critical/missing_market_data`; a provably flat book only warns
     (`exit 1`).
   - unreadable/corrupt `models/inventory_state.json` or
     `models/portfolio_state.json`: exposure is `None` (`unknown_position_exposure`),
     never silently flat. Corruption of a *present* artifact beats a readable flat
     sibling; a *completely absent* artifact (host that never traded) is still a
     verified-flat book.

   **Market-data heartbeat on a legacy-engine host.** `ops/watchdog.py` looks for
   `data/feature_store/records.jsonl` (else the `data/feature_store` dir), which
   only the dual engine writes. A legacy host has no such artifact, so it warns
   every tick (`exit 1`) by design: that tick truthfully says "this host cannot
   prove its inputs are fresh". Resolve it with one of:

   1. the dual engine's point-in-time store (`build_feature_store.py`) — the
      default already matches it;
   2. an artifact your engine genuinely refreshes every pass, passed as a
      **colon-separated** list in `/etc/financebot.env` (the unit reads it with
      `EnvironmentFile=-`) or with repeated `--market-data-path` on `ExecStart`:

      ```bash
      FINANCEBOT_WATCHDOG_MARKET_DATA_PATH=/opt/financebot/some-per-pass-artifact
      ```

   Do **not** point it at a daily or trade-only file to silence the warn: it will
   simply become `stale_market_data`/`missing_market_data` again, which is the
   intended signal rather than noise to be muted.

   Exit `0` = ok (no alert fatigue), `1` = warn, `2` = critical. A non-zero exit
   puts the *watchdog* unit in `failed`, which fires its own `OnFailure=` → the
   alert unit; `--trigger-systemd-alert` adds an explicit
   `systemctl start financebot-alert@watchdog.service` as a second belt. Useful
   options: `--active-window HH:MM-HH:MM` (UTC; outside it everything is `ok`),
   `--broker-truth-path`, `--market-data-path`, `--journal-since`,
   `--telemetry-max-age`, `--broker-max-age`, `--data-max-age`, `--no-alert`.
   Environment overrides: `FINANCEBOT_WATCHDOG_UNIT`,
   `FINANCEBOT_WATCHDOG_ACTIVE_WINDOW`, `FINANCEBOT_WATCHDOG_BROKER_TRUTH_PATH`,
   `FINANCEBOT_WATCHDOG_MARKET_DATA_PATH`, `FINANCEBOT_WATCHDOG_JOURNAL_SINCE`,
   `FINANCEBOT_ALERT_WEBHOOK`.

4. **Persistent journald** (otherwise forensics vanish on rotation/reboot — that
   is why the Oct 14 evidence survived only in `trades_log.csv`):

   ```ini
   # /etc/systemd/journald.conf.d/50-financebot.conf (deploy/journald-financebot.conf)
   [Journal]
   Storage=persistent
   SystemMaxUse=2G
   SystemMaxFileSize=200M
   MaxRetentionSec=30day
   Compress=yes
   ```

   Verify:

   ```bash
   journalctl --disk-usage          # finite, bounded by SystemMaxUse
   ls -d /var/log/journal           # persistent dir exists
   journalctl --list-boots | tail -5
   journalctl -u financebot --since '7 days ago' | head -5   # survives reboot
   ```

**Silence drill (run after every incident and before trusting the alarm):**

```bash
# 1) Watchdog drill -- fabricates a hung-but-running bot, no I/O dependencies.
cd /opt/financebot && .venv/bin/python ops/watchdog.py --once --simulate-silence 31m ; echo "exit=$?"
# expect: JSON verdict severity=critical, exit=2. A holding host reports
#         missing_telemetry / stale_broker_truth / stale_market_data; a flat
#         drill dir reports missing_telemetry plus missing_market_data (or the
#         stale pair) -- never `healthy`.

# 2) No-alert-fatigue check -- a fresh bot must NOT page anyone.
.venv/bin/python ops/watchdog.py --once --simulate-silence 2m --no-alert ; echo "exit=$?"
# expect: healthy=true, severity=ok, exit=0

# 3) Alert channel drill (writes a real journal alert).
sudo systemctl start financebot-alert@drill.service
journalctl -t financebot-alert -n 5

# 4) Prove the live loop is actually progressing (one pass ≈ 150 s).
systemctl is-active financebot          # expect: active
journalctl -u financebot --output=cat -n 200 | grep '\[telemetry\]' | tail -1
journalctl -u financebot --since '-10 min' --output=cat | grep -c '\[telemetry\]'   # expect: >0
journalctl -u financebot-watchdog.service -n 20     # one verdict per 5-min tick
```

**Executed drill transcripts (2026-10-26, `/root/financeBot`, verbatim).**
The watchdog runs from the dev tree because `ops/` is not synced to
`/opt/financebot` yet (§7 item 1); `--simulate-silence` touches no live state and
makes no network call. The verdict object is printed as exactly one JSON line by
the tool (not re-wrapped here):

```console
$ cd /root/financeBot && .venv/bin/python ops/watchdog.py --once --simulate-silence 31m ; echo "exit=$?"
{"alert": {"detail": [], "journal_channel": "systemd-cat", "journal_written": true, "webhook_attempted": false, "webhook_ok": null}, "diagnostics": {"mode": "drill", "positions_source": "inventory_state.json", "simulated_silence_seconds": 1860.0, "state_detail": ["positions_source=inventory_state.json"]}, "event": "watchdog_verdict", "exit_code": 2, "healthy": false, "reasons": ["missing_telemetry", "stale_broker_truth", "stale_market_data"], "severity": "critical", "snapshot": {"broker_truth_last": "2026-10-26T15:24:20.780341+00:00", "journal_readable": true, "market_data_last": "2026-10-26T15:24:20.780341+00:00", "now": "2026-10-26T15:55:20.780341+00:00", "positions_open": true, "service_active": true, "service_state_known": true, "telemetry_last": "2026-10-26T15:24:20.780341+00:00"}, "systemd_alert_triggered": null, "thresholds": {"active_window": null, "broker_max_age_seconds": 900.0, "data_critical_age_with_positions_seconds": 3600.0, "data_max_age_seconds": 900.0, "telemetry_max_age_seconds": 1800.0}, "unit": "financebot"}
exit=2

$ .venv/bin/python ops/watchdog.py --once --simulate-silence 2m --no-alert ; echo "exit=$?"
{"alert": null, "diagnostics": {"mode": "drill", "positions_source": "inventory_state.json", "simulated_silence_seconds": 120.0, "state_detail": ["positions_source=inventory_state.json"]}, "event": "watchdog_verdict", "exit_code": 0, "healthy": true, "reasons": ["healthy"], "severity": "ok", "snapshot": {"broker_truth_last": "2026-10-26T15:53:25.731893+00:00", "journal_readable": true, "market_data_last": "2026-10-26T15:53:25.731893+00:00", "now": "2026-10-26T15:55:25.731893+00:00", "positions_open": true, "service_active": true, "service_state_known": true, "telemetry_last": "2026-10-26T15:53:25.731893+00:00"}, "systemd_alert_triggered": null, "thresholds": {"active_window": null, "broker_max_age_seconds": 900.0, "data_critical_age_with_positions_seconds": 3600.0, "data_max_age_seconds": 900.0, "telemetry_max_age_seconds": 1800.0}, "unit": "financebot"}
exit=0
```

Read the 31m verdict literally: `reasons` names all three blind spots
(`missing_telemetry` + `stale_broker_truth` + `stale_market_data`, the
holding-host variant), `severity=critical`, `exit_code=2`, and
`alert.journal_written=true` on channel `systemd-cat` — i.e. the silence
produced a real journal alert, which is what `OnFailure=` would escalate. The
2m control run is `healthy=true`, `severity=ok`, `exit_code=0` with `alert:null`
(no alert fatigue). Both runs read a book with open positions
(`positions_open=true`, source `models/inventory_state.json`), so the
stricter holding-host thresholds applied.

**Unit + journald config verification (same session):**

```console
$ for u in deploy/financebot.service deploy/financebot-alert@.service \
           deploy/financebot-watchdog.service deploy/financebot-watchdog.timer; do
    echo "### $u"; systemd-analyze verify "$u"; echo "rc=$?"; done
### deploy/financebot.service
/usr/lib/systemd/system/xfs_scrub_all.service:26: Support for option CPUAccounting= has been removed and it is ignored
/usr/lib/systemd/system/system-xfs_scrub.slice:15: Support for option CPUAccounting= has been removed and it is ignored
rc=0
### deploy/financebot-alert@.service
/usr/lib/systemd/system/system-xfs_scrub.slice:15: Support for option CPUAccounting= has been removed and it is ignored
/usr/lib/systemd/system/xfs_scrub_all.service:26: Support for option CPUAccounting= has been removed and it is ignored
rc=0
### deploy/financebot-watchdog.service
/usr/lib/systemd/system/xfs_scrub_all.service:26: Support for option CPUAccounting= has been removed and it is ignored
/usr/lib/systemd/system/system-xfs_scrub.slice:15: Support for option CPUAccounting= has been removed and it is ignored
rc=0
### deploy/financebot-watchdog.timer
/usr/lib/systemd/system/system-xfs_scrub.slice:15: Support for option CPUAccounting= has been removed and it is ignored
/usr/lib/systemd/system/xfs_scrub_all.service:26: Support for option CPUAccounting= has been removed and it is ignored
rc=0
```

All four units verify clean (`rc=0`); the only emitted lines come from unrelated
host `xfs` units (`CPUAccounting=` removal, order varies per invocation), never
from the financeBot files.

**Journald drop-in + host persistence:** the drop-in is validated against a
staged root (it is deliberately not installed here — see §7 item 4):

```console
$ systemd-analyze cat-config --root=<staged-root> systemd/journald.conf | sed -n '/50-financebot.conf/,$p'
# <staged-root>/etc/systemd/journald.conf.d/50-financebot.conf
# ... (file header comments elided) ...
[Journal]
Storage=persistent
SystemMaxUse=2G
SystemMaxFileSize=200M
MaxRetentionSec=30day
Compress=yes

$ journalctl --disk-usage
Archived and active journals take up 3.9G in the file system.
$ ls -d /var/log/journal
/var/log/journal
```

That is the whole evidence chain: config parses and is picked up under the
documented path, the persistent journal directory exists, and the host is
currently retaining 3.9G of active+archived journals (pre-cap history; the 2G
cap takes effect only after the drop-in is installed + journald restarted —
§7 item 4).

A drill is only PASS when the silence is *visible without looking at the bot*
(watchdog non-zero exit → `OnFailure=` alert, or an explicit journal gap) **and**
the restart log proves the quarantine/step-down gate ran.

---

## 4. State & data files (all gitignored under `models/` and `*.csv`)

Live tree (`/opt/financebot`):

| File | Written by | Meaning |
|---|---|---|
| `order_acks_log.csv` | loop (at broker accept) | **submission truth** — exactly `ORDER_ACK_LOG_COLUMNS` (`timestamp, client_order_id, broker_order_id, ticker, side, reference_price, size, status, reason`). `reference_price` is the decision/arrival reference, **not** a fill price, and there is **no `pnl` column** |
| `trades_log.csv` | a fill-applying path only (`trade_log.append_trade`; the live loop no longer writes it at submission) | **fill truth** — `TRADE_LOG_COLUMNS` (`timestamp,ticker,side,price,size,pnl`) with FIFO PnL from actual fill prices. A submitted-but-unfilled order writes **no row here**; kept for legacy tests/backtests and the dashboard's *estimates* section |
| `models/account_ledger.db` (or `.<scope>.db`) | `audit_account.py` / `src/account_sync.py` | **authoritative PnL** — `src/accounting.py` ledger: immutable broker activities replayed in `Decimal`; source of promotion evidence and the dashboard's account truth |
| `models/equity_curve.jsonl` | dual executor | append-only `{ts, equity}` samples; the true 24h rolling-PnL anchor (pruned to 25h, `EQUITY_CURVE_MAX_SAMPLES=288`) |
| `daily_sentiment.json` | sentiment generator | mood card (schema: `{TICKER: {date, score, summary}}`) |
| `active_universe.json` | curator / operator | tradable pool (`version:1, as_of, symbols[]`) |
| `models/model.json`, `models/feature_meta.json` | `train.py` | legacy XGBoost direction model + feature order |
| `models/bot_state.json` | guardrails | circuit-breaker 24h equity anchor |
| `models/inventory_state.json` | loop (FIFO) | lots, used by dashboard & PnL |
| `models/hedge_pairs.json` | loop | `{pairs, origins, transitions}` — hedge→target lifecycle + daily dampeners |
| `models/strategist_verdicts.json` | loop | cached KEEP/DISCARD verdicts (date + confidence + cited reason) + re-entry negotiations |
| `models/resize_state.json` | Gardener | per-symbol resize cooldown + once-per-day no-action log |
| `models/sizing_log.csv` | Gardener | per-order size decomposition notebook (stats engine) |
| `models/universe_rationale.json` | curator | macro note + per-symbol cited rationale + audit drops |
| `models/risk_state.json` | risk machine | persisted risk state / HWM (dual engine), `schema_version: 2` — also carries `equity_anchor` and the durable `breaker` quarantine block (the **primary** breaker latch) |
| `models/breaker_state.json` | `src/guardrails.py` (`RiskStateMachine._persist_trip`) | the **secondary breaker latch**: written on **every** breaker trip with the same `schema_version: 2` payload (state + `breaker` block) as `models/risk_state.json`, and written **first**, so a failed/corrupt primary write cannot lose the quarantine. Boot reads the stricter copy; a corrupt latch fails closed to `KILL_PROCESS` and is never overwritten (forensics copied aside). Gitignored by `models/**/*.json` (see the dual-latch note in §4b) |
| `models/breaker_state.json.EMERGENCY` | `src/guardrails.py` (`_write_emergency_sentinel`) | **last-resort halt sentinel**: written only when *neither* trip write succeeded (disk full, read-only FS, broken `os.replace`). A plain `fsync`ed write, **never** removed by the bot and never auto-cleared — every later boot (and the promotion gate) reads it as `KILL_PROCESS` + quarantine. Recovery is an explicit operator act (§4b) |
| `models/breaker_clear.json` | **operator only** (hand-written) | breaker quarantine reset: `{"cleared_at": ISO, "operator": str, "reason": str}`. Read at boot by `resolve_risk_policy()`; never written by the bot (§4b) |
| `models/portfolio_state.json` | portfolio manager | fill ids, FIFO, pending settled-cash commitments (dual engine) |

**Tests are hermetic:** `tests/conftest.py` redirects every runtime-state path
to per-test tmp dirs and forces `SIZING_MODE=flat` for legacy-semantics tests.
Never remove that fixture — without it, tests pollute real state files.

**Accounting truth chain (know which file answers which question):**

```
order submit -> order_acks_log.csv      "the broker heard me"      no PnL, ever
broker fill  -> fills_log.csv (PM) + accounting ledger transaction
             -> trades_log.csv          "a fill was applied"      legacy FIFO estimate
ledger       -> models/account_ledger.db  AUTHORITATIVE PnL        Decimal replay
```

`trades_log.csv` PnL is computed from *logged reference prices*, not actual fill
prices, and there are known phantom dust lots (BTC/ETH): notebook-implied PnL
has drifted ~$250 from broker-true equity. It stays for debugging and the
dashboard's explicitly labeled *estimates* section only. Realized PnL is
authoritative **only** from `models/account_ledger.db`
(`AccountingLedger.open_readonly(...).trading_evidence()`), which is what
`verify_promotion_evidence()` and the dashboard read. Never promote, size or
report on a CSV number; a positive `pnl` column in `trades_log.csv` is not
evidence of anything.

**A promotion fill must carry its arrival `reference_price`.** The gate's p95
slippage is `|(fill_price - reference_price) / reference_price| * 10_000` per
fill, where the reference price is the one recorded at order submission (the
order-ACK/arrival price), never back-filled from the fill print. Fills without a
recorded reference are *excluded* and only counted in `reference_price_count` —
they are never assumed to be 0 bps. Consequence: an unreferenced fill is
inadmissible promotion evidence, and a run whose `slip_p95` prints as `n/a` has
not demonstrated the ≤ 25 bps budget at all. Re-earn the evidence with referenced
fills instead of promoting on it.

Inspecting the ledger read-only (no API call, no mutation):

```bash
cd /opt/financebot && .venv/bin/python - <<'PY'
from src.accounting import AccountingLedger
with AccountingLedger.open_readonly("models/account_ledger.db") as led:
    ev = led.trading_evidence()
    print("fills:", ev.fill_count, "net_pnl:", ev.realized_pnl,
          "slip_p95:", ev.slippage_bps_p95,
          "reference_prices:", ev.reference_price_count,
          "unreconciled:", ev.unreconciled_count)
    print("gaps:", ev.reconciliation_gaps)
PY
```

`reference_prices` must equal `fills` for the slippage line to be meaningful; a
lower count means some fills arrived without a reference and the p95 is measured
on a subset.

`audit_account.py` is the **sync/rebuild** path (it pages the Alpaca activities
API and ingests them), so treat it as a deliberate, supervised action -- never a
quick look. A scope-namespaced install keeps `models/account_ledger.<scope>.db`;
point `FINANCEBOT_ACCOUNT_LEDGER_PATH` / `config.ACCOUNT_LEDGER_PATH` at the file
the gate should read.

### Clearing a corrupt `models/risk_state.json`

The risk machine is **fail-closed**: on a malformed file, a non-object payload,
an unknown `state` enum, a NaN/negative `high_watermark_equity`, an unparseable
`breaker.quarantine_until`, or an unreadable path, it enters `KILL_PROCESS`, logs
`[risk] CORRUPT RISK STATE at <path>: <reason>`, and **never overwrites the
damaged file** (a restart alone will not clear it — it will stay in
`KILL_PROCESS`). Clearing is an explicit operator act:

```bash
# 0) Confirm the failure and its reason (the reason is printed by the bot too)
journalctl -u financebot -n 100 --output=cat | grep -E 'CORRUPT RISK STATE|\[risk\]'
cat /opt/financebot/models/risk_state.json        # inspect; may be unparseable

# 1) Stop the bot and preserve forensics (never delete the evidence first)
systemctl stop financebot
cp /opt/financebot/models/risk_state.json \
   /root/risk_state.corrupt.$(date -u +%Y%m%dT%H%M%SZ).json
chown financebot:financebot /opt/financebot/models    # only if you touched it as root

# 2a) If the JSON still parses, step the state down to FREEZE_NEW_ENTRIES
#     (never NORMAL) and keep schema_version 2:
cd /opt/financebot && .venv/bin/python -c "import json,pathlib; \
  p=pathlib.Path('models/risk_state.json'); d=json.loads(p.read_text()); \
  d['state']='FREEZE_NEW_ENTRIES'; d['schema_version']=2; \
  p.write_text(json.dumps(d, indent=2))"

# 2b) If it does not parse, remove it ONLY as a deliberate decision:
#     a missing file means "no state yet" and starts at NORMAL, which is a
#     real risk decision. Record it (CHANGELOG/decision log) before restarting.
#     mv /opt/financebot/models/risk_state.json \
#        /opt/financebot/models/risk_state.json.repaired-backup

# 3) Restart and verify: no CORRUPT line, state is what you set
systemctl start financebot
journalctl -u financebot -n 30 --output=cat | grep -E '\[risk\]|\[startup\]'
```

Rules of thumb:

- **A corrupt file usually has a cause** (disk full, root-owned `models/`, two
  writers, a hand edit). Fix the cause before clearing, or it will come back.
- **Never reset to `NORMAL`** after a kill state or a breaker trip; step down to
  `FREEZE_NEW_ENTRIES` and let the ladder recover.
- `verify_promotion_evidence()` fails on an unreadable/`KILL_PROCESS` risk state,
  on an **active breaker quarantine**, when **>= 3 trips** need an operator
  clear (`models/breaker_clear.json`, §4b), and when the companion latch
  (`models/breaker_state.json`) or the emergency sentinel
  (`models/breaker_state.json.EMERGENCY`) is the only witness of a trip — a
  rejected/invalid clear file also fails the gate.
  `FINANCEBOT_ALLOW_UNEARNED_PROMOTION=true` does **not** bypass any of them.
  Wait for the quarantine to expire (or clear it deliberately) before re-running
  a promotion.
- **The latch and the sentinel are evidence, not clutter.** Back
  `models/breaker_state.json` up with `risk_state.json` when investigating; a
  *missing* latch after a trip means the primary write failed, and a
  `.EMERGENCY` file means both did (§4b).
- Writes are atomic (temp + `fsync` + `os.replace`), so a truncated file means an
  external writer or a hand edit, not the bot.
- **A breaker trip is not corruption.** A tripped breaker is a *durable
  quarantine* with a defined expiry and an escalating ladder; reset it with the
  operator clear file in §4b. Do not delete or hand-edit `risk_state.json` to
  "clear" a trip — that is exactly the re-arm loop the quarantine prevents.

### 4b. Breaker quarantine & operator reset (`SPEC-W1-14`)

**Dual breaker latch.** Both breaker paths latch the same durable record, which
is why `Restart=on-failure` is safe:

| Path | Fires from | Latch |
|---|---|---|
| legacy `check_circuit_breaker()` | 24 h equity anchor in `models/bot_state.json` | `persist_breaker_trip()` → `breaker` block of `models/risk_state.json` |
| dual-engine `_enforce_circuit_breaker()` | `equity_anchor` block of `models/risk_state.json` | same call |

The latch is deliberately dual: an **in-process** flag makes one trip event
count once per process lifetime (`trip_count` cannot inflate by looping inside a
process), and the **durable** record (trip count, the PnL/limit that fired,
`quarantine_until`, step-down profile) is written *before* `sys.exit(1)` with temp
file + `fsync` + `os.replace`, so `kill -9` immediately after the trip cannot
lose it.

It is also dual **on disk**: `record_breaker_trip()` → `_persist_trip()` writes
the trip to `models/breaker_state.json` (the companion latch) **first** and to
`models/risk_state.json` second. Boot merges both copies and keeps the stricter
one, so a trip that only reached the latch still steps `growth_live`/
`small_live` down to `soak` and still satisfies the `>= 3`-trip operator-clear
gate. A corrupt copy is never overwritten (it is copied aside as
`<file>.corrupt.<utc-ts>.<pid>` and the boot stays `KILL_PROCESS`), and
`models/**/*.json` is gitignored so neither copy can ever be committed.

**Emergency sentinel (both writes failed).** If *neither* the latch nor
`models/risk_state.json` could be written — full disk, read-only filesystem, an
`os.replace` that always fails — `_write_emergency_sentinel()` writes
`models/breaker_state.json.EMERGENCY` (plain write + `fsync`, deliberately not
an atomic replace) and the trip call raises `RuntimeError`
(`failed to durably persist the breaker trip ...`). The sentinel carries
`state: KILL_PROCESS` plus the trip's `breaker` block, so:

- every later boot reads it as `KILL_PROCESS` + an active quarantine
  (`[...] EMERGENCY SENTINEL present at ...: the last breaker trip could not be
  persisted. Staying in KILL_PROCESS ...`);
- `resolve_risk_policy()` steps the profile down to `soak`;
- `verify_promotion_evidence()` fails (`EMERGENCY SENTINEL present`, and the
  artifact is reported `UNTRUSTWORTHY`) even with
  `FINANCEBOT_ALLOW_UNEARNED_PROMOTION=true`;
- the bot never removes it. Recovery: fix the disk/filesystem problem, copy the
  sentinel aside for forensics, then delete it deliberately and restart. Deleting
  it while the cause is unfixed simply re-trips on the next breach.

Since `SPEC-W1-14` a circuit-breaker trip is **durable**, so `Restart=on-failure`
cannot re-arm a big profile. On breach the loop:

1. writes the trip to `models/breaker_state.json` **and**
   `models/risk_state.json` — latch first — **before** exiting (temp file +
   `fsync` + `os.replace`; the emergency sentinel above if neither lands):

   ```json
   "state": "KILL_PROCESS",
   "breaker": {
     "tripped_at": "2026-10-26T13:00:00+00:00",
     "trip_count": 2,
     "last_pnl": -1502.0,
     "last_limit": -750.0,
     "quarantine_until": "2026-11-03T13:00:00+00:00",
     "step_down_profile": "soak",
     "last_trip_window_start": "2026-10-25T13:00:00+00:00"
   }
   ```

2. cancels open orders (best effort), then exits `1`.

Log lines to expect (all in the journal, forever, after `Storage=persistent`):

```
[CIRCUIT BREAKER] 24h PnL -1502.00 <= limit -750.00. Shutting down.
[risk] breaker trip #2 persisted to /opt/financebot/models/risk_state.json and /opt/financebot/models/breaker_state.json: pnl=-1502.00 limit=-750.00 quarantine=172800s until=... profile -> soak
```

When only one copy could be written the line names the copy that landed
(`... persisted to /opt/financebot/models/breaker_state.json ONLY (the other copy
could not be written): ...`); when neither landed it is preceded by the
`[risk] EMERGENCY: ...` line naming the sentinel.

**Escalation ladder** (`config.BREAKER_*`, verified by
`tests/test_breaker_quarantine.py`):

| Consecutive trip | Quarantine |
|---|---|
| 1 | 24 h |
| 2 | 48 h |
| 3 | 96 h |
| 4+ | 7 d (cap) |

`trip_count` only resets via a valid operator clear file (§ below) or a full
`BREAKER_QUARANTINE_MAX_SECONDS` (7 d) clean window with no trip.

**What every boot does** (`resolve_risk_policy()`, before any `Broker()`):

| Persisted posture | Boot result | Log |
|---|---|---|
| no breaker block / quarantine expired, `< 3` trips | requested profile (e.g. `growth_live`) — still subject to the evidence gate | `[startup] risk profile=...` |
| quarantine active, request `growth_live`/`small_live` | **`soak`** (`$5`/order, `-$10`/day) — `FINANCEBOT_ALLOW_UNEARNED_PROMOTION` is ignored | `[risk] STEP-DOWN -- ...` |
| quarantine active, request `soak`/`research` | runs at that (already small) sizing; `state` stays `KILL_PROCESS` | `[risk] breaker quarantine active ...` |
| **`trip_count >= 3`** in the window, no valid clear file | `SystemExit(1)` — **no profile starts, not even `soak`** | `[risk] ABORT -- breaker tripped >= 3 times ...` |
| quarantine expired, `< 3` trips | state steps `KILL_PROCESS` → **`FREEZE_NEW_ENTRIES`** (never `NORMAL`) and a fresh promotion decision is required | `[risk] breaker quarantine expired ...` |

A quarantined boot never returns `NORMAL`, and a hand-edited softer `state` is
escalated straight back to `KILL_PROCESS`.

**Operator reset (the only supported way to shorten a quarantine):**

```bash
# 0) Inspect first -- never reset without knowing the trip that fired
journalctl -u financebot --output=cat | grep -E 'CIRCUIT BREAKER|breaker trip|ABORT -- breaker' | tail -20
cat /opt/financebot/models/risk_state.json      # read state + breaker block

# 1) Stop the bot (a reset while running would be raced by the next boot)
systemctl stop financebot

# 2) Preserve the evidence, then write the clear file (bot never writes this)
cp /opt/financebot/models/risk_state.json \
   /root/risk_state.trip.$(date -u +%Y%m%dT%H%M%SZ).json
cp /opt/financebot/models/breaker_state.json \
   /root/breaker_state.trip.$(date -u +%Y%m%dT%H%M%SZ).json   # the companion latch
sudo -u financebot python3 - <<'PY'
import json, pathlib, subprocess
state = json.loads(pathlib.Path('/opt/financebot/models/risk_state.json').read_text())
now = subprocess.run(['date', '-u', '+%Y-%m-%dT%H:%M:%S+00:00'],
                     capture_output=True, text=True, check=True).stdout.strip()
pathlib.Path('/opt/financebot/models/breaker_clear.json').write_text(json.dumps({
    "cleared_at": now,          # MUST be >= breaker.tripped_at
    "operator": "<your name>",  # non-empty string
    "reason": "<what you checked and why the bot may trade again>",  # non-empty
}, indent=2))
print("trip was:", state.get("breaker"))
print("cleared_at:", now)
PY
chown financebot:financebot /opt/financebot/models/breaker_clear.json

# 3) Restart and verify the gate ran. Expect the OPERATOR CLEAR line, then a
#    FREEZE_NEW_ENTRIES state and the requested (small) profile.
systemctl start financebot
journalctl -u financebot -n 30 --output=cat | grep -E 'OPERATOR CLEAR|\[risk\]|\[startup\]'
cat /opt/financebot/models/risk_state.json   # state FREEZE_NEW_ENTRIES, trip_count 0
```

The clear file is **not deleted by the bot**. It stays valid until the next trip
(its `cleared_at` then predates `tripped_at` and it is reported as stale and
ignored, so you must rewrite it for each new trip). Rules:

- **Rejected clears start nothing.** A missing/blank/unparseable `cleared_at`, a
  naive timestamp (no UTC offset), an empty `operator`/`reason`, a non-object
  payload, invalid JSON, or a `cleared_at` **earlier than** `tripped_at` is
  refused (`[risk] OPERATOR CLEAR REJECTED ...` / `... predates the latest trip`)
  and the `trip_count >= 3` start refusal stands. Use a **fresh UTC clock**
  (`date -u +%Y-%m-%dT%H:%M:%S+00:00`); if the host clock rolled back (NTP), sync
  time first (`timedatectl set-ntp true`).
- Clearing **never** produces `NORMAL`: the state becomes `FREEZE_NEW_ENTRIES`, so
  new entries additionally need a passing promotion decision.
- After clearing, the ladder restarts at trip 1 (24 h) — the reset is not a
  licence to keep the old size.
- The clear file does **not** bypass a *corrupt* risk state, a corrupt breaker
  latch (`models/breaker_state.json`), or the emergency sentinel
  (`models/breaker_state.json.EMERGENCY`): repair that per §4 first, and remove
  the sentinel only after the disk/filesystem cause is fixed and the file is
  preserved as evidence.
- Never delete `models/risk_state.json` to clear a quarantine, never hand-edit
  `state` to `NORMAL`, and never set `Restart=always` on the unit.

**Drill (safe, no capital; runs against a scratch directory):**

```bash
cd /root/financeBot && .venv/bin/python - <<'PY'
import json, os, tempfile
from datetime import datetime, timedelta, timezone
import config
d = tempfile.mkdtemp(prefix='w114-drill-')
config.RISK_STATE_PATH = f"{d}/risk_state.json"
config.BREAKER_TRIP_RESET_PATH = f"{d}/breaker_clear.json"
os.environ['FINANCEBOT_RISK_PROFILE'] = 'growth_live'
os.environ['FINANCEBOT_ALLOW_UNEARNED_PROMOTION'] = 'true'
from src import guardrails
base = datetime.now(timezone.utc).replace(microsecond=0)
for i in range(5):
    at = base + timedelta(minutes=i)
    b = guardrails.persist_breaker_trip(pnl=-1502.0, limit=-750.0, now=at)
    print('trip', b['trip_count'], 'until', b['quarantine_until'], 'step_down', b['step_down_profile'])
    try:
        p = guardrails.resolve_risk_policy(now=at + timedelta(seconds=30))
        print('  restart ->', p.profile)          # soak for trips 1-2
    except SystemExit as exc:
        print('  restart REFUSED exit=', exc.code)  # trips 3-5, override ignored
print('--- persisted risk_state.json (scratch dir) ---')
print(open(config.RISK_STATE_PATH).read(), end='')
print('--- companion latch (scratch dir) ---')
print(open(guardrails.companion_breaker_path()).read(), end='')
PY
```

Expected: trips 1-2 restart into **`soak`** (never `growth_live`, despite the
override flag), trips 3-5 **refused** with `exit=1`. Write a valid
`breaker_clear.json` inside that temp dir to see the `FREEZE_NEW_ENTRIES` reset.

**Executed verbatim (2026-10-26, scratch dir, no live state touched):**

```console
[risk] breaker trip #1 persisted to /tmp/w114-drill-i82g935t/risk_state.json and /tmp/w114-drill-i82g935t/breaker_state.json: pnl=-1502.00 limit=-750.00 quarantine=86400s until=2026-10-27T15:56:18+00:00 profile -> soak
trip 1 until 2026-10-27T15:56:18+00:00 step_down soak
[risk] STEP-DOWN -- circuit-breaker quarantine active until 2026-10-27T15:56:18+00:00 (trip_count=1, last_pnl=-1502.0, last_limit=-750.0): requested profile 'growth_live' is stepped down to 'soak'. FINANCEBOT_ALLOW_UNEARNED_PROMOTION is ignored during quarantine.
  restart -> soak
[risk] breaker trip #2 persisted to /tmp/w114-drill-i82g935t/risk_state.json and /tmp/w114-drill-i82g935t/breaker_state.json: pnl=-1502.00 limit=-750.00 quarantine=172800s until=2026-10-28T15:57:18+00:00 profile -> soak
trip 2 until 2026-10-28T15:57:18+00:00 step_down soak
[risk] STEP-DOWN -- circuit-breaker quarantine active until 2026-10-28T15:57:18+00:00 (trip_count=2, last_pnl=-1502.0, last_limit=-750.0): requested profile 'growth_live' is stepped down to 'soak'. FINANCEBOT_ALLOW_UNEARNED_PROMOTION is ignored during quarantine.
  restart -> soak
[risk] breaker trip #3 persisted to /tmp/w114-drill-i82g935t/risk_state.json and /tmp/w114-drill-i82g935t/breaker_state.json: pnl=-1502.00 limit=-750.00 quarantine=345600s until=2026-10-30T15:58:18+00:00 profile -> soak
trip 3 until 2026-10-30T15:58:18+00:00 step_down soak
[risk] ABORT -- breaker tripped >= 3 times within one window (trip_count=3, last_pnl=-1502.0, last_limit=-750.0, tripped_at=2026-10-26T15:58:18+00:00); refusing to start profile 'growth_live' -- every profile (including 'soak') needs an operator clear file at /tmp/w114-drill-i82g935t/breaker_clear.json with {"cleared_at": "<ISO-8601>", "operator": "<name>", "reason": "<why>"}. See OPERATIONS.md (breaker operator reset).
  restart REFUSED exit= 1
[risk] breaker trip #4 persisted to /tmp/w114-drill-i82g935t/risk_state.json and /tmp/w114-drill-i82g935t/breaker_state.json: pnl=-1502.00 limit=-750.00 quarantine=604800s until=2026-11-02T15:59:18+00:00 profile -> soak
trip 4 until 2026-11-02T15:59:18+00:00 step_down soak
[risk] ABORT -- breaker tripped >= 3 times within one window (trip_count=4, last_pnl=-1502.0, last_limit=-750.0, tripped_at=2026-10-26T15:59:18+00:00); refusing to start profile 'growth_live' -- every profile (including 'soak') needs an operator clear file at /tmp/w114-drill-i82g935t/breaker_clear.json with {"cleared_at": "<ISO-8601>", "operator": "<name>", "reason": "<why>"}. See OPERATIONS.md (breaker operator reset).
  restart REFUSED exit= 1
[risk] breaker trip #5 persisted to /tmp/w114-drill-i82g935t/risk_state.json and /tmp/w114-drill-i82g935t/breaker_state.json: pnl=-1502.00 limit=-750.00 quarantine=604800s until=2026-11-02T16:00:18+00:00 profile -> soak
trip 5 until 2026-11-02T16:00:18+00:00 step_down soak
[risk] ABORT -- breaker tripped >= 3 times within one window (trip_count=5, last_pnl=-1502.0, last_limit=-750.0, tripped_at=2026-10-26T16:00:18+00:00); refusing to start profile 'growth_live' -- every profile (including 'soak') needs an operator clear file at /tmp/w114-drill-i82g935t/breaker_clear.json with {"cleared_at": "<ISO-8601>", "operator": "<name>", "reason": "<why>"}. See OPERATIONS.md (breaker operator reset).
  restart REFUSED exit= 1
--- persisted risk_state.json (scratch dir) ---
{
  "state": "KILL_PROCESS",
  "high_watermark_equity": null,
  "last_change_ts": "2026-10-26T16:00:18+00:00",
  "schema_version": 2,
  "equity_anchor": null,
  "breaker": {
    "tripped_at": "2026-10-26T16:00:18+00:00",
    "trip_count": 5,
    "last_pnl": -1502.0,
    "last_limit": -750.0,
    "quarantine_until": "2026-11-02T16:00:18+00:00",
    "step_down_profile": "soak",
    "last_trip_window_start": "2026-10-26T15:56:18+00:00"
  }
}
--- companion latch (scratch dir) ---
{
  "state": "KILL_PROCESS",
  "high_watermark_equity": null,
  "last_change_ts": "2026-10-26T16:00:18+00:00",
  "schema_version": 2,
  "equity_anchor": null,
  "breaker": {
    "tripped_at": "2026-10-26T16:00:18+00:00",
    "trip_count": 5,
    "last_pnl": -1502.0,
    "last_limit": -750.0,
    "quarantine_until": "2026-11-02T16:00:18+00:00",
    "step_down_profile": "soak",
    "last_trip_window_start": "2026-10-26T15:56:18+00:00"
  }
}
```

The JSON files themselves end at the final `}` with no trailing newline, so the
`---` marker printed after each one starts on the same output line in a raw
terminal capture; they are shown here as separate blocks for readability. The
contents are otherwise verbatim.

What the transcript proves, line by line: the trip is persisted **before** the
process would exit (trip N's `[risk] breaker trip #N persisted ...` precedes the
restart attempt); both copies land (`risk_state.json` *and*
`breaker_state.json`); trips 1-2 step `growth_live` → `soak` with the promotion
override explicitly **ignored**; trips 3-5 raise `SystemExit(1)` so *no* profile
starts (not even `soak`) until a valid `models/breaker_clear.json` exists. The
escalation ladder is visible in the `until=` values (24 h → 48 h → 96 h → 7 d
cap). The persisted JSON shows the state left at `KILL_PROCESS`,
`schema_version: 2`, `trip_count: 5`, `step_down_profile: "soak"`, and
`last_trip_window_start` pinned to trip 1 — a restart loop provably cannot
re-arm `growth_live`.

**`models/equity_curve.jsonl` (24h rolling PnL):** deleting or truncating this
file does not "reset PnL to zero" — with no usable history the executor reports
rolling PnL as **unknown**, which **denies new entries** until a 24h window
exists again (or until the persisted `equity_anchor` in `risk_state.json` can
supply it). Archive a copy before touching it. A corrupt **line** is tolerated
(skipped with a WARN, last valid sample wins), but an unreadable file means
"unknown PnL" (entries denied), and reordering or back-dating samples corrupts
the window.

---

## 5. Current runtime posture (verified 2026-10-25)

`/etc/financebot.env` (relevant lines):

```
FINANCEBOT_PAPER=true
FINANCEBOT_ENGINE=legacy
FINANCEBOT_UNIVERSE_STRICT=true
FINANCEBOT_LOOP_INTERVAL_SECONDS=150
FINANCEBOT_UNIVERSE_MAX_AGE_HOURS=200
FINANCEBOT_RISK_PROFILE=growth_live
FINANCEBOT_SLOTS_FOLLOW_UNIVERSE=true
FINANCEBOT_ALLOW_UNEARNED_PROMOTION=true
```

- `growth_live`: per-order cap `min($5,000, 12% × equity)`; daily breaker
  −$750; drawdown ladder −3%/−5%/−8%/−12%.
- **The promotion gate is currently overridden.** `verify_promotion_evidence`
  now requires **≥50 ledger fills, positive net realized PnL after fees, p95
  arrival-reference slippage ≤ 25 bps and no unreconciled activities** from
  `models/account_ledger.db` (CSV PnL is not evidence, see §4); the book is
  negative, so a restart without `ALLOW_UNEARNED_PROMOTION=true` will **abort at
  startup** (this already happened once — see §6). The override prints a loud
  banner at every boot, by design, and still cannot bypass a corrupt/KILL risk
  state or an active breaker quarantine.
- **The live tree has no synced accounting ledger yet** (the ledger code is part
  of the uncommitted batch, §5b). Once deployed, an unbuilt ledger fails the gate
  closed — build it with `audit_account.py` *before* removing the override.
- **Do not change the risk profile, override, or sizing knobs without an
  explicit operator decision.** The audit recommendation (roll back to
  `soak`/`small_live`) is a *pending decision*, not an instruction to act.

---

## 5b. In-flight work — owned by the pi session (inventory 2026-10-25)

The working tree contains a substantial **uncommitted feature batch authored by
another agent** (pi). HEAD (`f0a5b6d`) is **309/309 tests green**; the working
tree is now **894 passed / 0 failed** (see the suite state below). **The pi
session owns finishing it** — the remaining work is committing it, not fixing it.

**Wave 1 status (verified 2026-10-26):** every Wave 1 item `SPEC-W1-01` ..
`SPEC-W1-14` is implemented in this tree and green — the suite is
`894 passed, 0 failed, 0 errors, 0 skipped` (1 warning — see the suite state
below). The operations
half of the wave is not merely unit-green: the `SPEC-W1-13` silence drill (both
the critical and the no-alert-fatigue control), the `SPEC-W1-14` five-iteration
trip/restart quarantine drill, the systemd unit verification and the journald
config/retention checks were **executed on 2026-10-26 and transcribed verbatim**
in §3 and §4b. What is *not* done is deployment and commit: the batch is still
uncommitted, and syncing `/opt/financebot` / installing units stays behind the
Wave 2 `FBOT-07` ablation deploy gate (§1, `Vision.md`).

Uncommitted/untracked WIP:

| Area | Files |
|---|---|
| Accounting truth layer | `src/accounting.py`, `src/account_sync.py`, `src/account_dashboard.py`, `audit_account.py`, `tests/test_accounting.py`, `tests/test_account_sync.py`, `tests/test_account_dashboard.py` |
| Replay / research replay | `src/replay.py`, `research_replay.py`, `tests/test_replay.py`, `tests/test_research_replay.py` |
| Portfolio & hedge research | `tests/test_portfolio_sharpe.py`, `tests/test_hedge_correlation_guard.py` |
| Validation & data | `src/validation.py`, `tests/test_calendar_validation.py`, `tests/test_data.py` |
| Loop & risk plumbing | `src/execution.py`, `src/broker.py`, `src/data.py`, `src/macro.py`, `src/portfolio_manager.py`, `src/sentiment.py`, `src/trade_log.py`, `src/analytics.py`, `src/guardrails.py`, `src/model_io.py`, `src/strategist.py`, `src/tactical_executor.py`, `config.py`, `train.py`, `train_dual.py`, `run_bot.py`, `curate_universe.py`, `generate_sentiment.py`, `dashboard.py`, `backtest.py` |
| Wave-1 startup contract | `src/startup_contract.py`, `tests/test_startup_contract.py`, `tests/test_tactical_contract.py` |
| Wave-1 ops (`SPEC-W1-13`/`-14`) | `ops/watchdog.py`, `deploy/financebot-alert@.service`, `deploy/financebot-watchdog.service`, `deploy/financebot-watchdog.timer`, `deploy/journald-financebot.conf`, `deploy/financebot.service`, `tests/test_watchdog.py`, `tests/test_breaker_quarantine.py` |
| Docs & test hygiene | `README.md`, `README_SIMPLE.md`, `CHANGELOG.md`, `tests/conftest.py`, `tests/test_test_isolation.py`, plus several legacy test files |

Wave-1 core hardening added on top of that batch (`SPEC-W1-01`..`SPEC-W1-14`,
`FBOT-01`): `src/startup_contract.py` (pre-broker live startup gate),
`F1` legacy `embargo_bars` path, `F2` `forward_label_end_times` index
preservation, `F3` retrieval-stamped `available_at`, `F4` order-ACK vs fill
truth separation, `D1` mandatory validation gate (`assert_validation_gate`),
`D2` regressor/classifier dispatch + no silent model fallback, `D3` deterministic
`regime` contract, `P0-A` intraday PIT bars + horizon edge gate, `P0-B`
vintage-safe revision IDs + SEC `acceptanceDateTime`, `P0-C` fail-closed corrupt
risk state + true 24h rolling PnL, `P0-D` ledger-backed promotion evidence,
`SPEC-W1-13` dead-man's-switch alerting (`deploy/financebot-alert@.service`,
`financebot-watchdog.timer` + `ops/watchdog.py`, persistent-journald drop-in),
`SPEC-W1-14` durable breaker quarantine (trip persisted before exit, escalating
`soak` step-down, `>= 3`-trip operator-clear gate, see §4b).
Their tests: `test_startup_contract.py`, `test_tactical_contract.py`,
`test_intraday_pit.py`, `test_horizon_edge_gate.py`, `test_macro_vintage.py`,
`test_model_io_estimator.py`, `test_validation_gate.py`,
`test_risk_fail_closed.py`, `test_rolling_pnl.py`, `test_staleness.py`,
`test_promotion_evidence.py`, `test_trade_log.py`, `test_watchdog.py`,
`test_breaker_quarantine.py`.

**Suite state (last verified 2026-10-25, re-verified 2026-10-26, after the
breaker-latch/promotion-gate fix):** `.venv/bin/python -m pytest -q` is
**894 passed, 0 failed, 0 errors, 0 skipped** (1 warning: a `websockets.legacy`
`DeprecationWarning` from the test-side sentiment generator; the 2026-10-26 run
reported it as `894 passed, 1 warning in 26.46s`). Re-run the command
for the current count. The earlier 10 failures (`test_calendar_validation`,
`test_execution_hybrid`, `test_macro_connectors`, `test_data`) are resolved in
this working tree. Nothing here is committed yet — the batch awaits the commit in
`SPEC-W1-12`.

Rules for this WIP:

1. **Finish it first.** The suite is green; the remaining step is the review +
   commit of this batch (with its CHANGELOG + README updates) before starting new
   work. Do not start parallel features.
2. **Do not duplicate work.** This batch already builds true-price accounting
   (retiring the logged-price PnL approximation) and replay tooling — verify
   against `src/accounting.py` / `src/replay.py` before touching decision-queue
   items #6 or #7 below; item #3 is already wired (§7).
3. **Do not revert or rewrite it** just to get green — fix forward and keep the
   intended semantics documented in the tests.
4. `docs`-only commits from the opencode session (`f0a5b6d`, this file) are
   separate by design; leave them alone.

---

## 6. Incident log (read before restarting anything)

| When | Event | Lesson |
|---|---|---|
| Sep 3 | Permission error crash-loop (`models/` root-owned) → burst-limited | After changing ownership under `/opt`, always `chown -R financebot:financebot` |
| Sep 15 | Promoted to `growth_live` (gate passed honestly: 63 fills, positive) | Promotion is evidence-gated; the override is a deliberate exception |
| Oct 1 | LQD ejected −$170 by strategist DISCARD (rate thesis) | Strategist cadence works, but up to 7 days behind a fast regime |
| **Oct 14 07:49** | **Circuit breaker fired**: 24h PnL −$1,502 ≤ −$750 → `sys.exit(1)` | The safety belt works |
| Oct 14 07:49–51 | 5 automatic restarts each re-armed growth_live → re-tripped → **StartLimitBurst** | There is **no re-arm policy**; the unit parks in `failed`. **Fixed** by `SPEC-W1-14` (durable quarantine + `soak` step-down; drill-verified 2026-10-26, §4b) |
| Oct 14 → Oct 23 | **Bot silently down for 9 days** (revived externally) | **No down-alerting existed.** Positions sat unmanaged through the AI selloff (AMD −17% unhedged). **Fixed** by `SPEC-W1-13` (watchdog + `OnFailure=`; drill-verified 2026-10-26, §3) |
| Oct 23 | Revival session: PSQ +$327.48 (best YTD trade), AMD −$235.34 (worst) | Inverse hedges pay in selloffs; a dead bot cannot defend |
| Oct 25 | Journald had rotated mid-October logs | Forensics survived only via `trades_log.csv`; **journald persistence was not configured**. **Fixed** by `SPEC-W1-13` (`deploy/journald-financebot.conf`; the host now retains 3.9G of active+archived journals — §3, §7 item 4) |
| Oct 26 | `SPEC-W1-14` shipped: the trip is persisted (`fsync` + `os.replace`) **before** exit, with a 24h→48h→96h→7d quarantine, automatic `soak` step-down, and a `>= 3`-trip operator-clear gate (`models/breaker_clear.json`). A restart loop can no longer re-arm `growth_live` | Restart policy is safe **only because** the quarantine is durable; reset is an explicit operator act (§4b) |
| **Oct 26 (drills)** | Wave-1 ops drills executed and transcribed: silence `31m` → `exit=2` critical (`missing_telemetry`), `2m` control → `exit=0`; 5-trip breaker loop → trips 1-2 `soak` step-down, trips 3-5 `SystemExit(1)`; all 4 units `systemd-analyze verify` clean (`rc=0`); journald drop-in validates and the host retains 3.9G persistently | Down-alerting and the re-arm policy are now **reproduced evidence, not prose** — re-run §3/§4b after any change to the watchdog, breaker or units |

---

## 7. Decision queue (in priority order)

1. **Down-alerting** — systemd `OnFailure=` hook + a dead-man's-switch check
   (no `[telemetry]` line for >30 min ⇒ alert). A 9-day outage must be
   impossible to miss. ✅ **Implemented & drill-verified in repo (`SPEC-W1-13`)**:
   `deploy/financebot.service` `OnFailure=`, `deploy/financebot-alert@.service`,
   the independent `financebot-watchdog.timer` + `ops/watchdog.py`, and
   `tests/test_watchdog.py` (see §3). Executed 2026-10-26:
   `ops/watchdog.py --once --simulate-silence 31m` ⇒ `exit=2`, critical
   `missing_telemetry`; `--simulate-silence 2m` ⇒ `exit=0`, `ok` (no alert
   fatigue); `systemd-analyze verify` clean on all four units — verbatim
   transcripts in §3. **The remaining step is deployment, not development:**
   syncing `/opt/financebot` and installing/enabling the units on the host rides
   the Wave 2 `FBOT-07` ablation deploy gate (§1 / `Vision.md`). Until that gate
   opens the repo tree is the verified artifact and the live host still has no
   watchdog — do not report the host as covered.
2. **Breaker re-arm policy** — ✅ **Implemented & drill-verified in repo
   (`SPEC-W1-14`)**: the trip is durable, the boot steps down to `soak`, and
   `>= 3` trips require an explicit operator clear file (§4b). The five-iteration
   trip/restart drill (2026-10-26, scratch state dir, promotion override forced
   **on**) verified: trips 1-2 step `growth_live` → `soak` even with
   `FINANCEBOT_ALLOW_UNEARNED_PROMOTION=true` (the STEP-DOWN line says the
   override is ignored); trips 3-5 abort with `SystemExit(1)` and *no* profile
   starts — not even `soak` — until `models/breaker_clear.json` exists. The
   persisted `risk_state.json` shows `KILL_PROCESS`, `trip_count: 5`,
   `step_down_profile: "soak"` (verbatim transcript + JSON in §4b). Remaining
   operational step: remove `FINANCEBOT_ALLOW_UNEARNED_PROMOTION=true` from
   `/etc/financebot.env` so the promotion gate is honest again (see item 5).
3. **fills-log true-price accounting** — ✅ **Implemented & wired
   (`SPEC-W1-11`)**: `src/accounting.py` `AccountingLedger.open_readonly(...)
   .trading_evidence()` is now the **sole** PnL/fill/slippage source for
   `verify_promotion_evidence()` (`src/guardrails.py`) and
   `src/account_dashboard.py`; CSV PnL is retired from promotion decisions
   (`tests/test_promotion_evidence.py`, `tests/test_accounting.py`,
   `tests/test_account_dashboard.py`). `trades_log.csv` PnL survives only as a
   labeled *estimate* for debugging (§4). Remaining: build the live ledger with
   `audit_account.py` in the deploy tree before the override can be removed
   (§5 — an unbuilt ledger fails the gate closed).
4. **Journald persistence** — `Storage=persistent` + size cap. ✅ **Implemented
   & verified (`SPEC-W1-13`)**: `deploy/journald-financebot.conf`
   (`Storage=persistent`, `SystemMaxUse=2G`, `SystemMaxFileSize=200M`,
   `MaxRetentionSec=30day`, `Compress=yes`) validated with
   `systemd-analyze cat-config` against a staged root — the resulting effective
   `[Journal]` block is in §3. Host retention verified: `journalctl --disk-usage`
   = `Archived and active journals take up 3.9G in the file system.` with
   `/var/log/journal` present. **Caveat, read it before trusting the cap:** the
   drop-in is **not installed on this host yet** (`/etc/systemd/journald.conf.d/`
   does not exist), so today's 3.9G is pre-cap history and `SystemMaxUse=2G`
   only starts applying after installation + a `systemd-journald` restart — that
   install (and the re-check of `--disk-usage` ≤ 2G across a rotation/reboot)
   rides the `FBOT-07` deploy gate (§1).
5. **Size rollback** — audit verdict: `growth_live` + override exceeds the
   demonstrated edge. Recommended posture: `soak` ($5) or `small_live` ($1k)
   until expectancy is re-earned.
6. **Verdict-quality experiment** (do this before any strategy rewrite):
   compute forward returns of strategist KEEP vs DISCARD symbols from the
   42 cached verdicts. Positive spread ⇒ the LLM layer has signal; zero ⇒ the
   strategist is noise. The pi WIP replay tooling (`src/replay.py`,
   `research_replay.py`) may already supply the harness — check first.
7. **Sizing-notebook analysis** — 500+ `sizing_log.csv` rows: did
   conviction/vol sizing beat flat $5k, risk-adjusted? (May piggyback on the
   WIP `tests/test_portfolio_sharpe.py` work.)
8. **PSQH name-collision fix** — designed and live-verified (use the exact
   quoted fund name from Alpaca's asset `name` in the news query; bare tickers
   collide, e.g. PSQ vs PSQ Holdings). Not built yet.
9. **Dual-engine go-live path** — `build_feature_store.py` +
   `train_dual.py` exist but have **never run on this VPS**; the strategist
   currently uses deterministic fallbacks. This is the highest-upside unfinished
   workstream.

**Pre-registered kill criteria:** if net-of-cost expectancy is ≤ 0 over ≥100
additional fills at small size (6–8 weeks), declare the *price-model thesis*
dead and rebuild the signal (multiagent research engine feeding
`expected_return`), not the platform.

---

## 8. Operator rules

- **Check §5b before starting anything.** If the tree has another agent's WIP
  (it does, as of 2026-10-25), finish/commit that first; never build alongside
  it.
- **One operator at a time.** Do not let two agent sessions (opencode, pi,
  hermes) mutate the repo or the live box concurrently. Check for
  unexpected `ActiveEnterTimestamp` changes before assuming state.
- **Language:** Python 3.11+ per `AGENTS.md`. This is the documented exception
  to pi's global Rust-first default (ML/trading stack).
- Tests: `cd /root/financeBot && .venv/bin/python -m pytest -q` (894 green,
  0 failed; fully offline/mocked — any network access in tests is a bug).
- Never `systemctl restart financebot` without checking the startup log
  afterwards: a failed evidence gate exits immediately.
- `/opt/financebot/.git` is a stale artifact — treat `/opt` as deploy-only.

---

## 9. Useful commands

```bash
# status & health
systemctl status financebot --no-pager
systemctl list-timers 'financebot-*'
journalctl -u financebot -n 40 --output=cat
journalctl -u financebot -f | grep -E '\[telemetry\]|\[risk\]|\[strategist\]|\[gardener\]|\[universe\]'

# recent submissions (ACKs -- no PnL) / verdicts / sizing
tail -20 /opt/financebot/order_acks_log.csv
cat /opt/financebot/models/strategist_verdicts.json
tail -20 /opt/financebot/models/sizing_log.csv

# authoritative fills + PnL (never a CSV): read-only snippet in section 4
# 24h rolling-PnL anchor samples
tail -5 /opt/financebot/models/equity_curve.jsonl
# risk state (schema_version 2; corrupt state => KILL_PROCESS, see §4)
cat /opt/financebot/models/risk_state.json

# breaker quarantine status + operator clear file (see §4b)
cd /opt/financebot && .venv/bin/python -c "\
from src.guardrails import load_breaker_status; import json; \
print(json.dumps(load_breaker_status(), indent=2))"
ls -l /opt/financebot/models/breaker_clear.json 2>/dev/null || echo 'no operator clear file'
journalctl -u financebot --output=cat | grep -E 'breaker trip|QUARANTINE|STEP-DOWN|ABORT -- breaker|OPERATOR CLEAR' | tail -20

# manual research runs (as root with env sourced)
set -a && source /etc/financebot.env && set +a
cd /opt/financebot && .venv/bin/python curate_universe.py --dry-run
systemctl start financebot-sentiment.service   # regenerate today's mood card
systemctl start financebot-curate.service      # run weekly curation now
```
