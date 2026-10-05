"""OKX 适配器测试(功能 #8)。

Fixture 是 2026-08-16 从 OKX 公开端点抓下来的真实响应(经 CCXT 的
`load_markets`/`fetch_market_leverage_tiers`/`fetch_funding_rates`),
不是手写的样本——这个适配器要解决的问题全都来自真实 payload 的形状
(`ctVal` 张数语义、`listTime` vs `contTdSwTime`、没有速算额字段),
手写样本会把这些问题一起抹掉。
"""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.domain.enums import InstrumentStatus, MarginModel
from app.domain.margin import maintenance_margin
from app.exchanges.base import ExchangeAdapter
from app.exchanges.okx import OkxAdapter
from app.exchanges.retention import DataKind

FIXTURES = Path(__file__).parent / "fixtures"
BTC = "BTC/USDT:USDT"
DOGE = "DOGE/USDT:USDT"


def _assert_protocol_conformance(adapter: OkxAdapter) -> ExchangeAdapter:
    """静态断言:OkxAdapter 满足 ExchangeAdapter 协议(由 mypy 校验)。"""
    return adapter


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


class FakeOkx:
    """只实现本测试用到的方法。"""

    def __init__(self) -> None:
        self.markets = load("okx_markets.json")
        self.tiers = load("okx_leverage_tiers.json")
        self.rates = load("okx_funding_rates.json")
        self.apiKey: str | None = None
        self.secret: str | None = None
        self.password: str | None = None
        self.sandbox = False

    async def load_markets(self) -> dict[str, Any]:
        return self.markets

    async def fetch_funding_rates(self) -> dict[str, Any]:
        return self.rates

    async def fetch_market_leverage_tiers(self, symbol: str) -> list[dict[str, Any]]:
        return self.tiers

    def set_sandbox_mode(self, enabled: bool) -> None:
        self.sandbox = enabled


@pytest.fixture
def adapter() -> OkxAdapter:
    return OkxAdapter(exchange=FakeOkx())


class TestInstruments:
    async def test_exchange_name_is_the_stable_identifier(self, adapter: OkxAdapter) -> None:
        assert adapter.name == "okx"

    async def test_contract_size_comes_from_ctval(self, adapter: OkxAdapter) -> None:
        """`ctVal` 是每张对应的标的数量,不是 1——这是 OKX 与 Binance/Bybit
        最根本的形态差异。"""
        by_symbol = {i.symbol: i for i in await adapter.fetch_instruments()}
        assert by_symbol[BTC].contract_size == Decimal("0.01")
        assert by_symbol[DOGE].contract_size == Decimal(1000)

    async def test_qty_step_is_expressed_in_base_units_not_contracts(
        self, adapter: OkxAdapter
    ) -> None:
        """对外一律以标的数量表达(AD-2):`lotSz`(张)× `ctVal` 才是
        标的数量意义上的最小变动。BTC:0.01 张 × 0.01 币 = 0.0001 币。"""
        by_symbol = {i.symbol: i for i in await adapter.fetch_instruments()}
        assert by_symbol[BTC].qty_step == Decimal("0.0001")

    async def test_listed_at_uses_list_time_not_the_continuous_trading_switch(
        self, adapter: OkxAdapter
    ) -> None:
        """**ccxt 的 `created` 取的是 `contTdSwTime`,不是上市时刻。** BTC 上
        两者差一年多;用错的话 point-in-time 标的池会在那一年多里凭空少掉
        这个合约。"""
        by_symbol = {i.symbol: i for i in await adapter.fetch_instruments()}
        listed = by_symbol[BTC].listed_at
        assert listed == datetime.fromtimestamp(1573557408.0, tz=UTC)
        assert listed.year == 2019, "不是 ccxt 给的 2021(contTdSwTime)"

    async def test_funding_interval_comes_from_the_funding_endpoint(
        self, adapter: OkxAdapter
    ) -> None:
        """合约元数据里没有这个字段,只能由资金费端点两次结算时刻之差推出。"""
        by_symbol = {i.symbol: i for i in await adapter.fetch_instruments()}
        assert by_symbol[BTC].funding_interval_hours == 8

    async def test_live_state_maps_to_trading(self, adapter: OkxAdapter) -> None:
        assert all(i.status is InstrumentStatus.TRADING for i in await adapter.fetch_instruments())

    async def test_preopen_is_trading_not_delisted(self, adapter: OkxAdapter) -> None:
        """尚未开盘的新合约错标成 DELISTED 会让它被永久排除在标的池之外
        ——与 Binance 的 `PENDING_TRADING` 同一个坑。"""
        fake = FakeOkx()
        fake.markets[BTC]["info"]["state"] = "preopen"
        instruments = await OkxAdapter(exchange=fake).fetch_instruments()
        btc = next(i for i in instruments if i.symbol == BTC)
        assert btc.status is InstrumentStatus.TRADING

    async def test_suspend_is_delisted(self, adapter: OkxAdapter) -> None:
        fake = FakeOkx()
        fake.markets[BTC]["info"]["state"] = "suspend"
        instruments = await OkxAdapter(exchange=fake).fetch_instruments()
        btc = next(i for i in instruments if i.symbol == BTC)
        assert btc.status is InstrumentStatus.DELISTED

    async def test_margin_model_is_risk_limit(self, adapter: OkxAdapter) -> None:
        by_symbol = {i.symbol: i for i in await adapter.fetch_instruments()}
        assert by_symbol[BTC].margin_model is MarginModel.RISK_LIMIT


