"""强平判定、强平价求解与强平执行。

**强平价是解出来的,不是套公式套出来的。** 设计文档 §4.4 特意这样要求,
理由是网上流传的强平价公式几乎都隐含"维持保证金率固定"的假设,而分档
保证金下这个假设不成立:

    档位由名义价值决定 → 名义价值 = |数量| × 价格 → 价格正是我们要求的未知数

这是个不动点问题。本模块的解法是:**逐档代入线性公式求解,再回代检验解
是否真的落在该档区间内**。能这么做的前提是不变量函数连续——而它之所以
连续,正是因为速算额(deduction)的存在(见 `app/domain/margin.py`)。
连续 + 严格单调 ⟹ 根存在且唯一。

这个前提不是假设,`tests/test_kernel_liquidation.py` 用两种**互相独立**的
方法验证:解析解 vs 对真实不变量做二分法。两者必须一致。
"""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal

from app.domain.enums import MarginMode
from app.domain.instruments import MarginTier
from app.engine.account import (
    Account,
    equity,
    position_maintenance_margin,
    total_maintenance_margin,
)
from app.engine.position import Position, apply_fill, notional, unrealized_pnl
from app.engine.spec import InstrumentSpec

# ----------------------------------------------------------------------
# 不变量
# ----------------------------------------------------------------------


def margin_surplus(
    position: Position,
    spec: InstrumentSpec,
    mark_price: Decimal,
    backing: Decimal,
) -> Decimal:
    """强平不变量的余量:`backing + 未实现盈亏 − 维持保证金`。

    **< 0 即触发强平。** 全仓与逐仓的差别完全被 `backing` 这一个参数吸收:

    * 逐仓:`backing = position.isolated_margin`(这个仓位自己那笔钱)
    * 全仓:`backing = 钱包余额 + 其他仓位浮盈 − 其他仓位维持保证金`

    把两者统一成同一个函数,是为了让强平价求解器只需要写一遍——两套公式
    各写一遍是这类代码最常见的分叉点,改了一边忘了另一边就会静默不一致。
    """
    return (
        backing
        + unrealized_pnl(position, mark_price)
        - position_maintenance_margin(position, spec, mark_price)
    )


def cross_backing(
    account: Account,
    specs: Mapping[str, InstrumentSpec],
    mark_prices: Mapping[str, Decimal],
    symbol: str,
) -> Decimal:
    """全仓模式下,某个仓位背后的"其他资金"。

    = 钱包余额 + 其他仓位的未实现盈亏 − 其他仓位的维持保证金。

    **这意味着全仓的"强平价"是有条件的**:它假定其他仓位的标记价不动。
    交易所界面上显示的全仓强平价也是这个含义。组合里任何一个标的的价格
    变化,都会让其余标的的强平价一起移动——这不是实现缺陷,是全仓的本质。
    """
    backing = account.wallet_balance
    for other, position in account.positions.items():
        if other == symbol or other not in specs or other not in mark_prices:
            continue
        mark = mark_prices[other]
        backing += unrealized_pnl(position, mark)
        backing -= position_maintenance_margin(position, specs[other], mark)
    return backing


# ----------------------------------------------------------------------
# 强平价求解
# ----------------------------------------------------------------------


def _solve_for_tier(
    position: Position,
    tier: MarginTier,
    backing: Decimal,
    liquidation_fee_rate: Decimal = Decimal(0),
) -> Decimal | None:
    """在**假定**落在给定档位的前提下解出临界价。

    对该档位,维持保证金是价格的线性函数 `mmr·|qty|·P − deduction`,
    于是不变量 `backing + (P − entry)·qty − mm(P) = 0` 也是线性的:

        多头:P = (entry·q − backing − ded) / (q · (1 − mmr))
        空头:P = (entry·q + backing + ded) / (q · (1 + mmr))

    **预留的平仓手续费只是把 `mmr` 换成 `mmr + 费率`**,不改变式子的形状:
    触发条件从"权益 = 维持保证金"变成"权益 = 维持保证金 + 费率 × 名义价值",
    而后者对价格同样是线性的,两项可以合并成一个有效费率。这正是把费率
    加在 `position_maintenance_margin` 里、而不是散在各处的好处。

    多头解可能 ≤ 0——那表示即使价格跌到零也不触发强平(保证金足够覆盖
    全部本金损失),此时返回 None 而非一个负价格。空头则恒有正解,因为
    空头亏损无上界。
    """
    q = abs(position.qty)
    sign = position.sign
    effective_rate = tier.maintenance_margin_rate + liquidation_fee_rate
    denominator = q * (Decimal(1) - sign * effective_rate)
    if denominator == 0:
        return None
    price = (
        position.entry_price * q - sign * (backing + tier.maintenance_amount)
    ) / denominator
    return price if price > 0 else None


