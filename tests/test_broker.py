from __future__ import annotations

import importlib
import math
import sys
import types
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

import config
from src.broker import Broker


@dataclass
class OrderIntentStub:
    symbol: str = "AAPL"
    side: str = "buy"
    quantity: float = 0.01
    order_style: str = "market"
    limit_price: float | None = None
    reduce_only: bool = False


class FakeAccount:
    equity = "123.45"
    cash = "67.89"


class FakeQuote:
    """Alpaca-shaped latest quote payload (bid/ask + UTC timestamp)."""

    def __init__(
        self,
        bid_price="99.99",
        ask_price="100.01",
        timestamp="2026-06-01T12:00:00Z",
    ) -> None:
        self.bid_price = bid_price
        self.ask_price = ask_price
        self.timestamp = timestamp


class FakePosition:
    symbol = "AAPL"
    qty = "0.5"
    market_value = "75.0"
    avg_entry_price = "100.0"
    unrealized_pl = "1.23"


class FakeOrder:
    id = "fake-order-id"


class FakeTrade:
    price = "101.25"


class FakeClock:
    def __init__(self, is_open: bool = True) -> None:
        self.is_open = is_open


class FakeTradingClient:
    instances: list["FakeTradingClient"] = []
    fail_next: bool = False
    fail_on: set[str] = set()
    positions_payload: list | None = None
    orders_payload: list | None = None
    account_payload: object | None = None
    clock_open: bool = True

    def __init__(self, key: str, secret: str, paper: bool) -> None:
        assert key == "test-key"
        assert secret == "test-secret"
        assert paper is config.PAPER
        self.submitted_requests: list[object] = []
        self.cancel_orders_called = 0
        self.get_orders_called = 0
        self.raw_gets: list[tuple[str, object]] = []
        FakeTradingClient.instances.append(self)

    def _maybe_fail(self, name: str) -> None:
        if FakeTradingClient.fail_next or name in FakeTradingClient.fail_on:
            FakeTradingClient.fail_next = False
            raise TimeoutError("HTTP 429 rate limit")

    def get_account(self):
        self._maybe_fail("account")
        if FakeTradingClient.account_payload is not None:
            return FakeTradingClient.account_payload
        return FakeAccount()

    def get_all_positions(self):
        self._maybe_fail("positions")
        if FakeTradingClient.positions_payload is not None:
            return FakeTradingClient.positions_payload
        return [FakePosition()]

    def get_open_position(self, symbol):
        self._maybe_fail("position")
        assert symbol == "AAPL"
        return FakePosition()

    def get_clock(self):
        self._maybe_fail("clock")
        return FakeClock(FakeTradingClient.clock_open)

    def submit_order(self, request):  # noqa: ANN001 - mirrors SDK call shape
        self._maybe_fail("submit")
        self.submitted_requests.append(request)
        return FakeOrder()

    def get_orders(self, filter=None):  # noqa: ANN001 - mirrors SDK call shape
        self._maybe_fail("orders")
        self.get_orders_called += 1
        self.last_order_filter = filter
        if FakeTradingClient.orders_payload is not None:
            return FakeTradingClient.orders_payload
        return [FakeOrder(), FakeOrder()]

    def cancel_orders(self):
        self._maybe_fail("cancel")
        self.cancel_orders_called += 1
        return [FakeOrder()]

    def get(self, path, data=None, **kwargs):  # noqa: ANN001 - mirrors SDK call shape
        self._maybe_fail("raw_get")
        self.raw_gets.append((path, data))
        return [
            {
                "id": "fill-1",
                "order_id": "order-1",
                "symbol": "AAPL",
                "side": "buy",
                "qty": "0.25",
                "price": "101.5",
                "transaction_time": "2026-06-01T12:00:00Z",
                "type": "fill",
            }
        ]


class FakeStockHistoricalDataClient:
    quote_payload: object | None = None

    def __init__(self, api_key: str, secret_key: str) -> None:
        assert api_key == "test-key"
        assert secret_key == "test-secret"

    def get_stock_latest_trade(self, request):  # noqa: ANN001
        assert request.symbol_or_symbols == "AAPL"
        return {"AAPL": FakeTrade()}

    def get_stock_latest_quote(self, request):  # noqa: ANN001
        payload = FakeStockHistoricalDataClient.quote_payload or FakeQuote()
        return {request.symbol_or_symbols: payload}


class FakeCryptoHistoricalDataClient:
    def get_crypto_latest_trade(self, request):  # noqa: ANN001
        assert request.symbol_or_symbols == "BTC/USD"
        return {"BTC/USD": FakeTrade()}

    def get_crypto_latest_quote(self, request):  # noqa: ANN001
        payload = FakeStockHistoricalDataClient.quote_payload or FakeQuote()
        return {request.symbol_or_symbols: payload}


