"""可观测性层(实盘 Phase 5):结构化日志 + Prometheus 指标 + /health 状态码。

这一层不参与任何业务决策,但它是接实盘之后唯一能回答"系统现在到底
怎么样"的东西——见 `app/observability/metrics.py` 的模块文档字符串。
"""

import json
import logging
from typing import Self

import pytest
from httpx import ASGITransport, AsyncClient

import app.observability.notify as notify_module
from app.config import Settings, get_settings
from app.main import app
from app.observability.logging import JsonFormatter, configure_logging
from app.observability.metrics import (
    live_orders_submitted,
    render_latest,
)


class TestJsonFormatter:
    def _record(self, **extra: object) -> logging.LogRecord:
        record = logging.LogRecord(
            name="app.worker", level=logging.WARNING, pathname="/app/worker.py",
            lineno=42, msg="账户 %d 已触发熔断", args=(51,), exc_info=None,
        )
        for key, value in extra.items():
            setattr(record, key, value)
        return record

    def test_renders_a_single_line_of_json_with_the_formatted_message(self) -> None:
        payload = json.loads(JsonFormatter().format(self._record()))

        assert payload["level"] == "WARNING"
        assert payload["logger"] == "app.worker"
        # `message` 是格式化之后的完整文本,不是原始的 `%d` 模板——没有专门
        # 查询工具的场合(`docker logs`)依然读得懂。
        assert payload["message"] == "账户 51 已触发熔断"
        assert payload["line"] == 42

    def test_extra_fields_become_top_level_keys(self) -> None:
        """`extra={"account_id": 51}` 必须成为可查询的独立字段——这正是
        结构化日志相对 `grep "账户 51"` 的全部价值所在(后者会同时匹配到
        51、510、1051)。"""
        payload = json.loads(JsonFormatter().format(self._record(account_id=51)))
        assert payload["account_id"] == 51

    def test_does_not_leak_internal_logrecord_attributes(self) -> None:
        payload = json.loads(JsonFormatter().format(self._record()))
        assert "relativeCreated" not in payload
        assert "processName" not in payload

    def test_non_serializable_values_degrade_to_strings_instead_of_raising(self) -> None:
        """日志序列化失败不该让业务代码抛异常。"""
        from decimal import Decimal

        payload = json.loads(JsonFormatter().format(self._record(qty=Decimal("0.5"))))
        assert payload["qty"] == "0.5"


class TestConfigureLogging:
    def test_is_idempotent_and_does_not_stack_handlers(self) -> None:
        """`arq`/`uvicorn` 都会自己动 logging 配置,这个函数可能被调用多次——
        重复调用不能让同一条日志被打印多遍。"""
        configure_logging("INFO", "json")
        configure_logging("INFO", "json")
        assert len(logging.getLogger().handlers) == 1
        configure_logging("INFO", "text")  # 恢复默认,不影响后续测试输出


