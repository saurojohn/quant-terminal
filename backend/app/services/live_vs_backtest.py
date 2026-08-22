"""把一个真实运行的账户和当初那份回测并排比较(纯函数)。

**这是量化系统里最该被回答、也最容易被含糊过去的问题:实盘/模拟盘跟回测
差多少?** 回测说年化 40%、最大回撤 12%,跑了三周的账户实际是什么样?没有
一个把两者摆在一起的地方,人只能凭印象说"感觉差不多"或者"好像不太行"。

`app/services/attribution.py` 的符号约定当初就是照着 `compute_report` 对齐的,
为的就是这一刻——两边各有一套定义的话,"实盘比回测差"永远说不清是策略退化
还是口径不同。

## 这里最要紧的一件事:采样频率必须先对齐

**回测曲线按 bar 采样(1h 就是每小时一个点),实盘权益是 cron 每 5 分钟采
一次。** 直接把两条曲线丢进同一套指标函数,算出来的夏普不可比——高频采样会
把更多噪声计入波动率,同一个策略用 5 分钟采样算出的夏普系统性地低于用 1 小时
采样算出的。年化那一步不能修正这件事,它只是把尺度拉齐,不改变估计对象。

**写错了照样跑得出一个很像样的数字**,而且总是让实盘看起来更差——那会让人
去改一个根本没坏的策略。所以这里先把实盘权益重采样到回测曲线的平均间隔,
再走同一套指标函数。

## 不做的事

- **不比较总收益。** 回测跑三年、账户跑三周,总收益放一起没有意义。年化、
  夏普、最大回撤是按周期归一化的,可比;总收益不是。
- **不在样本太少时给数字。** 十几个点算出来的夏普是噪声,而它长得和一个
  真结论一模一样。样本不够就说样本不够。
- **不把很短的一段外推到一年。** 点数够、跨度仍可能极短:实测过一次,200 个
  采样点、跨度 8.3 天,算出来是"年化 3938%、夏普 107"。数学上没错,意义为零,
  而且长得像一条极好的消息。跨度不够时这两项留空,最大回撤照给——它是对
  观测窗口的陈述,不是向一年的外推。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

import numpy as np

from app.backtest.metrics import EquityPoint, max_drawdown, periods_per_year, simple_returns

MIN_SPAN_DAYS = 14.0
"""跨度短于这么多天时,不给年化收益和夏普——**但仍然给最大回撤**。

这条和 `MIN_POINTS` 防的不是同一件事。点数够了跨度仍可能极短:实测过一次,
200 个采样点、跨度 8.3 天,算出来是"年化 3938%、夏普 107",而它旁边就摆着
回测的"年化 -58%、夏普 -1.44"。数学上没错——把 8 天的走势复利到一年就是这个
量级——但它没有任何意义,而且长得像一条极好的消息。

**分界线是"对观测窗口的陈述"还是"向一年的外推"。** 最大回撤是前者:这段
时间里确实最多回撤了这么多,跨度再短这句话也成立。年化和夏普是后者,跨度
不够时它们主要反映的是运气,再多一天数据就会大幅变样。

14 天是个约定,不是标定出来的;但"8 天不够外推到一年"是确定的。
"""

MIN_POINTS = 30
"""重采样之后至少要有这么多个点才给出指标。

