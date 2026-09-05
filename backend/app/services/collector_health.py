"""实时行情采集进程的存活信号。

**理由和 `live_health.py` 一模一样:进程"活着"不等于它"在干活"。**
`docker-compose.yml` 的 `restart: unless-stopped` 只在进程**退出**时重启,
而采集器完全可能进程还在、WebSocket 却早就断了或者一条消息都没收到 ——
实测见过这个症状:行情页「最新价」整列是 `—`,而采集进程 Up。

**但这里的判据比 `live_health` 那套心跳更强一档:直接看数据本身新不新,
而不是看某个协程有没有在报到。** 心跳只能证明"那段代码还在跑",
数据时间戳能证明"交易所的消息真的进来了"。采集器本来就把每笔成交写成
`last_trade:{exchange}:{symbol}`(带 `ts` 字段),这个信号是现成的,
不需要再造一个心跳键。

**判据是"至少有一个订阅的合约最近成交过",不是"每个都新鲜"。**
冷门合约几分钟没有成交是正常的,要求全部新鲜会把正常状态误判成故障;
而只要 WebSocket 还通着,BTC 这类合约每几秒就有成交 —— 全部订阅合约
一起沉默几分钟,只可能是流断了。
"""

from datetime import UTC, datetime, timedelta

from redis.asyncio import Redis

from app.services.realtime import LAST_TRADE_KEY, MAX_STREAM_SILENCE

MAX_FEED_AGE = MAX_STREAM_SILENCE
"""与 `realtime.MAX_STREAM_SILENCE` 是同一个数,不各写一份。

一边判"这条流是不是该重连了",一边判"这份行情还能不能用"——两个判断
用不同的阈值,只会让"健康检查说好、实际已经断了"那种缝隙重新出现。
"""
"""多久没有任何成交就判定为流断了。

三分钟是留给"交易所短暂静默 + 重连退避"的余量。采集器自己的重连是秒级的,
所以真正的断流会在三分钟内被发现;而把阈值压到一分钟以内,则会在夜间
成交稀疏的时段误报。
"""


async def feed_is_fresh(
    redis: Redis,
    exchange: str,
    symbols: list[str],
    *,
    max_age: timedelta = MAX_FEED_AGE,
    now: datetime | None = None,
) -> bool:
    """订阅的合约里,最近是否**至少有一个**产生过成交。

    与 `live_health.ws_subscription_is_alive` 同样是 fail-closed:读不到
    Redis、键不存在、时间戳解析不了,一律判定为不健康。健康检查在"拿不准"
    时应当报警,而不是放行。
    """
    if not symbols:
        return False
    reference = now or datetime.now(UTC)
    for symbol in symbols:
        raw = await redis.hget(LAST_TRADE_KEY.format(exchange=exchange, symbol=symbol), "ts")  # type: ignore[misc]
        if raw is None:
            continue
        text = raw.decode() if isinstance(raw, bytes) else str(raw)
        try:
            ts = datetime.fromisoformat(text)
        except ValueError:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        if reference - ts <= max_age:
            return True
    return False
