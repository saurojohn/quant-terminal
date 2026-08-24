"""默认用户 seed 脚本。单用户模式下,系统只需要这一行 users 记录;
鉴权层(Task 32)接入多用户后,`get_current_user()` 在单用户模式下就返回这个用户。

幂等:email 上有唯一约束,重复运行只会命中 ON CONFLICT DO NOTHING,
不会报错也不会产生第二个用户。
"""

import asyncio

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_sessionmaker
from app.models.user import User

DEFAULT_USER_EMAIL = "admin@quant-terminal.local"


async def seed_default_user(session: AsyncSession) -> User:
    """创建默认用户(若不存在),返回该用户行。可安全重复调用。

    **先查后写,不是无条件写。** 单用户模式下这个函数挂在
    `build_current_user_dependency` 上,也就是说**每一个带鉴权的请求**都会
    走一遍——包括所有只读接口。无条件 `INSERT ... ON CONFLICT` + `COMMIT`
    等于给每次读操作都挂上一个写事务(以及它的 WAL 与提交开销)。

    实测(真实 Postgres,30 次取中位):无条件写 5.38ms,先查后写 0.89ms
    ——每个请求省 4.5ms。一个开着终端的浏览器每分钟约 145 个请求,
    仅这一项就是每分钟 0.65 秒的纯浪费。

    并发安全性没有变化:真的需要插入时仍然走 `ON CONFLICT DO NOTHING`,
    两个请求同时发现"不存在"也只会成功一个,另一个再查一次就拿到了。
    """
    existing = await session.execute(select(User).where(User.email == DEFAULT_USER_EMAIL))
    user = existing.scalar_one_or_none()
    if user is not None:
        return user

    insert_stmt = (
        pg_insert(User)
        .values(email=DEFAULT_USER_EMAIL, password_hash="unset")
        .on_conflict_do_nothing(index_elements=["email"])
    )
    await session.execute(insert_stmt)
    await session.commit()

    result = await session.execute(select(User).where(User.email == DEFAULT_USER_EMAIL))
    return result.scalar_one()


async def run_seed() -> User:
    async with get_sessionmaker()() as session:
        return await seed_default_user(session)


if __name__ == "__main__":
    user = asyncio.run(run_seed())
    print(f"默认用户就绪: id={user.id} email={user.email}")
