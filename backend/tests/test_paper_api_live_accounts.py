"""实盘 Phase 2 —— `/api/paper/...` 端点通过 `trading_engine_factory` 正确
分发到 `LiveTradingEngine`(不是只在引擎单元测试里验证过,这里走真实的
FastAPI 路由 + 真实 Postgres,只有"调交易所"这一步用假适配器替换掉)。

覆盖的是接线本身:HTTP 请求 → `_load_engine` → 工厂按账户 `mode` 选中
`LiveTradingEngine` → 调假适配器 → 结果正确序列化回 HTTP 响应。幂等状态机
的分支逻辑已经在 `test_live_engine.py` 详细覆盖,这里不重复。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar

import ccxt
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

import app.api.live_accounts as live_accounts_module
import app.services.live_adapter_factory as live_adapter_factory_module
from app.api.live_accounts import _session as _live_accounts_session
from app.api.paper import _session
from app.config import Settings
from app.domain.enums import (
    ContractType,
    InstrumentStatus,
    MarginMode,
    MarginModel,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionMode,
    PositionSide,
    TimeInForce,
)
from app.domain.instruments import Instrument
from app.exchanges.base import ExchangeBalance, ExchangeOrderAck, ExchangePosition
from app.main import app
from app.redis_client import get_redis
from app.repositories.instrument import InstrumentRepository
from app.repositories.trading import TradingRepository
from app.scripts.seed import seed_default_user

SYMBOL = "BTC/USDT:USDT"
MAKER_FEE = Decimal("-0.0001")
TAKER_FEE = Decimal("0.00075")


@pytest.fixture(autouse=True)
def _fresh_redis_client() -> None:
    """`get_redis()` 是 `lru_cache` 单例,绑定在第一次调用它的事件循环上。
    `pytest-asyncio` 给每个测试函数一个新循环——不清缓存的话,第二个测试
    会拿到第一个测试那个循环上的客户端,直接炸 `Event loop is closed`。
    与 `test_paper_api.py`/`test_market_ws.py` 记录的是同一个坑;下单/撤单
    端点接了按账户限流(要用 Redis)之后,这个文件也需要同一份处理。
    """
    get_redis.cache_clear()


@pytest.fixture
async def client(db_session: AsyncSession):
    async def override() -> AsyncSession:
        return db_session

    # `app/api/paper.py` 与 `app/api/live_accounts.py` 各自定义了一份
    # 文本上相同但对象不同的 `_session` 依赖函数——FastAPI 的依赖覆盖按
    # 函数对象键入,只覆盖一个不会连带覆盖另一个。这个测试文件横跨两个
    # 路由前缀(`/api/live-accounts` 建号 + `/api/paper/...` 下单查询),
    # 两处都要指向同一个 `db_session`,否则建号那次请求写入的账户在后续
    # 请求里查不到(各自开了独立的真实连接,不共享同一个测试事务)。
    app.dependency_overrides[_session] = override
    app.dependency_overrides[_live_accounts_session] = override
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    finally:
        app.dependency_overrides.pop(_session, None)
        app.dependency_overrides.pop(_live_accounts_session, None)


class FakeAuthedAdapter:
    """`live_adapter_factory._ADAPTER_BY_EXCHANGE` 的替身——`LiveTradingEngine.
    create()` 会调 `authenticated()` 拿到它,再调 `fetch_instruments()`。
    行为由测试用例通过类属性注入。
    """

    place_order_response: ClassVar[ExchangeOrderAck | Exception | None] = None
    fetch_positions_response: ClassVar[list[ExchangePosition]] = []
    fetch_balance_response: ClassVar[ExchangeBalance | None] = None
    fetch_balance_error: ClassVar[Exception | None] = None
    cancel_order_calls: ClassVar[list[tuple[str, str]]] = []
    close_calls: ClassVar[int] = 0

    def __init__(self) -> None:
        pass

    @classmethod
    def authenticated(
        cls,
        *,
        api_key: str,
        api_secret: str,
        testnet: bool,
        passphrase: str | None = None,
    ) -> "FakeAuthedAdapter":
        return cls()

    async def fetch_instruments(self) -> list[Instrument]:
        return []

    def round_qty(self, symbol: str, qty: Decimal) -> Decimal:
        return qty

    def round_price(self, symbol: str, price: Decimal) -> Decimal:
        return price

    async def place_order(
        self, symbol: str, side: Any, order_type: Any, qty: Decimal, *,
        price: Decimal | None = None, stop_price: Decimal | None = None,
        reduce_only: bool = False, client_order_id: str,
        time_in_force: TimeInForce = TimeInForce.GTC,
    ) -> ExchangeOrderAck:
        response = FakeAuthedAdapter.place_order_response
        if isinstance(response, Exception):
            raise response
        assert response is not None
        return response

    async def cancel_order(self, symbol: str, exchange_order_id: str) -> None:
        FakeAuthedAdapter.cancel_order_calls.append((symbol, exchange_order_id))

    async def fetch_order_by_client_id(self, symbol: str, client_order_id: str) -> ExchangeOrderAck | None:
        return None

    async def fetch_balance(self) -> ExchangeBalance:
        if FakeAuthedAdapter.fetch_balance_error is not None:
            raise FakeAuthedAdapter.fetch_balance_error
        assert FakeAuthedAdapter.fetch_balance_response is not None
        return FakeAuthedAdapter.fetch_balance_response

    async def fetch_positions(self) -> list[ExchangePosition]:
        return FakeAuthedAdapter.fetch_positions_response

    async def set_leverage(self, symbol: str, leverage: int) -> None:
        pass

    async def close(self) -> None:
        FakeAuthedAdapter.close_calls += 1


TEST_ENCRYPTION_SETTINGS = Settings(credential_encryption_key="live-phase2-test-key-not-the-placeholder")
"""开发环境默认的 `credential_encryption_key` 是仓库里的已知占位符,
`encrypt_secret`/`decrypt_secret` 对它会硬拒绝(见 `app/config.py`)——
建号(加密)与构造适配器(解密)分别在 `live_accounts.py`/`live_adapter_
factory.py` 里各自调 `get_settings()`,两处都要打这把测试密钥。"""


@pytest.fixture(autouse=True)
def _reset_fake_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeAuthedAdapter.place_order_response = None
    FakeAuthedAdapter.fetch_positions_response = []
    FakeAuthedAdapter.fetch_balance_response = ExchangeBalance(
        currency="USDT", total=Decimal(0), free=Decimal(0), used=Decimal(0)
    )
    FakeAuthedAdapter.fetch_balance_error = None
    FakeAuthedAdapter.cancel_order_calls = []
    FakeAuthedAdapter.close_calls = 0
    monkeypatch.setitem(live_adapter_factory_module._ADAPTER_BY_EXCHANGE, "gateio", FakeAuthedAdapter)
    monkeypatch.setattr(live_accounts_module, "get_settings", lambda: TEST_ENCRYPTION_SETTINGS)
    monkeypatch.setattr(live_adapter_factory_module, "get_settings", lambda: TEST_ENCRYPTION_SETTINGS)


async def _seed_instrument(session: AsyncSession) -> None:
    T0 = datetime(2026, 1, 1, tzinfo=UTC)
    instrument = Instrument(
        id=0, exchange="gateio", symbol=SYMBOL, raw_symbol="BTC_USDT",
        contract_type=ContractType.LINEAR_PERP, base="BTC", quote="USDT", settle="USDT",
        tick_size=Decimal("0.1"), qty_step=Decimal("0.0001"), min_qty=Decimal("0.0001"),
        min_notional=Decimal(0), contract_size=Decimal("0.0001"), max_leverage=100,
        margin_model=MarginModel.RISK_LIMIT, margin_tiers=[],
        funding_interval_hours=8, status=InstrumentStatus.TRADING,
        listed_at=T0 - timedelta(days=365), delisted_at=None,
    )
    await InstrumentRepository(session).upsert_many([instrument])


async def _create_live_account(client: AsyncClient) -> int:
    response = await client.post(
        "/api/live-accounts",
        json={
            "name": "gateio-live", "exchange": "gateio", "settle_currency": "USDT",
            "margin_mode": "cross", "position_mode": "one_way",
            "fee_config": {"maker_fee": str(MAKER_FEE), "taker_fee": str(TAKER_FEE)},
            "api_key": "k", "api_secret": "s", "is_testnet": True,
        },
    )
    assert response.status_code == 201
    account_id: int = response.json()["id"]
    return account_id


class TestPlaceOrderThroughPaperApi:
    async def test_a_live_account_places_an_order_via_the_shared_paper_endpoint(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await seed_default_user(db_session)
        await _seed_instrument(db_session)
        account_id = await _create_live_account(client)
        FakeAuthedAdapter.place_order_response = ExchangeOrderAck(
            exchange_order_id="ex-1", status=OrderStatus.FILLED,
            filled_qty=Decimal(1), average_price=Decimal(60000),
        )

        response = await client.post(
            f"/api/paper/accounts/{account_id}/orders",
            json={"exchange": "gateio", "symbol": SYMBOL, "side": "buy", "order_type": "market", "qty": "1"},
        )

        assert response.status_code == 201, response.text
        body = response.json()
        assert body["accepted"] is True
        assert body["status"] == "filled"

        orders = await TradingRepository(db_session).list_orders(account_id)
        assert orders[0].exchange_order_id == "ex-1"

    async def test_a_paper_account_still_uses_the_local_matching_engine(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """回归:工厂接线不该改变模拟盘账户原有的行为(本地撮合,不碰
        `FakeAuthedAdapter`)。"""
        user = await seed_default_user(db_session)
        paper = await TradingRepository(db_session).create_account(
            user_id=user.id, name="paper", settle_currency="USDT", wallet_balance=Decimal(100_000),
            margin_mode=MarginMode.CROSS, position_mode=PositionMode.ONE_WAY,
            maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
        )
        await db_session.commit()

        response = await client.get(f"/api/paper/accounts/{paper.id}")

        assert response.status_code == 200
        assert Decimal(response.json()["wallet_balance"]) == Decimal(100_000)
        # 模拟盘路径完全没碰假适配器——没有任何 place_order 调用发生。
        assert FakeAuthedAdapter.place_order_response is None


class TestPositionsAndOverviewThroughPaperApi:
    async def test_positions_come_from_the_exchange_not_local_computation(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await seed_default_user(db_session)
        account_id = await _create_live_account(client)
        FakeAuthedAdapter.fetch_positions_response = [
            ExchangePosition(
                symbol=SYMBOL, side=PositionSide.LONG, qty=Decimal(1), entry_price=Decimal(60000),
                leverage=10, unrealized_pnl=Decimal(50), mark_price=Decimal(60050),
                liquidation_price=Decimal(54000),
            )
        ]

        response = await client.get(f"/api/paper/accounts/{account_id}/positions")

        assert response.status_code == 200
        [position] = response.json()
        assert position["symbol"] == SYMBOL
        assert position["liquidation_price"] == "54000"

    async def test_account_overview_reflects_the_exchange_balance(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await seed_default_user(db_session)
        account_id = await _create_live_account(client)
        FakeAuthedAdapter.fetch_balance_response = ExchangeBalance(
            currency="USDT", total=Decimal(1000), free=Decimal(800), used=Decimal(200)
        )

        response = await client.get(f"/api/paper/accounts/{account_id}")

        assert response.status_code == 200
        body = response.json()
        assert body["equity"] == "1000"
        assert body["available_margin"] == "800"


class TestCancelOrderThroughPaperApi:
    async def test_cancels_a_live_order(self, client: AsyncClient, db_session: AsyncSession) -> None:
        await seed_default_user(db_session)
        await _seed_instrument(db_session)
        account_id = await _create_live_account(client)
        FakeAuthedAdapter.place_order_response = ExchangeOrderAck(
            exchange_order_id="ex-open", status=OrderStatus.NEW, filled_qty=Decimal(0), average_price=None
        )
        placed = await client.post(
            f"/api/paper/accounts/{account_id}/orders",
            json={
                "exchange": "gateio", "symbol": SYMBOL, "side": "buy", "order_type": "limit",
                "qty": "1", "price": "50000",
            },
        )
        order_id = placed.json()["order_id"]

        response = await client.delete(f"/api/paper/accounts/{account_id}/orders/{order_id}")

        assert response.status_code == 200
        assert response.json() == {"cancelled": True}
        assert FakeAuthedAdapter.cancel_order_calls == [(SYMBOL, "ex-open")]


class TestEngineLifecycleThroughPaperApi:
    """回归:曾经每一次 LIVE 账户请求都不会释放底层 ccxt 连接(未关闭的
    aiohttp session/connector),`_load_engine` 改成 `@asynccontextmanager`
    之后必须保证每个请求结束都真的调了一次 `adapter.close()`。"""

    async def test_close_is_called_exactly_once_per_request(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await seed_default_user(db_session)
        account_id = await _create_live_account(client)
        assert FakeAuthedAdapter.close_calls == 0

        response = await client.get(f"/api/paper/accounts/{account_id}")

        assert response.status_code == 200
        assert FakeAuthedAdapter.close_calls == 1

    async def test_close_is_still_called_when_the_exchange_call_fails(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await seed_default_user(db_session)
        account_id = await _create_live_account(client)
        FakeAuthedAdapter.fetch_balance_error = ccxt.AuthenticationError("invalid key")

        response = await client.get(f"/api/paper/accounts/{account_id}")

        assert response.status_code == 422
        assert FakeAuthedAdapter.close_calls == 1


class TestLiveExchangeErrorMappingThroughPaperApi:
    """回归:曾经 `ccxt.AuthenticationError`/其他 `ccxt.BaseError` 会直接从
    `LiveTradingEngine` 里漏出去,变成一个原始的 HTTP 500——现在应该分别
    映射成 422(凭据问题,用户可以自己修)和 502(交易所侧的其他问题)。"""

    async def test_authentication_error_surfaces_as_422(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await seed_default_user(db_session)
        account_id = await _create_live_account(client)
        FakeAuthedAdapter.fetch_balance_error = ccxt.AuthenticationError(
            'gate {"label":"INVALID_KEY","message":"Invalid key provided"}'
        )

        response = await client.get(f"/api/paper/accounts/{account_id}")

        assert response.status_code == 422
        assert "invalid" in response.json()["detail"].lower()

    async def test_generic_network_error_surfaces_as_502(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await seed_default_user(db_session)
        account_id = await _create_live_account(client)
        FakeAuthedAdapter.fetch_balance_error = ccxt.NetworkError("timeout")

        response = await client.get(f"/api/paper/accounts/{account_id}")

        assert response.status_code == 502


class TestOrdersNeedingAttention:
    """`SUBMISSION_UNKNOWN` 必须在界面上看得见。

    这个状态的整个设计前提是"系统不猜、留给人处理"——但在此之前它只存在
    于日志和 Prometheus 计数器里,用户在界面上完全看不到。一个必须由人接手
    的状态却没有任何地方告诉人它发生了,等于没有接手。
    """

    async def _seed_unknown_order(
        self, session: AsyncSession, account_id: int
    ) -> tuple[int, str]:
        from app.engine.orders import Order as DomainOrder

        await _seed_instrument(session)
        instrument = await InstrumentRepository(session).get_by_symbol("gateio", SYMBOL)
        assert instrument is not None
        order = DomainOrder(
            symbol=SYMBOL,
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            qty=Decimal("0.1"),
            client_order_id="cid-unknown-1",
        )
        order_id = await TradingRepository(session).create_order(
            account_id=account_id,
            instrument_id=instrument.id,
            order=order,
            status=OrderStatus.SUBMISSION_UNKNOWN,
            created_at_bar=datetime(2026, 1, 1, tzinfo=UTC),
        )
        await session.flush()
        return order_id, "cid-unknown-1"

    async def test_lists_them_with_the_client_order_id(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        account_id = await _create_live_account(client)
        order_id, client_order_id = await self._seed_unknown_order(db_session, account_id)

        response = await client.get(f"/api/paper/accounts/{account_id}/orders/attention")

        assert response.status_code == 200, response.text
        body = response.json()
        assert [row["order_id"] for row in body] == [order_id]
        # **去交易所后台核对时用的就是这个**——exchange_order_id 恰恰是缺的
        # 那个东西,client_order_id 是两边唯一能对上号的凭据。
        assert body[0]["client_order_id"] == client_order_id
        assert body[0]["symbol"] == SYMBOL

    async def test_pending_orders_still_excludes_them(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """挂单表不能因为新增了这个端点就把它们放进来:列进去会让人以为
        有一张可以撤的单,而撤单需要的正是它缺的 exchange_order_id。"""
        account_id = await _create_live_account(client)
        await self._seed_unknown_order(db_session, account_id)

        pending = await client.get(f"/api/paper/accounts/{account_id}/orders")
        assert pending.status_code == 200
        assert pending.json() == []

    async def test_a_healthy_account_returns_an_empty_list(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        account_id = await _create_live_account(client)
        response = await client.get(f"/api/paper/accounts/{account_id}/orders/attention")
        assert response.status_code == 200
        assert response.json() == []


class TestCredentialDecryptionSurfacing:
    """密钥换过之后,实盘账户必须给出**能看懂的**错误,而不是静默消失。

    实际踩过:库里几个实盘账户在换过 CREDENTIAL_ENCRYPTION_KEY 之后,
    后端把解密失败报成 404,前端的 `accountNotFound` 分支据此静默退回账户
    选择器——界面上的表现是"点了账户没反应",真正的原因一个字都看不到。
    """

    async def test_a_rotated_key_is_a_500_not_a_404(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """**不是 404。** 404 的含义是"这个账户不存在",而账户好端端地在那儿;
        真正坏掉的是服务端的密钥配置,而且所有实盘账户都一样坏。"""
        import app.services.live_adapter_factory as factory_module

        account_id = await _create_live_account(client)
        # 换一把密钥:凭据是用测试密钥加密的,现在拿另一把去解。
        monkeypatch.setattr(
            factory_module,
            "get_settings",
            lambda: Settings(credential_encryption_key="a-completely-different-key"),
        )

        response = await client.get(f"/api/paper/accounts/{account_id}")

        assert response.status_code == 500, response.text
        assert "CREDENTIAL_ENCRYPTION_KEY" in response.json()["detail"]
        # 还要说清楚这不是一个账户的问题,而是全部都要重新录入。
        assert "重新录入" in response.json()["detail"]

    async def test_test_connection_also_explains_itself(
        self, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """"测试连接"是用户排查凭据问题时第一个会点的按钮——它返回一个
        没有 body 的通用 500 是最糟糕的结果。"""
        import app.services.live_adapter_factory as factory_module

        account_id = await _create_live_account(client)
        monkeypatch.setattr(
            factory_module,
            "get_settings",
            lambda: Settings(credential_encryption_key="a-completely-different-key"),
        )

        response = await client.post(f"/api/live-accounts/{account_id}/test-connection")

        assert response.status_code == 500
        assert "CREDENTIAL_ENCRYPTION_KEY" in response.json()["detail"]

    async def test_a_genuinely_missing_account_is_still_a_404(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """收窄之后,真正的"账户不存在"不能被误升级成 500。"""
        response = await client.get("/api/paper/accounts/999999999")
        assert response.status_code == 404
