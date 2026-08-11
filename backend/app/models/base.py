"""ORM 基类。

这里的模型是**持久化层**,与 `app.domain` 下的纯值对象是两套独立的表示——
撮合内核(Task 8+)只操作 `app.domain` 的对象,不直接依赖 SQLAlchemy,
保证内核是不含 IO 的纯函数(AD-1)。仓储层(`app.repositories`)负责在两者之间转换。
"""

from collections.abc import Sequence
from enum import Enum
from typing import Any

from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass


def str_enum_column[EnumT: Enum](enum_cls: type[EnumT], name: str) -> SAEnum:
    """构造一个以 VARCHAR + CHECK 约束存储的枚举列(native_enum=False)。

    不使用 Postgres 原生 ENUM 类型:原生枚举增删值需要 ALTER TYPE,在 Alembic
    迁移历史中处理起来很别扭;CHECK 约束的写法在 schema 演进阶段更省心。
    """

    def values(enum: type[EnumT]) -> Sequence[Any]:
        return [member.value for member in enum]

    return SAEnum(enum_cls, name=name, native_enum=False, values_callable=values)
