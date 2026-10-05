"""因子查询与选股 API(Task 29)。

**筛选与评价接口都会先补算一遍因子值,不是假设数据已经存在。** 项目目前
没有一个定时任务持续跑 `compute_and_store_factors`(Task 27 只交付了这个
能力本身),用户点一次筛选/评价却因为"这个时间点还没人算过"拿到空结果,
比多等一两秒重新算一遍更糟——`upsert_values` 本来就是幂等的,重复计算
不会产生任何副作用。
"""

import math
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import cast

import pandas as pd
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import build_current_user_dependency
from app.db import get_session
from app.factors.evaluation import (
    compute_ic_series,
    factor_decay,
    forward_returns,
    quantile_backtest,
    summarize_ic,
)
from app.factors.registry import UnknownFactorError, list_factors
from app.models.user import User
from app.repositories.factor import FactorRepository
from app.repositories.instrument import InstrumentRepository
from app.repositories.market_data import MarketDataRepository
from app.schemas.factor import (
    FactorEvalRequest,
    FactorEvalResponse,
    FactorOut,
    FactorValueOut,
    ICSummaryOut,
    InstrumentFactorsOut,
    ScreenerCondition,
    ScreenerRequest,
    ScreenerResponse,
    ScreenerResultItem,
)
from app.services.factor_engine import compute_and_store_factors
from app.services.factor_lookup import resolve_all_factors, resolve_factor
from app.services.screener_expr import ScreenerExprError, referenced_factors
from app.services.screener_expr import matches as expression_matches
from app.services.screener_expr import parse as parse_expression
from app.services.universe_resolution import resolve_universe_members

router = APIRouter(prefix="/api", tags=["factors"])


async def _session() -> AsyncIterator[AsyncSession]:
    async with get_session() as session:
        yield session


_current_user = build_current_user_dependency(_session)


