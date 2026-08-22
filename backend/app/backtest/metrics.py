"""绩效指标与盈亏归因(Task 20,DESIGN.md §7)。

**归因恒等式是本模块的核心:**

    钱包变动 = 价格盈亏 − 手续费 − 资金费成本 − 强平损失

四项互不重叠。任何超出**累加舍入量级**的残差都意味着有一条改动钱包的路径
没被记录——而"有一笔钱不知道从哪来/到哪去"的回测报告,数字再漂亮也不能用。

**⚠️ 关于"为什么不是逐位相等"——本模块最初就是那么断言的,而那是错的。**

`Decimal` 的默认上下文是 **28 位有效数字**,每一次加法都会按这个精度舍入。
引擎的钱包从期初余额(如 5000)开始累加,归因的分项从 0 开始累加——**同一串
数、同样的顺序,只因中间结果的量级不同,末位舍入就不同**:

    从 5000 累加 400 项再减 5000 : -61.536202877126101924285711
    从 0     累加同样 400 项      : -61.53620287712610192428571433
    差                            : 3.33E-24

实测在一次 300 根 bar 的随机回测上,残差是 **−1.2E-24**。这不是 bug,是有限
精度累加的固有性质;而且持仓均价那一步是除法(`总成本 / 数量`),结果本就
可能是无限小数,**精确相等在原理上就做不到**。

所以判据改成"残差必须小到只能由末位舍入解释"。容差按量级缩放且极紧
(相对 1e-18),任何真实的漏记路径都会大出十几个数量级——`test_metrics.py`
里有一条注入 9999 差额的用例守着这个区分能力。

四项的边界(容易重叠,所以写清楚):

* **价格盈亏** —— 只含**策略主动成交**与**下架平仓**的已实现盈亏
* **手续费** —— 同上两类成交的手续费
* **资金费成本** —— `−Σ payment.amount`(amount 正=收到,所以成本取负号)
* **强平损失** —— `Σ(−强平已实现盈亏 + 强平手续费)`,即强平那一笔的净损失

强平的盈亏与手续费**不进前两项**,否则会被重复计算。这样拆分的好处是报告能
直接回答"亏损里有多少是被强制平仓造成的"——那与"策略判断失误"是完全不同
的两种失败。
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Protocol

import numpy as np

from app.backtest.engine import BacktestResult, EquitySnapshot, Fill
from app.domain.enums import MarginMode

#: 一年多少秒。用于把任意 bar 周期换算成年化倍数,避免各处硬编码
#: "一年 252 个交易日"之类的股票市场假设——加密市场 7×24 不休市。
SECONDS_PER_YEAR = Decimal(365 * 24 * 3600)


class AttributionMismatchError(AssertionError):
    """归因分解与实际钱包变动的差额超出了累加舍入能解释的范围。

    这是**引擎的 bug**:有一条改动钱包的路径没被记录。明确报错而不是把它
    折算成一个"可接受的误差"——真实的漏记会随回测时长累积,等到大得看得见
    的时候已经无从追查是哪一笔。
    """


#: 归因残差的相对容差。只用来吸收 `Decimal` 28 位有效数字的累加舍入
#: (实测量级 1e-24),**不是**给真实误差留的余量:任何漏记路径的残差都会
#: 比这大十几个数量级。
RECONCILIATION_TOLERANCE = Decimal("1e-18")


@dataclass(frozen=True)
class Attribution:
    """盈亏归因分解。四项互不重叠,和恰好等于钱包变动。"""

    price_pnl: Decimal
    fees: Decimal
    funding_cost: Decimal
    liquidation_loss: Decimal
    wallet_change: Decimal

    @property
    def total(self) -> Decimal:
        return self.price_pnl - self.fees - self.funding_cost - self.liquidation_loss

    @property
    def residual(self) -> Decimal:
        """分解与实际之差。数学上为 0,实际只到 `Decimal` 累加舍入的量级。"""
        return self.total - self.wallet_change

    @property
    def tolerance(self) -> Decimal:
        """按本次回测的量级缩放出的可接受残差。"""
        magnitude = max(
            abs(self.wallet_change), abs(self.price_pnl), abs(self.fees), Decimal(1)
        )
        return magnitude * RECONCILIATION_TOLERANCE

    @property
    def reconciled(self) -> bool:
        return abs(self.residual) <= self.tolerance


def attribute(result: BacktestResult) -> Attribution:
    """把钱包变动拆成四个互不重叠的来源,并**验证恒等式**。

    ⚠️ 逐仓模式下强平会把独立保证金划回钱包,那是一笔**转账**而非盈亏,
    本分解不覆盖。当前回测引擎只走全仓,遇到逐仓明确报错而不是给一个
    对不上的分解。
    """
    if result.account.margin_mode is not MarginMode.CROSS:
        raise NotImplementedError(
            "归因分解目前只支持全仓;逐仓的独立保证金划转不是盈亏,需要单独建模"
        )

    strategy_fills: list[Fill] = [*result.fills, *result.delisted_closures]
    price_pnl = sum((f.realized_pnl for f in strategy_fills), Decimal(0))
    fees = sum((f.fee for f in strategy_fills), Decimal(0))
    # amount 正=收到,所以"成本"取负号。资金费可以是负成本(净收入)。
    funding_cost = -sum((p.amount for p in result.funding_payments), Decimal(0))
    liquidation_loss = sum(
        (-e.realized_pnl + e.fee for e in result.liquidations), Decimal(0)
    )

    attribution = Attribution(
        price_pnl=price_pnl,
        fees=fees,
        funding_cost=funding_cost,
        liquidation_loss=liquidation_loss,
        wallet_change=result.account.wallet_balance - result.initial_equity,
    )
    if not attribution.reconciled:
        raise AttributionMismatchError(
            f"归因分解残差 {attribution.residual} 超出容差 {attribution.tolerance} —— "
            f"有一条改动钱包的路径未被记录。"
            f"分解 {attribution.total} vs 实际 {attribution.wallet_change}"
        )
    return attribution


# ----------------------------------------------------------------------
# 基础指标
# ----------------------------------------------------------------------


class EquityPoint(Protocol):
    """只需要 `ts` 和 `equity` 的权益采样点。

    下面三个函数(年化倍数 / 逐期收益 / 最大回撤)读的只有这两个字段。绑死
    `EquitySnapshot` 会让实盘的权益采样行没法复用它们——而"实盘和回测用同一套
    指标函数"正是这些指标能并排比较的前提;各写一份的话,两边一旦有一点差异,
    比较结果就是在骗人。
    """

    @property
    def ts(self) -> datetime: ...

    @property
    def equity(self) -> Decimal: ...


def periods_per_year(curve: Sequence[EquityPoint]) -> Decimal:
    """由曲线本身的采样间隔推出年化倍数。

    **不接受一个写死的"一年 252 天"**:加密市场 7×24 不休市,而且本系统
    支持任意 bar 周期(1m 到 1d)。从数据自己的时间戳推,才不会在换周期时
    悄悄算错年化。
    """
    if len(curve) < 2:
        return Decimal(0)
    span: timedelta = curve[-1].ts - curve[0].ts
    if span.total_seconds() <= 0:
        return Decimal(0)
    average_interval = Decimal(str(span.total_seconds())) / Decimal(len(curve) - 1)
    if average_interval <= 0:
        return Decimal(0)
    return SECONDS_PER_YEAR / average_interval


def simple_returns(curve: Sequence[EquityPoint]) -> np.ndarray:
    """逐期简单收益率。权益非正的区段收益记为 0——**账户已经爆了**,
    再算"收益率"没有意义,而且负权益会让比值符号翻转,污染整条曲线。"""
    values = np.array([float(s.equity) for s in curve], dtype=np.float64)
    if len(values) < 2:
        return np.empty(0, dtype=np.float64)
    previous = values[:-1]
    with np.errstate(divide="ignore", invalid="ignore"):
        result = np.where(previous > 0, (values[1:] - previous) / previous, 0.0)
    return np.asarray(result, dtype=np.float64)


@dataclass(frozen=True)
class Drawdown:
    max_drawdown: Decimal
    """最大回撤,**正数**表示回撤幅度(0.2 = 回撤 20%)。"""

    peak_index: int
    trough_index: int
    duration: timedelta
    """从峰值到**恢复**(或回测结束)的时长。

    注意不是"峰到谷"而是"峰到恢复"——投资者真正承受的是整段水下时间,
    只报峰到谷会系统性低估痛苦程度。未恢复时算到回测结束。
    """


def max_drawdown(curve: Sequence[EquityPoint]) -> Drawdown:
    if len(curve) < 2:
        return Drawdown(Decimal(0), 0, 0, timedelta(0))

    peak = curve[0].equity
    peak_index = 0
    worst = Decimal(0)
    worst_peak = worst_trough = 0

    for i, snapshot in enumerate(curve):
        if snapshot.equity > peak:
            peak, peak_index = snapshot.equity, i
        if peak > 0:
            drop = (peak - snapshot.equity) / peak
            if drop > worst:
                worst, worst_peak, worst_trough = drop, peak_index, i

    # 水下时长:从峰值到权益重新超过该峰值;没恢复就算到末尾。
    recovery = len(curve) - 1
    peak_equity = curve[worst_peak].equity
    for i in range(worst_trough, len(curve)):
        if curve[i].equity >= peak_equity:
            recovery = i
            break
    duration = curve[recovery].ts - curve[worst_peak].ts

    return Drawdown(worst, worst_peak, worst_trough, duration)


@dataclass(frozen=True)
class PerformanceReport:
    # --- 基础 ---
    initial_equity: Decimal
    final_equity: Decimal
    total_return: Decimal
    annualized_return: Decimal
    sharpe: Decimal | None
    sortino: Decimal | None
    drawdown: Drawdown
    calmar: Decimal | None
    win_rate: Decimal | None
    profit_factor: Decimal | None
    turnover: Decimal

    # --- 期货特有(DESIGN.md §7 要求单独列出)---
    funding_paid: Decimal
    funding_received: Decimal
    total_fees: Decimal
    liquidation_count: int
    liquidation_loss: Decimal
    max_margin_usage: Decimal
    leverage_series: list[tuple[str, int, int]] = field(default_factory=list)
    """杠杆使用时序,压缩成 `(标的, 杠杆, 持续快照数)` 的游程。

    AD-5 要求"必须能看出收益是靠 alpha 还是靠加杠杆"。逐点存杠杆在长回测里
    是几十万条冗余记录,而杠杆通常整段整段不变,所以按**游程编码**存——
    信息一点不少,但报告里能一眼看出"什么时候加的杠杆、加了多久"。
    """

    # --- 元信息 ---
    attribution: Attribution | None = None
    sample_size: int = 0
    """权益曲线的采样点数。**夏普等统计量在小样本下不可靠**,报告必须带上它,
    让读者能自己判断这些数字值不值得信(DESIGN.md 对因子 IC 也是同样的要求)。"""

    degradations: list[str] = field(default_factory=list)


def _run_length_encode(curve: Sequence[EquitySnapshot]) -> list[tuple[str, int, int]]:
    runs: list[tuple[str, int, int]] = []
    active: dict[str, tuple[int, int]] = {}  # symbol -> (leverage, run length)

    for snapshot in curve:
        for symbol, leverage in snapshot.leverage.items():
            previous = active.get(symbol)
            if previous is not None and previous[0] == leverage:
                active[symbol] = (leverage, previous[1] + 1)
            else:
                if previous is not None:
                    runs.append((symbol, previous[0], previous[1]))
                active[symbol] = (leverage, 1)
        for symbol in list(active):
            if symbol not in snapshot.leverage:
                leverage, length = active.pop(symbol)
                runs.append((symbol, leverage, length))

    runs.extend((s, lev, length) for s, (lev, length) in active.items())
    return runs


def compute_report(
    result: BacktestResult, *, risk_free_rate: Decimal = Decimal(0)
) -> PerformanceReport:
    """把一次回测的原始记录汇总成完整报告。

    `risk_free_rate` 默认 0:加密永续没有一个公认的无风险利率,而随手塞一个
    国债利率会让夏普悄悄偏移。默认 0 至少是一个**明确且中性**的选择。
    """
    curve = result.equity_curve
    initial = result.initial_equity
    final = curve[-1].equity if curve else initial

    total_return = (final - initial) / initial if initial > 0 else Decimal(0)
    ppy = periods_per_year(curve)
    returns = simple_returns(curve)

    annualized = Decimal(0)
    if ppy > 0 and len(curve) >= 2 and initial > 0 and final > 0:
        years = Decimal(len(curve) - 1) / ppy
        if years > 0:
            annualized = Decimal(str(float(final / initial) ** (1 / float(years)) - 1))

    sharpe = sortino = None
    if len(returns) >= 2 and ppy > 0:
        excess = returns - float(risk_free_rate) / float(ppy)
        scale = float(ppy) ** 0.5
        deviation = float(np.std(excess, ddof=1))
        if deviation > 0:
            sharpe = Decimal(str(float(np.mean(excess)) / deviation * scale))
        # 下行标准差 = sqrt( (1/N) · Σ min(rᵢ − MAR, 0)² )  —— Sortino & Price (1994)。
        #
        # 两个细节都容易写错,且**写错了照样跑得出一个像样的数**:
        #
        # 1. 平方项是相对 **MAR(这里 excess 已减过无风险利率,故 MAR=0)** 取的,
        #    不是相对"负收益自己的均值"。第一版写的是 `np.std(下行, ddof=1)`,
        #    那度量的是**亏损之间的离散程度**而不是亏损的大小:一个每期稳定亏
        #    5% 的策略,负收益全都相等 → std=0 → 下行风险为零、Sortino 无法计算。
        #    这显然荒谬,`test_metrics.py` 里用这个反例钉住了。
        # 2. 分母是**总期数 N**,不是负收益的个数。除以负收益个数会让"很少亏但
        #    亏得狠"和"经常亏"得到同样的下行风险,抹掉了亏损频率这一维信息。
        shortfall = np.minimum(excess, 0.0)
        downside_deviation = float(np.sqrt(np.mean(shortfall**2)))
        if downside_deviation > 0:
            sortino = Decimal(str(float(np.mean(excess)) / downside_deviation * scale))

    dd = max_drawdown(curve)
    calmar = annualized / dd.max_drawdown if dd.max_drawdown > 0 else None

    closing = [f for f in [*result.fills, *result.delisted_closures] if f.realized_pnl != 0]
    wins = [f for f in closing if f.realized_pnl > 0]
    losses = [f for f in closing if f.realized_pnl < 0]
    win_rate = Decimal(len(wins)) / Decimal(len(closing)) if closing else None
    gross_profit = sum((f.realized_pnl for f in wins), Decimal(0))
    gross_loss = -sum((f.realized_pnl for f in losses), Decimal(0))
    profit_factor = gross_profit / gross_loss if gross_loss > 0 else None

    traded_notional = sum(
        (abs(f.qty) * f.price for f in [*result.fills, *result.delisted_closures]),
        Decimal(0),
    )
    average_equity = (
        sum((s.equity for s in curve), Decimal(0)) / Decimal(len(curve)) if curve else initial
    )
    turnover = traded_notional / average_equity if average_equity > 0 else Decimal(0)

    payments = result.funding_payments
    funding_paid = -sum((p.amount for p in payments if p.amount < 0), Decimal(0))
    funding_received = sum((p.amount for p in payments if p.amount > 0), Decimal(0))

    return PerformanceReport(
        initial_equity=initial,
        final_equity=final,
        total_return=total_return,
        annualized_return=annualized,
        sharpe=sharpe,
        sortino=sortino,
        drawdown=dd,
        calmar=calmar,
        win_rate=win_rate,
        profit_factor=profit_factor,
        turnover=turnover,
        funding_paid=funding_paid,
        funding_received=funding_received,
        total_fees=sum(
            (f.fee for f in [*result.fills, *result.delisted_closures]), Decimal(0)
        )
        + sum((e.fee for e in result.liquidations), Decimal(0)),
        liquidation_count=len(result.liquidations),
        liquidation_loss=sum(
            (-e.realized_pnl + e.fee for e in result.liquidations), Decimal(0)
        ),
        max_margin_usage=max((s.margin_usage for s in curve), default=Decimal(0)),
        leverage_series=_run_length_encode(curve),
        attribution=attribute(result),
        sample_size=len(curve),
        degradations=list(result.degradations),
    )


def render(report: PerformanceReport) -> str:
    """人类可读的报告。**降级标注与样本量放在显眼处**,不藏在末尾脚注里。"""
    lines = [
        "══ 回测绩效报告 ══",
        f"期初权益 {report.initial_equity:>16,.2f}",
        f"期末权益 {report.final_equity:>16,.2f}",
        (
            f"总收益   {report.total_return * 100:>15,.2f}%   "
            f"年化 {report.annualized_return * 100:,.2f}%"
        ),
        "",
        "── 风险调整 ──",
        f"夏普     {_fmt(report.sharpe)}      索提诺 {_fmt(report.sortino)}",
        (
            f"最大回撤 {report.drawdown.max_drawdown * 100:>15,.2f}%   "
            f"水下时长 {report.drawdown.duration}"
        ),
        f"Calmar   {_fmt(report.calmar)}",
        f"(样本 {report.sample_size:,} 个采样点 —— 样本过小时上述统计量不可靠)",
        "",
        "── 交易 ──",
        f"胜率     {_fmt_pct(report.win_rate)}      盈亏比 {_fmt(report.profit_factor)}",
        f"换手率   {report.turnover:>15,.2f}x",
        "",
        "── 期货特有 ──",
        f"资金费支出 {report.funding_paid:>14,.2f}   收入 {report.funding_received:,.2f}",
        f"手续费合计 {report.total_fees:>14,.2f}",
        f"强平 {report.liquidation_count} 次,损失 {report.liquidation_loss:,.2f}",
        f"最大保证金占用率 {report.max_margin_usage * 100:,.2f}%",
    ]

    if report.leverage_series:
        lines += ["", "── 杠杆使用时序(游程)──"]
        lines += [
            f"  {symbol:20} {leverage:>3}x × {length} 个采样点"
            for symbol, leverage, length in report.leverage_series[:10]
        ]
        if len(report.leverage_series) > 10:
            lines.append(f"  …… 另有 {len(report.leverage_series) - 10} 段")

    if report.attribution is not None:
        a = report.attribution
        lines += [
            "",
            "── 盈亏归因 ──",
            f"  价格盈亏   {a.price_pnl:>16,.4f}",
            f"− 手续费     {a.fees:>16,.4f}",
            f"− 资金费成本 {a.funding_cost:>16,.4f}",
            f"− 强平损失   {a.liquidation_loss:>16,.4f}",
            f"= 钱包变动   {a.wallet_change:>16,.4f}   (残差 {a.residual:.2E},容差 {a.tolerance:.2E})",
        ]

    if report.degradations:
        lines += [
            "",
            (
                f"⚠️ 数据降级与执行妥协 {len(report.degradations)} 处 —— "
                "以下情形下的成交与真实市场存在系统性差异:"
            ),
        ]
        lines += [f"  • {note}" for note in report.degradations[:5]]
        if len(report.degradations) > 5:
            lines.append(f"  …… 另有 {len(report.degradations) - 5} 处")

    return "\n".join(lines)


def _fmt(value: Decimal | None) -> str:
    return "     —(样本不足)" if value is None else f"{value:>15,.4f}"


def _fmt_pct(value: Decimal | None) -> str:
    return "     —(无平仓交易)" if value is None else f"{value * 100:>14,.2f}%"