def liquidation_price(
    position: Position,
    spec: InstrumentSpec,
    backing: Decimal,
) -> Decimal | None:
    """解出强平价:不变量 `margin_surplus == 0` 的临界标记价。

    做法是逐档求解并**回代检验**——解出的价格对应的名义价值必须真的落在
    所假定的那一档里,否则这个解是自相矛盾的,丢弃。

    返回 None 表示该仓位在任何正价格下都不会被强平(只可能发生在多头:
    保证金足以覆盖跌到零的全部损失)。

    调用方拿到的是**标记价**意义上的强平价,与交易所口径一致。
    """
    if position.is_flat:
        return None
    if not spec.margin_tiers:
        raise ValueError(f"{spec.symbol} 缺少档位,无法求解强平价")

    q = abs(position.qty)
    for tier in spec.margin_tiers:
        price = _solve_for_tier(position, tier, backing, spec.liquidation_fee_rate)
        if price is None:
            continue
        # 回代检验:这个价格对应的名义价值必须落在本档区间内。
        candidate_notional = q * price
        if tier.notional_floor <= candidate_notional <= tier.notional_cap:
            return price

    # 名义价值超出最高档上限时,`select_tier` 用最高档兜底(见 domain/margin.py),
    # 求解也必须用同样的兜底规则,否则两者会在极端仓位上不一致。
    top = spec.margin_tiers[-1]
    price = _solve_for_tier(position, top, backing, spec.liquidation_fee_rate)
    if price is not None and q * price > top.notional_cap:
        return price
    return None


def bankruptcy_price(
    position: Position,
    backing: Decimal,
    liquidation_fee_rate: Decimal = Decimal(0),
) -> Decimal | None:
    """破产价:权益扣掉平仓手续费后恰好归零的价格。

    与强平价的区别值得说清楚——**这是穿仓判定的基准,不是强平触发点**:

    * 强平价:权益 = 维持保证金 + 预留手续费,此时开始强平,账上还剩那笔钱
    * 破产价:权益 = 0,再差就是负数,即穿仓

    两者之间的价差就是交易所留给强平引擎的缓冲。若强平实际成交在破产价
    之外(行情跳空、流动性枯竭),缺口由保险基金承担;回测里则体现为
    账户余额为负,**必须如实记录而不能截断为 0**(设计文档 §4.4)。

    **含手续费时的推导**(多头,q = |数量|):

        backing + (P − entry)·q − 费率·q·P = 0
        P·q·(1 − 费率) = entry·q − backing
        P = (entry − backing/q) / (1 − 费率)

    空头同理得 `(entry + backing/q) / (1 + 费率)`。这两个式子与交易所帮助中心
    公布的逐仓破产价公式**逐字同构**(出处见 `tasks/todo.md`)——而它们是从
    "权益必须覆盖平仓手续费"独立推出来的,不是照抄。两条路径吻合是这个模型
    正确的有力证据。

    默认费率 0 时退化为 `entry − backing/qty`,即不预留手续费的原行为。
    """
    if position.is_flat:
        return None
    # 带符号的 qty 让多空共用一个式子:空头 qty < 0,`backing/qty` 自动变号。
    raw = position.entry_price - backing / position.qty
    denominator = Decimal(1) - position.sign * liquidation_fee_rate
    if denominator == 0:
        return None
    price = raw / denominator
    return price if price > 0 else None


# ----------------------------------------------------------------------
# 强平执行
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class LiquidationEvent:
    """一次强平的记录。落库到 `liquidation_events`。"""

    symbol: str
    qty: Decimal
    """被强平的数量(带符号,即平仓成交的方向:多头强平为负)。"""

    price: Decimal
    """强平成交价。本模型用标记价,见 `liquidate` 的说明。"""

    realized_pnl: Decimal
    fee: Decimal
    loss: Decimal
    """本次强平造成的总损失 = −(已实现盈亏) + 手续费。用于盈亏归因。"""

    bankruptcy_price: Decimal | None
    """破产价。用于判断这笔强平是否已经穿仓。"""

    is_bankrupt: bool
    """成交价是否已越过破产价——越过即意味着穿仓,损失超过全部保证金。"""


