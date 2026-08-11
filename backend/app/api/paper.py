"""模拟盘 REST API(Task 24)。

**每个请求都重新 `PaperTradingEngine.create()` 一次**——无状态,直接复用
Task 23 已经验证过的重启恢复路径,不需要在进程里维护一份"当前活跃引擎"
的缓存。强平价/保证金率/权益这些派生量因此也总是按请求当下的行情现算
(见 `PaperTradingEngine.positions()`/`account_overview()` 的文档),不会
读到过期缓存。
"""

from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import build_current_user_dependency
from app.db import get_session
from app.domain.enums import OrderStatus
from app.domain.instruments import Instrument
from app.models.account import Account as AccountRow
from app.models.user import User
from app.redis_client import get_redis
from app.repositories.instrument import InstrumentRepository
from app.repositories.trading import PendingOrder, TradingRepository
from app.schemas.paper import (
    AccountCreate,
    AccountOut,
    FillOut,
    FundingPaymentOut,
    LeverageChangeIn,
    LeverageChangeOut,
    OrderCreate,
    OrderOut,
    OrderPreviewOut,
    PendingOrderOut,
    PositionOut,
)
from app.services.paper_engine import (
    AccountSnapshot,
    PaperTradingEngine,
    PositionView,
    UnknownSymbolError,
)

router = APIRouter(prefix="/api/paper", tags=["paper"])


async def _session() -> AsyncIterator[AsyncSession]:
    async with get_session() as session:
        yield session


_current_user = build_current_user_dependency(_session)


async def authorize_account(account_id: int, session: AsyncSession, user_id: int) -> AccountRow:
    """确认 `account_id` 存在**且属于当前用户**——`TradingRepository` 不是
    `ScopedRepository`(账户仓储从 Task 23 起就没有按用户作用域过滤过,
    这里是 Task 32"跨用户数据隔离"验收标准第一次真正检查到这个仓储),
    之前所有按 `account_id` 操作的端点都不做归属校验,任何人知道/猜到
    account_id 就能查看甚至下单——这是接入多用户鉴权前必须堵上的真实
    越权口子,不是可选的加固项。跟不存在的账户返回同一条 404,不额外
    暴露"这个 id 存在,只是不是你的"这条信息。
    """
    row = await TradingRepository(session).get_account_row(account_id)
    if row is None or row.user_id != user_id:
        raise HTTPException(status_code=404, detail=f"账户 {account_id} 不存在")
    return row


