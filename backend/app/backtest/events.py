"""统一事件时间轴(Task 16)。

多标的组合回测最难的不是撮合,是**时间轴对齐**:三个标的的 bar、按各自周期
结算的资金费、标记价更新、上市与下架,必须合并成一条严格有序的事件流。

**同一时刻的事件先后顺序是本模块最关键的设计决定**,排错了就是未来函数。
顺序由 `EventPriority` 定义,理由逐条写在那里,并且每一条都有专门的测试守着。

**关于 bar 的两个时刻。** 一根 `open_time = T`、周期 `interval` 的 bar,
有两个语义完全不同的时刻:

* `T`:开盘。**开盘价在此刻已知**,待成交订单在此成交(AD-4)。
* `T + interval`:收盘。**这一刻之前,收盘价是不可知的**,策略不能看。

引擎因此把一根 bar 拆成两个事件,分别落在这两个时刻上。这不是为了好看——
把"收盘价何时可知"显式建模出来之后,`on_bar(T)` 的订单只能落到
`T + interval` 之后的第一个开盘价上,**未来函数在结构上就不可能发生**,
而不是靠写代码时小心。
"""

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import IntEnum

from app.domain.market_data import FundingRate, Kline


class EventPriority(IntEnum):
    """同一时间戳内的处理顺序。**数值即排序键**,不要随意调整。

    在时刻 t 上可能同时发生:上一根 bar 收盘、下一根 bar 开盘、资金费结算、
    标记价更新、合约下架。它们的先后决定了回测是否忠实:

    0. `BAR_CLOSE` —— **信息先到达**。上一根 bar 此刻才收盘,策略此刻才第一次
       看到它的收盘价,下单进入待成交队列。放在最前是因为"先知道,后行动"。
    1. `BAR_OPEN` —— **再行动**。下一根 bar 此刻开盘,上一步排队的订单在此按
       开盘价成交。`BAR_CLOSE` 必须排在它前面,否则订单要等到再下一根才成交,
       变成 T+2,凭空多出一根 bar 的延迟。
    2. `FUNDING` —— 对**成交之后**的持仓结算资金费。刚建的仓要为它付费,
       刚平掉的仓不再付费,这是更贴近现实的读法。
    3. `MARK_PRICE` —— 强平判定。**必须排在资金费之后**:Task 14 实测确认
       资金费扣款本身足以把账户推过强平线,先判强平会漏掉这类爆仓。
    4. `DELISTING` —— 下架强平。排在最后,因为它是终局操作;真要爆仓,
       上一步的强平判定已经先处理了。
    """

    BAR_CLOSE = 0
    BAR_OPEN = 1
    FUNDING = 2
    MARK_PRICE = 3
    DELISTING = 4


@dataclass(frozen=True)
class BarCloseEvent:
    """一个时刻上**所有标的**的 bar 都收齐了,触发一次 `on_bar`。

    `bars` 里的值可以是 None —— 那表示该标的这根 bar 缺失。**缺失的标的
    仍然出现在字典里**,而不是被悄悄删掉:策略应当能看到"这个标的这根没数据",
    而不是误以为它不在标的池里。能不能交易由 `tradable` 单独表达。
    """

    ts: datetime
    """bar 的**收盘**时刻(= open_time + interval)。收盘价在此刻才可知。"""

    bars: Mapping[str, Kline | None]
    tradable: frozenset[str]
    """本根可下单的标的:有数据、且在 point-in-time 标的池内。"""

    priority: EventPriority = EventPriority.BAR_CLOSE


@dataclass(frozen=True)
class BarOpenEvent:
    """下一根 bar 开盘,**待成交队列在此按开盘价成交**(AD-4 的落地点)。"""

    ts: datetime
    opens: Mapping[str, Decimal]
    priority: EventPriority = EventPriority.BAR_OPEN


@dataclass(frozen=True)
class FundingEvent:
    ts: datetime
    rates: Mapping[str, Decimal]
    priority: EventPriority = EventPriority.FUNDING


@dataclass(frozen=True)
class MarkPriceEvent:
    ts: datetime
    marks: Mapping[str, Decimal]
    priority: EventPriority = EventPriority.MARK_PRICE


@dataclass(frozen=True)
class DelistingEvent:
    """合约下架:强制平仓并移出标的池。"""

    ts: datetime
    symbols: frozenset[str]
    priority: EventPriority = EventPriority.DELISTING


Event = BarCloseEvent | BarOpenEvent | FundingEvent | MarkPriceEvent | DelistingEvent


@dataclass(frozen=True)
class Listing:
    """标的的生命周期区间,用于 point-in-time 标的池(AD-8)。"""

    symbol: str
    listed_at: datetime
    delisted_at: datetime | None = None

    def is_live(self, ts: datetime) -> bool:
        """`ts` 时该标的是否在池内。

        上市时刻取**闭区间**、下架时刻取**开区间**:上市当刻即可交易,
        下架当刻已不可交易(下架事件本身在这一刻强制平仓)。
        """
        if ts < self.listed_at:
            return False
        return self.delisted_at is None or ts < self.delisted_at


