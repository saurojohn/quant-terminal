"""`LiveTradingEngine` 对真实 Gate.io 测试网的端到端验证。

**默认跳过**:只有 `backend/.env.testnet` 里配了 `GATEIO_TESTNET_API_KEY/SECRET` 才会运行,
CI 不会跑它。运行:

    uv run pytest tests/test_live_engine_gateio_testnet.py -v

引擎的单元测试用的是假适配器,测不出交易所自己的行为(client id 长度/前缀、已完结
列表不含未成交就撤销的订单、重复 id 不被拒绝)。这里用真实适配器 + 真实测试网 +
真实数据库,把幂等状态机、紧急平仓、对账接起来跑一遍。

适配器硬编码 `testnet=True`,并在构造后检查 URL 确实指向测试网。
"""

import asyncio
import os
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import ccxt
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import OrderSide, OrderStatus, OrderType, PositionSide, TimeInForce
from app.exchanges.gateio import GateioAdapter
from app.repositories.instrument import InstrumentRepository
from app.repositories.reconciliation import ReconciliationRepository
from app.repositories.trading import TradingRepository
from app.scripts.testnet_smoke import SYMBOL, _assert_sandbox, _load_env_file
from app.services.emergency import close_all_positions
from app.services.live_engine import LiveTradingEngine, new_client_order_id
from app.worker import _POSITION_DRIFT, _reconcile_account
from tests.test_auto_trading_service import (  # noqa: F401  (fixtures)
    _isolated_artifact_dir,
    real_redis,
)
from tests.test_live_engine import _seed_instrument, _seed_live_account

_load_env_file()
_KEY = os.environ.get("GATEIO_TESTNET_API_KEY")
_SECRET = os.environ.get("GATEIO_TESTNET_API_SECRET")

pytestmark = pytest.mark.skipif(
    not (_KEY and _SECRET), reason="没有配置 GATEIO_TESTNET_API_KEY/SECRET(backend/.env.testnet)"
)

QTY = Decimal("0.0017")  # ≈ 140 USDT


async def _signed_position(adapter: Any) -> Decimal:
    for p in await adapter.fetch_positions():
        if p.symbol == SYMBOL:
            return Decimal(p.qty if p.side is PositionSide.LONG else -p.qty)
    return Decimal(0)


async def _flatten(adapter: Any) -> None:
    qty = await _signed_position(adapter)
    if qty != 0:
        await adapter.place_order(
            SYMBOL, OrderSide.SELL if qty > 0 else OrderSide.BUY, OrderType.MARKET, abs(qty),
            reduce_only=True, client_order_id=new_client_order_id(), time_in_force=TimeInForce.IOC,
        )
        await asyncio.sleep(2)


@pytest.fixture
async def adapter() -> Any:
    assert _KEY and _SECRET
    real = GateioAdapter.authenticated(api_key=_KEY, api_secret=_SECRET, testnet=True)
    _assert_sandbox(real)
    await real.fetch_instruments()
    await _flatten(real)
    try:
        yield real
    finally:
        for symbol, ack in await real.fetch_open_orders():
            await real.cancel_order(symbol, ack.exchange_order_id)
        await _flatten(real)
        await real.close()


async def _engine(session: AsyncSession, adapter: Any) -> tuple[LiveTradingEngine, int, int]:
    account_id = await _seed_live_account(session)
    instrument_id = await _seed_instrument(session)
    row = await TradingRepository(session).get_account_row(account_id)
    assert row is not None
    engine = LiveTradingEngine(
        account_row=row, adapter=adapter, instrument_repo=InstrumentRepository(session),
        trading_repo=TradingRepository(session),
    )
    return engine, account_id, instrument_id


class _TimesOut:
    """包一层真实适配器:第一次 `place_order` 按 `send_first` 决定先不先真的发出去,
    然后抛网络超时——复现'提交结果未知'。其余调用原样透传。"""

    def __init__(self, real: Any, *, send_first: bool) -> None:
        self._real = real
        self._send_first = send_first
        self.sent = 0
        self._tripped = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    async def place_order(self, *args: Any, **kwargs: Any) -> Any:
        if not self._tripped:
            self._tripped = True
            if self._send_first:
                await self._real.place_order(*args, **kwargs)
                self.sent += 1
            raise ccxt.RequestTimeout("simulated timeout")
        self.sent += 1
        return await self._real.place_order(*args, **kwargs)


