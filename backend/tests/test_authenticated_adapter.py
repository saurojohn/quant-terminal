"""实盘 Phase 1 —— 认证适配器只读方法(`AuthenticatedExchangeAdapter`)。

`fetch_balance`/`fetch_positions`/`set_position_mode`/`set_margin_mode`/
`set_leverage` 的通用实现在 `CcxtAdapter` 上,`GateioAdapter` 额外覆盖
`_balance_params`(查合约钱包需要 `settle` 参数,见 gateio.py)。凭据/
沙盒切换走 `authenticated()` 工厂,不经过测试用的 `exchange=` 注入点——
这里直接构造真实 ccxt 实例断言其内部状态,不打真实网络请求(构造与
`set_sandbox_mode` 都是纯本地状态变更)。
"""

from decimal import Decimal
from typing import Any

from app.domain.enums import MarginMode, PositionSide
from app.exchanges.base import AuthenticatedExchangeAdapter
from app.exchanges.binance import BinanceAdapter
from app.exchanges.ccxt_adapter import CcxtAdapter
from app.exchanges.gateio import SETTLE, GateioAdapter

BTC_MARKET: dict[str, Any] = {
    "id": "BTC_USDT",
    "symbol": "BTC/USDT:USDT",
    "base": "BTC",
    "quote": "USDT",
    "settle": "USDT",
    "swap": True,
    "linear": True,
    # `GateioAdapter._market_to_instrument` 只读 `info`(见 gateio.py 模块
    # 文档字符串:精度敏感字段一律从原始 payload 解析,不用 CCXT 归一化值)。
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


def _assert_protocol_conformance(adapter: CcxtAdapter) -> AuthenticatedExchangeAdapter:
    """静态断言:CcxtAdapter 满足 AuthenticatedExchangeAdapter 协议(mypy 校验)。"""
    return adapter


class FakeAuthedExchange:
    """只实现认证操作用到的方法的替身。"""

    def __init__(self, markets: dict[str, Any] | None = None) -> None:
        self._markets = markets if markets is not None else {"BTC/USDT:USDT": BTC_MARKET}
        self.headers: dict[str, str] = {}
        self.balance_calls: list[Any] = []
        self.positions_calls: list[Any] = []
        self.position_mode_calls: list[bool] = []
        self.margin_mode_calls: list[tuple[str, str]] = []
        self.leverage_calls: list[tuple[int, str]] = []
        self._balance: dict[str, Any] = {}
        self._positions: list[dict[str, Any]] = []

    async def load_markets(self) -> dict[str, Any]:
        return self._markets

    async def fapiPublicGetFundingInfo(self) -> list[dict[str, Any]]:
        """`BinanceAdapter.fetch_instruments` 在解析合约之前先拉这个端点
        (见 binance.py:`_load_funding_intervals`)——空列表即"全部退回默认
        资金费周期",测试不关心这个值本身。"""
        return []

    def market(self, symbol: str) -> dict[str, Any]:
        market: dict[str, Any] = self._markets[symbol]
        return market

    async def fetch_balance(self, params: dict[str, Any]) -> dict[str, Any]:
        self.balance_calls.append(params)
        return self._balance

    async def fetch_positions(
        self, symbols: list[str] | None, params: dict[str, Any]
    ) -> list[dict[str, Any]]:
        self.positions_calls.append(params)
        return self._positions

    async def set_position_mode(self, hedge_mode: bool) -> None:
        self.position_mode_calls.append(hedge_mode)

    async def set_margin_mode(self, mode: str, symbol: str) -> None:
        self.margin_mode_calls.append((mode, symbol))

    async def set_leverage(self, leverage: int, symbol: str) -> None:
        self.leverage_calls.append((leverage, symbol))

    async def close(self) -> None:
        pass


async def make_gateio_adapter(fake: FakeAuthedExchange | None = None) -> GateioAdapter:
    adapter = GateioAdapter(exchange=fake or FakeAuthedExchange())
    await adapter.fetch_instruments()
    return adapter


BINANCE_BTC_MARKET: dict[str, Any] = {
    "id": "BTCUSDT",
    "symbol": "BTC/USDT:USDT",
    "swap": True,
    "linear": True,
    # `BinanceAdapter._market_to_instrument` 需要 PRICE_FILTER/LOT_SIZE/
    # MIN_NOTIONAL/onboardDate 等字段(见 binance.py)——与 `BTC_MARKET`
    # 的 Gate.io 字段形状不同,两家不能共用同一个假合约。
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


async def make_binance_adapter(fake: FakeAuthedExchange | None = None) -> BinanceAdapter:
    fake = fake or FakeAuthedExchange()
    fake._markets = {"BTC/USDT:USDT": BINANCE_BTC_MARKET}
    adapter = BinanceAdapter(exchange=fake)
    await adapter.fetch_instruments()
    return adapter


class TestProtocolConformance:
    def test_gateio_adapter_satisfies_the_protocol_at_runtime(self) -> None:
        assert isinstance(GateioAdapter(exchange=FakeAuthedExchange()), AuthenticatedExchangeAdapter)

    def test_binance_adapter_satisfies_the_protocol_at_runtime(self) -> None:
        assert isinstance(BinanceAdapter(exchange=FakeAuthedExchange()), AuthenticatedExchangeAdapter)


class TestAuthenticatedConstruction:
    async def test_gateio_writes_credentials_onto_both_rest_and_ws_instances(self) -> None:
        adapter = GateioAdapter.authenticated(api_key="k", api_secret="s")
        try:
            assert adapter._exchange.apiKey == "k"
            assert adapter._exchange.secret == "s"
            assert adapter._pro_exchange.apiKey == "k"
            assert adapter._pro_exchange.secret == "s"
        finally:
            await adapter.close()

    async def test_gateio_testnet_flag_actually_flips_sandbox_mode(self) -> None:
        """不是摆设参数——真的要让底层 ccxt 实例进入沙盒模式,这是"验证只
        对测试网做"这条硬约束在代码里的强制执行点。"""
        adapter = GateioAdapter.authenticated(api_key="k", api_secret="s", testnet=True)
        try:
            assert adapter._exchange.isSandboxModeEnabled is True
            assert adapter._pro_exchange.isSandboxModeEnabled is True
        finally:
            await adapter.close()

    async def test_gateio_without_testnet_flag_stays_on_mainnet(self) -> None:
        adapter = GateioAdapter.authenticated(api_key="k", api_secret="s")
        try:
            assert getattr(adapter._exchange, "isSandboxModeEnabled", False) is False
        finally:
            await adapter.close()

    async def test_binance_testnet_flag_flips_sandbox_mode(self) -> None:
        adapter = BinanceAdapter.authenticated(api_key="k", api_secret="s", testnet=True)
        try:
            assert adapter._exchange.isSandboxModeEnabled is True
        finally:
            await adapter.close()


class TestFetchBalance:
    async def test_extracts_the_settle_currency_entry(self) -> None:
        fake = FakeAuthedExchange()
        fake._balance = {"USDT": {"total": 1000.5, "free": 800.25, "used": 200.25}}
        adapter = await make_gateio_adapter(fake)

        balance = await adapter.fetch_balance()

        assert balance.currency == "USDT"
        assert balance.total == Decimal("1000.5")
        assert balance.free == Decimal("800.25")
        assert balance.used == Decimal("200.25")

    async def test_missing_settle_currency_entry_reports_zero_not_a_crash(self) -> None:
        fake = FakeAuthedExchange()
        fake._balance = {}
        adapter = await make_gateio_adapter(fake)

        balance = await adapter.fetch_balance()

        assert balance.total == Decimal(0)

    async def test_gateio_passes_settle_and_type_params(self) -> None:
        """Gate.io 默认查现货钱包,不带 settle/type 会查到错的钱包。"""
        fake = FakeAuthedExchange()
        adapter = await make_gateio_adapter(fake)

        await adapter.fetch_balance()

        assert fake.balance_calls == [{"settle": SETTLE, "type": "swap"}]

    async def test_binance_passes_no_extra_params(self) -> None:
        """binanceusdm 本身就绑定合约钱包,不需要 Gate.io 那类额外参数。"""
        fake = FakeAuthedExchange()
        adapter = await make_binance_adapter(fake)

        await adapter.fetch_balance()

        assert fake.balance_calls == [{}]


class TestFetchPositions:
    async def test_converts_contracts_to_base_asset_quantity(self) -> None:
        """contracts 以张计,BTC_MARKET 的 contractSize=0.0001——这是本模块
        反复强调的"协议之外不出现张"约定,持仓查询不能是例外。"""
        fake = FakeAuthedExchange()
        fake._positions = [
            {
                "symbol": "BTC/USDT:USDT",
                "side": "long",
                "contracts": 100,
                "entryPrice": 60000,
                "leverage": 10,
                "unrealizedPnl": 12.5,
                "markPrice": 60100,
                "liquidationPrice": 54000,
            }
        ]
        adapter = await make_gateio_adapter(fake)

        positions = await adapter.fetch_positions()

        assert len(positions) == 1
        position = positions[0]
        assert position.symbol == "BTC/USDT:USDT"
        assert position.side is PositionSide.LONG
        assert position.qty == Decimal(100) * Decimal("0.0001")
        assert position.entry_price == Decimal(60000)
        assert position.leverage == 10
        assert position.unrealized_pnl == Decimal("12.5")
        assert position.mark_price == Decimal(60100)
        assert position.liquidation_price == Decimal(54000)

    async def test_short_side_is_mapped_correctly(self) -> None:
        fake = FakeAuthedExchange()
        fake._positions = [
            {"symbol": "BTC/USDT:USDT", "side": "short", "contracts": 5, "entryPrice": 1, "leverage": 1}
        ]
        adapter = await make_gateio_adapter(fake)

        positions = await adapter.fetch_positions()

        assert positions[0].side is PositionSide.SHORT

    async def test_zero_size_positions_are_filtered_out(self) -> None:
        """ccxt 的 fetchPositions 通常返回全部合约(含没有仓位的),不筛掉
        这些会让调用方误以为账户在几十个合约上都有仓位。"""
        fake = FakeAuthedExchange()
        fake._positions = [
            {"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 0, "entryPrice": 0, "leverage": 1}
        ]
        adapter = await make_gateio_adapter(fake)

        assert await adapter.fetch_positions() == []

    async def test_missing_mark_price_is_none_not_zero(self) -> None:
        fake = FakeAuthedExchange()
        fake._positions = [
            {"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 1, "entryPrice": 1, "leverage": 1}
        ]
        adapter = await make_gateio_adapter(fake)

        assert (await adapter.fetch_positions())[0].mark_price is None

    async def test_missing_liquidation_price_is_none_not_zero(self) -> None:
        fake = FakeAuthedExchange()
        fake._positions = [
            {"symbol": "BTC/USDT:USDT", "side": "long", "contracts": 1, "entryPrice": 1, "leverage": 1}
        ]
        adapter = await make_gateio_adapter(fake)

        assert (await adapter.fetch_positions())[0].liquidation_price is None


class TestAccountLevelConfig:
    async def test_set_position_mode_forwards_the_flag(self) -> None:
        fake = FakeAuthedExchange()
        adapter = await make_gateio_adapter(fake)

        await adapter.set_position_mode(False)

        assert fake.position_mode_calls == [False]

    async def test_set_margin_mode_forwards_the_ccxt_string_value(self) -> None:
        fake = FakeAuthedExchange()
        adapter = await make_gateio_adapter(fake)

        await adapter.set_margin_mode("BTC/USDT:USDT", MarginMode.ISOLATED)

        assert fake.margin_mode_calls == [("isolated", "BTC/USDT:USDT")]

    async def test_set_leverage_forwards_symbol_and_value(self) -> None:
        fake = FakeAuthedExchange()
        adapter = await make_gateio_adapter(fake)

        await adapter.set_leverage("BTC/USDT:USDT", 20)

        assert fake.leverage_calls == [(20, "BTC/USDT:USDT")]
