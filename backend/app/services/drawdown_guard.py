"""回撤 / 日亏熔断的判定(纯函数)。

**这是现有安全阀里唯一一条"结果反馈型"的。** 另外四条
(`leverage_cap` / `margin_buffer` / `max_notional_per_tick` /
`min_rebalance_interval_minutes`)全是"单次 tick 的几何形状"约束,没有一条
读取"我到底在赚还是在亏";熔断此前只认基础设施故障(连接不健康、tick 抛
异常)。也就是说:只要代码不报错、交易所连得上,系统就会一直下单——哪怕
账户在过去六小时里从 10 万跌到 6 万,`auto_trade_runs` 每一行还都写着
`error=None`。

**纯函数,不碰数据库、不读时钟。** 取权益序列是调用方的事;这里只回答
"给定这串权益和这两个阈值,该不该停"。理由与内核 AD-1 一致:一个决定要不要
停止真实资金交易的判定,必须能被单独、彻底地测试。
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

DAILY_WINDOW = timedelta(hours=24)
"""日亏用的是**滚动 24 小时**,不是自然日。

自然日会制造一个每天午夜重置的漏洞:23:50 亏到阈值边缘、00:00 基线一换、
接着再亏一整天,两段加起来远超阈值却一次都没触发。滚动窗口没有这个缝。
"""


@dataclass(frozen=True)
class EquityPoint:
    """一次权益采样。只取判定用得上的两个字段,不依赖 ORM 行。"""

    ts: datetime
    equity: Decimal


@dataclass(frozen=True)
class GuardBreach:
    """一次熔断判定的结果。"""

    kind: str
    """`"drawdown"` 或 `"daily_loss"` —— 用于 Prometheus 标签与告警分类。"""

    reason: str
    """给人看的完整说明,直接写进 `kill_switch_reason` 与告警正文。"""

    observed: Decimal
    """实测跌幅(0.23 = 跌了 23%)。"""

    limit: Decimal


def evaluate(
    history: list[EquityPoint],
    *,
    current_equity: Decimal,
    now: datetime,
    max_drawdown_pct: Decimal | None,
    max_daily_loss_pct: Decimal | None,
    historical_peak: Decimal | None = None,
) -> GuardBreach | None:
    """两条阈值任一命中就返回,都没命中返回 None。

    **先查回撤再查日亏**,因为回撤衡量的是累计损失、量级通常更大,先报它
    更贴近"到底发生了什么"。两条都命中时只报回撤那条——熔断是二元的,
    报两条不会让系统停得更彻底,只会让告警更难读。

    `history` 允许为空(账户刚建、还没采过样):那时没有任何基线,**返回
    None 而不是熔断**。把"不知道"当成"出事了"会在每个新账户的第一次 tick
    就把它停掉。
    """
    if not history:
        return None

    if max_drawdown_pct is not None and max_drawdown_pct > 0:
        peak = max(p.equity for p in history)
        # `history` 只带最近一段采样(调用方不会把整个回看窗口都取回来),
        # 更早的高点由调用方用聚合查询给出——没有它,采样多了之后峰值会
        # 只剩最近这一段里的最高点,回撤被系统性低估。
        if historical_peak is not None:
            peak = max(peak, historical_peak)
        # 当前权益也算进峰值:两次采样之间账户可能创了新高又跌回来,
        # 只看历史采样会把那段涨幅算成回撤。
        peak = max(peak, current_equity)
        if peak > 0:
            drop = (peak - current_equity) / peak
            if drop >= max_drawdown_pct:
                return GuardBreach(
                    kind="drawdown",
                    reason=(
                        f"权益自历史高点 {peak:.2f} 回撤至 {current_equity:.2f}"
                        f"(跌幅 {drop:.2%}),达到设定的回撤上限 {max_drawdown_pct:.2%}"
                    ),
                    observed=drop,
                    limit=max_drawdown_pct,
                )

    if max_daily_loss_pct is not None and max_daily_loss_pct > 0:
        cutoff = now - DAILY_WINDOW
        # 窗口起点取"24 小时前那一刻最近的一次采样"。窗口内没有采样点时
        # (采样刚开始、或 worker 停过一段)退回用最早的一条,**不放弃判定**
        # ——放弃等于在系统刚恢复的那段最需要看住的时间里把闸门打开。
        in_window = [p for p in history if p.ts >= cutoff]
        baseline_point = in_window[0] if in_window else history[0]
        baseline = baseline_point.equity
        if baseline > 0:
            drop = (baseline - current_equity) / baseline
            if drop >= max_daily_loss_pct:
                return GuardBreach(
                    kind="daily_loss",
                    reason=(
                        f"权益在 {baseline_point.ts:%Y-%m-%d %H:%M} 以来"
                        f"由 {baseline:.2f} 跌至 {current_equity:.2f}"
                        f"(跌幅 {drop:.2%}),达到设定的日亏上限 {max_daily_loss_pct:.2%}"
                    ),
                    observed=drop,
                    limit=max_daily_loss_pct,
                )

    return None
