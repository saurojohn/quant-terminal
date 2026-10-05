"""交易所的数据保留期。

**为什么这是适配器的职责**:保留期是交易所特有的硬约束(Gate.io 的资金费率
只有 180 天,Binance 有 2500+ 天),回填服务必须知道它才能做出诚实的行为——
把请求区间**钳制到实际可得的范围并如实报告**,而不是撞上 API 报错、或者更糟,
拿到一个静默截断的结果还以为回填成功了。

不把它做成"捕获异常再退让":那要靠匹配错误消息字符串,交易所改一次文案就失效,
而且失败一次才知道边界在哪,浪费一轮请求。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Protocol


class DataKind(str, Enum):
    """回填涉及的四类时序数据。"""

    KLINE = "kline"
    MARK_PRICE_KLINE = "mark_price_kline"
    FUNDING_RATE = "funding_rate"
    OPEN_INTEREST = "open_interest"


INTERVAL_SECONDS: dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "4h": 14400,
    "8h": 28800,
    "1d": 86400,
}


@dataclass(frozen=True)
class RetentionWindow:
    """某类数据的可回溯范围。"""

    limit: timedelta | None
    """None 表示无已知限制(如 Binance 的 K 线)。"""

    reason: str
    """限制来源。出现在回填报告里,让"为什么只拿到这么多"一目了然。"""

    def earliest(self, now: datetime | None = None) -> datetime | None:
        """可回溯的最早时刻;无限制时返回 None。"""
        if self.limit is None:
            return None
        return (now or datetime.now(UTC)) - self.limit

    def clamp(self, since: datetime, now: datetime | None = None) -> tuple[datetime, bool]:
        """把请求起点钳制到可得范围内。

        Returns:
            (实际可用的起点, 是否发生了钳制)。**钳制标志必须一路传到报告里**——
            用户要了 2024-01-01 却只拿到 2025-06,这件事不能悄悄发生。
        """
        earliest = self.earliest(now)
        if earliest is None or since >= earliest:
            return since, False
        return earliest, True


NO_LIMIT = RetentionWindow(limit=None, reason="无已知限制")


def points_limited_window(interval: str, max_points: int, reason: str) -> RetentionWindow:
    """按"最多 N 根"折算成时长的保留期。

    Gate.io 的 K 线限制是"最近 10000 根",所以可回溯时长随周期变化:
    1h 约 416 天,1d 约 27 年。
    """
    seconds = INTERVAL_SECONDS.get(interval)
    if seconds is None:
        return NO_LIMIT
    return RetentionWindow(limit=timedelta(seconds=seconds * max_points), reason=reason)

class _HasOpenTime(Protocol):
    """`closed_bars_only` 只需要 `open_time` 这一个字段——用协议而不是直接
    依赖 `domain.market_data.Kline`,免得让这个纯粹的时间工具模块反向依赖
    领域层。"""

    @property
    def open_time(self) -> datetime: ...


def closed_bars_only[K: "_HasOpenTime"](
    bars: list[K], interval: str | None, now: datetime | None = None
) -> list[K]:
    """丢掉**尚未收盘**的那根 K 线,只留已收盘的。

    **这条规矩必须只有一份实现,因为写同一张表的路径有三条:**

    * `RealtimeCollector._store_if_closed`  —— WebSocket 推送
    * `BackfillService._store`              —— 手动回填
    * `RealtimeCollector._backfill_gap_after_reconnect` —— 断线缺口回补

    三条各写各的判断时,实测结果是前两条守规矩、第三条不守:交易所的 REST
    会把当前正在形成的那根一起返回,而 `upsert_klines` 用的是
    `ON CONFLICT DO NOTHING`——半成品一旦写进去就**永久冻结,以后任何一次
    回填都不会再纠正它**。逐根比对 34,384 根 1h 线,发现 454 根实质性错误
    (1.3%),最严重的几根成交量只有真实值的万分之几(库里 325 / 实际
    517,137),而且日期集中在最近几次重连之后。

    `RealtimeCollector._store_if_closed` 的文档字符串把这类错误称为"最隐蔽的
    未来函数之一":一根会随时间变化的**历史** K 线,回测照样跑得出曲线,
    只是那条曲线描述的是一个不存在的市场。

    `interval` 解析不出来时保守放行——不认识周期就无从判断收盘时刻,宁可
    写进去也不要静默丢数据。
    """
    seconds = INTERVAL_SECONDS.get(interval or "1h")
    if seconds is None:
        return bars
    cutoff = (now or datetime.now(UTC)) - timedelta(seconds=seconds)
    return [b for b in bars if b.open_time <= cutoff]


def drop_page_placeholder[T](page: Sequence[T]) -> list[T]:
    """丢掉交易所分页响应里的**末位占位**,只留真数据。

    **这条规矩和 `closed_bars_only` 一样,必须只有一份实现**,因为写
    `klines` 的路径有三条(`BackfillService._fetch_backfill_pages`、
    `RealtimeCollector._backfill_gap_after_reconnect`、
    `QualityCheckService` 的缺口回填),三条都会踩到它。

    实测 Gate.io(2026-09-07),同一根 XRP/USDT:USDT 2025-09-18 02:00:

        排在第 1000 位(页末) → o=h=l=c=3.0917  volume=0
        排在第  999 位        → o=3.0918 h=3.0949 l=3.0789 c=3.0938
                                volume=5557130
        页只有 10 根、排第 10  → 又变回 o=h=l=c=3.0917  volume=0

    页多大都一样:末位放的是"下一根的空壳",不在末位取回来就是真值。

    **这不是 `closed_bars_only` 管的那根。** 那根是"尚未收盘的当前线",
    这根是一根早就收盘的历史线,只是被放在末位时被换成了空壳——两条规矩
    互不覆盖,都得有。

    后果被 `upsert_klines` 的 `ON CONFLICT DO NOTHING` 放大成永久性的:假线
    一旦落库就赢了,之后再怎么回填都改不回来。全量分页审计在 1h 表里找到
    65 根这样的线,横跨 2025-09 到 2026-09。

    调用方丢掉末位之后要**把游标退回到它身上**(而不是它之后),让下一页
    把它当页内元素重取;否则"不存假线"会变成"每页缺一根",比假线更难发现。
    """
    return list(page[:-1])
