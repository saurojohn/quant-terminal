"""实盘账户的对账兜底扫描(`app/worker.py::_sweep_live_reconciliation`)。

背景:`app/live_fill_listener.py` 的 WebSocket 监听服务是实时同步本地状态的
主路径,但连接会断,断线期间的订单状态变化/成交会被漏掉。这个 cron 是
安全网:定期用 REST(`fetch_order_by_client_id`/`fetch_my_trades`)补一遍
"本地还没有定论的订单现在到底是什么状态"与"本地可能漏掉的成交"。

测试目标与 `test_live_fill_listener.py` 分工:那边测 WebSocket 推送路径的
落库逻辑;这里测 REST 对账路径——真实账户、真实 `Order`/`Fill` 行,只有
交易所适配器是假的。两条路径共用 `TradingRepository.set_order_exchange_ack`/
`record_live_fill`,这里只需要验证对账 cron 自己的编排逻辑(查谁、怎么用
查询结果、单账户失败会不会连累其它账户)。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import (
    ContractType,
    InstrumentStatus,
    MarginMode,
    MarginModel,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionMode,
    PositionSide,
    TimeInForce,
)
from app.domain.instruments import Instrument
from app.engine.orders import Order as DomainOrder
from app.exchanges.base import (
    ExchangeFill,
    ExchangeOrderAck,
    ExchangePosition,
    LiveExchangeAdapter,
)
from app.models.account import Account as AccountRow
from app.models.account import Order as OrderRow
from app.repositories.instrument import InstrumentRepository
from app.repositories.reconciliation import ReconciliationRepository
from app.repositories.trading import TradingRepository
from app.scripts.seed import seed_default_user
from app.worker import _sweep_live_reconciliation

T0 = datetime(2026, 1, 1, tzinfo=UTC)
SYMBOL = "BTC/USDT:USDT"
MAKER_FEE = Decimal("-0.0001")
TAKER_FEE = Decimal("0.00075")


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


class FakeReconciliationAdapter:
    """`fetch_open_orders`/`fetch_order_by_client_id`/`fetch_my_trades`/
    `close` 之外的方法这个 cron 不会调用——`_sweep_live_reconciliation` 已经
    在调用方那一层调过 `fetch_instruments()`,`_reconcile_account` 本身不
    需要更多方法。`open_orders_response` 默认空列表——大多数已有测试没有
    配置它,这样批量查询"查不到"会自然落入 `fetch_order_by_client_id` 的
    逐笔兜底路径,不必逐个改写既有用例。
    """

    def __init__(
        self,
        *,
        order_by_client_id: dict[str, ExchangeOrderAck | None] | None = None,
        trades_by_symbol: dict[str, list[ExchangeFill]] | None = None,
        open_orders_response: list[tuple[str, ExchangeOrderAck]] | None = None,
        positions_response: list[ExchangePosition] | None = None,
        raise_on_fetch_instruments: bool = False,
        raise_on_fetch_open_orders: bool = False,
    ) -> None:
        self._order_by_client_id = order_by_client_id or {}
        self._trades_by_symbol = trades_by_symbol or {}
        self._open_orders_response = open_orders_response or []
        self._positions_response = positions_response or []
        self.raise_on_fetch_instruments = raise_on_fetch_instruments
        self.raise_on_fetch_open_orders = raise_on_fetch_open_orders
        self.fetch_open_orders_calls = 0
        self.fetch_order_calls: list[tuple[str, str]] = []
        self.fetch_my_trades_calls: list[tuple[str, datetime | None]] = []
        self.closed = False

    async def fetch_instruments(self) -> list[Instrument]:
        if self.raise_on_fetch_instruments:
            raise RuntimeError("凭据失效(fake)")
        return []

    async def fetch_open_orders(self) -> list[tuple[str, ExchangeOrderAck]]:
        self.fetch_open_orders_calls += 1
        if self.raise_on_fetch_open_orders:
            raise RuntimeError("批量查询失败(fake)")
        return self._open_orders_response

    async def fetch_order_by_client_id(
        self, symbol: str, client_order_id: str
    ) -> ExchangeOrderAck | None:
        self.fetch_order_calls.append((symbol, client_order_id))
        return self._order_by_client_id.get(client_order_id)

    async def fetch_my_trades(
        self, symbol: str, since: datetime | None = None
    ) -> list[ExchangeFill]:
        self.fetch_my_trades_calls.append((symbol, since))
        return self._trades_by_symbol.get(symbol, [])

    async def fetch_positions(self) -> list[ExchangePosition]:
        return self._positions_response

    async def close(self) -> None:
        self.closed = True


def _make_adapter_factory(adapter: FakeReconciliationAdapter) -> object:
    def factory(account: AccountRow, credentials: object) -> LiveExchangeAdapter:
        return adapter  # type: ignore[return-value]

    return factory


class TestOrderStatusRefresh:
    async def test_fills_in_exchange_order_id_when_the_exchange_confirms_the_order(
        self, db_session: AsyncSession
    ) -> None:
        account = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        order_id = await _seed_order(
            db_session, account_id=account.id, instrument_id=instrument_id,
            status=OrderStatus.SUBMISSION_UNKNOWN, client_order_id="co-1",
        )
        adapter = FakeReconciliationAdapter(
            order_by_client_id={
                "co-1": ExchangeOrderAck(
                    exchange_order_id="ex-1", status=OrderStatus.FILLED,
                    filled_qty=Decimal(1), average_price=Decimal(50000), client_order_id="co-1",
                )
            }
        )

        stats = await _sweep_live_reconciliation(
            db_session, make_adapter=_make_adapter_factory(adapter)  # type: ignore[arg-type]
        )

        assert stats == {"orders_refreshed": 1, "fills_recorded": 0, "accounts_failed": 0}
        refreshed = await db_session.get(OrderRow, order_id)
        assert refreshed is not None
        assert refreshed.exchange_order_id == "ex-1"
        assert refreshed.status is OrderStatus.FILLED
        assert adapter.closed  # cron 自己负责 close,不留给调用方

    async def test_updates_status_when_exchange_order_id_already_known(
        self, db_session: AsyncSession
    ) -> None:
        account = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        order_id = await _seed_order(
            db_session, account_id=account.id, instrument_id=instrument_id,
            status=OrderStatus.NEW, client_order_id="co-1", exchange_order_id="ex-1",
        )
        adapter = FakeReconciliationAdapter(
            order_by_client_id={
                "co-1": ExchangeOrderAck(
                    exchange_order_id="ex-1", status=OrderStatus.CANCELED,
                    filled_qty=Decimal(0), average_price=None, client_order_id="co-1",
                )
            }
        )

        stats = await _sweep_live_reconciliation(
            db_session, make_adapter=_make_adapter_factory(adapter)  # type: ignore[arg-type]
        )

        assert stats["orders_refreshed"] == 1
        refreshed = await db_session.get(OrderRow, order_id)
        assert refreshed is not None
        assert refreshed.status is OrderStatus.CANCELED

    async def test_leaves_the_order_alone_when_the_exchange_has_no_answer_yet(
        self, db_session: AsyncSession
    ) -> None:
        account = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        order_id = await _seed_order(
            db_session, account_id=account.id, instrument_id=instrument_id,
            status=OrderStatus.SUBMISSION_UNKNOWN, client_order_id="co-1",
        )
        adapter = FakeReconciliationAdapter(order_by_client_id={})

        stats = await _sweep_live_reconciliation(
            db_session, make_adapter=_make_adapter_factory(adapter)  # type: ignore[arg-type]
        )

        assert stats["orders_refreshed"] == 0
        refreshed = await db_session.get(OrderRow, order_id)
        assert refreshed is not None
        assert refreshed.status is OrderStatus.SUBMISSION_UNKNOWN

    async def test_does_not_query_orders_already_in_a_terminal_state(
        self, db_session: AsyncSession
    ) -> None:
        """已经是终态的订单交易所不会再更新,不需要每轮都查——见
        `_reconcile_account` 文档字符串。"""
        account = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        await _seed_order(
            db_session, account_id=account.id, instrument_id=instrument_id,
            status=OrderStatus.FILLED, client_order_id="co-1", exchange_order_id="ex-1",
        )
        adapter = FakeReconciliationAdapter()

        await _sweep_live_reconciliation(
            db_session, make_adapter=_make_adapter_factory(adapter)  # type: ignore[arg-type]
        )

        assert adapter.fetch_order_calls == []

    async def test_uses_the_batch_open_orders_call_instead_of_a_per_order_query(
        self, db_session: AsyncSession
    ) -> None:
        """Finding #7(code review):`fetch_open_orders()` 是为这个 cron
        专门加的批量方法,原来却从没被调用过——本地"还没有定论"的订单还在
        交易所挂着是最常见的情况,一次批量调用就够,不该对每一笔都单独
        `fetch_order_by_client_id`。"""
        account = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        order_id = await _seed_order(
            db_session, account_id=account.id, instrument_id=instrument_id,
            status=OrderStatus.NEW, client_order_id="co-1", exchange_order_id="ex-1",
        )
        adapter = FakeReconciliationAdapter(
            open_orders_response=[
                (
                    SYMBOL,
                    ExchangeOrderAck(
                        exchange_order_id="ex-1", status=OrderStatus.PARTIALLY_FILLED,
                        filled_qty=Decimal("0.3"), average_price=Decimal(50000),
                        client_order_id="co-1",
                    ),
                )
            ]
        )

        stats = await _sweep_live_reconciliation(
            db_session, make_adapter=_make_adapter_factory(adapter)  # type: ignore[arg-type]
        )

        assert stats["orders_refreshed"] == 1
        assert adapter.fetch_open_orders_calls == 1
        assert adapter.fetch_order_calls == []  # 批量查询已经找到了,不需要逐笔兜底
        refreshed = await db_session.get(OrderRow, order_id)
        assert refreshed is not None
        assert refreshed.status is OrderStatus.PARTIALLY_FILLED

    async def test_falls_back_to_per_order_query_when_order_left_the_open_batch(
        self, db_session: AsyncSession
    ) -> None:
        """一笔订单不在批量的"未完结订单"列表里,不代表批量查询失败——
        它可能刚刚变成终态(成交/取消),这种情况必须逐笔确认,不能当作
        "还没查到"直接跳过。"""
        account = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        order_id = await _seed_order(
            db_session, account_id=account.id, instrument_id=instrument_id,
            status=OrderStatus.NEW, client_order_id="co-1", exchange_order_id="ex-1",
        )
        adapter = FakeReconciliationAdapter(
            open_orders_response=[],  # 批量查询正常返回,但这笔单已经不在里面了
            order_by_client_id={
                "co-1": ExchangeOrderAck(
                    exchange_order_id="ex-1", status=OrderStatus.FILLED,
                    filled_qty=Decimal(1), average_price=Decimal(50000), client_order_id="co-1",
                )
            },
        )

        stats = await _sweep_live_reconciliation(
            db_session, make_adapter=_make_adapter_factory(adapter)  # type: ignore[arg-type]
        )

        assert stats["orders_refreshed"] == 1
        assert adapter.fetch_open_orders_calls == 1
        assert adapter.fetch_order_calls == [(SYMBOL, "co-1")]
        refreshed = await db_session.get(OrderRow, order_id)
        assert refreshed is not None
        assert refreshed.status is OrderStatus.FILLED

    async def test_falls_back_to_per_order_query_when_the_batch_call_itself_fails(
        self, db_session: AsyncSession
    ) -> None:
        account = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        order_id = await _seed_order(
            db_session, account_id=account.id, instrument_id=instrument_id,
            status=OrderStatus.SUBMISSION_UNKNOWN, client_order_id="co-1",
        )
        adapter = FakeReconciliationAdapter(
            raise_on_fetch_open_orders=True,
            order_by_client_id={
                "co-1": ExchangeOrderAck(
                    exchange_order_id="ex-1", status=OrderStatus.FILLED,
                    filled_qty=Decimal(1), average_price=Decimal(50000), client_order_id="co-1",
                )
            },
        )

        stats = await _sweep_live_reconciliation(
            db_session, make_adapter=_make_adapter_factory(adapter)  # type: ignore[arg-type]
        )

        assert stats["orders_refreshed"] == 1
        assert adapter.fetch_order_calls == [(SYMBOL, "co-1")]
        refreshed = await db_session.get(OrderRow, order_id)
        assert refreshed is not None
        assert refreshed.status is OrderStatus.FILLED


class TestFillBackfill:
    async def test_records_a_fill_the_websocket_listener_missed(
        self, db_session: AsyncSession
    ) -> None:
        account = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        order_id = await _seed_order(
            db_session, account_id=account.id, instrument_id=instrument_id,
            status=OrderStatus.FILLED, client_order_id="co-1", exchange_order_id="ex-1",
        )
        adapter = FakeReconciliationAdapter(
            trades_by_symbol={
                SYMBOL: [
                    ExchangeFill(
                        exchange_fill_id="fill-1", exchange_order_id="ex-1", symbol=SYMBOL,
                        side=OrderSide.BUY, qty=Decimal(1), price=Decimal(50000),
                        fee=Decimal("2.25"), is_maker=False, ts=T0,
                    )
                ]
            }
        )

        stats = await _sweep_live_reconciliation(
            db_session, make_adapter=_make_adapter_factory(adapter)  # type: ignore[arg-type]
        )

        assert stats["fills_recorded"] == 1
        fills = await TradingRepository(db_session).list_fills(account.id)
        assert len(fills) == 1
        fill_row, order_row = fills[0]
        assert fill_row.exchange_fill_id == "fill-1"
        assert order_row.id == order_id
        assert fill_row.qty == Decimal(1)  # BUY → 正数
        assert fill_row.fee == Decimal("2.25")

    async def test_recovers_an_older_fill_the_cursor_would_have_skipped_past(
        self, db_session: AsyncSession
    ) -> None:
        """WS 漏了较早的一笔 A,却记下了同一合约更晚的一笔 B。游标若直接取 B
        的时间,A 之后每一轮都拉不到,本地成交流水永久缺一笔。"""

        class SinceRespectingAdapter(FakeReconciliationAdapter):
            async def fetch_my_trades(
                self, symbol: str, since: datetime | None = None
            ) -> list[ExchangeFill]:
                trades = await super().fetch_my_trades(symbol, since)
                return [t for t in trades if since is None or t.ts >= since]

        account = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        await _seed_order(
            db_session, account_id=account.id, instrument_id=instrument_id,
            status=OrderStatus.FILLED, client_order_id="co-1", exchange_order_id="ex-1",
        )
        missed = ExchangeFill(
            exchange_fill_id="fill-A", exchange_order_id="ex-1", symbol=SYMBOL,
            side=OrderSide.BUY, qty=Decimal(1), price=Decimal(50000),
            fee=Decimal(1), is_maker=False, ts=T0,
        )
        later = ExchangeFill(
            exchange_fill_id="fill-B", exchange_order_id="ex-1", symbol=SYMBOL,
            side=OrderSide.BUY, qty=Decimal(1), price=Decimal(50010),
            fee=Decimal(1), is_maker=False, ts=T0 + timedelta(minutes=5),
        )
        # 先只有 B 被记下(模拟 WS 只收到了 B)。
        first = SinceRespectingAdapter(trades_by_symbol={SYMBOL: [later]})
        await _sweep_live_reconciliation(
            db_session, make_adapter=_make_adapter_factory(first)  # type: ignore[arg-type]
        )
        # 之后交易所的成交历史里 A 与 B 都在。
        second = SinceRespectingAdapter(trades_by_symbol={SYMBOL: [missed, later]})
        stats = await _sweep_live_reconciliation(
            db_session, make_adapter=_make_adapter_factory(second)  # type: ignore[arg-type]
        )

        assert stats["fills_recorded"] == 1, "A 必须被补回来,B 已经有了不能重复"
        recorded = {f.exchange_fill_id for f, _ in await TradingRepository(db_session).list_fills(account.id)}
        assert recorded == {"fill-A", "fill-B"}

    async def test_does_not_duplicate_a_fill_already_recorded(self, db_session: AsyncSession) -> None:
        account = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        await _seed_order(
            db_session, account_id=account.id, instrument_id=instrument_id,
            status=OrderStatus.FILLED, client_order_id="co-1", exchange_order_id="ex-1",
        )
        fill = ExchangeFill(
            exchange_fill_id="fill-1", exchange_order_id="ex-1", symbol=SYMBOL,
            side=OrderSide.BUY, qty=Decimal(1), price=Decimal(50000),
            fee=Decimal("2.25"), is_maker=False, ts=T0,
        )
        adapter = FakeReconciliationAdapter(trades_by_symbol={SYMBOL: [fill]})

        first = await _sweep_live_reconciliation(
            db_session, make_adapter=_make_adapter_factory(adapter)  # type: ignore[arg-type]
        )
        second_adapter = FakeReconciliationAdapter(trades_by_symbol={SYMBOL: [fill]})
        second = await _sweep_live_reconciliation(
            db_session, make_adapter=_make_adapter_factory(second_adapter)  # type: ignore[arg-type]
        )

        assert first["fills_recorded"] == 1
        assert second["fills_recorded"] == 0
        fills = await TradingRepository(db_session).list_fills(account.id)
        assert len(fills) == 1  # 没有重复插入

    async def test_ignores_a_fill_with_no_matching_local_order(self, db_session: AsyncSession) -> None:
        account = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        await _seed_order(
            db_session, account_id=account.id, instrument_id=instrument_id,
            status=OrderStatus.FILLED, client_order_id="co-1", exchange_order_id="ex-1",
        )
        adapter = FakeReconciliationAdapter(
            trades_by_symbol={
                SYMBOL: [
                    ExchangeFill(
                        exchange_fill_id="fill-orphan", exchange_order_id="ex-unknown", symbol=SYMBOL,
                        side=OrderSide.BUY, qty=Decimal(1), price=Decimal(50000),
                        fee=Decimal("2.25"), is_maker=False, ts=T0,
                    )
                ]
            }
        )

        stats = await _sweep_live_reconciliation(
            db_session, make_adapter=_make_adapter_factory(adapter)  # type: ignore[arg-type]
        )

        assert stats["fills_recorded"] == 0
        assert await TradingRepository(db_session).list_fills(account.id) == []


class TestExchangeIdsScopedPerAccount:
    """`exchange_order_id`/`exchange_fill_id` 的唯一约束按账户限定范围
    (`0011_scope_live_ids_per_account.py`)——交易所只保证 id 在它自己的
    订单簿里唯一,不同账户(不同用户,或同一用户在不同交易所各开一个
    LIVE 账户)拿到同一个 id 字符串完全可能发生,不该被误判成重复。"""

    async def test_two_accounts_can_share_the_same_exchange_order_id(
        self, db_session: AsyncSession
    ) -> None:
        account_a = await _seed_live_account(db_session, name="account-a")
        account_b = await _seed_live_account(db_session, name="account-b")
        instrument_id = await _seed_instrument(db_session)

        # 两个账户各自的一笔订单,回填的是同一个交易所订单 id——在原来的
        # 全局唯一约束下,第二次 `set_order_exchange_ack` 会因为唯一键冲突
        # 而失败,即便这两笔订单毫不相干。
        order_a = await _seed_order(
            db_session, account_id=account_a.id, instrument_id=instrument_id,
            status=OrderStatus.NEW, client_order_id="co-a",
        )
        order_b = await _seed_order(
            db_session, account_id=account_b.id, instrument_id=instrument_id,
            status=OrderStatus.NEW, client_order_id="co-b",
        )
        repo = TradingRepository(db_session)
        await repo.set_order_exchange_ack(order_a, exchange_order_id="12345", status=OrderStatus.FILLED)
        await repo.set_order_exchange_ack(order_b, exchange_order_id="12345", status=OrderStatus.FILLED)
        await db_session.commit()

        row_a = await repo.find_order_by_exchange_id(account_a.id, "12345")
        row_b = await repo.find_order_by_exchange_id(account_b.id, "12345")
        assert row_a is not None and row_a.id == order_a
        assert row_b is not None and row_b.id == order_b

    async def test_two_accounts_can_share_the_same_exchange_fill_id(
        self, db_session: AsyncSession
    ) -> None:
        account_a = await _seed_live_account(db_session, name="account-a")
        account_b = await _seed_live_account(db_session, name="account-b")
        instrument_id = await _seed_instrument(db_session)
        order_a = await _seed_order(
            db_session, account_id=account_a.id, instrument_id=instrument_id,
            status=OrderStatus.FILLED, client_order_id="co-a", exchange_order_id="ex-a",
        )
        order_b = await _seed_order(
            db_session, account_id=account_b.id, instrument_id=instrument_id,
            status=OrderStatus.FILLED, client_order_id="co-b", exchange_order_id="ex-b",
        )
        repo = TradingRepository(db_session)
        fill = ExchangeFill(
            exchange_fill_id="fill-shared", exchange_order_id=None, symbol=SYMBOL,
            side=OrderSide.BUY, qty=Decimal(1), price=Decimal(50000),
            fee=Decimal("2.25"), is_maker=False, ts=T0,
        )

        inserted_a = await repo.record_live_fill(account_id=account_a.id, order_id=order_a, fill=fill)
        inserted_b = await repo.record_live_fill(account_id=account_b.id, order_id=order_b, fill=fill)
        await db_session.commit()

        assert inserted_a is True
        assert inserted_b is True
        assert len(await repo.list_fills(account_a.id)) == 1
        assert len(await repo.list_fills(account_b.id)) == 1


class TestAccountIsolation:
    async def test_one_accounts_failure_does_not_stop_the_others(self, db_session: AsyncSession) -> None:
        broken = await _seed_live_account(db_session, name="broken-account")
        healthy = await _seed_live_account(db_session, name="healthy-account")
        instrument_id = await _seed_instrument(db_session)
        order_id = await _seed_order(
            db_session, account_id=healthy.id, instrument_id=instrument_id,
            status=OrderStatus.SUBMISSION_UNKNOWN, client_order_id="co-healthy",
        )
        await _seed_order(
            db_session, account_id=broken.id, instrument_id=instrument_id,
            status=OrderStatus.SUBMISSION_UNKNOWN, client_order_id="co-broken",
        )

        healthy_adapter = FakeReconciliationAdapter(
            order_by_client_id={
                "co-healthy": ExchangeOrderAck(
                    exchange_order_id="ex-healthy", status=OrderStatus.NEW,
                    filled_qty=Decimal(0), average_price=None, client_order_id="co-healthy",
                )
            }
        )
        broken_adapter = FakeReconciliationAdapter(raise_on_fetch_instruments=True)

        def make_adapter(account: AccountRow, credentials: object) -> LiveExchangeAdapter:
            return (broken_adapter if account.id == broken.id else healthy_adapter)  # type: ignore[return-value]

        stats = await _sweep_live_reconciliation(db_session, make_adapter=make_adapter)

        assert stats["accounts_failed"] == 1
        assert stats["orders_refreshed"] == 1
        refreshed = await db_session.get(OrderRow, order_id)
        assert refreshed is not None
        assert refreshed.exchange_order_id == "ex-healthy"


class TestNoLiveAccounts:
    async def test_no_live_accounts_does_nothing(self, db_session: AsyncSession) -> None:
        stats = await _sweep_live_reconciliation(db_session)
        assert stats == {"orders_refreshed": 0, "fills_recorded": 0, "accounts_failed": 0}


class TestStuckSubmittingIsResolved:
    """进程在"落 SUBMITTING 行"与"调交易所"之间崩掉时,那行订单会永远停在
    `SUBMITTING`——对账 cron 每 30 秒重查一次、永远查不到,既让待对账集合
    只增不减,也让这个明确需要人知道的状态从来不会被推到人面前。
    """

    async def test_gives_up_on_an_old_submitting_order_the_exchange_never_saw(
        self, db_session: AsyncSession
    ) -> None:
        account = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        order_id = await _seed_order(
            db_session, account_id=account.id, instrument_id=instrument_id,
            status=OrderStatus.SUBMITTING, client_order_id="co-stuck",
        )
        adapter = FakeReconciliationAdapter(order_by_client_id={})  # 交易所:没见过

        # `created_at` 由 server_default 写的是"现在",要判定为超时必须让
        # 对账时刻远在其后。
        stats = await _sweep_live_reconciliation(
            db_session,
            make_adapter=_make_adapter_factory(adapter),  # type: ignore[arg-type]
            now=datetime.now(UTC) + timedelta(hours=1),
        )

        assert stats["orders_refreshed"] == 1
        row = await db_session.get(OrderRow, order_id)
        assert row is not None
        # REJECTED 而不是 SUBMISSION_UNKNOWN——交易所已经明确回答"我没收到",
        # 结果是确定的,不该塞给人去核实。
        assert row.status is OrderStatus.REJECTED

    async def test_leaves_a_freshly_submitting_order_alone(
        self, db_session: AsyncSession
    ) -> None:
        """年龄门槛必须存在:一笔刚提交、此刻正在飞行中的订单,交易所同样
        会回"没见过"——没有门槛就会把正常在途的单误杀成 REJECTED。"""
        account = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        order_id = await _seed_order(
            db_session, account_id=account.id, instrument_id=instrument_id,
            status=OrderStatus.SUBMITTING, client_order_id="co-inflight",
        )
        adapter = FakeReconciliationAdapter(order_by_client_id={})

        await _sweep_live_reconciliation(
            db_session,
            make_adapter=_make_adapter_factory(adapter),  # type: ignore[arg-type]
            now=datetime.now(UTC),  # 刚刚建的单
        )

        row = await db_session.get(OrderRow, order_id)
        assert row is not None
        assert row.status is OrderStatus.SUBMITTING

    async def test_does_not_touch_other_unresolved_statuses(
        self, db_session: AsyncSession
    ) -> None:
        """`SUBMISSION_UNKNOWN` 的语义就是"提交结果不确定、需要人工核实"——
        交易所查不到不能把它降级成 REJECTED,那正是它要保留的不确定性。"""
        account = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        order_id = await _seed_order(
            db_session, account_id=account.id, instrument_id=instrument_id,
            status=OrderStatus.SUBMISSION_UNKNOWN, client_order_id="co-unknown",
        )
        adapter = FakeReconciliationAdapter(order_by_client_id={})

        await _sweep_live_reconciliation(
            db_session,
            make_adapter=_make_adapter_factory(adapter),  # type: ignore[arg-type]
            now=datetime.now(UTC) + timedelta(hours=1),
        )

        row = await db_session.get(OrderRow, order_id)
        assert row is not None
        assert row.status is OrderStatus.SUBMISSION_UNKNOWN


class TestPositionDriftDetection:
    """本地成交流水累加出来的持仓 vs 交易所真实持仓。抓的是**审计完整性**
    ——交易所侧强平/ADL/手工交易都不产生本地 `Fill` 行,流水会出现永久缺口。
    不影响下单决策(实盘持仓每次都实时查交易所)。
    """

    async def test_warns_when_the_exchange_position_does_not_match_local_fills(
        self, db_session: AsyncSession, caplog: object
    ) -> None:
        import logging

        account = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        order_id = await _seed_order(
            db_session, account_id=account.id, instrument_id=instrument_id,
            status=OrderStatus.FILLED, client_order_id="co-1", exchange_order_id="ex-1",
        )
        # 本地记录:买入 1 个
        await TradingRepository(db_session).record_live_fill(
            account_id=account.id, order_id=order_id,
            fill=ExchangeFill(
                exchange_fill_id="f-1", exchange_order_id="ex-1", symbol=SYMBOL,
                side=OrderSide.BUY, qty=Decimal(1), price=Decimal(50000),
                fee=Decimal(0), is_maker=False, ts=T0,
            ),
        )
        await db_session.commit()
        # 交易所:只剩 0.4 个(比如被部分强平了,而这笔强平没有任何本地记录)
        adapter = FakeReconciliationAdapter(
            positions_response=[
                ExchangePosition(
                    symbol=SYMBOL, side=PositionSide.LONG, qty=Decimal("0.4"),
                    entry_price=Decimal(50000), leverage=1, unrealized_pnl=Decimal(0),
                    mark_price=Decimal(50000), liquidation_price=None,
                )
            ]
        )

        with caplog.at_level(logging.WARNING):  # type: ignore[attr-defined]
            await _sweep_live_reconciliation(
                db_session, make_adapter=_make_adapter_factory(adapter)  # type: ignore[arg-type]
            )

        messages = " ".join(r.getMessage() for r in caplog.records)  # type: ignore[attr-defined]
        assert "持仓与交易所不一致" in messages
        assert SYMBOL in messages

    async def test_silent_when_local_and_exchange_agree(
        self, db_session: AsyncSession, caplog: object
    ) -> None:
        import logging

        account = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        order_id = await _seed_order(
            db_session, account_id=account.id, instrument_id=instrument_id,
            status=OrderStatus.FILLED, client_order_id="co-1", exchange_order_id="ex-1",
        )
        await TradingRepository(db_session).record_live_fill(
            account_id=account.id, order_id=order_id,
            fill=ExchangeFill(
                exchange_fill_id="f-1", exchange_order_id="ex-1", symbol=SYMBOL,
                side=OrderSide.BUY, qty=Decimal(1), price=Decimal(50000),
                fee=Decimal(0), is_maker=False, ts=T0,
            ),
        )
        await db_session.commit()
        adapter = FakeReconciliationAdapter(
            positions_response=[
                ExchangePosition(
                    symbol=SYMBOL, side=PositionSide.LONG, qty=Decimal(1),
                    entry_price=Decimal(50000), leverage=1, unrealized_pnl=Decimal(0),
                    mark_price=Decimal(50000), liquidation_price=None,
                )
            ]
        )

        with caplog.at_level(logging.WARNING):  # type: ignore[attr-defined]
            await _sweep_live_reconciliation(
                db_session, make_adapter=_make_adapter_factory(adapter)  # type: ignore[arg-type]
            )

        messages = " ".join(r.getMessage() for r in caplog.records)  # type: ignore[attr-defined]
        assert "持仓与交易所不一致" not in messages


class TestPositionDriftLedger:
    """差异进台账之后的行为:第一次报、之后闭嘴、核销后差额一变再报。

    **这才是这套检查能不能用的关键。** 对账 cron 每 30 秒跑一轮,而一个真实
    的差异永远不会自己消失——本地流水里那笔成交本来就不存在,补不回来。原先
    每轮都发一次通知,同一条告警一天 2880 次,告警于是变成背景噪音,真正新
    出现的差异反而淹没在里面。
    """

    async def _drifting(self, db_session: AsyncSession, *, remote_qty: str):
        account = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        order_id = await _seed_order(
            db_session, account_id=account.id, instrument_id=instrument_id,
            status=OrderStatus.FILLED, client_order_id="co-1", exchange_order_id="ex-1",
        )
        await TradingRepository(db_session).record_live_fill(
            account_id=account.id, order_id=order_id,
            fill=ExchangeFill(
                exchange_fill_id="f-1", exchange_order_id="ex-1", symbol=SYMBOL,
                side=OrderSide.BUY, qty=Decimal(1), price=Decimal(50000),
                fee=Decimal(0), is_maker=False, ts=T0,
            ),
        )
        await db_session.commit()
        return account, instrument_id, _adapter_holding(remote_qty)

    async def test_the_first_round_records_a_break(self, db_session: AsyncSession) -> None:
        account, instrument_id, adapter = await self._drifting(db_session, remote_qty="0.4")

        await _sweep_live_reconciliation(
            db_session, make_adapter=_make_adapter_factory(adapter)  # type: ignore[arg-type]
        )
        await db_session.commit()

        repo = ReconciliationRepository(db_session)
        assert await repo.count_open(account.id) == 1
        row = await repo.latest_for(account.id, instrument_id, "position_drift")
        assert row is not None
        assert row.local_qty == Decimal(1)
        assert row.remote_qty == Decimal("0.4")

    async def test_the_second_round_does_not_notify_again(
        self, db_session: AsyncSession, monkeypatch
    ) -> None:
        """这条是整个台账存在的理由。"""
        account, _, adapter = await self._drifting(db_session, remote_qty="0.4")
        sent: list[str] = []

        async def _capture(level, title, body):  # type: ignore[no-untyped-def]
            sent.append(title)

        monkeypatch.setattr("app.worker.notify", _capture)

        for _ in range(3):
            await _sweep_live_reconciliation(
                db_session, make_adapter=_make_adapter_factory(adapter)  # type: ignore[arg-type]
            )
            await db_session.commit()

        assert len(sent) == 1, f"同一条差异通知了 {len(sent)} 次"
        assert await ReconciliationRepository(db_session).count_open(account.id) == 1

    async def test_repeated_rounds_do_not_reset_first_seen_at(
        self, db_session: AsyncSession
    ) -> None:
        """"从什么时候开始对不上"直接圈定了要去交易所翻哪一段流水。"""
        account, instrument_id, adapter = await self._drifting(db_session, remote_qty="0.4")
        repo = ReconciliationRepository(db_session)

        await _sweep_live_reconciliation(
            db_session, make_adapter=_make_adapter_factory(adapter)  # type: ignore[arg-type]
        )
        await db_session.commit()
        first_row = await repo.latest_for(account.id, instrument_id, "position_drift")
        assert first_row is not None
        original = first_row.first_seen_at

        await _sweep_live_reconciliation(
            db_session, make_adapter=_make_adapter_factory(adapter)  # type: ignore[arg-type]
        )
        await db_session.commit()
        again = await repo.latest_for(account.id, instrument_id, "position_drift")
        assert again is not None
        assert again.id == first_row.id
        assert again.first_seen_at == original

    async def test_an_acknowledged_break_stays_quiet(
        self, db_session: AsyncSession, monkeypatch
    ) -> None:
        account, instrument_id, adapter = await self._drifting(db_session, remote_qty="0.4")
        repo = ReconciliationRepository(db_session)
        sent: list[str] = []

        async def _capture(level, title, body):  # type: ignore[no-untyped-def]
            sent.append(title)

        monkeypatch.setattr("app.worker.notify", _capture)

        await _sweep_live_reconciliation(
            db_session, make_adapter=_make_adapter_factory(adapter)  # type: ignore[arg-type]
        )
        await db_session.commit()
        row = await repo.latest_for(account.id, instrument_id, "position_drift")
        assert row is not None
        await repo.resolve(
            row.id, ts=T0, resolution="acknowledged", note="手工平的仓",
            acknowledged_delta=row.remote_qty - row.local_qty,
        )
        await db_session.commit()
        sent.clear()

        await _sweep_live_reconciliation(
            db_session, make_adapter=_make_adapter_factory(adapter)  # type: ignore[arg-type]
        )
        await db_session.commit()

        assert sent == []
        assert await repo.count_open(account.id) == 0

    async def test_a_changed_delta_reopens_after_acknowledgement(
        self, db_session: AsyncSession, monkeypatch
    ) -> None:
        """核销覆盖的是当时那个数额。在已知缺口之上又发生了新的事,必须
        重新报——否则一次核销等于永久静音这个合约。"""
        account, instrument_id, adapter = await self._drifting(db_session, remote_qty="0.4")
        repo = ReconciliationRepository(db_session)
        sent: list[str] = []

        async def _capture(level, title, body):  # type: ignore[no-untyped-def]
            sent.append(title)

        monkeypatch.setattr("app.worker.notify", _capture)

        await _sweep_live_reconciliation(
            db_session, make_adapter=_make_adapter_factory(adapter)  # type: ignore[arg-type]
        )
        await db_session.commit()
        row = await repo.latest_for(account.id, instrument_id, "position_drift")
        assert row is not None
        await repo.resolve(
            row.id, ts=T0, resolution="acknowledged", note="手工平的仓",
            acknowledged_delta=row.remote_qty - row.local_qty,
        )
        await db_session.commit()
        sent.clear()

        # 缺口又变大了——这是一件新的事。
        await _sweep_live_reconciliation(
            db_session,
            make_adapter=_make_adapter_factory(_adapter_holding("0.1")),  # type: ignore[arg-type]
        )
        await db_session.commit()

        assert len(sent) == 1
        assert "已变化" in sent[0]
        assert await repo.count_open(account.id) == 1

    async def test_a_vanished_difference_is_closed_without_waking_anyone(
        self, db_session: AsyncSession, monkeypatch
    ) -> None:
        """差异自己没了是好事,不值得半夜发通知;台账上留记录就够了。
        **不删记录**——历史上那段缺口真实存在过。"""
        account, instrument_id, adapter = await self._drifting(db_session, remote_qty="0.4")
        repo = ReconciliationRepository(db_session)
        sent: list[str] = []

        async def _capture(level, title, body):  # type: ignore[no-untyped-def]
            sent.append(title)

        monkeypatch.setattr("app.worker.notify", _capture)

        await _sweep_live_reconciliation(
            db_session, make_adapter=_make_adapter_factory(adapter)  # type: ignore[arg-type]
        )
        await db_session.commit()
        sent.clear()

        # 两边重新对上了。
        await _sweep_live_reconciliation(
            db_session,
            make_adapter=_make_adapter_factory(_adapter_holding("1")),  # type: ignore[arg-type]
        )
        await db_session.commit()

        assert sent == []
        assert await repo.count_open(account.id) == 0
        row = await repo.latest_for(account.id, instrument_id, "position_drift")
        assert row is not None, "差异消失不该把记录删掉"
        assert row.resolution == "disappeared"


def _adapter_holding(qty: str) -> "FakeReconciliationAdapter":
    return FakeReconciliationAdapter(
        positions_response=[
            ExchangePosition(
                symbol=SYMBOL, side=PositionSide.LONG, qty=Decimal(qty),
                entry_price=Decimal(50000), leverage=1, unrealized_pnl=Decimal(0),
                mark_price=Decimal(50000), liquidation_price=None,
            )
        ]
    )


class TestOneBrokenAccountDoesNotStopTheSweep:
    """一个账户的适配器构造失败,不能把整轮对账掀掉。

    **构造适配器要解密凭据,而解密会失败:** 密钥是占位符、密文是用另一把
    密钥加的、凭据行损坏,都会抛。原先 `make_adapter(...)` 写在每账户的
    `try` **外面**,这个异常直接冲出整个循环——排在它后面的实盘账户这一轮
    全都不会被对账,而单个账户失败本来是设计好要"跳过、下一轮再试"的。

    实测形态:一个占位的 `CREDENTIAL_ENCRYPTION_KEY` 就让这个 cron 每 30 秒
    抛一次未捕获异常,对账对所有账户整体停摆——而它正是实盘自动调仓判定
    "连接健康"所依赖的两条判据之一。
    """

    async def test_a_later_account_is_still_reconciled(self, db_session: AsyncSession) -> None:
        broken = await _seed_live_account(db_session, name="broken-credentials")
        healthy = await _seed_live_account(db_session, name="healthy")
        instrument_id = await _seed_instrument(db_session)
        order_id = await _seed_order(
            db_session, account_id=healthy.id, instrument_id=instrument_id,
            status=OrderStatus.NEW, client_order_id="co-1",
        )
        adapter = FakeReconciliationAdapter(
            order_by_client_id={
                "co-1": ExchangeOrderAck(
                    exchange_order_id="ex-1", status=OrderStatus.FILLED,
                    filled_qty=Decimal(1), average_price=Decimal(50000), client_order_id="co-1",
                )
            }
        )

        def factory(account: AccountRow, credentials: object) -> LiveExchangeAdapter:
            if account.id == broken.id:
                raise ValueError("CREDENTIAL_ENCRYPTION_KEY 不能是仓库里公开的占位符")
            return adapter  # type: ignore[return-value]

        stats = await _sweep_live_reconciliation(
            db_session, make_adapter=factory  # type: ignore[arg-type]
        )

        assert stats["accounts_failed"] == 1, "坏账户该被记为失败"
        assert stats["orders_refreshed"] == 1, (
            "后面那个健康账户的订单必须照常对账;为 0 说明异常掀掉了整个循环"
        )
        refreshed = await db_session.get(OrderRow, order_id)
        assert refreshed is not None
        assert refreshed.exchange_order_id == "ex-1"


class TestRepeatedFailuresAreNotLoggedEveryRound:
    """同一个账户反复以**同一种方式**失败时,只打第一次的完整堆栈。

    **这个 cron 每 30 秒跑一轮,而"凭据解不开"这类配置错误在配置改掉之前
    永远不会成功。** 每轮每账户一份 traceback,实测 5 分钟刷出 280 条,
    把日志淹到无法用于排查 —— 查另一个 bug 时就是因为这个噪声找不到关键
    那一行,只能绕道去查数据库。

    **但压的只能是重复的日志,不能是可见性:**
    `accounts_failed` 与指标一直如实计数,被压掉的那些由每轮末尾一行汇总
    报出来。这个 cron 是实盘自动调仓判定"连接健康"所依赖的两条判据之一,
    让它无声地失败比日志吵闹危险得多。
    """

    async def test_the_same_failure_twice_logs_the_traceback_once(
        self, db_session: AsyncSession, caplog: Any
    ) -> None:
        import logging

        from app.worker import _reconciliation_failure_signatures

        account = await _seed_live_account(db_session, name="always-broken")
        _reconciliation_failure_signatures.pop(account.id, None)

        def factory(row: AccountRow, credentials: object) -> LiveExchangeAdapter:
            raise ValueError("CREDENTIAL_ENCRYPTION_KEY 是占位符")

        def count_tracebacks() -> int:
            return sum(
                1 for r in caplog.records
                if r.levelno >= logging.ERROR and r.exc_info is not None
            )

        with caplog.at_level(logging.DEBUG):
            first = await _sweep_live_reconciliation(
                db_session, make_adapter=factory  # type: ignore[arg-type]
            )
            after_first = count_tracebacks()
            second = await _sweep_live_reconciliation(
                db_session, make_adapter=factory  # type: ignore[arg-type]
            )
            after_second = count_tracebacks()

        assert first["accounts_failed"] == 1
        assert second["accounts_failed"] == 1, (
            "失败计数必须每轮如实上报 —— 压的是日志,不是可见性"
        )
        assert after_first == 1, "第一次失败要打完整堆栈"
        assert after_second == 1, (
            "第二轮同样的失败不该再打一份堆栈;"
            f"实际打了 {after_second} 份"
        )

    async def test_a_different_failure_is_logged_again(
        self, db_session: AsyncSession, caplog: Any
    ) -> None:
        """**失败方式变了必须重新打印。**

        "凭据解不开"变成"连接超时"是两回事,压掉后者会让一个真正的新故障
        藏在旧故障的影子里 —— 那正是这次降噪最容易引入的副作用。
        """
        import logging

        from app.worker import _reconciliation_failure_signatures

        account = await _seed_live_account(db_session, name="changing-failure")
        _reconciliation_failure_signatures.pop(account.id, None)
        errors = [ValueError("凭据解不开"), RuntimeError("连接超时")]

        def factory(row: AccountRow, credentials: object) -> LiveExchangeAdapter:
            raise errors.pop(0)

        with caplog.at_level(logging.DEBUG):
            await _sweep_live_reconciliation(db_session, make_adapter=factory)  # type: ignore[arg-type]
            await _sweep_live_reconciliation(db_session, make_adapter=factory)  # type: ignore[arg-type]

        tracebacks = sum(
            1 for r in caplog.records
            if r.levelno >= logging.ERROR and r.exc_info is not None
        )
        assert tracebacks == 2, (
            f"失败方式变了要重新打完整堆栈,实际只打了 {tracebacks} 份"
        )
