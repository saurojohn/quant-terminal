"""实时行情采集服务测试(Task 8)。

**核心验证:断线后必须回补缺口。** WS 流永远不会回头补发断线期间的数据,
少了回补那一步,每次断线都会在历史里留下一个永久的洞——而且不会有任何报错。

不打真实网络也不用真实 Redis:交易所用可编程的假适配器(能按脚本抛断线),
Redis 用内存替身。`sleep` 注入为记录用的假函数,测试不真实等待。
"""

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.domain.market_data import Kline, MarkPrice, Trade
from app.exchanges.retry import RetryPolicy
from app.services.realtime import (
    MARK_PRICE_CHANNEL,
    MARK_PRICE_KEY,
    CollectorStats,
    RealtimeCollector,
    StreamStats,
    is_stale,
    read_mark_price,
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


class RecordingRepository:
    """记录写入的假仓储。返回值模拟 ON CONFLICT 的新增行数。"""

    def __init__(self) -> None:
        self.stored: list[tuple[int, str, list[Kline]]] = []

    async def upsert_klines(
        self, instrument_id: int, interval: str, klines: list[Kline]
    ) -> int:
        self.stored.append((instrument_id, interval, list(klines)))
        return len(klines)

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

        published = redis.messages_on(MARK_PRICE_CHANNEL)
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
        missed = make_klines(NOW, 5)
        adapter = StreamingAdapter(
            kline_script=[
                (SYMBOL, make_klines(NOW - timedelta(minutes=1), 1)[0]),
                ConnectionError("断线"),
            ],
            rest_klines=missed,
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
        assert len(redis.messages_on("quant:trade")) == 2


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
