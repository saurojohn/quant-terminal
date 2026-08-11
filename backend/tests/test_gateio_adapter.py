"""Gate.io 原生适配器测试(Task 5)★★。

Fixture 来自 Gate.io 官方 API 的**原始 payload**(带 `X-Gate-Size-Decimal` 头),
不是 CCXT 归一化后的产物 —— 见 tests/fixtures/gate_native_*.json。

样本刻意覆盖:
  - 小数张(ETH/SOL/XRP/ARIA)与整数张(BTC/2Z/CXMT/AKE)
  - 资金费 8h / 4h / 1h 三种周期
  - 合约乘数从 0.0001 到 1000,横跨 7 个数量级
"""

import itertools
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.exchanges.base import ExchangeAdapter
from app.exchanges.gateio import SIZE_DECIMAL_HEADER, GateioAdapter
from app.exchanges.margin import derive_maintenance_amounts

FIXTURES = Path(__file__).parent / "fixtures"


def _assert_protocol_conformance(adapter: GateioAdapter) -> ExchangeAdapter:
    """静态断言:GateioAdapter 满足 ExchangeAdapter 协议(由 mypy 校验)。"""
    return adapter


def load_contracts() -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / "gate_native_contracts.json").read_text())
    return data


def load_tiers() -> dict[str, list[dict[str, Any]]]:
    data: dict[str, list[dict[str, Any]]] = json.loads(
        (FIXTURES / "gate_native_risk_limit_tiers.json").read_text()
    )
    return data


def _canonical(raw_name: str) -> str:
    """BTC_USDT -> BTC/USDT:USDT。仅用于构造测试替身的市场字典。"""
    base, quote = raw_name.split("_")
    return f"{base}/{quote}:{quote}"


def build_markets() -> dict[str, Any]:
    """把原始合约 payload 包装成 CCXT 的 market 结构。

    只填 `info`(原始 payload)与身份字段——适配器所有精度敏感的解析都只读
    `info`,若它误用了 CCXT 的归一化字段,这里的缺失会让测试直接失败。
    """
    markets: dict[str, Any] = {}
    for raw_name, contract in load_contracts().items():
        symbol = _canonical(raw_name)
        base, quote = raw_name.split("_")
        markets[symbol] = {
            "id": raw_name,
            "symbol": symbol,
            "base": base,
            "quote": quote,
            "settle": quote,
            "swap": True,
            "linear": True,
            "info": contract,
        }
    return markets


class FakeGateExchange:
    """Gate.io 替身。只实现原生适配器真正调用到的方法。"""

    def __init__(self, markets: dict[str, Any] | None = None) -> None:
        self._markets = markets if markets is not None else build_markets()
        self._tiers = load_tiers()
        self.headers: dict[str, str] = {"X-Gate-Channel-Id": "ccxt"}
        self.tier_calls: list[dict[str, str]] = []
        self.contract_stats_calls: list[dict[str, Any]] = []

    async def public_futures_get_settle_contract_stats(
        self, params: dict[str, Any]
    ) -> list[dict[str, Any]]:
        self.contract_stats_calls.append(params)
        # 取自真实响应:open_interest 以张计。
        return [
            {
                "time": 1785992400,
                "open_interest": 702367320,
                "open_interest_usd": "4555435035.0756",
            }
        ]

    async def load_markets(self) -> dict[str, Any]:
        return self._markets

    def market(self, symbol: str) -> dict[str, Any]:
        market: dict[str, Any] = self._markets[symbol]
        return market

    async def public_futures_get_settle_risk_limit_tiers(
        self, params: dict[str, str]
    ) -> list[dict[str, Any]]:
        self.tier_calls.append(params)
        return self._tiers[params["contract"]]

    async def close(self) -> None:
        pass


async def make_adapter() -> GateioAdapter:
    adapter = GateioAdapter(exchange=FakeGateExchange())
    await adapter.fetch_instruments()
    return adapter


