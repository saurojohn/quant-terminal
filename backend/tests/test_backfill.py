"""历史数据回填服务测试(Task 6)。

需要 docker-compose 的 postgres 正在运行且已跑过 `alembic upgrade head`
(幂等性必须在真实数据库上验证——它靠的是主键 + ON CONFLICT,用假仓储
测出来的"幂等"证明不了任何事)。

交易所侧用假适配器,不打真实网络。
"""

import asyncio
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import ClassVar

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.domain.instruments import Instrument, MarginTier
from app.domain.market_data import FundingRate, Kline, MarkPrice, OpenInterestPoint, Trade
from app.exchanges.base import ExchangeAdapter
from app.exchanges.retention import NO_LIMIT, DataKind, RetentionWindow
from app.models.market_data import FundingRate as FundingRateRow
from app.models.market_data import Kline as KlineRow
from app.models.market_data import OpenInterest as OpenInterestRow
from app.repositories.instrument import InstrumentRepository
from app.services.backfill import MAX_PAGES, BackfillService

NOW = datetime(2026, 8, 6, tzinfo=UTC)


DEFAULT_LISTED_AT = datetime(2020, 1, 1, tzinfo=UTC)


def make_instrument(
    symbol: str, exchange: str = "gateio", listed_at: datetime = DEFAULT_LISTED_AT
) -> Instrument:
    base = symbol.split("/")[0]
    return Instrument(
        id=0,
        exchange=exchange,
        symbol=symbol,
        raw_symbol=f"{base}_USDT",
        contract_type=ContractType.LINEAR_PERP,
        base=base,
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
        listed_at=listed_at,
        delisted_at=None,
    )


def make_klines(start: datetime, count: int, step_hours: int = 1) -> list[Kline]:
    return [
        Kline(
            open_time=start + timedelta(hours=i * step_hours),
            open=Decimal(100 + i),
            high=Decimal(101 + i),
            low=Decimal(99 + i),
            close=Decimal(100 + i),
            volume=Decimal(10),
        )
        for i in range(count)
    ]


def with_page_placeholder(bars: list[Kline], step_hours: int = 1) -> list[Kline]:
    """在一页 K 线末尾补上交易所真实会给的那根占位。

    实测 Gate.io:分页响应的最后一位不是数据,是"下一根的空壳"——开高低收
    四价全等于上一根收盘、成交量 0,页多大都一样。这个假适配器过去只给
    干净的数据,于是"把页末当真数据存下来"这个缺陷在测试里完全看不见,
    库里因此攒了 78 根假线。假的要像真的,否则测试只是在自我确认。
    """
    if not bars:
        return []
    last = bars[-1]
    return [
        *bars,
        Kline(
            open_time=last.open_time + timedelta(hours=step_hours),
            open=last.close,
            high=last.close,
            low=last.close,
            close=last.close,
            volume=Decimal(0),
        ),
    ]


class FakeAdapter:
    """假交易所适配器。

    默认对任意 `since` 返回一批数据然后停止,便于隔离测试回填逻辑本身。
    """

    def __init__(
        self,
        symbols: Sequence[str] = ("BTC/USDT:USDT",),
        exchange: str = "gateio",
        klines_per_page: int = 5,
        pages: int = 1,
        retention_window: RetentionWindow = NO_LIMIT,
        fail_on: set[DataKind] | None = None,
        fail_symbols: set[str] | None = None,
        never_advance: bool = False,
        listed_at: datetime = DEFAULT_LISTED_AT,
    ) -> None:
        self.name = exchange
        self._symbols = list(symbols)
        self._klines_per_page = klines_per_page
        self._pages = pages
        self._retention = retention_window
        self._fail_on = fail_on or set()
        self._fail_symbols = fail_symbols or set()
        self._never_advance = never_advance
        self._listed_at = listed_at
        self.page_calls: dict[str, int] = {}

    async def fetch_instruments(self) -> list[Instrument]:
        return [make_instrument(s, self.name, self._listed_at) for s in self._symbols]

    async def fetch_margin_tiers(self, symbol: str) -> list[MarginTier]:
        return []

    def _page(self, key: str, since: datetime) -> list[Kline]:
        seen = self.page_calls.get(key, 0)
        self.page_calls[key] = seen + 1
        # 复刻 Gate.io 的真实行为:请求起点早于合约上市时返回**空页而非报错**。
        # 正是这个行为让"新上市合约静默回填 0 行"的 bug 得以藏身。
        if since < self._listed_at:
            return []
        if self._never_advance:
            # 交易所始终返回同一批 —— 游标不推进,回填必须察觉并停止。
            return with_page_placeholder(make_klines(since, self._klines_per_page))
        if seen >= self._pages:
            return []
        # `klines_per_page` 是**真数据**的条数;占位那根是额外附加的,和真实
        # 交易所一样。回填丢掉它之后落库的条数正好还是 `klines_per_page`。
        return with_page_placeholder(make_klines(since, self._klines_per_page))

    async def fetch_klines(
        self,
        symbol: str,
        interval: str,
        since: datetime | None = None,
        limit: int | None = None,
        until: datetime | None = None,
    ) -> list[Kline]:
        if DataKind.KLINE in self._fail_on or symbol in self._fail_symbols:
            raise RuntimeError("模拟的交易所故障")
        return self._page(f"kline:{symbol}:{interval}", since or NOW)

    async def fetch_mark_price_klines(
        self,
        symbol: str,
        interval: str,
        since: datetime | None = None,
        limit: int | None = None,
        until: datetime | None = None,
    ) -> list[Kline]:
        if DataKind.MARK_PRICE_KLINE in self._fail_on or symbol in self._fail_symbols:
            raise RuntimeError("模拟的交易所故障")
        return self._page(f"mark:{symbol}:{interval}", since or NOW)

    async def fetch_funding_history(
        self,
        symbol: str,
        since: datetime | None = None,
        limit: int | None = None,
        until: datetime | None = None,
    ) -> list[FundingRate]:
        if DataKind.FUNDING_RATE in self._fail_on or symbol in self._fail_symbols:
            raise RuntimeError("模拟的交易所故障")
        start = since or NOW
        key = f"funding:{symbol}"
        seen = self.page_calls.get(key, 0)
        self.page_calls[key] = seen + 1
        if seen >= self._pages:
            return []
        return [
            FundingRate(
                funding_time=start + timedelta(hours=8 * i), rate=Decimal("0.0001")
            )
            for i in range(self._klines_per_page)
        ]

    async def fetch_open_interest_history(
        self,
        symbol: str,
        interval: str,
        since: datetime | None = None,
        limit: int | None = None,
        until: datetime | None = None,
    ) -> list[OpenInterestPoint]:
        if DataKind.OPEN_INTEREST in self._fail_on or symbol in self._fail_symbols:
            raise RuntimeError("模拟的交易所故障")
        start = since or NOW
        key = f"oi:{symbol}"
        seen = self.page_calls.get(key, 0)
        self.page_calls[key] = seen + 1
        if seen >= self._pages:
            return []
        return [
            OpenInterestPoint(ts=start + timedelta(hours=i), oi=Decimal(1000 + i))
            for i in range(self._klines_per_page)
        ]

    def watch_trades(self, symbols: list[str]) -> AsyncIterator[tuple[str, Trade]]:
        raise NotImplementedError

    def watch_mark_price(
        self, symbols: list[str]
    ) -> AsyncIterator[tuple[str, MarkPrice]]:
        raise NotImplementedError

    def watch_klines(
        self, symbols: list[str], interval: str
    ) -> AsyncIterator[tuple[str, Kline]]:
        raise NotImplementedError

    def retention(self, kind: DataKind, interval: str | None = None) -> RetentionWindow:
        return self._retention

    def round_price(self, symbol: str, price: Decimal) -> Decimal:
        return price

    def round_qty(self, symbol: str, qty: Decimal) -> Decimal:
        return qty

    def to_contracts(self, symbol: str, qty: Decimal) -> Decimal:
        return qty

    def from_contracts(self, symbol: str, contracts: Decimal) -> Decimal:
        return contracts

    def maintenance_margin(self, symbol: str, notional: Decimal) -> Decimal:
        return Decimal(0)

    def fee_rates(self, symbol: str) -> tuple[Decimal, Decimal]:
        return Decimal(0), Decimal(0)

    async def close(self) -> None:
        pass


