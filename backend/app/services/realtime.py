"""实时行情采集服务(Task 8)。

订阅 WebSocket 行情,写入 Redis 供看盘 UI 读取,并通过 pub/sub 广播;
K 线同时落库,断线重连后**自动回补断线期间的缺口**。

**三条设计原则:**

1. **断线是常态,不是异常。** WebSocket 连接必然会断——交易所重启、网络抖动、
   连接被中间设备回收。所以重连不是错误处理路径,而是主循环的一部分:
   断开 → 退避重连 → **回补缺口** → 继续。少了回补那一步,每次断线都会在
   历史数据里留下一个永久的洞。

2. **Redis 里的每个值都带时间戳。** 没有时间戳就无法区分"价格没变"和
   "数据流死了"——后者对模拟盘是致命的:强平判定会基于一个陈旧的标记价。
   消费方必须能自己判断数据新鲜度。

3. **K 线只在收盘后落库。** WS 推送的当前 K 线是**未收盘**的,其 high/low/close
   还会变。把未收盘 K 线写进历史表,会让回测读到一根随时间变化的"历史"——
   这是最隐蔽的未来函数之一。
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import redis.asyncio as aioredis

from app.config import get_settings
from app.domain.market_data import Kline, MarkPrice
from app.exchanges.base import ExchangeAdapter
from app.exchanges.retention import (
    INTERVAL_SECONDS,
    closed_bars_only,
    drop_page_placeholder,
)
from app.exchanges.retry import RetryPolicy, compute_delay
from app.repositories.market_data import MarketDataRepository


class StreamWatchdogTrippedError(RuntimeError):
    """一条流长时间没有任何进展,进程主动退出,把重启交给容器。

    和 `KlineStorageStalledError` 分开:那个说的是"流在说话但没落库",
    由流自己抛出、由重连逻辑接住;这个说的是"流已经不说话了,而且重连
    也没救回来",**没有任何一条流能自己抛出它** —— 挂住的任务连日志都
    打不出来,只能由外面的看门狗代它宣布死亡。
    """


class KlineStorageStalledError(RuntimeError):
    """K 线流还在吐消息,但长时间没有任何一根真的落库。

    单独一个类型而不是复用 `ConnectionError`:它在日志里要能一眼与真正的
    网络断开区分开 —— 两者的排查方向完全不同。
    """


logger = logging.getLogger(__name__)

MARK_PRICE_KEY = "mark_price:{exchange}:{symbol}"
LAST_TRADE_KEY = "last_trade:{exchange}:{symbol}"
_MARK_PRICE_CHANNEL_BASE = "quant:mark_price"
_TRADE_CHANNEL_BASE = "quant:trade"
_KLINE_CHANNEL_BASE = "quant:kline"


WATCHDOG_INTERVAL = timedelta(seconds=30)
"""外部看门狗多久检查一次各条流的进展。"""

FATAL_STREAM_SILENCE = timedelta(minutes=12)
"""一条流多久没有任何进展就判定"重连也救不回来",进程退出交给容器重启。

取 `MAX_STREAM_SILENCE` 的 4 倍:先让那个 3 分钟的看门狗有几次重连机会,
反复重连都不成功才升级成退出进程。

**为什么必须退出进程,而不是继续重连。** 容器健康检查本来就能正确发现这件事
(判据同样是 3 分钟没有成交),2026-09-08 那次它在 07:30 前后就已经报
unhealthy —— 然后报了两个半小时,什么也没发生。**Docker 的 `restart` 策略
只对进程退出生效,不会因为 unhealthy 重启容器。** 报警是对的,缺的是执行机构。

进程退出后 `restart: unless-stopped` 会拉起一个全新的事件循环和全新的连接,
这正是当时手动 `docker compose restart collector` 做的事——只不过它等了我
两个半小时。
"""

SHUTDOWN_TIMEOUT = timedelta(seconds=15)
"""停止时最多等各条流收尾多久,超过就不等了。

看门狗要对付的就是"任务卡住",而卡住的任务往往连 `cancel()` 都不响应。
无界地等它们收尾,等于把卡死从"跑的时候"挪到"停的时候"。
"""

STREAM_CLOSE_TIMEOUT = timedelta(seconds=10)
"""关闭一条已经出问题的订阅流最多等多久。

