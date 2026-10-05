"""数据质量校验层测试(Task 7)。

**核心方法论:向干净数据里注入已知缺陷,证明检测器确实能抓到。**

一个从未被证明会失败的检查器,和没有检查器是一回事——它会安静地通过,
让人误以为数据是干净的。所以这里的每一类检测都配一对测试:
干净数据不报警(不误报)+ 注入缺陷后必定报警(不漏报)。

检测器全是纯函数,因此不需要数据库;只有编排层与缺口补齐的测试用到 DB。
"""

import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.market_data import Kline
from app.services.data_quality import (
    QualityReport,
    Severity,
    compare_across_exchanges,
    detect_duplicate_timestamps,
    detect_gaps,
    find_price_outliers,
    resolve_outliers_against,
    validate_ohlc,
)
from app.services.quality_check import GapFillResult, render_gap_fill

START = datetime(2026, 1, 1, tzinfo=UTC)


def clean_series(
    count: int = 100, interval_hours: int = 1, base_price: Decimal = Decimal(100)
) -> list[Kline]:
    """一段干净的、无缺口无违规的 K 线。用作所有注入实验的对照组。"""
    klines: list[Kline] = []
    for i in range(count):
        close = base_price + Decimal(i) * Decimal("0.1")
        klines.append(
            Kline(
                open_time=START + timedelta(hours=i * interval_hours),
                open=close,
                high=close + Decimal("0.5"),
                low=close - Decimal("0.5"),
                close=close,
                volume=Decimal(10),
            )
        )
    return klines


def noisy_series(count: int = 200, seed: int = 42) -> list[Kline]:
    """带真实波动的 K 线。

    `clean_series` 的收益率几乎恒定,滚动标准差趋近 0——任何扰动的 z-score
    都会飙到天文数字,用它测阈值灵敏度会得出错误结论(这个坑我踩过)。
    真实行情永远有噪声,离群检测的行为必须在有噪声的前提下验证。
    """
    rng = random.Random(seed)
    klines: list[Kline] = []
    price = Decimal(100)
    for i in range(count):
        price *= Decimal(1) + Decimal(str(round(rng.gauss(0, 0.01), 6)))
        klines.append(
            Kline(
                open_time=START + timedelta(hours=i),
                open=price,
                high=price * Decimal("1.005"),
                low=price * Decimal("0.995"),
                close=price,
                volume=Decimal(10),
            )
        )
    return klines


class TestGapDetection:
    def test_clean_series_has_no_gaps(self) -> None:
        assert detect_gaps(clean_series(), "1h") == []

    def test_detects_single_missing_bar(self) -> None:
        series = clean_series(10)
        injected = series[:5] + series[6:]  # 挖掉第 6 根

        gaps = detect_gaps(injected, "1h")

        assert len(gaps) == 1
        assert gaps[0].missing_bars == 1
        assert gaps[0].start == series[5].open_time

    def test_detects_multi_bar_gap(self) -> None:
        series = clean_series(20)
        injected = series[:5] + series[12:]  # 挖掉 7 根

        gaps = detect_gaps(injected, "1h")

        assert len(gaps) == 1
        assert gaps[0].missing_bars == 7
        assert gaps[0].start == series[5].open_time
        assert gaps[0].end == series[11].open_time

    def test_detects_multiple_separate_gaps(self) -> None:
        series = clean_series(30)
        injected = series[:5] + series[8:15] + series[20:]

        gaps = detect_gaps(injected, "1h")

        assert len(gaps) == 2
        assert [g.missing_bars for g in gaps] == [3, 5]

    def test_respects_interval(self) -> None:
        """1d 周期下,相邻 K 线相差 24 小时是正常的,不该被当成缺口。"""
        daily = clean_series(10, interval_hours=24)
        assert detect_gaps(daily, "1d") == []
        # 同一份数据按 1h 解读,则每两根之间都"缺"了 23 根。
        assert detect_gaps(daily, "1h")

    def test_leading_and_trailing_absence_is_not_a_gap(self) -> None:
        """序列两端之外的空白是数据范围边界(未上市/未收盘),不是缺口。"""
        series = clean_series(10)
        assert detect_gaps(series[3:7], "1h") == []

    def test_too_short_series(self) -> None:
        assert detect_gaps(clean_series(1), "1h") == []
        assert detect_gaps([], "1h") == []

    def test_unknown_interval_returns_no_gaps(self) -> None:
        assert detect_gaps(clean_series(10), "7x") == []


