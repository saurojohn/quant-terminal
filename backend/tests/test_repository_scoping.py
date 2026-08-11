"""仓储层用户作用域测试(Task 3)。

需要 docker-compose 的 postgres 正在运行且已跑过 `alembic upgrade head`。

覆盖:
1. 结构性拒绝——`ScopedRepository` 子类的 `model` 若没有 `user_id` 列,
   在类定义阶段就报错,而不是等到运行时才暴露某个仓储忘了做作用域过滤。
2. 运行时——用户 A 无法通过仓储读取用户 B 拥有的数据("绕过作用域的查询
   被检测到并失败":不是抛异常泄露"这条记录属于别人",而是表现为"找不到"。
"""

from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import AccountMode, MarginMode, PositionMode
from app.models.account import Account
from app.models.instrument import Instrument
from app.models.user import User
from app.repositories.account import AccountRepository
from app.repositories.base import ScopedRepository


def test_scoped_repository_rejects_model_without_user_id() -> None:
    """Instrument 是共享行情数据,没有 user_id 列——用 ScopedRepository 管理是误用,
    必须在类定义阶段就报错。"""
    with pytest.raises(TypeError, match="没有 user_id 列"):

        class BadRepository(ScopedRepository[Instrument]):
            model = Instrument


async def _make_user(session: AsyncSession, email: str) -> User:
    user = User(email=email, password_hash="unset")
    session.add(user)
    await session.flush()
    return user


async def _make_account(session: AsyncSession, user_id: int, name: str) -> Account:
    account = Account(
        user_id=user_id,
        mode=AccountMode.PAPER,
        name=name,
        settle_currency="USDT",
        wallet_balance=Decimal(10000),
        margin_mode=MarginMode.CROSS,
        position_mode=PositionMode.ONE_WAY,
        maker_fee=Decimal("-0.0001"),
        taker_fee=Decimal("0.00075"),
    )
    session.add(account)
    await session.flush()
    return account


class TestAccountRepositoryScoping:
    async def test_user_cannot_read_another_users_account_by_id(
        self, db_session: AsyncSession
    ) -> None:
        alice = await _make_user(db_session, "alice@example.com")
        bob = await _make_user(db_session, "bob@example.com")
        bob_account = await _make_account(db_session, bob.id, "Bob 的模拟盘账户")

        alice_repo = AccountRepository(db_session, user_id=alice.id)
        result = await alice_repo.get_by_id(bob_account.id)

        assert result is None

    async def test_user_can_read_own_account(self, db_session: AsyncSession) -> None:
        alice = await _make_user(db_session, "alice2@example.com")
        alice_account = await _make_account(db_session, alice.id, "Alice 的模拟盘账户")

        alice_repo = AccountRepository(db_session, user_id=alice.id)
        result = await alice_repo.get_by_id(alice_account.id)

        assert result is not None
        assert result.id == alice_account.id

    async def test_list_all_excludes_other_users_data(self, db_session: AsyncSession) -> None:
        alice = await _make_user(db_session, "alice3@example.com")
        bob = await _make_user(db_session, "bob3@example.com")
        await _make_account(db_session, alice.id, "Alice A")
        await _make_account(db_session, bob.id, "Bob A")

        alice_repo = AccountRepository(db_session, user_id=alice.id)
        accounts = await alice_repo.list_all()

        assert len(accounts) == 1
        assert all(a.user_id == alice.id for a in accounts)

    async def test_nonexistent_id_and_other_users_id_are_indistinguishable(
        self, db_session: AsyncSession
    ) -> None:
        """越权访问不应该以"这条记录存在但不属于你"的方式暴露信息——
        不存在的 id 和别人的 id,从 Alice 的视角看必须是同一种"找不到"。"""
        alice = await _make_user(db_session, "alice4@example.com")
        bob = await _make_user(db_session, "bob4@example.com")
        bob_account = await _make_account(db_session, bob.id, "Bob A")

        alice_repo = AccountRepository(db_session, user_id=alice.id)

        result_for_others_id = await alice_repo.get_by_id(bob_account.id)
        result_for_nonexistent_id = await alice_repo.get_by_id(bob_account.id + 10_000)

        assert result_for_others_id is None
        assert result_for_nonexistent_id is None
