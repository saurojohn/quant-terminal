"""实盘成交实时监听服务(`app/live_fill_listener.py`)。

背景:`app/services/paper_driver.py::PaperTradingDriver` 是这个模块的反面
教材——实现完整、测试也过,但全项目找不到任何地方真正把它跑起来过。这次
`app/live_fill_listener.py` 要避免同一个坑,测试范围因此不只是"落库逻辑
对不对",还要覆盖"账户增减能不能被顶层循环感知到"这条编排逻辑本身。

分工:落库细节(`AccountListener._handle_order_ack`/`_handle_fill`)用真实
Postgres 验证;`run`/`_sync_listeners` 的账户增减编排用一个内存记账的假
适配器工厂验证,不测真实 WebSocket 连接(那是 `ccxt.pro` 自己的职责,不是
这个模块的)。
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import delete as sa_delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.enums import (
    ContractType,
    InstrumentStatus,
    MarginMode,
    MarginModel,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionMode,
    TimeInForce,
)
from app.domain.instruments import Instrument
from app.engine.orders import Order as DomainOrder
from app.exchanges.base import ExchangeFill, ExchangeOrderAck, LiveExchangeAdapter
from app.live_fill_listener import AccountListener, _sync_listeners, health_check, run
from app.models.account import Account as AccountRow
from app.models.account import ExchangeCredential as ExchangeCredentialRow
from app.repositories.instrument import InstrumentRepository
from app.repositories.trading import TradingRepository
from app.scripts.seed import seed_default_user
from app.services.live_health import (
    WS_HEARTBEAT_KEY,
    WS_HEARTBEAT_TTL_SECONDS,
    mark_ws_subscription_alive,
)

T0 = datetime(2026, 1, 1, tzinfo=UTC)
SYMBOL = "BTC/USDT:USDT"
MAKER_FEE = Decimal("-0.0001")
TAKER_FEE = Decimal("0.00075")


def _session_factory_sharing(db_session: AsyncSession) -> async_sessionmaker[AsyncSession]:
    """新建一个绑定到 `db_session` 同一个连接/事务的 `async_sessionmaker`。

    `AccountListener`/`run` 内部各自 `async with session_factory() as
    session` 开短生命周期的会话——测试要让这些会话写入的数据在同一个测试
    事务里可见,并在 `db_session` fixture 结束时一并回滚,因此必须共享
    同一条底层连接,而不是另开一条(那样会连不上这个测试专用的临时数据、
    也不受 fixture 的回滚保护)。
    """
    return async_sessionmaker(
        bind=db_session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )


async def _seed_instrument(session: AsyncSession) -> int:
    instrument = Instrument(
        id=0, exchange="gateio", symbol=SYMBOL, raw_symbol="BTC_USDT",
        contract_type=ContractType.LINEAR_PERP, base="BTC", quote="USDT", settle="USDT",
        tick_size=Decimal("0.1"), qty_step=Decimal("0.0001"), min_qty=Decimal("0.0001"),
        min_notional=Decimal(0), contract_size=Decimal("0.0001"), max_leverage=100,
        margin_model=MarginModel.RISK_LIMIT, margin_tiers=[],
        funding_interval_hours=8, status=InstrumentStatus.TRADING,
        listed_at=T0 - timedelta(days=365), delisted_at=None,
    )
    ids = await InstrumentRepository(session).upsert_many([instrument])
    return ids[SYMBOL]


async def _seed_live_account(session: AsyncSession, *, name: str = "gateio-live") -> AccountRow:
    user = await seed_default_user(session)
    trading_repo = TradingRepository(session)
    account = await trading_repo.create_live_account(
        user_id=user.id, name=name, exchange="gateio",
        settle_currency="USDT", margin_mode=MarginMode.CROSS,
        position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
    )
    await trading_repo.upsert_credentials(
        account.id, api_key_encrypted="enc-key", api_secret_encrypted="enc-secret", is_testnet=True,
    )
    await session.commit()
    return account


async def _seed_order(
    session: AsyncSession, *, account_id: int, instrument_id: int,
    status: OrderStatus, client_order_id: str, exchange_order_id: str | None = None,
) -> int:
    order = DomainOrder(
        symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.LIMIT, qty=Decimal(1),
        price=Decimal(50000), stop_price=None, reduce_only=False, time_in_force=TimeInForce.GTC,
        client_order_id=client_order_id,
    )
    order_id = await TradingRepository(session).create_order(
        account_id=account_id, instrument_id=instrument_id, order=order, status=status, created_at_bar=T0,
    )
    if exchange_order_id is not None:
        await TradingRepository(session).set_order_exchange_ack(
            order_id, exchange_order_id=exchange_order_id, status=status
        )
    await session.commit()
    return order_id


class TestHandleOrderAck:
    async def test_updates_status_by_known_exchange_order_id(self, db_session: AsyncSession) -> None:
        account = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        order_id = await _seed_order(
            db_session, account_id=account.id, instrument_id=instrument_id,
            status=OrderStatus.NEW, client_order_id="co-1", exchange_order_id="ex-1",
        )
        listener = AccountListener(account.id, adapter=None)  # type: ignore[arg-type]
        ack = ExchangeOrderAck(
            exchange_order_id="ex-1", status=OrderStatus.FILLED,
            filled_qty=Decimal(1), average_price=Decimal(50000), client_order_id="co-1",
        )

        await listener._handle_order_ack(_session_factory_sharing(db_session), ack)

        orders = await TradingRepository(db_session).list_orders(account.id)
        row = next(o for o in orders if o.id == order_id)
        assert row.status is OrderStatus.FILLED

    async def test_falls_back_to_client_order_id_when_exchange_order_id_unknown(
        self, db_session: AsyncSession
    ) -> None:
        account = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        order_id = await _seed_order(
            db_session, account_id=account.id, instrument_id=instrument_id,
            status=OrderStatus.SUBMISSION_UNKNOWN, client_order_id="co-1",
        )
        listener = AccountListener(account.id, adapter=None)  # type: ignore[arg-type]
        ack = ExchangeOrderAck(
            exchange_order_id="ex-1", status=OrderStatus.NEW,
            filled_qty=Decimal(0), average_price=None, client_order_id="co-1",
        )

        await listener._handle_order_ack(_session_factory_sharing(db_session), ack)

        orders = await TradingRepository(db_session).list_orders(account.id)
        row = next(o for o in orders if o.id == order_id)
        assert row.exchange_order_id == "ex-1"
        assert row.status is OrderStatus.NEW

    async def test_ignores_an_order_it_does_not_recognize(self, db_session: AsyncSession) -> None:
        """比如用户直接在交易所网页/App 上下的单——不是本系统提交的,
        不该被落库或报错。"""
        account = await _seed_live_account(db_session)
        listener = AccountListener(account.id, adapter=None)  # type: ignore[arg-type]
        ack = ExchangeOrderAck(
            exchange_order_id="ex-unknown", status=OrderStatus.FILLED,
            filled_qty=Decimal(1), average_price=Decimal(50000), client_order_id=None,
        )

        await listener._handle_order_ack(_session_factory_sharing(db_session), ack)  # 不应抛出

        assert await TradingRepository(db_session).list_orders(account.id) == []


class TestHandleFill:
    async def test_records_a_fill_for_a_known_order(self, db_session: AsyncSession) -> None:
        account = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        order_id = await _seed_order(
            db_session, account_id=account.id, instrument_id=instrument_id,
            status=OrderStatus.FILLED, client_order_id="co-1", exchange_order_id="ex-1",
        )
        listener = AccountListener(account.id, adapter=None)  # type: ignore[arg-type]
        fill = ExchangeFill(
            exchange_fill_id="fill-1", exchange_order_id="ex-1", symbol=SYMBOL,
            side=OrderSide.SELL, qty=Decimal(1), price=Decimal(50000),
            fee=Decimal("2.25"), is_maker=True, ts=T0,
        )

        await listener._handle_fill(_session_factory_sharing(db_session), fill)

        fills = await TradingRepository(db_session).list_fills(account.id)
        assert len(fills) == 1
        fill_row, order_row = fills[0]
        assert fill_row.exchange_fill_id == "fill-1"
        assert order_row.id == order_id
        assert fill_row.qty == Decimal(-1)  # SELL → 负数
        assert fill_row.is_maker is True

    async def test_ignores_a_fill_with_no_order_id(self, db_session: AsyncSession) -> None:
        account = await _seed_live_account(db_session)
        listener = AccountListener(account.id, adapter=None)  # type: ignore[arg-type]
        fill = ExchangeFill(
            exchange_fill_id="fill-orphan", exchange_order_id=None, symbol=SYMBOL,
            side=OrderSide.BUY, qty=Decimal(1), price=Decimal(50000),
            fee=Decimal(0), is_maker=False, ts=T0,
        )

        await listener._handle_fill(_session_factory_sharing(db_session), fill)  # 不应抛出

        assert await TradingRepository(db_session).list_fills(account.id) == []

    async def test_ignores_a_fill_with_no_matching_local_order(self, db_session: AsyncSession) -> None:
        account = await _seed_live_account(db_session)
        listener = AccountListener(account.id, adapter=None)  # type: ignore[arg-type]
        fill = ExchangeFill(
            exchange_fill_id="fill-orphan", exchange_order_id="ex-unknown", symbol=SYMBOL,
            side=OrderSide.BUY, qty=Decimal(1), price=Decimal(50000),
            fee=Decimal(0), is_maker=False, ts=T0,
        )

        await listener._handle_fill(_session_factory_sharing(db_session), fill)  # 不应抛出

        assert await TradingRepository(db_session).list_fills(account.id) == []


class FakeSubscriptionAdapter:
    """`run()`/`_sync_listeners()` 编排测试用的替身——`watch_orders`/
    `watch_my_trades` 立刻挂起(`asyncio.Event().wait()`,永不返回),模拟
    "订阅正常、只是没有新事件"这个稳定状态,不需要真的等 WebSocket。
    """

    def __init__(self) -> None:
        self.fetch_instruments_calls = 0
        self.close_calls = 0

    async def fetch_instruments(self) -> list[Instrument]:
        self.fetch_instruments_calls += 1
        return []

    async def watch_orders(self) -> AsyncIterator[ExchangeOrderAck]:
        await asyncio.Event().wait()
        yield  # type: ignore[misc]  # pragma: no cover — 从不真的执行到这里

    async def watch_my_trades(self) -> AsyncIterator[ExchangeFill]:
        await asyncio.Event().wait()
        yield  # type: ignore[misc]  # pragma: no cover

    async def close(self) -> None:
        self.close_calls += 1


class FakeHeartbeatRedis:
    """只实现 `live_health` 用到的三个命令的内存替身。`ex` 参数记下来但不
    真的过期——测试关心的是"有没有在刷新"和"停止后有没有清掉",不是 TTL
    本身走没走完(那是 Redis 的职责)。"""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.set_calls: list[tuple[str, int | None]] = []
        self.deleted: list[str] = []

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.store[key] = value
        self.set_calls.append((key, ex))

    async def exists(self, key: str) -> int:
        return 1 if key in self.store else 0

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)
        self.deleted.append(key)


class TestWebSocketHeartbeat:
    """实盘 Phase 5——订阅存活心跳。这是 `app/worker.py` 判断"要不要让实盘
    账户自动下单"的两条判据之一,见 `app/services/live_health.py`。"""

    async def test_writes_a_heartbeat_while_the_subscription_is_running(
        self, db_session: AsyncSession
    ) -> None:
        account = await _seed_live_account(db_session)
        adapter = FakeSubscriptionAdapter()
        redis = FakeHeartbeatRedis()
        stop = asyncio.Event()

        run_task = asyncio.create_task(
            run(
                stop,
                _session_factory_sharing(db_session),
                make_adapter=lambda a, c: adapter,  # type: ignore[arg-type,return-value]
                redis=redis,  # type: ignore[arg-type]
            )
        )
        try:
            key = WS_HEARTBEAT_KEY.format(account_id=account.id)
            for _ in range(200):
                if key in redis.store:
                    break
                await asyncio.sleep(0.01)
            assert key in redis.store, "订阅跑起来了却没有上报存活"
            assert redis.set_calls[0][1] == WS_HEARTBEAT_TTL_SECONDS  # 必须带 TTL,不能是永久键
        finally:
            stop.set()
            await asyncio.wait_for(run_task, timeout=5)

        # 进程退出时主动清掉,不留着让它再"健康"一个 TTL。
        assert key in redis.deleted

    async def test_no_heartbeat_when_the_subscription_never_gets_established(
        self, db_session: AsyncSession
    ) -> None:
        """账户建立监听失败(凭据解密失败等)时不能有心跳——否则
        `_live_connection_is_healthy` 会以为实时成交同步正常,放行自动
        下单,而这个账户其实一条订阅都没有。"""
        account = await _seed_live_account(db_session)
        redis = FakeHeartbeatRedis()
        stop = asyncio.Event()

        def failing_make_adapter(a: AccountRow, c: object) -> LiveExchangeAdapter:
            raise RuntimeError("凭据解密失败(fake)")

        run_task = asyncio.create_task(
            run(
                stop,
                _session_factory_sharing(db_session),
                make_adapter=failing_make_adapter,
                redis=redis,  # type: ignore[arg-type]
            )
        )
        try:
            await asyncio.sleep(0.3)
            assert WS_HEARTBEAT_KEY.format(account_id=account.id) not in redis.store
        finally:
            stop.set()
            await asyncio.wait_for(run_task, timeout=5)


