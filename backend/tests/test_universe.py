"""标的池仓储(Task 26)。

**`TestSurvivorshipBias` 是这个文件存在的全部理由。** AD-8 的承诺是
"回测在时间 T 只能看到 T 时刻已知的成分"——如果标的池的成分变更悄悄篡改了
历史快照,而不是追加一条新记录,这条承诺就是假的:用今天的名单去跑
历史回测,天然排除掉期间下架/归零的合约,收益会被系统性高估。这个文件
直接构造"标的在 T1 加入、T2 移除"的场景,断言 T0(早于 T1)时刻看不到它、
T1~T2 之间能看到、T2 之后又看不到——而不是只测"最新状态对不对"。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.domain.instruments import Instrument
from app.models.user import User
from app.repositories.instrument import InstrumentRepository
from app.repositories.universe import UniverseNameConflictError, UniverseRepository
from app.scripts.seed import seed_default_user

STRANGER_USER_ID = 999_999_999
T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"
SOL = "SOL/USDT:USDT"


def make_instrument(symbol: str, exchange: str = "gateio") -> Instrument:
    base = symbol.split("/")[0]
    return Instrument(
        id=0, exchange=exchange, symbol=symbol, raw_symbol=f"{base}_USDT",
        contract_type=ContractType.LINEAR_PERP, base=base, quote="USDT", settle="USDT",
        tick_size=Decimal("0.1"), qty_step=Decimal("0.001"), min_qty=Decimal("0.001"),
        min_notional=Decimal(0), contract_size=Decimal(1), max_leverage=100,
        margin_model=MarginModel.RISK_LIMIT, margin_tiers=[], funding_interval_hours=8,
        status=InstrumentStatus.TRADING, listed_at=T0 - 365 * HOUR * 24, delisted_at=None,
    )


async def _seed_instruments(session: AsyncSession, symbols: list[str]) -> dict[str, int]:
    ids = await InstrumentRepository(session).upsert_many([make_instrument(s) for s in symbols])
    return ids


async def _seed_second_user(session: AsyncSession) -> User:
    """`STRANGER_USER_ID` 是纯读路径隔离测试用的哨兵 id(不对应真实行,
    SELECT 查不到即可)——但 `create()` 会真的 INSERT 一行,`universes.
    user_id` 有外键约束,必须指向一个真实存在的用户,不能复用那个哨兵。
    """
    user = User(email="second-user@example.com", password_hash="unset")
    session.add(user)
    await session.flush()
    return user


class TestCreate:
    async def test_creates_a_universe_with_an_initial_snapshot(self, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        ids = await _seed_instruments(db_session, [BTC, ETH])
        repo = UniverseRepository(db_session, user.id)

        universe = await repo.create(
            name="my-universe", description="测试", instrument_ids=[ids[BTC], ids[ETH]],
            effective_from=T0,
        )

        assert universe.name == "my-universe"
        assert await repo.get_symbols_at(universe.id, T0) == sorted([ids[BTC], ids[ETH]])

    async def test_rejects_a_duplicate_name_for_the_same_user(self, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        ids = await _seed_instruments(db_session, [BTC])
        repo = UniverseRepository(db_session, user.id)
        await repo.create(name="dup", description=None, instrument_ids=[ids[BTC]], effective_from=T0)

        with pytest.raises(UniverseNameConflictError):
            await repo.create(name="dup", description=None, instrument_ids=[ids[BTC]], effective_from=T0)

    async def test_same_name_is_allowed_across_different_users(self, db_session: AsyncSession) -> None:
        user_a = await seed_default_user(db_session)
        user_b = await _seed_second_user(db_session)
        ids = await _seed_instruments(db_session, [BTC])
        await UniverseRepository(db_session, user_a.id).create(
            name="shared-name", description=None, instrument_ids=[ids[BTC]], effective_from=T0
        )
        # 第二个用户用同一个名字不该报错——唯一约束是 (user_id, name),不是全局唯一。
        other_repo = UniverseRepository(db_session, user_b.id)
        universe = await other_repo.create(
            name="shared-name", description=None, instrument_ids=[ids[BTC]], effective_from=T0
        )
        assert universe.name == "shared-name"


class TestListVisible:
    """`get_or_create_adhoc`(Task 21)合成的内部标的池不该出现在用户可见
    列表里——实测发现:Task 30a 浏览器验证时,标的池管理界面的列表里出现了
    本 session 早些时候回测联调时自动生成的 `ad-hoc:53,54`,见 0005 迁移。
    """

    async def test_excludes_adhoc_universes_but_includes_user_created_ones(
        self, db_session: AsyncSession
    ) -> None:
        user = await seed_default_user(db_session)
        ids = await _seed_instruments(db_session, [BTC, ETH])
        repo = UniverseRepository(db_session, user.id)

        await repo.create(
            name="my-universe", description=None, instrument_ids=[ids[BTC]], effective_from=T0
        )
        await repo.get_or_create_adhoc([ids[BTC], ids[ETH]], effective_from=T0)

        visible = await repo.list_visible()

        assert [u.name for u in visible] == ["my-universe"]

    async def test_never_shows_another_users_universes(self, db_session: AsyncSession) -> None:
        user_a = await seed_default_user(db_session)
        user_b = await _seed_second_user(db_session)
        ids = await _seed_instruments(db_session, [BTC])
        await UniverseRepository(db_session, user_b.id).create(
            name="not-mine", description=None, instrument_ids=[ids[BTC]], effective_from=T0
        )

        visible = await UniverseRepository(db_session, user_a.id).list_visible()

        assert visible == []


class TestRename:
    async def test_renames_and_updates_description(self, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        ids = await _seed_instruments(db_session, [BTC])
        repo = UniverseRepository(db_session, user.id)
        universe = await repo.create(
            name="old-name", description="old", instrument_ids=[ids[BTC]], effective_from=T0
        )

        renamed = await repo.rename(universe.id, name="new-name", description="new")

        assert renamed is not None
        assert renamed.name == "new-name"
        assert renamed.description == "new"

    async def test_rejects_renaming_to_an_existing_name(self, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        ids = await _seed_instruments(db_session, [BTC])
        repo = UniverseRepository(db_session, user.id)
        await repo.create(name="taken", description=None, instrument_ids=[ids[BTC]], effective_from=T0)
        universe = await repo.create(
            name="renameable", description=None, instrument_ids=[ids[BTC]], effective_from=T0
        )

        with pytest.raises(UniverseNameConflictError):
            await repo.rename(universe.id, name="taken")

    async def test_returns_none_for_a_foreign_universe(self, db_session: AsyncSession) -> None:
        owner = await seed_default_user(db_session)
        ids = await _seed_instruments(db_session, [BTC])
        universe = await UniverseRepository(db_session, owner.id).create(
            name="owned", description=None, instrument_ids=[ids[BTC]], effective_from=T0
        )

        stranger_repo = UniverseRepository(db_session, STRANGER_USER_ID)
        assert await stranger_repo.rename(universe.id, name="stolen") is None


class TestDelete:
    async def test_deletes_an_owned_universe(self, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        ids = await _seed_instruments(db_session, [BTC])
        repo = UniverseRepository(db_session, user.id)
        universe = await repo.create(
            name="to-delete", description=None, instrument_ids=[ids[BTC]], effective_from=T0
        )

        assert await repo.delete(universe.id) is True
        assert await repo.get_by_id(universe.id) is None

    async def test_cannot_delete_a_foreign_universe(self, db_session: AsyncSession) -> None:
        owner = await seed_default_user(db_session)
        ids = await _seed_instruments(db_session, [BTC])
        universe = await UniverseRepository(db_session, owner.id).create(
            name="owned", description=None, instrument_ids=[ids[BTC]], effective_from=T0
        )

        stranger_repo = UniverseRepository(db_session, STRANGER_USER_ID)
        assert await stranger_repo.delete(universe.id) is False
        # 没被删掉——原主人仍然能查到。
        assert await UniverseRepository(db_session, owner.id).get_by_id(universe.id) is not None


class TestUpdateMembership:
    async def test_appends_a_new_snapshot_without_mutating_the_previous_one(
        self, db_session: AsyncSession
    ) -> None:
        user = await seed_default_user(db_session)
        ids = await _seed_instruments(db_session, [BTC, ETH])
        repo = UniverseRepository(db_session, user.id)
        universe = await repo.create(
            name="evolving", description=None, instrument_ids=[ids[BTC]], effective_from=T0
        )

        await repo.update_membership(universe.id, [ids[BTC], ids[ETH]], T0 + 10 * HOUR)

        # 旧快照原样保留——不能因为后来加了 ETH 就让 T0 时刻的查询也看到它。
        assert await repo.get_symbols_at(universe.id, T0) == [ids[BTC]]
        assert await repo.get_symbols_at(universe.id, T0 + 10 * HOUR) == sorted([ids[BTC], ids[ETH]])

    async def test_resubmitting_the_same_instant_overwrites_only_that_snapshot(
        self, db_session: AsyncSession
    ) -> None:
        """同一时刻重复提交(手滑点两下)按最新一次覆盖,不产生主键冲突,
        也不影响其他时刻的快照。"""
        user = await seed_default_user(db_session)
        ids = await _seed_instruments(db_session, [BTC, ETH, SOL])
        repo = UniverseRepository(db_session, user.id)
        universe = await repo.create(
            name="resubmit", description=None, instrument_ids=[ids[BTC]], effective_from=T0
        )
        await repo.update_membership(universe.id, [ids[ETH]], T0 + HOUR)
        await repo.update_membership(universe.id, [ids[SOL]], T0 + HOUR)  # 同一时刻,覆盖上一条

        assert await repo.get_symbols_at(universe.id, T0) == [ids[BTC]]
        assert await repo.get_symbols_at(universe.id, T0 + HOUR) == [ids[SOL]]

    async def test_returns_none_for_a_foreign_universe(self, db_session: AsyncSession) -> None:
        owner = await seed_default_user(db_session)
        ids = await _seed_instruments(db_session, [BTC])
        universe = await UniverseRepository(db_session, owner.id).create(
            name="owned", description=None, instrument_ids=[ids[BTC]], effective_from=T0
        )

        stranger_repo = UniverseRepository(db_session, STRANGER_USER_ID)
        assert await stranger_repo.update_membership(universe.id, [ids[BTC]], T0) is None


class TestListSnapshots:
    async def test_returns_all_snapshots_newest_first(self, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        ids = await _seed_instruments(db_session, [BTC, ETH])
        repo = UniverseRepository(db_session, user.id)
        universe = await repo.create(
            name="history", description=None, instrument_ids=[ids[BTC]], effective_from=T0
        )
        await repo.update_membership(universe.id, [ids[BTC], ids[ETH]], T0 + 10 * HOUR)

        snapshots = await repo.list_snapshots(universe.id)

        assert [s.effective_from for s in snapshots] == [T0 + 10 * HOUR, T0]
        assert list(snapshots[1].instrument_ids) == [ids[BTC]], "历史快照的内容必须原样保留"


class TestSurvivorshipBias:
    """AD-8 的核心断言:标的在 T1 加入、T2 移除,T0(< T1)时刻的查询必须
    看不到它——用今天知道的信息去构造"过去"的标的池,就是幸存者偏差。
    """

    async def test_a_symbol_only_appears_in_the_window_it_was_actually_a_member(
        self, db_session: AsyncSession
    ) -> None:
        user = await seed_default_user(db_session)
        ids = await _seed_instruments(db_session, [BTC, ETH])
        repo = UniverseRepository(db_session, user.id)

        t0 = T0
        t1 = T0 + 10 * HOUR   # ETH 加入
        t2 = T0 + 20 * HOUR   # ETH 移除(比如后来下架或被踢出白名单)

        universe = await repo.create(
            name="rise-and-fall", description=None, instrument_ids=[ids[BTC]], effective_from=t0
        )
        await repo.update_membership(universe.id, [ids[BTC], ids[ETH]], t1)
        await repo.update_membership(universe.id, [ids[BTC]], t2)

        # T0:ETH 还没加入过——回测在这个时刻不该看到它。
        assert ids[ETH] not in await repo.get_symbols_at(universe.id, t0)
        # T1~T2 之间:ETH 是真实成员。
        assert ids[ETH] in await repo.get_symbols_at(universe.id, t1 + HOUR)
        # T2 之后:ETH 已经被移除,不该再出现——这正是"用今天的名单排除掉
        # 已经消失的标的"这种偏差的反面:这里用的是历史上**真实经历过**的
        # 名单,消失也要如实反映。
        assert ids[ETH] not in await repo.get_symbols_at(universe.id, t2 + HOUR)
        # 全程 BTC 都在——控制组,证明查询本身没有把整个名单都清空。
        for ts in (t0, t1 + HOUR, t2 + HOUR):
            assert ids[BTC] in await repo.get_symbols_at(universe.id, ts)

    async def test_querying_before_the_universe_existed_returns_empty(
        self, db_session: AsyncSession
    ) -> None:
        user = await seed_default_user(db_session)
        ids = await _seed_instruments(db_session, [BTC])
        repo = UniverseRepository(db_session, user.id)
        universe = await repo.create(
            name="future-universe", description=None, instrument_ids=[ids[BTC]],
            effective_from=T0 + 10 * HOUR,
        )

        assert await repo.get_symbols_at(universe.id, T0) == [], (
            "标的池第一条快照生效之前,不该凭空出现任何成分"
        )