class TestSizeDecimalHeader:
    def test_header_is_set_on_real_exchange(self) -> None:
        """不发这个头,Gate.io 会把小数张合约的 order_size_min 静默截断成 0。
        是**截断而非报错**,所以必须在构造时就带上。"""
        adapter = GateioAdapter()
        assert adapter._exchange.headers["X-Gate-Size-Decimal"] == "1"

    def test_header_does_not_clobber_ccxt_own_headers(self) -> None:
        adapter = GateioAdapter()
        assert "X-Gate-Channel-Id" in adapter._exchange.headers

    def test_header_constant(self) -> None:
        assert SIZE_DECIMAL_HEADER == {"X-Gate-Size-Decimal": "1"}


class TestContractSizeAndConversion:
    """合约乘数是全项目最致命的数量级错误来源(DESIGN.md AD-2)。"""

    @pytest.mark.parametrize(
        ("raw_name", "expected"),
        [
            ("BTC_USDT", "0.0001"),
            ("ETH_USDT", "0.01"),
            ("SOL_USDT", "1"),
            ("XRP_USDT", "10"),
            ("ARIA_USDT", "100"),
            ("AKE_USDT", "1000"),
        ],
    )
    async def test_quanto_multiplier_parsed_from_raw_payload(
        self, raw_name: str, expected: str
    ) -> None:
        adapter = await make_adapter()
        instrument = adapter.instrument(_canonical(raw_name))
        assert instrument.contract_size == Decimal(expected)

    async def test_fixture_spans_seven_orders_of_magnitude(self) -> None:
        """守护样本本身:若 fixture 退化成只剩相近的乘数,上面的参数化测试
        就失去了它要防的那类错误。"""
        adapter = await make_adapter()
        sizes = {i.contract_size for i in adapter._instruments.values()}
        assert min(sizes) == Decimal("0.0001")
        assert max(sizes) == Decimal(1000)

    async def test_round_trip_is_lossless_for_every_contract(self) -> None:
        """property test:任意合约与数量,from_contracts(to_contracts(q)) == q。"""
        adapter = await make_adapter()
        quantities = [
            Decimal("0.001"),
            Decimal(1),
            Decimal("12345.6789"),
            Decimal("0.00000001"),
            Decimal(1_000_000),
        ]
        for symbol in adapter._instruments:
            for qty in quantities:
                assert adapter.from_contracts(symbol, adapter.to_contracts(symbol, qty)) == qty

    async def test_known_conversions(self) -> None:
        adapter = await make_adapter()
        # 1 张 BTC = 0.0001 BTC
        assert adapter.from_contracts("BTC/USDT:USDT", Decimal(1)) == Decimal("0.0001")
        # 1 张 AKE = 1000 AKE — 数量级差了 7 个量级,搞混就是灾难
        assert adapter.from_contracts("AKE/USDT:USDT", Decimal(1)) == Decimal(1000)
        assert adapter.to_contracts("XRP/USDT:USDT", Decimal(100)) == Decimal(10)


