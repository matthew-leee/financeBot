# 04 — Version Control & Documentation Discipline (MANDATORY)

Tests, Git, changelog, and README discipline.

Every code change, without exception, is complete only when ALL of the
following are done in the same working session:

1. **Tests first:** run the targeted test(s) for the changed spec item green
   before declaring that item done, and run the full suite
   (`python -m pytest -q`) before declaring a wave done or whenever shared
   core files are modified (Targeted pytest rule in
   `02-review-and-verification.md`). Never claim completion on an untested
   change.
1b. **Live-Data & Live-Deploy Proof:** when modifying any external connector,
   data/news/venue/AI pipeline, live service, or `deploy/*.service` unit,
   run the matching `@pytest.mark.live_data` real-internet read-only test
   suite before commit, and after any authorized `/opt/financebot` deploy
   verify running service health (`systemctl is-active`, clean `journalctl`,
   fresh `models/live_news_status.json`, dashboard `/_stcore/health`, and
   Dual-Latch `DISARMED`) before declaring done.
2. **Version control:** stage and commit the change to git with a descriptive
   conventional-style message (what + why). Push to `master` — pushes to master
   are pre-authorized standing workflow for this repo.
3. **Changelog:** add an entry under `CHANGELOG.md` → `[Unreleased]` using
   Keep-a-Changelog categories (`Added` / `Changed` / `Fixed` / `Removed`). One
   line per user-visible behavior change; internal-only refactors still warrant
   a line.
4. **README updates:** update BOTH `README.md` (technical accuracy: modules,
   config/env vars, schemas, architecture lists) AND `README_SIMPLE.md` when
   behavior is user-visible (plain-language explanation).
5. **No orphan changes:** never leave a working tree dirty at session end, and
   never describe work as "done" if any of steps 1, 1b, 2–4 is missing
   (including the Step 1b live-data suite and, after any authorized deploy,
   the live service-health / Dual-Latch verification it requires).

`AGENTS.md` is read automatically by coding agents (opencode, codex, etc.) at
session start — agents must honor this section exactly as written.