class FakeRequest:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def _install_fake_alpaca(monkeypatch) -> None:
    FakeTradingClient.instances.clear()
    FakeTradingClient.fail_next = False
    FakeTradingClient.fail_on = set()
    FakeTradingClient.positions_payload = None
    FakeTradingClient.orders_payload = None
    FakeTradingClient.account_payload = None
    FakeTradingClient.clock_open = True
    FakeStockHistoricalDataClient.quote_payload = None

    alpaca = types.ModuleType("alpaca")
    trading_pkg = types.ModuleType("alpaca.trading")
    trading_client = types.ModuleType("alpaca.trading.client")
    trading_enums = types.ModuleType("alpaca.trading.enums")
    trading_requests = types.ModuleType("alpaca.trading.requests")
    data_pkg = types.ModuleType("alpaca.data")
    data_historical = types.ModuleType("alpaca.data.historical")
    data_requests = types.ModuleType("alpaca.data.requests")

    trading_client.TradingClient = FakeTradingClient
    trading_enums.OrderSide = types.SimpleNamespace(BUY="buy", SELL="sell")
    trading_enums.TimeInForce = types.SimpleNamespace(GTC="gtc", DAY="day")
    trading_enums.QueryOrderStatus = types.SimpleNamespace(OPEN="open")
    trading_requests.MarketOrderRequest = FakeRequest
    trading_requests.LimitOrderRequest = FakeRequest
    trading_requests.GetOrdersRequest = FakeRequest
    data_historical.StockHistoricalDataClient = FakeStockHistoricalDataClient
    data_historical.CryptoHistoricalDataClient = FakeCryptoHistoricalDataClient
    data_requests.StockLatestTradeRequest = FakeRequest
    data_requests.StockLatestQuoteRequest = FakeRequest
    data_requests.CryptoLatestTradeRequest = FakeRequest
    data_requests.CryptoLatestQuoteRequest = FakeRequest

    monkeypatch.setitem(sys.modules, "alpaca", alpaca)
    monkeypatch.setitem(sys.modules, "alpaca.trading", trading_pkg)
    monkeypatch.setitem(sys.modules, "alpaca.trading.client", trading_client)
    monkeypatch.setitem(sys.modules, "alpaca.trading.enums", trading_enums)
    monkeypatch.setitem(sys.modules, "alpaca.trading.requests", trading_requests)
    monkeypatch.setitem(sys.modules, "alpaca.data", data_pkg)
    monkeypatch.setitem(sys.modules, "alpaca.data.historical", data_historical)
    monkeypatch.setitem(sys.modules, "alpaca.data.requests", data_requests)


def _broker(monkeypatch) -> Broker:
    _install_fake_alpaca(monkeypatch)
    monkeypatch.setenv("APCA_API_KEY_ID", "test-key")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "test-secret")
    monkeypatch.setattr(config, "API_CALL_DELAY_SECONDS", 0.0)
    return Broker()


def _point_config_at_a_valid_ledger(monkeypatch, tmp_path, *, opening: str = "10000"):
    """Put a REAL, readable accounting ledger behind the broker's accessor.

    A ``Broker`` always HAS a ledger accessor now, so a missing database is a
    broken getter (``settled_cash_unavailable``) rather than "nothing to". Any
    test that expects the real broker to reach the sweep's quote/planning steps
    must therefore give it a readable ledger.
    """
    from src.accounting import AccountScope, AccountingLedger

    path = tmp_path / "accounting.db"
    ledger = AccountingLedger(
        path,
        AccountScope("paper", "broker-acct"),
        Decimal(opening),
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        empty_start_confirmed=True,
    )
    ledger.close()
    monkeypatch.setattr(config, "ACCOUNTING_DB_PATH", str(path), raising=False)
    monkeypatch.setattr(config, "ACCOUNT_LEDGER_PATH", str(path), raising=False)
    return path


def test_config_env_defaults_are_safe(monkeypatch) -> None:
    monkeypatch.delenv("FINANCEBOT_PAPER", raising=False)
    monkeypatch.delenv("ALPACA_PAPER", raising=False)
    monkeypatch.delenv("FINANCEBOT_ENGINE", raising=False)
    reloaded = importlib.reload(config)
    assert reloaded.PAPER is True
    assert reloaded.ENGINE == "dual"


def test_config_env_invalid_paper_value_stays_safe(monkeypatch) -> None:
    monkeypatch.setenv("FINANCEBOT_PAPER", "flase")
    reloaded = importlib.reload(config)
    assert reloaded.PAPER is True
    monkeypatch.delenv("FINANCEBOT_PAPER", raising=False)
    importlib.reload(config)


def test_config_env_can_select_dual_and_live(monkeypatch) -> None:
    monkeypatch.setenv("FINANCEBOT_PAPER", "false")
    monkeypatch.setenv("FINANCEBOT_ENGINE", "dual")
    reloaded = importlib.reload(config)
    assert reloaded.PAPER is False
    assert reloaded.ENGINE == "dual"
    monkeypatch.delenv("FINANCEBOT_PAPER", raising=False)
    monkeypatch.delenv("FINANCEBOT_ENGINE", raising=False)
    importlib.reload(config)


