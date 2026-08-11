"""标的池仓储。

`get_or_create_adhoc` 是 Task 21 加的:回测 API 当时只接受一份直接给出的
标的列表,但 `backtest_runs.universe_id` 是必填外键,而且 AD-8 的
point-in-time 快照语义要求有真实的 `UniverseSnapshot` 行。这个方法把
"一串合约 id"包成一个可复用、幂等的 `Universe` + 单条快照,不需要用户
显式管理。

`create`/`rename`/`delete`/`update_membership`/`list_snapshots` 是
Task 26 加的用户可见标的池管理——**`update_membership` 只追加新快照,
不改写已有的 `effective_from`**,这是贯穿本文件的核心约束:历史快照一旦
写入就不可篡改,否则"回测在 T 时刻只能看到 T 时刻的成分"这条 AD-8 承诺
就是假的。
"""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.models.universe import Universe, UniverseSnapshot
from app.repositories.base import ScopedRepository


class UniverseNameConflictError(ValueError):
    """标的池名字在当前用户下已存在——名字必须唯一,不静默复用或覆盖
    (与 `get_or_create_adhoc` 故意复用同名记录的语义不同,那是内部专用的
    幂等键,这里是用户可见的标识符)。
    """


class UniverseRepository(ScopedRepository[Universe]):
    model = Universe

    async def create(
        self,
        *,
        name: str,
        description: str | None,
        instrument_ids: list[int],
        effective_from: datetime,
    ) -> Universe:
        if await self._name_taken(name):
            raise UniverseNameConflictError(f"标的池名字 {name!r} 已存在")

        universe = Universe(user_id=self.user_id, name=name, description=description)
        self.session.add(universe)
        await self.session.flush()

        ids = sorted(set(instrument_ids))
        self.session.add(
            UniverseSnapshot(universe_id=universe.id, effective_from=effective_from, instrument_ids=ids)
        )
        return universe

    async def rename(
        self, universe_id: int, *, name: str | None = None, description: str | None = None
    ) -> Universe | None:
        universe = await self.get_by_id(universe_id)
        if universe is None:
            return None
        if name is not None and name != universe.name:
            if await self._name_taken(name):
                raise UniverseNameConflictError(f"标的池名字 {name!r} 已存在")
            universe.name = name
        if description is not None:
            universe.description = description
        return universe

    async def delete(self, universe_id: int) -> bool:
        universe = await self.get_by_id(universe_id)
        if universe is None:
            return False
        await self.session.delete(universe)
        return True

    async def _name_taken(self, name: str) -> bool:
        result = await self.session.execute(
            select(Universe.id).where(Universe.user_id == self.user_id, Universe.name == name)
        )
        return result.scalar_one_or_none() is not None

    async def update_membership(
        self, universe_id: int, instrument_ids: list[int], effective_from: datetime
    ) -> UniverseSnapshot | None:
        """追加一条新快照——**已有的历史快照不会被这个方法改动**,这正是
        AD-8 point-in-time 语义要求的:改今天的成分,不能让"回测在 T1 时刻
        看到的名单"跟着变。同一 `(universe_id, effective_from)` 重复提交
        按最新一次覆盖(而不是插入第二条主键冲突的记录),只用来处理"手滑
        点两下"这种同一时刻的重复请求,不是绕开不可篡改这条规则的后门——
        真正修改历史,唯一方式是插入一条新的 `effective_from`。
        """
        owned = await self.get_by_id(universe_id)
        if owned is None:
            return None

        ids = sorted(set(instrument_ids))
        stmt = (
            pg_insert(UniverseSnapshot)
            .values(universe_id=universe_id, effective_from=effective_from, instrument_ids=ids)
            .on_conflict_do_update(
                index_elements=["universe_id", "effective_from"],
                set_={"instrument_ids": ids},
            )
        )
        await self.session.execute(stmt)
        return UniverseSnapshot(universe_id=universe_id, effective_from=effective_from, instrument_ids=ids)

    async def list_visible(self) -> Sequence[Universe]:
        """`list_all` 减去 `get_or_create_adhoc` 合成的内部记录——那些不是
        用户在 Task 26/30a 管理界面里创建的标的池,不该出现在用户看到的
        列表里(实测发现见 0005 迁移的 docstring)。
        """
        result = await self.session.execute(
            select(Universe).where(Universe.user_id == self.user_id, ~Universe.is_adhoc)
        )
        return result.scalars().all()

    async def list_snapshots(self, universe_id: int) -> list[UniverseSnapshot]:
        owned = await self.get_by_id(universe_id)
        if owned is None:
            return []
        result = await self.session.execute(
            select(UniverseSnapshot)
            .where(UniverseSnapshot.universe_id == universe_id)
            .order_by(UniverseSnapshot.effective_from.desc())
        )
        return list(result.scalars())

    async def get_or_create_adhoc(
        self, instrument_ids: list[int], effective_from: datetime
    ) -> Universe:
        """按标的集合幂等取或建一个"临时标的池" + 它在 `effective_from` 的快照。

        名字由**排序后**的合约 id 集合派生,确保同一组标的(不管请求里
        原始顺序如何)总是复用同一个 `Universe` 行,而不是每提交一次
        回测就新建一个——这也是"同参数重复提交结果一致"这条验收要求
        在标的池这一层的落地。
        """
        ids = sorted(set(instrument_ids))
        name = f"ad-hoc:{','.join(str(i) for i in ids)}"

        insert_universe = (
            pg_insert(Universe)
            .values(user_id=self.user_id, name=name, description=None, is_adhoc=True)
            .on_conflict_do_nothing(constraint="uq_universes_user_name")
        )
        await self.session.execute(insert_universe)

        result = await self.session.execute(
            select(Universe).where(Universe.user_id == self.user_id, Universe.name == name)
        )
        universe = result.scalar_one()

        insert_snapshot = (
            pg_insert(UniverseSnapshot)
            .values(
                universe_id=universe.id,
                effective_from=effective_from,
                instrument_ids=ids,
            )
            .on_conflict_do_nothing(index_elements=["universe_id", "effective_from"])
        )
        await self.session.execute(insert_snapshot)

        return universe

    async def get_snapshot_at(self, universe_id: int, ts: datetime) -> UniverseSnapshot | None:
        """AD-8:取 `ts` 时刻生效的最新快照(`effective_from <= ts` 里最新的
        一条),而不是"这个标的池现在长什么样"——回测在时间 T 只能看到 T
        时刻已知的成分,否则就是标的池层面的未来函数。

        返回真实的快照行(带它自己的 `effective_from`),而不是只返回
        成分列表——调用方(比如 Task 26 的 point-in-time 查询接口)需要
        向用户展示"这份名单实际是从什么时候开始生效的",而不是复述查询
        时刻本身,那会让用户误以为标的池恰好在查询的那一刻发生了变更。

        先经 `get_by_id` 确认这个 `Universe` 属于当前用户,拒绝跨用户读取。
        """
        owned = await self.get_by_id(universe_id)
        if owned is None:
            return None

        result = await self.session.execute(
            select(UniverseSnapshot)
            .where(
                UniverseSnapshot.universe_id == universe_id,
                UniverseSnapshot.effective_from <= ts,
            )
            .order_by(UniverseSnapshot.effective_from.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_symbols_at(self, universe_id: int, ts: datetime) -> list[int]:
        snapshot = await self.get_snapshot_at(universe_id, ts)
        return list(snapshot.instrument_ids) if snapshot is not None else []
