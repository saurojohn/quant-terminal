"""挂单成交判据:「触及」还是「穿过」(`fill_requires_trade_through`)。

**这是模拟盘与回测里最后一个已知的系统性乐观假设。** 关着的时候,一根 bar
的最低价恰好等于买单价就算成交——等于假设你排在那个价位队列的**最前面、
而且没有任何竞争者**。现实里成交的是队首那批人,排在后面的根本轮不到;
价格**穿过**你的挂单价才意味着那个价位被吃穿、队列清空了。

更要紧的是:**穿过同时意味着行情正往对你不利的方向走**。这正是挂单真实
成本的来源(逆向选择),也是"触及即成交"最乐观的地方——它让你在每一个
恰好摸到你价格的低点上都成交,却不必承担那之后的下跌。

两者都不是真相:真相要有队列深度与逐笔成交量,bar 级与本项目的 tick 级
模拟都给不了。默认取乐观的那一侧**只是为了不改变既有结果**,所以关着的
时候回测报告里会带一条降级记录。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import ClassVar

from app.backtest.context import Context
from app.backtest.engine import BacktestConfig, BacktestEngine
from app.backtest.events import Listing, build_timeline
from app.domain.enums import MarginMode, OrderSide, OrderType, TimeInForce
from app.domain.instruments import MarginTier
from app.domain.market_data import Kline
from app.engine.account import Account
from app.engine.orders import Order
from app.engine.realtime_matching import match_order_at_price
from app.engine.spec import InstrumentSpec

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"


def spec() -> InstrumentSpec:
    return InstrumentSpec(
        symbol=BTC, contract_size=Decimal("0.0001"), tick_size=Decimal("0.01"),
        qty_step=Decimal("0.0001"), min_qty=Decimal("0.0001"), min_notional=Decimal(0),
        max_leverage=100,
        margin_tiers=(
            MarginTier(notional_floor=Decimal(0), notional_cap=Decimal(50_000_000),
                       maintenance_margin_rate=Decimal("0.005"),
                       maintenance_amount=Decimal(0), max_leverage=100),
        ),
        funding_interval_hours=8, maker_fee=Decimal("-0.0001"), taker_fee=Decimal("0.00075"),
    )


def bar(i: int, o: str, h: str, low: str, c: str) -> Kline:
    return Kline(
        open_time=T0 + i * HOUR, open=Decimal(o), high=Decimal(h),
        low=Decimal(low), close=Decimal(c),
        volume=Decimal(1), quote_volume=Decimal(1_000_000), trades=1,
    )


class Once:
    """第一根收盘时挂一张限价买单,之后什么都不做。"""

    def __init__(self, price: str, qty: str = "0.01") -> None:
        self.price = Decimal(price)
        self.qty = Decimal(qty)
        self.done = False

    def on_start(self, ctx: Context) -> None: return None
    def on_fill(self, ctx: Context, fill: object) -> None: return None
    def on_funding(self, ctx: Context, payment: object) -> None: return None
    def on_liquidation(self, ctx: Context, event: object) -> None: return None

    def on_bar(self, ctx: Context) -> None:
        if self.done:
            return
        self.done = True
        ctx.limit_order(BTC, self.qty, self.price, post_only=True)


def run(bars: list[Kline], price: str, *, trade_through: bool, qty: str = "0.01"):
    timeline = build_timeline(
        {BTC: bars}, {BTC: Listing(symbol=BTC, listed_at=T0 - HOUR, delisted_at=None)}, HOUR
    )
    return BacktestEngine(
        {BTC: spec()},
        Account(wallet_balance=Decimal(1_000_000), margin_mode=MarginMode.CROSS),
        Once(price, qty),
        BacktestConfig(limit_resting_bars=5, fill_requires_trade_through=trade_through),
    ).run(timeline)


class TestTheExactTouchCase:
    """**判据只在"恰好摸到"这一种情形上分叉。** 其余情形两边完全一致——
    这正是它容易被忽略的原因。"""

    #  第 1 根的最低价**恰好等于**挂单价 99500,再没有更低
    EXACT: ClassVar[list[Kline]] = [
        bar(0, "100000", "100100", "99900", "100000"),
        bar(1, "100000", "100100", "99500", "100000"),
        bar(2, "100000", "100100", "99800", "100000"),
    ]

    def test_touch_mode_fills(self) -> None:
        assert len(run(self.EXACT, "99500", trade_through=False).fills) == 1

    def test_trade_through_mode_does_not(self) -> None:
        """价格只摸到了 99500,没有穿过——队列没清,轮不到你。"""
        assert run(self.EXACT, "99500", trade_through=True).fills == []

    def test_both_agree_once_the_price_actually_goes_through(self) -> None:
        deeper = [
            bar(0, "100000", "100100", "99900", "100000"),
            bar(1, "100000", "100100", "99000", "100000"),   # 穿过 99500
        ]
        assert len(run(deeper, "99500", trade_through=False).fills) == 1
        assert len(run(deeper, "99500", trade_through=True).fills) == 1

    def test_both_agree_when_the_price_never_gets_there(self) -> None:
        calm = [bar(i, "100000", "100100", "99900", "100000") for i in range(3)]
        assert run(calm, "99500", trade_through=False).fills == []
        assert run(calm, "99500", trade_through=True).fills == []


class TestDefaultIsUnchanged:
    def test_the_default_is_touch(self) -> None:
        """默认 `False` = 与这个字段加入之前逐字节等价。"""
        assert BacktestConfig().fill_requires_trade_through is False
        assert len(run(TestTheExactTouchCase.EXACT, "99500", trade_through=False).fills) == 1


class TestSellSideIsSymmetric:
    """卖单方向必须对称。只改买单那一半是这类改动最常见的漏法。"""

    def test_an_exact_touch_on_the_high_does_not_fill_a_sell(self) -> None:
        order = Order(symbol=BTC, side=OrderSide.SELL, qty=Decimal(1),
                      order_type=OrderType.LIMIT, price=Decimal(100_500),
                      time_in_force=TimeInForce.GTC)
        touch = match_order_at_price(order, spec(), Decimal(100_500),
                                     is_new_order=False, requires_trade_through=True)
        through = match_order_at_price(order, spec(), Decimal(100_501),
                                       is_new_order=False, requires_trade_through=True)
        assert not touch.filled, "恰好摸到卖单价不该成交"
        assert through.filled, "穿过之后应当成交"

    def test_the_bar_matcher_is_symmetric_too(self) -> None:
        """**bar 侧的卖单方向要单独测。** 只改买单那一半时,上面那条走 tick
        路径的测试照样通过——这个漏洞是在还原 bar 侧卖单判据、发现测试全绿
        时才发现的。"""
        #  第 1 根的最高价**恰好等于**卖单价 100500,再没有更高
        bars = [
            bar(0, "100000", "100100", "99900", "100000"),
            bar(1, "100000", "100500", "99900", "100000"),
            bar(2, "100000", "100100", "99900", "100000"),
        ]
        assert len(run(bars, "100500", trade_through=False, qty="-0.01").fills) == 1
        assert run(bars, "100500", trade_through=True, qty="-0.01").fills == []

    def test_touch_mode_still_fills_a_sell_on_an_exact_touch(self) -> None:
        order = Order(symbol=BTC, side=OrderSide.SELL, qty=Decimal(1),
                      order_type=OrderType.LIMIT, price=Decimal(100_500),
                      time_in_force=TimeInForce.GTC)
        assert match_order_at_price(order, spec(), Decimal(100_500), is_new_order=False).filled


class TestBarAndTickAgree:
    """**两处判据必须同进同退。** 回测走 `matching._touches`、模拟盘走
    `realtime_matching._touched`,它们对同一件事给出不同答案的话,"回测好看、
    实盘对不上"就会以一种极难查的方式出现。"""

    def test_exact_touch_is_rejected_by_both_when_enabled(self) -> None:
        limit = Decimal(99_500)
        order = Order(symbol=BTC, side=OrderSide.BUY, qty=Decimal(1),
                      order_type=OrderType.LIMIT, price=limit, time_in_force=TimeInForce.GTC)
        tick = match_order_at_price(order, spec(), limit, is_new_order=False,
                                    requires_trade_through=True)
        bar_result = run(TestTheExactTouchCase.EXACT, "99500", trade_through=True)
        assert not tick.filled
        assert bar_result.fills == []

    def test_exact_touch_is_accepted_by_both_when_disabled(self) -> None:
        limit = Decimal(99_500)
        order = Order(symbol=BTC, side=OrderSide.BUY, qty=Decimal(1),
                      order_type=OrderType.LIMIT, price=limit, time_in_force=TimeInForce.GTC)
        assert match_order_at_price(order, spec(), limit, is_new_order=False).filled
        assert len(run(TestTheExactTouchCase.EXACT, "99500", trade_through=False).fills) == 1