SINCE = datetime(2026, 8, 1, tzinfo=UTC)


async def _count(session: AsyncSession, model: type) -> int:
    result = await session.execute(select(func.count()).select_from(model))
    return int(result.scalar_one())


class TestIdempotency:
    """幂等在真实数据库上验证——它靠主键 + ON CONFLICT,假仓储证明不了。"""

    async def test_second_run_inserts_nothing_new(self, db_session: AsyncSession) -> None:
        adapter = FakeAdapter()
        service = BackfillService(adapter, db_session)

        first = await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h"])
        before = await _count(db_session, KlineRow)

        # 重置分页游标,让第二次跑拉取完全相同的数据。
        adapter.page_calls.clear()
        second = await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h"])
        after = await _count(db_session, KlineRow)

        assert first.total_inserted > 0
        assert second.total_inserted == 0, "重复回填不应新增任何行"
        assert before == after

    async def test_second_run_still_fetches_but_discards(
        self, db_session: AsyncSession
    ) -> None:
        """幂等发生在写入层,不是靠跳过拉取——所以 fetched > 0 而 inserted == 0。

        这个区分很重要:若某天 inserted 恒等于 fetched,说明 ON CONFLICT
        没生效,重复数据正在悄悄堆积。
        """
        adapter = FakeAdapter()
        service = BackfillService(adapter, db_session)
        await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h"])

        adapter.page_calls.clear()
        report = await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h"])

        kline_datasets = [
            d for s in report.symbols for d in s.datasets if d.kind is DataKind.KLINE
        ]
        assert all(d.fetched > 0 for d in kline_datasets)
        assert all(d.inserted == 0 for d in kline_datasets)

    async def test_all_four_data_kinds_are_idempotent(
        self, db_session: AsyncSession
    ) -> None:
        adapter = FakeAdapter()
        service = BackfillService(adapter, db_session)
        await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h"])
        counts_before = {
            model: await _count(db_session, model)
            for model in (KlineRow, FundingRateRow, OpenInterestRow)
        }

        adapter.page_calls.clear()
        await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h"])

        for model, before in counts_before.items():
            assert await _count(db_session, model) == before, f"{model.__name__} 出现重复行"


class TestRetentionClamping:
    """交易所保留期的钳制必须**可见**——用户要 2024 却只拿到 2026,不能悄悄发生。"""

    async def test_clamps_since_to_retention_window(self, db_session: AsyncSession) -> None:
        window = RetentionWindow(limit=timedelta(days=180), reason="测试用 180 天限制")
        adapter = FakeAdapter(retention_window=window)
        service = BackfillService(adapter, db_session)

        requested = datetime(2024, 1, 1, tzinfo=UTC)
        report = await service.run(
            ["BTC/USDT:USDT"], requested, intervals=["1h"], now=NOW
        )

        dataset = report.symbols[0].datasets[0]
        assert dataset.clamped is True
        assert dataset.requested_since == requested
        assert dataset.effective_since == NOW - timedelta(days=180)

    async def test_clamp_reason_is_recorded(self, db_session: AsyncSession) -> None:
        window = RetentionWindow(limit=timedelta(days=180), reason="Gate.io 限制 180 天")
        service = BackfillService(FakeAdapter(retention_window=window), db_session)
        report = await service.run(
            ["BTC/USDT:USDT"], datetime(2024, 1, 1, tzinfo=UTC), intervals=["1h"], now=NOW
        )
        assert "180" in (report.symbols[0].datasets[0].clamp_reason or "")

    async def test_no_clamp_when_within_window(self, db_session: AsyncSession) -> None:
        window = RetentionWindow(limit=timedelta(days=180), reason="180 天")
        service = BackfillService(FakeAdapter(retention_window=window), db_session)
        report = await service.run(
            ["BTC/USDT:USDT"], NOW - timedelta(days=10), intervals=["1h"], now=NOW
        )
        assert report.symbols[0].datasets[0].clamped is False

    async def test_clamped_datasets_surface_in_report(
        self, db_session: AsyncSession
    ) -> None:
        window = RetentionWindow(limit=timedelta(days=180), reason="180 天")
        service = BackfillService(FakeAdapter(retention_window=window), db_session)
        report = await service.run(
            ["BTC/USDT:USDT"], datetime(2024, 1, 1, tzinfo=UTC), intervals=["1h"], now=NOW
        )
        assert report.clamped_datasets
        assert "钳制" in report.render()


