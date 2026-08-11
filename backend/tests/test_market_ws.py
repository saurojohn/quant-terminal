"""行情 WebSocket(Task 9)。

用真实 Redis 跑(docker-compose 里的 `redis` 服务),不 mock——这个端点的
全部价值就在于"客户端订阅集合怎么过滤 Redis 广播",mock 掉 pub/sub 就等于
没测这层。不依赖数据库,所以用 `starlette.testclient.TestClient`
(它在独立线程跑 ASGI app;`app/api/market.py` 的测试改用 `httpx.AsyncClient`
正是为了绕开这一点,但这里没有 asyncpg 连接需要共享事件循环,不受影响)。
"""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from redis.asyncio import Redis

from app.config import get_settings
from app.main import app
from app.redis_client import get_redis
from app.services.realtime import KLINE_CHANNEL, MARK_PRICE_CHANNEL, TRADE_CHANNEL

SYMBOL = "BTC/USDT:USDT"


async def _publish(channel: str, payload: dict) -> None:
    """发一条广播,用**独立、即用即抛**的 Redis 连接。

    不能用 `app.redis_client.get_redis()` 那个 `lru_cache` 单例:它一旦在
    TestClient 的 ASGI 线程里被创建,就绑定在那个线程的事件循环上;这里的
    `asyncio.run` 每次另起一个新循环,跨循环复用同一个 redis.asyncio 客户端
    会直接挂死(连接池的内部锁绑死在第一个循环上)。发布端只是外部探针,
    没有理由与被测应用共享连接。
    """
    redis = Redis.from_url(get_settings().redis_url, decode_responses=True)
    try:
        await redis.publish(channel, json.dumps(payload))
        await asyncio.sleep(0.05)  # 给 pub/sub 转发一点时间穿过 Redis 与转发协程
    finally:
        await redis.aclose()


def _run(coro):
    asyncio.run(coro)


class TestSubscription:
    def test_subscribe_gets_acked(self) -> None:
        with TestClient(app).websocket_connect("/ws/market") as ws:
            ws.send_json(
                {"action": "subscribe", "channel": "mark_price", "exchange": "gateio",
                 "symbol": SYMBOL}
            )
            ack = ws.receive_json()
            assert ack == {
                "type": "ack", "action": "subscribe", "channel": "mark_price",
                "exchange": "gateio", "symbol": SYMBOL,
            }

    def test_receives_matching_broadcast(self) -> None:
        with TestClient(app).websocket_connect("/ws/market") as ws:
            ws.send_json(
                {"action": "subscribe", "channel": "mark_price", "exchange": "gateio",
                 "symbol": SYMBOL}
            )
            ws.receive_json()  # ack

            _run(_publish(
                MARK_PRICE_CHANNEL,
                {"exchange": "gateio", "symbol": SYMBOL, "mark_price": "64000", "ts": "now"},
            ))

            msg = ws.receive_json()
            assert msg["type"] == "mark_price"
            assert msg["mark_price"] == "64000"

    def test_does_not_receive_unsubscribed_symbol(self) -> None:
        """**这是本端点存在的全部意义**:订阅 BTC 不该收到 ETH 的广播。"""
        with TestClient(app).websocket_connect("/ws/market") as ws:
            ws.send_json(
                {"action": "subscribe", "channel": "mark_price", "exchange": "gateio",
                 "symbol": SYMBOL}
            )
            ws.receive_json()

            _run(_publish(
                MARK_PRICE_CHANNEL,
                {"exchange": "gateio", "symbol": "ETH/USDT:USDT", "mark_price": "3000",
                 "ts": "now"},
            ))
            # 再发一条订阅中的,作为"连接仍然活着"的探针 —— 若上面那条被误收,
            # 这里收到的就会是 ETH 的payload 而不是 BTC 的。
            _run(_publish(
                MARK_PRICE_CHANNEL,
                {"exchange": "gateio", "symbol": SYMBOL, "mark_price": "64000", "ts": "now"},
            ))

            msg = ws.receive_json()
            assert msg["symbol"] == SYMBOL, "不该先收到未订阅的 ETH 广播"

    def test_does_not_receive_wrong_exchange(self) -> None:
        """同一 symbol、不同交易所也必须区分 —— 跨交易所是这个系统的核心场景。"""
        with TestClient(app).websocket_connect("/ws/market") as ws:
            ws.send_json(
                {"action": "subscribe", "channel": "mark_price", "exchange": "gateio",
                 "symbol": SYMBOL}
            )
            ws.receive_json()

            _run(_publish(
                MARK_PRICE_CHANNEL,
                {"exchange": "binance", "symbol": SYMBOL, "mark_price": "64100", "ts": "now"},
            ))
            _run(_publish(
                MARK_PRICE_CHANNEL,
                {"exchange": "gateio", "symbol": SYMBOL, "mark_price": "64000", "ts": "now"},
            ))

            msg = ws.receive_json()
            assert msg["exchange"] == "gateio"
            assert msg["mark_price"] == "64000"

    def test_unsubscribe_stops_delivery(self) -> None:
        with TestClient(app).websocket_connect("/ws/market") as ws:
            ws.send_json(
                {"action": "subscribe", "channel": "trade", "exchange": "gateio",
                 "symbol": SYMBOL}
            )
            ws.receive_json()
            ws.send_json(
                {"action": "unsubscribe", "channel": "trade", "exchange": "gateio",
                 "symbol": SYMBOL}
            )
            ws.receive_json()  # unsubscribe 的 ack

            _run(_publish(
                TRADE_CHANNEL,
                {"exchange": "gateio", "symbol": SYMBOL, "price": "64000", "qty": "0.1",
                 "ts": "now"},
            ))
            # 补发一条 mark_price(未退订的频道)作为探针,证明连接没死、
            # 只是那条 trade 真的没被投递。
            ws.send_json(
                {"action": "subscribe", "channel": "mark_price", "exchange": "gateio",
                 "symbol": SYMBOL}
            )
            ws.receive_json()
            _run(_publish(
                MARK_PRICE_CHANNEL,
                {"exchange": "gateio", "symbol": SYMBOL, "mark_price": "1", "ts": "now"},
            ))
            msg = ws.receive_json()
            assert msg["type"] == "mark_price", "退订后不该再收到 trade,应直接收到探针消息"

    def test_can_subscribe_multiple_exchanges_on_one_connection(self) -> None:
        """"单连接可跨交易所订阅"(Task 9 验收标准)。"""
        with TestClient(app).websocket_connect("/ws/market") as ws:
            for exchange in ("gateio", "binance"):
                ws.send_json(
                    {"action": "subscribe", "channel": "kline", "exchange": exchange,
                     "symbol": SYMBOL}
                )
                ws.receive_json()

            _run(_publish(
                KLINE_CHANNEL,
                {"exchange": "binance", "symbol": SYMBOL, "interval": "1m",
                 "open_time": "now", "close": "64200"},
            ))
            msg = ws.receive_json()
            assert msg["exchange"] == "binance"

            _run(_publish(
                KLINE_CHANNEL,
                {"exchange": "gateio", "symbol": SYMBOL, "interval": "1m",
                 "open_time": "now", "close": "64100"},
            ))
            msg = ws.receive_json()
            assert msg["exchange"] == "gateio"


