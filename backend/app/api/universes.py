"""标的池管理 API(Task 26)。

**成分变更不做同步 upsert,而是插入新快照**——`UniverseRepository.
update_membership` 已经把这条 AD-8 约束封装好了,这一层只负责
`(exchange, symbol)` ↔ `instrument_id` 的转换,不重新实现任何校验逻辑。
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import build_current_user_dependency
from app.db import get_session
from app.models.user import User
from app.repositories.instrument import InstrumentRepository
from app.repositories.universe import UniverseNameConflictError, UniverseRepository
from app.schemas.universe import (
    InstrumentRef,
    UniverseCreate,
    UniverseDetailOut,
    UniverseMembershipUpdate,
    UniverseOut,
    UniversePatch,
    UniverseSnapshotOut,
)

router = APIRouter(prefix="/api/universes", tags=["universes"])


async def _session() -> AsyncIterator[AsyncSession]:
    async with get_session() as session:
        yield session


_current_user = build_current_user_dependency(_session)


async def _resolve_members(
    members: list[InstrumentRef], instrument_repo: InstrumentRepository
) -> list[int]:
    """`(exchange, symbol)` → `instrument_id`。未知合约整批拒绝而不是跳过——
    静默丢弃用户明确选中的合约,标的池的实际成分就会跟用户以为的对不上。
    """
    ids: list[int] = []
    unknown: list[str] = []
    for ref in members:
        instrument = await instrument_repo.get_by_symbol(ref.exchange, ref.symbol)
        if instrument is None:
            unknown.append(f"{ref.exchange}/{ref.symbol}")
        else:
            ids.append(instrument.id)
    if unknown:
        raise HTTPException(status_code=422, detail=f"未知合约:{', '.join(unknown)}")
    return ids


async def _to_refs(instrument_ids: list[int], instrument_repo: InstrumentRepository) -> list[InstrumentRef]:
    refs = []
    for instrument_id in instrument_ids:
        instrument = await instrument_repo.get_by_id(instrument_id)
        if instrument is not None:  # 合约元数据被删了——历史快照仍保留 id,只是这条暂时无法解析
            refs.append(InstrumentRef(exchange=instrument.exchange, symbol=instrument.symbol))
    return refs


@router.post("", response_model=UniverseDetailOut, status_code=201)
async def create_universe(
    body: UniverseCreate,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> UniverseDetailOut:
    instrument_repo = InstrumentRepository(session)
    instrument_ids = await _resolve_members(body.members, instrument_repo)

    repo = UniverseRepository(session, user.id)
    effective_from = body.effective_from or datetime.now(UTC)
    try:
        universe = await repo.create(
            name=body.name,
            description=body.description,
            instrument_ids=instrument_ids,
            effective_from=effective_from,
        )
    except UniverseNameConflictError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await session.commit()

    return UniverseDetailOut(
        id=universe.id, name=universe.name, description=universe.description,
        created_at=universe.created_at, members=body.members,
    )


@router.get("", response_model=list[UniverseOut])
async def list_universes(
    session: AsyncSession = Depends(_session), user: User = Depends(_current_user)
) -> list[UniverseOut]:
    universes = await UniverseRepository(session, user.id).list_visible()
    return [
        UniverseOut(id=u.id, name=u.name, description=u.description, created_at=u.created_at)
        for u in universes
    ]


@router.get("/{universe_id}", response_model=UniverseDetailOut)
async def get_universe(
    universe_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> UniverseDetailOut:
    repo = UniverseRepository(session, user.id)
    universe = await repo.get_by_id(universe_id)
    if universe is None:
        raise HTTPException(status_code=404, detail=f"标的池 {universe_id} 不存在")

    instrument_repo = InstrumentRepository(session)
    current_ids = await repo.get_symbols_at(universe_id, datetime.now(UTC))
    members = await _to_refs(current_ids, instrument_repo)

    return UniverseDetailOut(
        id=universe.id, name=universe.name, description=universe.description,
        created_at=universe.created_at, members=members,
    )


@router.patch("/{universe_id}", response_model=UniverseOut)
async def patch_universe(
    universe_id: int,
    body: UniversePatch,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> UniverseOut:
    repo = UniverseRepository(session, user.id)
    try:
        universe = await repo.rename(universe_id, name=body.name, description=body.description)
    except UniverseNameConflictError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if universe is None:
        raise HTTPException(status_code=404, detail=f"标的池 {universe_id} 不存在")
    await session.commit()
    return UniverseOut(
        id=universe.id, name=universe.name, description=universe.description, created_at=universe.created_at
    )


@router.delete("/{universe_id}", status_code=204)
async def delete_universe(
    universe_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> None:
    deleted = await UniverseRepository(session, user.id).delete(universe_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"标的池 {universe_id} 不存在")
    await session.commit()


@router.put("/{universe_id}/membership", response_model=UniverseSnapshotOut)
async def update_membership(
    universe_id: int,
    body: UniverseMembershipUpdate,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> UniverseSnapshotOut:
    instrument_repo = InstrumentRepository(session)
    instrument_ids = await _resolve_members(body.members, instrument_repo)

    repo = UniverseRepository(session, user.id)
    effective_from = body.effective_from or datetime.now(UTC)
    snapshot = await repo.update_membership(universe_id, instrument_ids, effective_from)
    if snapshot is None:
        raise HTTPException(status_code=404, detail=f"标的池 {universe_id} 不存在")
    await session.commit()

    return UniverseSnapshotOut(effective_from=snapshot.effective_from, members=body.members)


@router.get("/{universe_id}/snapshots", response_model=list[UniverseSnapshotOut])
async def list_snapshots(
    universe_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> list[UniverseSnapshotOut]:
    repo = UniverseRepository(session, user.id)
    if await repo.get_by_id(universe_id) is None:
        raise HTTPException(status_code=404, detail=f"标的池 {universe_id} 不存在")

    instrument_repo = InstrumentRepository(session)
    snapshots = await repo.list_snapshots(universe_id)
    return [
        UniverseSnapshotOut(
            effective_from=s.effective_from,
            members=await _to_refs(list(s.instrument_ids), instrument_repo),
        )
        for s in snapshots
    ]


@router.get("/{universe_id}/symbols-at", response_model=UniverseSnapshotOut)
async def get_symbols_at(
    universe_id: int,
    ts: datetime = Query(...),
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> UniverseSnapshotOut:
    """AD-8:point-in-time 查询——`ts` 时刻实际生效的成分,不是当前成分。

    响应里的 `effective_from` 是命中快照**自己的**生效时间,不是查询参数
    `ts` 本身——两者通常不相等(`ts` 落在两次成分变更之间是常态),回显
    `ts` 会让用户误以为标的池恰好在查询那一刻发生了变更。
    """
    repo = UniverseRepository(session, user.id)
    if await repo.get_by_id(universe_id) is None:
        raise HTTPException(status_code=404, detail=f"标的池 {universe_id} 不存在")

    snapshot = await repo.get_snapshot_at(universe_id, ts)
    if snapshot is None:
        raise HTTPException(
            status_code=404, detail=f"标的池 {universe_id} 在 {ts} 时刻还没有任何快照"
        )

    instrument_repo = InstrumentRepository(session)
    members = await _to_refs(list(snapshot.instrument_ids), instrument_repo)
    return UniverseSnapshotOut(effective_from=snapshot.effective_from, members=members)
