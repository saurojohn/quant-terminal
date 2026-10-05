"""CcxtAdapter 测试(Task 4)。

**不打真实网络**:所有交易所交互都走 `FakeExchange`,数据来自
tests/fixtures/gate_markets.json —— 那是从 Gate.io 实际拉取后录制的真实响应,
而不是手写的。手写 fixture 会把我对交易所的臆测固化进测试,让测试和实现
一起错。

录制样本刻意覆盖了合约乘数与资金费周期的分布:contractSize 从 0.0001 到 1000
横跨 7 个数量级,funding_interval 含 8h / 4h / 1h 三种。
"""

import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.domain.enums import ContractType, InstrumentStatus
from app.exchanges.base import ExchangeAdapter
from app.exchanges.ccxt_adapter import CcxtAdapter, InstrumentsNotLoadedError, to_decimal
from app.exchanges.symbols import SymbolNotFoundError

FIXTURES = Path(__file__).parent / "fixtures"


def _assert_protocol_conformance(adapter: CcxtAdapter) -> ExchangeAdapter:
    """静态断言 CcxtAdapter 满足 ExchangeAdapter 协议。

    `runtime_checkable` 的 isinstance 只核对方法名是否存在,签名不符它照样放行;
    真正逐个比对参数与返回类型的是 mypy。这个函数存在的唯一目的,就是让
    `mypy tests --strict` 在签名漂移时报错——它不需要被调用。
    """
    return adapter


def load_markets_fixture() -> dict[str, Any]:
    markets: dict[str, Any] = json.loads((FIXTURES / "gate_markets.json").read_text())
    return markets


def load_tiers_fixture() -> list[dict[str, Any]]:
    tiers: list[dict[str, Any]] = json.loads(
        (FIXTURES / "gate_leverage_tiers_btc.json").read_text()
    )
    return tiers


