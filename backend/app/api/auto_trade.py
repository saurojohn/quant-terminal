"""模拟盘自动调仓配置 REST API(Phase D)。

配置的增删查 + 熔断复位——真正的调仓执行在 `app.worker.run_auto_trading`
(arq cron)里跑,这一层只管配置的读写,与 `app/api/ml_models.py`(提交只
校验落库,真正的训练在 worker 里跑)同一个分层。
"""

from collections.abc import AsyncIterator
from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.paper import authorize_account
from app.auth.dependencies import build_current_user_dependency
from app.db import get_session
from app.domain.enums import AccountMode, MarginMode
from app.models.auto_trade import AutoTradeConfig, AutoTradeRun
from app.models.ml import MLModelStatus
from app.models.user import User
from app.repositories.auto_trade import AutoTradeRepository
from app.repositories.ml_model import MLModelRunRepository
from app.repositories.trading import TradingRepository
from app.repositories.universe import UniverseRepository
from app.schemas.auto_trade import (
    AutoTradeConfigIn,
    AutoTradeConfigOut,
    AutoTradeRunOut,
    RunScoresOut,
    ScoreSummaryOut,
    ThresholdOutcomeOut,
    ThresholdPreviewOut,
)
from app.services.score_audit import summarise
from app.services.threshold_preview import preview

THRESHOLD_PREVIEW_RUNS = 500
"""门槛回放最多看多少轮历史。500 轮在 1 小时调仓间隔下约等于三周。"""

router = APIRouter(prefix="/api/paper", tags=["auto-trade"])


async def _session() -> AsyncIterator[AsyncSession]:
    async with get_session() as session:
        yield session


_current_user = build_current_user_dependency(_session)


