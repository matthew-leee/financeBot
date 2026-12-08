# OPERATIONS.md — financeBot live-run runbook & handoff

> **Final goal (verbatim from `Vision.md:8`):** Final goal: production-ready, risk-adjusted net-profitable autonomous multi-asset trading and prediction-market platform (financeBot)—combining a leakage-safe Dual-Horizon quantitative engine, a Political-Economical & Asymmetric Primary Intelligence Engine v2 powered by a cost-bounded 2-tier hybrid System 2 router (role-based routing configured in `config.py`, `src/llm/router.py`, `src/system1/client.py`, and `/etc/financebot.env`, with the permanent banned-model list enforced via `BANNED_MODELS` per `Decisions.md` `D-033`), an event-driven calibrated System 1 tactical rubric over OpenRouter's native `/api/alpha/decisions` endpoint (per `Decisions.md` `D-034`), idle-cash Treasury yield sweep (SGOV), and parallel evidence-gated paper-trading tracks for Polymarket CLOB and Hyperliquid perpetuals/funding-rate arbitrage.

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

Editing `/root` alone changes nothing in production. Deploy explicitly.

### Real 5-Step Deploy Gate (`SPEC-W7-07a`, `FBOT-02`, `FBOT-07`)

Historical note: Wave 2's synthetic-fixture `research_ablation.py` /
`ops/deploy_gate.py` gate is retired as a deploy blocker. A deploy is
**blocked** until all five steps below pass in order; there is no bypass
flag.

```bash
# 1. Offline unit/regression tests green.
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. .venv/bin/python -m pytest -m "not live_data" -p no:cacheprovider -q

# 2. Real-internet read-only @pytest.mark.live_data suite green.
# conftest.py auto-loads /etc/financebot.env for live_data tests.
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. .venv/bin/python -m pytest tests/test_live_news_pipeline.py tests/test_live_venues_and_broker_readonly.py -p no:cacheprovider -v

# 3. Independent cross-vendor read-only review PASS (including AGENTS.md
#    Rule #10 live-wiring check). The reviewer runs the evidence commands
#    itself; author-pasted output is not evidence.

# 4. Sync + unit sync + restart (only after steps 1-3 pass).
rsync -a --exclude '.venv' --exclude '/models/' --exclude '/data/' \
  --exclude '/active_universe.json' --exclude '/daily_sentiment.json' --exclude '/artifacts/' \
  --exclude '*.csv' --exclude '__pycache__' \
  /root/financeBot/ /opt/financebot/
chown -R financebot:financebot /opt/financebot
systemctl daemon-reload
systemctl restart financebot

# 5. Post-deploy live verification.
systemctl is-active financebot financebot-watchdog.timer financebot-intel.timer financebot-venues-runner financebot-dashboard
# Oneshot units (financebot-intel.service, financebot-watchdog.service) are
# inactive between runs by design — check them via result/status instead:
systemctl show -p Result -p ExecMainStatus financebot-intel.service
systemctl show -p Result -p ExecMainStatus financebot-watchdog.service
journalctl -u financebot -n 15 --output=cat
cat /opt/financebot/models/live_news_status.json
curl -s http://127.0.0.1:8501/_stcore/health
# Expect: clean journal, live_news_status healthy=true + fresh, dashboard
# health ok, Dual-Latch DISARMED (FINANCEBOT_PAPER=true).
```

A blocked gate means "do not deploy", not "deploy anyway and watch".
Break-glass decisions require an explicit owner decision recorded in §7;
there is no CI bypass.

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
- **Owner authority vs. AI lock (approved Phase 0 governance contract per
  `SPEC-W7-07a`, landed in dev by Stage 1 `SPEC-W7-07b`):** root-owned `/etc/financebot.env` IS the owner's
  configuration authority for universe size, slots, risk sizing, optional
  virtual equity, and daily AI budget. AI/model logic can NEVER raise or
  bypass risk limits, slot limits, daily AI budget caps, or Dual-Latch
  live-money locks (`reduce_only` exits are never clamped). Valid owner
  overrides are honored — never clamped or crashed by artificial hardcoded
  ceilings (no 50-stock or sub-dollar startup crash caps).
- **CURRENT CODE BEHAVIOR (dev `/root/financeBot`, Stage 1 `SPEC-W7-07b`
  landed; `/opt/financebot` stays on its verified live build until an
  owner-authorized deploy):**
  `config.py` enforces `FINANCEBOT_LLM_DAILY_BUDGET_USD <= 50.00`
  (default `$2.00/day`), `FINANCEBOT_SYSTEM1_DAILY_BUDGET_USD <= 25.00`
  (default `$0.25/day`), and `FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE <= 5000`
  (`MAX_LIVE_UNIVERSE_SIZE = 500` default); `FINANCEBOT_VIRTUAL_EQUITY_USD`
  is implemented (Option 2A virtual bankroll).
  `FINANCEBOT_SLOTS_FOLLOW_UNIVERSE` defaults to `true` (uncapped
  universe-following slots, bounded naturally by min order notional, max
  symbol weight, and `<= 100%` gross exposure). Values above the sanity
  caps still raise `ValueError` at startup.
