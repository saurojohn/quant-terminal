"""Bybit 适配器测试(功能 #8)。

Fixture 是 2026-08-16 从 Bybit 公开端点抓下来的真实响应(经 CCXT 的
`load_markets`/`fetch_market_leverage_tiers`)。

与 `test_okx_adapter.py` 恰成一组对照:Bybit 的 `contractSize` 恒为 1、
下单以标的计,OKX 以张计。两边各有一条测试专门钉住这个分歧,因为它是
四个适配器里唯一"写错了不报错、只是仓位差几个数量级"的地方。
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.domain.enums import InstrumentStatus
from app.domain.margin import maintenance_margin
from app.exchanges.base import ExchangeAdapter
from app.exchanges.bybit import BybitAdapter
from app.exchanges.retention import DataKind

FIXTURES = Path(__file__).parent / "fixtures"
BTC = "BTC/USDT:USDT"


def _assert_protocol_conformance(adapter: BybitAdapter) -> ExchangeAdapter:
    """静态断言:BybitAdapter 满足 ExchangeAdapter 协议(由 mypy 校验)。"""
    return adapter


def load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


class FakeBybit:
    def __init__(self) -> None:
        self.markets = load("bybit_markets.json")
        self.tiers = load("bybit_leverage_tiers.json")
        self.apiKey: str | None = None
        self.secret: str | None = None
        self.password: str | None = None
        self.sandbox = False

    async def load_markets(self) -> dict[str, Any]:
        return self.markets

    async def fetch_market_leverage_tiers(self, symbol: str) -> list[dict[str, Any]]:
        return self.tiers

    def set_sandbox_mode(self, enabled: bool) -> None:
        self.sandbox = enabled


@pytest.fixture
def adapter() -> BybitAdapter:
    return BybitAdapter(exchange=FakeBybit())


class TestInstruments:
    async def test_exchange_name_is_the_stable_identifier(self, adapter: BybitAdapter) -> None:
        assert adapter.name == "bybit"

    async def test_every_contract_size_is_one(self, adapter: BybitAdapter) -> None:
        """Bybit 没有合约乘数这一层——下单数量直接以标的计。"""
        assert all(i.contract_size == Decimal(1) for i in await adapter.fetch_instruments())

    async def test_funding_interval_is_read_as_minutes_not_seconds(
        self, adapter: BybitAdapter
    ) -> None:
        """**`fundingInterval` 的单位是分钟。**

        通用实现读的是 `info.funding_interval`(Gate.io 的蛇形字段名、单位
        秒),在 Bybit 的 payload 里根本不存在,于是一路走到"取不到就返回
        8"的兜底。抓下来的四个合约恰好都是 8 小时,所以**只测它们区分不出
        实现对错**——必须用一个 4 小时的合约,那才是两条路径分岔的地方
        (实测 718 个合约里 371 个是 4 小时,这不是边缘情况)。
        """
        fake = FakeBybit()
        fake.markets[BTC]["info"]["fundingInterval"] = 240
        instruments = await BybitAdapter(exchange=fake).fetch_instruments()
        assert next(i for i in instruments if i.symbol == BTC).funding_interval_hours == 4

    async def test_eight_hour_contracts_are_read_correctly_too(
        self, adapter: BybitAdapter
    ) -> None:
        """抓下来的四个合约的真实值(480 分钟 = 8 小时)。"""
        by_symbol = {i.symbol: i for i in await adapter.fetch_instruments()}
        assert by_symbol[BTC].funding_interval_hours == 8

    async def test_a_missing_field_falls_back_rather_than_crashing(self) -> None:
        """新合约上市、字段还没同步的窗口期不该让整批解析失败。"""
        fake = FakeBybit()
        del fake.markets[BTC]["info"]["fundingInterval"]
        instruments = await BybitAdapter(exchange=fake).fetch_instruments()
        assert next(i for i in instruments if i.symbol == BTC).funding_interval_hours == 8

    async def test_min_notional_comes_from_the_lot_size_filter(
        self, adapter: BybitAdapter
    ) -> None:
        """ccxt 没把它映射到 `limits.cost.min`(实测为 None)——不取原始字段
        的话最小名义价值会被当成"无此约束",下单校验就放过了必被拒的小单。"""
        by_symbol = {i.symbol: i for i in await adapter.fetch_instruments()}
        assert by_symbol[BTC].min_notional == Decimal(5)

    async def test_trading_status_maps_through(self, adapter: BybitAdapter) -> None:
        assert all(
            i.status is InstrumentStatus.TRADING for i in await adapter.fetch_instruments()
        )

    async def test_prelaunch_is_trading_not_delisted(self) -> None:
        """尚未开盘的新合约错标成 DELISTED 会让它被永久排除在标的池之外。"""
        fake = FakeBybit()
        fake.markets[BTC]["info"]["status"] = "PreLaunch"
        instruments = await BybitAdapter(exchange=fake).fetch_instruments()
        assert next(i for i in instruments if i.symbol == BTC).status is InstrumentStatus.TRADING

    async def test_closed_is_delisted(self) -> None:
        fake = FakeBybit()
        fake.markets[BTC]["info"]["status"] = "Closed"
        instruments = await BybitAdapter(exchange=fake).fetch_instruments()
        assert next(i for i in instruments if i.symbol == BTC).status is InstrumentStatus.DELISTED

    async def test_an_unknown_new_status_defaults_to_trading(self) -> None:
        """名单写的是"哪些算下架",其余一律 TRADING——把没见过的新状态误判为
        下架的代价,比误判为在交易大得多。"""
        fake = FakeBybit()
        fake.markets[BTC]["info"]["status"] = "SomeFutureStatus"
        instruments = await BybitAdapter(exchange=fake).fetch_instruments()
        assert next(i for i in instruments if i.symbol == BTC).status is InstrumentStatus.TRADING


class TestMarginTiers:
    async def test_maintenance_amount_uses_the_exchange_reported_deduction(
        self, adapter: BybitAdapter
    ) -> None:
        """Bybit 自报 `mmDeduction`,就用自报值——推导只在交易所不给时才是
        必要的妥协。"""
        await adapter.fetch_instruments()
        tiers = await adapter.fetch_margin_tiers(BTC)
        assert tiers[0].maintenance_amount == Decimal(0), "第一档速算额恒为 0"
        assert tiers[1].maintenance_amount == Decimal(1200)

    async def test_first_tier_empty_string_deduction_becomes_zero(
        self, adapter: BybitAdapter
    ) -> None:
        """实测第一档的 `mmDeduction` 是**空字符串**而不是 "0"。"""
        raw_first = load("bybit_leverage_tiers.json")[0]
        assert raw_first["info"]["mmDeduction"] == ""
        await adapter.fetch_instruments()
        assert (await adapter.fetch_margin_tiers(BTC))[0].maintenance_amount == Decimal(0)

    async def test_deduction_makes_the_function_continuous_at_the_boundary(
        self, adapter: BybitAdapter
    ) -> None:
        """速算额存在的唯一目的就是这条恒等式。用真实档位验证:
        2,000,000 × 0.5% == 2,000,000 × 0.56% − 1200 == 10,000。"""
        await adapter.fetch_instruments()
        tiers = await adapter.fetch_margin_tiers(BTC)
        boundary = tiers[0].notional_cap
        from_below = boundary * tiers[0].maintenance_margin_rate - tiers[0].maintenance_amount
        from_above = boundary * tiers[1].maintenance_margin_rate - tiers[1].maintenance_amount
        assert from_below == from_above
        assert maintenance_margin(tiers, boundary) == from_below


class TestOrderQuantity:
    """与 OKX 那一组对照着看。"""

    async def test_order_amount_is_passed_through_unchanged(
        self, adapter: BybitAdapter
    ) -> None:
        """**Bybit 刻意不覆盖 `_to_exchange_amount`。** "没有覆盖"和"忘了
        覆盖"在代码里长得一模一样,这条测试是两者之间唯一的区别。"""
        await adapter.fetch_instruments()
        assert adapter._to_exchange_amount(BTC, Decimal("1.5")) == Decimal("1.5")

    async def test_contract_conversion_is_the_identity(self, adapter: BybitAdapter) -> None:
        await adapter.fetch_instruments()
        assert adapter.to_contracts(BTC, Decimal("2.5")) == Decimal("2.5")


