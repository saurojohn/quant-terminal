"""回测任务 API(Task 21)。

`POST` 只做校验、落库、入队,不跑回测——响应很快,真正的计算在
`app.worker.run_backtest` 里异步执行(arq,Redis 驱动)。这样"提交立即
返回 id"这条验收要求不需要靠开一个后台线程之类的变通,进程边界本身
就是异步的。
"""

from collections.abc import AsyncIterator, Sequence
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import build_current_user_dependency
from app.db import get_session
from app.exchanges.retention import INTERVAL_SECONDS
from app.models.strategy import BacktestRun, BacktestStatus, BacktestSweep
from app.models.user import User
from app.queue import get_arq_pool
from app.repositories.backtest import BacktestRunRepository, BacktestSweepRepository
from app.repositories.instrument import InstrumentRepository
from app.repositories.strategy import seed_builtin_strategies
from app.repositories.universe import UniverseRepository
from app.schemas.backtest import (
    BacktestCreate,
    BacktestDetailOut,
    BacktestSummaryOut,
    StrategyOut,
    SweepCreate,
    SweepDetailOut,
    SweepPointOut,
    SweepSummaryOut,
)
from app.services.sweep_grid import (
    MAX_SWEEP_POINTS,
    WINDOW_AXIS,
    SweepGridError,
    SweepWindowError,
    apply_cost_point,
    expand_cost_grid,
    expand_grid,
    split_windows,
    window_label,
)
from app.strategies.registry import (
    InvalidStrategyParamsError,
    UnknownStrategyError,
    build_strategy,
    list_strategies,
    params_schema,
)

router = APIRouter(prefix="/api", tags=["backtests"])


async def _session() -> AsyncIterator[AsyncSession]:
    async with get_session() as session:
        yield session


_current_user = build_current_user_dependency(_session)


@router.get("/strategies", response_model=list[StrategyOut])
async def list_available_strategies() -> list[StrategyOut]:
    return [
        StrategyOut(
            key=descriptor.key,
            display_name=descriptor.display_name,
            description=descriptor.description,
            params_schema=params_schema(descriptor.key),
        )
        for descriptor in list_strategies()
    ]


