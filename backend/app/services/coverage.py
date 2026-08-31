"""回测数据覆盖率:请求的区间和**真正跑过的**区间差多少。

**为什么这必须说出来。** 实测:请求 2024-01-01 → 2026-08-17 的 BTC 回测,
库里最早的 1h bar 是 2025-06-15 —— 959 天里有 531 天(55%)根本没有数据,
而回测照样跑完、照样给出一个年化收益,降级清单里一个字都没提。用户看到的
是"我测了两年半",系统做的是"我测了一年二个月"。

**关键区分:缺数据 ≠ 合约还没上市。** `listed_at` 晚于请求起点的合约,在
起点那天本来就不存在,没有它的 bar 是**正确的 point-in-time 行为**,不是
缺口——把这种情况也报成降级,只会让降级清单变成人人略过的噪声。库里这
两类恰好都有:AKE/WLFI/BEAT 等新合约首根 bar 与 `listed_at` 同一天,而
BTC 的 `listed_at` 是 2019-09-08、首根 bar 是 2025-06-15,差 2107 天。
"""

from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True)
class SymbolCoverage:
    symbol: str
    requested_start: datetime
    first_bar: datetime
    listed_at: datetime | None

    @property
    def expected_start(self) -> datetime:
        """这个标的**本来应该**有数据的最早时刻。

        合约上市晚于请求起点时,上市那天才是它的起点——在那之前没有数据是
        对的,不是缺口。
        """
        if self.listed_at is not None and self.listed_at > self.requested_start:
            return self.listed_at
        return self.requested_start

    def missing(self, tolerance: timedelta) -> timedelta:
        """相对"本来应该有数据的起点"缺了多久;不缺返回 0。"""
        gap = self.first_bar - self.expected_start
        return gap if gap > tolerance else timedelta(0)


def coverage_notes(
    coverages: list[SymbolCoverage],
    requested_start: datetime,
    requested_end: datetime,
    *,
    tolerance: timedelta = timedelta(days=1),
) -> list[str]:
    """把覆盖率缺口写成降级注记。没有缺口时返回空列表。

    `tolerance` 默认一天:交易所之间"上市"的时刻定义本来就有几个小时的
    出入(有的记撮合开始,有的记公告),差几根 bar 不值得报。
    """
    if requested_end <= requested_start:
        return []

    gaps = [(c, c.missing(tolerance)) for c in coverages]
    gaps = [(c, g) for c, g in gaps if g > timedelta(0)]
    if not gaps:
        return []

    notes: list[str] = []
    total = requested_end - requested_start
    # **整段覆盖率按最早有数据的那个标的算,不是最晚的。** 引擎的时间轴从
    # 任意标的的第一根 bar 开始,在那之前**什么都没发生过**——这一句说的正是
    # "你请求的区间前面这一截根本没被模拟"。实测吻合:请求 2024-01-01 的
    # 单标的回测,权益曲线第一个点就是该标的的首根 bar 2025-06-15。
    #
    # (第一版这里写的是 `max`。那样 `actual_start` 就是最晚的那个标的,
    # 于是下面"谁比它还晚"的筛选永远是空集——第二条注记一次都发不出来,
    # 而测试当场把它抓了出来。)
    first, _ = min(gaps, key=lambda item: item[0].first_bar)
    actual_start = first.first_bar
    missing_pct = (actual_start - requested_start) / total * 100
    if missing_pct > 0:
        notes.append(
            f"请求区间 {requested_start:%Y-%m-%d} 起,但库里最早的数据是 "
            f"{actual_start:%Y-%m-%d}({first.symbol})—— **请求区间的前 "
            f"{missing_pct:.0f}% 没有任何数据,这段时间没有被回测过**。"
            f"绩效指标是按实际跑过的区间算的,不是按你请求的区间。"
        )

    # 逐标的:谁是半路才进标的池的。这会让选股/轮动类策略的可选集随时间变化,
    # 而变化的原因是数据不全,不是市场。
    late = sorted(
        (c for c, _ in gaps if c.first_bar > actual_start),
        key=lambda c: c.first_bar,
    )
    if late:
        detail = "、".join(f"{c.symbol} 缺至 {c.first_bar:%Y-%m-%d}" for c in late[:5])
        more = f",另有 {len(late) - 5} 个" if len(late) > 5 else ""
        notes.append(
            f"另有 {len(late)} 个标的的历史比上市时间短,半路才进入标的池"
            f"({detail}{more})—— 轮动/选股类策略的可选集会因此随时间变化,"
            "而变化的原因是数据不全,不是市场。"
        )
    return notes