class TestDecimalSizeContracts:
    """15 个 `enable_decimal` 合约(含 ETH/SOL/XRP 等主力)是 CCXT 归一化失真的实证。"""

    async def test_decimal_contract_min_qty_uses_fractional_contracts(self) -> None:
        """ETH 最小下单 0.1 张 × 0.01 = 0.001 ETH。
        CCXT 不发 X-Gate-Size-Decimal,会读到截断后的 0 → min_qty 变成 0,
        等于认为任意小的下单都合法。"""
        adapter = await make_adapter()
        eth = adapter.instrument("ETH/USDT:USDT")
        assert eth.min_qty == Decimal("0.001")
        assert eth.min_qty > 0

    async def test_decimal_contract_step_is_finer_than_one_contract(self) -> None:
        """步长 0.1 张而非 1 张——CCXT 的 precision.amount=1.0 粗了 10 倍。"""
        adapter = await make_adapter()
        assert adapter.instrument("ETH/USDT:USDT").qty_step == Decimal("0.001")
        assert adapter.instrument("SOL/USDT:USDT").qty_step == Decimal("0.1")

    async def test_integer_contract_step_is_one_contract(self) -> None:
        adapter = await make_adapter()
        assert adapter.instrument("BTC/USDT:USDT").qty_step == Decimal("0.0001")
        assert adapter.instrument("AKE/USDT:USDT").qty_step == Decimal(1000)

    async def test_rounding_respects_fractional_step(self) -> None:
        """0.0015 ETH 应向下取整到 0.001(步长 0.001),而非被粗粒度步长吞掉。"""
        adapter = await make_adapter()
        assert adapter.round_qty("ETH/USDT:USDT", Decimal("0.0015")) == Decimal("0.001")

    async def test_fixture_covers_both_decimal_and_integer_contracts(self) -> None:
        contracts = load_contracts()
        flags = {c["enable_decimal"] for c in contracts.values()}
        assert flags == {True, False}


class TestFundingInterval:
    @pytest.mark.parametrize(
        ("raw_name", "hours"),
        [("BTC_USDT", 8), ("ARIA_USDT", 4), ("2Z_USDT", 4), ("CXMT_USDT", 1)],
    )
    async def test_parsed_per_contract(self, raw_name: str, hours: int) -> None:
        """实测 889 个线性永续中 342 个(38%)不是 8 小时,硬编码会错四成。"""
        adapter = await make_adapter()
        assert adapter.instrument(_canonical(raw_name)).funding_interval_hours == hours

    async def test_fixture_covers_all_three_intervals(self) -> None:
        adapter = await make_adapter()
        intervals = {i.funding_interval_hours for i in adapter._instruments.values()}
        assert intervals == {1, 4, 8}


class TestContractSpecs:
    @pytest.mark.parametrize(
        ("raw_name", "tick"),
        [
            ("BTC_USDT", "0.1"),
            ("ETH_USDT", "0.01"),
            ("XRP_USDT", "0.0001"),
            ("AKE_USDT", "0.0000001"),
        ],
    )
    async def test_tick_size_from_order_price_round(self, raw_name: str, tick: str) -> None:
        adapter = await make_adapter()
        assert adapter.instrument(_canonical(raw_name)).tick_size == Decimal(tick)

    async def test_identity_fields_from_raw_payload(self) -> None:
        adapter = await make_adapter()
        btc = adapter.instrument("BTC/USDT:USDT")
        assert btc.exchange == "gateio"
        assert btc.raw_symbol == "BTC_USDT"
        assert btc.base == "BTC"
        assert btc.settle == "USDT"
        assert btc.contract_type is ContractType.LINEAR_PERP

    async def test_margin_model_is_risk_limit(self) -> None:
        adapter = await make_adapter()
        assert adapter.instrument("BTC/USDT:USDT").margin_model is MarginModel.RISK_LIMIT

    async def test_max_leverage_from_raw_payload(self) -> None:
        adapter = await make_adapter()
        assert adapter.instrument("BTC/USDT:USDT").max_leverage == 200
        assert adapter.instrument("ARIA/USDT:USDT").max_leverage == 10

    async def test_min_notional_is_zero(self) -> None:
        """Gate.io 没有独立的最小名义价值约束,真正起作用的是 min_qty。"""
        adapter = await make_adapter()
        assert adapter.instrument("BTC/USDT:USDT").min_notional == Decimal(0)

    async def test_rounds_price_to_tick(self) -> None:
        adapter = await make_adapter()
        assert adapter.round_price("BTC/USDT:USDT", Decimal("64691.47")) == Decimal("64691.4")


