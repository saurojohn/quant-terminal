"""统一事件时间轴与 T+1 开盘成交(Task 16)★。

**最重要的一组是 `TestNextBarOpenFill`。** 它构造"当根收盘价与下根开盘价
差得离谱"的数据,断言成交价严格等于**后者**。这条断言是整个项目防未来函数
的第一道防线:只要它通过,策略就不可能用当根的任何价格成交。

其次是 `TestEventOrdering`——同一时刻多个事件的先后顺序排错就是未来函数,
所以顺序本身被逐条钉死,而不是"跑起来看着对"。
"""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import ClassVar

import pytest

from app.backtest.context import Context
from app.backtest.engine import BacktestConfig, BacktestEngine
from app.backtest.events import (
    BarCloseEvent,
    BarOpenEvent,
    DelistingEvent,
    EventPriority,
    FundingEvent,
    Listing,
    MarkPriceEvent,
    MissingDataStats,
    build_timeline,
)
from app.domain.enums import MarginMode
from app.domain.instruments import MarginTier
from app.domain.market_data import FundingRate, Kline
from app.engine.account import Account
from app.engine.matching import SlippageModel
from app.engine.position import Position
from app.engine.spec import InstrumentSpec

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"


def spec(symbol: str = BTC, taker: str = "0") -> InstrumentSpec:
    return InstrumentSpec(
        symbol=symbol,
        contract_size=Decimal("0.0001"),
        tick_size=Decimal("0.01"),
        qty_step=Decimal("0.0001"),
        min_qty=Decimal("0.0001"),
        min_notional=Decimal(0),
        max_leverage=100,
        margin_tiers=(
            MarginTier(
                notional_floor=Decimal(0),
                notional_cap=Decimal(50_000_000),
                maintenance_margin_rate=Decimal("0.005"),
                maintenance_amount=Decimal(0),
                max_leverage=100,
            ),
        ),
        funding_interval_hours=8,
        maker_fee=Decimal(0),
        taker_fee=Decimal(taker),
    )


def bar(i: int, o: str, h: str, low: str, c: str) -> Kline:
    return Kline(
        open_time=T0 + i * HOUR,
        open=Decimal(o), high=Decimal(h), low=Decimal(low), close=Decimal(c),
        volume=Decimal(1), quote_volume=Decimal(1), trades=1,
    )


def listing(symbol: str, listed_hours: int = 0, delisted_hours: int | None = None) -> Listing:
    return Listing(
        symbol=symbol,
        listed_at=T0 + listed_hours * HOUR,
        delisted_at=None if delisted_hours is None else T0 + delisted_hours * HOUR,
    )


def account(wallet: str = "1000000", positions: dict[str, Position] | None = None) -> Account:
    return Account(
        wallet_balance=Decimal(wallet),
        margin_mode=MarginMode.CROSS,
        positions=positions or {},
    )


class FnStrategy:
    """把一个 `(ctx) -> None` 的函数包成 Strategy —— 测试里省去写整个类。

    Task 17 把引擎的入口从"回调返回订单列表"换成了正式的 Strategy 协议 +
    Context(订单经 `ctx.order()` 下)。这些用例关心的是事件时间轴的行为,
    不是策略接口本身,所以用最薄的适配器保持它们的可读性。
    """

    def __init__(self, fn) -> None:  # type: ignore[no-untyped-def]
        self._fn = fn

    def on_start(self, ctx: Context) -> None:
        return None

    def on_bar(self, ctx: Context) -> None:
        self._fn(ctx)

    def on_fill(self, ctx: Context, fill: object) -> None:
        return None

    def on_funding(self, ctx: Context, payment: object) -> None:
        return None

    def on_liquidation(self, ctx: Context, event: object) -> None:
        return None


def noop_strategy() -> FnStrategy:
    return FnStrategy(lambda _ctx: None)


# ----------------------------------------------------------------------


