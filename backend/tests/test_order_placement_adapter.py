"""实盘 Phase 2 —— 认证适配器的下单方法(`place_order`/`cancel_order`/
`fetch_order_by_client_id`)。

**下单不经 `with_retry`**——这是本文件覆盖的核心行为,不是顺带一提:遇到
网络类异常必须原样向上抛、只允许调用方尝试一次,详见 `base.py::
AuthenticatedExchangeAdapter.place_order` 的文档字符串。撤单/查询允许重试,
与下单刻意不同。
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import ccxt
import pytest

from app.domain.enums import OrderSide, OrderStatus, OrderType, TimeInForce
from app.exchanges.base import UnsupportedOrderTypeError
from app.exchanges.binance import BinanceAdapter
from app.exchanges.gateio import GateioAdapter

BTC_MARKET: dict[str, Any] = {
    "id": "BTC_USDT",
    "symbol": "BTC/USDT:USDT",
    "base": "BTC",
    "quote": "USDT",
    "settle": "USDT",
    "swap": True,
    "linear": True,
    "info": {
        "name": "BTC_USDT",
        "quanto_multiplier": "0.0001",
        "order_size_min": "1",
        "order_price_round": "0.1",
        "leverage_max": "100",
        "funding_interval": "28800",
        "status": "trading",
    },
}

BINANCE_BTC_MARKET: dict[str, Any] = {
    "id": "BTCUSDT",
    "symbol": "BTC/USDT:USDT",
    "swap": True,
    "linear": True,
    "info": {
        "symbol": "BTCUSDT",
        "baseAsset": "BTC",
        "quoteAsset": "USDT",
        "marginAsset": "USDT",
        "onboardDate": 0,
        "filters": [
            {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
            {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
            {"filterType": "MIN_NOTIONAL", "notional": "5"},
        ],
    },
}


class FakeOrderExchange:
    """只实现下单相关方法的替身。"""

    def __init__(self, markets: dict[str, Any]) -> None:
        self._markets = markets
        self.headers: dict[str, str] = {}
        self.create_order_calls: list[dict[str, Any]] = []
        self.cancel_order_calls: list[tuple[str, str]] = []
        self.fetch_orders_calls: list[tuple[str, Any, Any]] = []
        self.fetch_open_orders_calls: list[tuple[Any, Any, Any, Any]] = []
        self.fetch_closed_orders_calls: list[tuple[Any, Any, Any, Any]] = []
        self.fetch_my_trades_calls: list[tuple[Any, Any, Any, Any]] = []
        self.watch_orders_calls = 0
        self.watch_params_seen: list[Any] = []
        self.uid: str | None = None
        self.account_calls = 0
        self.watch_my_trades_calls = 0
        self._create_order_response: dict[str, Any] | Exception = {}
        self._fetch_orders_response: list[dict[str, Any]] = []
        self._fetch_open_orders_response: list[dict[str, Any]] = []
        self._fetch_closed_orders_response: list[dict[str, Any]] = []
        self._fetch_my_trades_response: list[dict[str, Any]] = []
        self.fetch_order_calls: list[tuple[str, str]] = []
        self._fetch_order_responses: dict[str, dict[str, Any]] = {}
        self._watch_orders_batches: list[list[dict[str, Any]]] = []
        self._watch_my_trades_batches: list[list[dict[str, Any]]] = []

    async def load_markets(self) -> dict[str, Any]:
        return self._markets

    async def fapiPublicGetFundingInfo(self) -> list[dict[str, Any]]:
        return []

    def market(self, symbol: str) -> dict[str, Any]:
        market: dict[str, Any] = self._markets[symbol]
        return market

    async def create_order(
        self,
        symbol: str,
        order_type: str,
        side: str,
        amount: float,
        price: float | None,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        self.create_order_calls.append(
            {"symbol": symbol, "type": order_type, "side": side, "amount": amount, "price": price, "params": params}
        )
        if isinstance(self._create_order_response, Exception):
            raise self._create_order_response
        return self._create_order_response

    async def cancel_order(self, exchange_order_id: str, symbol: str) -> None:
        self.cancel_order_calls.append((exchange_order_id, symbol))

    async def fetch_order(self, order_id: str, symbol: str, params: Any = None) -> dict[str, Any]:
        """按 id(或带 `t-` 的自定义 id)查单笔订单;不存在抛 `OrderNotFound`,与 ccxt 一致。"""
        self.fetch_order_calls.append((order_id, symbol))
        if order_id not in self._fetch_order_responses:
            raise ccxt.OrderNotFound(f"gate ORDER_NOT_FOUND {order_id}")
        return self._fetch_order_responses[order_id]

    async def fetch_orders(self, symbol: str, since: Any, limit: Any) -> list[dict[str, Any]]:
        self.fetch_orders_calls.append((symbol, since, limit))
        return self._fetch_orders_response

    async def fetch_open_orders(
        self, symbol: Any, since: Any, limit: Any, params: Any
    ) -> list[dict[str, Any]]:
        self.fetch_open_orders_calls.append((symbol, since, limit, params))
        return self._fetch_open_orders_response

    async def fetch_closed_orders(
        self, symbol: Any, since: Any, limit: Any, params: Any
    ) -> list[dict[str, Any]]:
        self.fetch_closed_orders_calls.append((symbol, since, limit, params))
        return self._fetch_closed_orders_response

    async def fetch_my_trades(
        self, symbol: Any, since: Any, limit: Any, params: Any
    ) -> list[dict[str, Any]]:
        self.fetch_my_trades_calls.append((symbol, since, limit, params))
        return self._fetch_my_trades_response

    async def watch_orders(
        self, symbol: Any = None, since: Any = None, limit: Any = None, params: Any = None
    ) -> list[dict[str, Any]]:
        """`self._pro` 与 `self._exchange` 在测试里是同一个对象(见
        `CcxtAdapter.__init__`:构造时只传 `exchange`,`pro_exchange` 省略时
        复用同一个),所以这个假类同时承担 REST 与 WS 两侧的替身。批次消费完
        就抛异常模拟连接断开——被测的 `watch_orders()` 是个 `while True`
        循环,断言时用 `pytest.raises` 包住消费过程,不能让测试永远挂起。
        """
        self.watch_orders_calls += 1
        self.watch_params_seen.append(params)
        if not self._watch_orders_batches:
            raise RuntimeError("watch_orders exhausted (fake)")
        return self._watch_orders_batches.pop(0)

    async def watch_my_trades(
        self, symbol: Any = None, since: Any = None, limit: Any = None, params: Any = None
    ) -> list[dict[str, Any]]:
        self.watch_my_trades_calls += 1
        self.watch_params_seen.append(params)
        if not self._watch_my_trades_batches:
            raise RuntimeError("watch_my_trades exhausted (fake)")
        return self._watch_my_trades_batches.pop(0)

    async def privateFuturesGetSettleAccounts(self, params: Any) -> dict[str, Any]:
        """Gate.io 合约账户接口——响应里的 `user` 就是 WS 私有频道要的 uid。"""
        self.account_calls += 1
        return {"user": 1666, "currency": "USDT", "total": "1000"}

    async def close(self) -> None:
        pass


async def make_gateio_adapter(fake: FakeOrderExchange | None = None) -> tuple[GateioAdapter, FakeOrderExchange]:
    fake = fake or FakeOrderExchange(markets={"BTC/USDT:USDT": BTC_MARKET})
    adapter = GateioAdapter(exchange=fake)
    await adapter.fetch_instruments()
    return adapter, fake


async def make_binance_adapter(fake: FakeOrderExchange | None = None) -> tuple[BinanceAdapter, FakeOrderExchange]:
    fake = fake or FakeOrderExchange(markets={"BTC/USDT:USDT": BINANCE_BTC_MARKET})
    adapter = BinanceAdapter(exchange=fake)
    await adapter.fetch_instruments()
    return adapter, fake


GATE_ORDER_RESPONSE: dict[str, Any] = {
    "id": "123456789",
    "clientOrderId": "co-abc",
    "status": "closed",
    "filled": "100",  # 张,对应 BTC_MARKET 的 quanto_multiplier=0.0001 → 0.01 BTC
    "average": "60000",
}


class TestPlaceOrder:
    async def test_gateio_converts_qty_to_contracts_before_calling_create_order(self) -> None:
        """BTC_MARKET 的 contractSize=0.0001,下 1 BTC 的单应该传 10000 张。"""
        adapter, fake = await make_gateio_adapter()
        fake._create_order_response = GATE_ORDER_RESPONSE

        await adapter.place_order(
            "BTC/USDT:USDT", OrderSide.BUY, OrderType.MARKET, Decimal(1), client_order_id="co-abc"
        )

        call = fake.create_order_calls[0]
        assert call["amount"] == pytest.approx(10000)
        assert call["symbol"] == "BTC/USDT:USDT"
        assert call["type"] == "market"
        assert call["side"] == "buy"
        assert call["params"]["clientOrderId"] == "co-abc"

    async def test_binance_passes_base_asset_quantity_unchanged(self) -> None:
        adapter, fake = await make_binance_adapter()
        fake._create_order_response = {**GATE_ORDER_RESPONSE, "filled": "1"}

        await adapter.place_order(
            "BTC/USDT:USDT", OrderSide.SELL, OrderType.LIMIT, Decimal("0.5"), price=Decimal(60000),
            client_order_id="co-abc",
        )

        call = fake.create_order_calls[0]
        assert call["amount"] == pytest.approx(0.5)
        assert call["price"] == pytest.approx(60000)
        assert call["type"] == "limit"
        assert call["side"] == "sell"

    async def test_reduce_only_is_forwarded_as_a_param(self) -> None:
        adapter, fake = await make_gateio_adapter()
        fake._create_order_response = GATE_ORDER_RESPONSE

        await adapter.place_order(
            "BTC/USDT:USDT", OrderSide.SELL, OrderType.MARKET, Decimal(1),
            reduce_only=True, client_order_id="co-abc",
        )

        assert fake.create_order_calls[0]["params"]["reduceOnly"] is True

    async def test_stop_orders_are_rejected_before_any_network_call(self) -> None:
        adapter, fake = await make_gateio_adapter()

        with pytest.raises(UnsupportedOrderTypeError):
            await adapter.place_order(
                "BTC/USDT:USDT", OrderSide.BUY, OrderType.STOP_MARKET, Decimal(1),
                client_order_id="co-abc",
            )

        assert fake.create_order_calls == []

    async def test_parses_the_ack_converting_filled_contracts_to_base_qty(self) -> None:
        adapter, fake = await make_gateio_adapter()
        fake._create_order_response = GATE_ORDER_RESPONSE

        ack = await adapter.place_order(
            "BTC/USDT:USDT", OrderSide.BUY, OrderType.MARKET, Decimal(1), client_order_id="co-abc"
        )

        assert ack.exchange_order_id == "123456789"
        assert ack.status is OrderStatus.FILLED
        assert ack.filled_qty == Decimal(100) * Decimal("0.0001")
        assert ack.average_price == Decimal(60000)

    async def test_limit_order_forwards_time_in_force(self) -> None:
        adapter, fake = await make_binance_adapter()
        fake._create_order_response = {**GATE_ORDER_RESPONSE, "filled": "0"}

        await adapter.place_order(
            "BTC/USDT:USDT", OrderSide.SELL, OrderType.LIMIT, Decimal("0.5"), price=Decimal(60000),
            client_order_id="co-abc", time_in_force=TimeInForce.IOC,
        )

        assert fake.create_order_calls[0]["params"]["timeInForce"] == "IOC"

    async def test_market_order_does_not_set_time_in_force(self) -> None:
        """市价单不该带 `timeInForce`——见 `place_order` 里的说明,这个参数
        对市价单没有意义,传了可能被交易所拒绝或忽略。"""
        adapter, fake = await make_gateio_adapter()
        fake._create_order_response = GATE_ORDER_RESPONSE

        await adapter.place_order(
            "BTC/USDT:USDT", OrderSide.BUY, OrderType.MARKET, Decimal(1),
            client_order_id="co-abc", time_in_force=TimeInForce.FOK,
        )

        assert "timeInForce" not in fake.create_order_calls[0]["params"]

    async def test_post_only_uses_the_dedicated_boolean_not_time_in_force(self) -> None:
        """ccxt 统一层对 post-only 用独立的 `postOnly` 布尔参数,**不是**
        `timeInForce` 的一个取值。

        两者不能同时给:各家交易所对"既有 postOnly 又有 timeInForce"的取舍
        不一致,有的忽略前者、有的直接拒单。挂单调仓要是被悄悄按吃单成交了,
        费率从返佣变成成本,整件事就反过来了。
        """
        adapter, fake = await make_gateio_adapter()
        fake._create_order_response = GATE_ORDER_RESPONSE

        await adapter.place_order(
            "BTC/USDT:USDT", OrderSide.BUY, OrderType.LIMIT, Decimal(1), price=Decimal(60000),
            client_order_id="co-abc", time_in_force=TimeInForce.POST_ONLY,
        )

        params = fake.create_order_calls[0]["params"]
        assert params["postOnly"] is True
        assert "timeInForce" not in params

    async def test_network_error_propagates_without_any_retry(self) -> None:
        """核心行为:下单遇到网络类异常绝不重试——`with_retry` 默认会重试
        `NetworkError` 到 5 次,这里必须只调用 `create_order` 一次就把异常
        原样抛出去,交给 `LiveTradingEngine` 决定下一步。"""
        adapter, fake = await make_gateio_adapter()
        fake._create_order_response = ccxt.NetworkError("timed out")

        with pytest.raises(ccxt.NetworkError):
            await adapter.place_order(
                "BTC/USDT:USDT", OrderSide.BUY, OrderType.MARKET, Decimal(1), client_order_id="co-abc"
            )

        assert len(fake.create_order_calls) == 1


class TestCancelOrder:
    async def test_forwards_exchange_order_id_and_symbol(self) -> None:
        adapter, fake = await make_gateio_adapter()

        await adapter.cancel_order("BTC/USDT:USDT", "123456789")

        assert fake.cancel_order_calls == [("123456789", "BTC/USDT:USDT")]


class TestFetchOrderByClientId:
    """`CcxtAdapter` 的通用实现,靠 `fetch_orders`——用 Binance 覆盖,因为
    `GateioAdapter` 覆盖了这个方法(见下面 `TestGateioFetchOrderByClientId`
    :Gate.io 的 ccxt 后端实测不支持 `fetchOrders`)。"""

    async def test_finds_the_matching_order_and_converts_filled_qty(self) -> None:
        adapter, fake = await make_binance_adapter()
        fake._fetch_orders_response = [
            {"id": "1", "clientOrderId": "other-order", "status": "open", "filled": "0"},
            {"id": "123456789", "clientOrderId": "co-abc", "status": "closed", "filled": "0.5", "average": "60000"},
        ]

        ack = await adapter.fetch_order_by_client_id("BTC/USDT:USDT", "co-abc")

        assert ack is not None
        assert ack.exchange_order_id == "123456789"
        assert ack.filled_qty == Decimal("0.5")

    async def test_returns_none_when_not_found(self) -> None:
        """调用方(`LiveTradingEngine`)据此判断:确认没查到才允许安全地
        用同一个 client_order_id 重试一次。"""
        adapter, fake = await make_binance_adapter()
        fake._fetch_orders_response = [
            {"id": "1", "clientOrderId": "some-other-order", "status": "open", "filled": "0"}
        ]

        assert await adapter.fetch_order_by_client_id("BTC/USDT:USDT", "co-abc") is None

    async def test_read_query_is_allowed_to_retry_on_network_error(self) -> None:
        """与下单的"绝不重试"刻意不同——这是一次读查询,`with_retry` 的
        自动重试在这里是安全且期望的行为。"""

        class FlakyFake(FakeOrderExchange):
            def __init__(self, markets: dict[str, Any]) -> None:
                super().__init__(markets)
                self.attempts = 0

            async def fetch_orders(self, symbol: str, since: Any, limit: Any) -> list[dict[str, Any]]:
                self.attempts += 1
                if self.attempts == 1:
                    raise ccxt.NetworkError("flaky")
                return self._fetch_orders_response

        fake = FlakyFake(markets={"BTC/USDT:USDT": BINANCE_BTC_MARKET})
        adapter, _ = await make_binance_adapter(fake)
        fake._fetch_orders_response = [
            {"id": "123456789", "clientOrderId": "co-abc", "status": "closed", "filled": "0.5", "average": "60000"}
        ]

        ack = await adapter.fetch_order_by_client_id(
            "BTC/USDT:USDT", "co-abc",
        )

        assert ack is not None
        assert fake.attempts == 2


class TestGateioFetchOrderByClientId:
    """Gate.io 的 ccxt 后端不支持 `fetchOrders`,`GateioAdapter` 覆盖基类实现,
    直接按 id 查单笔订单(`GET /futures/{settle}/orders/{order_id}` 接受带 `t-`
    的自定义 id,2026-10 在测试网实测:未完结/已成交/已撤销都查得到)。
    这里覆盖的正是这个覆盖版本。"""

    async def test_queries_the_order_directly_with_the_t_prefixed_custom_id(self) -> None:
        adapter, fake = await make_gateio_adapter()
        fake._fetch_order_responses["t-co-abc"] = {
            "id": "123456789", "clientOrderId": "t-co-abc", "status": "open", "filled": "0", "average": None,
        }

        ack = await adapter.fetch_order_by_client_id("BTC/USDT:USDT", "co-abc")

        assert ack is not None
        assert ack.exchange_order_id == "123456789"
        assert ack.client_order_id == "co-abc"  # 还原成提交时的那个
        assert fake.fetch_order_calls == [("t-co-abc", "BTC/USDT:USDT")]

    async def test_finds_a_canceled_order_that_never_filled(self) -> None:
        """**这是旧实现的洞:** Gate.io 的已完结列表只有成交过的订单,没成交就被
        撤销/过期的(比如没吃到量的 IOC 市价单)不在里面,被当成"没提交过"。"""
        adapter, fake = await make_gateio_adapter()
        fake._fetch_order_responses["t-co-abc"] = {
            "id": "42", "clientOrderId": "t-co-abc", "status": "canceled", "filled": "0",
        }

        ack = await adapter.fetch_order_by_client_id("BTC/USDT:USDT", "co-abc")

        assert ack is not None and ack.status is OrderStatus.CANCELED

    async def test_an_id_already_starting_with_t_is_not_prefixed_again(self) -> None:
        """与 ccxt `gate.createOrder` 同一条规则:以 't' 开头的不再补前缀。"""
        adapter, fake = await make_gateio_adapter()
        fake._fetch_order_responses["tco"] = {"id": "7", "clientOrderId": "tco", "status": "open", "filled": "0"}

        ack = await adapter.fetch_order_by_client_id("BTC/USDT:USDT", "tco")

        assert ack is not None and ack.exchange_order_id == "7"
        assert fake.fetch_order_calls == [("tco", "BTC/USDT:USDT")]

    async def test_returns_none_only_when_the_exchange_says_order_not_found(self) -> None:
        adapter, _ = await make_gateio_adapter()

        assert await adapter.fetch_order_by_client_id("BTC/USDT:USDT", "co-abc") is None

    async def test_other_errors_are_not_swallowed_as_not_found(self) -> None:
        """查询本身失败必须让状态机走 SUBMISSION_UNKNOWN,而不是被当成"没提交过"
        进而重试下单。"""
        adapter, fake = await make_gateio_adapter()

        async def boom(*args: Any, **kwargs: Any) -> Any:
            raise ccxt.NetworkError("timeout")

        fake.fetch_order = boom  # type: ignore[method-assign]
        with pytest.raises(ccxt.NetworkError):
            await adapter.fetch_order_by_client_id("BTC/USDT:USDT", "co-abc")


class TestFetchOpenOrders:
    """实盘 Phase 3 —— `sweep_live_reconciliation` 对账 cron 用它一次性核对
    全部未完结订单,不必逐个已知订单单独查一遍。"""

    async def test_returns_symbol_ack_pairs_with_client_order_id(self) -> None:
        adapter, fake = await make_gateio_adapter()
        fake._fetch_open_orders_response = [
            {
                "id": "123456789", "symbol": "BTC/USDT:USDT", "clientOrderId": "co-abc",
                "status": "open", "filled": "0",
            }
        ]

        [(symbol, ack)] = await adapter.fetch_open_orders()

        assert symbol == "BTC/USDT:USDT"
        assert ack.exchange_order_id == "123456789"
        assert ack.client_order_id == "co-abc"
        assert ack.status is OrderStatus.NEW

    async def test_passes_balance_params_for_gateio_settle_scoping(self) -> None:
        """与 `fetch_positions` 同理:Gate.io 不带 `settle` 参数默认查现货
        钱包,查不到合约订单。"""
        adapter, fake = await make_gateio_adapter()

        await adapter.fetch_open_orders()

        symbol, _since, _limit, params = fake.fetch_open_orders_calls[0]
        assert symbol is None
        assert params == {"settle": "usdt", "type": "swap"}


class TestFetchMyTrades:
    async def test_converts_contracts_to_base_qty_and_parses_fee(self) -> None:
        adapter, fake = await make_gateio_adapter()
        fake._fetch_my_trades_response = [
            {
                "id": "t-1", "order": "123456789", "symbol": "BTC/USDT:USDT", "side": "buy",
                "amount": "100", "price": "60000", "fee": {"cost": "4.5"},
                "takerOrMaker": "taker", "timestamp": 1704067200000,
            }
        ]

        fills = await adapter.fetch_my_trades("BTC/USDT:USDT")

        assert len(fills) == 1
        fill = fills[0]
        assert fill.exchange_fill_id == "t-1"
        assert fill.exchange_order_id == "123456789"
        assert fill.qty == Decimal(100) * Decimal("0.0001")
        assert fill.price == Decimal(60000)
        assert fill.fee == Decimal("4.5")
        assert fill.is_maker is False

    async def test_since_is_converted_to_milliseconds(self) -> None:
        adapter, fake = await make_gateio_adapter()
        since = datetime(2024, 1, 1, tzinfo=UTC)

        await adapter.fetch_my_trades("BTC/USDT:USDT", since=since)

        symbol, since_ms, _limit, _params = fake.fetch_my_trades_calls[0]
        assert symbol == "BTC/USDT:USDT"
        assert since_ms == 1704067200000

    async def test_maker_fill_is_flagged_correctly(self) -> None:
        adapter, fake = await make_gateio_adapter()
        fake._fetch_my_trades_response = [
            {
                "id": "t-2", "order": "123456789", "symbol": "BTC/USDT:USDT", "side": "sell",
                "amount": "50", "price": "61000", "fee": {"cost": "-0.5"},
                "takerOrMaker": "maker", "timestamp": 1704067200000,
            }
        ]

        [fill] = await adapter.fetch_my_trades("BTC/USDT:USDT")

        assert fill.is_maker is True


class TestWatchOrders:
    async def test_yields_one_ack_per_row_across_batches(self) -> None:
        adapter, fake = await make_gateio_adapter()
        fake._watch_orders_batches = [
            [
                {
                    "id": "1", "symbol": "BTC/USDT:USDT", "clientOrderId": "co-1",
                    "status": "open", "filled": "0",
                }
            ],
            [
                {
                    "id": "1", "symbol": "BTC/USDT:USDT", "clientOrderId": "co-1",
                    "status": "closed", "filled": "100", "average": "60000",
                }
            ],
        ]

        stream = adapter.watch_orders()
        first = await stream.__anext__()
        second = await stream.__anext__()

        assert first.status is OrderStatus.NEW
        assert second.status is OrderStatus.FILLED
        assert second.client_order_id == "co-1"

        with pytest.raises(RuntimeError, match="exhausted"):
            await stream.__anext__()


class TestWatchMyTrades:
    async def test_yields_one_fill_per_row(self) -> None:
        adapter, fake = await make_gateio_adapter()
        fake._watch_my_trades_batches = [
            [
                {
                    "id": "t-1", "order": "123456789", "symbol": "BTC/USDT:USDT", "side": "buy",
                    "amount": "100", "price": "60000", "fee": {"cost": "4.5"},
                    "takerOrMaker": "taker", "timestamp": 1704067200000,
                }
            ]
        ]

        stream = adapter.watch_my_trades()
        fill = await stream.__anext__()

        assert fill.exchange_fill_id == "t-1"
        assert fill.qty == Decimal(100) * Decimal("0.0001")


class TestConditionalOrders:
    """止损/止盈单(实盘 Phase 5)。

    ccxt 的统一模型里"这是不是条件单"由 `params` 里有没有触发价字段决定,
    `type` 仍然是 market/limit——两家交易所的原生 API 在这一点上端点和字段
    名都不同,统一层正是为了抹平它(见 `ccxt_adapter._TRIGGER_PARAM_BY_TYPE`)。
    """

    async def test_stop_market_sets_stop_loss_price(self) -> None:
        adapter, fake = await make_binance_adapter()
        fake._create_order_response = {**GATE_ORDER_RESPONSE, "filled": "0"}

        await adapter.place_order(
            "BTC/USDT:USDT", OrderSide.SELL, OrderType.STOP_MARKET, Decimal("0.5"),
            stop_price=Decimal(55000), client_order_id="co-stop",
        )

        call = fake.create_order_calls[0]
        assert call["type"] == "market"  # 条件单不是独立的 ccxt type
        assert call["params"]["stopLossPrice"] == pytest.approx(55000)

    async def test_take_profit_uses_a_different_param_than_stop_loss(self) -> None:
        """方向语义不同:同一个触发价,止损要求朝不利方向穿越时触发,止盈
        要求朝有利方向。用两个明确的字段而不是通用 `triggerPrice`,是为了
        不依赖各交易所对方向的默认推断(两家推法不一致)。"""
        adapter, fake = await make_binance_adapter()
        fake._create_order_response = {**GATE_ORDER_RESPONSE, "filled": "0"}

        await adapter.place_order(
            "BTC/USDT:USDT", OrderSide.SELL, OrderType.TAKE_PROFIT, Decimal("0.5"),
            stop_price=Decimal(70000), client_order_id="co-tp",
        )

        params = fake.create_order_calls[0]["params"]
        assert params["takeProfitPrice"] == pytest.approx(70000)
        assert "stopLossPrice" not in params

    async def test_stop_limit_keeps_both_the_limit_price_and_the_trigger(self) -> None:
        adapter, fake = await make_binance_adapter()
        fake._create_order_response = {**GATE_ORDER_RESPONSE, "filled": "0"}

        await adapter.place_order(
            "BTC/USDT:USDT", OrderSide.SELL, OrderType.STOP_LIMIT, Decimal("0.5"),
            price=Decimal(54900), stop_price=Decimal(55000), client_order_id="co-sl",
        )

        call = fake.create_order_calls[0]
        assert call["type"] == "limit"
        assert call["price"] == pytest.approx(54900)       # 触发后的挂单价
        assert call["params"]["stopLossPrice"] == pytest.approx(55000)  # 触发价

    async def test_trigger_price_is_rounded_to_tick_size(self) -> None:
        """交易所对触发价的 tick 校验与限价一样严,不取整会被直接拒单。
        BINANCE_BTC_MARKET 的 tickSize 是 0.1。"""
        adapter, fake = await make_binance_adapter()
        fake._create_order_response = {**GATE_ORDER_RESPONSE, "filled": "0"}

        await adapter.place_order(
            "BTC/USDT:USDT", OrderSide.SELL, OrderType.STOP_MARKET, Decimal("0.5"),
            stop_price=Decimal("55000.06789"), client_order_id="co-round",
        )

        assert fake.create_order_calls[0]["params"]["stopLossPrice"] == pytest.approx(55000.0)

    async def test_conditional_order_without_a_trigger_is_rejected_before_any_network_call(
        self,
    ) -> None:
        adapter, fake = await make_gateio_adapter()

        with pytest.raises(UnsupportedOrderTypeError, match="stop_price"):
            await adapter.place_order(
                "BTC/USDT:USDT", OrderSide.SELL, OrderType.STOP_MARKET, Decimal(1),
                client_order_id="co-no-trigger",
            )

        assert fake.create_order_calls == []

    async def test_plain_orders_carry_no_trigger_param(self) -> None:
        adapter, fake = await make_gateio_adapter()
        fake._create_order_response = GATE_ORDER_RESPONSE

        await adapter.place_order(
            "BTC/USDT:USDT", OrderSide.BUY, OrderType.MARKET, Decimal(1),
            stop_price=Decimal(50000),  # 普通单传了触发价也该被忽略
            client_order_id="co-plain",
        )

        params = fake.create_order_calls[0]["params"]
        assert "stopLossPrice" not in params
        assert "takeProfitPrice" not in params


class TestGateioClientOrderIdPrefix:
    """Gate.io 会在我们的 client order id 前补 `t-`(ccxt `gate.createOrder`),
    回报里的 `text` 带着它。不还原,幂等确认路径查不到自己刚提交的订单。"""

    async def test_acks_carry_the_client_order_id_we_submitted(self) -> None:
        """WS 推送与对账用 `ack.client_order_id` 去本地找订单行,必须是提交时的那个。"""
        adapter, fake = await make_gateio_adapter()
        fake._create_order_response = {**GATE_ORDER_RESPONSE, "clientOrderId": "t-co-abc"}

        ack = await adapter.place_order(
            "BTC/USDT:USDT", OrderSide.BUY, OrderType.MARKET, Decimal(1), client_order_id="co-abc"
        )

        assert ack.client_order_id == "co-abc"

    async def test_other_exchanges_ids_are_left_untouched(self) -> None:
        adapter, fake = await make_binance_adapter()
        fake._create_order_response = {**GATE_ORDER_RESPONSE, "clientOrderId": "t-co-abc", "filled": "1"}

        ack = await adapter.place_order(
            "BTC/USDT:USDT", OrderSide.BUY, OrderType.MARKET, Decimal(1), client_order_id="t-co-abc"
        )

        assert ack.client_order_id == "t-co-abc"


def test_generated_client_order_ids_fit_gateios_28_character_limit() -> None:
    """ccxt 对超过 28 个字符的 id 直接抛 `BadRequest`,`place_order` 会把它当
    业务性错误标成 `REJECTED`——32 位 hex 会让每一笔自动生成 id 的订单都被拒。"""
    from app.services.live_engine import new_client_order_id

    ids = {new_client_order_id() for _ in range(100)}

    assert len(ids) == 100, "必须仍然足够随机"
    assert all(len(i) <= 28 for i in ids)
    assert all(not i.startswith("t") for i in ids), "以 t 开头会让 ccxt 不补前缀,还原逻辑对不上"


class TestGateioWebSocketSubscription:
    """ccxt.pro 的 Gate.io 在没指定市场类型时订阅**现货**频道、且合约私有频道要求
    uid——两者在测试网实测都会让 `live_fill_listener` 收不到任何合约成交。"""

    async def test_subscriptions_ask_for_the_swap_market(self) -> None:
        adapter, fake = await make_gateio_adapter()
        # 没有批次:第一次调用记下参数后就抛(假替身用抛异常模拟断线)
        with pytest.raises(RuntimeError):
            async for _ in adapter.watch_my_trades():
                pass

        assert fake.watch_params_seen == [{"type": "swap"}]

    async def test_the_uid_comes_from_the_futures_account_and_is_fetched_once(self) -> None:
        adapter, fake = await make_gateio_adapter()
        fake._watch_orders_batches = [[], []]

        with pytest.raises(RuntimeError):
            async for _ in adapter.watch_orders():
                pass
        with pytest.raises(RuntimeError):
            async for _ in adapter.watch_orders():
                pass

        assert fake.uid == "1666"
        assert fake.account_calls == 1, "已经有 uid 就不再查"

    async def test_other_exchanges_get_no_extra_params_and_no_uid_lookup(self) -> None:
        adapter, fake = await make_binance_adapter()
        with pytest.raises(RuntimeError):
            async for _ in adapter.watch_orders():
                pass

        assert fake.watch_params_seen == [{}]
        assert fake.account_calls == 0
