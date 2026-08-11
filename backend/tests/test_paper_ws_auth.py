"""`/ws/paper/{account_id}` 的鉴权分支(Task 32 实测发现)。

这条连接原来对任意 `account_id` 一视同仁地转发事件,不检查连接者是不是
账户的主人——浏览器原生 WebSocket 不能带自定义请求头,鉴权凭证只能走
`?token=` 查询参数,这是与 REST 端点(`Authorization` 头)完全不同的
传递路径,必须单独验证"这条路径接上了同一份 `decode_access_token`+
账户归属校验逻辑",不能假设它跟 REST 那边共享测试覆盖率。

不在这里重新验证"账户属于别人时会被拒绝"这条语义本身——那条判断逻辑
(`decode_access_token` 解出的 user_id 与 `account.user_id` 比对)已经在
`test_auth.py::TestCrossUserIsolation` 用真实的两个用户、真实的账户走过
REST 路径完整测过;这里只需要证明 WS 握手阶段真的把 token 解出来送进了
同一套校验,不是形同虚设。用 `TestClient` 而不是 `httpx.AsyncClient`——
与 `test_market_ws.py` 同一个理由,这条端点不需要共享 asyncpg 事件循环。
"""

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.api.ws import WS_POLICY_VIOLATION
from app.api.ws import _session as ws_session
from app.auth.security import create_access_token
from app.config import Settings, get_settings
from app.main import app

MULTI_MODE = Settings(auth_mode="multi", jwt_secret="test-secret-at-least-32-bytes-long")


class _NoAccountSession:
    """一个假的 `AsyncSession`——只实现 `get_account_row` 会用到的那一个
    方法。这里不该连真的数据库:这个测试要证明的是"找不到账户时连接被拒",
    不是"account_id=1 在开发库里到底存不存在"这种跟测试意图无关的偶然性。
    """

    async def get(self, model: object, pk: object) -> None:
        return None


@pytest.fixture(autouse=True)
def _multi_mode():
    app.dependency_overrides[get_settings] = lambda: MULTI_MODE

    async def override_session() -> _NoAccountSession:
        return _NoAccountSession()

    app.dependency_overrides[ws_session] = override_session
    yield
    app.dependency_overrides.pop(get_settings, None)
    app.dependency_overrides.pop(ws_session, None)


class TestPaperWebSocketAuth:
    def test_without_token_is_rejected(self) -> None:
        with pytest.raises(WebSocketDisconnect) as exc_info, TestClient(app).websocket_connect("/ws/paper/1"):
            pass
        assert exc_info.value.code == WS_POLICY_VIOLATION

    def test_garbage_token_is_rejected(self) -> None:
        with (
            pytest.raises(WebSocketDisconnect) as exc_info,
            TestClient(app).websocket_connect("/ws/paper/1?token=not-a-real-token"),
        ):
            pass
        assert exc_info.value.code == WS_POLICY_VIOLATION

    def test_token_for_a_nonexistent_account_is_rejected(self) -> None:
        token = create_access_token(999_999, MULTI_MODE)
        with (
            pytest.raises(WebSocketDisconnect) as exc_info,
            TestClient(app).websocket_connect(f"/ws/paper/1?token={token}"),
        ):
            pass
        assert exc_info.value.code == WS_POLICY_VIOLATION


class TestPaperWebSocketSingleModeUnaffected:
    def test_single_mode_still_accepts_connections_with_no_token(self) -> None:
        # 单用户模式下这条连接的行为必须跟 Task 32 之前完全一样——不要求
        # 任何 token,连上就能收(能不能收到消息不在这个测试范围内,
        # `test_market_ws.py` 已经验证过 pub/sub 转发本身没问题)。
        app.dependency_overrides[get_settings] = lambda: Settings(auth_mode="single")
        with TestClient(app).websocket_connect("/ws/paper/1") as ws:
            ws.close()
