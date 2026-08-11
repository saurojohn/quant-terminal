"""回测任务 API(Task 21)。

`POST` 只做校验、落库、入队,不跑回测——响应很快,真正的计算在
`app.worker.run_backtest` 里异步执行(arq,Redis 驱动)。这样"提交立即
返回 id"这条验收要求不需要靠开一个后台线程之类的变通,进程边界本身
就是异步的。
"""

from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import build_current_user_dependency
from app.db import get_session
from app.models.strategy import BacktestRun
from app.models.user import User
from app.queue import get_arq_pool
from app.repositories.backtest import BacktestRunRepository
from app.repositories.instrument import InstrumentRepository
from app.repositories.strategy import seed_builtin_strategies
from app.repositories.universe import UniverseRepository
from app.schemas.backtest import (
    BacktestCreate,
    BacktestDetailOut,
    BacktestSummaryOut,
    StrategyOut,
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
    try:
        build_strategy(body.strategy_key, body.strategy_params)
    except (UnknownStrategyError, InvalidStrategyParamsError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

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

    strategy_ids = await seed_builtin_strategies(session, user.id)
    universe = await UniverseRepository(session, user.id).get_or_create_adhoc(
        instrument_ids, body.start
    )

    run = await BacktestRunRepository(session, user.id).create_run(
        strategy_id=strategy_ids[body.strategy_key],
        universe_id=universe.id,
        params={
            "interval": body.interval,
            "leverage": body.leverage,
            "strategy_params": body.strategy_params,
            # exchange/symbols 只在这里存档:universe 表只记 instrument_id,
            # 不看这份记录就不知道当初请求的是哪个交易所、哪些标的字符串。
            "exchange": body.exchange,
            "symbols": body.symbols,
        },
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
