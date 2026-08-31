"""行情 REST API(Task 9)。

只读接口,不带 `user_id` 作用域——行情数据本身是全用户共享的(与
`MarketDataRepository` 的设计一致)。
"""

from collections.abc import AsyncIterator
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.domain.enums import ContractType, InstrumentStatus
from app.domain.instruments import Instrument
from app.domain.market_data import FundingRate, Kline, OpenInterestPoint
from app.exchanges.retention import INTERVAL_SECONDS
from app.models.instrument import Instrument as InstrumentRow
from app.repositories.instrument import InstrumentRepository
from app.repositories.market_data import MarketDataRepository
from app.schemas.market import (
    FundingRateOut,
    FundingStatusOut,
    InstrumentBatchRequest,
    InstrumentOut,
    KlineBatchRequest,
    KlineOut,
    OpenInterestOut,
    OpenInterestStatusOut,
    SymbolKlinesOut,
)
from app.services.funding_status import next_funding_time

router = APIRouter(prefix="/api", tags=["market"])

MAX_KLINE_LIMIT = 5000
DEFAULT_KLINE_LIMIT = 500


async def _session() -> AsyncIterator[AsyncSession]:
    async with get_session() as session:
        yield session


async def _resolve_instrument(
    session: AsyncSession, exchange: str, symbol: str
) -> Instrument:
    instrument = await InstrumentRepository(session).get_by_symbol(exchange, symbol)
    if instrument is None:
        raise HTTPException(
            status_code=422,
            detail=f"未知合约:{exchange}/{symbol}",
        )
    return instrument


@router.get("/exchanges")
async def list_exchanges(session: AsyncSession = Depends(_session)) -> list[str]:
    """已接入的交易所标识。从合约表里取 distinct 值,而不是写死列表——
    新增交易所后这个接口应自动反映出来,不需要跟着改代码。
    """
    result = await session.execute(
        select(InstrumentRow.exchange).distinct().order_by(InstrumentRow.exchange)
    )
    return list(result.scalars())


@router.get("/instruments", response_model=list[InstrumentOut])
async def list_instruments(
    exchange: str | None = None,
    contract_type: str | None = None,
    status: str | None = None,
    session: AsyncSession = Depends(_session),
) -> list[Instrument]:
    parsed_contract_type = None
    if contract_type is not None:
        try:
            parsed_contract_type = ContractType(contract_type)
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail=f"未知 contract_type:{contract_type}"
            ) from exc

    parsed_status = None
    if status is not None:
        try:
            parsed_status = InstrumentStatus(status)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"未知 status:{status}") from exc

    return await InstrumentRepository(session).list_instruments(
        exchange=exchange, contract_type=parsed_contract_type, status=parsed_status
    )


@router.get("/klines", response_model=list[KlineOut])
async def get_klines(
    exchange: str = Query(...),
    symbol: str = Query(...),
    interval: str = Query(...),
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = Query(DEFAULT_KLINE_LIMIT, ge=1, le=MAX_KLINE_LIMIT),
    session: AsyncSession = Depends(_session),
) -> list[Kline]:
    if interval not in INTERVAL_SECONDS:
        raise HTTPException(
            status_code=422,
            detail=f"非法 interval:{interval!r}。合法值:{sorted(INTERVAL_SECONDS)}",
        )
    instrument = await _resolve_instrument(session, exchange, symbol)

    klines = await MarketDataRepository(session).load_klines(
        instrument.id, interval, start=start, end=end, limit=limit
    )
    return klines


@router.post("/klines/batch", response_model=list[SymbolKlinesOut])
async def get_klines_batch(
    body: KlineBatchRequest,
    session: AsyncSession = Depends(_session),
) -> list[SymbolKlinesOut]:
    """`/klines` 的批量版本——与 `/funding-status/batch` 同一个理由。

    行情列表页要给当前展示的每个合约各取最近若干根算 24h 涨跌,逐个请求就是
    `len(instruments)` 次往返。实测走真实仓储层、预热过 prepared statement:
    21 个合约逐个查 337.6ms,一次批量 100.6ms;浏览器那边还要再叠上"每个源
    最多 6 条并发连接"的排队。

    未知的 `(exchange, symbol)` 与没有数据的合约都直接从结果里缺席,不报错
    ——与 `/funding-status/batch` 一致:批量端点的语义是"尽量给出已知的",
    不是"任何一个查不到就整批失败"。
    """
    if body.interval not in INTERVAL_SECONDS:
        raise HTTPException(
            status_code=422,
            detail=f"非法 interval:{body.interval!r}。合法值:{sorted(INTERVAL_SECONDS)}",
        )

    pairs = [(item.exchange, item.symbol) for item in body.instruments]
    id_by_pair = await InstrumentRepository(session).resolve_ids(pairs)
    if not id_by_pair:
        return []

    # point-in-time-exempt: 行情列表/图表要显示到"此刻"为止的最新行情,
    # 这里没有任何决策依赖它,读到最新正是它的职责。
    klines_by_id = await MarketDataRepository(session).load_klines_for(
        list(id_by_pair.values()), body.interval, body.limit
    )
    return [
        SymbolKlinesOut(
            exchange=exchange,
            symbol=symbol,
            klines=[KlineOut.model_validate(k) for k in klines_by_id[instrument_id]],
        )
        for (exchange, symbol), instrument_id in id_by_pair.items()
        if klines_by_id.get(instrument_id)
    ]


