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
from starlette.websockets import WebSocketDisconnect

import app.api.ws as ws_module
from app.api.ws import (
    MAX_SUBSCRIPTIONS_PER_CONNECTION,
    MAX_SYMBOL_LENGTH,
    WS_POLICY_VIOLATION,
    WS_TRY_AGAIN_LATER,
)
from app.auth.security import create_access_token
from app.config import Settings, get_settings
from app.main import app
from app.redis_client import get_redis
from app.services.realtime import kline_channel, mark_price_channel, trade_channel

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
                mark_price_channel(),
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
                mark_price_channel(),
                {"exchange": "gateio", "symbol": "ETH/USDT:USDT", "mark_price": "3000",
                 "ts": "now"},
            ))
            # 再发一条订阅中的,作为"连接仍然活着"的探针 —— 若上面那条被误收,
            # 这里收到的就会是 ETH 的payload 而不是 BTC 的。
            _run(_publish(
                mark_price_channel(),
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
                mark_price_channel(),
                {"exchange": "binance", "symbol": SYMBOL, "mark_price": "64100", "ts": "now"},
            ))
            _run(_publish(
                mark_price_channel(),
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
                trade_channel(),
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
                mark_price_channel(),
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
                kline_channel(),
                {"exchange": "binance", "symbol": SYMBOL, "interval": "1m",
                 "open_time": "now", "close": "64200"},
            ))
            msg = ws.receive_json()
            assert msg["exchange"] == "binance"

            _run(_publish(
                kline_channel(),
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


class TestResourceLimits:
    """`/ws/market` 不要求任何凭证(行情是公开数据,这是有意的),订阅集合
    因此是一条**未鉴权**的资源消耗面。原来它既不限大小、也不校验
    `exchange`/`symbol` 内容——实测单条连接发 2 万条(每条 symbol 1KB)让
    后端 RSS 从 32MB 涨到 44MB,而连接数本身也没有上限。
    """

    def test_rejects_an_oversized_symbol(self) -> None:
        with TestClient(app).websocket_connect("/ws/market") as ws:
            ws.send_json({
                "action": "subscribe", "channel": "trade",
                "exchange": "gateio", "symbol": "A" * (MAX_SYMBOL_LENGTH + 1),
            })
            reply = ws.receive_json()
            assert reply["type"] == "error"
            assert "长度" in reply["detail"]

    def test_rejects_a_non_string_symbol(self) -> None:
        """不是字符串时 `len()` 会抛 `TypeError`——必须在校验里显式挡掉,
        不能让它变成一条未处理异常把连接打断。"""
        with TestClient(app).websocket_connect("/ws/market") as ws:
            ws.send_json({
                "action": "subscribe", "channel": "trade",
                "exchange": "gateio", "symbol": {"nested": "object"},
            })
            reply = ws.receive_json()
            assert reply["type"] == "error"
            # 连接还活着:坏消息之后仍能正常订阅。
            ws.send_json({
                "action": "subscribe", "channel": "trade",
                "exchange": "gateio", "symbol": SYMBOL,
            })
            assert ws.receive_json()["type"] == "ack"

    def test_caps_the_subscription_set(self) -> None:
        with TestClient(app).websocket_connect("/ws/market") as ws:
            for i in range(MAX_SUBSCRIPTIONS_PER_CONNECTION):
                ws.send_json({
                    "action": "subscribe", "channel": "trade",
                    "exchange": "gateio", "symbol": f"S{i}",
                })
                assert ws.receive_json()["type"] == "ack"

            # 第 N+1 个**新** symbol 被拒。
            ws.send_json({
                "action": "subscribe", "channel": "trade",
                "exchange": "gateio", "symbol": "OVERFLOW",
            })
            reply = ws.receive_json()
            assert reply["type"] == "error"
            assert "上限" in reply["detail"]

    def test_resubscribing_an_existing_key_is_not_blocked_by_the_cap(self) -> None:
        """达到上限之后,重复订阅**已经在集合里**的 key 不该被拒——它不会
        让集合再增长,拒掉只会让正常客户端的幂等重连莫名其妙地失败。"""
        with TestClient(app).websocket_connect("/ws/market") as ws:
            for i in range(MAX_SUBSCRIPTIONS_PER_CONNECTION):
                ws.send_json({
                    "action": "subscribe", "channel": "trade",
                    "exchange": "gateio", "symbol": f"S{i}",
                })
                ws.receive_json()

            ws.send_json({
                "action": "subscribe", "channel": "trade",
                "exchange": "gateio", "symbol": "S0",  # 已经订阅过的
            })
            assert ws.receive_json()["type"] == "ack"


MULTI_MODE = Settings(auth_mode="multi", jwt_secret="test-secret-at-least-32-bytes-long")


class TestMarketWebSocketAuth:
    """`/ws/market` 的鉴权(与 `/ws/paper/{id}` 同一套 `?token=` 约定)。

    **行情数据本身是公开的,这里要鉴权不是为了保密。** 这条连接不是无状态
    的请求-响应:服务端要为它维持一份订阅集合、一个 Redis pubsub 订阅和一个
    转发任务。不鉴权等于把一份有状态的服务端资源开放给任何能触达端口的人
    ——实测过一条未鉴权连接靠刷订阅让进程内存涨 12MB。
    """

    @pytest.fixture(autouse=True)
    def _multi_mode(self):
        app.dependency_overrides[get_settings] = lambda: MULTI_MODE
        yield
        app.dependency_overrides.pop(get_settings, None)

    def test_without_token_is_rejected(self) -> None:
        with pytest.raises(WebSocketDisconnect) as exc_info, TestClient(app).websocket_connect("/ws/market"):
            pass
        assert exc_info.value.code == WS_POLICY_VIOLATION

    def test_garbage_token_is_rejected(self) -> None:
        with (
            pytest.raises(WebSocketDisconnect) as exc_info,
            TestClient(app).websocket_connect("/ws/market?token=not-a-real-token"),
        ):
            pass
        assert exc_info.value.code == WS_POLICY_VIOLATION

    def test_valid_token_is_accepted(self) -> None:
        token = create_access_token(1, MULTI_MODE)
        with TestClient(app).websocket_connect(f"/ws/market?token={token}") as ws:
            ws.send_json({
                "action": "subscribe", "channel": "trade",
                "exchange": "gateio", "symbol": SYMBOL,
            })
            assert ws.receive_json()["type"] == "ack"


class TestMarketWebSocketSingleModeUnaffected:
    def test_single_mode_still_accepts_connections_with_no_token(self) -> None:
        """单用户模式下这条连接的行为必须跟加鉴权之前完全一样——不要求
        任何 token。这个模式下压根没有"用户"这个概念,强制 token 只会让
        自用部署跑不起来。"""
        with TestClient(app).websocket_connect("/ws/market") as ws:
            ws.send_json({
                "action": "subscribe", "channel": "trade",
                "exchange": "gateio", "symbol": SYMBOL,
            })
            assert ws.receive_json()["type"] == "ack"


class TestConnectionCap:
    """订阅集合有了上限之后,单条连接的代价已经很小,但**连接数本身仍然是
    一条独立的资源面**——每条连接占一个 Redis pubsub 订阅、一个转发任务、
    一个 socket。"""

    def test_rejects_connections_beyond_the_cap(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 真开 200 条连接又慢又没必要——测的是"到达上限就拒",不是那个数字本身。
        monkeypatch.setattr(ws_module, "MAX_CONCURRENT_WS_CONNECTIONS", 1)
        client = TestClient(app)
        with client.websocket_connect("/ws/market"):
            with (
                pytest.raises(WebSocketDisconnect) as exc_info,
                client.websocket_connect("/ws/market"),
            ):
                pass
            assert exc_info.value.code == WS_TRY_AGAIN_LATER

    def test_slot_is_released_when_a_connection_closes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """名额必须在断开时释放。漏释放的后果是计数只增不减——跑一段时间
        之后合法用户也连不上了,而这种"泄漏式"故障极难定位。"""
        monkeypatch.setattr(ws_module, "MAX_CONCURRENT_WS_CONNECTIONS", 1)
        client = TestClient(app)
        with client.websocket_connect("/ws/market"):
            pass
        # **每条 TestClient 连接都跑在自己的线程 + 事件循环里**,而
        # `get_redis()` 缓存的客户端绑定在首次调用它的那个循环上。
        # `_require_redis` 只在每个测试**之前**清一次,对"同一个测试里开
        # 两条连接"这种情况不够——第二条会拿到第一条那个循环上的客户端,
        # 其内部 Future 属于已经结束的循环,`pubsub.listen()` 一 await 就报
        # "attached to a different loop"。
        #
        # 本机跑得快、第一条的转发任务通常已经彻底收尾,所以一直是绿的;
        # CI 上第一次就炸了出来。
        get_redis.cache_clear()
        # 第一条已经关了,第二条应该能正常连上。
        with client.websocket_connect("/ws/market") as ws:
            ws.send_json({
                "action": "subscribe", "channel": "trade",
                "exchange": "gateio", "symbol": SYMBOL,
            })
            assert ws.receive_json()["type"] == "ack"
