"""下单量相对市场深度的安全阀(实盘)。

**在这之前,实盘唯一的规模约束是 `max_notional_per_tick`,而它只看一次 tick
的名义总额,不看任何单个标的撑不撑得住。** 上限设 5 万、top_n=3 等权,每个
标的约 1.67 万美元;而本项目库里 AKE 的 1h `quote_volume` 中位数是 **8000
美元**——这一单是那个市场整整一小时全部成交额的 208%。杠杆上限、保证金
缓冲、名义上限、回撤熔断会全部通过,订单照发。

标的池那边也没有任何东西会拦住它:25 个内置因子里没有一个表达"这个市场
太小不能交易",`volume_ratio_5_20` 是相对量比,微盘放量反而得高分。

**只拦增加敞口的单,永远不拦减仓。** 一个已经建起来的超额仓位,禁止它平仓
比让它平掉危险得多——规模问题在那时已经既成事实,而把人锁在里面是另一个
更糟的问题。这条不是"顺手放宽",是这个安全阀能安全存在的前提。

**流动性数据缺失时拦下加仓**,这和回测那边的冲击成本模型(`SlippageModel`,
缺 `quote_volume` 时退回只算固定滑点、不猜)选了相反的方向,是有意的:那边
算错只是成本估得不准,这边放行的是真金白银的一单。
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

from app.domain.market_data import Kline
from app.engine.orders import Order

DEFAULT_LOOKBACK = 20
"""算"一根 bar 通常能吸收多少钱"时回看几根。与
`BacktestEngine.liquidity_lookback` 的默认值一致——回测与实盘对"参与率"
这个词的定义必须是同一个,否则回测里安全的仓位到了实盘会被拦下(或者更糟,
反过来)。`tests/test_liquidity_guard.py::TestAgreesWithTheBacktestEngine`
钉住这一点。
"""


@dataclass(frozen=True)
class LiquidityBreach:
    """一笔因为相对市场太大而没有下出去的加仓。"""

    symbol: str
    reason: str
    notional: Decimal
    typical_bar_notional: Decimal | None
    """`None` 表示这个标的的流动性根本估不出来(缺 `quote_volume`)。"""

    participation: Decimal | None


def typical_bar_notional(
    klines: Sequence[Kline], lookback: int = DEFAULT_LOOKBACK
) -> Decimal | None:
    """近 `lookback` 根 bar 的 `quote_volume` **中位数**。估不出来返回 `None`。

    取中位数不取均值:成交额是重尾的,一根放量 bar 能把均值抬高几倍,于是
    所有单都被判成"很容易成交"——而那恰恰是最需要谨慎的地方。
    """
    values = sorted(
        k.quote_volume for k in klines[-lookback:] if k.quote_volume is not None and k.quote_volume > 0
    )
    if not values:
        return None
    middle = len(values) // 2
    if len(values) % 2 == 1:
        return values[middle]
    return (values[middle - 1] + values[middle]) / 2


def _increases_exposure(position_qty: Decimal, order: Order) -> bool:
    """这一单会不会把敞口做大。

    按**绝对值**判定而不是按方向:一张反向单如果大到翻过头去(多头 1 手卖
    3 手 = 净空 2 手),敞口是变大了的,那种单一样该受这个闸约束。
    """
    return abs(position_qty + order.signed_qty) > abs(position_qty)


def screen(
    orders: Sequence[Order],
    *,
    positions: Mapping[str, Decimal],
    marks: Mapping[str, Decimal],
    klines_by_symbol: Mapping[str, Sequence[Kline]],
    max_participation: Decimal,
    lookback: int = DEFAULT_LOOKBACK,
) -> tuple[list[Order], list[LiquidityBreach]]:
    """筛掉相对市场过大的加仓。返回(放行的单, 被拦下的)。

    `max_participation` 是比例(`0.1` = 一单最多占一根典型 bar 成交额的 10%)。
    """
    allowed: list[Order] = []
    breaches: list[LiquidityBreach] = []

    for order in orders:
        position_qty = positions.get(order.symbol, Decimal(0))
        if not _increases_exposure(position_qty, order):
            allowed.append(order)
            continue

        mark = marks.get(order.symbol)
        if mark is None:
            # 没有标记价就算不出名义价值。这种情况下调仓器本来也不会给出
            # 这个标的的单(它要用标记价算权重),走到这里说明上游变了,
            # 按"估不出来就不放行加仓"处理。
            breaches.append(
                LiquidityBreach(
                    symbol=order.symbol, reason="没有标记价,无法判断这一单相对市场有多大",
                    notional=Decimal(0), typical_bar_notional=None, participation=None,
                )
            )
            continue

        notional = order.qty * mark
        typical = typical_bar_notional(klines_by_symbol.get(order.symbol, ()), lookback)
        if typical is None:
            breaches.append(
                LiquidityBreach(
                    symbol=order.symbol,
                    reason="没有成交额数据,估不出这个市场能吸收多大的单,加仓不放行",
                    notional=notional, typical_bar_notional=None, participation=None,
                )
            )
            continue

        participation = notional / typical
        if participation > max_participation:
            breaches.append(
                LiquidityBreach(
                    symbol=order.symbol,
                    reason=(
                        f"下单名义额 {notional:.0f} 达到该标的一根 bar 典型成交额 "
                        f"{typical:.0f} 的 {participation:.0%},超过上限 "
                        f"{max_participation:.0%},本标的加仓不下单"
                    ),
                    notional=notional, typical_bar_notional=typical, participation=participation,
                )
            )
            continue

        allowed.append(order)

    return allowed, breaches
