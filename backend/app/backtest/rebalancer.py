"""调仓器:目标权重 + 当前持仓 + 合约规则 → 订单列表(Task 18)。

DESIGN.md §5.3 直言这是"业余实现最常出错的地方",四个坑各自独立:

1. **合约粒度**——数量必须落在 `qty_step` 上,且**向零取整**(不是向下取整:
   空头向下取整会放大敞口)。
2. **最小下单量 / 最小名义价值**——够不着的目标达不成,必须**记录偏差**而不是
   悄悄按 0 处理。
3. **保证金约束**——加仓总量受可用保证金限制,超了要按比例缩减。
4. **调仓顺序**——**先减后加**。顺序错了会在中途保证金不足,而最终状态明明是
   合法的。这个坑最隐蔽,因为它只在保证金紧张时才发作。

**本模块是纯函数**:不碰账户状态,只产出订单与一份"哪些目标没达成"的报告。
调用方(策略/引擎)负责把订单交给撮合。这样调仓逻辑可以脱离整个回测单测。
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal

from app.backtest.engine import maker_limit_order, market_order
from app.engine.account import Account, available_margin, equity
from app.engine.orders import Order, round_qty
from app.engine.position import Position, notional
from app.engine.spec import InstrumentSpec

#: 加仓时保留的可用保证金比例。**不把保证金用到 100%** —— 调仓成交在下一根
#: 开盘价(AD-4),那个价格与决策时的标记价必然有偏差,吃满保证金会让一次
#: 正常的价格波动直接演变成"下单时算得刚好、成交时保证金不够"。
#:
#: **它有一个必须知道的直接代价:缓冲会成比例地压低总敞口。** 权重合计 1.0、
#: 杠杆 1 时需要占满全部保证金,于是被按 (1 − 缓冲) 缩减 —— 每个 20% 的目标
#: 实际变成 18%。实测(见 `tasks/todo.md` Task 18)证实:大账户上的权重偏差
#: **完全来自这个缓冲**,而不是合约粒度;粒度误差随资金增大收敛到 0,缓冲
#: 误差恒定为 `权重 × 缓冲`。
#:
#: 这是**刻意的保守**,不是精度问题。理解这个取舍的调用方可以传 0 关掉它。
DEFAULT_MARGIN_BUFFER = Decimal("0.10")

#: 权重变化小于此值不产生订单。避免为了 0.1% 的偏差付一次手续费。
DEFAULT_MIN_WEIGHT_CHANGE = Decimal("0.005")


@dataclass(frozen=True)
class Adjustment:
    """一个标的的调仓意图。"""

    symbol: str
    current_qty: Decimal
    target_qty: Decimal
    target_weight: Decimal

    @property
    def delta(self) -> Decimal:
        return self.target_qty - self.current_qty

    @property
    def releases_margin(self) -> bool:
        """是否减小敞口。**这是"先减后加"排序的判据。**

        用**名义敞口的绝对值**变化判断,而不是 delta 的符号:空头减仓的
        delta 是正数、多头减仓的 delta 是负数,按符号分类会把两者拆散。
        """
        return abs(self.target_qty) < abs(self.current_qty)


@dataclass(frozen=True)
class SkippedAdjustment:
    """没能下出去的调仓及原因。**必须留痕。**

    策略以为自己调到了目标权重、实际没调成,是回测与实盘分叉的典型来源。
    静默跳过会让这种分叉完全不可见。
    """

    symbol: str
    reason: str
    target_weight: Decimal
    achieved_weight: Decimal


@dataclass
class RebalancePlan:
    orders: list[Order] = field(default_factory=list)
    """**已按"先减后加"排序**,调用方按序提交即可。"""

    target_weights: dict[str, Decimal] = field(default_factory=dict)
    achieved_weights: dict[str, Decimal] = field(default_factory=dict)
    skipped: list[SkippedAdjustment] = field(default_factory=list)
    scaled_down: Decimal | None = None
    """保证金不足时加仓被缩减的比例(1 = 未缩减)。None 表示没有加仓。"""

    def deviation(self, symbol: str) -> Decimal:
        """实际权重与目标权重之差。合约粒度决定了它几乎不可能恰好是 0。"""
        return self.achieved_weights.get(symbol, Decimal(0)) - self.target_weights.get(
            symbol, Decimal(0)
        )

    @property
    def max_deviation(self) -> Decimal:
        if not self.target_weights:
            return Decimal(0)
        return max(abs(self.deviation(s)) for s in self.target_weights)


def _round_toward_zero(qty: Decimal, step: Decimal) -> Decimal:
    """把数量取整到 `qty_step` 的整数倍,**朝零的方向**。

    `orders.round_qty` 是向下取整、且只接受无符号量。直接拿它处理带符号的
    目标数量会出错:−1.7 向下取整成 −2,**空头敞口被放大**了。调仓必须
    永远朝"更小的敞口"取整,所以这里对绝对值取整再还原符号。
    """
    magnitude = round_qty(abs(qty), step)
    return magnitude if qty >= 0 else -magnitude


def plan_rebalance(
    targets: Mapping[str, Decimal],
    account: Account,
    specs: Mapping[str, InstrumentSpec],
    marks: Mapping[str, Decimal],
    *,
    leverage: Decimal = Decimal(1),
    min_weight_change: Decimal = DEFAULT_MIN_WEIGHT_CHANGE,
    margin_buffer: Decimal = DEFAULT_MARGIN_BUFFER,
    maker_offset_bps: Decimal | None = None,
) -> RebalancePlan:
    """把目标权重变成一串可执行的订单。

    `targets` 是**带符号**的权重:正=做多,负=做空。权重的分母是
    `权益 × leverage`,所以 `{"BTC": 0.5, "ETH": 0.5}` 配 `leverage=2`
    表示两个标的各占权益的 1 倍敞口,合计 2 倍。

    未出现在 `targets` 里的**已有持仓会被平掉**——"目标权重"是一份完整的
    目标状态描述,不是增量指令。这一点容易误用,所以让它显式:想保留某个
    仓位就必须把它写进 targets。

    `maker_offset_bps` 为 `None`(默认)时产出**市价单**,与这个参数加入
    之前逐字节等价。给了数值则改为挂在标记价 ± 该基点数的 post-only 限价单
    ——调仓的手续费差额是 taker 与 maker 的差(Gate.io 的 maker 是返佣,
    两者差 0.00085),而手续费恰恰是盈亏归因里最常见的那个"最大拖累"。

    **代价是订单可能不成交。** 不成交意味着这一轮没调到目标权重;下一轮
    会从**实际持仓**重新算,所以偏差不会累积,但"目标权重"与"实际权重"
    之间的差距会比市价调仓时大。`RebalancePlan.achieved_weights` 记的是
    "如果这些单都成交了会达到什么",不是"一定会达到"——挂单模式下这两者
    第一次有了实质区别。
    """
    plan = RebalancePlan(target_weights=dict(targets))
    account_equity = equity(account, specs, marks)
    if account_equity <= 0:
        for symbol, weight in targets.items():
            plan.skipped.append(
                SkippedAdjustment(symbol, "账户权益非正,无法调仓", weight, Decimal(0))
            )
        return plan

    budget = account_equity * leverage
    adjustments = _build_adjustments(
        targets, account, specs, marks, budget, plan, min_weight_change
    )

    releasing = [a for a in adjustments if a.releases_margin]
    increasing = [a for a in adjustments if not a.releases_margin]

    # --- 先减后加:先在假想账户上应用减仓,再看还剩多少保证金 ---
    after_reductions = _apply(account, releasing, marks)
    free = available_margin(after_reductions, specs, marks) * (Decimal(1) - margin_buffer)
    increasing, plan.scaled_down = _fit_to_margin(
        increasing, specs, marks, free, leverage, plan, budget
    )

    for adjustment in [*releasing, *increasing]:
        if maker_offset_bps is None:
            plan.orders.append(market_order(adjustment.symbol, adjustment.delta))
        else:
            plan.orders.append(
                maker_limit_order(
                    adjustment.symbol,
                    adjustment.delta,
                    marks[adjustment.symbol],
                    maker_offset_bps,
                    specs[adjustment.symbol].tick_size,
                )
            )
        plan.achieved_weights[adjustment.symbol] = _weight_of(
            adjustment.target_qty, marks[adjustment.symbol], budget
        )

    # 没产生订单的标的,实际权重就是它现在的权重。
    for symbol in targets:
        if symbol not in plan.achieved_weights:
            plan.achieved_weights[symbol] = _weight_of(
                _current_qty(account, symbol), marks.get(symbol, Decimal(0)), budget
            )

    return plan


def _build_adjustments(
    targets: Mapping[str, Decimal],
    account: Account,
    specs: Mapping[str, InstrumentSpec],
    marks: Mapping[str, Decimal],
    budget: Decimal,
    plan: RebalancePlan,
    min_weight_change: Decimal,
) -> list[Adjustment]:
    """把权重换算成数量,并过滤掉下不出去的调整。"""
    adjustments: list[Adjustment] = []
    # 未出现在 targets 里的持仓 → 目标权重为 0(平掉)
    everything = {**{s: Decimal(0) for s in account.positions}, **targets}

    for symbol in sorted(everything):
        weight = everything[symbol]
        spec, mark = specs.get(symbol), marks.get(symbol)
        current = _current_qty(account, symbol)

        if spec is None or mark is None or mark <= 0:
            if weight != 0:
                plan.skipped.append(
                    SkippedAdjustment(symbol, "缺少合约规格或标记价", weight, Decimal(0))
                )
            continue

        raw_target = weight * budget / mark
        target = _round_toward_zero(raw_target, spec.qty_step)
        delta = target - current
        current_weight = _weight_of(current, mark, budget)

        # **目标被合约粒度抹成了 0,但策略要的不是 0** —— 这必须记录。
        # 小资金账户 + 粗粒度合约下很容易发生:策略以为自己持有 50% 仓位,
        # 实际是 0%。若在这里跟着 `delta == 0` 一起静默跳过,这个偏差就
        # 彻底不可见了 —— 而它恰恰是最该被看见的一种。
        if target == 0 and weight != 0 and abs(weight) >= min_weight_change:
            plan.skipped.append(
                SkippedAdjustment(
                    symbol,
                    f"目标数量按步长 {spec.qty_step} 取整后为 0,合约粒度够不着",
                    weight,
                    current_weight,
                )
            )
            continue

        if delta == 0:
            continue

        if abs(weight - current_weight) < min_weight_change:
            continue

        # **合约粒度够不着**:目标非零但取整后成了零,或增量小于最小下单量。
        if target != 0 and abs(target) < spec.min_qty:
            plan.skipped.append(
                SkippedAdjustment(
                    symbol,
                    f"目标数量 {abs(target)} 低于最小下单量 {spec.min_qty}",
                    weight,
                    current_weight,
                )
            )
            continue
        if abs(delta) < spec.min_qty:
            plan.skipped.append(
                SkippedAdjustment(
                    symbol,
                    f"调整量 {abs(delta)} 低于最小下单量 {spec.min_qty}",
                    weight,
                    current_weight,
                )
            )
            continue
        if spec.min_notional > 0 and abs(delta) * mark < spec.min_notional:
            plan.skipped.append(
                SkippedAdjustment(
                    symbol,
                    f"调整名义价值 {abs(delta) * mark} 低于下限 {spec.min_notional}",
                    weight,
                    current_weight,
                )
            )
            continue

        adjustments.append(
            Adjustment(
                symbol=symbol, current_qty=current, target_qty=target, target_weight=weight
            )
        )

    return adjustments


def _fit_to_margin(
    increasing: list[Adjustment],
    specs: Mapping[str, InstrumentSpec],
    marks: Mapping[str, Decimal],
    free_margin: Decimal,
    leverage: Decimal,
    plan: RebalancePlan,
    budget: Decimal,
) -> tuple[list[Adjustment], Decimal | None]:
    """保证金不足时**按比例**缩减所有加仓,而不是砍掉其中几个。

    按比例缩减保住了**组合的相对形状**——轮动策略要的是"这几个标的按这个
    比例持有",砍掉其中一个会让实际组合变成一个策略从未打算持有的东西。
    代价是每个标的都略微欠配,但那是可度量、可报告的偏差。
    """
    if not increasing:
        return increasing, None

    required = sum(
        (abs(a.delta) * marks[a.symbol] / leverage for a in increasing), Decimal(0)
    )
    if required <= free_margin or required == 0:
        return increasing, Decimal(1)

    ratio = free_margin / required if free_margin > 0 else Decimal(0)
    scaled: list[Adjustment] = []
    for adjustment in increasing:
        spec = specs[adjustment.symbol]
        mark = marks[adjustment.symbol]
        new_delta = _round_toward_zero(adjustment.delta * ratio, spec.qty_step)
        new_target = adjustment.current_qty + new_delta

        if new_delta == 0 or abs(new_delta) < spec.min_qty:
            plan.skipped.append(
                SkippedAdjustment(
                    adjustment.symbol,
                    f"保证金不足,缩减后的调整量低于最小下单量(可用 {free_margin:.2f})",
                    adjustment.target_weight,
                    _weight_of(adjustment.current_qty, mark, budget),
                )
            )
            continue

        scaled.append(
            Adjustment(
                symbol=adjustment.symbol,
                current_qty=adjustment.current_qty,
                target_qty=new_target,
                target_weight=adjustment.target_weight,
            )
        )

    return scaled, ratio


def _apply(
    account: Account, adjustments: list[Adjustment], marks: Mapping[str, Decimal]
) -> Account:
    """把一批调整应用到**假想账户**上,用来估算减仓后释放出的保证金。

    只改数量、不结算盈亏——这里要的是"保证金占用会变成多少",不是精确的
    成交结果。精确成交由撮合内核在下一根开盘完成。
    """
    from dataclasses import replace

    result = account
    for adjustment in adjustments:
        position = account.position(adjustment.symbol)
        if position is None:
            continue
        result = result.with_position(replace(position, qty=adjustment.target_qty))
    return result


def _current_qty(account: Account, symbol: str) -> Decimal:
    position = account.position(symbol)
    return position.qty if position is not None else Decimal(0)


def _weight_of(qty: Decimal, mark: Decimal, budget: Decimal) -> Decimal:
    """带符号权重 = 带符号名义敞口 / 预算。

    名义价值走内核的 `notional()` 而不是就地写一个 `qty * mark`:**名义价值
    不含合约乘数**这件事是 Task 12 用一个差 10000 倍的 bug 换来的,任何地方
    另写一遍都是在赌自己不会重蹈覆辙。
    """
    if budget == 0 or mark <= 0:
        return Decimal(0)
    probe = Position(symbol="", qty=qty, entry_price=mark, leverage=1)
    sign = Decimal(1) if qty >= 0 else Decimal(-1)
    return sign * notional(probe, mark) / budget