def test_dual_broker_account_position_and_price_methods_are_offline(monkeypatch) -> None:
    broker = _broker(monkeypatch)

    assert broker.get_equity() == 123.45
    assert broker.get_cash() == 67.89
    assert broker.get_all_positions()[0].symbol == "AAPL"
    assert broker.get_open_positions()[0].symbol == "AAPL"
    assert broker.get_position_qty("AAPL") == 0.5
    assert broker.get_last_price("AAPL") == 101.25
    assert broker.get_last_price("BTC/USD") == 101.25
    assert broker.is_available() is True
    assert broker.get_api_error_rate() == 0.0


def test_dual_broker_list_recent_fills_normalizes_activity_payload(monkeypatch) -> None:
    broker = _broker(monkeypatch)
    fills = broker.list_recent_fills(limit=7)

    assert len(fills) == 1
    assert fills[0]["fill_id"] == "fill-1"
    assert fills[0]["order_id"] == "order-1"
    assert fills[0]["symbol"] == "AAPL"
    assert fills[0]["filled_qty"] == 0.25
    assert fills[0]["filled_price"] == 101.5
    assert fills[0]["filled_at"] == datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    client = FakeTradingClient.instances[-1]
    assert client.raw_gets == [("/account/activities/FILL", {"page_size": 7})]


def test_dual_broker_submit_order_intent_supports_market_and_limit(monkeypatch) -> None:
    broker = _broker(monkeypatch)
    client = FakeTradingClient.instances[-1]

    # SPEC-W2-04 I2 (0A-4a): a MARKET order is only routable as a REDUCTION.
    market_id = broker.submit_order_intent(
        OrderIntentStub(side="sell", reduce_only=True), "cid-market"
    )
    limit_id = broker.submit_order_intent(
        OrderIntentStub(order_style="limit", limit_price=100.12), "cid-limit"
    )

    assert market_id == "fake-order-id"
    assert limit_id == "fake-order-id"
    assert client.submitted_requests[0].client_order_id == "cid-market"
    assert client.submitted_requests[0].symbol == "AAPL"
    assert not hasattr(client.submitted_requests[0], "limit_price")
    assert client.submitted_requests[1].client_order_id == "cid-limit"
    assert client.submitted_requests[1].limit_price == 100.12


def test_market_intent_without_reduce_only_is_refused(monkeypatch) -> None:
    """0A-4a: no ENTRY can route as a market order through the intent API."""
    broker = _broker(monkeypatch)
    client = FakeTradingClient.instances[-1]

    assert broker.submit_order_intent(OrderIntentStub(), "cid-entry") is None
    assert broker.submit_order_intent(
        OrderIntentStub(side="buy", reduce_only=False), "cid-entry2"
    ) is None
    assert client.submitted_requests == []


def test_missing_order_style_is_refused_not_defaulted_to_market(monkeypatch) -> None:
    """0A-4a: an omitted style is UNKNOWN, never a silent market downgrade."""
    broker = _broker(monkeypatch)
    client = FakeTradingClient.instances[-1]

    assert broker.submit_order_intent(_NoStyleIntent(), "cid-nostyle") is None
    assert client.submitted_requests == []


class _NoStyleIntent:
    """A duck-typed intent that never states ``order_style`` at all."""

    symbol = "AAPL"
    side = "sell"
    quantity = 0.01
    limit_price = None
    reduce_only = True


def test_dual_broker_open_order_count_and_cancel_are_wrapped(monkeypatch) -> None:
    broker = _broker(monkeypatch)
    client = FakeTradingClient.instances[-1]

    assert len(broker.list_open_orders()) == 2
    assert broker.get_open_order_count() == 2
    assert broker.cancel_all_open_orders() is True
    assert client.cancel_orders_called == 1


def test_dual_broker_failures_degrade_into_health_telemetry(monkeypatch) -> None:
    broker = _broker(monkeypatch)

    FakeTradingClient.fail_next = True
    assert broker.get_equity() is None

    assert broker.is_available() is False
    assert broker.get_api_error_rate() == 1.0

    assert broker.get_cash() == 67.89
    assert broker.is_available() is True
    assert 0.0 < broker.get_api_error_rate() < 1.0


# ---------------------------------------------------------------------------
# Settled cash: raw ``cash`` alone is NOT provably settled (SPEC-W2-05 I2)
# ---------------------------------------------------------------------------


