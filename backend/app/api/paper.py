"""模拟盘 REST API(Task 24)。

**每个请求都重新 `PaperTradingEngine.create()` 一次**——无状态,直接复用
Task 23 已经验证过的重启恢复路径,不需要在进程里维护一份"当前活跃引擎"
的缓存。强平价/保证金率/权益这些派生量因此也总是按请求当下的行情现算
(见 `PaperTradingEngine.positions()`/`account_overview()` 的文档),不会
读到过期缓存。
"""

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.credential_crypto import CredentialDecryptionError
from app.auth.dependencies import build_current_user_dependency
from app.auth.rate_limit import enforce_rate_limit
from app.db import get_session
from app.domain.enums import AccountMode, OrderStatus
from app.domain.instruments import Instrument
from app.models.account import Account as AccountRow
from app.models.user import User
from app.redis_client import get_redis
from app.repositories.backtest import BacktestRunRepository
from app.repositories.instrument import InstrumentRepository
from app.repositories.trading import PendingOrder, TradingRepository
from app.schemas.paper import (
    AccountCreate,
    AccountOut,
    AttentionOrderOut,
    AttributionOut,
    ComparisonOut,
    CurveMetricsOut,
    EquityPointOut,
    FillOut,
    FundingPaymentOut,
    LeverageChangeIn,
    LeverageChangeOut,
    OrderCreate,
    OrderOut,
    OrderPreviewOut,
    PendingOrderOut,
    PositionOut,
    SymbolAttributionOut,
)
from app.services import attribution
from app.services.liquidation_fee import effective_liquidation_fee_rate
from app.services.live_engine import LiveExchangeUnavailableError, LiveTradingEngine
from app.services.live_vs_backtest import compare
from app.services.paper_engine import (
    AccountSnapshot,
    PaperTradingEngine,
    PositionView,
    UnknownSymbolError,
)
from app.services.trading_engine_factory import create_engine_for


@dataclass(frozen=True)
class _CurvePoint:
    """喂给 `app/backtest/metrics.py::EquityPoint` 协议的最小结构。

    回测那边的点来自 JSONB、实盘那边来自 ORM 行,两者都不是 `EquitySnapshot`;
    与其为了比较去重建完整的快照对象(那要编造 `used_margin` 之类根本不参与
    计算的字段),不如只带上指标真正读的两个字段。
    """

    ts: datetime
    equity: Decimal


router = APIRouter(prefix="/api/paper", tags=["paper"])


async def _session() -> AsyncIterator[AsyncSession]:
    async with get_session() as session:
        yield session


_current_user = build_current_user_dependency(_session)


PAPER_ORDER_RATE_LIMIT = (60, 60)
"""模拟盘下单:60 次 / 分钟 / 账户。模拟盘没有真实资金风险,这条限流的
目标只是挡住失控的循环把数据库写爆,给正常的手动操作留足空间。"""

LIVE_ORDER_RATE_LIMIT = (10, 60)
"""**实盘下单:10 次 / 分钟 / 账户。** 这是一条以"真实资金"为量纲的安全阀,
不是防 DoS 的性能保护——人工手动下单一分钟撑死点几次,超过这个量级只有
两种可能:前端循环 bug,或者 token 被人拿去刷单。两种情况都应该被立刻
挡住,而不是等发现的时候已经成交了几百笔。

**按账户限流而不是按 IP。** 失控的循环和被盗的 token 都来自同一个 IP,
按 IP 限流对这两种真实场景没有区分度;真正要保护的是"这个账户在这交易所
的资金",账户才是正确的限流维度。自动调仓不经过这个端点(见
`app/worker.py::_run_auto_trading`),不会被这条限流误伤。"""

CANCEL_ORDER_RATE_LIMIT = (60, 60)
"""撤单:60 次 / 分钟 / 账户。比下单宽松——撤单是**减少**敞口的方向,
风控上应当鼓励而不是限制;这里只挡住彻底失控的循环。"""


