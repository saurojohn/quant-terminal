"""策略上下文:防未来函数的第二道防线(Task 17)。

第一道防线是 AD-4 的 T+1 开盘成交(Task 16)——策略连"用当根收盘价成交"
的选项都没有。这一道管的是**读**:策略能看到什么数据。

**关于"结构上保证"这句话的确切含义。** 本模块提供的保证是:

* `Context` 暴露的**每一个访问路径**都被游标(cursor)截断到 `ctx.now`,
  不存在一个能返回未来数据的公开方法;
* 返回的 numpy 数组是**只读视图**,策略既改不了面板、也没法通过写入
  污染别的标的;
* 越界的 `lookback` 得到的是**更短的数组**,而不是补上未来的值。

它**不是**一个沙箱:策略作者若执意去读 `_panel` 私有属性、或自己从数据库
再查一遍,谁也拦不住。这道防线拦的是**无意的**未来函数——而那才是实际
发生的绝大多数情形(顺手多切了一格、忘了偏移一位)。把边界说清楚,
好过声称一个做不到的"不可能"。
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

import numpy as np
import numpy.typing as npt

from app.domain.enums import OrderSide, OrderType, TimeInForce
from app.domain.market_data import Kline
from app.domain.periods import bucket_of
from app.engine.account import (
    Account,
    available_margin,
    equity,
    margin_ratio,
    position_maintenance_margin,
    set_leverage,
    total_maintenance_margin,
    used_margin,
)
from app.engine.liquidation import account_liquidation_prices
from app.engine.orders import Order
from app.engine.position import Position, unrealized_pnl
from app.engine.spec import InstrumentSpec

if TYPE_CHECKING:
    from app.backtest.rebalancer import RebalancePlan

FIELDS = ("open", "high", "low", "close", "volume", "quote_volume")
"""`quote_volume` 是**计价货币**成交额(USDT),`volume` 是标的数量。