def test_get_withdrawable_cash_prefers_an_explicit_settled_balance(monkeypatch) -> None:
    broker = _broker(monkeypatch)

    FakeTradingClient.account_payload = types.SimpleNamespace(
        cash="1000.00",
        cash_withdrawable="512.34",
        non_marginable_buying_power="400.00",
    )
    assert broker.get_withdrawable_cash() == 512.34

    # F5: ``non_marginable_buying_power`` is NOT settled cash (SPEC-W2-05:
    # "never margin buying power"), so it is not a settlement source on its own.
    FakeTradingClient.account_payload = types.SimpleNamespace(
        cash="1000.00", non_marginable_buying_power="1000.00"
    )
    assert broker.get_withdrawable_cash() is None

    # ... and it can never leak into the cash - unsettled computation either.
    FakeTradingClient.account_payload = types.SimpleNamespace(
        cash="1000.00",
        unsettled_funds="600.00",
        non_marginable_buying_power="1000.00",
    )
    assert broker.get_withdrawable_cash() == 400.0


def test_get_withdrawable_cash_rejects_raw_cash_without_settlement_proof(
    monkeypatch,
) -> None:
    """The reviewer's probe: ``cash=1000`` must NOT return 1000.0.

    Raw cash may include unsettled T+1 sale proceeds, so a cash-only payload has
    no settlement proof and the caller must fail closed.
    """
    broker = _broker(monkeypatch)
    assert hasattr(FakeAccount(), "cash")
    assert not hasattr(FakeAccount(), "cash_withdrawable")
    assert not hasattr(FakeAccount(), "non_marginable_buying_power")

    assert broker.get_withdrawable_cash() is None


def test_get_withdrawable_cash_subtracts_reported_unsettled_proceeds(
    monkeypatch,
) -> None:
    broker = _broker(monkeypatch)

    FakeTradingClient.account_payload = types.SimpleNamespace(
        cash="1000.00", unsettled_proceeds="400.00"
    )
    assert broker.get_withdrawable_cash() == 600.0

    FakeTradingClient.account_payload = types.SimpleNamespace(
        cash="1000.00", unsettled_cash="250.00", cash_unsettled="50.00"
    )
    assert broker.get_withdrawable_cash() == 700.0

    # Settlement can only reduce spendable cash, never make it negative.
    FakeTradingClient.account_payload = types.SimpleNamespace(
        cash="300.00", unsettled_proceeds="500.00"
    )
    assert broker.get_withdrawable_cash() == 0.0

    # An invalid unsettled field cannot be assumed to be zero.
    FakeTradingClient.account_payload = types.SimpleNamespace(
        cash="1000.00", unsettled_proceeds="not-a-number"
    )
    assert broker.get_withdrawable_cash() is None


def test_get_withdrawable_cash_rejects_a_broken_settled_field(monkeypatch) -> None:
    """A present-but-unusable settled field never degrades to raw cash."""
    broker = _broker(monkeypatch)

    FakeTradingClient.account_payload = types.SimpleNamespace(
        cash="1000.00", cash_withdrawable="abc"
    )
    assert broker.get_withdrawable_cash() is None


def test_settled_cash_caps_the_treasury_sweep_at_cash_minus_unsettled(
    monkeypatch, tmp_path
) -> None:
    """F5 / I2 end-to-end: only the $400 settled balance can be swept.

    The account reports ``cash=1000``, ``unsettled_funds=600`` and
    ``non_marginable_buying_power=1000``. Buying power is not cash and unsettled
    proceeds are not spendable, so the sweep must size against 400 -- never
    against 1,000.
    """
    from src.treasury_sweep import execute_sweep_after_entries

    broker = _broker(monkeypatch)
    # A real Broker always has a ledger accessor: give it readable books so the
    # test reaches the planning step instead of failing closed on the getter.
    _point_config_at_a_valid_ledger(monkeypatch, tmp_path)
    FakeTradingClient.account_payload = types.SimpleNamespace(
        cash="1000.00",
        unsettled_funds="600.00",
        non_marginable_buying_power="1000.00",
    )
    assert broker.get_withdrawable_cash() == 400.0

    submitted: list[object] = []
    execution = execute_sweep_after_entries(
        broker=broker,
        now=datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc),  # 10:00 ET
        submit=lambda intent: submitted.append(intent) or "broker-id",
        equity=1_000.0,
        positions=[],
        market_open=True,
        # The caller supplies a provably fresh book, so no quote plumbing here.
        sgov_price=100.0,
        sgov_bid=99.99,
        sgov_ask=100.01,
        sgov_quote_age_seconds=1.0,
    )

    assert execution.plan.action == "buy"
    assert execution.plan.settled_cash == 400.0
    # buffer max(100, 5% x 1000) = 100 -> 300 investable -> floor(300 / ask=100.01) = 2 whole shares.
    assert execution.plan.quantity == 2
    assert len(submitted) == 1
    assert float(submitted[0].notional) <= 300.0 + 1e-9


