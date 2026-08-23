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


class TestMLSweeps:
    """超参网格搜索。与回测参数扫描同一形状:网格点是普通的 `ml_models` 行,
    父记录只回答"这批训练属于同一次搜索、被扫的是哪几个超参"。
    """

    @staticmethod
    def _body(universe_id: int, **overrides: object) -> dict:
        return {
            **_valid_body(universe_id),
            "name": "alpha-search",
            "grid": {"alpha": [0.1, 1.0, 10.0]},
            **overrides,
        }

    async def test_expands_the_grid_into_one_run_per_point(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        universe_id = await _seed_universe(db_session)

        response = await client.post("/api/ml-sweeps", json=self._body(universe_id))
        assert response.status_code == 201
        body = response.json()
        assert body["total_points"] == 3
        assert body["completed_points"] == 0

        detail = await client.get(f"/api/ml-sweeps/{body['id']}")
        points = detail.json()["points"]
        assert [p["hyperparams"] for p in points] == [
            {"alpha": 0.1},
            {"alpha": 1.0},
            {"alpha": 10.0},
        ]

    async def test_only_the_swept_keys_come_back_per_point(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """固定超参每一格都一样,列出来是噪声。"""
        universe_id = await _seed_universe(db_session)
        created = await client.post(
            "/api/ml-sweeps",
            json=self._body(
                universe_id, hyperparams={"fit_intercept": False}, grid={"alpha": [0.1, 1.0]}
            ),
        )

        detail = await client.get(f"/api/ml-sweeps/{created.json()['id']}")
        for point in detail.json()["points"]:
            assert set(point["hyperparams"]) == {"alpha"}

    async def test_the_grid_overrides_the_fixed_hyperparams(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """`hyperparams` 在搜索里的角色是"没被扫的超参的固定值"。"""
        from app.repositories.ml_model import MLModelSweepRepository

        universe_id = await _seed_universe(db_session)
        created = await client.post(
            "/api/ml-sweeps",
            json=self._body(universe_id, hyperparams={"alpha": 999.0}, grid={"alpha": [0.1, 1.0]}),
        )
        sweep_id = created.json()["id"]

        user = await seed_default_user(db_session)
        runs = await MLModelSweepRepository(db_session, user.id).list_points(sweep_id)
        assert [r.hyperparams["alpha"] for r in runs] == [0.1, 1.0]

    async def test_a_bad_name_in_the_grid_rejects_the_whole_batch(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """一次 4×4 的搜索会展开成 16 次训练;网格里错一个名字,这 16 次会
        全部跑到构造模型那一步才失败——十六条一模一样的堆栈,全在白占 worker。
        """
        from app.repositories.ml_model import MLModelSweepRepository

        universe_id = await _seed_universe(db_session)
        response = await client.post(
            "/api/ml-sweeps", json=self._body(universe_id, grid={"alpah": [0.1, 1.0]})
        )
        assert response.status_code == 422
        assert "alpha" in response.json()["detail"]

        # 要么整批成立,要么一个都不建——不能留下半个父记录。
        user = await seed_default_user(db_session)
        assert await MLModelSweepRepository(db_session, user.id).list_sweeps() == []

    async def test_an_empty_axis_is_rejected(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        universe_id = await _seed_universe(db_session)
        response = await client.post(
            "/api/ml-sweeps", json=self._body(universe_id, grid={"alpha": []})
        )
        assert response.status_code == 422

    async def test_too_many_combinations_are_rejected(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """组合数上限见 `MAX_SWEEP_POINTS`——一次提交排上几百个训练任务,
        队列会被这一个人占满。"""
        universe_id = await _seed_universe(db_session)
        response = await client.post(
            "/api/ml-sweeps",
            json=self._body(
                universe_id,
                grid={
                    "alpha": list(range(1, 10)),
                    "max_iter": list(range(1, 10)),
                    "tol": [1e-3, 1e-4],
                },
            ),
        )
        assert response.status_code == 422

    async def test_sweep_points_do_not_clutter_the_model_list(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """一次 3×3 的搜索会产出 9 行;几次之后列表就全是它们了,而列表的
        读者要找的是"我训练过哪些模型",不是"某次搜索的第 7 个网格点"。"""
        universe_id = await _seed_universe(db_session)
        await client.post("/api/ml-models", json=_valid_body(universe_id, name="独立训练"))
        await client.post("/api/ml-sweeps", json=self._body(universe_id))

        listed = (await client.get("/api/ml-models")).json()
        assert [m["name"] for m in listed] == ["独立训练"]

    async def test_each_point_gets_a_distinguishable_name(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """网格点会和普通模型一起出现在因子下拉框里,同名的分不出谁是谁。"""
        from app.repositories.ml_model import MLModelSweepRepository

        universe_id = await _seed_universe(db_session)
        created = await client.post("/api/ml-sweeps", json=self._body(universe_id))

        user = await seed_default_user(db_session)
        runs = await MLModelSweepRepository(db_session, user.id).list_points(
            created.json()["id"]
        )
        names = [r.name for r in runs]
        assert names == ["alpha-search #1", "alpha-search #2", "alpha-search #3"]

    async def test_an_unknown_sweep_is_404(self, client: AsyncClient) -> None:
        assert (await client.get("/api/ml-sweeps/999999")).status_code == 404

    async def test_an_unknown_universe_is_rejected_before_anything_is_created(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        from app.repositories.ml_model import MLModelSweepRepository

        response = await client.post("/api/ml-sweeps", json=self._body(999999))
        assert response.status_code == 404
        user = await seed_default_user(db_session)
        assert await MLModelSweepRepository(db_session, user.id).list_sweeps() == []


class TestHyperparamNames:
    """`GET /api/ml-hyperparams/{algorithm}`。

    **这份清单此前只作为拒绝理由存在**——`validate()` 只在报错信息里把它列
    出来,用户得先写错一次才知道有哪些可选。搜索的网格要人自己敲超参名,
    正着给出来才能做补全。
    """

    async def test_it_returns_what_sklearn_itself_accepts(self, client: AsyncClient) -> None:
        response = await client.get("/api/ml-hyperparams/ridge")
        assert response.status_code == 200
        names = response.json()["names"]
        assert "alpha" in names
        assert "fit_intercept" in names

    async def test_the_two_algorithms_give_different_lists(self, client: AsyncClient) -> None:
        """清单跟着算法走。两边发的是同一份的话,补全会主动把人引到一个
        必然被 422 拒掉的名字上。"""
        ridge = set((await client.get("/api/ml-hyperparams/ridge")).json()["names"])
        hgb = set((await client.get("/api/ml-hyperparams/hist_gradient_boosting")).json()["names"])
        assert ridge != hgb
        assert "learning_rate" in hgb and "learning_rate" not in ridge

    async def test_every_returned_name_is_actually_accepted(self, client: AsyncClient) -> None:
        """**清单和校验器必须是同一份。** 补全给出一个提交时会被拒的名字,
        比不做补全更糟。"""
        from app.models.ml import MLAlgorithm
        from app.services.hyperparams import validate

        names = (await client.get("/api/ml-hyperparams/ridge")).json()["names"]
        validate(MLAlgorithm.RIDGE, dict.fromkeys(names, 1))   # 不抛就是通过

    async def test_an_unknown_algorithm_is_422(self, client: AsyncClient) -> None:
        assert (await client.get("/api/ml-hyperparams/xgboost")).status_code == 422
