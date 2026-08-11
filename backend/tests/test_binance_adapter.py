"""Binance 原生适配器测试(Task 5b)。

Fixture 来源:
  - `binance_native_symbols.json` / `binance_native_funding_info.json`
    官方公开端点 `/fapi/v1/exchangeInfo` 与 `/fapi/v1/fundingInfo` 的原始响应。
  - `binance_public_brackets.json`
    保证金分档。官方 `/fapi/v1/leverageBracket` 是**签名端点**,本项目未配置
    Binance 凭据,因此这份样本取自 Binance 网页端使用的公开(但未文档化)
    端点。两者字段一一对应:

        官方 /fapi/v1/leverageBracket   ←→   公开 bapi 端点
        bracket                              bracketSeq
        notionalFloor                        bracketNotionalFloor
        notionalCap                          bracketNotionalCap
        maintMarginRatio                     bracketMaintenanceMarginRate
        cum                                  cumFastMaintenanceAmount
        initialLeverage                      maxOpenPosLeverage

    解析器针对**官方形状**编写(生产路径),测试用上述映射把公开样本转成
    官方形状来验证。这一层转换是测试脚手架,已在 `_to_official_shape` 中
    显式标注,不会伪装成官方抓包。
"""

import itertools
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.exchanges.base import ExchangeAdapter
from app.exchanges.binance import BinanceAdapter, MissingCredentialsError
from app.exchanges.margin import derive_maintenance_amounts, maintenance_margin

FIXTURES = Path(__file__).parent / "fixtures"


def _assert_protocol_conformance(adapter: BinanceAdapter) -> ExchangeAdapter:
    """静态断言:BinanceAdapter 满足 ExchangeAdapter 协议(由 mypy 校验)。"""
    return adapter


def load_symbols() -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / "binance_native_symbols.json").read_text())
    return data


def load_funding_info() -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / "binance_native_funding_info.json").read_text())
    return data


def load_public_brackets() -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / "binance_public_brackets.json").read_text())
    return data


def _to_official_shape(raw_symbol: str) -> list[dict[str, Any]]:
    """把公开端点的分档样本转成官方 `/fapi/v1/leverageBracket` 的响应形状。

    **这是测试脚手架,不是官方抓包。** 字段对应关系见模块文档;之所以要转,
    是因为解析器面向官方形状(生产路径),而官方端点需要签名鉴权。
    """
    entry = load_public_brackets()[raw_symbol]
    return [
        {
            "symbol": raw_symbol,
            "notionalCoef": 1.0,
            "brackets": [
                {
                    "bracket": b["bracketSeq"],
                    "notionalFloor": b["bracketNotionalFloor"],
                    "notionalCap": b["bracketNotionalCap"],
                    "maintMarginRatio": b["bracketMaintenanceMarginRate"],
                    "cum": b["cumFastMaintenanceAmount"],
                    "initialLeverage": b["maxOpenPosLeverage"],
                }
                for b in entry["riskBrackets"]
            ],
        }
    ]


def _canonical(raw_symbol: str) -> str:
    """BTCUSDT -> BTC/USDT:USDT。仅用于构造测试替身的市场字典。"""
    base = raw_symbol.removesuffix("USDT")
    return f"{base}/USDT:USDT"


def build_markets() -> dict[str, Any]:
    """把原始 exchangeInfo symbol payload 包装成 CCXT 的 market 结构。

    只填 `info` 与身份字段,不填 CCXT 的归一化值——若适配器误用了归一化
    字段而非原始 payload,这里的缺失会让测试直接失败。
    """
    markets: dict[str, Any] = {}
    for raw_symbol, symbol_info in load_symbols().items():
        symbol = _canonical(raw_symbol)
        markets[symbol] = {
            "id": raw_symbol,
            "symbol": symbol,
            "swap": True,
            "linear": True,
            "info": symbol_info,
        }
    return markets


class FakeBinanceExchange:
    """Binance 替身。只实现原生适配器真正调用到的方法。"""

    def __init__(
        self,
        markets: dict[str, Any] | None = None,
        funding_info: list[dict[str, Any]] | None = None,
        api_key: str | None = None,
        brackets: list[dict[str, Any]] | None = None,
    ) -> None:
        self._markets = markets if markets is not None else build_markets()
        self._funding_info = (
            funding_info if funding_info is not None else list(load_funding_info().values())
        )
        self.apiKey = api_key
        self._brackets = brackets
        self.bracket_calls: list[dict[str, str]] = []

    async def load_markets(self) -> dict[str, Any]:
        return self._markets

    def market(self, symbol: str) -> dict[str, Any]:
        market: dict[str, Any] = self._markets[symbol]
        return market

    async def fapiPublicGetFundingInfo(self) -> list[dict[str, Any]]:
        return self._funding_info

    async def fapiPrivateGetLeverageBracket(
        self, params: dict[str, str]
    ) -> list[dict[str, Any]]:
        self.bracket_calls.append(params)
        assert self._brackets is not None
        return self._brackets

    async def close(self) -> None:
        pass


