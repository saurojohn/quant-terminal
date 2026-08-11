"""MLModelRunRepository(Phase A)。

风格与 `test_backtest_api.py::TestBacktestRunRepository` 完全对应——`MLModelRun`
就是照抄 `BacktestRun` 的设计,测试也照抄它验证过的那几条不变量:状态流转
与错误文本原样保留、结果表是 upsert 不是只能插一次、结果表的读取必须先
经过属主校验(不能靠裸 id 直查)。
"""

from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ml import MLAlgorithm, MLModelStatus
from app.repositories.instrument import InstrumentRepository
from app.repositories.ml_model import MLModelRunRepository
from app.repositories.universe import UniverseRepository
from app.scripts.seed import seed_default_user
from tests.test_backtest_api import make_instrument

STRANGER_USER_ID = 999_999_999
T0 = datetime(2026, 1, 1, tzinfo=UTC)
BTC = "BTC/USDT:USDT"


async def _make_run(session: AsyncSession, *, status: MLModelStatus = MLModelStatus.PENDING):
    """不硬编码 user_id——同一个理由 `test_backtest_api.py::_make_run` 已经
    记录过:Postgres 序列不随事务回滚,合到整个套件里跑"默认用户 id 恒为 1"
    这个假设不成立。"""
    user = await seed_default_user(session)
    ids = await InstrumentRepository(session).upsert_many([make_instrument(BTC)])
    universe = await UniverseRepository(session, user.id).get_or_create_adhoc(
        [ids[BTC]], T0
    )
    run = await MLModelRunRepository(session, user.id).create_run(
        name="test-model",
        algorithm=MLAlgorithm.RIDGE,
        feature_factor_names=["momentum_7", "rsi_14"],
        target_horizon=1,
        universe_id=universe.id,
        interval="1h",
        train_start=T0,
        train_end=T0.replace(month=2),
        val_start=T0.replace(month=2),
        val_end=T0.replace(month=3),
        sample_interval_hours=24,
        hyperparams={"alpha": 1.0},
    )
    if status is not MLModelStatus.PENDING:
        repo = MLModelRunRepository(session, user.id)
        if status is MLModelStatus.RUNNING:
            await repo.mark_running(run.id)
        elif status is MLModelStatus.FAILED:
            await repo.mark_failed(run.id, error="boom", finished_at=T0)
        elif status is MLModelStatus.COMPLETED:
            await repo.mark_completed(run.id, artifact_path="/tmp/x.joblib", finished_at=T0)
    return run


class TestMLModelRunRepository:
    async def test_status_transitions_and_error_text_round_trip(
        self, db_session: AsyncSession
    ) -> None:
        run = await _make_run(db_session)
        repo = MLModelRunRepository(db_session, run.user_id)

        reloaded = await repo.get_by_id(run.id)
        assert reloaded is not None
        assert reloaded.status == MLModelStatus.PENDING

        await repo.mark_running(run.id)
        reloaded = await repo.get_by_id(run.id)
        assert reloaded is not None
        assert reloaded.status == MLModelStatus.RUNNING

        long_error = "Traceback:\n" + "  x" * 500
        finished = T0.replace(day=5)
        await repo.mark_failed(run.id, error=long_error, finished_at=finished)
        reloaded = await repo.get_by_id(run.id)
        assert reloaded is not None
        assert reloaded.status == MLModelStatus.FAILED
        assert reloaded.error == long_error, "完整错误信息必须原样保留,不能被截断"
        assert reloaded.finished_at == finished

    async def test_mark_completed_sets_artifact_path_and_full_progress(
        self, db_session: AsyncSession
    ) -> None:
        run = await _make_run(db_session)
        repo = MLModelRunRepository(db_session, run.user_id)

        await repo.mark_completed(run.id, artifact_path="/data/ml_models/1.joblib", finished_at=T0)
        reloaded = await repo.get_by_id(run.id)
        assert reloaded is not None
        assert reloaded.status == MLModelStatus.COMPLETED
        assert reloaded.artifact_path == "/data/ml_models/1.joblib"
        assert reloaded.progress_pct == 100

    async def test_list_completed_only_returns_completed_models(
        self, db_session: AsyncSession
    ) -> None:
        completed = await _make_run(db_session, status=MLModelStatus.COMPLETED)
        # 同一个用户,再建一个还没训完的模型。
        pending = await MLModelRunRepository(db_session, completed.user_id).create_run(
            name="still-training",
            algorithm=MLAlgorithm.HIST_GRADIENT_BOOSTING,
            feature_factor_names=["momentum_7"],
            target_horizon=1,
            universe_id=completed.universe_id,
            interval="1h",
            train_start=T0,
            train_end=T0.replace(month=2),
            val_start=T0.replace(month=2),
            val_end=T0.replace(month=3),
            sample_interval_hours=24,
            hyperparams={},
        )

        repo = MLModelRunRepository(db_session, completed.user_id)
        completed_ids = {m.id for m in await repo.list_completed()}
        assert completed_ids == {completed.id}
        assert pending.id not in completed_ids

    async def test_save_result_is_upsert_not_insert_only(self, db_session: AsyncSession) -> None:
        run = await _make_run(db_session)
        repo = MLModelRunRepository(db_session, run.user_id)

        await repo.save_result(
            run.id, val_metrics_json={"r2": 0.1}, feature_importance_json={}, ic_series_json={}
        )
        await repo.save_result(
            run.id, val_metrics_json={"r2": 0.2}, feature_importance_json={}, ic_series_json={}
        )
        result = await repo.get_result(run.id)
        assert result is not None
        assert result.val_metrics_json == {"r2": 0.2}, "第二次调用应当覆盖,而不是报主键冲突"

    async def test_get_result_is_scoped_to_the_owning_user(self, db_session: AsyncSession) -> None:
        """不能靠裸 `model_id` 直查结果表——必须先确认这个模型属于当前用户。"""
        run = await _make_run(db_session)

        other_user_repo = MLModelRunRepository(db_session, STRANGER_USER_ID)
        assert await other_user_repo.get_result(run.id) is None