def test_get_withdrawable_cash_caps_cash_withdrawable_at_cash_minus_unsettled(
    monkeypatch,
) -> None:
    """F5 / I2: ``cash_withdrawable`` can never exceed ``cash - unsettled``."""
    broker = _broker(monkeypatch)

    # A withdrawable field that ignores the T+1 hold is capped by the books.
    FakeTradingClient.account_payload = types.SimpleNamespace(
        cash="1000.00",
        cash_withdrawable="1000.00",
        unsettled_funds="600.00",
    )
    assert broker.get_withdrawable_cash() == 400.0

    # A conservative withdrawable figure is still honoured (min, not replace).
    FakeTradingClient.account_payload = types.SimpleNamespace(
        cash="1000.00",
        cash_withdrawable="200.00",
        unsettled_proceeds="600.00",
    )
    assert broker.get_withdrawable_cash() == 200.0

    # Never negative: a withdrawable smaller than the unsettled total floors at 0.
    FakeTradingClient.account_payload = types.SimpleNamespace(
        cash="300.00",
        cash_withdrawable="50.00",
        cash_unsettled="500.00",
    )
    assert broker.get_withdrawable_cash() == 0.0

    # A present-but-broken unsettled field fails closed even with a settled
    # field present: settlement cannot be proven.
    for broken in ("not-a-number", "nan", "-1"):
        FakeTradingClient.account_payload = types.SimpleNamespace(
            cash="1000.00",
            cash_withdrawable="900.00",
            unsettled_funds=broken,
        )
        assert broker.get_withdrawable_cash() is None, broken

    # F5: ``cash_withdrawable`` WITHOUT a ``cash`` leg still has to absorb the
    # T+1 hold -- returning it untouched let unsettled proceeds size a sweep.
    FakeTradingClient.account_payload = types.SimpleNamespace(
        cash_withdrawable="1000.00", unsettled_proceeds="600.00"
    )
    assert broker.get_withdrawable_cash() == 400.0

    # ... and it can never go negative.
    FakeTradingClient.account_payload = types.SimpleNamespace(
        cash_withdrawable="300.00", unsettled_funds="600.00"
    )
    assert broker.get_withdrawable_cash() == 0.0

    # No ``cash`` leg AND no unsettled evidence: ``cash_withdrawable`` stands.
    FakeTradingClient.account_payload = types.SimpleNamespace(
        cash_withdrawable="250.00"
    )
    assert broker.get_withdrawable_cash() == 250.0


# ---------------------------------------------------------------------------
# Timestamped quote (a last TRADE is not a quote -- SPEC-W2-05 I5)
# ---------------------------------------------------------------------------


def test_get_quote_returns_a_fresh_timestamped_book(monkeypatch) -> None:
    broker = _broker(monkeypatch)

    quote = broker.get_quote("AAPL")

    assert quote is not None
    assert quote["bid"] == pytest.approx(99.99)
    assert quote["ask"] == pytest.approx(100.01)
    assert quote["timestamp"] == datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    # Crypto pairs route through the crypto quote client (24/7 instrument).
    crypto = broker.get_quote("BTC/USD")
    assert crypto is not None and crypto["bid"] == pytest.approx(99.99)


@pytest.mark.parametrize(
    "payload",
    [
        FakeQuote(bid_price=None),
        FakeQuote(ask_price="nan"),
        FakeQuote(bid_price="0", ask_price="100.01"),
        FakeQuote(bid_price="100.02", ask_price="100.00"),  # crossed
        FakeQuote(timestamp=None),  # undated: freshness unproven
        FakeQuote(timestamp="not-a-timestamp"),
    ],
)
def test_get_quote_refuses_an_unusable_book(monkeypatch, payload) -> None:
    broker = _broker(monkeypatch)
    FakeStockHistoricalDataClient.quote_payload = payload

    assert broker.get_quote("AAPL") is None



def test_get_quote_carries_a_stated_age_to_the_freshness_policy(
    monkeypatch, tmp_path
) -> None:
    """A stated quote age is REPORTED, never laundered by a fresh timestamp.

    ``Broker`` reports what the venue said and ``src.treasury_sweep`` owns the
    freshness verdict. A ``NaN`` age therefore survives the broker hop and makes
    the sweep hold with ``stale_quote`` instead of treating the book as 0s old.
    """
    from src.treasury_sweep import execute_sweep_after_entries

    broker = _broker(monkeypatch)
    # The ledger getter runs BEFORE the quote: it must be readable for the
    # freshness verdict below to be the reason the sweep holds.
    _point_config_at_a_valid_ledger(monkeypatch, tmp_path)
    FakeTradingClient.account_payload = types.SimpleNamespace(
        cash="1000.00", unsettled_proceeds="0.00"
    )
    quote = FakeQuote()
    quote.quote_age_seconds = float("nan")  # valid timestamp, unusable age
    FakeStockHistoricalDataClient.quote_payload = quote

    reported = broker.get_quote("AAPL")
    assert reported is not None
    assert math.isnan(reported["quote_age_seconds"])
    assert reported["timestamp"] == datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)

    submitted: list[object] = []
    execution = execute_sweep_after_entries(
        broker=broker,
        now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
        submit=lambda intent: submitted.append(intent) or "broker-id",
        equity=1_000.0,
        positions=[],
        market_open=True,
    )
    assert execution.plan.action == "hold"
    assert execution.plan.reasons == ("stale_quote",)
    assert execution.intent is None and execution.submitted is False
    assert submitted == []

    # A readable age is passed through as given (5s here: still fresh).
    quote.quote_age_seconds = 5.0
    readable = broker.get_quote("AAPL")
    assert readable is not None
    assert readable["quote_age_seconds"] == pytest.approx(5.0)

    # No stated age at all -> the key is absent, not invented.
    FakeStockHistoricalDataClient.quote_payload = FakeQuote()
    plain = broker.get_quote("AAPL")
    assert plain is not None and "quote_age_seconds" not in plain


