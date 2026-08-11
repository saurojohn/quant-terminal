"""策略定义的仓储(Task 21)。

内置策略(见 `app/strategies/registry.py`)要在 `strategies` 表里有一行,
`backtest_runs.strategy_id` 才有东西可以外键指向——本项目当前没有"创建
策略"的用户界面(那是 Phase 5+ 之后自定义策略功能的事),所以用一个幂等
的 get-or-create 补上这行,而不是另起一个 CRUD 接口。
"""

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.strategy import Strategy
from app.repositories.base import ScopedRepository


class StrategyRepository(ScopedRepository[Strategy]):
    model = Strategy

    async def get_or_create_builtin(
        self, *, code_ref: str, display_name: str, params_schema: dict[str, object]
    ) -> Strategy:
        """按 `(user_id, code_ref)` 幂等取或建。`code_ref` 是注册表 key。

        `uq_strategies_user_code_ref`(见迁移 0002)保证这里的 `ON CONFLICT`
        真正原子——先查后插在并发首次调用时会有竞态窗口。
        """
        insert_stmt = (
            pg_insert(Strategy)
            .values(
                user_id=self.user_id,
                name=display_name,
                code_ref=code_ref,
                params_schema=params_schema,
            )
            .on_conflict_do_nothing(constraint="uq_strategies_user_code_ref")
        )
        await self.session.execute(insert_stmt)

        result = await self.session.execute(
            select(Strategy).where(
                Strategy.user_id == self.user_id, Strategy.code_ref == code_ref
            )
        )
        return result.scalar_one()


async def seed_builtin_strategies(session: AsyncSession, user_id: int) -> dict[str, int]:
    """把 `app.strategies.registry` 里的全部内置策略幂等写入,返回 `{key: id}`。

    供 `GET /api/strategies` 与提交回测时调用——不要求运维额外跑一次
    seed 命令,策略行在第一次被用到时自然出现。
    """
    from app.strategies.registry import list_strategies, params_schema

    repo = StrategyRepository(session, user_id)
    ids: dict[str, int] = {}
    for descriptor in list_strategies():
        row = await repo.get_or_create_builtin(
            code_ref=descriptor.key,
            display_name=descriptor.display_name,
            params_schema=params_schema(descriptor.key),
        )
        ids[descriptor.key] = row.id
    return ids