@dataclass(frozen=True)
class LiquidationResult:
    account: Account
    events: tuple[LiquidationEvent, ...]

    @property
    def triggered(self) -> bool:
        return bool(self.events)

    @property
    def total_loss(self) -> Decimal:
        return sum((e.loss for e in self.events), Decimal(0))

    @property
    def is_bankrupt(self) -> bool:
        """账户是否穿仓(钱包余额为负)。"""
        return self.account.wallet_balance < 0


def positions_at_risk(
    account: Account,
    specs: Mapping[str, InstrumentSpec],
    mark_prices: Mapping[str, Decimal],
) -> list[str]:
    """列出当前触发强平条件的合约。

    * 逐仓:逐个仓位独立判定,可能同时有多个
    * 全仓:账户级判定,一旦触发则**整个账户**都在风险中,返回全部持仓
    """
    if account.margin_mode is MarginMode.ISOLATED:
        at_risk = []
        for symbol, position in account.positions.items():
            if symbol not in specs or symbol not in mark_prices or position.is_flat:
                continue
            surplus = margin_surplus(
                position, specs[symbol], mark_prices[symbol], position.isolated_margin
            )
            if surplus < 0:
                at_risk.append(symbol)
        return at_risk

    priced = [
        s
        for s, p in account.positions.items()
        if s in specs and s in mark_prices and not p.is_flat
    ]
    if not priced:
        return []
    if equity(account, specs, mark_prices) < total_maintenance_margin(
        account, specs, mark_prices
    ):
        return priced
    return []


def _liquidate_one(
    account: Account,
    symbol: str,
    spec: InstrumentSpec,
    mark_price: Decimal,
    backing: Decimal,
) -> tuple[Account, LiquidationEvent]:
    """全额平掉一个仓位并结算到钱包。"""
    position = account.positions[symbol]
    fill_qty = -position.qty
    effect = apply_fill(position, fill_qty, mark_price)
    fee = notional(position, mark_price) * spec.taker_fee

    bankruptcy = bankruptcy_price(position, backing, spec.liquidation_fee_rate)
    is_bankrupt = bankruptcy is not None and (
        mark_price <= bankruptcy if position.is_long else mark_price >= bankruptcy
    )

    closed = effect.position
    if account.margin_mode is MarginMode.ISOLATED:
        # 逐仓:独立保证金连同盈亏一起结算回钱包,该仓位归零。
        wallet = account.wallet_balance + closed.isolated_margin + effect.realized_pnl - fee
        closed = replace(closed, isolated_margin=Decimal(0))
    else:
        wallet = account.wallet_balance + effect.realized_pnl - fee

    new_account = replace(account, wallet_balance=wallet).with_position(closed)
    event = LiquidationEvent(
        symbol=symbol,
        qty=fill_qty,
        price=mark_price,
        realized_pnl=effect.realized_pnl,
        fee=fee,
        loss=-effect.realized_pnl + fee,
        bankruptcy_price=bankruptcy,
        is_bankrupt=is_bankrupt,
    )
    return new_account, event