class TestOhlcValidation:
    def test_clean_series_passes(self) -> None:
        assert validate_ohlc(clean_series()) == []

    @pytest.mark.parametrize(
        ("field", "value", "expected_fragment"),
        [
            ("high", Decimal(50), "high"),   # high < low/open/close
            ("low", Decimal(200), "low"),    # low > open/close
            ("close", Decimal(-1), "非正价格"),
            ("open", Decimal(0), "非正价格"),
        ],
    )
    def test_detects_injected_violation(
        self, field: str, value: Decimal, expected_fragment: str
    ) -> None:
        series = clean_series(10)
        broken = Kline(**{**series[5].__dict__, field: value})
        injected = [*series[:5], broken, *series[6:]]

        findings = validate_ohlc(injected)

        assert findings, f"注入的 {field}={value} 违规未被检出"
        assert all(f.severity is Severity.ERROR for f in findings)
        assert any(expected_fragment in f.message for f in findings)
        assert all(f.at == broken.open_time for f in findings)

    def test_detects_negative_volume(self) -> None:
        series = clean_series(5)
        broken = Kline(**{**series[2].__dict__, "volume": Decimal(-1)})
        findings = validate_ohlc([*series[:2], broken, *series[3:]])
        assert any("成交量为负" in f.message for f in findings)

    def test_high_equals_low_is_valid(self) -> None:
        """无波动的 K 线(high == low == open == close)是合法的,不该误报。"""
        flat = Kline(
            open_time=START,
            open=Decimal(100),
            high=Decimal(100),
            low=Decimal(100),
            close=Decimal(100),
            volume=Decimal(0),
        )
        assert validate_ohlc([flat]) == []


class TestDuplicateDetection:
    def test_clean_series_has_no_duplicates(self) -> None:
        assert detect_duplicate_timestamps(clean_series()) == []

    def test_detects_injected_duplicate(self) -> None:
        series = clean_series(10)
        injected = [*series, series[3]]

        findings = detect_duplicate_timestamps(injected)

        assert len(findings) == 1
        assert findings[0].severity is Severity.ERROR
        assert findings[0].at == series[3].open_time


class TestPriceOutliers:
    def test_realistic_noise_produces_no_outliers_at_default_threshold(self) -> None:
        """默认 10σ 阈值下,正常波动的行情不该产生告警——否则全是噪声。"""
        assert find_price_outliers(noisy_series(300)) == []

    def test_detects_injected_price_spike(self) -> None:
        """在有真实噪声的序列里注入一根跳到 100 倍的 K 线——必须被标记。"""
        series = noisy_series(300)
        spiked = Kline(**{**series[200].__dict__, "close": series[200].close * 100})
        injected = [*series[:200], spiked, *series[201:]]

        findings = find_price_outliers(injected)

        assert findings, "注入的价格尖刺未被检出"
        assert all(f.severity is Severity.WARNING for f in findings)

    def test_outliers_are_warnings_not_errors(self) -> None:
        """统计离群只是**待审阅项**。加密行情本就剧烈波动,把它当错误处理
        会误删真实数据——那比漏检更糟。"""
        series = noisy_series(300)
        spiked = Kline(**{**series[150].__dict__, "close": series[150].close * 50})
        findings = find_price_outliers([*series[:150], spiked, *series[151:]])
        assert findings
        assert all(f.severity is not Severity.ERROR for f in findings)

    def test_short_series_returns_nothing(self) -> None:
        """样本不足以估计滚动波动时应当沉默,而不是拿噪声当结论。"""
        assert find_price_outliers(clean_series(10), window=50) == []

    def test_threshold_is_monotonic(self) -> None:
        """阈值越高,告警越少——断言这个**单调关系**而非某个具体阈值的结果。

        具体阈值下的告警数取决于序列的波动特征,把它写死会让测试变脆;
        单调性才是阈值参数应有的语义。
        """
        series = noisy_series(300)
        spiked = Kline(**{**series[200].__dict__, "close": series[200].close * 3})
        injected = [*series[:200], spiked, *series[201:]]

        counts = [len(find_price_outliers(injected, threshold=t)) for t in (3.0, 5.0, 10.0, 50.0)]

        assert counts == sorted(counts, reverse=True), f"阈值提高反而告警变多: {counts}"
        assert counts[0] > 0, "最低阈值下应当至少抓到注入的尖刺"


