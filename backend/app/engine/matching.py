"""订单撮合:AD-4「下根开盘价成交」模型。

**为什么用下根开盘价(AD-4)。** 用当根收盘价成交,等于让策略在"已经看到
这根 bar 收盘"之后还能按收盘价成交——这是最经典也最难自查的前视偏差。
改成下一根开盘价之后,这类偏差从**结构上**不可能发生,而不是靠写代码时
小心翼翼地避开。

**关于 maker / taker 的判定(DESIGN.md §4.4(5))。** 类型不足以决定费率:

* 市价单、止损市价单 —— 一律 taker
* 限价单在 T+1 开盘就可成交 —— 说明它一到场就跨过了价差,**taker**
* 限价单挂住,在后续 bar 的价格区间内被触及 —— **maker**

这条规则必须在回测报告中声明,因为它直接决定成本:实测两者费率相差
0.00085(taker 0.00075,maker −0.0001,**maker 是返佣**),一个高频调仓
策略在两种判定下的年化差异可以是几十个百分点。

**bar 粒度下无法建模的东西,这里明确不装作能建模:**

* **盘口深度**:没有深度就没有部分成交。因此 IOC 与 FOK 在本模型下行为
  **完全相同**(可成交则全成,否则全撤)。假装两者不同只会给出虚假精度。
* **bar 内路径**:一根 bar 只有 OHLC,不知道高低点的先后。止损单因此按
  最不利的方式处理(见 `_stop_fill_price`)。
"""

from dataclasses import dataclass, replace
from decimal import Decimal

from app.domain.enums import OrderSide, OrderStatus, OrderType, TimeInForce
from app.domain.market_data import Kline
from app.engine.orders import Order
from app.engine.spec import InstrumentSpec


@dataclass(frozen=True)
class SlippageModel:
    """滑点模型。默认固定 bps,方向恒对交易者不利。

    **只对吃单成交生效。** 挂单成交是别人来吃你的价,你拿到的就是挂单价,
    再扣滑点等于凭空多收一笔成本。
    """

    bps: Decimal = Decimal(0)

    def apply(self, price: Decimal, side: OrderSide) -> Decimal:
        """买单成交价上浮,卖单下压——滑点永远站在交易者的对立面。"""
        if self.bps == 0:
            return price
        factor = self.bps / Decimal(10_000)
        return price * (Decimal(1) + factor) if side is OrderSide.BUY else price * (
            Decimal(1) - factor
        )


@dataclass(frozen=True)
class MatchResult:
    """一次撮合尝试的结果。"""

    status: OrderStatus
    filled_qty: Decimal = Decimal(0)
    """带符号成交量。未成交为 0。"""

    fill_price: Decimal | None = None
    is_maker: bool = False
    fee: Decimal = Decimal(0)
    """手续费。**可以为负**(maker 返佣),不要假设非负。"""

    reason: str | None = None
    """未成交或被拒的原因。"""

    resting: bool = False
    """订单是否仍挂在簿上,等待后续 bar。"""

    @property
    def filled(self) -> bool:
        return self.status is OrderStatus.FILLED


def fee_for(
    spec: InstrumentSpec, fill_qty: Decimal, fill_price: Decimal, *, is_maker: bool
) -> Decimal:
    """手续费 = 名义价值 × 费率。maker 费率为负时结果为负,即返佣入账。"""
    rate = spec.maker_fee if is_maker else spec.taker_fee
    return abs(fill_qty) * fill_price * rate


def is_marketable(order: Order, price: Decimal) -> bool:
    """限价单在给定价格下是否**立即可成交**(即会跨价差、成为吃单)。

    公开(不带下划线前缀):`app/engine/realtime_matching.py` 的逐笔撮合
    也要用同一条判定——bar 撮合与逐笔撮合共享"什么价格算跨价差"这一件事,
    只是喂给它的价格来源不同(bar 开盘价 vs 实时最新成交价),这条判定
    本身不该因为来源不同而分叉出两份可能悄悄不一致的实现。
    """
    if order.price is None:
        return True
    return order.price >= price if order.side is OrderSide.BUY else order.price <= price


def _touches(order: Order, bar: Kline) -> bool:
    """挂单价是否落在这根 bar 的价格区间内。"""
    if order.price is None:
        return False
    return bar.low <= order.price if order.side is OrderSide.BUY else bar.high >= order.price


def _stop_fill_price(order: Order, bar: Kline) -> Decimal | None:
    """止损单的触发与成交价。**跳空必须按跳空后的价格成交。**

    止损卖单(多头止损)的触发价 S:若这根 bar 的最低价跌破 S,就触发。
    但成交价不是 S ——如果开盘已经**跳空**到 S 之下,现实中根本没有 S 这个
    价格可成交,只能按开盘价走。把这种情况仍按 S 计算,是回测里一个非常
    常见且后果严重的乐观:它会让"止损保护"在最该失效的行情里显得有效。

    因此成交价取 **S 与开盘价中对交易者更不利的那个**。
    """
    if order.stop_price is None:
        return None
    stop = order.stop_price

    if order.side is OrderSide.SELL:
        if bar.low > stop:
            return None
        return min(stop, bar.open)

    if bar.high < stop:
        return None
    return max(stop, bar.open)


