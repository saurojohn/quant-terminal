"""数据质量检查的编排层(Task 7)。

把 `app/services/data_quality.py` 里的纯函数检查器接到数据库上,并负责
跨交易所比对与缺口补齐的触发。

**纯检查逻辑与 IO 分离**是刻意的:检查器全部是纯函数(输入 K 线序列,
输出结论),因此可以用人工注入缺陷的数据集直接验证——不需要先把坏数据
写进数据库。测试因此既快又能覆盖真实数据里碰不到的极端情形。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.market_data import Kline
from app.exchanges.base import ExchangeAdapter
from app.exchanges.retention import drop_page_placeholder
from app.models.instrument import Instrument as InstrumentRow
from app.repositories.market_data import MarketDataRepository
from app.services.data_quality import (
    CrossExchangeQuality,
    QualityReport,
    SeriesQuality,
    compare_across_exchanges,
    detect_duplicate_timestamps,
    detect_gaps,
    find_price_outliers,
    resolve_outliers_against,
    validate_ohlc,
)


@dataclass
class GapFillResult:
    symbol: str
    interval: str
    gaps_before: int
    missing_before: int
    gaps_after: int
    missing_after: int

    @property
    def filled(self) -> int:
        return self.missing_before - self.missing_after


class QualityCheckService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.market_data = MarketDataRepository(session)

    async def _instrument_id(self, exchange: str, symbol: str) -> int | None:
        result = await self.session.execute(
            select(InstrumentRow.id).where(
                InstrumentRow.exchange == exchange, InstrumentRow.symbol == symbol
            )
        )
        return result.scalar_one_or_none()

    async def check(
        self,
        exchange: str,
        symbols: Sequence[str],
        intervals: Sequence[str] = ("1h",),
        *,
        cross_check_exchanges: Sequence[str] = (),
        divergence_threshold: Decimal = Decimal("0.01"),
    ) -> QualityReport:
        """对已入库的数据跑全部检查,产出报告。"""
        report = QualityReport(exchange=exchange)

        for symbol in symbols:
            instrument_id = await self._instrument_id(exchange, symbol)
            if instrument_id is None:
                report.series.append(
                    SeriesQuality(
                        symbol=symbol,
                        interval="-",
                        bar_count=0,
                        first_bar=None,
                        last_bar=None,
                    )
                )
                continue

            for interval in intervals:
                # point-in-time-exempt: 数据质量审计必须看全量——限定右端会让
                # 边界之后的缺口和错误查不出来,那正是这个模块存在的理由。
                klines = await self.market_data.load_klines(instrument_id, interval)
                series = SeriesQuality(
                    symbol=symbol,
                    interval=interval,
                    bar_count=len(klines),
                    first_bar=klines[0].open_time if klines else None,
                    last_bar=klines[-1].open_time if klines else None,
                    gaps=detect_gaps(klines, interval),
                )
                series.findings.extend(validate_ohlc(klines))
                series.findings.extend(detect_duplicate_timestamps(klines))
                series.findings.extend(find_price_outliers(klines))
                report.series.append(series)

                # **逐对比较,不做"多数派即真相"的合并。** 四家在手时很容易
                # 想算个中位数当基准,但那等于宣称"少数服从多数"——交易所
                # 之间的价差常常源于流动性/合约规格差异而不是数据错误,合并
                # 会把"A 和 B 差 2%"这条可操作的信息压成一个无从下手的偏离度。
                for right in cross_check_exchanges:
                    if right == exchange:
                        continue  # 自己跟自己比没有意义
                    report.cross_exchange.append(
                        await self._cross_check(
                            symbol,
                            interval,
                            exchange,
                            right,
                            klines,
                            divergence_threshold,
                        )
                    )
                    # **手上有另一家的数据,就别再让人去"审阅"了。**
                    # 离群检测和交叉验证本来是同一条命令里互不说话的两件事:
                    # 一边写着"跨所价差中位 0.006%",一边写着"待审阅 14 条"。
                    # 而这两句放在一起就有结论——同一根 bar 在另一家也这么走,
                    # 那是行情;只有这一家这么走,那才是数据错误。
                    await self._resolve_outliers(series, klines, right, interval)

        return report

    async def _resolve_outliers(
        self,
        series: SeriesQuality,
        klines: Sequence[Kline],
        reference_exchange: str,
        interval: str,
    ) -> None:
        """拿另一家的同期数据,把离群候选判成真实行情或数据错误。

        判不了的(对方那个时刻没数据)原样留在待审阅里——**"无从判断"不能
        当成"没问题"**。
        """
        outliers = [f for f in series.findings if f.category == "outlier"]
        if not outliers:
            return
        reference_id = await self._instrument_id(reference_exchange, series.symbol)
        if reference_id is None:
            return
        # point-in-time-exempt: 数据质量审计要看全量,理由同上。
        reference = await self.market_data.load_klines(reference_id, interval)
        if not reference:
            return
        confirmed, _unresolved = resolve_outliers_against(outliers, klines, reference)
        series.confirmed_by_reference += len(confirmed)
        # 已确认为真实行情的从 findings 里摘掉——它们不再需要人看。
        confirmed_ids = {id(f) for f in confirmed}
        series.findings = [f for f in series.findings if id(f) not in confirmed_ids]

    async def _cross_check(
        self,
        symbol: str,
        interval: str,
        left_exchange: str,
        right_exchange: str,
        left_klines: Sequence[Kline],
        threshold: Decimal,
    ) -> CrossExchangeQuality:
        right_id = await self._instrument_id(right_exchange, symbol)
        if right_id is None:
            return CrossExchangeQuality(
                symbol=symbol,
                interval=interval,
                left_exchange=left_exchange,
                right_exchange=right_exchange,
                compared_bars=0,
                threshold=threshold,
                note=f"{right_exchange} 上无该合约数据,无法交叉验证",
            )

        # point-in-time-exempt: 数据质量审计要看全量,理由同上。
        right_klines = await self.market_data.load_klines(right_id, interval)
        divergences, stats = compare_across_exchanges(left_klines, right_klines, threshold)
        return CrossExchangeQuality(
            symbol=symbol,
            interval=interval,
            left_exchange=left_exchange,
            right_exchange=right_exchange,
            compared_bars=stats.compared,
            divergences=divergences,
            threshold=threshold,
            max_observed=stats.max_observed,
            median_observed=stats.median_observed,
        )

    async def fill_gaps(
        self,
        adapter: ExchangeAdapter,
        symbol: str,
        interval: str,
    ) -> GapFillResult | None:
        """针对检测到的缺口重新拉取补齐。

        **逐个缺口按其自身区间拉取**,而不是重跑整段回填:后者会把已有的
        上万根 K 线再拉一遍才补上几根缺失,既慢又浪费交易所配额。

        补齐后重新检测并返回前后对比——**补不上的缺口同样重要**:那通常
        意味着交易所当时确实没有数据(停机/暂停),属于事实而非错误,
        应当被记录下来供回测引擎知晓(见 DESIGN.md §7 的缺失 bar 处理)。
        """
        instrument_id = await self._instrument_id(adapter.name, symbol)
        if instrument_id is None:
            return None

        # point-in-time-exempt: 数据质量审计要看全量,理由同上。
        before = await self.market_data.load_klines(instrument_id, interval)
        gaps = detect_gaps(before, interval)
        if not gaps:
            return GapFillResult(symbol, interval, 0, 0, 0, 0)

        missing_before = sum(gap.missing_bars for gap in gaps)
        for gap in gaps:
            fetched = await adapter.fetch_klines(
                symbol, interval, since=gap.start, limit=gap.missing_bars + 2
            )
            # 末位是交易所给的占位而不是数据(见 `drop_page_placeholder`)。
            # 这里多取了 2 根做余量,占位那根通常会被下面的区间过滤挡掉——
            # 但"通常"不是不变量:缺口正好顶到窗口右端时它就落在区间内了。
            fetched = drop_page_placeholder(list(fetched))
            in_range = [k for k in fetched if gap.start <= k.open_time <= gap.end]
            await self.market_data.upsert_klines(instrument_id, interval, in_range)
        await self.session.commit()

        # point-in-time-exempt: 数据质量审计要看全量,理由同上。
        after = await self.market_data.load_klines(instrument_id, interval)
        gaps_after = detect_gaps(after, interval)
        return GapFillResult(
            symbol=symbol,
            interval=interval,
            gaps_before=len(gaps),
            missing_before=missing_before,
            gaps_after=len(gaps_after),
            missing_after=sum(gap.missing_bars for gap in gaps_after),
        )


def render_gap_fill(results: Sequence[GapFillResult]) -> str:
    lines = ["缺口补齐结果:"]
    for result in results:
        if result.missing_before == 0:
            lines.append(f"  ✓ {result.symbol} {result.interval}: 无缺口")
            continue
        remaining = (
            "已全部补齐"
            if result.missing_after == 0
            else f"仍缺 {result.missing_after:,} 根(交易所当时可能确实无数据)"
        )
        # **缺口"处数"和缺口"根数"是两回事,两个都要说。** 少 100 根 bar,
        # 是一次停机造成的一整段、还是散落在 50 个洞里,处理方式完全不同;
        # 补齐之后"还剩 1 处"和"还剩 20 处"同样是两种局面。这两个数一直
        # 都算出来了(`gaps_before`/`gaps_after`),只是从来没被打印过。
        lines.append(
            f"  {result.symbol} {result.interval}: "
            f"补齐 {result.filled:,} / {result.missing_before:,} 根,{remaining}"
            f";缺口 {result.gaps_before} 处 → {result.gaps_after} 处"
        )
    return "\n".join(lines)
