"""鉴权层(Task 32)。

`TestCrossUserIsolation` 是这个文件存在的核心理由——鉴权本身(token 签发/
校验)只是前提,真正要证明的是"用户 A 拿着自己的合法 token 摸不到用户 B
的数据"。这条测试直接暴露了实现过程中发现的一个真实越权口子:
`TradingRepository`(模拟盘账户仓储,Task 23)从来不是 `ScopedRepository`,
`GET /api/paper/accounts/{account_id}` 等一系列端点只按主键查账户,压根
不检查 `account.user_id` 是否等于当前用户——多用户模式接入前,任何人知道
或猜到 account_id 就能查看甚至下单。修复见 `app/api/paper.py` 的
`authorize_account`,这里的测试钉死"修复后确实挡住了"。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import jwt
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import _session as auth_session
from app.api.auto_trade import _session as auto_trade_session
from app.api.paper import _session as paper_session
from app.api.universes import _session as universes_session
from app.auth.security import (
    ExpiredTokenError,
    InvalidTokenError,
    create_access_token,
    decode_access_token,
    hash_password,
    verify_password,
)
from app.config import Settings, get_settings
from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.domain.instruments import Instrument
from app.main import app
from app.models.ml import MLAlgorithm
from app.redis_client import get_redis
from app.repositories.instrument import InstrumentRepository
from app.repositories.ml_model import MLModelRunRepository
from app.repositories.universe import UniverseRepository

TEST_SECRET = "test-secret-at-least-32-bytes-long-for-hs256"
SINGLE_MODE = Settings(auth_mode="single", jwt_secret=TEST_SECRET)
MULTI_MODE = Settings(auth_mode="multi", jwt_secret=TEST_SECRET)

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"
EXCHANGE = "gateio"


def _make_instrument(symbol: str = BTC) -> Instrument:
    base = symbol.split("/")[0]
    return Instrument(
        id=0, exchange=EXCHANGE, symbol=symbol, raw_symbol=f"{base}_USDT",
        contract_type=ContractType.LINEAR_PERP, base=base, quote="USDT", settle="USDT",
        tick_size=Decimal("0.1"), qty_step=Decimal("0.001"), min_qty=Decimal("0.001"),
        min_notional=Decimal(0), contract_size=Decimal(1), max_leverage=100,
        margin_model=MarginModel.RISK_LIMIT, margin_tiers=[], funding_interval_hours=8,
        status=InstrumentStatus.TRADING, listed_at=T0 - 365 * HOUR * 24, delisted_at=None,
    )


class TestPasswordHashing:
    def test_round_trips(self) -> None:
        hashed = hash_password("correct horse battery staple")
        assert verify_password("correct horse battery staple", hashed)

    def test_rejects_wrong_password(self) -> None:
        hashed = hash_password("correct horse battery staple")
        assert not verify_password("wrong password", hashed)

    def test_truncates_rather_than_crashing_on_passwords_over_72_bytes(self) -> None:
        # bcrypt 本身对超过 72 字节的输入直接抛异常——这里断言的是我们的
        # 包装函数把它截断处理掉了,不是让一个正常的长密码触发 500。
        long_password = "x" * 200
        hashed = hash_password(long_password)
        assert verify_password(long_password, hashed)
        assert verify_password("x" * 72, hashed)  # 截断到 72 字节后应该等价

    def test_verify_returns_false_not_an_exception_for_a_malformed_hash(self) -> None:
        # seed 脚本给默认用户写的哨兵值——不是合法的 bcrypt 哈希格式。
        assert not verify_password("anything", "unset")


class TestTokenLifecycle:
    def test_round_trips_the_user_id(self) -> None:
        token = create_access_token(42, MULTI_MODE)
        assert decode_access_token(token, MULTI_MODE) == 42

    def test_expired_token_raises_expired_not_generic_invalid(self) -> None:
        already_expired = Settings(
            auth_mode="multi", jwt_secret=TEST_SECRET, jwt_expiry_minutes=-1
        )
        token = create_access_token(1, already_expired)
        with pytest.raises(ExpiredTokenError):
            decode_access_token(token, MULTI_MODE)

    def test_garbage_token_raises_invalid(self) -> None:
        with pytest.raises(InvalidTokenError):
            decode_access_token("not-a-jwt-at-all", MULTI_MODE)

    def test_token_signed_with_a_different_secret_is_rejected(self) -> None:
        other_secret = Settings(
            auth_mode="multi", jwt_secret="a-completely-different-secret-also-32-bytes-plus"
        )
        token = create_access_token(1, other_secret)
        with pytest.raises(InvalidTokenError):
            decode_access_token(token, MULTI_MODE)

    def test_token_with_no_sub_claim_is_rejected(self) -> None:
        # 直接拿 PyJWT 手搓一个缺 sub 字段的 token——不是通过
        # `create_access_token` 正常产出的,专门构造"格式对但内容不完整"
        # 这种边界情况。
        bogus = jwt.encode(
            {"iat": datetime.now(UTC), "exp": datetime.now(UTC) + timedelta(hours=1)},
            MULTI_MODE.jwt_secret,
            algorithm=MULTI_MODE.jwt_algorithm,
        )
        with pytest.raises(InvalidTokenError):
            decode_access_token(bogus, MULTI_MODE)


@pytest.fixture
async def _test_redis():
    """独立于 `app.redis_client.get_redis()`(那是个 `@lru_cache` 单例,
    绑定在第一次调用时所在的事件循环上)——pytest-asyncio 每个测试函数
    起一个新事件循环,复用缓存的客户端会在下一个用到 Redis 的用例里炸出
    `RuntimeError: Event loop is closed`(`app/worker.py` 的
    `_sweep_funding`/`_sweep_liquidations` 文档字符串记录过同一个坑)。
    这里每个测试函数建一个当前循环下的新连接,通过依赖覆盖注入给限流
    逻辑,用完即关。
    """
    import redis.asyncio as aioredis

    client: aioredis.Redis = aioredis.from_url(  # type: ignore[no-untyped-call]
        get_settings().redis_url, decode_responses=True
    )
    try:
        yield client
    finally:
        async for key in client.scan_iter(match="ratelimit:auth:*"):
            await client.delete(key)
        await client.aclose()


@pytest.fixture
async def client(db_session: AsyncSession, _test_redis: Any):
    async def override_session() -> AsyncSession:
        return db_session

    app.dependency_overrides[auth_session] = override_session
    app.dependency_overrides[paper_session] = override_session
    app.dependency_overrides[universes_session] = override_session
    app.dependency_overrides[auto_trade_session] = override_session
    app.dependency_overrides[get_redis] = lambda: _test_redis
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    finally:
        app.dependency_overrides.pop(auth_session, None)
        app.dependency_overrides.pop(paper_session, None)
        app.dependency_overrides.pop(universes_session, None)
        app.dependency_overrides.pop(auto_trade_session, None)
        app.dependency_overrides.pop(get_settings, None)
        app.dependency_overrides.pop(get_redis, None)


def _use_settings(settings: Settings) -> None:
    app.dependency_overrides[get_settings] = lambda: settings


def _account_payload(name: str) -> dict:
    return {
        "name": name,
        "wallet_balance": "100000",
        "fee_config": {"maker_fee": "-0.0001", "taker_fee": "0.00075", "liquidation_fee_rate": "0"},
    }


async def _register(client: AsyncClient, email: str, password: str = "correct-horse-1") -> str:
    response = await client.post("/api/auth/register", json={"email": email, "password": password})
    assert response.status_code == 201, response.text
    token: str = response.json()["access_token"]
    return token


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


class TestAuthModeEndpoint:
    async def test_reports_the_configured_mode(self, client: AsyncClient) -> None:
        _use_settings(SINGLE_MODE)
        response = await client.get("/api/auth/mode")
        assert response.json() == {"mode": "single"}

        _use_settings(MULTI_MODE)
        response = await client.get("/api/auth/mode")
        assert response.json() == {"mode": "multi"}


class TestRegisterAndLogin:
    async def test_register_then_login_round_trips(self, client: AsyncClient) -> None:
        _use_settings(MULTI_MODE)
        token = await _register(client, "alice@example.com", "correct-horse-1")

        me = await client.get("/api/auth/me", headers=_auth(token))
        assert me.status_code == 200
        assert me.json()["email"] == "alice@example.com"

        login = await client.post(
            "/api/auth/login", json={"email": "alice@example.com", "password": "correct-horse-1"}
        )
        assert login.status_code == 200
        assert "access_token" in login.json()

    async def test_duplicate_email_is_409(self, client: AsyncClient) -> None:
        _use_settings(MULTI_MODE)
        await _register(client, "bob@example.com")
        response = await client.post(
            "/api/auth/register", json={"email": "bob@example.com", "password": "another-password"}
        )
        assert response.status_code == 409

    async def test_wrong_password_is_401(self, client: AsyncClient) -> None:
        _use_settings(MULTI_MODE)
        await _register(client, "carol@example.com", "the-real-password")
        response = await client.post(
            "/api/auth/login", json={"email": "carol@example.com", "password": "not-it"}
        )
        assert response.status_code == 401

    async def test_unknown_email_is_401_not_404(self, client: AsyncClient) -> None:
        # 不存在的邮箱和密码错误返回同一种失败——不能让攻击者靠状态码
        # 区分"这个邮箱没注册"和"邮箱对但密码错"。
        _use_settings(MULTI_MODE)
        response = await client.post(
            "/api/auth/login", json={"email": "nobody@example.com", "password": "whatever123"}
        )
        assert response.status_code == 401

    async def test_password_under_8_chars_is_rejected_by_schema_validation(
        self, client: AsyncClient
    ) -> None:
        _use_settings(MULTI_MODE)
        response = await client.post(
            "/api/auth/register", json={"email": "dave@example.com", "password": "short"}
        )
        assert response.status_code == 422

    async def test_unknown_email_still_runs_a_real_bcrypt_comparison(
        self, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """代码审查发现:邮箱不存在时如果靠 `and` 短路跳过 `verify_password`,

        响应会明显更快——bcrypt 比对本身要几十上百毫秒,跳过它的耗时差
        足以被计时攻击利用来枚举已注册邮箱。这里不测真实耗时(不稳定,
        容易在慢速 CI 上误报),而是直接钉死"确实调用了 `verify_password`,
        且传的是陪跑哈希"这个更精确的不变量——耗时是否真的一致，是
        `verify_password`/`bcrypt.checkpw` 自身实现的责任，不是这一层要
        管的事。
        """
        import app.api.auth as auth_module

        calls: list[tuple[str, str]] = []
        real_verify = auth_module.verify_password

        def spy(password: str, password_hash: str) -> bool:
            calls.append((password, password_hash))
            return real_verify(password, password_hash)

        monkeypatch.setattr(auth_module, "verify_password", spy)

        _use_settings(MULTI_MODE)
        response = await client.post(
            "/api/auth/login", json={"email": "nobody-real@example.com", "password": "whatever123"}
        )
        assert response.status_code == 401
        assert len(calls) == 1
        assert calls[0] == ("whatever123", auth_module._DUMMY_PASSWORD_HASH)


class TestAuthRateLimiting:
    """代码审查发现:`/api/auth/login`/`register` 原来完全没有限流,配合

    bcrypt 比对本身的耗时,给了脚本化撞库/密码喷洒可乘之机。这里直接打满
    限额,断言第 N+1 次请求被 429 挡下,而不是只测"限流函数存在"。
    """

    async def test_login_is_rate_limited_after_max_attempts(self, client: AsyncClient) -> None:
        from app.api.auth import LOGIN_RATE_LIMIT

        _use_settings(MULTI_MODE)
        max_attempts, _ = LOGIN_RATE_LIMIT
        payload = {"email": "nobody@example.com", "password": "whatever123"}

        for _ in range(max_attempts):
            response = await client.post("/api/auth/login", json=payload)
            assert response.status_code == 401  # 额度内,按正常"密码不对"处理

        blocked = await client.post("/api/auth/login", json=payload)
        assert blocked.status_code == 429

    async def test_register_is_rate_limited_after_max_attempts(self, client: AsyncClient) -> None:
        from app.api.auth import REGISTER_RATE_LIMIT

        _use_settings(MULTI_MODE)
        max_attempts, _ = REGISTER_RATE_LIMIT

        for i in range(max_attempts):
            response = await client.post(
                "/api/auth/register",
                json={"email": f"ratelimit-{i}@example.com", "password": "correct-horse-1"},
            )
            assert response.status_code == 201

        blocked = await client.post(
            "/api/auth/register",
            json={"email": "ratelimit-overflow@example.com", "password": "correct-horse-1"},
        )
        assert blocked.status_code == 429

    async def test_different_ips_get_independent_rate_limit_buckets(
        self, client: AsyncClient
    ) -> None:
        """限流按 IP 分桶——一个客户端被限流不该连累另一个。用
        `X-Forwarded-For`... 不对,当前实现直接读 `request.client.host`
        不信任转发头(刻意的,见 `app/api/auth.py::_client_ip` 的实现,
        信任 `X-Forwarded-For` 需要先确定反向代理链路可信,这个项目目前
        没有这个前提)。这里改为直接操纵限流桶验证隔离性,而不是假装能
        从测试客户端伪造出两个不同源 IP。
        """
        from app.api.auth import LOGIN_RATE_LIMIT
        from app.auth.rate_limit import enforce_rate_limit

        _test_redis = app.dependency_overrides[get_redis]()
        max_attempts, window = LOGIN_RATE_LIMIT
        for _ in range(max_attempts):
            await enforce_rate_limit(
                _test_redis, "auth:login:1.2.3.4", max_attempts=max_attempts, window_seconds=window
            )

        # 另一个"IP"的桶应当完全不受影响。
        await enforce_rate_limit(
            _test_redis, "auth:login:5.6.7.8", max_attempts=max_attempts, window_seconds=window
        )


class TestJwtSecretStartupGuard:
    """代码审查发现:`JWT_SECRET` 的占位符默认值写在这个仓库自己的

    `.env.example`/`docker-compose.yml` 里,任何人都看得到——如果
    `AUTH_MODE=multi` 却忘了改,之前没有任何机制会在启动时报错,后果是
    用一个公开的密钥签发 token,等价于鉴权形同虚设。
    """

    def test_multi_mode_with_the_config_default_placeholder_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="JWT_SECRET"):
            Settings(auth_mode="multi", jwt_secret="dev-insecure-secret-change-me-in-production")

    def test_multi_mode_with_the_env_example_placeholder_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="JWT_SECRET"):
            Settings(auth_mode="multi", jwt_secret="change-me-before-enabling-multi-user-mode")

    def test_single_mode_with_a_placeholder_is_allowed(self) -> None:
        # 单用户模式下 jwt_secret 本来就不生效,不该因为一个用不到的值
        # 挡住启动。
        Settings(auth_mode="single", jwt_secret="dev-insecure-secret-change-me-in-production")

    def test_multi_mode_with_a_real_secret_is_allowed(self) -> None:
        Settings(auth_mode="multi", jwt_secret=TEST_SECRET)


class TestSingleModeBypassesAuth:
    async def test_protected_endpoint_works_with_no_authorization_header_at_all(
        self, client: AsyncClient
    ) -> None:
        _use_settings(SINGLE_MODE)
        response = await client.get("/api/paper/accounts")
        assert response.status_code == 200


class TestMultiModeRequiresToken:
    async def test_missing_token_is_401(self, client: AsyncClient) -> None:
        _use_settings(MULTI_MODE)
        response = await client.get("/api/paper/accounts")
        assert response.status_code == 401

    async def test_malformed_authorization_header_is_401(self, client: AsyncClient) -> None:
        _use_settings(MULTI_MODE)
        response = await client.get(
            "/api/paper/accounts", headers={"Authorization": "NotBearer something"}
        )
        assert response.status_code == 401

    async def test_garbage_token_is_401(self, client: AsyncClient) -> None:
        _use_settings(MULTI_MODE)
        response = await client.get("/api/paper/accounts", headers=_auth("complete-nonsense"))
        assert response.status_code == 401

    async def test_expired_token_is_401(self, client: AsyncClient) -> None:
        _use_settings(MULTI_MODE)
        already_expired = Settings(
            auth_mode="multi", jwt_secret=MULTI_MODE.jwt_secret, jwt_expiry_minutes=-1
        )
        token = create_access_token(1, already_expired)
        response = await client.get("/api/paper/accounts", headers=_auth(token))
        assert response.status_code == 401

    async def test_valid_token_succeeds(self, client: AsyncClient) -> None:
        _use_settings(MULTI_MODE)
        token = await _register(client, "erin@example.com")
        response = await client.get("/api/paper/accounts", headers=_auth(token))
        assert response.status_code == 200


class TestCrossUserIsolation:
    """跨用户数据隔离——不是靠读代码相信 `ScopedRepository`/`_authorize_
    account` 生效了,是真的注册两个用户、真的建资源、真的用对方的 token
    去越权访问,断言拿到的是 404 而不是别人的数据。
    """

    async def test_user_cannot_view_another_users_paper_account(self, client: AsyncClient) -> None:
        _use_settings(MULTI_MODE)
        token_a = await _register(client, "alice-paper@example.com")
        token_b = await _register(client, "bob-paper@example.com")

        create = await client.post(
            "/api/paper/accounts", json=_account_payload("alice-account"), headers=_auth(token_a)
        )
        assert create.status_code == 201, create.text
        account_id = create.json()["id"]

        # 主人自己能看到。
        own = await client.get(f"/api/paper/accounts/{account_id}", headers=_auth(token_a))
        assert own.status_code == 200

        # 另一个用户拿着自己合法的 token 去摸——必须是 404,不是 200 也不是 403
        # (403 会泄露"这个 id 存在,只是不归你"这条信息)。
        other = await client.get(f"/api/paper/accounts/{account_id}", headers=_auth(token_b))
        assert other.status_code == 404

    async def test_user_cannot_place_orders_on_another_users_account(self, client: AsyncClient) -> None:
        _use_settings(MULTI_MODE)
        token_a = await _register(client, "alice-orders@example.com")
        token_b = await _register(client, "bob-orders@example.com")

        create = await client.post(
            "/api/paper/accounts", json=_account_payload("alice-account-2"), headers=_auth(token_a)
        )
        account_id = create.json()["id"]

        response = await client.post(
            f"/api/paper/accounts/{account_id}/orders/preview",
            json={
                "exchange": "gateio", "symbol": "BTC/USDT:USDT", "side": "buy",
                "order_type": "market", "qty": "0.001",
            },
            headers=_auth(token_b),
        )
        assert response.status_code == 404

    async def test_list_accounts_never_shows_another_users_accounts(self, client: AsyncClient) -> None:
        _use_settings(MULTI_MODE)
        token_a = await _register(client, "alice-list@example.com")
        token_b = await _register(client, "bob-list@example.com")

        await client.post(
            "/api/paper/accounts", json=_account_payload("alice-only"), headers=_auth(token_a)
        )

        listed = await client.get("/api/paper/accounts", headers=_auth(token_b))
        assert listed.status_code == 200
        assert listed.json() == []

    async def test_user_cannot_view_another_users_universe(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await InstrumentRepository(db_session).upsert_many([_make_instrument()])
        await db_session.commit()

        _use_settings(MULTI_MODE)
        token_a = await _register(client, "alice-universe@example.com")
        token_b = await _register(client, "bob-universe@example.com")

        create = await client.post(
            "/api/universes",
            json={
                "name": "alice-universe", "description": None,
                "members": [{"exchange": EXCHANGE, "symbol": BTC}],
            },
            headers=_auth(token_a),
        )
        assert create.status_code == 201, create.text
        universe_id = create.json()["id"]

        other = await client.get(f"/api/universes/{universe_id}", headers=_auth(token_b))
        assert other.status_code == 404

        listed = await client.get("/api/universes", headers=_auth(token_b))
        assert listed.json() == []

    async def test_user_cannot_touch_another_users_auto_trade_config(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """Phase D 新端点(`app/api/auto_trade.py`)复用的是同一个
        `authorize_account`,但复用不等于自动生效——这里真的用第二个用户
        的合法 token 去摸,不是读代码相信接线是对的。GET/PUT/DELETE/
        重置熔断四个端点全部覆盖,不只测一个代表。
        """
        _use_settings(MULTI_MODE)
        token_a = await _register(client, "alice-auto-trade@example.com")
        token_b = await _register(client, "bob-auto-trade@example.com")

        me_a = await client.get("/api/auth/me", headers=_auth(token_a))
        alice_id = me_a.json()["id"]

        create_account = await client.post(
            "/api/paper/accounts", json=_account_payload("alice-auto-trade-account"), headers=_auth(token_a)
        )
        account_id = create_account.json()["id"]

        universe = await UniverseRepository(db_session, alice_id).get_or_create_adhoc([], T0)
        run = await MLModelRunRepository(db_session, alice_id).create_run(
            name="alice-model", algorithm=MLAlgorithm.RIDGE, feature_factor_names=["momentum_7"],
            target_horizon=1, universe_id=universe.id, interval="1h",
            train_start=T0, train_end=T0 + timedelta(hours=10), val_start=T0 + timedelta(hours=10),
            val_end=T0 + timedelta(hours=20), sample_interval_hours=4, hyperparams={},
        )
        await MLModelRunRepository(db_session, alice_id).mark_completed(
            run.id, artifact_path="/dev/null", finished_at=datetime.now(UTC)
        )
        await db_session.commit()

        body = {
            "model_id": run.id, "universe_id": universe.id, "enabled": True,
            "top_n": 3, "allow_short": False, "leverage_cap": "1", "interval": "1h",
            "min_rebalance_interval_minutes": 60, "margin_buffer": "0.10", "min_weight_change": "0.005",
        }
        created = await client.put(
            f"/api/paper/accounts/{account_id}/auto-trade", json=body, headers=_auth(token_a)
        )
        assert created.status_code == 200, created.text

        # 主人自己能读写。
        own = await client.get(f"/api/paper/accounts/{account_id}/auto-trade", headers=_auth(token_a))
        assert own.status_code == 200

        # 另一个用户拿自己合法的 token 摸——四个端点全部必须是 404。
        assert (await client.get(
            f"/api/paper/accounts/{account_id}/auto-trade", headers=_auth(token_b)
        )).status_code == 404
        assert (await client.put(
            f"/api/paper/accounts/{account_id}/auto-trade", json=body, headers=_auth(token_b)
        )).status_code == 404
        assert (await client.post(
            f"/api/paper/accounts/{account_id}/auto-trade/reset-kill-switch", headers=_auth(token_b)
        )).status_code == 404
        assert (await client.delete(
            f"/api/paper/accounts/{account_id}/auto-trade", headers=_auth(token_b)
        )).status_code == 404

        # 越权尝试之后,主人的配置原封不动还在。
        still_there = await client.get(f"/api/paper/accounts/{account_id}/auto-trade", headers=_auth(token_a))
        assert still_there.status_code == 200
