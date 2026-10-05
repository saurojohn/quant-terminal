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
from collections.abc import AsyncIterator, Iterator

from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect
from redis.asyncio.client import PubSub
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import InvalidTokenError, decode_access_token
from app.config import Settings, get_settings
from app.db import get_session
from app.redis_client import get_redis
from app.repositories.trading import TradingRepository
from app.services.paper_engine import PAPER_ACCOUNT_CHANNEL
from app.services.realtime import kline_channel, mark_price_channel, trade_channel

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

WS_TRY_AGAIN_LATER = 1013
"""RFC 6455 标准状态码"Try Again Later"——服务端暂时无法处理(这里是连接
数已满)。与鉴权失败的 4401 区分开:前者重试有意义,后者重试没有意义,
客户端应当据此决定要不要退避重连。"""

def channel_labels() -> dict[str, str]:
    """频道名 → 对外的短标签。

    **必须是函数,不能是模块级常量。** 频道名带上了 `REDIS_DB` 派生的命名
    空间(见 `app/services/realtime.py::_channel`),而模块级 dict 在 import
    时就固化了——测试夹具改 `REDIS_DB` 是在 import 之后,固化下来的就是没有
    命名空间的那一套,隔离照样打穿。
    """
    return {
        mark_price_channel(): "mark_price",
        trade_channel(): "trade",
        kline_channel(): "kline",
    }


def channels() -> tuple[str, ...]:
    return tuple(channel_labels())


VALID_CHANNEL_LABELS = frozenset({"mark_price", "trade", "kline"})
"""对外的短标签集合——这一组**不带**命名空间,是客户端在订阅消息里写的值,
和 Redis 频道名是两回事,所以可以保持模块级常量。"""

MAX_SUBSCRIPTIONS_PER_CONNECTION = 1000
"""单条连接最多能维持多少个订阅。

**这是一条真实可利用的 DoS 的补丁,不是防御性洁癖。** 订阅集合原来既不限
大小、也不校验 `exchange`/`symbol` 的内容,而 `/ws/market` 当时还不要求
任何凭证——任何能连上这个端口的人都可以不断发送 symbol 各不相同的
`subscribe`,让服务端的 `set` 无限增长。实测:单条连接发 2 万条(每条
symbol 1KB)让后端进程 RSS 从 32MB 涨到 44MB,而连接数本身也没有上限。

现在这条端点已经要求鉴权(见 `market_stream`),但这个上限依然必须存在:
鉴权只回答"谁能开连接",不回答"一个合法用户能占多少资源"——一个有 token
的客户端(自己的 bug,或 token 泄露)照样能刷爆内存。两道防线各管一层。

上限取 1000 是刻意宽松的:Gate.io 实测有 889 个线性永续,1000 意味着
"把一家交易所的全部合约都订阅上"仍然完全够用,不会误伤任何真实用法。"""

MAX_SYMBOL_LENGTH = 64
"""`exchange`/`symbol` 的长度上限。真实值形如 `BTC/USDT:USDT`(13 字符)、
`gateio`(6 字符),64 已经留了充足余量。

不做格式白名单校验(比如"必须是已知交易所")是刻意的:这两个字段在这里
只当作**转发过滤的字典键**用,从不参与数据库查询或任何字符串拼接,填了
不存在的值的唯一后果是永远收不到消息。真正需要挡住的是"用超长字符串
撑爆内存",长度上限就够了,不必让 WS 层去反查合约表。"""

MAX_CONCURRENT_WS_CONNECTIONS = 200
"""全进程同时允许的 WebSocket 连接总数。

订阅集合有了上限之后,单条连接的代价已经很小,但**连接数本身仍然是一条
独立的资源面**:每条连接都要占一个 Redis pubsub 订阅、一个转发任务、一个
socket。没有上限的话,开够多的连接依然能把进程拖垮。

200 对自用/小团队场景是绰绰有余的上限(一个用户开几个标签页也就几条),
同时把最坏情况钉死在一个可预期的量级。这与部署层的 `--limit-concurrency`
不重复:那个是全局的(会连 REST 请求一起限),这里只针对 WS,粒度更准。"""

_active_ws_connections = 0
"""当前活跃的 WebSocket 连接数。

**普通整数就够,不需要锁。** asyncio 是单线程协作式调度,`+= 1` / `-= 1`
之间没有 await,不存在交错执行的可能;引入 `asyncio.Lock` 只会增加读者
"这里为什么要加锁"的困惑,并不带来任何额外保证。"""


