"""数据质量校验层(Task 7)。

**数据可信度是整个系统的地基。** 撮合内核再正确、回测引擎再严谨,喂进去的
数据是错的,结论也是错的——而且这类错误极难事后察觉:回测曲线照样画得出来,
只是它描述的是一个不存在的市场。

四类检查,按"确定性"从高到低排列——这个顺序很重要,它决定了报告怎么呈现:

1. **OHLC 逻辑违规**(确定是错的)。`low > high` 之类违反定义的情形,
   没有任何市场解释,一定是数据错误。
2. **缺口**(确定缺了,但未必是错误)。交易所停机、合约暂停都会产生
   合法的缺口,所以报告缺口是为了**触发补齐并让人判断**,不是判定为错误。
3. **跨交易所价差**(可疑)。同一标的在两家的价格不该差太多。超阈值时
   至少有一家的数据有问题——但不知道是哪家,需要人来看。
4. **统计异常**(仅供审阅)。滚动标准差之外的极端值。加密市场本就波动剧烈,
   **这一类必然有误报**,它的作用是把候选项排到人眼前,而不是下判断。

第 4 类刻意不叫"异常检测"而叫"待审阅项"——把统计离群值当成错误来处理,
会在真实的暴涨暴跌行情上误删有效数据,那比漏检更糟。
"""

import itertools
import statistics
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum

from app.domain.market_data import Kline
from app.exchanges.retention import INTERVAL_SECONDS


class Severity(str, Enum):
    """问题的确定性等级,决定报告里的呈现方式与是否阻断。"""

    ERROR = "error"
    """确定是数据错误(违反定义),必须处理。"""

    WARNING = "warning"
    """可疑,需要人工判断。"""

    INFO = "info"
    """事实陈述(如"存在缺口"),未必是问题。"""


@dataclass(frozen=True)
class Finding:
    severity: Severity
    category: str
    message: str
    at: datetime | None = None


@dataclass(frozen=True)
class Gap:
    """时间序列中的缺口。

    只统计**两根已有 K 线之间**的缺失。序列开头/结尾之外的空白不算缺口,
    那是数据范围边界(合约尚未上市、或尚未收盘),不是丢失。
    """

    start: datetime
    """缺失区间的第一根应有 K 线的时间。"""

    end: datetime
    """缺失区间的最后一根应有 K 线的时间。"""

    missing_bars: int

    @property
    def duration(self) -> timedelta:
        return self.end - self.start


def detect_gaps(klines: Sequence[Kline], interval: str) -> list[Gap]:
    """检测 K 线序列中的时间缺口。

    要求输入按时间升序(仓储的读取方法保证了这一点)。
    """
    step_seconds = INTERVAL_SECONDS.get(interval)
    if step_seconds is None or len(klines) < 2:
        return []

    step = timedelta(seconds=step_seconds)
    gaps: list[Gap] = []
    for previous, current in itertools.pairwise(klines):
        delta = current.open_time - previous.open_time
        if delta <= step:
            continue
        missing = int(delta / step) - 1
        gaps.append(
            Gap(
                start=previous.open_time + step,
                end=current.open_time - step,
                missing_bars=missing,
            )
        )
    return gaps


def validate_ohlc(klines: Sequence[Kline]) -> list[Finding]:
    """校验 OHLC 的定义性约束。

    这些不是统计判断而是**定义**:最高价必须不低于开/收/最低,最低价必须
    不高于开/收。违反了就一定是错误数据,没有市场解释的余地。
    """
    findings: list[Finding] = []
    for kline in klines:
        problems: list[str] = []
        if kline.high < kline.low:
            problems.append(f"high({kline.high}) < low({kline.low})")
        if kline.high < kline.open:
            problems.append(f"high({kline.high}) < open({kline.open})")
        if kline.high < kline.close:
            problems.append(f"high({kline.high}) < close({kline.close})")
        if kline.low > kline.open:
            problems.append(f"low({kline.low}) > open({kline.open})")
        if kline.low > kline.close:
            problems.append(f"low({kline.low}) > close({kline.close})")
        if min(kline.open, kline.high, kline.low, kline.close) <= 0:
            problems.append("存在非正价格")
        if kline.volume is not None and kline.volume < 0:
            problems.append(f"成交量为负({kline.volume})")

        findings.extend(
            Finding(
                severity=Severity.ERROR,
                category="ohlc",
                message=problem,
                at=kline.open_time,
            )
            for problem in problems
        )
    return findings