**十几个点算出来的夏普是噪声,而它长得和一个真结论一模一样。** 30 是个约定,
不是标定出来的;但"十几个点不够"是确定的,而在样本不足时沉默比给出一个有
依据模样的数字诚实。
"""


@dataclass(frozen=True)
class _Point:
    ts: datetime
    equity: Decimal


@dataclass(frozen=True)
class CurveMetrics:
    """一条权益曲线的可比指标。"""

    points: int
    span_days: float
    sample_interval_seconds: float

    annualized_return: Decimal | None
    sharpe: Decimal | None
    max_drawdown: Decimal | None
    """正数表示回撤幅度(0.2 = 回撤 20%)。"""


@dataclass(frozen=True)
class Comparison:
    backtest: CurveMetrics | None
    live: CurveMetrics | None
    resampled_to_seconds: float | None
    """实盘曲线被重采样到的间隔(取自回测曲线的平均间隔)。"""

    note: str | None
    """样本不足之类的说明。为 None 表示两边都算得出。"""


def _interval_seconds(curve: Sequence[EquityPoint]) -> float:
    if len(curve) < 2:
        return 0.0
    span = (curve[-1].ts - curve[0].ts).total_seconds()
    return span / (len(curve) - 1) if span > 0 else 0.0


def resample(curve: Sequence[EquityPoint], interval_seconds: float) -> list[_Point]:
    """把权益曲线重采样到指定间隔:每个格点取**该时刻或之前最近的一次采样**。

    取"之前最近的一次"而不是插值:权益不是连续量,两次采样之间账户可能什么
    都没发生,插值会凭空造出一条比真实情况平滑的曲线,而平滑正好会让夏普
    虚高——那是这个模块最该避免的方向。

    间隔非正、或曲线本身比一个格点还短时原样返回,不假装重采样过。
    """
    if interval_seconds <= 0 or len(curve) < 2:
        return [_Point(p.ts, p.equity) for p in curve]

    step = timedelta(seconds=interval_seconds)
    start, end = curve[0].ts, curve[-1].ts
    out: list[_Point] = []
    index = 0
    grid = start
    while grid <= end:
        while index + 1 < len(curve) and curve[index + 1].ts <= grid:
            index += 1
        out.append(_Point(grid, curve[index].equity))
        grid += step
    return out


def _metrics(curve: Sequence[_Point]) -> CurveMetrics | None:
    if len(curve) < MIN_POINTS:
        return None
    ppy = periods_per_year(curve)
    returns = simple_returns(curve)
    initial, final = curve[0].equity, curve[-1].equity
    span_days = (curve[-1].ts - curve[0].ts).total_seconds() / 86400
    # 跨度太短时向一年外推没有意义,但"这段时间里最多回撤了多少"仍然成立。
    long_enough = span_days >= MIN_SPAN_DAYS

    annualized: Decimal | None = None
    if long_enough and ppy > 0 and initial > 0 and final > 0:
        years = Decimal(len(curve) - 1) / ppy
        if years > 0:
            annualized = Decimal(str(float(final / initial) ** (1 / float(years)) - 1))

    sharpe: Decimal | None = None
    if long_enough and len(returns) >= 2 and ppy > 0:
        deviation = float(np.std(returns, ddof=1))
        if deviation > 0:
            sharpe = Decimal(str(float(np.mean(returns)) / deviation * float(ppy) ** 0.5))

    return CurveMetrics(
        points=len(curve),
        span_days=span_days,
        sample_interval_seconds=_interval_seconds(curve),
        annualized_return=annualized,
        sharpe=sharpe,
        max_drawdown=max_drawdown(curve).max_drawdown,
    )


def compare(
    backtest_curve: Sequence[EquityPoint], live_curve: Sequence[EquityPoint]
) -> Comparison:
    """两条曲线的可比指标。

    实盘曲线先重采样到回测曲线的平均间隔——见模块文档字符串:不对齐采样
    频率的话,算出来的夏普系统性地让实盘显得更差,而那会让人去改一个根本
    没坏的策略。
    """
    interval = _interval_seconds(backtest_curve)
    backtest = _metrics([_Point(p.ts, p.equity) for p in backtest_curve])
    live = _metrics(resample(live_curve, interval))

    note = None
    if backtest is None and live is None:
        note = f"两边的样本都少于 {MIN_POINTS} 个点,算不出可信的指标。"
    elif live is None:
        note = (
            f"账户的权益采样重采样到回测的 bar 间隔之后不足 {MIN_POINTS} 个点"
            "——再跑一段时间才谈得上比较。"
        )
    elif backtest is None:
        note = f"回测曲线少于 {MIN_POINTS} 个点,这份回测本身就太短了。"
    else:
        # 一边点数够、跨度却不够时,年化和夏普会是空的。不解释一句的话,
        # 界面上就是两个没有来由的"—"。
        short = [
            name
            for name, metrics in (("回测", backtest), ("账户", live))
            if metrics.annualized_return is None and metrics.span_days < MIN_SPAN_DAYS
        ]
        if short:
            note = (
                f"{'、'.join(short)}的样本跨度不足 {MIN_SPAN_DAYS:.0f} 天,"
                "年化与夏普留空——把这么短的一段复利到一年得到的数字没有意义。"
                "最大回撤照常给出:它是对这段观测窗口的陈述,不是向一年的外推。"
            )

    return Comparison(
        backtest=backtest,
        live=live,
        resampled_to_seconds=interval if interval > 0 else None,
        note=note,
    )