class TestHealthCheck:
    """`docker-compose.yml` 里 `live-fill-listener` 服务健康检查的判据
    (实盘 Phase 5)。判的是"每个该被监听的账户都在上报存活",不是"进程
    还在"——后者在"进程活着但零订阅"这个真实发生过的失效模式下会一路报绿。
    """

    async def test_unhealthy_when_an_account_is_not_reporting(
        self, db_session: AsyncSession
    ) -> None:
        await _seed_live_account(db_session)
        healthy, detail = await health_check(
            _session_factory_sharing(db_session), FakeHeartbeatRedis()  # type: ignore[arg-type]
        )
        assert healthy is False
        assert "没有在上报订阅存活" in detail

    async def test_healthy_when_every_account_reports(self, db_session: AsyncSession) -> None:
        account = await _seed_live_account(db_session)
        redis = FakeHeartbeatRedis()
        await mark_ws_subscription_alive(redis, account.id)  # type: ignore[arg-type]

        healthy, _detail = await health_check(
            _session_factory_sharing(db_session), redis  # type: ignore[arg-type]
        )
        assert healthy is True

    async def test_healthy_when_there_are_no_live_accounts(
        self, db_session: AsyncSession
    ) -> None:
        """零个实盘账户时"零个订阅"是正确状态,不是故障——不能让一个还没
        接实盘的部署一直显示不健康。"""
        healthy, detail = await health_check(
            _session_factory_sharing(db_session), FakeHeartbeatRedis()  # type: ignore[arg-type]
        )
        assert healthy is True
        assert "无需监听" in detail