class TestMetricsEndpoint:
    @pytest.fixture
    async def client(self):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac

    async def test_exposes_prometheus_text_format(self, client: AsyncClient) -> None:
        response = await client.get("/metrics")
        assert response.status_code == 200
        assert "text/plain" in response.headers["content-type"]

    async def test_live_order_outcomes_are_counted_by_account(self, client: AsyncClient) -> None:
        """`submission_unknown` 是这个指标最重要的用途——它意味着"可能已经
        在交易所成立了一笔我们不确定的订单",是唯一一个数值大于 0 就必须
        有人去看的状态。"""
        live_orders_submitted.labels(account_id="99", outcome="submission_unknown").inc()

        body = render_latest().decode()
        assert 'qt_live_orders_submitted_total{account_id="99",outcome="submission_unknown"}' in body

    async def test_can_be_disabled(self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
        settings = get_settings()
        monkeypatch.setattr(settings, "metrics_enabled", False)
        response = await client.get("/metrics")
        assert response.status_code == 404


class TestHealthStatusCode:
    @pytest.fixture
    async def client(self):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac

    async def test_returns_200_when_dependencies_are_up(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 与 `test_health.py` 同一个约定:mock 掉真实连接检查。不 mock 的话
        # 这里会真的去连 Redis,而 `get_redis()` 是绑定在首次调用的事件循环上
        # 的 `lru_cache` 单例——全量跑测试时它早已绑在别的、已关闭的循环上,
        # 单跑这个文件能过、跟全量一起跑就炸(实际踩过)。
        import app.main as main_module

        async def up() -> bool:
            return True

        monkeypatch.setattr(main_module, "check_database_connection", up)
        monkeypatch.setattr(main_module, "check_redis_connection", up)

        response = await client.get("/health")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"

    async def test_returns_503_when_a_dependency_is_down(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """**降级必须返回 503,不是 200。** 这个端点的读者是编排器/负载
        均衡器,它们只看状态码;回 200 等于告诉它们"这个实例可以继续接
        流量",而它此刻处理不了任何一个真实请求。"""
        import app.main as main_module

        async def db_down() -> bool:
            return False

        async def redis_up() -> bool:
            return True

        monkeypatch.setattr(main_module, "check_database_connection", db_down)
        monkeypatch.setattr(main_module, "check_redis_connection", redis_up)
        response = await client.get("/health")

        assert response.status_code == 503
        assert response.json()["status"] == "degraded"
        assert response.json()["db"] is False


class TestNotify:
    """告警通知(实盘 Phase 5)。

    **这一层的失败绝不能影响交易**——通知发不出去最多是少收到一条消息,
    而为了"保证送达"引入队列/重试反而带来新的故障面。所有异常就地吞掉。
    """

    async def test_does_nothing_when_no_target_is_configured(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """没配任何目标时不该发起任何网络请求——绝大多数部署不会配通知,
        不能让它们每次熔断都白白等一个连接超时。"""
        called = False

        class _Boom:
            def __init__(self, *a: object, **k: object) -> None:
                nonlocal called
                called = True

        monkeypatch.setattr(notify_module.httpx, "AsyncClient", _Boom)
        await notify_module.notify(
            notify_module.NotifyLevel.CRITICAL, "标题", settings=Settings()
        )
        assert called is False

    async def test_posts_to_webhook_when_configured(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        posted: list[dict[str, object]] = []

        class _FakeClient:
            def __init__(self, *a: object, **k: object) -> None:
                pass

            async def __aenter__(self) -> Self:
                return self

            async def __aexit__(self, *a: object) -> None:
                return None

            async def post(self, url: str, json: dict[str, object]) -> object:
                posted.append({"url": url, **json})

                class _Response:
                    def raise_for_status(self) -> None:
                        return None

                return _Response()

        monkeypatch.setattr(notify_module.httpx, "AsyncClient", _FakeClient)
        await notify_module.notify(
            notify_module.NotifyLevel.WARNING, "熔断了", "账户 51",
            settings=Settings(notify_webhook_url="https://example.invalid/hook"),
        )

        assert len(posted) == 1
        assert posted[0]["level"] == "warning"
        assert posted[0]["title"] == "熔断了"
        assert posted[0]["body"] == "账户 51"

    async def test_a_failing_target_never_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """通知目标挂了不能把调用方(下单/对账流程)一起带崩。"""

        class _FailingClient:
            def __init__(self, *a: object, **k: object) -> None:
                pass

            async def __aenter__(self) -> Self:
                return self

            async def __aexit__(self, *a: object) -> None:
                return None

            async def post(self, *a: object, **k: object) -> object:
                raise RuntimeError("通知服务挂了")

        monkeypatch.setattr(notify_module.httpx, "AsyncClient", _FailingClient)
        # 不抛就是通过。
        await notify_module.notify(
            notify_module.NotifyLevel.CRITICAL, "标题",
            settings=Settings(notify_webhook_url="https://example.invalid/hook"),
        )

    async def test_telegram_needs_both_token_and_chat_id(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """只填一半是配置写了一半的状态,不该当成"已启用"去发一个必然
        失败的请求。"""
        called = False

        class _Boom:
            def __init__(self, *a: object, **k: object) -> None:
                nonlocal called
                called = True

        monkeypatch.setattr(notify_module.httpx, "AsyncClient", _Boom)
        await notify_module.notify(
            notify_module.NotifyLevel.INFO, "标题",
            settings=Settings(notify_telegram_bot_token="token-only"),
        )
        assert called is False
