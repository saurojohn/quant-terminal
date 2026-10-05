"""模拟盘的实时驱动(Task 23)。

`PaperTradingEngine` 本身不碰 Redis 也不碰交易所适配器——它只认
"这一笔成交价/标记价/资金费到了"这几个事件,方便脱离真实基础设施单独
测试(`tests/test_paper_engine.py` 证明了这点)。这个文件才是把 Task 8
广播到 Redis 的行情流,以及资金费定时结算,真正接到引擎上的地方。

**资金费没有现成的推送流。** Task 8 的 `RealtimeCollector` 只广播成交价
与标记价,没有订阅资金费——真实交易所的资金费率通常按固定周期公布/结算,
不是逐笔推送的东西。这里改成主动按周期轮询:每个持仓合约的下一次结算
时刻由 `funding_schedule` 算出来,时刻一到就调
`ExchangeAdapter.fetch_funding_history(symbol, limit=1)` 拿**真实结算的
费率**——不能猜,也不能拿上一次历史值顶替(费率每个周期都不同)。
"""

import asyncio
import contextlib
import json
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from redis.asyncio import Redis
from redis.asyncio.client import PubSub

from app.engine.funding import funding_schedule
from app.exchanges.base import ExchangeAdapter
from app.services.paper_engine import PaperTradingEngine
from app.services.realtime import mark_price_channel, trade_channel

logger = logging.getLogger(__name__)

FUNDING_POLL_INTERVAL_SECONDS = 30.0
"""资金费结算槽位的轮询粒度。结算周期以小时计,30 秒的检测延迟换来的是
"新开/平仓的持仓自动被下一轮扫描覆盖"这个简单性——不必为每个持仓单独
维护一个精确到秒的定时任务,持仓集合变化时也不需要额外的取消/重建逻辑。
"""


def last_settlement_slot(interval_hours: int, now: datetime) -> datetime:
    """`now` 所在的、已经过去的最近一个结算槽位。

    往回取整整一个周期的窗口,`funding_schedule` 在这个周期长度的窗口内
    保证至少有一个对齐槽位,取最后一个就是"最近的已过去槽位"。

    不带下划线前缀:`app/worker.py` 的 `settle_paper_funding` 定时任务
    (无状态扫描,不依赖这个文件里长驻的 `PaperTradingDriver`)复用同一个
    纯函数判断槽位,两处结算逻辑用同一个"槽位是什么"的定义,不允许分叉。
    """
    window_start = now - timedelta(hours=interval_hours)
    slots = list(funding_schedule(interval_hours, window_start, now))
    return slots[-1]


class PaperTradingDriver:
    """订阅 Redis 行情广播 + 定时结算资金费,驱动一个 `PaperTradingEngine`。"""

    def __init__(self, engine: PaperTradingEngine, redis: Redis, adapter: ExchangeAdapter) -> None:
        self.engine = engine
        self.redis = redis
        self.adapter = adapter
        self._last_settled: dict[str, datetime] = {}

    async def run(self, stop: asyncio.Event) -> None:
        pubsub: PubSub = self.redis.pubsub()
        await pubsub.subscribe(mark_price_channel(), trade_channel())

        market_task = asyncio.create_task(self._consume_market(pubsub, stop))
        funding_task = asyncio.create_task(self._run_funding_scheduler(stop))
        try:
            await stop.wait()
        finally:
            market_task.cancel()
            funding_task.cancel()
            for task in (market_task, funding_task):
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await pubsub.aclose()  # type: ignore[no-untyped-call]

    # ------------------------------------------------------------------
    # 行情广播:标记价驱动强平,成交价驱动挂单撮合
    # ------------------------------------------------------------------

    async def _consume_market(self, pubsub: PubSub, stop: asyncio.Event) -> None:
        watched = self.engine.watched_pairs()
        async for message in pubsub.listen():
            if stop.is_set():
                return
            if message["type"] != "message":
                continue
            try:
                await self._handle_market_message(message["channel"], message["data"], watched)
            except Exception:
                logger.exception("处理行情广播失败,跳过这一条: %r", message)

    async def _handle_market_message(
        self, channel: str, raw: str, watched: frozenset[tuple[str, str]]
    ) -> None:
        # **不静默丢弃。** 若调用方传进来的 Redis 客户端没开
        # `decode_responses=True`,`channel`/`raw` 会是 bytes——下面的字符串
        # 比较永远比不中,`_consume_market` 会看起来正常运行、实际上永远
        # 什么也不处理,而且不会有任何错误提示。这个坑很容易踩(实测在写
        # 这个驱动的测试时就踩了一次),值得在这里就地拦下来。
        if not isinstance(channel, str) or not isinstance(raw, str):
            raise TypeError(
                f"Redis pubsub 消息不是字符串(channel={type(channel).__name__}, "
                f"data={type(raw).__name__})——传入的 Redis 客户端是不是忘了开 "
                "decode_responses=True?"
            )

        payload = json.loads(raw)
        pair = (payload["exchange"], payload["symbol"])
        if pair not in watched:
            return  # 这条广播里所有交易所/合约混在一起,只处理引擎认识的那些

        symbol = payload["symbol"]
        ts = datetime.fromisoformat(payload["ts"])
        if channel == mark_price_channel():
            await self.engine.on_mark_price(symbol, Decimal(payload["mark_price"]), ts)
        elif channel == trade_channel():
            await self.engine.on_trade(symbol, Decimal(payload["price"]), ts)

    # ------------------------------------------------------------------
    # 资金费:轮询结算槽位,到点去交易所要真实费率
    # ------------------------------------------------------------------

    async def _run_funding_scheduler(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await self._check_funding_settlements()
            try:
                await asyncio.wait_for(stop.wait(), timeout=FUNDING_POLL_INTERVAL_SECONDS)
                return
            except TimeoutError:
                pass

    async def _check_funding_settlements(self) -> None:
        now = datetime.now(UTC)
        for symbol in list(self.engine.account.positions):
            instrument = self.engine.instrument_for(symbol)
            if instrument is None:
                continue
            slot = last_settlement_slot(instrument.funding_interval_hours, now)
            if self._last_settled.get(symbol) == slot:
                continue

            mark = self.engine.mark_price(symbol)
            if mark is None:
                continue  # 还没收到过这个合约的标记价,没法结算

            try:
                rates = await self.adapter.fetch_funding_history(symbol, limit=1)
            except Exception:
                logger.exception("拉取 %s 的资金费率失败,这一槽位跳过", symbol)
                continue
            if not rates:
                continue

            await self.engine.on_funding(symbol, rates[-1].rate, mark, slot)
            # 结算完补一次标记价驱动的强平判定——Task 14 记录的顺序陷阱:
            # 资金费本身就可能把账户推过强平线,不能默认"结算完就没事了"。
            await self.engine.on_mark_price(symbol, mark, slot)
            self._last_settled[symbol] = slot