class TestNewlyListedContracts:
    """回归测试:新上市合约曾经静默回填出 0 行。

    实测场景:CXMT 上市仅 21 天,但保留期钳制把起点算成 416 天前。
    Gate.io 对上市前的区间返回**空页而非报错**,分页循环见空即退出,
    永远到不了真正有数据的时段——报告显示"✓ 成功,0 行",最危险的那种失败。
    """

    async def test_clamps_to_listing_date(self, db_session: AsyncSession) -> None:
        listed_at = NOW - timedelta(days=21)
        adapter = FakeAdapter(listed_at=listed_at)
        service = BackfillService(adapter, db_session)

        report = await service.run(
            ["BTC/USDT:USDT"], NOW - timedelta(days=400), intervals=["1h"], now=NOW
        )

        dataset = report.symbols[0].datasets[0]
        assert dataset.effective_since == listed_at

    async def test_newly_listed_contract_actually_gets_data(
        self, db_session: AsyncSession
    ) -> None:
        """最关键的一条:结果不能是"成功但 0 行"。"""
        adapter = FakeAdapter(listed_at=NOW - timedelta(days=21))
        service = BackfillService(adapter, db_session)

        report = await service.run(
            ["BTC/USDT:USDT"], NOW - timedelta(days=400), intervals=["1h"], now=NOW
        )

        assert report.symbols[0].ok
        assert report.total_inserted > 0, "新上市合约回填出 0 行 —— 起点未钳制到上市时间"

    async def test_listing_clamp_does_not_override_later_request(
        self, db_session: AsyncSession
    ) -> None:
        """请求起点晚于上市时,应当尊重请求,不要倒回上市日。"""
        adapter = FakeAdapter(listed_at=NOW - timedelta(days=400))
        service = BackfillService(adapter, db_session)
        requested = NOW - timedelta(days=10)

        report = await service.run(
            ["BTC/USDT:USDT"], requested, intervals=["1h"], now=NOW
        )
        assert report.symbols[0].datasets[0].effective_since == requested


class TestPerSymbolFailureIsolation:
    """一个合约失败不能拖垮整批 —— 这是回填服务的核心契约。"""

    async def test_one_failing_symbol_does_not_block_others(
        self, db_session: AsyncSession
    ) -> None:
        adapter = FakeAdapter(
            symbols=["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"],
            fail_symbols={"ETH/USDT:USDT"},
        )
        service = BackfillService(adapter, db_session)

        report = await service.run(
            ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"], SINCE, intervals=["1h"]
        )

        by_symbol = {s.symbol: s for s in report.symbols}
        assert by_symbol["BTC/USDT:USDT"].ok
        assert by_symbol["SOL/USDT:USDT"].ok
        assert not by_symbol["ETH/USDT:USDT"].ok
        assert report.total_inserted > 0, "健康的合约仍应写入数据"

    async def test_one_failing_data_kind_does_not_block_others(
        self, db_session: AsyncSession
    ) -> None:
        """资金费率拉取失败,不应连累同一合约的 K 线。"""
        adapter = FakeAdapter(fail_on={DataKind.FUNDING_RATE})
        service = BackfillService(adapter, db_session)

        report = await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h"])

        by_kind = {d.kind: d for d in report.symbols[0].datasets}
        assert by_kind[DataKind.FUNDING_RATE].error is not None
        assert by_kind[DataKind.KLINE].ok
        assert by_kind[DataKind.KLINE].inserted > 0

    async def test_unknown_symbol_reported_not_raised(
        self, db_session: AsyncSession
    ) -> None:
        service = BackfillService(FakeAdapter(symbols=["BTC/USDT:USDT"]), db_session)
        report = await service.run(
            ["BTC/USDT:USDT", "NOPE/USDT:USDT"], SINCE, intervals=["1h"]
        )
        by_symbol = {s.symbol: s for s in report.symbols}
        assert by_symbol["BTC/USDT:USDT"].ok
        assert "不存在" in (by_symbol["NOPE/USDT:USDT"].error or "")

    async def test_failure_rolls_back_without_poisoning_session(
        self, db_session: AsyncSession
    ) -> None:
        """失败的那一类数据回滚后,后续写入仍要能提交——
        否则一次失败会让整个 session 不可用,变相退化成"全批失败"。"""
        adapter = FakeAdapter(fail_on={DataKind.MARK_PRICE_KLINE})
        service = BackfillService(adapter, db_session)
        report = await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h"])

        by_kind = {d.kind: d for d in report.symbols[0].datasets}
        assert by_kind[DataKind.MARK_PRICE_KLINE].error is not None
        # 标记价在 K 线之后拉取,它失败后资金费率仍应成功写入。
        assert by_kind[DataKind.FUNDING_RATE].inserted > 0


class TestPagination:
    async def test_follows_pages_until_exhausted(self, db_session: AsyncSession) -> None:
        adapter = FakeAdapter(klines_per_page=5, pages=3)
        service = BackfillService(adapter, db_session)
        report = await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h"])

        kline = next(d for d in report.symbols[0].datasets if d.kind is DataKind.KLINE)
        assert kline.fetched == 15

    async def test_stops_when_cursor_does_not_advance(
        self, db_session: AsyncSession
    ) -> None:
        """交易所重复返回同一批时必须停止,否则会原地打转直到撞上分页上限。"""
        adapter = FakeAdapter(never_advance=True, klines_per_page=1)
        service = BackfillService(adapter, db_session)
        report = await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h"])

        kline = next(d for d in report.symbols[0].datasets if d.kind is DataKind.KLINE)
        assert kline.truncated_by_page_limit is False
        assert adapter.page_calls["kline:BTC/USDT:USDT:1h"] < MAX_PAGES

    async def test_empty_first_page_is_not_an_error(self, db_session: AsyncSession) -> None:
        adapter = FakeAdapter(pages=0)
        service = BackfillService(adapter, db_session)
        report = await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h"])
        assert report.symbols[0].ok
        assert report.total_inserted == 0


