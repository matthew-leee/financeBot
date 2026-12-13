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

MAX_POSITION_SIZE: float = 5.00

DAILY_LOSS_LIMIT: float = -10.00

MAX_OPEN_POSITIONS: int = 3

API_CALL_DELAY_SECONDS: float = 1.0

LOOP_INTERVAL_SECONDS: float = float(os.environ.get("FINANCEBOT_LOOP_INTERVAL_SECONDS", "60.0"))
if LOOP_INTERVAL_SECONDS < 5.0:
    raise ValueError("LOOP_INTERVAL_SECONDS must be >= 5 (API citizenship).")

EQUITY_SYMBOLS: list[str] = ["AAPL", "MSFT"]
CRYPTO_SYMBOLS: list[str] = ["BTC/USD", "ETH/USD"]

CRYPTO_SPOT_EXECUTION_ENABLED: bool = _env_flag_strict(
    "FINANCEBOT_CRYPTO_SPOT_ENABLED", False
)

LEGACY_NEWS_ENABLED: bool = _env_flag_strict("FINANCEBOT_LEGACY_NEWS_ENABLED", False)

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

ACTIVE_UNIVERSE_PATH: str = "active_universe.json"

UNIVERSE_MAX_AGE_HOURS: float = 96.0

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

_BUY_THRESHOLD_DEFAULT = 0.58
_SELL_THRESHOLD_DEFAULT = 0.42

BUY_THRESHOLD: float = float(os.environ.get("FINANCEBOT_BUY_THRESHOLD", _BUY_THRESHOLD_DEFAULT))
SELL_THRESHOLD: float = float(os.environ.get("FINANCEBOT_SELL_THRESHOLD", _SELL_THRESHOLD_DEFAULT))
if not (0.0 < SELL_THRESHOLD < BUY_THRESHOLD < 1.0):
    raise ValueError(
        "Thresholds must satisfy 0 < SELL < BUY < 1 "
        f"(got sell={SELL_THRESHOLD}, buy={BUY_THRESHOLD})."
    )

MODEL_PATH: str = "models/model.json"
FEATURE_META_PATH: str = "models/feature_meta.json"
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

SENTIMENT_MIN_SCORE: float = validate_sentiment_min_score(
    _env_float_strict("FINANCEBOT_SENTIMENT_MIN_SCORE", 5.0)
)

SENTIMENT_MISSING_IS_PASS: bool = _env_flag("FINANCEBOT_SENTIMENT_MISSING_IS_PASS", True)

LLM_BASE_URL: str = os.environ.get(
    "FINANCEBOT_LLM_BASE_URL", "https://openrouter.ai/api/v1"
).rstrip("/")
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
LLM_MAX_TOKENS: int = int(os.environ.get("FINANCEBOT_LLM_MAX_TOKENS", "8000"))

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

UNIVERSE_CURATOR_TARGET_SIZE: int = parse_max_live_universe_size(
    os.environ.get("FINANCEBOT_CURATOR_TARGET_SIZE", "120")
)
CURATOR_LIQUIDITY_FLOOR_USD: float = float(
    os.environ.get("FINANCEBOT_CURATOR_LIQUIDITY_FLOOR_USD", "5000000")
)
CURATOR_MAX_PER_SECTOR: int = int(os.environ.get("FINANCEBOT_CURATOR_MAX_PER_SECTOR", "25"))
CURATOR_NEWS_LOOKBACK_DAYS: int = 7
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

STALE_EXIT_DAYS: int = int(os.environ.get("FINANCEBOT_STALE_EXIT_DAYS", "7"))
STALE_EXIT_DEADZONE_LOW: float = float(os.environ.get("FINANCEBOT_STALE_EXIT_LOW", "0.45"))
STALE_EXIT_DEADZONE_HIGH: float = float(os.environ.get("FINANCEBOT_STALE_EXIT_HIGH", "0.55"))
STRATEGIST_VERDICTS_PATH: str = "models/strategist_verdicts.json"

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
RESIZE_BAND: float = 0.25                  # act only when off by >25% of target
RESIZE_COOLDOWN_SECONDS: float = float(os.environ.get("FINANCEBOT_RESIZE_COOLDOWN_SECONDS", "3600"))
RESIZE_MIN_NOTIONAL: float = 50.0          # never trade dust
RESIZE_STATE_PATH: str = "models/resize_state.json"
SIZING_LOG_PATH: str = "models/sizing_log.csv"

