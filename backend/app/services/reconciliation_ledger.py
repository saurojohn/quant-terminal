"""对账差异台账:一次持仓差异该被怎么处理(纯函数)。

**现状是每 30 秒重复喊一遍同一件事。** `_check_position_drift` 发现本地成交
流水累加出来的持仓和交易所的真实持仓对不上时,打一条 WARNING 日志 + 发一条
通知。对账 cron 每 30 秒跑一轮,而一个真实的差异(比如你自己在交易所 App 上
手工平了一笔仓)**永远不会自己消失**——本地流水里那笔成交本来就不存在,补不
回来。于是同一条告警每天会发 2880 次。

这不只是烦:**告警一旦变成背景噪音,真正新出现的差异就淹没在里面了**,而那
恰恰是这套检查唯一的价值所在。

所以需要一个台账:
  - 同一个差异只在**第一次**出现时通知,之后只更新"最后一次看到"的时间;
  - 人可以核销一条差异("我查过了,是 8 月 20 日手工平的仓"),核销时**记下
    当时的差额**;
  - 之后差额没变就继续闭嘴,**差额一变就重新报**——"我接受这个已知的 -1.5
    ETH 缺口,但它要是变了得告诉我"才是人真正想要的语义。

**核销不修数据。** 我们不知道那笔缺失的变化是什么价格、什么手续费、什么时间
发生的,凭空补一行 `Fill` 就是编造财务数据(与 `_check_position_drift` 的
"只告警不自动修正"是同一条原则)。核销记录的是"人看过了、认了",不是"差异
没了"——历史上这段缺口一直都在,台账留着它。
"""

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum


class BreakAction(str, Enum):
    """对一次观测到的差异该做什么。"""

    OPEN = "open"
    """新差异:建一条台账、发一次通知。"""

    TOUCH = "touch"
    """已经在台账上的老差异:只更新最后观测时间和数量,**不再通知**。"""

    REOPEN = "reopen"
    """已核销、但差额变了:核销只覆盖当时那个数额,变了就得重新报。"""

    IGNORE = "ignore"
    """已核销且差额没变:人已经知道了,闭嘴。"""

    CLEAR = "clear"
    """差异消失了:把台账上这条标记为已自行消失。"""


@dataclass(frozen=True)
class ExistingBreak:
    """台账上这个 (账户, 合约) 已有的最新一条。"""

    is_open: bool
    """未核销。"""

    acknowledged_delta: Decimal | None
    """核销时记下的差额。`is_open` 为真时为 None。"""


def decide(delta: Decimal, existing: ExistingBreak | None) -> BreakAction:
    """观测到差额 `delta`(交易所持仓 - 本地流水累加)时该做什么。

    `delta == 0` 表示这一轮对得上。此时若台账上还开着一条,说明那个差异
    自行消失了(比如仓位被平掉,两边一起归零)——标记为已消失,但**不删除
    记录**:历史上那段时间的缺口确实存在过,盈亏归因和税务记录都受它影响,
    抹掉它等于假装从来没发生。
    """
    if delta == 0:
        return BreakAction.CLEAR if existing is not None and existing.is_open else BreakAction.IGNORE
    if existing is None:
        return BreakAction.OPEN
    if existing.is_open:
        return BreakAction.TOUCH
    # 已核销。核销时记下的是**当时**那个差额——差额没变说明还是同一件事,
    # 人已经认了;变了说明在已知缺口之上又发生了新的事,必须重新报。
    return BreakAction.IGNORE if existing.acknowledged_delta == delta else BreakAction.REOPEN


def should_notify(action: BreakAction) -> bool:
    """只有真正需要人**现在**看一眼的动作才发通知。

    `TOUCH` 明确不发——它正是每 30 秒重复一次的那条,是这整个模块存在的
    理由。`CLEAR` 也不发:差异自己没了是好事,不值得半夜把人叫醒;它在
    台账上留了记录,人下次看台账时会看到。
    """
    return action in (BreakAction.OPEN, BreakAction.REOPEN)
