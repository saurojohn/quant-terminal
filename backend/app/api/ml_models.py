"""ML 模型训练任务 API(Phase A)。

`POST` 只做校验、落库、入队,不跑训练——真正的计算在
`app.worker.train_model` 里异步执行(arq),与 `app/api/backtests.py`
提交回测同一个模式:响应很快,进程边界本身就是异步的。
"""

from collections.abc import AsyncIterator, Sequence

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import build_current_user_dependency
from app.db import get_session
from app.models.ml import MLAlgorithm, MLModelRun, MLModelStatus, MLModelSweep
from app.models.user import User
from app.queue import get_arq_pool
from app.repositories.ml_model import MLModelRunRepository, MLModelSweepRepository
from app.repositories.universe import UniverseRepository
from app.schemas.ml_model import (
    HyperparamNamesOut,
    MLModelCreate,
    MLModelDetailOut,
    MLModelSummaryOut,
    MLSweepCreate,
    MLSweepDetailOut,
    MLSweepPointOut,
    MLSweepSummaryOut,
)
from app.services.hyperparams import (
    UnknownHyperparamError,
    known_hyperparams,
    validate_grid,
)
from app.services.hyperparams import validate as validate_hyperparams
from app.services.sweep_grid import SweepGridError, expand_grid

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


# ----------------------------------------------------------------------
# 超参网格搜索
# ----------------------------------------------------------------------


@router.post("/ml-sweeps", response_model=MLSweepSummaryOut, status_code=201)
async def create_ml_sweep(
    body: MLSweepCreate,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> MLSweepSummaryOut:
    """展开网格 → 建父记录 → 每个点建一行普通 `ml_models` → 全部入队。

    **网格里的超参名先整批校验一遍,一个不对就整批拒绝。** 一次 4×4 的搜索
    会展开成 16 次训练;网格里错一个名字,这 16 次会全部跑到构造模型那一步
    才失败——十六条一模一样的堆栈,而且都在白占 worker。要么整批成立,要么
    一个都不建(与 `create_sweep` 逐点校验策略参数同一条纪律)。
    """
    if await UniverseRepository(session, user.id).get_by_id(body.universe_id) is None:
        raise HTTPException(status_code=404, detail=f"标的池 {body.universe_id} 不存在")

    try:
        validate_hyperparams(body.algorithm, body.hyperparams)
        validate_grid(body.algorithm, body.grid)
    except UnknownHyperparamError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        points = expand_grid(body.grid)
    except SweepGridError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    # 网格里的键覆盖固定超参。
    point_params = [{**body.hyperparams, **point} for point in points]

    sweep_repo = MLModelSweepRepository(session, user.id)
    sweep = await sweep_repo.create_sweep(
        name=body.name, algorithm=body.algorithm, grid=body.grid
    )

    run_repo = MLModelRunRepository(session, user.id)
    run_ids: list[int] = []
    for index, hyperparams in enumerate(point_params):
        run = await run_repo.create_run(
            # 网格点的名字带上序号:模型详情页、因子下拉框里它们会和普通
            # 模型混在一起,十六个同名的 "alpha-search" 分不出谁是谁。
            name=f"{body.name} #{index + 1}",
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
            hyperparams=hyperparams,
            sweep_id=sweep.id,
        )
        run_ids.append(run.id)
    await session.commit()

    # **先提交再入队**:反过来的话 worker 可能在事务提交之前就抢到任务,
    # 查不到那行 run 直接放弃,整个网格点会永远停在 pending。
    pool = await get_arq_pool()
    for run_id in run_ids:
        await pool.enqueue_job("train_model", run_id, user.id)

    return MLSweepSummaryOut(
        id=sweep.id,
        name=sweep.name,
        algorithm=sweep.algorithm,
        grid=body.grid,
        created_at=sweep.created_at,
        total_points=len(run_ids),
        completed_points=0,
        failed_points=0,
    )


@router.get("/ml-hyperparams/{algorithm}", response_model=HyperparamNamesOut)
async def list_hyperparam_names(
    algorithm: MLAlgorithm,
    user: User = Depends(_current_user),
) -> HyperparamNamesOut:
    """这个算法认识的全部超参名。

    **这份清单此前只作为拒绝理由存在**:`validate()` 在报错信息里把它列出来,
    也就是说用户只有先写错一次才看得到有哪些可选项。搜索的网格要用户自己敲
    超参名,写错的代价是一次 422——把同一份清单正着给出来,输入框就能做补全。
    """
    return HyperparamNamesOut(algorithm=algorithm, names=sorted(known_hyperparams(algorithm)))


@router.get("/ml-sweeps", response_model=list[MLSweepSummaryOut])
async def list_ml_sweeps(
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> list[MLSweepSummaryOut]:
    repo = MLModelSweepRepository(session, user.id)
    out = []
    for sweep in await repo.list_sweeps():
        points = await repo.list_points(sweep.id)
        out.append(_sweep_summary(sweep, points))
    return out


@router.get("/ml-sweeps/{sweep_id}", response_model=MLSweepDetailOut)
async def get_ml_sweep(
    sweep_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> MLSweepDetailOut:
    repo = MLModelSweepRepository(session, user.id)
    sweep = await repo.get_by_id(sweep_id)
    if sweep is None:
        raise HTTPException(status_code=404, detail="超参搜索不存在")

    points = await repo.list_points(sweep_id)
    result_repo = MLModelRunRepository(session, user.id)
    axes = set(sweep.grid)
    rows = []
    for run in points:
        result = await result_repo.get_result(run.id)
        rows.append(
            MLSweepPointOut(
                model_id=run.id,
                status=run.status,
                # 只回被扫的那几个键——固定超参每一格都一样,列出来是噪声。
                hyperparams={k: v for k, v in run.hyperparams.items() if k in axes},
                val_metrics=None if result is None else result.val_metrics_json,
                error=run.error,
            )
        )
    summary = _sweep_summary(sweep, points)
    return MLSweepDetailOut(**summary.model_dump(), points=rows)


def _sweep_summary(sweep: MLModelSweep, points: Sequence[MLModelRun]) -> MLSweepSummaryOut:
    """进度一律从子 run 现算,不存冗余状态——见 `MLModelSweep` 的文档字符串。"""
    return MLSweepSummaryOut(
        id=sweep.id,
        name=sweep.name,
        algorithm=sweep.algorithm,
        grid=sweep.grid,
        created_at=sweep.created_at,
        total_points=len(points),
        completed_points=sum(1 for r in points if r.status is MLModelStatus.COMPLETED),
        failed_points=sum(1 for r in points if r.status is MLModelStatus.FAILED),
    )