async def _load_engine(
    account_id: int,
    session: AsyncSession,
    user_id: int,
    *,
    instrument_cache: Mapping[int, Instrument] | None = None,
) -> PaperTradingEngine:
    await authorize_account(account_id, session, user_id)
    trading_repo = TradingRepository(session)
    try:
        return await PaperTradingEngine.create(
            account_id, InstrumentRepository(session), trading_repo, redis=get_redis(),
            instrument_cache=instrument_cache,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _to_account_out(row: AccountRow, snapshot: AccountSnapshot) -> AccountOut:
    return AccountOut(
        id=row.id,
        name=row.name,
        settle_currency=row.settle_currency,
        margin_mode=row.margin_mode,
        position_mode=row.position_mode,
        wallet_balance=row.wallet_balance,
        equity=snapshot.equity,
        available_margin=snapshot.available_margin,
        used_margin=snapshot.used_margin,
        margin_ratio=snapshot.margin_ratio,
        maker_fee=row.maker_fee,
        taker_fee=row.taker_fee,
        liquidation_fee_rate=row.liquidation_fee_rate,
    )


def _to_position_out(view: PositionView) -> PositionOut:
    return PositionOut(
        symbol=view.symbol,
        qty=view.qty,
        entry_price=view.entry_price,
        mark_price=view.mark_price,
        leverage=view.leverage,
        isolated_margin=view.isolated_margin,
        unrealized_pnl=view.unrealized_pnl,
        liquidation_price=view.liquidation_price,
        margin_ratio=view.margin_ratio,
    )


def _to_pending_order_out(item: PendingOrder) -> PendingOrderOut:
    order = item.order
    return PendingOrderOut(
        order_id=item.id,
        symbol=order.symbol,
        side=order.side,
        order_type=order.order_type,
        qty=order.qty,
        price=order.price,
        stop_price=order.stop_price,
        reduce_only=order.reduce_only,
        time_in_force=order.time_in_force,
    )


@router.post("/accounts", response_model=AccountOut, status_code=201)
async def create_account(
    body: AccountCreate,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> AccountOut:
    row = await TradingRepository(session).create_account(
        user_id=user.id,
        name=body.name,
        settle_currency=body.settle_currency,
        wallet_balance=body.wallet_balance,
        margin_mode=body.margin_mode,
        position_mode=body.position_mode,
        maker_fee=body.fee_config.maker_fee,
        taker_fee=body.fee_config.taker_fee,
        liquidation_fee_rate=body.fee_config.liquidation_fee_rate,
    )
    await session.commit()
    # 刚创建、无持仓:总览就是钱包余额本身,不必走一遍 account_overview()。
    snapshot = AccountSnapshot(
        equity=row.wallet_balance,
        available_margin=row.wallet_balance,
        used_margin=Decimal(0),
        margin_ratio=None,
    )
    return _to_account_out(row, snapshot)


@router.get("/accounts", response_model=list[AccountOut])
async def list_accounts(
    session: AsyncSession = Depends(_session), user: User = Depends(_current_user)
) -> list[AccountOut]:
    trading_repo = TradingRepository(session)
    rows = await trading_repo.list_accounts(user.id)

    # 用户名下的账户常持有同一批合约——先跨账户批量查一次涉及的
    # instrument_id 并集,再对 InstrumentRepository 发一次批量查询,结果
    # 作为共享缓存分给每个账户的 create() 调用,不必每个账户各查一遍
    # (fix #7 已把单账户内部的合约查询降到 O(1),这里把跨账户的部分也降下去)。
    held_ids = await trading_repo.list_held_instrument_ids_for_accounts([row.id for row in rows])
    instrument_cache = await InstrumentRepository(session).get_by_ids(list(held_ids))

    out = []
    for row in rows:
        engine = await _load_engine(row.id, session, user.id, instrument_cache=instrument_cache)
        snapshot = await engine.account_overview()
        out.append(_to_account_out(row, snapshot))
    return out


@router.get("/accounts/{account_id}", response_model=AccountOut)
async def get_account(
    account_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> AccountOut:
    engine = await _load_engine(account_id, session, user.id)
    snapshot = await engine.account_overview()
    return _to_account_out(engine.account_row, snapshot)


@router.post("/accounts/{account_id}/orders/preview", response_model=OrderPreviewOut)
async def preview_order(
    account_id: int,
    body: OrderCreate,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> OrderPreviewOut:
    engine = await _load_engine(account_id, session, user.id)
    try:
        preview = await engine.preview_order(
            exchange=body.exchange,
            symbol=body.symbol,
            side=body.side,
            order_type=body.order_type,
            qty=body.qty,
            price=body.price,
            stop_price=body.stop_price,
            reduce_only=body.reduce_only,
            time_in_force=body.time_in_force,
        )
    except UnknownSymbolError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return OrderPreviewOut(
        accepted=preview.accepted,
        required_margin=preview.required_margin,
        liquidation_price=preview.liquidation_price,
        rejection_code=preview.rejection.code if preview.rejection is not None else None,
        rejection_message=preview.rejection.message if preview.rejection is not None else None,
    )


@router.post("/accounts/{account_id}/orders", response_model=OrderOut, status_code=201)
async def place_order(
    account_id: int,
    body: OrderCreate,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> OrderOut:
    engine = await _load_engine(account_id, session, user.id)
    try:
        result = await engine.place_order(
            exchange=body.exchange,
            symbol=body.symbol,
            side=body.side,
            order_type=body.order_type,
            qty=body.qty,
            price=body.price,
            stop_price=body.stop_price,
            reduce_only=body.reduce_only,
            time_in_force=body.time_in_force,
            client_order_id=body.client_order_id,
            ts=datetime.now(UTC),
        )
    except UnknownSymbolError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if not result.accepted:
        assert result.rejection is not None
        return OrderOut(
            accepted=False,
            order_id=None,
            status=None,
            fill=None,
            rejection_code=result.rejection.code,
            rejection_message=result.rejection.message,
        )

    fill_out = None
    status = OrderStatus.NEW
    if result.fill is not None and result.fill.filled:
        status = OrderStatus.FILLED
        assert result.fill.fill_price is not None and result.order_id is not None
        fill_out = FillOut(
            order_id=result.order_id,
            symbol=body.symbol,
            price=result.fill.fill_price,
            qty=result.fill.filled_qty,
            fee=result.fill.fee,
            is_maker=result.fill.is_maker,
            realized_pnl=Decimal(0),  # 这里只回显本次成交的撮合结果,已实现盈亏在 FillOut 历史端点里才有意义
            ts=datetime.now(UTC),
        )
    elif result.fill is not None and result.fill.status is OrderStatus.CANCELED:
        status = OrderStatus.CANCELED

    return OrderOut(
        accepted=True, order_id=result.order_id, status=status, fill=fill_out,
        rejection_code=None, rejection_message=None,
    )


@router.delete("/accounts/{account_id}/orders/{order_id}")
async def cancel_order(
    account_id: int,
    order_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> dict[str, bool]:
    engine = await _load_engine(account_id, session, user.id)
    cancelled = await engine.cancel_order_by_id(order_id)
    if not cancelled:
        raise HTTPException(status_code=404, detail=f"挂单 {order_id} 不存在")
    return {"cancelled": True}


@router.patch("/accounts/{account_id}/leverage", response_model=LeverageChangeOut)
async def change_leverage(
    account_id: int,
    body: LeverageChangeIn,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> LeverageChangeOut:
    engine = await _load_engine(account_id, session, user.id)
    result = await engine.set_leverage(body.symbol, body.leverage, datetime.now(UTC))
    return LeverageChangeOut(accepted=result.accepted, rejection=result.rejection)


@router.get("/accounts/{account_id}/positions", response_model=list[PositionOut])
async def list_positions(
    account_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> list[PositionOut]:
    engine = await _load_engine(account_id, session, user.id)
    return [_to_position_out(view) for view in await engine.positions()]


@router.get("/accounts/{account_id}/orders", response_model=list[PendingOrderOut])
async def list_pending_orders(
    account_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> list[PendingOrderOut]:
    engine = await _load_engine(account_id, session, user.id)
    return [_to_pending_order_out(item) for item in engine.pending_orders()]


@router.get("/accounts/{account_id}/fills", response_model=list[FillOut])
async def list_fills(
    account_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> list[FillOut]:
    await authorize_account(account_id, session, user.id)
    instrument_repo = InstrumentRepository(session)
    rows = await TradingRepository(session).list_fills(account_id)
    symbol_cache: dict[int, str] = {}
    out = []
    for fill, order in rows:
        if order.instrument_id not in symbol_cache:
            instrument = await instrument_repo.get_by_id(order.instrument_id)
            symbol_cache[order.instrument_id] = instrument.symbol if instrument is not None else "?"
        out.append(
            FillOut(
                order_id=order.id,
                symbol=symbol_cache[order.instrument_id],
                price=fill.price,
                qty=fill.qty,
                fee=fill.fee,
                is_maker=fill.is_maker,
                realized_pnl=fill.realized_pnl,
                ts=fill.ts,
            )
        )
    return out


@router.get("/accounts/{account_id}/funding", response_model=list[FundingPaymentOut])
async def list_funding_payments(
    account_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> list[FundingPaymentOut]:
    await authorize_account(account_id, session, user.id)
    instrument_repo = InstrumentRepository(session)
    rows = await TradingRepository(session).list_funding_payments(account_id)
    symbol_cache: dict[int, str] = {}
    out = []
    for payment in rows:
        if payment.instrument_id not in symbol_cache:
            instrument = await instrument_repo.get_by_id(payment.instrument_id)
            symbol_cache[payment.instrument_id] = instrument.symbol if instrument is not None else "?"
        out.append(
            FundingPaymentOut(
                symbol=symbol_cache[payment.instrument_id],
                rate=payment.rate,
                amount=payment.amount,
                ts=payment.funding_time,
            )
        )
    return out