class TestSyncListeners:
    async def test_starts_a_listener_for_a_live_credentialed_account_and_closes_it_on_stop(
        self, db_session: AsyncSession
    ) -> None:
        account = await _seed_live_account(db_session)
        adapter = FakeSubscriptionAdapter()
        stop = asyncio.Event()

        run_task = asyncio.create_task(
            run(
                stop,
                _session_factory_sharing(db_session),
                make_adapter=lambda a, c: adapter,  # type: ignore[arg-type,return-value]
                redis=FakeHeartbeatRedis(),  # type: ignore[arg-type]
            )
        )
        try:
            for _ in range(200):
                if adapter.fetch_instruments_calls > 0:
                    break
                await asyncio.sleep(0.01)
            assert adapter.fetch_instruments_calls == 1
        finally:
            stop.set()
            await asyncio.wait_for(run_task, timeout=5)

        assert adapter.close_calls == 1
        assert account.id is not None  # 仅用于消费变量,避免 lint 误报未使用

    async def test_one_accounts_setup_failure_does_not_stop_the_others(
        self, db_session: AsyncSession
    ) -> None:
        """一个账户建立监听失败(凭据解密失败/网络错误/`fetch_instruments`
        炸了)不该让同一轮同步里其它账户全部陪葬——这是这次真实跑
        `live_fill_listener` 时发现的:原来 `make_adapter`/`fetch_instruments`
        完全没包 try/except,一个账户出问题就让整个 `_sync_listeners` 调用
        向上抛,顶层 `run()` 的 while 循环里没人接,直接干掉整个进程。"""
        broken = await _seed_live_account(db_session, name="broken-account")
        healthy = await _seed_live_account(db_session, name="healthy-account")
        healthy_adapter = FakeSubscriptionAdapter()
        supervised: dict[int, asyncio.Task[None]] = {}
        adapters: dict[int, LiveExchangeAdapter] = {}
        stop = asyncio.Event()

        def make_adapter(account: AccountRow, credentials: object) -> LiveExchangeAdapter:
            if account.id == broken.id:
                raise RuntimeError("凭据解密失败(fake)")
            return healthy_adapter  # type: ignore[return-value]

        await _sync_listeners(
            _session_factory_sharing(db_session), supervised, adapters, stop, make_adapter,
        )

        assert broken.id not in supervised
        assert healthy.id in supervised
        assert healthy_adapter.fetch_instruments_calls == 1

        supervised[healthy.id].cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await supervised[healthy.id]


