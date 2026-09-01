"""回测引擎主循环:走事件时间轴,驱动撮合内核(Task 16)。

**本模块只做编排,所有算术都在 `app/engine` 的纯函数里。** 回测与模拟盘
共用那套内核(AD-1),这里的循环换成实时事件源就是模拟盘——两条路径不会
各自漂移出一套执行逻辑,而"回测好看、实盘对不上"的头号根因正是那种漂移。

**AD-4 的落地点在 `_fill_pending`。** 策略在 `on_bar` 里下的单不会立刻成交,
而是进入待成交队列,等到**下一个 `BarOpenEvent`** 才按开盘价成交。这不是
一个可以绕过的约定:队列里的订单**根本拿不到**当根 bar 的任何价格,
未来函数在结构上不可能发生。
"""

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable

import numpy as np

from app.backtest.context import (
    BarView,
    Context,
    HistoryView,
    LeverageAttempt,
    PortfolioView,
    SymbolPanel,
)
from app.backtest.events import (
    BarCloseEvent,
    BarOpenEvent,
    DelistingEvent,
    Event,
    FundingEvent,
    MarkPriceEvent,
)
from app.backtest.strategy import Strategy
from app.domain.enums import OrderSide, OrderType, TimeInForce
from app.domain.market_data import Kline
from app.engine.account import Account, apply_fill_to_account, equity, used_margin
from app.engine.funding import FundingPayment, settle_funding
from app.engine.liquidation import LiquidationEvent, liquidate
from app.engine.matching import MatchResult, SlippageModel, clamp_reduce_only, match_order
from app.engine.orders import Order, round_price
from app.engine.position import flat_position, notional
from app.engine.spec import InstrumentSpec


@runtime_checkable
class FundingRateAware(Protocol):
    """策略可选实现的协议:想在每次资金费结算时收到**全标的池**的费率。

    不放进 `app.backtest.strategy.Strategy` 的正式协议里,是因为只有资金费
    套利这一类策略需要它——`isinstance` 结构化检查比给所有策略都加一个
    大多数用不到的方法更贴近实际需要。
    """

    def update_rates(self, rates: Mapping[str, float]) -> None: ...


@dataclass(frozen=True)
class Fill:
    """一笔成交的完整记录。回测报告的盈亏归因由这些记录累加而来。"""

    ts: datetime
    symbol: str
    qty: Decimal
    price: Decimal
    fee: Decimal
    realized_pnl: Decimal
    is_maker: bool


@dataclass(frozen=True)
class CanceledOrder:
    """被撤掉的订单及原因。

    **撤单必须留痕。** 策略以为自己建了仓、实际没建成,是回测与实盘分叉的
    典型来源;静默丢弃订单会让这种分叉完全不可见。
    """

    ts: datetime
    order: Order
    reason: str
    deferrals: int


@dataclass
class PendingOrder:
    """待成交订单。在下一个开盘事件成交,成不了就顺延或挂住。"""

    order: Order
    submitted_at: datetime
    deferrals: int = 0

    resting_bars: int = 0
    """已经挂住了几根 bar。

    **只要大于 0,这张单就不再是"刚到场"的了**,再成交一律算挂单(maker)
    ——这正是 `match_order(is_first_bar=...)` 要区分的那件事,也是
    DESIGN.md §4.4(5) 的规则本身。
    """ 


