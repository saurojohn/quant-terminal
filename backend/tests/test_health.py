"""健康检查接口测试。用 mock 隔离真实数据库/Redis 连接,保证 CI 中无需起真实服务也能跑。"""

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
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "degraded"
    assert body["db"] is False


def test_health_degraded_when_redis_unreachable() -> None:
    with (
        patch("app.main.check_database_connection", new=AsyncMock(return_value=True)),
        patch("app.main.check_redis_connection", new=AsyncMock(return_value=False)),
    ):
        response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "degraded"
    assert body["redis"] is False
