"""ML 模型训练任务 API(Phase A)。

**HTTP 层只验证提交/校验/查询**——不在这层跑真实训练,那是 arq worker
(`train_model`)的职责。与 `test_backtest_api.py` 同一个分层:这里没有
一个真的在跑的 worker,校验失败必须在提交阶段(422)拦下,不能排进
队列才发现。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.ml_models import _session
from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.domain.instruments import Instrument
from app.main import app
from app.repositories.instrument import InstrumentRepository
from app.repositories.universe import UniverseRepository
from app.scripts.seed import seed_default_user

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"


def make_instrument(symbol: str = BTC) -> Instrument:
    base = symbol.split("/")[0]
    return Instrument(
        id=0, exchange="gateio", symbol=symbol, raw_symbol=f"{base}_USDT",
        contract_type=ContractType.LINEAR_PERP, base=base, quote="USDT", settle="USDT",
        tick_size=Decimal("0.1"), qty_step=Decimal("0.0001"), min_qty=Decimal("0.0001"),
        min_notional=Decimal(0), contract_size=Decimal("0.0001"), max_leverage=100,
        margin_model=MarginModel.RISK_LIMIT, margin_tiers=[], funding_interval_hours=8,
        status=InstrumentStatus.TRADING, listed_at=T0 - 365 * HOUR * 24, delisted_at=None,
    )


async def _seed_universe(session: AsyncSession) -> int:
    user = await seed_default_user(session)
    ids = await InstrumentRepository(session).upsert_many([make_instrument()])
    universe = await UniverseRepository(session, user.id).get_or_create_adhoc([ids[BTC]], T0)
    await session.commit()
    return universe.id


@pytest.fixture(autouse=True)
async def _reset_arq_pool():
    """`get_arq_pool()` 的连接池单例绑定在第一次调用它的事件循环上——
    与 `test_backtest_api.py` 记录过的同一个坑,同一个修法。"""
    import app.queue as queue_module

    queue_module._pool = None
    yield
    if queue_module._pool is not None:
        await queue_module._pool.aclose()
        queue_module._pool = None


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


def _valid_body(universe_id: int, **overrides: object) -> dict:
    body = {
        "name": "test-model",
        "algorithm": "ridge",
        "feature_factor_names": ["momentum_7", "rsi_14"],
        "target_horizon": 1,
        "universe_id": universe_id,
        "interval": "1h",
        "train_start": T0.isoformat(),
        "train_end": (T0 + 60 * HOUR).isoformat(),
        "val_start": (T0 + 60 * HOUR).isoformat(),
        "val_end": (T0 + 90 * HOUR).isoformat(),
        "sample_interval_hours": 4,
        "hyperparams": {"alpha": 1.0},
    }
    body.update(overrides)
    return body


class TestCreateMLModelValidation:
    async def test_unknown_universe_is_rejected(self, client: AsyncClient) -> None:
        response = await client.post("/api/ml-models", json=_valid_body(999_999))
        assert response.status_code == 404

    async def test_val_start_before_train_end_is_rejected(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        universe_id = await _seed_universe(db_session)
        response = await client.post(
            "/api/ml-models",
            json=_valid_body(
                universe_id,
                train_end=(T0 + 60 * HOUR).isoformat(),
                val_start=(T0 + 50 * HOUR).isoformat(),
            ),
        )
        assert response.status_code == 422

    async def test_empty_feature_factor_names_is_rejected(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        universe_id = await _seed_universe(db_session)
        response = await client.post(
            "/api/ml-models", json=_valid_body(universe_id, feature_factor_names=[])
        )
        assert response.status_code == 422

    async def test_unknown_interval_is_rejected(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        universe_id = await _seed_universe(db_session)
        response = await client.post(
            "/api/ml-models", json=_valid_body(universe_id, interval="3h")
        )
        assert response.status_code == 422

    async def test_non_positive_horizon_is_rejected(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        universe_id = await _seed_universe(db_session)
        response = await client.post(
            "/api/ml-models", json=_valid_body(universe_id, target_horizon=0)
        )
        assert response.status_code == 422


class TestCreateMLModelHappyPath:
    async def test_submission_returns_immediately_as_pending(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        universe_id = await _seed_universe(db_session)
        response = await client.post("/api/ml-models", json=_valid_body(universe_id))
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["status"] == "pending"
        assert body["progress_pct"] == 0
        assert body["algorithm"] == "ridge"


class TestGetAndListMLModels:
    async def test_get_returns_full_detail_including_windows(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        universe_id = await _seed_universe(db_session)
        created = await client.post("/api/ml-models", json=_valid_body(universe_id))
        model_id = created.json()["id"]

        response = await client.get(f"/api/ml-models/{model_id}")
        assert response.status_code == 200
        body = response.json()
        assert body["feature_factor_names"] == ["momentum_7", "rsi_14"]
        assert body["hyperparams"] == {"alpha": 1.0}
        assert body["result"] is None, "还没训练完,不该有结果"

    async def test_a_typo_in_a_hyperparam_is_rejected_at_submit(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """**这件事在提交那一刻就已经确定会失败了。** 此前要等 worker 跑到
        构造模型那一步才抛 TypeError,把一整条 Python traceback 存进
        `ml_model_runs.error`——用户提交、等待、回来看到失败、点开一堆堆栈。"""
        universe_id = await _seed_universe(db_session)

        response = await client.post(
            "/api/ml-models", json=_valid_body(universe_id, hyperparams={"alpah": 1.0})
        )
        assert response.status_code == 422
        assert "alpha" in response.json()["detail"]

    async def test_a_hyperparam_from_the_other_algorithm_is_rejected(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """`learning_rate` 是合法的 sklearn 参数,但不是 Ridge 的。"""
        universe_id = await _seed_universe(db_session)

        response = await client.post(
            "/api/ml-models",
            json=_valid_body(universe_id, algorithm="ridge", hyperparams={"learning_rate": 0.1}),
        )
        assert response.status_code == 422

    async def test_get_unknown_model_is_404(self, client: AsyncClient) -> None:
        response = await client.get("/api/ml-models/999999")
        assert response.status_code == 404

    async def test_list_returns_all_created_models(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """不断言"最新的排最前"的具体顺序——`MLModelRunRepository.list_runs`
        按 `created_at.desc()` 排序,而 `db_session` 测试夹具下整个测试跑在
        一个事务里,Postgres 的 `now()`(建行用的 `server_default`)在同一
        事务内是冻结的,两次连续创建会拿到完全相同的时间戳,顺序因此不
        确定——这是测试基础设施的产物,不是 `list_runs` 排序逻辑本身的
        bug(`BacktestRunRepository.list_runs` 用的是同一个模式,同样没有
        针对这一点专门测过)。这里只验证列表把两个都返回了。
        """
        universe_id = await _seed_universe(db_session)
        first = await client.post("/api/ml-models", json=_valid_body(universe_id, name="first"))
        second = await client.post("/api/ml-models", json=_valid_body(universe_id, name="second"))

        response = await client.get("/api/ml-models")
        assert response.status_code == 200
        ids = {m["id"] for m in response.json()}
        assert ids == {first.json()["id"], second.json()["id"]}
