"""紧急停止与紧急平仓。

**为什么单独一个路由文件:** 这两个端点的读者是"出事了、现在就要停"的人,
它们不属于任何一个日常操作的分组。放在 `paper.py` 里会被几十个查询端点埋
起来,而它们的可发现性本身就是功能的一部分。

三个端点,按不可逆程度排列:

  1. `POST /api/emergency/stop-all` —— 关掉**全部**账户的自动调仓。完全可逆,
     仓位一动不动。
  2. `POST /api/emergency/accounts/{id}/close-all` —— 撤单 + 平掉某个账户的
     全部仓位。**不可逆。**
  3. 没有"一键平掉所有账户"。刻意不做:跨账户的批量不可逆操作,一次误点的
     代价太大,而真到那个份上多点几下不是瓶颈。
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.paper import _live_exchange_error_to_http, _load_engine, authorize_account
from app.auth.dependencies import build_current_user_dependency
from app.db import get_session
from app.models.user import User
from app.repositories.auto_trade import AutoTradeRepository
from app.repositories.trading import TradingRepository
from app.services.emergency import close_all_positions
from app.services.live_engine import LiveExchangeUnavailableError

router = APIRouter(prefix="/api/emergency", tags=["emergency"])


async def _session() -> AsyncIterator[AsyncSession]:
    async with get_session() as session:
        yield session


_current_user = build_current_user_dependency(_session)


class StopAllOut(BaseModel):
    stopped_account_ids: list[int]
    """本次真正从"启用"改成"停止"的账户。已经停着的不计入——回显一个
    没有发生的变更会让人以为刚才误停了什么。"""

    note: str


class CloseAllIn(BaseModel):
    confirm: str = Field(
        description='必须原样填 "CLOSE"。这是一个不可逆动作的最后一道闸。'
    )


class CloseAllOut(BaseModel):
    cancelled_orders: list[int]
    closed: list[dict[str, object]]
    failed: list[dict[str, object]]
    fully_flat: bool
    note: str


@router.post("/stop-all", response_model=StopAllOut)
async def stop_all_auto_trading(
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> StopAllOut:
    """关掉当前用户全部账户的自动调仓。**不动任何仓位。**

    没有确认参数:这个动作完全可逆(重新勾选即可恢复),而在需要用它的
    时刻,多一次确认只会拖慢。真正危险的是下面那个平仓端点。
    """
    trading_repo = TradingRepository(session)
    auto_repo = AutoTradeRepository(session)

    stopped: list[int] = []
    # 只动当前用户自己的账户——`AutoTradeRepository` 不是 `ScopedRepository`,
    # 用户边界必须在这一层显式划出来,否则一个用户的"全部停止"会停掉别人的。
    accounts = [
        *await trading_repo.list_accounts(user.id),
        *await trading_repo.list_live_accounts(user.id),
    ]
    for account in accounts:
        config = await auto_repo.get_config(account.id)
        if config is None or not config.enabled:
            continue
        config.enabled = False
        stopped.append(account.id)
    await session.commit()

    return StopAllOut(
        stopped_account_ids=stopped,
        note=(
            "已关闭上述账户的自动调仓。**持仓与挂单没有变动**——"
            "如需平仓请对具体账户单独执行紧急平仓。"
        ),
    )


@router.post("/accounts/{account_id}/close-all", response_model=CloseAllOut)
async def close_all(
    account_id: int,
    body: CloseAllIn,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> CloseAllOut:
    """撤掉全部挂单,并对每个持仓下一张 reduce_only 市价单。

    **不可逆**:会真实实现浮亏、付出手续费与滑点。因此要求请求体里原样带上
    `confirm="CLOSE"` —— 一个误发的 POST(前端 bug、重复点击、手滑的 curl)
    不该能平掉一个账户。

    顺带把自动调仓也关掉:平完仓却留着自动调仓开着,下一个 tick 会立刻把
    仓位重新开回来,那样这次平仓除了付手续费之外什么都没做成。
    """
    if body.confirm != "CLOSE":
        raise HTTPException(
            status_code=422,
            detail='紧急平仓不可逆,必须在请求体里带上 confirm="CLOSE" 才会执行',
        )

    await authorize_account(account_id, session, user.id)

    # **先停自动调仓再平仓**,顺序要紧:反过来的话,平仓与下一个 tick 之间
    # 存在一个窗口,tick 会把刚平掉的仓位重新开出来。
    auto_repo = AutoTradeRepository(session)
    config = await auto_repo.get_config(account_id)
    if config is not None and config.enabled:
        config.enabled = False
        await session.commit()

    async with _load_engine(account_id, session, user.id) as engine:
        try:
            result = await close_all_positions(engine, ts=datetime.now(UTC))
        except LiveExchangeUnavailableError as exc:
            raise _live_exchange_error_to_http(exc) from exc
    await session.commit()

    return CloseAllOut(
        cancelled_orders=result.cancelled_orders,
        closed=result.closed,
        failed=result.failed,
        fully_flat=result.fully_flat,
        note=(
            "平仓单已发出,自动调仓已关闭。**市价单发出不等于已经成交**——"
            "请到持仓列表(或交易所后台)确认仓位确实归零,尤其是流动性差的合约。"
            if result.fully_flat
            else "部分持仓平仓失败,详见 failed。**这些仓位仍然在场**,请手动处理。"
        ),
    )
