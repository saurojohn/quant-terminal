"""持仓状态与成交的应用。

**单向模式(one-way)**:同一合约只有一个净持仓,方向由 `qty` 的符号表达
(正=多,负=空)。双向模式(hedge)预留在 `PositionMode` 枚举里,本期不实现。

用带符号的 `qty` 而非 `(side, qty)` 两个字段,是因为加减仓与反手的算术
在符号表示下是统一的:一笔成交无论是加仓、减仓、平仓还是反手,都可以写成
"把带符号的成交量加到带符号的持仓上",三种情形只在**已实现盈亏如何结转**
上有区别。两字段表示则要在每个分支里反复判断方向,更容易写错。
"""

from dataclasses import dataclass, replace
from decimal import Decimal


@dataclass(frozen=True)
class Position:
    """一个合约上的净持仓。"""

    symbol: str
    qty: Decimal
    """带符号的持仓量,以**标的数量**计。正=多,负=空,0=无持仓。"""

    entry_price: Decimal
    """持仓均价。仅在加仓时变化;减仓/平仓不改变它。"""

    leverage: int
    isolated_margin: Decimal = Decimal(0)
    """逐仓模式下分配给该仓位的独立保证金。全仓模式下恒为 0。"""

    realized_pnl: Decimal = Decimal(0)
    """该仓位累计已实现盈亏(不含手续费与资金费,便于盈亏归因)。"""

    cum_funding: Decimal = Decimal(0)
    """累计资金费。**单独记账**——资金费往往是永续策略盈亏的主导项,
    混进价格盈亏就看不出策略到底靠什么赚钱(DESIGN.md §7)。"""

    @property
    def is_flat(self) -> bool:
        return self.qty == 0

    @property
    def is_long(self) -> bool:
        return self.qty > 0

    @property
    def is_short(self) -> bool:
        return self.qty < 0

    @property
    def sign(self) -> Decimal:
        """持仓方向:+1 多,-1 空,0 无持仓。"""
        if self.qty > 0:
            return Decimal(1)
        if self.qty < 0:
            return Decimal(-1)
        return Decimal(0)


def flat_position(symbol: str, leverage: int) -> Position:
    return Position(symbol=symbol, qty=Decimal(0), entry_price=Decimal(0), leverage=leverage)


@dataclass(frozen=True)
class FillEffect:
    """一笔成交对持仓造成的结果。

    把"新持仓"与"本笔产生的已实现盈亏"分开返回,而不是只给新持仓:
    调用方需要知道这一笔**单独**实现了多少盈亏,才能正确记账与归因。
    """

    position: Position
    realized_pnl: Decimal
    """本笔成交实现的价格盈亏(不含手续费)。开仓/加仓时为 0。"""

    closed_qty: Decimal
    """本笔平掉的数量(正值)。用于区分开仓与平仓,以及计算平仓比例。"""

    opened_qty: Decimal
    """本笔新开的数量(正值)。反手时同时有平有开。"""


def apply_fill(
    position: Position,
    fill_qty: Decimal,
    fill_price: Decimal,
) -> FillEffect:
    """把一笔成交应用到持仓上。

    Args:
        fill_qty: 带符号的成交量。正=买入,负=卖出。
        fill_price: 成交价。

    三种情形:

    * **同向(加仓/开仓)**:均价按数量加权更新,不产生已实现盈亏。
    * **反向未超额(减仓/平仓)**:均价**不变**,按平掉的数量结转已实现盈亏。
    * **反向且超额(反手)**:先按原均价全平并结转盈亏,再以成交价开出反向仓位。

    第三种情形是最容易写错的:反手必须**先平后开**,新仓位的均价是成交价
    而不是某种混合价。把它当成"减仓到负数"会让均价与盈亏同时错掉。
    """
    if fill_qty == 0:
        return FillEffect(position, Decimal(0), Decimal(0), Decimal(0))

    if position.is_flat:
        return FillEffect(
            position=replace(position, qty=fill_qty, entry_price=fill_price),
            realized_pnl=Decimal(0),
            closed_qty=Decimal(0),
            opened_qty=abs(fill_qty),
        )

    same_direction = (position.qty > 0) == (fill_qty > 0)

    if same_direction:
        new_qty = position.qty + fill_qty
        # 数量加权均价。用 abs 是因为 qty 带符号,而权重应当是数量的大小。
        total_cost = abs(position.qty) * position.entry_price + abs(fill_qty) * fill_price
        new_entry = total_cost / abs(new_qty)
        return FillEffect(
            position=replace(position, qty=new_qty, entry_price=new_entry),
            realized_pnl=Decimal(0),
            closed_qty=Decimal(0),
            opened_qty=abs(fill_qty),
        )

    # 反向成交:先平仓,平掉的数量取两者绝对值的较小者。
    closing = min(abs(position.qty), abs(fill_qty))
    realized = (fill_price - position.entry_price) * position.sign * closing
    remaining = position.qty + fill_qty

    if remaining == 0:
        # 恰好全平。均价归零而非保留——留着会让"无持仓却有均价"这种
        # 无意义的状态流到下游。
        return FillEffect(
            position=replace(
                position,
                qty=Decimal(0),
                entry_price=Decimal(0),
                realized_pnl=position.realized_pnl + realized,
            ),
            realized_pnl=realized,
            closed_qty=closing,
            opened_qty=Decimal(0),
        )

    if (remaining > 0) == (position.qty > 0):
        # 部分平仓:方向未变,均价保持不变。
        return FillEffect(
            position=replace(
                position, qty=remaining, realized_pnl=position.realized_pnl + realized
            ),
            realized_pnl=realized,
            closed_qty=closing,
            opened_qty=Decimal(0),
        )

    # 反手:原仓位已全平,剩余部分以成交价开出反向新仓。
    return FillEffect(
        position=replace(
            position,
            qty=remaining,
            entry_price=fill_price,
            realized_pnl=position.realized_pnl + realized,
        ),
        realized_pnl=realized,
        closed_qty=closing,
        opened_qty=abs(remaining),
    )


def notional(position: Position, price: Decimal) -> Decimal:
    """名义价值 = |数量| × 价格。

    **这里没有合约乘数,这是刻意的。** `Position.qty` 已经是标的数量——
    张数换算在适配器边界就完成了(见 ExchangeAdapter 协议)。再乘一次
    `contract_size` 会把敞口算错整整一个 `contract_size` 倍:0.1 BTC
    在 64000 的敞口是 6400 USDT,不是 0.64。

    合约乘数只在两个地方用得上:与交易所交换订单时的张数换算,以及下单前的
    数量精度校验。保证金计算里不该出现它。

    **保证金相关的计算一律用标记价**,不是最新成交价——交易所用标记价正是
    为了防止插针爆仓(DESIGN.md §4.2)。本函数不强制,但调用方应当传标记价。
    """
    return abs(position.qty) * price


def unrealized_pnl(position: Position, mark_price: Decimal) -> Decimal:
    """未实现盈亏 = (标记价 − 均价) × 带符号数量。

    同样不含合约乘数,理由见 `notional`。
    """
    if position.is_flat:
        return Decimal(0)
    return (mark_price - position.entry_price) * position.qty