class TestIntervals:
    async def test_backfills_each_requested_interval(
        self, db_session: AsyncSession
    ) -> None:
        service = BackfillService(FakeAdapter(), db_session)
        report = await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h", "1d"])

        kline_intervals = {
            d.interval for d in report.symbols[0].datasets if d.kind is DataKind.KLINE
        }
        assert kline_intervals == {"1h", "1d"}

    async def test_open_interest_can_be_skipped(self, db_session: AsyncSession) -> None:
        service = BackfillService(FakeAdapter(), db_session)
        report = await service.run(
            ["BTC/USDT:USDT"], SINCE, intervals=["1h"], include_open_interest=False
        )
        kinds = {d.kind for d in report.symbols[0].datasets}
        assert DataKind.OPEN_INTEREST not in kinds

    async def test_all_four_kinds_covered_by_default(
        self, db_session: AsyncSession
    ) -> None:
        service = BackfillService(FakeAdapter(), db_session)
        report = await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h"])
        assert {d.kind for d in report.symbols[0].datasets} == set(DataKind)


class TestReport:
    async def test_records_elapsed_time(self, db_session: AsyncSession) -> None:
        service = BackfillService(FakeAdapter(), db_session)
        report = await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h"])
        assert report.elapsed_seconds >= 0

    async def test_render_lists_failures_separately(
        self, db_session: AsyncSession
    ) -> None:
        adapter = FakeAdapter(
            symbols=["BTC/USDT:USDT", "ETH/USDT:USDT"], fail_symbols={"ETH/USDT:USDT"}
        )
        service = BackfillService(adapter, db_session)
        report = await service.run(
            ["BTC/USDT:USDT", "ETH/USDT:USDT"], SINCE, intervals=["1h"]
        )
        rendered = report.render()
        assert "ETH/USDT:USDT" in rendered
        assert "个合约有失败项" in rendered

    async def test_instruments_are_persisted(self, db_session: AsyncSession) -> None:
        """行情表以 instrument_id 为外键,合约必须先落库。"""
        from app.models.instrument import Instrument as InstrumentRow

        service = BackfillService(FakeAdapter(), db_session)
        await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h"])

        result = await db_session.execute(
            select(InstrumentRow).where(InstrumentRow.symbol == "BTC/USDT:USDT")
        )
        instrument = result.scalar_one()
        assert instrument.exchange == "gateio"
        assert instrument.contract_size == Decimal("0.0001")


def test_fake_adapter_satisfies_protocol() -> None:
    """假适配器必须真的满足 ExchangeAdapter 协议。

    这条断言由 mypy 静态校验(不是运行时的 isinstance)。它抓到过一次真实
    错误:替身的 `watch_*` 返回 `object` 而非 `AsyncIterator`。若不校验,
    测试验证的就是一个虚构的接口——协议怎么变,测试都照样"通过"。
    """
    adapter: ExchangeAdapter = FakeAdapter()
    assert adapter.name == "gateio"


class _ConcurrencyTrackingAdapter(FakeAdapter):
    """代码审查发现:`run()` 曾经对多个合约完全顺序执行,大标的池回填
    耗时线性叠加。这个替身在每次 `fetch_klines` 里睡一小会儿并记录同时
    在跑的调用数——用真实的时间重叠 + 峰值并发数来证明"有界并发"这四个
    字不是纸面上的参数,而是真的生效了(重叠证明真的并发,峰值不超过
    `concurrency` 证明"有界")。
    """

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.in_flight = 0
        self.max_in_flight = 0
        self._lock = asyncio.Lock()

    async def fetch_klines(
        self,
        symbol: str,
        interval: str,
        since: datetime | None = None,
        limit: int | None = None,
        until: datetime | None = None,
    ) -> list[Kline]:
        async with self._lock:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(0.05)
            return await super().fetch_klines(symbol, interval, since, limit, until)
        finally:
            async with self._lock:
                self.in_flight -= 1