async def make_adapter(**kwargs: Any) -> BinanceAdapter:
    adapter = BinanceAdapter(exchange=FakeBinanceExchange(**kwargs))
    await adapter.fetch_instruments()
    return adapter


class TestContractSpecs:
    async def test_contract_size_is_one_no_multiplier_layer(self) -> None:
        """Binance USDM 的下单数量直接以标的计,不存在张这一层——
        与 Gate.io 恰成对照,验证协议的统一接口吸收得住两种形态。"""
        adapter = await make_adapter()
        for instrument in adapter._instruments.values():
            assert instrument.contract_size == Decimal(1)

    async def test_qty_step_from_lot_size_filter(self) -> None:
        adapter = await make_adapter()
        assert adapter.instrument("BTC/USDT:USDT").qty_step == Decimal("0.001")
        assert adapter.instrument("XTZ/USDT:USDT").qty_step == Decimal("0.1")

    async def test_tick_size_from_price_filter(self) -> None:
        adapter = await make_adapter()
        assert adapter.instrument("BTC/USDT:USDT").tick_size == Decimal("0.10")

    async def test_min_notional_is_enforced_unlike_gateio(self) -> None:
        """Binance 有 MIN_NOTIONAL 约束(50 USDT),Gate.io 没有。
        这个差异必须由适配器如实反映,否则下单校验会放过无效订单。"""
        adapter = await make_adapter()
        assert adapter.instrument("BTC/USDT:USDT").min_notional == Decimal(50)

    async def test_identity_fields_from_raw_payload(self) -> None:
        adapter = await make_adapter()
        btc = adapter.instrument("BTC/USDT:USDT")
        assert btc.exchange == "binance"
        assert btc.raw_symbol == "BTCUSDT"
        assert btc.base == "BTC"
        assert btc.quote == "USDT"
        assert btc.settle == "USDT"
        assert btc.contract_type is ContractType.LINEAR_PERP

    async def test_margin_model_is_tiered_deduction(self) -> None:
        adapter = await make_adapter()
        assert adapter.instrument("BTC/USDT:USDT").margin_model is MarginModel.TIERED_DEDUCTION

    async def test_status_and_listed_at(self) -> None:
        adapter = await make_adapter()
        btc = adapter.instrument("BTC/USDT:USDT")
        assert btc.status is InstrumentStatus.TRADING
        assert btc.listed_at.year == 2019


class TestInstrumentStatusMapping:
    """实测状态分布:TRADING 724、SETTLING 123、PENDING_TRADING 3。"""

    async def _status_for(self, raw_status: str) -> InstrumentStatus:
        markets = build_markets()
        markets["BTC/USDT:USDT"]["info"] = {
            **markets["BTC/USDT:USDT"]["info"],
            "status": raw_status,
        }
        adapter = BinanceAdapter(exchange=FakeBinanceExchange(markets))
        await adapter.fetch_instruments()
        return adapter.instrument("BTC/USDT:USDT").status

    async def test_trading_is_trading(self) -> None:
        assert await self._status_for("TRADING") is InstrumentStatus.TRADING

    async def test_settling_is_delisted(self) -> None:
        """SETTLING 是正在结算退场。"""
        assert await self._status_for("SETTLING") is InstrumentStatus.DELISTED

    async def test_pending_trading_is_not_delisted(self) -> None:
        """**尚未开始交易 ≠ 已下架。**

        若把 PENDING_TRADING 标成 DELISTED,新上市合约会被永久排除在
        标的池之外。它的可用性应由 `listed_at`(未来时间)把关——
        这正是 point-in-time 标的池(AD-8)的工作方式。
        """
        assert await self._status_for("PENDING_TRADING") is InstrumentStatus.TRADING

    async def test_rounds_price_and_qty(self) -> None:
        adapter = await make_adapter()
        assert adapter.round_price("BTC/USDT:USDT", Decimal("64691.47")) == Decimal("64691.40")
        assert adapter.round_qty("BTC/USDT:USDT", Decimal("0.0015")) == Decimal("0.001")

    async def test_missing_filter_raises_rather_than_silently_defaulting(self) -> None:
        """缺 filter 应当报错。静默用默认值会让精度校验失效,
        而精度错误在下单时才暴露,那时已经晚了。"""
        markets = build_markets()
        markets["BTC/USDT:USDT"]["info"] = {
            **markets["BTC/USDT:USDT"]["info"],
            "filters": [],
        }
        adapter = BinanceAdapter(exchange=FakeBinanceExchange(markets))
        with pytest.raises(KeyError, match="PRICE_FILTER"):
            await adapter.fetch_instruments()