class TestCrossExchangeComparison:
    def test_identical_series_have_no_divergence(self) -> None:
        series = clean_series(50)
        divergences, stats = compare_across_exchanges(series, series)
        assert divergences == []
        assert stats.compared == 50
        assert stats.max_observed == Decimal(0)

    def test_detects_injected_divergence(self) -> None:
        """把一家的某根 K 线价格改掉 5%,超过 1% 阈值必须告警。"""
        left = clean_series(50)
        right = list(left)
        right[20] = Kline(**{**right[20].__dict__, "close": right[20].close * Decimal("1.05")})

        divergences, _ = compare_across_exchanges(left, right)

        assert len(divergences) == 1
        assert divergences[0].at == left[20].open_time
        assert divergences[0].relative_difference > Decimal("0.04")

    def test_small_spread_within_threshold_is_ignored(self) -> None:
        """真实的跨所价差通常远小于 1%,不该被当成问题。"""
        left = clean_series(50)
        right = [
            Kline(**{**k.__dict__, "close": k.close * Decimal("1.001")}) for k in left
        ]
        divergences, stats = compare_across_exchanges(left, right)
        assert divergences == []
        assert stats.compared == 50
        # **关键**:没有超阈项时,最大价差仍须反映真实观测值(约 0.1%),
        # 而不是 0 —— 报告 0 会读成"两家完全一致",是虚假信心。
        assert stats.max_observed > Decimal("0.0009")

    def test_only_compares_matching_timestamps(self) -> None:
        left = clean_series(50)
        right = clean_series(50)[25:]
        _, stats = compare_across_exchanges(left, right)
        assert stats.compared == 25

    def test_no_overlap_reports_zero_compared(self) -> None:
        """"零个可比时点"必须与"零个分歧"区分开——前者是无法验证,
        不是数据健康。"""
        left = clean_series(10)
        right = [
            Kline(**{**k.__dict__, "open_time": k.open_time + timedelta(days=365)})
            for k in left
        ]
        divergences, stats = compare_across_exchanges(left, right)
        assert divergences == []
        assert stats.compared == 0


    def test_max_observed_is_independent_of_threshold(self) -> None:
        """回归测试:`max_observed` 曾被实现成"超阈项的最大值"。

        后果是没有超阈项时报告显示 0.0000%,读起来像"两家完全一致",
        实际只是"没超过阈值"——虚假信心,还掩盖了价差漂移这类真实信号。
        """
        left = clean_series(50)
        right = [
            Kline(**{**k.__dict__, "close": k.close * Decimal("1.003")}) for k in left
        ]

        _, loose = compare_across_exchanges(left, right, threshold=Decimal("0.5"))
        _, strict = compare_across_exchanges(left, right, threshold=Decimal("0.0001"))

        assert loose.max_observed == strict.max_observed
        assert loose.max_observed > Decimal("0.002")

    def test_median_reflects_typical_spread(self) -> None:
        """中位数比最大值更能反映常态——单个极端点可能只是瞬时插针。"""
        left = clean_series(50)
        right = [
            Kline(**{**k.__dict__, "close": k.close * Decimal("1.001")}) for k in left
        ]
        right[10] = Kline(**{**right[10].__dict__, "close": right[10].close * Decimal(2)})

        _, stats = compare_across_exchanges(left, right, threshold=Decimal(10))

        assert stats.median_observed < Decimal("0.002")
        assert stats.max_observed > Decimal("0.5")


