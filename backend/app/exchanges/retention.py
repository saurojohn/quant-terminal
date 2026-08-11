"""交易所的数据保留期。

**为什么这是适配器的职责**:保留期是交易所特有的硬约束(Gate.io 的资金费率
只有 180 天,Binance 有 2500+ 天),回填服务必须知道它才能做出诚实的行为——
把请求区间**钳制到实际可得的范围并如实报告**,而不是撞上 API 报错、或者更糟,
拿到一个静默截断的结果还以为回填成功了。

不把它做成"捕获异常再退让":那要靠匹配错误消息字符串,交易所改一次文案就失效,
而且失败一次才知道边界在哪,浪费一轮请求。
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum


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
