"""历史数据回填服务(Task 6)。

回填四类时序数据:K线、标记价K线、资金费率、持仓量。

**三条设计原则:**

1. **钳制并如实报告,不静默截断。** 交易所有硬性保留期(Gate.io 的资金费率
   只有 180 天),用户要 2024-01-01 却只能拿到 2026-02 —— 这件事必须出现在
   报告里。见 `app/exchanges/retention.py`。

2. **按合约隔离失败。** 一个合约拉取失败不能拖垮整批。20 个合约里挂了 1 个,
   应该拿到 19 个的数据加一条明确的失败记录,而不是全军覆没。

3. **幂等靠数据库主键,不靠应用层判重。** 重复回填同一区间不产生重复行,
   见 `app/repositories/market_data.py`。
"""

import asyncio
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import pairwise

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.instruments import Instrument
from app.domain.market_data import FundingRate, Kline, OpenInterestPoint
from app.exchanges.base import ExchangeAdapter
from app.exchanges.retention import (
    INTERVAL_SECONDS,
    DataKind,
    closed_bars_only,
    drop_page_placeholder,
)
from app.repositories.instrument import InstrumentRepository
from app.repositories.market_data import MarketDataRepository
from app.services.delisting import StoredInstrument, detect_delistings

logger = logging.getLogger(__name__)

PAGE_LIMIT = 1000
"""单次请求拉取的条数。交易所普遍支持 1000,再大容易触发限频且收益递减。"""

MAX_PAGES = 10_000
"""单次回填的分页上限。

这是**跑飞保护**而非业务限制:若交易所返回的数据不推进时间游标(例如
始终返回同一批),循环会原地打转。触发上限时报告里会明确标注,
不会伪装成"回填完成"。
"""


@dataclass
class DatasetResult:
    """单个合约 × 单类数据的回填结果。"""

    kind: DataKind
    interval: str | None
    requested_since: datetime
    effective_since: datetime
    """经保留期钳制后的实际起点。"""

    clamped: bool
    """是否发生了钳制。**为真时必须让用户看见**——他要的区间没有完全拿到。"""

    clamp_reason: str | None
    fetched: int
    """从交易所拉到的条数。"""

    inserted: int
    """实际写入数据库的行数。重复回填时远小于 fetched,这正是幂等的体现。"""

    truncated_by_page_limit: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None

    def fetched_nothing_over(self, window: timedelta) -> bool:
        """这个数据集在一段**本该有数据的区间**上一条都没拉到。

        **这不是错误,但它和"成功"长得太像了。** 报告此前只区分「失败」和
        「成功」:抛异常的走 ✗,没抛异常的一律 ✓,哪怕 `拉取 0 / 新增 0`。
        资金费率的分页 bug 就藏在这里——它整整半年一行都没取到,报告每次
        都写着 `✓ 成功`,直到有人手工去问交易所才发现。

        判据故意保守:只在**区间够长**(默认一天以上)时才算异常。刚上市
        的合约、或者请求了一个几小时的窗口,拉到 0 条是正常的。
        """
        if self.error is not None or self.fetched > 0:
            return False
        return window >= timedelta(days=1)


@dataclass
class SymbolResult:
    symbol: str
    datasets: list[DatasetResult] = field(default_factory=list)
    error: str | None = None
    """合约级别的失败(如取不到合约元数据)。此时 datasets 可能为空。"""

    @property
    def ok(self) -> bool:
        return self.error is None and all(d.ok for d in self.datasets)


