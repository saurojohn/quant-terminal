"""实盘 Phase 2 —— `LiveTradingEngine` 的幂等下单状态机。

**不打真实交易所**:这里测的是编排逻辑本身(状态机的几条分支、本地
`Order` 行的状态流转)——适配器的下单行为、真实网络请求/张数换算已经在
`test_order_placement_adapter.py`/`test_authenticated_adapter.py` 覆盖过。
`FakeLiveAdapter` 是 `LiveExchangeAdapter` 协议的替身,`LiveTradingEngine`
直接用 `__init__` 构造注入(不走 `create()`),`Order` 表的读写走真实
Postgres(`db_session`),只有"调交易所"这一步是假的。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import ccxt
import pytest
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
from app.exchanges.base import ExchangeBalance, ExchangeOrderAck, ExchangePosition
from app.models.account import Order as OrderRow
from app.repositories.instrument import InstrumentRepository
from app.repositories.trading import TradingRepository
from app.scripts.seed import seed_default_user
from app.services.live_engine import (
    LiveAccountMisconfiguredError,
    LiveExchangeUnavailableError,
    LiveTradingEngine,
)
from tests.conftest import seed_last_trade

T0 = datetime(2026, 1, 1, tzinfo=UTC)
SYMBOL = "BTC/USDT:USDT"
MAKER_FEE = Decimal("-0.0001")
TAKER_FEE = Decimal("0.00075")


async def _seed_instrument(session: AsyncSession, symbol: str = SYMBOL) -> int:
    instrument = Instrument(
        id=0, exchange="gateio", symbol=symbol, raw_symbol="BTC_USDT",
        contract_type=ContractType.LINEAR_PERP, base="BTC", quote="USDT", settle="USDT",
        tick_size=Decimal("0.1"), qty_step=Decimal("0.0001"), min_qty=Decimal("0.0001"),
        min_notional=Decimal(0), contract_size=Decimal("0.0001"), max_leverage=100,
        margin_model=MarginModel.RISK_LIMIT, margin_tiers=[],
        funding_interval_hours=8, status=InstrumentStatus.TRADING,
        listed_at=T0 - timedelta(days=365), delisted_at=None,
    )
    ids = await InstrumentRepository(session).upsert_many([instrument])
    return ids[symbol]


async def _seed_live_account(session: AsyncSession) -> int:
    user = await seed_default_user(session)
    account = await TradingRepository(session).create_live_account(
        user_id=user.id, name="gateio-live", exchange="gateio",
        settle_currency="USDT", margin_mode=MarginMode.CROSS,
        position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
    )
    await session.commit()
    return account.id


class FakeLiveAdapter:
    """`LiveExchangeAdapter` 的替身——只实现 `LiveTradingEngine` 真正调用
    到的方法。`place_order_responses` 是一个按调用顺序消费的队列,支持
    模拟"第一次超时、重试成功"这类多步场景。
    """

    def __init__(self) -> None:
        self.place_order_calls: list[dict[str, object]] = []
        self.cancel_order_calls: list[tuple[str, str]] = []
        self.fetch_order_by_client_id_calls: list[tuple[str, str]] = []
        self.place_order_responses: list[ExchangeOrderAck | Exception] = []
        self.fetch_order_by_client_id_response: ExchangeOrderAck | None | Exception = None
        self._balance = ExchangeBalance(currency="USDT", total=Decimal(0), free=Decimal(0), used=Decimal(0))
        self._positions: list[ExchangePosition] = []
        self.fetch_balance_error: Exception | None = None
        self.fetch_positions_error: Exception | None = None
        self.cancel_order_error: Exception | None = None
        self.close_calls = 0

    async def fetch_instruments(self) -> list[Instrument]:
        return []

    def round_qty(self, symbol: str, qty: Decimal) -> Decimal:
        return qty

    def round_price(self, symbol: str, price: Decimal) -> Decimal:
        return price

    async def place_order(
        self,
        symbol: str,
        side: OrderSide,
        order_type: OrderType,
        qty: Decimal,
        *,
        price: Decimal | None = None,
        stop_price: Decimal | None = None,
        reduce_only: bool = False,
        client_order_id: str,
        time_in_force: TimeInForce = TimeInForce.GTC,
    ) -> ExchangeOrderAck:
        self.place_order_calls.append(
            {"symbol": symbol, "side": side, "order_type": order_type, "qty": qty, "price": price,
             "reduce_only": reduce_only, "client_order_id": client_order_id,
             "time_in_force": time_in_force, "stop_price": stop_price}
        )
        response = self.place_order_responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def cancel_order(self, symbol: str, exchange_order_id: str) -> None:
        self.cancel_order_calls.append((symbol, exchange_order_id))
        if self.cancel_order_error is not None:
            raise self.cancel_order_error

    async def fetch_order_by_client_id(self, symbol: str, client_order_id: str) -> ExchangeOrderAck | None:
        self.fetch_order_by_client_id_calls.append((symbol, client_order_id))
        response = self.fetch_order_by_client_id_response
        if isinstance(response, Exception):
            raise response
        return response

    async def fetch_balance(self) -> ExchangeBalance:
        if self.fetch_balance_error is not None:
            raise self.fetch_balance_error
        return self._balance

    async def fetch_positions(self) -> list[ExchangePosition]:
        if self.fetch_positions_error is not None:
            raise self.fetch_positions_error
        return self._positions

    async def set_leverage(self, symbol: str, leverage: int) -> None:
        pass

    async def close(self) -> None:
        self.close_calls += 1


async def _make_engine(
    session: AsyncSession, account_id: int, adapter: FakeLiveAdapter, *, redis: Any = None
) -> LiveTradingEngine:
    account_row = await TradingRepository(session).get_account_row(account_id)
    assert account_row is not None
    return LiveTradingEngine(
        account_row=account_row,
        adapter=adapter,  # type: ignore[arg-type]
        instrument_repo=InstrumentRepository(session),
        trading_repo=TradingRepository(session),
        redis=redis,
    )


def _ack(
    *, exchange_order_id: str = "ex-1", status: OrderStatus = OrderStatus.FILLED,
    filled_qty: Decimal = Decimal(1), average_price: Decimal | None = Decimal(60000),
) -> ExchangeOrderAck:
    return ExchangeOrderAck(
        exchange_order_id=exchange_order_id, status=status, filled_qty=filled_qty, average_price=average_price
    )


class TestCreate:
    async def test_rejects_a_paper_account(self, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        paper = await TradingRepository(db_session).create_account(
            user_id=user.id, name="paper", settle_currency="USDT", wallet_balance=Decimal(1000),
            margin_mode=MarginMode.CROSS, position_mode=PositionMode.ONE_WAY,
            maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
        )
        await db_session.commit()

        with pytest.raises(LiveAccountMisconfiguredError):
            await LiveTradingEngine.create(
                paper.id, InstrumentRepository(db_session), TradingRepository(db_session)
            )

    async def test_rejects_a_live_account_with_no_credentials_stored(self, db_session: AsyncSession) -> None:
        user = await seed_default_user(db_session)
        live = await TradingRepository(db_session).create_live_account(
            user_id=user.id, name="gateio-live", exchange="gateio", settle_currency="USDT",
            margin_mode=MarginMode.CROSS, position_mode=PositionMode.ONE_WAY,
            maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
        )
        await db_session.commit()

        with pytest.raises(LiveAccountMisconfiguredError):
            await LiveTradingEngine.create(
                live.id, InstrumentRepository(db_session), TradingRepository(db_session)
            )

    async def test_unknown_account_raises_value_error(self, db_session: AsyncSession) -> None:
        with pytest.raises(ValueError, match="不存在"):
            await LiveTradingEngine.create(
                999_999, InstrumentRepository(db_session), TradingRepository(db_session)
            )


class TestPlaceOrderHappyPath:
    async def test_immediate_success_records_the_order_as_filled(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter.place_order_responses = [_ack()]
        engine = await _make_engine(db_session, account_id, adapter)

        result = await engine.place_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal(1), ts=T0,
        )

        assert result.accepted is True
        assert result.fill is not None
        assert result.fill.filled_qty == Decimal(1)  # BUY -> 正号
        assert len(adapter.place_order_calls) == 1

        orders = await TradingRepository(db_session).list_orders(account_id)
        assert len(orders) == 1
        assert orders[0].status is OrderStatus.FILLED
        assert orders[0].exchange_order_id == "ex-1"

    async def test_an_order_for_another_exchange_is_rejected_before_any_network_call(
        self, db_session: AsyncSession
    ) -> None:
        """适配器绑死在账户自己的交易所上。调用方传了别家的 `exchange`,订单
        会照样发往本账户的交易所,本地订单行却挂在别家的合约行上。"""
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter.place_order_responses = [_ack()]
        engine = await _make_engine(db_session, account_id, adapter)

        result = await engine.place_order(
            exchange="binance", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal(1), ts=T0,
        )

        assert result.accepted is False
        assert result.rejection is not None and result.rejection.code == "exchange_mismatch"
        assert adapter.place_order_calls == []
        assert await TradingRepository(db_session).list_orders(account_id) == []

    async def test_sell_side_fill_is_signed_negative(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter.place_order_responses = [_ack()]
        engine = await _make_engine(db_session, account_id, adapter)

        result = await engine.place_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.SELL, order_type=OrderType.MARKET,
            qty=Decimal(1), ts=T0,
        )

        assert result.fill is not None
        assert result.fill.filled_qty == Decimal(-1)

    async def test_unfilled_limit_order_is_recorded_as_new(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter.place_order_responses = [
            _ack(status=OrderStatus.NEW, filled_qty=Decimal(0), average_price=None)
        ]
        engine = await _make_engine(db_session, account_id, adapter)

        result = await engine.place_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.LIMIT,
            qty=Decimal(1), price=Decimal(50000), ts=T0,
        )

        assert result.accepted is True
        assert result.fill is None
        orders = await TradingRepository(db_session).list_orders(account_id)
        assert orders[0].status is OrderStatus.NEW

    async def test_partial_fill_is_upgraded_from_new(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter.place_order_responses = [
            _ack(status=OrderStatus.NEW, filled_qty=Decimal("0.3"), average_price=Decimal(60000))
        ]
        engine = await _make_engine(db_session, account_id, adapter)

        result = await engine.place_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.LIMIT,
            qty=Decimal(1), price=Decimal(60000), ts=T0,
        )

        assert result.fill is not None
        orders = await TradingRepository(db_session).list_orders(account_id)
        assert orders[0].status is OrderStatus.PARTIALLY_FILLED

    async def test_market_order_reported_closed_but_only_partially_filled_is_not_recorded_as_filled(
        self, db_session: AsyncSession
    ) -> None:
        """ccxt 的 "closed" 统一状态只表示"这张单不会再变化了",不代表真的
        全部成交——`_from_ccxt_order_status` 把 "closed" 一律映射成
        `OrderStatus.FILLED`,市价单撞上流动性不足只成交一部分就可能是这个
        状态。原来只在 `status is NEW` 时才检查 `filled_qty` 是否小于下单
        量,漏掉了这个场景,会把"只成交一半"误记成"全部成交"。"""
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter.place_order_responses = [
            _ack(status=OrderStatus.FILLED, filled_qty=Decimal("0.4"), average_price=Decimal(60000))
        ]
        engine = await _make_engine(db_session, account_id, adapter)

        result = await engine.place_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal(1), ts=T0,
        )

        assert result.fill is not None
        orders = await TradingRepository(db_session).list_orders(account_id)
        assert orders[0].status is OrderStatus.PARTIALLY_FILLED

    async def test_time_in_force_is_forwarded_to_the_adapter(self, db_session: AsyncSession) -> None:
        """Finding #4(code review):`time_in_force` 曾经落进本地 `Order`
        行但从没传给 `adapter.place_order`——IOC/FOK 单在交易所侧被当成
        默认的 GTC 处理,行为与用户请求的完全不同。"""
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter.place_order_responses = [
            _ack(status=OrderStatus.NEW, filled_qty=Decimal(0), average_price=None)
        ]
        engine = await _make_engine(db_session, account_id, adapter)

        await engine.place_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.LIMIT,
            qty=Decimal(1), price=Decimal(50000), time_in_force=TimeInForce.IOC, ts=T0,
        )

        assert adapter.place_order_calls[0]["time_in_force"] is TimeInForce.IOC

    async def test_unknown_symbol_is_rejected_before_any_network_call(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        adapter = FakeLiveAdapter()
        engine = await _make_engine(db_session, account_id, adapter)

        result = await engine.place_order(
            exchange="gateio", symbol="NOPE/USDT:USDT", side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal(1), ts=T0,
        )

        assert result.accepted is False
        assert adapter.place_order_calls == []


class TestPlaceOrderBusinessRejection:
    async def test_invalid_order_is_rejected_without_any_retry(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter.place_order_responses = [ccxt.InvalidOrder("bad precision")]
        engine = await _make_engine(db_session, account_id, adapter)

        result = await engine.place_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal(1), ts=T0,
        )

        assert result.accepted is False
        assert len(adapter.place_order_calls) == 1  # 绝不重试
        orders = await TradingRepository(db_session).list_orders(account_id)
        assert orders[0].status is OrderStatus.REJECTED
        assert orders[0].exchange_order_id is None

    async def test_insufficient_funds_is_rejected(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter.place_order_responses = [ccxt.InsufficientFunds("not enough margin")]
        engine = await _make_engine(db_session, account_id, adapter)

        result = await engine.place_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal(1), ts=T0,
        )

        assert result.accepted is False
        orders = await TradingRepository(db_session).list_orders(account_id)
        assert orders[0].status is OrderStatus.REJECTED


class TestPlaceOrderAmbiguousSubmission:
    """网络类异常之后的幂等确认三分支——见 `LiveTradingEngine._resolve_
    ambiguous_submission` 的文档字符串。"""

    async def test_confirmed_found_adopts_the_result_without_resubmitting(
        self, db_session: AsyncSession
    ) -> None:
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter.place_order_responses = [ccxt.NetworkError("timed out")]
        adapter.fetch_order_by_client_id_response = _ack(exchange_order_id="ex-found")
        engine = await _make_engine(db_session, account_id, adapter)

        result = await engine.place_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal(1), ts=T0,
        )

        assert result.accepted is True
        assert len(adapter.place_order_calls) == 1  # 没有二次提交
        assert len(adapter.fetch_order_by_client_id_calls) == 1
        orders = await TradingRepository(db_session).list_orders(account_id)
        assert orders[0].status is OrderStatus.FILLED
        assert orders[0].exchange_order_id == "ex-found"

    async def test_confirmed_not_found_retries_once_and_succeeds(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter.place_order_responses = [ccxt.NetworkError("timed out"), _ack(exchange_order_id="ex-retry")]
        adapter.fetch_order_by_client_id_response = None
        engine = await _make_engine(db_session, account_id, adapter)

        result = await engine.place_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal(1), ts=T0,
        )

        assert result.accepted is True
        assert len(adapter.place_order_calls) == 2
        # 两次提交用的是同一个 client_order_id——这是防止真正重复下单的
        # 第二道保险(交易所对重复 id 会报错,不会是这里的顺利成功路径,
        # 但落库的这个字段必须相同才能让交易所那道保险生效)。
        assert adapter.place_order_calls[0]["client_order_id"] == adapter.place_order_calls[1]["client_order_id"]
        orders = await TradingRepository(db_session).list_orders(account_id)
        assert orders[0].status is OrderStatus.FILLED
        assert orders[0].exchange_order_id == "ex-retry"

    async def test_retry_still_forwards_the_original_time_in_force(self, db_session: AsyncSession) -> None:
        """`_resolve_ambiguous_submission` 的重试提交必须带上调用方原本
        请求的 `time_in_force`,不能悄悄退化成默认的 GTC。"""
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter.place_order_responses = [ccxt.NetworkError("timed out"), _ack(exchange_order_id="ex-retry")]
        adapter.fetch_order_by_client_id_response = None
        engine = await _make_engine(db_session, account_id, adapter)

        await engine.place_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.LIMIT,
            qty=Decimal(1), price=Decimal(50000), time_in_force=TimeInForce.FOK, ts=T0,
        )

        assert adapter.place_order_calls[0]["time_in_force"] is TimeInForce.FOK
        assert adapter.place_order_calls[1]["time_in_force"] is TimeInForce.FOK

    async def test_query_itself_failing_marks_submission_unknown(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter.place_order_responses = [ccxt.NetworkError("timed out")]
        adapter.fetch_order_by_client_id_response = ccxt.NetworkError("query also failed")
        engine = await _make_engine(db_session, account_id, adapter)

        result = await engine.place_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal(1), ts=T0,
        )

        assert result.accepted is False
        assert result.rejection is not None
        assert result.rejection.code == "submission_unknown"
        orders = await TradingRepository(db_session).list_orders(account_id)
        assert orders[0].status is OrderStatus.SUBMISSION_UNKNOWN
        assert orders[0].exchange_order_id is None

    async def test_retry_itself_timing_out_marks_submission_unknown_not_rejected(
        self, db_session: AsyncSession
    ) -> None:
        """核心不变量:重试也超时时,不能标 REJECTED——那个提交可能其实
        成功了,我们只是又一次不知道结果。必须停在 SUBMISSION_UNKNOWN,
        且不再发起第三次提交。"""
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter.place_order_responses = [ccxt.NetworkError("timeout 1"), ccxt.NetworkError("timeout 2")]
        adapter.fetch_order_by_client_id_response = None
        engine = await _make_engine(db_session, account_id, adapter)

        result = await engine.place_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal(1), ts=T0,
        )

        assert result.accepted is False
        assert result.rejection is not None
        assert result.rejection.code == "submission_unknown"
        assert len(adapter.place_order_calls) == 2  # 原始提交 + 恰好一次重试,不多
        orders = await TradingRepository(db_session).list_orders(account_id)
        assert orders[0].status is OrderStatus.SUBMISSION_UNKNOWN

    async def test_retry_hitting_a_business_error_is_rejected(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter.place_order_responses = [ccxt.NetworkError("timed out"), ccxt.InvalidOrder("bad size")]
        adapter.fetch_order_by_client_id_response = None
        engine = await _make_engine(db_session, account_id, adapter)

        result = await engine.place_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal(1), ts=T0,
        )

        assert result.accepted is False
        orders = await TradingRepository(db_session).list_orders(account_id)
        assert orders[0].status is OrderStatus.REJECTED


class TestCancelOrder:
    async def test_cancels_an_order_with_a_known_exchange_id(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter.place_order_responses = [
            _ack(status=OrderStatus.NEW, filled_qty=Decimal(0), average_price=None)
        ]
        engine = await _make_engine(db_session, account_id, adapter)
        placed = await engine.place_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.LIMIT,
            qty=Decimal(1), price=Decimal(50000), ts=T0,
        )
        assert placed.order_id is not None

        cancelled = await engine.cancel_order_by_id(placed.order_id)

        assert cancelled is True
        assert adapter.cancel_order_calls == [(SYMBOL, "ex-1")]
        orders = await TradingRepository(db_session).list_orders(account_id)
        assert orders[0].status is OrderStatus.CANCELED

    async def test_unknown_order_id_returns_false(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        adapter = FakeLiveAdapter()
        engine = await _make_engine(db_session, account_id, adapter)

        assert await engine.cancel_order_by_id(999_999) is False
        assert adapter.cancel_order_calls == []

    async def test_another_accounts_order_id_returns_false_without_cancelling(
        self, db_session: AsyncSession
    ) -> None:
        """`get_order` 必须校验 `account_id` 归属——一个账户不该能靠猜
        `order_id` 撤掉另一个账户的挂单。"""
        await _seed_instrument(db_session)
        adapter_a = FakeLiveAdapter()
        adapter_a.place_order_responses = [
            _ack(status=OrderStatus.NEW, filled_qty=Decimal(0), average_price=None)
        ]
        account_a = await _seed_live_account(db_session)
        engine_a = await _make_engine(db_session, account_a, adapter_a)
        placed = await engine_a.place_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.LIMIT,
            qty=Decimal(1), price=Decimal(50000), ts=T0,
        )
        assert placed.order_id is not None

        user = await seed_default_user(db_session)
        account_b = await TradingRepository(db_session).create_live_account(
            user_id=user.id, name="gateio-live-b", exchange="gateio",
            settle_currency="USDT", margin_mode=MarginMode.CROSS,
            position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
        )
        await db_session.commit()
        adapter_b = FakeLiveAdapter()
        engine_b = await _make_engine(db_session, account_b.id, adapter_b)

        assert await engine_b.cancel_order_by_id(placed.order_id) is False
        assert adapter_b.cancel_order_calls == []
        orders = await TradingRepository(db_session).list_orders(account_a)
        assert orders[0].status is not OrderStatus.CANCELED

    async def test_auth_error_during_cancel_raises_with_is_auth_error_true(
        self, db_session: AsyncSession
    ) -> None:
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter.place_order_responses = [
            _ack(status=OrderStatus.NEW, filled_qty=Decimal(0), average_price=None)
        ]
        engine = await _make_engine(db_session, account_id, adapter)
        placed = await engine.place_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.LIMIT,
            qty=Decimal(1), price=Decimal(50000), ts=T0,
        )
        assert placed.order_id is not None
        adapter.cancel_order_error = ccxt.AuthenticationError("invalid key")

        with pytest.raises(LiveExchangeUnavailableError) as exc_info:
            await engine.cancel_order_by_id(placed.order_id)
        assert exc_info.value.is_auth_error is True

    async def test_network_error_during_cancel_raises_with_is_auth_error_false(
        self, db_session: AsyncSession
    ) -> None:
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter.place_order_responses = [
            _ack(status=OrderStatus.NEW, filled_qty=Decimal(0), average_price=None)
        ]
        engine = await _make_engine(db_session, account_id, adapter)
        placed = await engine.place_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.LIMIT,
            qty=Decimal(1), price=Decimal(50000), ts=T0,
        )
        assert placed.order_id is not None
        adapter.cancel_order_error = ccxt.NetworkError("timeout")

        with pytest.raises(LiveExchangeUnavailableError) as exc_info:
            await engine.cancel_order_by_id(placed.order_id)
        assert exc_info.value.is_auth_error is False


class TestReadOnlyQueries:
    async def test_account_overview_reflects_the_exchange_balance_not_local_computation(
        self, db_session: AsyncSession
    ) -> None:
        account_id = await _seed_live_account(db_session)
        adapter = FakeLiveAdapter()
        adapter._balance = ExchangeBalance(
            currency="USDT", total=Decimal(1000), free=Decimal(800), used=Decimal(200)
        )
        engine = await _make_engine(db_session, account_id, adapter)

        snapshot = await engine.account_overview()

        assert snapshot.equity == Decimal(1000)
        assert snapshot.available_margin == Decimal(800)
        assert snapshot.used_margin == Decimal(200)

    async def test_positions_maps_exchange_positions_directly(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        adapter = FakeLiveAdapter()
        adapter._positions = [
            ExchangePosition(
                symbol=SYMBOL, side=PositionSide.LONG,
                qty=Decimal(1), entry_price=Decimal(60000), leverage=10,
                unrealized_pnl=Decimal(50), mark_price=Decimal(60050), liquidation_price=Decimal(54000),
            )
        ]
        engine = await _make_engine(db_session, account_id, adapter)

        views = await engine.positions()

        assert len(views) == 1
        assert views[0].symbol == SYMBOL
        assert views[0].liquidation_price == Decimal(54000)
        assert views[0].margin_ratio is None  # 诚实缺失,不编造
        assert views[0].qty == Decimal(1)

    async def test_positions_gives_short_positions_a_negative_qty(
        self, db_session: AsyncSession
    ) -> None:
        """`ExchangePosition.qty` 无符号、方向在 `side`;`PositionView.qty` 要和
        模拟盘一致(负=空)——紧急平仓按符号选平仓方向。"""
        account_id = await _seed_live_account(db_session)
        adapter = FakeLiveAdapter()
        adapter._positions = [
            ExchangePosition(
                symbol=SYMBOL, side=PositionSide.SHORT,
                qty=Decimal("0.5"), entry_price=Decimal(60000), leverage=10,
                unrealized_pnl=Decimal(0), mark_price=Decimal(60000), liquidation_price=None,
            )
        ]
        engine = await _make_engine(db_session, account_id, adapter)

        views = await engine.positions()

        assert views[0].qty == Decimal("-0.5")

    async def test_pending_orders_is_empty_when_nothing_is_resting(
        self, db_session: AsyncSession
    ) -> None:
        account_id = await _seed_live_account(db_session)
        engine = await _make_engine(db_session, account_id, FakeLiveAdapter())
        assert await engine.pending_orders() == []

    async def test_pending_orders_lists_resting_exchange_orders(
        self, db_session: AsyncSession
    ) -> None:
        """实盘 Phase 5——这个方法原来硬编码返回空列表,实盘账户挂了限价单
        在前端"挂单"表里永远看不到,也就没法撤。"""
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter.place_order_responses = [
            _ack(status=OrderStatus.NEW, filled_qty=Decimal(0), average_price=None)
        ]
        engine = await _make_engine(db_session, account_id, adapter)
        placed = await engine.place_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.LIMIT,
            qty=Decimal(1), price=Decimal(50000), ts=T0,
        )

        pending = await engine.pending_orders()

        assert len(pending) == 1
        assert pending[0].id == placed.order_id
        # symbol 必须补齐——前端表格靠它显示是哪个合约。
        assert pending[0].order.symbol == SYMBOL
        assert pending[0].order.price == Decimal(50000)

    async def test_pending_orders_excludes_unconfirmed_submissions(
        self, db_session: AsyncSession
    ) -> None:
        """`SUBMITTING`/`SUBMISSION_UNKNOWN` 在交易所那边是否存在都还没有
        定论,列出来会让人以为有一张能撤的挂单——而它们没有
        `exchange_order_id`,撤单必然失败。"""
        account_id = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        repo = TradingRepository(db_session)
        for status, client_order_id in (
            (OrderStatus.SUBMITTING, "co-submitting"),
            (OrderStatus.SUBMISSION_UNKNOWN, "co-unknown"),
        ):
            await repo.create_order(
                account_id=account_id, instrument_id=instrument_id,
                order=DomainOrder(
                    symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.LIMIT,
                    qty=Decimal(1), price=Decimal(50000), stop_price=None, reduce_only=False,
                    time_in_force=TimeInForce.GTC, client_order_id=client_order_id,
                ),
                status=status, created_at_bar=T0,
            )
        await db_session.commit()
        engine = await _make_engine(db_session, account_id, FakeLiveAdapter())

        assert await engine.pending_orders() == []

    async def test_pending_orders_excludes_terminal_orders(
        self, db_session: AsyncSession
    ) -> None:
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter.place_order_responses = [_ack()]  # 默认 FILLED
        engine = await _make_engine(db_session, account_id, adapter)
        await engine.place_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal(1), ts=T0,
        )

        assert await engine.pending_orders() == []

    async def test_preview_order_is_honestly_unsupported(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        adapter = FakeLiveAdapter()
        engine = await _make_engine(db_session, account_id, adapter)

        preview = await engine.preview_order(
            exchange="gateio", symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.MARKET, qty=Decimal(1)
        )

        assert preview.accepted is False

    async def test_account_overview_wraps_auth_error(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        adapter = FakeLiveAdapter()
        adapter.fetch_balance_error = ccxt.AuthenticationError("invalid key")
        engine = await _make_engine(db_session, account_id, adapter)

        with pytest.raises(LiveExchangeUnavailableError) as exc_info:
            await engine.account_overview()
        assert exc_info.value.is_auth_error is True

    async def test_account_overview_wraps_network_error_as_non_auth(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        adapter = FakeLiveAdapter()
        adapter.fetch_balance_error = ccxt.NetworkError("timeout")
        engine = await _make_engine(db_session, account_id, adapter)

        with pytest.raises(LiveExchangeUnavailableError) as exc_info:
            await engine.account_overview()
        assert exc_info.value.is_auth_error is False

    async def test_positions_wraps_auth_error(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        adapter = FakeLiveAdapter()
        adapter.fetch_positions_error = ccxt.AuthenticationError("invalid key")
        engine = await _make_engine(db_session, account_id, adapter)

        with pytest.raises(LiveExchangeUnavailableError) as exc_info:
            await engine.positions()
        assert exc_info.value.is_auth_error is True

    async def test_positions_wraps_network_error_as_non_auth(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        adapter = FakeLiveAdapter()
        adapter.fetch_positions_error = ccxt.NetworkError("timeout")
        engine = await _make_engine(db_session, account_id, adapter)

        with pytest.raises(LiveExchangeUnavailableError) as exc_info:
            await engine.positions()
        assert exc_info.value.is_auth_error is False


class TestClose:
    async def test_close_releases_the_adapter_connection(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        adapter = FakeLiveAdapter()
        engine = await _make_engine(db_session, account_id, adapter)

        await engine.close()

        assert adapter.close_calls == 1


@pytest.fixture
async def real_redis() -> Any:
    import redis.asyncio as aioredis

    from app.config import get_settings

    settings = get_settings()
    client: aioredis.Redis = aioredis.from_url(  # type: ignore[no-untyped-call]
        settings.redis_url, decode_responses=True
    )
    try:
        await client.ping()
    except Exception as exc:  # noqa: BLE001 —— 探测失败即跳过,原因原样带出
        pytest.skip(f"Redis 不可用:{exc}")
    yield client
    await client.aclose()


class TestResolveSpec:
    """实盘 Phase 4——`app.services.auto_trading.run_auto_trading_tick` 要用。
    与 `PaperTradingEngine._resolve` 同一个数据来源(DB `InstrumentRepository`),
    不打真实交易所。"""

    async def test_resolves_and_caches_the_spec(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        engine = await _make_engine(db_session, account_id, adapter)

        spec = await engine.resolve_spec("gateio", SYMBOL)

        assert spec.symbol == SYMBOL
        assert engine.instrument_for(SYMBOL) is not None  # 顺带缓存进 instrument_for()

    async def test_unknown_symbol_raises_the_shared_error_type(self, db_session: AsyncSession) -> None:
        from app.services.paper_engine import UnknownSymbolError

        account_id = await _seed_live_account(db_session)
        adapter = FakeLiveAdapter()
        engine = await _make_engine(db_session, account_id, adapter)

        # 必须是与 `PaperTradingEngine` 相同的异常类型——`run_auto_trading_
        # tick` 的 `except UnknownSymbolError` 要能不分引擎类型地捕获它。
        with pytest.raises(UnknownSymbolError):
            await engine.resolve_spec("gateio", "UNKNOWN/USDT:USDT")


class TestInstrumentFor:
    async def test_returns_none_before_anything_populates_the_cache(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        adapter = FakeLiveAdapter()
        engine = await _make_engine(db_session, account_id, adapter)

        assert engine.instrument_for(SYMBOL) is None


class TestCurrentMarkPrice:
    async def test_returns_none_without_redis(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        adapter = FakeLiveAdapter()
        engine = await _make_engine(db_session, account_id, adapter)

        assert await engine.current_mark_price(SYMBOL) is None

    async def test_reads_last_trade_price_from_redis(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        from app.services.realtime import LAST_TRADE_KEY

        account_id = await _seed_live_account(db_session)
        adapter = FakeLiveAdapter()
        engine = await _make_engine(db_session, account_id, adapter, redis=real_redis)
        key = LAST_TRADE_KEY.format(exchange="gateio", symbol=SYMBOL)
        await seed_last_trade(real_redis, "gateio", SYMBOL, "61000")
        try:
            price = await engine.current_mark_price(SYMBOL)
        finally:
            await real_redis.delete(key)

        assert price == Decimal(61000)


class TestRefreshAccount:
    """实盘 Phase 4——`run_auto_trading_tick` 需要的持仓/权益快照。"""

    async def test_wallet_balance_excludes_unrealized_pnl_to_avoid_double_counting(
        self, db_session: AsyncSession
    ) -> None:
        """核心正确性:ccxt 的 `balance.total` 通常已经含未实现盈亏,
        `plan_rebalance` 的 `equity()` 会用标记价另外再加一遍——如果这里
        直接把 `balance.total` 塞进 `wallet_balance`,未实现盈亏会被算
        两遍,账户权益被系统性高估。见 `refresh_account()` 的文档字符串。
        """
        account_id = await _seed_live_account(db_session)
        adapter = FakeLiveAdapter()
        adapter._balance = ExchangeBalance(
            currency="USDT", total=Decimal(11000), free=Decimal(10000), used=Decimal(1000)
        )
        adapter._positions = [
            ExchangePosition(
                symbol=SYMBOL, side=PositionSide.LONG, qty=Decimal(1), entry_price=Decimal(60000),
                leverage=10, unrealized_pnl=Decimal(1000), mark_price=Decimal(61000),
                liquidation_price=Decimal(54000),
            )
        ]
        engine = await _make_engine(db_session, account_id, adapter)

        await engine.refresh_account()

        # balance.total(11000)已经含 1000 的浮盈,退税回不含浮盈浮亏的
        # 钱包余额:11000 - 1000 = 10000。
        assert engine.account.wallet_balance == Decimal(10000)

    async def test_positions_get_a_signed_qty_from_side(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        adapter = FakeLiveAdapter()
        adapter._balance = ExchangeBalance(
            currency="USDT", total=Decimal(0), free=Decimal(0), used=Decimal(0)
        )
        adapter._positions = [
            ExchangePosition(
                symbol=SYMBOL, side=PositionSide.SHORT, qty=Decimal(2), entry_price=Decimal(60000),
                leverage=5, unrealized_pnl=Decimal(0), mark_price=Decimal(60000),
                liquidation_price=None,
            )
        ]
        engine = await _make_engine(db_session, account_id, adapter)

        await engine.refresh_account()

        position = engine.account.positions[SYMBOL]
        assert position.qty == Decimal(-2)  # SHORT → 负数
        assert position.leverage == 5

    async def test_caches_held_symbol_instruments_for_instrument_for(
        self, db_session: AsyncSession
    ) -> None:
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        adapter = FakeLiveAdapter()
        adapter._positions = [
            ExchangePosition(
                symbol=SYMBOL, side=PositionSide.LONG, qty=Decimal(1), entry_price=Decimal(60000),
                leverage=10, unrealized_pnl=Decimal(0), mark_price=Decimal(60000),
                liquidation_price=None,
            )
        ]
        engine = await _make_engine(db_session, account_id, adapter)
        assert engine.instrument_for(SYMBOL) is None

        await engine.refresh_account()

        assert engine.instrument_for(SYMBOL) is not None

    async def test_wraps_auth_error(self, db_session: AsyncSession) -> None:
        account_id = await _seed_live_account(db_session)
        adapter = FakeLiveAdapter()
        adapter.fetch_balance_error = ccxt.AuthenticationError("invalid key")
        engine = await _make_engine(db_session, account_id, adapter)

        with pytest.raises(LiveExchangeUnavailableError) as exc_info:
            await engine.refresh_account()
        assert exc_info.value.is_auth_error is True


class TestAccountMarginRatio:
    """实盘账户的保证金率。

    **此前这个字段对实盘恒为 None**,而前端的 `marginRatioLevel(null)` 返回
    "safe" —— 保证金率卡片永远显示"—"且永远是安全色。那不是少了一条信息,
    是在积极地告诉用户"一切正常",比没有这张卡片更糟。
    """

    async def _engine(self, session: AsyncSession) -> tuple[LiveTradingEngine, FakeLiveAdapter]:
        account_id = await _seed_live_account(session)
        await _seed_instrument(session)
        adapter = FakeLiveAdapter()
        return await _make_engine(session, account_id, adapter), adapter

    def _position(self, maintenance: Decimal | None) -> ExchangePosition:
        return ExchangePosition(
            symbol=SYMBOL, side=PositionSide.LONG, qty=Decimal(1),
            entry_price=Decimal(60000), leverage=3, unrealized_pnl=Decimal(0),
            mark_price=Decimal(60000), liquidation_price=Decimal(40000),
            maintenance_margin=maintenance,
        )

    async def test_it_is_the_sum_of_maintenance_margins_over_equity(
        self, db_session: AsyncSession
    ) -> None:
        """与 `app/engine/account.py::margin_ratio`(模拟盘/回测用的那个)
        同一条公式,所以实盘与模拟盘的这个数字可以并排比较。"""
        engine, adapter = await self._engine(db_session)
        adapter._balance = ExchangeBalance(
            currency="USDT", total=Decimal(10000), free=Decimal(8000), used=Decimal(2000)
        )
        adapter._positions = [self._position(Decimal(300)), self._position(Decimal(200))]

        snapshot = await engine.account_overview()

        assert snapshot.margin_ratio == Decimal("0.05")  # (300+200)/10000

    async def test_no_positions_means_unknown_not_zero(
        self, db_session: AsyncSession
    ) -> None:
        """**0 会被读成"离强平极远"**,是所有取值里最危险的一个误读。
        没有持仓时这个比率无从谈起,必须是 None。"""
        engine, adapter = await self._engine(db_session)
        adapter._positions = []

        assert (await engine.account_overview()).margin_ratio is None

    async def test_positions_without_maintenance_margin_yield_none(
        self, db_session: AsyncSession
    ) -> None:
        """某些交易所/某些模式下拿不到维持保证金——那时同样是"不知道"。"""
        engine, adapter = await self._engine(db_session)
        adapter._positions = [self._position(None)]

        assert (await engine.account_overview()).margin_ratio is None

    async def test_non_positive_equity_yields_none(
        self, db_session: AsyncSession
    ) -> None:
        engine, adapter = await self._engine(db_session)
        adapter._balance = ExchangeBalance(
            currency="USDT", total=Decimal(0), free=Decimal(0), used=Decimal(0)
        )
        adapter._positions = [self._position(Decimal(300))]

        assert (await engine.account_overview()).margin_ratio is None

    async def test_per_position_ratio_is_passed_through(
        self, db_session: AsyncSession
    ) -> None:
        engine, adapter = await self._engine(db_session)
        adapter._positions = [
            ExchangePosition(
                symbol=SYMBOL, side=PositionSide.LONG, qty=Decimal(1),
                entry_price=Decimal(60000), leverage=3, unrealized_pnl=Decimal(0),
                mark_price=Decimal(60000), liquidation_price=Decimal(40000),
                margin_ratio=Decimal("0.42"),
            )
        ]

        views = await engine.positions()
        assert views[0].margin_ratio == Decimal("0.42")


class TestLiquidationFeeReserveReachesTheSpec:
    """**接线测试**:按交易所推导出来的预留费率,得真的落到引擎解强平价时
    用的那份 `InstrumentSpec` 上。

    `test_liquidation_fee_policy.py` 只验策略函数本身;策略算对了但没接到
    引擎上,是这个缺口原本存在了很久的确切形态——`liquidation_fee_rate`
    的正确取值一直写在字段文档里,只是从来没有代码去读它。
    """

    async def test_a_gateio_live_account_gets_the_taker_fee_reserved(
        self, db_session: AsyncSession
    ) -> None:
        account_id = await _seed_live_account(db_session)
        await _seed_instrument(db_session)
        engine = await _make_engine(db_session, account_id, FakeLiveAdapter())

        spec = await engine.resolve_spec("gateio", SYMBOL)
        assert spec.liquidation_fee_rate == TAKER_FEE
        # 账户行自己还是 0 —— 推导发生在构造 spec 的边界上,没有偷偷改库。
        row = await TradingRepository(db_session).get_account_row(account_id)
        assert row is not None
        assert row.liquidation_fee_rate == Decimal(0)


class TestOrderStatusOnlyAdvances:
    """同一行订单会被提交返回、WebSocket 推送、对账 cron、撤单几条路径写,
    它们之间没有顺序保证。迟到/乱序的写入不能把订单拉回一个更早的状态。"""

    async def _order(self, db_session: AsyncSession, status: OrderStatus) -> tuple[TradingRepository, int]:
        account_id = await _seed_live_account(db_session)
        instrument_id = await _seed_instrument(db_session)
        repo = TradingRepository(db_session)
        order_id = await repo.create_order(
            account_id=account_id, instrument_id=instrument_id,
            order=DomainOrder(
                symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.LIMIT,
                qty=Decimal(1), price=Decimal(50000), stop_price=None, reduce_only=False,
                time_in_force=TimeInForce.GTC, client_order_id="co-status",
            ),
            status=status, created_at_bar=T0,
        )
        await db_session.commit()
        return repo, order_id

    async def test_a_late_new_does_not_overwrite_filled(self, db_session: AsyncSession) -> None:
        """限价单刚提交就成交:监听先写了 FILLED,`place_order` 随后才用提交
        响应里的 NEW 来落库。"""
        repo, order_id = await self._order(db_session, OrderStatus.SUBMITTING)

        await repo.set_order_exchange_ack(order_id, exchange_order_id="ex-1", status=OrderStatus.FILLED)
        await repo.set_order_exchange_ack(order_id, exchange_order_id="ex-1", status=OrderStatus.NEW)

        row = await repo.session.get(OrderRow, order_id)
        assert row.status is OrderStatus.FILLED
        assert row.exchange_order_id == "ex-1"

    async def test_cancel_does_not_overwrite_a_fill(self, db_session: AsyncSession) -> None:
        repo, order_id = await self._order(db_session, OrderStatus.NEW)
        await repo.update_order_status(order_id, OrderStatus.FILLED)

        await repo.update_order_status(order_id, OrderStatus.CANCELED)

        assert (await repo.session.get(OrderRow, order_id)).status is OrderStatus.FILLED

    async def test_a_stale_new_does_not_regress_a_partial_fill(self, db_session: AsyncSession) -> None:
        repo, order_id = await self._order(db_session, OrderStatus.PARTIALLY_FILLED)

        await repo.update_order_status(order_id, OrderStatus.NEW)

        assert (await repo.session.get(OrderRow, order_id)).status is OrderStatus.PARTIALLY_FILLED

    async def test_a_partial_fill_can_still_be_canceled(self, db_session: AsyncSession) -> None:
        repo, order_id = await self._order(db_session, OrderStatus.PARTIALLY_FILLED)

        await repo.update_order_status(order_id, OrderStatus.CANCELED)

        assert (await repo.session.get(OrderRow, order_id)).status is OrderStatus.CANCELED

    @pytest.mark.parametrize("stuck", [OrderStatus.SUBMITTING, OrderStatus.SUBMISSION_UNKNOWN])
    async def test_an_unconfirmed_submission_can_be_resolved(
        self, db_session: AsyncSession, stuck: OrderStatus
    ) -> None:
        """对账/监听要能把"提交结果不确定"的订单改判成交易所给出的真实状态。"""
        repo, order_id = await self._order(db_session, stuck)

        await repo.set_order_exchange_ack(order_id, exchange_order_id="ex-2", status=OrderStatus.NEW)

        assert (await repo.session.get(OrderRow, order_id)).status is OrderStatus.NEW