async def test_market_order_goes_through_the_engine_and_is_recorded(
    db_session: AsyncSession, adapter: Any
) -> None:
    engine, account_id, _ = await _engine(db_session, adapter)

    result = await engine.place_order(
        exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.MARKET,
        qty=QTY, ts=datetime.now(UTC),
    )

    assert result.accepted, result.rejection
    orders = await TradingRepository(db_session).list_orders(account_id)
    assert len(orders) == 1
    assert orders[0].status is OrderStatus.FILLED
    assert orders[0].exchange_order_id is not None
    assert len(orders[0].client_order_id) <= 28
    assert await _signed_position(adapter) == QTY


async def test_a_timeout_after_the_order_was_sent_does_not_place_a_second_order(
    db_session: AsyncSession, adapter: Any
) -> None:
    """**幂等状态机的核心保证,对真实交易所。** 订单其实已经成立,只是响应超时了:
    引擎必须按 client id 查到它并采用,不能再提交一次。"""
    wrapped = _TimesOut(adapter, send_first=True)
    engine, account_id, _ = await _engine(db_session, wrapped)

    result = await engine.place_order(
        exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.MARKET,
        qty=QTY, ts=datetime.now(UTC),
    )

    assert result.accepted, result.rejection
    assert wrapped.sent == 1, "只能真正发出一次"
    await asyncio.sleep(2)
    assert await _signed_position(adapter) == QTY, "持仓必须是一份,不是两份"
    orders = await TradingRepository(db_session).list_orders(account_id)
    assert len(orders) == 1 and orders[0].status is OrderStatus.FILLED


async def test_a_timeout_before_the_order_was_sent_is_retried_exactly_once(
    db_session: AsyncSession, adapter: Any
) -> None:
    wrapped = _TimesOut(adapter, send_first=False)
    engine, account_id, _ = await _engine(db_session, wrapped)

    result = await engine.place_order(
        exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.MARKET,
        qty=QTY, ts=datetime.now(UTC),
    )

    assert result.accepted, result.rejection
    assert wrapped.sent == 1
    await asyncio.sleep(2)
    assert await _signed_position(adapter) == QTY
    orders = await TradingRepository(db_session).list_orders(account_id)
    assert len(orders) == 1 and orders[0].status is OrderStatus.FILLED


async def test_reconciliation_records_the_fill_and_finds_no_position_drift(
    db_session: AsyncSession, adapter: Any
) -> None:
    engine, account_id, instrument_id = await _engine(db_session, adapter)
    await engine.place_order(
        exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.MARKET,
        qty=QTY, ts=datetime.now(UTC),
    )
    await asyncio.sleep(2)

    _, recorded = await _reconcile_account(
        TradingRepository(db_session), InstrumentRepository(db_session), account_id, adapter,
        datetime.now(UTC),
    )
    await db_session.commit()

    assert recorded >= 1
    fills = await TradingRepository(db_session).list_fills(account_id)
    assert sum((f.qty for f, _ in fills), Decimal(0)) == QTY
    assert await ReconciliationRepository(db_session).latest_for(
        account_id, instrument_id, _POSITION_DRIFT
    ) is None, "本地成交累加应当与交易所持仓一致"


@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SELL], ids=["long", "short"])
async def test_emergency_close_flattens_a_real_position(
    db_session: AsyncSession, adapter: Any, side: OrderSide
) -> None:
    engine, _, _ = await _engine(db_session, adapter)
    placed = await engine.place_order(
        exchange="gateio", symbol=SYMBOL, side=side, order_type=OrderType.MARKET,
        qty=QTY, ts=datetime.now(UTC),
    )
    assert placed.accepted, placed.rejection
    await asyncio.sleep(2)
    views = await engine.positions()
    expected = QTY if side is OrderSide.BUY else -QTY
    assert [v.qty for v in views if v.symbol == SYMBOL] == [expected], "空头的 qty 必须为负"

    result = await close_all_positions(engine, ts=datetime.now(UTC))
    await asyncio.sleep(2)

    assert result.fully_flat, result.failed
    assert [c["symbol"] for c in result.closed] == [SYMBOL]
    assert await _signed_position(adapter) == 0