@router.get("/factors", response_model=list[FactorOut])
async def list_registered_factors(
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> list[FactorOut]:
    factors = await resolve_all_factors(session, user.id)
    return [FactorOut(name=f.name, description=f.description, lookback=f.lookback) for f in factors]


@router.get("/factors/{instrument_id}", response_model=InstrumentFactorsOut)
async def get_instrument_factors(
    instrument_id: int,
    factor_name: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> InstrumentFactorsOut:
    """`factor_name` 不给时,返回**每个已注册因子最新的一条**(横截面
    快照式的用法);给了则返回该因子在 `[start, end]` 区间内的完整时间序列
    (画因子历史曲线用)。
    """
    instrument_repo = InstrumentRepository(session)
    instrument = await instrument_repo.get_by_id(instrument_id)
    if instrument is None:
        raise HTTPException(status_code=404, detail=f"合约 {instrument_id} 不存在")

    factor_repo = FactorRepository(session)
    values: list[FactorValueOut] = []

    if factor_name is not None:
        try:
            await resolve_factor(session, user.id, factor_name)
        except UnknownFactorError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        rows = await factor_repo.load_series(instrument_id, factor_name, start=start, end=end)
        values = [
            FactorValueOut(factor_name=r.factor_name, ts=r.ts, value=r.value, rank_pct=r.rank_pct)
            for r in rows
        ]
    else:
        as_of = end or datetime.now(UTC)
        for factor in await resolve_all_factors(session, user.id):
            row = await factor_repo.load_latest_value(instrument_id, factor.name, as_of)
            if row is not None:
                values.append(
                    FactorValueOut(factor_name=row.factor_name, ts=row.ts, value=row.value, rank_pct=row.rank_pct)
                )

    return InstrumentFactorsOut(exchange=instrument.exchange, symbol=instrument.symbol, values=values)


def _condition_matches(cond: ScreenerCondition, value: float, rank_pct: float | None) -> bool:
    ok = True
    if cond.op is not None and cond.threshold is not None:
        ops = {"gt": value > cond.threshold, "gte": value >= cond.threshold,
               "lt": value < cond.threshold, "lte": value <= cond.threshold,
               "eq": math.isclose(value, cond.threshold)}
        ok = ok and ops[cond.op]
    if cond.min_quantile is not None:
        ok = ok and rank_pct is not None and rank_pct >= cond.min_quantile
    if cond.max_quantile is not None:
        ok = ok and rank_pct is not None and rank_pct <= cond.max_quantile
    return ok


@router.post("/screener", response_model=ScreenerResponse)
async def run_screener(
    body: ScreenerRequest,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> ScreenerResponse:
    ts = body.ts or datetime.now(UTC)
    universe = await resolve_universe_members(body.universe_id, body.members, ts, session, user.id)
    if not universe:
        return ScreenerResponse(total=0, page=body.page, page_size=body.page_size, results=[])

    # 表达式优先:给了它就完全走表达式那条路,`conditions`/`logic` 不参与。
    expression = None
    if body.expression is not None:
        try:
            expression = parse_expression(body.expression)
        except ScreenerExprError as exc:
            raise HTTPException(status_code=422, detail=f"筛选表达式有误:{exc}") from exc

    factor_names = (
        referenced_factors(expression)
        if expression is not None
        else {c.factor_name for c in body.conditions}
    )
    if body.sort is not None:
        factor_names.add(body.sort.factor_name)
    available_factors = await resolve_all_factors(session, user.id)
    available_by_name = {f.name: f for f in available_factors}
    unknown_factors = [name for name in factor_names if name not in available_by_name]
    if unknown_factors:
        raise HTTPException(status_code=422, detail=f"未知因子:{', '.join(sorted(unknown_factors))}")

    # 先补算一遍——见模块文档字符串。内核因子一直是无条件全量补算(不管
    # 这次筛选到底引用了哪个),这里不改这条既有行为;ML 因子只在被请求
    # 引用时才额外算——它是一次真的模型推理,没被引用的模型不该被顺带跑一遍。
    static_names = {f.name for f in list_factors()}
    requested_ml_factors = [
        available_by_name[name] for name in sorted(factor_names) if name not in static_names
    ]
    await compute_and_store_factors(
        session, list(universe.keys()), body.interval, ts, list_factors() + requested_ml_factors
    )
    await session.commit()

    factor_repo = FactorRepository(session)
    items: list[ScreenerResultItem] = []
    for instrument_id, ref in universe.items():
        factor_values: dict[str, FactorValueOut] = {}
        for name in factor_names:
            row = await factor_repo.load_latest_value(instrument_id, name, ts)
            if row is not None:
                factor_values[name] = FactorValueOut(
                    factor_name=row.factor_name, ts=row.ts, value=row.value, rank_pct=row.rank_pct
                )

        if expression is not None:
            # 表达式自己处理"算不出来"(一律判不满足),不需要外面再挡一层。
            if not expression_matches(
                expression, {name: (v.value, v.rank_pct) for name, v in factor_values.items()}
            ):
                continue
        else:
            checks = [
                _condition_matches(cond, factor_values[cond.factor_name].value, factor_values[cond.factor_name].rank_pct)
                for cond in body.conditions
                if cond.factor_name in factor_values
            ]
            # 条件引用的因子这个标的算不出来(数据不足)——按"不满足"处理,
            # 不是跳过这个条件当作它不存在;静默放行会让"筛选"这个动作失去意义。
            if len(checks) != len(body.conditions):
                continue
            if body.conditions:
                matched = all(checks) if body.logic == "and" else any(checks)
                if not matched:
                    continue

        items.append(ScreenerResultItem(exchange=ref.exchange, symbol=ref.symbol, factors=factor_values))

    if body.sort is not None:
        sort_name = body.sort.factor_name
        items.sort(
            key=lambda item: item.factors[sort_name].value if sort_name in item.factors else float("-inf"),
            reverse=body.sort.descending,
        )

    total = len(items)
    start_idx = (body.page - 1) * body.page_size
    page_items = items[start_idx : start_idx + body.page_size]
    return ScreenerResponse(total=total, page=body.page, page_size=body.page_size, results=page_items)


@router.post("/factor-eval", response_model=FactorEvalResponse)
async def run_factor_eval(
    body: FactorEvalRequest,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> FactorEvalResponse:
    try:
        factor = await resolve_factor(session, user.id, body.factor_name)
    except UnknownFactorError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if body.start >= body.end:
        raise HTTPException(status_code=422, detail="start 必须早于 end")

    universe = await resolve_universe_members(body.universe_id, body.members, body.end, session, user.id)
    if not universe:
        raise HTTPException(status_code=422, detail="标的池为空")

    timestamps = []
    cursor = body.start
    step = timedelta(hours=body.sample_interval_hours)
    while cursor <= body.end:
        timestamps.append(cursor)
        cursor += step
    if len(timestamps) > 500:
        raise HTTPException(
            status_code=422,
            detail=f"采样点数 {len(timestamps)} 超过上限 500,请缩小时间范围或调大 sample_interval_hours",
        )

    # 同 `run_screener` 的取舍:内核因子无条件全量补算(既有行为不变),
    # 被评价的这一个因子如果是 ML 模型才额外加进去——避免不相关的模型
    # 被评价请求顺带触发一遍全量历史回填式推理。
    factors_to_compute = list_factors()
    if factor.name not in {f.name for f in factors_to_compute}:
        factors_to_compute = [*factors_to_compute, factor]
    for ts in timestamps:
        await compute_and_store_factors(
            session, list(universe.keys()), body.interval, ts, factors_to_compute
        )
    await session.commit()

    factor_repo = FactorRepository(session)
    market_repo = MarketDataRepository(session)

    factor_wide: dict[str, pd.Series] = {}
    close_wide: dict[str, pd.Series] = {}
    for instrument_id, ref in universe.items():
        symbol = ref.symbol
        series = await factor_repo.load_series(instrument_id, body.factor_name, start=body.start, end=body.end)
        factor_wide[symbol] = pd.Series({r.ts: r.value for r in series})
        klines = await market_repo.load_klines(
            instrument_id, body.interval, start=body.start, end=body.end + timedelta(days=30)
        )
        close_wide[symbol] = pd.Series({k.open_time: float(k.close) for k in klines})

    factor_panel = pd.DataFrame(factor_wide)
    close_panel = pd.DataFrame(close_wide).reindex(factor_panel.index, method="ffill")

    returns = forward_returns(close_panel, horizon=body.horizon)
    ic_series, sizes = compute_ic_series(factor_panel, returns, method=body.method)
    summary = summarize_ic(ic_series, sizes)

    qb = quantile_backtest(factor_panel, returns, n_quantiles=body.n_quantiles)
    layer_returns = {
        str(layer): {
            cast("datetime", ts).isoformat(): float(v)
            for ts, v in qb.layer_returns[layer].dropna().items()
        }
        for layer in qb.layer_returns.columns
    }

    decay: dict[int, float] = {}
    if body.decay_horizons:
        decay_series = factor_decay(factor_panel, close_panel, body.decay_horizons, method=body.method)
        decay = {int(cast("int", h)): float(v) for h, v in decay_series.items()}

    ic_series_out = {cast("datetime", ts).isoformat(): float(v) for ts, v in ic_series.dropna().items()}

    return FactorEvalResponse(
        factor_name=body.factor_name,
        ic_summary=ICSummaryOut(
            mean=summary.mean, std=summary.std, ir=summary.ir, t_stat=summary.t_stat, p_value=summary.p_value,
            sample_periods=summary.sample_periods, avg_cross_section_size=summary.avg_cross_section_size,
            ci_low=summary.ci_low, ci_high=summary.ci_high,
        ),
        ic_series=ic_series_out,
        quantile_layer_returns=layer_returns,
        recommended_n_quantiles=qb.recommended_n_quantiles,
        is_n_reasonable=qb.is_n_reasonable,
        decay=decay,
    )