class TestNextBarOpenFill:
    """**AD-4 的核心断言:成交价严格等于下一根 bar 的开盘价。**

    数据刻意构造成"收盘价与下根开盘价相差巨大",这样只要实现里有任何一处
    用错了价格,断言的数值就会明显对不上——而不是差之毫厘看不出来。
    """

    #  bar0: 收盘 50000     bar1: 开盘 90000(跳空 80%)
    #  策略在 bar0 收盘时买入 → 必须成交在 90000,不能是 50000
    BARS: ClassVar[list[Kline]] = [
        bar(0, "49000", "51000", "48000", "50000"),
        bar(1, "90000", "95000", "89000", "91000"),
    ]

    def _run(self, slippage: SlippageModel | None = None):
        placed: list[datetime] = []

        def on_bar(ctx: Context) -> None:
            if not placed:
                placed.append(ctx.now)
                ctx.order(BTC, Decimal("0.1"))

        timeline = list(
            build_timeline({BTC: self.BARS}, {BTC: listing(BTC)}, HOUR)
        )
        engine = BacktestEngine(
            {BTC: spec()}, account(), FnStrategy(on_bar),
            BacktestConfig(slippage=slippage or SlippageModel()),
        )
        return engine.run(timeline)

    def test_fills_at_next_bar_open_not_current_close(self) -> None:
        result = self._run()

        assert len(result.fills) == 1
        assert result.fills[0].price == Decimal(90000), (
            "必须成交在 bar1 的开盘价 90000;若等于 50000 就是用了 bar0 的收盘价,"
            "那是最经典的未来函数"
        )

    def test_fill_price_is_not_any_price_of_the_signal_bar(self) -> None:
        """穷举 bar0 的四个价格,成交价不能等于其中任何一个。"""
        result = self._run()
        signal_bar = self.BARS[0]
        forbidden = {signal_bar.open, signal_bar.high, signal_bar.low, signal_bar.close}

        assert result.fills[0].price not in forbidden

    def test_fill_price_is_not_the_high_or_low_of_the_fill_bar_either(self) -> None:
        """也不能是**成交那根**的最高/最低价——只允许开盘价这一个数字。

        待成交订单被喂的是一根四价相等于开盘价的合成 bar,所以即使撮合逻辑
        日后加了基于 high/low 的触发判断,也读不到这两个值。
        """
        result = self._run()
        fill_bar = self.BARS[1]

        assert result.fills[0].price != fill_bar.high
        assert result.fills[0].price != fill_bar.low
        assert result.fills[0].price != fill_bar.close

    def test_slippage_applies_on_top_of_the_open(self) -> None:
        """滑点在开盘价之上生效,方向对交易者不利(买单上浮)。"""
        result = self._run(SlippageModel(bps=Decimal(10)))
        assert result.fills[0].price == Decimal(90000) * Decimal("1.001")

    def test_fill_happens_after_the_signal_bar_close(self) -> None:
        """成交时刻必须晚于(或等于)信号 bar 的收盘时刻,绝不能更早。"""
        result = self._run()
        assert result.fills[0].ts >= T0 + HOUR


class TestEventOrdering:
    """同一时刻的事件顺序。排错任何一对都会引入未来函数或漏判强平。"""

    def test_priorities_are_ordered_as_designed(self) -> None:
        assert (
            EventPriority.BAR_CLOSE
            < EventPriority.BAR_OPEN
            < EventPriority.FUNDING
            < EventPriority.MARK_PRICE
            < EventPriority.DELISTING
        )

    def test_bar_close_precedes_bar_open_at_the_same_instant(self) -> None:
        """**这一对决定了是 T+1 还是 T+2。**

        某根的收盘时刻与下一根的开盘时刻是同一瞬间。若开盘排在收盘之前,
        策略这一刻下的单就赶不上这个开盘,要等到再下一根——凭空多出一根
        bar 的延迟,而且看不出来。
        """
        bars = [bar(0, "100", "110", "90", "105"), bar(1, "106", "115", "100", "112")]
        timeline = list(build_timeline({BTC: bars}, {BTC: listing(BTC)}, HOUR))

        at_t1 = [e for e in timeline if e.ts == T0 + HOUR]
        kinds = [type(e).__name__ for e in at_t1]
        assert kinds.index("BarCloseEvent") < kinds.index("BarOpenEvent")

    def test_funding_precedes_liquidation_check(self) -> None:
        """Task 14 实测:资金费扣款本身能触发强平。先判强平会漏掉这类爆仓。"""
        assert EventPriority.FUNDING < EventPriority.MARK_PRICE

    def test_timeline_is_globally_sorted(self) -> None:
        bars = {
            BTC: [bar(i, "100", "110", "90", "105") for i in range(3)],
            ETH: [bar(i, "10", "11", "9", "10.5") for i in range(3)],
        }
        listings = {BTC: listing(BTC), ETH: listing(ETH)}
        timeline = list(build_timeline(bars, listings, HOUR))

        keys = [(e.ts, e.priority) for e in timeline]
        assert keys == sorted(keys)