def liquidate(
    account: Account,
    specs: Mapping[str, InstrumentSpec],
    mark_prices: Mapping[str, Decimal],
) -> LiquidationResult:
    """检查并执行强平。无触发时原样返回,`events` 为空。

    **成交模型:按标记价全额平仓,收 taker 费率。** 这是一个有意保守且透明
    的简化,与真实交易所的差别必须说清楚:

    1. 真实交易所通常**先减仓到低一档**再看是否够,本模型直接全平。全平
       对策略更不利(仓位没了就没了),不会让回测显得更好看。
    2. 真实交易所在破产价接管仓位,剩余保证金归保险基金,即**用户实际会
       亏掉全部保证金**;本模型按标记价成交,用户可能留下一点残值。这一点
       本模型偏乐观,因此 `LiquidationEvent` 一并记录破产价与 `is_bankrupt`,
       让报告能如实标注。
    3. 跳空行情下真实成交可能远差于标记价,本模型不建模这部分滑点。

    **全仓下是连环强平**:平掉一个仓位后账户状态变了,必须重新判定而不是
    一次性把清单里的仓位全平——前者可能平一个就够了。排序规则取"维持
    保证金最大者优先",即优先卸掉风险敞口最大的那个;交易所各家规则不同,
    这里是明确的建模选择,回测报告中声明。
    """
    if account.margin_mode is MarginMode.ISOLATED:
        events: list[LiquidationEvent] = []
        current = account
        for symbol in positions_at_risk(account, specs, mark_prices):
            position = current.positions[symbol]
            current, event = _liquidate_one(
                current, symbol, specs[symbol], mark_prices[symbol], position.isolated_margin
            )
            events.append(event)
        return LiquidationResult(current, tuple(events))

    events = []
    current = account
    # 上限等于持仓数:每轮至少平掉一个仓位,不可能循环更多次。这个界不是
    # 防御性的"以防万一",而是由算法本身保证的——写出来是为了让"不会死循环"
    # 这件事在代码里可读,而不是靠读者自己推导。
    for _ in range(len(account.positions)):
        at_risk = positions_at_risk(current, specs, mark_prices)
        if not at_risk:
            break
        symbol = max(
            at_risk,
            key=lambda s: position_maintenance_margin(
                current.positions[s], specs[s], mark_prices[s]
            ),
        )
        backing = cross_backing(current, specs, mark_prices, symbol)
        current, event = _liquidate_one(
            current, symbol, specs[symbol], mark_prices[symbol], backing
        )
        events.append(event)
    return LiquidationResult(current, tuple(events))


# ----------------------------------------------------------------------
# 账户视角的强平价(供 UI 与策略查询)
# ----------------------------------------------------------------------


def account_liquidation_prices(
    account: Account,
    specs: Mapping[str, InstrumentSpec],
    mark_prices: Mapping[str, Decimal],
) -> dict[str, Decimal | None]:
    """算出每个持仓的强平价。

    全仓下**每个标的的强平价都依赖其他标的的当前标记价**(见 `cross_backing`),
    所以这是一张随行情持续变动的表,不能缓存到仓位上。杠杆调整同理:改了
    杠杆,起始保证金变了,全仓的可用资金随之变化,强平价必须立即重算——
    这正是不把它存成仓位字段的原因。
    """
    prices: dict[str, Decimal | None] = {}
    for symbol, position in account.positions.items():
        if symbol not in specs or position.is_flat:
            continue
        backing = (
            position.isolated_margin
            if account.margin_mode is MarginMode.ISOLATED
            else cross_backing(account, specs, mark_prices, symbol)
        )
        prices[symbol] = liquidation_price(position, specs[symbol], backing)
    return prices


def verify_invariant_by_bisection(
    position: Position,
    spec: InstrumentSpec,
    backing: Decimal,
    *,
    low: Decimal,
    high: Decimal,
    iterations: int = 200,
) -> Decimal | None:
    """用二分法独立求出临界价——**只用于验证,不用于生产路径**。

    它直接对 `margin_surplus` 做二分,完全不碰档位代数;解析解若在某个
    档位边界上出错,两者就会分叉。测试用它交叉验证 `liquidation_price`,
    这样"求解正确"这件事就不是靠同一套推导自证。

    **"独立"指的是算法独立,不是不变量独立。** 它必须验证与生产路径**同一条**
    不变量,只是用数值方法而非代数方法求根——所以这里调用真正的 `margin_surplus`,
    而不是在本函数里另写一遍不变量。

    早先的版本正是在这里内联重写了一遍不变量(绕过 `margin_surplus` 直接调
    domain 的 `maintenance_margin`)。费率为 0 时两份定义恰好等价,所以从未
    暴露;引入平仓手续费预留的那一刻,两者立刻分叉 40.77 点——**交叉验证工具
    自己抄了一份定义,是它最不该犯的错**。
    """

    def surplus(price: Decimal) -> Decimal:
        return margin_surplus(position, spec, price, backing)

    if surplus(low) * surplus(high) > 0:
        return None  # 区间内无符号变化,无根
    for _ in range(iterations):
        mid = (low + high) / 2
        if surplus(low) * surplus(mid) <= 0:
            high = mid
        else:
            low = mid
    return (low + high) / 2
