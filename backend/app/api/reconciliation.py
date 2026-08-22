"""对账差异台账:查看与人工核销。

**在此之前,持仓对不上这件事只存在于日志里。** 现在它有了一份台账:哪些差异
还开着、每条从什么时候开始、谁核销的、说明是什么。

核销做的是"人看过、认了",**不修改任何财务数据**——我们不知道那笔缺失的变化
是什么价格、什么手续费、什么时间发生的,凭空补一行 `Fill` 就是编造账目(与
`_check_position_drift` 的"只告警不自动修正"是同一条原则)。
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.paper import authorize_account
from app.auth.dependencies import build_current_user_dependency
from app.db import get_session
from app.models.reconciliation import ReconciliationBreak
from app.models.user import User
from app.repositories.instrument import InstrumentRepository
from app.repositories.reconciliation import ReconciliationRepository

router = APIRouter(prefix="/api/paper", tags=["reconciliation"])


async def _session() -> AsyncIterator[AsyncSession]:
    async with get_session() as session:
        yield session


_current_user = build_current_user_dependency(_session)


class ReconciliationBreakOut(BaseModel):
    id: int
    symbol: str
    kind: str
    first_seen_at: datetime
    last_seen_at: datetime
    local_qty: Decimal
    remote_qty: Decimal
    delta: Decimal
    resolved_at: datetime | None
    resolution: str | None
    resolution_note: str | None
    acknowledged_delta: Decimal | None


class AcknowledgeIn(BaseModel):
    note: str = Field(min_length=1, max_length=2000)
    """核销说明。**必填**——一条没写理由的核销在台账上等于没有:三个月后
    没人记得当初为什么认了这个差异,而台账存在的全部意义就是那个时候还能
    查得出来。"""


async def _to_out(
    row: ReconciliationBreak, symbol_by_id: dict[int, str]
) -> ReconciliationBreakOut:
    return ReconciliationBreakOut(
        id=row.id,
        symbol=symbol_by_id.get(row.instrument_id, f"#{row.instrument_id}"),
        kind=row.kind,
        first_seen_at=row.first_seen_at,
        last_seen_at=row.last_seen_at,
        local_qty=row.local_qty,
        remote_qty=row.remote_qty,
        delta=row.remote_qty - row.local_qty,
        resolved_at=row.resolved_at,
        resolution=row.resolution,
        resolution_note=row.resolution_note,
        acknowledged_delta=row.acknowledged_delta,
    )


@router.get(
    "/accounts/{account_id}/reconciliation/breaks",
    response_model=list[ReconciliationBreakOut],
)
async def list_reconciliation_breaks(
    account_id: int,
    open_only: bool = False,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> list[ReconciliationBreakOut]:
    """对账差异台账。

    默认连已核销的一起返回:**核销不是删除**,历史上那段缺口真实存在过,
    盈亏归因和税务记录都受它影响。`open_only=true` 给"现在还有什么没处理"
    那个视图用。
    """
    await authorize_account(account_id, session, user.id)
    rows = await ReconciliationRepository(session).list_for_account(
        account_id, open_only=open_only
    )
    instrument_repo = InstrumentRepository(session)
    instruments = await instrument_repo.get_by_ids([row.instrument_id for row in rows])
    symbol_by_id = {iid: inst.symbol for iid, inst in instruments.items()}
    return [await _to_out(row, symbol_by_id) for row in rows]


@router.post(
    "/accounts/{account_id}/reconciliation/breaks/{break_id}/acknowledge",
    response_model=ReconciliationBreakOut,
)
async def acknowledge_reconciliation_break(
    account_id: int,
    break_id: int,
    body: AcknowledgeIn,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> ReconciliationBreakOut:
    """人工核销一条差异。

    **核销的是当时那个差额,不是这个合约。** 记下 `acknowledged_delta` 之后,
    差额没变就不再通知,一变就重新报——"我接受这个已知的 -1.5 ETH 缺口,但它
    要是变了得告诉我"。少了这一步,一次核销等于永久静音这个合约,在已知缺口
    之上又发生的新事再也没人会知道。

    **不修改任何财务数据。** 台账上记的是"人看过、认了",本地成交流水该缺
    的还是缺着。
    """
    await authorize_account(account_id, session, user.id)
    repo = ReconciliationRepository(session)
    row = await repo.get(account_id, break_id)
    if row is None:
        raise HTTPException(status_code=404, detail="对账差异不存在")
    if row.resolved_at is not None:
        # 409 而不是 404:它确实存在,只是已经处理过了。重复核销会把上一个人
        # 写的说明覆盖掉,那是台账最不该发生的事。
        raise HTTPException(status_code=409, detail="这条差异已经核销过了")

    resolved = await repo.resolve(
        row.id,
        ts=datetime.now(UTC),
        resolution="acknowledged",
        note=body.note,
        acknowledged_delta=row.remote_qty - row.local_qty,
    )
    assert resolved is not None  # 上面刚确认过它存在且未核销
    await session.commit()

    instruments = await InstrumentRepository(session).get_by_ids([resolved.instrument_id])
    return await _to_out(resolved, {iid: i.symbol for iid, i in instruments.items()})
