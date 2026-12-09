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
from decimal import Decimal, InvalidOperation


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


def _env_flag_strict(
    name: str, default: bool, *, aliases: tuple[str, ...] = ()
) -> bool:
    """Read a boolean from the environment with NO silent fallback.

    Only ``"true"``, ``"false"``, ``"1"``, ``"0"`` and ``""`` (case
    insensitive) are accepted. Anything else (e.g. ``"yes"``, ``"on"``,
    ``"enable"``) raises :class:`ValueError` at config parse/startup.

    SPEC-W2-02 invariant I5: a retired-behaviour switch must never be armed (or
    disarmed) by an ambiguous typo. The lenient :func:`_env_flag` above is kept
    for deployment knobs whose safe default is acceptable on a bad value; this
    strict parser is mandatory for the FBOT-03 escape hatches, where guessing
    would silently change which execution path is live.

    ``name`` is checked first, then the optional ``aliases`` (bare, unprefixed
    names). The first variable that is PRESENT wins -- an explicitly empty value
    means "use the default", never "fall through to the alias".
    """
    raw: str | None = None
    for candidate in (name, *aliases):
        if candidate in os.environ:
            raw = os.environ[candidate]
            break
    if raw is None:
        return default
    value = raw.strip().lower()
    if value == "":
        return default
    if value in {"1", "true"}:
        return True
    if value in {"0", "false"}:
        return False
    allowed = "'true', 'false', '1', '0' (or unset/empty)"
    raise ValueError(
        f"[config] {name}={raw!r} is not a valid boolean; use {allowed}."
    )


def _env_float_strict(name: str, default: float) -> float:
    """Read a float from the environment, raising on anything non-numeric.

    Unlike :func:`_env_float` (which falls back to the default so a typo can
    never kill the bot), a safety threshold must fail CLOSED: an unparseable
    value is a configuration error, not a reason to guess.
    """
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"[config] {name}={raw!r} is not a number."
        ) from exc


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

# FBOT-03(b) / SPEC-W2-02: the 1-hour Alpaca spot crypto market-order loop is
# RETIRED. It evaluated BTC/USD and ETH/USD on 1Hour bars and paid ~30-50 bps
# round-trip per flip -- orders of magnitude above any edge this model family
# has at that horizon. Crypto *prices/features* are still ingested (they are
# macro risk signals); only legacy spot ORDER execution is disabled.
#
# The switch is a loud, env-gated escape hatch for research/soak forensics and
# is parsed STRICTLY: only true/false/1/0/empty are accepted, every other value
# raises at startup (no truthy coercion of "yes"). Prefer the Hyperliquid track
# (FBOT-09) over re-arming this path.
CRYPTO_SPOT_EXECUTION_ENABLED: bool = _env_flag_strict(
    "FINANCEBOT_CRYPTO_SPOT_ENABLED", False
)

# SPEC-W3-10: Google News per-symbol RSS scraping ("{symbol} stock") is retired
# from live decision paths; Intel v2 features replace headline counts. This
# flag only re-arms the legacy RSS transport for forensic/unit-test use. Strict
# parse: only true/false/1/0/empty accepted; typos like "yes"/"on"/"enable"
# raise ValueError at startup (no silent coercion). Default False (off).
LEGACY_NEWS_ENABLED: bool = _env_flag_strict("FINANCEBOT_LEGACY_NEWS_ENABLED", False)

# States whose posture banner has already been emitted by this process. The
# banner is a startup fact, not a per-pass log line (SPEC-W2-02 I2: exactly once).
_CRYPTO_POSTURE_LOGGED: set[str] = set()


def log_crypto_execution_posture(*, force: bool = False) -> str:
    """Print the FBOT-03(b) crypto spot execution posture exactly once.

    Called by ``src.execution.run()`` at startup. Returns the banner text so a
    caller (or test) can assert on it without parsing stdout. ``force=True``
    re-emits it for operators who re-read the posture after a config reload.
    """
    enabled = bool(CRYPTO_SPOT_EXECUTION_ENABLED)
    if enabled:
        banner = (
            "[config] WARNING: CRYPTO-LEGACY spot execution ENABLED "
            "(FINANCEBOT_CRYPTO_SPOT_ENABLED=true) -- the retired 1-hour "
            "BTC/USD + ETH/USD market-order churn is armed at ~30-50 bps "
            "round-trip cost. Research/forensics only; prefer FBOT-09."
        )
    else:
        banner = "[config] crypto spot execution DISABLED (FBOT-03b)"
    state = "enabled" if enabled else "disabled"
    if force or state not in _CRYPTO_POSTURE_LOGGED:
        _CRYPTO_POSTURE_LOGGED.add(state)
        print(banner)
    return banner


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
# SPEC-W7-07b T1.1: the owner /etc/financebot.env value is honored up to a
# 5,000 sanity cap (instead of the legacy 50 cage); invalid values fail
# closed at import.
MAX_LIVE_UNIVERSE_SANITY_CAP: int = 5000