async def _collect(stream: Any, sink: list[Any], errors: list[BaseException]) -> None:
    try:
        async for item in stream:
            sink.append(item)
    except asyncio.CancelledError:
        raise
    except BaseException as exc:  # noqa: BLE001 — 订阅失败要在断言消息里看得到
        errors.append(exc)


async def _wait_for(predicate: Any, timeout: float = 20.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.5)
    return False


async def test_websocket_streams_deliver_the_orders_and_fills_of_a_real_order(adapter: Any) -> None:
    """`live_fill_listener` 依赖 `watch_orders()`/`watch_my_trades()` 真的收到合约订单
    的推送。ccxt.pro 的 Gate.io 在没指定市场/类型时默认订阅现货——那样连接是通的、
    心跳是绿的,却永远收不到合约成交。"""
    orders: list[Any] = []
    trades: list[Any] = []
    errors: list[BaseException] = []
    seen: list[str] = []  # 收到的原始消息摘要(不含凭据),断言失败时用来定位
    original_handle = adapter._pro.handle_message

    def recording_handle(client: Any, message: Any) -> Any:
        if isinstance(message, dict):
            seen.append(
                f"{message.get('channel')}/{message.get('event')} err={message.get('error')} "
                f"result={str(message.get('result'))[:120]}"
            )
        return original_handle(client, message)

    adapter._pro.handle_message = recording_handle
    tasks = [
        asyncio.create_task(_collect(adapter.watch_orders(), orders, errors)),
        asyncio.create_task(_collect(adapter.watch_my_trades(), trades, errors)),
    ]
    try:
        # 必须等两条订阅都确认成功再下单:建立连接 + 加载市场要好几秒,订阅确认之前
        # 发生的成交不会补推(`live_fill_listener` 靠对账 cron 兜住那个窗口)。
        subscribed = await _wait_for(
            lambda: any("futures.orders/subscribe" in m for m in seen)
            and any("futures.usertrades/subscribe" in m for m in seen),
            timeout=40,
        )
        assert subscribed, f"订阅没有在 40 秒内建立成功,订阅错误 {errors!r},原始消息 {seen[:12]!r}"
        ack = await adapter.place_order(
            SYMBOL, OrderSide.BUY, OrderType.MARKET, QTY,
            client_order_id=new_client_order_id(), time_in_force=TimeInForce.IOC,
        )
        got_trade = await _wait_for(lambda: any(t.exchange_order_id == ack.exchange_order_id for t in trades))
        got_order = await _wait_for(lambda: any(o.exchange_order_id == ack.exchange_order_id for o in orders))
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    assert got_trade, f"watch_my_trades 没收到合约成交推送(收到 {len(trades)} 条,订阅错误 {errors!r},原始消息 {seen[:12]!r})"
    assert got_order, f"watch_orders 没收到合约订单推送(收到 {len(orders)} 条,订阅错误 {errors!r},原始消息 {seen[:12]!r})"
    fills = [t for t in trades if t.exchange_order_id == ack.exchange_order_id]
    assert sum((t.qty for t in fills), Decimal(0)) == QTY, "WS 成交数量必须与下单量一致(张数换算)"