class TestConcurrentBackfill:
    """`sessionmaker` 参数打开的有界并发路径——每个并发任务用独立 session,
    不共享 `AsyncSession`(它不是并发安全的)。用真实的独立数据库连接验证,
    不是靠假仓储断言"应该没问题"。

    **不能用 `db_session` fixture 做这里的主 session。** 第一次实测直接
    踩了这个坑:`db_session` 靠 `join_transaction_mode="create_savepoint"`
    实现"测试结束自动回滚",合约行的 `commit()` 因此只落到 SAVEPOINT,
    从未真正对其他连接可见——并发 worker 各自开的独立连接尝试写外键指向
    这个"合约"的 K 线行时,Postgres 会阻塞等待那笔看不见的插入结束,而
    `db_session` 又要等并发 worker 跑完才能继续,变成真实的死锁,测试直接
    卡死(120s 超时)。生产环境不会有这个问题——`get_sessionmaker()` 产出
    的 session 每次 `commit()` 都是真提交——这纯粹是测试夹具的产物,不是
    被测代码的 bug。修复:主 session 也用同一个真实、独立提交的
    `sessionmaker`,不借用 `db_session`。
    """

    SYMBOLS: ClassVar[list[str]] = [
        "QTCONC1/USDT:USDT", "QTCONC2/USDT:USDT", "QTCONC3/USDT:USDT", "QTCONC4/USDT:USDT",
    ]

    def _real_sessionmaker(self) -> async_sessionmaker[AsyncSession]:
        import sys
        from pathlib import Path

        sys.path.insert(0, str(Path(__file__).parent))
        from conftest import _test_dsn

        self._engine = create_async_engine(_test_dsn())
        return async_sessionmaker(self._engine, expire_on_commit=False)

    async def _cleanup(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        """真实提交不受任何 fixture 回滚保护,手动清理——依赖 `instruments`
        到四张行情表的 `ON DELETE CASCADE`,删合约连带清掉它的 K 线/
        资金费/持仓量。"""
        from app.models.instrument import Instrument as InstrumentRow

        async with sessionmaker() as session:
            await session.execute(
                InstrumentRow.__table__.delete().where(InstrumentRow.symbol.in_(self.SYMBOLS))
            )
            await session.commit()
        await self._engine.dispose()

    async def test_bounded_concurrency_actually_overlaps_and_respects_the_cap(self) -> None:
        sessionmaker = self._real_sessionmaker()
        adapter = _ConcurrencyTrackingAdapter(symbols=self.SYMBOLS)

        try:
            async with sessionmaker() as primary_session:
                service = BackfillService(adapter, primary_session)
                report = await service.run(
                    self.SYMBOLS, SINCE, intervals=["1h"],
                    sessionmaker=sessionmaker, concurrency=2,
                )
        finally:
            await self._cleanup(sessionmaker)

        assert len(report.symbols) == 4
        assert all(s.ok for s in report.symbols), [s.error for s in report.symbols]
        assert report.total_inserted > 0
        # 真的重叠过(不是伪装成并发的顺序执行)。
        assert adapter.max_in_flight >= 2
        # 但没有超过 concurrency=2 这个上限——"有界"不是嘴上说说。
        assert adapter.max_in_flight <= 2

    async def test_results_are_correct_and_independent_of_completion_order(self) -> None:
        """并发路径的结果要和顺序路径完全一致,不能因为并发就漏合约、
        错配 instrument_id,或者互相踩踏对方的数据。"""
        sessionmaker = self._real_sessionmaker()
        adapter = FakeAdapter(symbols=self.SYMBOLS, fail_symbols={"QTCONC3/USDT:USDT"})

        try:
            async with sessionmaker() as primary_session:
                service = BackfillService(adapter, primary_session)
                report = await service.run(
                    self.SYMBOLS, SINCE, intervals=["1h"],
                    sessionmaker=sessionmaker, concurrency=3,
                )
        finally:
            await self._cleanup(sessionmaker)

        by_symbol = {s.symbol: s for s in report.symbols}
        assert by_symbol["QTCONC1/USDT:USDT"].ok
        assert by_symbol["QTCONC2/USDT:USDT"].ok
        assert by_symbol["QTCONC4/USDT:USDT"].ok
        assert not by_symbol["QTCONC3/USDT:USDT"].ok
        for symbol in ("QTCONC1/USDT:USDT", "QTCONC2/USDT:USDT", "QTCONC4/USDT:USDT"):
            kline = next(d for d in by_symbol[symbol].datasets if d.kind is DataKind.KLINE)
            assert kline.inserted > 0


class _NewestSliceAdapter(FakeAdapter):
    """模拟 Bybit 持仓量端点的真实行为(实测,2026-08-16)。

    区间宽于它的单次上限时,**返回最新的一段而不是最旧的一段**,而且无视
    调用方传的 `limit`(实测 limit=1000 也只给 200 条)。给了 `until` 就老老
    实实只返回窗口内的数据。

    另外三家(Gate.io/Binance/OKX)返回的都是最旧一段——分页循环最初就是
    照那个方向写的,所以这个 fake 存在的意义是把"另一个方向"钉住。
    """

    CAP = 200
    """交易所单次最多给这么多条,与调用方传的 limit 无关。"""

    def __init__(self, *args: object, total_hours: int = 4800, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        # 一段连续的历史:从 total_hours 小时前一直到现在,每小时一个点。
        self.origin = NOW - timedelta(hours=total_hours)
        self.total_hours = total_hours
        self.requests: list[tuple[datetime, datetime | None]] = []

    async def fetch_open_interest_history(
        self,
        symbol: str,
        interval: str,
        since: datetime | None = None,
        limit: int | None = None,
        until: datetime | None = None,
    ) -> list[OpenInterestPoint]:
        start = since or self.origin
        self.requests.append((start, until))

        end = until if until is not None else NOW
        first_i = max(0, int((start - self.origin).total_seconds() // 3600))
        last_i = min(self.total_hours, int((end - self.origin).total_seconds() // 3600))
        indices = list(range(first_i, last_i))
        if not indices:
            return []
        # **关键差异**:超出上限时保留的是最新那一段(尾部),不是最旧那一段。
        if len(indices) > self.CAP:
            indices = indices[-self.CAP :]
        return [
            OpenInterestPoint(ts=self.origin + timedelta(hours=i), oi=Decimal(1000 + i))
            for i in indices
        ]


class TestNewestSlicePaging:
    """回归:交易所返回"最新一段"时,分页不能把中间的历史静默跳过。

    没有这层保护时的实际后果(实测 Bybit):请求 200 天 → 只拿到最近 8 天 →
    游标一步跳到现在 → 循环结束 → 报告显示"成功"。**不报错、不留痕,只是
    数据少了 96%。**
    """

    async def test_full_history_is_fetched_not_just_the_latest_slice(
        self, db_session: AsyncSession
    ) -> None:
        adapter = _NewestSliceAdapter(total_hours=1000)
        service = BackfillService(adapter, db_session)

        report = await service.run(
            ["BTC/USDT:USDT"], adapter.origin, intervals=["1h"], include_open_interest=True
        )

        oi = next(
            d
            for s in report.symbols
            for d in s.datasets
            if d.kind is DataKind.OPEN_INTEREST
        )
        assert oi.error is None
        # 1000 个点,单次上限 200 —— 必须分多页取全,而不是只拿最后 200 个。
        assert oi.fetched >= 1000, f"只拉到 {oi.fetched} 条,历史被跳过了"

    async def test_it_switches_to_an_explicit_window_after_detecting_the_skip(
        self, db_session: AsyncSession
    ) -> None:
        """第一次请求不带 until(绝大多数交易所不需要);发现开头被跳过之后
        才改用显式窗口,并且宽度取自交易所刚刚返回的条数,不是硬编码常量。"""
        adapter = _NewestSliceAdapter(total_hours=1000)
        service = BackfillService(adapter, db_session)

        await service.run(
            ["BTC/USDT:USDT"], adapter.origin, intervals=["1h"], include_open_interest=True
        )

        assert adapter.requests[0][1] is None, "第一次不该预设窗口"
        assert adapter.requests[1][1] is not None, "察觉跳过后应当收窄窗口"
        width = adapter.requests[1][1] - adapter.requests[1][0]
        assert width == timedelta(hours=_NewestSliceAdapter.CAP), (
            "窗口宽度应当等于交易所刚刚返回的条数 × 步长"
        )

    async def test_the_ordinary_oldest_first_exchange_never_narrows_the_window(
        self, db_session: AsyncSession
    ) -> None:
        """另外三家返回最旧一段,不该被这条补救逻辑波及——多传一个 until
        会平白限制它们本来就正确的分页。"""
        adapter = FakeAdapter(pages=2)
        service = BackfillService(adapter, db_session)

        report = await service.run(
            ["BTC/USDT:USDT"], SINCE, intervals=["1h"], include_open_interest=True
        )
        assert all(d.error is None for s in report.symbols for d in s.datasets)


class _FundingOnFixedSlotsAdapter(FakeAdapter):
    """资金费率**只在固定的 8 小时刻度上结算**(00:00 / 08:00 / 16:00 UTC),
    真实交易所就是这样。

    此前所有资金费率测试用的假适配器都是"从你给的 `since` 那一刻开始返回",
    而现实里从任意时刻起算,下一次结算可能在几小时之后 —— 这个差别正是
    那个 bug 藏身的地方,所以它一直没被测出来。
    """

    SLOT_HOURS = 8
    CAP = 90

    def __init__(self, total_slots: int = 300) -> None:
        super().__init__()
        self.origin = datetime(2026, 3, 1, tzinfo=UTC)
        self._total = total_slots
        self.funding_requests: list[tuple[datetime | None, datetime | None]] = []

    async def fetch_funding_history(
        self,
        symbol: str,
        since: datetime | None = None,
        limit: int | None = None,
        until: datetime | None = None,
    ) -> list[FundingRate]:
        self.funding_requests.append((since, until))
        start = since or self.origin
        rows = [
            FundingRate(
                funding_time=self.origin + timedelta(hours=self.SLOT_HOURS * i),
                rate=Decimal("0.0001"),
            )
            for i in range(self._total)
        ]
        window = [r for r in rows if r.funding_time >= start]
        if until is not None:
            window = [r for r in window if r.funding_time <= until]
        return window[: self.CAP]


class TestFundingRatePagingOnFixedSlots:
    """回归:资金费率的回填曾经一行都取不到,而报告显示"✓ 成功"。

    **根因**:`_step` 对资金费率取的是 1 秒的游标推进量(资金费按合约
    1h/4h/8h 不等,没有固定周期),但有两处把它当成了"点间距"用:

    1. "交易所是不是跳过了窗口开头"的判据 `batch[0] > cursor + step` ——
       容差 1 秒,而从任意时刻起算下一次结算本来就可能在几小时后,于是
       **几乎每次都误判**;
    2. 误判后收窄的窗口宽度 `len(batch) * step` —— 90 条就是 **90 秒**,
       这么窄的窗口里一次结算都没有,每页都空,分页当场结束。

    **实测后果**:gateio 上 10 个合约的资金费率一行都没有,报告显示
    "拉取 0 / 新增 0";而直接问交易所同一合约同一段时间,它返回 90 行。
    修好之后同一条命令实测回填了 **540 行**。
    """

    async def test_it_actually_fetches_funding_rows(
        self, db_session: AsyncSession
    ) -> None:
        adapter = _FundingOnFixedSlotsAdapter(total_slots=300)
        service = BackfillService(adapter, db_session)

        # 起点故意不落在结算刻度上——真实调用几乎总是这样。
        since = adapter.origin + timedelta(hours=3, minutes=27)
        report = await service.run(["BTC/USDT:USDT"], since, intervals=["1h"])

        funding = next(
            d for s in report.symbols for d in s.datasets if d.kind is DataKind.FUNDING_RATE
        )
        assert funding.error is None
        # 修复前这里是 0。
        assert funding.fetched > 0, "一行都没取到 —— 分页在第一页就断了"
        assert funding.inserted > 200, f"只入库 {funding.inserted} 行,历史被跳过了"

    async def test_it_does_not_narrow_the_window_to_seconds(
        self, db_session: AsyncSession
    ) -> None:
        """窗口宽度必须来自**这一页实际的点间距**,不是游标步长。
        90 条 × 1 秒 = 90 秒的窗口里一次结算都没有。"""
        adapter = _FundingOnFixedSlotsAdapter(total_slots=300)
        service = BackfillService(adapter, db_session)

        await service.run(
            ["BTC/USDT:USDT"], adapter.origin + timedelta(hours=3), intervals=["1h"]
        )

        windows = [
            until - since
            for since, until in adapter.funding_requests
            if since is not None and until is not None
        ]
        for width in windows:
            assert width > timedelta(hours=1), f"窗口只有 {width},里面一次结算都没有"


class TestEmptyDatasetsAreCalledOut:
    """回归:`拉取 0 / 新增 0` 此前和真正的成功长得一模一样。

    报告只区分「抛了异常」和「没抛异常」:前者 ✗,后者一律 ✓。资金费率的
    分页 bug 就藏在这个缝里——它整整半年一行都没取到,报告每次都写着
    "✓ 成功",直到有人手工去问交易所才发现。

    **这一条是那个 bug 的元层面修复**:下一个同类问题应该由报告自己喊出来,
    而不是等人去手工对账。
    """

    async def test_a_dataset_that_fetched_nothing_is_flagged(
        self, db_session: AsyncSession
    ) -> None:
        adapter = FakeAdapter(pages=0)  # 每一类都返回空
        service = BackfillService(adapter, db_session)

        report = await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h"])

        assert report.empty_datasets, "一条都没拉到,却没有被单独点名"
        rendered = report.render()
        assert "一条都没拉到" in rendered
        assert "∅" in rendered

    async def test_a_normal_backfill_is_not_flagged(
        self, db_session: AsyncSession
    ) -> None:
        adapter = FakeAdapter(pages=1)
        service = BackfillService(adapter, db_session)

        report = await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h"])

        assert report.empty_datasets == []
        assert "一条都没拉到" not in report.render()

    async def test_re_running_an_up_to_date_backfill_is_not_flagged(
        self, db_session: AsyncSession
    ) -> None:
        """**判据是「拉取 0」,不是「新增 0」。** 重复回填时 `新增 0` 是幂等的
        正常表现,把它也报出来会让这条警告立刻变成噪声。"""
        await BackfillService(FakeAdapter(pages=1), db_session).run(
            ["BTC/USDT:USDT"], SINCE, intervals=["1h"]
        )
        # **换一个全新的适配器**:FakeAdapter 记着翻页状态,同一个实例第二次
        # 只会返回空——那是假适配器的人为行为。真交易所会把同一批再给一遍
        # (实测 ADA 第二次回填:拉取 4,317 / 新增 0)。
        again = await BackfillService(FakeAdapter(pages=1), db_session).run(
            ["BTC/USDT:USDT"], SINCE, intervals=["1h"]
        )

        assert again.total_inserted == 0, "第二次不该有新增(幂等)"
        assert again.empty_datasets == [], "幂等的重复回填不是异常"

    async def test_a_short_window_with_no_data_is_not_flagged(
        self, db_session: AsyncSession
    ) -> None:
        """刚上市的合约、或者只请求了几个小时的窗口,拉到 0 条是正常的。"""
        adapter = FakeAdapter(pages=0)
        service = BackfillService(adapter, db_session)

        # 必须用真实的当下:窗口宽度是「本次回填开始的时刻 − 实际起点」,
        # 而 NOW 是一个写死的常量,拿它算出来的窗口有几十天宽。
        report = await service.run(
            ["BTC/USDT:USDT"], datetime.now(UTC) - timedelta(hours=2), intervals=["1h"]
        )

        assert report.empty_datasets == []


class TestDelistingIsRecorded:
    """回填顺手把"交易所列表里已经没有它了"记成一条带时间的下架。

    **不做的话,库里只会有"今天还活着"的合约**,每一次回测都隐含着"我当初
    就知道哪些币能活下来"——生存者偏差,在任何指标上都看不出来。

    实测发现的状态:引擎侧 `Listing.delisted_at` → `DelistingEvent` →
    `_force_close` 整条链路都在、还有测试覆盖,但适配器把 `delisted_at` 写死
    成 None、库里 21 个合约全是 trading —— **那条链路在生产中从来没被执行过。**
    """

    async def test_a_symbol_that_vanished_is_marked_delisted(
        self, db_session: AsyncSession
    ) -> None:
        repo = InstrumentRepository(db_session)
        # 先让库里有两个合约。
        await BackfillService(
            FakeAdapter(symbols=("BTC/USDT:USDT", "DEAD/USDT:USDT")), db_session
        ).run(["BTC/USDT:USDT", "DEAD/USDT:USDT"], SINCE, intervals=["1h"])

        # 交易所这次只返回一个 —— 另一个下架了。
        report = await BackfillService(
            FakeAdapter(symbols=("BTC/USDT:USDT",)), db_session
        ).run(["BTC/USDT:USDT"], SINCE, intervals=["1h"])

        assert [s for s, _ in report.delistings] == ["DEAD/USDT:USDT"]
        assert "已标记为下架" in report.render()

        dead = await repo.get_by_symbol("gateio", "DEAD/USDT:USDT")
        assert dead is not None
        assert dead.status is InstrumentStatus.DELISTED
        assert dead.delisted_at is not None

    async def test_a_normal_run_marks_nothing(self, db_session: AsyncSession) -> None:
        await BackfillService(FakeAdapter(), db_session).run(
            ["BTC/USDT:USDT"], SINCE, intervals=["1h"]
        )
        report = await BackfillService(FakeAdapter(), db_session).run(
            ["BTC/USDT:USDT"], SINCE, intervals=["1h"]
        )
        assert report.delistings == []
        assert report.delisting_refused is None

    async def test_an_already_delisted_symbol_is_not_re_marked(
        self, db_session: AsyncSession
    ) -> None:
        """已经标过的不再重复标记 —— 否则每次回填都会把 `delisted_at` 往后
        推,而那个时刻本该是固定的历史事实。"""
        await BackfillService(
            FakeAdapter(symbols=("BTC/USDT:USDT", "DEAD/USDT:USDT")), db_session
        ).run(["BTC/USDT:USDT", "DEAD/USDT:USDT"], SINCE, intervals=["1h"])
        first = await BackfillService(FakeAdapter(symbols=("BTC/USDT:USDT",)), db_session).run(
            ["BTC/USDT:USDT"], SINCE, intervals=["1h"]
        )
        assert len(first.delistings) == 1

        again = await BackfillService(FakeAdapter(symbols=("BTC/USDT:USDT",)), db_session).run(
            ["BTC/USDT:USDT"], SINCE, intervals=["1h"]
        )
        assert again.delistings == [], "同一个合约被标了两次"


class TestUnclosedBarIsNeverStored:
    """回填**不能**把正在形成的那根 K 线写进历史表。

    交易所的 REST 会把当前这根半成品一起返回,而 `upsert_klines` 用的是
    `ON CONFLICT DO NOTHING`——一旦写进去,它就**永久冻结在半成品状态**,
    以后任何一次回填都不会再纠正。

    实测(2026-09-02):08:25 回填 BTC/USDT:USDT,08:00 那根存成
    `close=77287.00 / volume=696.18`;十分钟后交易所对同一根给出
    `close=77108.70 / volume=1190.58`,而重跑回填的报告是"拉取 33 / 新增 0",
    库里一字未变。`app/services/realtime.py::_store_if_closed` 一直守着这条
    不变量并称之为"最隐蔽的未来函数之一"——两条写同一张表的路径,规矩必须
    一样。
    """

    async def test_the_forming_bar_is_dropped_but_the_closed_ones_are_kept(
        self, db_session: AsyncSession
    ) -> None:
        adapter = FakeAdapter(klines_per_page=5)  # SINCE 起 5 根 1h 线:00:00…04:00
        service = BackfillService(adapter, db_session)

        # 04:00 那根要到 05:00 才收盘,此刻仍在形成中。
        now = SINCE + timedelta(hours=4, minutes=30)
        await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h"], now=now)

        rows = (
            await db_session.execute(
                KlineRow.__table__.select().order_by(KlineRow.open_time)
            )
        ).all()
        stored = [r.open_time for r in rows if r.interval == "1h"]
        assert stored == [SINCE + timedelta(hours=i) for i in range(4)], (
            "04:00 那根尚未收盘,不该落库;实际落库的是 "
            f"{[t.isoformat() for t in stored]}"
        )

    async def test_it_is_kept_once_it_has_actually_closed(
        self, db_session: AsyncSession
    ) -> None:
        """**反向那一半:不能把"丢掉未收盘"做成"永远少最后一根"。**

        同一批数据,`now` 推到 05:00 之后,那根就该正常入库——否则这个过滤
        会变成一个静默的数据缺口,比它要修的问题更难发现。
        """
        adapter = FakeAdapter(klines_per_page=5)
        service = BackfillService(adapter, db_session)

        now = SINCE + timedelta(hours=5, minutes=1)
        await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h"], now=now)

        rows = (await db_session.execute(KlineRow.__table__.select())).all()
        stored = sorted(r.open_time for r in rows if r.interval == "1h")
        assert stored == [SINCE + timedelta(hours=i) for i in range(5)]


class TestPageBoundaryPlaceholderIsNeverStored:
    """分页响应的**最后一根**是交易所给的占位,不是数据,不能落库。

    实测 Gate.io(2026-09-07),同一根 XRP/USDT:USDT 2025-09-18 02:00:

        取回来时排在第 1000 位(页末) → o=h=l=c=3.0917, volume=0
        取回来时排在第  999 位         → o=3.0918 h=3.0949 l=3.0789
                                         c=3.0938, volume=5557130
        页只有 10 根、它排在第 10 位   → 又变回 o=h=l=c=3.0917, volume=0

    页多大都一样:末位永远是"下一根的空壳"。

    **`closed_bars_only` 拦不住它** —— 它不是正在形成的那一根,而是一根
    早就收盘的历史线,只是被放在末位时被交易所换成了空壳。两个缺陷长得像,
    根因完全不同。

    后果被 `upsert_klines` 的 `ON CONFLICT DO NOTHING` 放大成永久性的:假线
    一旦落库就赢了,之后再怎么回填都改不回来。全量分页审计在库里找到 **78**
    根这样的线,横跨 2025-09 到 2026-09,分布在多条互相错开的 1000 小时格
    子上——每条格子对应一次历史回填,每翻一页留一根。
    """

    async def test_the_placeholder_bar_is_stored_with_its_real_values(
        self, db_session: AsyncSession
    ) -> None:
        adapter = FakeAdapter(klines_per_page=5, pages=3)
        service = BackfillService(adapter, db_session)
        # `now` 推到所有数据之后,免得"未收盘过滤"顺手挡掉末尾那根,
        # 那样这个测试就分不清是哪条规则在起作用了。
        await service.run(
            ["BTC/USDT:USDT"], SINCE, intervals=["1h"], now=SINCE + timedelta(days=30)
        )

        rows = [
            r
            for r in (
                await db_session.execute(
                    KlineRow.__table__.select().order_by(KlineRow.open_time)
                )
            ).all()
            if r.interval == "1h"
        ]
        assert rows, "一根都没落库,这个测试就什么也没验证"

        empty = [
            r
            for r in rows
            if r.volume == 0 and r.open == r.high == r.low == r.close
        ]
        assert not empty, (
            "库里出现了四价相同、成交量为 0 的线,说明页末的占位被当成数据存了:"
            f"{[r.open_time.isoformat() for r in empty]}"
        )

    async def test_the_boundary_bar_is_not_silently_skipped_either(
        self, db_session: AsyncSession
    ) -> None:
        """**反向那一半。**

        "丢掉页末"最容易做错的方向是做成"每页少一根"——数据不再是假的,
        而是有洞,比假线更难发现。页边界那根必须被下一页重取回来并入库,
        时间轴上不能缺任何一根。
        """
        adapter = FakeAdapter(klines_per_page=5, pages=3)
        service = BackfillService(adapter, db_session)
        await service.run(
            ["BTC/USDT:USDT"], SINCE, intervals=["1h"], now=SINCE + timedelta(days=30)
        )

        stored = sorted(
            r.open_time
            for r in (await db_session.execute(KlineRow.__table__.select())).all()
            if r.interval == "1h"
        )
        gaps = [
            (a, b)
            for a, b in pairwise(stored)
            if b - a != timedelta(hours=1)
        ]
        assert not gaps, (
            "页边界处出现了空洞,说明末位被丢掉之后没有重新取回来:"
            f"{[(a.isoformat(), b.isoformat()) for a, b in gaps]}"
        )


class TestZeroTiersAreCalledOutNotJustFailures:
    """档位"取回来是空的"必须和"拉取失败"一样被报出来。

    两者后果**完全相同**:内核在档位缺失时拒绝计算强平(`MissingMarginTiersError`),
    任何碰到这个合约的回测直接失败。但只有抛异常的那条路进了 `tier_errors`,
    返回空列表的那条路只在 `tiers_written` 里记个 0,汇总行上体现为"档数少了
    一点",没有人会看见。

    实测(2026-09-07):CXMT/USDT:USDT 在库里躺了近两个月零档位,直到 2026-08-31
    一次回测撞上去才暴露 —— 而交易所当时问一下就给 17 档。报告里少一行字,
    代价是两个月后才发现。
    """

    async def test_a_symbol_with_zero_tiers_is_named_in_the_report(
        self, db_session: AsyncSession
    ) -> None:
        adapter = FakeAdapter(symbols=("BTC/USDT:USDT",))  # 假适配器的档位就是空列表
        service = BackfillService(adapter, db_session)
        report = await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h"])

        assert report.symbols_without_tiers == ["BTC/USDT:USDT"], (
            "档位为空的合约没有被单独列出来;它会安静地待在库里,直到某次回测"
            f"撞上去才暴露。tiers_written={report.tiers_written}"
        )
        rendered = report.render()
        assert "BTC/USDT:USDT" in rendered and "取回来是空的" in rendered, (
            f"报告正文里没有提到零档位这件事:\n{rendered}"
        )

    async def test_a_symbol_with_real_tiers_is_not_flagged(
        self, db_session: AsyncSession
    ) -> None:
        """**反向那一半**:别把这个警告做成"永远都在响"。

        一个警告如果对每个合约都成立,它就等于不存在——这正是本会话反复
        踩到的"信号测的不是要测的东西"。
        """

        class _AdapterWithTiers(FakeAdapter):
            async def fetch_margin_tiers(self, symbol: str) -> list[MarginTier]:
                return [
                    MarginTier(
                        notional_floor=Decimal(0),
                        notional_cap=Decimal(5000),
                        maintenance_margin_rate=Decimal("0.01"),
                        maintenance_amount=Decimal(0),
                        max_leverage=50,
                    )
                ]

        adapter = _AdapterWithTiers(symbols=("BTC/USDT:USDT",))
        service = BackfillService(adapter, db_session)
        report = await service.run(["BTC/USDT:USDT"], SINCE, intervals=["1h"])

        assert report.tiers_written == {"BTC/USDT:USDT": 1}
        assert report.symbols_without_tiers == []
        assert "取回来是空的" not in report.render()
