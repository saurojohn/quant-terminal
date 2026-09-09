"""实时行情采集服务测试(Task 8)。

**核心验证:断线后必须回补缺口。** WS 流永远不会回头补发断线期间的数据,
少了回补那一步,每次断线都会在历史里留下一个永久的洞——而且不会有任何报错。

不打真实网络也不用真实 Redis:交易所用可编程的假适配器(能按脚本抛断线),
Redis 用内存替身。`sleep` 注入为记录用的假函数,测试不真实等待。
"""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.domain.market_data import Kline, MarkPrice, Trade
from app.exchanges.retry import RetryPolicy
from app.services.realtime import (
    MARK_PRICE_KEY,
    CollectorStats,
    KlineStorageStalledError,
    RealtimeCollector,
    StreamStats,
    StreamWatchdogTrippedError,
    is_stale,
    mark_price_channel,
    read_mark_price,
    trade_channel,
)
from tests.test_backfill import FakeAdapter, make_klines

NOW = datetime(2026, 8, 6, 12, 0, tzinfo=UTC)
def FROZEN_CLOCK() -> datetime:
    """测试用的固定时钟。"""
    return NOW
SYMBOL = "BTC/USDT:USDT"
NO_JITTER = RetryPolicy(max_attempts=5, base_delay=0.01, jitter_ratio=0.0)


class FakeRedis:
    """内存 Redis 替身。只实现采集器用到的四个方法。"""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.published: list[tuple[str, str]] = []

    async def hset(self, key: str, mapping: dict[str, str]) -> int:
        self.hashes.setdefault(key, {}).update(mapping)
        return len(mapping)

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    async def publish(self, channel: str, message: str) -> int:
        self.published.append((channel, message))
        return 1

    def messages_on(self, channel: str) -> list[dict[str, Any]]:
        return [json.loads(m) for c, m in self.published if c == channel]


