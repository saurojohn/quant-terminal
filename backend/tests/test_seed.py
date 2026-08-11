"""默认用户 seed 脚本的幂等性(Task 3)。"""

from sqlalchemy.ext.asyncio import AsyncSession

from app.scripts.seed import DEFAULT_USER_EMAIL, seed_default_user


class TestSeedDefaultUser:
    async def test_creates_default_user_when_absent(self, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        assert user.email == DEFAULT_USER_EMAIL

    async def test_idempotent_when_run_twice(self, db_session: AsyncSession) -> None:
        first = await seed_default_user(db_session)
        second = await seed_default_user(db_session)
        assert first.id == second.id