class TestQualityReportRendering:
    def _report_with(self, **kwargs: object) -> QualityReport:
        from app.services.data_quality import SeriesQuality

        series = SeriesQuality(
            symbol="BTC/USDT:USDT",
            interval="1h",
            bar_count=100,
            first_bar=START,
            last_bar=START + timedelta(hours=99),
            **kwargs,  # type: ignore[arg-type]
        )
        return QualityReport(exchange="gateio", series=[series])

    def test_clean_report_states_no_errors(self) -> None:
        rendered = self._report_with().render()
        assert "未发现确定性错误与缺口" in rendered

    def test_errors_block_usage(self) -> None:
        report = self._report_with(findings=validate_ohlc([
            Kline(
                open_time=START,
                open=Decimal(100),
                high=Decimal(50),
                low=Decimal(90),
                close=Decimal(100),
            )
        ]))
        rendered = report.render()
        assert "数据不可用于回测" in rendered

    def test_gaps_are_reported_but_not_fatal(self) -> None:
        """缺口是事实陈述而非错误——交易所停机也会产生合法缺口。"""
        series = clean_series(20)
        report = self._report_with(gaps=detect_gaps([*series[:5], *series[10:]], "1h"))
        rendered = report.render()
        assert "缺失 K 线" in rendered
        assert "数据不可用于回测" not in rendered

    def test_completeness_reflects_missing_bars(self) -> None:
        from app.services.data_quality import Gap, SeriesQuality

        series = SeriesQuality(
            symbol="X",
            interval="1h",
            bar_count=90,
            first_bar=START,
            last_bar=START,
            gaps=[Gap(start=START, end=START, missing_bars=10)],
        )
        assert series.completeness == pytest.approx(0.9)

    def test_zero_comparable_points_is_flagged_distinctly(self) -> None:
        """报告必须把"无可比时点"和"无分歧"讲清楚,否则会被误读成数据健康。"""
        from app.services.data_quality import CrossExchangeQuality

        report = QualityReport(
            exchange="gateio",
            cross_exchange=[
                CrossExchangeQuality(
                    symbol="BTC/USDT:USDT",
                    interval="1h",
                    left_exchange="gateio",
                    right_exchange="binance",
                    compared_bars=0,
                )
            ],
        )
        assert "无法验证" in report.render()


