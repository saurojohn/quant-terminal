"""逐笔撮合:模拟盘专用,**不适用 AD-4 的 T+1 开盘价模型**。

`app/engine/matching.py` 撮合的是"一张订单 vs 一根 bar"——那是回测的世界,
订单要等到下一根 bar 才可能成交,而且成交价被限制在这根 bar 的 OHLC 之内。
模拟盘由真实行情逐笔驱动,没有"bar"这个概念,订单在**当前这一笔价格**
就该被判定;继续套用 bar 撮合会凭空引入一个模拟盘里根本不存在的 T+1 延迟。

**与 bar 撮合共享的东西,和不共享的东西:**

* 共享:`MatchResult` 的形状、`fee_for` 的费率计算、`is_marketable` 的
  "是否跨价差"判定、maker/taker 的业务含义。这些与"价格从哪来"无关。
* 不共享:触发/成交判定的实现——bar 撮合读的是 `Kline.open/high/low`,
  这里读的是调用方传入的单一价格。两者的判定逻辑天然不同,硬凑成一份
  代码只会让其中一边的语义被另一边的假设污染。

新单立即可成交 → taker;挂单在后续某一笔价格触及限价 → maker,按**挂单价**
成交而不是按触及那一刻的价格——这与 `matching.py::_touches` 分支同一个理由:
挂单成交的价格由挂单人自己定,不该因为"用哪份代码判定"而变。
"""

from dataclasses import replace
from decimal import Decimal

from app.domain.enums import OrderSide, OrderStatus, OrderType, TimeInForce
from app.engine.matching import MatchResult, SlippageModel, fee_for, is_marketable
from app.engine.orders import Order
from app.engine.spec import InstrumentSpec


def _stop_triggered(order: Order, price: Decimal) -> bool:
    """止损/止盈的触发方向与 `matching.py::_stop_fill_price` 一致:
    SELL 方向(多头止损)价格跌破触发,BUY 方向(空头止损/突破买入)价格
    涨破触发。"""
    if order.stop_price is None:
        return False
    return price <= order.stop_price if order.side is OrderSide.SELL else price >= order.stop_price


def _touched(order: Order, price: Decimal, *, requires_trade_through: bool = False) -> bool:
    """挂着的限价单是否被这一笔价格触及。

    `requires_trade_through` 的含义与 `matching._touches` 完全一致(两处判据
    必须同进同退,否则回测与模拟盘会对同一件事给出不同答案):关着是"触及
    即成交"(假设排在队首且无竞争者),开着要求价格**穿过**挂单价。
    """
    if order.price is None:
        return False
    if order.side is OrderSide.BUY:
        return price < order.price if requires_trade_through else price <= order.price
    return price > order.price if requires_trade_through else price >= order.price


def _filled(order: Order, spec: InstrumentSpec, price: Decimal, *, is_maker: bool) -> MatchResult:
    return MatchResult(
        status=OrderStatus.FILLED,
        filled_qty=order.signed_qty,
        fill_price=price,
        is_maker=is_maker,
        fee=fee_for(spec, order.signed_qty, price, is_maker=is_maker),
    )


def match_order_at_price(
    order: Order,
    spec: InstrumentSpec,
    price: Decimal,
    *,
    slippage: SlippageModel | None = None,
    is_new_order: bool = True,
    requires_trade_through: bool = False,
) -> MatchResult:
    """把一张订单与当前这一笔价格撮合。

    `is_new_order` 对应 `matching.py` 的 `is_first_bar`:区分"这张单刚提交,
    此刻正在检查它能不能立即成交"与"这张单已经挂在簿上,这一笔价格是否
    刚好触及它"——同一条 maker/taker 规则,只是触发时机不同。
    """
    slip = slippage or SlippageModel()

    if order.order_type is OrderType.MARKET:
        return _filled(order, spec, slip.apply(price, order.side), is_maker=False)

    if order.order_type in (OrderType.STOP_MARKET, OrderType.TAKE_PROFIT):
        if not _stop_triggered(order, price):
            return MatchResult(OrderStatus.NEW, reason="触发价未被触及", resting=True)
        return _filled(order, spec, slip.apply(price, order.side), is_maker=False)

    if order.order_type is OrderType.STOP_LIMIT:
        if not _stop_triggered(order, price):
            return MatchResult(OrderStatus.NEW, reason="触发价未被触及", resting=True)
        # 触发后转为限价单,用**同一笔价格**继续判定——与 bar 撮合"触发后
        # 在同一根 bar 内按限价规则处理"是同一个理由:不能凭空再等一笔。
        return _match_limit_at_price(
            replace(order, order_type=OrderType.LIMIT), spec, price, slip, is_new_order,
            requires_trade_through,
        )

    return _match_limit_at_price(
        order, spec, price, slip, is_new_order, requires_trade_through
    )


def _match_limit_at_price(
    order: Order,
    spec: InstrumentSpec,
    price: Decimal,
    slip: SlippageModel,
    is_new_order: bool,
    requires_trade_through: bool = False,
) -> MatchResult:
    assert order.price is not None  # validate_order 已保证

    if is_new_order and is_marketable(order, price):
        if order.time_in_force is TimeInForce.POST_ONLY:
            return MatchResult(
                OrderStatus.REJECTED,
                reason="POST_ONLY 订单提交时即可成交,会成为吃单",
            )
        raw = slip.apply(price, order.side)
        # 滑点之后不能优于限价——限价的意义就是"不接受比这更差的价"。
        fill_price = min(raw, order.price) if order.side is OrderSide.BUY else max(raw, order.price)
        return _filled(order, spec, fill_price, is_maker=False)

    if _touched(order, price, requires_trade_through=requires_trade_through):
        # 挂住后被触及——按挂单价成交,不计滑点(与 bar 撮合的 `_touches` 分支一致)。
        return _filled(order, spec, order.price, is_maker=True)

    if is_new_order and order.time_in_force in (TimeInForce.IOC, TimeInForce.FOK):
        return MatchResult(
            OrderStatus.CANCELED,
            reason=f"{order.time_in_force.value.upper()} 未能立即成交,撤单",
        )
    return MatchResult(OrderStatus.NEW, reason="限价未被触及", resting=True)
