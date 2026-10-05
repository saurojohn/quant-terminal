"""随下单量增长的冲击成本(`SlippageModel.impact_bps_at_full_bar`)。

**在这个系数之前,滑点与订单大小完全无关。** 一笔一万美元的单,在 BTC 上
和在一个日成交额只有几千美元的小票上,回测收的是同样的 bps。实测本项目库里
1h `quote_volume` 的中位数:BTC 2.57 亿美元,AKE 8000 美元——**差五个数量级**。
固定 bps 等于假装后者也能按理想价成交,而选股类策略恰恰会把资金往冷门标的
上放。

本文件最要紧的三组:

  - `TestNoLookahead` —— 流动性分母只能来自**已经收盘的** bar。用正在成交的
    这一根的已实现成交额,是一条新的未来函数,而且方向是乐观的。
  - `TestDefaultIsUnchanged` —— 系数为 0 时与这个功能上线前逐字节等价。
  - `TestHonestLimits` —— 大到模型失效时必须说出来,而不是给一个精确数字。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import ClassVar

import pytest

from app.backtest.context import Context, SymbolPanel
from app.backtest.engine import BacktestConfig, BacktestEngine
from app.backtest.events import Listing, build_timeline
from app.domain.enums import MarginMode, OrderSide
from app.domain.instruments import MarginTier
from app.domain.market_data import Kline
from app.engine.account import Account
from app.engine.matching import SlippageModel
from app.engine.spec import InstrumentSpec

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"


def spec() -> InstrumentSpec:
    return InstrumentSpec(
        symbol=BTC,
        contract_size=Decimal("0.0001"), tick_size=Decimal("0.000001"),
        qty_step=Decimal("0.00000001"), min_qty=Decimal("0.00000001"),
        min_notional=Decimal(0), max_leverage=100,
        margin_tiers=(
            MarginTier(
                notional_floor=Decimal(0), notional_cap=Decimal(50_000_000_000),
                maintenance_margin_rate=Decimal("0.005"),
                maintenance_amount=Decimal(0), max_leverage=100,
            ),
        ),
        funding_interval_hours=8,
        maker_fee=Decimal(0), taker_fee=Decimal(0),
    )


def bar(i: int, price: str = "100", quote_volume: str = "1000000") -> Kline:
    p = Decimal(price)
    return Kline(
        open_time=T0 + i * HOUR, open=p, high=p, low=p, close=p,
        volume=Decimal(quote_volume) / p, quote_volume=Decimal(quote_volume), trades=1,
    )


class BuyOnce:
    """在第 `after` 根收盘时买一次,之后什么都不做。

    `after` 默认 0(第一根就买)。要测流动性窗口本身的行为就得往后挪:
    **成交发生在第 1 根开盘时,游标只有 1,窗口里只有一根 bar**——中位数
    在只有一个样本时等于那个样本,那种情形下测不出"中位数抗尖峰"。
    """

    def __init__(self, qty: str, after: int = 0) -> None:
        self.qty = Decimal(qty)
        self.after = after
        self.seen = -1
        self.done = False

    def on_start(self, ctx: Context) -> None:
        return None

    def on_bar(self, ctx: Context) -> None:
        self.seen += 1
        if self.done or self.seen < self.after:
            return
        self.done = True
        ctx.order(BTC, self.qty)

    def on_fill(self, ctx: Context, fill: object) -> None:
        return None

    def on_funding(self, ctx: Context, payment: object) -> None:
        return None

    def on_liquidation(self, ctx: Context, event: object) -> None:
        return None


def run(bars: list[Kline], qty: str, config: BacktestConfig, *, after: int = 0):
    timeline = build_timeline(
        {BTC: bars}, {BTC: Listing(symbol=BTC, listed_at=T0 - HOUR, delisted_at=None)}, HOUR
    )
    return BacktestEngine(
        {BTC: spec()},
        Account(wallet_balance=Decimal(100_000_000), margin_mode=MarginMode.CROSS),
        BuyOnce(qty, after), config,
        panels={BTC: SymbolPanel.from_klines(bars)},
    ).run(timeline)


CALM: list[Kline] = [bar(i) for i in range(4)]


class TestDefaultIsUnchanged:
    """系数默认 0 —— 与这个功能上线前逐字节等价。"""

    def test_a_huge_order_pays_nothing_extra_by_default(self) -> None:
        # 1000 个单位 × 100 = 十万美元,是一根 bar(一百万)的 10%。
        result = run(CALM, "1000", BacktestConfig())
        assert result.fills[0].price == Decimal(100)

    def test_the_fixed_bps_still_applies_on_its_own(self) -> None:
        result = run(CALM, "1000", BacktestConfig(slippage=SlippageModel(bps=Decimal(10))))
        assert result.fills[0].price == Decimal("100.1")   # +10bps


class TestSizeMatters:
    CONFIG: ClassVar[BacktestConfig] = BacktestConfig(
        slippage=SlippageModel(impact_bps_at_full_bar=Decimal(1000))
    )

    def test_a_bigger_order_gets_a_worse_price(self) -> None:
        """**这是整件事的目的。**"""
        small = run(CALM, "10", self.CONFIG).fills[0].price      # 千美元 = 0.1%
        big = run(CALM, "1000", self.CONFIG).fills[0].price      # 十万美元 = 10%
        assert big > small > Decimal(100)

    def test_it_scales_as_the_square_root_not_linearly(self) -> None:
        """线性会把大单的成本夸张到荒谬,而现实里深度也在补上来。
        参与率翻 4 倍,冲击只翻 2 倍。"""
        one = run(CALM, "100", self.CONFIG).fills[0].price - Decimal(100)     # 1%
        four = run(CALM, "400", self.CONFIG).fills[0].price - Decimal(100)    # 4%
        assert four == pytest.approx(one * 2, rel=Decimal("0.01"))

    def test_the_same_order_costs_more_in_a_thinner_market(self) -> None:
        """**这正是固定 bps 抹平掉的那件事。** 同一笔单、同一个价格,
        只是标的的成交额差了一百倍。"""
        thick = [bar(i, quote_volume="1000000") for i in range(4)]
        thin = [bar(i, quote_volume="10000") for i in range(4)]
        assert (
            run(thin, "10", self.CONFIG).fills[0].price
            > run(thick, "10", self.CONFIG).fills[0].price
        )

    def test_a_sell_is_pushed_down_not_up(self) -> None:
        assert SlippageModel(impact_bps_at_full_bar=Decimal(1000)).apply(
            Decimal(100), OrderSide.SELL, participation=Decimal("0.25")
        ) < Decimal(100)


class TestNoLookahead:
    """**流动性分母只能来自已经收盘的 bar。**

    用正在成交的这一根的已实现成交额,是一条新的未来函数,而且方向是乐观的:
    放量的 bar 往往也是大涨大跌的 bar,"刚好赶上放量所以成本低"会系统性地
    让高换手策略显得更好。
    """

    def test_the_bar_being_filled_into_does_not_set_the_cost(self) -> None:
        # 前面几根都很薄,成交发生的那一根突然放量一百倍。如果引擎看的是
        # 成交那根的量,这一笔会几乎没有冲击成本。
        #
        # **放量必须放在第 1 根。** 策略在第 0 根收盘下单,AD-4 让它在第 1 根
        # 开盘成交——放到第 2 根去,这条测试就永远绿,因为那根 bar 本来就不
        # 参与任何计算(第一版就是这么写错的,还原防护时测试照样全绿才发现)。
        bars = [
            bar(0, quote_volume="10000"),
            bar(1, quote_volume="1000000"),   # 成交发生在这一根的开盘
            bar(2, quote_volume="10000"),
            bar(3, quote_volume="10000"),
        ]
        config = BacktestConfig(slippage=SlippageModel(impact_bps_at_full_bar=Decimal(1000)))
        spiked = run(bars, "10", config).fills[0].price

        flat = [bar(i, quote_volume="10000") for i in range(4)]
        assert spiked == run(flat, "10", config).fills[0].price, (
            "成交那根 bar 的成交额影响了成本 —— 那是未来函数"
        )

    def test_a_spike_before_the_fill_does_lower_the_cost(self) -> None:
        """反过来:成交**之前**的放量是决策时刻真的知道的,该算进去。
        这条和上一条一起才说明分母取的是"历史",而不是"什么都没取"。"""
        config = BacktestConfig(slippage=SlippageModel(impact_bps_at_full_bar=Decimal(1000)))
        thin = [bar(i, quote_volume="10000") for i in range(8)]
        # 中位数要动,得让窗口里过半的 bar 都放量。
        thick_history = [
            *[bar(i, quote_volume="1000000") for i in range(4)],
            *[bar(i, quote_volume="10000") for i in range(4, 8)],
        ]
        assert (
            run(thick_history, "10", config, after=3).fills[0].price
            < run(thin, "10", config, after=3).fills[0].price
        )

    def test_the_median_ignores_a_single_volume_spike(self) -> None:
        """取中位数不取均值:成交额是重尾的,一根放量 bar 能把均值抬几倍,
        于是所有单都被判成"很容易成交"——那恰恰是最该谨慎的地方。

        成交挪到第 5 根之后,窗口里才有五根 bar;只有一根历史时中位数就是
        那一根本身,测不出这件事。
        """
        config = BacktestConfig(slippage=SlippageModel(impact_bps_at_full_bar=Decimal(1000)))
        flat = [bar(i, quote_volume="10000") for i in range(8)]
        one_spike = [
            bar(0, quote_volume="100000000"),   # 一根天量
            *[bar(i, quote_volume="10000") for i in range(1, 8)],
        ]
        assert (
            run(one_spike, "10", config, after=5).fills[0].price
            == run(flat, "10", config, after=5).fills[0].price
        )


class TestMissingLiquidityData:
    def test_no_quote_volume_falls_back_to_the_fixed_part(self) -> None:
        """标记价 K 线之类的数据没有成交额。**不猜一个数字填上**——
        猜出来的冲击成本比没有冲击成本更难排查。"""
        no_qv = [
            Kline(open_time=T0 + i * HOUR, open=Decimal(100), high=Decimal(100),
                  low=Decimal(100), close=Decimal(100))
            for i in range(4)
        ]
        config = BacktestConfig(
            slippage=SlippageModel(bps=Decimal(10), impact_bps_at_full_bar=Decimal(1000))
        )
        assert run(no_qv, "1000", config).fills[0].price == Decimal("100.1")


class TestHonestLimits:
    """大到模型失效时必须说出来。"""

    def test_slippage_is_capped_so_a_sell_never_goes_negative(self) -> None:
        # 参与率 100 倍 → sqrt = 10 → 系数 5000bps × 10 = 50000bps = 500%。
        price = SlippageModel(
            impact_bps_at_full_bar=Decimal(5000)
        ).apply(Decimal(100), OrderSide.SELL, participation=Decimal(100))
        assert price > 0

    def test_hitting_the_cap_is_reported_as_a_degradation(self) -> None:
        """**撞上上限不是"成本封顶了",是"这一单超出了 bar 级回测能建模的
        范围"。** 现实里它会被拆到多根 bar 上执行,而且中途价格会跑掉。"""
        thin = [bar(i, quote_volume="1000") for i in range(4)]
        config = BacktestConfig(
            slippage=SlippageModel(impact_bps_at_full_bar=Decimal(5000))
        )
        result = run(thin, "10000", config)   # 一百万美元 vs 一千美元的 bar
        assert any("上限" in d for d in result.degradations)

    def test_a_merely_large_order_is_flagged_without_the_cap(self) -> None:
        config = BacktestConfig(
            slippage=SlippageModel(impact_bps_at_full_bar=Decimal(100))
        )
        result = run(CALM, "5000", config)   # 五十万 vs 一百万 = 50%
        assert any("典型成交额" in d for d in result.degradations)

    def test_a_normal_sized_order_is_not_flagged(self) -> None:
        """降级清单必须只在真的降级时才有东西,否则它会被无视。"""
        config = BacktestConfig(
            slippage=SlippageModel(impact_bps_at_full_bar=Decimal(100))
        )
        result = run(CALM, "10", config)   # 千美元 vs 一百万 = 0.1%
        assert result.degradations == []


class TestMakerFillsPayNoImpact:
    def test_a_resting_limit_fill_carries_no_participation(self) -> None:
        """挂单成交不吃盘口,不付冲击成本——`MatchResult.participation`
        也不该带一个数字出去,那会让读的人以为它付了。"""
        from app.domain.enums import TimeInForce
        from app.engine.matching import match_order
        from app.engine.orders import Order

        order = Order(
            symbol=BTC, side=OrderSide.BUY, qty=Decimal(10),
            order_type=__import__("app.domain.enums", fromlist=["OrderType"]).OrderType.LIMIT,
            price=Decimal(99), time_in_force=TimeInForce.GTC,
        )
        touched = Kline(
            open_time=T0, open=Decimal(100), high=Decimal(101),
            low=Decimal(98), close=Decimal(100), quote_volume=Decimal(1000),
        )
        result = match_order(
            order, spec(), touched,
            slippage=SlippageModel(impact_bps_at_full_bar=Decimal(1000)),
            is_first_bar=False, participation=Decimal("0.5"),
        )
        assert result.is_maker is True
        assert result.participation is None
        assert result.fill_price == Decimal(99)