class TestProtocolErrors:
    def test_unknown_action_returns_error_and_keeps_connection_alive(self) -> None:
        with TestClient(app).websocket_connect("/ws/market") as ws:
            ws.send_json(
                {"action": "explode", "channel": "trade", "exchange": "gateio", "symbol": SYMBOL}
            )
            error = ws.receive_json()
            assert error["type"] == "error"

            # 连接仍然活着 —— 后续正常消息照常处理。
            ws.send_json(
                {"action": "subscribe", "channel": "trade", "exchange": "gateio",
                 "symbol": SYMBOL}
            )
            ack = ws.receive_json()
            assert ack["type"] == "ack"

    def test_unknown_channel_returns_error(self) -> None:
        with TestClient(app).websocket_connect("/ws/market") as ws:
            ws.send_json(
                {"action": "subscribe", "channel": "orderbook", "exchange": "gateio",
                 "symbol": SYMBOL}
            )
            error = ws.receive_json()
            assert error["type"] == "error"

    def test_malformed_json_returns_error(self) -> None:
        with TestClient(app).websocket_connect("/ws/market") as ws:
            ws.send_text("not json")
            error = ws.receive_json()
            assert error["type"] == "error"

    def test_missing_field_returns_error(self) -> None:
        with TestClient(app).websocket_connect("/ws/market") as ws:
            ws.send_json({"action": "subscribe", "channel": "trade"})  # 缺 exchange/symbol
            error = ws.receive_json()
            assert error["type"] == "error"


async def _ping() -> None:
    redis = Redis.from_url(get_settings().redis_url, decode_responses=True)
    try:
        await redis.ping()
    finally:
        await redis.aclose()


@pytest.fixture(autouse=True)
def _require_redis() -> None:
    """这组测试需要真实 Redis;不可用时清楚地跳过而不是超时挂起。

    另外每个测试前清空 `get_redis()` 的 `lru_cache`:每个 `TestClient(app)`
    的 WebSocket 连接都在自己独立的线程 + 事件循环里跑,而 `get_redis()`
    缓存的客户端绑定在**第一次调用它的那个循环**上。不清缓存的话,第二个
    测试的连接会拿到第一个测试那个循环上的 Redis 客户端,跨循环用 asyncio
    锁会直接挂死——这正是本测试文件最初卡住不返回的原因。
    """
    get_redis.cache_clear()
    try:
        asyncio.run(_ping())
    except Exception as exc:  # noqa: BLE001 — 探测失败即跳过,原因原样带出
        pytest.skip(f"Redis 不可用:{exc}")
