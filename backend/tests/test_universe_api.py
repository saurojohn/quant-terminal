"""标的池管理 REST API(Task 26)。

只测 HTTP 层的接线与校验(未知合约、重名冲突、跨用户 404、point-in-time
查询参数)——公式与不可篡改历史这些核心行为已经在
`test_universe.py`(仓储层)覆盖过,不在这里重复断言。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.universes import _session
from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.domain.instruments import Instrument
from app.main import app
from app.repositories.instrument import InstrumentRepository

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"
EXCHANGE = "gateio"


def make_instrument(symbol: str) -> Instrument:
    base = symbol.split("/")[0]
    return Instrument(
        id=0, exchange=EXCHANGE, symbol=symbol, raw_symbol=f"{base}_USDT",
        contract_type=ContractType.LINEAR_PERP, base=base, quote="USDT", settle="USDT",
        tick_size=Decimal("0.1"), qty_step=Decimal("0.001"), min_qty=Decimal("0.001"),
        min_notional=Decimal(0), contract_size=Decimal(1), max_leverage=100,
        margin_model=MarginModel.RISK_LIMIT, margin_tiers=[], funding_interval_hours=8,
        status=InstrumentStatus.TRADING, listed_at=T0 - 365 * HOUR * 24, delisted_at=None,
    )


async def _seed_symbols(session: AsyncSession, symbols: list[str]) -> None:
    await InstrumentRepository(session).upsert_many([make_instrument(s) for s in symbols])
    await session.commit()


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


def _members(*symbols: str) -> list[dict]:
    return [{"exchange": EXCHANGE, "symbol": s} for s in symbols]


class TestCreateUniverse:
    async def test_creates_and_returns_the_resolved_members(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbols(db_session, [BTC, ETH])
        response = await client.post(
            "/api/universes",
            json={"name": "my-pool", "members": _members(BTC, ETH)},
        )
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["name"] == "my-pool"
        assert {m["symbol"] for m in body["members"]} == {BTC, ETH}

    async def test_unknown_symbol_is_rejected(self, client: AsyncClient) -> None:
        response = await client.post(
            "/api/universes",
            json={"name": "bad-pool", "members": _members("DOES_NOT/EXIST:USDT")},
        )
        assert response.status_code == 422

    async def test_duplicate_name_is_rejected(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbols(db_session, [BTC])
        await client.post("/api/universes", json={"name": "dup", "members": _members(BTC)})
        response = await client.post(
            "/api/universes", json={"name": "dup", "members": _members(BTC)}
        )
        assert response.status_code == 422

    async def test_empty_members_is_rejected(self, client: AsyncClient) -> None:
        response = await client.post(
            "/api/universes", json={"name": "empty-pool", "members": []}
        )
        assert response.status_code == 422

    async def test_oversized_members_list_is_rejected(self, client: AsyncClient) -> None:
        """代码审查发现:`members` 之前没有上限——已鉴权端点仍是真实资源
        耗尽面,一个超长列表会让每个成分都触发一次真实的符号解析/DB 查询。
        `max_length=2000` 在 pydantic 校验阶段就拒绝,请求根本不会碰到
        数据库。"""
        response = await client.post(
            "/api/universes",
            json={"name": "huge-pool", "members": _members(*(f"SYM{i}/USDT:USDT" for i in range(2001)))},
        )
        assert response.status_code == 422


class TestListAndGet:
    async def test_list_returns_created_universes(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbols(db_session, [BTC])
        await client.post("/api/universes", json={"name": "listed", "members": _members(BTC)})
        response = await client.get("/api/universes")
        assert response.status_code == 200
        assert "listed" in [u["name"] for u in response.json()]

    async def test_get_unknown_id_is_404(self, client: AsyncClient) -> None:
        response = await client.get("/api/universes/999999999")
        assert response.status_code == 404

    async def test_get_returns_current_members(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbols(db_session, [BTC])
        created = await client.post(
            "/api/universes", json={"name": "detail-pool", "members": _members(BTC)}
        )
        universe_id = created.json()["id"]

        response = await client.get(f"/api/universes/{universe_id}")
        assert response.status_code == 200
        assert response.json()["members"] == _members(BTC)


class TestPatchAndDelete:
    async def test_renames(self, client: AsyncClient, db_session: AsyncSession) -> None:
        await _seed_symbols(db_session, [BTC])
        created = await client.post(
            "/api/universes", json={"name": "old", "members": _members(BTC)}
        )
        universe_id = created.json()["id"]

        response = await client.patch(f"/api/universes/{universe_id}", json={"name": "new"})
        assert response.status_code == 200
        assert response.json()["name"] == "new"

    async def test_patch_unknown_id_is_404(self, client: AsyncClient) -> None:
        response = await client.patch("/api/universes/999999999", json={"name": "x"})
        assert response.status_code == 404

    async def test_deletes(self, client: AsyncClient, db_session: AsyncSession) -> None:
        await _seed_symbols(db_session, [BTC])
        created = await client.post(
            "/api/universes", json={"name": "to-delete", "members": _members(BTC)}
        )
        universe_id = created.json()["id"]

        response = await client.delete(f"/api/universes/{universe_id}")
        assert response.status_code == 204
        assert (await client.get(f"/api/universes/{universe_id}")).status_code == 404

    async def test_delete_unknown_id_is_404(self, client: AsyncClient) -> None:
        response = await client.delete("/api/universes/999999999")
        assert response.status_code == 404


class TestMembershipAndSnapshots:
    async def test_update_membership_creates_a_new_snapshot(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbols(db_session, [BTC, ETH])
        created = await client.post(
            "/api/universes",
            json={"name": "evolving", "members": _members(BTC), "effective_from": T0.isoformat()},
        )
        universe_id = created.json()["id"]

        response = await client.put(
            f"/api/universes/{universe_id}/membership",
            json={"members": _members(BTC, ETH), "effective_from": (T0 + 10 * HOUR).isoformat()},
        )
        assert response.status_code == 200
        assert {m["symbol"] for m in response.json()["members"]} == {BTC, ETH}

        # 旧快照原样保留——不可篡改历史(AD-8)。
        old = await client.get(
            f"/api/universes/{universe_id}/symbols-at", params={"ts": T0.isoformat()}
        )
        assert old.json()["members"] == _members(BTC)

    async def test_symbols_at_reports_the_snapshots_own_effective_from_not_the_query_ts(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """`effective_from` 必须是命中快照自己的生效时间,不是查询参数
        `ts` 的回显——两者在快照之间的查询里通常不相等。
        """
        await _seed_symbols(db_session, [BTC])
        created = await client.post(
            "/api/universes",
            json={"name": "ts-check", "members": _members(BTC), "effective_from": T0.isoformat()},
        )
        universe_id = created.json()["id"]

        query_ts = T0 + 5 * HOUR  # 落在快照生效之后、任何下一次变更之前
        response = await client.get(
            f"/api/universes/{universe_id}/symbols-at", params={"ts": query_ts.isoformat()}
        )
        assert response.status_code == 200
        # 按值比较,不比较原始字符串——pydantic 序列化 UTC 用 "Z" 后缀,
        # 与 `datetime.isoformat()` 的 "+00:00" 字面量不同,但代表同一时刻。
        assert datetime.fromisoformat(response.json()["effective_from"]) == T0

    async def test_symbols_at_before_any_snapshot_is_404(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbols(db_session, [BTC])
        created = await client.post(
            "/api/universes",
            json={
                "name": "future-pool", "members": _members(BTC),
                "effective_from": (T0 + 10 * HOUR).isoformat(),
            },
        )
        universe_id = created.json()["id"]

        response = await client.get(
            f"/api/universes/{universe_id}/symbols-at", params={"ts": T0.isoformat()}
        )
        assert response.status_code == 404

    async def test_list_snapshots_returns_full_history(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _seed_symbols(db_session, [BTC, ETH])
        created = await client.post(
            "/api/universes",
            json={"name": "history-pool", "members": _members(BTC), "effective_from": T0.isoformat()},
        )
        universe_id = created.json()["id"]
        await client.put(
            f"/api/universes/{universe_id}/membership",
            json={"members": _members(BTC, ETH), "effective_from": (T0 + 10 * HOUR).isoformat()},
        )

        response = await client.get(f"/api/universes/{universe_id}/snapshots")
        assert response.status_code == 200
        snapshots = response.json()
        assert len(snapshots) == 2
        assert snapshots[0]["effective_from"] > snapshots[1]["effective_from"], "最新的在前"
