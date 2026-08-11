"""订单撮合与费率(Task 15b)。

三组用例针对本模型最容易产生**系统性乐观**的地方:

* `TestGapThrough` —— 止损单在跳空行情下的成交价。按触发价成交会让"止损
  保护"在最该失效的时候显得有效。
* `TestMakerTakerDistinction` —— maker 费率实测为**负**(返佣),判错方向
  会让高频调仓策略凭空多出收益。
* `TestSlippageDirection` —— 滑点必须恒对交易者不利。

另有 `TestIocFokAreIdentical`:本模型没有盘口深度,IOC 与 FOK 行为**完全
相同**。这条断言是为了防止有人日后"补上区别"却其实只是编了一个。
"""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.domain.enums import OrderSide, OrderStatus, OrderType, TimeInForce
from app.domain.instruments import MarginTier
from app.domain.market_data import Kline
from app.engine.matching import (
    MatchResult,
    SlippageModel,
    clamp_reduce_only,
    fee_for,
    match_order,
)
from app.engine.orders import Order
from app.engine.spec import InstrumentSpec

SYMBOL = "BTC/USDT:USDT"
T = datetime(2026, 8, 1, tzinfo=UTC)

# 实测费率:maker 为负(返佣),taker 0.075%。全部 889 个合约一致。
MAKER = Decimal("-0.0001")
TAKER = Decimal("0.00075")

SPEC = InstrumentSpec(
    symbol=SYMBOL,
    contract_size=Decimal("0.0001"),
    tick_size=Decimal("0.1"),
    qty_step=Decimal("0.0001"),
    min_qty=Decimal("0.0001"),
    min_notional=Decimal(0),
    max_leverage=100,
    margin_tiers=(
        MarginTier(
            notional_floor=Decimal(0),
            notional_cap=Decimal(10_000_000),
            maintenance_margin_rate=Decimal("0.005"),
            maintenance_amount=Decimal(0),
            max_leverage=100,
        ),
    ),
    funding_interval_hours=8,
    maker_fee=MAKER,
    taker_fee=TAKER,
)


def bar(o: str, h: str, low: str, c: str) -> Kline:
    return Kline(
        open_time=T, open=Decimal(o), high=Decimal(h), low=Decimal(low), close=Decimal(c)
    )


def order(
    side: OrderSide = OrderSide.BUY,
    order_type: OrderType = OrderType.MARKET,
    qty: str = "1",
    price: str | None = None,
    stop_price: str | None = None,
    tif: TimeInForce = TimeInForce.GTC,
    reduce_only: bool = False,
) -> Order:
    return Order(
        symbol=SYMBOL,
        side=side,
        order_type=order_type,
        qty=Decimal(qty),
        price=Decimal(price) if price else None,
        stop_price=Decimal(stop_price) if stop_price else None,
        time_in_force=tif,
        reduce_only=reduce_only,
    )


# ----------------------------------------------------------------------


class TestMarketOrders:
    def test_fills_at_next_bar_open(self) -> None:
        """AD-4 的核心:成交在**下根开盘价**,不是当根收盘价。

        用收盘价成交等于让策略看完这根 bar 再按收盘价交易,是最经典的
        前视偏差。这里把它钉死。
        """
        result = match_order(order(), SPEC, bar("60000", "61000", "59000", "60500"))

        assert result.filled
        assert result.fill_price == Decimal(60000), "必须是开盘价,不是收盘/最高/最低"

    def test_market_order_is_always_taker(self) -> None:
        result = match_order(order(), SPEC, bar("60000", "61000", "59000", "60500"))
        assert not result.is_maker

    def test_sell_fills_at_open_too(self) -> None:
        result = match_order(
            order(side=OrderSide.SELL), SPEC, bar("60000", "61000", "59000", "60500")
        )
        assert result.fill_price == Decimal(60000)
        assert result.filled_qty == Decimal(-1), "卖单成交量为负"