async def _enforce_account_rate_limit(
    redis: Redis, account_id: int, action: str, limit: tuple[int, int]
) -> None:
    await enforce_rate_limit(
        redis,
        f"trading:{action}:{account_id}",
        max_attempts=limit[0],
        window_seconds=limit[1],
    )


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


@asynccontextmanager
async def _load_engine(
    account_id: int,
    session: AsyncSession,
    user_id: int,
    *,
    instrument_cache: Mapping[int, Instrument] | None = None,
) -> AsyncIterator[PaperTradingEngine | LiveTradingEngine]:
    """按账户的 `mode` 分发到对应的引擎(实盘 Phase 2)——见
    `app.services.trading_engine_factory` 的模块文档字符串。这个端点是
    人工对着一个具体账户操作(下单/撤单/查询),恰好是实盘账户也该走
    这条路径的场景;定时扫描/自动调仓不经过这里。

    **异步上下文管理器,不是普通函数**——`LiveTradingEngine` 持有真实的
    ccxt 网络连接(见其 `close()` 的文档字符串),每个请求都新建一个引擎
    却不释放,会在每次实盘账户请求后都泄漏一条连接。`async with` 保证
    不管端点函数体是正常返回还是抛异常,`engine.close()` 都会被执行——
    `PaperTradingEngine.close()` 是 no-op,两种引擎能被同一段调用代码
    无差别对待。
    """
    await authorize_account(account_id, session, user_id)
    trading_repo = TradingRepository(session)
    try:
        engine = await create_engine_for(
            account_id, InstrumentRepository(session), trading_repo, redis=get_redis(),
            instrument_cache=instrument_cache,
        )
    except CredentialDecryptionError as exc:
        # **必须先于下面的 ValueError 分支**(它是 ValueError 的子类)。
        # 500 而不是 404:这不是"这个账户有问题",是服务端的密钥配置有问题
        # ——所有实盘账户都会同样失败。报成 404 会让前端静默退回账户选择器,
        # 用户看到的是"点了没反应",真正的原因一个字都看不到。
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    try:
        yield engine
    finally:
        await engine.close()


def _live_exchange_error_to_http(exc: LiveExchangeUnavailableError) -> HTTPException:
    """与 `app/api/live_accounts.py::test_connection` 同一套分类:凭据问题
    (422,用户能自己修)vs 其它一切(502,交易所那边的问题,不是我们的
    服务器坏了)。"""
    if exc.is_auth_error:
        return HTTPException(status_code=422, detail=f"连接交易所失败:API 凭据无效或权限不足({exc})")
    return HTTPException(status_code=502, detail=f"连接交易所失败:{exc}")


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
        # **报告实际生效的那个值,不是列里存的。** 实盘账户的预留费率按交易所
        # 推导(见 `services/liquidation_fee.py`),列里仍是 0——如果这里照实
        # 回 0,一个叫 `liquidation_fee_rate` 的字段就会和系统真正在用的费率
        # 对不上,而强平价正是按后者算的。同一个数在同一个界面上出现两种值,
        # 这个项目栽过一次了(盈亏归因面板的手续费符号)。
        liquidation_fee_rate=effective_liquidation_fee_rate(row),
        spread_bps=row.spread_bps,
        fill_requires_trade_through=row.fill_requires_trade_through,
        mode=row.mode,
        exchange=row.exchange,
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
        spread_bps=body.fee_config.spread_bps,
        fill_requires_trade_through=body.fee_config.fill_requires_trade_through,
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
        async with _load_engine(row.id, session, user.id, instrument_cache=instrument_cache) as engine:
            snapshot = await engine.account_overview()
        out.append(_to_account_out(row, snapshot))
    return out


