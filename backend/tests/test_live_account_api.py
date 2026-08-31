"""实盘账户 REST API(实盘 Phase 1)。

**不打真实交易所**:`test-connection` 覆盖走替换 `live_adapter_factory.
_ADAPTER_BY_EXCHANGE` 的假适配器,不依赖真实网络或真实凭据——这一层只
验证"HTTP 请求→解密→构造适配器→调 fetch_balance→翻译结果"这条接线本身
是对的,不是 `GateioAdapter`/`BinanceAdapter` 自身的行为(那部分在
`test_authenticated_adapter.py` 已经覆盖)。真正对着 Gate.io/Binance 测试网
的端到端验证需要用户提供的真实测试网 Key,不在自动化测试范围内(见
计划文档「验证」章节)。
"""

from decimal import Decimal
from typing import Any

import ccxt
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

import app.api.live_accounts as live_accounts_module
import app.services.live_adapter_factory as live_adapter_factory_module
from app.api.live_accounts import _session
from app.api.paper import _session as _paper_session
from app.auth.credential_crypto import decrypt_secret
from app.config import Settings
from app.domain.enums import MarginMode, PositionMode
from app.exchanges.base import ExchangeBalance
from app.main import app
from app.repositories.trading import TradingRepository
from app.scripts.seed import seed_default_user

MAKER_FEE = Decimal("-0.0001")
TAKER_FEE = Decimal("0.00075")


@pytest.fixture
async def client(db_session: AsyncSession):
    async def override() -> AsyncSession:
        return db_session

    # **两个 `_session` 都要覆盖。** `app/api/live_accounts.py` 与
    # `app/api/paper.py` 各自定义了一个同名的依赖函数,它们是**不同的函数
    # 对象**,按其中一个覆盖不会命中另一个。本文件有测试会打 `/api/paper/...`
    # ——漏掉 paper 那个,那个请求就会绕过测试库、连到真实开发库上去。
    # 本地开发库恰好是迁移过的,所以一直是绿的;CI 上是一个全新的空库,
    # 立刻炸成 `relation "users" does not exist`。
    app.dependency_overrides[_session] = override
    app.dependency_overrides[_paper_session] = override
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    finally:
        app.dependency_overrides.pop(_session, None)
        app.dependency_overrides.pop(_paper_session, None)


def _valid_body(**overrides: object) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "gateio-live",
        "exchange": "gateio",
        "settle_currency": "USDT",
        "margin_mode": "cross",
        "position_mode": "one_way",
        "fee_config": {"maker_fee": "-0.0001", "taker_fee": "0.00075"},
        "api_key": "test-api-key",
        "api_secret": "test-api-secret",
        "is_testnet": True,
    }
    body.update(overrides)
    return body


class FakeAuthedAdapter:
    """`live_adapter_factory._ADAPTER_BY_EXCHANGE` 的替身——记录构造参数,
    `fetch_balance` 的行为由测试用例通过类属性注入。"""

    last_constructed: dict[str, Any] | None = None
    fetch_balance_result: ExchangeBalance | Exception | None = None
    closed = False

    @classmethod
    def authenticated(
        cls,
        *,
        api_key: str,
        api_secret: str,
        testnet: bool,
        passphrase: str | None = None,
    ) -> "FakeAuthedAdapter":
        cls.last_constructed = {"api_key": api_key, "api_secret": api_secret, "testnet": testnet}
        return cls()

    async def fetch_balance(self) -> ExchangeBalance:
        result = FakeAuthedAdapter.fetch_balance_result
        if isinstance(result, Exception):
            raise result
        assert result is not None
        return result

    async def close(self) -> None:
        FakeAuthedAdapter.closed = True


TEST_ENCRYPTION_SETTINGS = Settings(credential_encryption_key="api-test-key-not-the-placeholder")
"""开发环境默认的 `credential_encryption_key` 就是那个已知占位符(见
`app/config.py`),`encrypt_secret`/`decrypt_secret` 对它会硬拒绝——这正是
这条校验该做的事,但意味着测试必须显式换一把真实密钥,不能依赖
`get_settings()` 的默认值。"""


@pytest.fixture(autouse=True)
def _reset_fake_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeAuthedAdapter.last_constructed = None
    FakeAuthedAdapter.fetch_balance_result = None
    FakeAuthedAdapter.closed = False
    monkeypatch.setitem(live_adapter_factory_module._ADAPTER_BY_EXCHANGE, "gateio", FakeAuthedAdapter)
    # `get_settings()` 在建账户(加密)和构造适配器(解密)两处各自独立调用,
    # 两个模块都要打上同一把测试密钥,否则其中一处仍会撞到占位符校验。
    monkeypatch.setattr(live_accounts_module, "get_settings", lambda: TEST_ENCRYPTION_SETTINGS)
    monkeypatch.setattr(live_adapter_factory_module, "get_settings", lambda: TEST_ENCRYPTION_SETTINGS)