def parse_max_live_universe_size(raw: str | int | None) -> int:
    """Parse the owner universe-size knob; fail closed outside 1..5000."""
    if raw is None or isinstance(raw, bool):
        raise ValueError(f"Max live universe size must be an integer (got {raw!r})")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ValueError(f"Max live universe size must be an integer (got {raw!r})")
        try:
            value = int(text)
        except ValueError as exc:
            raise ValueError(
                f"Max live universe size must be an integer (got {raw!r})"
            ) from exc
    else:
        raise ValueError(f"Max live universe size must be an integer (got {raw!r})")
    if not (1 <= value <= MAX_LIVE_UNIVERSE_SANITY_CAP):
        raise ValueError(
            f"Max live universe size must be in 1..{MAX_LIVE_UNIVERSE_SANITY_CAP} "
            f"(got {raw!r})"
        )
    return value


MAX_LIVE_UNIVERSE_SIZE: int = parse_max_live_universe_size(
    os.environ.get("FINANCEBOT_MAX_LIVE_UNIVERSE_SIZE", "500")
)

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


def validate_sentiment_min_score(value: object) -> float:
    """Fail-closed validation of the daily-sentiment veto threshold.

    SPEC-W2-01: the threshold is the entire weak-sentiment veto. A value of 0 or
    below disarms that veto (nothing can ever be "weak") and a value above the
    report's 0-10 scale makes the threshold unsatisfiable -- both silently change
    which trades the bot is allowed to make, so both are configuration errors.
    Non-finite values (NaN/inf) would make every comparison false and are
    rejected for the same reason.
    """
    try:
        score = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"SENTIMENT_MIN_SCORE must be numeric (got {value!r})."
        ) from exc
    if not math.isfinite(score):
        raise ValueError(f"SENTIMENT_MIN_SCORE must be finite (got {value!r}).")
    if not (0.0 < score <= 10.0):
        raise ValueError(
            f"SENTIMENT_MIN_SCORE must satisfy 0 < score <= 10 (got {score!r}): "
            "0/negative disarms the sentiment veto and >10 makes every target "
            "weak. Refusing to start with an invalid risk gate."
        )
    return score


# FinRobot/LLM daily report filter. Trades are blocked below this score even if
# the XGBoost signal is strong, because this layer is a strict risk gate.
# Env-tunable (FINANCEBOT_SENTIMENT_MIN_SCORE) but VALIDATED at import: an
# invalid threshold must crash the process before any capital is at risk.
SENTIMENT_MIN_SCORE: float = validate_sentiment_min_score(
    _env_float_strict("FINANCEBOT_SENTIMENT_MIN_SCORE", 5.0)
)

# Missing/invalid sentiment semantics: True = treat as NEUTRAL-PASS (trade the
# target normally), False = legacy semantics (treat the absence as weak).
# SPEC-W2-01: an explicit weak score is ALWAYS a veto (no order), never a pivot
# into an inverse ETF. This flag only decides whether a MISSING score is neutral
# or weak. Neutral-pass lets a paper soak accumulate direct-buy statistics even
# when the daily report only covers part of the universe.
SENTIMENT_MISSING_IS_PASS: bool = _env_flag("FINANCEBOT_SENTIMENT_MISSING_IS_PASS", True)