class TestQualityCheckServiceAgainstDatabase:
    """编排层与缺口补齐 —— 需要真实数据库。"""

    async def _seed(self, session: AsyncSession, klines: list[Kline]) -> int:
        from app.domain.enums import ContractType, InstrumentStatus, MarginModel
        from app.domain.instruments import Instrument
        from app.repositories.instrument import InstrumentRepository
        from app.repositories.market_data import MarketDataRepository

        instrument = Instrument(
            id=0,
            exchange="gateio",
            symbol="BTC/USDT:USDT",
            raw_symbol="BTC_USDT",
            contract_type=ContractType.LINEAR_PERP,
            base="BTC",
            quote="USDT",
            settle="USDT",
            tick_size=Decimal("0.1"),
            qty_step=Decimal("0.0001"),
            min_qty=Decimal("0.0001"),
            min_notional=Decimal(0),
            contract_size=Decimal("0.0001"),
            max_leverage=100,
            margin_model=MarginModel.RISK_LIMIT,
            margin_tiers=[],
            funding_interval_hours=8,
            status=InstrumentStatus.TRADING,
            listed_at=START,
            delisted_at=None,
        )
        ids = await InstrumentRepository(session).upsert_many([instrument])
        instrument_id = ids["BTC/USDT:USDT"]
        await MarketDataRepository(session).upsert_klines(instrument_id, "1h", klines)
        await session.commit()
        return instrument_id

    async def test_reports_gaps_from_stored_data(self, db_session: AsyncSession) -> None:
        from app.services.quality_check import QualityCheckService

        series = clean_series(20)
        await self._seed(db_session, [*series[:5], *series[10:]])

        report = await QualityCheckService(db_session).check(
            "gateio", ["BTC/USDT:USDT"], ["1h"]
        )

        assert report.series[0].missing_bars == 5

    async def test_reports_ohlc_errors_from_stored_data(
        self, db_session: AsyncSession
    ) -> None:
        from app.services.quality_check import QualityCheckService

        series = clean_series(10)
        broken = Kline(**{**series[3].__dict__, "high": Decimal(1)})
        await self._seed(db_session, [*series[:3], broken, *series[4:]])

        report = await QualityCheckService(db_session).check(
            "gateio", ["BTC/USDT:USDT"], ["1h"]
        )

        assert report.has_errors
        assert report.series[0].errors

    async def test_unknown_symbol_reported_not_raised(
        self, db_session: AsyncSession
    ) -> None:
        from app.services.quality_check import QualityCheckService

        report = await QualityCheckService(db_session).check(
            "gateio", ["NOPE/USDT:USDT"], ["1h"]
        )
        assert report.series[0].bar_count == 0

    async def test_cross_check_notes_missing_counterpart(
        self, db_session: AsyncSession
    ) -> None:
        """对方交易所没有该合约时,报告要说明"无法验证",而不是留白。"""
        from app.services.quality_check import QualityCheckService

        await self._seed(db_session, clean_series(10))

        report = await QualityCheckService(db_session).check(
            "gateio", ["BTC/USDT:USDT"], ["1h"], cross_check_exchanges=["binance"]
        )

        assert report.cross_exchange[0].note is not None
        assert "无法交叉验证" in (report.cross_exchange[0].note or "")

    async def test_multiple_cross_check_exchanges_produce_one_pair_each(
        self, db_session: AsyncSession
    ) -> None:
        """四家在手时最想问的是"谁跟谁对不上"——所以是逐对比较,不是把
        其余三家合并成一个"共识价"再比。合并会把"A 和 B 差 2%"这条可操作的
        信息压成一个无从下手的偏离度,而交易所之间的价差常常源于流动性/
        合约规格差异,不是数据错误。"""
        from app.services.quality_check import QualityCheckService

        await self._seed(db_session, clean_series(10))

        report = await QualityCheckService(db_session).check(
            "gateio",
            ["BTC/USDT:USDT"],
            ["1h"],
            cross_check_exchanges=["binance", "okx", "bybit"],
        )

        assert [c.right_exchange for c in report.cross_exchange] == [
            "binance",
            "okx",
            "bybit",
        ]

    async def test_the_base_exchange_is_skipped_if_listed_as_a_counterpart(
        self, db_session: AsyncSession
    ) -> None:
        """`-x gateio` 传给了 gateio 自己:跟自己比恒等于零偏离,是一行纯
        噪音,直接跳过而不是产出一条"完美一致"的假安慰。"""
        from app.services.quality_check import QualityCheckService

        await self._seed(db_session, clean_series(10))

        report = await QualityCheckService(db_session).check(
            "gateio", ["BTC/USDT:USDT"], ["1h"], cross_check_exchanges=["gateio", "binance"]
        )

        assert [c.right_exchange for c in report.cross_exchange] == ["binance"]

    async def test_fill_gaps_closes_detected_gaps(
        self, db_session: AsyncSession
    ) -> None:
        from app.services.quality_check import QualityCheckService
        from tests.test_backfill import FakeAdapter

        full = clean_series(20)
        await self._seed(db_session, [*full[:5], *full[10:]])

        class ReplayAdapter(FakeAdapter):
            """按请求区间返回原始序列中对应的那几根——模拟补齐成功。"""

            async def fetch_klines(
                self,
                symbol: str,
                interval: str,
                since: datetime | None = None,
                limit: int | None = None,
            ) -> list[Kline]:
                start = since or START
                return [k for k in full if k.open_time >= start][: limit or 100]

        service = QualityCheckService(db_session)
        result = await service.fill_gaps(ReplayAdapter(), "BTC/USDT:USDT", "1h")

        assert result is not None
        assert result.missing_before == 5
        assert result.missing_after == 0
        assert result.filled == 5

    async def test_fill_gaps_reports_unfillable_gaps(
        self, db_session: AsyncSession
    ) -> None:
        """补不上的缺口同样重要——那通常意味着交易所当时确实没有数据。"""
        from app.services.quality_check import QualityCheckService
        from tests.test_backfill import FakeAdapter

        full = clean_series(20)
        await self._seed(db_session, [*full[:5], *full[10:]])

        class EmptyAdapter(FakeAdapter):
            async def fetch_klines(
                self,
                symbol: str,
                interval: str,
                since: datetime | None = None,
                limit: int | None = None,
            ) -> list[Kline]:
                return []

        result = await QualityCheckService(db_session).fill_gaps(
            EmptyAdapter(), "BTC/USDT:USDT", "1h"
        )

        assert result is not None
        assert result.missing_after == 5
        assert result.filled == 0

    async def test_fill_gaps_on_clean_data_is_noop(
        self, db_session: AsyncSession
    ) -> None:
        from app.services.quality_check import QualityCheckService
        from tests.test_backfill import FakeAdapter

        await self._seed(db_session, clean_series(20))
        result = await QualityCheckService(db_session).fill_gaps(
            FakeAdapter(), "BTC/USDT:USDT", "1h"
        )
        assert result is not None
        assert result.missing_before == 0


