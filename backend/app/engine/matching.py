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

  `SlippageModel.impact_bps_at_full_bar` 建模的是**规模的代价**,不是深度
  本身:一笔大单会付更差的均价,但仍然一次成交。现实里它会被拆到多根
  bar 上执行、而且中途价格会跑掉——这两件事 bar 级回测都给不了。规模大到
  滑点撞上 `max_total_bps` 时,引擎会把它报进降级清单,而不是给出一个
  看起来很精确的数字。
* **bar 内路径**:一根 bar 只有 OHLC,不知道高低点的先后。止损单因此按
  最不利的方式处理(见 `_stop_fill_price`)。
"""

import math
from dataclasses import dataclass, replace
from decimal import Decimal

from app.domain.enums import OrderSide, OrderStatus, OrderType, TimeInForce
from app.domain.market_data import Kline
from app.engine.orders import Order
from app.engine.spec import InstrumentSpec


@dataclass(frozen=True)
class SlippageModel:
    """滑点模型:固定部分 + 随订单大小增长的冲击成本。方向恒对交易者不利。

    **只对吃单成交生效。** 挂单成交是别人来吃你的价,你拿到的就是挂单价,
    再扣滑点等于凭空多收一笔成本。
    """

    bps: Decimal = Decimal(0)
    """与订单大小无关的固定部分:半个价差,加上零碎的常量成本。"""

    impact_bps_at_full_bar: Decimal = Decimal(0)
    """冲击成本系数,**0 = 关闭,与这个字段加入之前逐字节等价**。

    含义是"一笔吃掉整根 bar 全部成交额的单要付多少 bps",实际冲击按
    `系数 × sqrt(参与率)` 缩放。平方根而不是线性,是市场冲击最常用也
    最经得起检验的形状:前几手吃掉的是盘口最好的价,越往后越差,但
    深度本身也在补,所以成本增速低于规模增速。

    **这个参数存在的理由是标的之间的流动性差了五个数量级。** 实测本项目
    库里的 1h `quote_volume` 中位数:BTC 2.57 亿美元,AKE 8000 美元。同一笔
    一万美元的单,在 BTC 是一根 bar 的 0.004%,在 AKE 是 125%——固定 bps
    对这两者收同样的滑点,等于假装后者也能按理想价成交。
    """

    max_total_bps: Decimal = Decimal(5_000)
    """滑点总量的上限(默认 50%)。

    参与率大于 1(一笔单比整根 bar 的全部成交额还大)时冲击会继续涨,
    不设上限的话卖单能算出负价格。**这个上限不是在把成本调温和,恰恰相反
    ——撞到它说明这一单的规模已经超出了 bar 级回测能建模的范围**(现实里
    它会被拆到多根 bar 上执行,而不是在一个瞬间以某个很差的价成交),
    引擎会把这种情况报进降级清单。
    """

    def apply(
        self, price: Decimal, side: OrderSide, *, participation: Decimal | None = None
    ) -> Decimal:
        """买单成交价上浮,卖单下压——滑点永远站在交易者的对立面。

        `participation` = 订单名义价值 / 该标的一根 bar 的典型成交额。
        `None`(实时撮合没有 bar 的概念、或者流动性数据缺失)时只算固定部分。
        """
        total = self.bps + self._impact_bps(participation)
        if total == 0:
            return price
        factor = min(total, self.max_total_bps) / Decimal(10_000)
        return price * (Decimal(1) + factor) if side is OrderSide.BUY else price * (
            Decimal(1) - factor
        )

    def _impact_bps(self, participation: Decimal | None) -> Decimal:
        if self.impact_bps_at_full_bar == 0 or participation is None or participation <= 0:
            return Decimal(0)
        # Decimal 的 sqrt 走 `**Decimal("0.5")` 会丢精度也慢;这里精度要求
        # 不高(结果最终还要被 tick 取整),走 float 再回 Decimal 就够。
        return self.impact_bps_at_full_bar * Decimal(str(math.sqrt(float(participation))))

    def capped(self, participation: Decimal | None) -> bool:
        """这次滑点是不是撞上了 `max_total_bps` 上限。"""
        return self.bps + self._impact_bps(participation) > self.max_total_bps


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

    participation: Decimal | None = None
    """这一笔吃单占该标的一根 bar 典型成交额的比例。挂单成交与未成交为
    `None`——挂单不付冲击成本,报一个数字会让人以为它付了。"""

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


def _touches(order: Order, bar: Kline, *, requires_trade_through: bool = False) -> bool:
    """挂单价是否落在这根 bar 的价格区间内。

    `requires_trade_through` 决定"触及"还是"穿过"算成交:

    * `False`(默认,与这个参数加入之前逐字节等价):最低价**触及**买单价
      就算成交。这等于假设你排在那个价位队列的**最前面、而且没有任何竞争者**
      ——最低价恰好等于你的挂单价时,现实里成交的是队首那批人,排在后面的
      根本轮不到。
    * `True`:要求价格**穿过**你的挂单价(严格低于买单价 / 严格高于卖单价)。
      穿过意味着那个价位被吃穿了,队列清空了,你才轮得到——**而穿过同时
      意味着行情正在往对你不利的方向走**,这正是挂单真实成本的来源
      (逆向选择),也是"触及即成交"最乐观的地方。

    两者都不是真相:真相要有队列深度与逐笔成交量才算得出来,bar 级(以及
    本项目的 tick 级模拟)都给不了。**默认取乐观的那一侧是为了不改变既有
    结果,不是因为它更对**;所以关着它的时候报告里会带一条降级记录。
    """
    if order.price is None:
        return False
    if order.side is OrderSide.BUY:
        return bar.low < order.price if requires_trade_through else bar.low <= order.price
    return bar.high > order.price if requires_trade_through else bar.high >= order.price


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
    participation: Decimal | None = None,
    requires_trade_through: bool = False,
) -> MatchResult:
    """把一张订单与一根 bar 撮合。

    `is_first_bar` 区分"订单刚到场的那根 bar"与"后续 bar":限价单只有在
    刚到场时才可能因为立即可成交而被判成 taker;挂住之后再成交一律 maker。
    这个区分正是 DESIGN.md §4.4(5) 的规则本身,不能省。

    数量取整与合法性校验由 `orders.validate_order` 负责,这里假定入参已合法。

    `participation` 是这一单相对该标的一根 bar 典型成交额的比例,由调用方
    (引擎)算好传进来。**不在这里就地用 `bar.quote_volume` 算**:那是正在
    成交的这根 bar 的**已实现**成交额,在成交发生的那一刻还不可知,用它等于
    引一条新的未来函数进来——高成交额的 bar 往往也是大涨大跌的 bar,"刚好
    赶上放量所以成本低"会系统性地让回测偏乐观。引擎给的是收盘过的历史 bar
    的中位数,那是决策时刻真的能知道的东西。
    """
    slip = slippage or SlippageModel()

    if order.order_type is OrderType.MARKET:
        price = slip.apply(bar.open, order.side, participation=participation)
        return _filled(order, spec, price, is_maker=False, participation=participation)

    if order.order_type is OrderType.STOP_MARKET:
        trigger_price = _stop_fill_price(order, bar)
        if trigger_price is None:
            return MatchResult(
                OrderStatus.NEW, reason="触发价未被触及", resting=True
            )
        return _filled(
            order, spec, slip.apply(trigger_price, order.side, participation=participation),
            is_maker=False, participation=participation,
        )

    if order.order_type is OrderType.TAKE_PROFIT:
        trigger_price = _take_profit_fill_price(order, bar)
        if trigger_price is None:
            return MatchResult(
                OrderStatus.NEW, reason="触发价未被触及", resting=True
            )
        return _filled(
            order, spec, slip.apply(trigger_price, order.side, participation=participation),
            is_maker=False, participation=participation,
        )

    if order.order_type is OrderType.STOP_LIMIT:
        if _stop_fill_price(order, bar) is None:
            return MatchResult(OrderStatus.NEW, reason="触发价未被触及", resting=True)
        # 触发后转为限价单,在**同一根 bar** 内按限价规则处理。
        return _match_limit(
            replace(order, order_type=OrderType.LIMIT), spec, bar, slip, is_first_bar,
            participation, requires_trade_through,
        )

    return _match_limit(
        order, spec, bar, slip, is_first_bar, participation, requires_trade_through
    )


def _match_limit(
    order: Order,
    spec: InstrumentSpec,
    bar: Kline,
    slip: SlippageModel,
    is_first_bar: bool,
    participation: Decimal | None = None,
    requires_trade_through: bool = False,
) -> MatchResult:
    """限价单撮合。maker/taker 的判定全部集中在这里。"""
    assert order.price is not None  # validate_order 已保证

    if is_first_bar and is_marketable(order, bar.open):
        # 一到场就跨价差 —— 吃单。成交在开盘价(比限价更优),但滑点之后
        # **不能差于限价**:限价的意义就是"不接受比这更差的价"。
        raw = slip.apply(bar.open, order.side, participation=participation)
        price = min(raw, order.price) if order.side is OrderSide.BUY else max(raw, order.price)

        if order.time_in_force is TimeInForce.POST_ONLY:
            return MatchResult(
                OrderStatus.REJECTED,
                reason="POST_ONLY 订单在开盘即可成交,会成为吃单",
            )
        return _filled(order, spec, price, is_maker=False, participation=participation)

    if _touches(order, bar, requires_trade_through=requires_trade_through):
        # 挂住后被触及 —— 挂单成交,按限价成交,不计滑点。
        # `participation` 照样传进去,由 `_filled` 按 maker/taker 决定丢不丢。
        # **不在这里就地传 None**:那样"挂单不付冲击成本"这条规则会散在每个
        # 调用点上,少写一处就是一次静默的多收费,而且从 `_filled` 里看不出来。
        return _filled(
            order, spec, order.price, is_maker=True, participation=participation
        )

    # 本根 bar 未成交。IOC / FOK 在无深度模型下行为一致,都是直接撤单。
    if order.time_in_force in (TimeInForce.IOC, TimeInForce.FOK):
        return MatchResult(
            OrderStatus.CANCELED,
            reason=f"{order.time_in_force.value.upper()} 未能立即成交,撤单",
        )
    return MatchResult(OrderStatus.NEW, reason="限价未被触及", resting=True)


def _filled(
    order: Order,
    spec: InstrumentSpec,
    price: Decimal,
    *,
    is_maker: bool,
    participation: Decimal | None = None,
) -> MatchResult:
    return MatchResult(
        status=OrderStatus.FILLED,
        filled_qty=order.signed_qty,
        fill_price=price,
        is_maker=is_maker,
        fee=fee_for(spec, order.signed_qty, price, is_maker=is_maker),
        # 挂单成交不付冲击成本(它不吃盘口),所以不带这个数字出去。
        participation=None if is_maker else participation,
    )


def clamp_reduce_only(order: Order, position_qty: Decimal) -> Order:
    """把只减仓单的数量压到不超过当前持仓。

    交易所的行为是截断而不是拒绝,这里保持一致。方向是否正确由
    `orders.validate_order` 先行把关,这里只管数量。
    """
    if not order.reduce_only:
        return order
    return replace(order, qty=min(order.qty, abs(position_qty)))
