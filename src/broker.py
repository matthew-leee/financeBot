"""
Alpaca broker wrapper.

Two jobs, done paranoidly:
  1. Force global rate limiting -- every outbound call goes through _throttle()
     so no code path can burst past Alpaca's limits.
  2. Wrap EVERY API call in strict try/except so a network timeout, HTTP 429,
     or order rejection degrades gracefully instead of crashing the loop.

Secrets are read from Windows environment variables ONLY:
    APCA_API_KEY_ID
    APCA_API_SECRET_KEY

Legacy single-horizon methods (get_equity, get_open_positions, get_position_qty,
submit_market_order) are preserved verbatim in behavior. The remaining methods
complete the dual-horizon adapter contract consumed by PortfolioManager and the
TacticalExecutor (get_all_positions, get_cash, get_last_price, list_recent_fills,
submit_order_intent, list_open_orders, get_open_order_count,
cancel_all_open_orders) plus defensive health telemetry (get_api_error_rate,
is_available) fed to the RiskStateMachine.
"""

from __future__ import annotations

import math
import os
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import config

# Rolling window (number of most-recent API calls) used to estimate the live
# API error rate fed to the risk state machine. Small + bounded on purpose.
_API_ERROR_WINDOW: int = 20

# Account fields that expose cash still waiting to SETTLE (T+1 sale proceeds).
# Nothing else can turn a raw ``cash`` balance into a provably settled one.
_UNSETTLED_PROCEEDS_ATTRS: tuple[str, ...] = (
    "unsettled_proceeds",
    "unsettled_funds",
    "unsettled_cash",
    "cash_unsettled",
)
"""Every spelling of *unsettled sale proceeds* we accept from an account."""

#: Every alias a venue payload may use to TIMESTAMP its top-of-book quote.
#: ALL present aliases are evidence (SPEC-W2-05): reading only the first one let
#: a fresh ``timestamp`` launder an ancient ``quote_timestamp`` on the same book.
_QUOTE_TIMESTAMP_FIELD_NAMES: tuple[str, ...] = (
    "timestamp",
    "quote_timestamp",
    "quote_as_of",
    "quote_ts",
    "as_of",
    "ts",
)

#: Every alias a venue payload may use to STATE the age of its quote.
_QUOTE_AGE_FIELD_NAMES: tuple[str, ...] = ("quote_age_seconds", "age_seconds")


def _quote_field(payload: object, name: str) -> object:
    """One quote field from a dict OR attribute payload (dict keys win)."""
    if isinstance(payload, dict):
        return payload.get(name)
    return getattr(payload, name, None)


def _parse_aware_iso(value: object) -> "datetime | None":
    """Aware UTC timestamp, or None (unparseable AND naive are both refused).

    ``_parse_iso`` assumes UTC for a naive value, which would INVENT a timezone
    for a stamp that never stated one; a quote's age must never be guessed from
    a guess (SPEC-W2-05 I5), so a naive stamp is unprovable here.
    """
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return None
        return value.astimezone(timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)



def _finite_float(value: object) -> "float | None":
    """Best-effort finite float (NaN/inf/text/bool/None -> None)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _env_flag_true(name: str) -> bool:
    """Strict truthy env flag (1/true/yes/on); anything else is false."""
    raw = os.environ.get(name)
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _paper_live_ledger_path(base: str, *, paper: bool) -> str:
    """Scope a ledger base path to ``models/account_ledger.{paper|live}.db``.

    ``{mode}`` / ``{account}`` / ``{scope}`` placeholders are expanded through
    :func:`src.account_sync.namespaced_db_path` (the project's canonical
    scoping helper). For an un-placeholdered path -- the default
    ``models/account_ledger.db`` -- the mode is inserted before the suffix so
    the paper and live books can never share a file.
    """
    mode = "paper" if paper else "live"
    try:
        from src.account_sync import namespaced_db_path

        if any(token in base for token in ("{mode}", "{account}", "{scope}")):
            from src.accounting import AccountScope

            return namespaced_db_path(
                base, AccountScope(mode=mode, account_id=f"{mode}-default")
            )
    except Exception:  # noqa: BLE001 -- scoping must never crash the getter
        pass
    head, separator, tail = str(base).replace("\\", "/").rpartition("/")
    prefix = f"{head}/" if separator else ""
    if "." in tail:
        stem, _, suffix = tail.rpartition(".")
        return f"{prefix}{stem}.{mode}.{suffix}"
    return f"{prefix}{tail}.{mode}"


def _resolve_time_in_force(*, symbol: str, post_only: bool, tif: object):
    """Map our intent to an Alpaca ``TimeInForce`` member.

    Crypto trades 24/7, so a resting passive (post-only emulated) limit must be
    ``GTC`` or it would expire before the book returns. Equities use ``DAY``:
    Alpaca exposes no equity post-only flag, so a post-only equity intent rests
    as a DAY limit whose price is already inside the spread (see
    ``submit_order_intent``, which logs the emulation).
    """
    if "/" in str(symbol):
        return tif.GTC  # type: ignore[attr-defined]
    del post_only  # equity TIF does not change; kept for the explicit contract
    return tif.DAY  # type: ignore[attr-defined]


@dataclass(frozen=True)
class BrokerRiskSnapshot:
    """
    Immutable, single-pass snapshot of broker truth for the risk gate.

    The ``*_ok`` flags preserve the crucial distinction between a SUCCESSFUL
    fetch that happens to be empty (``positions == []`` with ``positions_ok is
    True``) and a FAILED fetch (``positions == []`` with ``positions_ok is
    False``). A failed snapshot must never be mistaken for a flat account.
    """

    equity: float | None
    positions: list = field(default_factory=list)
    open_orders: list = field(default_factory=list)
    equity_ok: bool = False
    positions_ok: bool = False
    open_orders_ok: bool = False
    fetched_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


def _parse_iso(value: object) -> "datetime | None":
    """Best-effort parse of an Alpaca ISO-8601 timestamp into aware UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        text = str(value).replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


