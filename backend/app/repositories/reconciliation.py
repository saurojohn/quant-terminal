"""对账差异台账的仓储。

**不是 `ScopedRepository`**——`ReconciliationBreak` 没有 `user_id` 列,归属
经 `account_id` 外键间接推导,与 `AutoTradeRepository`/`TradingRepository`
同一个设计。归属校验交给调用方(API 层的 `authorize_account`)。
"""

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.reconciliation import ReconciliationBreak

DEFAULT_LIST_LIMIT = 100


class ReconciliationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def latest_for(
        self, account_id: int, instrument_id: int, kind: str
    ) -> ReconciliationBreak | None:
        """这个 (账户, 合约, 类型) 最近的一条,不管有没有核销。

        **按 `id` 而不是 `first_seen_at` 倒序**:同一秒内可能既核销了旧的
        又开了新的,时间戳分不出先后,自增 id 可以。
        """
        result = await self.session.execute(
            select(ReconciliationBreak)
            .where(
                ReconciliationBreak.account_id == account_id,
                ReconciliationBreak.instrument_id == instrument_id,
                ReconciliationBreak.kind == kind,
            )
            .order_by(ReconciliationBreak.id.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def open_break(
        self,
        account_id: int,
        instrument_id: int,
        *,
        kind: str,
        ts: datetime,
        local_qty: Decimal,
        remote_qty: Decimal,
    ) -> ReconciliationBreak:
        row = ReconciliationBreak(
            account_id=account_id,
            instrument_id=instrument_id,
            kind=kind,
            first_seen_at=ts,
            last_seen_at=ts,
            local_qty=local_qty,
            remote_qty=remote_qty,
        )
        self.session.add(row)
        await self.session.flush()
        return row

    async def touch(
        self,
        break_id: int,
        *,
        ts: datetime,
        local_qty: Decimal,
        remote_qty: Decimal,
    ) -> None:
        """老差异又看见一次:更新最后观测时间和当前数量。

        **`first_seen_at` 不动**——"从什么时候开始对不上"是台账最有用的一列,
        它直接圈定了要去交易所翻哪一段流水。每轮都刷新它等于把这个信息毁掉。
        """
        row = await self.session.get(ReconciliationBreak, break_id)
        if row is None:
            return
        row.last_seen_at = ts
        row.local_qty = local_qty
        row.remote_qty = remote_qty

    async def resolve(
        self,
        break_id: int,
        *,
        ts: datetime,
        resolution: str,
        note: str | None,
        acknowledged_delta: Decimal | None,
    ) -> ReconciliationBreak | None:
        """核销一条差异。

        已经核销过的直接返回,不覆盖——重复调用不该把人写的核销说明改掉
        (`disappeared` 那条路径尤其容易撞上:差异消失后每一轮都会再判一次)。
        """
        row = await self.session.get(ReconciliationBreak, break_id)
        if row is None or row.resolved_at is not None:
            return row
        row.resolved_at = ts
        row.resolution = resolution
        row.resolution_note = note
        row.acknowledged_delta = acknowledged_delta
        return row

    async def get(self, account_id: int, break_id: int) -> ReconciliationBreak | None:
        """按 `(account_id, break_id)` 取,不是只按 `break_id`——少了账户
        这一半,任何知道 id 的用户都能核销别人账户的差异。"""
        result = await self.session.execute(
            select(ReconciliationBreak).where(
                ReconciliationBreak.id == break_id,
                ReconciliationBreak.account_id == account_id,
            )
        )
        return result.scalar_one_or_none()

    def _list_query(self, account_id: int, *, open_only: bool) -> Select[tuple[ReconciliationBreak]]:
        query = select(ReconciliationBreak).where(ReconciliationBreak.account_id == account_id)
        if open_only:
            query = query.where(ReconciliationBreak.resolved_at.is_(None))
        return query.order_by(ReconciliationBreak.last_seen_at.desc())

    async def list_for_account(
        self, account_id: int, *, open_only: bool = False, limit: int = DEFAULT_LIST_LIMIT
    ) -> Sequence[ReconciliationBreak]:
        result = await self.session.execute(self._list_query(account_id, open_only=open_only).limit(limit))
        return result.scalars().all()

    async def count_open(self, account_id: int) -> int:
        """未核销的条数,给界面上的角标用。

        **单独查一次而不是 `len(list_for_account(open_only=True))`**:列表
        有 limit,数量没有——101 条差异不该显示成 100。
        """
        result = await self.session.execute(
            select(func.count())
            .select_from(ReconciliationBreak)
            .where(
                ReconciliationBreak.account_id == account_id,
                ReconciliationBreak.resolved_at.is_(None),
            )
        )
        return result.scalar_one()