# --- LLM morning helper (daily_sentiment.json generator) ---------------------
# OpenAI-compatible chat-completions endpoint; defaults target OpenRouter's
# Gemini 3.7 Flash. The API key itself comes from the environment variable
# named below (never hardcoded). Override model/base via env without edits.
LLM_BASE_URL: str = os.environ.get(
    "FINANCEBOT_LLM_BASE_URL", "https://openrouter.ai/api/v1"
).rstrip("/")
# Default: DeepSeek V4.1 Flash via OpenRouter (D-033; banned models rejected
# below). Structured outputs with no invisible reasoning-token burn against
# max_tokens (Monday's truncation bug).
LLM_MODEL: str = os.environ.get("FINANCEBOT_LLM_MODEL", "deepseek/deepseek-v4.1-flash-1017")
if "glm-5.3-flash" in LLM_MODEL.lower():
    raise ValueError("z-ai/glm-5.3-flash is permanently banned (D-033)")
LLM_API_KEY_ENV: str = os.environ.get("FINANCEBOT_LLM_API_KEY_ENV", "OPENAI_API_KEY")


LLM_DAILY_BUDGET_MAX_USD: Decimal = Decimal("50.00")


def parse_llm_daily_budget_usd(raw: str | Decimal | float | None) -> Decimal:
    """Parse the Wave 4 daily LLM budget; fail closed above $50.00."""
    if raw is None or isinstance(raw, bool):
        raise ValueError(f"LLM daily budget must be a number (got {raw!r})")
    try:
        value = raw if isinstance(raw, Decimal) else Decimal(str(raw).strip())
    except (InvalidOperation, ValueError, TypeError, AttributeError) as exc:
        raise ValueError(f"LLM daily budget must be a number (got {raw!r})") from exc
    if not value.is_finite() or value <= 0 or value > LLM_DAILY_BUDGET_MAX_USD:
        raise ValueError(
            f"LLM daily budget must be > 0 and <= {LLM_DAILY_BUDGET_MAX_USD} USD (got {raw!r})"
        )
    return value


# Owner-configured daily ceiling (SPEC-W7-07b T1.3); invalid values fail closed.
LLM_DAILY_BUDGET_USD: Decimal = parse_llm_daily_budget_usd(
    os.environ.get("FINANCEBOT_LLM_DAILY_BUDGET_USD", "2.00")
)
LLM_LEDGER_PATH: str = os.environ.get(
    "FINANCEBOT_LLM_LEDGER_PATH", "models/llm_budget_ledger.db"
)
MAX_STRATEGIST_CALLS_PER_DAY: int = max(
    1, int(os.environ.get("FINANCEBOT_MAX_STRATEGIST_CALLS_PER_DAY", "10"))
)
MAX_CURATOR_CALLS_PER_DAY: int = max(
    1, int(os.environ.get("FINANCEBOT_MAX_CURATOR_CALLS_PER_DAY", "2"))
)
AGY_CLI_BIN: str = os.environ.get("FINANCEBOT_AGY_CLI_BIN", "agy")
AGY_ENABLED: bool = _env_flag("FINANCEBOT_AGY_ENABLED", True)
LLM_TIMEOUT_SECONDS: float = 90.0
# Headroom for full 32-symbol JSON responses; reasoning is disabled in the
# request body so completion tokens ~= visible output.
LLM_MAX_TOKENS: int = int(os.environ.get("FINANCEBOT_LLM_MAX_TOKENS", "8000"))

# --- System 1 (SPEC-W5-01 / D-034) ------------------------------------------
# Native Decisions client over POST /api/alpha/decisions with a dedicated
# ledger, isolated from System 2 above.
# Owner-configured daily ceiling (SPEC-W7-07b T1.3); invalid values fail closed.
SYSTEM1_DAILY_BUDGET_MAX_USD: Decimal = Decimal("25.00")


def parse_system1_daily_budget_usd(raw: str | Decimal | float | None) -> Decimal:
    """Parse the System 1 daily budget; fail closed above $25.00."""
    if raw is None or isinstance(raw, bool):
        raise ValueError(f"System 1 daily budget must be a number (got {raw!r})")
    try:
        value = raw if isinstance(raw, Decimal) else Decimal(str(raw).strip())
    except (InvalidOperation, ValueError, TypeError, AttributeError) as exc:
        raise ValueError(f"System 1 daily budget must be a number (got {raw!r})") from exc
    if not value.is_finite() or value <= 0 or value > SYSTEM1_DAILY_BUDGET_MAX_USD:
        raise ValueError(
            f"System 1 daily budget must be > 0 and <= {SYSTEM1_DAILY_BUDGET_MAX_USD} USD (got {raw!r})"
        )
    return value