@router.get("/accounts/{account_id}", response_model=AccountOut)
async def get_account(
    account_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> AccountOut:
    async with _load_engine(account_id, session, user.id) as engine:
        try:
            snapshot = await engine.account_overview()
        except LiveExchangeUnavailableError as exc:
            raise _live_exchange_error_to_http(exc) from exc
        return _to_account_out(engine.account_row, snapshot)


@router.post("/accounts/{account_id}/orders/preview", response_model=OrderPreviewOut)
async def preview_order(
    account_id: int,
    body: OrderCreate,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> OrderPreviewOut:
    async with _load_engine(account_id, session, user.id) as engine:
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
    redis: Redis = Depends(get_redis),
) -> OrderOut:
    # 限流放在归属校验(`_load_engine` 内部的 `authorize_account`)之前会让
    # 不属于自己的 account_id 也能消耗别人的配额,因此先校验归属拿到账户
    # 行,再按它的 mode 选限流档位——实盘的阈值比模拟盘严得多,理由见
    # `LIVE_ORDER_RATE_LIMIT`。
    account_row = await authorize_account(account_id, session, user.id)
    await _enforce_account_rate_limit(
        redis,
        account_id,
        "place_order",
        LIVE_ORDER_RATE_LIMIT if account_row.mode is AccountMode.LIVE else PAPER_ORDER_RATE_LIMIT,
    )
    async with _load_engine(account_id, session, user.id) as engine:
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
        # `order_id` 不能硬编码成 None——模拟盘的拒绝确实从不落本地订单行,
        # 但实盘的 SUBMISSION_UNKNOWN(网络超时导致提交结果不确定)恰恰是
        # 幂等状态机专门落一行本地订单、留给人工核实的场景(见
        # `LiveTradingEngine._submission_unknown`)。这里如果继续吐 None,
        # 调用方就彻底找不到这笔需要人工介入的订单——`result.order_id`
        # 对模拟盘的拒绝分支本来就是 None(见 `PaperTradingEngine.
        # place_order` 的各个 `PlaceOrderResult(accepted=False, ...)`,
        # 从不传 order_id),原样透传对两种引擎都正确。
        return OrderOut(
            accepted=False,
            order_id=result.order_id,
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
    redis: Redis = Depends(get_redis),
) -> dict[str, bool]:
    await authorize_account(account_id, session, user.id)
    await _enforce_account_rate_limit(redis, account_id, "cancel_order", CANCEL_ORDER_RATE_LIMIT)
    async with _load_engine(account_id, session, user.id) as engine:
        try:
            cancelled = await engine.cancel_order_by_id(order_id)
        except LiveExchangeUnavailableError as exc:
            raise _live_exchange_error_to_http(exc) from exc
    if not cancelled:
        raise HTTPException(status_code=404, detail=f"挂单 {order_id} 不存在")
    return {"cancelled": True}


@router.patch("/accounts/{account_id}/leverage", response_model=LeverageChangeOut)
async def change_leverage(
    account_id: int,
    body: LeverageChangeIn,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
    redis: Redis = Depends(get_redis),
) -> LeverageChangeOut:
    # 改杠杆对实盘是一次真实的交易所写操作(而且会改变已有仓位的强平价),
    # 与下单同级别对待。
    account_row = await authorize_account(account_id, session, user.id)
    await _enforce_account_rate_limit(
        redis,
        account_id,
        "set_leverage",
        LIVE_ORDER_RATE_LIMIT if account_row.mode is AccountMode.LIVE else PAPER_ORDER_RATE_LIMIT,
    )
    async with _load_engine(account_id, session, user.id) as engine:
        result = await engine.set_leverage(body.symbol, body.leverage, datetime.now(UTC))
    return LeverageChangeOut(accepted=result.accepted, rejection=result.rejection)


@router.get("/accounts/{account_id}/positions", response_model=list[PositionOut])
async def list_positions(
    account_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> list[PositionOut]:
    async with _load_engine(account_id, session, user.id) as engine:
        try:
            views = await engine.positions()
        except LiveExchangeUnavailableError as exc:
            raise _live_exchange_error_to_http(exc) from exc
    return [_to_position_out(view) for view in views]


@router.get("/accounts/{account_id}/orders", response_model=list[PendingOrderOut])
async def list_pending_orders(
    account_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> list[PendingOrderOut]:
    async with _load_engine(account_id, session, user.id) as engine:
        return [_to_pending_order_out(item) for item in await engine.pending_orders()]


@router.get(
    "/accounts/{account_id}/orders/attention", response_model=list[AttentionOrderOut]
)
async def list_orders_needing_attention(
    account_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> list[AttentionOrderOut]:
    """提交结果不确定、系统不会再自动处理的订单。

    **不经引擎,直接读库。** `SUBMISSION_UNKNOWN` 的本质是"本地记录与交易所
    状态可能不一致",而引擎的职责是维护那个一致性——让它来报告自己没能
    处理的情形,等于让被怀疑的一方出具证明。模拟盘账户永远返回空列表:
    这个状态只可能由真实网络提交产生。

    路由必须排在 `/orders/{order_id}` 之类的动态段之前,否则 "attention"
    会被当成一个订单 id 去解析。这里它排在 `/orders` 之后、`/fills` 之前,
    而 `/orders/{...}` 的写法只有 DELETE,不冲突。
    """
    await authorize_account(account_id, session, user.id)
    repo = TradingRepository(session)
    rows = await repo.list_orders_needing_attention(account_id)
    if not rows:
        return []
    instruments = await InstrumentRepository(session).get_by_ids(
        list({row.instrument_id for row in rows})
    )
    symbol_by_id = {iid: inst.symbol for iid, inst in instruments.items()}
    return [
        AttentionOrderOut(
            order_id=row.id,
            symbol=symbol_by_id.get(row.instrument_id, str(row.instrument_id)),
            side=row.side,
            order_type=row.type,
            qty=row.qty,
            price=row.price,
            client_order_id=row.client_order_id,
            created_at=row.created_at,
        )
        for row in rows
    ]


@router.get(
    "/accounts/{account_id}/equity-history", response_model=list[EquityPointOut]
)
async def list_equity_history(
    account_id: int,
    days: int = 30,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> list[EquityPointOut]:
    """账户权益的时间序列。

    **不经引擎、直接读库。** 这是历史数据,引擎负责的是"此刻怎么样";让引擎
    参与只会为一次纯读取白白建一个可能要连交易所的对象。

    采样由 `app/worker.py::sample_account_equity` 每 5 分钟写入——**worker
    不启动就没有这条曲线**,与回测任务、资金费结算是同一条依赖。
    """
    await authorize_account(account_id, session, user.id)
    since = datetime.now(UTC) - timedelta(days=max(1, min(days, 365)))
    rows = await TradingRepository(session).list_equity_snapshots(account_id, since=since)
    return [
        EquityPointOut(
            ts=row.ts,
            equity=row.equity,
            wallet_balance=row.wallet_balance,
            margin_ratio=row.margin_ratio,
        )
        for row in rows
    ]


@router.get(
    "/accounts/{account_id}/vs-backtest/{run_id}",
    response_model=ComparisonOut,
)
async def compare_with_backtest(
    account_id: int,
    run_id: int,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> ComparisonOut:
    """把这个账户跑出来的权益曲线和当初那份回测并排比较。

    **这是量化系统里最该被回答、也最容易被含糊过去的问题。** 回测说年化 40%、
    最大回撤 12%,跑了三周的账户实际是什么样?没有一个把两者摆在一起的地方,
    人只能凭印象说"感觉差不多"。

    只给按周期归一化、因而可比的三个指标(年化 / 夏普 / 最大回撤)。总收益
    不给:回测跑三年、账户跑三周,放一起没有意义。

    **账户权益先重采样到回测曲线的 bar 间隔**——不对齐的话高频采样会把更多
    噪声计进波动率,夏普系统性地让实盘显得更差,而那会让人去改一个根本没坏
    的策略。两边之后走的是同一套指标函数。
    """
    await authorize_account(account_id, session, user.id)
    result_row = await BacktestRunRepository(session, user.id).get_result(run_id)
    if result_row is None:
        raise HTTPException(status_code=404, detail="回测结果不存在")

    points = result_row.equity_curve.get("points", [])
    backtest_curve = [
        _CurvePoint(ts=datetime.fromisoformat(p["ts"]), equity=Decimal(p["equity"]))
        for p in points
    ]
    snapshots = await TradingRepository(session).list_equity_snapshots(account_id)
    live_curve = [_CurvePoint(ts=row.ts, equity=row.equity) for row in snapshots]

    comparison = compare(backtest_curve, live_curve)
    return ComparisonOut(
        backtest=None if comparison.backtest is None else CurveMetricsOut(**asdict(comparison.backtest)),
        live=None if comparison.live is None else CurveMetricsOut(**asdict(comparison.live)),
        resampled_to_seconds=comparison.resampled_to_seconds,
        note=comparison.note,
    )


@router.get("/accounts/{account_id}/attribution", response_model=AttributionOut)
async def get_attribution(
    account_id: int,
    days: int = 30,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> AttributionOut:
    """盈亏归因:把这段区间的收益拆成价格盈亏 / 手续费 / 资金费,并按合约分解。

    **回测早就能回答"靠什么赚钱",真金白银的账户此前不能。** 账户一个月
    回撤 3%,查不出是长期净多头被资金费放血、还是每小时调仓的手续费磨损、
    还是模型真看错了方向——三者的处理完全相反。

    符号约定与 `app/backtest/metrics.py::compute_report` 逐字一致,所以这份
    分解可以直接跟当初那份回测报告并排比较。

    **实盘的交易所强平会以普通成交的形式出现在 `fills` 里**,因此它的盈亏
    已经计入 `price_pnl`,不会被下面那一项重复计算。

    **模拟盘不是这样**,而这里此前漏了整整一项:`PaperTradingEngine.
    _check_liquidation` 只写 `liquidation_events`、不写 `Fill` 行,而这个
    分解完全建立在 fills 上。实测一个被强平的账户:事件表里记着损失 598.10,
    归因却返回 `net: -0.45`、`dominant_cost: "fees"` —— 差约 1300 倍,还把
    原因甩给了手续费,用户会照着它去调手续费假设。所以 `liquidation_loss`
    单独从 `liquidation_events` 取,与另外三项互不重叠。
    """
    await authorize_account(account_id, session, user.id)
    until = datetime.now(UTC)
    since = until - timedelta(days=max(1, min(days, 365)))

    repo = TradingRepository(session)
    rows = await repo.attribution_by_instrument(account_id, since=since, until=until)
    instruments = await InstrumentRepository(session).get_by_ids(
        list({instrument_id for instrument_id, *_ in rows})
    )
    result = attribution.build(
        rows,
        {iid: inst.symbol for iid, inst in instruments.items()},
        liquidation_loss=await repo.liquidation_loss_total(account_id, since=since, until=until),
    )
    return AttributionOut(
        since=since,
        until=until,
        price_pnl=result.price_pnl,
        fees=result.fees,
        funding=result.funding,
        liquidation_loss=result.liquidation_loss,
        net=result.net,
        dominant_cost=result.dominant_cost,
        by_symbol=[
            SymbolAttributionOut(
                symbol=item.symbol,
                price_pnl=item.price_pnl,
                fees=item.fees,
                funding=item.funding,
                net=item.net,
                fill_count=item.fill_count,
            )
            for item in result.by_symbol
        ],
    )


@router.get("/accounts/{account_id}/fills", response_model=list[FillOut])
async def list_fills(
    account_id: int,
    days: int | None = None,
    limit: int = 200,
    session: AsyncSession = Depends(_session),
    user: User = Depends(_current_user),
) -> list[FillOut]:
    """成交流水。

    **`days`/`limit` 在此之前根本不存在**:仓储里写死 `limit=200`,端点连
    这个参数都不暴露。跑了几周的账户,那可能只覆盖两天——想核对上个月某一天
    到底发生了什么,做不到。

    `limit` 上限 5000:再多的话响应体本身就成了问题,那种规模的分析应该
    走归因端点(它在数据库里聚合)而不是把几万行原始成交拉到浏览器里。
    """
    await authorize_account(account_id, session, user.id)
    instrument_repo = InstrumentRepository(session)
    since = None if days is None else datetime.now(UTC) - timedelta(days=max(1, min(days, 365)))
    rows = await TradingRepository(session).list_fills(
        account_id, limit=max(1, min(limit, 5000)), since=since
    )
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