class TestMultiSymbolAlignment:
    def test_one_bar_close_event_per_timestamp_carrying_all_symbols(self) -> None:
        """**同一时刻只触发一次 `on_bar`**,所有标的合并进一个事件。

        每个标的各触发一次会让组合策略无法做横截面决策——它需要同时看到
        全部标的才能排序/调仓。
        """
        bars = {
            BTC: [bar(i, "100", "110", "90", "105") for i in range(2)],
            ETH: [bar(i, "10", "11", "9", "10.5") for i in range(2)],
        }
        listings = {BTC: listing(BTC), ETH: listing(ETH)}
        timeline = list(build_timeline(bars, listings, HOUR))

        closes = [e for e in timeline if isinstance(e, BarCloseEvent)]
        assert len(closes) == 2
        for event in closes:
            assert set(event.bars) == {BTC, ETH}

    def test_strategy_is_invoked_once_per_timestamp(self) -> None:
        calls: list[datetime] = []

        def on_bar(ctx: Context) -> None:
            calls.append(ctx.now)

        bars = {
            BTC: [bar(i, "100", "110", "90", "105") for i in range(3)],
            ETH: [bar(i, "10", "11", "9", "10.5") for i in range(3)],
        }
        listings = {BTC: listing(BTC), ETH: listing(ETH)}
        timeline = list(build_timeline(bars, listings, HOUR))
        BacktestEngine({BTC: spec(), ETH: spec(ETH)}, account(), FnStrategy(on_bar)).run(timeline)

        assert len(calls) == len(set(calls)) == 3


class TestPointInTimeUniverse:
    """AD-8:上市前不出现在标的池,避免幸存者偏差。"""

    def test_symbol_absent_before_listing(self) -> None:
        bars = {
            BTC: [bar(i, "100", "110", "90", "105") for i in range(4)],
            ETH: [bar(i, "10", "11", "9", "10.5") for i in range(4)],
        }
        # ETH 在第 2 小时才上市
        listings = {BTC: listing(BTC), ETH: listing(ETH, listed_hours=2)}
        timeline = list(build_timeline(bars, listings, HOUR))
        closes = [e for e in timeline if isinstance(e, BarCloseEvent)]

        assert ETH not in closes[0].bars, "上市前不该出现在标的池里"
        assert BTC in closes[0].bars

    def test_symbol_present_from_listing_onward(self) -> None:
        bars = {
            BTC: [bar(i, "100", "110", "90", "105") for i in range(4)],
            ETH: [bar(i, "10", "11", "9", "10.5") for i in range(4)],
        }
        listings = {BTC: listing(BTC), ETH: listing(ETH, listed_hours=2)}
        timeline = list(build_timeline(bars, listings, HOUR))
        closes = [e for e in timeline if isinstance(e, BarCloseEvent)]

        assert ETH in closes[-1].bars

    def test_listing_boundary_is_inclusive_delisting_exclusive(self) -> None:
        item = Listing(symbol=BTC, listed_at=T0, delisted_at=T0 + 5 * HOUR)
        assert item.is_live(T0) is True, "上市当刻即可交易"
        assert item.is_live(T0 - HOUR) is False
        assert item.is_live(T0 + 5 * HOUR) is False, "下架当刻已不可交易"
        assert item.is_live(T0 + 4 * HOUR) is True


class TestDelisting:
    """中途下架:强制平仓,且盈亏与策略主动交易分开记账。"""

    def _run(self):
        bars = {BTC: [bar(i, "100", "110", "90", "105") for i in range(5)]}
        listings = {BTC: listing(BTC, delisted_hours=3)}
        timeline = list(build_timeline(bars, listings, HOUR))

        held = Position(
            symbol=BTC, qty=Decimal(10), entry_price=Decimal(100), leverage=10
        )
        engine = BacktestEngine(
            {BTC: spec(taker="0.0005")},
            account(positions={BTC: held}),
            noop_strategy(),
        )
        return engine.run(timeline)

    def test_position_is_force_closed_at_delisting(self) -> None:
        result = self._run()
        assert BTC not in result.account.positions or result.account.positions[BTC].is_flat

    def test_forced_closure_is_recorded_separately_from_strategy_fills(self) -> None:
        """强平/下架平仓不是策略的决策结果,混进 `fills` 会污染盈亏归因。"""
        result = self._run()
        assert len(result.delisted_closures) == 1
        assert result.delisted_closures[0].symbol == BTC
        assert result.fills == []

    def test_symbol_disappears_from_universe_after_delisting(self) -> None:
        bars = {BTC: [bar(i, "100", "110", "90", "105") for i in range(5)]}
        listings = {BTC: listing(BTC, delisted_hours=3)}
        timeline = list(build_timeline(bars, listings, HOUR))

        late_closes = [
            e for e in timeline
            if isinstance(e, BarCloseEvent) and e.ts > T0 + 3 * HOUR
        ]
        assert all(BTC not in e.bars for e in late_closes)


