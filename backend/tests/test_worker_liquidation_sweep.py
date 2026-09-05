"""强平定时扫描(`app/worker.py::_sweep_liquidations`)。

背景:`settle_paper_funding`/`_sweep_funding` 补上了资金费结算从未在生产环境
运行的缺口,但强平判定同样依赖标记价驱动(`PaperTradingEngine.on_mark_price`),
而唯一会在标记价**实时**更新时调用它的组件 `PaperTradingDriver` 同样从未被
启动过——`_sweep_funding` 结算资金费后会顺带调一次 `on_mark_price`,但那只在
资金费结算槽位到点时才发生(最短 1 小时一次)。`_sweep_liquidations` 是这条
电线的另一半:一个无状态、按 arq cron 每分钟跑一轮的扫描,把强平检测粒度从
"资金费结算周期"收紧到"cron 调度间隔"。

测试目标:验证扫描能用真实标记价(通过 Redis,不是直接调引擎方法)正确触发
真实的强平,以及"标记价必须先灌完再统一判定一次"这条不变量——按合约逐个调
`on_mark_price` 会在标记价集合不完整时跑判定,可能得出错误结论,这正是
`refresh_marks()` 存在的原因。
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
from app.models.account import Account as AccountRow
from app.models.account import LiquidationEvent as LiquidationEventRow
from app.repositories.instrument import InstrumentRepository
from app.repositories.trading import TradingRepository
from app.scripts.seed import seed_default_user
from app.services.paper_engine import PaperTradingEngine
from app.worker import _sweep_liquidations

T0 = datetime(2026, 1, 1, 9, 0, tzinfo=UTC)
EXCHANGE = "gateio"
BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"

MAKER_FEE = Decimal("-0.0001")
TAKER_FEE = Decimal("0.00075")


def _instrument(symbol: str = BTC, *, max_leverage: int = 100) -> Instrument:
    base = symbol.split("/")[0]
    return Instrument(
        id=0, exchange=EXCHANGE, symbol=symbol, raw_symbol=f"{base}_USDT",
        contract_type=ContractType.LINEAR_PERP, base=base, quote="USDT", settle="USDT",
        tick_size=Decimal("0.1"), qty_step=Decimal("0.0001"), min_qty=Decimal("0.0001"),
        min_notional=Decimal(0), contract_size=Decimal("0.0001"), max_leverage=max_leverage,
        margin_model=MarginModel.RISK_LIMIT, margin_tiers=[],
        funding_interval_hours=8, status=InstrumentStatus.TRADING,
        listed_at=T0 - timedelta(days=365), delisted_at=None,
    )


async def _seed_symbol(session: AsyncSession, symbol: str = BTC, *, max_leverage: int = 100) -> int:
    ids = await InstrumentRepository(session).upsert_many([_instrument(symbol, max_leverage=max_leverage)])
    instrument_id = ids[symbol]
    tiers = [
        MarginTier(
            notional_floor=Decimal(0), notional_cap=Decimal(50_000_000),
            maintenance_margin_rate=Decimal("0.005"), maintenance_amount=Decimal(0), max_leverage=max_leverage,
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

    keys = (
        MARK_PRICE_KEY.format(exchange=EXCHANGE, symbol=BTC),
        LAST_TRADE_KEY.format(exchange=EXCHANGE, symbol=BTC),
        MARK_PRICE_KEY.format(exchange=EXCHANGE, symbol=ETH),
        LAST_TRADE_KEY.format(exchange=EXCHANGE, symbol=ETH),
    )
    await client.delete(*keys)
    yield client
    await client.delete(*keys)
    await client.aclose()


async def _set_mark_price(redis: Any, symbol: str, price: Decimal, ts: datetime) -> None:
    from app.services.realtime import MARK_PRICE_KEY

    await redis.hset(
        MARK_PRICE_KEY.format(exchange=EXCHANGE, symbol=symbol),
        mapping={
            "exchange": EXCHANGE, "symbol": symbol, "mark_price": str(price), "index_price": "",
            "ts": ts.isoformat(),
            # `ts` 是逻辑上的交易所时刻(测试用固定时间轴),`received_at` 必须是
            # **"刚刚"** —— 生产里它恒等于本地收到的那一刻,而
            # `paper_engine._current_price` 正是按它判断这条行情有多旧。
            # 写成同一个过去时刻,测的就是一条生产中不存在的路径。
            "received_at": datetime.now(UTC).isoformat(),
        },
    )


async def _open_leveraged_long(
    session: AsyncSession, real_redis: Any, symbol: str = BTC, *,
    wallet_balance: Decimal = Decimal(10_000), leverage: int = 50,
) -> tuple[AccountRow, PaperTradingEngine]:
    """**逐仓,不是全仓——刻意的,理由与 `test_paper_engine.py` 里同名注释

    一致。** 新仓位一律按 `DEFAULT_OPENING_LEVERAGE`(1x)开仓,全仓模式下
    "杠杆"只是展示字段,不影响账户实际抵押物——1x 开仓的全仓仓位数学上
    不可能被"腰斩"这种量级的价格波动强平(等于用全额资金抵押,亏光需要
    价格几乎归零)。钱包因此也从原来的 1000 提到 10000:1x 开仓 0.1 BTC
    @ 60000 需要 6000 保证金,1000 连开仓校验都过不了(代码审查发现修复
    `_validate_margin` 前用的是 `spec.max_leverage` 估算,1000 曾经能"通过",
    但那时账户其实已经保证金不足)。
    """
    await _set_mark_price(real_redis, symbol, Decimal(60000), T0)

    user = await seed_default_user(session)
    trading_repo = TradingRepository(session)
    account = await trading_repo.create_account(
        user_id=user.id, name="liq-sweep-test", settle_currency="USDT",
        wallet_balance=wallet_balance, margin_mode=MarginMode.ISOLATED,
        position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
    )
    await session.commit()

    engine = await PaperTradingEngine.create(
        account.id, InstrumentRepository(session), trading_repo, redis=real_redis
    )
    result = await engine.place_order(
        exchange=EXCHANGE, symbol=symbol, side=OrderSide.BUY, order_type=OrderType.MARKET,
        qty=Decimal("0.1"), ts=T0,
    )
    assert result.accepted, result.rejection
    leverage_change = await engine.set_leverage(symbol, leverage, T0)
    assert leverage_change.accepted, leverage_change.rejection
    return account, engine


class TestSweepLiquidations:
    async def test_a_price_collapse_triggers_real_liquidation(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        await _seed_symbol(db_session, max_leverage=100)
        account, _ = await _open_leveraged_long(db_session, real_redis, leverage=50)
        await _set_mark_price(real_redis, BTC, Decimal(30000), T0 + timedelta(minutes=1))  # 腰斩

        stats = await _sweep_liquidations(db_session, redis=real_redis, now=T0 + timedelta(minutes=1))

        assert stats == {"checked_accounts": 1, "liquidated_positions": 1, "skipped_accounts": 0}

        events = (
            await db_session.execute(
                select(LiquidationEventRow).where(LiquidationEventRow.account_id == account.id)
            )
        ).scalars().all()
        assert len(events) == 1, "强平必须留下审计记录"

    async def test_healthy_account_is_not_liquidated(self, db_session: AsyncSession, real_redis: Any) -> None:
        await _seed_symbol(db_session)
        account, _ = await _open_leveraged_long(db_session, real_redis, leverage=1)
        # 1x 杠杆,小幅波动不该触发强平。
        await _set_mark_price(real_redis, BTC, Decimal(59900), T0 + timedelta(minutes=1))

        stats = await _sweep_liquidations(db_session, redis=real_redis, now=T0 + timedelta(minutes=1))

        assert stats == {"checked_accounts": 1, "liquidated_positions": 0, "skipped_accounts": 0}
        events = (
            await db_session.execute(
                select(LiquidationEventRow).where(LiquidationEventRow.account_id == account.id)
            )
        ).scalars().all()
        assert events == []

    async def test_cross_margin_liquidation_uses_marks_from_all_held_symbols_not_a_partial_set(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """这是 `refresh_marks()` 存在的直接原因:全仓强平判定要看账户全部

        持仓的标记价。这里开两个仓位——BTC 健康、ETH 崩盘——如果扫描按合约
        顺序逐个调 `on_mark_price`(先判定 BTC 时 ETH 的标记价还没灌进去),
        第一次判定会在"账户里还有一个仓位完全不知道值多少钱"的不完整状态下
        跑,可能得出跟"两个仓位的标记价都已知"时不一样的结论。`_sweep_liquidations`
        必须保证判定发生在两个标记价都灌完之后。

        **直接写仓位记录,不走 `place_order`。** 新仓位一律按
        `DEFAULT_OPENING_LEVERAGE`(1x)开仓,全仓模式下这意味着"钱包必须
        覆盖全部持仓的名义价值之和才能开仓成功"——但 1x 开仓的全仓组合,
        数学上不可能被任何单个标的价格腰斩到强平(钱包本来就足额抵押了
        全部名义价值)。这条用例要测的是"扫描是否正确批量处理多个标的的
        标记价",不是"下单校验",所以直接构造一个已经存在的、真实会触发
        强平的持仓组合,跳过用不上的开仓路径。
        """
        btc_id = await _seed_symbol(db_session, BTC, max_leverage=100)
        eth_id = await _seed_symbol(db_session, ETH, max_leverage=100)
        await _set_mark_price(real_redis, BTC, Decimal(60000), T0)
        await _set_mark_price(real_redis, ETH, Decimal(3000), T0)

        from app.engine.position import Position as DomainPosition

        user = await seed_default_user(db_session)
        trading_repo = TradingRepository(db_session)
        account = await trading_repo.create_account(
            user_id=user.id, name="cross-margin-test", settle_currency="USDT",
            wallet_balance=Decimal(50), margin_mode=MarginMode.CROSS,
            position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
        )
        await trading_repo.upsert_position(
            account.id, btc_id, DomainPosition(symbol=BTC, qty=Decimal("0.001"), entry_price=Decimal(60000), leverage=5)
        )
        await trading_repo.upsert_position(
            account.id, eth_id, DomainPosition(symbol=ETH, qty=Decimal(1), entry_price=Decimal(3000), leverage=50)
        )
        await db_session.commit()

        # BTC 纹丝不动,ETH 腰斩至三分之一——1 ETH 的亏损(约 2000)远超
        # 50 的钱包,全仓权益必然被击穿。
        await _set_mark_price(real_redis, ETH, Decimal(1000), T0 + timedelta(minutes=1))

        stats = await _sweep_liquidations(db_session, redis=real_redis, now=T0 + timedelta(minutes=1))

        assert stats["checked_accounts"] == 1
        assert stats["liquidated_positions"] >= 1

    async def test_no_accounts_with_open_positions_checks_nothing(self, db_session: AsyncSession) -> None:
        stats = await _sweep_liquidations(db_session, redis=None, now=T0)
        assert stats == {"checked_accounts": 0, "liquidated_positions": 0, "skipped_accounts": 0}

    async def test_skips_account_with_no_available_mark_price(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        await _seed_symbol(db_session)
        await _open_leveraged_long(db_session, real_redis, leverage=50)
        from app.services.realtime import LAST_TRADE_KEY, MARK_PRICE_KEY

        await real_redis.delete(
            LAST_TRADE_KEY.format(exchange=EXCHANGE, symbol=BTC),
            MARK_PRICE_KEY.format(exchange=EXCHANGE, symbol=BTC),
        )

        stats = await _sweep_liquidations(db_session, redis=real_redis, now=T0 + timedelta(minutes=1))
        assert stats == {"checked_accounts": 0, "liquidated_positions": 0, "skipped_accounts": 1}, (
            "拿不到行情要**记一笔**再跳过 —— 停下来是对的,无声地停下来不对"
        )


class TestPartialMarksSkipTheAccount:
    """只拿到**部分**持仓合约的标记价时,整个账户这一轮跳过。

    **原先的守卫是"一个都拿不到才跳过"** —— 于是账户持 3 个仓、只拿到
    1 个价时,会拿着不完整的标记价集合去跑全仓强平判定。
    `PaperTradingEngine.refresh_marks` 的文档字符串写明了后果:`_marks`
    缺哪个合约,`account.py` 的风险计算就会**静默跳过**那个仓位对
    equity/维持保证金的贡献 —— 少算抵押物还是少算风险,判定结果都可能反过来。
    上面那条 `..._uses_marks_from_all_held_symbols_not_a_partial_set` 钉的是
    "灌完再判",这一条钉的是"灌不全就别判"。

    这个洞一直存在,但在 `paper_engine._current_price` 加上行情新鲜度检查
    之后更容易被踩到:陈旧的行情现在会返回 `None`,而不是拿旧价顶上。

    **方向选"跳过"不是"按现有的判"**:强平不可逆,而这个 cron 每分钟跑一次
    —— 该强平的晚一轮,代价有限;按错误的 equity 误杀一个健康账户,不可逆。
    """

    async def test_one_missing_symbol_skips_the_whole_account(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        from app.engine.position import Position as DomainPosition
        from app.services.realtime import LAST_TRADE_KEY, MARK_PRICE_KEY

        btc_id = await _seed_symbol(db_session, BTC, max_leverage=100)
        eth_id = await _seed_symbol(db_session, ETH, max_leverage=100)
        await _set_mark_price(real_redis, BTC, Decimal(60000), T0)
        await _set_mark_price(real_redis, ETH, Decimal(3000), T0)

        user = await seed_default_user(db_session)
        trading_repo = TradingRepository(db_session)
        account = await trading_repo.create_account(
            user_id=user.id, name="partial-marks-test", settle_currency="USDT",
            wallet_balance=Decimal(50), margin_mode=MarginMode.CROSS,
            position_mode=PositionMode.ONE_WAY, maker_fee=MAKER_FEE, taker_fee=TAKER_FEE,
        )
        await trading_repo.upsert_position(
            account.id, btc_id,
            DomainPosition(symbol=BTC, qty=Decimal("0.001"), entry_price=Decimal(60000), leverage=5),
        )
        # 这个仓位大到足以击穿 50 的钱包 —— 拿不完整的标记价去判,它会被强平。
        await trading_repo.upsert_position(
            account.id, eth_id,
            DomainPosition(symbol=ETH, qty=Decimal(1), entry_price=Decimal(3000), leverage=50),
        )
        await db_session.commit()

        # 只把 ETH 的行情抹掉:BTC 仍然拿得到价,所以"一个都拿不到"那条
        # 老守卫在这里**不会**触发。
        await real_redis.delete(
            LAST_TRADE_KEY.format(exchange=EXCHANGE, symbol=ETH),
            MARK_PRICE_KEY.format(exchange=EXCHANGE, symbol=ETH),
        )

        stats = await _sweep_liquidations(
            db_session, redis=real_redis, now=T0 + timedelta(minutes=1)
        )

        assert stats == {
            "checked_accounts": 0, "liquidated_positions": 0, "skipped_accounts": 1
        }, "缺一个持仓合约的价就该整个账户跳过,而不是拿剩下的去判"

        engine = await PaperTradingEngine.create(
            account.id, InstrumentRepository(db_session), trading_repo, redis=real_redis
        )
        held = {s for s, p in engine.account.positions.items() if not p.is_flat}
        assert held == {BTC, ETH}, (
            "两个仓位都该原样留着 —— 有任何一个被平掉,说明判定是在不完整的"
            f"标记价上跑的;实际剩下 {sorted(held)}"
        )