STRATEGIST_REENTRY_NEGOTIATION: bool = _env_flag(
    "FINANCEBOT_STRATEGIST_REENTRY_NEGOTIATION", True
)

SLOTS_FOLLOW_UNIVERSE: bool = _env_flag("FINANCEBOT_SLOTS_FOLLOW_UNIVERSE", True)

SENTIMENT_LLM_MAX_ATTEMPTS: int = int(os.environ.get("FINANCEBOT_SENTIMENT_LLM_MAX_ATTEMPTS", "3"))

HEDGE_PAIRS_PATH: str = "models/hedge_pairs.json"

PAIR_TRANSITION_DAMPENER_DAYS: int = 1

MACRO_HEDGE_OVERLAY_ENABLED: bool = _env_flag_strict(
    "FINANCEBOT_MACRO_HEDGE_OVERLAY_ENABLED",
    False,
    aliases=("MACRO_HEDGE_OVERLAY_ENABLED",),
)

INVERSE_SAFE_LIST: list[str] = ["SH", "PSQ", "BITI", "SARK", "SETH", "RWM", "DOG"]

HEDGE_CORR_LOOKBACK_DAYS: int = 30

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

BAR_TIMEFRAME: str = "1Hour"

TRAIN_LOOKBACK_DAYS: int = 720

PAPER: bool = _env_flag("FINANCEBOT_PAPER", _env_flag("ALPACA_PAPER", True))

ENGINE: str = _env_choice("FINANCEBOT_ENGINE", "dual", ("dual",))

CORE_UNIVERSE: tuple[str, ...] = tuple(EQUITY_SYMBOLS + CRYPTO_SYMBOLS)
DEFAULT_CORE_UNIVERSE: tuple[str, ...] = tuple(EQUITY_SYMBOLS + CRYPTO_SYMBOLS)
HEDGE_UNIVERSE: tuple[str, ...] = tuple(INVERSE_SAFE_LIST)

FEATURE_STORE_PATH: str = "data/feature_store"
MODEL_REGISTRY_DIR: str = "models/registry"
ALLOCATION_MATRIX_PATH: str = "models/allocation_matrix.json"
ORDERS_LOG_PATH: str = "orders_log.csv"
FILLS_LOG_PATH: str = "fills_log.csv"
PORTFOLIO_STATE_PATH: str = "models/portfolio_state.json"
RISK_STATE_PATH: str = "models/risk_state.json"

ALLOCATION_STALE_SECONDS: int = 26 * 3600
INTRADAY_LOOKBACK_MINUTES: int = 120
NEWS_TAU_DAYS: float = 7.0

COVARIANCE_HALFLIFE_DAYS: int = 63
COVARIANCE_SHRINKAGE: float = 0.20
COVARIANCE_EIGEN_FLOOR: float = 1e-8
MIN_HEDGE_EFFECTIVENESS: float = 0.15
HEDGE_DECAY_PENALTY_BPS: float = 15.0

MAX_GROSS_EXPOSURE: float = 1.00
MAX_NET_EXPOSURE: float = 0.60
MAX_SYMBOL_WEIGHT: float = 0.15
MAX_HEDGE_WEIGHT: float = 0.25
VOLATILITY_TARGET_ANNUAL: float = 0.12

RISK_AVERSION: float = 8.0
TURNOVER_PENALTY_BPS: float = 10.0

USE_MAX_SHARPE_CORE: bool = True

MINIMUM_TRADE_WEIGHT: float = 1e-4

ENFORCE_SETTLED_CASH_GATE: bool = _env_flag("FINANCEBOT_ENFORCE_SETTLED_CASH_GATE", True)

SETTLED_CASH_EPSILON: float = 0.01

PENDING_BUY_MAX_AGE_SECONDS: int = 24 * 3600

PENDING_ORDER_OPEN_BOOK_GRACE_SECONDS: int = 120

SWEEP_SYMBOL: str = "SGOV"

SWEEP_ENABLED: bool = _env_flag_strict(
    "FINANCEBOT_SWEEP_ENABLED",
    True,
    aliases=("SWEEP_ENABLED",),
)

APEX_STRATEGY_ENABLED: bool = _env_flag_strict(
    "FINANCEBOT_APEX_STRATEGY_ENABLED",
    True,
    aliases=("APEX_STRATEGY_ENABLED",),
)