async def test_auto_trading_tick_opens_and_closes_a_real_position(
    db_session: AsyncSession, adapter: Any, real_redis: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """自动调仓整条链路对真实测试网:模型打分 → 调仓计划 → `LiveTradingEngine` →
    真实下单 → 持仓。再跑一轮应当不动(已在目标权重);把最低分门槛调到不可能达到
    时目标为空仓,应当把持仓平掉。

    行情/模型用 `tests/test_auto_trading_service.py` 的合成数据(选哪个标的由模型
    决定),标记价用测试网的真实价格,保证下单量与交易所的真实规则相符。"""
    import app.services.auto_trading as auto_trading_module
    from app.repositories.auto_trade import AutoTradeRepository
    from app.repositories.universe import UniverseRepository
    from app.services.auto_trading import run_auto_trading_tick, snapshot_config
    from tests.conftest import seed_last_trade
    from tests.test_auto_trading_service import (
        BTC,
        ETH,
        HOUR,
        SOL,
        T0,
        _seed_three_symbols,
        _train_a_real_model,
    )

    ids = await _seed_three_symbols(db_session)
    account_id = await _seed_live_account(db_session)
    row = await TradingRepository(db_session).get_account_row(account_id)
    assert row is not None
    user_id = row.user_id
    universe = await UniverseRepository(db_session, user_id).get_or_create_adhoc(
        list(ids.values()), T0 + 10 * HOUR
    )
    model_id = await _train_a_real_model(db_session, user_id, ids, universe.id)

    for symbol in (BTC, ETH, SOL):
        ticker = await adapter._exchange.fetch_ticker(symbol)
        await seed_last_trade(real_redis, "gateio", symbol, str(ticker["last"]))

    engine = LiveTradingEngine(
        account_row=row, adapter=adapter, instrument_repo=InstrumentRepository(db_session),
        trading_repo=TradingRepository(db_session), redis=real_redis,
    )

    async def fake_create_engine_for(*args: Any, **kwargs: Any) -> LiveTradingEngine:
        return engine

    monkeypatch.setattr(auto_trading_module, "create_engine_for", fake_create_engine_for)

    auto_repo = AutoTradeRepository(db_session)

    async def tick(*, min_score: Decimal | None = None) -> Any:
        config = await auto_repo.upsert_config(
            account_id, model_id=model_id, universe_id=universe.id, enabled=True,
            top_n=1, allow_short=False, leverage_cap=Decimal(1), interval="1h",
            min_rebalance_interval_minutes=1, margin_buffer=Decimal("0.10"),
            min_weight_change=Decimal("0.05"), min_score=min_score,
            max_notional_per_tick=Decimal(5000),
        )
        await db_session.commit()
        return await run_auto_trading_tick(
            db_session, snapshot_config(config), account_id=account_id, user_id=user_id,
            ts=T0 + 90 * HOUR, redis=real_redis,
        )

    async def held() -> dict[str, Decimal]:
        await asyncio.sleep(2)
        return {p.symbol: p.qty for p in await adapter.fetch_positions() if p.qty != 0}

    # 1. 开仓
    first = await tick()
    assert first.order_count >= 1, f"应当下出订单,skipped={first.skipped}"
    assert not [s for s in first.skipped if "未被接受" in s["reason"]], first.skipped
    positions = await held()
    assert len(positions) == 1, f"top_n=1,应当只持有一个标的:{positions}"
    symbol, qty = next(iter(positions.items()))
    notional = qty * Decimal(str((await adapter._exchange.fetch_ticker(symbol))["last"]))
    balance = await adapter.fetch_balance()
    assert Decimal("0.5") * balance.total < notional < Decimal("1.1") * balance.total, (
        f"名义价值 {notional} 应当接近权益 {balance.total}(杠杆 1、权重 100%、留 10% 保证金缓冲)"
    )

    # 2. 再跑一轮:收敛,不翻向、不超限。(调仓器每轮按剩余保证金补仓,所以可能
    #    再下一小笔,直到贴近 `margin_buffer` 留出的上限。)
    second = await tick()
    assert not [s for s in second.skipped if "未被接受" in s["reason"]], second.skipped
    after = await held()
    assert list(after) == [symbol], f"仍然只持有同一个标的:{after}"
    assert qty <= after[symbol], "不该减仓"
    new_notional = after[symbol] * Decimal(str((await adapter._exchange.fetch_ticker(symbol))["last"]))
    assert new_notional < Decimal("1.1") * (await adapter.fetch_balance()).total

    # 3. 门槛高到没有任何标的够格 → 目标空仓 → 平掉
    third = await tick(min_score=Decimal(1000))
    assert third.order_count >= 1
    assert await held() == {}, "目标空仓时应当把持仓平掉"