@dataclass
class BacktestConfig:
    max_deferrals: int = 3
    """订单最多顺延几个开盘事件。超过即撤单并记录。

    默认 3:数据缺口通常是零星的,连续缺 3 根以上说明这个标的在这段时间
    根本不可交易,继续挂着只会在缺口结束后以一个**与决策时点严重脱节**的
    价格成交——那比撤单更糟,因为它看起来像正常成交。
    """

    limit_resting_bars: int = 0
    """限价单最多挂住几根 bar 等成交。**默认 0 = 不成交即撤,与本字段加入
    之前逐字节等价。**

    这个默认值不是保守起见,是因为改它会改变既有回测的结果:此前限价单
    在下一个开盘价上不能立即成交就直接撤掉,`MatchResult.resting` 由撮合
    内核算出来、却从来没有被引擎消费过。于是"挂单等成交"这件事在回测里
    根本不存在,而 maker 手续费(Gate.io 是**返佣**)也就永远拿不到。

    **挂住不是未来函数。** 订单在第 N 根收盘时提交,第 N+1 根开盘时按开盘价
    试一次(AD-4 原样保留:它永远看不到第 N 根的任何价格);没成交就继续挂
    着,等第 N+1 根**走完之后**用那根的真实高低价判断有没有被触及。订单确实
    在那根 bar 的全程都挂在盘口上,被触及就是被触及——这是现实里发生的事,
    不是偷看未来。

    设上限而不是永久挂着:一张挂了几百根 bar 才成交的单,成交时的决策依据
    早就失效了,那种成交比不成交更有害(与 `max_deferrals` 同一条理由)。
    """

    stop_resting_bars: int | None = None
    """条件单(止损/止盈)最多挂住几根 bar。**`None`(默认)= 一直挂到被
    触发或失效**,也就是交易所里 GTC 的语义。

    与 `limit_resting_bars` 分开是因为两者不是同一种东西:**一张只活一根
    bar 的限价单是一个说得通的选择,一张只活一根 bar 的止损单不是**——止损
    单的全部意义就是待在那里等一个可能几天后才发生的事件,给它一个短寿命
    等于把它变成一个没有用的摆设。

    这个默认值不改变任何既有回测:在 `Context.stop_order()` 之前,没有任何
    路径能产出条件单(`plan_rebalance` 只出市价/限价,`ctx` 也没有入口)。

    "失效"指的是只减仓单所保护的持仓已经不在了——见 `_reduce_only_blocked`。
    那才是止损单真正的生命终点,而不是一个 bar 计数。
    """

    fill_requires_trade_through: bool = False
    """挂单要**穿过**挂单价才算成交,而不是**触及**即成交。
    **默认 `False` = 与这个字段加入之前逐字节等价。**

    关着的时候,一根 bar 的最低价恰好等于买单价就算成交——等于假设你排在
    那个价位队列的最前面、而且没有任何竞争者。现实里成交的是队首那批人,
    排在后面的根本轮不到;而价格**穿过**你的挂单价才意味着那个价位被吃穿、
    队列清空。更要紧的是:**穿过同时意味着行情正往对你不利的方向走**,
    这正是挂单真实成本的来源(逆向选择)。

    两者都不是真相——真相要有队列深度与逐笔成交量。默认取乐观的那一侧
    只是为了不改变既有结果,所以**关着的时候报告里会带一条降级记录**,
    与"滑点设为 0"同一个待遇。
    """

    slippage: SlippageModel = field(default_factory=SlippageModel)

    liquidity_lookback: int = 20
    """算"这个标的一根 bar 通常能吸收多少钱"时回看几根,取**中位数**。

    只在 `slippage.impact_bps_at_full_bar > 0` 时用得上。

    取中位数不取均值:成交额是重尾的,一根放量 bar 能把均值抬高几倍,
    于是所有单都被判成"很容易成交"——而那恰恰是最需要谨慎的地方。

    回看窗口只包含**已经收盘的** bar(游标截断),不含正在成交的这一根。
    """

    missing_data_threshold: Decimal = Decimal("0.05")

    default_leverage: int = 1
    """新开仓位在没被 `ctx.set_leverage` 调整过时使用的保证金杠杆。

    **这个字段存在是因为一个真实 bug(Task 20 实测发现)**:第一版在开仓处
    直接用 `spec.max_leverage` 兜底,真实 Gate.io BTC 是 200x——于是"最大
    保证金占用率"这个风险指标在任何正常策略上都趋近于 0,看着极安全,
    实际是杠杆被悄悄拉到了交易所上限。`ctx.set_leverage` 又只能调整**已有**
    仓位(`app/engine/account.py:set_leverage` 对空仓返回拒绝),开仓那一刻
    没有别的输入来源,所以必须有一个显式默认值,而不是隐式吃满上限。
    """


@dataclass(frozen=True)
class EquitySnapshot:
    """某一刻的账户快照。绩效指标(夏普/回撤/…)全部由这条曲线算出。

    在 `MarkPriceEvent` 上采样,因为那是标记价最新的时刻——用陈旧的标记价
    算权益,回撤曲线会滞后于真实风险。
    """

    ts: datetime
    equity: Decimal
    wallet_balance: Decimal
    used_margin: Decimal
    gross_exposure: Decimal
    leverage: dict[str, int]
    """各仓位**当刻**的杠杆(AD-5:杠杆可变)。

    必须逐时刻记录而不是只记一个初始值——否则报告里看不出"收益是靠 alpha
    还是靠中途加杠杆",而那恰恰是 AD-5 要求能回答的问题。
    """

    @property
    def margin_usage(self) -> Decimal:
        """已用保证金 / 权益。权益非正时返回 0(此时比率无意义)。"""
        if self.equity <= 0:
            return Decimal(0)
        return self.used_margin / self.equity