@dataclass
class BackfillReport:
    exchange: str
    started_at: datetime
    elapsed_seconds: float
    symbols: list[SymbolResult] = field(default_factory=list)

    tiers_written: dict[str, int] = field(default_factory=dict)
    """每个合约写入的维持保证金档数。"""

    delistings: list[tuple[str, datetime]] = field(default_factory=list)
    """本次识别出的下架合约及其停止交易的时刻。"""

    delisting_refused: str | None = None
    """拒绝做下架判定的原因(交易所列表看起来不完整)。**必须报出来**:
    否则"这次没标任何下架"和"这次根本没敢判"长得一模一样。"""

    tier_errors: list[str] = field(default_factory=list)
    """档位拉取失败的合约。

    **单列出来而不是混进 symbols 的错误里**:档位缺失不影响行情回填成功,
    但会让该合约在回测中完全不可用(内核拒绝在无档位时计算强平)。
    这是"数据看起来齐了、实际跑不了"的典型情形,必须单独显眼。
    """

    @property
    def total_inserted(self) -> int:
        return sum(d.inserted for s in self.symbols for d in s.datasets)

    @property
    def failed_symbols(self) -> list[SymbolResult]:
        return [s for s in self.symbols if not s.ok]

    @property
    def clamped_datasets(self) -> list[tuple[str, DatasetResult]]:
        return [(s.symbol, d) for s in self.symbols for d in s.datasets if d.clamped]

    @property
    def empty_datasets(self) -> list[tuple[str, DatasetResult]]:
        """在一段够长的区间上一条都没拉到的数据集。

        **单列出来,理由和 `tier_errors` 一样**:它不是错误(没抛异常),但它
        几乎总意味着出了问题——要么这个合约在交易所那边真的没有这类数据,
        要么我们的分页逻辑对它不成立。两种都需要人看一眼,而混在
        `拉取 0 / 新增 0` 那一行里没有人会看见。

        区间取"实际起点到本次回填开始的时刻"。
        """
        return [
            (s.symbol, d)
            for s in self.symbols
            for d in s.datasets
            if d.fetched_nothing_over(self.started_at - d.effective_since)
        ]

    @property
    def symbols_without_tiers(self) -> list[str]:
        """档位拉取**成功但返回空**的合约。

        理由和 `empty_datasets`、`tier_errors` 完全一样:它不抛异常,`tiers_written`
        里记的是 0,汇总行上只体现为"档数少了一点",没有人会看见。但零档位和
        拉取失败的后果是**同一个**——内核在档位缺失时拒绝计算强平,任何碰到这个
        合约的回测直接抛 `MissingMarginTiersError`。

        实测(2026-09-07):CXMT/USDT:USDT 在库里躺了近两个月零档位,直到一次
        回测撞上去才暴露;而交易所当时问一下就给 17 档。**报告里少一行字,
        代价是两个月后才发现。**
        """
        return sorted(sym for sym, n in self.tiers_written.items() if n == 0)

    def render(self) -> str:
        """人类可读的汇总报告。

        刻意把"钳制"和"失败"分开呈现:钳制不是错误(交易所就这么多数据),
        但它同样需要被看见——否则用户会以为自己拿到了完整区间。
        """
        lines = [
            f"回填报告 — {self.exchange}",
            f"开始于 {self.started_at.isoformat()},耗时 {self.elapsed_seconds:.1f}s",
            f"合约 {len(self.symbols)} 个,新增 {self.total_inserted:,} 行",
            (
                f"保证金档位:{sum(self.tiers_written.values())} 档 / "
                f"{len(self.tiers_written)} 个合约"
            ),
            "",
        ]

        if self.tier_errors:
            lines += [
                "⚠️ 以下合约的保证金档位拉取失败 —— 行情数据有,但**回测中不可用**",
                "   (内核在档位缺失时会拒绝计算强平,而不是当作 0):",
                *(f"      ✗ {err}" for err in self.tier_errors),
                "",
            ]

        if self.symbols_without_tiers:
            lines += [
                "⚠️ 以下合约的保证金档位**取回来是空的** —— 后果与上面拉取失败相同",
                "   (没抛异常,所以不在上一段里;但零档位一样让回测拒绝计算强平):",
                *(f"      ∅ {sym}" for sym in self.symbols_without_tiers),
                "",
            ]

        for symbol_result in self.symbols:
            if symbol_result.error:
                lines.append(f"  ✗ {symbol_result.symbol}: {symbol_result.error}")
                continue
            marker = "✓" if symbol_result.ok else "!"
            inserted = sum(d.inserted for d in symbol_result.datasets)
            lines.append(f"  {marker} {symbol_result.symbol}: 新增 {inserted:,} 行")
            for dataset in symbol_result.datasets:
                label = (
                    f"{dataset.kind.value}/{dataset.interval}"
                    if dataset.interval
                    else dataset.kind.value
                )
                if dataset.error:
                    lines.append(f"      ✗ {label}: {dataset.error}")
                else:
                    lines.append(
                        f"      {label}: 拉取 {dataset.fetched:,} / 新增 {dataset.inserted:,}"
                    )

        if self.delistings:
            lines += [
                "",
                "⚠️ 以下合约已从交易所列表中消失,已标记为下架:",
                *(
                    f"      ⊘ {symbol}(最后成交 {at:%Y-%m-%d})"
                    for symbol, at in self.delistings
                ),
                (
                    "   回测里它们会在该时刻被强制平仓,而不是凭空消失——"
                    "把下架合约留在库里正是避免生存者偏差的前提。"
                ),
            ]
        if self.delisting_refused:
            lines += ["", f"! 本次未做下架判定:{self.delisting_refused}"]

        if self.empty_datasets:
            lines += [
                "",
                "⚠️ 以下数据集在整段区间上**一条都没拉到** —— 不是失败,但几乎",
                "   总意味着出了问题(该合约确实没有这类数据,或分页对它不成立):",
            ]
            for symbol, dataset in self.empty_datasets:
                label = (
                    f"{dataset.kind.value}/{dataset.interval}"
                    if dataset.interval
                    else dataset.kind.value
                )
                lines.append(
                    f"      ∅ {symbol} {label}: 区间 "
                    f"{dataset.effective_since:%Y-%m-%d} 起,拉取 0 条"
                )

        if self.clamped_datasets:
            lines += ["", "⚠️ 以下数据被交易所保留期钳制,实际起点晚于请求起点:"]
            for symbol, dataset in self.clamped_datasets:
                label = (
                    f"{dataset.kind.value}/{dataset.interval}"
                    if dataset.interval
                    else dataset.kind.value
                )
                lines.append(
                    f"  {symbol} {label}: "
                    f"请求 {dataset.requested_since.date()} → 实际 {dataset.effective_since.date()}"
                    f"  ({dataset.clamp_reason})"
                )

        truncated = [
            (s.symbol, d) for s in self.symbols for d in s.datasets if d.truncated_by_page_limit
        ]
        if truncated:
            lines += ["", f"⚠️ 以下数据触发了分页上限({MAX_PAGES} 页),可能未拉全:"]
            lines += [f"  {symbol} {d.kind.value}" for symbol, d in truncated]

        if self.failed_symbols:
            lines += ["", f"✗ {len(self.failed_symbols)} 个合约有失败项(其余合约不受影响)"]

        return "\n".join(lines)