def detect_duplicate_timestamps(klines: Sequence[Kline]) -> list[Finding]:
    """检测重复时间戳。

    数据库主键本应杜绝这种情况,所以真出现了说明写入路径出了问题——
    这是一条"本不该触发"的检查,正因如此更值得保留:它守的是不变量本身。
    """
    seen: set[datetime] = set()
    findings: list[Finding] = []
    for kline in klines:
        if kline.open_time in seen:
            findings.append(
                Finding(
                    severity=Severity.ERROR,
                    category="duplicate",
                    message="时间戳重复——数据库主键本应杜绝,写入路径可能有问题",
                    at=kline.open_time,
                )
            )
        seen.add(kline.open_time)
    return findings


def find_price_outliers(
    klines: Sequence[Kline], window: int = 50, threshold: float = 10.0
) -> list[Finding]:
    """标记收益率显著偏离滚动波动的 K 线,**供人工审阅**。

    刻意用很高的默认阈值(10 倍标准差):加密市场单根 1h 涨跌 20% 是常事,
    低阈值会淹没在真实行情里。即便如此,**这一类必然存在误报**——它的职责
    是把候选项排到人眼前,不是下判断,所以严重级别是 WARNING 而非 ERROR。

    Args:
        window: 滚动窗口的 K 线根数。
        threshold: 超过多少倍标准差算候选。
    """
    if len(klines) <= window:
        return []

    returns = [
        float((current.close - previous.close) / previous.close)
        for previous, current in itertools.pairwise(klines)
        if previous.close > 0
    ]
    if len(returns) <= window:
        return []

    findings: list[Finding] = []
    for index in range(window, len(returns)):
        recent = returns[index - window : index]
        deviation = statistics.pstdev(recent)
        if deviation == 0:
            continue
        z_score = abs(returns[index] - statistics.fmean(recent)) / deviation
        if z_score > threshold:
            findings.append(
                Finding(
                    severity=Severity.WARNING,
                    category="outlier",
                    message=(
                        f"收益率 {returns[index]:+.2%} 偏离滚动波动 {z_score:.1f}σ"
                        "(高波动行情下可能是真实的,需人工判断)"
                    ),
                    at=klines[index + 1].open_time,
                )
            )
    return findings


@dataclass(frozen=True)
class PriceDivergence:
    """同一时刻、同一标的在两家交易所的价格分歧。"""

    at: datetime
    left_price: Decimal
    right_price: Decimal
    relative_difference: Decimal


@dataclass(frozen=True)
class ComparisonStats:
    """跨交易所比对的统计量。

    **`max_observed` 与 `divergences` 是两回事**,分开是刻意的:
    最初把"最大价差"实现成"超阈项的最大值",于是没有超阈项时报告显示
    0.0000% —— 读起来像"两家完全一致",实际含义只是"没有超过阈值"。
    那会给出虚假信心,还会掩盖真正的信号:若典型价差从 0.001% 漂移到 0.5%
    (仍未超阈),这才是最该被看见的变化。
    """

    compared: int
    max_observed: Decimal
    """全部可比时点上的最大相对价差,与阈值无关。"""

    median_observed: Decimal
    """中位数。比最大值更能反映常态——单个极端点可能只是某家的瞬时插针。"""


