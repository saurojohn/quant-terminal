"""API 响应压缩(`GZipMiddleware`)。

**此前 API 响应从不压缩**,即便客户端带了 `Accept-Encoding: gzip`。回测
详情实测 1.76 MB 的纯 JSON,压完 190 KB——9.5 倍。对比视图会并行拉好几份,
慢的不是数据库而是这几 MB 本身。
"""

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app

pytestmark = pytest.mark.anyio


@pytest.fixture
async def raw_client() -> AsyncClient:
    """不自动解压的客户端。

    httpx 默认会替你把 gzip 解开、还把 `Content-Encoding` 从响应头里摘掉
    ——用默认客户端根本测不出来压没压。
    """
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


class TestGzip:
    async def test_a_large_response_is_compressed(self, raw_client: AsyncClient) -> None:
        response = await raw_client.get(
            "/api/strategies", headers={"Accept-Encoding": "gzip"}
        )
        assert response.status_code == 200
        # `/api/strategies` 是内置策略清单,带完整的参数 schema 与中文描述,
        # 稳定在几 KB —— 远超 minimum_size。
        assert response.headers.get("content-encoding") == "gzip"

    async def test_compression_does_not_change_the_content(
        self, raw_client: AsyncClient
    ) -> None:
        """**压缩不能改变内容。** 中间件摆错位置(放在会改写响应体的中间件
        之后)会产生截断的 JSON —— 那种响应头部完好、解压却失败。

        注:httpx 会**自己把 gzip 解开**再给出 `.content`,同时保留
        `Content-Encoding` 头。所以"解压成功"这件事已经由 httpx 替我们
        验证过了(流损坏它会抛错),这里比的是解出来的内容一不一样。
        """
        compressed = await raw_client.get(
            "/api/strategies", headers={"Accept-Encoding": "gzip"}
        )
        plain = await raw_client.get("/api/strategies", headers={"Accept-Encoding": "identity"})

        assert compressed.headers.get("content-encoding") == "gzip"
        assert plain.headers.get("content-encoding") is None
        assert compressed.json() == plain.json()
        assert compressed.content == plain.content

    async def test_a_client_that_does_not_ask_gets_plain_bytes(
        self, raw_client: AsyncClient
    ) -> None:
        response = await raw_client.get("/api/strategies", headers={"Accept-Encoding": "identity"})
        assert response.headers.get("content-encoding") is None
        assert response.json()

    async def test_a_tiny_response_is_not_compressed(self, raw_client: AsyncClient) -> None:
        """小于 `minimum_size` 的响应压完往往更大。行情轮询那种小响应
        本来也不是瓶颈,给它们上压缩只是白烧 CPU。"""
        response = await raw_client.get("/health", headers={"Accept-Encoding": "gzip"})
        assert len(response.content) < 500
        assert response.headers.get("content-encoding") is None