@dataclass
class BacktestResult:
    account: Account
    fills: list[Fill] = field(default_factory=list)
    funding_payments: list[FundingPayment] = field(default_factory=list)
    liquidations: list[LiquidationEvent] = field(default_factory=list)
    canceled: list[CanceledOrder] = field(default_factory=list)
    delisted_closures: list[Fill] = field(default_factory=list)
    equity_curve: list[EquitySnapshot] = field(default_factory=list)
    initial_equity: Decimal = Decimal(0)
    degradations: list[str] = field(default_factory=list)
    """数据降级与执行妥协的记录(标记价回退收盘价、订单顺延成交等)。

    **必须在报告中显式标注**(DESIGN.md §4.3)。一份没有这些注脚的回测报告
    看起来比它实际的可信度更高,而读者无从分辨。
    """


class BacktestEngine:
    def __init__(
        self,
        specs: Mapping[str, InstrumentSpec],
        account: Account,
        strategy: Strategy,
        config: BacktestConfig | None = None,
        panels: Mapping[str, SymbolPanel] | None = None,
    ) -> None:
        self.specs = specs
        self.account = account
        self.strategy = strategy
        self.config = config or BacktestConfig()
        self.result = BacktestResult(account=account)
        self._pending: list[PendingOrder] = []
        self._marks: dict[str, Decimal] = {}
        self._panels: dict[str, SymbolPanel] = dict(panels or {})
        # 每个标的"到当前时刻为止可见的 bar 根数"。**只在 BarClose 事件里
        # 推进**——推进时机就是防未来函数的全部要害:早推一格,策略在
        # `on_bar` 里就能读到还没发生的那根。
        self._cursors: dict[str, int] = dict.fromkeys(self._panels, 0)
        self._leverage_attempts: list[LeverageAttempt] = []
        self._started = False
        # 撞上滑点上限的成交笔数,以及见过的最大参与率——两者都只用来在
        # 结束时报降级,不参与任何计算。
        self._capped_fills = 0
        self._max_participation = Decimal(0)

    # ------------------------------------------------------------------

    def run(self, timeline: list[Event]) -> BacktestResult:
        self.result.initial_equity = self.account.wallet_balance
        for event in timeline:
            match event:
                case BarOpenEvent():
                    self._fill_pending(event)
                case FundingEvent():
                    self._settle_funding(event)
                case MarkPriceEvent():
                    self._update_marks(event)
                case DelistingEvent():
                    self._force_close(event)
                case BarCloseEvent():
                    self._fill_resting(event)
                    self._run_strategy(event)
        self.result.account = self.account
        self._report_liquidity_degradations()
        self._report_never_traded()
        return self.result

    def _report_never_traded(self) -> None:
        """策略下了单却一笔都没成交 —— **这必须喊出来。**

        一次"从头到尾没有任何成交"的回测,所有绩效指标都是初始资金的常数:
        收益 0、回撤 0、夏普算不出来。它看起来不像出错,倒像是"这个策略很
        保守"——而真相往往是**执行配置把它整个憋死了**。

        实测最容易撞上的一种:策略设了 `maker_offset_bps`(改挂限价单),而
        引擎的 `limit_resting_bars` 还是默认的 0 —— 限价单在下一根开盘价上
        不能立即成交就被撤掉,于是**一笔都成不了**。这个组合在
        `RotationStrategy.maker_offset_bps` 的文档字符串里写着,但此前系统
        运行时对此一言不发:实测 `maker_offset_bps=5` + `limit_resting_bars=0`
        → **成交 0 笔、降级注记 0 条**。

        判据是"有过下单意图但零成交",不是"零成交"——一个从来没给出过目标
        权重的策略(比如信号一直不满足)零成交是正常的,报它只会变成噪声。
        """
        if self.result.fills:
            return
        if not self.result.canceled:
            return  # 连单都没下过 —— 那是策略自己的决定,不是执行配置的问题

        detail = ""
        if self.config.limit_resting_bars == 0:
            detail = (
                "。最常见的原因是策略挂了限价单(`maker_offset_bps`)而"
                "`limit_resting_bars` 是 0 —— 限价单在下一根开盘价上不能立即"
                "成交就被撤掉,于是一笔都成不了。要让挂单有机会成交,把它设成大于 0"
            )
        self.result.degradations.append(
            f"**这次回测一笔成交都没有**,而策略确实下过单"
            f"({len(self.result.canceled)} 笔被撤销){detail}。"
            "所有绩效指标都只是初始资金的常数,不代表这个策略的表现。"
        )

    def _report_liquidity_degradations(self) -> None:
        """把"这笔单相对市场太大了"如实报出来。

        **这不是锦上添花的提示,是这个成本模型的诚实边界。** 冲击成本公式
        在参与率很小的时候是可信的;到了"一单顶大半根 bar"的量级,现实里
        这一单根本不会在一个瞬间成交,而是被拆到多根 bar 上、而且中途价格
        会跑掉——bar 级回测两件事都给不了。给出一个精确的数字而不说这句话,
        比不给数字更有害。
        """
        if self.config.slippage.impact_bps_at_full_bar == 0:
            return
        if self._capped_fills > 0:
            self.result.degradations.append(
                f"{self._capped_fills} 笔成交的冲击成本撞上了 "
                f"{self.config.slippage.max_total_bps} bps 上限 —— "
                "这些单相对市场深度过大,真实成本只会更高,而且现实里它们会被"
                "拆到多根 bar 上执行,bar 级回测建模不了这件事"
            )
        elif self._max_participation > Decimal("0.1"):
            self.result.degradations.append(
                f"单笔最大下单量达到该标的一根 bar 典型成交额的 "
                f"{self._max_participation:.0%} —— 冲击成本模型在这个量级上"
                "已经是粗略估计"
            )

    # ------------------------------------------------------------------
    # AD-4:T+1 开盘成交
    # ------------------------------------------------------------------

    def _fill_pending(self, event: BarOpenEvent) -> None:
        """待成交队列在开盘事件成交。**这是 AD-4 唯一的成交入口。**

        某个标的这根没有开盘价(数据缺失/停牌)时,它的订单**顺延**而不是
        丢弃,也不是拿别的价格凑合——顺延次数超过配置上限才撤单并记录。
        """
        still_pending: list[PendingOrder] = []

        for item in self._pending:
            symbol = item.order.symbol
            open_price = event.opens.get(symbol)

            if open_price is None:
                item.deferrals += 1
                if item.deferrals > self.config.max_deferrals:
                    self.result.canceled.append(
                        CanceledOrder(
                            ts=event.ts,
                            order=item.order,
                            reason=f"顺延 {item.deferrals} 次仍无可成交的开盘价,撤单",
                            deferrals=item.deferrals,
                        )
                    )
                else:
                    still_pending.append(item)
                    if item.deferrals == 1:
                        self.result.degradations.append(
                            f"{event.ts:%Y-%m-%d %H:%M} {symbol} 无开盘价,订单顺延"
                        )
                continue

            spec = self.specs.get(symbol)
            if spec is None:
                self.result.canceled.append(
                    CanceledOrder(
                        ts=event.ts, order=item.order,
                        reason=f"{symbol} 缺少合约规格", deferrals=item.deferrals,
                    )
                )
                continue

            if self._execute(item, spec, open_price, event.ts):
                still_pending.append(item)

        self._pending = still_pending

    def _fill_resting(self, event: BarCloseEvent) -> None:
        """挂住的限价单在**这根 bar 走完之后**,按它的真实高低价判断有没有
        被触及。

        **这不是未来函数,而且 AD-4 的保证一字未动。** 能走到这里的订单,
        必然已经经历过至少一次 `BarOpenEvent`(提交发生在上一根的收盘,
        `_pending` 是在策略跑完之后才追加的)——也就是说,一张单永远看不到
        它被提交的那根 bar 的任何价格。它看到的是**它挂在盘口期间**那根
        bar 的价格,而它确实在那段时间挂着,被触及就是被触及。

        在策略之前跑:这根 bar 里成交的仓位变化,`on_bar` 应当看得见。

        `limit_resting_bars = 0`(默认)时 `_pending` 里不会有挂住的单,
        这个方法整个是空转。
        """
        if self.config.limit_resting_bars <= 0 and self.config.stop_resting_bars == 0:
            # 两种挂单都不允许挂住时,`_pending` 里不会有挂住的单,整个方法
            # 是空转。注意 `stop_resting_bars is None` 表示**不限**,不是关闭。
            return

        still_pending: list[PendingOrder] = []
        for item in self._pending:
            bar = event.bars.get(item.order.symbol)
            spec = self.specs.get(item.order.symbol)
            if bar is None or spec is None or item.resting_bars == 0:
                # `resting_bars == 0` 表示它还没经历过开盘那一次撮合(被顺延
                # 了)——那种订单不该跳过 AD-4 那一步直接看整根 bar。
                still_pending.append(item)
                continue

            blocked = self._reduce_only_blocked(item.order)
            if blocked is not None:
                self.result.canceled.append(
                    CanceledOrder(
                        ts=event.ts, order=item.order, reason=blocked, deferrals=item.deferrals
                    )
                )
                continue

            clamped = clamp_reduce_only(
                item.order, _position_qty(self.account, item.order.symbol)
            )
            result = match_order(
                clamped, spec, bar, slippage=self.config.slippage, is_first_bar=False,
                # 挂住的限价单成交是 maker,不吃冲击成本;但挂住的**条件单**
                # 触发后是吃单,那一笔该按规模算。参与率用开盘价估名义价值
                # ——这里只是给"这一单有多大"定个量级,不是定价。
                participation=self._participation(
                    item.order.symbol, clamped.signed_qty, bar.open
                ),
                requires_trade_through=self.config.fill_requires_trade_through,
            )
            if result.filled and result.fill_price is not None:
                self._apply_fill(item.order, spec, result, event.ts)
                continue

            budget = self._resting_budget(item.order)
            item.resting_bars += 1
            if budget is not None and item.resting_bars > budget:
                self.result.canceled.append(
                    CanceledOrder(
                        ts=event.ts, order=item.order,
                        reason=f"挂住 {budget} 根 bar 仍未成交,撤单",
                        deferrals=item.deferrals,
                    )
                )
                continue
            still_pending.append(item)

        self._pending = still_pending

    def _trailing_liquidity(self, symbol: str) -> Decimal | None:
        """该标的一根 bar 通常能吸收多少计价货币,取已收盘 bar 的中位数。

        **只看游标之前的 bar。** 正在成交的这一根的成交额在成交那一刻还不
        可知;拿它来算成本会引进一条新的未来函数,而且方向是乐观的——放量
        的 bar 往往也是大涨大跌的 bar,"刚好赶上放量所以便宜"会让高换手
        策略系统性地显得更好。

        取不到(没有面板、没有 `quote_volume`、窗口内全是 NaN)返回 `None`,
        调用方据此退回只算固定滑点——**不去猜一个数字填上**。
        """
        panel = self._panels.get(symbol)
        if panel is None:
            return None
        column = panel.columns.get("quote_volume")
        if column is None:
            return None
        cursor = min(self._cursors.get(symbol, 0), len(panel))
        window = column[max(0, cursor - self.config.liquidity_lookback) : cursor]
        if window.size == 0:
            return None
        median = float(np.nanmedian(window)) if not np.all(np.isnan(window)) else float("nan")
        if not math.isfinite(median) or median <= 0:
            return None
        return Decimal(str(median))

    def _participation(self, symbol: str, qty: Decimal, price: Decimal) -> Decimal | None:
        """这一单的名义价值相对该标的一根 bar 典型成交额的比例。"""
        if self.config.slippage.impact_bps_at_full_bar == 0:
            return None
        liquidity = self._trailing_liquidity(symbol)
        if liquidity is None:
            return None
        return abs(qty) * price / liquidity

    def _execute(
        self, item: PendingOrder, spec: InstrumentSpec, open_price: Decimal, ts: datetime
    ) -> bool:
        """按开盘价成交一张订单。返回**这张单要不要继续挂着**。

        用一根**四价相等于开盘价**的合成 bar 喂给 `match_order`:待成交队列
        里的订单只被允许看见开盘价这一个数字,连当根的最高最低都拿不到。
        这样即使日后有人往撮合里加了"用 high/low 判断触发"的逻辑,也无法
        经由这条路径读到未来信息。
        """
        order = item.order
        synthetic = Kline(
            open_time=ts, open=open_price, high=open_price,
            low=open_price, close=open_price,
        )
        blocked = self._reduce_only_blocked(order)
        if blocked is not None:
            self.result.canceled.append(
                CanceledOrder(ts=ts, order=order, reason=blocked, deferrals=item.deferrals)
            )
            return False

        clamped = clamp_reduce_only(order, _position_qty(self.account, order.symbol))
        result = match_order(
            clamped, spec, synthetic,
            slippage=self.config.slippage,
            is_first_bar=item.resting_bars == 0,
            participation=self._participation(order.symbol, clamped.signed_qty, open_price),
            requires_trade_through=self.config.fill_requires_trade_through,
        )
        if not result.filled or result.fill_price is None:
            budget = self._resting_budget(order)
            if result.resting and (budget is None or item.resting_bars < budget):
                # 开盘那一次没成交 —— 从这一刻起它就是"挂住"的了,后续成交
                # 一律算 maker。
                item.resting_bars = max(item.resting_bars, 1)
                return True
            # **挂到期与从没挂住过要分开报。** 前者说的是"等了 N 根还是没
            # 等到",后者说的是"这一根没成交";都写成"触发价未被触及"会让
            # 排查的人以为订单从头到尾就没挂过。
            # `budget > 0` 这一项不能省:预算为 0 时订单**从来没挂住过**,
            # 报"挂住 0 根 bar 仍未成交"既不通顺,也把默认路径原本正确的
            # "限价未被触及"给换掉了。
            expired = (
                result.resting
                and budget is not None
                and budget > 0
                and item.resting_bars >= budget
            )
            self.result.canceled.append(
                CanceledOrder(
                    ts=ts, order=order,
                    reason=(
                        f"挂住 {budget} 根 bar 仍未成交,撤单"
                        if expired
                        else result.reason or f"未成交({result.status.value})"
                    ),
                    deferrals=item.deferrals,
                )
            )
            return False

        self._apply_fill(order, spec, result, ts)
        return False

    def _resting_budget(self, order: Order) -> int | None:
        """这张单最多能挂几根 bar。`None` = 不限(条件单的默认)。

        条件单与限价单分开算:止损单的全部意义就是待在那里等一个可能几天后
        才发生的事件,拿限价单那个"不成交即撤"的默认去卡它,等于把它变成
        一个没有用的摆设。
        """
        if order.order_type in (
            OrderType.STOP_MARKET, OrderType.STOP_LIMIT, OrderType.TAKE_PROFIT
        ):
            return self.config.stop_resting_bars
        return self.config.limit_resting_bars

    def _reduce_only_blocked(self, order: Order) -> str | None:
        """只减仓单在成交那一刻是否已经失效;失效则返回撤单原因。

        **这是止损单能安全存在的前提。** 一张保护多头的止损卖单,如果它保护
        的仓位已经被调仓平掉了,而它自己还挂着,触发时就会开出一个**裸空头**
        ——策略从没打算持有的仓位,而且是在价格已经跌破止损价的时候开的。
        这是条件单最经典也最难查的一类事故。

        交易所对失效的只减仓单就是直接撤掉,这里保持一致。**回测引擎此前
        完全不校验订单**(`validate_order` 只有 `PaperTradingEngine` 在调),
        所以这一层是新加的,不是把既有校验搬过来。
        """
        if not order.reduce_only:
            return None
        position = self.account.position(order.symbol)
        if position is None or position.is_flat:
            return "只减仓单所保护的持仓已不存在,作废"
        if (position.qty > 0) == (order.signed_qty > 0):
            return "只减仓单方向与当前持仓相同,会开新仓,作废"
        return None

    def _apply_fill(
        self, order: Order, spec: InstrumentSpec, result: MatchResult, ts: datetime
    ) -> None:
        """把一次撮合结果落进账户与成交流水。开盘成交与挂单成交共用同一段
        ——两处各写一份的话,手续费/已实现盈亏的处理迟早会漂开。"""
        assert result.fill_price is not None
        position = self.account.position(order.symbol) or flat_position(
            order.symbol, min(self.config.default_leverage, spec.max_leverage)
        )
        self.account, effect = apply_fill_to_account(
            self.account, position, spec, result.filled_qty, result.fill_price, result.fee
        )
        self.result.fills.append(
            Fill(
                ts=ts, symbol=order.symbol, qty=result.filled_qty,
                price=result.fill_price, fee=result.fee,
                realized_pnl=effect.realized_pnl, is_maker=result.is_maker,
            )
        )
        if result.participation is not None:
            self._max_participation = max(self._max_participation, result.participation)
            if self.config.slippage.capped(result.participation):
                self._capped_fills += 1

    # ------------------------------------------------------------------

    def _settle_funding(self, event: FundingEvent) -> None:
        """资金费结算。

        **一个时刻的所有标的一次性结完再判强平**(Task 14 的顺序陷阱):
        先扣 A 就爆仓、但算上 B 的资金费收入其实不会爆,是全仓下真实存在的
        情形。这里结算完不立刻判强平,交给随后的 `MarkPriceEvent`——而事件
        优先级保证了 `FUNDING` 一定排在 `MARK_PRICE` 之前。
        """
        for symbol in sorted(event.rates):
            mark = self._marks.get(symbol)
            if mark is None or symbol not in self.account.positions:
                continue
            self.account, payment = settle_funding(
                self.account, symbol, event.rates[symbol], mark, event.ts
            )
            if payment is not None:
                self.result.funding_payments.append(payment)

        if isinstance(self.strategy, FundingRateAware):
            # **全字段率,不是只有持仓中的那几个。** 上面的结算循环只处理
            # `self.account.positions` 里已有的标的——但资金费率套利类策略
            # (如 `FundingCarry`)恰恰要在**建仓之前**比较整个标的池的费率
            # 才能选出该做多哪个,只把已持仓标的的费率喂给它会让它永远
            # 看不到还没开仓的候选。`app/strategies/examples.py` 的
            # `FundingCarry` 文档字符串把这条接线明确留给了 Task 21。
            self.strategy.update_rates({s: float(r) for s, r in event.rates.items()})

    def _snapshot(self, ts: datetime) -> None:
        priced = {s: p for s, p in self._marks.items() if s in self.specs}
        self.result.equity_curve.append(
            EquitySnapshot(
                ts=ts,
                equity=equity(self.account, self.specs, priced),
                wallet_balance=self.account.wallet_balance,
                used_margin=used_margin(self.account, self.specs, priced),
                gross_exposure=sum(
                    (
                        notional(p, priced[s])
                        for s, p in self.account.positions.items()
                        if s in priced
                    ),
                    Decimal(0),
                ),
                leverage={
                    s: p.leverage for s, p in self.account.positions.items() if not p.is_flat
                },
            )
        )

    def _update_marks(self, event: MarkPriceEvent) -> None:
        self._marks.update(event.marks)
        priced = {s: p for s, p in self._marks.items() if s in self.specs}
        outcome = liquidate(self.account, self.specs, priced)
        if outcome.triggered:
            self.account = outcome.account
            self.result.liquidations.extend(outcome.events)
        # **在强平之后采样** —— 快照要反映强平后的真实状态,否则回撤曲线会
        # 漏掉爆仓那一刻,看起来比实际平滑。
        self._snapshot(event.ts)

    def _force_close(self, event: DelistingEvent) -> None:
        """下架强制平仓。

        用最后已知的标记价成交——下架时刻已经没有新的行情了。这是一个不得已
        的近似,所以平仓单独记在 `delisted_closures` 里,不与策略主动的成交
        混在一起,报告里能分得清哪些盈亏不是策略的决策结果。
        """
        for symbol in sorted(event.symbols):
            position = self.account.position(symbol)
            if position is None or position.is_flat:
                continue
            spec = self.specs.get(symbol)
            mark = self._marks.get(symbol)
            if spec is None or mark is None:
                continue

            fee = abs(position.qty) * mark * spec.taker_fee
            self.account, effect = apply_fill_to_account(
                self.account, position, spec, -position.qty, mark, fee
            )
            self.result.delisted_closures.append(
                Fill(
                    ts=event.ts, symbol=symbol, qty=-position.qty, price=mark,
                    fee=fee, realized_pnl=effect.realized_pnl, is_maker=False,
                )
            )
        # 已下架的标的连同其挂单一起清掉——挂单再顺延也不会有开盘价了。
        self._pending = [p for p in self._pending if p.order.symbol not in event.symbols]

    # ------------------------------------------------------------------

    def _run_strategy(self, event: BarCloseEvent) -> None:
        """推进游标 → 构造 Context → 触发策略 → 收订单进待成交队列。

        **这里绝不成交。** 策略此刻拿到的是刚收盘的 bar,而成交要等到下一个
        开盘事件——两者之间隔着完整的事件优先级链条,这就是 T+1 的全部含义。

        **游标在调用策略之前推进,推进到"含这一根"为止。** 于是
        `ctx.history(s, "close")[-1]` 恰好是这一根的收盘价,而下一根**还没有
        被计入游标**,策略再怎么切也切不到。推进时机就是这道防线本身:
        推早一格是未来函数,推晚一格是策略看不到刚收盘的数据。
        """
        for symbol, bar in event.bars.items():
            if bar is not None and symbol in self._panels:
                self._cursors[symbol] = self._cursors.get(symbol, 0) + 1

        ctx = self._build_context(event)
        self.strategy.on_bar(ctx)
        self.account = ctx.account  # set_leverage 可能改过它
        self._leverage_attempts.extend(ctx.leverage_attempts)

        for order in ctx.drain_orders():
            if order.symbol not in event.tradable:
                self.result.canceled.append(
                    CanceledOrder(
                        ts=event.ts, order=order,
                        reason=f"{order.symbol} 本根不可交易(数据缺失或不在标的池)",
                        deferrals=0,
                    )
                )
                continue
            self._pending.append(PendingOrder(order=order, submitted_at=event.ts))

    def _build_context(self, event: BarCloseEvent) -> Context:
        marks = {s: m for s, m in self._marks.items() if s in self.specs}
        # 本根刚收盘的价格此刻已可知,补进标记价快照供 portfolio 估值使用。
        for symbol, bar in event.bars.items():
            if bar is not None:
                marks[symbol] = bar.close

        return Context(
            now=event.ts,
            universe=sorted(event.bars),
            tradable=event.tradable,
            bars=BarView(event.bars),
            history=HistoryView(self._panels, dict(self._cursors), event.ts),
            portfolio=PortfolioView(self.account, self.specs, marks),
            account=self.account,
            specs=self.specs,
            marks=marks,
        )


