"""
Central configuration & HARD-CODED guardrails.

These constants are the bot''s safety envelope. They are intentionally kept in
one place, in plain sight, and are treated as immutable at runtime. No signal,
model, or "AI logic" is permitted to override them (see src/guardrails.py which
enforces this).
"""

from __future__ import annotations

import os
import math


def _env_flag(name: str, default: bool) -> bool:
    """Read a boolean from the environment (true/1/yes/on => True).

    Deployment knobs must be environment-driven so a VPS can flip paper/live
    without editing tracked source. The default is intentionally the SAFE value
    so a missing/typo'd env var can never silently arm live trading.
    """
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    return default


def _env_choice(name: str, default: str, choices: tuple[str, ...]) -> str:
    """Read a lowercased enum-like value from the environment, else default."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    value = raw.strip().lower()
    return value if value in choices else default

# ---------------------------------------------------------------------------
# HARD GUARDRAILS -- do not make these dynamic. They exist to cap blast radius.
# ---------------------------------------------------------------------------

# Absolute maximum notional (USD) committed to a single trade. This is the
# single most important line in the repo: it caps the loss on any one order.
MAX_POSITION_SIZE: float = 5.00

# Daily circuit breaker. If realized+unrealized PnL over a rolling 24h window
# drops below this (negative) threshold, the bot calls sys.exit() and dies.
DAILY_LOSS_LIMIT: float = -10.00

# Hard cap on number of open positions at any time (diversification of risk).
MAX_OPEN_POSITIONS: int = 3

# ---------------------------------------------------------------------------
# RATE LIMITING -- keep us well under Alpaca''s limits and avoid IP bans.
# ---------------------------------------------------------------------------

# Minimum seconds to sleep between *any* two Alpaca API calls. The broker
# wrapper enforces this globally so no code path can spam the exchange.
API_CALL_DELAY_SECONDS: float = 1.0

# Seconds to sleep between each full pass of the execution loop.
# Env-tunable: larger universes need longer cadences (see active_universe.json).
LOOP_INTERVAL_SECONDS: float = float(os.environ.get("FINANCEBOT_LOOP_INTERVAL_SECONDS", "60.0"))
if LOOP_INTERVAL_SECONDS < 5.0:
    raise ValueError("LOOP_INTERVAL_SECONDS must be >= 5 (API citizenship).")

# ---------------------------------------------------------------------------
# TRADING UNIVERSE & DECISION THRESHOLDS
# ---------------------------------------------------------------------------

# Symbols to trade. Alpaca crypto uses the "BTC/USD" form; equities use "AAPL".
EQUITY_SYMBOLS: list[str] = ["AAPL", "MSFT"]
CRYPTO_SYMBOLS: list[str] = ["BTC/USD", "ETH/USD"]

# ---------------------------------------------------------------------------
# ACTIVE LIVE TARGET UNIVERSE (additive; research/backtest universes unchanged)
# ---------------------------------------------------------------------------
# These knobs drive src/universe.py, which resolves the *live execution* target
# list once at startup. They do NOT change EQUITY_SYMBOLS / CRYPTO_SYMBOLS /
# CORE_UNIVERSE, and research/train/backtest keep using their existing universes.
#
# active_universe.json is operator-local (gitignored). Without an active file or
# an explicit opt-in (FINANCEBOT_USE_DEFAULT_LIVE_UNIVERSE=true) the live loop
# preserves current behavior by using EQUITY_SYMBOLS + CRYPTO_SYMBOLS.
ACTIVE_UNIVERSE_PATH: str = "active_universe.json"

# An active_universe.json older than this many hours is considered stale.
UNIVERSE_MAX_AGE_HOURS: float = 96.0

# Hard ceiling on the number of *active target* symbols the live loop will trade.
# Held positions and hedges remain visible regardless of this cap.
MAX_LIVE_UNIVERSE_SIZE: int = 50

# Probability thresholds applied to the model output (class prob of "up").
# Deterministic: same prob in => same action out.
#
# These are STRATEGY KNOBS (conviction gates), not blast-radius guardrails --
# they may be recalibrated via environment without code edits. They are still
# validated at import: nonsense values crash the process before any capital is
# at risk (fail-closed by construction).
_BUY_THRESHOLD_DEFAULT = 0.58
_SELL_THRESHOLD_DEFAULT = 0.42

BUY_THRESHOLD: float = float(os.environ.get("FINANCEBOT_BUY_THRESHOLD", _BUY_THRESHOLD_DEFAULT))
SELL_THRESHOLD: float = float(os.environ.get("FINANCEBOT_SELL_THRESHOLD", _SELL_THRESHOLD_DEFAULT))
if not (0.0 < SELL_THRESHOLD < BUY_THRESHOLD < 1.0):
    raise ValueError(
        "Thresholds must satisfy 0 < SELL < BUY < 1 "
        f"(got sell={SELL_THRESHOLD}, buy={BUY_THRESHOLD})."
    )

# ---------------------------------------------------------------------------
# DATA / MODEL PATHS
# ---------------------------------------------------------------------------

MODEL_PATH: str = "models/model.json"
FEATURE_META_PATH: str = "models/feature_meta.json"
STATE_PATH: str = "models/bot_state.json"
INVENTORY_STATE_PATH: str = "models/inventory_state.json"
DAILY_SENTIMENT_PATH: str = "daily_sentiment.json"
TRADES_LOG_PATH: str = "trades_log.csv"
ORDER_ACK_LOG_PATH: str = "order_acks_log.csv"
HISTORICAL_SENTIMENT_PATH: str = "historical_sentiment.csv"
BACKTEST_RESULTS_PATH: str = "backtest_results.csv"

# FinRobot/LLM daily report filter. Trades are blocked below this score even if
# the XGBoost signal is strong, because this layer is a strict risk gate.
SENTIMENT_MIN_SCORE: float = 5.0

# Missing/invalid sentiment semantics: True = treat as NEUTRAL-PASS (trade the
# target normally), False = legacy weak-sentiment behavior (pivot to hedge).
# Neutral-pass lets a paper soak accumulate direct-buy statistics even when the
# daily report only covers part of the universe.
SENTIMENT_MISSING_IS_PASS: bool = _env_flag("FINANCEBOT_SENTIMENT_MISSING_IS_PASS", True)

# --- LLM morning helper (daily_sentiment.json generator) ---------------------
# OpenAI-compatible chat-completions endpoint; defaults target OpenRouter's
# Gemini 3.7 Flash. The API key itself comes from the environment variable
# named below (never hardcoded). Override model/base via env without edits.
LLM_BASE_URL: str = os.environ.get(
    "FINANCEBOT_LLM_BASE_URL", "https://openrouter.ai/api/v1"
).rstrip("/")
# Default: GLM 5.3 Flash via OpenRouter -- current-gen flash tier with
# structured outputs at ~14x lower cost than Gemini 3.7 Flash, and no
# invisible reasoning-token burn against max_tokens (Monday's truncation bug).
LLM_MODEL: str = os.environ.get("FINANCEBOT_LLM_MODEL", "z-ai/glm-5.3-flash")
LLM_API_KEY_ENV: str = os.environ.get("FINANCEBOT_LLM_API_KEY_ENV", "OPENAI_API_KEY")
LLM_TIMEOUT_SECONDS: float = 90.0
# Headroom for full 32-symbol JSON responses; reasoning is disabled in the
# request body so completion tokens ~= visible output.
LLM_MAX_TOKENS: int = int(os.environ.get("FINANCEBOT_LLM_MAX_TOKENS", "8000"))

# --- Weekly universe curator (political-economical research engine) ---------
# Target active-pool size; the curator selects from FULL_CANDIDATE_UNIVERSE.
UNIVERSE_CURATOR_TARGET_SIZE: int = int(
    os.environ.get("FINANCEBOT_CURATOR_TARGET_SIZE", "32")
)
# Deterministic liquidity floor (avg daily dollar volume, USD). Applied by
# CODE after the LLM proposes -- never delegated to the model.
CURATOR_LIQUIDITY_FLOOR_USD: float = float(
    os.environ.get("FINANCEBOT_CURATOR_LIQUIDITY_FLOOR_USD", "50000000")
)
# Max names per sector group in the final pool (forces breadth).
CURATOR_MAX_PER_SECTOR: int = int(os.environ.get("FINANCEBOT_CURATOR_MAX_PER_SECTOR", "6"))
# News lookback window for the research corpus (days).
CURATOR_NEWS_LOOKBACK_DAYS: int = 7

# --- Stale-conviction exit (on-call long-horizon strategist) ----------------
# A held TARGET position that is old AND conviction-dead becomes purge-
# eligible; an on-call strategist consult (deep research: 30d news
# trajectory + macro + long-horizon stats) then decides KEEP or DISCARD.
# Defaults toward KEEP on any failure (purge is the aggressive act).
STALE_EXIT_DAYS: int = int(os.environ.get("FINANCEBOT_STALE_EXIT_DAYS", "7"))
STALE_EXIT_DEADZONE_LOW: float = float(os.environ.get("FINANCEBOT_STALE_EXIT_LOW", "0.45"))
STALE_EXIT_DEADZONE_HIGH: float = float(os.environ.get("FINANCEBOT_STALE_EXIT_HIGH", "0.55"))
STRATEGIST_VERDICTS_PATH: str = "models/strategist_verdicts.json"

# --- The Gardener: continuous position sizing -------------------------------
# MODE: "conviction_vol" = every order/holding sized by conviction (P up),
# mood card, and inverse realized volatility. "flat" = legacy fixed cap.
SIZING_MODE: str = _env_choice("FINANCEBOT_SIZING_MODE", "conviction_vol", ("conviction_vol", "flat"))
SIZE_REF_VOL_ANNUAL: float = 0.20          # vol at which invvol multiplier = 1.0
SIZE_VOL_MULT_LOW: float = 0.33            # jumpy-toy clamp (small piece)
SIZE_VOL_MULT_HIGH: float = 3.00           # calm-toy clamp (full piece)
SIZE_MIN_FRACTION: float = 0.15            # floor: never below 15% of cap
SIZE_CONVICTION_P_LOW: float = 0.58        # P at which conviction mult starts
SIZE_CONVICTION_P_HIGH: float = 0.70       # P at which conviction mult maxes
SIZE_SENTIMENT_FLOOR: float = 0.80         # mood 5 -> 0.80, 10 -> 1.00
SIZE_SENTIMENT_MISSING: float = 0.90       # no card entry -> mild neutral
SIZE_HEDGE_CONVICTION: float = 0.75        # pivot buys carry no own P
# Re-evaluation mechanics (the quarter rule + hand-off rule):
RESIZE_BAND: float = 0.25                  # act only when off by >25% of target
RESIZE_COOLDOWN_SECONDS: float = float(os.environ.get("FINANCEBOT_RESIZE_COOLDOWN_SECONDS", "3600"))
RESIZE_MIN_NOTIONAL: float = 50.0          # never trade dust
RESIZE_STATE_PATH: str = "models/resize_state.json"
SIZING_LOG_PATH: str = "models/sizing_log.csv"

# Re-entry negotiation: when a symbol carries a same-day strategist DISCARD,
# a direct BUY triggers ONE real-time negotiation (fresh research -> allow /
# uphold) instead of a blunt 24h buy-block. Failure defaults to uphold.
STRATEGIST_REENTRY_NEGOTIATION: bool = _env_flag(
    "FINANCEBOT_STRATEGIST_REENTRY_NEGOTIATION", True
)

# Slots = active universe size: when true, the resolved policy's
# max_open_positions is replaced by the startup universe count (bounded by
# the 50 hard cap). The book can then express the whole curated pool.
SLOTS_FOLLOW_UNIVERSE: bool = _env_flag("FINANCEBOT_SLOTS_FOLLOW_UNIVERSE", False)

# Max LLM round-trips per generation: initial call + self-correction retries
# before falling back to regex salvage (then keeping yesterday's report).
SENTIMENT_LLM_MAX_ATTEMPTS: int = int(os.environ.get("FINANCEBOT_SENTIMENT_LLM_MAX_ATTEMPTS", "3"))

# Hedge pair lifecycle state (pivot-origin tracking for unwind/rotation).
HEDGE_PAIRS_PATH: str = "models/hedge_pairs.json"

# Sentiment-driven pair transitions (rotate/unwind) are evaluated at most once
# per calendar day per symbol to dampen mood-card jitter. Model-driven exits
# (own sell signals, clean-buy unwind) are uncapped.
PAIR_TRANSITION_DAMPENER_DAYS: int = 1

# ---------------------------------------------------------------------------
# ACTIVE PIVOT / DYNAMIC CORRELATION HEDGING
# ---------------------------------------------------------------------------
# When daily sentiment for a target asset is weak (< SENTIMENT_MIN_SCORE) and
# XGBoost still signals BUY, we do NOT block. Instead we pivot the capital into
# the inverse ETF that is most negatively correlated to the target over a
# trailing window -- an "active" hedge rather than sitting flat.
INVERSE_SAFE_LIST: list[str] = ["SH", "PSQ", "BITI", "SARK", "SETH", "RWM", "DOG"]

# Trailing window (days) used to compute target-vs-inverse return correlations.
HEDGE_CORR_LOOKBACK_DAYS: int = 30

# Maximum target-vs-hedge correlation still considered a valid hedge. 0.0 means
# the candidate must be STRICTLY negatively correlated: an inverse ETF that
# co-moves with the target adds exposure instead of offsetting it. Raise this
# only with evidence that a positively-correlated name still cuts portfolio
# variance (e.g. it is negatively correlated in the tail regime that matters).
# May be overridden at runtime via the environment variable below. Parsed
# defensively: a typo'd env var must never kill the bot at import time.
def _env_float(name: str, default: float) -> float:
    """Read a float from the environment, falling back on any bad value."""
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        print(f"[config] {name}={raw!r} is not a number; using {default}.")
        return default
    if not math.isfinite(value):
        print(f"[config] {name}={raw!r} is not finite; using {default}.")
        return default
    return value


HEDGE_MAX_CORR: float = _env_float("FINANCEBOT_HEDGE_MAX_CORR", 0.0)
if not (-1.0 <= HEDGE_MAX_CORR <= 1.0):
    print(
        f"[config] FINANCEBOT_HEDGE_MAX_CORR={HEDGE_MAX_CORR!r} outside [-1, 1]; "
        "using 0.0."
    )
    HEDGE_MAX_CORR = 0.0

# Bar timeframe used for both training and live features.
BAR_TIMEFRAME: str = "1Hour"

# How much history to pull when training.
TRAIN_LOOKBACK_DAYS: int = 720

# ---------------------------------------------------------------------------
# ENVIRONMENT (secrets live in Windows env vars -- NEVER hard-coded)
# ---------------------------------------------------------------------------

# Read via os.environ in src/broker.py:
#   APCA_API_KEY_ID
#   APCA_API_SECRET_KEY
# Paper endpoint by default; flip to live ONLY via environment, never by editing
# this file. Precedence: FINANCEBOT_PAPER overrides ALPACA_PAPER; if neither is
# set we default to paper=True (safe). To go live you must explicitly export
# FINANCEBOT_PAPER=false (or ALPACA_PAPER=false).
PAPER: bool = _env_flag("FINANCEBOT_PAPER", _env_flag("ALPACA_PAPER", True))

# Default engine for run_bot.py when --engine is not passed. Safe default is the
# legacy single-horizon engine until the dual engine clears paper soak testing.
ENGINE: str = _env_choice("FINANCEBOT_ENGINE", "legacy", ("legacy", "dual"))





# ===========================================================================
# DUAL-HORIZON ENGINE ADDITIONS (additive; legacy constants above unchanged)
# ===========================================================================
# The constants below wire the new interday Strategist / intraday Executor
# engine. They are purely additive: nothing above is renamed or removed, so all
# legacy import contracts keep working while the dual engine is validated.

# --- Universes --------------------------------------------------------------
# Core = everything we actively want exposure to. Hedge = inverse/defensive
# instruments the strategist may overlay. Tuples => immutable at runtime.
CORE_UNIVERSE: tuple[str, ...] = tuple(EQUITY_SYMBOLS + CRYPTO_SYMBOLS)
HEDGE_UNIVERSE: tuple[str, ...] = tuple(INVERSE_SAFE_LIST)

# --- New storage / artifact paths ------------------------------------------
FEATURE_STORE_PATH: str = "data/feature_store"
MODEL_REGISTRY_DIR: str = "models/registry"
ALLOCATION_MATRIX_PATH: str = "models/allocation_matrix.json"
ORDERS_LOG_PATH: str = "orders_log.csv"
FILLS_LOG_PATH: str = "fills_log.csv"
PORTFOLIO_STATE_PATH: str = "models/portfolio_state.json"
RISK_STATE_PATH: str = "models/risk_state.json"

# --- Freshness / lookback windows ------------------------------------------
# An allocation matrix older than this is stale and must be recomputed.
ALLOCATION_STALE_SECONDS: int = 26 * 3600
INTRADAY_LOOKBACK_MINUTES: int = 120
NEWS_TAU_DAYS: float = 7.0

# --- Covariance / hedge estimation -----------------------------------------
COVARIANCE_HALFLIFE_DAYS: int = 63
COVARIANCE_SHRINKAGE: float = 0.20
COVARIANCE_EIGEN_FLOOR: float = 1e-8
MIN_HEDGE_EFFECTIVENESS: float = 0.15
HEDGE_DECAY_PENALTY_BPS: float = 15.0

# --- Portfolio construction limits (soft, model-facing) --------------------
# These shape the strategist''s target matrix. They are NOT a substitute for the
# hard per-order MAX_POSITION_SIZE clamp, which is re-applied at order time.
MAX_GROSS_EXPOSURE: float = 1.00
MAX_NET_EXPOSURE: float = 0.60
MAX_SYMBOL_WEIGHT: float = 0.15
MAX_HEDGE_WEIGHT: float = 0.25
VOLATILITY_TARGET_ANNUAL: float = 0.12

# Mean-variance risk aversion and turnover smoothing for the core optimizer.
RISK_AVERSION: float = 8.0
TURNOVER_PENALTY_BPS: float = 10.0

# Core allocation objective: long-only max-Sharpe (tangency) construction with a
# deterministic projected-gradient refinement. Falls back to the legacy
# inverse-volatility heuristic when the tangency math degenerates.
USE_MAX_SHARPE_CORE: bool = True

# Smallest weight delta the intraday executor will bother to trade.
MINIMUM_TRADE_WEIGHT: float = 1e-4

# --- Cash-account guards (T+1 settlement reality) ---------------------------
# On a cash account, sell proceeds are NOT reusable until settlement (T+1) and
# paper trading never simulates this. Both knobs below are conservative by
# default and may be tightened-only via environment overrides.

# Settled-funds gate: a BUY may never commit more than withdrawable (settled)
# cash minus unfilled buy commitments. Unknown funds fail closed (buy blocked,
# sells/reductions always allowed).
ENFORCE_SETTLED_CASH_GATE: bool = _env_flag("FINANCEBOT_ENFORCE_SETTLED_CASH_GATE", True)

# Dollar slop for the settled-cash comparison (float noise / fee headroom).
SETTLED_CASH_EPSILON: float = 0.01

# Unfilled buy commitments older than this are pruned from the settled-cash
# budget (DAY orders expire; GTC crypto orders must not reserve cash forever).
PENDING_BUY_MAX_AGE_SECONDS: int = 24 * 3600

# Turnover dampener for the dual executor on cash accounts: exposure-INCREASING
# orders are scaled down and rate-limited per symbol so intraday rebalancing
# cannot churn unsettled funds. Reductions/exits are NEVER dampened.
CASH_ACCOUNT_TURNOVER_DAMPING: bool = _env_flag("FINANCEBOT_CASH_ACCOUNT_DAMPING", True)

# Fraction of the desired increase traded per pass while damping is active.
TURNOVER_DAMPING_FACTOR: float = 0.25

# Minimum seconds between two exposure-INCREASING trades in the same symbol.
SYMBOL_RETRADE_COOLDOWN_SECONDS: float = 900.0

# --- Cost-aware execution (dual engine entries) -----------------------------
# A buy-increase is only worth the trip when its modeled expected return
# clears BOTH a hard floor and the estimated round-trip cost. Reductions and
# exits are never gated -- de-risking is always free.
MIN_TRADE_EDGE_BPS: float = 10.0
ESTIMATED_ROUND_TRIP_COST_BPS: float = 20.0

# --- Risk state machine drawdown ladder ------------------------------------
RISK_WARN_DRAWDOWN: float = -0.03
RISK_REDUCE_DRAWDOWN: float = -0.05
RISK_LIQUIDATE_DRAWDOWN: float = -0.08
RISK_KILL_DRAWDOWN: float = -0.12
RISK_COOLDOWN_SECONDS: int = 3600
MAX_RECONCILIATION_QTY_DIFF: float = 1e-3
MAX_SPREAD_BPS: float = 25.0
MAX_DATA_STALENESS_SECONDS: int = 900

# ===========================================================================
# MACRO / PIT INGESTION ADDITIONS (additive; nothing above is renamed/removed)
# ===========================================================================
# These constants wire the political-economical data pipeline that feeds the
# interday Strategist through the point-in-time feature store:
#
#     FRED (rates/inflation/fed funds) ─┐
#     BLS  (labor market, optional)   ──┼─► PointInTimeRecord ─► feature store
#     SEC EDGAR filings               ──┘      (vintage-safe available_at)
#
# All network access lives behind mockable connectors in src/macro.py. Tests
# never hit these endpoints (AGENTS.md rule). Secrets, when a provider needs
# them, are read from environment variables only -- never hardcoded.

# Persisted point-in-time record file inside FEATURE_STORE_PATH.
PIT_RECORDS_FILENAME: str = "records.jsonl"
PIT_NEWS_FILENAME: str = "news.jsonl"

# --- FRED -------------------------------------------------------------------
# Series id -> (entity_id in the store, field, publication lag days).
# The publication lag is the CONSERVATIVE delay between the event the value
# describes and the moment it was publicly knowable; it becomes
# available_at = event_time + lag so no revision/release can leak backward.
FRED_SERIES: dict[str, tuple[str, str, float]] = {
    # Daily treasury par yields (published same morning -> 1 day is safe).
    "DGS3MO": ("US3M", "yield", 1.0),
    "DGS2": ("US2Y", "yield", 1.0),
    "DGS5": ("US5Y", "yield", 1.0),
    "DGS10": ("US10Y", "yield", 1.0),
    # Monthly CPI level (released mid-following-month -> ~21 days).
    "CPIAUCSL": ("CPI", "index", 21.0),
    # Monthly effective fed funds rate (published early next month).
    "FEDFUNDS": ("FEDFUNDS", "rate", 14.0),
}

# Optional official API key; the keyless fredgraph CSV endpoint is used by
# default and this key is only needed if an operator switches endpoints.
FRED_API_KEY_ENV: str = "FRED_API_KEY"

# --- BLS --------------------------------------------------------------------
# Series id -> (entity_id, field, publication lag days). Empty by default:
# FRED mirrors UNRATE/CES already; enable extra BLS-only series explicitly.
BLS_SERIES: dict[str, tuple[str, str, float]] = {}

BLS_API_KEY_ENV: str = "BLS_API_KEY"

# --- SEC EDGAR --------------------------------------------------------------
SEC_USER_AGENT_EMAIL_ENV: str = "SEC_CONTACT_EMAIL"
# Filings are accepted mostly after US close; only consider them knowable the
# next trading morning (conservative UTC timestamp) to avoid intraday leaks.
SEC_FILING_AVAILABLE_LAG_DAYS: float = 0.75

# --- Macro regime thresholds (deterministic classifier in the strategist) ---
REGIME_CPI_YOY_SHOCK_LEVEL: float = 0.04
REGIME_CPI_YOY_RISE_3M: float = 0.002
REGIME_INVERTED_CURVE_SLOPE: float = 0.0

# ===========================================================================
# LIVE STARTUP CONTRACT / OBSERVABILITY / BREAKER-STATE ADDITIONS
# =========================================================================
# Additive constants for the pre-broker startup contract (SPEC-W1-07) plus the
# operator observability and circuit-breaker recovery surfaces. Nothing above is
# renamed or removed; every value here is read-only at runtime.

# Model fallback is OFF by default: a required live model role that is missing
# or invalid must ABORT the live start instead of silently degrading to a
# heuristic (a silent fallback is indistinguishable from an untrained bot).
# Set ALLOW_MODEL_FALLBACK=true (or FINANCEBOT_ALLOW_MODEL_FALLBACK=true) only
# for deliberate research runs; the legacy FINANCEBOT_ prefix is accepted too so
# deployed .env files keep working.
ALLOW_MODEL_FALLBACK: bool = _env_flag(
    "ALLOW_MODEL_FALLBACK", _env_flag("FINANCEBOT_ALLOW_MODEL_FALLBACK", False)
)

# Minimum fraction of the live universe that must have a FRESH price (a close
# with available_at <= now and age <= STARTUP_MAX_DATA_STALENESS_SECONDS) and a
# complete non-NaN interday feature row before the dual engine may touch a
# broker. Below either floor the book would be traded half-blind, so the start
# aborts. See src/startup_contract.py.
MIN_PRICE_COVERAGE: float = 0.90
MIN_FEATURE_COVERAGE: float = 0.90

# Startup freshness window for the point-in-time feature store. Deliberately
# identical to the live loop's staleness budget so "fresh enough to trade"
# means exactly one thing everywhere.
STARTUP_MAX_DATA_STALENESS_SECONDS: int = MAX_DATA_STALENESS_SECONDS

# --- Intraday bar / horizon metadata ---------------------------------------
# Bar duration of the intraday series the tactical layer reasons about, and the
# hard cap on how many bars any single lookback may request (48h = a full
# weekend gap of hourly bars).
INTRADAY_BAR_DURATION: str = "1h"
MAX_INTRADAY_LOOKBACK_BARS: int = 48

# --- Operator observability: equity curve + account ledger -----------------
# Append-only equity samples (JSONL) for the dashboard's rolling-PnL card.
EQUITY_CURVE_PATH: str = "models/equity_curve.jsonl"
ROLLING_PNL_WINDOW_HOURS: int = 24
# 24h of samples at a 5-minute cadence => the default retention budget.
EQUITY_CURVE_MAX_SAMPLES: int = 288
# SQLite ledger of real broker account movements (deposits/fees/fills).
ACCOUNT_LEDGER_PATH: str = "models/account_ledger.db"

# --- Circuit-breaker quarantine ladder -------------------------------------
# After a trip, the breaker quarantines trading for BREAKER_QUARANTINE_SECONDS
# and doubles the window on every repeated trip (capped), so a persistently
# misbehaving strategy cannot restart itself into a loop of losses. An operator
# may clear the quarantine file to reset the ladder to its first rung.
BREAKER_QUARANTINE_SECONDS: int = 24 * 3600
BREAKER_QUARANTINE_MULTIPLIER: float = 2.0
BREAKER_QUARANTINE_MAX_SECONDS: int = 7 * 24 * 3600
BREAKER_TRIP_RESET_PATH: str = "models/breaker_clear.json"

# Independent companion latch for the durable breaker trip (SPEC-W1-14).
# The trip is written atomically to BOTH ``RISK_STATE_PATH`` and this file, so a
# failure to persist (or a corruption of) the primary risk state can never let
# the deploy unit's ``Restart=on-failure`` re-arm the strategy with a clean slate
# on the next boot. When ``RISK_STATE_PATH`` is relocated to another directory
# the latch is kept beside it (same basename) so an isolated state directory
# never loses its quarantine record.
BREAKER_STATE_PATH: str = "models/breaker_state.json"