class TestAuthenticated:
    def test_credentials_are_applied(self) -> None:
        fake = FakeBybit()
        BybitAdapter(exchange=fake)._apply_credentials(
            api_key="k", api_secret="s", testnet=True
        )
        assert (fake.apiKey, fake.secret, fake.sandbox) == ("k", "s", True)

    def test_passphrase_is_accepted_but_unused_by_this_exchange(self) -> None:
        """统一签名让工厂不必按交易所分支;Bybit 不需要第三要素,但传了也
        不该报错。"""
        adapter = BybitAdapter.authenticated(
            api_key="k", api_secret="s", testnet=True, passphrase="ignored"
        )
        assert adapter.name == "bybit"


class TestRetention:
    async def test_nothing_is_capped(self, adapter: BybitAdapter) -> None:
        """2026-08-16 实测:K线/资金费率/持仓量都能回溯 200 天以上,没有观察
        到边界——**所以这里不声明限制**。编一个"看起来安全"的上限会让回填
        白白少拉几个月的数据,而那种损失同样是静默的。

        持仓量最初看起来只有 8 天,追查后确认是分页假象(区间宽于单次上限
        时 Bybit 返回最新一段),不是保留期限制;真正的应对在
        `app/services/backfill.py` 的窗口收窄逻辑,不在这里。
        """
        for kind in (DataKind.KLINE, DataKind.FUNDING_RATE, DataKind.OPEN_INTEREST):
            assert adapter.retention(kind, "1h").limit is None, kind
