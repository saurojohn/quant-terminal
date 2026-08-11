"""因子计算结果的读写(Task 27)。

不带 `user_id` 作用域——因子值是从公共行情数据算出来的客观量,不属于
任何用户(与 `MarketDataRepository` 同样的理由,对比 `ScopedRepository`)。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import desc, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.market_data import FactorValue as FactorValueRow


@dataclass(frozen=True)
class FactorValueInput:
    instrument_id: int
    factor_name: str
    ts: datetime
    value: float
    rank_pct: float | None


class FactorRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def upsert_values(self, rows: Sequence[FactorValueInput]) -> int:
        """批量落库。**用 DO UPDATE 而不是 DO NOTHING**——与
        `MarketDataRepository` 的历史行情故意用 DO NOTHING(收盘就不再变)
        不同,因子值在同一个 `(instrument_id, factor_name, ts)` 上重算
        是正常操作(比如换了因子实现、修了 bug 后重跑),应该覆盖旧值,
        不是把第一次算出来的(可能是错的)结果焊死。
        """
        if not rows:
            return 0
        values = [
            {
                "instrument_id": r.instrument_id,
                "factor_name": r.factor_name,
                "ts": r.ts,
                "value": r.value,
                "rank_pct": r.rank_pct,
            }
            for r in rows
        ]
        statement = pg_insert(FactorValueRow).values(values)
        statement = statement.on_conflict_do_update(
            index_elements=["instrument_id", "factor_name", "ts"],
            set_={"value": statement.excluded.value, "rank_pct": statement.excluded.rank_pct},
        )
        await self.session.execute(statement)
        return len(values)

    async def load_cross_section(self, factor_name: str, ts: datetime) -> list[FactorValueRow]:
        """某个因子在 `ts` 这个确切时刻的横截面(所有标的)。"""
        result = await self.session.execute(
            select(FactorValueRow).where(
                FactorValueRow.factor_name == factor_name, FactorValueRow.ts == ts
            )
        )
        return list(result.scalars())

    async def load_latest_value(
        self, instrument_id: int, factor_name: str, as_of: datetime
    ) -> FactorValueRow | None:
        """某个标的在 `as_of` 时刻**已知**的最新因子值(`ts <= as_of` 里最新
        的一条)——选股(Task 29)按这个语义取值,不是要求筛选时刻恰好有
        一条精确匹配的记录。与 `UniverseRepository.get_snapshot_at` 是
        同一个 point-in-time 读法。
        """
        result = await self.session.execute(
            select(FactorValueRow)
            .where(
                FactorValueRow.instrument_id == instrument_id,
                FactorValueRow.factor_name == factor_name,
                FactorValueRow.ts <= as_of,
            )
            .order_by(desc(FactorValueRow.ts))
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def load_series(
        self, instrument_id: int, factor_name: str, start: datetime | None = None, end: datetime | None = None
    ) -> list[FactorValueRow]:
        """某个标的、某个因子的时间序列——因子评价(Task 28)算 IC 时序要用。"""
        statement = select(FactorValueRow).where(
            FactorValueRow.instrument_id == instrument_id, FactorValueRow.factor_name == factor_name
        )
        if start is not None:
            statement = statement.where(FactorValueRow.ts >= start)
        if end is not None:
            statement = statement.where(FactorValueRow.ts <= end)
        result = await self.session.execute(statement.order_by(FactorValueRow.ts))
        return list(result.scalars())