@router.post("/backtests", response_model=BacktestSummaryOut, status_code=201)
async def create_backtest(
    body: BacktestCreate,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> BacktestSummaryOut:
    # 先校验、后落库:参数错了应当在这里就 422,而不是排进队列、等 worker
    # 跑起来才发现,那样用户要多等一轮轮询才知道自己传错了参数。
    _validate_params(body.strategy_key, body.strategy_params)
    strategy_id, universe_id = await _resolve_targets(session, body, user.id)

    run = await BacktestRunRepository(session, user.id).create_run(
        strategy_id=strategy_id,
        universe_id=universe_id,
        params=_run_params(body, body.strategy_params),
        start=body.start,
        end=body.end,
        initial_capital=body.initial_capital,
        fee_config=body.fee_config.model_dump(mode="json"),
        slippage_config=body.slippage_config.model_dump(mode="json"),
    )
    await session.commit()

    pool = await get_arq_pool()
    await pool.enqueue_job("run_backtest", run.id, user.id)

    return _to_summary(run)


def _validate_params(strategy_key: str, params: dict[str, Any]) -> None:
    """构造一次策略实例当作校验——参数错了应当在这里就 422,而不是排进
    队列、等 worker 跑起来才发现。"""
    try:
        build_strategy(strategy_key, params)
    except (UnknownStrategyError, InvalidStrategyParamsError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def _resolve_targets(
    session: AsyncSession, body: BacktestCreate, user_id: int
) -> tuple[int, int]:
    """把请求里的 `exchange`/`symbols` 解析成 `(strategy_id, universe_id)`。"""
    instrument_repo = InstrumentRepository(session)
    instrument_ids: list[int] = []
    unknown_symbols: list[str] = []
    for symbol in body.symbols:
        instrument = await instrument_repo.get_by_symbol(body.exchange, symbol)
        if instrument is None:
            unknown_symbols.append(symbol)
        else:
            instrument_ids.append(instrument.id)
    if unknown_symbols:
        raise HTTPException(
            status_code=422,
            detail=f"未知合约:{body.exchange}/{', '.join(unknown_symbols)}",
        )

    strategy_ids = await seed_builtin_strategies(session, user_id)
    universe = await UniverseRepository(session, user_id).get_or_create_adhoc(
        instrument_ids, body.start
    )
    return strategy_ids[body.strategy_key], universe.id


def _run_params(body: BacktestCreate, strategy_params: dict[str, Any]) -> dict[str, Any]:
    return {
        "interval": body.interval,
        "leverage": body.leverage,
        "strategy_params": strategy_params,
        # exchange/symbols 只在这里存档:universe 表只记 instrument_id,
        # 不看这份记录就不知道当初请求的是哪个交易所、哪些标的字符串。
        "exchange": body.exchange,
        "symbols": body.symbols,
    }


@router.get("/backtests/{run_id}", response_model=BacktestDetailOut)
async def get_backtest(
    run_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> BacktestDetailOut:
    repo = BacktestRunRepository(session, user.id)
    run = await repo.get_by_id(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"回测 {run_id} 不存在")

    result_row = await repo.get_result(run_id)
    result_payload = None
    if result_row is not None:
        result_payload = {
            "metrics": result_row.metrics_json,
            "equity_curve": result_row.equity_curve,
            "fills": result_row.fills_json,
            "rebalances": result_row.rebalances_json,
            "degradations": result_row.degradation_notes,
        }

    return BacktestDetailOut(
        **_to_summary(run).model_dump(),
        params=run.params,
        fee_config=run.fee_config,
        slippage_config=run.slippage_config,
        result=result_payload,
    )


@router.get("/backtests", response_model=list[BacktestSummaryOut])
async def list_backtests(
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> list[BacktestSummaryOut]:
    runs = await BacktestRunRepository(session, user.id).list_runs()
    return [_to_summary(run) for run in runs]


# ----------------------------------------------------------------------
# 参数扫描(功能 #5)
# ----------------------------------------------------------------------


@router.post("/backtest-sweeps", response_model=SweepSummaryOut, status_code=201)
async def create_sweep(
    body: SweepCreate,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> SweepSummaryOut:
    """展开网格 → 建父记录 → 每个点建一行普通 `backtest_runs` → 全部入队。

    **每个网格点都要单独过一遍策略参数校验**,而且是在写库之前全部过完:
    第 40 个点的 `top_n` 传成负数,不能等前 39 个已经排进队列跑起来了才
    报错——那时候要么留着一半的垃圾数据,要么去撤已经在跑的任务,两条路
    都很难看。要么整批成立,要么一个都不建。
    """
    try:
        points = expand_grid(body.grid)
        cost_points = expand_cost_grid(body.cost_grid)
        if body.window_count > 1 and WINDOW_AXIS in body.grid:
            raise SweepGridError(
                f"策略参数 {WINDOW_AXIS!r} 与样本外窗口列同名,两者不能同时扫"
                "——结果表里那一列会显示成窗口标签,而列名还写着参数名"
            )
        windows = split_windows(
            body.start,
            body.end,
            body.window_count,
            timedelta(seconds=INTERVAL_SECONDS[body.interval]),
        )
        # **三条轴的乘积要一起受同一个上限约束。** 策略参数 8 格 × 成本
        # 4 档 × 窗口 3 段 = 96 次完整回测,那个上限的理由(每个点都要把整个
        # 标的池的 K 线读出来跑一遍)对后两条轴一字不差地成立。
        total = len(points) * len(cost_points) * len(windows)
        if total > MAX_SWEEP_POINTS:
            raise SweepGridError(
                f"参数网格 {len(points)} 格 × 成本网格 {len(cost_points)} 档 × "
                f"样本外窗口 {len(windows)} 段 = {total} 个点,"
                f"超过上限 {MAX_SWEEP_POINTS}"
            )
    except (SweepGridError, SweepWindowError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    # 网格里的键覆盖固定参数;逐点校验,任何一点不合法就整批拒绝。
    point_params = [{**body.strategy_params, **point} for point in points]
    for params in point_params:
        _validate_params(body.strategy_key, params)

    strategy_id, universe_id = await _resolve_targets(session, body, user.id)

    sweep_repo = BacktestSweepRepository(session, user.id)
    # 成本轴一并存进 `sweep.grid`:结果表的列是按它渲染的,不存进去的话
    # 用户看到几十行只在成本上不同的格子却没有一列能区分它们。
    stored_grid: dict[str, list[Any]] = {**body.grid, **body.cost_grid}
    # 窗口同理:不存进 `sweep.grid`,结果表就没有一列能区分那几行只在时间
    # 区间上不同的格子。切成 1 段时不加这一列——那等于没开这个功能。
    if len(windows) > 1:
        stored_grid[WINDOW_AXIS] = [
            window_label(i, len(windows), w) for i, w in enumerate(windows)
        ]
    sweep = await sweep_repo.create_sweep(
        name=body.name, strategy_key=body.strategy_key, grid=stored_grid
    )

    base_fee = body.fee_config.model_dump(mode="json")
    base_slippage = body.slippage_config.model_dump(mode="json")

    run_repo = BacktestRunRepository(session, user.id)
    run_ids: list[int] = []
    for params in point_params:
        for cost_point in cost_points:
            fee_config, slippage_config = apply_cost_point(
                cost_point, base_fee, base_slippage
            )
            for i, (w_start, w_end) in enumerate(windows):
                # 窗口标签也塞进 params,理由与 `cost_point` 一样;单窗口时
                # 留空,这样 `params` 与这个功能加入之前逐字节一致。
                window_params = (
                    {WINDOW_AXIS: window_label(i, len(windows), (w_start, w_end))}
                    if len(windows) > 1
                    else {}
                )
                run = await run_repo.create_run(
                    strategy_id=strategy_id,
                    universe_id=universe_id,
                    sweep_id=sweep.id,
                    # 成本取值也塞进 params —— 结果表按 `sweep.grid` 的键从
                    # `params` 里取值渲染列,不塞的话那几列全是空的。
                    params=_run_params(body, params)
                    | {"cost_point": cost_point}
                    | window_params,
                    # **这里是整个功能真正落地的一句**:每段用自己的区间,
                    # 而不是 `body.start`/`body.end`。
                    start=w_start,
                    end=w_end,
                    initial_capital=body.initial_capital,
                    fee_config=fee_config,
                    slippage_config=slippage_config,
                )
                run_ids.append(run.id)
    await session.commit()

    # **先提交再入队**:反过来的话 worker 可能在事务提交之前就抢到任务,
    # 查不到那行 run 直接放弃(`run_backtest` 找不到就 return),整个网格点
    # 会永远停在 pending。
    pool = await get_arq_pool()
    for run_id in run_ids:
        await pool.enqueue_job("run_backtest", run_id, user.id)

    return SweepSummaryOut(
        id=sweep.id,
        name=sweep.name,
        strategy_key=sweep.strategy_key,
        grid=stored_grid,
        created_at=sweep.created_at,
        total_points=len(run_ids),
        completed_points=0,
        failed_points=0,
    )


@router.get("/backtest-sweeps", response_model=list[SweepSummaryOut])
async def list_sweeps(
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> list[SweepSummaryOut]:
    repo = BacktestSweepRepository(session, user.id)
    out: list[SweepSummaryOut] = []
    for sweep in await repo.list_sweeps():
        runs = await repo.list_points(sweep.id)
        out.append(_to_sweep_summary(sweep, runs))
    return out


@router.get("/backtest-sweeps/{sweep_id}", response_model=SweepDetailOut)
async def get_sweep(
    sweep_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> SweepDetailOut:
    repo = BacktestSweepRepository(session, user.id)
    sweep = await repo.get_by_id(sweep_id)
    if sweep is None:
        raise HTTPException(status_code=404, detail=f"参数扫描 {sweep_id} 不存在")

    runs = await repo.list_points(sweep_id)
    metrics = await repo.metrics_by_run_id([run.id for run in runs])
    swept_keys = set(sweep.grid)

    points = [
        SweepPointOut(
            run_id=run.id,
            status=run.status,
            progress_pct=run.progress_pct,
            start=run.start,
            end=run.end,
            # 只回被扫的那几个键——固定参数每一格都一样,几十行重复的
            # 相同键值对只会把表撑宽,读的人要的是"这一格和别格差在哪"。
            #
            # 成本轴与策略参数合在同一个字典里回:对结果表来说它们是同一种
            # 东西(一列可以排序、可以看邻域的轴),没有理由分成两个字段让
            # 前端再拼一次。两边的键不会撞——成本轴一律带 `slippage.`/`fee.`
            # 前缀,而策略参数名是 Python 标识符,不含点。
            params={
                key: value
                for key, value in {
                    **run.params.get("strategy_params", {}),
                    **run.params.get("cost_point", {}),
                    # 窗口标签同理,放在 `params` 顶层(它只有一个值)。
                    # 与策略参数同名的情况在 `create_sweep` 里就被挡掉了——
                    # 今天没有哪个策略有叫 "window" 的参数,但真加了一个又
                    # 恰好被扫,这里会把参数值悄悄换成窗口标签,列名还写着
                    # 参数名。那种错在表上完全看不出来。
                    **(
                        {WINDOW_AXIS: run.params[WINDOW_AXIS]}
                        if WINDOW_AXIS in run.params
                        else {}
                    ),
                }.items()
                if key in swept_keys
            },
            metrics=metrics.get(run.id),
            error=run.error,
        )
        for run in runs
    ]
    return SweepDetailOut(**_to_sweep_summary(sweep, runs).model_dump(), points=points)


def _to_sweep_summary(sweep: BacktestSweep, runs: Sequence[BacktestRun]) -> SweepSummaryOut:
    """进度**从子任务现算**,不从扫描表读——见 `BacktestSweep` 的类文档。"""
    return SweepSummaryOut(
        id=sweep.id,
        name=sweep.name,
        strategy_key=sweep.strategy_key,
        grid=sweep.grid,
        created_at=sweep.created_at,
        total_points=len(runs),
        completed_points=sum(1 for r in runs if r.status is BacktestStatus.COMPLETED),
        failed_points=sum(1 for r in runs if r.status is BacktestStatus.FAILED),
    )


def _to_summary(run: BacktestRun) -> BacktestSummaryOut:
    return BacktestSummaryOut(
        id=run.id,
        status=run.status,
        progress_pct=run.progress_pct,
        strategy_id=run.strategy_id,
        universe_id=run.universe_id,
        start=run.start,
        end=run.end,
        initial_capital=run.initial_capital,
        created_at=run.created_at,
        finished_at=run.finished_at,
        error=run.error,
    )