class TestResolveOutliersAgainstAnotherExchange:
    """把"待审阅"判成真实行情还是数据错误 —— 用另一家交易所当外部锚点。

    **这一步此前是空缺的,而所需数据早就在同一条命令里了。** 报告一边写着
    "跨所价差中位 0.006%",一边写着"待审阅 14 条";两句放在一起就有结论。
    实测:BTC/ETH 的 14 条离群候选拿 binance 逐条对照,**14 条全部**两家一致
    (最大差 0.08 个百分点),零条数据错误。

    **一个报告如果对自己能判定的事说"请人工判断",人就会开始不看它。**
    """

    def _spiked(self, spike_at: int, magnitude: Decimal) -> list[Kline]:
        bars = noisy_series(200)
        target = bars[spike_at]
        bumped = target.close * (1 + magnitude)
        bars[spike_at] = Kline(
            open_time=target.open_time, open=target.open,
            high=max(target.high, bumped), low=target.low,
            close=bumped, volume=target.volume,
        )
        return bars

    def test_a_move_the_other_exchange_also_made_is_confirmed_as_real(self) -> None:
        bars = self._spiked(150, Decimal("0.35"))
        outliers = find_price_outliers(bars)
        assert outliers, "先得真的检出离群,否则这条测试什么都没测"

        # 另一家走出同一根 —— 那就是行情,不是数据错误。
        confirmed, unresolved = resolve_outliers_against(outliers, bars, bars)
        assert len(confirmed) == len(outliers)
        assert unresolved == []

    def test_a_move_only_this_exchange_made_stays_flagged(self) -> None:
        """**这才是真正的候选错误。** 只有一家这么走,说明它的数据可疑。"""
        bars = self._spiked(150, Decimal("0.35"))
        outliers = find_price_outliers(bars)
        reference = noisy_series(200)  # 同样的噪声序列,但没有那根尖峰

        confirmed, unresolved = resolve_outliers_against(outliers, bars, reference)
        assert confirmed == []
        assert len(unresolved) == len(outliers)

    def test_an_unmatched_timestamp_is_never_silently_confirmed(self) -> None:
        """**「无从判断」不能当成「没问题」。** 对方那个时刻没有数据时,
        这一条必须原样留在待审阅里,而不是被当成已确认。"""
        bars = self._spiked(150, Decimal("0.35"))
        outliers = find_price_outliers(bars)

        confirmed, unresolved = resolve_outliers_against(outliers, bars, [])
        assert confirmed == []
        assert len(unresolved) == len(outliers)

    def test_the_tolerance_is_on_the_return_not_the_price_level(self) -> None:
        # 两家的绝对价位可以差一截(合约规格/流动性不同),但同一根 bar 的
        # 涨跌幅应当一致——判据必须是收益率。
        bars = self._spiked(150, Decimal("0.35"))
        outliers = find_price_outliers(bars)
        scaled = [
            Kline(
                open_time=k.open_time, open=k.open * 3, high=k.high * 3,
                low=k.low * 3, close=k.close * 3, volume=k.volume,
            )
            for k in bars
        ]

        confirmed, unresolved = resolve_outliers_against(outliers, bars, scaled)
        assert len(confirmed) == len(outliers), "价位整体差 3 倍,但涨跌幅一致"
        assert unresolved == []


class TestGapFillReport:
    """缺口补齐报告。**此前这个函数一条测试都没有。**"""

    def test_it_reports_both_bar_count_and_gap_count(self) -> None:
        """**缺口"处数"和"根数"是两回事,报告两个都得说。**

        少 100 根 bar,是一次停机造成的一整段、还是散落在 50 个洞里,处理方式
        完全不同;补齐之后"还剩 1 处"和"还剩 20 处"同样是两种局面。这两个数
        (`gaps_before`/`gaps_after`)一直都算出来了,只是从来没被打印过。
        """
        rendered = render_gap_fill([
            GapFillResult(
                symbol="BTC/USDT:USDT", interval="1h",
                gaps_before=7, missing_before=100, gaps_after=2, missing_after=10,
            )
        ])
        assert "补齐 90 / 100 根" in rendered
        assert "7 处 → 2 处" in rendered

    def test_a_clean_series_says_so_without_numbers(self) -> None:
        rendered = render_gap_fill([
            GapFillResult(
                symbol="ETH/USDT:USDT", interval="1h",
                gaps_before=0, missing_before=0, gaps_after=0, missing_after=0,
            )
        ])
        assert "无缺口" in rendered
        # 表头那行本身就带"补齐"两个字,所以只能断言这一行没有具体数字。
        assert "根" not in rendered.split("\n")[1]

    def test_it_does_not_claim_full_repair_when_bars_remain(self) -> None:
        """交易所当时可能确实没有那段数据 —— 不能把"补不上"说成"补齐了"。"""
        rendered = render_gap_fill([
            GapFillResult(
                symbol="SOL/USDT:USDT", interval="1h",
                gaps_before=3, missing_before=50, gaps_after=1, missing_after=20,
            )
        ])
        assert "仍缺 20 根" in rendered
        assert "已全部补齐" not in rendered