@dataclass
class MissingDataStats:
    """每个标的的 bar 缺失统计。

    缺失本身不是错误(交易所会停机、新标的上市早期数据稀疏),但**缺失比例
    过高会让回测结论失去意义**——策略以为自己在一个连续市场里交易,实际上
    大量 bar 根本不存在。所以它必须被量化并能触发告警,而不是静默跳过。
    """

    expected: dict[str, int] = field(default_factory=dict)
    missing: dict[str, int] = field(default_factory=dict)

    def record(self, symbol: str, *, is_missing: bool) -> None:
        self.expected[symbol] = self.expected.get(symbol, 0) + 1
        if is_missing:
            self.missing[symbol] = self.missing.get(symbol, 0) + 1

    def ratio(self, symbol: str) -> Decimal:
        total = self.expected.get(symbol, 0)
        if total == 0:
            return Decimal(0)
        return Decimal(self.missing.get(symbol, 0)) / Decimal(total)

    def symbols_above(self, threshold: Decimal) -> list[str]:
        """缺失比例超过阈值的标的,按比例从高到低。"""
        offenders = [s for s in self.expected if self.ratio(s) > threshold]
        return sorted(offenders, key=lambda s: (-self.ratio(s), s))


def build_timeline(
    bars: Mapping[str, Sequence[Kline]],
    listings: Mapping[str, Listing],
    interval: timedelta,
    *,
    funding: Mapping[str, Sequence[FundingRate]] | None = None,
    stats: MissingDataStats | None = None,
) -> Iterator[Event]:
    """把多标的行情合并成一条**严格有序**的事件流。

    排序键是 `(时间戳, 优先级)`——优先级的取值与理由见 `EventPriority`。
    时间戳相同、优先级也相同的事件不存在(每个时刻每类事件最多一个,
    多标的被合并进同一个事件的字典里),所以排序是**全序**,回测可复现。

    `bars` 里各标的的 `open_time` 不必对齐,也不必等长:引擎取所有标的
    open_time 的并集作为时间栅格,某个标的在某格没有 bar 就记为缺失。
    """
    grid = sorted({bar.open_time for series in bars.values() for bar in series})
    if not grid:
        return

    by_symbol_time: dict[str, dict[datetime, Kline]] = {
        symbol: {bar.open_time: bar for bar in series} for symbol, series in bars.items()
    }

    events: list[Event] = []

    for open_time in grid:
        close_time = open_time + interval

        # --- 开盘:待成交订单在此成交 ---
        opens = {
            symbol: table[open_time].open
            for symbol, table in by_symbol_time.items()
            if open_time in table and listings[symbol].is_live(open_time)
        }
        if opens:
            events.append(BarOpenEvent(ts=open_time, opens=opens))

        # --- 收盘:策略在此刻才第一次看到收盘价 ---
        # 只把 point-in-time 标的池内的标的放进来:上市前 / 下架后的标的
        # **根本不出现**,而不是出现但标记为不可交易(AD-8:避免幸存者偏差)。
        live = [s for s in bars if listings[s].is_live(close_time)]
        snapshot: dict[str, Kline | None] = {}
        tradable: set[str] = set()
        for symbol in live:
            bar = by_symbol_time[symbol].get(open_time)
            snapshot[symbol] = bar
            if stats is not None:
                stats.record(symbol, is_missing=bar is None)
            if bar is not None:
                tradable.add(symbol)
        if snapshot:
            events.append(
                BarCloseEvent(ts=close_time, bars=snapshot, tradable=frozenset(tradable))
            )
            # 标记价用收盘价代理。真实标记价序列可用时应替换——那是
            # DESIGN.md §4.2 要求的降级标注,由调用方在报告中声明。
            marks = {
                s: bar.close for s, bar in snapshot.items() if bar is not None
            }
            if marks:
                events.append(MarkPriceEvent(ts=close_time, marks=marks))

    # --- 资金费:结算时刻不与 bar 边界对齐,单独合并进时间轴 ---
    if funding:
        by_time: dict[datetime, dict[str, Decimal]] = {}
        for symbol, series in funding.items():
            for rate in series:
                if listings[symbol].is_live(rate.funding_time):
                    by_time.setdefault(rate.funding_time, {})[symbol] = rate.rate
        events.extend(
            FundingEvent(ts=ts, rates=rates) for ts, rates in by_time.items()
        )

    # --- 下架:在下架时刻强制平仓 ---
    delistings: dict[datetime, set[str]] = {}
    for symbol, listing in listings.items():
        if listing.delisted_at is not None:
            delistings.setdefault(listing.delisted_at, set()).add(symbol)
    events.extend(
        DelistingEvent(ts=ts, symbols=frozenset(symbols))
        for ts, symbols in delistings.items()
    )

    yield from sorted(events, key=lambda e: (e.ts, e.priority))