class TestInstrumentStatus:
    async def test_trading_contract(self) -> None:
        adapter = await make_adapter()
        assert adapter.instrument("BTC/USDT:USDT").status is InstrumentStatus.TRADING

    async def test_in_delisting_overrides_trading_status(self) -> None:
        """合约进入下架流程时 status 仍是 "trading",但它不该再进新的标的池。"""
        markets = build_markets()
        markets["BTC/USDT:USDT"]["info"] = {
            **markets["BTC/USDT:USDT"]["info"],
            "in_delisting": True,
        }
        adapter = GateioAdapter(exchange=FakeGateExchange(markets))
        await adapter.fetch_instruments()
        assert adapter.instrument("BTC/USDT:USDT").status is InstrumentStatus.DELISTED

    async def test_non_trading_status_is_delisted(self) -> None:
        markets = build_markets()
        markets["BTC/USDT:USDT"]["info"] = {
            **markets["BTC/USDT:USDT"]["info"],
            "status": "halted",
        }
        adapter = GateioAdapter(exchange=FakeGateExchange(markets))
        await adapter.fetch_instruments()
        assert adapter.instrument("BTC/USDT:USDT").status is InstrumentStatus.DELISTED

    async def test_listed_at_prefers_launch_time(self) -> None:
        """launch_time(开放交易)而非 create_time(合约创建)——
        point-in-time 标的池关心的是能否交易。"""
        adapter = await make_adapter()
        btc_info = load_contracts()["BTC_USDT"]
        assert adapter.instrument("BTC/USDT:USDT").listed_at.timestamp() == btc_info["launch_time"]


class TestMarginTiers:
    async def test_reads_deduction_directly_from_official_endpoint(self) -> None:
        adapter = await make_adapter()
        tiers = await adapter.fetch_margin_tiers("BTC/USDT:USDT")
        expected = [Decimal(t["deduction"]) for t in load_tiers()["BTC_USDT"]]
        assert [t.maintenance_amount for t in tiers] == expected

    async def test_calls_official_endpoint_with_raw_symbol(self) -> None:
        exchange = FakeGateExchange()
        adapter = GateioAdapter(exchange=exchange)
        await adapter.fetch_instruments()
        await adapter.fetch_margin_tiers("BTC/USDT:USDT")
        assert exchange.tier_calls == [{"settle": "usdt", "contract": "BTC_USDT"}]

    async def test_notional_floor_chains_from_previous_cap(self) -> None:
        """risk_limit 是该档**上限**,下限来自前一档上限;首档下限为 0。"""
        adapter = await make_adapter()
        tiers = await adapter.fetch_margin_tiers("BTC/USDT:USDT")
        assert tiers[0].notional_floor == Decimal(0)
        for lower, upper in itertools.pairwise(tiers):
            assert upper.notional_floor == lower.notional_cap

    @pytest.mark.parametrize("raw_name", ["BTC_USDT", "ETH_USDT", "2Z_USDT"])
    async def test_direct_read_agrees_with_continuity_derivation(self, raw_name: str) -> None:
        """交叉验证:官方直读的 deduction,应与「分段函数必须连续」推导的结果一致。

        两条独立路径互相印证——若某天交易所的档位不再连续,这个测试会先响,
        而不是等到强平价算错才发现。
        """
        adapter = await make_adapter()
        tiers = await adapter.fetch_margin_tiers(_canonical(raw_name))
        derived = derive_maintenance_amounts(tiers)
        assert [t.maintenance_amount for t in derived] == [t.maintenance_amount for t in tiers]

    async def test_maintenance_margin_matches_gate_published_value(self) -> None:
        """Gate.io BTC 首档:名义 500000 × 0.003 − 0 = 1500。"""
        adapter = await make_adapter()
        await adapter.fetch_margin_tiers("BTC/USDT:USDT")
        assert adapter.maintenance_margin("BTC/USDT:USDT", Decimal(500000)) == Decimal(1500)

    async def test_maintenance_margin_continuous_across_boundary(self) -> None:
        adapter = await make_adapter()
        await adapter.fetch_margin_tiers("BTC/USDT:USDT")
        at = adapter.maintenance_margin("BTC/USDT:USDT", Decimal(500000))
        just_above = adapter.maintenance_margin("BTC/USDT:USDT", Decimal("500000.01"))
        assert abs(just_above - at) < Decimal("0.01")

    async def test_preserves_string_precision(self) -> None:
        """原始 payload 里费率是字符串,直接进 Decimal,不经过二进制浮点中转。"""
        adapter = await make_adapter()
        tiers = await adapter.fetch_margin_tiers("BTC/USDT:USDT")
        assert tiers[0].maintenance_margin_rate == Decimal("0.003")
        assert tiers[1].maintenance_margin_rate == Decimal("0.0035")