def test_get_quote_preserves_every_timestamp_and_stated_age_alias(
    monkeypatch,
) -> None:
    """SPEC-W2-05: a fresh alias must never launder an ancient one.

    ``Broker.get_quote`` read only ``timestamp`` and the FIRST stated-age alias,
    so a book stating a fresh ``timestamp`` NEXT TO a ten-day-old
    ``quote_timestamp`` --- and ``quote_age_seconds=0`` next to
    ``age_seconds=7200`` --- crossed the broker hop looking brand new. Every
    present alias is preserved and the WORST one governs, which both the entry
    hurdle and the sweep's SGOV resolver must grade as ``stale_quote``.
    """
    from src import tactical_executor, treasury_sweep
    from src.edge import SymbolCostModel, evaluate_net_edge

    broker = _broker(monkeypatch)
    now = datetime.now(timezone.utc)
    fresh = now - timedelta(seconds=1)
    ancient = now - timedelta(days=10)
    quote = FakeQuote(timestamp=fresh.isoformat())
    quote.quote_timestamp = ancient.isoformat()
    quote.quote_age_seconds = 0
    quote.age_seconds = 7200
    FakeStockHistoricalDataClient.quote_payload = quote

    reported = broker.get_quote("AAPL")
    assert reported is not None
    # The STALEST stamp governs, and BOTH timestamp aliases survive the hop.
    assert reported["timestamp"] == ancient
    assert reported["quote_timestamp"] == ancient
    # The STALEST stated age governs, and BOTH age aliases survive the hop.
    assert reported["quote_age_seconds"] == pytest.approx(7200.0)
    assert reported["age_seconds"] == pytest.approx(7200.0)

    # (1) The treasury sweep's SGOV resolver holds the rotation.
    _bid, _ask, age, reason, _as_of = treasury_sweep._resolve_broker_sgov_quote(
        broker,
        config.SWEEP_SYMBOL,
        now=now,
        max_age_seconds=float(config.MAX_DATA_STALENESS_SECONDS),
    )
    assert reason == "stale_quote"
    assert age is not None and age > float(config.MAX_DATA_STALENESS_SECONDS)

    # (2) The entry hurdle refuses the buy for the very same reason.
    effective_age = tactical_executor._effective_quote_age_seconds(
        reported, 1.0, now=now
    )
    breakdown = evaluate_net_edge(
        expected_return=0.02,
        horizon_days=1,
        reference_price=100.0,
        bid=reported.get("bid"),
        ask=reported.get("ask"),
        atr_bps=20.0,
        urgency=0.5,
        symbol="AAPL",
        costs=SymbolCostModel(),
        quote_age_seconds=effective_age,
        direction=1.0,
    )
    assert not breakdown.allowed
    assert "stale_quote" in breakdown.reasons
    assert breakdown.allowed is False


@pytest.mark.parametrize(
    "alias_value",
    ["not-a-timestamp", "", 12345, datetime(2026, 6, 1, 12, 0)],
    ids=["text", "empty", "number", "naive-datetime"],
)
def test_get_quote_refuses_a_present_but_unprovable_timestamp_alias(
    monkeypatch, alias_value
) -> None:
    """SPEC-W2-05: an unreadable alias is UNPROVABLE, not "not stated".

    Dropping an unparseable/naive stamp let a perfectly fresh ``timestamp``
    declare the same book current -- inventing freshness from the alias that
    happened to parse.
    """
    broker = _broker(monkeypatch)
    quote = FakeQuote(timestamp=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat())
    quote.quote_as_of = alias_value
    FakeStockHistoricalDataClient.quote_payload = quote

    assert broker.get_quote("AAPL") is None


def test_get_quote_reports_the_most_future_dated_timestamp_alias(monkeypatch) -> None:
    """SPEC-W2-05: a future-dated alias is carried through so it can be refused."""
    from src import treasury_sweep

    broker = _broker(monkeypatch)
    now = datetime.now(timezone.utc)
    future = now + timedelta(hours=2)
    quote = FakeQuote(timestamp=(now - timedelta(seconds=1)).isoformat())
    quote.quote_ts = future.isoformat()
    FakeStockHistoricalDataClient.quote_payload = quote

    reported = broker.get_quote("AAPL")
    assert reported is not None
    # The MOST future-dated alias governs: ageing it is what fails closed.
    assert reported["timestamp"] == future
    assert reported["quote_ts"] == future

    _bid, _ask, age, reason, _as_of = treasury_sweep._resolve_broker_sgov_quote(
        broker,
        config.SWEEP_SYMBOL,
        now=now,
        max_age_seconds=float(config.MAX_DATA_STALENESS_SECONDS),
    )
    assert reason == "stale_quote"
    assert age is not None and age < 0.0