class TestMissingData:
    """单标的缺失:该 bar 不可交易;缺失比例超阈值要能告警。"""

    def test_missing_bar_is_visible_but_not_tradable(self) -> None:
        # ETH 缺第 1 根
        bars = {
            BTC: [bar(i, "100", "110", "90", "105") for i in range(3)],
            ETH: [bar(0, "10", "11", "9", "10.5"), bar(2, "10", "11", "9", "10.5")],
        }
        listings = {BTC: listing(BTC), ETH: listing(ETH)}
        closes = [
            e for e in build_timeline(bars, listings, HOUR) if isinstance(e, BarCloseEvent)
        ]

        gap = closes[1]
        assert ETH in gap.bars, "缺数据的标的仍应可见,不能悄悄消失"
        assert gap.bars[ETH] is None
        assert ETH not in gap.tradable, "没有数据就不该可交易"
        assert BTC in gap.tradable

    def test_order_on_untradable_symbol_is_rejected_with_a_reason(self) -> None:
        bars = {
            BTC: [bar(i, "100", "110", "90", "105") for i in range(3)],
            ETH: [bar(0, "10", "11", "9", "10.5"), bar(2, "10", "11", "9", "10.5")],
        }
        listings = {BTC: listing(BTC), ETH: listing(ETH)}
        timeline = list(build_timeline(bars, listings, HOUR))

        def on_bar(ctx: Context) -> None:
            if ctx.now == T0 + 2 * HOUR:  # ETH 缺失的那根
                ctx.order(ETH, Decimal(1))

        result = BacktestEngine(
            {BTC: spec(), ETH: spec(ETH)}, account(), FnStrategy(on_bar)
        ).run(timeline)

        assert len(result.canceled) == 1
        assert "不可交易" in result.canceled[0].reason

    def test_stats_track_missing_ratio_per_symbol(self) -> None:
        bars = {
            BTC: [bar(i, "100", "110", "90", "105") for i in range(4)],
            ETH: [bar(0, "10", "11", "9", "10.5")],
        }
        listings = {BTC: listing(BTC), ETH: listing(ETH)}
        stats = MissingDataStats()
        list(build_timeline(bars, listings, HOUR, stats=stats))

        assert stats.ratio(BTC) == 0
        assert stats.ratio(ETH) == Decimal(3) / Decimal(4)

    def test_stats_flag_symbols_above_threshold(self) -> None:
        bars = {
            BTC: [bar(i, "100", "110", "90", "105") for i in range(4)],
            ETH: [bar(0, "10", "11", "9", "10.5")],
        }
        listings = {BTC: listing(BTC), ETH: listing(ETH)}
        stats = MissingDataStats()
        list(build_timeline(bars, listings, HOUR, stats=stats))

        assert stats.symbols_above(Decimal("0.05")) == [ETH]
        assert stats.symbols_above(Decimal("0.99")) == []


