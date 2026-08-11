"""下一次资金费结算时刻,供行情列表页的倒计时展示用。

不在内核里做这件事:内核(`app.engine.funding`)不允许读当前时刻(AD-1),
而"下次结算"这个问题的定义就是"从现在起最近的下一个结算槽位",天然需要
读时钟。这里是它该待的地方——服务层,不是内核。
"""

from datetime import UTC, datetime, timedelta

from app.engine.funding import funding_schedule


def next_funding_time(interval_hours: int, *, now: datetime | None = None) -> datetime:
    """从当前时刻起,下一个标准结算槽位。

    不依赖历史上最后一次结算时间做加法外推(`last + interval`)——那在
    结算有缺口时会算出一个已经过去的时刻。改为直接向 `funding_schedule`
    要"从现在起的下一个槽位",与是否有历史记录无关,永远正确。
    """
    current = now or datetime.now(UTC)
    step = timedelta(hours=interval_hours)
    return next(iter(funding_schedule(interval_hours, current, current + step)))
