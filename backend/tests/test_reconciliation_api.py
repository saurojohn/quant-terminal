"""对账差异台账的仓储与 API(真实 Postgres)。

纯决策逻辑在 `test_reconciliation_ledger.py`;这里测的是存储形状、核销的
不可覆盖性,以及"核销之后差额变了要能重新报"这条完整生命周期。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.reconciliation import _session
from app.domain.enums import (
    ContractType,
    InstrumentStatus,
    MarginMode,
    MarginModel,
    PositionMode,
)
from app.domain.instruments import Instrument
from app.main import app
from app.repositories.instrument import InstrumentRepository
from app.repositories.reconciliation import ReconciliationRepository
from app.repositories.trading import TradingRepository
from app.scripts.seed import seed_default_user

T0 = datetime(2026, 8, 1, tzinfo=UTC)
DRIFT = "position_drift"


@pytest.fixture
async def client(db_session: AsyncSession):
    async def override() -> AsyncSession:
        return db_session

    app.dependency_overrides[_session] = override
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac
    finally:
        app.dependency_overrides.pop(_session, None)


async def _make_account(session: AsyncSession, user_id: int) -> int:
    account = await TradingRepository(session).create_account(
        user_id=user_id, name="recon-test", settle_currency="USDT",
        wallet_balance=Decimal(100_000), margin_mode=MarginMode.CROSS,
        position_mode=PositionMode.ONE_WAY,
        maker_fee=Decimal("-0.0001"), taker_fee=Decimal("0.00075"),
    )
    await session.commit()
    return account.id


async def _make_instrument(session: AsyncSession, symbol: str = "ETH/USDT:USDT") -> int:
    base = symbol.split("/")[0]
    ids = await InstrumentRepository(session).upsert_many([
        Instrument(
            id=0, exchange="gateio", symbol=symbol, raw_symbol=f"{base}_USDT",
            contract_type=ContractType.LINEAR_PERP, base=base, quote="USDT", settle="USDT",
            tick_size=Decimal("0.1"), qty_step=Decimal("0.0001"), min_qty=Decimal("0.0001"),
            min_notional=Decimal(0), contract_size=Decimal("0.0001"), max_leverage=100,
            margin_model=MarginModel.RISK_LIMIT, margin_tiers=[], funding_interval_hours=8,
            status=InstrumentStatus.TRADING, listed_at=T0 - timedelta(days=365), delisted_at=None,
        )
    ])
    await session.commit()
    return ids[symbol]


class TestRepository:
    async def test_only_one_open_break_per_instrument(
        self, db_session: AsyncSession
    ) -> None:
        """同一个合约同时开两条未核销的差异,台账就没法回答"现在有几条"了。"""
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        instrument_id = await _make_instrument(db_session)
        repo = ReconciliationRepository(db_session)

        await repo.open_break(
            account_id, instrument_id, kind=DRIFT, ts=T0,
            local_qty=Decimal(1), remote_qty=Decimal(0),
        )
        await db_session.commit()

        with pytest.raises(IntegrityError):
            await repo.open_break(
                account_id, instrument_id, kind=DRIFT, ts=T0,
                local_qty=Decimal(1), remote_qty=Decimal(0),
            )
            await db_session.commit()

    async def test_a_resolved_break_does_not_block_a_new_one(
        self, db_session: AsyncSession
    ) -> None:
        """差异核销后又出现新的,必须能再开一条——部分唯一索引正是为此。"""
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        instrument_id = await _make_instrument(db_session)
        repo = ReconciliationRepository(db_session)

        first = await repo.open_break(
            account_id, instrument_id, kind=DRIFT, ts=T0,
            local_qty=Decimal(1), remote_qty=Decimal(0),
        )
        await repo.resolve(
            first.id, ts=T0, resolution="acknowledged", note="手工平的仓",
            acknowledged_delta=Decimal(-1),
        )
        await db_session.commit()

        second = await repo.open_break(
            account_id, instrument_id, kind=DRIFT, ts=T0 + timedelta(hours=1),
            local_qty=Decimal(1), remote_qty=Decimal(-2),
        )
        await db_session.commit()
        assert second.id != first.id
        assert await repo.count_open(account_id) == 1

    async def test_touch_leaves_first_seen_alone(self, db_session: AsyncSession) -> None:
        """"从什么时候开始对不上"是台账最有用的一列——它直接圈定了要去
        交易所翻哪一段流水。每轮刷新它等于把这个信息毁掉。"""
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        instrument_id = await _make_instrument(db_session)
        repo = ReconciliationRepository(db_session)

        row = await repo.open_break(
            account_id, instrument_id, kind=DRIFT, ts=T0,
            local_qty=Decimal(1), remote_qty=Decimal(0),
        )
        later = T0 + timedelta(days=3)
        await repo.touch(row.id, ts=later, local_qty=Decimal(1), remote_qty=Decimal(0))
        await db_session.commit()

        refreshed = await repo.get(account_id, row.id)
        assert refreshed is not None
        assert refreshed.first_seen_at == T0
        assert refreshed.last_seen_at == later

    async def test_resolving_twice_does_not_overwrite_the_note(
        self, db_session: AsyncSession
    ) -> None:
        """差异消失后每一轮都会再判一次——不能把人写的核销说明冲掉。"""
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        instrument_id = await _make_instrument(db_session)
        repo = ReconciliationRepository(db_session)

        row = await repo.open_break(
            account_id, instrument_id, kind=DRIFT, ts=T0,
            local_qty=Decimal(1), remote_qty=Decimal(0),
        )
        await repo.resolve(
            row.id, ts=T0, resolution="acknowledged", note="8 月 20 日手工平的仓",
            acknowledged_delta=Decimal(-1),
        )
        await repo.resolve(
            row.id, ts=T0, resolution="disappeared", note="两边重新对上了",
            acknowledged_delta=None,
        )
        await db_session.commit()

        refreshed = await repo.get(account_id, row.id)
        assert refreshed is not None
        assert refreshed.resolution == "acknowledged"
        assert refreshed.resolution_note == "8 月 20 日手工平的仓"
        assert refreshed.acknowledged_delta == Decimal(-1)

    async def test_count_open_is_not_capped_by_the_list_limit(
        self, db_session: AsyncSession
    ) -> None:
        """101 条差异不该显示成 100。"""
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        repo = ReconciliationRepository(db_session)
        for index in range(3):
            instrument_id = await _make_instrument(db_session, f"X{index}/USDT:USDT")
            await repo.open_break(
                account_id, instrument_id, kind=DRIFT, ts=T0,
                local_qty=Decimal(1), remote_qty=Decimal(0),
            )
        await db_session.commit()

        assert await repo.count_open(account_id) == 3
        assert len(await repo.list_for_account(account_id, open_only=True, limit=2)) == 2


class TestApi:
    async def test_acknowledging_records_the_delta_at_that_moment(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """核销的是当时那个数额,不是这个合约。少了这一步,一次核销等于
        永久静音——在已知缺口之上又发生的新事再也没人会知道。"""
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        instrument_id = await _make_instrument(db_session)
        row = await ReconciliationRepository(db_session).open_break(
            account_id, instrument_id, kind=DRIFT, ts=T0,
            local_qty=Decimal("1.5"), remote_qty=Decimal(0),
        )
        await db_session.commit()

        response = await client.post(
            f"/api/paper/accounts/{account_id}/reconciliation/breaks/{row.id}/acknowledge",
            json={"note": "8 月 20 日在 App 上手工平的仓"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["resolution"] == "acknowledged"
        assert Decimal(body["acknowledged_delta"]) == Decimal("-1.5")
        assert body["symbol"] == "ETH/USDT:USDT"

    async def test_an_empty_note_is_rejected(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """一条没写理由的核销在台账上等于没有——三个月后没人记得为什么
        认了这个差异,而台账存在的全部意义就是那时候还查得出来。"""
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        instrument_id = await _make_instrument(db_session)
        row = await ReconciliationRepository(db_session).open_break(
            account_id, instrument_id, kind=DRIFT, ts=T0,
            local_qty=Decimal(1), remote_qty=Decimal(0),
        )
        await db_session.commit()

        response = await client.post(
            f"/api/paper/accounts/{account_id}/reconciliation/breaks/{row.id}/acknowledge",
            json={"note": ""},
        )
        assert response.status_code == 422

    async def test_acknowledging_twice_is_a_conflict_not_a_silent_overwrite(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        instrument_id = await _make_instrument(db_session)
        row = await ReconciliationRepository(db_session).open_break(
            account_id, instrument_id, kind=DRIFT, ts=T0,
            local_qty=Decimal(1), remote_qty=Decimal(0),
        )
        await db_session.commit()
        url = f"/api/paper/accounts/{account_id}/reconciliation/breaks/{row.id}/acknowledge"

        assert (await client.post(url, json={"note": "第一次"})).status_code == 200
        second = await client.post(url, json={"note": "覆盖掉第一次"})
        assert second.status_code == 409

    async def test_resolved_breaks_are_kept_not_deleted(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """核销不是删除——历史上那段缺口真实存在过,盈亏归因和税务记录
        都受它影响。"""
        user = await seed_default_user(db_session)
        account_id = await _make_account(db_session, user.id)
        instrument_id = await _make_instrument(db_session)
        row = await ReconciliationRepository(db_session).open_break(
            account_id, instrument_id, kind=DRIFT, ts=T0,
            local_qty=Decimal(1), remote_qty=Decimal(0),
        )
        await db_session.commit()
        await client.post(
            f"/api/paper/accounts/{account_id}/reconciliation/breaks/{row.id}/acknowledge",
            json={"note": "认了"},
        )

        all_breaks = await client.get(f"/api/paper/accounts/{account_id}/reconciliation/breaks")
        assert len(all_breaks.json()) == 1
        open_only = await client.get(
            f"/api/paper/accounts/{account_id}/reconciliation/breaks?open_only=true"
        )
        assert open_only.json() == []

    async def test_a_break_on_another_account_is_not_acknowledgeable(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """只按 break_id 查的话,任何知道 id 的人都能核销别人账户的差异。"""
        user = await seed_default_user(db_session)
        mine = await _make_account(db_session, user.id)
        theirs = await _make_account(db_session, user.id)
        instrument_id = await _make_instrument(db_session)
        row = await ReconciliationRepository(db_session).open_break(
            theirs, instrument_id, kind=DRIFT, ts=T0,
            local_qty=Decimal(1), remote_qty=Decimal(0),
        )
        await db_session.commit()

        response = await client.post(
            f"/api/paper/accounts/{mine}/reconciliation/breaks/{row.id}/acknowledge",
            json={"note": "越权"},
        )
        assert response.status_code == 404