两个都留着不是冗余:滑点的冲击成本要拿"这根 bar 吸收了多少钱"跟订单的
名义价值比,用 `volume × 收盘价` 凑出来的近似在长下影线那种 bar 上能差
出几成——而这个数正是用来判断"我这一单相对这根 bar 有多大"的。
"""
Field = str


@dataclass(frozen=True)
class _Buckets:
    """一个面板按某个周期切出来的桶边界。

    `seq[i]` 是第 i 根 bar 属于第几个桶(从 0 起,随时间递增);
    `starts[b]` 是第 b 个桶的起始下标,`starts[b + 1]`(或面板长度)是它的
    结束下标。只依赖 open_times,与取值无关。
    """

    seq: npt.NDArray[np.int64]
    starts: npt.NDArray[np.int64]
    keys: list[tuple[int, ...]]
    """每个桶的 `bucket_of` 原值,用来和 `bucket_of(now)` 比。"""

    @classmethod
    def build(cls, open_times: Sequence[datetime], period: str) -> "_Buckets":
        seq = np.empty(len(open_times), dtype=np.int64)
        starts: list[int] = []
        keys: list[tuple[int, ...]] = []
        previous: tuple[int, ...] | None = None
        for i, ts in enumerate(open_times):
            key = bucket_of(ts, period)
            if key != previous:
                starts.append(i)
                keys.append(key)
                previous = key
            seq[i] = len(starts) - 1
        return cls(seq=seq, starts=np.array(starts, dtype=np.int64), keys=keys)

    def end_of(self, bucket: int, length: int) -> int:
        return int(self.starts[bucket + 1]) if bucket + 1 < len(self.starts) else length


class LookaheadError(LookupError):
    """请求了 `ctx.now` 之后的数据。

    正常路径下策略碰不到它——公开 API 都被游标截断。它存在是为了让
    **内部**的越界(引擎自己把游标算错了)立刻炸掉,而不是悄悄返回未来数据。
    """


@dataclass(frozen=True)
class SymbolPanel:
    """单个标的的列式面板。全量常驻内存(AD-3:标的池仅 10–20 个)。

    按字段存成独立的 numpy 数组而不是逐根 Kline 对象:`ctx.history` 每次
    取的是"某个字段的最近 N 根",列式布局下就是一次连续切片,不需要
    遍历对象再拆字段。
    """

    open_times: list[datetime]
    columns: Mapping[str, npt.NDArray[np.float64]]

    _bucket_cache: dict[str, "_Buckets"] = field(default_factory=dict, compare=False, repr=False)
    """周期 → 分桶索引的缓存。**缓存的是"每根 bar 属于第几个桶"这件纯粹的
    重新贴标签,不含任何取值**——所以它既不可能泄露未来,也不随游标变化,
    算一次就够。

    这个缓存不是可有可无的优化:没有它,`resampled` 每根 bar 都要对窗口里
    每一根重算一次 `bucket_of`,而 `bucket_of` 要走 `datetime.timestamp()`。
    实测一次一年 × 20 标的的回测,光这一项就是 **102 秒**(周线 180 秒)。
    """

    def buckets(self, period: str) -> "_Buckets":
        cached = self._bucket_cache.get(period)
        if cached is None:
            cached = _Buckets.build(self.open_times, period)
            self._bucket_cache[period] = cached
        return cached

    @classmethod
    def from_klines(cls, bars: Sequence[Kline]) -> "SymbolPanel":
        ordered = sorted(bars, key=lambda b: b.open_time)
        columns: dict[str, npt.NDArray[np.float64]] = {}
        for name in FIELDS:
            values = [getattr(bar, name) for bar in ordered]
            columns[name] = np.array(
                [float(v) if v is not None else np.nan for v in values], dtype=np.float64
            )
        return cls(open_times=[b.open_time for b in ordered], columns=columns)

    def __len__(self) -> int:
        return len(self.open_times)


class HistoryView:
    """按游标截断的历史数据视图。**这是防未来函数的核心。**

    游标 `_cursor[symbol]` 是"该标的到 `ctx.now` 为止**可见的 bar 根数**"。
    唯一的取数方法 `__call__` 恒以 `[:cursor]` 为上界——没有第二条路径,
    也没有"绕过截断"的参数。引擎每根 bar 推进一次游标。
    """

    def __init__(
        self,
        panels: Mapping[str, SymbolPanel],
        cursors: Mapping[str, int],
        now: datetime,
    ) -> None:
        self._panels = panels
        self._cursors = cursors
        self._now = now

    def __call__(
        self, symbol: str, field: Field = "close", lookback: int = 1
    ) -> npt.NDArray[np.float64]:
        """返回该标的某字段的最近 `lookback` 个值,**按时间升序,末位是最新**。

        `lookback` 超出可用历史时**返回更短的数组**,而不是补 NaN、也不是
        向未来借数据。调用方必须自己检查 `len()`——回测早期的"预热不足"是
        每个策略都要面对的真实问题,把它藏起来反而会让信号在开头几十根悄悄
        变形。数组是**只读**的,避免策略无意间改写共享面板。
        """
        if field not in FIELDS:
            raise KeyError(f"未知字段 {field!r},可用:{FIELDS}")
        if lookback <= 0:
            raise ValueError(f"lookback 必须为正,收到 {lookback}")

        panel = self._panels.get(symbol)
        if panel is None:
            return _readonly(np.empty(0, dtype=np.float64))

        cursor = self._cursors.get(symbol, 0)
        if cursor > len(panel):
            raise LookaheadError(
                f"{symbol} 的游标 {cursor} 超出面板长度 {len(panel)} —— 引擎内部错误"
            )

        start = max(0, cursor - lookback)
        return _readonly(panel.columns[field][start:cursor])

    def resampled(
        self,
        symbol: str,
        period: str,
        field: Field = "close",
        lookback: int = 1,
    ) -> npt.NDArray[np.float64]:
        """把可见的基础周期 bar 聚成 `period` 周期,返回最近 `lookback` 个
        **已完成**桶的 `field` 值,按时间升序。

        **多周期不是靠再读一份数据实现的,是从已经截断过的窗口聚出来的。**
        这不是图省事:再从数据库读一份日线,就要另建一套时间轴、另推一组
        游标,而"日线游标推早了一格"是一条全新的、和现有防线无关的未来函数
        路径。从 `[:cursor]` 这个已经防住的窗口聚合,则**在结构上不可能**
        看到未来——聚合是它的纯函数。

        **只返回已完成的桶。** 判据是 `bucket_of(now)`:属于当前这个桶的 bar
        全部丢掉。一个走到一半的日线桶,它的 high/low/close 会在这一天里
        反复变(repaint),按它算出来的信号可以在同一天内翻来覆去——而回测
        里这种信号看起来还挺好,因为它悄悄用上了当天后面的走势。

        这个判据是精确的、不损失新鲜度:一天最后一根 1h bar 收在次日 00:00,
        `bucket_of` 那一刻已经落到新的一天,所以刚过完的那一天当场就可见。

        聚合方式:`open` 取首、`close` 取尾、`high` 取最大、`low` 取最小、
        `volume`/`quote_volume` 求和。

        **按时间戳分桶,不按根数切。** 每 24 根算一天在有数据缺口时会整段
        错位,而且错得没有任何提示——那正是加密永续数据里常有的情形。
        """
        if field not in FIELDS:
            raise KeyError(f"未知字段 {field!r},可用:{FIELDS}")
        if lookback <= 0:
            raise ValueError(f"lookback 必须为正,收到 {lookback}")

        panel = self._panels.get(symbol)
        if panel is None:
            return _readonly(np.empty(0, dtype=np.float64))
        cursor = self._cursors.get(symbol, 0)
        if cursor > len(panel):
            raise LookaheadError(
                f"{symbol} 的游标 {cursor} 超出面板长度 {len(panel)} —— 引擎内部错误"
            )

        if cursor == 0:
            return _readonly(np.empty(0, dtype=np.float64))

        current = bucket_of(self._now, period)
        column = panel.columns[field]
        buckets = panel.buckets(period)

        # 最后一个可见的桶。它如果就是 `now` 所在的那个桶,说明还没走完,
        # 往前退一个——**只需退一次**:桶随下标递增,当前桶一定是末尾那一个。
        last = int(buckets.seq[cursor - 1])
        if buckets.keys[last] == current:
            last -= 1

        first = max(0, last - lookback + 1)
        values: list[float] = []
        for b in range(first, last + 1):
            start = int(buckets.starts[b])
            # 截到游标为止 —— 落在游标之后的 bar 一根都不能进聚合。
            end = min(buckets.end_of(b, len(panel)), cursor)
            if start >= end:
                continue
            values.append(_aggregate(field, column[start:end]))

        return _readonly(np.array(values, dtype=np.float64))

    def available(self, symbol: str) -> int:
        """该标的到当前时刻为止可见的 bar 根数。策略据此判断预热是否够。"""
        return self._cursors.get(symbol, 0)

    @property
    def now(self) -> datetime:
        return self._now


def _aggregate(field: Field, values: npt.NDArray[np.float64]) -> float:
    """把一个桶里的若干根基础 bar 聚成一个值。`values` 按时间升序。

    全是 NaN(整个桶都缺数据)时返回 NaN——不往前借上一个桶的值填,那会
    凭空造出一根实际不存在的 bar。
    """
    valid = ~np.isnan(values)
    if not valid.any():
        return float("nan")
    if field == "open":
        return float(values[valid][0])
    if field == "close":
        return float(values[valid][-1])
    if field == "high":
        return float(np.nanmax(values))
    if field == "low":
        return float(np.nanmin(values))
    return float(np.nansum(values))   # volume / quote_volume


def _readonly(array: npt.NDArray[np.float64]) -> npt.NDArray[np.float64]:
    view = array.view()
    view.flags.writeable = False
    return view


class BarView:
    """当前这一根 bar。缺数据的标的取到 None,而不是被悄悄跳过。"""

    def __init__(self, bars: Mapping[str, Kline | None]) -> None:
        self._bars = bars

    def __getitem__(self, symbol: str) -> Kline | None:
        return self._bars.get(symbol)

    def __contains__(self, symbol: str) -> bool:
        return symbol in self._bars

    def __iter__(self):  # type: ignore[no-untyped-def]
        return iter(self._bars)

    def close(self, symbol: str) -> Decimal | None:
        bar = self._bars.get(symbol)
        return bar.close if bar is not None else None


class PortfolioView:
    """账户与持仓的只读视图。

    每个数字都现算而不是缓存:全仓下权益/可用保证金随**任一**标的的价格
    变动(Task 13 实测),缓存住就会在同一根 bar 内读到互相矛盾的数字。
    """

    def __init__(
        self,
        account: Account,
        specs: Mapping[str, InstrumentSpec],
        marks: Mapping[str, Decimal],
    ) -> None:
        self._account = account
        self._specs = dict(specs)
        self._marks = dict(marks)

    @property
    def wallet_balance(self) -> Decimal:
        return self._account.wallet_balance

    @property
    def equity(self) -> Decimal:
        return equity(self._account, self._specs, self._marks)

    @property
    def used_margin(self) -> Decimal:
        return used_margin(self._account, self._specs, self._marks)

    @property
    def available_margin(self) -> Decimal:
        return available_margin(self._account, self._specs, self._marks)

    @property
    def maintenance_margin(self) -> Decimal:
        return total_maintenance_margin(self._account, self._specs, self._marks)

    @property
    def margin_ratio(self) -> Decimal | None:
        """维持保证金 / 权益。无持仓或权益非正时为 None(此时比率无意义)。"""
        return margin_ratio(self._account, self._specs, self._marks)

    @property
    def positions(self) -> Mapping[str, Position]:
        return self._account.positions

    def position(self, symbol: str) -> Position | None:
        return self._account.position(symbol)

    def qty(self, symbol: str) -> Decimal:
        """带符号持仓量。无持仓返回 0,省得每个策略都写一遍 None 判断。"""
        position = self._account.position(symbol)
        return position.qty if position is not None else Decimal(0)

    def leverage(self, symbol: str) -> int | None:
        """该仓位**当前**的杠杆(AD-5:杠杆可变,不是开仓时的常量)。"""
        position = self._account.position(symbol)
        return position.leverage if position is not None else None

    def unrealized_pnl(self, symbol: str) -> Decimal:
        position = self._account.position(symbol)
        mark = self._marks.get(symbol)
        if position is None or mark is None:
            return Decimal(0)
        return unrealized_pnl(position, mark)

    def maintenance_margin_of(self, symbol: str) -> Decimal:
        position = self._account.position(symbol)
        spec, mark = self._specs.get(symbol), self._marks.get(symbol)
        if position is None or spec is None or mark is None:
            return Decimal(0)
        return position_maintenance_margin(position, spec, mark)

    def liquidation_prices(self) -> dict[str, Decimal | None]:
        """各仓位的强平价。**每次现算**——全仓下它随其他标的价格移动
        (Task 13 实测:ETH +30% 能把 BTC 的强平价从 45785 推到 26443)。"""
        return account_liquidation_prices(self._account, self._specs, self._marks)


@dataclass
class LeverageAttempt:
    """一次杠杆调整的结果。失败**不抛异常**——交易所也是返回失败而不是断连。"""

    symbol: str
    requested: int
    accepted: bool
    reason: str | None = None


class Context:
    """策略在每根 bar 拿到的全部东西。

    **策略不直接持有 `Account`**,只通过 `portfolio` 看到只读视图;下单也只能
    经 `order()` 进队列,拿不到撮合入口。这样"策略能做什么"的边界由这个类
    的公开方法定义,而不是散落在策略作者的自觉里。
    """

    def __init__(
        self,
        now: datetime,
        universe: Sequence[str],
        tradable: frozenset[str],
        bars: BarView,
        history: HistoryView,
        portfolio: PortfolioView,
        account: Account,
        specs: Mapping[str, InstrumentSpec],
        marks: Mapping[str, Decimal],
    ) -> None:
        self.now = now
        self.universe = list(universe)
        """`now` 时刻的 point-in-time 标的池(AD-8)。上市前/下架后的标的
        **不在这里面**,而不是在里面但标记为不可用。"""

        self.tradable = tradable
        """本根实际可下单的标的:在标的池内**且**有数据。"""

        self.bars = bars
        self.history = history
        self.portfolio = portfolio

        self._account = account
        self._specs = dict(specs)
        self._marks = dict(marks)
        self._orders: list[Order] = []
        self._leverage_attempts: list[LeverageAttempt] = []

    # ------------------------------------------------------------------
    # 下单 —— 全部在 T+1 开盘成交(AD-4)
    # ------------------------------------------------------------------

    def order(self, symbol: str, qty: Decimal) -> Order | None:
        """按**带符号数量**下单(正=买入,负=卖出)。

        返回构造出的订单以便策略记录,但**它不会在本根成交**——订单进入
        待成交队列,在下一个开盘事件按开盘价成交。策略没有任何办法让它
        在当根成交,这正是 AD-4 的意义。

        数量为 0 时返回 None 而不是构造一张空单。
        """
        from app.backtest.engine import market_order

        if qty == 0:
            return None
        built = market_order(symbol, qty)
        self._orders.append(built)
        return built

    def limit_order(
        self, symbol: str, qty: Decimal, price: Decimal, *, post_only: bool = True
    ) -> Order | None:
        """按**带符号数量**下一张限价单(正=买入,负=卖出)。

        **在这个方法之前,策略根本下不出限价单** —— `order()` 只构造市价单,
        撮合内核里那整条 LIMIT/POST_ONLY 分支从公开 API 完全够不着。

        `post_only=True` 是默认:下限价单的动机通常就是拿 maker 费率(Gate.io
        的 maker 是**返佣**),而一张能立即成交的限价单会变成吃单,费率反号。
        宁可被拒、这一轮不交易,也不要拿着"我在赚返佣"的以为去付吃单费。

        与 `order()` 一样,订单进待成交队列,不会在本根成交。**能不能挂住
        等成交由 `BacktestConfig.limit_resting_bars` 决定**——默认 0 表示
        下一根开盘价上不能成交就撤掉。
        """
        if qty == 0:
            return None
        built = Order(
            symbol=symbol,
            side=OrderSide.BUY if qty > 0 else OrderSide.SELL,
            order_type=OrderType.LIMIT,
            qty=abs(qty),
            price=price,
            time_in_force=TimeInForce.POST_ONLY if post_only else TimeInForce.GTC,
        )
        self._orders.append(built)
        return built

    def stop_order(
        self, symbol: str, qty: Decimal, stop_price: Decimal, *, reduce_only: bool = True
    ) -> Order | None:
        """止损单:价格朝**不利**方向穿过 `stop_price` 时触发,按市价成交。

        **在这个方法之前,策略根本下不出条件单。** 撮合内核里的触发逻辑、
        跳空处理(`_stop_fill_price`:跳空时按开盘价而不是触发价成交)、以及
        实盘适配器把三种条件单映射到交易所触发价字段的那一整套,全都建好也
        测过了,却没有任何公开入口够得着。

        **这补的是一个真实的风控缺口:内置策略的调仓间隔是 4h 到 1w,期间
        一个走反的仓位没有任何手段被切掉。** 账户级的回撤熔断是事后的,而且
        它明确不平仓——只阻止下一次调仓。

        `reduce_only` 默认 **True**,这不是保守起见:一张保护多头的止损卖单,
        如果它保护的仓位已经被调仓平掉、而它自己还挂着,触发时会开出一个
        **裸空头**——策略从没打算持有的仓位,而且是在价格已经跌破止损价的
        时候开的。默认 False 等于把这个事故设成默认行为。引擎在成交那一刻
        重新校验(见 `_reduce_only_blocked`),仓位没了就作废。

        与其它下单方法一样,订单进待成交队列,不会在本根成交;**条件单默认
        一直挂到被触发或失效**(`BacktestConfig.stop_resting_bars`)。
        """
        return self._conditional(symbol, qty, stop_price, OrderType.STOP_MARKET, reduce_only)

    def take_profit_order(
        self, symbol: str, qty: Decimal, stop_price: Decimal, *, reduce_only: bool = True
    ) -> Order | None:
        """止盈单:价格朝**有利**方向穿过 `stop_price` 时触发,按市价成交。

        方向语义与 `stop_order` 相反,这也正是实盘那边要用
        `takeProfitPrice` 而不是通用 `triggerPrice` 的原因——后者把方向留给
        交易所按 side 猜,而各家猜法不一致。
        """
        return self._conditional(symbol, qty, stop_price, OrderType.TAKE_PROFIT, reduce_only)

    def _conditional(
        self,
        symbol: str,
        qty: Decimal,
        stop_price: Decimal,
        order_type: OrderType,
        reduce_only: bool,
    ) -> Order | None:
        if qty == 0:
            return None
        built = Order(
            symbol=symbol,
            side=OrderSide.BUY if qty > 0 else OrderSide.SELL,
            order_type=order_type,
            qty=abs(qty),
            stop_price=stop_price,
            reduce_only=reduce_only,
        )
        self._orders.append(built)
        return built

    def set_target_weights(
        self,
        weights: Mapping[str, Decimal],
        *,
        leverage: Decimal = Decimal(1),
        maker_offset_bps: Decimal | None = None,
    ) -> "RebalancePlan":
        """按目标权重调仓(DESIGN.md §5.2)。订单同样进待成交队列,T+1 成交。

        **这个方法存在的意义是让策略不必碰账户内部。** 调仓需要账户、合约
        规格、标记价三样东西,若让策略自己去取,它就得伸手进 `Context` 的
        私有属性——而"策略能做什么由公开方法界定"正是 `Context` 的设计前提
        (见模块文档)。轮动策略基类最初就是那样写的,越权得很明显,所以
        把能力收进这里。

        返回完整的 `RebalancePlan`:哪些目标没达成、被缩减了多少,都在里面。
        调用方**应当把它留档**——执行约束扭曲了组合而不自知,是回测结论
        失真的常见来源。

        `maker_offset_bps` 见 `plan_rebalance`:给了值就改下 post-only 挂单,
        省下 taker 与 maker 的费差,代价是可能不成交。要让挂单真的有机会
        成交,还得把 `BacktestConfig.limit_resting_bars` 设成大于 0——否则
        挂单在下一根开盘价上不成交就被撤掉了。
        """
        from app.backtest.rebalancer import plan_rebalance

        plan = plan_rebalance(
            weights, self._account, self._specs, self._marks,
            leverage=leverage, maker_offset_bps=maker_offset_bps,
        )
        for order in plan.orders:
            self._orders.append(order)
        return plan

    def close_position(self, symbol: str) -> Order | None:
        """平掉某个标的的全部持仓。无持仓时返回 None。"""
        position = self._account.position(symbol)
        if position is None or position.is_flat:
            return None
        return self.order(symbol, -position.qty)

    # ------------------------------------------------------------------
    # 杠杆(AD-5)
    # ------------------------------------------------------------------

    def set_leverage(self, symbol: str, leverage: int) -> bool:
        """调整某个仓位的杠杆。**失败返回 False,不抛异常。**

        调杠杆失败(保证金不够、会立刻触发强平)是**正常的业务结果**,
        交易所也是这么表现的。抛异常会中断整个回测,让一次可预期的拒绝
        变成一场事故。原因记在 `leverage_attempts` 里供报告使用。
        """
        spec = self._specs.get(symbol)
        if spec is None:
            self._leverage_attempts.append(
                LeverageAttempt(symbol, leverage, False, f"{symbol} 缺少合约规格")
            )
            return False

        result = set_leverage(
            self._account, spec, symbol, leverage, self._specs, self._marks
        )
        self._leverage_attempts.append(
            LeverageAttempt(symbol, leverage, result.accepted, result.rejection)
        )
        if result.accepted:
            self._account = result.account
        return result.accepted

    # ------------------------------------------------------------------

    def drain_orders(self) -> list[Order]:
        """引擎在 `on_bar` 返回后取走本根产生的订单。策略不该调用它。"""
        orders, self._orders = self._orders, []
        return orders

    @property
    def leverage_attempts(self) -> list[LeverageAttempt]:
        return self._leverage_attempts

    @property
    def account(self) -> Account:
        """引擎用来取回可能被 `set_leverage` 改过的账户。策略请用 `portfolio`。"""
        return self._account