SWEEP_MIN_CASH_BUFFER_ABS: float = 100.0
SWEEP_MIN_CASH_BUFFER_PCT: float = 0.05

SWEEP_MAX_ALLOCATION_PCT: float = 0.80

SWEEP_MIN_NOTIONAL: float = 100.0

SWEEP_SETTLEMENT_LAG_DAYS: int = 1

CASH_ACCOUNT_TURNOVER_DAMPING: bool = _env_flag("FINANCEBOT_CASH_ACCOUNT_DAMPING", True)
FORCE_CASH_ACCOUNT_TURNOVER_DAMPING: bool = _env_flag(
    "FINANCEBOT_FORCE_CASH_ACCOUNT_DAMPING", False
)

TURNOVER_DAMPING_FACTOR: float = 0.25

SYMBOL_RETRADE_COOLDOWN_SECONDS: float = 900.0

MIN_TRADE_EDGE_BPS: float = 15.0
OPPORTUNITY_CARRY_BPS_DAY: float = 1.5
ESTIMATED_ROUND_TRIP_COST_BPS: float = 20.0

TRADE_SAFETY_MARGIN_BPS: float = 5.0

PASSIVE_OFFSET_BPS: float = 2.0

MARKETABLE_MAX_SPREAD_BPS: float = 10.0

MAX_PARTICIPATION_PCT: float = 0.02

URGENCY_MARKETABLE_THRESHOLD: float = 0.65

SLIPPAGE_MIN_BPS: float = 2.0
SLIPPAGE_ATR_COEFF: float = 0.10

EQUITY_COMMISSION_BPS: float = 0.0  # Alpaca equities: commission-free
CRYPTO_COMMISSION_BPS: float = 15.0  # Alpaca crypto: per-side taker fee
DEFAULT_SPREAD_BPS: float = 4.0  # declared spread when a venue reports none
DEFAULT_VENUE_FEE_BPS: float = 0.0  # per-side venue/regulatory fee
AI_COST_PER_DECISION_USD: float = 0.0  # $ per strategist/LLM decision (not per fill)

MIN_TRADES_FOR_CLAIM: int = 100

ABLATION_BOOTSTRAP_RESAMPLES: int = 10_000
ABLATION_BOOTSTRAP_BLOCK_DAYS: int = 5

ABLATION_ARTIFACTS_DIR: str = "artifacts/ablation"

if MIN_TRADES_FOR_CLAIM < 1:
    raise ValueError("MIN_TRADES_FOR_CLAIM must be >= 1.")
if ABLATION_BOOTSTRAP_RESAMPLES < 1:
    raise ValueError("ABLATION_BOOTSTRAP_RESAMPLES must be >= 1.")
if ABLATION_BOOTSTRAP_BLOCK_DAYS < 1:
    raise ValueError("ABLATION_BOOTSTRAP_BLOCK_DAYS must be >= 1.")

RISK_WARN_DRAWDOWN: float = -0.03
RISK_REDUCE_DRAWDOWN: float = -0.05
RISK_LIQUIDATE_DRAWDOWN: float = -0.08
RISK_KILL_DRAWDOWN: float = -0.12
RISK_COOLDOWN_SECONDS: int = 3600
MAX_RECONCILIATION_QTY_DIFF: float = 1e-3
MAX_SPREAD_BPS: float = 25.0
MAX_DATA_STALENESS_SECONDS: int = 900

PIT_RECORDS_FILENAME: str = "records.jsonl"
PIT_NEWS_FILENAME: str = "news.jsonl"

LIVE_MARKET_SNAPSHOT_PATH: str = "models/live_market_snapshot.json"