def _take_profit_fill_price(order: Order, bar: Kline) -> Decimal | None:
    """止盈单的触发与成交价。**方向与止损单相反,不能共用一套判定。**

    止损卖单在价格**跌**破触发价时激活(保护多头);止盈卖单在价格**涨**到
    目标价时激活(兑现多头利润)。此前两者都走 `_stop_fill_price`,于是一张
    挂在上方的止盈卖单会被判成"价格已经低于触发价,立即成交"——在建仓价上
    就成交了,离目标价还差着十万八千里。

    这个错误此前碰不到,因为没有任何路径能产出止盈单(`plan_rebalance` 只出
    市价/限价,`Context` 也没有入口);`Context.take_profit_order()` 一加上,
    它就变成一条真实的路径了。实盘那侧一直是对的——`_TRIGGER_PARAM_BY_TYPE`
    用 `takeProfitPrice` 而不是通用的 `triggerPrice`,注释里写明了正是因为
    "方向语义不同"。

    **跳空按开盘价成交,与止损单同一条规则**,只是这里跳空对交易者有利:
    价格跳空越过止盈价,现实中就是在开盘价成交的,那比目标价更好。照搬止损
    那种"取更不利的一个"会凭空吞掉一段真实存在的利润。
    """
    if order.stop_price is None:
        return None
    target = order.stop_price

    if order.side is OrderSide.SELL:
        # 卖出止盈:价格涨到目标价才激活。
        if bar.high < target:
            return None
        return max(target, bar.open)

    # 买入止盈(平空):价格跌到目标价才激活。
    if bar.low > target:
        return None
    return min(target, bar.open)


def match_order(
    order: Order,
    spec: InstrumentSpec,
    bar: Kline,
    *,
    slippage: SlippageModel | None = None,
    is_first_bar: bool = True,
) -> MatchResult:
    """把一张订单与一根 bar 撮合。

    `is_first_bar` 区分"订单刚到场的那根 bar"与"后续 bar":限价单只有在
    刚到场时才可能因为立即可成交而被判成 taker;挂住之后再成交一律 maker。
    这个区分正是 DESIGN.md §4.4(5) 的规则本身,不能省。

    数量取整与合法性校验由 `orders.validate_order` 负责,这里假定入参已合法。
    """
    slip = slippage or SlippageModel()

    if order.order_type is OrderType.MARKET:
        price = slip.apply(bar.open, order.side)
        return _filled(order, spec, price, is_maker=False)

    if order.order_type is OrderType.STOP_MARKET:
        trigger_price = _stop_fill_price(order, bar)
        if trigger_price is None:
            return MatchResult(
                OrderStatus.NEW, reason="触发价未被触及", resting=True
            )
        return _filled(order, spec, slip.apply(trigger_price, order.side), is_maker=False)

    if order.order_type is OrderType.TAKE_PROFIT:
        trigger_price = _take_profit_fill_price(order, bar)
        if trigger_price is None:
            return MatchResult(
                OrderStatus.NEW, reason="触发价未被触及", resting=True
            )
        return _filled(order, spec, slip.apply(trigger_price, order.side), is_maker=False)

    if order.order_type is OrderType.STOP_LIMIT:
        if _stop_fill_price(order, bar) is None:
            return MatchResult(OrderStatus.NEW, reason="触发价未被触及", resting=True)
        # 触发后转为限价单,在**同一根 bar** 内按限价规则处理。
        return _match_limit(
            replace(order, order_type=OrderType.LIMIT), spec, bar, slip, is_first_bar
        )

    return _match_limit(order, spec, bar, slip, is_first_bar)


def _match_limit(
    order: Order,
    spec: InstrumentSpec,
    bar: Kline,
    slip: SlippageModel,
    is_first_bar: bool,
) -> MatchResult:
    """限价单撮合。maker/taker 的判定全部集中在这里。"""
    assert order.price is not None  # validate_order 已保证

    if is_first_bar and is_marketable(order, bar.open):
        # 一到场就跨价差 —— 吃单。成交在开盘价(比限价更优),但滑点之后
        # **不能差于限价**:限价的意义就是"不接受比这更差的价"。
        raw = slip.apply(bar.open, order.side)
        price = min(raw, order.price) if order.side is OrderSide.BUY else max(raw, order.price)

        if order.time_in_force is TimeInForce.POST_ONLY:
            return MatchResult(
                OrderStatus.REJECTED,
                reason="POST_ONLY 订单在开盘即可成交,会成为吃单",
            )
        return _filled(order, spec, price, is_maker=False)

    if _touches(order, bar):
        # 挂住后被触及 —— 挂单成交,按限价成交,不计滑点。
        return _filled(order, spec, order.price, is_maker=True)

    # 本根 bar 未成交。IOC / FOK 在无深度模型下行为一致,都是直接撤单。
    if order.time_in_force in (TimeInForce.IOC, TimeInForce.FOK):
        return MatchResult(
            OrderStatus.CANCELED,
            reason=f"{order.time_in_force.value.upper()} 未能立即成交,撤单",
        )
    return MatchResult(OrderStatus.NEW, reason="限价未被触及", resting=True)


def _filled(
    order: Order, spec: InstrumentSpec, price: Decimal, *, is_maker: bool
) -> MatchResult:
    return MatchResult(
        status=OrderStatus.FILLED,
        filled_qty=order.signed_qty,
        fill_price=price,
        is_maker=is_maker,
        fee=fee_for(spec, order.signed_qty, price, is_maker=is_maker),
    )


def clamp_reduce_only(order: Order, position_qty: Decimal) -> Order:
    """把只减仓单的数量压到不超过当前持仓。

    交易所的行为是截断而不是拒绝,这里保持一致。方向是否正确由
    `orders.validate_order` 先行把关,这里只管数量。
    """
    if not order.reduce_only:
        return order
    return replace(order, qty=min(order.qty, abs(position_qty)))
