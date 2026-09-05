"""模拟盘 REST API(Task 24)。

用 `httpx.AsyncClient` 而不是 `TestClient`——与 `test_backtest_api.py` 同一个
理由:这里要与 `db_session` 共享同一个事件循环,`TestClient` 在独立线程里
跑 ASGI app,跨循环复用同一个 asyncpg 连接会直接挂死。

WS 推送(`/ws/paper/{account_id}`)不在这个文件里测——它需要 `TestClient`
的独立线程,与这里的 `db_session` 隔离方式冲突;而且 todo.md 的验收项本身
把它列为**手动**验证项,不是这个 pytest 文件的职责。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

import app.api.paper as paper_api
from app.api.paper import _session
from app.config import get_settings
from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.domain.instruments import Instrument, MarginTier
from app.main import app
from app.redis_client import get_redis
from app.repositories.instrument import InstrumentRepository
from app.services.realtime import LAST_TRADE_KEY

T0 = datetime(2026, 1, 1, tzinfo=UTC)
EXCHANGE = "gateio"
BTC = "BTC/USDT:USDT"


def make_instrument(symbol: str = BTC, *, max_leverage: int = 100) -> Instrument:
    base = symbol.split("/")[0]
    return Instrument(
        id=0,
        exchange=EXCHANGE,
        symbol=symbol,
        raw_symbol=f"{base}_USDT",
        contract_type=ContractType.LINEAR_PERP,
        base=base,
        quote="USDT",
        settle="USDT",
        tick_size=Decimal("0.1"),
        qty_step=Decimal("0.0001"),
        min_qty=Decimal("0.0001"),
        min_notional=Decimal(0),
        contract_size=Decimal("0.0001"),
        max_leverage=max_leverage,
        margin_model=MarginModel.RISK_LIMIT,
        margin_tiers=[],
        funding_interval_hours=8,
        status=InstrumentStatus.TRADING,
        listed_at=T0 - timedelta(days=365),
        delisted_at=None,
    )


def make_tiers() -> list[MarginTier]:
    return [
        MarginTier(
            notional_floor=Decimal(0),
            notional_cap=Decimal(50_000_000),
            maintenance_margin_rate=Decimal("0.005"),
            maintenance_amount=Decimal(0),
            max_leverage=100,
        )
    ]


async def _seed_symbol(session: AsyncSession, symbol: str = BTC) -> None:
    ids = await InstrumentRepository(session).upsert_many([make_instrument(symbol)])
    await InstrumentRepository(session).upsert_margin_tiers(ids[symbol], make_tiers())
    await session.commit()


@pytest.fixture(autouse=True)
def _fresh_redis_client() -> None:
    """`get_redis()` 是 `lru_cache` 单例,绑定在第一次调用它的事件循环上。
    `pytest-asyncio` 给每个测试函数一个新循环——不清缓存的话,第二个测试
    会拿到第一个测试那个循环上的客户端,跨循环用异步锁直接挂死。与
    `test_market_ws.py`/`test_backtest_api.py` 记录的是同一个坑。
    """
    get_redis.cache_clear()


@pytest.fixture
async def client(db_session: AsyncSession):
    async def override() -> AsyncSession:
        return db_session

    app.dependency_overrides[_session] = override
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    finally:
        app.dependency_overrides.pop(_session, None)


@pytest.fixture
async def real_redis():
    client_ = Redis.from_url(get_settings().redis_url, decode_responses=True)
    try:
        await client_.ping()
    except Exception as exc:  # noqa: BLE001 — 探测失败即跳过,原因原样带出
        pytest.skip(f"Redis 不可用:{exc}")
    key = LAST_TRADE_KEY.format(exchange=EXCHANGE, symbol=BTC)
    await client_.delete(key)
    yield client_
    await client_.delete(key)
    await client_.aclose()


async def _seed_price(real_redis: Redis, price: str = "60000") -> None:
    await real_redis.hset(
        LAST_TRADE_KEY.format(exchange=EXCHANGE, symbol=BTC),
        mapping={
            "exchange": EXCHANGE, "symbol": BTC, "price": price, "qty": "1",
            "ts": T0.isoformat(),
            # **必须带上 `received_at`,而且必须是"刚刚"。** 生产里采集器每笔
            # 成交都写这个字段,`paper_engine._current_price` 靠它判断这笔成交
            # 有多旧、旧了就改用标记价。假件不带它(或带一个固定的过去时刻),
            # 测出来的就是一条生产中不存在的路径。
            "received_at": datetime.now(UTC).isoformat(),
        },
    )


def _account_body(**overrides: object) -> dict:
    body = {
        "name": "test-account",
        "settle_currency": "USDT",
        "wallet_balance": "100000",
        "margin_mode": "cross",
        "position_mode": "one_way",
        "fee_config": {"maker_fee": "-0.0001", "taker_fee": "0.00075"},
    }
    body.update(overrides)
    return body


async def _create_account(client: AsyncClient, **overrides: object) -> int:
    response = await client.post("/api/paper/accounts", json=_account_body(**overrides))
    assert response.status_code == 201, response.text
    account_id: int = response.json()["id"]
    return account_id


class TestCreateAccount:
    async def test_returns_a_flat_account_overview(self, client: AsyncClient) -> None:
        response = await client.post("/api/paper/accounts", json=_account_body())
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["wallet_balance"] == "100000"
        assert body["equity"] == "100000"
        assert body["available_margin"] == "100000"
        assert body["used_margin"] == "0"
        assert body["margin_ratio"] is None
        assert body["maker_fee"] == "-0.0001"

    async def test_missing_fee_config_is_rejected(self, client: AsyncClient) -> None:
        body = _account_body()
        del body["fee_config"]
        response = await client.post("/api/paper/accounts", json=body)
        assert response.status_code == 422

    async def test_non_positive_wallet_balance_is_rejected(self, client: AsyncClient) -> None:
        response = await client.post(
            "/api/paper/accounts", json=_account_body(wallet_balance="0")
        )
        assert response.status_code == 422


class TestGetAccount:
    async def test_unknown_account_is_404(self, client: AsyncClient) -> None:
        response = await client.get("/api/paper/accounts/999999999")
        assert response.status_code == 404

    async def test_reflects_a_filled_position(
        self, client: AsyncClient, db_session: AsyncSession, real_redis: Redis
    ) -> None:
        await _seed_symbol(db_session)
        await _seed_price(real_redis)
        account_id = await _create_account(client)

        response = await client.post(
            f"/api/paper/accounts/{account_id}/orders",
            json={
                "exchange": EXCHANGE, "symbol": BTC, "side": "buy", "order_type": "market",
                "qty": "0.1",
            },
        )
        assert response.status_code == 201, response.text
        assert response.json()["status"] == "filled"

        overview = await client.get(f"/api/paper/accounts/{account_id}")
        body = overview.json()
        assert body["used_margin"] != "0"
        assert Decimal(body["equity"]) > 0


class TestListAccounts:
    async def test_lists_created_accounts_newest_first(self, client: AsyncClient) -> None:
        first_id = await _create_account(client, name="first")
        second_id = await _create_account(client, name="second")

        response = await client.get("/api/paper/accounts")
        assert response.status_code == 200
        ids = [a["id"] for a in response.json()]
        assert ids.index(second_id) < ids.index(first_id)
        assert first_id in ids and second_id in ids

    async def test_shares_one_instrument_lookup_across_accounts_instead_of_one_per_account(
        self, client: AsyncClient, db_session: AsyncSession, real_redis: Redis
    ) -> None:
        """代码审查发现:`list_accounts` 曾经对每个账户各调一次
        `InstrumentRepository.get_by_ids()`——用户名下多个账户持有同一个
        合约(这里两个账户都开了 BTC 仓位)时,同一批合约元数据被重复查了
        N 遍。修复后应该是**一次**批量查询,不管有多少个账户。这里 patch
        `InstrumentRepository.get_by_ids` 记调用次数,而不是断言查询结果
        (结果本来就该一致,真正的问题是"查了几次"这个数字)。
        """
        from app.repositories.instrument import InstrumentRepository

        await _seed_symbol(db_session)
        await _seed_price(real_redis)

        account_ids = []
        for _ in range(2):
            account_id = await _create_account(client, wallet_balance="100000")
            opened = await client.post(
                f"/api/paper/accounts/{account_id}/orders",
                json={
                    "exchange": EXCHANGE, "symbol": BTC, "side": "buy", "order_type": "market",
                    "qty": "0.1",
                },
            )
            assert opened.status_code == 201, opened.text
            account_ids.append(account_id)

        call_count = 0
        original = InstrumentRepository.get_by_ids

        async def counting_get_by_ids(self, instrument_ids):  # type: ignore[no-untyped-def]
            nonlocal call_count
            call_count += 1
            return await original(self, instrument_ids)

        InstrumentRepository.get_by_ids = counting_get_by_ids  # type: ignore[method-assign]
        try:
            response = await client.get("/api/paper/accounts")
        finally:
            InstrumentRepository.get_by_ids = original  # type: ignore[method-assign]

        assert response.status_code == 200
        returned_ids = {a["id"] for a in response.json()}
        assert set(account_ids) <= returned_ids
        assert call_count == 1, f"应该只批量查一次,实际调用了 {call_count} 次"


class TestPreviewOrder:
    async def test_estimates_required_margin_and_liquidation_price(
        self, client: AsyncClient, db_session: AsyncSession, real_redis: Redis
    ) -> None:
        """预览接口没有"顺带指定杠杆"这个参数——**全新仓位一律按
        `DEFAULT_OPENING_LEVERAGE`(1x)估算**,也就是全额抵押。1x 全额抵押
        的仓位数学上不可能有有限的强平价:钱包必须小于名义价值才会存在
        一个价格点让权益跌破维持保证金,但预览接受订单又要求钱包不小于
        名义价值(1x 下所需保证金就等于名义价值)——两个条件互斥,全新
        仓位的预览因此**永远**拿不到非 None 的强平价,不管钱包多大。

        真正有意义的"强平价预览"场景是**已经持有杠杆仓位,预览再加一笔单**
        ——这里先用逐仓开一个仓、把杠杆调高(仓位因此只被一层薄保证金撑着,
        genuinely 有强平风险),再预览一笔加仓单,此时 `preview_order` 读到
        的是账户里那个真实的高杠杆仓位,强平价才会是一个有限数字。
        """
        await _seed_symbol(db_session)
        await _seed_price(real_redis)
        account_id = await _create_account(client, wallet_balance="100000", margin_mode="isolated")

        opened = await client.post(
            f"/api/paper/accounts/{account_id}/orders",
            json={
                "exchange": EXCHANGE, "symbol": BTC, "side": "buy", "order_type": "market",
                "qty": "0.1",
            },
        )
        assert opened.status_code == 201, opened.text

        leverage = await client.patch(
            f"/api/paper/accounts/{account_id}/leverage", json={"symbol": BTC, "leverage": 50}
        )
        assert leverage.status_code == 200 and leverage.json()["accepted"], leverage.text

        response = await client.post(
            f"/api/paper/accounts/{account_id}/orders/preview",
            json={
                "exchange": EXCHANGE, "symbol": BTC, "side": "buy", "order_type": "market",
                "qty": "0.01",
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["accepted"] is True
        assert Decimal(body["required_margin"]) > 0
        assert body["liquidation_price"] is not None

    async def test_does_not_actually_open_a_position(
        self, client: AsyncClient, db_session: AsyncSession, real_redis: Redis
    ) -> None:
        await _seed_symbol(db_session)
        await _seed_price(real_redis)
        account_id = await _create_account(client)

        await client.post(
            f"/api/paper/accounts/{account_id}/orders/preview",
            json={
                "exchange": EXCHANGE, "symbol": BTC, "side": "buy", "order_type": "market",
                "qty": "0.1",
            },
        )
        positions = await client.get(f"/api/paper/accounts/{account_id}/positions")
        assert positions.json() == []

    async def test_rejects_with_a_reason_when_margin_is_insufficient(
        self, client: AsyncClient, db_session: AsyncSession, real_redis: Redis
    ) -> None:
        await _seed_symbol(db_session)
        await _seed_price(real_redis)
        account_id = await _create_account(client, wallet_balance="10")

        response = await client.post(
            f"/api/paper/accounts/{account_id}/orders/preview",
            json={
                "exchange": EXCHANGE, "symbol": BTC, "side": "buy", "order_type": "market",
                "qty": "10",
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["accepted"] is False
        assert body["rejection_code"] is not None
        assert body["required_margin"] is None


class TestPlaceOrder:
    async def test_unknown_symbol_is_rejected(self, client: AsyncClient) -> None:
        account_id = await _create_account(client)
        response = await client.post(
            f"/api/paper/accounts/{account_id}/orders",
            json={
                "exchange": EXCHANGE, "symbol": "DOES_NOT/EXIST:USDT", "side": "buy",
                "order_type": "market", "qty": "1",
            },
        )
        assert response.status_code == 422

    async def test_non_positive_qty_is_rejected(self, client: AsyncClient) -> None:
        account_id = await _create_account(client)
        response = await client.post(
            f"/api/paper/accounts/{account_id}/orders",
            json={
                "exchange": EXCHANGE, "symbol": BTC, "side": "buy", "order_type": "market",
                "qty": "0",
            },
        )
        assert response.status_code == 422

    async def test_insufficient_margin_is_rejected_with_a_clear_reason(
        self, client: AsyncClient, db_session: AsyncSession, real_redis: Redis
    ) -> None:
        await _seed_symbol(db_session)
        await _seed_price(real_redis)
        account_id = await _create_account(client, wallet_balance="10")

        response = await client.post(
            f"/api/paper/accounts/{account_id}/orders",
            json={
                "exchange": EXCHANGE, "symbol": BTC, "side": "buy", "order_type": "market",
                "qty": "10",  # 60 万美金名义价值,10 美金钱包
            },
        )
        assert response.status_code == 201  # 下单请求本身合法,只是被业务拒绝——不是 HTTP 层错误
        body = response.json()
        assert body["accepted"] is False
        assert body["rejection_code"] is not None

    async def test_limit_order_without_market_data_rests(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """没有喂过任何行情,限价单仍然能挂住——校验用的是订单自带的限价,
        不需要标记价;只有"立即撮合"这一步会因为查不到价格而跳过,单子
        因此停在 `new`,不是被拒绝。
        """
        await _seed_symbol(db_session)
        account_id = await _create_account(client)

        response = await client.post(
            f"/api/paper/accounts/{account_id}/orders",
            json={
                "exchange": EXCHANGE, "symbol": BTC, "side": "buy", "order_type": "limit",
                "qty": "0.1", "price": "50000",
            },
        )
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["accepted"] is True
        assert body["status"] == "new"
        assert body["fill"] is None

    async def test_market_order_fills_and_is_reflected_in_positions(
        self, client: AsyncClient, db_session: AsyncSession, real_redis: Redis
    ) -> None:
        await _seed_symbol(db_session)
        await _seed_price(real_redis, "60000")
        account_id = await _create_account(client)

        response = await client.post(
            f"/api/paper/accounts/{account_id}/orders",
            json={
                "exchange": EXCHANGE, "symbol": BTC, "side": "buy", "order_type": "market",
                "qty": "0.1",
            },
        )
        body = response.json()
        assert body["status"] == "filled"
        assert body["fill"]["price"] == "60000"
        assert body["fill"]["symbol"] == BTC

        positions = await client.get(f"/api/paper/accounts/{account_id}/positions")
        assert positions.status_code == 200
        [position] = positions.json()
        assert position["symbol"] == BTC
        assert Decimal(position["qty"]) == Decimal("0.1")
        assert Decimal(position["mark_price"]) == Decimal(60000)
        assert position["margin_ratio"] is not None


class TestCancelOrder:
    async def test_cancel_unknown_order_is_404(self, client: AsyncClient) -> None:
        account_id = await _create_account(client)
        response = await client.delete(f"/api/paper/accounts/{account_id}/orders/999999999")
        assert response.status_code == 404

    async def test_cancel_a_resting_order_removes_it_from_the_pending_list(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session)
        account_id = await _create_account(client)

        placed = await client.post(
            f"/api/paper/accounts/{account_id}/orders",
            json={
                "exchange": EXCHANGE, "symbol": BTC, "side": "buy", "order_type": "limit",
                "qty": "0.1", "price": "50000",
            },
        )
        order_id = placed.json()["order_id"]

        before = await client.get(f"/api/paper/accounts/{account_id}/orders")
        assert len(before.json()) == 1

        cancel = await client.delete(f"/api/paper/accounts/{account_id}/orders/{order_id}")
        assert cancel.status_code == 200
        assert cancel.json() == {"cancelled": True}

        after = await client.get(f"/api/paper/accounts/{account_id}/orders")
        assert after.json() == []


class TestLeverage:
    async def test_no_position_is_rejected(self, client: AsyncClient, db_session: AsyncSession) -> None:
        await _seed_symbol(db_session)
        account_id = await _create_account(client)

        response = await client.patch(
            f"/api/paper/accounts/{account_id}/leverage", json={"symbol": BTC, "leverage": 5}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["accepted"] is False
        assert body["rejection"] is not None

    async def test_after_opening_a_position_leverage_change_is_reflected_in_positions(
        self, client: AsyncClient, db_session: AsyncSession, real_redis: Redis
    ) -> None:
        await _seed_symbol(db_session)
        await _seed_price(real_redis)
        account_id = await _create_account(client)

        await client.post(
            f"/api/paper/accounts/{account_id}/orders",
            json={
                "exchange": EXCHANGE, "symbol": BTC, "side": "buy", "order_type": "market",
                "qty": "0.1",
            },
        )

        response = await client.patch(
            f"/api/paper/accounts/{account_id}/leverage", json={"symbol": BTC, "leverage": 5}
        )
        assert response.status_code == 200
        assert response.json()["accepted"] is True

        [position] = (await client.get(f"/api/paper/accounts/{account_id}/positions")).json()
        assert position["leverage"] == 5


class TestFillsAndFunding:
    async def test_fills_history_reflects_a_filled_order(
        self, client: AsyncClient, db_session: AsyncSession, real_redis: Redis
    ) -> None:
        await _seed_symbol(db_session)
        await _seed_price(real_redis, "60000")
        account_id = await _create_account(client)

        await client.post(
            f"/api/paper/accounts/{account_id}/orders",
            json={
                "exchange": EXCHANGE, "symbol": BTC, "side": "buy", "order_type": "market",
                "qty": "0.1",
            },
        )

        fills = await client.get(f"/api/paper/accounts/{account_id}/fills")
        assert fills.status_code == 200
        [fill] = fills.json()
        assert fill["symbol"] == BTC
        assert Decimal(fill["price"]) == Decimal(60000)
        assert Decimal(fill["qty"]) == Decimal("0.1")

    async def test_funding_history_is_empty_for_a_fresh_account(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session)
        account_id = await _create_account(client)
        response = await client.get(f"/api/paper/accounts/{account_id}/funding")
        assert response.status_code == 200
        assert response.json() == []


class TestTradingRateLimit:
    """交易端点的按账户限流。**这是一条以"真实资金"为量纲的安全阀**——
    见 `app/api/paper.py::LIVE_ORDER_RATE_LIMIT` 的文档字符串:实盘账户
    一分钟只放行 10 次下单,前端循环 bug 或 token 泄露都会被立刻挡住,
    而不是等发现的时候已经成交了几百笔。

    这里用模拟盘账户测机制本身(实盘账户的档位更严,共用同一段代码),
    不去真的打满 60 次——直接把阈值 patch 小,测的是"超过阈值返回 429"
    这个行为,不是 Redis 计数器本身能不能数到 60。
    """

    async def test_returns_429_after_exceeding_the_per_account_limit(
        self, client: AsyncClient, db_session: AsyncSession, real_redis: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await _seed_symbol(db_session)
        await _seed_price(real_redis)
        account_id = await _create_account(client)
        monkeypatch.setattr(paper_api, "PAPER_ORDER_RATE_LIMIT", (2, 60))
        # 上一个测试可能已经在同一个账户 id 上留下计数——测试库每次回滚,
        # 但 Redis 不参与那个事务,必须显式清掉。
        await real_redis.delete(f"ratelimit:trading:place_order:{account_id}")

        body = {
            "exchange": EXCHANGE, "symbol": BTC, "side": "buy",
            "order_type": "market", "qty": "0.001",
        }
        first = await client.post(f"/api/paper/accounts/{account_id}/orders", json=body)
        second = await client.post(f"/api/paper/accounts/{account_id}/orders", json=body)
        third = await client.post(f"/api/paper/accounts/{account_id}/orders", json=body)

        assert first.status_code == 201
        assert second.status_code == 201
        assert third.status_code == 429

    async def test_the_limit_is_scoped_per_account_not_globally(
        self, client: AsyncClient, db_session: AsyncSession, real_redis: Redis,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """一个账户打满配额不该连累另一个账户——限流键必须带 account_id。"""
        await _seed_symbol(db_session)
        await _seed_price(real_redis)
        busy = await _create_account(client)
        idle = await _create_account(client)
        monkeypatch.setattr(paper_api, "PAPER_ORDER_RATE_LIMIT", (1, 60))
        for account_id in (busy, idle):
            await real_redis.delete(f"ratelimit:trading:place_order:{account_id}")

        body = {
            "exchange": EXCHANGE, "symbol": BTC, "side": "buy",
            "order_type": "market", "qty": "0.001",
        }
        assert (await client.post(f"/api/paper/accounts/{busy}/orders", json=body)).status_code == 201
        assert (await client.post(f"/api/paper/accounts/{busy}/orders", json=body)).status_code == 429
        # 另一个账户的配额没被消耗。
        assert (await client.post(f"/api/paper/accounts/{idle}/orders", json=body)).status_code == 201
