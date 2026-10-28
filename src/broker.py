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
from datetime import datetime, timezone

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

    def get_withdrawable_cash(self) -> "float | None":
        """
        Provably SETTLED/spendable cash, or None when it cannot be proven.

        Sources, in this order:
          1. ``cash_withdrawable`` -- explicit withdrawable balance. When the
             payload ALSO reports ``cash`` and any unsettled-proceeds field, the
             result is CAPPED at ``max(0, cash - unsettled_total)`` so it can
             never exceed ``cash - unsettled_total``.
          2. ``cash`` MINUS the account's unsettled proceeds -- accepted only
             when the payload actually reports them (``unsettled_proceeds`` /
             ``unsettled_funds`` / ``unsettled_cash`` / ``cash_unsettled``); a
             raw ``cash`` balance is NOT assumed settled, because on a T+1 cash
             account it can include sale proceeds that are not spendable yet
             (SPEC-W2-05 I2).

        ``non_marginable_buying_power`` is deliberately NOT a settlement source
        (F5): SPEC-W2-05 allows only settled cash -- *never margin buying
        power* -- and buying power is not proof that a T+1 sale has settled.

        A cash-only payload with no settlement proof returns None so callers
        (the treasury sweep, the settled-funds gate) fail closed instead of
        spending money the account does not yet have. On a T+1 cash account
        this is THE number buys must respect.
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
            if cash is None:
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

        The path comes from ``config.ACCOUNTING_DB_PATH`` (falling back to the
        project's existing ``config.ACCOUNT_LEDGER_PATH`` knob) and is only
        opened when the file actually exists: constructing a ledger against a
        non-existent path would CREATE an empty database nobody asked for.
        """
        if self.accounting_ledger is not None:
            return self.accounting_ledger

        path = getattr(config, "ACCOUNTING_DB_PATH", None) or getattr(
            config, "ACCOUNT_LEDGER_PATH", None
        )
        if not path or not os.path.exists(path):
            raise RuntimeError("accounting ledger unavailable")

        try:
            # Imported lazily: ``src.accounting`` imports ``src.treasury_sweep``,
            # so a module-level import here would add import cost (and a cycle
            # risk) to every broker user that never touches the ledger.
            from src.accounting import AccountingLedger

            ledger = AccountingLedger(path)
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
        """List currently open orders; empty list on failure.

        The empty list on failure is NOT evidence that the book is empty, so
        :meth:`last_open_orders_ok` reports whether the read succeeded. A
        caller that reserves cash against open orders (the treasury sweep)
        must fail closed when it did not: an unknown commitment is not zero.
        """
        self._throttle()
        try:
            from alpaca.trading.enums import QueryOrderStatus
            from alpaca.trading.requests import GetOrdersRequest

            req = GetOrdersRequest(status=QueryOrderStatus.OPEN)
            orders = list(self._client.get_orders(filter=req))
            self._last_open_orders_ok = True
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