class FakeOrderedShutdownAdapter:
    """记录订阅是否还在运行——`close()` 里断言这个标志已经是 False,
    用来把 Finding #9(取消任务后没等它真正退出就关适配器)的竞态变成一个
    会失败的断言,而不是只在 `close_calls` 这种粗粒度计数上看不出区别。

    关键在于 `close()` 本身没有任何 `await` 语句:调用方对它 `await` 时,
    事件循环不会有机会先去处理被取消任务的收尾——如果调用方在 `cancel()`
    之后没有真的 `await` 那个任务,`close()` 会抢在 `watch_orders()` 的
    `finally` 块执行之前跑完,`subscription_active` 那时候还是 `True`。
    """

    def __init__(self) -> None:
        self.fetch_instruments_calls = 0
        self.close_calls = 0
        self.subscription_active = False

    async def fetch_instruments(self) -> list[Instrument]:
        self.fetch_instruments_calls += 1
        return []

    async def watch_orders(self) -> AsyncIterator[ExchangeOrderAck]:
        self.subscription_active = True
        try:
            await asyncio.Event().wait()
            yield  # type: ignore[misc]  # pragma: no cover
        finally:
            self.subscription_active = False

    async def watch_my_trades(self) -> AsyncIterator[ExchangeFill]:
        await asyncio.Event().wait()
        yield  # type: ignore[misc]  # pragma: no cover

    async def close(self) -> None:
        assert not self.subscription_active, "适配器在订阅任务真正退出之前就被关闭了"
        self.close_calls += 1


