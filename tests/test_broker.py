from __future__ import annotations

import importlib
import sys
import types
from dataclasses import dataclass
from datetime import datetime, timezone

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


def test_config_env_defaults_are_safe(monkeypatch) -> None:
    monkeypatch.delenv("FINANCEBOT_PAPER", raising=False)
    monkeypatch.delenv("ALPACA_PAPER", raising=False)
    monkeypatch.delenv("FINANCEBOT_ENGINE", raising=False)
    reloaded = importlib.reload(config)
    assert reloaded.PAPER is True
    assert reloaded.ENGINE == "legacy"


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

    market_id = broker.submit_order_intent(OrderIntentStub(), "cid-market")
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


def test_get_withdrawable_cash_prefers_explicit_settled_fields(monkeypatch) -> None:
    broker = _broker(monkeypatch)

    FakeTradingClient.account_payload = types.SimpleNamespace(
        cash="1000.00",
        cash_withdrawable="512.34",
        non_marginable_buying_power="400.00",
    )
    assert broker.get_withdrawable_cash() == 512.34

    # Without cash_withdrawable, the cash-account settled buying power wins.
    FakeTradingClient.account_payload = types.SimpleNamespace(
        cash="1000.00", non_marginable_buying_power="400.00"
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