class TestPaperPlumbing:
    """模拟盘一侧:开关要真的从账户行流到撮合里去。"""

    async def _account(self, db_session, **kwargs):  # type: ignore[no-untyped-def]
        from app.domain.enums import MarginMode, PositionMode
        from app.repositories.trading import TradingRepository
        from app.scripts.seed import seed_default_user

        user = await seed_default_user(db_session)
        repo = TradingRepository(db_session)
        row = await repo.create_account(
            user_id=user.id, name=f"tt-{kwargs}", settle_currency="USDT",
            wallet_balance=Decimal(100_000), margin_mode=MarginMode.CROSS,
            position_mode=PositionMode.ONE_WAY,
            maker_fee=Decimal("-0.0001"), taker_fee=Decimal("0.00075"),
            **kwargs,
        )
        await db_session.commit()
        return row, repo

    async def test_the_engine_picks_it_up(self, db_session) -> None:  # type: ignore[no-untyped-def]
        from app.repositories.instrument import InstrumentRepository
        from app.services.paper_engine import PaperTradingEngine

        row, repo = await self._account(db_session, fill_requires_trade_through=True)
        engine = await PaperTradingEngine.create(
            row.id, InstrumentRepository(db_session), repo
        )
        assert engine._requires_trade_through is True

    async def test_it_defaults_to_the_old_behaviour(self, db_session) -> None:  # type: ignore[no-untyped-def]
        from app.repositories.instrument import InstrumentRepository
        from app.services.paper_engine import PaperTradingEngine

        row, repo = await self._account(db_session)
        engine = await PaperTradingEngine.create(
            row.id, InstrumentRepository(db_session), repo
        )
        assert engine._requires_trade_through is False