class TestMarginTiers:
    async def test_maintenance_amount_is_zero_for_every_tier(self, adapter: OkxAdapter) -> None:
        """**OKX 没有速算额。**

        通用实现会由"分段函数必须连续"反推一个速算额;对 OKX 那个推导不
        成立——它的维持保证金就是 `名义价值 × mmr(所处档位)`,在边界处
        跳变本身就是定义。硬推等于凭空减掉一笔不存在的维持保证金,让强平
        比现实来得更晚。
        """
        await adapter.fetch_instruments()
        tiers = await adapter.fetch_margin_tiers(BTC)
        assert tiers, "档位表不该为空"
        assert all(t.maintenance_amount == Decimal(0) for t in tiers)

    async def test_tiers_are_ascending_and_cover_from_zero(self, adapter: OkxAdapter) -> None:
        await adapter.fetch_instruments()
        tiers = await adapter.fetch_margin_tiers(BTC)
        assert tiers[0].notional_floor == Decimal(0)
        caps = [t.notional_cap for t in tiers]
        assert caps == sorted(caps)

    async def test_maintenance_margin_is_plain_rate_times_notional(
        self, adapter: OkxAdapter
    ) -> None:
        """速算额为 0 时,内核的通用公式退化成 OKX 的形式——内核因此不需要
        知道这个差异(AD-2)。"""
        await adapter.fetch_instruments()
        tiers = await adapter.fetch_margin_tiers(BTC)
        first = tiers[0]
        notional = first.notional_cap / 2
        assert maintenance_margin(tiers, notional) == notional * first.maintenance_margin_rate


class TestOrderQuantity:
    """**这一组是整个适配器最要紧的地方。** 传错单位不会报错,只会让仓位
    大小差一个 `ctVal` 倍——DOGE 上是 1000 倍。"""

    async def test_order_amount_is_converted_to_contracts(self, adapter: OkxAdapter) -> None:
        await adapter.fetch_instruments()
        # 1 个 BTC = 100 张(每张 0.01 币)
        assert adapter._to_exchange_amount(BTC, Decimal(1)) == Decimal(100)

    async def test_doge_shows_the_magnitude_of_getting_it_wrong(
        self, adapter: OkxAdapter
    ) -> None:
        await adapter.fetch_instruments()
        # 10000 个 DOGE = 10 张(每张 1000 个)。原样传 10000 就是 1000 倍仓位。
        assert adapter._to_exchange_amount(DOGE, Decimal(10_000)) == Decimal(10)

    async def test_round_trip_through_contracts_preserves_quantity(
        self, adapter: OkxAdapter
    ) -> None:
        await adapter.fetch_instruments()
        qty = Decimal("2.5")
        assert adapter.from_contracts(BTC, adapter.to_contracts(BTC, qty)) == qty


class TestAuthenticated:
    def test_passphrase_is_applied_as_the_third_credential(self) -> None:
        """OKX 是四家里唯一需要第三要素的——没传就不写,写了要真的生效。"""
        fake = FakeOkx()
        adapter = OkxAdapter(exchange=fake)
        adapter._apply_credentials(
            api_key="k", api_secret="s", testnet=True, passphrase="pp"
        )
        assert fake.apiKey == "k"
        assert fake.secret == "s"
        assert fake.password == "pp"

    def test_no_passphrase_leaves_the_field_untouched(self) -> None:
        fake = FakeOkx()
        adapter = OkxAdapter(exchange=fake)
        adapter._apply_credentials(api_key="k", api_secret="s", testnet=True)
        assert fake.password is None

    def test_testnet_really_switches_to_sandbox(self) -> None:
        """这是"实盘开发阶段只对测试网验证"这条硬约束在代码里的强制执行点。"""
        fake = FakeOkx()
        OkxAdapter(exchange=fake)._apply_credentials(
            api_key="k", api_secret="s", testnet=True
        )
        assert fake.sandbox is True


class TestRetention:
    """**两条边界都是"不报错、只是少给"的类型**,不声明的话回填会照单全收
    地请求一年、拿回三个月,然后报告"完成"。"""

    def test_funding_rate_is_capped_at_about_three_months(self, adapter: OkxAdapter) -> None:
        window = adapter.retention(DataKind.FUNDING_RATE)
        assert window.limit == timedelta(days=90)
        assert "静默" in (window.reason or ""), "理由里要写明它不报错"

    def test_open_interest_is_capped_at_thirty_days(self, adapter: OkxAdapter) -> None:
        window = adapter.retention(DataKind.OPEN_INTEREST)
        assert window.limit == timedelta(days=30)

    def test_klines_are_not_capped(self, adapter: OkxAdapter) -> None:
        """实测回溯 1500 天正常,没有观察到限制——不该编一个假的上限。"""
        assert adapter.retention(DataKind.KLINE, "1h").limit is None

    def test_a_request_beyond_the_window_gets_clamped_and_reported(
        self, adapter: OkxAdapter
    ) -> None:
        """钳制必须能被调用方看见:回填报告靠 `clamp` 的第二个返回值决定
        要不要把这一行印进"实际起点晚于请求起点"的警示区。"""
        now = datetime(2026, 8, 16, tzinfo=UTC)
        effective, clamped = adapter.retention(DataKind.FUNDING_RATE).clamp(
            now - timedelta(days=400), now
        )
        assert clamped is True
        assert effective == now - timedelta(days=90)
