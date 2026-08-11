"""策略协议(DESIGN.md §5.2)。

**策略天生是组合级的**——它看到整个标的池,而不是单个标的。单标的策略是
标的池大小为 1 的特例。这个取舍贯穿整个接口:`on_bar` 每个时刻只被调用
**一次**,拿到的是全部标的的横截面,而不是每个标的各调一次。

若按标的逐个回调,横截面决策(排序、选前 N 名、按权重调仓)就无法表达——
而那正是本项目的主要用途。
"""

from typing import Protocol, runtime_checkable

from app.backtest.context import Context
from app.engine.funding import FundingPayment
from app.engine.liquidation import LiquidationEvent


@runtime_checkable
class Strategy(Protocol):
    """策略要实现的回调。除 `on_bar` 外都有默认空实现,按需覆盖。

    所有回调都**只接收 `Context`**,拿不到引擎内部状态——能读什么、能做什么
    完全由 `Context` 的公开方法界定(见该模块关于防未来函数的说明)。
    """

    def on_start(self, ctx: Context) -> None:
        """回测开始时调用一次。用于初始化策略自身的状态。"""

    def on_bar(self, ctx: Context) -> None:
        """每个时刻调用一次,拿到全部标的的横截面。

        **在这里下的单不会在本根成交**——它们进入待成交队列,在下一个开盘
        事件按开盘价成交(AD-4)。策略连"当根收盘成交"这个选项都没有。
        """
        ...

    def on_fill(self, ctx: Context, fill: object) -> None:
        """订单成交后调用。"""

    def on_funding(self, ctx: Context, payment: FundingPayment) -> None:
        """资金费结算后调用。资金费常常是永续策略盈亏的主导项,
        所以它是一个独立回调而不是混在成交里。"""

    def on_liquidation(self, ctx: Context, event: LiquidationEvent) -> None:
        """仓位被强平后调用。"""


class BaseStrategy:
    """可选的基类,把除 `on_bar` 外的回调都提供了空实现。

    协议本身用 `Protocol` 而非抽象基类,所以策略**不必**继承它——鸭子类型
    即可。这个基类只是省去写四个空方法的样板。
    """

    def on_start(self, ctx: Context) -> None:
        return None

    def on_bar(self, ctx: Context) -> None:
        raise NotImplementedError("策略必须实现 on_bar")

    def on_fill(self, ctx: Context, fill: object) -> None:
        return None

    def on_funding(self, ctx: Context, payment: FundingPayment) -> None:
        return None

    def on_liquidation(self, ctx: Context, event: LiquidationEvent) -> None:
        return None