class FakeExchange:
    """替身交易所。只实现适配器真正调用到的那几个方法。"""

    def __init__(
        self,
        markets: dict[str, Any] | None = None,
        tiers: list[dict[str, Any]] | None = None,
        ohlcv: list[list[Any]] | None = None,
        mark_ohlcv: list[list[Any]] | None = None,
        funding: list[dict[str, Any]] | None = None,
        open_interest: list[dict[str, Any]] | None = None,
    ) -> None:
        self._markets = markets if markets is not None else load_markets_fixture()
        self._tiers = tiers if tiers is not None else load_tiers_fixture()
        self._ohlcv = ohlcv or []
        self._mark_ohlcv = mark_ohlcv or []
        self._funding = funding or []
        self._open_interest = open_interest or []
        self.closed = False
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def load_markets(self) -> dict[str, Any]:
        self.calls.append(("load_markets", ()))
        return self._markets

    def market(self, symbol: str) -> dict[str, Any]:
        market: dict[str, Any] = self._markets[symbol]
        return market

    async def fetch_market_leverage_tiers(self, symbol: str) -> list[dict[str, Any]]:
        self.calls.append(("fetch_market_leverage_tiers", (symbol,)))
        return self._tiers

    # 第五个参数是 CCXT 的 `params`——适配器用它传窗口右端 `until`
    # (见 `_until_params`)。记进 calls 里,好让测试断言"没给 until 时
    # 传的是空字典",而不是一个值为 None 的键。
    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        since: int | None,
        limit: int | None,
        params: dict[str, Any] | None = None,
    ) -> list[list[Any]]:
        self.calls.append(("fetch_ohlcv", (symbol, timeframe, since, limit, params)))
        return self._ohlcv

    async def fetch_mark_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        since: int | None,
        limit: int | None,
        params: dict[str, Any] | None = None,
    ) -> list[list[Any]]:
        self.calls.append(("fetch_mark_ohlcv", (symbol, timeframe, since, limit, params)))
        return self._mark_ohlcv

    async def fetch_funding_rate_history(
        self,
        symbol: str,
        since: int | None,
        limit: int | None,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        self.calls.append(("fetch_funding_rate_history", (symbol, since, limit, params)))
        return self._funding

    async def fetch_open_interest_history(
        self,
        symbol: str,
        timeframe: str,
        since: int | None,
        limit: int | None,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        self.calls.append(
            ("fetch_open_interest_history", (symbol, timeframe, since, limit, params))
        )
        return self._open_interest

    async def close(self) -> None:
        self.closed = True


async def make_adapter(**kwargs: Any) -> CcxtAdapter:
    adapter = CcxtAdapter("gate", exchange=FakeExchange(**kwargs))
    await adapter.fetch_instruments()
    return adapter


class TestToDecimal:
    def test_converts_float_via_str_avoiding_binary_artifacts(self) -> None:
        """Decimal(0.1) 会展开 float 的二进制表示;Decimal(str(0.1)) 得到干净的 0.1。
        CCXT 返回的全是 float,所以这条路径是必经的。"""
        assert to_decimal(0.1) == Decimal("0.1")
        assert str(to_decimal(0.1)) == "0.1"

    def test_passes_decimal_through(self) -> None:
        assert to_decimal(Decimal("1.5")) == Decimal("1.5")

    def test_handles_int_and_str(self) -> None:
        assert to_decimal(3) == Decimal(3)
        assert to_decimal("0.0001") == Decimal("0.0001")


class TestFetchInstruments:
    async def test_maps_contract_size_from_ccxt(self) -> None:
        adapter = await make_adapter()
        assert adapter.instrument("BTC/USDT:USDT").contract_size == Decimal("0.0001")

    async def test_qty_step_is_expressed_in_base_units_not_contracts(self) -> None:
        """CCXT 的 precision.amount 对 Gate.io 全部线性永续都是 1.0(整数张),
        乘上合约乘数才是标的数量——协议对外只讲标的数量。"""
        adapter = await make_adapter()
        btc = adapter.instrument("BTC/USDT:USDT")
        assert btc.qty_step == Decimal("0.0001")

        # 合约乘数为 1000 的合约,最小变动就是 1000 个标的。
        ake = adapter.instrument("AKE/USDT:USDT")
        assert ake.contract_size == Decimal(1000)
        assert ake.qty_step == Decimal(1000)

    async def test_funding_interval_parsed_per_contract(self) -> None:
        """实测 Gate.io 889 个线性永续中 342 个(38%)不是 8 小时——
        硬编码 8 会让这些合约的资金费成本算错。"""
        adapter = await make_adapter()
        assert adapter.instrument("BTC/USDT:USDT").funding_interval_hours == 8
        assert adapter.instrument("2Z/USDT:USDT").funding_interval_hours == 4
        assert adapter.instrument("CXMT/USDT:USDT").funding_interval_hours == 1

    async def test_fixture_covers_all_three_funding_intervals(self) -> None:
        """守护 fixture 本身:若样本退化成只剩 8 小时合约,上面那条测试
        就会变成一句空话。"""
        adapter = await make_adapter()
        intervals = {i.funding_interval_hours for i in adapter._instruments.values()}
        assert intervals == {1, 4, 8}

    async def test_fixture_covers_wide_contract_size_range(self) -> None:
        adapter = await make_adapter()
        sizes = {i.contract_size for i in adapter._instruments.values()}
        assert min(sizes) == Decimal("0.0001")
        assert max(sizes) == Decimal(1000)

    async def test_maps_identity_fields(self) -> None:
        adapter = await make_adapter()
        btc = adapter.instrument("BTC/USDT:USDT")
        assert btc.exchange == "gate"
        assert btc.symbol == "BTC/USDT:USDT"
        assert btc.raw_symbol == "BTC_USDT"
        assert btc.base == "BTC"
        assert btc.quote == "USDT"
        assert btc.settle == "USDT"
        assert btc.contract_type is ContractType.LINEAR_PERP
        assert btc.status is InstrumentStatus.TRADING

    async def test_maps_tick_size_and_leverage(self) -> None:
        adapter = await make_adapter()
        btc = adapter.instrument("BTC/USDT:USDT")
        assert btc.tick_size == Decimal("0.1")
        assert btc.max_leverage == 200

    async def test_min_notional_zero_when_exchange_has_no_such_limit(self) -> None:
        """Gate.io 全部线性永续的 limits.cost.min 都是 None——该交易所没有
        独立的最小名义价值约束,真正起作用的是 min_qty。"""
        adapter = await make_adapter()
        assert adapter.instrument("BTC/USDT:USDT").min_notional == Decimal(0)

    async def test_skips_non_linear_perpetual_markets(self) -> None:
        markets = load_markets_fixture()
        markets["FAKE/USDT"] = {
            "id": "FAKE_USDT",
            "symbol": "FAKE/USDT",
            "swap": False,
            "linear": False,
            "spot": True,
        }
        adapter = CcxtAdapter("gate", exchange=FakeExchange(markets=markets))
        instruments = await adapter.fetch_instruments()
        assert all(i.contract_type is ContractType.LINEAR_PERP for i in instruments)
        assert "FAKE/USDT" not in {i.symbol for i in instruments}

    async def test_one_malformed_market_does_not_take_down_the_whole_batch(self) -> None:
        """代码审查发现:`_market_to_instrument` 之前没有 try/except 包住,
        一个市场的字段格式异常(这里用非法 `tick_size` 触发 `Decimal()`
        抛 `InvalidOperation`)会让 `fetch_instruments()` 直接抛异常——
        `backfill.py` 一次性拉全部合约,一个市场炸了全批都拿不到。这里
        断言:那个市场被跳过(不出现在结果里),同一批里其余正常市场
        (真实 fixture,889 个线性永续)照常返回,不受影响。"""
        baseline = await make_adapter()
        expected_count = len(baseline._instruments)

        markets = load_markets_fixture()
        markets["BROKEN/USDT:USDT"] = {
            "id": "BROKEN_USDT", "symbol": "BROKEN/USDT:USDT",
            "swap": True, "linear": True,
            "precision": {"price": "not-a-number"},
        }
        adapter = CcxtAdapter("gate", exchange=FakeExchange(markets=markets))
        instruments = await adapter.fetch_instruments()
        symbols = {i.symbol for i in instruments}
        assert "BROKEN/USDT:USDT" not in symbols
        assert "BTC/USDT:USDT" in symbols
        assert len(instruments) == expected_count


class TestSymbolRoundTrip:
    async def test_round_trip_is_reversible_for_every_instrument(self) -> None:
        """任意合约:denorm(norm(s)) == s,以及 norm(denorm(r)) == r。"""
        adapter = await make_adapter()
        for symbol in adapter._instruments:
            raw = adapter.to_raw_symbol(symbol)
            assert adapter.to_symbol(raw) == symbol

    async def test_reverse_round_trip(self) -> None:
        adapter = await make_adapter()
        for instrument in adapter._instruments.values():
            symbol = adapter.to_symbol(instrument.raw_symbol)
            assert adapter.to_raw_symbol(symbol) == instrument.raw_symbol

    async def test_unknown_symbol_raises(self) -> None:
        adapter = await make_adapter()
        with pytest.raises(SymbolNotFoundError):
            adapter.to_raw_symbol("NOPE/USDT:USDT")

    async def test_requires_instruments_loaded(self) -> None:
        adapter = CcxtAdapter("gate", exchange=FakeExchange())
        with pytest.raises(InstrumentsNotLoadedError):
            adapter.to_raw_symbol("BTC/USDT:USDT")


class TestContractConversion:
    async def test_to_contracts_and_back_is_lossless(self) -> None:
        adapter = await make_adapter()
        for symbol in adapter._instruments:
            qty = Decimal("12345.6789")
            assert adapter.from_contracts(symbol, adapter.to_contracts(symbol, qty)) == qty

    async def test_btc_conversion_matches_known_multiplier(self) -> None:
        """1 张 BTC 合约 = 0.0001 BTC。"""
        adapter = await make_adapter()
        assert adapter.from_contracts("BTC/USDT:USDT", Decimal(1)) == Decimal("0.0001")
        assert adapter.to_contracts("BTC/USDT:USDT", Decimal("0.0001")) == Decimal(1)

    async def test_large_multiplier_conversion(self) -> None:
        """合约乘数 1000:1 张 = 1000 个标的。数量级错误在这类合约上最致命。"""
        adapter = await make_adapter()
        assert adapter.from_contracts("AKE/USDT:USDT", Decimal(1)) == Decimal(1000)
        assert adapter.to_contracts("AKE/USDT:USDT", Decimal(5000)) == Decimal(5)


class TestRounding:
    async def test_round_price_uses_tick_size(self) -> None:
        adapter = await make_adapter()
        assert adapter.round_price("BTC/USDT:USDT", Decimal("64691.47")) == Decimal("64691.4")

    async def test_round_qty_uses_base_denominated_step(self) -> None:
        adapter = await make_adapter()
        assert adapter.round_qty("BTC/USDT:USDT", Decimal("0.00015")) == Decimal("0.0001")

    async def test_round_qty_for_large_multiplier_contract(self) -> None:
        adapter = await make_adapter()
        assert adapter.round_qty("AKE/USDT:USDT", Decimal(1500)) == Decimal(1000)

    async def test_requires_instruments_loaded(self) -> None:
        adapter = CcxtAdapter("gate", exchange=FakeExchange())
        with pytest.raises(InstrumentsNotLoadedError):
            adapter.round_price("BTC/USDT:USDT", Decimal(1))


class TestMarginTiers:
    async def test_derives_deductions_matching_real_gate_data(self) -> None:
        adapter = await make_adapter()
        tiers = await adapter.fetch_margin_tiers("BTC/USDT:USDT")
        expected = [Decimal(str(t["info"]["deduction"])) for t in load_tiers_fixture()]
        assert [t.maintenance_amount for t in tiers] == expected

    async def test_maintenance_margin_uses_cached_tiers(self) -> None:
        adapter = await make_adapter()
        await adapter.fetch_margin_tiers("BTC/USDT:USDT")
        assert adapter.maintenance_margin("BTC/USDT:USDT", Decimal(500000)) == Decimal(1500)

    async def test_maintenance_margin_requires_tiers_loaded(self) -> None:
        """内核不该在档位缺失时静默返回 0——那会让强平判定完全失效。"""
        adapter = await make_adapter()
        with pytest.raises(InstrumentsNotLoadedError, match="保证金档位"):
            adapter.maintenance_margin("BTC/USDT:USDT", Decimal(1000))


class TestFetchKlines:
    async def test_converts_volume_from_contracts_to_base_units(self) -> None:
        """OHLCV 的 volume 以张计——BTC 一小时 20872451 张 × 0.0001 = 2087.2451 BTC。"""
        rows = [[1785992400000, 64691.4, 64965.1, 64687.9, 64868.1, 20872451.0]]
        adapter = await make_adapter(ohlcv=rows)
        klines = await adapter.fetch_klines("BTC/USDT:USDT", "1h")

        assert len(klines) == 1
        assert klines[0].volume == Decimal("2087.2451")

    async def test_maps_ohlc_and_timestamp(self) -> None:
        rows = [[1785992400000, 64691.4, 64965.1, 64687.9, 64868.1, 0.0]]
        adapter = await make_adapter(ohlcv=rows)
        kline = (await adapter.fetch_klines("BTC/USDT:USDT", "1h"))[0]

        assert kline.open == Decimal("64691.4")
        assert kline.high == Decimal("64965.1")
        assert kline.low == Decimal("64687.9")
        assert kline.close == Decimal("64868.1")
        assert kline.open_time.isoformat() == "2026-08-06T05:00:00+00:00"

    async def test_mark_price_klines_carry_no_volume(self) -> None:
        """标记价 K 线的 volume 恒为 0,无意义,不应伪装成真实成交量。"""
        rows = [[1785992400000, 64694.02, 64964.4, 64694.02, 64868.1, 0.0]]
        adapter = await make_adapter(mark_ohlcv=rows)
        kline = (await adapter.fetch_mark_price_klines("BTC/USDT:USDT", "1h"))[0]

        assert kline.close == Decimal("64868.1")
        assert kline.volume is None

    async def test_quote_volume_is_approximated_from_volume_times_close(self) -> None:
        """**回归测试**:CCXT 的统一 OHLCV 数组只有 6 个字段(t/o/h/l/c/v),
        不含成交额——两家交易所过去都因此在数据库里把 `quote_volume` 存成
        了恒定的 0(实测:100% 的历史行数如此,不分交易所、不分周期)。

        用 `标的数量 volume × close` 近似:20872451 张 × 0.0001(乘数)
        = 2087.2451 BTC,乘收盘价 64868.1 = 135,428,486.71...。
        """
        rows = [[1785992400000, 64691.4, 64965.1, 64687.9, 64868.1, 20872451.0]]
        adapter = await make_adapter(ohlcv=rows)
        kline = (await adapter.fetch_klines("BTC/USDT:USDT", "1h"))[0]

        expected = Decimal("2087.2451") * Decimal("64868.1")
        assert kline.quote_volume == expected
        assert kline.quote_volume != 0, "这正是本次修复要防止的回归:成交额悄悄退回 0"

    async def test_quote_volume_is_none_when_volume_is_none(self) -> None:
        """volume 缺失(交易所没返回)时,成交额不该凭空算出一个 0×close=0——
        应同样保持 None,让调用方能区分"没有数据"与"成交额恰好是 0"。"""
        rows = [[1785992400000, 64691.4, 64965.1, 64687.9, 64868.1, None]]
        adapter = await make_adapter(ohlcv=rows)
        kline = (await adapter.fetch_klines("BTC/USDT:USDT", "1h"))[0]

        assert kline.volume is None
        assert kline.quote_volume is None


class TestFetchFundingHistory:
    async def test_maps_rate_and_time(self) -> None:
        rows = [{"timestamp": 1785945601000, "fundingRate": -4e-06, "symbol": "BTC/USDT:USDT"}]
        adapter = await make_adapter(funding=rows)
        rates = await adapter.fetch_funding_history("BTC/USDT:USDT")

        assert len(rates) == 1
        assert rates[0].rate == Decimal("-0.000004")
        assert rates[0].funding_time.isoformat() == "2026-08-05T16:00:01+00:00"


class TestFetchOpenInterestHistory:
    async def test_converts_amount_from_contracts_to_base_units(self) -> None:
        """openInterestAmount 也是张数。702367320 × 0.0001 = 70236.732 BTC,
        × 64858 ≈ 45.6 亿美元,与交易所自报的 openInterestValue 吻合。"""
        rows = [
            {
                "timestamp": 1785992400000,
                "openInterestAmount": 702367320.0,
                "openInterestValue": 4555435035.0756,
            }
        ]
        adapter = await make_adapter(open_interest=rows)
        points = await adapter.fetch_open_interest_history("BTC/USDT:USDT", "1h")

        assert points[0].oi == Decimal("70236.7320")
        assert points[0].oi_value == Decimal("4555435035.0756")

    async def test_handles_missing_value(self) -> None:
        rows = [{"timestamp": 1785992400000, "openInterestAmount": 1000.0}]
        adapter = await make_adapter(open_interest=rows)
        assert (await adapter.fetch_open_interest_history("BTC/USDT:USDT", "1h"))[0].oi_value is None


class TestFeeRates:
    async def test_returns_unified_maker_taker(self) -> None:
        """取统一层的 maker/taker,而非 info.*_fee_rate——两者并不相同
        (BTC/USDT:USDT 实测:统一层 0.0002/0.0005,info 层 -0.0001/0.00075)。"""
        adapter = await make_adapter()
        maker, taker = adapter.fee_rates("BTC/USDT:USDT")
        assert maker == Decimal("0.0002")
        assert taker == Decimal("0.0005")


class TestClose:
    async def test_closes_underlying_exchange(self) -> None:
        exchange = FakeExchange()
        adapter = CcxtAdapter("gate", exchange=exchange)
        await adapter.close()
        assert exchange.closed is True


class TestUntilPassthrough:
    """窗口右端 `until` → CCXT 的 `params`(功能:回填窗口收窄)。

    这个参数存在的唯一理由见 `app/services/backfill.py`:有的交易所在区间
    宽于单次上限时返回**最新**一段而不是最旧一段,分页会静默跳过历史。
    """

    async def test_no_until_sends_an_empty_params_dict_not_a_none_value(self) -> None:
        """**不能传 `{"until": None}`。** 那个键会被原样拼进查询串,部分
        交易所遇到值为 null 的参数直接报错——而这条路径是所有交易所、所有
        回填的默认路径,炸了就是全盘炸。"""
        exchange = FakeExchange()
        adapter = CcxtAdapter("gate", exchange=exchange)
        await adapter.fetch_instruments()

        await adapter.fetch_klines("BTC/USDT:USDT", "1h")

        _, args = next(c for c in exchange.calls if c[0] == "fetch_ohlcv")
        assert args[-1] == {}, f"没给 until 时不该出现任何键,实际 {args[-1]}"

    async def test_until_is_converted_to_milliseconds(self) -> None:
        exchange = FakeExchange()
        adapter = CcxtAdapter("gate", exchange=exchange)
        await adapter.fetch_instruments()
        moment = datetime(2026, 8, 16, tzinfo=UTC)

        await adapter.fetch_klines("BTC/USDT:USDT", "1h", until=moment)

        _, args = next(c for c in exchange.calls if c[0] == "fetch_ohlcv")
        assert args[-1] == {"until": int(moment.timestamp() * 1000)}

    async def test_every_history_endpoint_accepts_it(self) -> None:
        """四个历史端点都要能接受右端——回填不知道哪一个会碰上"返回最新
        一段"的交易所,协议层统一提供比逐个特判可靠。"""
        exchange = FakeExchange()
        adapter = CcxtAdapter("gate", exchange=exchange)
        await adapter.fetch_instruments()
        moment = datetime(2026, 8, 16, tzinfo=UTC)
        expected = {"until": int(moment.timestamp() * 1000)}

        await adapter.fetch_klines("BTC/USDT:USDT", "1h", until=moment)
        await adapter.fetch_mark_price_klines("BTC/USDT:USDT", "1h", until=moment)
        await adapter.fetch_funding_history("BTC/USDT:USDT", until=moment)
        await adapter.fetch_open_interest_history("BTC/USDT:USDT", "1h", until=moment)

        for name in (
            "fetch_ohlcv",
            "fetch_mark_ohlcv",
            "fetch_funding_rate_history",
            "fetch_open_interest_history",
        ):
            _, args = next(c for c in exchange.calls if c[0] == name)
            assert args[-1] == expected, name


class TestPositionMarginRatio:
    """持仓保证金率的取值与推导。

    **在此之前 `LiveTradingEngine` 把这个字段硬编码成 None**,而前端的
    `marginRatioLevel(null)` 返回 "safe" —— 实盘账户的保证金率永远显示
    安全色。那不是"少了一条信息",是在积极地告诉用户一切正常。
    """

    def _row(self, **overrides: object) -> dict[str, Any]:
        row: dict[str, Any] = {
            "symbol": "BTC/USDT:USDT", "side": "long", "contracts": 1,
            "entryPrice": 60000, "leverage": 3, "unrealizedPnl": 0,
            "markPrice": 60000, "liquidationPrice": 40000,
        }
        row.update(overrides)
        return row

    async def _adapter(self) -> CcxtAdapter:
        adapter = CcxtAdapter("gate", exchange=FakeExchange())
        await adapter.fetch_instruments()
        return adapter

    async def test_uses_the_exchange_reported_value_when_present(self) -> None:
        """Binance / OKX / Bybit 都直接给 `marginRatio`——有就用,不自己算。"""
        adapter = await self._adapter()
        position = adapter._to_exchange_position(self._row(marginRatio=0.42))
        assert position.margin_ratio == Decimal("0.42")

    async def test_derives_it_for_gateio_which_reports_none(self) -> None:
        """**Gate.io 是本项目的主交易所,而它把 `marginRatio` 硬编码成 None**
        (实测 ccxt 源码)。但 `maintenanceMargin` 与 `collateral` 都给,
        按定义算即可——与 `app/engine/account.py::margin_ratio` 同一条公式。
        """
        adapter = await self._adapter()
        position = adapter._to_exchange_position(
            self._row(marginRatio=None, maintenanceMargin=300, collateral=1000)
        )
        assert position.margin_ratio == Decimal("0.3")
        assert position.maintenance_margin == Decimal(300)

    async def test_reported_value_wins_over_the_derivation(self) -> None:
        """交易所自己算的更权威——它知道自己的档位/优惠/组合保证金规则。"""
        adapter = await self._adapter()
        position = adapter._to_exchange_position(
            self._row(marginRatio=0.9, maintenanceMargin=300, collateral=1000)
        )
        assert position.margin_ratio == Decimal("0.9")

    async def test_missing_ingredients_yield_none_not_zero(self) -> None:
        """**0 会被下游读成"离强平极远",是所有取值里最危险的一个误读。**"""
        adapter = await self._adapter()
        assert adapter._to_exchange_position(self._row()).margin_ratio is None
        assert (
            adapter._to_exchange_position(self._row(maintenanceMargin=300)).margin_ratio is None
        )
        assert adapter._to_exchange_position(self._row(collateral=1000)).margin_ratio is None

    async def test_non_positive_collateral_yields_none(self) -> None:
        """权益非正时"比率"没有意义(除零或符号翻转)——与内核那个函数
        在权益非正时返回 None 是同一个判断。"""
        adapter = await self._adapter()
        position = adapter._to_exchange_position(
            self._row(maintenanceMargin=300, collateral=0)
        )
        assert position.margin_ratio is None


class TestFanInSurfacesADeadSubscription:
    """`_fan_in`:所有订阅任务死掉时必须**立刻**上抛,不能挂在队列上。

    **这是本项目实测中所有"行情流永久死亡"的根因。** 早先的写法是

        while True:
            done = [t for t in tasks if t.done()]   # 只在这里检查
            if done:
                await done[0]
            yield await queue.get()                 # 阻塞在这里

    那道检查只有在**取到一个元素之后**才会再跑一次。而各合约的订阅共用一条
    WebSocket,超时会让它们一起炸——队列从此再无新元素,`queue.get()` 永久
    阻塞,检查到不了,异常抛不上去,`RealtimeCollector._supervise` 那个
    "永不放弃"的重连循环压根不知道出了事。

    实测形态:采集进程 Up 数十小时、容器健康检查绿(它看的是另一条还活着的
    流),而 K 线流已经死了 35 小时,日志里只留下一句
    `Future exception was never retrieved`——那正是 pump 的异常没有任何人
    取走的证据。这个会话里发生了四次。

    **这条用例必须带超时**:修复前它的失败形态不是断言不成立,是永远挂住。
    """

    async def test_all_pumps_dying_raises_instead_of_hanging(self) -> None:
        adapter = CcxtAdapter("gate", exchange=FakeExchange())

        async def dies_before_producing_anything() -> list[int]:
            # 先让出控制权:消费者因此已经阻塞在 `queue.get()` 上,之后才死。
            # 这正是生产里的顺序,也是旧写法唯一漏掉的那条路径。
            await asyncio.sleep(0)
            raise ConnectionError("订阅断开")

        async def drain() -> None:
            async for _ in adapter._fan_in([dies_before_producing_anything] * 3):
                pass

        with pytest.raises(ConnectionError, match="订阅断开"):
            await asyncio.wait_for(drain(), timeout=2.0)

    async def test_a_healthy_stream_still_yields(self) -> None:
        """**反向那一半:不能把"检测死亡"做成"什么都收不到"。**

        修复动的是取元素这条主路径,必须证明正常情况下它照样出数据。
        """
        adapter = CcxtAdapter("gate", exchange=FakeExchange())
        produced = [1, 2, 3]

        async def produce_then_idle() -> list[int]:
            if produced:
                return [produced.pop(0)]
            await asyncio.sleep(3600)  # 之后安静地挂着,不死也不产出
            return []

        received: list[int] = []

        async def take_three() -> None:
            async for item in adapter._fan_in([produce_then_idle]):
                received.append(item)
                if len(received) == 3:
                    return

        await asyncio.wait_for(take_three(), timeout=2.0)
        assert received == [1, 2, 3]
