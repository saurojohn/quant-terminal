"""订单模型、精度取整与下单校验。

撮合逻辑在 `app/engine/matching.py`;这里只负责"这张订单合不合法、参数怎么
规整到合约允许的粒度"。分成两个文件是因为两件事的失败模式完全不同:校验
错了会**放行**本该被拒的订单(回测里凭空多出成交),撮合错了会**算错**成交
价与费用。

**关于"整数张"这条常见规则——实测证明它不普遍成立。** 详见 `qty_step` 的
说明与 `tasks/todo.md` Task 15 实测发现 1。
"""

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from app.domain.enums import OrderSide, OrderType, TimeInForce
from app.engine.account import Account, available_margin
from app.engine.position import notional
from app.engine.spec import InstrumentSpec


@dataclass(frozen=True)
class Order:
    """一张订单。数量以**标的数量**计,与 `Position.qty` 同口径。"""

    symbol: str
    side: OrderSide
    order_type: OrderType
    qty: Decimal
    """无符号下单量。方向由 `side` 表达。"""

    price: Decimal | None = None
    """限价。市价单为 None。"""

    stop_price: Decimal | None = None
    """触发价。仅止损/止盈单使用。"""

    reduce_only: bool = False
    time_in_force: TimeInForce = TimeInForce.GTC
    client_order_id: str | None = None

    @property
    def signed_qty(self) -> Decimal:
        """带符号下单量,买正卖负——与 `apply_fill` 的入参口径一致。"""
        return self.qty if self.side is OrderSide.BUY else -self.qty

    @property
    def is_taker_by_type(self) -> bool:
        """按订单类型即可判定为吃单的(市价与止损市价)。

        限价单是 maker 还是 taker 取决于**成交时的价格关系**,不能只看类型,
        所以不在这里判定(见 `matching.match_order`)。
        """
        return self.order_type in (OrderType.MARKET, OrderType.STOP_MARKET)


# ----------------------------------------------------------------------
# 精度取整
# ----------------------------------------------------------------------


def round_qty(qty: Decimal, step: Decimal) -> Decimal:
    """把数量向下取整到 `qty_step` 的整数倍。

    **只向下,不四舍五入。** 向上取整会让实际下单量超过策略意图,在保证金
    刚好够用时直接导致下单被拒或超额占用;向下取整最坏只是少买一点。
    回测里"多买"和"少买"的风险不对称,所以这里不对称处理。
    """
    if step <= 0:
        raise ValueError(f"qty_step 必须为正,收到 {step}")
    return (qty / step).to_integral_value(rounding=ROUND_FLOOR) * step


def round_price(price: Decimal, tick: Decimal, side: OrderSide) -> Decimal:
    """把限价取整到 `tick_size` 的整数倍,**朝不利于立即成交的方向**。

    买单向下、卖单向上。理由同 `round_qty` 的不对称:朝有利方向取整会让
    回测中的成交比现实更容易发生——那是一种系统性乐观,而且很隐蔽,因为
    每次只差一个 tick。

    交易所会直接拒绝不符合 tick 的价格,所以取整本身是必须做的;能选的
    只是方向。
    """
    if tick <= 0:
        raise ValueError(f"tick_size 必须为正,收到 {tick}")
    rounding = ROUND_FLOOR if side is OrderSide.BUY else ROUND_CEILING
    return (price / tick).to_integral_value(rounding=rounding) * tick


def is_valid_qty(qty: Decimal, spec: InstrumentSpec) -> bool:
    """数量是否落在合约允许的粒度上。

    判据是 **`qty` 是 `qty_step` 的整数倍**,而不是"换算成整数张"——
    见 `validate_order` 的说明。
    """
    if spec.qty_step <= 0:
        return False
    return (qty / spec.qty_step) % 1 == 0


# ----------------------------------------------------------------------
# 下单校验
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class Rejection:
    """订单被拒的结构化原因。

    用结构化对象而非裸字符串,是为了让上层能按 `code` 分流(例如"保证金
    不足"要触发降杠杆重试,"精度不合规"则是策略 bug),同时 `message`
    保留可读细节供报告展示。
    """

    code: str
    message: str