@contextlib.contextmanager
def _ws_connection_slot() -> Iterator[bool]:
    """占一个连接名额;超过上限时 yield `False`,调用方据此拒绝连接。

    用上下文管理器而不是手工加减:WebSocket 处理函数有多条退出路径
    (正常断开、异常、鉴权拒绝),手工配对释放几乎一定会在某条路径上漏掉,
    而漏掉的后果是计数只增不减——跑一段时间之后合法用户也连不上了,
    且这种"泄漏式"故障极难定位。
    """
    global _active_ws_connections
    if _active_ws_connections >= MAX_CONCURRENT_WS_CONNECTIONS:
        yield False
        return
    _active_ws_connections += 1
    try:
        yield True
    finally:
        _active_ws_connections -= 1


@router.websocket("/ws/market")
async def market_stream(
    websocket: WebSocket,
    token: str | None = Query(default=None),
    settings: Settings = Depends(get_settings),
) -> None:
    """全局行情推送。

    **要求鉴权,尽管行情本身是公开数据。** 这条连接不是无状态的请求-响应:
    服务端要为它维持一份订阅集合、一个 Redis pubsub 订阅和一个转发任务。
    不鉴权就等于把一份有状态的服务端资源开放给任何能触达端口的人——实测
    过一条未鉴权连接靠刷订阅让进程内存涨 12MB(见
    `MAX_SUBSCRIPTIONS_PER_CONNECTION`)。资源上限把单条连接的代价压下去了,
    鉴权则让"谁能开连接"这件事本身可控,两者是不同层面的防线。

    与 `/ws/paper/{account_id}` 用同一套 `?token=` 约定,校验逻辑也是同一份
    (`decode_access_token`),不因为这条流没有账户维度就另写一遍。
    """
    with _ws_connection_slot() as acquired:
        if not acquired:
            logger.warning(
                "WebSocket 连接数已达上限 %d,拒绝新连接", MAX_CONCURRENT_WS_CONNECTIONS
            )
            await websocket.close(code=WS_TRY_AGAIN_LATER)
            return

        if settings.auth_mode == "multi":
            if token is None:
                await websocket.close(code=WS_POLICY_VIOLATION)
                return
            try:
                decode_access_token(token, settings)
            except InvalidTokenError:
                await websocket.close(code=WS_POLICY_VIOLATION)
                return

        await websocket.accept()

        subscriptions: set[tuple[str, str, str]] = set()
        redis = get_redis()
        pubsub: PubSub = redis.pubsub()
        await pubsub.subscribe(*channels())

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
            if not isinstance(exchange, str) or not isinstance(symbol, str):
                raise TypeError("exchange/symbol 必须是字符串")
            if len(exchange) > MAX_SYMBOL_LENGTH or len(symbol) > MAX_SYMBOL_LENGTH:
                raise ValueError(f"exchange/symbol 长度不能超过 {MAX_SYMBOL_LENGTH}")
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            await websocket.send_json({"type": "error", "detail": str(exc)})
            continue

        key = (channel, exchange, symbol)
        if action == "subscribe":
            # 超过上限直接拒绝这一条,而不是断开连接——正常客户端不会撞到
            # 这个数(见 `MAX_SUBSCRIPTIONS_PER_CONNECTION` 的取值理由),
            # 撞到了要么是客户端有 bug、要么是恶意刷,两种情况下"明确告诉
            # 它被拒了、连接继续可用"都比静默丢弃或粗暴断开更好排查。
            if (
                key not in subscriptions
                and len(subscriptions) >= MAX_SUBSCRIPTIONS_PER_CONNECTION
            ):
                await websocket.send_json({
                    "type": "error",
                    "detail": f"单条连接的订阅数已达上限 {MAX_SUBSCRIPTIONS_PER_CONNECTION}",
                })
                continue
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
        channel_label = channel_labels().get(message["channel"])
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
    with _ws_connection_slot() as acquired:
        if not acquired:
            logger.warning(
                "WebSocket 连接数已达上限 %d,拒绝新连接", MAX_CONCURRENT_WS_CONNECTIONS
            )
            await websocket.close(code=WS_TRY_AGAIN_LATER)
            return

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
