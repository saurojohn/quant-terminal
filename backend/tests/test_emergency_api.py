"""紧急停止与紧急平仓。

**这两个端点存在的理由是熔断不平仓。** `trip_kill_switch` 只设两个布尔标志
——它阻止*下一次*调仓,而此刻的持仓原封不动地留在交易所。在这两个端点之前,
唯一的逃生路径是逐个账户取消勾选"启用自动调仓"、再逐笔手动下 reduce_only
平仓单;凌晨三点做这件事不现实。
"""

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.emergency import _session as _emergency_session
from app.api.paper import _session as _paper_session
from app.config import get_settings
from app.domain.enums import (
    ContractType,
    InstrumentStatus,
    MarginMode,
    MarginModel,
    PositionMode,
)
from app.domain.instruments import Instrument, MarginTier
from app.engine.funding import FundingPayment
from app.main import app
from app.models.ml import MLAlgorithm
from app.redis_client import get_redis
from app.repositories.auto_trade import AutoTradeRepository
from app.repositories.instrument import InstrumentRepository
from app.repositories.ml_model import MLModelRunRepository
from app.repositories.universe import UniverseRepository
from app.scripts.seed import seed_default_user
from app.services.realtime import LAST_TRADE_KEY

EXCHANGE = "gateio"
BTC = "BTC/USDT:USDT"
T0 = datetime(2026, 8, 17, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _reset_redis_cache() -> None:
    """`get_redis()` 是绑定首个事件循环的 lru_cache 单例——不清缓存,
    全量跑测试时会拿到已关闭循环上的客户端。"""
    get_redis.cache_clear()


@pytest.fixture
async def client(db_session: AsyncSession):
    async def override() -> AsyncSession:
        return db_session

    # **两个 `_session` 都要覆盖。** `emergency.py` 与 `paper.py` 各自定义了
    # 一个同名依赖函数(不同的函数对象),漏掉任何一个,对应端点会绕过测试库
    # 连到真实开发库上去。
    app.dependency_overrides[_emergency_session] = override
    app.dependency_overrides[_paper_session] = override
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    finally:
        app.dependency_overrides.pop(_emergency_session, None)
        app.dependency_overrides.pop(_paper_session, None)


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


async def _seed_instrument(session: AsyncSession) -> None:
    instrument = Instrument(
        id=0, exchange=EXCHANGE, symbol=BTC, raw_symbol="BTC_USDT",
        contract_type=ContractType.LINEAR_PERP, base="BTC", quote="USDT", settle="USDT",
        tick_size=Decimal("0.1"), qty_step=Decimal("0.0001"), min_qty=Decimal("0.0001"),
        min_notional=Decimal(0), contract_size=Decimal(1), max_leverage=100,
        margin_model=MarginModel.RISK_LIMIT,
        margin_tiers=[
            MarginTier(
                notional_floor=Decimal(0), notional_cap=Decimal(10_000_000),
                maintenance_margin_rate=Decimal("0.005"), maintenance_amount=Decimal(0),
                max_leverage=100,
            )
        ],
        funding_interval_hours=8, status=InstrumentStatus.TRADING,
        listed_at=datetime(2020, 1, 1, tzinfo=UTC), delisted_at=None,
    )
    repo = InstrumentRepository(session)
    ids = await repo.upsert_many([instrument])
    await repo.upsert_margin_tiers(ids[BTC], instrument.margin_tiers)


async def _seed_price(redis: Redis, price: str = "60000") -> None:
    await redis.hset(
        LAST_TRADE_KEY.format(exchange=EXCHANGE, symbol=BTC),
        mapping={
            "exchange": EXCHANGE, "symbol": BTC, "price": price, "qty": "1",
            "ts": T0.isoformat(),
        },
    )


async def _account(client: AsyncClient) -> int:
    response = await client.post(
        "/api/paper/accounts",
        json={
            "name": "emergency-test", "settle_currency": "USDT", "wallet_balance": "100000",
            "margin_mode": "cross", "position_mode": "one_way",
            "fee_config": {"maker_fee": "-0.0001", "taker_fee": "0.00075"},
        },
    )
    assert response.status_code == 201, response.text
    account_id: int = response.json()["id"]
    return account_id


async def _open_position(client: AsyncClient, account_id: int, qty: str = "0.5") -> None:
    response = await client.post(
        f"/api/paper/accounts/{account_id}/orders",
        json={
            "exchange": EXCHANGE, "symbol": BTC, "side": "buy", "order_type": "market",
            "qty": qty,
        },
    )
    assert response.status_code == 201, response.text


async def _enable_auto_trade(session: AsyncSession, account_id: int, *, enabled: bool) -> None:
    """给账户挂一份自动调仓配置。

    `model_id`/`universe_id` 是非空外键,所以要真的建出这两行——但**不需要
    真的训练一个模型**,这些用例关心的只是"紧急端点会不会把 enabled 改掉"。
    """
    user = await seed_default_user(session)
    universe = await UniverseRepository(session, user.id).get_or_create_adhoc([], T0)
    model = await MLModelRunRepository(session, user.id).create_run(
        name="emergency-fixture", algorithm=MLAlgorithm.RIDGE,
        feature_factor_names=["momentum_7"], target_horizon=1,
        universe_id=universe.id, interval="1h",
        train_start=T0, train_end=T0, val_start=T0, val_end=T0,
        sample_interval_hours=4, hyperparams={},
    )
    await session.flush()
    await AutoTradeRepository(session).upsert_config(
        account_id, model_id=model.id, universe_id=universe.id, enabled=enabled,
        top_n=1, allow_short=False, leverage_cap=Decimal(1), interval="1h",
        min_rebalance_interval_minutes=60, margin_buffer=Decimal("0.10"),
        min_weight_change=Decimal("0.005"),
    )
    await session.commit()


class TestCloseAll:
    async def test_requires_the_confirm_token(
        self, client: AsyncClient, db_session: AsyncSession, real_redis: Redis
    ) -> None:
        """**不可逆动作的最后一道闸。** 一个误发的 POST(前端 bug、重复点击、
        手滑的 curl)不该能平掉一个账户。"""
        await seed_default_user(db_session)
        await _seed_instrument(db_session)
        await _seed_price(real_redis)
        account_id = await _account(client)

        response = await client.post(
            f"/api/emergency/accounts/{account_id}/close-all", json={"confirm": "yes"}
        )
        assert response.status_code == 422
        assert "CLOSE" in response.json()["detail"]

    async def test_closes_an_open_position(
        self, client: AsyncClient, db_session: AsyncSession, real_redis: Redis
    ) -> None:
        await seed_default_user(db_session)
        await _seed_instrument(db_session)
        await _seed_price(real_redis)
        account_id = await _account(client)
        await _open_position(client, account_id)

        before = await client.get(f"/api/paper/accounts/{account_id}/positions")
        assert before.json(), "前置条件:应当先有一个持仓"

        response = await client.post(
            f"/api/emergency/accounts/{account_id}/close-all", json={"confirm": "CLOSE"}
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["fully_flat"] is True
        assert len(body["closed"]) == 1
        assert body["closed"][0]["side"] == "sell", "多头要用卖单平"

        after = await client.get(f"/api/paper/accounts/{account_id}/positions")
        assert after.json() == [], "模拟盘市价单即时成交,仓位应当已经归零"

    async def test_a_short_is_closed_with_a_buy(
        self, client: AsyncClient, db_session: AsyncSession, real_redis: Redis
    ) -> None:
        """**方向由 `qty` 的符号表达**(正=多、负=空),`PositionView` 上没有
        独立的 side 字段。搞反的话平仓单会把敞口翻倍而不是清零。"""
        await seed_default_user(db_session)
        await _seed_instrument(db_session)
        await _seed_price(real_redis)
        account_id = await _account(client)
        await client.post(
            f"/api/paper/accounts/{account_id}/orders",
            json={
                "exchange": EXCHANGE, "symbol": BTC, "side": "sell",
                "order_type": "market", "qty": "0.5",
            },
        )

        response = await client.post(
            f"/api/emergency/accounts/{account_id}/close-all", json={"confirm": "CLOSE"}
        )

        assert response.status_code == 200, response.text
        assert response.json()["closed"][0]["side"] == "buy"

    async def test_it_also_disables_auto_trading(
        self, client: AsyncClient, db_session: AsyncSession, real_redis: Redis
    ) -> None:
        """平完仓却留着自动调仓开着,下一个 tick 会立刻把仓位重新开回来
        ——那样这次平仓除了付手续费之外什么都没做成。"""
        await seed_default_user(db_session)
        await _seed_instrument(db_session)
        await _seed_price(real_redis)
        account_id = await _account(client)

        await _enable_auto_trade(db_session, account_id, enabled=True)
        repo = AutoTradeRepository(db_session)

        await client.post(
            f"/api/emergency/accounts/{account_id}/close-all", json={"confirm": "CLOSE"}
        )

        config = await repo.get_config(account_id)
        assert config is not None
        assert config.enabled is False

    async def test_an_empty_account_succeeds_without_doing_anything(
        self, client: AsyncClient, db_session: AsyncSession, real_redis: Redis
    ) -> None:
        """没有持仓时不该报错——紧急按钮被按下时,"其实已经是空仓"是一个
        完全正常的结果,不是异常。"""
        await seed_default_user(db_session)
        await _seed_instrument(db_session)
        await _seed_price(real_redis)
        account_id = await _account(client)

        response = await client.post(
            f"/api/emergency/accounts/{account_id}/close-all", json={"confirm": "CLOSE"}
        )
        assert response.status_code == 200
        assert response.json()["closed"] == []
        assert response.json()["fully_flat"] is True

    async def test_another_users_account_is_a_404(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        from app.models.user import User
        from app.repositories.trading import TradingRepository

        await seed_default_user(db_session)
        other = User(email="emergency-stranger@example.com", password_hash="unset")
        db_session.add(other)
        await db_session.flush()
        foreign = await TradingRepository(db_session).create_account(
            user_id=other.id, name="别人的", settle_currency="USDT",
            wallet_balance=Decimal(1000), margin_mode=MarginMode.CROSS,
            position_mode=PositionMode.ONE_WAY,
            maker_fee=Decimal(0), taker_fee=Decimal(0),
        )
        await db_session.flush()

        response = await client.post(
            f"/api/emergency/accounts/{foreign.id}/close-all", json={"confirm": "CLOSE"}
        )
        assert response.status_code == 404


class TestStopAll:
    async def test_disables_every_enabled_account(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await seed_default_user(db_session)
        a = await _account(client)
        b = await _account(client)
        for account_id in (a, b):
            await _enable_auto_trade(db_session, account_id, enabled=True)
        repo = AutoTradeRepository(db_session)

        response = await client.post("/api/emergency/stop-all")

        assert response.status_code == 200, response.text
        assert set(response.json()["stopped_account_ids"]) == {a, b}
        for account_id in (a, b):
            config = await repo.get_config(account_id)
            assert config is not None and config.enabled is False

    async def test_does_not_touch_positions(
        self, client: AsyncClient, db_session: AsyncSession, real_redis: Redis
    ) -> None:
        """**这是这个端点与紧急平仓最重要的区别。** 它完全可逆,所以才不要
        确认参数;仓位一动不动,用户可以先停下来想想再决定要不要平。"""
        await seed_default_user(db_session)
        await _seed_instrument(db_session)
        await _seed_price(real_redis)
        account_id = await _account(client)
        await _open_position(client, account_id)

        await client.post("/api/emergency/stop-all")

        positions = await client.get(f"/api/paper/accounts/{account_id}/positions")
        assert positions.json(), "紧急停止不该动仓位"

    async def test_already_stopped_accounts_are_not_reported_as_changed(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """回显一个没有发生的变更会让人以为刚才误停了什么。"""
        await seed_default_user(db_session)
        account_id = await _account(client)
        await _enable_auto_trade(db_session, account_id, enabled=False)

        response = await client.post("/api/emergency/stop-all")
        assert response.json()["stopped_account_ids"] == []


class TestEquityHistory:
    """账户权益时序——回撤熔断的地基,也是实盘净值曲线的数据源。

    **在这张表之前,系统不记得自己昨天值多少钱**:`wallet_balance` 是原地
    覆盖的当前值,权益是每次请求现算的快照,净值曲线只有回测有。
    """

    async def test_returns_recorded_samples_in_chronological_order(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        from datetime import timedelta

        from app.repositories.trading import TradingRepository

        await seed_default_user(db_session)
        account_id = await _account(client)
        repo = TradingRepository(db_session)
        now = datetime.now(UTC).replace(second=0, microsecond=0)
        for hours_ago, equity in [(3, "100000"), (1, "98000"), (2, "99000")]:
            await repo.record_equity_snapshot(
                account_id, ts=now - timedelta(hours=hours_ago),
                equity=Decimal(equity), wallet_balance=Decimal(equity), margin_ratio=None,
            )
        await db_session.commit()

        response = await client.get(f"/api/paper/accounts/{account_id}/equity-history")

        assert response.status_code == 200, response.text
        equities = [row["equity"] for row in response.json()]
        # 升序返回:调用方要么画曲线、要么算回撤,两者都从最早的一端开始读。
        assert equities == ["100000.00000000", "99000.00000000", "98000.00000000"]

    async def test_duplicate_samples_at_the_same_minute_are_absorbed(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """采样点对齐到整分钟,所以"调仓 tick 顺手采一次"与"定时 cron 采
        一次"撞在同一分钟是常态而非异常——靠唯一约束幂等吸收,不靠应用层
        判重。"""
        from app.repositories.trading import TradingRepository

        await seed_default_user(db_session)
        account_id = await _account(client)
        repo = TradingRepository(db_session)
        ts = datetime.now(UTC).replace(second=0, microsecond=0)
        for equity in ("100000", "100001"):
            await repo.record_equity_snapshot(
                account_id, ts=ts, equity=Decimal(equity),
                wallet_balance=Decimal(equity), margin_ratio=None,
            )
        await db_session.commit()

        response = await client.get(f"/api/paper/accounts/{account_id}/equity-history")
        assert len(response.json()) == 1

    async def test_another_users_account_is_a_404(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        response = await client.get("/api/paper/accounts/999999999/equity-history")
        assert response.status_code == 404


class TestAttributionEndpoint:
    """盈亏归因的取数与聚合(端到端到真实 Postgres)。

    纯函数那一层在 `test_attribution.py`;这里验证的是"数据库里真的这么
    聚合出来"——尤其是资金费与成交分属两张表、时间列还不同名这一点。
    """

    async def test_splits_a_real_account_into_the_three_sources(
        self, client: AsyncClient, db_session: AsyncSession, real_redis: Redis
    ) -> None:
        from app.repositories.instrument import InstrumentRepository
        from app.repositories.trading import TradingRepository

        await seed_default_user(db_session)
        await _seed_instrument(db_session)
        await _seed_price(real_redis)
        account_id = await _account(client)
        await _open_position(client, account_id)
        await client.post(
            f"/api/paper/accounts/{account_id}/orders",
            json={
                "exchange": EXCHANGE, "symbol": BTC, "side": "sell",
                "order_type": "market", "qty": "0.5",
            },
        )

        # 补一笔资金费——它来自另一张表、时间列也不同名,是这个聚合最容易
        # 漏掉的一半。
        instrument = await InstrumentRepository(db_session).get_by_symbol(EXCHANGE, BTC)
        assert instrument is not None
        await TradingRepository(db_session).record_funding_payment(
            account_id,
            instrument.id,
            FundingPayment(
                symbol=BTC, funding_time=datetime.now(UTC),
                rate=Decimal("0.0001"), position_qty=Decimal("0.5"),
                mark_price=Decimal(60000), amount=Decimal(-3),
            ),
        )
        await db_session.commit()

        response = await client.get(f"/api/paper/accounts/{account_id}/attribution")

        assert response.status_code == 200, response.text
        body = response.json()
        assert len(body["by_symbol"]) == 1
        row = body["by_symbol"][0]
        assert row["symbol"] == BTC
        assert row["fill_count"] == 2
        assert Decimal(row["funding"]) == Decimal(-3)
        # 手续费是成本(taker 0.075%),两笔成交都该计入。
        assert Decimal(row["fees"]) > 0
        # 分项之和必须等于账户总数——对不上说明归因漏了一条路径。
        assert Decimal(body["net"]) == Decimal(row["net"])

    async def test_a_symbol_with_only_funding_still_appears(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """长期持有不动的仓位,全部盈亏来源就是资金费——漏掉它,分项之和
        就对不上账户总数。这半边完全来自另一张表,最容易被 JOIN 掉。"""
        from app.repositories.instrument import InstrumentRepository
        from app.repositories.trading import TradingRepository

        await seed_default_user(db_session)
        await _seed_instrument(db_session)
        account_id = await _account(client)
        instrument = await InstrumentRepository(db_session).get_by_symbol(EXCHANGE, BTC)
        assert instrument is not None
        await TradingRepository(db_session).record_funding_payment(
            account_id,
            instrument.id,
            FundingPayment(
                symbol=BTC, funding_time=datetime.now(UTC),
                rate=Decimal("0.0001"), position_qty=Decimal(1),
                mark_price=Decimal(60000), amount=Decimal(-12),
            ),
        )
        await db_session.commit()

        body = (
            await client.get(f"/api/paper/accounts/{account_id}/attribution")
        ).json()

        assert [s["symbol"] for s in body["by_symbol"]] == [BTC]
        assert Decimal(body["funding"]) == Decimal(-12)
        assert body["dominant_cost"] == "funding"

    async def test_an_empty_account_returns_zeros_not_an_error(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await seed_default_user(db_session)
        account_id = await _account(client)

        body = (await client.get(f"/api/paper/accounts/{account_id}/attribution")).json()

        assert body["by_symbol"] == []
        assert Decimal(body["net"]) == 0
        assert body["dominant_cost"] is None

    async def test_fills_endpoint_now_accepts_a_range_and_limit(
        self, client: AsyncClient, db_session: AsyncSession, real_redis: Redis
    ) -> None:
        """**此前仓储里写死 `limit=200`,端点连参数都不暴露**——跑了几周的
        账户可能只覆盖两天。"""
        await seed_default_user(db_session)
        await _seed_instrument(db_session)
        await _seed_price(real_redis)
        account_id = await _account(client)
        await _open_position(client, account_id, qty="0.1")
        await _open_position(client, account_id, qty="0.1")

        assert len((await client.get(f"/api/paper/accounts/{account_id}/fills")).json()) == 2
        capped = await client.get(f"/api/paper/accounts/{account_id}/fills?limit=1")
        assert len(capped.json()) == 1
        # 一个把区间限制到"最近 1 天"的查询仍然能看到刚刚的成交。
        recent = await client.get(f"/api/paper/accounts/{account_id}/fills?days=1")
        assert len(recent.json()) == 2
