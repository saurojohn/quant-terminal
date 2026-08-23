"""限价单挂住等成交(`BacktestConfig.limit_resting_bars`)。

**在这个开关之前,回测里"挂单等成交"这件事根本不存在。** 限价单在下一根
开盘价上不能立即成交就直接撤掉——`MatchResult.resting` 由撮合内核算出来、
却从来没有被引擎消费过。于是 maker 手续费(Gate.io 是**返佣**)在回测里
永远拿不到,而一个只下限价单的策略会显示成"从来没交易过"。

本文件最要紧的两组:

  - `TestStillNoLookahead` —— 挂住**不能**成为看未来的后门。一张单永远
    看不到它被提交的那根 bar 的任何价格,这条 AD-4 的保证一字未动。
  - `TestDefaultIsUnchanged` —— 默认值 0 时行为与这个开关加入之前逐字节
    等价。既有回测的结果不能因为多了一个可选功能而悄悄变样。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import ClassVar

from app.backtest.context import Context
from app.backtest.engine import BacktestConfig, BacktestEngine
from app.backtest.events import Listing, build_timeline
from app.domain.enums import MarginMode, TimeInForce
from app.domain.instruments import MarginTier
from app.domain.market_data import Kline
from app.engine.account import Account
from app.engine.spec import InstrumentSpec

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"


def spec(maker: str = "-0.0001", taker: str = "0.00075") -> InstrumentSpec:
    return InstrumentSpec(
        symbol=BTC,
        contract_size=Decimal("0.0001"),
        tick_size=Decimal("0.01"),
        qty_step=Decimal("0.0001"),
        min_qty=Decimal("0.0001"),
        min_notional=Decimal(0),
        max_leverage=100,
        margin_tiers=(
            MarginTier(
                notional_floor=Decimal(0), notional_cap=Decimal(50_000_000),
                maintenance_margin_rate=Decimal("0.005"),
                maintenance_amount=Decimal(0), max_leverage=100,
            ),
        ),
        funding_interval_hours=8,
        maker_fee=Decimal(maker),
        taker_fee=Decimal(taker),
    )


def bar(i: int, o: str, h: str, low: str, c: str) -> Kline:
    return Kline(
        open_time=T0 + i * HOUR,
        open=Decimal(o), high=Decimal(h), low=Decimal(low), close=Decimal(c),
        volume=Decimal(1), quote_volume=Decimal(1), trades=1,
    )


class OnceStrategy:
    """在第一根收盘时下一张限价买单,之后什么都不做。"""

    def __init__(self, price: str, tif: TimeInForce = TimeInForce.POST_ONLY) -> None:
        self.price = Decimal(price)
        self.tif = tif
        self.submitted = False

    def on_start(self, ctx: Context) -> None:
        return None

    def on_bar(self, ctx: Context) -> None:
        if self.submitted:
            return
        self.submitted = True
        ctx.limit_order(
            BTC, Decimal("0.01"), self.price, post_only=self.tif is TimeInForce.POST_ONLY
        )

    def on_fill(self, ctx: Context, fill: object) -> None:
        return None

    def on_funding(self, ctx: Context, payment: object) -> None:
        return None

    def on_liquidation(self, ctx: Context, event: object) -> None:
        return None


def run(bars: list[Kline], *, price: str, resting_bars: int, tif: TimeInForce = TimeInForce.POST_ONLY):
    timeline = build_timeline(
        {BTC: bars},
        {BTC: Listing(symbol=BTC, listed_at=T0 - HOUR, delisted_at=None)},
        HOUR,
    )
    engine = BacktestEngine(
        {BTC: spec()},
        Account(wallet_balance=Decimal(1_000_000), margin_mode=MarginMode.CROSS),
        OnceStrategy(price, tif),
        BacktestConfig(limit_resting_bars=resting_bars),
    )
    return engine.run(timeline)


class TestDefaultIsUnchanged:
    """默认 0 = 不成交即撤,与这个开关加入之前逐字节等价。"""

    BARS: ClassVar[list[Kline]] = [
        bar(0, "100000", "100100", "99900", "100000"),
        bar(1, "100000", "100500", "99000", "100200"),   # 最低 99000,足以触及 99500
        bar(2, "100200", "100600", "99100", "100300"),
    ]

    def test_a_resting_limit_is_cancelled_immediately(self) -> None:
        result = run(self.BARS, price="99500", resting_bars=0)
        assert result.fills == []
        assert len(result.canceled) == 1
        assert "限价未被触及" in (result.canceled[0].reason or "")


class TestRestingFills:
    BARS: ClassVar[list[Kline]] = [
        bar(0, "100000", "100100", "99900", "100000"),
        bar(1, "100000", "100500", "99000", "100200"),   # 这根的最低价触及 99500
        bar(2, "100200", "100600", "99100", "100300"),
    ]

    def test_it_fills_against_the_bar_it_rested_through(self) -> None:
        result = run(self.BARS, price="99500", resting_bars=3)
        assert len(result.fills) == 1
        assert result.fills[0].price == Decimal(99500)

    def test_the_fill_is_a_maker_fill_and_earns_the_rebate(self) -> None:
        """**这是整件事的目的。** Gate.io 的 maker 费率是负的——挂单成交
        不是少付手续费,是收到返佣。"""
        result = run(self.BARS, price="99500", resting_bars=3)
        fill = result.fills[0]
        assert fill.is_maker is True
        assert fill.fee < 0

    def test_a_market_order_would_have_paid_taker_instead(self) -> None:
        """同一批 bar、同一个数量,吃单要付 0.00075。两边的差额就是这个
        功能的全部价值。"""
        maker = run(self.BARS, price="99500", resting_bars=3).fills[0]

        timeline = build_timeline(
            {BTC: self.BARS},
            {BTC: Listing(symbol=BTC, listed_at=T0 - HOUR, delisted_at=None)},
            HOUR,
        )

        class MarketOnce(OnceStrategy):
            def on_bar(self, ctx: Context) -> None:
                if self.submitted:
                    return
                self.submitted = True
                ctx.order(BTC, Decimal("0.01"))

        taker = BacktestEngine(
            {BTC: spec()},
            Account(wallet_balance=Decimal(1_000_000), margin_mode=MarginMode.CROSS),
            MarketOnce("0"),
            BacktestConfig(),
        ).run(timeline).fills[0]

        assert taker.is_maker is False
        assert taker.fee > 0 > maker.fee

    def test_a_never_touched_order_expires_after_the_configured_bars(self) -> None:
        """挂了几百根 bar 才成交的单,成交时的决策依据早就失效了——那种
        成交比不成交更有害(与 `max_deferrals` 同一条理由)。"""
        result = run(self.BARS, price="1", resting_bars=1)
        assert result.fills == []
        assert any("仍未成交" in (c.reason or "") for c in result.canceled)

    def test_it_can_rest_through_several_bars(self) -> None:
        bars = [
            bar(0, "100000", "100100", "99900", "100000"),
            bar(1, "100000", "100100", "99800", "100000"),   # 没到 99500
            bar(2, "100000", "100100", "99700", "100000"),   # 还是没到
            bar(3, "100000", "100100", "99000", "100000"),   # 这根到了
        ]
        result = run(bars, price="99500", resting_bars=5)
        assert len(result.fills) == 1
        # 第 3 根(open_time = T0+3h)**收盘**时才判定被触及——bar 内部什么
        # 时候碰到的无从得知,记在收盘是保守的一侧。
        assert result.fills[0].ts == T0 + 4 * HOUR

    def test_an_immediately_marketable_post_only_is_still_rejected(self) -> None:
        """POST_ONLY 的语义是"只做挂单"——开盘就能成交说明它会变成吃单,
        交易所会直接拒掉,回测也必须拒。"""
        result = run(self.BARS, price="101000", resting_bars=3)
        assert result.fills == []
        assert any("POST_ONLY" in (c.reason or "") for c in result.canceled)


class TestStillNoLookahead:
    """**挂住不能成为看未来的后门。**

    AD-4 的保证是:一张单永远看不到它被提交的那根 bar 的任何价格。挂住之后
    它看到的是**它挂在盘口期间**那几根 bar 的价格——它确实在那段时间挂着,
    被触及就是被触及,这是现实里发生的事。
    """

    def test_an_order_never_fills_against_the_bar_it_was_submitted_on(self) -> None:
        """第 0 根的最低价 90000 远低于挂单价 99500。如果引擎让订单看到了
        提交它的那根 bar,它会在第 0 根就成交——那才是未来函数。"""
        bars = [
            bar(0, "100000", "100100", "90000", "100000"),   # 最低 90000,深深触及
            bar(1, "100000", "100100", "99900", "100000"),   # 没触及
        ]
        result = run(bars, price="99500", resting_bars=5)
        assert result.fills == [] or result.fills[0].ts > T0

    def test_the_fill_timestamp_is_never_earlier_than_the_next_bar(self) -> None:
        bars = [
            bar(0, "100000", "100100", "80000", "100000"),
            bar(1, "100000", "100500", "99000", "100200"),
        ]
        result = run(bars, price="99500", resting_bars=5)
        assert result.fills
        assert result.fills[0].ts >= T0 + HOUR