@router.get("/funding-rates", response_model=list[FundingRateOut])
async def get_funding_rates(
    exchange: str = Query(...),
    symbol: str = Query(...),
    start: datetime | None = None,
    limit: int = Query(DEFAULT_KLINE_LIMIT, ge=1, le=MAX_KLINE_LIMIT),
    session: AsyncSession = Depends(_session),
) -> list[FundingRate]:
    instrument = await _resolve_instrument(session, exchange, symbol)
    # point-in-time-exempt: 资金费历史视图,展示用,不参与任何决策。
    return await MarketDataRepository(session).load_funding_rates(
        instrument.id, start=start, limit=limit
    )


@router.get("/funding-status", response_model=FundingStatusOut)
async def get_funding_status(
    exchange: str = Query(...),
    symbol: str = Query(...),
    session: AsyncSession = Depends(_session),
) -> FundingStatusOut:
    """列表页要的"当前费率 + 下次结算倒计时"复合视图。"""
    instrument = await _resolve_instrument(session, exchange, symbol)
    latest = await MarketDataRepository(session).load_latest_funding_rate(instrument.id)

    return FundingStatusOut(
        exchange=exchange,
        symbol=symbol,
        current_rate=latest.rate if latest is not None else None,
        last_funding_time=latest.funding_time if latest is not None else None,
        next_funding_time=next_funding_time(instrument.funding_interval_hours),
    )


@router.post("/funding-status/batch", response_model=list[FundingStatusOut])
async def get_funding_status_batch(
    body: InstrumentBatchRequest,
    session: AsyncSession = Depends(_session),
) -> list[FundingStatusOut]:
    """`/funding-status` 的批量版本——行情列表页要给页面上当前展示的**全部**
    合约轮询这项数据,逐个请求会是 `len(instruments)` 次 HTTP 往返(代码
    审查发现,Gate.io 一家 889 个线性永续,每 30 秒上千次请求)。这里两条
    查询搞定:一次批量把 `(exchange, symbol)` 解析成 `instrument_id`,一次
    `DISTINCT ON` 取回每个合约各自最新的资金费率。未知的 `(exchange,
    symbol)` 直接从结果里缺席,不报错——批量端点的语义是"尽量给出已知的",
    不是"任何一个查不到就整批失败"。
    """
    pairs = [(item.exchange, item.symbol) for item in body.instruments]
    id_by_pair = await InstrumentRepository(session).resolve_ids(pairs)
    if not id_by_pair:
        return []

    instruments_by_id = {
        instrument_id: (exchange, symbol)
        for (exchange, symbol), instrument_id in id_by_pair.items()
    }
    market_data = MarketDataRepository(session)
    latest_by_id = await market_data.load_latest_funding_rates_for(list(instruments_by_id))
    intervals_by_id = await InstrumentRepository(session).get_by_ids(list(instruments_by_id))

    results = []
    for instrument_id, (exchange, symbol) in instruments_by_id.items():
        instrument = intervals_by_id.get(instrument_id)
        if instrument is None:
            continue
        latest = latest_by_id.get(instrument_id)
        results.append(
            FundingStatusOut(
                exchange=exchange,
                symbol=symbol,
                current_rate=latest.rate if latest is not None else None,
                last_funding_time=latest.funding_time if latest is not None else None,
                next_funding_time=next_funding_time(instrument.funding_interval_hours),
            )
        )
    return results


@router.post("/open-interest/batch", response_model=list[OpenInterestStatusOut])
async def get_open_interest_batch(
    body: InstrumentBatchRequest,
    session: AsyncSession = Depends(_session),
) -> list[OpenInterestStatusOut]:
    """`/open-interest` 的批量版本,与 `get_funding_status_batch` 同一个
    理由、同一种结构。"""
    pairs = [(item.exchange, item.symbol) for item in body.instruments]
    id_by_pair = await InstrumentRepository(session).resolve_ids(pairs)
    if not id_by_pair:
        return []

    pair_by_id = {instrument_id: pair for pair, instrument_id in id_by_pair.items()}
    latest_by_id = await MarketDataRepository(session).load_latest_open_interest_for(
        list(pair_by_id)
    )

    return [
        OpenInterestStatusOut(
            exchange=exchange, symbol=symbol, ts=latest.ts, oi=latest.oi, oi_value=latest.oi_value
        )
        for instrument_id, (exchange, symbol) in pair_by_id.items()
        if (latest := latest_by_id.get(instrument_id)) is not None
    ]


@router.get("/open-interest", response_model=OpenInterestOut | None)
async def get_open_interest(
    exchange: str = Query(...),
    symbol: str = Query(...),
    session: AsyncSession = Depends(_session),
) -> OpenInterestOut | None:
    """最近一次持仓量。**可能是 None**——不是所有合约都持续采集了 OI
    (Task 8 的实时采集器只订阅了白名单内的合约),调用方需要处理这个情形,
    不能假设永远有数据。
    """
    instrument = await _resolve_instrument(session, exchange, symbol)
    latest = await MarketDataRepository(session).load_latest_open_interest(instrument.id)
    if latest is None:
        return None
    return OpenInterestOut(ts=latest.ts, oi=latest.oi, oi_value=latest.oi_value)


@router.get("/open-interest-history", response_model=list[OpenInterestOut])
async def get_open_interest_history(
    exchange: str = Query(...),
    symbol: str = Query(...),
    start: datetime | None = None,
    limit: int = Query(DEFAULT_KLINE_LIMIT, ge=1, le=MAX_KLINE_LIMIT),
    session: AsyncSession = Depends(_session),
) -> list[OpenInterestPoint]:
    """持仓量历史序列,供图表副图画曲线用(与 `/open-interest` 的单点视图互补)。"""
    instrument = await _resolve_instrument(session, exchange, symbol)
    # point-in-time-exempt: 持仓量图表副图,展示用,不参与任何决策。
    return await MarketDataRepository(session).load_open_interest(
        instrument.id, start=start, limit=limit
    )