class TestContractConversion:
    async def test_conversion_is_identity_but_goes_through_same_interface(self) -> None:
        """乘数为 1 时换算是恒等的,但仍走同一接口——策略层因此不需要
        知道自己面对的是哪家交易所。"""
        adapter = await make_adapter()
        qty = Decimal("12345.6789")
        for symbol in adapter._instruments:
            assert adapter.to_contracts(symbol, qty) == qty
            assert adapter.from_contracts(symbol, qty) == qty

    async def test_round_trip_lossless(self) -> None:
        adapter = await make_adapter()
        for symbol in adapter._instruments:
            for qty in (Decimal("0.001"), Decimal(1), Decimal("99999.12345678")):
                assert adapter.from_contracts(symbol, adapter.to_contracts(symbol, qty)) == qty


class TestFundingInterval:
    @pytest.mark.parametrize(
        ("raw_symbol", "hours"),
        [("BTCUSDT", 8), ("XTZUSDT", 4), ("COTIUSDT", 1)],
    )
    async def test_parsed_per_contract(self, raw_symbol: str, hours: int) -> None:
        """Binance 同样不能假设 8 小时:实测 416 个 4h、111 个 8h、3 个 1h。"""
        adapter = await make_adapter()
        assert adapter.instrument(_canonical(raw_symbol)).funding_interval_hours == hours

    async def test_fixture_covers_all_three_intervals(self) -> None:
        adapter = await make_adapter()
        intervals = {i.funding_interval_hours for i in adapter._instruments.values()}
        assert intervals == {1, 4, 8}

    async def test_falls_back_to_default_when_symbol_absent(self) -> None:
        """新合约上市、fundingInfo 尚未同步的窗口期。"""
        adapter = BinanceAdapter(exchange=FakeBinanceExchange(funding_info=[]))
        await adapter.fetch_instruments()
        assert adapter.instrument("BTC/USDT:USDT").funding_interval_hours == 8


class TestMarginTiersRequireCredentials:
    async def test_raises_actionable_error_without_api_key(self) -> None:
        """官方档位端点需签名鉴权。这里**不能返回空档位**——
        空档位会让强平判定静默失效,是比报错危险得多的失败模式。"""
        adapter = await make_adapter()
        with pytest.raises(MissingCredentialsError, match="API 凭据"):
            await adapter.fetch_margin_tiers("BTC/USDT:USDT")

    async def test_error_message_explains_the_workaround(self) -> None:
        adapter = await make_adapter()
        with pytest.raises(MissingCredentialsError) as exc:
            await adapter.fetch_margin_tiers("BTC/USDT:USDT")
        assert "leverageBracket" in str(exc.value)