- **LANDED DEV STAGES 1–6 (`SPEC-W7-07a`..`SPEC-W7-07g`, dev `/root/financeBot`;
  `/opt/financebot` remains on its verified live build with `FINANCEBOT_PAPER=true`
  and Dual-Latch `DISARMED` pending owner-authorized deploy):** Stage 1
  (`07b`) unlocked the artificial cages (universe cap, Option 2A sizing,
  uncapped slots, owner-configured daily AI budgets); Stage 2 (`07c`) fixed the
  `news.jsonl` merge, live scoped ledger + `SGOV` sweep, and hardened the
  watchdog/systemd units; Stage 3 (`07d`/`07d2`) added dynamic market-wide US
  stock discovery, SEC/Form 4 fixes, and live `run_dual()` wiring plus the live
  read-only suite; Stage 4 (`07e`) wired broad Polymarket/Kalshi/Hyperliquid
  discovery and engines `1A`/`1B`/`2A`/`2B`/`2C`/`3`; Stage 5 (`07f`) wired the
  System 1 fast checker, S2/S3 catalyst verdicts, the live capital router, and
  the `AgyClient` fast-check; Stage 6 (`07g`) fixed the Polymarket/Kalshi
  default-transport headers, closed the real-internet read-only coverage gaps
  (all 8 FRED series, Polymarket `prices-history`/`fee-rate`, capped OpenRouter
  sentiment + curator, Rule #10/Dual-Latch/systemd audit), and synced these
  active docs. `$0` real money remains behind Dual-Latch throughout.
- Key runtime knobs: `FINANCEBOT_PAPER`, `FINANCEBOT_RISK_PROFILE`,
  `FINANCEBOT_SLOTS_FOLLOW_UNIVERSE`, `FINANCEBOT_MAX_OPEN_POSITIONS`,
  `FINANCEBOT_MAX_POSITION_PCT`, `FINANCEBOT_MAX_POSITION_SIZE_ABS`,
  `FINANCEBOT_DAILY_LOSS_LIMIT_ABS`, `FINANCEBOT_VIRTUAL_EQUITY_USD`,
  `FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE`, `FINANCEBOT_LLM_DAILY_BUDGET_USD`,
  `FINANCEBOT_SYSTEM1_DAILY_BUDGET_USD`, `FINANCEBOT_SYSTEM1_ENABLED`,
  `FINANCEBOT_AGY_ENABLED`, `FINANCEBOT_PM_LLM_ENABLED`,
  `FINANCEBOT_LIVE_<VENUE>_ARMED`.

---

## 3. Services & timers

| Unit | Schedule | Purpose |
|---|---|---|
| `financebot.service` | continuous (loop every 150 s) | trading loop (dual engine, `run_bot.py --engine dual`) |
| `financebot-watchdog.timer` → `.service` | every 5 min (`OnCalendar=*:0/5`, `Persistent=true`) | independent dead-man's switch: `ops/watchdog.py --once`, exit 0/1/2 |
| `financebot-alert@.service` | `OnFailure=` hook, or a manual drill start | alert target: journal `[ALERT]` line (+ optional bounded webhook) |
| `financebot-sentiment.timer` → `.service` | weekdays ~10:30 UTC (+0–5 min jitter) | daily mood card (`daily_sentiment.json`) via OpenRouter LLM |
| `financebot-curate.timer` → `.service` | Sundays 22:00 UTC (+0–5 min jitter) | weekly universe curation (`active_universe.json` + `models/universe_rationale.json`) |
| `financebot-venues.service` *(Wave 7, repo-staged)* | continuous (`ops/offensive_tournament.py --loop`) | 24/7 read-only live-book multi-venue paper tournament scorecard & `[telemetry]` emitter (`FINANCEBOT_PAPER=true`, monitored via `ops/watchdog.py --check-venues`) |
| `financebot-venues-runner.service` *(Wave 7A `SPEC-W7-06b`/`06d`/`06f`)* | continuous (`ops/venues_paper_runner.py --loop`) | 24/7 paper-only public venue collector/runner (Hyperliquid + volume-sorted Polymarket + Kalshi v3 liquid books) populating `hl_paper.db`, `polymarket_positions.db`, `scoring.db`, and atomic `models/graduation_inputs.json` (`FINANCEBOT_PAPER=true`, zero signing/write endpoints) |
| `financebot-intel.timer` → `.service` *(Wave 7 `SPEC-W7-06l`)* | every 10 min (`ops/intel_collector.py --once`) | 24/7 live news & intel collector (Real-Time GDELT Context 2.0, Alpaca News, SEC 8-K, GPR `.xls`, FRED, Policy RSS) writing `news.jsonl`, `live_headlines.jsonl`, `intel_store.db`, `records.jsonl`, and `models/live_news_status.json` |
| `financebot-dashboard.service` *(Wave 7A `SPEC-W7-06g`/`06m`)* | continuous (`streamlit run dashboard_v16.py`, `127.0.0.1:8501` → `https://finance.lickjai.date`) | strictly read-only (`?mode=ro`, `ProtectSystem=strict`) interactive Wave 7 V16 Multi-Venue Command Center UI (including Live News Query Pipeline Health on masthead, KPI strip, Operational Health Banner, and Tab `05D`) fronted by Cloudflare Tunnel (`pi`) + Zero Trust Access (`Owner only`) |

The three `SPEC-W1-13` units and the journald drop-in are **installed and
enabled on this host** (2026-10-26) — see “Live host installation verification”
at the end of this section for the verbatim outputs.

Landed in dev (`SPEC-W7-07c`, `/root/financeBot`): `ops/watchdog.py` coverage
extends to `financebot-venues-runner` (the default `--venues-unit`),
`models/live_news_status.json` freshness (plus non-empty `news.jsonl`), and
`financebot-dashboard` health (`/_stcore/health` probe), so a stale venue runner,
stale news status, or dead dashboard pages the same as a dead trading loop.
On `/opt/financebot` the new checks remain repo-staged until the
owner-authorized deploy installs the updated units
(`deploy/financebot-watchdog.service` sets
`FINANCEBOT_WATCHDOG_CHECK_VENUES=true`,
`FINANCEBOT_WATCHDOG_CHECK_NEWS=true`, and
`FINANCEBOT_WATCHDOG_CHECK_DASHBOARD=true` before
`EnvironmentFile=-/etc/financebot.env`, which can still override them).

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

**Host install (one-time per host; executed on this VPS 2026-10-26 — verbatim
outputs in “Live host installation verification” below):**

```bash
cd /root/financeBot                    # the repo tree is the source of truth
chown financebot:financebot /opt/financebot/ops   # waiter runs as the bot user
sudo install -m 0644 deploy/financebot-alert@.service \
        deploy/financebot-watchdog.service deploy/financebot-watchdog.timer \
        /etc/systemd/system/
sudo install -D -m 0644 deploy/journald-financebot.conf \
     /etc/systemd/journald.conf.d/50-financebot.conf
sudo systemctl daemon-reload           # loads units; restarts NOTHING
sudo systemctl enable --now financebot-watchdog.timer
sudo systemctl start financebot-watchdog.service       # one immediate tick
sudo systemctl start financebot-alert@drill.service    # alert channel drill
systemctl list-timers financebot-watchdog.timer        # next tick <= 5 min
```

`OnFailure=` is installed as a **drop-in**, never by replacing the live unit —
replacing `/etc/systemd/system/financebot.service` would need `systemctl restart
financebot`, i.e. an outage taken to install an outage detector:

```bash
sudo mkdir -p /etc/systemd/system/financebot.service.d
printf '[Unit]\nOnFailure=financebot-alert@%%n.service\n' \
  | sudo tee /etc/systemd/system/financebot.service.d/10-onfailure.conf
sudo systemctl daemon-reload
systemctl show financebot -p OnFailure     # picked up without a restart
```

`systemctl restart financebot` was **not** run and is not required: the running
process keeps its PID and its positions, and `daemon-reload` applies the drop-in.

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

   **Heartbeat discovery on a legacy-engine host (fixed 2026-10-26).**
   `ops/watchdog.py` ages broker truth and market data from two independent
   channels and takes the **newest of each** (`max`, never a lowered threshold):

   1. **Artifacts** — `models/portfolio_state.json`,
      `models/inventory_state.json`, `data/feature_store/records.jsonl` (dual
      engine only), and now `models/bot_state.json`: the legacy loop stamps
      `last_broker_truth_at` (trusted snapshot) and `last_market_data_at`
      (non-empty bar read) **every pass**, falling back to the file's mtime for a
      pre-heartbeat state file.
   2. **Journal lines** — `[telemetry] pass start: equity=… positions=…`
      (broker truth) and `[loop] <SYM>: … price=…` (market data), scraped from
      `journalctl -u financebot`. A bare `[telemetry] pass=1` marker proves
      nothing about either channel and deliberately supplies no stamp.

   Before that fallback a legacy host had no per-pass artifact at all, so a
   perfectly healthy loop warned `missing_market_data` on every tick. The live
   tick now reports `healthy=true` / `exit=0` against the running
   `financebot.service`; `diagnostics.journal_broker_truth_hits` /
   `journal_market_data_hits` show which channel supplied the stamps.

   If your engine writes a *different* per-pass artifact, pass it instead (a
   **colon-separated** list in `/etc/financebot.env`, read via
   `EnvironmentFile=-`, or repeated `--market-data-path` on `ExecStart`):

   ```bash
   FINANCEBOT_WATCHDOG_MARKET_DATA_PATH=/opt/financebot/some-per-pass-artifact
   ```

   An explicitly supplied path is **authoritative**: when it is absent the
   watchdog reports the artifact missing instead of silently substituting
   `bot_state.json`. Do **not** point it at a daily or trade-only file to silence
   the warn: it will simply become `stale_market_data`/`missing_market_data`
   again, which is the intended signal rather than noise to be muted.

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
These two runs predate the host install and read the dev tree; they pin the
drill *semantics*. The host-installed equivalents run as
`/opt/financebot/.venv/bin/python /opt/financebot/ops/watchdog.py` and were
re-executed after the install (“Live host installation verification” below).
`--simulate-silence` touches no live state and makes no network call. The verdict
object is printed as exactly one JSON line by the tool (not re-wrapped here):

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

**Journald drop-in + host persistence: installed and verified on this host
(2026-10-26).** The drop-in lives at
`/etc/systemd/journald.conf.d/50-financebot.conf`, the effective configuration
picks it up, and the journal is persistent across boots — verbatim outputs in
“Live host installation verification” below (`--disk-usage` 1.7G under the 2G
cap, three boots retained, `/var/log/journal` present).

### Live host installation verification (2026-10-26, verbatim)

Executed on the VPS that runs the live loop. **`financebot.service` was never
stopped or restarted during the install** (`NRestarts=0`,
`ActiveEnterTimestamp` unchanged — proof below).

```console
$ ls -ld /opt/financebot/ops
-rwxr-xr-x 2 financebot financebot 4096 Oct 26 16:50 /opt/financebot/ops

$ ls -l /etc/systemd/system/financebot-alert@.service \
        /etc/systemd/system/financebot-watchdog.service \
        /etc/systemd/system/financebot-watchdog.timer \
        /etc/systemd/system/financebot.service.d/10-onfailure.conf
-rw-r--r-- 1 root root 3112 Oct 26 16:52 /etc/systemd/system/financebot-alert@.service
-rw-r--r-- 1 root root 3392 Oct 26 16:52 /etc/systemd/system/financebot-watchdog.service
-rw-r--r-- 1 root root 1135 Oct 26 16:52 /etc/systemd/system/financebot-watchdog.timer
-rw-r--r-- 1 root root   45 Oct 26 16:52 /etc/systemd/system/financebot.service.d/10-onfailure.conf

$ cat /etc/systemd/system/financebot.service.d/10-onfailure.conf
[Unit]
OnFailure=financebot-alert@%n.service
```

**1. `OnFailure=` is active on the running bot unit, with no restart:**

```console
$ systemctl show financebot -p ActiveEnterTimestamp -p NRestarts -p OnFailure
OnFailure=financebot-alert@financebot.service.service
ActiveEnterTimestamp=Sat 2026-10-24 23:57:02 UTC
NRestarts=0
```

`%n` expands to the failing unit's full name, so the instance really is
`financebot-alert@financebot.service.service` (template `financebot-alert@` +
instance `financebot.service.service`); `systemctl show` names it verbatim above
and `journalctl -u financebot-alert@financebot.service.service` resolves. The
same expansion gives `financebot-alert@financebot-watchdog.service.service` for
the watchdog. `ActiveEnterTimestamp` is still the pre-install 2026-10-24 boot
and `NRestarts=0`: **the install touched no running process.**

**2. Watchdog timer enabled, and one live tick against the running bot:**

```console
$ systemctl is-enabled financebot-watchdog.timer
enabled

$ systemctl list-timers financebot-watchdog.timer
NEXT                            LEFT LAST PASSED UNIT                      ACTIVATES
Mon 2026-10-26 16:55:08 UTC 1min 19s -         - financebot-watchdog.timer financebot-watchdog.service

$ systemctl show financebot-watchdog.service -p Result -p ExecMainStatus -p ActiveState -p SubState
ActiveState=inactive
SubState=dead
Result=success
ExecMainStatus=0
```

`Type=oneshot`: `inactive (dead)` after a **successful** run is the healthy
state (a non-zero exit would be `failed` and would fire `OnFailure=`). The tick
itself, verbatim (single JSON line, not re-wrapped):

```console
$ journalctl -u financebot-watchdog -n 5 --no-pager
Oct 26 16:52:50 ubuntu-8gb-hel1-3 systemd[1]: Starting financebot-watchdog.service - financeBot dead-man's-switch watchdog (SPEC-W1-13)...
Oct 26 16:52:50 ubuntu-8gb-hel1-3 financebot-watchdog[972096]: {"alert": null, "diagnostics": {"journal_broker_truth_hits": 95, "journal_broker_truth_last": "2026-10-26T16:51:21.171266+00:00", "journal_detail": "scanned=2964 marker_hits=95 broker_truth_hits=95 market_data_hits=2841 window=240min", "journal_entries_scanned": 2964, "journal_marker_hits": 95, "journal_market_data_hits": 2841, "journal_market_data_last": "2026-10-26T16:52:49.461249+00:00", "mode": "live", "positions_source": "inventory_state.json", "service_detail": "active", "service_state": "active", "state_broker_truth_last": "2026-10-26T07:39:40.077588+00:00", "state_detail": ["broker_truth=/opt/financebot/models/bot_state.json:mtime", "market_data=/opt/financebot/models/bot_state.json:mtime", "positions_source=inventory_state.json"], "state_market_data_last": "2026-10-26T07:39:40.077588+00:00"}, "event": "watchdog_verdict", "exit_code": 0, "healthy": true, "reasons": ["healthy"], "severity": "ok", "snapshot": {"broker_truth_last": "2026-10-26T16:51:21.171266+00:00", "journal_readable": true, "market_data_last": "2026-10-26T16:52:49.461249+00:00", "now": "2026-10-26T16:52:50.288765+00:00", "positions_open": true, "service_active": true, "service_state_known": true, "telemetry_last": "2026-10-26T16:51:21.171266+00:00"}, "systemd_alert_triggered": null, "thresholds": {"active_window": null, "broker_max_age_seconds": 900.0, "data_critical_age_with_positions_seconds": 3600.0, "data_max_age_seconds": 900.0, "telemetry_max_age_seconds": 1800.0}, "unit": "financebot"}
Oct 26 16:52:50 ubuntu-8gb-hel1-3 systemd[1]: financebot-watchdog.service: Deactivated successfully.
Oct 26 16:52:50 ubuntu-8gb-hel1-3 systemd[1]: Finished financebot-watchdog.service - financeBot dead-man's-switch watchdog (SPEC-W1-13).
```

Read it as an operator: `healthy=true`, `severity=ok`, `exit_code=0`, service
`active`, journal readable, **holding positions** (`positions_open=true`) — and
the state artifact on this legacy build is 9h old (`state_broker_truth_last`
07:39) while the *live* stamps come from the journal
(`journal_broker_truth_hits=95`, `journal_market_data_hits=2841`,
`telemetry_last` 2 minutes before `now`). That is exactly the legacy-engine
fallback working: the pre-Wave-1 build still emits per-pass `[telemetry]` /
`[loop]` lines, so a fresh tick is `ok` instead of a permanent
`missing_market_data` warn.

**3. Journald persistence and the 2G cap:**

```console
$ journalctl --disk-usage
Archived and active journals take up 1.7G in the file system.

$ journalctl --list-boots | tail -n 5
IDX BOOT ID                          FIRST ENTRY                 LAST ENTRY
 -2 957dcede901b428e88ff5a3b52922f99 Mon 2026-10-12 18:19:25 UTC Fri 2026-10-23 07:36:20 UTC
 -1 a08084bbc23d48049fc071e2eb23cc73 Fri 2026-10-23 07:36:26 UTC Sat 2026-10-24 23:56:45 UTC
  0 83e4ba6e472c44d69257b71666e7638d Sat 2026-10-24 23:56:52 UTC Mon 2026-10-26 16:53:46 UTC

$ ls -d /var/log/journal
/var/log/journal
$ du -sh /var/log/journal
1.8G	/var/log/journal
```

`1.7G` (journald's own compression-aware accounting) / `1.8G` (du) is **under
the 2G `SystemMaxUse`** and shrinking toward the cap, and three boots are
retained — the 2026-10-12..10-23 evidence window (including the 9-day silent
outage, §6) is still readable, which is the whole point of `Storage=persistent`.

**4. Alert channel drill: unit succeeds AND the journal payload is the `[ALERT]` line (PASS).**

```console
$ sudo install -m 0644 /opt/financebot/deploy/financebot-alert@.service \
      /etc/systemd/system/financebot-alert@.service
$ sudo systemctl daemon-reload
$ sudo systemctl start financebot-alert@drill.service ; echo "exit=$?"
exit=0

$ systemctl show financebot-alert@drill.service -p Result -p ExecMainStatus -p LoadState
LoadState=loaded
Result=success
ExecMainStatus=0

$ journalctl -t financebot-alert -n 5 --no-pager
Oct 26 16:52:52 ubuntu-8gb-hel1-3 financebot-alert[972267]: /bin/bash
Oct 26 16:53:02 ubuntu-8gb-hel1-3 financebot-alert[972496]: [ALERT] unit=probe severity=critical
Oct 26 16:53:09 ubuntu-8gb-hel1-3 financebot-alert[972552]: [ALERT] unit=shprobe severity=critical source=financebot-alert signal=unit-failed-or-tripped inspect=journalctl -u drill -n 200
Oct 26 16:53:10 ubuntu-8gb-hel1-3 financebot-alert[972561]: [ALERT] unit=userprobe
Oct 26 17:01:12 ubuntu-8gb-hel1-3 financebot-alert[976650]: [ALERT] unit=drill severity=critical source=financebot-alert signal=unit-failed-or-tripped inspect=journalctl -u drill -n 200
```

The last line is the drill: the `financebot-alert`-tagged entry now carries the
full payload, so an `OnFailure=` page is *diagnosable* (unit name, severity,
source, signal and the exact `journalctl` command to run) — not just a signal.
The per-unit view shows the same entry:

```console
$ journalctl -u financebot-alert@drill.service --no-pager -n 20
Oct 26 16:52:52 ubuntu-8gb-hel1-3 systemd[1]: Starting financebot-alert@drill.service - financeBot alert for failed unit drill (SPEC-W1-13)...
Oct 26 16:52:52 ubuntu-8gb-hel1-3 financebot-alert[972267]: /bin/bash
Oct 26 16:52:52 ubuntu-8gb-hel1-3 systemd[1]: financebot-alert@drill.service: Deactivated successfully.
Oct 26 16:52:52 ubuntu-8gb-hel1-3 systemd[1]: Finished financebot-alert@drill.service - financeBot alert for failed unit drill (SPEC-W1-13).
Oct 26 17:01:12 ubuntu-8gb-hel1-3 systemd[1]: Starting financebot-alert@drill.service - financeBot alert for failed unit drill (SPEC-W1-13)...
Oct 26 17:01:12 ubuntu-8gb-hel1-3 financebot-alert[976650]: [ALERT] unit=drill severity=critical source=financebot-alert signal=unit-failed-or-tripped inspect=journalctl -u drill -n 200
Oct 26 17:01:12 ubuntu-8gb-hel1-3 systemd[1]: financebot-alert@drill.service: Deactivated successfully.
Oct 26 17:01:12 ubuntu-8gb-hel1-3 systemd[1]: Finished financebot-alert@drill.service - financeBot alert for failed unit drill (SPEC-W1-13).
```

The pre-fix `16:52:52` run in that history — the one that logged bare
`/bin/bash` — is retained on purpose as the before/after evidence; the `probe` /
`shprobe` / `userprobe` lines are this session's diagnostic probes proving
`systemd-cat` works from the `financebot` user, not production alerts.

**Why the format string is doubled (permanent trap, now regression-pinned).**
In a unit file a single `%` opens a **systemd specifier**, and `%s` expands to
the user's shell. A `printf "%s\n"` therefore reached the shell as
`printf "/bin/bash\n"` and logged the shell path instead of the alert text, with
the unit still exiting `0` — a silent, green failure. The fix is one character
per `%` in `ExecStart` (`printf "%%s\n"`), and the expanded argv proves systemd
now hands the shell a literal format string:

```console
$ systemctl show -p ExecStart financebot-alert@drill.service | head -1
ExecStart={ path=/bin/sh ; argv[]=/bin/sh -c printf "%s
" "[ALERT] unit=drill severity=critical source=financebot-alert signal=unit-failed-or-tripped inspect=journalctl -u drill -n 200" | systemd-cat -t financebot-alert -p err ; ignore_errors=no ; … }
```

`tests/test_watchdog.py::test_unit_files_contain_required_directives` now asserts
that no active directive in `deploy/financebot-alert@.service` carries an
unescaped `%s` (only `%%s`), because the shell-executing test cannot catch it —
it feeds the snippet straight to `/bin/sh` and bypasses specifier expansion.
**Re-run this drill after any edit to the unit**; a `PASS` requires the
`[ALERT] unit=drill …` line, not merely `Result=success`.

**5. The watchdog's own alert path is correct (the primary `I6` channel).**
`ops/watchdog.py` writes `[ALERT]` through `subprocess` argv (no specifier
expansion), so the dead-man's switch pages a real message today:

```console
$ sudo -u financebot /opt/financebot/.venv/bin/python /opt/financebot/ops/watchdog.py \
      --once --simulate-silence 31m ; echo "exit=$?"
{"alert": {"detail": [], "journal_channel": "systemd-cat", "journal_written": true, "webhook_attempted": false, "webhook_ok": null}, "diagnostics": {"mode": "drill", …}, "event": "watchdog_verdict", "exit_code": 2, "healthy": false, "reasons": ["missing_telemetry", "stale_broker_truth", "stale_market_data"], "severity": "critical", …}
exit=2

$ journalctl --since '-10 min' --output=short-precise | grep ALERT | tail -n 1
Oct 26 16:53:56.668208 ubuntu-8gb-hel1-3 financebot-watchdog[972972]: [ALERT] unit=financebot source=financebot-watchdog severity=critical reasons=missing_telemetry,stale_broker_truth,stale_market_data exit_code=2 at=2026-10-26T16:53:56+00:00 journal_readable=True service_active=True positions_open=True telemetry_last=2026-10-26T16:22:56.662169+00:00 broker_truth_last=2026-10-26T16:22:56.662169+00:00 market_data_last=2026-10-26T16:22:56.662169+00:00
```

Note the tag: the watchdog's line carries `SyslogIdentifier=financebot-watchdog`,
not `financebot-alert`. **One command that finds both channels:**

```bash
journalctl -t financebot-alert -t financebot-watchdog --since '1 hour ago' | grep ALERT
```

Both channels are proven: the alert unit's own journal leg (§3 item 4) and the
watchdog's `[ALERT]` line above. A drill is only PASS when the silence is
*visible without looking at the bot*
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
| `models/equity_curve.jsonl` | dual executor | append-only `{ts, equity}` samples; the true 24h rolling-PnL anchor (pruned to 25h, `EQUITY_CURVE_MAX_SAMPLES=288`). The anchor actually used is mirrored into `equity_anchor` in `models/risk_state.json`, so a lost/truncated curve is recoverable; the recovered anchor is merged into the sample pool and re-seeded here on the recovering pass (see below) |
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
| `models/risk_state.json` | risk machine | persisted risk state / HWM (dual engine), `schema_version: 2` — also carries `equity_anchor` (`{ts, equity, window_complete}`, written by `TacticalExecutor` on every pass) and the durable `breaker` quarantine block (the **primary** breaker latch) |
| `models/breaker_state.json` | `src/guardrails.py` (`RiskStateMachine._persist_trip`) | the **secondary breaker latch**: written on **every** breaker trip with the same `schema_version: 2` payload (state + `breaker` block) as `models/risk_state.json`, and written **first**, so a failed/corrupt primary write cannot lose the quarantine. Boot reads the stricter copy; a corrupt latch fails closed to `KILL_PROCESS` and is never overwritten (forensics copied aside). Gitignored by `models/**/*.json` (see the dual-latch note in §4b) |
| `models/breaker_state.json.EMERGENCY` | `src/guardrails.py` (`_write_emergency_sentinel`) | **last-resort halt sentinel**: written only when *neither* trip write succeeded (disk full, read-only FS, broken `os.replace`). A plain `fsync`ed write, **never** removed by the bot and never auto-cleared — every later boot (and the promotion gate) reads it as `KILL_PROCESS` + quarantine. Recovery is an explicit operator act (§4b) |
| `models/breaker_clear.json` | **operator only** (hand-written) | breaker quarantine reset: `{"cleared_at": ISO, "operator": str, "reason": str}`. Read at boot by `resolve_risk_policy()`; never written by the bot (§4b) |
| `models/portfolio_state.json` | portfolio manager | fill ids, FIFO, pending settled-cash commitments (dual engine) |

**Wave 3 Intel v2 operational posture (dev tree; live tree untouched).** The
Intel v2 stores below live under `src/intel/` in the dev tree and are not
live state until an owner-authorized deploy. `FINANCEBOT_LEGACY_NEWS_ENABLED`
defaults to `false` (strict boolean: only `true`/`false`/`1`/`0`/empty are
accepted; any other value raises at startup) -- with it unset, the retired
`"{symbol} stock"` Google News RSS path stays off the live decision path and
missing intel degrades to neutral `*_missing` indicators, logged, never to a
silent RSS fallback. The PIT store (`src/intel/store.py`) is append-only
SQLite (`events` / `rejected` / `schema_meta` tables, UPDATE/DELETE/REPLACE
rejected by triggers) with a JSONL audit export for reconstruction;
`SnapshotRecorder` (`src/intel/recorder.py`) writes append-only SHA-256
hash-linked JSONL segments (size-based rotation carrying the previous hash,
tamper-detectable via `verify_chain()`). `/opt/financebot` remains on its
verified Wave 2 paper build; do not edit or deploy the Intel v2 tree
there without an explicit owner-authorized deploy.

### Wave 4 LLM budget & router runbook (`SPEC-W4-05`, dev tree; live tree untouched)

Wave 4 (`FBOT-05`, `RD-05`, `RD-07`) routes every LLM call through the
durable SQLite budget ledger (`src/llm/ledger.py`,
`models/llm_budget_ledger.db` by default; `config.LLM_LEDGER_PATH`) with an
owner-configured daily ceiling set in root-owned `/etc/financebot.env`
(default `$2.00/day` System 2 per `SPEC-W7-07b` Stage 1, landed in dev
`/root/financeBot`; AI logic can never raise it). **Current code behavior
(dev tree):** `config.py` caps `FINANCEBOT_LLM_DAILY_BUDGET_USD <=
50.00` with a `$2.00/day` default — higher values raise
`ValueError` at startup. This subsection
is the operator runbook for that budget. It describes the dev tree only:
**`/opt/financebot` remains untouched on the verified Wave 2 paper build** —
do not edit, deploy, or copy the Wave 4 tree there without an explicit
owner-authorized deploy through the §1 Real 5-Step Deploy Gate.

- **Daily spend inspection (read-only).** Run from the dev tree to see
  today's spend, remaining budget, calls, cache hit rate, savings, and
  degradation mode. It opens the ledger via `BudgetLedger.daily_report(...)`
  and records no spend rows (note: if the ledger DB does not yet exist, opening
  `BudgetLedger` initializes the empty schema in WAL mode):

  ```bash
  PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -c "from datetime import datetime, timezone; from src.llm.ledger import BudgetLedger; import config, json; print(json.dumps(BudgetLedger(config.LLM_LEDGER_PATH, daily_limit_usd=config.LLM_DAILY_BUDGET_USD).daily_report(datetime.now(timezone.utc).date()), indent=2, default=str))"
  ```

- **`HALT_INTEL` alert semantics.** A `[budget] OVERRUN` log line (a
  provider-billed cost pushed the day past its limit) or 3 budget refusals
  in one UTC day trips `HALT_INTEL` for the rest of that UTC day: no further
  LLM calls are attempted, and callers get the deterministic fallback
  (`source="deterministic"` / `"halt_intel"`, `degraded=True`) instead of
  spending more. The state resets automatically on the next UTC day — no
  operator action is needed. **Never delete
  `models/llm_budget_ledger.db`** to clear a halt: the ledger is the audit
  trail for the day's spend, and a missing/corrupt ledger fails closed
  rather than resetting the budget.

- **API-key handling (`/etc/financebot.env`).** The OpenRouter key is taken
  from `OPENROUTER_API_KEY` (preferred), falling back to `OPENAI_API_KEY`
  (the name configured in `config.LLM_API_KEY_ENV`). Both live only in
  `/etc/financebot.env` (mode `600`, root-owned); **never `cat` / `echo`
  that file** — inspect variable *names* only with
  `grep -oE '^[A-Z_]+' /etc/financebot.env`. No key value may appear in
  code, docs, logs, or exception text.

- **`User=financebot` Tier-B CLI host setup (for a future deploy).** When
  Wave 4 is later deployed to `/opt/financebot`, the Tier-B primary is a
  headless read-only CLI profile (configured in `config.py` /
  `src/llm/router.py`) that runs as the service user (`User=financebot`).
  The CLI is installed and authenticated **per-user**, so the `financebot`
  account needs its own install/auth on the host before Tier-B can use it.
  If that is not set up, set `FINANCEBOT_AGY_ENABLED=false` in
  `/etc/financebot.env`: Tier-B then degrades cleanly to the configured
  fallback roles in `src/llm/router.py` inside the same owner-configured
  ledger (default `$2.00/day` System 2 via `/etc/financebot.env`
  per `SPEC-W7-07b` Stage 1, landed in dev `/root/financeBot`; max `<= 50.00`), with no config change and no extra spend. The permanent banned-model list
  (`BANNED_MODELS` in `config.py` / `src/llm/router.py`, recorded in
  `Decisions.md` `D-033`) is enforced in every role.

### Wave 5 System 1 tactical rubric runbook (`SPEC-W5-05`, dev tree; live tree untouched)

Lean Wave 5 (`FBOT-06`, `RD-04`, `RD-06`, `D-034`) adds an event-driven native
System 1 tactical gate (`src/system1/`) over OpenRouter's live-verified
`POST https://openrouter.ai/api/alpha/decisions` endpoint via the role
configured in `src/system1/client.py` (per `D-034`; permanent banned-model
list enforced via `BANNED_MODELS` per `D-033`) inside a **separate SQLite
budget ledger** (`models/system1_budget_ledger.db`,
`config.SYSTEM1_LEDGER_PATH`) with an owner-configured daily ceiling set in
`/etc/financebot.env` (default `$0.25/day`
System 1 per `SPEC-W7-07b` Stage 1, landed in dev `/root/financeBot`; AI logic can never raise it).
**Current code behavior (dev tree):** `config.py` / `src/system1/ledger.py`
cap `FINANCEBOT_SYSTEM1_DAILY_BUDGET_USD <= 25.00` with a `$0.25/day`
default — higher values raise `ValueError` at startup. Wave 4 (`src/llm/`) ledger structure is untouched. This subsection
describes the dev tree only: **`/opt/financebot` remains untouched on the
verified Wave 2 paper build** — do not edit, deploy, or copy Wave 5 there
without an explicit owner-authorized deploy through the §1 Real 5-Step
Deploy Gate.

- **Shadow-mode default (`FINANCEBOT_SYSTEM1_ENABLED=false`).** System 1 stays
  disabled by default and entry size modulation remains strictly locked at
  `1.0×` until post-deploy live out-of-sample calibration (`n >= 200`, all 6
  criteria in `src/system1/calibration.py::passes_calibration_gate`) passes and
  the owner explicitly approves enablement (see §7 item 10).
- **Kill-switch procedure (immediate deterministic-only fallback, 0 calls).**
  Engage via either channel (both checked before any ledger reservation or HTTP
  call):
  1. Environment flag: set `FINANCEBOT_SYSTEM1_KILL_SWITCH=true` in
     `/etc/financebot.env` (or disable via `FINANCEBOT_SYSTEM1_ENABLED=false`).
  2. Persistent file latch (no restart needed):
     ```bash
     touch models/system1_kill
     ```
  The kill switch also auto-engages and persists `models/system1_kill` on
  protocol drift or 3 consecutive schema errors; a ledger `SYSTEM1_HALT`
  engages the kill switch via `ledger.is_halted()` without writing
  `models/system1_kill` and resets automatically on the next UTC day. Every
  engagement logs `[system1] KILL SWITCH <reason>` and reverts behavior
  byte-identically to the deterministic tactical path without raising into the
  trading loop. To clear a persisted latch after root-cause verification,
  remove `models/system1_kill` (and clear `FINANCEBOT_SYSTEM1_KILL_SWITCH` if
  set).
- **Protocol-drift procedure.** Because OpenRouter `/api/alpha/decisions` is an
  alpha endpoint, any non-JSON response, missing `answers[question_key]`, or
  `type != "choice"` immediately engages the kill switch with reason
  `protocol_drift` (persisting `models/system1_kill`) and raises
  `SystemOneUnavailableError` (other schema violations such as mismatched
  probability keys raise `SystemOneSchemaError` and persist
  `models/system1_kill` after 3 consecutive errors), and `SystemOneEntryGate`
  degrades safely to `abstain`. Do not delete `models/system1_kill` blindly:
  first compare the live response contract against
  `tests/system1/fixtures/systemone_protocol_verified.json` and
  `artifacts/research/systemone-protocol.md`, update the adapter + fixture if
  OpenRouter changed the schema, re-run `tests/system1`, and only then clear the
  latch.
- **Separate ledger inspection & read-only calibration `--status` (daily ceiling `$0.25/day` System 1 per `SPEC-W7-07b` Stage 1, landed in dev `/root/financeBot`; max `<= 25.00` via `/etc/financebot.env`).**
  Never delete `models/system1_budget_ledger.db` to clear a `SYSTEM1_HALT`
  (overrun or 3 budget refusals); the halt resets automatically at the next UTC
  day while preserving the spend audit trail. Note: `--status` is strictly
  read-only and never creates files; opening `SystemOneBudgetLedger` for the
  daily report records no spend rows, though it initializes an empty WAL schema
  if the DB file does not yet exist.
  ```bash
  # Check post-deploy calibration progress (read-only; never creates files/DBs)
  PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m src.system1.calibration --status --store-path models/system1_calibration.jsonl

  # Inspect today's separate System 1 ledger (Wave 4 ledger untouched)
  PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -c "from datetime import datetime, timezone; from src.system1.ledger import SystemOneBudgetLedger; import config, json; print(json.dumps(SystemOneBudgetLedger(config.SYSTEM1_LEDGER_PATH, daily_limit_usd=config.SYSTEM1_DAILY_BUDGET_USD).daily_report(datetime.now(timezone.utc).date()), indent=2, default=str))"
  ```

### Wave 6 paper-venue runbook, forward-paper pre-registration & final decision gate (`SPEC-W6-05`, dev tree; live tree untouched)

Lean Wave 6 (`FBOT-08`, `FBOT-09`, completes `FBOT-07`; `D-035`) adds paper-only
venue tracks (`src/venues/polymarket_paper.py`, `src/venues/scoring.py`,
`src/venues/hyperliquid_paper.py`), the final four-way causal ablation
(`src/venues/final_ablation.py`), and the pre-registered forward-paper evaluator
+ pure no-override decision gate (`src/venues/forward_paper.py`,
`ops/final_decision.py`, additive `--decision-record` in `ops/deploy_gate.py`).
This subsection describes the dev tree only: **`/opt/financebot` remains
untouched on the verified Wave 2 paper build** — do not edit, deploy, or flip
`FINANCEBOT_PAPER=false` without an explicit owner-authorized deploy through
the Real 5-Step Deploy Gate in §1.

- **Paper-only venue invariants (zero real capital, zero signing keys):**
  - Neither `src/venues/polymarket_paper.py` nor `src/venues/hyperliquid_paper.py`
    imports signing libraries, private key loaders, `Exchange` clients, or order
    endpoints (verified by AST, `dir()`, URL allow-list, and grep guards).
  - Polymarket public reads are restricted to `clob.polymarket.com` /
    `gamma-api.polymarket.com` read paths; blind estimates (`odds_seen=False`)
    must be persisted and `fsync`ed before any book snapshot is evaluated.
  - Hyperliquid public reads are pure stdlib `urllib.request` strictly allow-listed
    to `POST https://api.hyperliquid.xyz/info` (`metaAndAssetCtxs`, `l2Book`,
    `fundingHistory`); `https://api.hyperliquid.xyz/exchange` is structurally
    unreachable. Verified venue fees/endpoints (`2026-12-06T09:07:58Z`, `$0.00`,
    zero keys) live in `tests/venues/fixtures/venue_protocols_verified.json` and
    `/root/Knowledge/Projects/financebot/Sources.md`.
- **Pre-registered 6–8 week forward-paper window & kill-criteria status:**
  - Committed artifacts `artifacts/research/W6-forward-paper.md` and
    `artifacts/research/W6-decision.md` pin the immutable pre-registration
    (`window_start=2026-12-07T00:00:00+00:00`,
    `window_end=2027-02-01T00:00:00+00:00`, `min_additional_fills=100`,
    `max_drawdown_budget_pct=0.08`, `kill_expectancy_threshold_bps=0.0`,
    `git_commit=f2e01a3`,
    `pre_reg_sha256=421f2c0f24424a1c602190dd7ba99dd944ca443373dbfff56bd3b95213086a60`).
  - Current measured status: **`0 / 100` live forward fills**, reconciled
    (`unreconciled_count=0`), verdict **`STAY_SOAK`** (honest pre-deploy posture;
    zero fills fabricated, zero profitability claimed). Equities alpha, `SGOV`
    carry, Polymarket paper PnL, and Hyperliquid paper PnL are reported on
    strictly separate lines.
  - Kill criteria remain armed per §7: once `>= 100` reconciled forward fills
    accumulate, `net_expectancy_bps <= 0.0` triggers `KILL_CRITERIA` (signal
    rebuild, not threshold tuning).
- **Read-only decision & deploy-gate verification commands (historical — superseded as a deploy blocker by the Real 5-Step Deploy Gate in §1; use the commands below only to inspect historical Wave 6 decision records):**
  `ops/final_decision.py` is pure and read-only; `--force` is refused with exit
  code `2`. `ops/deploy_gate.py --decision-record <path>` checks matching
  `git_commit`, `ablation_report_sha256`, and non-blocking verdict (`PROMOTE` or
  `STAY_SOAK`; `BLOCKED` and `KILL_CRITERIA` block deploy).
  ```bash
  # Inspect the committed honest STAY_SOAK decision record
  cat artifacts/research/W6-decision.md

  # Verify a candidate ablation report against a Wave 6 decision record (read-only)
  PYTHONDONTWRITEBYTECODE=1 .venv/bin/python ops/deploy_gate.py \
    --report artifacts/ablation/latest/report.json \
    --decision-record artifacts/research/W6-decision.md
  ```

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

**Breaker forensics when the 24h PnL is unknown.** A kill can fire from a
non-PnL condition (drawdown, invalid model artifact, broker unavailable) while
the rolling 24h PnL is genuinely unknown. The persisted `breaker` block then
keeps `"last_pnl": null` — **never** a fabricated `0.0` — and always carries
`"trip_reason"` (the risk decision that fired). When reading a post-mortem,
`last_pnl: null` + a `trip_reason` such as `model artifacts invalid during live
trading` is expected and is not corruption; `last_pnl: 0.0` would have meant
"flat", which is a different (and previously wrong) claim.

**`models/equity_curve.jsonl` (24h rolling PnL):** deleting or truncating this
file does not "reset PnL to zero" and no longer blinds the window: every pass
mirrors the anchor it used into `equity_anchor` in `models/risk_state.json`, so
the next process recovers the same anchor (`ts`, `equity`, `window_complete`)
and the same rolling PnL from the risk state. The recovered anchor is then
**merged into the candidate sample pool** and **re-seeded into
`equity_curve.jsonl`** on that pass, so the recovery survives the next ticks and
restarts instead of collapsing into a partial window (a last-resort-only
fallback wrote a curve containing just the current sample, and the following
pass then anchored on it). `equity_anchor` in `models/risk_state.json` is
therefore the authoritative 24h boundary, and the curve a rebuildable cache of
it. Only with **no** persisted anchor (cold start, or a `KILL_PROCESS` state
written before the first metrics pass) are entries denied because the rolling
PnL is **unknown**. Archive a copy before touching it. A corrupt **line** is
tolerated (skipped with a WARN, last valid sample wins), but an unreadable file
means "unknown PnL" (entries denied), and reordering or back-dating samples
corrupts the window.

**`daily_close` price provenance.** When the feature store holds no completed
hourly bars (first run after a wipe, or a failed intraday ingest) the intraday
snapshot falls back to the daily close and marks it: `last_price_is_daily=1.0`
on the row, `lineage['price_sources'][symbol] = 'daily_close'` on the snapshot,
and `price_source=daily_close` in the `[executor] price ...` / `stale_price`
telemetry. Such a price is still subject to `MAX_DATA_STALENESS_SECONDS`: a
fresh daily close may price an order, a stale one is refused with `stale_price`.
If the journal shows `price_source=daily_close` for a long stretch, the intraday
bar ingest is broken — fix that rather than relaxing the staleness bound.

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
- **The live tree has no synced accounting ledger yet** (the ledger code is
  committed on `master` in `b0d8daa`, but `/opt/financebot` still runs the
  pre-Wave-1 build, §5b). Once deployed, an unbuilt ledger fails the gate closed —
  build it with `audit_account.py` *before* removing the override.
- **Do not change the risk profile, override, or sizing knobs without an
  explicit operator decision.** The audit recommendation (roll back to
  `soak`/`small_live`) is a *pending decision*, not an instruction to act.

---

## 5b. Wave 1 delivery state — committed on `master` (verified 2026-10-26)

**Final goal:** production-ready, risk-adjusted net-profitable autonomous
multi-asset trading and prediction-market platform. Wave 1 is a milestone on
that path — it hardens the risk / validation / observability floor everything
else stands on — never the destination itself.

**Wave 1 (`SPEC-W1-01` .. `SPEC-W1-14`) is committed on `master`.** Nothing in
it is waiting for a commit, a review, or a rescue; the previous handoff's
“uncommitted batch” language no longer applies.

| Commit | Scope |
|---|---|
| `b0d8daa` | `fix(core): complete WIP — F1–F4, D1–D3, P0-A…D (FBOT-01)` — core hardening: `src/startup_contract.py`, accounting ledger (`src/accounting.py`, `audit_account.py`), replay (`src/replay.py`), PIT/vintage data rules, mandatory validation gate, role↔estimator contract, fail-closed risk state + true 24h rolling PnL, ledger-backed promotion evidence |
| `315578e` | `feat(ops): dead-man's-switch, OnFailure, persistent journald, breaker quarantine (FBOT-02)` — `ops/watchdog.py`, the four `deploy/` units, `SPEC-W1-14` durable quarantine, `tests/test_watchdog.py`, `tests/test_breaker_quarantine.py`, this runbook |
| `45f0ab1` | `test(core): add tests/test_training_frame.py for SPEC-W1-02` — post-audit coverage commit (training-frame leakage contract) |

```console
$ git log --oneline -n 3
45f0ab1 test(core): add tests/test_training_frame.py for SPEC-W1-02 (FBOT-01, FBOT-02)
315578e feat(ops): dead-man's-switch, OnFailure, persistent journald, breaker quarantine (FBOT-02)
b0d8daa fix(core): complete WIP — F1–F4, D1–D3, P0-A…D (FBOT-01)
```

The `SPEC-W1-13`/`-14` **operations** half is also deployed, not merely
unit-green: the units and the persistent-journal drop-in are installed on this
host, the watchdog ticks against the running loop, and every install output is
transcribed verbatim in §3 (“Live host installation verification”). *(Historical Wave 1 note: the old Wave 2 `FBOT-07` ablation deploy gate is retired; any engine sync of `/opt/financebot` now follows the Real 5-Step Deploy Gate in §1 and an explicit owner deploy decision.)*

**The post-audit `1E-1`…`1E-3` closure batch is complete and green, and belongs
in the Wave 1 closure commit.** Once that commit is made the working tree is
**clean**, and that empty `git status --porcelain` is the handoff condition for
starting Wave 2:

```console
$ git status --porcelain
$                     # empty output == clean tree, nothing uncommitted
```

The batch is exactly: the `1E-1`…`1E-3` items (table below), the
`deploy/financebot-alert@.service` `%%s` escape, and the two
`tests/test_run_loop.py` fixture seeds — nothing else is outstanding, and the
full suite is green afterwards (§ “Suite state” below). The implementing agent
may not commit (`AGENTS.md`), so the architect makes that commit; until it
exists `git status --porcelain` lists those files, and anyone who sees output
from it is looking at work that has **not** been through this verification —
do not build Wave 2 on top of uncommitted work.

| Closure item | Behaviour pinned now | Tests |
|---|---|---|
| `1E-1` | `assert_validation_gate` validates **all 10 numeric fold metrics** (`n_train`, `n_test`, `rank_ic`, `hit_rate`, `mean_return`, `turnover`, `max_drawdown`, `net_sharpe`, `cost_adjusted_pnl`, `n_return_windows`) for finiteness — NaN **and** ±inf — and rejects negative/boolean sample counts. It walks the dataclass, so a new numeric field cannot escape the gate. | `tests/test_validation_gate.py` |
| `1E-2` | `ModelRegistry.load()` / `predict()` enforce `_ROLE_ESTIMATOR_CONTRACT` **before any booster is read**, and `registry.json` is validated when the registry is opened. A classifier registered under `expected_return` can no longer be loaded on any path. | `tests/test_model_io_estimator.py` |
| `1E-3` | `PointInTimeFeatureStore(resolution='daily')` keeps interday features and 5-day labels **daily** even when the store also holds hourly bars (`ret_20` = 20 days, `horizon=5` = 5 days) while intraday snapshots still see every bar; the legacy 24h PnL evaluates against the **nearest-earlier 24h anchor before rotating**, so a 25h-old anchor breach is never erased; `models/bot_state.json` + journal `[telemetry]`/`[loop]` lines are the watchdog heartbeats. | `tests/test_intraday_pit.py`, `tests/test_rolling_pnl.py`, `tests/test_risk_fail_closed.py`, `tests/test_execution_hardening.py`, `tests/test_watchdog.py` |

Wave-1 core hardening inside that committed range (`SPEC-W1-01`..`SPEC-W1-14`,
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

**Suite state (2026-10-26, `.venv/bin/python -m pytest -q`, verbatim):**

```console
$ .venv/bin/python -m pytest -q
…
950 passed, 1 warning in 26.87s
```

**950 passed, 0 failed, 0 errors, 0 skipped.** The single warning is a
`websockets.legacy` `DeprecationWarning` raised from the test-side sentiment
generator's import chain (not from `src/` and not from a trading path). The
earlier 10 failures (`test_calendar_validation`, `test_execution_hybrid`,
`test_macro_connectors`, `test_data`) stayed resolved.

**The last two red tests are fixed at the fixture, not by weakening the gate.**
`tests/test_run_loop.py::test_run_loop_pivots_to_hedge_on_weak_sentiment` and
`::test_run_loop_direct_buy_on_strong_sentiment` used to assert one order per
pass and observe zero, because `SPEC-W1-10` correctly denies new exposure while
the rolling 24h window is incomplete — including the first pass, when no anchor
exists — and `_wire_loop` pointed `config.STATE_PATH` at a fresh temp file with
no anchor at all (the loop said so:
`[loop] AAPL: degraded pass (rolling 24h window incomplete (window_incomplete=true); denying new entries)`).
`_wire_loop` now seeds a **completed** window in that temp `STATE_PATH`
(`{"anchor_ts": <now − 25h>, "anchor_equity": 10000.0}` — a scalar anchor is a
documented `guardrails._window_candidates` candidate), so the window is complete
and the anchor equity is a *gain* against the stub's 100k: the daily loss limit
stays satisfied and only the pivot/direct routing under test varies. The gate
itself was never relaxed; the fixtures stopped starving it.

Rules for the closure batch:

1. **The closure batch is committed.** The `1E-1`…`1E-3` items, the alert-unit
   `%%s` escape and the two `test_run_loop` fixture seeds are in the Wave 1
   closure commit with its CHANGELOG + README updates; `git status --porcelain`
   is empty and the suite is 950/950. Start new features only from that state.
2. **Do not duplicate work.** This batch already builds true-price accounting
   (retiring the logged-price PnL approximation) and replay tooling — verify
   against `src/accounting.py` / `src/replay.py` before touching decision-queue
   items #6 or #7 below; item #3 is already wired (§7).
3. **Do not revert or rewrite it** just to get green — fix forward and keep the
   intended semantics documented in the tests.
4. `docs`-only commits from the opencode session (`f0a5b6d`, this file) are
   separate by design; leave them alone.

### Wave 2 posture flags and operational notes (2026-10-27)

The Wave 2 code adds three default-on/off switches and a treasury sweep. The
values below are the **code defaults**, not yet installed in
`/etc/financebot.env`; a deploy must decide them explicitly:

| Flag | Code default | Live env value | Effect |
|---|---|---|---|
| `FINANCEBOT_CRYPTO_SPOT_ENABLED` | `false` | not set | Legacy 1-hour crypto market orders are skipped; crypto *data* is still ingested. Sells are always allowed. |
| `FINANCEBOT_MACRO_HEDGE_OVERLAY_ENABLED` | `false` | not set | Inverse-ETF overlay stays locked unless explicitly armed. |
| `FINANCEBOT_RATE_GUARD_ENABLED` | `true` | not set | `TLT/IEF/LQD/HYG` are gated on the FRED rate/credit regime; stale/missing series fail closed. |
| `FINANCEBOT_SWEEP_ENABLED` | `true` | not set | Idle settled cash sweeps into `SGOV` during XNYS hours only. Carry is booked as `carry_pnl`, never alpha. |

Operational notes:

- **The live tree still runs the pre-Wave-1 build** (§5b). Wave 2 changes only
  take effect after the Real 5-Step Deploy Gate in §1 passes and the tree is
  synced (the historical `deploy_gate.py` gate is retired and no longer blocks
  deploys). Do not flip a Wave 2 flag in `/etc/financebot.env` without a
  recorded decision in §7.
- **`SGOV` sweep and buffers.** The sweep keeps `max($100, 5% of equity)` as an
  operating buffer, respects open-order notional plus a pending fee reserve,
  never spends unsettled cash, and only runs during XNYS hours. A sweep fill is
  a **carry** event: it appears in `carry_pnl` / `carry_fill_count`, not in
  trading fills or promotion evidence. If `SGOV` is missing from the active
  universe or its quote is stale/wide, the planner returns `hold` and submits
  nothing.
- **Rate-guard staleness.** If the FRED feed freezes for more than 72 hours,
  every guarded bond symbol is blocked with `guard_reason="rate_guard:stale"`.
  That is intentional: a frozen feed is not a forecast. Re-run the feed or
  accept the block; do not override the guard to "get the bonds trading".
- **Ablation evidence is gitignored (historical).** `artifacts/ablation/` is
  generated and never committed; the committed evidence is the reproducible
  command plus the `artifacts/research/*.md` deliverables. No deploy gate
  requires that report today — see the Real 5-Step Deploy Gate in §1.
- **The Wave 2 reviewer gate is CLOSED; only the operator deploy decision is
  open.** `SPEC-W2-01`..`SPEC-W2-12` were re-scored PASS/FAIL with `file:line`
  or test-id evidence at commit `acf3302` -- **12 PASS / 0 FAIL** (`Summary: 12
  PASS / 0 FAIL -- wave accepted`, recorded verbatim in that commit message),
  including the previously named gaps `SPEC-W2-08` (applied/executed SGOV sweep
  with FIFO carry reconciliation), `SPEC-W2-09` (every shared-cost-model marker
  must be true), `SPEC-W2-10` (midpoint spread derivation + regenerated RD-02
  costs), `SPEC-W2-11` (DISCARD cost alignment + shared-date paired bootstrap)
  and `SPEC-W2-12` (docs/vault sync). The suite is 1315 passed, and
  `ops/deploy_gate.py --report artifacts/ablation/20261027-125428/report.json`
  returned **`ALLOWED`** (`gate_exit=0`, `git_commit=acf33026ad4…`,
  `git_dirty=false`). **A closed gate is still not a deploy:** step 4 of the Real 5-Step Deploy
  Gate in §1 remains an explicit owner decision, and nobody -- not CI, not a
  green suite -- may sync `/opt/financebot` or set a Wave 2 flag in
  `/etc/financebot.env` without that owner decision (historical note: the
  retired `deploy_gate.py` gate was read-only with no bypass flag and no
  longer blocks deploys). The `ALLOWED` evidence also belongs to the clean
  `acf3302` tree.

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
| Oct 25 | Journald had rotated mid-October logs | Forensics survived only via `trades_log.csv`; **journald persistence was not configured**. **Fixed and installed** by `SPEC-W1-13` (`deploy/journald-financebot.conf` → `/etc/systemd/journald.conf.d/50-financebot.conf` on 2026-10-26: retention is now 1.7G under the 2G cap and three boots are readable — §3, §7 item 4) |
| Oct 26 | `SPEC-W1-14` shipped: the trip is persisted (`fsync` + `os.replace`) **before** exit, with a 24h→48h→96h→7d quarantine, automatic `soak` step-down, and a `>= 3`-trip operator-clear gate (`models/breaker_clear.json`). A restart loop can no longer re-arm `growth_live` | Restart policy is safe **only because** the quarantine is durable; reset is an explicit operator act (§4b) |
| **Oct 26 (drills)** | Wave-1 ops drills executed and transcribed: silence `31m` → `exit=2` critical (`missing_telemetry`), `2m` control → `exit=0`; 5-trip breaker loop → trips 1-2 `soak` step-down, trips 3-5 `SystemExit(1)`; all 4 units `systemd-analyze verify` clean (`rc=0`) | Down-alerting and the re-arm policy are **reproduced evidence, not prose** — re-run §3/§4b after any change to the watchdog, breaker or units |
| **Oct 26 (host install)** | `SPEC-W1-13` units + the journald drop-in **installed on the VPS** with `financebot.service` left running (`NRestarts=0`, `ActiveEnterTimestamp` unchanged): timer `enabled`, watchdog tick `healthy=true exit=0` against the live loop, `OnFailure=financebot-alert@financebot.service.service` active, journal 1.7G / 3 boots, `financebot-alert@drill.service` `Result=success` (§3) | The dead-man's switch is now **live**, not repo-only. `OnFailure=` went in as a drop-in: never replace a running unit to install its monitor |
| **Oct 26 (fixed)** | Alert unit logged `/bin/bash` instead of `[ALERT] …` for 9 minutes: `printf "%s\n"` in `ExecStart` is a **systemd specifier** (`%s` = user shell), proven by `systemctl show -p ExecStart`. **Fixed** by `printf "%%s\n"`, reinstalled on the host and re-drilled — `journalctl -t financebot-alert -n 5` now ends with `[ALERT] unit=drill severity=critical source=financebot-alert signal=unit-failed-or-tripped inspect=journalctl -u drill -n 200` (§3 item 4) | A unit can exit `0` and still page nothing usable: **assert on the payload, not the exit code**. `%%` is not optional in a unit file, and `test_unit_files_contain_required_directives` now rejects an unescaped `%s` in any active directive |
| **Oct 26 (fixed)** | `tests/test_run_loop.py` had **2 failures** (`948 passed, 2 failed`) because its fixtures never seeded a ≥24h-old equity anchor, so `SPEC-W1-10` correctly denied the buys they assert | The gate was right; the fixture was starving it. `_wire_loop` now seeds a completed window (`anchor_ts` = now−25h, `anchor_equity` = 10000.0) → **950 passed, 0 failed** (§5b). Green-suite claims must be re-run, never inherited |
| **Dec 6 (Step 0 / `D-036`)** | Dual-engine paper deploy on `/opt/financebot` entered `LIQUIDATE_ONLY` on Sunday (stale equity data off-hours + `src/broker.py:862` omitted `limit` on `GetOrdersRequest`, masking `1,000` queued `$5` market sell orders). Before Monday open (`2026-12-07 14:30 UTC`), stopped `financebot.service` & paused `financebot-watchdog.timer`, paginated & cancelled all `1,000` open paper orders (`final_open_orders=0`, equity `$99,158.24`), backed up state to `/root/step0_backup_20261206/`, stepped `risk_state.json` down to `FREEZE_NEW_ENTRIES`, and voided the broken W6 soak start (`D-036`). | Never leave `LIQUIDATE_ONLY` armed on off-hours staleness; always paginate `GetOrdersRequest(limit=500)`; `run_dual()` must call `resolve_risk_policy()` and exempt `reduce_only` exits from position-size clamping (`SPEC-W7-01`). |

---

## 7. Decision queue (in priority order)

1. **Down-alerting** — systemd `OnFailure=` hook + a dead-man's-switch check
   (no `[telemetry]` line for >30 min ⇒ alert). A 9-day outage must be
   impossible to miss. ✅ **Implemented, drill-verified and INSTALLED on this host
   (`SPEC-W1-13`, 2026-10-26):** `OnFailure=` (drop-in
   `financebot.service.d/10-onfailure.conf`), `financebot-alert@.service`,
   `financebot-watchdog.timer` + `financebot-watchdog.service` running
   `ops/watchdog.py` as the `financebot` user, and the journald drop-in. Host
   evidence (§3): timer `enabled`; live tick `healthy=true`, `exit_code=0`,
   `ExecMainStatus=0` against the running loop; `journalctl --disk-usage` 1.7G;
   `financebot.service` `NRestarts=0`. Drills: `--simulate-silence 31m` ⇒
   `exit=2` critical + a real `[ALERT]` journal line; `--simulate-silence 2m` ⇒
   `exit=0` `ok`. **Both page channels are now diagnosable:** the alert unit's
   own journal leg was logging bare `/bin/bash` (a `%s` systemd specifier), was
   fixed to `printf "%%s\n"`, reinstalled on the host and re-drilled —
   `journalctl -t financebot-alert -n 5` ends with
   `[ALERT] unit=drill severity=critical source=financebot-alert signal=unit-failed-or-tripped inspect=journalctl -u drill -n 200`
   (§3 item 4), and the watchdog's own `[ALERT]` line (tag
   `financebot-watchdog`) was already correct. No open gap remains on this item;
   re-run the drill after any unit edit, because a specifier regression still
   exits `0`.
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
4. **Journald persistence** — `Storage=persistent` + size cap. ✅ **Implemented,
   installed and verified on this host (`SPEC-W1-13`, 2026-10-26):**
   `/etc/systemd/journald.conf.d/50-financebot.conf`
   (`Storage=persistent`, `SystemMaxUse=2G`, `SystemMaxFileSize=200M`,
   `MaxRetentionSec=30day`, `Compress=yes`) is the effective configuration, and
   the host now reports `journalctl --disk-usage` =
   `Archived and active journals take up 1.7G in the file system.` (**under the
   2G cap**), `/var/log/journal` present, and `journalctl --list-boots` showing
   three retained boots (2026-10-12 → 2026-10-26), i.e. the log survives
   reboots. Verbatim outputs in §3. Re-check `--disk-usage` after any boot or
   deliberate log burst; exceeding 2G means the drop-in stopped being read.
5. **Size rollback** — audit verdict: `growth_live` + override exceeds the
   demonstrated edge. Recommended posture: `soak` ($5) or `small_live` ($1k)
   until expectancy is re-earned.
6. **Verdict-quality experiment** — ✅ **Completed (`SPEC-W2-11`, 2026-10-27):**
   `artifacts/research/RD-03-verdicts.md` measures the 42 cached verdicts. The
   DISCARD h=1 point estimate is **+46.3 bps** (95 % CI **[-13.1, 118.1]**, which
   includes zero; paired `P(KEEP>DISCARD) = 0.30`, spread **-31.0 bps**); it flips
   to **-23.9 bps** on the journal-recovered sample and collapses to **+5.6 bps**
   once decaying inverse ETPs are excluded. Every label is `not_significant`
   (max n = 34 < 100) and `confidence` is uncalibrated. Verdict: retire the
   RSS-fed consult + `pair-rotate` fake verdict and rebuild on Wave 3-5, not a
   threshold tweak. Reproduce: `.venv/bin/python -m research.rd03_analysis`.
7. **Sizing-notebook analysis** — 500+ `sizing_log.csv` rows: did
   conviction/vol sizing beat flat $5k, risk-adjusted? (May piggyback on the
   WIP `tests/test_portfolio_sharpe.py` work.) **Partially answered
   (`SPEC-W2-11`, 2026-10-27):** RD-03 §8 measures 111 resizable events against
   the no-resize counterfactual — sizing added **+$199.91** net at h=1 (pooled
   +$1.80/event, `not_significant`), the trims cost **-$652.15** at h=20, and the
   inverse-vol multiplier parked `TLT`/`LQD`/`HYG` at **$4,742-$5,000** per
   position and produced **-$279.40 to -$436.94** of bond drawdown. The flat-$5k
   risk-adjusted comparison remains open; the recommendation is a
   correlation/factor-aware aggregate risk budget (Wave 5 / `FBOT-06`).
8. **PSQH name-collision fix** — ✅ **Closed in Wave 3 (`SPEC-W3-02`,
   `SPEC-W3-10`, `SPEC-W3-12`)**: bare `"{symbol} stock"` Google News
   scraping is retired behind `FINANCEBOT_LEGACY_NEWS_ENABLED=false`
   (`d973ac7`), `src/intel/ontology.py` (`4b1dc73`) enforces CIK-backed
   canonical identity (`etf:US:PSQ` CIK `0001174610` vs `equity:US:PSQH`
   CIK `0001847064`, `search_query_for` exact quoted names,
   `AmbiguousEntity` for unpinned `SH`/`DOG`/`AI`), and `src/intel/eval_rd08.py`
   + `tests/intel/test_rd08_adversarial.py` prove zero PSQ/PSQH collisions
   and zero unpinned ambiguous leaks. Remaining deploy step is unchanged:
   `/opt/financebot` still runs the verified Wave 2 paper build until an
   owner-authorized deploy.
9. **Dual-engine go-live path** — `build_feature_store.py` +
   `train_dual.py` exist but have **never run on this VPS**; the strategist
   currently uses deterministic fallbacks. This is the highest-upside unfinished
   workstream.
10. **Post-deploy System 1 `n >= 200` calibration review milestone (`SPEC-W5-03`,
    `SPEC-W5-04`, `SPEC-W5-05`, `D-034`)** — **Pending post-deploy live shadow
    evidence.** Lean Wave 5's capped synthetic-corpus capture (`48` calls,
    `$0.00023260 <= $0.08`, `tests/system1/fixtures/w5_system1_snapshot.json`)
    honestly reports **`inconclusive`** in both
    `artifacts/research/RD-04-system1-edge.md` and
    `artifacts/research/RD-06-system1-models.md` (`live_out_of_sample_n = 0`).
    Keep `FINANCEBOT_SYSTEM1_ENABLED=false` and entry size modulation locked at
    `1.0×` until after an owner-authorized deploy collects `n >= 200` real live
    out-of-sample shadow decisions (`python -m src.system1.calibration --status`
    prints `[system1] CALIBRATION_READY`), passes all 6 calibration criteria
    (`n >= 200`, `out_of_sample == True` with disjoint train/eval windows,
    `brier_skill > 0`, 10-bin `ece <= 0.10`, `coverage >= 0.70`, day-blocked 95%
    bootstrap `ci_low > 0`), and demonstrates positive paired `RD-04`
    incremental net edge CI on realized fills. `/opt/financebot` remains
    untouched on the verified Wave 2 paper build until an owner-authorized
    deploy.
11. **Post-deploy 6–8 week forward-paper window (`>= 100` fills) & Wave 6 go/no-go
    decision milestone (`SPEC-W6-04`, `SPEC-W6-05`, `D-035`)** — **Pending
    post-deploy live paper evidence (`STAY_SOAK`, `0 / 100` fills).** The
    immutable pre-registration (`2026-12-07`..`2027-02-01`, `min_additional_fills=100`,
    `max_drawdown_budget_pct=0.08`, `kill_expectancy_threshold_bps=0.0`,
    `pre_reg_sha256=421f2c0f24424a1c602190dd7ba99dd944ca443373dbfff56bd3b95213086a60`)
    is committed in `artifacts/research/W6-forward-paper.md` and
    `artifacts/research/W6-decision.md` with honest verdict **`STAY_SOAK`**.
    After an owner-authorized deploy to `/opt/financebot`, accumulate `>= 100`
    reconciled live paper fills in `models/account_ledger.db`, re-run
    `src/venues/final_ablation.py` + `src/venues/forward_paper.py` +
    `ops/final_decision.py` (no `--force` override), and honor the resulting
    verdict (`PROMOTE` eligibility only, `STAY_SOAK`, `KILL_CRITERIA` → signal
    rebuild, or `BLOCKED`). Keep `FINANCEBOT_PAPER=true` and `/opt/financebot`
    untouched on the verified Wave 2 paper build until explicitly authorized.
12. **Offensive Wave 7 24/7 Live-Paper Tournament & Independent Per-Engine
    Graduation Gate (`SPEC-W7-01`..`SPEC-W7-06`, `D-037`)** — **Closed 6/6 PASS
    @ `1bb1b60` (independent cross-vendor read-only reviewer, 2,724/2,724 full offline suite
    green; `/opt/financebot` paused post `D-036`, untouched — awaiting explicit
    owner deploy authorization).**
    - **Recorded per-item commit anchors:** `SPEC-W7-01` @ `9e13614`,
      `SPEC-W7-02` @ `c53ce1e`, `SPEC-W7-03` @ `d2f2c68`, `SPEC-W7-04` @
      `453c1e5`, `SPEC-W7-05` @ `dd72392`, `SPEC-W7-06` code @ `2af95af`.
    - **Wave 2 `ops/deploy_gate.py` note — historical / superseded by the
      Real 5-Step Deploy Gate in §1 (`W7-01` covariance annualization):**
      `ops/deploy_gate.py:548-549` was intentionally left untouched in
      `SPEC-W7-01`. After `src/strategist.py::estimate_covariance()` was fixed
      to annualize daily covariance by `* 252.0`, Wave 2's synthetic `V2_vs_V1`
      CI gate truthfully straddles zero on the legacy synthetic fixture —
      historically operators were told **not** to relax or bypass
      `ops/deploy_gate.py`; that instruction is itself superseded now that
      the script no longer blocks deploys. Wave 7 evaluates each of
      the 5 offensive sleeves (`1A` PM Structural Arb, `1B` PM Lag + Blind
      Kelly, `2A` HL Spot+Perp Carry, `2B` HL Carry-Aligned TSMOM, `3` Alpaca
      Concentrated Catalysts) independently via `ops/offensive_tournament.py`
      (read-only `?mode=ro` SQLite scorecard) and `ops/graduation_gate.py`
      (`GRADUATE_LIVE` / `CONTINUE_PAPER` / `KILL_AND_REBUILD`, zero `--force`
      or `--override` bypass; exit `2` on override attempts).
    - **Wave 7B live-adapter dual-latch contract (`src/venues/live/__init__.py`):**
      all `src/venues/` modules remain strictly AST-pure and paper-only
      (`FINANCEBOT_PAPER=true`) during Wave 7. Future Wave 7B live adapters
      (`SPEC-W7-07+`) unlock per winning engine ONLY when BOTH
      `FINANCEBOT_LIVE_<VENUE>_ARMED=true` AND an owner-written
      `models/live_arm/<engine>.json` referencing a verified `GRADUATE_LIVE`
      receipt SHA-256 from `ops/graduation_gate.py` pass `verify_live_arm()`.
    - **Multi-venue service unit & watchdog (`deploy/financebot-venues.service`,
      `deploy/financebot-venues-runner.service`, `ops/watchdog.py`):**
      `deploy/financebot-venues.service` (read-only scorecard) and
      `deploy/financebot-venues-runner.service` (paper-only collector/runner,
      `SPEC-W7-06b` @ `226e320`) are both `systemd-analyze verify` clean and
      staged in-repo (`FINANCEBOT_PAPER=true`, `OnFailure=financebot-alert@%n.service`,
      `Restart=on-failure`, `MemoryMax=1G`). Monitored via
      `ops/watchdog.py --check-venues` (opt-in, stdlib-only, fail-closed).
    - **Historical causal replay CLI (`ops/run_w7_replays.py`, `SPEC-W7-06c` @ `ad99ae7` / `7d6bb49`; `ops/fetch_alpaca_pit_history.py`, `SPEC-W7-06e` @ `7e166cc`):**
      deterministic causal replays for Engine `2B` (1-yr HL TSMOM) & Engine `3`
      (2-yr Alpaca PIT catalysts). First manual read-only 1-yr Hyperliquid `2B`
      backfill (`2025-12-07`→`2026-12-07`, `BTC/ETH/SOL/HYPE`, `$0.00`, zero keys)
      recorded `29` trades, `+$96.39/trade` net expectancy, `+27.95%` return,
      Sharpe `1.11`, max DD `17.08%`, 95% CI `[-$62.66, +$269.33]`
      (`not_significant`, `CONTINUE_PAPER`). First real 2-yr Alpaca + SEC EDGAR
      PIT Engine `3` replay (`2024-12-09`→`2026-12-04`, `31/40` mid-caps, `220`
      raw PIT events, `41` executed trades, `0` PIT violations) recorded trading
      net PnL `-$1,334.72` and separate `SGOV` carry `+$26.91`
      (`insufficient_evidence`, `CONTINUE_PAPER`). Live Polymarket Gamma + Kalshi
      discovery (`SPEC-W7-06d` @ `1b887d8`) is wired into `ops/venues_paper_runner.py`.

**Pre-registered kill criteria:** if net-of-cost expectancy is ≤ 0 over ≥100
additional fills at small size (6–8 weeks), declare the *price-model thesis*
dead and rebuild the signal (multiagent research engine feeding
`expected_return`), not the platform.

---

## 8. Operator rules

- **Check §5b before starting anything.** Wave 1 (including the `1E-1`…`1E-3`
  closure batch) is committed and `git status --porcelain` is empty; the suite is
  950/950. If `git status --porcelain` prints anything, that work has not been
  through this verification — never build alongside another agent's uncommitted
  work.
- **One operator at a time.** Do not let two agent sessions (opencode, pi,
  hermes) mutate the repo or the live box concurrently. Check for
  unexpected `ActiveEnterTimestamp` changes before assuming state.
- **Language:** Python 3.11+ per `AGENTS.md`. This is the documented exception
  to pi's global Rust-first default (ML/trading stack).
- Tests: offline mocked-order unit suite (`cd /root/financeBot &&
  .venv/bin/python -m pytest -q`; 2026-10-26: `950 passed, 0 failed,
  0 errors, 0 skipped`) plus mandatory `@pytest.mark.live_data`
  real-internet read-only suites (`tests/test_live_news_pipeline.py` and
  `tests/test_live_venues_and_broker_readonly.py`); order
  submission/cancel endpoints stay 100% mocked.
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