class TestFeeRates:
    async def test_uses_contract_rates_not_ccxt_defaults(self) -> None:
        """合约自身的费率与 CCXT 交易所级默认值不同,maker 侧连符号都相反
        (合约 −0.0001 是返佣,CCXT 报 0.0002)。高换手策略用错会有系统性偏差。"""
        adapter = await make_adapter()
        maker, taker = adapter.fee_rates("BTC/USDT:USDT")
        assert maker == Decimal("-0.0001")
        assert taker == Decimal("0.00075")

    async def test_maker_rebate_is_negative(self) -> None:
        adapter = await make_adapter()
        maker, _ = adapter.fee_rates("ETH/USDT:USDT")
        assert maker < 0


class TestOpenInterestUnitBug:
    """CCXT 把毫秒当秒传给 Gate.io 的 `from` 参数,导致**静默返回空列表**。

    这是本项目在 Gate.io 上发现的第三处 CCXT 缺陷,也是最隐蔽的一处:
    前两处(`X-Gate-Size-Decimal`、`enable_decimal`)让数值错得离谱,
    这一处让数据干脆消失——回填任务会以为"这个合约没有持仓量数据"。
    """

    async def test_since_is_passed_as_seconds_not_milliseconds(self) -> None:
        exchange = FakeGateExchange()
        adapter = GateioAdapter(exchange=exchange)
        await adapter.fetch_instruments()

        since = datetime(2026, 8, 1, tzinfo=UTC)
        await adapter.fetch_open_interest_history("BTC/USDT:USDT", "1h", since=since, limit=5)

        params = exchange.contract_stats_calls[-1]
        assert params["from"] == int(since.timestamp())
        # 毫秒会比秒大三个数量级 —— Gate.io 会当成遥远未来而返回空。
        assert params["from"] < since.timestamp() * 1000

    async def test_converts_open_interest_from_contracts(self) -> None:
        """`open_interest` 与 K 线 volume 同理,以张计。"""
        exchange = FakeGateExchange()
        adapter = GateioAdapter(exchange=exchange)
        await adapter.fetch_instruments()

        points = await adapter.fetch_open_interest_history("BTC/USDT:USDT", "1h")
        # fixture 中 open_interest=702367320 张 × 0.0001 = 70236.7320 BTC
        assert points[0].oi == Decimal("70236.7320")
        assert points[0].oi_value == Decimal("4555435035.0756")

    async def test_omits_from_when_since_absent(self) -> None:
        exchange = FakeGateExchange()
        adapter = GateioAdapter(exchange=exchange)
        await adapter.fetch_instruments()
        await adapter.fetch_open_interest_history("BTC/USDT:USDT", "1h")
        assert "from" not in exchange.contract_stats_calls[-1]


class TestSymbolRoundTrip:
    async def test_round_trip_for_every_contract(self) -> None:
        adapter = await make_adapter()
        for symbol in adapter._instruments:
            assert adapter.to_symbol(adapter.to_raw_symbol(symbol)) == symbol

    async def test_raw_symbol_is_gate_underscore_form(self) -> None:
        adapter = await make_adapter()
        assert adapter.to_raw_symbol("BTC/USDT:USDT") == "BTC_USDT"