FRED_SERIES: dict[str, tuple[str, str, float]] = {
    "DGS3MO": ("US3M", "yield", 1.0),
    "DGS2": ("US2Y", "yield", 1.0),
    "DGS5": ("US5Y", "yield", 1.0),
    "DGS10": ("US10Y", "yield", 1.0),
    "DFII10": ("US10Y_REAL", "real_yield", 1.0),
    "BAMLH0A0HYM2": ("HY_OAS", "spread_pct", 1.0),
    "CPIAUCSL": ("CPI", "index", 21.0),
    "FEDFUNDS": ("FEDFUNDS", "rate", 14.0),
    # Sovereign Oracle Tier-0 Leading Macro & Liquidity Plumbing (all free St. Louis Fed)
    "T10YIE": ("US10Y_BREAKEVEN", "inflation_pct", 1.0),
    "T10Y2Y": ("US_2S10S", "slope_pct", 1.0),
    "DTWEXBGS": ("USD_BROAD", "index", 4.0),
    "VIXCLS": ("VIX", "index", 1.0),
    "DCOILWTICO": ("WTI_OIL", "usd_bbl", 3.0),
    "NFCI": ("NFCI", "index", 5.0),
    "ICSA": ("JOBLESS_CLAIMS", "count", 5.0),
    "WALCL": ("FED_BALANCE_SHEET", "usd_millions", 2.0),
    "WTREGEN": ("US_TGA", "usd_millions", 2.0),
    "RRPONTSYD": ("FED_RRP", "usd_billions", 1.0),
}

RATE_GUARD_SYMBOLS: tuple[str, ...] = ("TLT", "IEF", "LQD", "HYG")

RATE_GUARD_ENABLED: bool = _env_flag_strict(
    "FINANCEBOT_RATE_GUARD_ENABLED",
    True,
    aliases=("RATE_GUARD_ENABLED",),
)

RATE_GUARD_MAX_SERIES_AGE_HOURS: float = 72.0

RATE_GUARD_LOOKBACK_TRADING_DAYS: int = 20

RATE_GUARD_HY_OAS_CHANGE_BPS: float = 50.0
RATE_GUARD_HY_OAS_LEVEL_BPS: float = 600.0

RATE_GUARD_REAL_YIELD_CHANGE_BPS: float = 25.0
RATE_GUARD_STEEPENER_SLOPE_BPS: float = 25.0
RATE_GUARD_STEEPENER_REAL_YIELD_CHANGE_BPS: float = 10.0
RATE_GUARD_FLATTENER_SLOPE_BPS: float = -25.0
RATE_GUARD_FLATTENER_REAL_YIELD_CHANGE_BPS: float = -10.0

FRED_API_KEY_ENV: str = "FRED_API_KEY"

BLS_SERIES: dict[str, tuple[str, str, float]] = {}

BLS_API_KEY_ENV: str = "BLS_API_KEY"

SEC_USER_AGENT_EMAIL_ENV: str = "SEC_CONTACT_EMAIL"
SEC_FILING_AVAILABLE_LAG_DAYS: float = 0.75

REGIME_CPI_YOY_SHOCK_LEVEL: float = 0.04
REGIME_CPI_YOY_RISE_3M: float = 0.002
REGIME_INVERTED_CURVE_SLOPE: float = 0.0

ALLOW_MODEL_FALLBACK: bool = _env_flag(
    "ALLOW_MODEL_FALLBACK", _env_flag("FINANCEBOT_ALLOW_MODEL_FALLBACK", False)
)

MIN_PRICE_COVERAGE: float = 0.90
MIN_FEATURE_COVERAGE: float = 0.90

STARTUP_MAX_DATA_STALENESS_SECONDS: int = MAX_DATA_STALENESS_SECONDS

INTRADAY_BAR_DURATION: str = "1h"
MAX_INTRADAY_LOOKBACK_BARS: int = 48

EQUITY_CURVE_PATH: str = "models/equity_curve.jsonl"
ROLLING_PNL_WINDOW_HOURS: int = 24
EQUITY_CURVE_MAX_SAMPLES: int = 288
ACCOUNT_LEDGER_PATH: str = "models/account_ledger.db"
BROKER_HEARTBEAT_PATH: str = "models/broker_truth_heartbeat.json"
_account_sync_interval_raw: float = _env_float(
    "FINANCEBOT_ACCOUNT_SYNC_INTERVAL_SECONDS", 600.0
)
ACCOUNT_SYNC_INTERVAL_SECONDS: float = (
    _account_sync_interval_raw
    if math.isfinite(_account_sync_interval_raw) and _account_sync_interval_raw > 0
    else 600.0
)
del _account_sync_interval_raw

BREAKER_QUARANTINE_SECONDS: int = 24 * 3600
BREAKER_QUARANTINE_MULTIPLIER: float = 2.0
BREAKER_QUARANTINE_MAX_SECONDS: int = 7 * 24 * 3600
BREAKER_TRIP_RESET_PATH: str = "models/breaker_clear.json"

BREAKER_STATE_PATH: str = "models/breaker_state.json"