class StreamingAdapter(FakeAdapter):
    """可编程的流式适配器。

    `trade_script` / `mark_script` / `kline_script` 里的元素若是异常实例,
    迭代到它时抛出——用来精确模拟"第 N 条消息后断线"。
    """

    def __init__(
        self,
        trade_script: list[Any] | None = None,
        mark_script: list[Any] | None = None,
        kline_script: list[Any] | None = None,
        rest_klines: list[Kline] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._trade_script = trade_script or []
        self._mark_script = mark_script or []
        self._kline_script = kline_script or []
        self._rest_klines = rest_klines or []
        self.rest_calls: list[datetime | None] = []

    async def _replay(self, script: list[Any]) -> AsyncIterator[Any]:
        for item in script:
            if isinstance(item, Exception):
                raise item
            yield item
        # 脚本放完后挂起,模拟"连接还在但暂时没有新数据"。
        await asyncio.sleep(3600)

    async def watch_trades(self, symbols: list[str]) -> AsyncIterator[tuple[str, Trade]]:
        async for item in self._replay(self._trade_script):
            yield item

    async def watch_mark_price(
        self, symbols: list[str]
    ) -> AsyncIterator[tuple[str, MarkPrice]]:
        async for item in self._replay(self._mark_script):
            yield item

    async def watch_klines(
        self, symbols: list[str], interval: str
    ) -> AsyncIterator[tuple[str, Kline]]:
        async for item in self._replay(self._kline_script):
            yield item

    async def fetch_klines(
        self,
        symbol: str,
        interval: str,
        since: datetime | None = None,
        limit: int | None = None,
    ) -> list[Kline]:
        self.rest_calls.append(since)
        return [k for k in self._rest_klines if since is None or k.open_time >= since]


class RecordingSession:
    """只记录 `commit()` 次数的假 session。

    **假仓储必须带上它。** 本项目的约定是仓储层不提交、由调用方提交,而采集器
    就是这条写入路径的调用方——假仓储如果不暴露 `session`,"写了但没提交"这个
    故障在单测里根本不可见:实测中采集器连续跑 9 小时、收到上千根 K 线,
    `klines` 表一行没有,而这一组用例全绿。
    """

    def __init__(self) -> None:
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1


class RecordingRepository:
    """记录写入的假仓储。返回值模拟 ON CONFLICT 的新增行数。"""

    def __init__(self) -> None:
        self.stored: list[tuple[int, str, list[Kline]]] = []
        self.session = RecordingSession()
        self.next_inserted: int | None = None
        """下一次 `upsert_klines` 要报告新增几行。

        `None` = 照常返回批次大小。设成 0 用来模拟 `ON CONFLICT DO NOTHING`
        跳过全部重复行 —— **真实的 `upsert_klines` 返回的正是实际新增行数**,
        假仓储不能只会报告「我被调用了」。"""

    async def upsert_klines(
        self, instrument_id: int, interval: str, klines: list[Kline]
    ) -> int:
        self.stored.append((instrument_id, interval, list(klines)))
        return len(klines) if self.next_inserted is None else self.next_inserted

    @property
    def all_klines(self) -> list[Kline]:
        return [k for _, _, batch in self.stored for k in batch]


def mark(price: str, ts: datetime = NOW) -> tuple[str, MarkPrice]:
    return SYMBOL, MarkPrice(ts=ts, mark_price=Decimal(price), index_price=Decimal(price))


def trade(price: str, ts: datetime = NOW) -> tuple[str, Trade]:
    return SYMBOL, Trade(ts=ts, price=Decimal(price), qty=Decimal("0.5"))


async def run_briefly(collector: RealtimeCollector, seconds: float = 0.05) -> None:
    """跑一小会儿再停,足够让脚本里的消息被消费完。"""
    stop = asyncio.Event()
    task = asyncio.create_task(collector.run(stop))
    await asyncio.sleep(seconds)
    stop.set()
    await asyncio.wait_for(task, timeout=2)


class TestMarkPriceToRedis:
    async def test_writes_mark_price_with_timestamp(self) -> None:
        """**时间戳是必需的**:没有它就无法区分"价格没变"和"数据流死了"。"""
        redis = FakeRedis()
        adapter = StreamingAdapter(mark_script=[mark("64800")])
        collector = RealtimeCollector(adapter, redis, [SYMBOL], now=FROZEN_CLOCK)  # type: ignore[arg-type]

        await run_briefly(collector)

        key = MARK_PRICE_KEY.format(exchange="gateio", symbol=SYMBOL)
        stored = redis.hashes[key]
        assert stored["mark_price"] == "64800"
        assert stored["ts"] == NOW.isoformat()
        assert "received_at" in stored

    async def test_publishes_to_channel(self) -> None:
        redis = FakeRedis()
        adapter = StreamingAdapter(mark_script=[mark("64800"), mark("64810")])
        collector = RealtimeCollector(adapter, redis, [SYMBOL], now=FROZEN_CLOCK)  # type: ignore[arg-type]

        await run_briefly(collector)

        published = redis.messages_on(mark_price_channel())
        assert [m["mark_price"] for m in published] == ["64800", "64810"]

    async def test_read_helper_round_trips(self) -> None:
        redis = FakeRedis()
        adapter = StreamingAdapter(mark_script=[mark("64800")])
        collector = RealtimeCollector(adapter, redis, [SYMBOL], now=FROZEN_CLOCK)  # type: ignore[arg-type]
        await run_briefly(collector)

        payload = await read_mark_price(redis, "gateio", SYMBOL)  # type: ignore[arg-type]

        assert payload is not None
        assert payload["mark_price"] == "64800"

    async def test_read_helper_returns_none_when_absent(self) -> None:
        assert await read_mark_price(FakeRedis(), "gateio", "NOPE") is None  # type: ignore[arg-type]


class TestStalenessDetection:
    """陈旧的标记价对模拟盘是致命的——强平判定会基于一个过时的价格。"""

    def test_fresh_payload_is_not_stale(self) -> None:
        payload = {"received_at": NOW.isoformat()}
        assert not is_stale(payload, timedelta(seconds=30), now=NOW + timedelta(seconds=5))

    def test_old_payload_is_stale(self) -> None:
        payload = {"received_at": NOW.isoformat()}
        assert is_stale(payload, timedelta(seconds=30), now=NOW + timedelta(minutes=5))

    def test_missing_timestamp_is_stale(self) -> None:
        """没有时间戳就无法判断新鲜度,保守地当作陈旧。"""
        assert is_stale({}, timedelta(seconds=30))

    def test_uses_received_at_not_exchange_timestamp(self) -> None:
        """以本地收到时刻为准:两边时钟可能有偏差,我们关心的是
        "我方多久没收到新数据了"。"""
        payload = {
            "ts": (NOW - timedelta(hours=1)).isoformat(),  # 交易所时钟偏了
            "received_at": NOW.isoformat(),
        }
        assert not is_stale(payload, timedelta(minutes=5), now=NOW + timedelta(seconds=10))

    def test_stream_stats_staleness(self) -> None:
        stats = StreamStats()
        assert stats.is_stale(timedelta(seconds=30), now=NOW), "从未收到消息应视为陈旧"
        stats.last_message_at = NOW
        assert not stats.is_stale(timedelta(seconds=30), now=NOW + timedelta(seconds=5))
        assert stats.is_stale(timedelta(seconds=30), now=NOW + timedelta(minutes=1))


class TestReconnect:
    async def test_reconnects_after_disconnection(self) -> None:
        redis = FakeRedis()
        adapter = StreamingAdapter(
            mark_script=[mark("64800"), ConnectionError("WS 断开"), mark("64900")]
        )
        collector = RealtimeCollector(
            adapter,
            redis,  # type: ignore[arg-type]
            [SYMBOL],
            retry_policy=NO_JITTER,
            now=FROZEN_CLOCK,
        )

        await run_briefly(collector, seconds=0.2)

        assert collector.stats.mark_prices.reconnects >= 1
        assert collector.stats.mark_prices.messages >= 2, "重连后应继续消费"

    async def test_records_last_error(self) -> None:
        redis = FakeRedis()
        adapter = StreamingAdapter(mark_script=[ConnectionError("测试断开")])
        collector = RealtimeCollector(
            adapter,
            redis,  # type: ignore[arg-type]
            [SYMBOL],
            retry_policy=NO_JITTER,
            now=FROZEN_CLOCK,
        )

        await run_briefly(collector, seconds=0.1)

        assert "测试断开" in (collector.stats.mark_prices.last_error or "")

    async def test_one_stream_failure_does_not_kill_others(self) -> None:
        """标记价流反复断开,不应影响成交流。"""
        redis = FakeRedis()
        adapter = StreamingAdapter(
            mark_script=[ConnectionError("坏了")],
            trade_script=[trade("64800"), trade("64810")],
        )
        collector = RealtimeCollector(
            adapter,
            redis,  # type: ignore[arg-type]
            [SYMBOL],
            retry_policy=NO_JITTER,
            now=FROZEN_CLOCK,
        )

        await run_briefly(collector, seconds=0.1)

        assert collector.stats.trades.messages == 2
        assert collector.stats.mark_prices.reconnects >= 1


class TestGapBackfillOnReconnect:
    """**本任务最关键的一组测试。**

    WS 流永远不会回头补发断线期间的数据。少了重连后的 REST 回补,每次断线
    都会在历史里留下一个永久的洞——而且不会有任何报错。
    """

    async def test_backfills_missing_bars_after_reconnect(self) -> None:
        repository = RecordingRepository()
        # **时间顺序要和生产一致:先收到一根 → 断线 → REST 补它之后、"现在"
        # 之前的那些。** 早先写成"WS 那根在 NOW-1min、缺口线从 NOW 起",
        # 于是四根缺口线落在冻结时钟**之后** —— 真实的断线回补只会返回过去
        # 到现在的线,永远不会返回未来的线。`closed_bars_only` 一上线就把它们
        # 全判成"尚未收盘"而丢弃,这条用例才把这份不忠于生产的假数据暴露出来。
        adapter = StreamingAdapter(
            kline_script=[
                (SYMBOL, make_klines(NOW - timedelta(hours=6), 1)[0]),
                ConnectionError("断线"),
            ],
            rest_klines=make_klines(NOW - timedelta(hours=5), 5),
        )
        collector = RealtimeCollector(
            adapter,
            FakeRedis(),  # type: ignore[arg-type]
            [SYMBOL],
            market_data=repository,  # type: ignore[arg-type]
            instrument_ids={SYMBOL: 1},
            retry_policy=NO_JITTER,
            now=FROZEN_CLOCK,
        )

        await run_briefly(collector, seconds=0.15)

        assert collector.stats.gap_bars_backfilled > 0, "断线后未回补缺口"
        assert adapter.rest_calls, "未调用 REST 回补"

    async def test_backfill_starts_from_last_stored_bar(self) -> None:
        """回补区间从**最后一根已落库**的 K 线开始,不是从头再拉一遍。"""
        repository = RecordingRepository()
        stored_bar = make_klines(NOW - timedelta(minutes=10), 1)[0]
        adapter = StreamingAdapter(
            kline_script=[(SYMBOL, stored_bar), ConnectionError("断线")],
            rest_klines=make_klines(NOW - timedelta(minutes=10), 10),
        )
        collector = RealtimeCollector(
            adapter,
            FakeRedis(),  # type: ignore[arg-type]
            [SYMBOL],
            market_data=repository,  # type: ignore[arg-type]
            instrument_ids={SYMBOL: 1},
            retry_policy=NO_JITTER,
            now=FROZEN_CLOCK,
        )

        await run_briefly(collector, seconds=0.15)

        assert adapter.rest_calls
        assert adapter.rest_calls[0] == stored_bar.open_time

    async def test_backfill_failure_is_recorded_not_swallowed(self) -> None:
        """回补一直失败却看不见,等于以为缺口已被补上。"""
        repository = RecordingRepository()

        class BrokenRestAdapter(StreamingAdapter):
            async def fetch_klines(self, *args: Any, **kwargs: Any) -> list[Kline]:
                raise RuntimeError("REST 也挂了")

        adapter = BrokenRestAdapter(
            kline_script=[
                (SYMBOL, make_klines(NOW - timedelta(minutes=10), 1)[0]),
                ConnectionError("断线"),
            ]
        )
        collector = RealtimeCollector(
            adapter,
            FakeRedis(),  # type: ignore[arg-type]
            [SYMBOL],
            market_data=repository,  # type: ignore[arg-type]
            instrument_ids={SYMBOL: 1},
            retry_policy=NO_JITTER,
            now=FROZEN_CLOCK,
        )

        await run_briefly(collector, seconds=0.15)

        assert collector.stats.gap_backfill_errors, "回补失败被静默吞掉了"
        assert "REST 也挂了" in collector.stats.gap_backfill_errors[0]

    async def test_no_backfill_without_repository(self) -> None:
        """没有配置落库时,回补应当安静跳过而不是崩溃。"""
        adapter = StreamingAdapter(mark_script=[ConnectionError("断线")])
        collector = RealtimeCollector(
            adapter,
            FakeRedis(),  # type: ignore[arg-type]
            [SYMBOL],
            retry_policy=NO_JITTER,
            now=FROZEN_CLOCK,
        )
        await run_briefly(collector, seconds=0.1)
        assert collector.stats.gap_bars_backfilled == 0


class TestKlineStorage:
    """WS 推送的当前 K 线是**未收盘**的,写进历史表会造成未来函数。"""

    async def test_does_not_store_unclosed_bar(self) -> None:
        repository = RecordingRepository()
        # open_time 就是现在 —— 这根 1m K 线还没收盘。
        unclosed = Kline(
            open_time=NOW,  # 与固定时钟同刻 —— 这根 1m K 线还没收盘
            open=Decimal(100),
            high=Decimal(101),
            low=Decimal(99),
            close=Decimal(100),
            volume=Decimal(1),
        )
        adapter = StreamingAdapter(kline_script=[(SYMBOL, unclosed)])
        collector = RealtimeCollector(
            adapter,
            FakeRedis(),  # type: ignore[arg-type]
            [SYMBOL],
            market_data=repository,  # type: ignore[arg-type]
            instrument_ids={SYMBOL: 1},
            now=FROZEN_CLOCK,
        )

        await run_briefly(collector)

        assert repository.all_klines == [], "未收盘的 K 线不该落库"

    async def test_stores_closed_bar(self) -> None:
        repository = RecordingRepository()
        closed = make_klines(NOW - timedelta(minutes=10), 1)[0]
        adapter = StreamingAdapter(kline_script=[(SYMBOL, closed)])
        collector = RealtimeCollector(
            adapter,
            FakeRedis(),  # type: ignore[arg-type]
            [SYMBOL],
            market_data=repository,  # type: ignore[arg-type]
            instrument_ids={SYMBOL: 1},
            now=FROZEN_CLOCK,
        )

        await run_briefly(collector)

        assert len(repository.all_klines) == 1

    async def test_unknown_symbol_is_skipped(self) -> None:
        repository = RecordingRepository()
        closed = make_klines(NOW - timedelta(minutes=10), 1)[0]
        adapter = StreamingAdapter(kline_script=[("OTHER/USDT:USDT", closed)])
        collector = RealtimeCollector(
            adapter,
            FakeRedis(),  # type: ignore[arg-type]
            [SYMBOL],
            market_data=repository,  # type: ignore[arg-type]
            instrument_ids={SYMBOL: 1},
            now=FROZEN_CLOCK,
        )

        await run_briefly(collector)

        assert repository.all_klines == []


class TestTradeStream:
    async def test_writes_and_publishes_trades(self) -> None:
        redis = FakeRedis()
        adapter = StreamingAdapter(trade_script=[trade("64800"), trade("64810")])
        collector = RealtimeCollector(adapter, redis, [SYMBOL], now=FROZEN_CLOCK)  # type: ignore[arg-type]

        await run_briefly(collector)

        assert collector.stats.trades.messages == 2
        assert len(redis.messages_on(trade_channel())) == 2


class TestCollectorStats:
    def test_defaults(self) -> None:
        stats = CollectorStats()
        assert stats.gap_bars_backfilled == 0
        assert stats.gap_backfill_errors == []
        assert stats.trades.messages == 0


@pytest.mark.parametrize("stream", ["trades", "mark_prices", "klines"])
async def test_all_three_streams_run_concurrently(stream: str) -> None:
    """三条流是并发的,任一条都不该阻塞其他两条。"""
    adapter = StreamingAdapter(
        trade_script=[trade("1")],
        mark_script=[mark("2")],
        kline_script=[(SYMBOL, make_klines(NOW, 1)[0])],
    )
    collector = RealtimeCollector(adapter, FakeRedis(), [SYMBOL], now=FROZEN_CLOCK)  # type: ignore[arg-type]

    await run_briefly(collector)

    assert getattr(collector.stats, stream).messages == 1


class TestKlinesActuallyReachTheDatabase:
    """采集器落库的 K 线必须对**其他连接**可见。

    **这一组存在的唯一理由是上面所有用例都用假仓储。** 假仓储的
    `upsert_klines` 一被调用就算"写成功了",而真实路径上还差最后一步:本项目
    的约定是仓储层不提交、由调用方提交(`app/repositories` 里 0 处 commit),
    采集器就是这条路径的调用方。少了那次提交,`--store` 一根线也落不下去——
    `app/cli.py::_run_collect` 把一个 session 开着跑到进程结束,
    `async with session_factory()` 退出时是关闭并回滚,不是提交。

    实测形态:采集进程连续跑 9 小时、`K线 : 66 条` 之类的统计一路在涨、
    容器健康检查全绿(它看的是 Redis 里的成交新鲜度,而标记价只写 Redis),
    而 `klines` 表里该周期 **0 行**。

    因此这里不能用 `db_session` fixture——它的
    `join_transaction_mode="create_savepoint"` 会把被测代码的 `commit()` 变成
    释放 SAVEPOINT,提交与不提交在同一个外层事务里看起来一模一样,这条断言
    就退化成永远为真。照 `test_backfill.py::_real_sessionmaker` 的先例自带
    引擎、独立提交、手动清理。
    """

    SYMBOL = "QTCOLLECT1/USDT:USDT"

    def _real_sessionmaker(self):
        import sys
        from pathlib import Path

        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        sys.path.insert(0, str(Path(__file__).parent))
        from conftest import _test_dsn

        self._engine = create_async_engine(_test_dsn())
        return async_sessionmaker(self._engine, expire_on_commit=False)

    async def test_a_closed_bar_is_visible_from_another_session(self) -> None:
        from app.models.instrument import Instrument as InstrumentRow
        from app.repositories.instrument import InstrumentRepository
        from app.repositories.market_data import MarketDataRepository
        from tests.test_backfill import make_instrument

        sessionmaker = self._real_sessionmaker()
        try:
            async with sessionmaker() as setup:
                ids = await InstrumentRepository(setup).upsert_many(
                    [make_instrument(self.SYMBOL)]
                )
                await setup.commit()
            instrument_id = ids[self.SYMBOL]

            bar = make_klines(NOW, 1)[0]
            async with sessionmaker() as writer:
                collector = RealtimeCollector(
                    FakeAdapter(),
                    None,  # type: ignore[arg-type] — 这条路径不碰 Redis
                    [self.SYMBOL],
                    interval="1m",
                    market_data=MarketDataRepository(writer),
                    instrument_ids={self.SYMBOL: instrument_id},
                    # 收盘判定要"现在"晚于这根线的收盘时刻。
                    now=lambda: NOW + timedelta(minutes=5),
                )
                await collector._store_if_closed(self.SYMBOL, bar)

            async with sessionmaker() as reader:
                stored = await MarketDataRepository(reader).load_klines(
                    instrument_id, "1m", end=NOW + timedelta(minutes=5), limit=10
                )
            assert [k.open_time for k in stored] == [bar.open_time], (
                "另一个 session 读不到这根线 —— 采集器写了但没提交,"
                f"实际读到 {len(stored)} 根"
            )
        finally:
            async with sessionmaker() as cleanup:
                await cleanup.execute(
                    InstrumentRow.__table__.delete().where(
                        InstrumentRow.symbol == self.SYMBOL
                    )
                )
                await cleanup.commit()
            await self._engine.dispose()


class TestASilentlyHungStreamIsTreatedAsDead:
    """一条**静默挂住**的订阅流必须被当作断线,而不是无限期等下去。

    **这是"行情流永久死亡"的第二种机制。** 第一种是订阅任务死了没人看
    (`CcxtAdapter._fan_in`,已修);这一种是底层 WebSocket 静默死亡——
    不抛异常、不关闭迭代器,只是再也不来消息,于是裸 `async for` 永远挂在
    那一次 `__anext__` 上,`_supervise` 这个"永不放弃"的循环压根不知道
    出了事。

    实测提供了一个干净的对照:修好 `_fan_in` 后重启采集器,K 线流(走
    `_fan_in`)活了 17 小时,而成交流与标记价流(走
    `while True: await watch_*`,当时没有超时)在重启 24 分钟后一起死了
    16.7 小时——同一个进程、同一次重启,区别只在于走的是哪条代码路径。

    修在 `_supervise` 而不是每个 `watch_*` 里:一处覆盖全部三条流,也覆盖
    将来新增的。

    **这条用例必须带超时**:修复前它的失败形态不是断言不成立,是永远挂住。
    """

    async def test_a_stream_that_stops_delivering_triggers_a_reconnect(self) -> None:
        from app.services import realtime as realtime_module

        redis = FakeRedis()
        adapter = StreamingAdapter(trade_script=[trade("64800")])
        collector = RealtimeCollector(
            adapter, redis, [SYMBOL],  # type: ignore[arg-type]
            retry_policy=NO_JITTER, now=FROZEN_CLOCK,
        )

        # 把"静默多久算死"压到几十毫秒,否则这条用例要等三分钟。
        original = realtime_module.MAX_STREAM_SILENCE
        realtime_module.MAX_STREAM_SILENCE = timedelta(milliseconds=50)
        try:
            await asyncio.wait_for(run_briefly(collector, seconds=0.4), timeout=5.0)
        finally:
            realtime_module.MAX_STREAM_SILENCE = original

        # 假适配器每次重连都会重放脚本,所以消息数会累积——这里要断言的
        # 不是它等于几,而是消息收到了、之后静默被识别成断线。
        assert collector.stats.trades.messages >= 1, "第一条消息本身应当正常收到"
        assert collector.stats.trades.reconnects >= 1, (
            "流不再来消息之后必须触发重连;为 0 说明监督循环一直挂在 __anext__ 上"
        )
        assert collector.stats.trades.last_error is not None
        assert "Timeout" in collector.stats.trades.last_error, (
            f"重连原因该是超时,实际是 {collector.stats.trades.last_error}"
        )

    async def test_a_stream_that_keeps_delivering_is_never_reconnected(self) -> None:
        """**反向那一半:不能把"检测静默"做成"隔一会儿就重连一次"。**

        正常出数据的流不该被这道看门狗打断——重连要付出重新订阅加缺口回补
        的代价,而且会掩盖真正的断线信号。
        """
        redis = FakeRedis()
        adapter = StreamingAdapter(trade_script=[trade("64800"), trade("64810")])
        collector = RealtimeCollector(
            adapter, redis, [SYMBOL],  # type: ignore[arg-type]
            retry_policy=NO_JITTER, now=FROZEN_CLOCK,
        )

        await run_briefly(collector, seconds=0.1)

        assert collector.stats.trades.messages == 2
        assert collector.stats.trades.reconnects == 0


class TestGapBackfillAlsoRefusesUnclosedBars:
    """断线缺口回补同样只能写**已收盘**的线。

    **同一张表有三条写入路径,规矩必须一样:**
    `_store_if_closed`(WS 推送)、`BackfillService._store`(手动回填)、
    以及这一条(断线缺口回补)。实测发现前两条守规矩、第三条不守——
    交易所的 REST 会把当前正在形成的那根一起返回,而 `upsert_klines` 用的是
    `ON CONFLICT DO NOTHING`,半成品写进去就**永久冻结**。

    逐根比对 34,384 根 1h 线找到 454 根实质性错误(1.3%),最严重的几根
    成交量只有真实值的万分之几(库里 325 / 实际 517,137),日期集中在最近
    几次重连之后 —— 正是这条路径写的。而新加的流看门狗会让重连更频繁,
    这个洞只会被踩得更勤。
    """

    async def test_the_forming_bar_from_the_rest_gap_fetch_is_dropped(self) -> None:
        repository = RecordingRepository()
        # REST 回补返回 5 根:前 4 根已收盘,最后一根是当前正在形成的。
        missed = make_klines(NOW, 5)
        adapter = StreamingAdapter(
            kline_script=[
                (SYMBOL, make_klines(NOW - timedelta(minutes=1), 1)[0]),
                ConnectionError("断线"),
            ],
            rest_klines=missed,
        )
        collector = RealtimeCollector(
            adapter, FakeRedis(), [SYMBOL],  # type: ignore[arg-type]
            interval="1h",  # `make_klines` 按小时排,周期要对得上
            market_data=repository,  # type: ignore[arg-type]
            instrument_ids={SYMBOL: 1},
            retry_policy=NO_JITTER,
            # "现在"停在第 5 根(NOW+4h)开盘之后、收盘(NOW+5h)之前
            # —— 那一根还在形成中。
            now=lambda: NOW + timedelta(hours=4, minutes=30),
        )

        await run_briefly(collector, seconds=0.15)

        stored = {k.open_time for k in repository.all_klines}
        assert (NOW + timedelta(hours=4)) not in stored, (
            "最后那根尚未收盘,缺口回补不该把它写进历史表;"
            f"实际落库的是 {sorted(t.strftime('%H:%M') for t in stored)}"
        )
        assert (NOW + timedelta(hours=3)) in stored, "已收盘的那几根必须照常补上"


@contextlib.contextmanager
def caplog_at_warning():
    """收集 WARNING 及以上的日志记录。

    不用 pytest 的 `caplog` fixture:这一组用例是 async 的,而被测代码在
    另一个 task 里打日志,直接挂 handler 更直接也更好读。
    """
    import logging

    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Collect(level=logging.WARNING)
    root = logging.getLogger("app.services.realtime")
    root.addHandler(handler)
    previous = root.level
    root.setLevel(logging.WARNING)
    try:
        yield records
    finally:
        root.removeHandler(handler)
        root.setLevel(previous)



class TestReconnectsAreVisibleFromOutsideTheProcess:
    """每一次重连都要打日志,不能只记在内存的 `stats` 里。

    **`stats.reconnects` 只在 `app/cli.py::_run_collect` 退出时打印一次,
    而生产里这个进程是 `--seconds 0` 永不退出的。** 也就是说在这条日志之前,
    一条流反复重连、反复失败,从进程外面**完全看不见**。

    实测吃过这个亏:K 线与标记价流双双停了 5 小时,采集器日志 30 分钟一行
    没有 —— 分不清是"看门狗在反复重连但修不好"还是"看门狗压根没触发"。
    没有这条日志,这两种情况在外部观察下长得一模一样,而它们要采取的行动
    完全相反。

    与"停下来是对的,但无声地停下来不对"是同一条:**重连是对的,但无声地
    重连不对。**
    """

    async def test_a_reconnect_names_the_stream_and_the_reason(self) -> None:

        redis = FakeRedis()
        adapter = StreamingAdapter(
            mark_script=[ConnectionError("坏了")],
            trade_script=[trade("64800")],
        )
        collector = RealtimeCollector(
            adapter, redis, [SYMBOL],  # type: ignore[arg-type]
            retry_policy=NO_JITTER, now=FROZEN_CLOCK,
        )

        with caplog_at_warning() as records:
            await run_briefly(collector, seconds=0.1)

        reconnect_lines = [r for r in records if "流断开" in r.getMessage()]
        assert reconnect_lines, "重连必须打日志,否则从进程外面看不见"
        message = reconnect_lines[0].getMessage()
        assert "标记价" in message, (
            f"日志要点名是哪条流断了,否则三条流混在一起分不清;实际是 {message!r}"
        )
        assert "ConnectionError" in message, "要带上断开的原因"

    async def test_a_healthy_stream_logs_nothing(self) -> None:
        """**反向那一半:正常的流不该产生噪声。**

        这轮刚花力气把实盘对账的重复 traceback 压下去,不能在这里再造一个
        每 3 分钟一行的新噪声源。
        """
        redis = FakeRedis()
        adapter = StreamingAdapter(trade_script=[trade("64800"), trade("64810")])
        collector = RealtimeCollector(
            adapter, redis, [SYMBOL],  # type: ignore[arg-type]
            retry_policy=NO_JITTER, now=FROZEN_CLOCK,
        )

        with caplog_at_warning() as records:
            await run_briefly(collector, seconds=0.1)

        assert not [r for r in records if "流断开" in r.getMessage()]


class TestAStreamThatTalksButStoresNothingIsAlsoDead:
    """流在持续推送、却一根 K 线都不落库 —— 同样要当作断线。

    **`_supervise` 的看门狗只能发现"流不说话了",发现不了"流在说话但说的
    全是没用的"。** 实测形态:K 线流持续推送当前**未收盘**的那根,
    `_store_if_closed` 正确地拒绝它,于是消息源源不断而库里一根新线都没有——
    停了 5.5 小时,看门狗一次没响,采集进程与容器健康检查全程正常,
    只有观察盘的审计行(`data_as_of` 显示数据龄一小时一小时往上涨)记下了它。

    这是本会话所有健康信号的同一个毛病:**量的东西不对**。采集器健康检查量
    成交流的新鲜度,漏掉 K 线流的死亡;看门狗量消息到达,漏掉存储停滞。

    判据用 2 个周期而不是几分钟:K 线本来就每周期才收盘一次,1h 周期下
    "三分钟没落库"完全正常;2 个周期意味着整整错过了一次收盘。
    """

    async def test_the_stall_check_fires_after_two_intervals_without_a_store(self) -> None:
        """直接测决策点 `_raise_if_storage_stalled`。

        **不走完整的流水线是刻意的:** 生产里推送的是"随时间前进的当前那根",
        它永远不收盘;而在测试里如果让时钟走过两个周期,那根固定的线就会
        收盘并被正常存下来 —— 想同时满足"时间走过 2 小时"和"这根线始终
        不收盘",只能让推送内容跟着时钟动,那样构造出来的用例读起来比它
        要守的规则还难懂。决策逻辑本身在这个方法里,直接钉它。
        """
        clock = {"now": NOW}
        collector = RealtimeCollector(
            StreamingAdapter(), FakeRedis(), [SYMBOL],  # type: ignore[arg-type]
            interval="1h",
            market_data=RecordingRepository(),  # type: ignore[arg-type]
            instrument_ids={SYMBOL: 1},
            now=lambda: clock["now"],
        )

        collector._raise_if_storage_stalled()  # 第一次:建立基线,不该抛
        clock["now"] = NOW + timedelta(hours=1, minutes=30)
        collector._raise_if_storage_stalled()  # 1.5 个周期:还在容忍范围内

        clock["now"] = NOW + timedelta(hours=2, minutes=30)
        with pytest.raises(KlineStorageStalledError, match="没有任何一根落库"):
            collector._raise_if_storage_stalled()

    async def test_a_store_resets_the_stall_clock(self) -> None:
        """落库成功要把计时重置 —— 否则一条正常的流跑满两个周期后会自炸。"""
        clock = {"now": NOW}
        repository = RecordingRepository()
        collector = RealtimeCollector(
            StreamingAdapter(), FakeRedis(), [SYMBOL],  # type: ignore[arg-type]
            interval="1h",
            market_data=repository,  # type: ignore[arg-type]
            instrument_ids={SYMBOL: 1},
            now=lambda: clock["now"],
        )
        collector._raise_if_storage_stalled()

        # 一个半小时后正常存下一根(那根线早已收盘)
        clock["now"] = NOW + timedelta(hours=1, minutes=30)
        await collector._store_if_closed(SYMBOL, make_klines(NOW - timedelta(hours=3), 1)[0])
        assert repository.all_klines, "前提:这根应当被存下来"

        # 再过一个半小时 —— 距上次落库只有 1.5 个周期,不该抛
        clock["now"] = NOW + timedelta(hours=3)
        collector._raise_if_storage_stalled()

    async def test_a_stream_that_actually_stores_is_left_alone(self) -> None:
        """**反向那一半:正常落库的流不能被这道检查打断。**

        1h 周期下两次落库之间本来就隔一个小时,判据要是设成"几分钟没落库
        就重连",正常的流会被打成半死不活 —— 那比原来的问题更糟。
        """
        repository = RecordingRepository()
        bars = make_klines(NOW - timedelta(hours=5), 5)
        adapter = StreamingAdapter(kline_script=[(SYMBOL, b) for b in bars])
        collector = RealtimeCollector(
            adapter, FakeRedis(), [SYMBOL],  # type: ignore[arg-type]
            interval="1h",
            market_data=repository,  # type: ignore[arg-type]
            instrument_ids={SYMBOL: 1},
            retry_policy=NO_JITTER,
            now=lambda: NOW,
        )

        await run_briefly(collector, seconds=0.15)

        assert repository.all_klines, "这几根都已收盘,应当正常落库"
        assert collector.stats.klines.reconnects == 0, "正常落库的流不该被打断"


class TestReStoringTheSameBarIsNotProgress:
    """反复写同一根**已经存过**的线,不算"存储在推进"。

    **这是本会话第四次栽在「量的东西不对」上,前三次是:**
    容器健康检查量成交流的新鲜度(漏掉 K 线流死亡)、`_supervise` 看门狗量
    消息有没有到达(漏掉存储停滞)、上一版停滞检查量「调用了 upsert」
    (漏掉这一条)。

    `upsert_klines` 用的是 `ON CONFLICT DO NOTHING`,返回值是**实际新增行数**
    —— 它的文档字符串明写了"不含被 DO NOTHING 跳过的"。上一版把这个返回值
    丢掉了,于是流反复推送同一根已存过的线时:收盘检查通过、upsert 被调用、
    写入 0 行,而计时被刷新 —— 停滞检查永远不响。

    实测代价:K 线停更 **9.5 小时**,`_raise_if_storage_stalled` 一次没触发,
    容器全程 healthy。
    """

    async def test_a_duplicate_bar_does_not_reset_the_stall_clock(self) -> None:
        clock = {"now": NOW}
        repository = RecordingRepository()
        collector = RealtimeCollector(
            StreamingAdapter(), FakeRedis(), [SYMBOL],  # type: ignore[arg-type]
            interval="1h",
            market_data=repository,  # type: ignore[arg-type]
            instrument_ids={SYMBOL: 1},
            now=lambda: clock["now"],
        )
        collector._raise_if_storage_stalled()  # 建立基线

        bar = make_klines(NOW - timedelta(hours=3), 1)[0]
        await collector._store_if_closed(SYMBOL, bar)  # 第一次:真的写进去了
        assert repository.all_klines == [bar]

        # 之后反复推同一根 —— 生产里流恢复后重放缓存就是这个形状。
        repository.next_inserted = 0  # ON CONFLICT DO NOTHING:写入 0 行
        clock["now"] = NOW + timedelta(hours=1)
        await collector._store_if_closed(SYMBOL, bar)
        clock["now"] = NOW + timedelta(hours=2, minutes=30)
        await collector._store_if_closed(SYMBOL, bar)

        with pytest.raises(KlineStorageStalledError):
            collector._raise_if_storage_stalled()

    async def test_a_genuinely_new_bar_does_reset_it(self) -> None:
        """**反向那一半:真的新增了行,就必须重置计时。**

        否则一条完全正常的流跑满两个周期后会自炸重连。
        """
        clock = {"now": NOW}
        repository = RecordingRepository()
        collector = RealtimeCollector(
            StreamingAdapter(), FakeRedis(), [SYMBOL],  # type: ignore[arg-type]
            interval="1h",
            market_data=repository,  # type: ignore[arg-type]
            instrument_ids={SYMBOL: 1},
            now=lambda: clock["now"],
        )
        collector._raise_if_storage_stalled()

        clock["now"] = NOW + timedelta(hours=1, minutes=30)
        await collector._store_if_closed(SYMBOL, make_klines(NOW - timedelta(hours=3), 1)[0])

        clock["now"] = NOW + timedelta(hours=3)
        collector._raise_if_storage_stalled()  # 距上次真实写入仅 1.5 周期,不该抛


class TestOnlyTheKlineStreamTouchesTheDatabaseOnReconnect:
    """断线回补只能由 K 线流来做,其它两条流不许碰数据库。

    `_backfill_gap_after_reconnect` 用的是 `self.market_data` 里那**一个**
    `AsyncSession`,而三条流是三个 `asyncio.create_task`。断线往往是三条一起
    (同一个 WebSocket 端点),原先三条都会去调它——**并发使用同一个
    AsyncSession,而 SQLAlchemy 明确不支持**。何况成交流和标记价流去回补
    **K 线**的缺口本身就没有意义。

    修法不是加锁,是取消共享:数据库会话只属于 K 线流这一个任务。锁的语义是
    "多个任务安全地共用一个资源",而这里正确的语义是"这个资源只属于一个任务"
    ——后者不需要锁,也不会因为将来有人忘了加锁而回退。
    """

    async def test_a_trade_stream_reconnect_does_not_backfill(self) -> None:
        # **必须配上 market_data**,否则"没有回补"可能只是因为压根没接数据库,
        # 这条用例就什么也没验证。
        adapter = StreamingAdapter(
            trade_script=[trade("64800"), ConnectionError("成交流断了")],
            rest_klines=make_klines(NOW - timedelta(hours=5), 5),
        )
        collector = RealtimeCollector(
            adapter,
            FakeRedis(),  # type: ignore[arg-type]
            [SYMBOL],
            market_data=RecordingRepository(),  # type: ignore[arg-type]
            instrument_ids={SYMBOL: 1},
            retry_policy=NO_JITTER,
            now=FROZEN_CLOCK,
        )

        await run_briefly(collector, seconds=0.15)

        assert collector.stats.trades.reconnects >= 1, "前提没成立:成交流没有重连过"
        assert adapter.rest_calls == [], (
            "成交流重连时去回补了 K 线缺口:它和 K 线流共用同一个 AsyncSession,"
            f"并发调用会踩到一起。实际发生了 {len(adapter.rest_calls)} 次 REST 回补"
        )

    async def test_the_kline_stream_still_backfills(self) -> None:
        """**反向那一半**:别把"限制成一条流"做成"谁也不补了"。

        缺口回补是重连逻辑的重点而不是附属品——没有它,每次断线都在历史数据
        里留一个永久的洞。
        """
        adapter = StreamingAdapter(
            kline_script=[
                (SYMBOL, make_klines(NOW - timedelta(hours=6), 1)[0]),
                ConnectionError("K线流断了"),
            ],
            rest_klines=make_klines(NOW - timedelta(hours=5), 5),
        )
        collector = RealtimeCollector(
            adapter,
            FakeRedis(),  # type: ignore[arg-type]
            [SYMBOL],
            market_data=RecordingRepository(),  # type: ignore[arg-type]
            instrument_ids={SYMBOL: 1},
            retry_policy=NO_JITTER,
            now=FROZEN_CLOCK,
        )

        await run_briefly(collector, seconds=0.15)

        assert collector.stats.klines.reconnects >= 1, "前提没成立:K 线流没有重连过"
        assert adapter.rest_calls, "K 线流重连之后没有回补缺口,洞就永久留下了"


class _DeadSilentAdapter(StreamingAdapter):
    """连上了,然后一条消息都不来,也不断开、不报错。

    这正是最难发现的形态:进程健康、事件循环正常、没有任何异常可以捕获。
    """

    async def _replay(self, script: list[Any]) -> AsyncIterator[Any]:
        await asyncio.sleep(3600)
        yield  # pragma: no cover — 永远走不到,只是让它成为异步生成器


class TestAStreamThatNeverRecoversKillsTheProcess:
    """重连救不回来时,进程必须**主动退出**,而不是无限重连下去。

    这一条修的不是"报警没响",是"报警响了没人听":

    容器健康检查本来就能正确发现这件事(判据是 3 分钟内没有成交)。
    2026-09-08 那次它在 07:30 前后就已经报 unhealthy——然后**报了两个半小时,
    什么也没发生**,直到有人手动 `docker compose restart collector`。
    原因是 **Docker 的 `restart` 策略只对进程退出生效,不会因为 unhealthy
    重启容器**。信号是对的,缺的是执行机构。

    看门狗必须在所有流**之外**:挂住的任务连日志都打不出来,更不可能自己
    宣布自己死了。能自己喊救命的故障不需要看门狗,需要看门狗的故障喊不出来。
    """

    async def test_it_raises_so_the_process_exits_nonzero(self) -> None:
        from app.services import realtime as realtime_module

        redis = FakeRedis()
        collector = RealtimeCollector(
            _DeadSilentAdapter(), redis, [SYMBOL],  # type: ignore[arg-type]
            retry_policy=NO_JITTER, now=FROZEN_CLOCK,
        )

        interval = realtime_module.WATCHDOG_INTERVAL
        fatal = realtime_module.FATAL_STREAM_SILENCE
        silence = realtime_module.MAX_STREAM_SILENCE
        realtime_module.WATCHDOG_INTERVAL = timedelta(milliseconds=10)
        realtime_module.FATAL_STREAM_SILENCE = timedelta(milliseconds=-1)
        realtime_module.MAX_STREAM_SILENCE = timedelta(seconds=30)  # 别让重连抢戏
        try:
            with pytest.raises(StreamWatchdogTrippedError) as caught:
                await asyncio.wait_for(collector.run(asyncio.Event()), timeout=5.0)
        finally:
            realtime_module.WATCHDOG_INTERVAL = interval
            realtime_module.FATAL_STREAM_SILENCE = fatal
            realtime_module.MAX_STREAM_SILENCE = silence

        assert "没有任何消息" in str(caught.value), (
            f"报错里要说清是哪条流、停了多久,实际是:{caught.value}"
        )

    async def test_a_healthy_collector_is_never_killed(self) -> None:
        """**反向那一半:这是个会杀进程的开关,误触的代价是反复重启。**

        正常出数据的采集器绝不能被它打断。一个动不动就触发的自杀开关比没有
        更糟——它会把"偶尔断线"变成"永远在重启"。
        """
        from app.services import realtime as realtime_module

        redis = FakeRedis()
        adapter = StreamingAdapter(
            trade_script=[trade("64800")],
            mark_script=[mark("64800")],
            kline_script=[(SYMBOL, make_klines(NOW - timedelta(hours=6), 1)[0])],
        )
        collector = RealtimeCollector(
            adapter, redis, [SYMBOL],  # type: ignore[arg-type]
            retry_policy=NO_JITTER, now=FROZEN_CLOCK,
        )

        interval = realtime_module.WATCHDOG_INTERVAL
        realtime_module.WATCHDOG_INTERVAL = timedelta(milliseconds=10)
        try:
            await run_briefly(collector, seconds=0.3)   # 不抛就是通过
        finally:
            realtime_module.WATCHDOG_INTERVAL = interval


class TestBackfillCountsAsStorageProgress:
    """缺口回补插进去的行,同样算"存储在推进"。

    写 `klines` 的路径有两条:WS 的 `_store_if_closed`,和重连后的
    `_backfill_gap_after_reconnect`。停滞检查问的是"有没有行真的进到表里",
    不是"是哪条代码路径放进去的"。

    **2026-09-08 实测的误报形态**(该检查上线以来第一次开火,而它报错了):
    交易所侧一小时内抖了二十多次,每次重连的缺口回补先把那几根插进去;WS 流
    随后推同样的已收盘线,`upsert_klines` 因 `ON CONFLICT DO NOTHING` 返回 0,
    于是 `_store_if_closed` 不推进时钟。两个周期后停滞检查开火,报
    "已 2:47:26 没有任何一根落库" —— **而那段时间的线一根不少,缺口 0 处。**

    这是缺陷 19 的修复("只有真的插入才算进展")与缺口回补撞出来的:那条
    规矩本身是对的,漏掉的是"另一条路径也会真的插入"。

    **代价不只是多一次重连。** 一个会在正常情况下开火的告警,等于把
    "存储停滞"这个信号本身作废了 —— 下次它真响的时候没人会当回事。
    """

    async def test_bars_written_by_the_gap_backfill_reset_the_stall_clock(self) -> None:
        clock = {"now": NOW}
        repository = RecordingRepository()
        adapter = StreamingAdapter(rest_klines=make_klines(NOW - timedelta(hours=5), 3))
        collector = RealtimeCollector(
            adapter, FakeRedis(), [SYMBOL],  # type: ignore[arg-type]
            interval="1h",
            market_data=repository,  # type: ignore[arg-type]
            instrument_ids={SYMBOL: 1},
            now=lambda: clock["now"],
        )
        collector._raise_if_storage_stalled()          # 建立基线
        collector._last_stored_bar[SYMBOL] = NOW - timedelta(hours=6)

        # WS 那条路径一根都没能真的写进去(推的全是已经存过的线)
        clock["now"] = NOW + timedelta(hours=2, minutes=30)
        await collector._backfill_gap_after_reconnect()

        assert collector.stats.gap_bars_backfilled > 0, (
            "前提没成立:这一轮回补根本没插进任何行,后面的断言就什么也没验证"
        )
        collector._raise_if_storage_stalled()  # 不该抛:行确实进表了

    async def test_a_backfill_that_inserted_nothing_is_still_not_progress(self) -> None:
        """**反向那一半:回补跑过但一行没插,不算进展。**

        否则只要重连够频繁,这道检查就永远不会响 —— 而"永远不响的检查"
        正是它当初要修的那个问题。
        """
        clock = {"now": NOW}
        repository = RecordingRepository()
        repository.next_inserted = 0                    # ON CONFLICT DO NOTHING
        adapter = StreamingAdapter(rest_klines=make_klines(NOW - timedelta(hours=5), 3))
        collector = RealtimeCollector(
            adapter, FakeRedis(), [SYMBOL],  # type: ignore[arg-type]
            interval="1h",
            market_data=repository,  # type: ignore[arg-type]
            instrument_ids={SYMBOL: 1},
            now=lambda: clock["now"],
        )
        collector._raise_if_storage_stalled()
        collector._last_stored_bar[SYMBOL] = NOW - timedelta(hours=6)

        clock["now"] = NOW + timedelta(hours=2, minutes=30)
        await collector._backfill_gap_after_reconnect()

        assert collector.stats.gap_bars_backfilled == 0, "前提没成立:这一轮不该插进任何行"
        with pytest.raises(KlineStorageStalledError):
            collector._raise_if_storage_stalled()


class TestARestartDoesNotLeaveTheHoleItWokeUpIn:
    """新进程必须补上**它启动之前**的洞,不能只补自己活着时开的。

    `_backfill_gap_after_reconnect` 用 `_last_stored_bar` 定回补区间,而那是
    进程内状态。它空着起步时,每个 symbol 都拿到 `since=None` 而被直接跳过
    —— 于是重启等于宣布"停机期间的数据不要了"。

    **2026-09-09 实测,而且正是新装的看门狗把这个问题顶到台面上的:**
    成交流 07:53 UTC 死掉,看门狗 08:05:45 判定救不回来、进程退出,容器
    08:05:49 拉起新进程 —— 一次 2.5 小时的故障被压到 12 分半,看门狗按设计
    工作了。但 07:00 UTC 那根仍然缺着:它 08:00 UTC 才收盘,那时流已经死了,
    而新进程醒来时既没见过它,也不知道自己该去找它。

    **看门狗让重启变成常态,重启就不能再是丢数据的时刻。** 一个让故障更频繁
    地"恢复"、每次恢复都掉一根线的系统,并不比原来那个卡死两个半小时的好。
    """

    async def test_it_backfills_from_the_last_bar_in_the_database(self) -> None:
        repository = RecordingRepository()
        adapter = StreamingAdapter(rest_klines=make_klines(NOW - timedelta(hours=5), 4))
        collector = RealtimeCollector(
            adapter,
            FakeRedis(),  # type: ignore[arg-type]
            [SYMBOL],
            interval="1h",
            market_data=repository,  # type: ignore[arg-type]
            instrument_ids={SYMBOL: 1},
            retry_policy=NO_JITTER,
            now=FROZEN_CLOCK,
            last_stored_bars={SYMBOL: NOW - timedelta(hours=6)},
        )

        await run_briefly(collector, seconds=0.1)

        assert adapter.rest_calls, (
            "启动时没有回补:新进程会带着停机期间的洞一直跑下去"
        )
        assert adapter.rest_calls[0] == NOW - timedelta(hours=6), (
            f"回补起点应当是库里最后一根,实际是 {adapter.rest_calls[0]}"
        )
        assert collector.stats.gap_bars_backfilled > 0, "回补跑了但一根都没落库"

    async def test_a_fresh_database_does_not_trigger_a_backfill(self) -> None:
        """**反向那一半:库里什么都没有时,别去凭空回补。**

        全新部署没有"停机期间"可言,起点也无从谈起。这时候发起 REST 拉取
        只是白花请求,还会把"启动即回补"这个信号变成噪音。
        """
        repository = RecordingRepository()
        adapter = StreamingAdapter(rest_klines=make_klines(NOW - timedelta(hours=5), 4))
        collector = RealtimeCollector(
            adapter,
            FakeRedis(),  # type: ignore[arg-type]
            [SYMBOL],
            interval="1h",
            market_data=repository,  # type: ignore[arg-type]
            instrument_ids={SYMBOL: 1},
            retry_policy=NO_JITTER,
            now=FROZEN_CLOCK,
        )

        await run_briefly(collector, seconds=0.1)

        assert adapter.rest_calls == [], (
            f"库里没有任何线却发起了回补:{adapter.rest_calls}"
        )