def compare_across_exchanges(
    left: Sequence[Kline],
    right: Sequence[Kline],
    threshold: Decimal = Decimal("0.01"),
) -> tuple[list[PriceDivergence], ComparisonStats]:
    """按时间戳对齐两家交易所的收盘价,统计价差并找出超阈时点。

    **这是验证主交易所数据的主要手段**(DESIGN.md AD-2):Gate.io 的数据
    没有第二个独立来源可比,但同一标的在 Binance 上的价格提供了一个外部锚点。
    真实的跨所价差通常远小于 1%,超过阈值说明**至少有一家**的数据有问题——
    但不知道是哪家,需要人来判断。

    Returns:
        (超阈值的分歧列表, 比对统计量)。统计量里的比对点数用于区分
        "没有分歧"与"根本没有可比时点"——后者是覆盖不足,不是数据健康。
    """
    right_by_time = {k.open_time: k for k in right}
    divergences: list[PriceDivergence] = []
    observed: list[Decimal] = []

    for kline in left:
        counterpart = right_by_time.get(kline.open_time)
        if counterpart is None or kline.close <= 0:
            continue
        difference = abs(kline.close - counterpart.close) / kline.close
        observed.append(difference)
        if difference > threshold:
            divergences.append(
                PriceDivergence(
                    at=kline.open_time,
                    left_price=kline.close,
                    right_price=counterpart.close,
                    relative_difference=difference,
                )
            )

    stats = ComparisonStats(
        compared=len(observed),
        max_observed=max(observed, default=Decimal(0)),
        median_observed=(
            sorted(observed)[len(observed) // 2] if observed else Decimal(0)
        ),
    )
    return divergences, stats


def resolve_outliers_against(
    outliers: Sequence[Finding],
    klines: Sequence[Kline],
    reference: Sequence[Kline],
    *, tolerance: float = 0.005,
) -> tuple[list[Finding], list[Finding]]:
    """用另一家交易所把"待审阅"的离群点判成**真实行情**还是**数据错误**。

    **这一步此前是空缺的,而做它所需要的数据早就在手上了。** 交叉验证和离群
    检测是同一条命令里的两件事,却互不说话:报告一边写着"跨所价差中位
    0.006%",一边写着"待审阅 14 条"。而这两句放在一起就能得出结论——同一
    根 bar 在另一家也这么走,那就是行情;只有这一家这么走,那才是数据错误。

    **一个报告如果对自己能判定的事说"请人工判断",人就会开始不看它。**
    实测:BTC/ETH 一共 14 条离群候选,拿 binance 逐条对照,**14 条全部**在
    两家一致(最大差 0.08 个百分点),其中 5 个时刻在 BTC 和 ETH 上同时出现
    ——是全市场级别的行情。零条数据错误。

    Args:
        tolerance: 两家的这根收益率相差多少以内算"一致"。默认 0.5 个百分点。

    Returns:
        (已确认为真实行情的, 仍然存疑的)。存疑包含两种:另一家在那个时刻
        没有数据(无从判断),以及两家确实不一致(**这才是真正的候选错误**)。
    """
    by_time = {k.open_time: k for k in klines}
    prev_by_time: dict[datetime, Kline] = {
        cur.open_time: prev for prev, cur in itertools.pairwise(klines)
    }
    ref_by_time = {k.open_time: k for k in reference}
    ref_prev: dict[datetime, Kline] = {
        cur.open_time: prev for prev, cur in itertools.pairwise(reference)
    }

    confirmed: list[Finding] = []
    unresolved: list[Finding] = []
    for finding in outliers:
        at = finding.at
        if at is None:
            unresolved.append(finding)
            continue
        here, here_prev = by_time.get(at), prev_by_time.get(at)
        there, there_prev = ref_by_time.get(at), ref_prev.get(at)
        if (
            here is None or here_prev is None or here_prev.close <= 0
            or there is None or there_prev is None or there_prev.close <= 0
        ):
            unresolved.append(finding)
            continue
        here_return = float((here.close - here_prev.close) / here_prev.close)
        there_return = float((there.close - there_prev.close) / there_prev.close)
        if abs(here_return - there_return) <= tolerance:
            confirmed.append(finding)
        else:
            unresolved.append(finding)
    return confirmed, unresolved


@dataclass
class SeriesQuality:
    """单个合约 × 单个周期的质量结论。"""

    symbol: str
    interval: str
    bar_count: int
    first_bar: datetime | None
    last_bar: datetime | None
    gaps: list[Gap] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)

    confirmed_by_reference: int = 0
    """有多少条离群候选被另一家交易所确认为**真实行情**,已从 `findings`
    里摘掉。单独记着数量,是为了让报告能说"14 条已交叉确认"而不是默默变少
    ——统计项凭空消失比留着更让人不放心。"""

    @property
    def missing_bars(self) -> int:
        return sum(gap.missing_bars for gap in self.gaps)

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.severity is Severity.ERROR]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.severity is Severity.WARNING]

    @property
    def completeness(self) -> float:
        """已有 K 线数 ÷ 应有 K 线数。缺口为 0 时是 1.0。"""
        expected = self.bar_count + self.missing_bars
        return self.bar_count / expected if expected else 1.0

    @property
    def has_errors(self) -> bool:
        return bool(self.errors)