class TestCreateLiveAccount:
    async def test_creates_the_account_and_never_echoes_the_secret(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await seed_default_user(db_session)

        response = await client.post("/api/live-accounts", json=_valid_body())

        assert response.status_code == 201
        body = response.json()
        assert body["exchange"] == "gateio"
        assert body["is_testnet"] is True
        assert "api_key" not in body
        assert "api_secret" not in body
        assert "test-api-key" not in response.text
        assert "test-api-secret" not in response.text

    async def test_credentials_are_stored_encrypted_not_as_plaintext(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await seed_default_user(db_session)

        response = await client.post("/api/live-accounts", json=_valid_body())
        account_id = response.json()["id"]

        stored = await TradingRepository(db_session).get_credentials(account_id)
        assert stored is not None
        assert stored.api_key_encrypted != "test-api-key"
        assert decrypt_secret(stored.api_key_encrypted, TEST_ENCRYPTION_SETTINGS) == "test-api-key"

    async def test_unknown_exchange_is_rejected_by_schema_validation(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await seed_default_user(db_session)

        response = await client.post(
            "/api/live-accounts", json=_valid_body(exchange="kraken")
        )

        assert response.status_code == 422

    def test_schema_whitelist_matches_the_adapter_factory(self) -> None:
        """**两份名单必须一致。**

        `LiveExchangeName`(请求校验)与 `SUPPORTED_LIVE_EXCHANGES`(工厂能
        构造出适配器的交易所)分开维护,不一致的两种后果都很难查:schema
        宽了会建出一个到第一次下单才 KeyError 的账户;工厂宽了则是某家接
        好了却建不了账户。
        """
        from typing import get_args

        from app.schemas.live_account import LiveExchangeName
        from app.services.live_adapter_factory import SUPPORTED_LIVE_EXCHANGES

        assert set(get_args(LiveExchangeName)) == set(SUPPORTED_LIVE_EXCHANGES)

    async def test_each_supported_exchange_can_create_an_account(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """四家都要真的能建出账户——只在 schema 里加个名字、忘了在工厂里
        注册,是这类改动最容易漏的一半。"""
        await seed_default_user(db_session)
        from app.services.live_adapter_factory import SUPPORTED_LIVE_EXCHANGES

        for exchange in sorted(SUPPORTED_LIVE_EXCHANGES):
            response = await client.post(
                "/api/live-accounts",
                json=_valid_body(exchange=exchange, name=f"acct-{exchange}"),
            )
            assert response.status_code == 201, f"{exchange}: {response.text}"
            assert response.json()["exchange"] == exchange

    async def test_live_accounts_do_not_appear_in_the_paper_accounts_list(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """回归:`TradingRepository.list_accounts` 必须继续排除 LIVE 账户,
        否则模拟盘列表会给一个真实账户套上假的"零余额"模拟盘视图。

        不断言整个列表为空——测试库上的默认用户可能已经带有其它测试/
        手动验证遗留下的模拟盘账户,这里只关心"刚创建的这个实盘账户"
        有没有混进去。
        """
        await seed_default_user(db_session)
        created = await client.post("/api/live-accounts", json=_valid_body())
        live_account_id = created.json()["id"]

        response = await client.get("/api/paper/accounts")

        assert response.status_code == 200
        assert live_account_id not in {a["id"] for a in response.json()}

    async def test_created_live_account_appears_in_its_own_list_endpoint(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await seed_default_user(db_session)
        created = await client.post("/api/live-accounts", json=_valid_body())

        response = await client.get("/api/live-accounts")

        assert response.status_code == 200
        [account] = response.json()
        assert account["id"] == created.json()["id"]


class TestTestConnection:
    async def test_success_decrypts_credentials_and_returns_the_real_balance(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await seed_default_user(db_session)
        created = await client.post("/api/live-accounts", json=_valid_body())
        account_id = created.json()["id"]
        FakeAuthedAdapter.fetch_balance_result = ExchangeBalance(
            currency="USDT", total=Decimal(1000), free=Decimal(900), used=Decimal(100)
        )

        response = await client.post(f"/api/live-accounts/{account_id}/test-connection")

        assert response.status_code == 200
        body = response.json()
        assert body == {"ok": True, "currency": "USDT", "total": "1000", "free": "900", "used": "100"}
        assert FakeAuthedAdapter.last_constructed == {
            "api_key": "test-api-key",
            "api_secret": "test-api-secret",
            "testnet": True,
        }
        assert FakeAuthedAdapter.closed is True

    async def test_success_stamps_last_verified_at(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """实盘 Phase 4——`app/worker.py::_run_auto_trading` 的实盘账户 tick
        前置检查靠这个时间戳判断连接是否健康,成功的连接测试必须把它
        盖上,不能只是把结果吐给用户看一眼就丢掉。"""
        await seed_default_user(db_session)
        created = await client.post("/api/live-accounts", json=_valid_body())
        account_id = created.json()["id"]
        FakeAuthedAdapter.fetch_balance_result = ExchangeBalance(
            currency="USDT", total=Decimal(1000), free=Decimal(900), used=Decimal(100)
        )

        response = await client.post(f"/api/live-accounts/{account_id}/test-connection")

        assert response.status_code == 200
        credentials = await TradingRepository(db_session).get_credentials(account_id)
        assert credentials is not None
        assert credentials.last_verified_at is not None

    async def test_bad_credentials_is_a_422_not_a_500(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await seed_default_user(db_session)
        created = await client.post("/api/live-accounts", json=_valid_body())
        account_id = created.json()["id"]
        FakeAuthedAdapter.fetch_balance_result = ccxt.AuthenticationError("invalid api key")

        response = await client.post(f"/api/live-accounts/{account_id}/test-connection")

        assert response.status_code == 422
        assert FakeAuthedAdapter.closed is True
        credentials = await TradingRepository(db_session).get_credentials(account_id)
        assert credentials is not None
        assert credentials.last_verified_at is None, "失败的连接测试不该把凭据标记为健康"

    async def test_network_error_is_a_502_not_a_500(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await seed_default_user(db_session)
        created = await client.post("/api/live-accounts", json=_valid_body())
        account_id = created.json()["id"]
        FakeAuthedAdapter.fetch_balance_result = ccxt.NetworkError("timed out")

        response = await client.post(f"/api/live-accounts/{account_id}/test-connection")

        assert response.status_code == 502
        assert FakeAuthedAdapter.closed is True

    async def test_unknown_account_is_404(self, client: AsyncClient, db_session: AsyncSession) -> None:
        await seed_default_user(db_session)

        response = await client.post("/api/live-accounts/999999/test-connection")

        assert response.status_code == 404

    async def test_paper_account_is_rejected_with_422(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        user = await seed_default_user(db_session)
        paper = await TradingRepository(db_session).create_account(
            user_id=user.id, name="paper", settle_currency="USDT",
            wallet_balance=Decimal(1000), margin_mode=MarginMode.CROSS,
            position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
        )
        await db_session.commit()

        response = await client.post(f"/api/live-accounts/{paper.id}/test-connection")

        assert response.status_code == 422


class TestReportedLiquidationFeeRateMatchesWhatTheEngineUses:
    """**同一个数不能在同一个界面上有两种值。**

    实盘账户的预留费率按交易所推导(`services/liquidation_fee.py`),而列里
    存的仍然是 0。如果响应照实回 0,一个叫 `liquidation_fee_rate` 的字段就
    和系统真正在用的费率对不上——而强平价正是按后者算的。

    这个项目在这上面栽过一次:盈亏归因面板的表头写"正=成本"却显示负数,
    同一笔手续费在同一屏上出现两种符号。
    """

    async def test_a_gateio_account_reports_the_derived_rate_not_the_stored_zero(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await seed_default_user(db_session)
        created = await client.post("/api/live-accounts", json=_valid_body())
        assert created.status_code == 201
        # 建账户时没传 liquidation_fee_rate,列里存的是 0。
        assert Decimal(created.json()["liquidation_fee_rate"]) == Decimal("0.00075")

        listed = await client.get("/api/live-accounts")
        assert listed.status_code == 200
        row = next(a for a in listed.json() if a["id"] == created.json()["id"])
        assert Decimal(row["liquidation_fee_rate"]) == Decimal("0.00075")

    async def test_an_exchange_without_a_checked_formula_still_reports_zero(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        # binance 官方 FAQ 的强平价公式里没有这一项——这里必须还是 0,
        # 否则就是把一条没查证过的口径套到了别人家头上。
        await seed_default_user(db_session)
        created = await client.post(
            "/api/live-accounts", json=_valid_body(exchange="binance")
        )
        assert created.status_code == 201
        assert Decimal(created.json()["liquidation_fee_rate"]) == 0
