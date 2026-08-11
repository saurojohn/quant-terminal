"""实时行情 WebSocket(Task 9)。

`RealtimeCollector`(Task 8)把交易所的推送广播到三个 **全局** Redis
pub/sub 频道(mark_price / trade / kline),不区分订阅者要看哪个合约——
广播本身就是所有合约混在一起的。区分"这个连接想看什么"是这一层的职责:
每个 WebSocket 连接订阅这三个全局频道一次,收到消息后按客户端自己维护的
`(channel, exchange, symbol)` 集合过滤,不匹配的直接丢弃。

**为什么不是每个合约开一条 Redis 订阅**:一个连接可能同时订阅几十个合约,
Redis 端订阅频道数是有限资源,而且订阅/退订会有网络往返;固定订阅 3 个
全局频道 + 应用层过滤,把"订阅哪些合约"变成纯内存操作,退订也是零延迟的。
代价是**每条广播都会流经每个连接**做一次比对,但比对是 O(1) 集合查找,
在实际行情频率下可忽略。
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect
from redis.asyncio.client import PubSub
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import InvalidTokenError, decode_access_token
from app.config import Settings, get_settings
from app.db import get_session
from app.redis_client import get_redis
from app.repositories.trading import TradingRepository
from app.services.paper_engine import PAPER_ACCOUNT_CHANNEL
from app.services.realtime import KLINE_CHANNEL, MARK_PRICE_CHANNEL, TRADE_CHANNEL

router = APIRouter()
logger = logging.getLogger(__name__)


async def _session() -> AsyncIterator[AsyncSession]:
    async with get_session() as session:
        yield session

WS_POLICY_VIOLATION = 4401
"""浏览器原生 WebSocket 不支持自定义请求头,鉴权凭证只能走查询参数
(`?token=`),这个连接被拒绝的原因也就没法用标准 HTTP 401 表达——
4401 落在 RFC 6455 保留给应用自定义用途的 4000-4999 区间,数字上呼应
REST 那边的 401,前端能一眼认出来是同一类失败。
"""

CHANNELS = (MARK_PRICE_CHANNEL, TRADE_CHANNEL, KLINE_CHANNEL)
CHANNEL_LABELS = {
    MARK_PRICE_CHANNEL: "mark_price",
    TRADE_CHANNEL: "trade",
    KLINE_CHANNEL: "kline",
}
VALID_CHANNEL_LABELS = frozenset(CHANNEL_LABELS.values())


@router.websocket("/ws/market")
async def market_stream(websocket: WebSocket) -> None:
    await websocket.accept()

    subscriptions: set[tuple[str, str, str]] = set()
    redis = get_redis()
    pubsub: PubSub = redis.pubsub()
    await pubsub.subscribe(*CHANNELS)

    forward_task = asyncio.create_task(_forward_broadcasts(websocket, pubsub, subscriptions))
    try:
        await _handle_client_messages(websocket, subscriptions)
    except WebSocketDisconnect:
        pass
    finally:
        forward_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await forward_task
        # redis-py 未标注 PubSub.aclose() 的类型。
        await pubsub.aclose()  # type: ignore[no-untyped-call]


async def _handle_client_messages(
    websocket: WebSocket, subscriptions: set[tuple[str, str, str]]
) -> None:
    """读取客户端的订阅/退订指令,维护本连接关心的 (channel, exchange, symbol) 集合。

    协议:`{"action": "subscribe"|"unsubscribe", "channel": "mark_price"|"trade"|"kline",
    "exchange": "gateio", "symbol": "BTC/USDT:USDT"}`。
    不认识的消息回一条错误说明并继续——单条坏消息不该断开整条连接。
    """
    while True:
        raw = await websocket.receive_text()
        try:
            msg = json.loads(raw)
            action = msg["action"]
            channel = msg["channel"]
            exchange = msg["exchange"]
            symbol = msg["symbol"]
            if action not in ("subscribe", "unsubscribe"):
                raise ValueError(f"未知 action: {action}")
            if channel not in VALID_CHANNEL_LABELS:
                raise ValueError(f"未知 channel: {channel}")
        except (json.JSONDecodeError, KeyError, ValueError) as exc:
            await websocket.send_json({"type": "error", "detail": str(exc)})
            continue

        key = (channel, exchange, symbol)
        if action == "subscribe":
            subscriptions.add(key)
        else:
            subscriptions.discard(key)
        await websocket.send_json(
            {
                "type": "ack",
                "action": action,
                "channel": channel,
                "exchange": exchange,
                "symbol": symbol,
            }
        )


async def _forward_broadcasts(
    websocket: WebSocket, pubsub: PubSub, subscriptions: set[tuple[str, str, str]]
) -> None:
    """把匹配当前订阅集合的 Redis 广播转发给客户端。"""
    async for message in pubsub.listen():
        if message["type"] != "message":
            continue
        channel_label = CHANNEL_LABELS.get(message["channel"])
        if channel_label is None:
            continue
        try:
            payload = json.loads(message["data"])
        except json.JSONDecodeError:
            logger.warning("无法解析 Redis 频道 %s 的消息", message["channel"])
            continue

        key = (channel_label, payload.get("exchange"), payload.get("symbol"))
        if key not in subscriptions:
            continue
        await websocket.send_json({"type": channel_label, **payload})


@router.websocket("/ws/paper/{account_id}")
async def paper_account_stream(
    websocket: WebSocket,
    account_id: int,
    token: str | None = Query(default=None),
    session: AsyncSession = Depends(_session),
    settings: Settings = Depends(get_settings),
) -> None:
    """一个模拟盘账户的事件推送(Task 24)。

    **不需要一套订阅协议**——与 `/ws/market` 那个全局多路复用频道不同,
    `PaperTradingEngine._publish` 已经按账户单独开了一条 Redis 频道
    (`quant:paper:{account_id}`),这里订阅那一条、原样转发即可,不必再
    在应用层按 `(channel, exchange, symbol)` 过滤一遍。

    **Task 32 实测发现补的归属校验**:这条连接原来接受任意 `account_id`,
    不检查这条流是不是连接者自己的账户——浏览器原生 `WebSocket` API
    不能带自定义请求头,鉴权凭证只能走 `?token=` 查询参数,与
    `app/api/paper.py` 的 REST 端点用 `Authorization` 头是两条不同的
    传递路径,但校验逻辑(`decode_access_token` + 账户归属比对)必须
    是同一份,不能因为传递方式不同就重新实现一遍、漏掉哪个分支。
    """
    if settings.auth_mode == "multi":
        if token is None:
            await websocket.close(code=WS_POLICY_VIOLATION)
            return
        try:
            user_id = decode_access_token(token, settings)
        except InvalidTokenError:
            await websocket.close(code=WS_POLICY_VIOLATION)
            return
        row = await TradingRepository(session).get_account_row(account_id)
        if row is None or row.user_id != user_id:
            await websocket.close(code=WS_POLICY_VIOLATION)
            return

    await websocket.accept()

    redis = get_redis()
    pubsub: PubSub = redis.pubsub()
    channel = PAPER_ACCOUNT_CHANNEL.format(account_id=account_id)
    await pubsub.subscribe(channel)

    forward_task = asyncio.create_task(_forward_paper_events(websocket, pubsub))
    try:
        while True:
            await websocket.receive_text()  # 这条流是只读的,收到什么都不处理,只用来感知断线
    except WebSocketDisconnect:
        pass
    finally:
        forward_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await forward_task
        await pubsub.aclose()  # type: ignore[no-untyped-call]


async def _forward_paper_events(websocket: WebSocket, pubsub: PubSub) -> None:
    async for message in pubsub.listen():
        if message["type"] != "message":
            continue
        try:
            payload = json.loads(message["data"])
        except json.JSONDecodeError:
            logger.warning("无法解析模拟盘账户频道消息:%r", message["data"])
            continue
        await websocket.send_json(payload)