def validate_system1_model_config(raw: str) -> str:
    """Allow only the native Perplexity Decider; reject banned/other models."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"System 1 model must be a non-empty string (got {raw!r})")
    model = raw.strip()
    lowered = model.lower()
    if lowered in {"z-ai/glm-5.3-flash", "gpt-6.1-terra"} or "glm-5.3-flash" in lowered or "gpt-6.1-terra" in lowered:
        raise ValueError(f"System 1 model {model!r} is permanently banned (D-033)")
    if model == "~perplexity/pplx-decider-latest" or model.startswith("perplexity/pplx-decider-"):
        return model
    raise ValueError(f"System 1 model must be ~perplexity/pplx-decider-latest or perplexity/pplx-decider-* (got {model!r})")


SYSTEM1_ENABLED: bool = _env_flag("FINANCEBOT_SYSTEM1_ENABLED", False)
SYSTEM1_KILL_SWITCH: bool = _env_flag("FINANCEBOT_SYSTEM1_KILL_SWITCH", False)
SYSTEM1_ENDPOINT: str = "https://openrouter.ai/api/alpha/decisions"
SYSTEM1_MODEL: str = validate_system1_model_config(
    os.environ.get("FINANCEBOT_SYSTEM1_MODEL", "~perplexity/pplx-decider-latest")
)
SYSTEM1_DAILY_BUDGET_USD: Decimal = parse_system1_daily_budget_usd(
    os.environ.get("FINANCEBOT_SYSTEM1_DAILY_BUDGET_USD", "0.25")
)
SYSTEM1_LEDGER_PATH: str = os.environ.get(
    "FINANCEBOT_SYSTEM1_LEDGER_PATH", "models/system1_budget_ledger.db"
)
SYSTEM1_KILL_FILE_PATH: str = os.environ.get(
    "FINANCEBOT_SYSTEM1_KILL_FILE_PATH", "models/system1_kill"
)
SYSTEM1_MAX_CALLS_PER_SYMBOL_PER_HOUR: int = max(
    1, int(os.environ.get("FINANCEBOT_SYSTEM1_MAX_CALLS_PER_SYMBOL_PER_HOUR", "3"))
)
SYSTEM1_MAX_CALLS_PER_DAY: int = max(
    1, int(os.environ.get("FINANCEBOT_SYSTEM1_MAX_CALLS_PER_DAY", "100"))
)

# --- Weekly universe curator (political-economical research engine) ---------
# Target active-pool size; the curator selects from FULL_CANDIDATE_UNIVERSE.
UNIVERSE_CURATOR_TARGET_SIZE: int = parse_max_live_universe_size(
    os.environ.get("FINANCEBOT_CURATOR_TARGET_SIZE", "120")
)
# Deterministic liquidity floor (avg daily dollar volume, USD). Applied by
# CODE after the LLM proposes -- never delegated to the model.
CURATOR_LIQUIDITY_FLOOR_USD: float = float(
    os.environ.get("FINANCEBOT_CURATOR_LIQUIDITY_FLOOR_USD", "5000000")
)
# Max names per sector group in the final pool (forces breadth).
CURATOR_MAX_PER_SECTOR: int = int(os.environ.get("FINANCEBOT_CURATOR_MAX_PER_SECTOR", "25"))
# News lookback window for the research corpus (days).
CURATOR_NEWS_LOOKBACK_DAYS: int = 7
# --- SPEC-W7-07d T3.2 discovery knobs ---
CURATOR_MIN_PRICE_USD: float = float(os.environ.get("FINANCEBOT_CURATOR_MIN_PRICE_USD", "5.0"))
CURATOR_MAX_SPREAD_BPS: float = float(os.environ.get("FINANCEBOT_CURATOR_MAX_SPREAD_BPS", "50.0"))
CURATOR_DISCOVERY_BATCH_SIZE: int = max(
    1, int(os.environ.get("FINANCEBOT_CURATOR_DISCOVERY_BATCH_SIZE", "100"))
)
CURATOR_DISCOVERY_MAX_CANDIDATES: int = max(
    50, int(os.environ.get("FINANCEBOT_CURATOR_DISCOVERY_MAX_CANDIDATES", "600"))
)
CURATOR_LIQUIDITY_TOP_QUARTILE_MIN_USD: float = float(
    os.environ.get("FINANCEBOT_CURATOR_LIQUIDITY_TOP_QUARTILE_MIN_USD", "5000000")
)
CURATOR_HOT_TRENDING_MAX_PRICE_USD: float = float(
    os.environ.get("FINANCEBOT_CURATOR_HOT_TRENDING_MAX_PRICE_USD", "1000")
)
CURATOR_CAPTURE_SNAPSHOT_SYMBOLS: int = int(
    os.environ.get("FINANCEBOT_CURATOR_CAPTURE_SNAPSHOT_SYMBOLS", "10")
)
CURATOR_DISCOVERY_MAX_ITEMS: int = int(os.environ.get("FINANCEBOT_CURATOR_DISCOVERY_MAX_ITEMS", "1000"))
CURATOR_DISCOVERY_MAX_PAGES: int = int(os.environ.get("FINANCEBOT_CURATOR_DISCOVERY_MAX_PAGES", "5"))
CURATOR_HOT_TRENDING_CAPTION_LIMIT: int = int(
    os.environ.get("FINANCEBOT_CURATOR_HOT_TRENDING_CAPTION_LIMIT", "500")
)
CURATOR_MAX_DISCOVERED_CANDIDATES: int = int(
    os.environ.get("FINANCEBOT_CURATOR_MAX_DISCOVERED_CANDIDATES", "500")
)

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
# max_open_positions is replaced by the startup universe count (bounded
# naturally by min order notional, max symbol weight, and <= 100% gross
# exposure). The book can then express the whole curated pool.
SLOTS_FOLLOW_UNIVERSE: bool = _env_flag("FINANCEBOT_SLOTS_FOLLOW_UNIVERSE", True)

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
# MACRO HEDGE OVERLAY (retired "Active Pivot", SPEC-W2-01 / FBOT-03(a))
# ---------------------------------------------------------------------------
# RETIRED: weak daily sentiment (< SENTIMENT_MIN_SCORE) on a BUY signal is now a
# VETO -- no order, no P(trade), no PnL row. The old behaviour pivoted that
# capital into the most negatively correlated inverse ETF; those ETFs have
# daily-reset decay and buying them on "lukewarm" news is structurally negative
# after costs (quantified by the Wave 2 replay).
#
# The correlation machinery below is kept ONLY for a validated macro-breakdown
# overlay: inverse exposure requires this explicit flag AND a fresh confirmed
# RISK_OFF macro state (SPEC-W2-03) AND negative correlation AND a passing
# all-in net-edge hurdle. Default False => the overlay is unreachable.
MACRO_HEDGE_OVERLAY_ENABLED: bool = _env_flag_strict(
    "FINANCEBOT_MACRO_HEDGE_OVERLAY_ENABLED",
    False,
    aliases=("MACRO_HEDGE_OVERLAY_ENABLED",),
)

# Candidate inverse instruments for the overlay ONLY. This is NOT a default
# hedge menu: nothing here is bought without the overlay guard above.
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
# SPEC-W2-02: the legacy 1-hour CRYPTO spot loop that consumed this cadence is
# retired (see CRYPTO_SPOT_EXECUTION_ENABLED). The constant is kept because
# equity/dual-engine features and the legacy contract tests still use it.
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

# SPEC-W2-05 I1 grace window: minimum age before broker open-book
# reconciliation may retire a pending buy / pending reduction absent from
# broker.list_open_orders(). Protects in-flight / ambiguous submissions
# against venue indexing lag.
PENDING_ORDER_OPEN_BOOK_GRACE_SECONDS: int = 120

# --- SGOV settled-cash treasury sweep (FBOT-03(e) / SPEC-W2-05) -------------
# Genuinely IDLE settled cash (everything above the operating buffer, open-order
# reserve and pending-fee reserve) is swept into a short-term T-bill ETF during
# equity market hours and sold back only when settled cash falls below the
# buffer. "Carry != alpha" (Wave 2 invariant 4): every dollar of SGOV dividend /
# interest / realized sweep PnL is reported on its own ledger line and excluded
# from trading expectancy and promotion evidence (src/accounting.py).
#
# The sweep is a treasury operation, never a strategy entry: it is whole-share
# only, hard-capped as a fraction of equity, never touches margin/unsettled
# proceeds, and every order is a LIMIT order priced with the shared
# ``SPEC-W2-04`` cost model (``src/edge.py``).
SWEEP_SYMBOL: str = "SGOV"

# Operator escape hatch, parsed strictly (only true/false/1/0/empty accepted;
# a typo raises at startup instead of silently disarming the sweep). Default:
# ENABLED, as required by SPEC-W2-05.
SWEEP_ENABLED: bool = _env_flag_strict(
    "FINANCEBOT_SWEEP_ENABLED",
    True,
    aliases=("SWEEP_ENABLED",),
)

# Cash that must ALWAYS remain in the operating account: the larger of an
# absolute floor and a percentage of equity.
SWEEP_MIN_CASH_BUFFER_ABS: float = 100.0
SWEEP_MIN_CASH_BUFFER_PCT: float = 0.05

# Hard cap on the SGOV position as a fraction of equity. A sweep may never push
# treasury holdings above this, no matter how much idle cash is on hand.
SWEEP_MAX_ALLOCATION_PCT: float = 0.80

# Minimum order notional (USD) for either direction (~1 share of SGOV). Below
# this the round trip is pure churn and the plan returns ``hold``.
SWEEP_MIN_NOTIONAL: float = 100.0

# NOTE (SPEC-W2-05): there is deliberately NO ``SWEEP_EXPECTED_RETURN`` /
# ``SWEEP_HORIZON_DAYS`` knob. A treasury rotation is not an alpha signal: it
# claims no 1-day ``expected_return`` and therefore never enters
# ``evaluate_net_edge``. Its order prices/costs come from the shared SPEC-W2-04
# cost model (``src/edge.py::shape_limit_prices_and_costs``) and its size comes
# from the SPEC-W2-05 formulas. Carry is measured from the ledger
# (``src/accounting.py``), never configured as a policy number.

# US equity settlement lag: sell proceeds become spendable on the next trading
# day (T+1, SEC amendment effective 2024-05-28). ``src/accounting.py`` uses the
# XNYS session calendar, never naive weekday arithmetic.
SWEEP_SETTLEMENT_LAG_DAYS: int = 1

# Turnover dampener for the dual executor on cash accounts: exposure-INCREASING
# orders are scaled down and rate-limited per symbol so intraday rebalancing
# cannot churn unsettled funds. Reductions/exits are NEVER dampened.
CASH_ACCOUNT_TURNOVER_DAMPING: bool = _env_flag("FINANCEBOT_CASH_ACCOUNT_DAMPING", True)
FORCE_CASH_ACCOUNT_TURNOVER_DAMPING: bool = _env_flag(
    "FINANCEBOT_FORCE_CASH_ACCOUNT_DAMPING", False
)

# Fraction of the desired increase traded per pass while damping is active.
TURNOVER_DAMPING_FACTOR: float = 0.25

# Minimum seconds between two exposure-INCREASING trades in the same symbol.
SYMBOL_RETRADE_COOLDOWN_SECONDS: float = 900.0

# --- Cost-aware execution (dual engine entries) -----------------------------
# A buy-increase is only worth the trip when its modeled expected return
# clears BOTH a hard floor and the estimated round-trip cost. Reductions and
# exits are never gated -- de-risking is always free.
#
# SPEC-W7-01 item 7: the hard floor is charged ONCE PER ROUND TRIP (not per
# day). Multi-day horizons instead pay the opportunity carry of tying capital
# up for that long (~3.8%/yr == 1.5 bps/day), floored by the one-off minimum:
#
#     required_edge_bps = all_in_rt_cost_bps
#                       + max(MIN_TRADE_EDGE_BPS, OPPORTUNITY_CARRY_BPS_DAY * days)
#
# The old ``MIN_TRADE_EDGE_BPS * horizon_days`` made a 10-day trade demand
# 100 bps of edge while the same capital could be redeployed many times; it
# also charged the fixed hurdle on every day instead of once.
MIN_TRADE_EDGE_BPS: float = 15.0
OPPORTUNITY_CARRY_BPS_DAY: float = 1.5
ESTIMATED_ROUND_TRIP_COST_BPS: float = 20.0

# SPEC-W2-04 / FBOT-03(d) -- ALL-IN NET-EDGE HURDLE.
# The hurdle is no longer the static 20 bps guess above: every entry decision
# rebuilds it from the live quote + per-symbol cost model in ``src/edge.py``
# (spread + commission + slippage + venue fee + safety margin). The two legacy
# constants above are KEPT: the per-day floor still scales the required edge
# and ``ESTIMATED_ROUND_TRIP_COST_BPS`` remains the compatibility floor for the
# executor's hurdle (so a deployment that deliberately prices cost higher than
# the live quote says cannot be under-cut by a tight book).

# Extra cushion every entry must clear on top of measured costs. This is not a
# modeled fee: it absorbs the model's own error in ``expected_return``.
TRADE_SAFETY_MARGIN_BPS: float = 5.0

# Limit-order shaping: a passive entry is posted this far INSIDE the mid
# (never crossing), a marketable one is priced at most this far past the mid but
# never through the far touch (see ``src/edge.py``).
PASSIVE_OFFSET_BPS: float = 2.0

# Above this quoted spread an aggressive (crossing) limit is pointless: the
# order is posted passively instead. Note this is NOT the hard spread veto --
# that is ``MAX_SPREAD_BPS`` below.
MARKETABLE_MAX_SPREAD_BPS: float = 10.0

# An order may never be more than this fraction of the bar's volume. A model
# can ask for any size; the market can only absorb a slice of it.
MAX_PARTICIPATION_PCT: float = 0.02

# Timing urgency at/above which an entry crosses the spread (marketable limit)
# instead of resting passively. Below it the order is posted inside the mid.
URGENCY_MARKETABLE_THRESHOLD: float = 0.65

# One-way slippage model: never zero (a zero-cost fill is a fantasy), and it
# grows with volatility (ATR in bps) at ``k_atr``. The round trip pays twice.
SLIPPAGE_MIN_BPS: float = 2.0
SLIPPAGE_ATR_COEFF: float = 0.10

# --- SINGLE SOURCE OF TRUTH: venue / commission / AI cost constants ---------
# SPEC-W2-07 (cost honesty). Every cost number the live hurdle (``src/edge.py``)
# and the offline replay (``src/replay.py::CostModel``) use comes from here. No
# script may hardcode its own round-trip assumption (e.g. "30 bps" or "50 bps"):
# the Wave 2 ablation multiplies costs per venue, and a duplicated number in a
# research script silently invalidates the comparison.
#
# ``*_bps`` values are basis points of the fill notional and are PER SIDE unless
# the name says otherwise. ``DEFAULT_SPREAD_BPS`` is the FULL quoted spread paid
# across a round trip (half per side).
EQUITY_COMMISSION_BPS: float = 0.0  # Alpaca equities: commission-free
CRYPTO_COMMISSION_BPS: float = 15.0  # Alpaca crypto: per-side taker fee
DEFAULT_SPREAD_BPS: float = 4.0  # declared spread when a venue reports none
DEFAULT_VENUE_FEE_BPS: float = 0.0  # per-side venue/regulatory fee
AI_COST_PER_DECISION_USD: float = 0.0  # $ per strategist/LLM decision (not per fill)

# --- Ablation evidence gate (FBOT-07 / SPEC-W2-08, SPEC-W2-09) --------------
# A paired-ablation report may only claim significance once each compared
# variant has at least this many round-trip trades. Below the floor the report
# records ``sufficient_evidence=false`` and the deploy gate stays closed.
MIN_TRADES_FOR_CLAIM: int = 100

# Block bootstrap defaults for the per-variant net-expectancy CI and the
# paired V1-V0 / V2-V1 comparisons. Both are seeded, so a report is exactly
# reproducible from its recorded ``seed``.
ABLATION_BOOTSTRAP_RESAMPLES: int = 10_000
ABLATION_BOOTSTRAP_BLOCK_DAYS: int = 5

# Generated ablation evidence (gitignored; never a source artifact).
ABLATION_ARTIFACTS_DIR: str = "artifacts/ablation"

if MIN_TRADES_FOR_CLAIM < 1:
    raise ValueError("MIN_TRADES_FOR_CLAIM must be >= 1.")
if ABLATION_BOOTSTRAP_RESAMPLES < 1:
    raise ValueError("ABLATION_BOOTSTRAP_RESAMPLES must be >= 1.")
if ABLATION_BOOTSTRAP_BLOCK_DAYS < 1:
    raise ValueError("ABLATION_BOOTSTRAP_BLOCK_DAYS must be >= 1.")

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

# Optional cross-process quote snapshot (SPEC-W7-01 item 8): the venues service
# writes the latest live quotes here so the equity engine can read a coalesced
# snapshot instead of hammering the venue for every symbol. Written atomically
# under an exclusive lock, exactly like the PIT record file.
LIVE_MARKET_SNAPSHOT_PATH: str = "models/live_market_snapshot.json"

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
    # 10-year TIPS real yield. This is the real-rate leg of the rate guard
    # (FBOT-03(c), SPEC-W2-03): nominal yields can rise with inflation while
    # the real cost of money is unchanged, and duration ETFs sell off on the
    # REAL yield, not the nominal one.
    "DFII10": ("US10Y_REAL", "real_yield", 1.0),
    # ICE BofA US High Yield Index Option-Adjusted Spread, in PERCENT (e.g.
    # 4.50 means 450 bps). src/rate_guard.py applies the *100 -> bps conversion
    # exactly once; the raw store value stays in FRED's native percent units.
    "BAMLH0A0HYM2": ("HY_OAS", "spread_pct", 1.0),
    # Monthly CPI level (released mid-following-month -> ~21 days).
    "CPIAUCSL": ("CPI", "index", 21.0),
    # Monthly effective fed funds rate (published early next month).
    "FEDFUNDS": ("FEDFUNDS", "rate", 14.0),
}

# --- Macro rate/credit guard (FBOT-03(c) / SPEC-W2-03) ---------------------
# Duration and credit ETFs are only traded when the macro rate regime is not
# hostile to them. The evidence basis is the historical bond-ETF loss cluster
# recorded in Vision.md; this gate makes unconditional duration exposure
# impossible instead of relying on the strategist's momentum signal.
#
# The gate fails CLOSED: missing/stale DGS10, DGS2, DFII10 or BAMLH0A0HYM2 (or
# too little history for a 20-observation change) blocks every guarded symbol.
RATE_GUARD_SYMBOLS: tuple[str, ...] = ("TLT", "IEF", "LQD", "HYG")

# Env-gated escape hatch for research/ablation (FINANCEBOT_RATE_GUARD_ENABLED).
# Parsed strictly: only true/false/1/0/empty are accepted; a typo raises at
# startup instead of silently disarming a risk gate. Default: ENABLED.
RATE_GUARD_ENABLED: bool = _env_flag_strict(
    "FINANCEBOT_RATE_GUARD_ENABLED",
    True,
    aliases=("RATE_GUARD_ENABLED",),
)

# A guarded series must have been knowable within this window of the decision
# timestamp. 72h tolerates a normal weekend while still refusing a genuinely
# frozen feed (the guard is not allowed to guess from week-old macro data).
RATE_GUARD_MAX_SERIES_AGE_HOURS: float = 72.0

# Change lookback: 20 prior OBSERVATIONS (one per trading day in the daily
# FRED series). 21 observations are therefore required to compute a change.
RATE_GUARD_LOOKBACK_TRADING_DAYS: int = 20

# Credit-stress thresholds (HY OAS): +50 bps over the lookback OR a 600 bps
# absolute level. Both are inclusive (>=).
RATE_GUARD_HY_OAS_CHANGE_BPS: float = 50.0
RATE_GUARD_HY_OAS_LEVEL_BPS: float = 600.0

# Real-yield / curve-shape thresholds (inclusive; first matching regime wins).
RATE_GUARD_REAL_YIELD_CHANGE_BPS: float = 25.0
RATE_GUARD_STEEPENER_SLOPE_BPS: float = 25.0
RATE_GUARD_STEEPENER_REAL_YIELD_CHANGE_BPS: float = 10.0
RATE_GUARD_FLATTENER_SLOPE_BPS: float = -25.0
RATE_GUARD_FLATTENER_REAL_YIELD_CHANGE_BPS: float = -10.0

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
# Incremental account-activity sync cadence (SPEC-W7-07c T2.2): how often the
# dual engine re-reads settled broker activity into the scoped ledger before
# the SGOV sweep may spend it. Overridable via
# ``FINANCEBOT_ACCOUNT_SYNC_INTERVAL_SECONDS`` when finite and > 0.
_account_sync_interval_raw: float = _env_float(
    "FINANCEBOT_ACCOUNT_SYNC_INTERVAL_SECONDS", 900.0
)
ACCOUNT_SYNC_INTERVAL_SECONDS: float = (
    _account_sync_interval_raw
    if math.isfinite(_account_sync_interval_raw) and _account_sync_interval_raw > 0
    else 900.0
)
del _account_sync_interval_raw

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
