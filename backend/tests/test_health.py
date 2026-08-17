"""健康检查接口测试。用 mock 隔离真实数据库/Redis 连接,保证 CI 中无需起真实服务也能跑。

**降级返回 503 而不是 200**(实盘 Phase 5 改)——这个端点的读者是
docker-compose healthcheck / 反向代理 / 编排器,它们只看状态码。回 200
等于告诉编排器"这个实例可以继续接流量",而它此刻处理不了任何真实请求;
响应体里那句 `"degraded"` 没有任何自动化会去读。
"""

from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_health_ok_when_both_connections_succeed() -> None:
    with (
        patch("app.main.check_database_connection", new=AsyncMock(return_value=True)),
        patch("app.main.check_redis_connection", new=AsyncMock(return_value=True)),
    ):
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "db": True, "redis": True}


def test_health_degraded_when_database_unreachable() -> None:
    with (
        patch("app.main.check_database_connection", new=AsyncMock(return_value=False)),
        patch("app.main.check_redis_connection", new=AsyncMock(return_value=True)),
    ):
        response = client.get("/health")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["db"] is False


def test_health_degraded_when_redis_unreachable() -> None:
    with (
        patch("app.main.check_database_connection", new=AsyncMock(return_value=True)),
        patch("app.main.check_redis_connection", new=AsyncMock(return_value=False)),
    ):
        response = client.get("/health")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["redis"] is False
