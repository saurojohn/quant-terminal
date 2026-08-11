"""强制 user_id 作用域的仓储基类。

带 `user_id` 列的表(users/universes/accounts/strategies/backtest_runs)是用户
直属资源,必须经这个基类访问——多用户体系从数据模型第一天就设计好(见
DESIGN.md AD-4),不是等出了跨租户泄露事故才补上的补丁。

不带 `user_id` 列的表(instruments、klines 等共享行情数据,或 positions/orders
这类通过 account_id 间接归属用户的表)不适用本基类,`__init_subclass__` 会在
类定义阶段就拒绝这种误用——不必等到运行时才发现某个仓储忘了做作用域过滤。
"""

from collections.abc import Sequence
from typing import Any, ClassVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


class ScopedRepository[ModelT]:
    """子类必须设置 `model` 为一个直接带 `user_id` 外键列的 ORM 模型。"""

    model: ClassVar[type[Any]]

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        if "model" not in cls.__dict__:
            # 允许中间的抽象子类不声明 model(目前没有这种用法,但不封死可能性)。
            return
        if not hasattr(cls.model, "user_id"):
            raise TypeError(
                f"{cls.__name__}.model = {cls.model.__name__} 没有 user_id 列,"
                "不能用 ScopedRepository 管理——该表不是用户直属资源,"
                "共享数据或需经外键间接归属用户的表需要专门设计的仓储。"
            )

    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self.session = session
        self.user_id = user_id

    async def get_by_id(self, id_: int) -> ModelT | None:
        """按主键查询,同时要求属于当前作用域的用户。

        跨用户访问不会报错,也不会抛异常——它只是"找不到"(返回 None),
        和真正不存在的记录在外部观感上完全一致,不泄露"这条记录属于别人"的信息。
        """
        stmt = select(self.model).where(
            self.model.id == id_, self.model.user_id == self.user_id
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_all(self) -> Sequence[ModelT]:
        stmt = select(self.model).where(self.model.user_id == self.user_id)
        result = await self.session.execute(stmt)
        return result.scalars().all()