class TestLimitOrders:
    B = "60000", "61000", "59000", "60500"

    def test_marketable_limit_fills_at_open_as_taker(self) -> None:
        """买限价 61000 高于开盘 60000 —— 一到场就跨价差,是**吃单**。

        成交价拿到开盘价(比限价更优),这是真实的价格改善。
        """
        result = match_order(
            order(order_type=OrderType.LIMIT, price="61000"), SPEC, bar(*self.B)
        )
        assert result.filled
        assert result.fill_price == Decimal(60000)
        assert not result.is_maker, "开盘即可成交的限价单是吃单"

    def test_resting_limit_fills_at_limit_price_as_maker(self) -> None:
        """买限价 59500 低于开盘 —— 挂住,bar 最低到 59000 触及,**挂单成交**。

        成交价是限价而非最低价:你挂在 59500,成交就在 59500。
        """
        result = match_order(
            order(order_type=OrderType.LIMIT, price="59500"), SPEC, bar(*self.B)
        )
        assert result.filled
        assert result.fill_price == Decimal(59500)
        assert result.is_maker

    def test_untouched_limit_rests(self) -> None:
        result = match_order(
            order(order_type=OrderType.LIMIT, price="58000"), SPEC, bar(*self.B)
        )
        assert result.status is OrderStatus.NEW
        assert result.resting
        assert not result.filled

    def test_sell_limit_below_open_is_taker(self) -> None:
        result = match_order(
            order(side=OrderSide.SELL, order_type=OrderType.LIMIT, price="59000"),
            SPEC, bar(*self.B),
        )
        assert result.filled and not result.is_maker
        assert result.fill_price == Decimal(60000)

    def test_sell_limit_above_open_rests_then_fills_as_maker(self) -> None:
        result = match_order(
            order(side=OrderSide.SELL, order_type=OrderType.LIMIT, price="60800"),
            SPEC, bar(*self.B),
        )
        assert result.filled and result.is_maker
        assert result.fill_price == Decimal(60800)

    def test_later_bar_fill_is_always_maker(self) -> None:
        """挂住之后的成交一律 maker —— 即使后来的 bar 开盘就穿过限价。

        `is_first_bar=False` 表示"这张单已经在簿上了",此时别人来吃你的价,
        你就是挂单方。
        """
        result = match_order(
            order(order_type=OrderType.LIMIT, price="59500"),
            SPEC, bar("59000", "59600", "58000", "59200"), is_first_bar=False,
        )
        assert result.filled and result.is_maker
        assert result.fill_price == Decimal(59500)


class TestPostOnly:
    def test_rejected_when_immediately_marketable(self) -> None:
        """POST_ONLY 的承诺就是"绝不成为吃单"—— 会吃单就必须拒绝。"""
        result = match_order(
            order(order_type=OrderType.LIMIT, price="61000", tif=TimeInForce.POST_ONLY),
            SPEC, bar("60000", "61000", "59000", "60500"),
        )
        assert result.status is OrderStatus.REJECTED
        assert not result.filled
        assert result.reason is not None and "POST_ONLY" in result.reason

    def test_accepted_when_it_would_rest(self) -> None:
        result = match_order(
            order(order_type=OrderType.LIMIT, price="59500", tif=TimeInForce.POST_ONLY),
            SPEC, bar("60000", "61000", "59000", "60500"),
        )
        assert result.filled and result.is_maker


class TestIocFokAreIdentical:
    """**本模型下 IOC 与 FOK 行为完全相同**,因为没有盘口深度就没有部分成交。

    与其编造一个假的区别,不如把"相同"这件事写成断言并在文档里声明。
    哪天真接入了深度数据,这条会失败,提醒实现者去补真正的区别。
    """

    UNFILLABLE = bar("60000", "61000", "59000", "60500")

    @pytest.mark.parametrize("tif", [TimeInForce.IOC, TimeInForce.FOK])
    def test_cancels_when_not_immediately_fillable(self, tif: TimeInForce) -> None:
        result = match_order(
            order(order_type=OrderType.LIMIT, price="58000", tif=tif), SPEC, self.UNFILLABLE
        )
        assert result.status is OrderStatus.CANCELED
        assert not result.resting, "撤单后不应继续挂在簿上"

    @pytest.mark.parametrize("tif", [TimeInForce.IOC, TimeInForce.FOK])
    def test_fills_when_marketable(self, tif: TimeInForce) -> None:
        result = match_order(
            order(order_type=OrderType.LIMIT, price="61000", tif=tif), SPEC, self.UNFILLABLE
        )
        assert result.filled and not result.is_maker

    def test_the_two_produce_identical_results(self) -> None:
        """比较**行为**而非提示文案。

        `reason` 里会写明是 IOC 还是 FOK 撤的单——那是给人读的,理应不同。
        断言的是成交结果一致:状态、成交量、成交价、maker 标记、手续费、
        是否继续挂单。
        """
        b = bar("60000", "61000", "59000", "60500")
        for price in ("58000", "59500", "61000"):
            ioc = match_order(
                order(order_type=OrderType.LIMIT, price=price, tif=TimeInForce.IOC), SPEC, b
            )
            fok = match_order(
                order(order_type=OrderType.LIMIT, price=price, tif=TimeInForce.FOK), SPEC, b
            )
            def behaviour(r: MatchResult) -> tuple[object, ...]:
                return (r.status, r.filled_qty, r.fill_price, r.is_maker, r.fee, r.resting)

            assert behaviour(ioc) == behaviour(fok), f"限价 {price} 下 IOC 与 FOK 行为应一致"