def _to_config_out(row: AutoTradeConfig) -> AutoTradeConfigOut:
    return AutoTradeConfigOut(
        account_id=row.account_id,
        model_id=row.model_id,
        universe_id=row.universe_id,
        enabled=row.enabled,
        top_n=row.top_n,
        allow_short=row.allow_short,
        leverage_cap=row.leverage_cap,
        interval=row.interval,
        min_rebalance_interval_minutes=row.min_rebalance_interval_minutes,
        margin_buffer=row.margin_buffer,
        min_weight_change=row.min_weight_change,
        min_score=row.min_score,
        maker_offset_bps=row.maker_offset_bps,
        max_notional_per_tick=row.max_notional_per_tick,
        max_bar_participation=row.max_bar_participation,
        max_drawdown_pct=row.max_drawdown_pct,
        max_daily_loss_pct=row.max_daily_loss_pct,
        kill_switch_tripped=row.kill_switch_tripped,
        kill_switch_reason=row.kill_switch_reason,
        last_run_at=row.last_run_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@router.put("/accounts/{account_id}/auto-trade", response_model=AutoTradeConfigOut)
async def upsert_auto_trade_config(
    account_id: int,
    body: AutoTradeConfigIn,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> AutoTradeConfigOut:
    row = await authorize_account(account_id, session, user.id)
    if row.mode is AccountMode.LIVE and body.enabled:
        # 实盘账户的自动调仓安全阀(实盘 Phase 4)——只在真正要打开
        # (`enabled=True`)时强制,单纯保存一份还没开启的草稿配置不用满足
        # 这些前提,不然用户没法先把模型/标的池配好、等确认好再点开启。
        if body.max_notional_per_tick is None:
            raise HTTPException(
                status_code=422,
                detail="实盘账户开启自动调仓必须设置 max_notional_per_tick(单次调仓名义价值上限)",
            )
        # **结果反馈型安全阀同样必填。** 另外几条(leverage_cap /
        # margin_buffer / max_notional_per_tick)约束的都是"单次 tick 能做多
        # 大动作",没有一条会因为账户在亏钱而停手——少了这两条,一个持续
        # 给出错误方向的模型可以每小时亏一轮、连亏几十轮,全程零异常。
        if body.max_drawdown_pct is None:
            raise HTTPException(
                status_code=422,
                detail="实盘账户开启自动调仓必须设置 max_drawdown_pct(相对权益高点的回撤上限)",
            )
        if body.max_daily_loss_pct is None:
            raise HTTPException(
                status_code=422,
                detail="实盘账户开启自动调仓必须设置 max_daily_loss_pct(滚动 24 小时亏损上限)",
            )
        if row.margin_mode is MarginMode.ISOLATED:
            # `LiveTradingEngine` 的持仓快照里逐仓保证金恒为占位的 0
            # (ccxt 统一层没有可靠字段,见 `PositionView.isolated_margin`
            # 的文档字符串)——`used_margin()` 在逐仓模式下直接读这个字段,
            # 会把已用保证金算成 0,让调仓器误以为账户有远超实际的可用
            # 保证金。这不是"暂不支持",是没有可信数据支撑,不能放行。
            raise HTTPException(
                status_code=422,
                detail="实盘账户的自动调仓暂不支持逐仓保证金模式(逐仓保证金数据无法从交易所可靠获取)",
            )
        credentials = await TradingRepository(session).get_credentials(account_id)
        if credentials is None or credentials.last_verified_at is None:
            raise HTTPException(
                status_code=422,
                detail="实盘账户开启自动调仓前请先成功测试一次交易所连接",
            )

    model = await MLModelRunRepository(session, user.id).get_by_id(body.model_id)
    if model is None:
        raise HTTPException(status_code=404, detail=f"模型 {body.model_id} 不存在")
    if model.status is not MLModelStatus.COMPLETED:
        raise HTTPException(status_code=422, detail=f"模型 {body.model_id} 尚未训练完成,不能用于自动调仓")

    if await UniverseRepository(session, user.id).get_by_id(body.universe_id) is None:
        raise HTTPException(status_code=404, detail=f"标的池 {body.universe_id} 不存在")

    config = await AutoTradeRepository(session).upsert_config(
        account_id,
        model_id=body.model_id,
        universe_id=body.universe_id,
        enabled=body.enabled,
        top_n=body.top_n,
        allow_short=body.allow_short,
        leverage_cap=body.leverage_cap,
        interval=body.interval,
        min_rebalance_interval_minutes=body.min_rebalance_interval_minutes,
        margin_buffer=body.margin_buffer,
        min_weight_change=body.min_weight_change,
        min_score=body.min_score,
        maker_offset_bps=body.maker_offset_bps,
        max_notional_per_tick=body.max_notional_per_tick,
        max_bar_participation=body.max_bar_participation,
        max_drawdown_pct=body.max_drawdown_pct,
        max_daily_loss_pct=body.max_daily_loss_pct,
    )
    await session.commit()
    return _to_config_out(config)


@router.get("/accounts/{account_id}/auto-trade", response_model=AutoTradeConfigOut)
async def get_auto_trade_config(
    account_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> AutoTradeConfigOut:
    await authorize_account(account_id, session, user.id)
    config = await AutoTradeRepository(session).get_config(account_id)
    if config is None:
        raise HTTPException(status_code=404, detail=f"账户 {account_id} 还没有配置自动调仓")
    return _to_config_out(config)


@router.delete("/accounts/{account_id}/auto-trade", status_code=204)
async def delete_auto_trade_config(
    account_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> None:
    await authorize_account(account_id, session, user.id)
    deleted = await AutoTradeRepository(session).delete_config(account_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"账户 {account_id} 还没有配置自动调仓")
    await session.commit()


@router.post("/accounts/{account_id}/auto-trade/reset-kill-switch", response_model=AutoTradeConfigOut)
async def reset_kill_switch(
    account_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> AutoTradeConfigOut:
    """**手动复位是熔断唯一的解除方式**——tick 逻辑本身绝不会自己清掉
    `kill_switch_tripped`,不然"熔断"这个词就没有意义了。用户确认过问题
    已经处理,才应该调这个端点。
    """
    await authorize_account(account_id, session, user.id)
    repo = AutoTradeRepository(session)
    config = await repo.get_config(account_id)
    if config is None:
        raise HTTPException(status_code=404, detail=f"账户 {account_id} 还没有配置自动调仓")
    await repo.reset_kill_switch(account_id)
    await session.commit()
    # **不能靠再查一次 + 普通属性访问拿到刷新后的值。** `updated_at` 是
    # `onupdate=func.now()`(服务端生成),flush 之后 SQLAlchemy 会把这一列
    # 单独标记为过期,不受 `expire_on_commit=False` 影响;之后普通属性
    # 访问触发的懒加载在 SQLAlchemy 的 asyncio 扩展里不安全,会直接炸
    # `MissingGreenlet`(真实复现过)。`session.refresh()` 是显式的异步安全
    # 重新加载,必须用它,不能指望隐式懒加载。
    await session.refresh(config)
    return _to_config_out(config)


def _score_summary(run: AutoTradeRun) -> ScoreSummaryOut | None:
    if run.scores is None:
        return None
    summary = summarise(run.scores, sorted(run.target_weights))
    return None if summary is None else ScoreSummaryOut(**asdict(summary))


@router.get("/accounts/{account_id}/auto-trade/runs", response_model=list[AutoTradeRunOut])
async def list_auto_trade_runs(
    account_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> list[AutoTradeRunOut]:
    await authorize_account(account_id, session, user.id)
    runs = await AutoTradeRepository(session).list_runs(account_id)
    return [
        AutoTradeRunOut(
            id=r.id, account_id=r.account_id, ts=r.ts, target_weights=r.target_weights,
            achieved_weights=r.achieved_weights, skipped=r.skipped, scaled_down=r.scaled_down,
            order_count=r.order_count, error=r.error, created_at=r.created_at,
            model_id=r.model_id, score_summary=_score_summary(r),
        )
        for r in runs
    ]


@router.get(
    "/accounts/{account_id}/auto-trade/threshold-preview",
    response_model=ThresholdPreviewOut,
)
async def get_threshold_preview(
    account_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> ThresholdPreviewOut:
    """最低分门槛该定在多少——拿这个账户自己的历史打分回答。

    表单上只能写一句"打分实测在 1e-3 量级",而那是我在某一个账户上看到的
    数字;换个模型、换个目标变量就完全不是那个尺度。让人凭一句话去猜一个
    直接决定要不要下单的阈值,等于把这个功能的成败押在猜得准不准上。

    **回放走的是实盘那条路径本身**(`rank_targets`),不是另写一份"差不多"
    的算法——各写一份的话,两边一旦有差异,这张表就是在一个人会照着它设
    风控参数的地方骗人。
    """
    await authorize_account(account_id, session, user.id)
    repo = AutoTradeRepository(session)
    config = await repo.get_config(account_id)
    if config is None:
        raise HTTPException(status_code=404, detail="自动调仓配置不存在")

    # **显式给一个比列表页大得多的窗口。** `list_runs` 默认只取 50 轮,那是
    # 给"最近调仓记录"表格用的;拿它来回放会把更早的历史悄悄丢掉,而回放
    # 的价值恰恰随历史长度上升。用了几轮由 `scored_runs` 如实报出来。
    runs = await repo.list_runs(account_id, limit=THRESHOLD_PREVIEW_RUNS)
    history = [run.scores for run in runs if run.scores]
    outcomes = preview(history, top_n=config.top_n, allow_short=config.allow_short)
    return ThresholdPreviewOut(
            outcomes=[ThresholdOutcomeOut(**asdict(o)) for o in outcomes],
        scored_runs=len(history),
    )


@router.get(
    "/accounts/{account_id}/auto-trade/runs/{run_id}/scores",
    response_model=RunScoresOut,
)
async def get_auto_trade_run_scores(
    account_id: int,
    run_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> RunScoresOut:
    """某一轮对**全池**的原始打分,按分数降序。

    列表接口只给摘要——原始打分是"想弄明白第 4 名和第 3 名差多少"时才需要
    的东西,那正是决定要不要加一条最低分门槛的依据。
    """
    await authorize_account(account_id, session, user.id)
    run = await AutoTradeRepository(session).get_run(account_id, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="运行记录不存在")
    if run.scores is None:
        # 404 会让人以为记录本身不存在。这一轮确实存在,只是它在打分之前
        # 就跳过了——这两件事得分得清。
        raise HTTPException(status_code=409, detail="这一轮没有走到打分那一步,没有可查看的分数")
    return RunScoresOut(
        run_id=run.id,
        ts=run.ts,
        model_id=run.model_id,
        selected=sorted(run.target_weights),
        scores=sorted(run.scores.items(), key=lambda kv: (-kv[1], kv[0])),
    )
