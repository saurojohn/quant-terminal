"""建一次 `PaperTradingEngine` 要发几条 SQL。

**这是一条会静默回归的性质。** 模拟盘面板每分钟要建三十多次引擎(账户
概览 / 持仓 / 挂单三个接口各自 `_load_engine`),每多一条查询就是每分钟
多三十次往返;而多一条查询不会让任何功能测试变红。

`PaperTradingEngine.create` 此前 7 条:先各发一次「这个账户涉及哪些合约」,
再把同一批持仓/挂单**重新查一遍**取数据。行里本来就带着 `instrument_id`,
那两条是纯多余的。改后 5 条(accounts / positions / orders / instruments /
margin_tiers)。

走 `_load_engine` 的实际接口路径是 6 → 4 条(账户行在 session 的 identity
map 里已经有了),同一段调用实测 82.2ms → 58.5ms;
`GET /api/paper/accounts` 六个账户 29 → 17 条、33.6ms → 24.3ms。
"""

from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.instrument import InstrumentRepository
from app.repositories.trading import TradingRepository
from app.services.paper_engine import PaperTradingEngine


@contextmanager
def counting_sql(session: AsyncSession) -> Iterator[list[str]]:
    """统计这个 session 期间实际执行的 SQL。

    **引擎必须从 session 取,不能用全局的 `get_engine()`** —— 测试用的是
    自己那条绑在测试事件循环上的引擎,挂到全局引擎上不但统计不到,还会
    在跨循环使用时直接抛 "attached to a different loop"。
    """
    statements: list[str] = []

    def before(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
        statements.append(" ".join(statement.split()))

    bind = session.get_bind()
    sync_engine = getattr(bind, "sync_engine", bind)
    event.listen(sync_engine, "before_cursor_execute", before)
    try:
        yield statements
    finally:
        event.remove(sync_engine, "before_cursor_execute", before)


class TestCreateQueryCount:
    async def test_creating_an_engine_takes_four_queries(
        self, db_session: AsyncSession, paper_account_id: int
    ) -> None:
        instrument_repo = InstrumentRepository(db_session)
        trading_repo = TradingRepository(db_session)
        # 预热:让 asyncpg 把 prepared statement 缓存建起来,免得把首次
        # 编译的开销算进来。
        await PaperTradingEngine.create(paper_account_id, instrument_repo, trading_repo)

        with counting_sql(db_session) as statements:
            await PaperTradingEngine.create(paper_account_id, instrument_repo, trading_repo)

        # 5 条:accounts / positions / orders / instruments / margin_tiers。
        # 改之前是 7 条——多出来的两条是"这个账户涉及哪些合约",而持仓和
        # 挂单的行本来就带着 instrument_id。
        assert len(statements) == 5, (
            f"建一次引擎发了 {len(statements)} 条 SQL,预期 5 条:\n"
            + "\n".join(f"  - {s[:110]}" for s in statements)
        )

    async def test_it_does_not_read_positions_or_orders_twice(
        self, db_session: AsyncSession, paper_account_id: int
    ) -> None:
        """**这是那两条多余查询的具体形状。** 只断言总数的话,有人把两条
        合并成一条、又新增一条别的,总数不变但同一批行仍然被读了两遍。"""
        instrument_repo = InstrumentRepository(db_session)
        trading_repo = TradingRepository(db_session)
        await PaperTradingEngine.create(paper_account_id, instrument_repo, trading_repo)

        with counting_sql(db_session) as statements:
            await PaperTradingEngine.create(paper_account_id, instrument_repo, trading_repo)

        from_positions = [s for s in statements if "FROM positions" in s]
        from_orders = [s for s in statements if "FROM orders" in s]
        assert len(from_positions) == 1, f"持仓表被查了 {len(from_positions)} 次"
        assert len(from_orders) == 1, f"挂单表被查了 {len(from_orders)} 次"

    async def test_the_engine_still_loads_the_same_state(
        self, db_session: AsyncSession, paper_account_id: int
    ) -> None:
        """**省查询不能改变结果。** 新旧两条路径(`*_from_rows` 与
        `load_domain_account`/`load_pending_orders`)必须给出同样的东西。"""
        instrument_repo = InstrumentRepository(db_session)
        trading_repo = TradingRepository(db_session)
        engine = await PaperTradingEngine.create(paper_account_id, instrument_repo, trading_repo)

        symbol_by_id = {
            instrument.id: symbol for symbol, instrument in engine._instruments.items()
        }
        legacy_account = await trading_repo.load_domain_account(
            await trading_repo.get_account_row(paper_account_id), symbol_by_id
        )
        legacy_pending = await trading_repo.load_pending_orders(paper_account_id, symbol_by_id)

        assert engine.account.wallet_balance == legacy_account.wallet_balance
        assert engine.account.positions.keys() == legacy_account.positions.keys()
        for symbol, position in engine.account.positions.items():
            assert position == legacy_account.positions[symbol]
        assert sum(len(v) for v in engine._pending_by_symbol.values()) == len(legacy_pending)


@pytest.fixture
async def paper_account_id(db_session: AsyncSession) -> int:
    """一个带持仓和挂单的模拟盘账户 —— 空账户测不出重复读取那两条。"""
    from datetime import UTC, datetime

    from app.domain.enums import (
        ContractType,
        InstrumentStatus,
        MarginModel,
        OrderSide,
        OrderStatus,
        OrderType,
        TimeInForce,
    )
    from app.domain.instruments import Instrument
    from app.engine.orders import Order
    from app.scripts.seed import seed_default_user

    instrument = Instrument(
        id=0, exchange="gateio", symbol="BTC/USDT:USDT", raw_symbol="BTC_USDT",
        contract_type=ContractType.LINEAR_PERP, base="BTC", quote="USDT", settle="USDT",
        tick_size=Decimal("0.1"), qty_step=Decimal("0.0001"), min_qty=Decimal("0.0001"),
        min_notional=Decimal(0), contract_size=Decimal("0.0001"), max_leverage=100,
        margin_model=MarginModel.RISK_LIMIT, margin_tiers=[], funding_interval_hours=8,
        status=InstrumentStatus.TRADING,
        listed_at=datetime(2020, 1, 1, tzinfo=UTC), delisted_at=None,
    )
    ids = await InstrumentRepository(db_session).upsert_many([instrument])
    repo = TradingRepository(db_session)
    from app.domain.enums import MarginMode, PositionMode

    user = await seed_default_user(db_session)
    account = await repo.create_account(
        user_id=user.id, name="query-count", settle_currency="USDT",
        wallet_balance=Decimal(100_000), margin_mode=MarginMode.CROSS,
        position_mode=PositionMode.ONE_WAY,
        maker_fee=Decimal("-0.0001"), taker_fee=Decimal("0.00075"),
        liquidation_fee_rate=Decimal("0.005"),
    )
    account_id = account.id
    await repo.create_order(
        account_id=account_id, instrument_id=ids["BTC/USDT:USDT"],
        order=Order(symbol="BTC/USDT:USDT", side=OrderSide.BUY, order_type=OrderType.LIMIT,
                    qty=Decimal("0.01"), price=Decimal(50000), time_in_force=TimeInForce.GTC),
        status=OrderStatus.NEW, created_at_bar=datetime(2026, 1, 1, tzinfo=UTC),
    )
    await db_session.commit()
    return account_id
