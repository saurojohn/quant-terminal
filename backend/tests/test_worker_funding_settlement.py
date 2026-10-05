"""资金费定时结算扫描(`app/worker.py::_sweep_funding`)。

背景:`PaperTradingDriver`(Task 23)实现了完整的资金费定时结算,但从未被
任何地方实例化/启动过——`app/main.py` 不会在 FastAPI 生命周期里起它,
`WorkerSettings.functions` 也只有 `run_backtest`。结果是模拟盘持仓的资金费
在实际部署里永远不会结算。`_sweep_funding` 是补上的那条电线:一个无状态、
按 arq cron 定时跑的扫描函数,不依赖长驻事件循环。

测试目标与 `test_paper_driver.py` 分工:那边测 `PaperTradingDriver` 自己的
路由/去重逻辑(用 `FakeEngine`,不碰真实数据库);这里测 `_sweep_funding`
真正落库的那部分——真实账户、真实持仓、真实 `FundingPaymentRow`,只有
交易所适配器是假的(不打真实网络请求)。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import (
    ContractType,
    InstrumentStatus,
    MarginMode,
    MarginModel,
    OrderSide,
    OrderType,
    PositionMode,
)
from app.domain.instruments import Instrument, MarginTier
from app.domain.market_data import FundingRate
from app.models.account import Account as AccountRow
from app.models.account import FundingPayment as FundingPaymentRow
from app.repositories.instrument import InstrumentRepository
from app.repositories.trading import TradingRepository
from app.scripts.seed import seed_default_user
from app.services.paper_engine import PaperTradingEngine
from app.worker import _sweep_funding

T0 = datetime(2026, 1, 1, 9, 0, tzinfo=UTC)
EXCHANGE = "gateio"
BTC = "BTC/USDT:USDT"

MAKER_FEE = Decimal("-0.0001")
TAKER_FEE = Decimal("0.00075")


def _instrument(*, funding_interval_hours: int = 1) -> Instrument:
    return Instrument(
        id=0, exchange=EXCHANGE, symbol=BTC, raw_symbol="BTC_USDT",
        contract_type=ContractType.LINEAR_PERP, base="BTC", quote="USDT", settle="USDT",
        tick_size=Decimal("0.1"), qty_step=Decimal("0.0001"), min_qty=Decimal("0.0001"),
        min_notional=Decimal(0), contract_size=Decimal("0.0001"), max_leverage=100,
        margin_model=MarginModel.RISK_LIMIT, margin_tiers=[],
        funding_interval_hours=funding_interval_hours, status=InstrumentStatus.TRADING,
        listed_at=T0 - timedelta(days=365), delisted_at=None,
    )


async def _seed_symbol(session: AsyncSession, *, funding_interval_hours: int = 1) -> int:
    ids = await InstrumentRepository(session).upsert_many(
        [_instrument(funding_interval_hours=funding_interval_hours)]
    )
    instrument_id = ids[BTC]
    tiers = [
        MarginTier(
            notional_floor=Decimal(0), notional_cap=Decimal(50_000_000),
            maintenance_margin_rate=Decimal("0.005"), maintenance_amount=Decimal(0), max_leverage=100,
        )
    ]
    await InstrumentRepository(session).upsert_margin_tiers(instrument_id, tiers)
    return instrument_id


@pytest.fixture
async def real_redis() -> Any:
    import redis.asyncio as aioredis

    from app.config import get_settings
    from app.services.realtime import LAST_TRADE_KEY, MARK_PRICE_KEY

    settings = get_settings()
    client: aioredis.Redis = aioredis.from_url(  # type: ignore[no-untyped-call]
        settings.redis_url, decode_responses=True
    )
    try:
        await client.ping()
    except Exception as exc:  # noqa: BLE001 —— 探测失败即跳过,原因原样带出
        pytest.skip(f"Redis 不可用:{exc}")

    keys = (MARK_PRICE_KEY.format(exchange=EXCHANGE, symbol=BTC), LAST_TRADE_KEY.format(exchange=EXCHANGE, symbol=BTC))
    await client.delete(*keys)
    yield client
    await client.delete(*keys)
    await client.aclose()


class FakeAdapter:
    """与 `test_paper_driver.py::FakeAdapter` 同构,不共享——两个测试文件
    各自独立,互不依赖对方的测试私有类。
    """

    def __init__(self, rates: list[FundingRate] | None = None) -> None:
        self.rates = rates if rates is not None else []
        self.calls: list[str] = []
        self.closed = False

    async def fetch_funding_history(
        self, symbol: str, since: datetime | None = None, limit: int | None = None
    ) -> list[FundingRate]:
        self.calls.append(symbol)
        return self.rates

    async def close(self) -> None:
        self.closed = True


async def _open_long_position(
    session: AsyncSession, real_redis: Any, *, wallet_balance: Decimal = Decimal(100_000)
) -> tuple[AccountRow, PaperTradingEngine]:
    from app.services.realtime import LAST_TRADE_KEY

    # 市价单靠 `_current_price` 的无状态 Redis 兜底取成交价(见
    # `TestStatelessPriceFallback`)——先把最新成交价写进去,开仓才有价可用。
    await real_redis.hset(
        LAST_TRADE_KEY.format(exchange=EXCHANGE, symbol=BTC),
        mapping={
            "exchange": EXCHANGE, "symbol": BTC, "price": "60000", "qty": "0.1",
            "ts": T0.isoformat(),
            # `received_at` 必须是"刚刚":`_current_price` 按它判新鲜度,
            # 陈旧的成交价会被跳过(生产里它恒等于本地收到的那一刻)。
            "received_at": datetime.now(UTC).isoformat(),
        },
    )

    user = await seed_default_user(session)
    trading_repo = TradingRepository(session)
    account = await trading_repo.create_account(
        user_id=user.id, name="funding-sweep-test", settle_currency="USDT",
        wallet_balance=wallet_balance, margin_mode=MarginMode.CROSS,
        position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
    )
    await session.commit()

    engine = await PaperTradingEngine.create(
        account.id, InstrumentRepository(session), trading_repo, redis=real_redis
    )
    result = await engine.place_order(
        exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
        qty=Decimal("0.1"), ts=T0,
    )
    assert result.accepted, result.rejection
    return account, engine


class TestSweepFunding:
    async def test_settles_a_due_slot_using_the_real_fetched_rate(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        from app.services.realtime import MARK_PRICE_KEY

        await _seed_symbol(db_session)
        account, _ = await _open_long_position(db_session, real_redis)
        await real_redis.hset(
            MARK_PRICE_KEY.format(exchange=EXCHANGE, symbol=BTC),
            mapping={
                "exchange": EXCHANGE, "symbol": BTC, "mark_price": "60000", "index_price": "",
                "ts": T0.isoformat(),
                # 同 `test_worker_liquidation_sweep.py`:`received_at` 必须是"刚刚"。
                "received_at": datetime.now(UTC).isoformat(),
            },
        )
        slot = T0.replace(minute=0, second=0, microsecond=0)
        adapter = FakeAdapter([FundingRate(funding_time=slot, rate=Decimal("0.0001"))])

        stats = await _sweep_funding(
            db_session, make_adapter=lambda exchange: adapter, redis=real_redis, now=T0 + timedelta(minutes=5)
        )

        assert stats == {"settled": 1}
        assert adapter.calls == [BTC]
        assert adapter.closed  # `_sweep_funding` 自己负责 close,不留给调用方

        payments = (
            await db_session.execute(
                select(FundingPaymentRow).where(FundingPaymentRow.account_id == account.id)
            )
        ).scalars().all()
        assert len(payments) == 1
        payment = payments[0]
        assert payment.funding_time == slot
        assert payment.rate == Decimal("0.0001")
        # 多头 + 正费率 = 付钱:0.1 BTC × 60000 × 0.0001 = 0.6 USDT
        assert payment.amount == Decimal("-0.6")

        refreshed = await db_session.get(AccountRow, account.id)
        assert refreshed is not None
        assert refreshed.wallet_balance == Decimal(100_000) - Decimal("0.6") - Decimal("4.5")
        # -4.5 是开仓时的 taker 手续费(0.1 × 60000 × 0.00075),与资金费结算无关,
        # 只是断言钱包余额时不能忘了它已经先扣过一次。

    async def test_does_not_resettle_an_already_settled_slot(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        from app.services.realtime import MARK_PRICE_KEY

        await _seed_symbol(db_session)
        await _open_long_position(db_session, real_redis)
        await real_redis.hset(
            MARK_PRICE_KEY.format(exchange=EXCHANGE, symbol=BTC),
            mapping={
                "exchange": EXCHANGE, "symbol": BTC, "mark_price": "60000", "index_price": "",
                "ts": T0.isoformat(),
                # 同 `test_worker_liquidation_sweep.py`:`received_at` 必须是"刚刚"。
                "received_at": datetime.now(UTC).isoformat(),
            },
        )
        slot = T0.replace(minute=0, second=0, microsecond=0)
        rates = [FundingRate(funding_time=slot, rate=Decimal("0.0001"))]

        first = await _sweep_funding(
            db_session, make_adapter=lambda exchange: FakeAdapter(rates), redis=real_redis,
            now=T0 + timedelta(minutes=5),
        )
        second_adapter = FakeAdapter(rates)
        second = await _sweep_funding(
            db_session, make_adapter=lambda exchange: second_adapter, redis=real_redis,
            now=T0 + timedelta(minutes=6),
        )

        assert first == {"settled": 1}
        assert second == {"settled": 0}
        # 幂等性靠 `FundingPaymentRow` 的复合主键判断,不靠内存状态——第二次
        # 扫描根本不该走到"拉取真实费率"这一步。
        assert second_adapter.calls == []

    async def test_skips_a_symbol_with_no_mark_price_yet(self, db_session: AsyncSession, real_redis: Any) -> None:
        from app.services.realtime import LAST_TRADE_KEY, MARK_PRICE_KEY

        await _seed_symbol(db_session)
        await _open_long_position(db_session, real_redis)
        # 开仓本身需要一个价格才能成交(见 `_open_long_position`),这里开仓
        # 后立刻清空——模拟"仓位已经开在那儿,但实时采集进程后来断线了,
        # 现在这个合约拿不到任何行情"这个真实场景。
        await real_redis.delete(
            LAST_TRADE_KEY.format(exchange=EXCHANGE, symbol=BTC),
            MARK_PRICE_KEY.format(exchange=EXCHANGE, symbol=BTC),
        )

        adapter = FakeAdapter([FundingRate(funding_time=T0, rate=Decimal("0.0001"))])
        stats = await _sweep_funding(
            db_session, make_adapter=lambda exchange: adapter, redis=real_redis, now=T0 + timedelta(minutes=5)
        )

        assert stats == {"settled": 0}
        assert adapter.calls == []  # 没有行情就不该白跑一次网络请求

    async def test_no_accounts_with_open_positions_settles_nothing(self, db_session: AsyncSession) -> None:
        stats = await _sweep_funding(
            db_session, make_adapter=lambda exchange: FakeAdapter(), redis=None, now=T0
        )
        assert stats == {"settled": 0}