def validate_order(
    order: Order,
    spec: InstrumentSpec,
    account: Account,
    specs: dict[str, InstrumentSpec],
    mark_prices: dict[str, Decimal],
    reference_price: Decimal,
    *,
    opening_leverage: int = 1,
) -> Rejection | None:
    """下单前校验。通过返回 None,否则返回拒绝原因。

    `reference_price` 用于估算名义价值与保证金占用:限价单用限价,市价单
    用当前标记价。

    `opening_leverage` 只在这个合约**当前没有仓位**时才生效——决定"如果
    这笔单真的把仓位从 0 开出来,会用多少杠杆"。默认值 1 是刻意选的保守
    上限:用比真实开仓杠杆更低的杠杆估算,只会让所需保证金算得比实际更高
    (校验偏严,顶多多拒几笔本该通过的单),不会像用 `spec.max_leverage`
    估算那样偏松(校验形同虚设,放行本该拒绝的单)——两种偏差里,前者是
    能接受的代价,后者是真实的资金安全问题(代码审查发现)。调用方知道
    真实开仓杠杆时应当显式传入,不依赖这个保守默认值。

    **关于"必须是整数张"——这条规则被实测推翻了,不要加回来。**
    绝大多数合约确实只能按整张下单(`qty_step == contract_size`),但实测
    889 个合约中有 15 个开启了 `enable_decimal`,允许 **0.1 张**的粒度,
    其中包含 ETH、SOL、XRP、TRX、PEPE——任何白名单都会有它们。对这些合约
    强制整数张会把合法订单全部拒掉。

    正确的判据是**数量为 `qty_step` 的整数倍**:适配器已经把两种情况都
    折进 `qty_step`(普通合约 = contract_size,decimal 合约 = 0.1 ×
    contract_size),内核因此不需要知道 `enable_decimal` 这个交易所概念。
    """
    if order.qty <= 0:
        return Rejection("invalid_qty", f"下单量必须为正,收到 {order.qty}")

    if order.qty < spec.min_qty:
        return Rejection(
            "below_min_qty", f"下单量 {order.qty} 低于最小下单量 {spec.min_qty}"
        )

    if not is_valid_qty(order.qty, spec):
        return Rejection(
            "qty_step",
            f"下单量 {order.qty} 不是最小变动单位 {spec.qty_step} 的整数倍",
        )

    for label, price in (("限价", order.price), ("触发价", order.stop_price)):
        if price is None:
            continue
        if price <= 0:
            return Rejection("invalid_price", f"{label}必须为正,收到 {price}")
        if (price / spec.tick_size) % 1 != 0:
            return Rejection(
                "tick_size", f"{label} {price} 不是最小价格变动 {spec.tick_size} 的整数倍"
            )

    if order.order_type is OrderType.LIMIT and order.price is None:
        return Rejection("missing_price", "限价单必须给出限价")
    if (
        order.order_type in (OrderType.STOP_MARKET, OrderType.STOP_LIMIT, OrderType.TAKE_PROFIT)
        and order.stop_price is None
    ):
        return Rejection("missing_stop_price", f"{order.order_type.value} 必须给出触发价")
    if order.order_type is OrderType.STOP_LIMIT and order.price is None:
        return Rejection("missing_price", "止损限价单必须同时给出触发价与限价")

    order_notional = order.qty * reference_price
    if spec.min_notional > 0 and order_notional < spec.min_notional:
        return Rejection(
            "below_min_notional",
            f"名义价值 {order_notional} 低于下限 {spec.min_notional}",
        )

    if order.reduce_only:
        rejection = _validate_reduce_only(order, account)
        if rejection is not None:
            return rejection
        # 只减仓的订单不增加保证金占用,跳过保证金校验。
        return None

    return _validate_margin(order, spec, account, specs, mark_prices, order_notional, opening_leverage)


def _validate_reduce_only(order: Order, account: Account) -> Rejection | None:
    """`reduce_only` 必须真的在减仓。

    无持仓、或方向与持仓相同,都意味着这张单会**开新仓**——那正是
    `reduce_only` 承诺不会发生的事。静默放行会让"平仓单"悄悄变成反向开仓,
    这是策略里极难排查的一类 bug,所以直接拒绝。
    """
    position = account.position(order.symbol)
    if position is None or position.is_flat:
        return Rejection("reduce_only_no_position", f"{order.symbol} 无持仓,只减仓单无效")
    if (position.qty > 0) == (order.signed_qty > 0):
        return Rejection(
            "reduce_only_wrong_side",
            f"只减仓单方向与持仓相同({'多' if position.is_long else '空'}头),会开新仓",
        )
    return None


def _validate_margin(
    order: Order,
    spec: InstrumentSpec,
    account: Account,
    specs: dict[str, InstrumentSpec],
    mark_prices: dict[str, Decimal],
    order_notional: Decimal,
    opening_leverage: int,
) -> Rejection | None:
    """保证金与风险限额校验。

    保证金占用按**开仓方向**估算的最坏情况:若订单会加仓,占用是新增名义
    价值 / 杠杆;若会减仓(但未标 reduce_only),实际占用会下降,这里按 0
    处理而不是按负数——把减仓当成"释放保证金"再允许更大的仓位,是一种会
    自我强化的乐观。

    **无持仓时用 `opening_leverage`,不是 `spec.max_leverage`。** 后者是
    实测踩过的坑(代码审查发现):`spec.max_leverage` 往往是 50x-100x,
    是这个合约理论上允许的最高杠杆,不是这笔单实际会用的杠杆——真实开仓
    杠杆由调用方决定(`app/services/paper_engine.py` 是 `DEFAULT_OPENING_
    LEVERAGE`,回测引擎是 `BacktestConfig.default_leverage`),用
    `max_leverage` 去估算所需保证金,会把保证金算得远低于成交后实际占用的
    数字,校验形同虚设——一笔在真实开仓杠杆下资金不够的订单会被放行。
    """
    position = account.position(order.symbol)
    leverage = position.leverage if position is not None else opening_leverage

    increases = (
        position is None
        or position.is_flat
        or (position.qty > 0) == (order.signed_qty > 0)
    )
    if not increases:
        return None

    required = order_notional / leverage
    free = available_margin(account, specs, mark_prices)
    if required > free:
        return Rejection(
            "insufficient_margin",
            f"需要保证金 {required:.4f},可用 {free:.4f}",
        )

    if spec.margin_tiers:
        position_notional = (
            notional(position, mark_prices[order.symbol])
            if position is not None and order.symbol in mark_prices
            else Decimal(0)
        )
        cap = spec.margin_tiers[-1].notional_cap
        if position_notional + order_notional > cap:
            return Rejection(
                "risk_limit",
                f"成交后名义价值 {position_notional + order_notional} 超过风险限额上限 {cap}",
            )

    return None
