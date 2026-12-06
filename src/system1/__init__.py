"""Native System 1 tactical rubric (Wave 5 / FBOT-06)."""

from src.system1.client import (
    BANNED_MODELS,
    SYSTEMONE_ALLOWED_ENDPOINTS,
    SYSTEMONE_ALLOWED_MODEL_PREFIX,
    SYSTEMONE_DEFAULT_MODEL,
    SYSTEMONE_ENDPOINT,
    SYSTEMONE_PROTOCOL_VERSION,
    SystemOneClient,
    SystemOneError,
    SystemOneRateLimitError,
    SystemOneRequest,
    SystemOneResponse,
    SystemOneSchemaError,
    SystemOneUnavailableError,
    compute_idempotency_key,
    resolve_openrouter_api_key,
    validate_system1_model,
)
from src.system1.kill_switch import (
    SCHEMA_ERROR_TRIP_THRESHOLD,
    KillSwitchStatus,
    SystemOneKillSwitch,
)
from src.system1.ledger import (
    SYSTEM1_DAILY_LIMIT_USD,
    SYSTEM1_HALT_REFUSAL_THRESHOLD,
    SYSTEM1_LEDGER_SCHEMA_VERSION,
    SYSTEM1_PRICE_IN_PER_M_USD,
    SYSTEM1_PRICE_OUT_PER_M_USD,
    SYSTEM1_RESERVATION_SAFETY_MULTIPLIER,
    SystemOneBudgetExceededError,
    SystemOneBudgetLedger,
    SystemOneDayTotals,
    SystemOneLedgerError,
    SystemOneMode,
    SystemOneReservation,
    SystemOneUsage,
)

__all__ = [
    "SYSTEMONE_PROTOCOL_VERSION", "SYSTEMONE_ENDPOINT", "SYSTEMONE_ALLOWED_ENDPOINTS",
    "SYSTEMONE_DEFAULT_MODEL", "SYSTEMONE_ALLOWED_MODEL_PREFIX", "BANNED_MODELS",
    "SystemOneError", "SystemOneSchemaError", "SystemOneUnavailableError",
    "SystemOneRateLimitError", "SystemOneRequest", "SystemOneResponse",
    "resolve_openrouter_api_key", "compute_idempotency_key", "validate_system1_model",
    "SystemOneClient", "SCHEMA_ERROR_TRIP_THRESHOLD", "KillSwitchStatus",
    "SystemOneKillSwitch", "SYSTEM1_LEDGER_SCHEMA_VERSION", "SYSTEM1_DAILY_LIMIT_USD",
    "SYSTEM1_RESERVATION_SAFETY_MULTIPLIER", "SYSTEM1_HALT_REFUSAL_THRESHOLD",
    "SYSTEM1_PRICE_IN_PER_M_USD", "SYSTEM1_PRICE_OUT_PER_M_USD",
    "SystemOneLedgerError", "SystemOneBudgetExceededError", "SystemOneMode",
    "SystemOneUsage", "SystemOneReservation", "SystemOneDayTotals",
    "SystemOneBudgetLedger",
]