@dataclass(frozen=True)
class FundingCoverage:
    """一个标的在**它实际被模拟的那段区间**里,资金费数据够不够。

    用"实际被模拟的区间"(首末 bar)而不是请求区间,是因为没有 bar 的时段
    本来就不会产生持仓,那里缺资金费不构成失真。
    """

    symbol: str
    first_bar: datetime
    last_bar: datetime
    settlements: int
    """这段区间里真实存在的资金费结算笔数。"""

    interval_hours: int
    """`instruments.funding_interval_hours`。**只在一条数据都没有时才用它。**"""

    first_settlement: datetime | None = None
    last_settlement: datetime | None = None

    @property
    def spacing_hours(self) -> float:
        """两次结算相隔多久。**有数据就从数据里量,没有才退回配置值。**

        实测库里这个配置值靠不住:CXMT 存的是 1 小时、实际约 4.64 小时,
        ACE 存 4 小时、实际约 6.44 小时(Gate.io 对部分合约会动态调整结算
        频率)。拿存错的值当分母,"本应有多少次结算"会算出好几倍的差,
        于是一个数据其实是全的合约被报成"只覆盖了 25%"——**降级清单里的
        假警报比没有警报更糟**,它会让人开始忽略这一整栏。

        而"一条都没有"那种情况没得量,只能用配置值估——所以那条注记的措辞
        是"按 N 小时一次**估算**"。估歪了也不影响结论:0 就是 0。
        """
        if (
            self.settlements >= 2
            and self.first_settlement is not None
            and self.last_settlement is not None
        ):
            span = (self.last_settlement - self.first_settlement).total_seconds() / 3600
            if span > 0:
                return span / (self.settlements - 1)
        return float(self.interval_hours)

    @property
    def expected(self) -> int:
        spacing = self.spacing_hours
        if spacing <= 0:
            return 0
        span_hours = (self.last_bar - self.first_bar).total_seconds() / 3600
        return int(span_hours // spacing)


def funding_coverage_notes(
    coverages: list[FundingCoverage], *, min_ratio: float = 0.9
) -> list[str]:
    """资金费数据缺失的降级注记。

    **这比 K 线缺失更隐蔽,所以更需要说出来。** K 线缺了,那段时间根本没被
    模拟,权益曲线自己会短一截;资金费缺了,那段时间**照常模拟**,只是把一项
    真实成本当成了 0——输出里没有任何东西会露馅。

    实测:库里 10 个 gateio 合约的资金费行数是 **0**,另有 4 个只有 1 行。
    拿 ADA 跑一次 2025-07-01 → 2026-08-17 的回测(换手率 1.37,确实一直持仓),
    资金费支出和收入都是 0,降级清单里一个字都没提。

    `min_ratio` 默认 0.9:交易所偶尔漏播一两次结算是正常的,数据覆盖到九成
    以上不值得报。
    """
    notes: list[str] = []
    for cov in sorted(coverages, key=lambda c: c.symbol):
        expected = cov.expected
        if expected <= 0:
            continue
        if cov.settlements >= expected * min_ratio:
            continue
        if cov.settlements == 0:
            notes.append(
                f"{cov.symbol} 在本次回测区间内**没有任何资金费数据**"
                f"(按 {cov.interval_hours} 小时一次估算,本应有约 {expected} 次结算)"
                f"—— 这段时间的资金费被当成了 0。永续合约的资金费是持仓期间"
                f"持续发生的真实成本,持仓时间越长,这个 0 让结果偏离得越多。"
            )
        else:
            pct = cov.settlements / expected * 100
            notes.append(
                f"{cov.symbol} 的资金费数据只覆盖了本次回测区间的约 {pct:.0f}%"
                f"({cov.settlements}/{expected} 次结算)—— 其余时段的资金费"
                f"按 0 计算。"
            )
    return notes