class TestSyncListenersAccountRemoval:
    async def test_awaits_the_cancelled_task_before_closing_its_adapter(
        self, db_session: AsyncSession
    ) -> None:
        account = await _seed_live_account(db_session)
        adapter = FakeOrderedShutdownAdapter()
        supervised: dict[int, asyncio.Task[None]] = {}
        adapters: dict[int, object] = {}
        stop = asyncio.Event()
        factory = _session_factory_sharing(db_session)

        await _sync_listeners(
            factory, supervised, adapters, stop, lambda a, c: adapter  # type: ignore[arg-type,return-value]
        )
        assert account.id in supervised
        for _ in range(200):
            if adapter.subscription_active:
                break
            await asyncio.sleep(0.01)
        assert adapter.subscription_active is True

        await db_session.execute(
            sa_delete(ExchangeCredentialRow).where(ExchangeCredentialRow.account_id == account.id)
        )
        await db_session.commit()

        # 第二轮同步:账户不再出现在有凭据的实盘账户列表里——`_sync_listeners`
        # 必须先取消订阅任务、等它真正退出,才能关闭适配器,否则
        # `FakeOrderedShutdownAdapter.close()` 里的断言会失败。
        await _sync_listeners(
            factory, supervised, adapters, stop, lambda a, c: adapter  # type: ignore[arg-type,return-value]
        )

        assert account.id not in supervised
        assert adapter.close_calls == 1
