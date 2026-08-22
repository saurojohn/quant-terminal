"""ML 模型训练任务 API(Phase A)。

`POST` 只做校验、落库、入队,不跑训练——真正的计算在
`app.worker.train_model` 里异步执行(arq),与 `app/api/backtests.py`
提交回测同一个模式:响应很快,进程边界本身就是异步的。
"""

from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import build_current_user_dependency
from app.db import get_session
from app.models.ml import MLModelRun
from app.models.user import User
from app.queue import get_arq_pool
from app.repositories.ml_model import MLModelRunRepository
from app.repositories.universe import UniverseRepository
from app.schemas.ml_model import MLModelCreate, MLModelDetailOut, MLModelSummaryOut
from app.services.hyperparams import UnknownHyperparamError
from app.services.hyperparams import validate as validate_hyperparams

router = APIRouter(prefix="/api", tags=["ml-models"])


async def _session() -> AsyncIterator[AsyncSession]:
    async with get_session() as session:
        yield session


_current_user = build_current_user_dependency(_session)


@router.post("/ml-models", response_model=MLModelSummaryOut, status_code=201)
async def create_ml_model(
    body: MLModelCreate,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> MLModelSummaryOut:
    # 先校验标的池存在,后落库——参数错了应当在这里就 422,不用排进队列、
    # 等 worker 跑起来才发现,与 create_backtest 同一个理由。
    if await UniverseRepository(session, user.id).get_by_id(body.universe_id) is None:
        raise HTTPException(status_code=404, detail=f"标的池 {body.universe_id} 不存在")

    # **超参名在提交这一刻就能判定对错,没有理由让用户等 worker 跑挂。**
    # 此前 `Ridge(**hyperparams)` 会在构造模型那一步抛 TypeError,把一整条
    # Python traceback 存进 `ml_model_runs.error`——用户提交、等待、回来看到
    # 任务失败、点开一堆堆栈,而这件事在提交时就已经确定会失败了。
    try:
        validate_hyperparams(body.algorithm, body.hyperparams)
    except UnknownHyperparamError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    run = await MLModelRunRepository(session, user.id).create_run(
        name=body.name,
        algorithm=body.algorithm,
        feature_factor_names=body.feature_factor_names,
        target_horizon=body.target_horizon,
        universe_id=body.universe_id,
        interval=body.interval,
        train_start=body.train_start,
        train_end=body.train_end,
        val_start=body.val_start,
        val_end=body.val_end,
        sample_interval_hours=body.sample_interval_hours,
        walk_forward_folds=body.walk_forward_folds,
        walk_forward_scheme=body.walk_forward_scheme,
        hyperparams=body.hyperparams,
    )
    await session.commit()

    pool = await get_arq_pool()
    await pool.enqueue_job("train_model", run.id, user.id)

    return _to_summary(run)


@router.get("/ml-models/{model_id}", response_model=MLModelDetailOut)
async def get_ml_model(
    model_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> MLModelDetailOut:
    repo = MLModelRunRepository(session, user.id)
    run = await repo.get_by_id(model_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"模型 {model_id} 不存在")

    result_row = await repo.get_result(model_id)
    result_payload = None
    if result_row is not None:
        result_payload = {
            "val_metrics": result_row.val_metrics_json,
            "feature_importance": result_row.feature_importance_json,
            "ic_series": result_row.ic_series_json,
            # 可能是 None:切分功能上线之前训练的模型没有逐折数据,
            # 编一个"单折"回填等于伪造历史。
            "fold_metrics": result_row.fold_metrics_json,
        }

    return MLModelDetailOut(
        **_to_summary(run).model_dump(),
        feature_factor_names=run.feature_factor_names,
        interval=run.interval,
        train_start=run.train_start,
        train_end=run.train_end,
        val_start=run.val_start,
        val_end=run.val_end,
        sample_interval_hours=run.sample_interval_hours,
        walk_forward_folds=run.walk_forward_folds,
        walk_forward_scheme=run.walk_forward_scheme,
        hyperparams=run.hyperparams,
        result=result_payload,
    )


@router.get("/ml-models", response_model=list[MLModelSummaryOut])
async def list_ml_models(
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> list[MLModelSummaryOut]:
    runs = await MLModelRunRepository(session, user.id).list_runs()
    return [_to_summary(run) for run in runs]


def _to_summary(run: MLModelRun) -> MLModelSummaryOut:
    return MLModelSummaryOut(
        id=run.id,
        name=run.name,
        status=run.status,
        algorithm=run.algorithm,
        progress_pct=run.progress_pct,
        universe_id=run.universe_id,
        target_horizon=run.target_horizon,
        created_at=run.created_at,
        finished_at=run.finished_at,
        error=run.error,
    )
