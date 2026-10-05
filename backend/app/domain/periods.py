"""周期字符串(`4h`/`1d`/`1w`)的解析与分桶。

**放在 `app/domain` 而不是 `app/strategies`**,因为用它的不止策略:回测
上下文的多周期重采样(`HistoryView.resampled`)也要用同一套分桶。而
`app/strategies/*` 是**依赖** `app/backtest/context` 的(策略拿 `Context`
当入参),让 context 反过来 import strategies 会绕成一个环——今天不炸只是
因为 `schedule.py` 恰好没有 import backtest,那是个随时会被破坏的巧合。

`app/strategies/schedule.py` 原样再导出这两个名字,既有的 import 路径
不受影响。
"""

import re
from datetime import datetime, timedelta

_PERIOD_PATTERN = re.compile(r"^(\d+)([mhd])$")
_UNIT_TO_MINUTES = {"m": 1, "h": 60, "d": 60 * 24}


def period_to_timedelta(period: str) -> timedelta:
    """`"4h"` → `timedelta(hours=4)`。无法解析时**报错而不是猜**。

    `1w` 不走这条路径(见 `bucket_of`):自然周不是一个固定长度的偏移量,
    按 7 天算会让周界依赖回测起点。
    """
    match = _PERIOD_PATTERN.match(period)
    if match is None:
        raise ValueError(
            f"未知调仓周期 {period!r}。格式为 <数字><单位>(单位 m/h/d),或 '1w';"
            "更复杂的规则请传一个谓词函数"
        )
    amount, unit = int(match.group(1)), match.group(2)
    if amount <= 0:
        raise ValueError(f"调仓周期必须为正,收到 {period!r}")
    return timedelta(minutes=amount * _UNIT_TO_MINUTES[unit])


def bucket_of(ts: datetime, period: str) -> tuple[int, ...]:
    """`ts` 落在哪个周期桶里。桶变了就该调仓。

    `1w` 单列出来用 ISO 周编号,而不是"从某个起点数 7 天":后者的周界取决于
    回测起始日期,同一个策略换个起始日期就会在不同的星期几调仓,结果不可比。
    ISO 周让周界固定在周一,与起点无关。
    """
    if period == "1w":
        iso = ts.isocalendar()
        return (iso.year, iso.week)

    size = period_to_timedelta(period)
    epoch_seconds = int(ts.timestamp())
    return (epoch_seconds // int(size.total_seconds()),)