class TestOrderDeferral:
    """T+1 bar 缺失时订单顺延;超过上限撤单并记录。"""

    @staticmethod
    def _bars_with_gap(gap_length: int) -> list[Kline]:
        """第 0 根有,接着缺 `gap_length` 根,然后恢复。"""
        series = [bar(0, "100", "110", "90", "105")]
        series.extend(
            bar(1 + gap_length + i, "200", "210", "190", "205") for i in range(2)
        )
        return series

    def _run(self, gap_length: int, max_deferrals: int = 3):
        # BTC 有连续的时间栅格,ETH 在中间断档 —— 栅格由两者并集构成
        grid = [bar(i, "100", "110", "90", "105") for i in range(1 + gap_length + 3)]
        bars = {BTC: grid, ETH: self._bars_with_gap(gap_length)}
        listings = {BTC: listing(BTC), ETH: listing(ETH)}
        timeline = list(build_timeline(bars, listings, HOUR))

        def on_bar(ctx: Context) -> None:
            if ctx.now == T0 + HOUR and ETH in ctx.tradable:
                ctx.order(ETH, Decimal(1))

        engine = BacktestEngine(
            {BTC: spec(), ETH: spec(ETH)}, account(), FnStrategy(on_bar),
            BacktestConfig(max_deferrals=max_deferrals),
        )
        return engine.run(timeline)

    def test_order_defers_across_a_short_gap_and_eventually_fills(self) -> None:
        """缺 2 根、上限 3 次 —— 订单应当挺过缺口,在恢复后的开盘价成交。"""
        result = self._run(gap_length=2, max_deferrals=3)

        assert len(result.fills) == 1, f"应当最终成交,实得撤单 {result.canceled}"
        assert result.fills[0].price == Decimal(200), "成交在缺口结束后的开盘价"
        assert result.canceled == []

    def test_order_is_canceled_when_gap_exceeds_the_limit(self) -> None:
        """缺 5 根、上限 2 次 —— 必须撤单,而不是等到缺口结束才成交。

        缺口结束后的价格与下单时的决策已经严重脱节,那种成交比撤单更糟:
        它看起来完全正常,却是在一个策略从未见过的市场状态上建的仓。
        """
        result = self._run(gap_length=5, max_deferrals=2)

        assert result.fills == []
        assert len(result.canceled) == 1
        assert result.canceled[0].deferrals == 3
        assert "顺延" in result.canceled[0].reason

    def test_cancellation_records_the_original_order(self) -> None:
        """撤单必须留痕并带上原订单,否则"策略以为建了仓"这类分叉不可见。"""
        result = self._run(gap_length=5, max_deferrals=2)
        assert result.canceled[0].order.symbol == ETH
        assert result.canceled[0].order.qty == Decimal(1)

    @pytest.mark.parametrize("limit", [0, 1, 5])
    def test_limit_is_respected_exactly(self, limit: int) -> None:
        """顺延次数上限严格生效:撤单时的次数恰好是 limit + 1。"""
        result = self._run(gap_length=8, max_deferrals=limit)
        assert len(result.canceled) == 1
        assert result.canceled[0].deferrals == limit + 1


class TestFundingIntegration:
    def test_funding_is_settled_on_the_position(self) -> None:
        bars = {BTC: [bar(i, "100", "110", "90", "100") for i in range(3)]}
        listings = {BTC: listing(BTC)}
        funding = {BTC: [FundingRate(funding_time=T0 + 2 * HOUR, rate=Decimal("0.001"))]}
        timeline = list(build_timeline(bars, listings, HOUR, funding=funding))

        held = Position(symbol=BTC, qty=Decimal(10), entry_price=Decimal(100), leverage=10)
        result = BacktestEngine(
            {BTC: spec()}, account(positions={BTC: held}), noop_strategy()
        ).run(timeline)

        assert len(result.funding_payments) == 1
        # 多头在正费率下支付:10 × 100 × 0.001 = 1
        assert result.funding_payments[0].amount == Decimal(-1)

    def test_no_funding_event_before_listing(self) -> None:
        bars = {BTC: [bar(i, "100", "110", "90", "100") for i in range(3)]}
        listings = {BTC: listing(BTC, listed_hours=2)}
        funding = {BTC: [FundingRate(funding_time=T0, rate=Decimal("0.001"))]}
        timeline = list(build_timeline(bars, listings, HOUR, funding=funding))

        assert [e for e in timeline if isinstance(e, FundingEvent)] == []


class TestDeterminism:
    def test_same_input_produces_identical_timeline(self) -> None:
        """回测必须可复现——时间轴的构造不含任何顺序不确定性。"""
        bars = {
            BTC: [bar(i, "100", "110", "90", "105") for i in range(5)],
            ETH: [bar(i, "10", "11", "9", "10.5") for i in range(5)],
        }
        listings = {BTC: listing(BTC), ETH: listing(ETH)}
        first = [(e.ts, e.priority) for e in build_timeline(bars, listings, HOUR)]
        second = [(e.ts, e.priority) for e in build_timeline(bars, listings, HOUR)]
        assert first == second

    def test_empty_input_produces_empty_timeline(self) -> None:
        assert list(build_timeline({}, {}, HOUR)) == []


