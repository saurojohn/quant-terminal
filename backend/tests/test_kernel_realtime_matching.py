"""逐笔撮合(Task 23)——模拟盘专用,不走 AD-4 的 T+1 开盘价模型。

核心断言分两组:
* `TestMakerTakerParity` —— 与 `matching.py` 的 bar 撮合应当给出**相同的
  业务结论**(taker/maker、费率符号),只是价格来源从 bar 换成了单笔价格。
  两套实现分叉是这个模块最容易出的错。
* `TestDoesNotApplyT1` —— 反过来证明它**不是** bar 撮合的行为:市价单
  在提交的当笔就成交,不像回测那样要等"下一根"。
"""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.domain.enums import OrderSide, OrderStatus, OrderType, TimeInForce
from app.domain.instruments import MarginTier
from app.engine.matching import SlippageModel
from app.engine.orders import Order
from app.engine.realtime_matching import match_order_at_price
from app.engine.spec import InstrumentSpec

SYMBOL = "BTC/USDT:USDT"
T = datetime(2026, 8, 1, tzinfo=UTC)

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


def order(
    side: OrderSide = OrderSide.BUY,
    order_type: OrderType = OrderType.MARKET,
    qty: str = "1",
    price: str | None = None,
    stop_price: str | None = None,
    tif: TimeInForce = TimeInForce.GTC,
) -> Order:
    return Order(
        symbol=SYMBOL,
        side=side,
        order_type=order_type,
        qty=Decimal(qty),
        price=Decimal(price) if price else None,
        stop_price=Decimal(stop_price) if stop_price else None,
        time_in_force=tif,
    )


class TestMarketOrders:
    def test_fills_immediately_at_the_current_price(self) -> None:
        result = match_order_at_price(order(order_type=OrderType.MARKET), SPEC, Decimal(60000))
        assert result.filled
        assert result.fill_price == Decimal(60000)
        assert result.is_maker is False
        assert result.fee == Decimal(60000) * TAKER  # 1 张 × 60000 × taker

    def test_does_not_apply_t1_delay(self) -> None:
        """反例:如果这里误用了 bar 撮合的语义,市价单会要求"下一笔"才成交,
        而不是提交的当笔。"""
        result = match_order_at_price(order(order_type=OrderType.MARKET), SPEC, Decimal(100))
        assert result.status is OrderStatus.FILLED, "模拟盘市价单必须当笔成交,没有 T+1"


class TestLimitOrders:
    def test_new_marketable_order_is_taker(self) -> None:
        """买单限价高于当前价 → 一提交就跨价差 → taker,成交价不优于限价。"""
        result = match_order_at_price(
            order(order_type=OrderType.LIMIT, price="61000"), SPEC, Decimal(60000), is_new_order=True
        )
        assert result.filled
        assert result.is_maker is False
        assert result.fill_price == Decimal(60000)  # 比限价更优,但结果取更保守的那个（此处等于市价）

    def test_new_order_not_marketable_rests(self) -> None:
        result = match_order_at_price(
            order(order_type=OrderType.LIMIT, price="59000"), SPEC, Decimal(60000), is_new_order=True
        )
        assert result.resting
        assert result.status is OrderStatus.NEW

    def test_resting_order_touched_by_a_later_tick_fills_as_maker_at_the_limit_price(self) -> None:
        """挂单被后续某一笔触及 —— maker,且成交价是**挂单价**,不是触及那一刻的价格。"""
        resting = order(order_type=OrderType.LIMIT, price="59000")
        result = match_order_at_price(resting, SPEC, Decimal(58900), is_new_order=False)
        assert result.filled
        assert result.is_maker is True
        assert result.fill_price == Decimal(59000), "挂单成交价由挂单人定,不是触及价"
        assert result.fee == Decimal(59000) * MAKER, "maker 费率为负,应当是返佣"

    def test_resting_order_not_yet_touched_stays_resting(self) -> None:
        resting = order(order_type=OrderType.LIMIT, price="59000")
        result = match_order_at_price(resting, SPEC, Decimal(59500), is_new_order=False)
        assert result.resting
        assert not result.filled

    def test_post_only_rejected_when_immediately_marketable(self) -> None:
        result = match_order_at_price(
            order(order_type=OrderType.LIMIT, price="61000", tif=TimeInForce.POST_ONLY),
            SPEC,
            Decimal(60000),
            is_new_order=True,
        )
        assert result.status is OrderStatus.REJECTED

    @pytest.mark.parametrize("tif", [TimeInForce.IOC, TimeInForce.FOK])
    def test_ioc_and_fok_cancel_when_not_immediately_fillable(self, tif: TimeInForce) -> None:
        """本模型没有盘口深度,IOC/FOK 行为完全相同——与 bar 撮合的结论一致,
        换了行情来源不该让这条结论跟着变。"""
        result = match_order_at_price(
            order(order_type=OrderType.LIMIT, price="59000", tif=tif),
            SPEC,
            Decimal(60000),
            is_new_order=True,
        )
        assert result.status is OrderStatus.CANCELED