def test_broker_exposes_the_fill_truth_accounting_ledger(monkeypatch, tmp_path) -> None:
    """``Broker.get_accounting_ledger()`` is the sweep's settlement proof (I2)."""
    from src.accounting import AccountScope, AccountingLedger

    broker = _broker(monkeypatch)
    assert hasattr(broker, "get_accounting_ledger")
    assert broker.accounting_ledger is None

    def _point_config(path: str) -> None:
        monkeypatch.setattr(config, "ACCOUNTING_DB_PATH", path, raising=False)
        monkeypatch.setattr(config, "ACCOUNT_LEDGER_PATH", path, raising=False)

    # 1. No database on disk -> RAISE (the sweep then holds with
    #    settled_cash_unavailable: settlement is unproven). Returning None here
    #    let a supplied balance bypass unsettled-proceeds exclusion. A ledger is
    #    never created just because it was asked for.
    missing = tmp_path / "missing.db"
    _point_config(str(missing))
    with pytest.raises(RuntimeError, match="accounting ledger unavailable"):
        broker.get_accounting_ledger()
    assert not missing.exists()

    # 2. An unreadable/corrupt database RAISES instead of silently returning
    #    None (same fail-closed verdict).
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"not a sqlite database")
    _point_config(str(broken))
    with pytest.raises(RuntimeError, match="accounting ledger unavailable"):
        broker.get_accounting_ledger()
    assert broker.accounting_ledger is None

    # 3. A real ledger database is opened lazily and CACHED per broker.
    path = tmp_path / "account_ledger.db"
    ledger = AccountingLedger(
        path,
        AccountScope("paper", "broker-acct"),
        Decimal("1000"),
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        empty_start_confirmed=True,
    )
    ledger.close()
    _point_config(str(path))

    opened = broker.get_accounting_ledger()
    assert opened is not None
    assert callable(getattr(opened, "settled_cash", None))
    assert callable(getattr(opened, "unsettled_proceeds", None))
    assert broker.get_accounting_ledger() is opened  # cached, not re-opened
    assert broker.accounting_ledger is opened

    # 4. An injected ledger wins (tests / alternate storage backends).
    injected = object()
    broker.accounting_ledger = injected
    assert broker.get_accounting_ledger() is injected

    opened.close()  # release the sqlite handle this test opened


def test_a_broken_real_ledger_getter_holds_even_with_supplied_cash(
    monkeypatch, tmp_path
) -> None:
    """Probe 1 / BROKEN REAL GETTER, end-to-end through the real ``Broker``.

    With no accounting database on disk the broker's getter RAISES, so a
    caller-supplied ``settled_cash`` (raw broker cash) must not be swept:
    settlement cannot be proven and the adapter holds with
    ``settled_cash_unavailable`` instead of buying SGOV.
    """
    from src.treasury_sweep import execute_sweep_after_entries

    broker = _broker(monkeypatch)
    missing = tmp_path / "missing.db"
    monkeypatch.setattr(config, "ACCOUNTING_DB_PATH", str(missing), raising=False)
    monkeypatch.setattr(config, "ACCOUNT_LEDGER_PATH", str(missing), raising=False)
    FakeTradingClient.account_payload = types.SimpleNamespace(
        cash="5000.00", unsettled_proceeds="0.00"
    )

    submitted: list[object] = []
    for supplied in ({}, {"settled_cash": 5_000.0}):
        execution = execute_sweep_after_entries(
            broker=broker,
            now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
            submit=lambda intent: submitted.append(intent) or "broker-id",
            equity=1_000.0,
            positions=[],
            market_open=True,
            sgov_price=100.0,
            sgov_bid=99.99,
            sgov_ask=100.01,
            sgov_quote_age_seconds=1.0,
            **supplied,
        )
        assert execution.plan.action == "hold", supplied
        assert execution.plan.reasons == ("settled_cash_unavailable",), supplied
        assert execution.intent is None and execution.submitted is False
    assert submitted == []
    assert not missing.exists()


def test_broker_market_clock_open_closed_and_failure(monkeypatch) -> None:
    broker = _broker(monkeypatch)
    assert broker.get_equity_market_open() is True

    FakeTradingClient.clock_open = False
    assert broker.get_equity_market_open() is False

    FakeTradingClient.fail_on = {"clock"}
    assert broker.get_equity_market_open() is None