class TestMarkPriceAndLiquidation:
    def test_mark_price_event_accompanies_each_bar_close(self) -> None:
        bars = {BTC: [bar(i, "100", "110", "90", "105") for i in range(3)]}
        timeline = list(build_timeline(bars, {BTC: listing(BTC)}, HOUR))

        closes = [e for e in timeline if isinstance(e, BarCloseEvent)]
        marks = [e for e in timeline if isinstance(e, MarkPriceEvent)]
        assert len(marks) == len(closes)

    def test_liquidation_is_recorded_when_price_collapses(self) -> None:
        """价格崩塌触发强平,记录在 `liquidations` 而不是 `fills` 里。"""
        bars = {
            BTC: [
                bar(0, "100", "110", "90", "100"),
                bar(1, "100", "100", "10", "10"),  # 暴跌 90%
            ]
        }
        held = Position(symbol=BTC, qty=Decimal(100), entry_price=Decimal(100), leverage=50)
        timeline = list(build_timeline(bars, {BTC: listing(BTC)}, HOUR))

        result = BacktestEngine(
            {BTC: spec()}, account(wallet="500", positions={BTC: held}), noop_strategy()
        ).run(timeline)

        assert result.liquidations, "应当触发强平"
        assert result.fills == []


class TestBarOpenEventContents:
    def test_open_event_carries_only_open_prices(self) -> None:
        """开盘事件只携带开盘价——待成交订单拿不到当根的任何其他价格。"""
        bars = {BTC: [bar(0, "100", "110", "90", "105")]}
        timeline = list(build_timeline(bars, {BTC: listing(BTC)}, HOUR))
        opens = [e for e in timeline if isinstance(e, BarOpenEvent)]

        assert len(opens) == 1
        assert opens[0].opens == {BTC: Decimal(100)}

    def test_delisted_symbol_has_no_open_event(self) -> None:
        bars = {BTC: [bar(i, "100", "110", "90", "105") for i in range(4)]}
        listings = {BTC: listing(BTC, delisted_hours=2)}
        timeline = list(build_timeline(bars, listings, HOUR))

        late_opens = [
            e for e in timeline
            if isinstance(e, BarOpenEvent) and e.ts >= T0 + 2 * HOUR
        ]
        assert late_opens == []


class TestDelistingEventShape:
    def test_delisting_event_emitted_at_the_delisting_instant(self) -> None:
        bars = {BTC: [bar(i, "100", "110", "90", "105") for i in range(4)]}
        listings = {BTC: listing(BTC, delisted_hours=2)}
        timeline = list(build_timeline(bars, listings, HOUR))

        events = [e for e in timeline if isinstance(e, DelistingEvent)]
        assert len(events) == 1
        assert events[0].ts == T0 + 2 * HOUR
        assert events[0].symbols == frozenset({BTC})


class TestDefaultLeverage:
    """Task 20 实测发现:开仓不该默认吃满 `spec.max_leverage`(真实 Gate.io BTC
    是 200x)。`BacktestConfig.default_leverage` 是这个 bug 的修复(Task 21)。
    """

    def _open_position(self, config: BacktestConfig | None = None) -> Position:
        bars = {BTC: [bar(0, "100", "110", "90", "105"), bar(1, "106", "115", "100", "112")]}
        timeline = list(build_timeline(bars, {BTC: listing(BTC)}, HOUR))

        placed: list[datetime] = []

        def on_bar(ctx: Context) -> None:
            # 不能按 `ctx.now == T0`门:`BarCloseEvent.ts` 是收盘时刻
            # (`open_time + interval`),bar0 的收盘事件发生在 T0+HOUR,
            # 永远不等于 T0——那样写会让订单永远下不出去。
            if not placed:
                placed.append(ctx.now)
                ctx.order(BTC, Decimal("0.1"))

        result = BacktestEngine(
            {BTC: spec()}, account(), FnStrategy(on_bar), config or BacktestConfig()
        ).run(timeline)
        position = result.account.positions[BTC]
        assert not position.is_flat, "前提条件:这个场景必须真的开出仓来"
        return position

    def test_default_is_not_the_exchange_maximum(self) -> None:
        """反例:第一版直接拿 `spec.max_leverage`(这里是 100)当开仓杠杆,
        新账户开的每一仓都会顶着交易所上限走。"""
        position = self._open_position()
        assert position.leverage != 100
        assert position.leverage == 1, "未显式配置时的默认值应为 1,不是交易所上限"

    def test_configured_default_is_honored(self) -> None:
        position = self._open_position(BacktestConfig(default_leverage=5))
        assert position.leverage == 5

    def test_configured_default_is_clamped_to_the_symbol_maximum(self) -> None:
        """配置值超过该合约的 `max_leverage`(100)时钳制,而不是允许非法杠杆。"""
        position = self._open_position(BacktestConfig(default_leverage=500))
        assert position.leverage == 100