class TestGapThrough:
    """**跳空:止损单最容易被高估的场景。**

    多头止损卖单挂在 59000。若行情跳空低开到 55000,现实中根本不存在
    59000 这个可成交价——按 59000 计算会凭空给策略省下 4000 点的亏损,
    而这恰恰是止损最该失效、损失最该被如实记录的时刻。
    """

    def test_stop_sell_fills_at_gapped_open_not_stop_price(self) -> None:
        result = match_order(
            order(side=OrderSide.SELL, order_type=OrderType.STOP_MARKET, stop_price="59000"),
            SPEC, bar("55000", "56000", "54000", "55500"),
        )
        assert result.filled
        assert result.fill_price == Decimal(55000), (
            "跳空后必须按开盘价成交;按触发价成交会让回测凭空少亏 4000 点"
        )

    def test_stop_buy_fills_at_gapped_open(self) -> None:
        """空头止损买单同理,方向相反。"""
        result = match_order(
            order(side=OrderSide.BUY, order_type=OrderType.STOP_MARKET, stop_price="61000"),
            SPEC, bar("65000", "66000", "64000", "65500"),
        )
        assert result.fill_price == Decimal(65000)

    def test_normal_trigger_fills_at_stop_price(self) -> None:
        """未跳空时按触发价成交 —— 不能因为怕乐观就一律用开盘价。"""
        result = match_order(
            order(side=OrderSide.SELL, order_type=OrderType.STOP_MARKET, stop_price="59000"),
            SPEC, bar("60000", "60500", "58000", "58500"),
        )
        assert result.fill_price == Decimal(59000)

    def test_untriggered_stop_rests(self) -> None:
        result = match_order(
            order(side=OrderSide.SELL, order_type=OrderType.STOP_MARKET, stop_price="59000"),
            SPEC, bar("60000", "61000", "59500", "60500"),
        )
        assert result.status is OrderStatus.NEW
        assert result.resting

    def test_stop_is_always_taker(self) -> None:
        result = match_order(
            order(side=OrderSide.SELL, order_type=OrderType.STOP_MARKET, stop_price="59000"),
            SPEC, bar("60000", "60500", "58000", "58500"),
        )
        assert not result.is_maker


class TestStopLimit:
    def test_untriggered_stop_limit_rests(self) -> None:
        result = match_order(
            order(side=OrderSide.SELL, order_type=OrderType.STOP_LIMIT,
                  stop_price="59000", price="58900"),
            SPEC, bar("60000", "61000", "59500", "60500"),
        )
        assert result.resting and not result.filled

    def test_triggered_stop_limit_follows_limit_rules(self) -> None:
        """触发后转成限价单;限价高于开盘 → 吃单成交在开盘价。"""
        result = match_order(
            order(side=OrderSide.SELL, order_type=OrderType.STOP_LIMIT,
                  stop_price="59000", price="58000"),
            SPEC, bar("58500", "59200", "57000", "57500"),
        )
        assert result.filled and not result.is_maker
        assert result.fill_price == Decimal(58500)

    def test_triggered_but_limit_unreachable_rests(self) -> None:
        """**止损限价单的真实风险**:触发了但限价够不到,单子挂着,亏损继续扩大。

        这正是它与止损市价单的关键区别,必须能在回测里复现。
        """
        result = match_order(
            order(side=OrderSide.SELL, order_type=OrderType.STOP_LIMIT,
                  stop_price="59000", price="58800"),
            SPEC, bar("58500", "58700", "58000", "58200"),
        )
        assert not result.filled
        assert result.resting