def test_risk_snapshot_preserves_successful_empty_positions_and_orders(monkeypatch) -> None:
    broker = _broker(monkeypatch)
    FakeTradingClient.positions_payload = []
    FakeTradingClient.orders_payload = []

    snap = broker.get_risk_snapshot()

    assert snap.equity == 123.45
    assert snap.equity_ok is True
    assert snap.positions == []
    assert snap.positions_ok is True
    assert snap.open_orders == []
    assert snap.open_orders_ok is True


def test_risk_snapshot_distinguishes_position_fetch_failure(monkeypatch) -> None:
    broker = _broker(monkeypatch)
    FakeTradingClient.fail_on = {"positions"}
    FakeTradingClient.orders_payload = []

    snap = broker.get_risk_snapshot()

    assert snap.equity_ok is True
    assert snap.positions == []
    assert snap.positions_ok is False
    assert snap.open_orders_ok is True


def test_risk_snapshot_distinguishes_open_order_fetch_failure(monkeypatch) -> None:
    broker = _broker(monkeypatch)
    FakeTradingClient.positions_payload = []
    FakeTradingClient.fail_on = {"orders"}

    snap = broker.get_risk_snapshot()

    assert snap.equity_ok is True
    assert snap.positions_ok is True
    assert snap.open_orders == []
    assert snap.open_orders_ok is False


# ---------------------------------------------------------------------------
# Open-order read truth (SPEC-W2-05 I1 / Sub-task 0B-4)
# ---------------------------------------------------------------------------


def test_list_open_orders_reports_whether_the_read_succeeded(monkeypatch) -> None:
    """A failed open-order read is UNKNOWN, never an empty book.

    ``list_open_orders`` still returns ``[]`` on failure (its wrapped legacy
    contract), but the broker now reports which of the two an empty list means.
    The treasury sweep reserves cash against that answer, so "could not read"
    must never be indistinguishable from "nothing is open".
    """
    broker = _broker(monkeypatch)

    # Nothing read yet: there is nothing known to be wrong.
    assert broker._last_open_orders_ok is True
    assert broker.last_open_orders_ok() is True

    assert len(broker.list_open_orders()) == 2
    assert broker._last_open_orders_ok is True
    assert broker.last_open_orders_ok() is True

    FakeTradingClient.fail_on = {"orders"}
    assert broker.list_open_orders() == []  # the wrapped failure signal
    assert broker._last_open_orders_ok is False
    assert broker.last_open_orders_ok() is False

    FakeTradingClient.fail_on = set()
    assert len(broker.list_open_orders()) == 2  # a later success clears it
    assert broker.last_open_orders_ok() is True

    # A genuinely EMPTY book is still reported honestly when the read works.
    FakeTradingClient.orders_payload = []
    assert broker.list_open_orders() == []
    assert broker.last_open_orders_ok() is True


def test_a_failed_real_open_order_read_holds_the_treasury_sweep(
    monkeypatch, tmp_path
) -> None:
    """SPEC-W2-05 I1 end-to-end: a venue error must FAIL CLOSED.

    A network error in ``Broker.list_open_orders`` returns ``[]``, which the
    sweep used to read as "no open orders" and buy SGOV with cash a pending
    clip may already have committed. The broker reports the failed read and
    ``execute_sweep_after_entries`` now holds with
    ``open_order_reserve_unavailable``.
    """
    from src.treasury_sweep import (
        execute_sweep_after_entries,
        reset_sweep_idempotency_state,
    )

    reset_sweep_idempotency_state()
    broker = _broker(monkeypatch)
    _point_config_at_a_valid_ledger(monkeypatch, tmp_path)
    FakeTradingClient.account_payload = types.SimpleNamespace(
        cash="5000.00", unsettled_proceeds="0.00"
    )
    FakeTradingClient.orders_payload = []
    now = datetime(2026, 6, 1, 16, 0, tzinfo=timezone.utc)

    submitted: list[object] = []

    def _submit(intent):
        submitted.append(intent)
        return "broker-id"

    def _sweep(at: datetime):
        return execute_sweep_after_entries(
            broker=broker,
            now=at,
            submit=_submit,
            equity=1_000.0,
            positions=[],
            market_open=True,
            # A provably fresh caller-supplied book, so no quote plumbing here.
            sgov_price=100.0,
            sgov_bid=99.99,
            sgov_ask=100.01,
            sgov_quote_age_seconds=1.0,
        )

    FakeTradingClient.fail_on = {"orders"}
    failed = _sweep(now)
    assert broker._last_open_orders_ok is False
    assert failed.plan.action == "hold"
    assert failed.plan.reasons == ("open_order_reserve_unavailable",)
    assert failed.plan.notional == 0.0 and failed.plan.limit_price is None
    assert failed.intent is None and failed.submitted is False
    assert submitted == []

    # A later SUCCESSFUL (empty) read lets the same sweep plan again.
    FakeTradingClient.fail_on = set()
    recovered = _sweep(now + timedelta(minutes=1))
    assert broker.last_open_orders_ok() is True
    assert recovered.plan.action == "buy"
    assert recovered.submitted is True and len(submitted) == 1