class Broker:
    def __init__(self) -> None:
        # Fail fast + loud if secrets are not present. Never hard-code them.
        try:
            self._key = os.environ["APCA_API_KEY_ID"]
            self._secret = os.environ["APCA_API_SECRET_KEY"]
        except KeyError as exc:
            raise RuntimeError(
                f"Missing env var {exc}. Set APCA_API_KEY_ID and "
                "APCA_API_SECRET_KEY as Windows environment variables."
            ) from exc

        from alpaca.trading.client import TradingClient

        self._client = TradingClient(self._key, self._secret, paper=config.PAPER)
        self._last_call_ts = 0.0
        self._last_order_id: str | None = None
        self._last_client_order_id: str | None = None
        # The fill-truth accounting ledger (SPEC-W2-05 I2). ``None`` until the
        # treasury sweep asks for it; a caller/test may inject one directly.
        self.accounting_ledger: object | None = None
        # Whether the most recent ``list_open_orders()`` read actually
        # succeeded. An EMPTY list is only evidence of an empty book when this
        # is True: a failed read is an UNKNOWN commitment, never zero (the
        # treasury sweep holds instead of spending cash it cannot prove free).
        self._last_open_orders_ok: bool = True
        # Whether the most recent ``submit_order_intent()`` is AMBIGUOUS: the
        # venue call raised (a timeout AFTER the venue may have accepted the
        # order) so no id came back, yet an order may be LIVE. Returning ``None``
        # alone is indistinguishable from a clean local refusal, and the treasury
        # sweep reserves cash on that difference (SPEC-W2-05 I1/I4): it must not
        # read "timeout" as "nothing was sent".
        self._last_submit_ambiguous: bool = False
        # Defensive health telemetry (consumed by the risk state machine).
        self._call_log: deque[int] = deque(maxlen=_API_ERROR_WINDOW)  # 1=error 0=ok
        self._available: bool = True
        # Cached broker account id (SPEC-W7-07c T2.2); ``None`` = unknown.
        self._cached_account_id: str | None = None

    # -- rate limiting -------------------------------------------------------

    def _throttle(self) -> None:
        """Block until at least API_CALL_DELAY_SECONDS since the last call."""
        elapsed = time.time() - self._last_call_ts
        wait = config.API_CALL_DELAY_SECONDS - elapsed
        if wait > 0:
            time.sleep(wait)
        self._last_call_ts = time.time()

    # -- health telemetry ----------------------------------------------------

    def _note(self, ok: bool, *, health: bool) -> None:
        """Record a call outcome. `health` calls also flip availability."""
        self._call_log.append(0 if ok else 1)
        if health:
            self._available = ok

    def get_api_error_rate(self) -> float:
        """Fraction of recent API calls that failed (0.0..1.0)."""
        if not self._call_log:
            return 0.0
        return sum(self._call_log) / len(self._call_log)

    def is_available(self) -> bool:
        """True while recent broker-truth (account/positions) calls succeed."""
        return self._available

    def last_order_id(self) -> "str | None":
        """Broker id of the most recently accepted order, or None."""
        return self._last_order_id

    def last_client_order_id(self) -> "str | None":
        """Client id of the most recently accepted order, or None."""
        return self._last_client_order_id

    def last_submit_ambiguous(self) -> bool:
        """True when the last ``submit_order_intent`` may have left an order live.

        A raised venue call (timeout, connection reset) is NOT a refusal: the
        order may have been accepted with the acknowledgement lost. Callers that
        reserve cash against submitted orders must read ``True`` as "an order
        exists as far as we know" and keep the reservation.
        """
        return bool(getattr(self, "_last_submit_ambiguous", False))

    # -- account / positions -------------------------------------------------

    def get_account_id(self) -> str | None:
        """Broker account id, or ``None`` when it cannot be proven.

        Reads ``id`` / ``account_id`` / ``account_number`` from the
        read-only ``get_account()`` payload (object or mapping shape),
        caches a non-empty value on ``self._cached_account_id``, and never
        raises: an unavailable account endpoint yields ``None`` so ledger
        resolution falls back fail-closed instead of guessing.
        """
        cached = getattr(self, "_cached_account_id", None)
        if cached is not None and str(cached).strip() != "":
            return str(cached)
        client = getattr(self, "_client", None)
        if client is None:
            return None
        get_account = getattr(client, "get_account", None)
        if not callable(get_account):
            return None
        try:
            acct = get_account()
        except Exception:  # noqa: BLE001 -- unavailable id is unknown, not fatal
            return None
        candidate: object = None
        for name in ("id", "account_id", "account_number"):
            if isinstance(acct, dict):
                candidate = acct.get(name)
            else:
                candidate = getattr(acct, name, None)
            if candidate is not None and str(candidate).strip() != "":
                break
            candidate = None
        if candidate is None:
            return None
        value = str(candidate).strip()
        if not value:
            return None
        self._cached_account_id = value
        return value

    def get_equity(self) -> "float | None":
        """Current account equity, or None on failure."""
        self._throttle()
        try:
            acct = self._client.get_account()
            self._note(True, health=True)
            return float(acct.equity)
        except Exception as exc:  # noqa: BLE001
            self._note(False, health=True)
            print(f"[broker] get_equity failed: {exc}")
            return None

    def get_cash(self) -> "float | None":
        """Current account cash balance, or None on failure."""
        self._throttle()
        try:
            acct = self._client.get_account()
            self._note(True, health=True)
            return float(acct.cash)
        except Exception as exc:  # noqa: BLE001
            self._note(False, health=True)
            print(f"[broker] get_cash failed: {exc}")
            return None

    def _ledger_unsettled_proceeds(self) -> "float | None":
        """Unsettled cash-account sale proceeds from the fill-truth ledger.

        ``None`` means the ledger is unavailable/unreadable and therefore
        cannot prove a settlement figure. A real ledger with no unsettled
        cash-account sales returns ``0.0`` -- that IS the proof the paper/
        margin relaxation needs.
        """
        try:
            ledger = self.get_accounting_ledger()
        except Exception:  # noqa: BLE001 -- unavailable ledger is not "zero"
            return None
        try:
            value = ledger.unsettled_proceeds()  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 -- unprovable -> None
            print(f"[broker] ledger unsettled_proceeds failed: {exc}")
            return None
        number = _finite_float(value)
        if number is None or number < 0.0:
            return None
        return number

    def _account_settlement_kind(self, acct: object) -> "bool | None":
        """True=cash, False=margin, None=payload does not say."""
        account_type = str(getattr(acct, "account_type", "") or "").strip().lower()
        if account_type in ("cash", "margin"):
            return account_type == "cash"
        shorting = getattr(acct, "shorting_enabled", None)
        if shorting is None:
            return None
        return not bool(shorting)

    def get_withdrawable_cash(self) -> "float | None":
        """
        Provably SETTLED/spendable cash, or None when it cannot be proven.

        Live CASH accounts keep the strict SPEC-W2-05 I2 contract:

          1. ``cash_withdrawable`` -- explicit withdrawable balance. When the
             payload ALSO reports ``cash`` and any unsettled-proceeds field, the
             result is CAPPED at ``max(0, cash - unsettled_total)``.
          2. ``cash`` MINUS the account's unsettled proceeds -- accepted only
             when the payload (or the fill-truth ledger) proves them; a raw
             ``cash`` balance is NOT assumed settled, because on a T+1 cash
             account it can include sale proceeds that are not spendable yet.

        Alpaca PAPER / MARGIN accounts have no real T+1 hold on sale proceeds,
        so an absent ``cash_withdrawable`` is not a reason to deadlock every
        buy forever (SPEC-W7-01 item 1). On a *provably* paper/margin payload
        the answer is ``max(0, cash - unsettled_from_ledger)``, falling back to
        ``non_marginable_buying_power`` when ``cash`` is unreadable. A ledger
        with zero unsettled cash-account sales contributes ``0.0``. ``None``
        is returned only when ``cash`` AND ``non_marginable_buying_power`` are
        both absent/unreadable.

        An unidentifiable payload (no ``account_type`` / ``shorting_enabled``
        / account number, no usable ledger) is treated as the stricter live
        cash case: guessing "it must be paper" is exactly how a live T+1 hold
        gets spent early.
        """
        self._throttle()
        try:
            acct = self._client.get_account()
            self._note(True, health=True)

            def _attribute(name: str):
                try:
                    return getattr(acct, name, None)
                except Exception:  # noqa: BLE001 -- odd payload -> unusable field
                    return None

            # Unsettled sale proceeds are read FIRST: a present-but-unusable
            # field (non-finite, negative) is unprovable settlement, never
            # silently zero. Buying power is NOT consulted here at all.
            unsettled_total = 0.0
            settlement_proven = False
            for attr in _UNSETTLED_PROCEEDS_ATTRS:
                raw = _attribute(attr)
                if raw is None:
                    continue
                unsettled = _finite_float(raw)
                if unsettled is None or unsettled < 0.0:
                    print(
                        f"[broker] get_withdrawable_cash: {attr}={raw!r} is "
                        "invalid; settlement unproven."
                    )
                    return None
                unsettled_total += unsettled
                settlement_proven = True

            is_cash_account = self._account_settlement_kind(acct)
            identifiable = is_cash_account is not None or bool(
                str(getattr(acct, "account_number", "") or "").strip()
            )
            paper_or_margin = is_cash_account is False or (
                bool(getattr(config, "PAPER", False)) and identifiable
            )

            withdrawable_raw = _attribute("cash_withdrawable")
            if withdrawable_raw is not None:
                value = _finite_float(withdrawable_raw)
                if value is None:
                    # A present-but-unusable settled field must never silently
                    # degrade into the unsettled raw balance below.
                    print(
                        "[broker] get_withdrawable_cash: cash_withdrawable="
                        f"{withdrawable_raw!r} is not a finite number; "
                        "settlement unproven."
                    )
                    return None
                # F5: ``cash_withdrawable`` can never exceed ``cash - unsettled``.
                cash = _finite_float(_attribute("cash"))
                if settlement_proven and cash is not None:
                    value = min(value, max(0.0, cash - unsettled_total))
                elif settlement_proven and unsettled_total > 0.0:
                    # No ``cash`` leg to cap against, but the payload DID report
                    # unsettled proceeds: subtracting them here keeps the T+1
                    # hold effective instead of returning a withdrawable figure
                    # that still contains proceeds the account cannot spend
                    # (F5 / SPEC-W2-05 I2). Never negative.
                    value = max(0.0, value - unsettled_total)
                return value

            cash = _finite_float(_attribute("cash"))
            non_marginable = _finite_float(_attribute("non_marginable_buying_power"))
            if paper_or_margin:
                # Paper/margin: no real T+1 subscription hold exists. Prefer
                # the ledger's proven unsettled figure, then a payload figure,
                # then 0.0 (a valid, provable "no cash-account sales" state).
                if settlement_proven:
                    unsettled_from_ledger = unsettled_total
                else:
                    ledger_unsettled = self._ledger_unsettled_proceeds()
                    unsettled_from_ledger = (
                        0.0 if ledger_unsettled is None else ledger_unsettled
                    )
                spendable = cash if cash is not None else non_marginable
                if spendable is None:
                    print(
                        "[broker] get_withdrawable_cash: paper/margin account "
                        "reports neither cash nor non_marginable_buying_power."
                    )
                    return None
                return max(0.0, spendable - unsettled_from_ledger)

            if cash is None:
                # Strict live cash account: buying power is NOT settlement
                # proof (F5), so an unreadable cash leg fails closed.
                print("[broker] get_withdrawable_cash: no usable cash attribute.")
                return None
            if not settlement_proven:
                print(
                    "[broker] get_withdrawable_cash: raw cash only and no "
                    "unsettled-proceeds field; settlement unproven -> None."
                )
                return None
            return max(0.0, cash - unsettled_total)
        except Exception as exc:  # noqa: BLE001
            self._note(False, health=True)
            print(f"[broker] get_withdrawable_cash failed: {exc}")
            return None

    def _resolve_accounting_ledger_path(self) -> str | None:
        """Resolve the ONE scoped ledger path for this process.

        Resolution order (SPEC-W7-07c T2.2, extending SPEC-W7-01):

          1. ``FINANCEBOT_ACCOUNT_LEDGER_PATH`` -- explicit operator override.
          2. ``config.ACCOUNTING_DB_PATH`` -- explicit test/deploy override.
          3. ``base = config.ACCOUNT_LEDGER_PATH`` (``None`` if unset).
          4. Account-scoped path via ``discover_scoped_ledger_path``: with a
             known account id the scoped
             ``account_ledger.{mode}-<account_id>.db`` is preferred when it
             exists or ``auto_init`` is enabled, so an empty unscoped
             ``account_ledger.{mode}.db`` can never shadow the real scoped
             ledger; with an unknown id an unambiguous single scoped file
             on disk wins.
          5. Mode-scoped fallback ``account_ledger.{mode}.db`` when it
             exists or ``auto_init`` is enabled (backward compatible).
          6. Legacy unscoped ``base`` when it already exists.
          7. Canonical target: scoped when the account id is known, else
             the mode-scoped fallback.
        """
        env_path = (os.environ.get("FINANCEBOT_ACCOUNT_LEDGER_PATH") or "").strip()
        if env_path:
            return env_path

        explicit = getattr(config, "ACCOUNTING_DB_PATH", None)
        if explicit:
            return str(explicit)

        base = getattr(config, "ACCOUNT_LEDGER_PATH", None)
        if not base:
            return None
        paper = bool(getattr(config, "PAPER", True))
        mode = "paper" if paper else "live"
        auto_init = _env_flag_true("FINANCEBOT_AUTO_INIT_LEDGER") and bool(
            getattr(config, "PAPER", False)
        )
        account_id = self.get_account_id()
        scoped: str | None = None
        if account_id:
            try:
                from src.account_sync import namespaced_db_path
                from src.accounting import AccountScope

                scoped = namespaced_db_path(
                    str(base), AccountScope(mode=mode, account_id=str(account_id))
                )
            except Exception:  # noqa: BLE001 -- scoping must never crash resolution
                scoped = None
            if scoped is not None and (os.path.exists(scoped) or auto_init):
                return scoped
        else:
            try:
                from src.account_sync import discover_scoped_ledger_path

                discovered = discover_scoped_ledger_path(str(base), paper=paper)
            except Exception:  # noqa: BLE001 -- discovery fails closed to fallback
                discovered = None
            if discovered:
                return discovered
        namespaced = _paper_live_ledger_path(str(base), paper=paper)
        if os.path.exists(namespaced) or auto_init:
            return namespaced
        if os.path.exists(str(base)):
            return str(base)
        return scoped if scoped is not None else namespaced

    def _auto_init_accounting_ledger(self, path: str) -> object:
        """Bootstrap an EMPTY ledger schema for a paper boot.

        ``FINANCEBOT_AUTO_INIT_LEDGER=true`` is an explicit paper-only operator
        request: without it a missing ledger deadlocks boot (the sweep can
        never prove settlement). The bootstrap records a zero opening balance
        and an explicit scope -- it never invents fills or PnL.
        """
        from decimal import Decimal

        from src.accounting import AccountScope, AccountingLedger

        account_id = self.get_account_id()
        scope_account = str(account_id) if account_id else "paper-auto-init"
        print(
            f"[broker] FINANCEBOT_AUTO_INIT_LEDGER: bootstrapping empty paper "
            f"ledger at {path!r} (zero opening cash, no fills)."
        )
        return AccountingLedger(
            path,
            AccountScope("paper", scope_account),
            Decimal("0"),
            datetime.now(timezone.utc),
            empty_start_confirmed=True,
        )

    def get_accounting_ledger(self) -> "object | None":
        """The fill-truth ``AccountingLedger``, or RAISE when it is unusable.

        The ledger is the ONLY broker-side source that can prove WHICH sale
        proceeds are still unsettled (T+1), which is what SPEC-W2-05 I2 needs
        before idle cash may be swept into ``SGOV``. It is opened lazily and
        cached per broker instance.

        A ``Broker`` ALWAYS has a ledger accessor, so "I could not open it" is
        NOT the same fact as "there is nothing to open": returning ``None``
        here let a caller-supplied balance bypass unsettled-proceeds exclusion
        entirely (the reviewer's ``BROKEN REAL GETTER`` probe). Any failure --
        no configured path, a missing/unreadable/corrupt database, an
        uninitialised schema -- therefore raises ``RuntimeError`` so the
        treasury sweep resolves it as ``settled_cash_unavailable`` and holds.

        A non-existent file is NEVER created silently; the only exception is
        the explicit paper-only ``FINANCEBOT_AUTO_INIT_LEDGER=true`` flag,
        which bootstraps an empty schema instead of deadlocking boot.
        """
        if self.accounting_ledger is not None:
            return self.accounting_ledger

        path = self._resolve_accounting_ledger_path()
        if not path:
            raise RuntimeError("accounting ledger unavailable")

        auto_init = _env_flag_true("FINANCEBOT_AUTO_INIT_LEDGER") and bool(
            getattr(config, "PAPER", False)
        )
        try:
            # Imported lazily: ``src.accounting`` imports ``src.treasury_sweep``,
            # so a module-level import here would add import cost (and a cycle
            # risk) to every broker user that never touches the ledger.
            from src.accounting import AccountingLedger

            if os.path.exists(path):
                ledger = AccountingLedger(path)
            elif auto_init:
                ledger = self._auto_init_accounting_ledger(path)
            else:
                raise RuntimeError("accounting ledger unavailable")
        except RuntimeError:
            raise
        except Exception as exc:  # noqa: BLE001 -- an unreadable ledger fails closed
            print(f"[broker] get_accounting_ledger unavailable at {path!r}: {exc}")
            raise RuntimeError("accounting ledger unavailable") from exc

        self.accounting_ledger = ledger
        return ledger

    def is_cash_account(self) -> "bool | None":
        """True/False when knowable, None when the payload does not say."""
        self._throttle()
        try:
            acct = self._client.get_account()
            self._note(True, health=True)
        except Exception as exc:  # noqa: BLE001
            self._note(False, health=True)
            print(f"[broker] is_cash_account failed: {exc}")
            return None

        account_type = str(getattr(acct, "account_type", "") or "").strip().lower()
        if account_type in ("cash", "margin"):
            return account_type == "cash"
        shorting = getattr(acct, "shorting_enabled", None)
        if shorting is None:
            return None
        return not bool(shorting)

    def is_fractionable(self, symbol: str) -> "bool | None":
        """
        Whether the asset supports fractional/notional orders.

        Cached per process (asset rules are effectively static intraday).
        Returns None when unknown -- callers keep their current behavior and
        may still see a broker-side rejection. This pre-check exists because
        several inverse ETFs reject fractional quantities outright
        (e.g. Alpaca 40310000 "asset is not fractionable").
        """
        key = str(symbol).upper()
        cached = getattr(self, "_fractional_cache", None)
        if cached is None:
            cached = {}
            self._fractional_cache = cached
        if key in cached:
            return cached[key]

        self._throttle()
        try:
            asset = self._client.get_asset(key.replace("/", ""))
            raw = getattr(asset, "fractionable", None)
            if raw is None:
                raw = getattr(asset, "fractional_enabled", None)
            result = bool(raw) if raw is not None else None
        except Exception as exc:  # noqa: BLE001 -- unknown stays unknown
            self._note(False, health=False)
            print(f"[broker] is_fractionable({symbol}) failed: {exc}")
            return None
        self._note(True, health=False)
        # Cache only definite answers; failures stay uncached so a transient
        # network error never poisons the whole day.
        cached[key] = result
        return result

    def get_open_positions(self) -> list:
        """List of open positions; empty list on failure."""
        self._throttle()
        try:
            positions = list(self._client.get_all_positions())
            self._note(True, health=True)
            return positions
        except Exception as exc:  # noqa: BLE001
            self._note(False, health=True)
            print(f"[broker] get_open_positions failed: {exc}")
            return []

    def get_all_positions(self) -> list:
        """Dual-engine alias for get_open_positions() (blueprint contract)."""
        return self.get_open_positions()

    def get_position_qty(self, symbol: str) -> float:
        """Signed quantity held for a symbol (0.0 if flat or on error)."""
        self._throttle()
        try:
            pos = self._client.get_open_position(symbol.replace("/", ""))
            return float(pos.qty)
        except Exception:  # noqa: BLE001 -- "no position" also raises; treat as flat
            return 0.0

    def get_last_price(self, symbol: str) -> "float | None":
        """Latest trade price for a symbol via read-only market data, or None."""
        self._throttle()
        is_crypto = "/" in symbol
        try:
            if is_crypto:
                from alpaca.data.historical import CryptoHistoricalDataClient
                from alpaca.data.requests import CryptoLatestTradeRequest

                client = CryptoHistoricalDataClient()
                resp = client.get_crypto_latest_trade(
                    CryptoLatestTradeRequest(symbol_or_symbols=symbol)
                )
            else:
                from alpaca.data.historical import StockHistoricalDataClient
                from alpaca.data.requests import StockLatestTradeRequest

                client = StockHistoricalDataClient(
                    api_key=self._key, secret_key=self._secret
                )
                resp = client.get_stock_latest_trade(
                    StockLatestTradeRequest(symbol_or_symbols=symbol)
                )
            trade = resp[symbol] if isinstance(resp, dict) else resp
            self._note(True, health=False)
            return float(trade.price)
        except Exception as exc:  # noqa: BLE001
            self._note(False, health=False)
            print(f"[broker] get_last_price failed for {symbol}: {exc}")
            return None

    def get_quote(self, symbol: str) -> "dict | None":
        """Fresh, timestamped bid/ask quote, or None when no usable book.

        A quote is the only input that can price a LIMIT order honestly: a last
        TRADE has no bid/ask and may be arbitrarily old (SPEC-W2-05 I5). Returns
        ``{"bid", "ask", "timestamp"}`` only when both legs are positive,
        uncrossed and carry an aware timestamp; otherwise None so the caller
        holds instead of resting an order at a stale price.

        When the venue payload STATES an age (``quote_age_seconds`` /
        ``age_seconds``) it is carried through verbatim -- including a value the
        caller cannot use, such as ``NaN``. Freshness is judged by the caller's
        policy (``src.treasury_sweep``); silently dropping an unreadable age
        here would let a fresh timestamp launder a ``NaN`` age into "0s old".

        SPEC-W2-05: EVERY timestamp alias (``timestamp``, ``quote_timestamp``,
        ``quote_as_of``, ``quote_ts``, ``as_of``, ``ts``) and EVERY stated-age
        alias is evidence, whichever one the venue happened to fill in. All
        present aliases are preserved on the returned dict and ``timestamp`` is
        set to the WORST stamp (the stalest one, or the most future-dated one
        when any is future-dated), so a fresh alias can never launder an ancient
        one. An alias that is present but unparseable/naive fails the whole
        payload closed: dropping it would be inventing freshness.
        """
        self._throttle()
        is_crypto = "/" in symbol
        try:
            if is_crypto:
                from alpaca.data.historical import CryptoHistoricalDataClient
                from alpaca.data.requests import CryptoLatestQuoteRequest

                client = CryptoHistoricalDataClient()
                resp = client.get_crypto_latest_quote(
                    CryptoLatestQuoteRequest(symbol_or_symbols=symbol)
                )
            else:
                from alpaca.data.historical import StockHistoricalDataClient
                from alpaca.data.requests import StockLatestQuoteRequest

                client = StockHistoricalDataClient(
                    api_key=self._key, secret_key=self._secret
                )
                resp = client.get_stock_latest_quote(
                    StockLatestQuoteRequest(symbol_or_symbols=symbol)
                )
            quote = resp[symbol] if isinstance(resp, dict) else resp
            bid = _finite_float(_quote_field(quote, "bid_price"))
            ask = _finite_float(_quote_field(quote, "ask_price"))

            # SPEC-W2-05: EVERY timestamp alias is evidence. Dropping all but
            # ``timestamp`` let a fresh stamp launder an ancient ``quote_timestamp``
            # (or ``as_of``) on the very same book, and an UNPARSEABLE alias was
            # silently ignored instead of failing the payload closed.
            stamps: dict[str, datetime] = {}
            for name in _QUOTE_TIMESTAMP_FIELD_NAMES:
                raw_stamp = _quote_field(quote, name)
                if raw_stamp is None:
                    continue
                parsed = _parse_aware_iso(raw_stamp)
                if parsed is None:
                    self._note(False, health=False)
                    print(
                        f"[broker] get_quote unusable for {symbol} "
                        f"({name}={raw_stamp!r} is not an aware timestamp)."
                    )
                    return None
                stamps[name] = parsed

            if (
                bid is None
                or ask is None
                or bid <= 0.0
                or ask <= 0.0
                or ask < bid
                or not stamps
            ):
                self._note(False, health=False)
                print(
                    f"[broker] get_quote unusable for {symbol} "
                    f"(bid={bid!r} ask={ask!r} timestamps={stamps!r})."
                )
                return None

            # The WORST stamp governs: the stalest one normally, or -- when any
            # alias is future-dated -- the most future-dated one, which every
            # downstream freshness check refuses as ``stale_quote``.
            wall_now = datetime.now(timezone.utc)
            future = [stamp for stamp in stamps.values() if stamp > wall_now]
            timestamp = max(future) if future else min(stamps.values())

            # SPEC-W2-05: EVERY stated-age alias is evidence too. A present but
            # non-finite age (NaN/inf/text) is carried through as NaN so the
            # caller's policy refuses the book -- never dropped as "not stated".
            stated_ages: dict[str, float] = {}
            unprovable_age = False
            for name in _QUOTE_AGE_FIELD_NAMES:
                raw_age = _quote_field(quote, name)
                if raw_age is None:
                    continue
                age = _finite_float(raw_age)
                if age is None:
                    unprovable_age = True
                    break
                stated_ages[name] = float(age)

            self._note(True, health=False)
            payload: dict = {"bid": bid, "ask": ask}
            # Every present alias is preserved verbatim for the caller's policy.
            payload.update(stamps)
            payload["timestamp"] = timestamp
            if unprovable_age:
                payload["quote_age_seconds"] = float("nan")
            elif stated_ages:
                payload.update(stated_ages)
                payload["quote_age_seconds"] = (
                    min(stated_ages.values())
                    if any(age < 0.0 for age in stated_ages.values())
                    else max(stated_ages.values())
                )
            return payload
        except Exception as exc:  # noqa: BLE001
            self._note(False, health=False)
            print(f"[broker] get_quote failed for {symbol}: {exc}")
            return None

    def get_market_snapshots(self, symbols: "list[str] | tuple[str, ...]") -> dict[str, dict]:
        """Batched live snapshots (quote + minute_bar + latest_trade) per symbol.

        SPEC-W7-06h: read-only batched market-data refresh for the dual-horizon
        executor. Makes at most one Alpaca request for equities and one for
        crypto, throttled through ``self._throttle()``.

        Fail-closed rules:
          * Never fabricates a bid/ask from a trade price or a timestamp from
            wall-clock ``now``.
          * Quotes require finite positive uncrossed ``bid <= ask`` and a
            parseable timezone-aware timestamp.
          * Bars/trades require finite positive prices and an aware timestamp.
          * Transport/API errors are logged, recorded via ``self._note(False)``,
            and return partial/empty results without raising.
        """
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in symbols or ():
            if not isinstance(raw, str):
                continue
            sym = raw.strip()
            if not sym or sym in seen:
                continue
            seen.add(sym)
            cleaned.append(sym)
        if not cleaned:
            return {}

        equity_syms = [s for s in cleaned if "/" not in s]
        crypto_syms = [s for s in cleaned if "/" in s]
        out: dict[str, dict] = {}

        def _parse_quote(quote_obj: object) -> "dict | None":
            if quote_obj is None:
                return None
            bid = _finite_float(_quote_field(quote_obj, "bid_price"))
            ask = _finite_float(_quote_field(quote_obj, "ask_price"))
            stamps: dict[str, datetime] = {}
            for name in _QUOTE_TIMESTAMP_FIELD_NAMES:
                raw_stamp = _quote_field(quote_obj, name)
                if raw_stamp is None:
                    continue
                parsed = _parse_aware_iso(raw_stamp)
                if parsed is None:
                    return None
                stamps[name] = parsed
            if (
                bid is None
                or ask is None
                or bid <= 0.0
                or ask <= 0.0
                or ask < bid
                or not stamps
            ):
                return None
            wall_now = datetime.now(timezone.utc)
            future = [stamp for stamp in stamps.values() if stamp > wall_now]
            timestamp = max(future) if future else min(stamps.values())
            return {"bid": bid, "ask": ask, "timestamp": timestamp}

        def _parse_bar(bar_obj: object) -> "dict | None":
            if bar_obj is None:
                return None
            close = _finite_float(_quote_field(bar_obj, "close"))
            ts = _parse_aware_iso(_quote_field(bar_obj, "timestamp"))
            if close is None or close <= 0.0 or ts is None:
                return None
            entry: dict = {"close": close, "timestamp": ts}
            for field in ("open", "high", "low"):
                val = _finite_float(_quote_field(bar_obj, field))
                if val is not None and val > 0.0:
                    entry[field] = val
            vol = _finite_float(_quote_field(bar_obj, "volume"))
            if vol is not None and vol >= 0.0:
                entry["volume"] = vol
            return entry

        def _parse_trade(trade_obj: object) -> "dict | None":
            if trade_obj is None:
                return None
            price = _finite_float(_quote_field(trade_obj, "price"))
            ts = _parse_aware_iso(_quote_field(trade_obj, "timestamp"))
            if price is None or price <= 0.0 or ts is None:
                return None
            return {"price": price, "timestamp": ts}

        def _extract_batch(resp: object, batch_syms: list[str]) -> None:
            if not isinstance(resp, dict):
                return
            for sym in batch_syms:
                snap = resp.get(sym)
                if snap is None:
                    continue
                quote = _parse_quote(_quote_field(snap, "latest_quote"))
                minute_bar = _parse_bar(_quote_field(snap, "minute_bar"))
                latest_trade = _parse_trade(_quote_field(snap, "latest_trade"))
                entry: dict = {}
                if quote is not None:
                    entry["quote"] = quote
                if minute_bar is not None:
                    entry["minute_bar"] = minute_bar
                if latest_trade is not None:
                    entry["latest_trade"] = latest_trade
                if entry:
                    out[sym] = entry

        if equity_syms:
            self._throttle()
            try:
                from alpaca.data.historical import StockHistoricalDataClient
                from alpaca.data.requests import StockSnapshotRequest

                client = StockHistoricalDataClient(
                    api_key=self._key, secret_key=self._secret
                )
                resp = client.get_stock_snapshot(
                    StockSnapshotRequest(symbol_or_symbols=equity_syms)
                )
                _extract_batch(resp, equity_syms)
                self._note(True, health=False)
            except Exception as exc:  # noqa: BLE001
                self._note(False, health=False)
                print(f"[broker] get_market_snapshots(equity) failed: {exc}")

        if crypto_syms:
            self._throttle()
            try:
                from alpaca.data.historical import CryptoHistoricalDataClient
                from alpaca.data.requests import CryptoSnapshotRequest

                client = CryptoHistoricalDataClient()
                resp = client.get_crypto_snapshot(
                    CryptoSnapshotRequest(symbol_or_symbols=crypto_syms)
                )
                _extract_batch(resp, crypto_syms)
                self._note(True, health=False)
            except Exception as exc:  # noqa: BLE001
                self._note(False, health=False)
                print(f"[broker] get_market_snapshots(crypto) failed: {exc}")

        return out

    # -- fills ---------------------------------------------------------------

    def list_recent_fills(self, limit: int = 100) -> list:
        """
        Return recent per-fill execution events as normalized dicts.

        Sourced from Alpaca's account activities (FILL) feed, which gives one
        row per (partial) fill with a unique id -- exactly what the portfolio
        manager needs for idempotent, fill-truth FIFO accounting. Each dict is
        pre-shaped to the PortfolioManager.normalize_broker_fill contract.
        """
        self._throttle()
        try:
            raw = self._client.get(
                "/account/activities/FILL", data={"page_size": int(limit)}
            )
            self._note(True, health=True)
        except Exception as exc:  # noqa: BLE001
            self._note(False, health=True)
            print(f"[broker] list_recent_fills failed: {exc}")
            return []

        if isinstance(raw, list):
            activities = raw
        elif isinstance(raw, dict):
            activities = raw.get("activities", [])
        else:
            activities = []

        fills: list = []
        for act in activities:
            if isinstance(act, dict):
                get = act.get
            else:
                get = lambda k, d=None, _a=act: getattr(_a, k, d)  # noqa: E731
            try:
                fills.append(
                    {
                        "fill_id": str(get("id")),
                        "order_id": str(get("order_id") or ""),
                        "symbol": str(get("symbol")),
                        "side": str(get("side") or "buy").lower(),
                        "filled_qty": float(get("qty") or 0.0),
                        "filled_price": float(get("price") or 0.0),
                        "filled_at": _parse_iso(get("transaction_time")),
                        "fees": 0.0,
                        "liquidity_flag": get("type"),
                    }
                )
            except (TypeError, ValueError) as exc:
                print(f"[broker] skipping malformed fill activity: {exc}")
                continue
        return fills

    # -- order routing -------------------------------------------------------

    def submit_market_order(self, symbol: str, qty: float, side: str) -> bool:
        """
        Submit a market order. Returns True on apparent success, False otherwise.
        Any exception (429, timeout, rejection) is swallowed and logged.
        """
        if qty <= 0:
            print(f"[broker] Refusing zero/negative qty for {symbol}.")
            return False

        self._throttle()
        try:
            from alpaca.trading.enums import OrderSide, TimeInForce
            from alpaca.trading.requests import MarketOrderRequest

            order_side = OrderSide.BUY if side.lower() == "buy" else OrderSide.SELL
            # Crypto trades ~24/7 with GTC; equities use DAY. Keep it simple.
            tif = TimeInForce.GTC if "/" in symbol else TimeInForce.DAY

            req = MarketOrderRequest(
                symbol=symbol,
                qty=qty,
                side=order_side,
                time_in_force=tif,
            )
            order = self._client.submit_order(req)
            self._last_order_id = str(order.id)
            self._last_client_order_id = ""
            self._note(True, health=False)
            print(f"[broker] {side.upper()} {qty} {symbol} -> id={order.id}")
            return True
        except Exception as exc:  # noqa: BLE001
            self._note(False, health=False)
            print(f"[broker] submit_market_order failed for {symbol}: {exc}")
            return False

    def submit_order_intent(self, intent: object, client_order_id: str) -> "str | None":
        """
        Route a dual-engine OrderIntent to Alpaca and return the broker order id.

        The intent quantity is already hard-capped to MAX_POSITION_SIZE upstream
        in the tactical executor (convert_weight_delta_to_order_intent). This
        method only translates the intent into the correct Alpaca request and
        tags it with the caller's client_order_id for reconciliation.

        Order-shape contract (SPEC-W2-04): an intent that says ``limit`` MUST
        carry a finite positive ``limit_price`` -- it is REFUSED otherwise. The
        old code silently downgraded a price-less limit intent to a market order,
        which is exactly the unbounded-cost behavior Wave 2 retires. A MISSING
        ``order_style`` is NOT defaulted to ``market`` (that default was the
        downgrade by another name): an unknown/omitted style is refused, never
        guessed. ``market`` is only routable for a REDUCTION -- an intent that
        does not state ``reduce_only=True`` is refused, so no direct caller can
        slip an unbounded-price ENTRY through this method.

        Every local validation refusal happens BEFORE the venue call and leaves
        :meth:`last_submit_ambiguous` ``False`` (nothing was sent). An exception
        from the venue call itself sets it ``True``: a timeout neither proves
        acceptance nor refusal.
        """
        # Every early return below happens BEFORE ``self._client.submit_order``:
        # nothing reached the venue, so the outcome is not ambiguous.
        self._last_submit_ambiguous = False
        symbol = getattr(intent, "symbol", None)
        side = str(getattr(intent, "side", "")).lower()
        qty = float(getattr(intent, "quantity", 0.0) or 0.0)
        order_style = str(getattr(intent, "order_style", "") or "").lower()
        reduce_only = bool(getattr(intent, "reduce_only", False))
        limit_price = getattr(intent, "limit_price", None)
        post_only = bool(getattr(intent, "post_only", False))

        if not symbol or qty <= 0 or side not in {"buy", "sell"}:
            print(f"[broker] Refusing invalid order intent for {symbol!r}.")
            return None
        if order_style not in {"limit", "market"}:
            print(
                f"[broker] Refusing intent for {symbol}: unknown/omitted order_style="
                f"{order_style!r} (only an explicit 'limit'/'market' is routable)."
            )
            return None
        if order_style == "market" and reduce_only is not True:
            # A market order is only ever a REDUCTION (SPEC-W2-04 I2): an entry
            # must be price-bounded, so an intent that does not declare
            # ``reduce_only`` cannot route at any price the book shows.
            print(
                f"[broker] Refusing MARKET intent for {symbol}: market orders are "
                "reduce-only; entries must be LIMIT orders (SPEC-W2-04 I2)."
            )
            return None
        limit_value: float | None = None
        if order_style == "limit":
            try:
                limit_value = float(limit_price)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                limit_value = None
            if limit_value is None or not math.isfinite(limit_value) or limit_value <= 0.0:
                print(
                    f"[broker] Refusing LIMIT intent for {symbol}: limit_price="
                    f"{limit_price!r} (a limit order never silently becomes a "
                    "market order)."
                )
                return None

        self._throttle()
        try:
            from alpaca.trading.enums import OrderSide, TimeInForce
            from alpaca.trading.requests import LimitOrderRequest, MarketOrderRequest

            order_side = OrderSide.BUY if side == "buy" else OrderSide.SELL
            tif = _resolve_time_in_force(
                symbol=symbol, post_only=post_only, tif=TimeInForce
            )

            if order_style == "limit":
                if post_only and "/" not in symbol:
                    # Alpaca has no native post-only flag for equities: emulation
                    # is the PRICE itself (a passive limit inside the spread),
                    # stated loudly rather than pretended.
                    print(
                        f"[broker] post_only emulated by price for equity "
                        f"{symbol}: no native post-only flag (limit={limit_value})."
                    )
                req = LimitOrderRequest(
                    symbol=symbol,
                    qty=qty,
                    side=order_side,
                    time_in_force=tif,
                    limit_price=limit_value,
                    client_order_id=client_order_id,
                )
            else:
                req = MarketOrderRequest(
                    symbol=symbol,
                    qty=qty,
                    side=order_side,
                    time_in_force=tif,
                    client_order_id=client_order_id,
                )
            order = self._client.submit_order(req)
            self._last_order_id = str(order.id)
            self._last_client_order_id = str(client_order_id)
            self._note(True, health=False)
            print(f"[broker] intent {side.upper()} {qty} {symbol} -> id={order.id}")
            return str(order.id)
        except Exception as exc:  # noqa: BLE001
            self._note(False, health=False)
            # The intent PASSED local validation and reached the venue call: a
            # raise (timeout / connection reset) means the order may have been
            # accepted with its acknowledgement lost. Say so, so the caller
            # reserves it instead of treating the missing id as a refusal.
            self._last_submit_ambiguous = True
            print(f"[broker] submit_order_intent failed for {symbol}: {exc}")
            return None

    # -- open-order management ----------------------------------------------

    def list_open_orders(self) -> list:
        """List ALL currently open orders; empty list on failure.

        SPEC-W7-01 item 2: Alpaca's default page is 50 orders, so a busy book
        silently looked like "only 50 commitments" to the treasury sweep. The
        read now requests ``limit=500`` and walks the ``after`` cursor
        (ascending ``submitted_at``) until a short page is returned, de-duping
        by order id. A full page with no usable/advancing cursor is reported as
        an INCOMPLETE read (``last_open_orders_ok() is False``) so a caller
        that reserves cash against the book fails closed instead of under-
        reserving.

        The empty list on failure is NOT evidence that the book is empty; see
        :meth:`last_open_orders_ok`.
        """
        self._throttle()
        page_limit = 500
        try:
            from alpaca.trading.enums import QueryOrderStatus
            from alpaca.trading.requests import GetOrdersRequest

            orders: list = []
            seen: set[str] = set()
            cursor = None
            previous_page_ts = None
            complete = True
            for _page in range(10_000):  # hard stop; no unbounded API loop
                req = GetOrdersRequest(
                    status=QueryOrderStatus.OPEN,
                    limit=page_limit,
                    after=cursor,
                    # Ascending + ``after`` makes the cursor move FORWARD; a
                    # descending read would need ``until`` and can loop on
                    # duplicate timestamps.
                    direction="asc",
                )
                page = list(self._client.get_orders(filter=req))
                added = 0
                page_ids: set[str] = set()
                for order in page:
                    order_id = str(getattr(order, "id", "") or "").strip()
                    if not order_id:
                        # No id -> cannot de-dupe across pages. Keep the order
                        # (an unidentifiable commitment is still real) but it
                        # cannot advance a cursor safely.
                        orders.append(order)
                        added += 1
                        continue
                    # De-dupe ACROSS pages only. A page is the venue's own
                    # authoritative list; collapsing duplicate ids inside one
                    # page would silently hide a commitment.
                    if order_id in seen:
                        continue
                    orders.append(order)
                    page_ids.add(order_id)
                    added += 1
                seen.update(page_ids)
                if len(page) < page_limit:
                    break
                last_ts = _parse_iso(
                    getattr(page[-1], "submitted_at", None)
                    or getattr(page[-1], "created_at", None)
                )
                if last_ts is None or (
                    previous_page_ts is not None and last_ts <= previous_page_ts
                ):
                    print(
                        "[broker] list_open_orders: full page without an "
                        "advancing cursor; the open-order book is INCOMPLETE."
                    )
                    complete = False
                    break
                if added == 0:
                    complete = False
                    break
                previous_page_ts = last_ts
                # Step one microsecond BACK from the boundary timestamp: a
                # burst of orders sharing a whole-second ``submitted_at`` must
                # not fall through the ``after`` filter. Cross-page id
                # de-duplication removes the boundary order on the next page,
                # so this can over-fetch but never skip.
                cursor = last_ts - timedelta(microseconds=1)
            else:
                complete = False

            self._last_open_orders_ok = bool(complete)
            self._note(True, health=True)
            return orders
        except Exception as exc:  # noqa: BLE001
            self._last_open_orders_ok = False
            self._note(False, health=True)
            print(f"[broker] list_open_orders failed: {exc}")
            return []

    def last_open_orders_ok(self) -> bool:
        """True when the most recent ``list_open_orders()`` read succeeded.

        Defaults to True for a broker that never read the book (nothing to be
        wrong) and for doubles that predate this flag; only an actual failed
        read returns False.
        """
        return bool(getattr(self, "_last_open_orders_ok", True))

    def get_open_order_count(self) -> int:
        """Number of currently open orders (0 on failure)."""
        return len(self.list_open_orders())

    def cancel_all_open_orders(self) -> bool:
        """
        Cancel every open order (used by the risk kill switch). Returns True on
        apparent success, False otherwise. Never raises into the caller.
        """
        self._throttle()
        try:
            self._client.cancel_orders()
            self._note(True, health=False)
            print("[broker] cancelled all open orders.")
            return True
        except Exception as exc:  # noqa: BLE001
            self._note(False, health=False)
            print(f"[broker] cancel_all_open_orders failed: {exc}")
            return False


    # -- market-hours gating -------------------------------------------------

    def get_equity_market_open(self) -> "bool | None":
        """
        Return the equity market open/closed state via Alpaca's trading clock.

        * True  -> equity market is open.
        * False -> Alpaca reports it closed.
        * None  -> the clock request failed (caller must fail closed for equities).

        Fetched once per loop pass, never once per symbol. Recorded in broker
        health telemetry like any other API call.
        """
        self._throttle()
        try:
            clock = self._client.get_clock()
            self._note(True, health=False)
            return bool(clock.is_open)
        except Exception as exc:  # noqa: BLE001
            self._note(False, health=False)
            print(f"[broker] get_equity_market_open failed: {exc}")
            return None

    # -- trusted single-pass risk snapshot -----------------------------------

    def get_risk_snapshot(self) -> "BrokerRiskSnapshot":
        """
        Fetch equity, positions, and open orders ONCE for the current pass.

        Every call is throttled and wrapped. Success-empty is preserved as
        distinct from retrieval failure via the per-field ``*_ok`` flags. Equity
        is validated finite; a non-finite equity is treated as unknown.
        """
        equity: "float | None" = None
        equity_ok = False
        self._throttle()
        try:
            acct = self._client.get_account()
            self._note(True, health=True)
            raw_equity = float(acct.equity)
            if math.isfinite(raw_equity):
                equity = raw_equity
                equity_ok = True
            else:
                print("[broker] snapshot: non-finite equity; treating as unknown.")
        except Exception as exc:  # noqa: BLE001
            self._note(False, health=True)
            print(f"[broker] snapshot equity failed: {exc}")

        positions: list = []
        positions_ok = False
        self._throttle()
        try:
            positions = list(self._client.get_all_positions())
            self._note(True, health=True)
            positions_ok = True
        except Exception as exc:  # noqa: BLE001
            self._note(False, health=True)
            print(f"[broker] snapshot positions failed: {exc}")
            positions = []

        open_orders: list = []
        open_orders_ok = False
        self._throttle()
        try:
            from alpaca.trading.enums import QueryOrderStatus
            from alpaca.trading.requests import GetOrdersRequest

            req = GetOrdersRequest(status=QueryOrderStatus.OPEN)
            open_orders = list(self._client.get_orders(filter=req))
            self._note(True, health=True)
            open_orders_ok = True
        except Exception as exc:  # noqa: BLE001
            self._note(False, health=True)
            print(f"[broker] snapshot open orders failed: {exc}")
            open_orders = []

        return BrokerRiskSnapshot(
            equity=equity,
            positions=positions,
            open_orders=open_orders,
            equity_ok=equity_ok,
            positions_ok=positions_ok,
            open_orders_ok=open_orders_ok,
            fetched_at=datetime.now(timezone.utc),
        )