class TestMakerTakerDistinction:
    """**maker 费率实测为负(返佣)—— 判错方向会凭空造出收益。**

    Gate.io 全部 889 个 USDT 永续:maker −0.0001,taker 0.00075。
    两者相差 0.00085,一个日均调仓一次的策略,判定错误带来的年化差异
    是 0.00085 × 2(开平)× 365 ≈ **62%**。这不是四舍五入级别的差别。
    """

    def test_taker_fee_is_charged(self) -> None:
        fee = fee_for(SPEC, Decimal(1), Decimal(60000), is_maker=False)
        assert fee == Decimal(60000) * TAKER
        assert fee > 0

    def test_maker_fee_is_a_rebate(self) -> None:
        """**负手续费是真实的**,不要在别处 clamp 成 0。"""
        fee = fee_for(SPEC, Decimal(1), Decimal(60000), is_maker=True)
        assert fee == Decimal(60000) * MAKER
        assert fee < 0, "maker 是返佣,手续费为负"

    def test_fee_uses_absolute_quantity(self) -> None:
        """卖单成交量为负,手续费不该跟着变负。"""
        buy_fee = fee_for(SPEC, Decimal(1), Decimal(60000), is_maker=False)
        sell_fee = fee_for(SPEC, Decimal(-1), Decimal(60000), is_maker=False)
        assert buy_fee == sell_fee > 0

    def test_annual_cost_gap_is_material(self) -> None:
        """把"判错很贵"这件事量化成断言,而不是只写在注释里。"""
        per_trade_gap = TAKER - MAKER
        annual_gap = per_trade_gap * 2 * 365
        assert annual_gap > Decimal("0.6"), (
            f"日均一次调仓下 maker/taker 判定差异年化 {annual_gap:.1%},"
            "远超任何合理的策略 alpha —— 判定规则必须在报告中声明"
        )

    def test_same_fill_costs_differently_by_role(self) -> None:
        b = bar("60000", "61000", "59000", "60500")
        taker = match_order(order(order_type=OrderType.LIMIT, price="61000"), SPEC, b)
        maker = match_order(order(order_type=OrderType.LIMIT, price="59500"), SPEC, b)

        assert taker.fee > 0 > maker.fee


class TestSlippageDirection:
    """滑点必须**恒对交易者不利**,否则回测会系统性偏乐观。"""

    B = "60000", "61000", "59000", "60500"
    SLIP = SlippageModel(bps=Decimal(10))  # 0.1%

    def test_buy_pays_more(self) -> None:
        result = match_order(order(), SPEC, bar(*self.B), slippage=self.SLIP)
        assert result.fill_price == Decimal(60000) * Decimal("1.001")

    def test_sell_receives_less(self) -> None:
        result = match_order(
            order(side=OrderSide.SELL), SPEC, bar(*self.B), slippage=self.SLIP
        )
        assert result.fill_price == Decimal(60000) * Decimal("0.999")

    def test_zero_slippage_is_the_default(self) -> None:
        result = match_order(order(), SPEC, bar(*self.B))
        assert result.fill_price == Decimal(60000)

    def test_resting_maker_fill_has_no_slippage(self) -> None:
        """挂单成交拿到的就是挂单价,再扣滑点是凭空多收成本。"""
        result = match_order(
            order(order_type=OrderType.LIMIT, price="59500"), SPEC, bar(*self.B),
            slippage=self.SLIP,
        )
        assert result.fill_price == Decimal(59500)

    def test_slippage_never_pushes_fill_past_the_limit_price(self) -> None:
        """**限价的意义就是"不接受比这更差的价"** —— 滑点不能突破它。

        买限价 60010,开盘 60000,滑点 0.1% 会推到 60060 —— 超过限价。
        现实中这笔会成交在 60010 或更好,绝不会是 60060。
        """
        result = match_order(
            order(order_type=OrderType.LIMIT, price="60010"), SPEC, bar(*self.B),
            slippage=self.SLIP,
        )
        assert result.filled
        assert result.fill_price == Decimal(60010)

    def test_sell_limit_slippage_is_also_capped(self) -> None:
        result = match_order(
            order(side=OrderSide.SELL, order_type=OrderType.LIMIT, price="59990"),
            SPEC, bar(*self.B), slippage=self.SLIP,
        )
        assert result.fill_price == Decimal(59990)


class TestReduceOnlyClamping:
    def test_clamps_to_position_size(self) -> None:
        """交易所的行为是截断而非拒绝,这里保持一致。"""
        clamped = clamp_reduce_only(
            order(side=OrderSide.SELL, qty="5", reduce_only=True), Decimal(2)
        )
        assert clamped.qty == Decimal(2)

    def test_leaves_smaller_orders_alone(self) -> None:
        clamped = clamp_reduce_only(
            order(side=OrderSide.SELL, qty="1", reduce_only=True), Decimal(2)
        )
        assert clamped.qty == Decimal(1)

    def test_uses_absolute_position_size(self) -> None:
        """空头持仓量为负,截断要用它的绝对值。"""
        clamped = clamp_reduce_only(
            order(qty="5", reduce_only=True), Decimal(-3)
        )
        assert clamped.qty == Decimal(3)

    def test_normal_orders_are_untouched(self) -> None:
        original = order(qty="5")
        assert clamp_reduce_only(original, Decimal(1)) is original