class TestFundingRateAware:
    """`FundingCarry` 需要**整个标的池**的资金费率才能排出多空,而不只是
    已持仓标的的——`app/strategies/examples.py` 的文档字符串把这条接线
    留给了 Task 21,这里验证接上了。
    """

    class RateRecordingStrategy:
        """记录每次资金费结算收到的完整费率字典,不做任何交易决策。"""

        def __init__(self) -> None:
            self.received: list[dict[str, float]] = []

        def on_start(self, ctx: Context) -> None:
            return None

        def on_bar(self, ctx: Context) -> None:
            return None

        def on_fill(self, ctx: Context, fill: object) -> None:
            return None

        def on_funding(self, ctx: Context, payment: object) -> None:
            return None

        def on_liquidation(self, ctx: Context, event: object) -> None:
            return None

        def update_rates(self, rates: Mapping[str, float]) -> None:
            self.received.append(dict(rates))

    def test_receives_rates_for_the_full_universe_not_just_held_positions(self) -> None:
        """**决定性场景:账户完全空仓**,只持有 BTC 之外什么都没有。
        若接线错误地只透传"已持仓标的"的费率(沿用 `_settle_funding` 结算
        循环那条 `symbol not in self.account.positions` 的过滤),空仓时
        收到的就会是空字典——`FundingCarry` 永远排不出任何候选。
        """
        bars = {
            BTC: [bar(i, "100", "110", "90", "100") for i in range(3)],
            ETH: [bar(i, "10", "11", "9", "10") for i in range(3)],
        }
        listings = {BTC: listing(BTC), ETH: listing(ETH)}
        funding = {
            BTC: [FundingRate(funding_time=T0 + 2 * HOUR, rate=Decimal("0.001"))],
            ETH: [FundingRate(funding_time=T0 + 2 * HOUR, rate=Decimal("-0.0007"))],
        }
        timeline = list(build_timeline(bars, listings, HOUR, funding=funding))

        strategy = self.RateRecordingStrategy()
        BacktestEngine(
            {BTC: spec(), ETH: spec(ETH)}, account(), strategy
        ).run(timeline)

        assert strategy.received == [{BTC: 0.001, ETH: -0.0007}], (
            "空仓状态下也必须收到整个标的池的费率,而不是空字典"
        )

    def test_rates_change_across_funding_events(self) -> None:
        """费率随时间变化时,后续注入的值必须反映最新一次结算,而不是
        停留在第一次的旧值(否则策略在整段回测里都用陈旧信号打分)。
        """
        bars = {BTC: [bar(i, "100", "110", "90", "100") for i in range(20)]}
        listings = {BTC: listing(BTC)}
        funding = {
            BTC: [
                FundingRate(funding_time=T0 + 2 * HOUR, rate=Decimal("0.001")),
                FundingRate(funding_time=T0 + 10 * HOUR, rate=Decimal("-0.002")),
            ]
        }
        timeline = list(build_timeline(bars, listings, HOUR, funding=funding))

        strategy = self.RateRecordingStrategy()
        BacktestEngine({BTC: spec()}, account(), strategy).run(timeline)

        assert [r[BTC] for r in strategy.received] == [0.001, -0.002]

    def test_strategies_without_update_rates_are_left_alone(self) -> None:
        """不实现 `update_rates` 的普通策略不受影响——协议是可选的。"""
        bars = {BTC: [bar(i, "100", "110", "90", "100") for i in range(3)]}
        listings = {BTC: listing(BTC)}
        funding = {BTC: [FundingRate(funding_time=T0 + 2 * HOUR, rate=Decimal("0.001"))]}
        timeline = list(build_timeline(bars, listings, HOUR, funding=funding))

        # 不抛异常即为通过。
        BacktestEngine({BTC: spec()}, account(), noop_strategy()).run(timeline)