`_supervise` 的全部要点就是"任何一次等待都不能无界"。取消息那次包了
`wait_for`,善后那次 `aclose()` 起初没包 —— 而底层 WebSocket 已死时,
`aclose()` 恰恰是最容易回不来的那个 await。关不掉就放手:泄漏一条连接,
比整条流永久卡死轻得多。
"""

MAX_STREAM_SILENCE = timedelta(minutes=3)
"""一条订阅流最多可以多久不来任何消息,超过就当作它已经死了。

**`collector_health.MAX_FEED_AGE` 从这里引用,不各写一份。** 依赖方向是
`collector_health` → `realtime`(它要用 `LAST_TRADE_KEY`),所以定义放在这边。

误判的代价是一次多余的重连(外加一次缺口回补),漏判的代价是数小时的数据
空洞——实测见过 16.7 小时。
"""


def _channel(base: str) -> str:
    """给频道名加上和 key 一样的隔离前缀。

    **Redis 的 pub/sub 是全实例的,`SELECT` 对它没有任何作用。**
    key 靠 `REDIS_DB` 天然隔离(测试用 15 号库,常驻服务用 0 号),而
    `PUBLISH`/`SUBSCRIBE` 完全无视库号——两边用同一个频道名就是同一个频道。

    实测:`redis-cli -n 15 subscribe quant:mark_price` 收到的是采集器发往
    0 号库的真实行情,于是 `test_market_ws.py` 里"订阅 BTC 后断言收到的第一条
    是我刚发的那条"整条被真实流冲掉——表现为一条时有时无的失败,而且长得
    像功能缺陷。这正是上一次隔离失效时浪费掉时间的形态,区别只在于上次坏的
    是 key、这次是频道。

    0 号库保持原样(生产不改行为、不需要迁移),其余库带上库号。

    **这三个频道名一律通过这里取,不要再暴露裸常量**:留一个不带命名空间的
    常量在模块里,任何一处忘了包一层就会静默把隔离打穿,而症状还是那副
    "偶尔 flaky"的样子。
    """
    db = get_settings().redis_db
    return base if db == 0 else f"{base}:db{db}"


def mark_price_channel() -> str:
    return _channel(_MARK_PRICE_CHANNEL_BASE)


def trade_channel() -> str:
    return _channel(_TRADE_CHANNEL_BASE)


def kline_channel() -> str:
    return _channel(_KLINE_CHANNEL_BASE)


@dataclass
class StreamStats:
    """单条订阅流的运行统计。用于诊断"流还活着吗"。"""

    messages: int = 0
    reconnects: int = 0
    last_message_at: datetime | None = None
    last_error: str | None = None

    def is_stale(self, max_age: timedelta, now: datetime | None = None) -> bool:
        """超过 max_age 没收到消息即视为陈旧。

        流"看起来在跑"但实际没有数据,和流挂掉一样危险——尤其对模拟盘,
        陈旧的标记价会让强平判定失效。
        """
        if self.last_message_at is None:
            return True
        return (now or datetime.now(UTC)) - self.last_message_at > max_age


@dataclass
class CollectorStats:
    trades: StreamStats = field(default_factory=StreamStats)
    mark_prices: StreamStats = field(default_factory=StreamStats)
    klines: StreamStats = field(default_factory=StreamStats)
    gap_bars_backfilled: int = 0
    gap_backfill_errors: list[str] = field(default_factory=list)
    """回补失败的记录。

    **不静默吞掉**:回补一直在失败却看不见,等于以为缺口已被补上——
    而缺口正是断线重连要解决的核心问题。记录下来,由运维/健康检查发现。
    """


class RealtimeCollector:
    """把交易所的实时流接到 Redis 与数据库。"""

    def __init__(
        self,
        adapter: ExchangeAdapter,
        redis: aioredis.Redis,
        symbols: Sequence[str],
        *,
        interval: str = "1m",
        market_data: MarketDataRepository | None = None,
        instrument_ids: dict[str, int] | None = None,
        retry_policy: RetryPolicy | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        last_stored_bars: dict[str, datetime] | None = None,
    ) -> None:
        self.adapter = adapter
        self.redis = redis
        self.symbols = list(symbols)
        self.interval = interval
        self.market_data = market_data
        self.instrument_ids = instrument_ids or {}
        self.retry_policy = retry_policy or RetryPolicy()
        self._sleep = sleep
        # 时间源可注入:K 线收盘判定依赖"现在几点",挂在墙上时钟上会让
        # 测试变成掷骰子——同一份测试数据在不同时刻跑出不同结果。
        self._now = now
        self.stats = CollectorStats()
        # 每个合约最后一根**已落库**的 K 线时间,重连后据此确定回补区间。
        #
        # **由调用方从库里读出来传进来,不是从空的开始。** 空着起步时,
        # `_backfill_gap_after_reconnect` 对每个 symbol 都拿到 `since=None`
        # 而直接跳过 —— 也就是说**新进程补不上自己启动之前的洞**,它只补
        # "本进程活着时开的洞"。
        #
        # 2026-09-09 实测:看门狗把一次故障从 2.5 小时压到 12 分半(它按设计
        # 工作了),但重启之后 07:00 UTC 那根仍然缺着 —— 那根 08:00 UTC 才
        # 收盘,而流在 07:53 就死了,新进程醒来时既没见过它,也不知道自己
        # 该去找它。**看门狗让重启变频繁,重启就不能再是丢数据的时刻。**
        self._last_stored_bar: dict[str, datetime] = dict(last_stored_bars or {})
        self._last_store_at: datetime | None = None
        """最后一次**真的把一根 K 线写进库**的时刻(不是"最后收到一条消息")。

        **这两者不是一回事,而它们的差别正是一次 5.5 小时故障的成因。**
        `_consume_klines` 每收到一条消息就 yield,不管 `_store_if_closed` 有没有
        存下来;`_supervise` 的看门狗量的是 yield,于是流"在吐消息但一根线都
        不落库"时它完全不响 —— 实测中 K 线停更 5.5 小时,看门狗一次都没触发,
        采集进程与容器健康检查全程正常。

        与采集器健康检查那个毛病同源:**量的东西不对**。那个量成交流的新鲜度,
        漏掉了 K 线流的死亡;这个量消息到达,漏掉了存储停滞。"""

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------

    async def run(self, stop: asyncio.Event | None = None) -> None:
        """并发跑三条订阅流,任一断开只影响它自己。

        另外起一条**外部看门狗**。它必须在流之外,因为挂住的任务连日志都打
        不出来 —— 2026-09-08 实测:成交流与 K 线流卡死 2 小时 16 分,期间没有
        任何一行日志、没有任何一次重连尝试,而进程健康、事件循环正常空转。
        **能自己喊救命的故障不需要看门狗,需要看门狗的故障喊不出来。**
        """
        stop_event = stop or asyncio.Event()
        # **先补上启动之前的洞,再开始订阅。** 此刻还没有任何流在跑,数据库
        # 会话只有这一个任务在用,不存在并发问题。
        #
        # 不需要"库里有没有起点"的前置判断:`_backfill_gap_after_reconnect`
        # 本来就会跳过 `since is None` 的 symbol。加个 `if` 看着更谨慎,实际
        # 一行都没多挡住 —— 变异测试当场证明了它是空的(去掉它,反向用例
        # 照样绿)。
        await self._backfill_gap_after_reconnect()
        tripped: list[str] = []
        named_stats = (
            ("成交", self.stats.trades),
            ("标记价", self.stats.mark_prices),
            ("K线", self.stats.klines),
        )
        tasks = [
            asyncio.create_task(self._supervise(self._consume_trades, self.stats.trades, stop_event, "成交")),
            asyncio.create_task(
                self._supervise(self._consume_mark_prices, self.stats.mark_prices, stop_event, "标记价")
            ),
            asyncio.create_task(
                self._supervise(
                    self._consume_klines,
                    self.stats.klines,
                    stop_event,
                    "K线",
                    on_reconnect=self._backfill_gap_after_reconnect,
                )
            ),
        ]
        tasks.append(
            asyncio.create_task(self._watchdog(stop_event, named_stats, tripped))
        )
        try:
            await stop_event.wait()
        finally:
            for task in tasks:
                task.cancel()
            # **收尾也必须有上界,否则看门狗形同虚设。**
            #
            # 看门狗要处理的正是"任务卡住了"这件事,而卡住的任务很可能连
            # `cancel()` 都不响应(协程吞掉 CancelledError 继续 await 就会
            # 这样)。此处若无界地 `gather` 它们,看门狗喊了停、进程却停在
            # 收尾上——报警照样没有执行机构,只是卡住的位置换了一处。
            # **用 `asyncio.wait` 而不是 `wait_for(gather(...))`。**
            #
            # `wait_for` 超时后会再取消一次、并**等待取消完成**——对一个赖掉
            # 取消的任务来说,这和无界等待没有区别。实测:换成 `wait_for` 之后
            # 用例仍然要跑满外层 6 秒超时才结束。
            #
            # `asyncio.wait` 到点就返回,不追着任务再取消一次。没死透的任务
            # 留在事件循环里,由进程退出一并带走——那是它们唯一的死法。
            #
            # **这一行没有回归测试,是有意的。** 要测它得造一个赖掉取消的假
            # 任务,而那种任务会把 pytest 进程本身一起挂住(试过,整个用例
            # 文件从 5 秒变成跑不完)。**一条可能挂住测试套件的用例,比没有
            # 这条用例更糟。** 这里靠的是"收尾不能无界"这条不变量本身,以及
            # `asyncio.wait` 与 `wait_for` 的语义差别——后者超时后会再取消一次
            # 并等待取消完成,对赖掉取消的任务等于无界等待。
            await asyncio.wait(tasks, timeout=SHUTDOWN_TIMEOUT.total_seconds())
        if tripped:
            # 抛出去而不是安静返回:调用方(CLI)据此非零退出,容器才会重启。
            # 进程退出会把那些取消不掉的任务一并带走——这是它们唯一的死法。
            raise StreamWatchdogTrippedError(tripped[0])

    async def _watchdog(
        self,
        stop: asyncio.Event,
        named_stats: tuple[tuple[str, StreamStats], ...],
        tripped: list[str],
    ) -> None:
        """在所有流之外盯着它们的进展;谁长时间没动静就让整个进程退出。

        判据用 `stats.last_message_at`(`_record` 每收到一条消息就更新),
        不另造一套状态 —— 两份"最后活跃时间"迟早会有一份没人更新,那正是
        本会话反复栽的那类问题。

        起点用采集开始的时刻:进程刚起来时三条流都还没消息,不能当成故障。
        """
        started_at = self._now()
        while not stop.is_set():
            await self._sleep(WATCHDOG_INTERVAL.total_seconds())
            if stop.is_set():
                return
            now = self._now()
            for name, stats in named_stats:
                idle = now - (stats.last_message_at or started_at)
                if idle <= FATAL_STREAM_SILENCE:
                    continue
                reason = (
                    f"{name} 流已 {idle} 没有任何消息(上限 {FATAL_STREAM_SILENCE}),"
                    f"重连没能救回来;进程主动退出,交给容器重启"
                )
                logger.critical(reason, extra={"stream": name})
                tripped.append(reason)
                stop.set()
                return

    async def _supervise(
        self,
        consume: Callable[[], AsyncIterator[None]],
        stats: StreamStats,
        stop: asyncio.Event,
        stream_name: str = "?",
        on_reconnect: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """把一条订阅流跑成"永不放弃"的循环。

        **断线不是异常路径**:断开后退避重连,重连成功先跑 `on_reconnect`
        (K 线流用它回补缺口)再继续。重连次数记进 stats,便于发现"一直在
        重连"这种半死不活的状态——那比彻底断开更难察觉。

        **`on_reconnect` 只有 K 线流传。** 它原先是三条流各调一次
        `_backfill_gap_after_reconnect()`,而那个方法用的是 `self.market_data`
        里那一个 `AsyncSession` —— 三条流是三个 `asyncio.create_task`,断线时
        会同时进到这里,**并发使用同一个 AsyncSession,而 SQLAlchemy 明确不
        支持这么用**。何况成交流和标记价流去回补 **K 线**的缺口本身就没有意义。

        修法不是加锁,是**取消共享**:让数据库会话只被 K 线流这一个任务碰。
        锁是"多个任务安全地共用一个资源",而这里正确的语义是"这个资源只属于
        一个任务"——后者不需要锁,也不会因为将来有人忘了加锁而回退。
        """
        attempt = 0
        while not stop.is_set():
            # **每取一条消息都要设超时,不能裸 `async for`。**
            # 底层 WebSocket 会**静默**死亡:不抛异常、不关闭迭代器,只是
            # 再也不来消息。裸 `async for` 在这种情况下永远挂在那一次
            # `__anext__` 上——这个"永不放弃"的循环因此永远不知道出了事,
            # 流永久死亡而进程完全健康。
            #
            # 这与 `CcxtAdapter._fan_in` 修掉的那个是同一种症状、不同机制:
            # 那边是订阅任务死了没人看,这边是 await 挂住了没人管。实测:
            # 修好 `_fan_in` 之后 K 线流(走 `_fan_in`)活了 17 小时,而成交流
            # 与标记价流(走 `while True: await watch_*`,没有超时)在重启
            # 24 分钟后一起死了 16.7 小时——同一个采集进程、同一次重启。
            #
            # 放在这一层而不是每个 `watch_*` 里:一处覆盖全部三条流,也覆盖
            # 将来新增的流。超时算"故障"落进下面同一个重连分支,`stats.last_error`
            # 会记下 `TimeoutError`,`reconnects` 会涨——半死不活的状态因此
            # 可见,而不是无声地卡住。
            iterator = consume().__aiter__()
            try:
                while True:
                    await asyncio.wait_for(
                        iterator.__anext__(), timeout=MAX_STREAM_SILENCE.total_seconds()
                    )
                    attempt = 0  # 收到数据即认为连接健康,重置退避
                    if stop.is_set():
                        return
            except StopAsyncIteration:
                # 订阅正常结束(生产里 `watch_*` 是死循环,不会走到这里),
                # 当作一次断开去重连,而不是安静地退出监督循环。
                stats.last_error = "StopAsyncIteration: 订阅流结束"
                stats.reconnects += 1
                attempt += 1
                logger.warning(
                    "%s 流意外结束,重连(第 %d 次连续失败)",
                    stream_name, attempt, extra={"stream": stream_name},
                )
                await self._sleep(compute_delay(attempt, self.retry_policy, None))
                if on_reconnect is not None:
                    await on_reconnect()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — 任何故障都应重连而非终止采集
                stats.last_error = f"{type(exc).__name__}: {exc}"
                stats.reconnects += 1
                attempt += 1
                # **重连必须出声。** `stats.reconnects` 只在 `_run_collect` 退出时
                # 打印一次,而生产里这个进程是 `--seconds 0` 永不退出的——也就是
                # 说在此之前,一条流反复重连、反复失败,从进程外面**完全看不见**。
                #
                # 实测就吃了这个亏:K 线与标记价流双双停了 5 小时,采集器日志
                # 30 分钟一行没有,分不清"看门狗在反复重连但修不好"还是"看门狗
                # 压根没触发"。这与"停下来是对的,但无声地停下来不对"是同一条:
                # **重连是对的,但无声地重连不对。**
                #
                # 用 warning 而不是 info:一次重连是正常的,而这一行的价值在于
                # 连续多次时能在日志里连成一片,一眼看出"这条流在半死不活"。
                logger.warning(
                    "%s 流断开,%.1fs 后重连(第 %d 次连续失败):%s",
                    stream_name, delay := compute_delay(attempt, self.retry_policy, None),
                    attempt, stats.last_error,
                    extra={"stream": stream_name, "reconnects": stats.reconnects},
                )
                await self._sleep(delay)
                if on_reconnect is not None:
                    await on_reconnect()
            finally:
                # 超时是靠取消那次 `__anext__` 实现的,生成器停在半路上;
                # 不显式关掉,底层 WebSocket 连接会随着每次重连累积泄漏。
                #
                # **但关闭本身同样必须有上界。** `aclose()` 要把 GeneratorExit
                # 抛进停在 `watch_*` 上的生成器,底层 WS 已经死掉时那个协程
                # 可能永远回不来 —— 于是这个循环卡死在"善后"里,既不重连也
                # 不报错,从外面看和"流很安静"一模一样。
                #
                # 2026-09-08 实测:三条流同时被 Gate.io 的 ping-pong 超时打断,
                # 成交流与 K 线流此后 2 小时 16 分**一行日志都没有**,进程健康、
                # 事件循环空转、到交易所的 socket 只剩标记价那一条。
                #
                # 关不掉就放手:泄漏一条连接,比整条流永久卡死轻得多。
                # `CancelledError` 是 BaseException,不会被这里吞掉——
                # 进程真要退出时仍然退得干净。
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        iterator.aclose(),  # type: ignore[attr-defined]
                        timeout=STREAM_CLOSE_TIMEOUT.total_seconds(),
                    )

    # ------------------------------------------------------------------
    # 三条流
    # ------------------------------------------------------------------

    async def _consume_trades(self) -> AsyncIterator[None]:
        async for symbol, trade in self.adapter.watch_trades(self.symbols):
            payload = {
                "exchange": self.adapter.name,
                "symbol": symbol,
                "price": str(trade.price),
                "qty": str(trade.qty),
                "ts": trade.ts.isoformat(),
                # **和标记价那条记录保持一致地带上本地收到时刻。**
                # 少了它,消费方就只能拿交易所时钟 `ts` 去判新鲜度,而
                # `is_stale()` 明确以 `received_at` 为准(两边时钟可能有偏差,
                # 真正关心的是"我方多久没收到新数据了")。这个字段缺失的直接
                # 后果是 `paper_engine._current_price` 没法判断这笔成交有多旧,
                # 于是成交流死掉之后它会一直拿冻结的价格当"当前价"。
                "received_at": self._now().isoformat(),
            }
            await self.redis.hset(  # type: ignore[misc]
                LAST_TRADE_KEY.format(exchange=self.adapter.name, symbol=symbol),
                mapping=payload,
            )
            await self.redis.publish(trade_channel(), json.dumps(payload))
            self._record(self.stats.trades)
            yield None

    async def _consume_mark_prices(self) -> AsyncIterator[None]:
        async for symbol, mark in self.adapter.watch_mark_price(self.symbols):
            await self._store_mark_price(symbol, mark)
            self._record(self.stats.mark_prices)
            yield None

    async def _store_mark_price(self, symbol: str, mark: MarkPrice) -> None:
        payload = {
            "exchange": self.adapter.name,
            "symbol": symbol,
            "mark_price": str(mark.mark_price),
            "index_price": str(mark.index_price) if mark.index_price is not None else "",
            # 时间戳是必需的:消费方要靠它判断数据是否陈旧。没有它就无法
            # 区分"价格没变"和"数据流死了"。
            "ts": mark.ts.isoformat(),
            "received_at": self._now().isoformat(),
        }
        await self.redis.hset(  # type: ignore[misc]
            MARK_PRICE_KEY.format(exchange=self.adapter.name, symbol=symbol),
            mapping=payload,
        )
        await self.redis.publish(mark_price_channel(), json.dumps(payload))

    async def _consume_klines(self) -> AsyncIterator[None]:
        async for symbol, kline in self.adapter.watch_klines(self.symbols, self.interval):
            await self.redis.publish(
                kline_channel(),
                json.dumps(
                    {
                        "exchange": self.adapter.name,
                        "symbol": symbol,
                        "interval": self.interval,
                        "open_time": kline.open_time.isoformat(),
                        "close": str(kline.close),
                    }
                ),
            )
            await self._store_if_closed(symbol, kline)
            self._record(self.stats.klines)
            self._raise_if_storage_stalled()
            yield None

    def _raise_if_storage_stalled(self) -> None:
        """流还在吐消息、却长时间一根线都没落库时,当作断线抛出去。

        **`_supervise` 的看门狗只能发现"流不说话了",发现不了"流在说话但
        说的全是没用的"。** 实测形态:K 线流持续推送当前**未收盘**的那根
        (`_store_if_closed` 正确地拒绝它),消息因此源源不断,而库里一根新线
        都没有 —— 停了 5.5 小时,看门狗一次没响,容器健康检查全程绿。

        判据用 2 个周期而不是几分钟:K 线**本来就**每个周期才收盘一次,
        1h 周期下"三分钟没落库"是完全正常的。2 个周期意味着"整整错过了一次
        收盘",那才是异常。代价是 1h 周期下最长 2 小时才发现 —— 比无上限地
        卡死好,而且这期间自动调仓那边的陈旧兜底(3 个周期)仍然拦着,
        不会拿旧数据下单。

        没配置落库(`market_data is None`)时不判:那种模式下本来就不该有
        落库,拿它当故障是误报。
        """
        if self.market_data is None:
            return
        seconds = INTERVAL_SECONDS.get(self.interval)
        if seconds is None:
            return
        if self._last_store_at is None:
            # 还没存过任何一根:进程刚起来,给它一个周期的宽限,否则每次启动
            # 都会先自炸一次重连。
            self._last_store_at = self._now()
            return
        stalled_for = self._now() - self._last_store_at
        if stalled_for > timedelta(seconds=seconds) * 2:
            self._last_store_at = self._now()  # 重连后重新计时,避免连环触发
            raise KlineStorageStalledError(
                f"K 线流仍在推送消息,但已 {stalled_for} 没有任何一根落库"
                f"(周期 {self.interval},上限 2 个周期)"
            )

    async def _store_if_closed(self, symbol: str, kline: Kline) -> None:
        """只落库**已收盘**的 K 线。

        WS 推送的当前 K 线是未收盘的,high/low/close 还会继续变。把它写进
        历史表,回测就会读到一根随时间变化的"历史 K 线"——最隐蔽的未来函数
        之一,而且回测曲线照样画得出来,只是描述的是一个不存在的市场。
        """
        if self.market_data is None:
            return
        instrument_id = self.instrument_ids.get(symbol)
        if instrument_id is None:
            return

        step = timedelta(seconds=INTERVAL_SECONDS.get(self.interval, 60))
        if self._now() < kline.open_time + step:
            return  # 尚未收盘

        # **只有真的新增了行才算"存储在推进"。** `upsert_klines` 用的是
        # `ON CONFLICT DO NOTHING`,返回值是**实际新增行数**(它的文档字符串
        # 明写了"不含被 DO NOTHING 跳过的")。流反复推送**同一根已经存过**的线
        # 时,收盘检查会通过、upsert 会被调用、而写入 0 行 —— 把这种情况当成
        # 推进,停滞检查就永远不会响。
        #
        # 实测:上一版把返回值丢掉了,于是 K 线停更 9.5 小时而
        # `_raise_if_storage_stalled` 一次没触发。这是本会话第四次栽在
        # 「量的东西不对」上(容器健康检查量成交流、`_supervise` 看门狗量消息
        # 到达、上一版停滞检查量「调用了 upsert」),而且是在我刚把前三次
        # 总结成一张表之后。
        inserted = await self.market_data.upsert_klines(
            instrument_id, self.interval, [kline]
        )
        if inserted:
            self._last_store_at = self._now()
        # **必须在这里提交,采集器就是这条写入路径的调用方。** 本项目的约定是
        # 仓储层不提交、由调用方提交(`app/repositories` 里 0 处 commit),而
        # 采集器的调用方 `app/cli.py::_run_collect` 把一个 session 开着跑到进程
        # 结束,中间没有任何提交点——`async with session_factory()` 退出时是
        # 关闭并回滚,不是提交。少了这一行,`--store` 从来没有真正落过一根
        # K 线:实测连续采集 9 小时后 `klines` 里该周期仍是 0 行,而进程一切
        # 正常、健康检查全绿(健康检查看的是 Redis 里的成交新鲜度,而
        # `_store_mark_price` 只写 Redis——唯一进 Postgres 的就是这里)。
        await self.market_data.session.commit()
        self._last_stored_bar[symbol] = max(
            self._last_stored_bar.get(symbol, kline.open_time), kline.open_time
        )

    def _record(self, stats: StreamStats) -> None:
        stats.messages += 1
        stats.last_message_at = self._now()

    # ------------------------------------------------------------------
    # 重连后的缺口回补
    # ------------------------------------------------------------------

    async def _backfill_gap_after_reconnect(self) -> None:
        """用 REST 补齐断线期间缺失的 K 线。

        **这一步是重连逻辑的重点,不是附属品。** 没有它,每次断线都会在历史
        数据里留下一个永久的洞——而 WS 流本身永远不会回头补发。
        """
        if self.market_data is None:
            return

        for symbol in self.symbols:
            instrument_id = self.instrument_ids.get(symbol)
            if instrument_id is None:
                continue
            since = self._last_stored_bar.get(symbol)
            if since is None:
                continue
            try:
                klines = await self.adapter.fetch_klines(
                    symbol, self.interval, since=since, limit=1000
                )
            except Exception as exc:  # noqa: BLE001 — 回补失败不该中断采集
                # 但也**不能静默吞掉**:一直补不上却看不见,等于以为缺口
                # 已被补上。记进 stats,由健康检查暴露出来。
                self.stats.gap_backfill_errors.append(
                    f"{symbol}: {type(exc).__name__}: {exc}"
                )
                continue
            # **这里同样只收已收盘的线。** 交易所的 REST 会把当前正在形成的
            # 那根一起返回,而 `upsert_klines` 是 `ON CONFLICT DO NOTHING`——
            # 半成品写进去就永久冻结。这条路径此前漏了这道规矩,而它下面
            # 40 行的 `_store_if_closed` 把违反它称为"最隐蔽的未来函数之一"。
            # 规矩收口在 `retention.closed_bars_only`,三条写入路径共用一份。
            # 页末那根是交易所给的占位(四价=上一根收盘、volume=0),
            # 和"未收盘"是两回事,`closed_bars_only` 拦不住它。规矩同样
            # 收口在 `retention`,三条写入路径共用一份。丢掉它不会留洞:
            # `_last_stored_bar` 停在已入库的那根上,下一次回补会从它
            # 之后重新取,那时它不在末位。
            klines = drop_page_placeholder(list(klines))
            klines = closed_bars_only(klines, self.interval, self._now())
            if not klines:
                continue
            inserted = await self.market_data.upsert_klines(
                instrument_id, self.interval, klines
            )
            # 同 `_store_if_closed`:不提交等于没补。缺口回补尤其不能漏——
            # 它的整个存在意义就是"断线期间的洞不能留在历史数据里"。
            await self.market_data.session.commit()
            if inserted:
                # **回补也是"存储在推进"。** 停滞检查问的是"有没有行真的进到
                # 表里",不是"是哪条代码路径放进去的"——写这张表的路径有两条。
                #
                # 2026-09-08 实测的误报形态:交易所侧一小时内抖了 20 多次,
                # 每次重连的缺口回补先把那几根插进去;WS 流随后推同样的已收盘
                # 线,`upsert_klines` 因 `ON CONFLICT DO NOTHING` 返回 0,
                # `_store_if_closed` 于是不推进时钟。两个周期之后停滞检查开火,
                # 报"已 2:47:26 没有任何一根落库"——**而那段时间的线一根不少,
                # 缺口 0 处**。
                #
                # 这是缺陷 19 那个修复("只有真的插入才算进展")与缺口回补
                # 撞出来的:那条规矩是对的,漏的是"另一条路径也会真的插入"。
                self._last_store_at = self._now()
            self.stats.gap_bars_backfilled += inserted
            self._last_stored_bar[symbol] = klines[-1].open_time


async def read_mark_price(
    redis: aioredis.Redis, exchange: str, symbol: str
) -> dict[str, str] | None:
    """读取 Redis 中的最新标记价。消费方应自行检查 `ts` 判断是否陈旧。"""
    key = MARK_PRICE_KEY.format(exchange=exchange, symbol=symbol)
    data: dict[bytes | str, bytes | str] = await redis.hgetall(key)  # type: ignore[misc]
    if not data:
        return None
    return {
        (k.decode() if isinstance(k, bytes) else k): (
            v.decode() if isinstance(v, bytes) else v
        )
        for k, v in data.items()
    }


def is_stale(payload: dict[str, str], max_age: timedelta, now: datetime | None = None) -> bool:
    """判断 Redis 里的行情是否已陈旧。

    以 `received_at`(本地收到时刻)而非 `ts`(交易所时刻)为准:两者的时钟
    可能有偏差,而我们真正关心的是"我方多久没收到新数据了"。
    """
    received = payload.get("received_at")
    if not received:
        return True
    return (now or datetime.now(UTC)) - datetime.fromisoformat(received) > max_age