class BackfillService:
    def __init__(self, adapter: ExchangeAdapter, session: AsyncSession) -> None:
        self.adapter = adapter
        self.session = session
        self.instruments = InstrumentRepository(session)
        self.market_data = MarketDataRepository(session)

    async def run(
        self,
        symbols: Sequence[str],
        since: datetime,
        *,
        intervals: Sequence[str] = ("1h", "1d"),
        include_open_interest: bool = True,
        now: datetime | None = None,
        sessionmaker: async_sessionmaker[AsyncSession] | None = None,
        concurrency: int = 5,
    ) -> BackfillReport:
        """回填指定合约的全部四类数据。

        Args:
            intervals: K 线周期。默认 1h + 1d;1m 需显式指定——数据量差约 60 倍
                (见 DESIGN.md §1)。
            sessionmaker: 提供时,多个合约之间的回填改为有界并发(见
                `_run_symbols_concurrently`)。省略时(默认,单测全部走这条
                路径)每个合约用构造函数传入的同一个 `session` 顺序回填——
                大标的池(数百个合约)线性叠加耗时,但这是唯一在不引入
                per-task session 的情况下安全的做法:`AsyncSession` 不是
                并发安全的,多个协程共享同一个 session 并发跑会破坏它的
                内部状态,不是"可能慢一点"这种程度的风险。
            concurrency: `sessionmaker` 给定时的最大同时在跑合约数。
        """
        started_at = datetime.now(UTC)
        started_monotonic = time.monotonic()

        all_instruments = await self.adapter.fetch_instruments()
        by_symbol = {i.symbol: i for i in all_instruments}
        wanted = [by_symbol[s] for s in symbols if s in by_symbol]
        id_by_symbol = await self.instruments.upsert_many(wanted)

        report = BackfillReport(
            exchange=self.adapter.name, started_at=started_at, elapsed_seconds=0.0
        )

        # **顺手把下架也认出来。** 这里已经拿到了交易所的**完整**合约列表
        # (`all_instruments`,`wanted` 只是它的一个子集),不需要额外请求。
        # 不做的话,库里只会有"今天还活着"的合约,每一次回测都隐含着"我当初
        # 就知道哪些币能活下来"——生存者偏差,在任何指标上都看不出来。
        await self._record_delistings(report, frozenset(by_symbol))

        # **档位必须与合约一起落库。** `fetch_instruments()` 不带档位(它走
        # 独立端点),所以要单独取一次;漏掉这一步的话,合约元数据看起来齐全,
        # 但任何从数据库驱动的回测都会在第一次强平判定时抛
        # `MissingMarginTiersError` —— 而那是内核**故意**的行为,不是 bug。
        for symbol, instrument_id in sorted(id_by_symbol.items()):
            try:
                tiers = await self.adapter.fetch_margin_tiers(symbol)
            except Exception as exc:  # noqa: BLE001 — 单个合约失败不该中断整批回填
                report.tier_errors.append(f"{symbol}: {type(exc).__name__}: {exc}")
                continue
            report.tiers_written[symbol] = await self.instruments.upsert_margin_tiers(
                instrument_id, tiers
            )

        await self.session.commit()

        wanted_symbols = [s for s in symbols if s in by_symbol]
        missing_symbols = [s for s in symbols if s not in by_symbol]
        for symbol in missing_symbols:
            report.symbols.append(
                SymbolResult(symbol=symbol, error=f"{self.adapter.name} 上不存在该合约")
            )

        if sessionmaker is None:
            for symbol in wanted_symbols:
                report.symbols.append(
                    await self._backfill_symbol(
                        symbol, id_by_symbol[symbol], by_symbol[symbol].listed_at, since,
                        intervals=intervals, include_open_interest=include_open_interest, now=now,
                    )
                )
        else:
            results = await self._run_symbols_concurrently(
                wanted_symbols, id_by_symbol, by_symbol, since,
                sessionmaker=sessionmaker, concurrency=concurrency,
                intervals=intervals, include_open_interest=include_open_interest, now=now,
            )
            report.symbols.extend(results)

        report.elapsed_seconds = time.monotonic() - started_monotonic
        return report

    async def _run_symbols_concurrently(
        self,
        symbols: Sequence[str],
        id_by_symbol: dict[str, int],
        by_symbol: dict[str, Instrument],
        since: datetime,
        *,
        sessionmaker: async_sessionmaker[AsyncSession],
        concurrency: int,
        intervals: Sequence[str],
        include_open_interest: bool,
        now: datetime | None,
    ) -> list[SymbolResult]:
        """有界并发跑多个合约的回填,每个合约用独立的 session。

        **不复用 `self.session`/`self.market_data`。** `_backfill_symbol` 内部
        每类数据一次 `commit()`/`rollback()`(见 `_run_dataset`),多个协程
        共享同一个 `AsyncSession` 并发调用会踩坏它的内部状态——这不是"测试
        没覆盖到"的边缘情况,是 SQLAlchemy 文档明确写明的用法禁忌。这里给
        每个并发任务开一个全新的 `BackfillService`(复用同一个 `self.adapter`
        实例——CCXT 的 `enableRateLimit` 本来就是为并发调用设计的,内部有
        自己的节流队列;`InstrumentRepository`/`MarginTier` 相关的写入已经
        在 `run()` 里用 `self.session` 顺序做完并 commit 了,这里只需要跑
        K线/标记价/资金费/持仓量这四类,不会跟合约元数据写入产生竞争)。
        """
        semaphore = asyncio.Semaphore(concurrency)

        async def _run_one(symbol: str) -> SymbolResult:
            async with semaphore, sessionmaker() as task_session:
                worker = BackfillService(self.adapter, task_session)
                return await worker._backfill_symbol(
                    symbol, id_by_symbol[symbol], by_symbol[symbol].listed_at, since,
                    intervals=intervals, include_open_interest=include_open_interest, now=now,
                )

        return list(await asyncio.gather(*(_run_one(s) for s in symbols)))

    async def _backfill_symbol(
        self,
        symbol: str,
        instrument_id: int,
        listed_at: datetime,
        since: datetime,
        *,
        intervals: Sequence[str],
        include_open_interest: bool,
        now: datetime | None,
    ) -> SymbolResult:
        result = SymbolResult(symbol=symbol)

        for interval in intervals:
            result.datasets.append(
                await self._run_dataset(
                    DataKind.KLINE, symbol, instrument_id, listed_at, since, interval, now
                )
            )
            result.datasets.append(
                await self._run_dataset(
                    DataKind.MARK_PRICE_KLINE,
                    symbol,
                    instrument_id,
                    listed_at,
                    since,
                    interval,
                    now,
                )
            )

        result.datasets.append(
            await self._run_dataset(
                DataKind.FUNDING_RATE, symbol, instrument_id, listed_at, since, None, now
            )
        )
        if include_open_interest:
            result.datasets.append(
                await self._run_dataset(
                    DataKind.OPEN_INTEREST, symbol, instrument_id, listed_at, since, "1h", now
                )
            )
        return result

    async def _run_dataset(
        self,
        kind: DataKind,
        symbol: str,
        instrument_id: int,
        listed_at: datetime,
        since: datetime,
        interval: str | None,
        now: datetime | None,
    ) -> DatasetResult:
        """回填一个合约的一类数据。

        **异常在这一层被捕获**——这是"按合约隔离失败"的实现点。一类数据失败
        不影响同合约的其他数据,更不影响其他合约。
        """
        window = self.adapter.retention(kind, interval)
        effective_since, clamped = window.clamp(since, now)

        # 还要钳制到合约上市时间。**这不是优化,是正确性问题**:
        # 若请求起点早于上市,Gate.io 对上市前的区间返回**空页**(不报错),
        # 分页循环见到空页就退出,永远到不了真正有数据的时段——结果是
        # 一个新上市合约静默地回填出 0 行。实测 CXMT(上市 21 天)正是如此。
        effective_since = max(effective_since, listed_at)
        dataset = DatasetResult(
            kind=kind,
            interval=interval,
            requested_since=since,
            effective_since=effective_since,
            clamped=clamped,
            clamp_reason=window.reason if clamped else None,
            fetched=0,
            inserted=0,
        )

        try:
            fetched, inserted, truncated = await self._paginate_and_store(
                kind, symbol, instrument_id, effective_since, interval, now
            )
            dataset.fetched = fetched
            dataset.inserted = inserted
            dataset.truncated_by_page_limit = truncated
            await self.session.commit()
        except Exception as exc:  # noqa: BLE001 — 按合约隔离失败是本服务的核心契约
            await self.session.rollback()
            dataset.error = f"{type(exc).__name__}: {exc}"

        return dataset

    async def _paginate_and_store(
        self,
        kind: DataKind,
        symbol: str,
        instrument_id: int,
        since: datetime,
        interval: str | None,
        now: datetime | None = None,
    ) -> tuple[int, int, bool]:
        """分页拉取直到追上当前时间,边拉边写。

        Returns:
            (拉取条数, 新增行数, 是否触发分页上限)
        """
        cursor = since
        total_fetched = 0
        total_inserted = 0
        step = self._step(kind, interval)
        # 窗口宽度。None = 不设右端,让交易所自己决定给哪一段(绝大多数
        # 情况);一旦发现某个端点会跳过窗口开头,就改成显式收窄(见下)。
        window: timedelta | None = None

        for _ in range(MAX_PAGES):
            batch = await self._fetch_page(kind, symbol, cursor, interval, window)
            if not batch:
                return total_fetched, total_inserted, False

            # **交易所可能返回的不是我们要的那一段。**
            #
            # 分页循环隐含一个假设:`since=cursor` 拿回来的是**从 cursor 开始
            # 往后**的一段。多数端点确实如此,但实测 Bybit 的持仓量在区间
            # 大于它的单次上限时返回的是**最新**一段——`batch[-1]` 直接就是
            # 此刻,游标一步跳到现在,循环结束,中间几个月被无声地跳过,
            # 而且报告显示"成功"。这类错误不抛异常、只是数字悄悄少了一截,
            # 正是最难发现的一种。
            #
            # 判据是"返回的第一条明显晚于我们要的起点"。补救办法不猜常量:
            # 交易所刚刚用 len(batch) 告诉了我们它一次最多给多少条,按这个
            # 宽度收窄窗口重取即可——窗口内的点数不超过上限时,无论它偏好
            # 最旧还是最新,给回来的都是完整的同一段。
            # **判据和窗口宽度都要用「这一页实际的点间距」,不是 `step`。**
            #
            # `step` 是游标推进量,对 K 线恰好等于点间距,对资金费率却是
            # 刻意取的 1 秒(资金费按合约 1h/4h/8h 不等,没有固定周期)。
            # 拿 1 秒当点间距会同时坏掉两件事:
            #
            # 1. 判据 `batch[0] > cursor + 1 秒` 对资金费率**几乎恒真**——
            #    从任意时刻起算,下一次结算本来就可能在几小时之后。于是
            #    "交易所跳过了窗口开头"这条补救路径每次都被误触发。
            # 2. 窗口宽度 `len(batch) * 1 秒`,90 条就是 **90 秒** ——
            #    这么窄的窗口里一次结算都没有,每一页都空,分页当场结束。
            #
            # 实测后果:gateio 上 10 个合约的资金费率一行都没回填进来,
            # 报告还显示"✓ 成功、拉取 0 / 新增 0"。而直接问交易所同一个
            # 合约、同一段时间,它返回 90 行。
            spacing = self._observed_spacing(batch, step)
            if window is None and self._timestamp_of(batch[0]) > cursor + spacing:
                window = len(batch) * spacing
                logger.warning(
                    "%s %s:交易所跳过了请求窗口的开头(要 %s,返回从 %s 起),"
                    "改用 %s 宽的显式窗口重新分页",
                    symbol, kind.value, cursor, self._timestamp_of(batch[0]), window,
                )
                continue  # 丢弃这一批重取:它对应的不是当前游标处的区间

            # **每一页的最后一根都不能信。**
            #
            # 实测 Gate.io:分页响应的末位放的是"下一根的占位"——开高低收
            # 四个价全等于上一根的收盘、成交量 0。页多大都一样(1000 根和
            # 10 根的末位都是这个形状),而同一根 K 线只要不在末位取回来
            # 就是完整的真值。
            #
            # 这不是"未收盘的那一根",`closed_bars_only` 拦不住它:它是一根
            # 早已收盘的历史线,只是被放在末位时给了个空壳。照单全收的后果
            # 是**每翻一页就在库里留一根假线**,而 `upsert_klines` 用的是
            # `ON CONFLICT DO NOTHING`——假线一旦落库就赢了,之后再怎么回填
            # 都改不回来。库里 78 根 `o=h=l=c`、`volume=0` 的线就是这么来的。
            #
            # 处理办法是丢掉末位、把游标退回到它身上,让下一页从它开始取
            # ——那时它不在末位,拿回来的就是真值。代价是每页多取一根,
            # 换来的是"页边界"这个概念根本不会在数据里留下痕迹。
            #
            # 只对 K 线这么做。同样实测过资金费率:它的末条无论在页末还是
            # 页中取回来都一模一样,没有占位这回事。没有证据就不顺手一起改
            # ——多丢一条资金费率是真的丢数据,不是保守。
            drops_placeholder = kind in (DataKind.KLINE, DataKind.MARK_PRICE_KLINE)
            usable = drop_page_placeholder(batch) if drops_placeholder else batch

            total_fetched += len(usable)
            if usable:
                total_inserted += await self._store(
                    kind, instrument_id, interval, usable, now
                )

            last_timestamp = self._timestamp_of(batch[-1])
            # 游标不推进说明交易所在重复返回同一批,继续循环只会空转。
            # 收窄窗口后可能出现"这一窗恰好没有数据"——那时按窗口宽度硬推
            # 游标,否则会卡在空洞前面原地打转。
            if last_timestamp <= cursor:
                if window is None:
                    return total_fetched, total_inserted, False
                cursor += window
            elif drops_placeholder:
                # 停在被丢掉的那一根上(不是它之后),下一页把它当页内元素
                # 重取——那一次拿到的才是真值。
                cursor = last_timestamp
            else:
                cursor = last_timestamp + step

            if cursor >= datetime.now(UTC):
                return total_fetched, total_inserted, False

        return total_fetched, total_inserted, True

    async def _record_delistings(
        self, report: BackfillReport, live_symbols: frozenset[str]
    ) -> None:
        """把交易所列表里已经消失的合约标成下架,下架时刻取最后一根 K 线。

        判定逻辑(含"列表看起来不完整就一条都不标"那道闸)在
        `app/services/delisting.py`,单独可测。
        """
        stored_rows = await self.instruments.list_instruments(exchange=self.adapter.name)
        alive = [r for r in stored_rows if r.delisted_at is None]
        if not alive:
            return
        last_bars = await self.instruments.last_bar_times([r.id for r in alive])
        scan = detect_delistings(
            [
                StoredInstrument(
                    instrument_id=row.id, symbol=row.symbol, last_bar=last_bars.get(row.id)
                )
                for row in alive
            ],
            live_symbols,
            report.started_at,
        )
        report.delisting_refused = scan.refused
        if not scan.candidates:
            return
        await self.instruments.mark_delisted(
            [(c.instrument_id, c.delisted_at) for c in scan.candidates]
        )
        report.delistings = [(c.symbol, c.delisted_at) for c in scan.candidates]

    async def _fetch_page(
        self,
        kind: DataKind,
        symbol: str,
        cursor: datetime,
        interval: str | None,
        window: timedelta | None = None,
    ) -> Sequence[Kline | FundingRate | OpenInterestPoint]:
        """取一页。`window` 非空时显式给出窗口右端——见调用处对"交易所返回
        的不是我们要的那一段"的说明。"""
        until = None if window is None else cursor + window
        match kind:
            case DataKind.KLINE:
                return await self.adapter.fetch_klines(
                    symbol, interval or "1h", since=cursor, limit=PAGE_LIMIT, until=until
                )
            case DataKind.MARK_PRICE_KLINE:
                return await self.adapter.fetch_mark_price_klines(
                    symbol, interval or "1h", since=cursor, limit=PAGE_LIMIT, until=until
                )
            case DataKind.FUNDING_RATE:
                return await self.adapter.fetch_funding_history(
                    symbol, since=cursor, limit=PAGE_LIMIT, until=until
                )
            case DataKind.OPEN_INTEREST:
                return await self.adapter.fetch_open_interest_history(
                    symbol, interval or "1h", since=cursor, limit=PAGE_LIMIT, until=until
                )

    async def _store(
        self,
        kind: DataKind,
        instrument_id: int,
        interval: str | None,
        batch: Sequence[Kline | FundingRate | OpenInterestPoint],
        now: datetime | None = None,
    ) -> int:
        match kind:
            case DataKind.KLINE:
                klines = closed_bars_only(
                    [k for k in batch if isinstance(k, Kline)], interval, now
                )
                return await self.market_data.upsert_klines(
                    instrument_id, interval or "1h", klines
                )
            case DataKind.MARK_PRICE_KLINE:
                klines = closed_bars_only(
                    [k for k in batch if isinstance(k, Kline)], interval, now
                )
                return await self.market_data.upsert_mark_price_klines(
                    instrument_id, interval or "1h", klines
                )
            case DataKind.FUNDING_RATE:
                rates = [r for r in batch if isinstance(r, FundingRate)]
                return await self.market_data.upsert_funding_rates(instrument_id, rates)
            case DataKind.OPEN_INTEREST:
                points = [p for p in batch if isinstance(p, OpenInterestPoint)]
                return await self.market_data.upsert_open_interest(instrument_id, points)

    @staticmethod
    def _timestamp_of(item: Kline | FundingRate | OpenInterestPoint) -> datetime:
        match item:
            case Kline():
                return item.open_time
            case FundingRate():
                return item.funding_time
            case OpenInterestPoint():
                return item.ts

    def _observed_spacing(
        self,
        batch: Sequence[Kline | FundingRate | OpenInterestPoint],
        fallback: timedelta,
    ) -> timedelta:
        """这一页里相邻两点的实际间距。

        **从数据里量,不从配置里猜。** 资金费率的周期按合约不同(1h/4h/8h),
        `_step` 对它取的是 1 秒的游标推进量而不是真实间距;而交易所刚刚用
        一整页数据把真实间距摆在了面前,直接量就是了。

        取**最大**间距而不是中位数:这个值同时用作"交易所是不是跳过了窗口
        开头"的容差,宁可保守一点也不要误判——误判的代价是整条回填路径
        走进那个 90 秒窗口然后一行都取不到。
        """
        if len(batch) < 2:
            return fallback
        times = [self._timestamp_of(item) for item in batch]
        gaps = [b - a for a, b in pairwise(times) if b > a]
        return max(gaps) if gaps else fallback

    @staticmethod
    def _step(kind: DataKind, interval: str | None) -> timedelta:
        """游标推进步长。

        资金费率没有固定周期(按合约 1h/4h/8h 不等),用 1 秒推进——
        交易所按 `from` 过滤,下一页自然从下一条开始,不会漏。
        """
        if kind is DataKind.FUNDING_RATE:
            return timedelta(seconds=1)
        return timedelta(seconds=INTERVAL_SECONDS.get(interval or "1h", 3600))