@dataclass
class CrossExchangeQuality:
    symbol: str
    interval: str
    left_exchange: str
    right_exchange: str
    compared_bars: int
    divergences: list[PriceDivergence] = field(default_factory=list)
    threshold: Decimal = Decimal("0.01")
    max_observed: Decimal = Decimal(0)
    """全部可比时点上的最大价差,**与阈值无关**——即使没有超阈项也有意义。"""

    median_observed: Decimal = Decimal(0)
    note: str | None = None
    """无法比对时的说明(如对方交易所没有该合约)。"""


@dataclass
class QualityReport:
    exchange: str
    series: list[SeriesQuality] = field(default_factory=list)
    cross_exchange: list[CrossExchangeQuality] = field(default_factory=list)

    @property
    def has_errors(self) -> bool:
        return any(s.has_errors for s in self.series)

    @property
    def total_missing_bars(self) -> int:
        return sum(s.missing_bars for s in self.series)

    def render(self) -> str:
        """人类可读的质量报告。

        按确定性分层呈现:错误(确定是错的)、缺口(缺了但未必是错)、
        跨所分歧(可疑)、待审阅(仅供参考)。混在一起会让真正的错误
        淹没在统计噪声里。
        """
        lines = [f"数据质量报告 — {self.exchange}", ""]

        for series in self.series:
            status = "✗" if series.has_errors else ("!" if series.gaps else "✓")
            span = (
                f"{series.first_bar:%Y-%m-%d} .. {series.last_bar:%Y-%m-%d}"
                if series.first_bar and series.last_bar
                else "无数据"
            )
            lines.append(
                f"  {status} {series.symbol} {series.interval}: "
                f"{series.bar_count:,} 根  {span}  完整度 {series.completeness:.4%}"
            )
            if series.gaps:
                lines.append(f"      缺口 {len(series.gaps)} 处,共缺 {series.missing_bars:,} 根:")
                for gap in series.gaps[:5]:
                    lines.append(
                        f"        {gap.start:%Y-%m-%d %H:%M} .. {gap.end:%Y-%m-%d %H:%M}"
                        f"  ({gap.missing_bars} 根)"
                    )
                if len(series.gaps) > 5:
                    lines.append(f"        …… 另有 {len(series.gaps) - 5} 处")
            for finding in series.errors[:5]:
                lines.append(f"      ✗ [{finding.category}] {finding.at:%Y-%m-%d %H:%M} {finding.message}")
            if len(series.errors) > 5:
                lines.append(f"      …… 另有 {len(series.errors) - 5} 条错误")
            if series.confirmed_by_reference:
                lines.append(
                    f"      离群候选 {series.confirmed_by_reference} 条已用另一家"
                    "交易所确认为**真实行情**(同一根 bar 两家走势一致)"
                )
            if series.warnings:
                lines.append(
                    f"      待审阅 {len(series.warnings)} 条(统计离群,未必是错误)"
                )

        if self.cross_exchange:
            lines += ["", "跨交易所交叉验证:"]
            for check in self.cross_exchange:
                if check.note:
                    lines.append(f"  - {check.symbol}: {check.note}")
                    continue
                if check.compared_bars == 0:
                    lines.append(
                        f"  ! {check.symbol}: 无可比时点 —— 无法验证"
                        f"(不等于数据健康)"
                    )
                    continue
                marker = "✓" if not check.divergences else "!"
                lines.append(
                    f"  {marker} {check.symbol} {check.interval}"
                    f"({check.left_exchange} vs {check.right_exchange}): "
                    f"比对 {check.compared_bars:,} 点,"
                    f"价差中位 {check.median_observed:.4%} / 最大 {check.max_observed:.4%},"
                    f"超阈({check.threshold:.2%}) {len(check.divergences)} 处"
                )
                for divergence in check.divergences[:3]:
                    lines.append(
                        f"        {divergence.at:%Y-%m-%d %H:%M}  "
                        f"{divergence.left_price} vs {divergence.right_price}  "
                        f"({divergence.relative_difference:.2%})"
                    )

        lines += [""]
        if self.has_errors:
            lines.append("✗ 存在确定性错误,数据不可用于回测,须先修复")
        elif self.total_missing_bars:
            lines.append(f"! 存在 {self.total_missing_bars:,} 根缺失 K 线,建议补齐后再回测")
        else:
            lines.append("✓ 未发现确定性错误与缺口")

        return "\n".join(lines)