class TestStopOrders:
    def test_sell_stop_triggers_when_price_drops_to_or_below_stop(self) -> None:
        """多头止损:价格跌破触发价 → 触发,按当前价成交(taker)。"""
        result = match_order_at_price(
            order(side=OrderSide.SELL, order_type=OrderType.STOP_MARKET, stop_price="58000"),
            SPEC,
            Decimal(57900),
        )
        assert result.filled
        assert result.fill_price == Decimal(57900)
        assert result.is_maker is False

    def test_sell_stop_not_triggered_above_stop(self) -> None:
        result = match_order_at_price(
            order(side=OrderSide.SELL, order_type=OrderType.STOP_MARKET, stop_price="58000"),
            SPEC,
            Decimal(58100),
        )
        assert result.resting

    def test_buy_stop_triggers_when_price_rises_to_or_above_stop(self) -> None:
        """空头止损 / 突破买入:价格涨破触发价 → 触发。方向与卖出止损相反,
        写反是这类逻辑最容易出的错,单独钉一条。"""
        result = match_order_at_price(
            order(side=OrderSide.BUY, order_type=OrderType.STOP_MARKET, stop_price="62000"),
            SPEC,
            Decimal(62100),
        )
        assert result.filled

    def test_stop_limit_converts_to_limit_on_trigger_using_the_same_tick(self) -> None:
        result = match_order_at_price(
            order(
                side=OrderSide.SELL,
                order_type=OrderType.STOP_LIMIT,
                stop_price="58000",
                price="57800",
            ),
            SPEC,
            Decimal(57900),  # 触发了止损,且这一笔价格也满足限价 57800 的卖出条件（57900 >= 57800）
            is_new_order=True,
        )
        assert result.filled
        assert result.is_maker is False, "触发即可成交 → 视同新单立即成交 → taker"


class TestSlippage:
    def test_slippage_only_applies_to_taker_fills(self) -> None:
        no_slip = match_order_at_price(order(order_type=OrderType.MARKET), SPEC, Decimal(100))
        with_slip = match_order_at_price(
            order(order_type=OrderType.MARKET),
            SPEC,
            Decimal(100),
            slippage=SlippageModel(bps=Decimal(10)),
        )
        assert with_slip.fill_price == no_slip.fill_price * Decimal("1.001")

    def test_slippage_does_not_apply_to_maker_fills(self) -> None:
        resting = order(order_type=OrderType.LIMIT, price="59000")
        result = match_order_at_price(
            resting, SPEC, Decimal(58900), is_new_order=False, slippage=SlippageModel(bps=Decimal(10))
        )
        assert result.fill_price == Decimal(59000), "挂单成交是别人吃你的价,不该再扣滑点"
