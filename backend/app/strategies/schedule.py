"""调仓周期(Task 19)。

**用"周期桶"比较,而不是"时间戳能否整除周期"。**

后者看起来更自然,但它有个致命缺陷:若恰好落在整点的那根 bar 缺失
(交易所停机、数据缺口),这次调仓就被**整个跳过**了,而且悄无声息——
下一次要等到下一个整点。回测里表现为策略莫名其妙地漏了一次换仓。

桶比较则是"当前 bar 属于哪个周期?和上次调仓的周期不同就调"。缺了整点那根
也没关系,新周期的第一根可用 bar 就会触发。**这是对缺失数据鲁棒的写法,
而不是对齐得更漂亮的写法。**

周期字符串按 `<数字><单位>` 通用解析(`30m` / `4h` / `3d` …),不维护一张
枚举表。除了更灵活,还有个附带好处:表里那些 `8`、`12` 之类的字面量会被
内核硬编码扫描器当成交易所参数拦下——而它们其实只是周期标签。与其给扫描器
开口子,不如让这些字面量根本不存在。
"""

from collections.abc import Callable
from datetime import datetime

from app.domain.periods import bucket_of, period_to_timedelta

__all__ = ["RebalanceSchedule", "SchedulePredicate", "bucket_of", "period_to_timedelta"]

#: 自定义调仓判据。返回 True 表示"这一刻该调仓了"。
#:
#: 设计文档提到 cron 表达式,这里**没有实现 cron 解析器**——一个谓词严格
#: 更通用(`lambda ts: ts.day == 1 and ts.hour == 0` 等价于 `0 0 1 * *`),
#: 且不引入依赖。如实说明差异,好过塞一个只支持子集的半吊子 cron。
SchedulePredicate = Callable[[datetime], bool]


class RebalanceSchedule:
    """判断"这一刻该不该调仓",并记住上次调仓的周期。

    **首次调用恒返回 True** —— 策略开始时总要先建仓,否则会白等一个完整
    周期才开始工作,而回测的第一个周期往往正是数据最全的那段。
    """

    def __init__(self, period: str | SchedulePredicate) -> None:
        self._period = period
        self._last_bucket: tuple[int, ...] | None = None
        self._fired = False
        # 提前校验周期字符串,把"周期写错了"的报错留在构造时而不是第一根
        # bar 上。**不读时钟** —— 策略必须是确定性的,读当前时刻会让同一份
        # 输入在不同时候产出不同结果(内核纯度扫描器会拦下这种写法)。
        if isinstance(period, str) and period != "1w":
            period_to_timedelta(period)


    def should_rebalance(self, ts: datetime) -> bool:
        if callable(self._period):
            return self._period(ts)

        bucket = bucket_of(ts, self._period)
        if self._last_bucket is None or bucket != self._last_bucket:
            self._last_bucket = bucket
            self._fired = True
            return True
        return False

    @property
    def has_fired(self) -> bool:
        return self._fired