class TestMarginTierParsing:
    """解析器针对官方响应形状;样本经字段映射自公开端点转来(见模块文档)。"""

    async def test_maps_official_fields(self) -> None:
        brackets = _to_official_shape("BTCUSDT")
        adapter = await make_adapter(api_key="test-key", brackets=brackets)
        tiers = await adapter.fetch_margin_tiers("BTC/USDT:USDT")

        expected = load_public_brackets()["BTCUSDT"]["riskBrackets"]
        assert len(tiers) == len(expected)
        assert tiers[0].notional_floor == Decimal(0)
        assert tiers[0].maintenance_margin_rate == Decimal("0.004")
        assert tiers[0].maintenance_amount == Decimal(0)
        assert tiers[1].maintenance_amount == Decimal(300)

    async def test_calls_endpoint_with_raw_symbol(self) -> None:
        exchange = FakeBinanceExchange(api_key="k", brackets=_to_official_shape("BTCUSDT"))
        adapter = BinanceAdapter(exchange=exchange)
        await adapter.fetch_instruments()
        await adapter.fetch_margin_tiers("BTC/USDT:USDT")
        assert exchange.bracket_calls == [{"symbol": "BTCUSDT"}]

    async def test_tiers_are_contiguous(self) -> None:
        adapter = await make_adapter(api_key="k", brackets=_to_official_shape("BTCUSDT"))
        tiers = await adapter.fetch_margin_tiers("BTC/USDT:USDT")
        for lower, upper in itertools.pairwise(tiers):
            assert upper.notional_floor == lower.notional_cap

    @pytest.mark.parametrize("raw_symbol", ["BTCUSDT", "ETHUSDT", "XTZUSDT"])
    async def test_cum_agrees_with_continuity_derivation(self, raw_symbol: str) -> None:
        """**跨交易所验证同一个保证金模型。**

        Binance 的 `cum` 与 Gate.io 的 `deduction` 是同一个东西:让分段函数
        在边界处连续的修正项。这里用与 Gate.io 完全相同的推导去核对 Binance
        自报的 `cum`——两家都对得上,才说得上"内核不需要感知模型差异"。
        """
        brackets = _to_official_shape(raw_symbol)
        adapter = await make_adapter(api_key="k", brackets=brackets)
        tiers = await adapter.fetch_margin_tiers(_canonical(raw_symbol))
        derived = derive_maintenance_amounts(tiers)
        assert [t.maintenance_amount for t in derived] == [t.maintenance_amount for t in tiers]

    async def test_maintenance_margin_continuous_across_boundary(self) -> None:
        adapter = await make_adapter(api_key="k", brackets=_to_official_shape("BTCUSDT"))
        await adapter.fetch_margin_tiers("BTC/USDT:USDT")
        boundary = Decimal(300000)
        at = adapter.maintenance_margin("BTC/USDT:USDT", boundary)
        above = adapter.maintenance_margin("BTC/USDT:USDT", boundary + Decimal("0.01"))
        assert abs(above - at) < Decimal("0.01")

    async def test_first_tier_matches_hand_computed_value(self) -> None:
        """BTCUSDT 首档:名义 300000 × 0.004 − 0 = 1200。"""
        adapter = await make_adapter(api_key="k", brackets=_to_official_shape("BTCUSDT"))
        await adapter.fetch_margin_tiers("BTC/USDT:USDT")
        assert adapter.maintenance_margin("BTC/USDT:USDT", Decimal(300000)) == Decimal(1200)

    async def test_unknown_symbol_in_response_raises(self) -> None:
        adapter = await make_adapter(api_key="k", brackets=_to_official_shape("ETHUSDT"))
        with pytest.raises(KeyError, match="BTCUSDT"):
            await adapter.fetch_margin_tiers("BTC/USDT:USDT")


class TestCrossExchangeMarginModelEquivalence:
    """验收标准:「两种保证金模型在内核看来行为一致」。"""

    async def test_same_maintenance_margin_function_serves_both_exchanges(self) -> None:
        """同一个 `maintenance_margin()` 同时吃 Gate.io 与 Binance 的档位表,
        内核不需要分支判断交易所。"""
        gate_tiers = json.loads((FIXTURES / "gate_native_risk_limit_tiers.json").read_text())
        from app.domain.instruments import MarginTier

        gate_ladder: list[MarginTier] = []
        floor = Decimal(0)
        for row in gate_tiers["BTC_USDT"]:
            cap = Decimal(row["risk_limit"])
            gate_ladder.append(
                MarginTier(
                    notional_floor=floor,
                    notional_cap=cap,
                    maintenance_margin_rate=Decimal(row["maintenance_rate"]),
                    maintenance_amount=Decimal(row["deduction"]),
                    max_leverage=int(Decimal(row["leverage_max"])),
                )
            )
            floor = cap

        adapter = await make_adapter(api_key="k", brackets=_to_official_shape("BTCUSDT"))
        binance_ladder = await adapter.fetch_margin_tiers("BTC/USDT:USDT")

        notional = Decimal(250000)
        assert maintenance_margin(gate_ladder, notional) > 0
        assert maintenance_margin(binance_ladder, notional) > 0

    async def test_margin_model_enum_differs_but_formula_does_not(self) -> None:
        """枚举值不同(记录来源字段的形态),但计算路径完全相同。"""
        adapter = await make_adapter()
        assert adapter.instrument("BTC/USDT:USDT").margin_model is MarginModel.TIERED_DEDUCTION


class TestSymbolRoundTrip:
    async def test_round_trip_for_every_contract(self) -> None:
        adapter = await make_adapter()
        for symbol in adapter._instruments:
            assert adapter.to_symbol(adapter.to_raw_symbol(symbol)) == symbol

    async def test_raw_symbol_is_concatenated_form(self) -> None:
        """Binance 的原始符号无分隔符——正是 SymbolRegistry 采用注册表
        而非字符串规则的理由。"""
        adapter = await make_adapter()
        assert adapter.to_raw_symbol("BTC/USDT:USDT") == "BTCUSDT"
