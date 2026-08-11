"""标的池解析——从 `app/api/factors.py` 抽出来的共用逻辑(行为不变的重构)。

`run_screener`/`run_factor_eval` 与新的 ML 训练组装服务
(`app/services/ml_training.py`)都要把"`universe_id` 或显式 `members`
之一" 解析成 `instrument_id -> (exchange, symbol)` 的映射,不该在两处
各写一份。
"""

from datetime import datetime

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.instrument import InstrumentRepository
from app.repositories.universe import UniverseRepository
from app.schemas.factor import InstrumentRef


async def resolve_universe_members(
    universe_id: int | None,
    members: list[InstrumentRef] | None,
    ts: datetime,
    session: AsyncSession,
    user_id: int,
) -> dict[int, InstrumentRef]:
    """返回 `instrument_id -> (exchange, symbol)`——调用方要把内部 id
    翻译回用户认识的 symbol,这个映射两边都要用,拆成一个共用的解析函数。
    """
    instrument_repo = InstrumentRepository(session)

    if universe_id is not None:
        universe_repo = UniverseRepository(session, user_id)
        if await universe_repo.get_by_id(universe_id) is None:
            raise HTTPException(status_code=404, detail=f"标的池 {universe_id} 不存在")
        instrument_ids = await universe_repo.get_symbols_at(universe_id, ts)
        resolved: dict[int, InstrumentRef] = {}
        for instrument_id in instrument_ids:
            instrument = await instrument_repo.get_by_id(instrument_id)
            if instrument is not None:
                resolved[instrument_id] = InstrumentRef(
                    exchange=instrument.exchange, symbol=instrument.symbol
                )
        return resolved

    if members:
        resolved = {}
        unknown = []
        for ref in members:
            instrument = await instrument_repo.get_by_symbol(ref.exchange, ref.symbol)
            if instrument is None:
                unknown.append(f"{ref.exchange}/{ref.symbol}")
            else:
                resolved[instrument.id] = ref
        if unknown:
            raise HTTPException(status_code=422, detail=f"未知合约:{', '.join(unknown)}")
        return resolved

    raise HTTPException(status_code=422, detail="必须提供 universe_id 或 members 之一")