def _position_qty(account: Account, symbol: str) -> Decimal:
    """带符号持仓数量;无持仓为 0。`clamp_reduce_only` 只需要这一个数。"""
    position = account.position(symbol)
    return Decimal(0) if position is None else position.qty


def maker_limit_order(
    symbol: str, qty: Decimal, mark: Decimal, offset_bps: Decimal, tick: Decimal
) -> Order:
    """按带符号数量构造一张**挂单侧**限价单。正=买入,负=卖出。

    价格挂在标记价的**不利于立即成交**的一侧:买单在下方、卖单在上方。
    这正是"挂单"与"吃单"的区别所在——挂在能立即成交的一侧就变成吃单了,
    手续费从返佣变成成本,整件事的意义随之消失。

    `time_in_force=POST_ONLY` 是第二道保险:万一偏移量算出来仍然可以立即
    成交(标记价与实际盘口有差),交易所会直接拒单,而不是悄悄按吃单成交。
    宁可这一轮不交易,也不要拿着"我在赚返佣"的以为去付吃单费。

    `round_price` 本身就朝不利于成交的方向取整(买下卖上),与这里的意图
    一致,不需要额外处理。
    """
    side = OrderSide.BUY if qty > 0 else OrderSide.SELL
    offset = offset_bps / Decimal(10_000)
    raw = mark * (Decimal(1) - offset) if side is OrderSide.BUY else mark * (Decimal(1) + offset)
    return Order(
        symbol=symbol,
        side=side,
        order_type=OrderType.LIMIT,
        qty=abs(qty),
        price=round_price(raw, tick, side),
        time_in_force=TimeInForce.POST_ONLY,
    )


def market_order(symbol: str, qty: Decimal) -> Order:
    """按带符号数量构造市价单。正=买入,负=卖出。

    策略层用带符号数量思考(与 `Position.qty` 同口径),订单层用
    `side + 无符号 qty`,转换集中在这里,免得每个策略各写一遍。
    """
    return Order(
        symbol=symbol,
        side=OrderSide.BUY if qty > 0 else OrderSide.SELL,
        order_type=OrderType.MARKET,
        qty=abs(qty),
    )
