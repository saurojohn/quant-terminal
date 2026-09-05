"""模拟盘引擎(Task 23)。

**不适用 AD-4 的 T+1 开盘价模型**——这是本文件与 `test_kernel_matching.py`
(回测撮合)最根本的区别,`TestPlaceOrder`/`TestOnTrade` 里反复钉住"当笔
成交、没有下一根 bar 可等"这条断言。

`TestRestartRecovery` 是本任务验收里最关键的一组:重启用真的重新
`PaperTradingEngine.create()` 一次模拟,而不是断言"代码理论上应该没问题"。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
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
from app.repositories.instrument import InstrumentRepository
from app.repositories.trading import TradingRepository
from app.scripts.seed import seed_default_user
from app.services.paper_engine import DEFAULT_OPENING_LEVERAGE, PaperTradingEngine

T0 = datetime(2026, 1, 1, tzinfo=UTC)
EXCHANGE = "gateio"
BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"

MAKER_FEE = Decimal("-0.0001")
TAKER_FEE = Decimal("0.00075")


def make_instrument(symbol: str = BTC, *, max_leverage: int = 100) -> Instrument:
    base = symbol.split("/")[0]
    return Instrument(
        id=0,
        exchange=EXCHANGE,
        symbol=symbol,
        raw_symbol=f"{base}_USDT",
        contract_type=ContractType.LINEAR_PERP,
        base=base,
        quote="USDT",
        settle="USDT",
        tick_size=Decimal("0.1"),
        qty_step=Decimal("0.0001"),
        min_qty=Decimal("0.0001"),
        min_notional=Decimal(0),
        contract_size=Decimal("0.0001"),
        max_leverage=max_leverage,
        margin_model=MarginModel.RISK_LIMIT,
        margin_tiers=[],
        funding_interval_hours=8,
        status=InstrumentStatus.TRADING,
        listed_at=T0 - timedelta(days=365),
        delisted_at=None,
    )


def make_tiers() -> list[MarginTier]:
    return [
        MarginTier(
            notional_floor=Decimal(0),
            notional_cap=Decimal(50_000_000),
            maintenance_margin_rate=Decimal("0.005"),
            maintenance_amount=Decimal(0),
            max_leverage=100,
        )
    ]


async def _seed_symbol(session: AsyncSession, symbol: str = BTC, *, max_leverage: int = 100) -> int:
    ids = await InstrumentRepository(session).upsert_many([make_instrument(symbol, max_leverage=max_leverage)])
    instrument_id = ids[symbol]
    await InstrumentRepository(session).upsert_margin_tiers(instrument_id, make_tiers())
    return instrument_id


async def _make_engine(
    session: AsyncSession,
    *,
    wallet_balance: Decimal = Decimal(100_000),
    redis: Any = None,
    margin_mode: MarginMode = MarginMode.CROSS,
) -> tuple[PaperTradingEngine, int]:
    user = await seed_default_user(session)
    trading_repo = TradingRepository(session)
    account = await trading_repo.create_account(
        user_id=user.id,
        name="test",
        settle_currency="USDT",
        wallet_balance=wallet_balance,
        margin_mode=margin_mode,
        position_mode=PositionMode.ONE_WAY,
        maker_fee=MAKER_FEE,
        taker_fee=TAKER_FEE,
    )
    await session.commit()
    engine = await PaperTradingEngine.create(
        account.id, InstrumentRepository(session), trading_repo, redis=redis
    )
    return engine, account.id


class TestPlaceOrder:
    async def test_market_order_fills_immediately_no_t1_delay(self, db_session: AsyncSession) -> None:
        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session)
        await engine.on_mark_price(BTC, Decimal(60000), T0)

        result = await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )

        assert result.accepted
        assert result.fill is not None and result.fill.filled
        assert result.fill.fill_price == Decimal(60000)
        position = engine.account.position(BTC)
        assert position is not None and position.qty == Decimal("0.1")

    async def test_marketable_limit_order_fills_as_taker_on_submission(
        self, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session)
        await engine.on_mark_price(BTC, Decimal(60000), T0)

        result = await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.LIMIT,
            qty=Decimal("0.1"), price=Decimal(61000), ts=T0,
        )
        assert result.fill is not None
        assert result.fill.filled
        assert result.fill.is_maker is False

    async def test_non_marketable_limit_order_rests(self, db_session: AsyncSession) -> None:
        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session)
        await engine.on_mark_price(BTC, Decimal(60000), T0)

        result = await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.LIMIT,
            qty=Decimal("0.1"), price=Decimal(59000), ts=T0,
        )
        assert result.accepted
        assert result.fill is not None and result.fill.resting
        assert engine.account.position(BTC) is None, "挂单不该立刻开出仓位"

    async def test_rejected_order_leaves_no_trace_in_the_account(self, db_session: AsyncSession) -> None:
        """反例:第一版这里有个真实 bug——校验前就把占位仓位写进了
        `self.account`,校验失败也不回滚,账户里凭空多出一条不存在的持仓。
        """
        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session, wallet_balance=Decimal(10))
        await engine.on_mark_price(BTC, Decimal(60000), T0)

        result = await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal(10), ts=T0,  # 10 万美金名义价值,10 美金钱包,必然保证金不足
        )

        assert not result.accepted
        assert result.rejection is not None
        assert engine.account.position(BTC) is None, "校验失败不该在账户里留下任何占位仓位"
        assert BTC not in engine.account.positions

    async def test_unknown_symbol_raises(self, db_session: AsyncSession) -> None:
        from app.services.paper_engine import UnknownSymbolError

        engine, _ = await _make_engine(db_session)
        with pytest.raises(UnknownSymbolError):
            await engine.place_order(
                exchange=EXCHANGE, symbol="DOES_NOT/EXIST:USDT", side=OrderSide.BUY,
                order_type=OrderType.MARKET, qty=Decimal(1), ts=T0,
            )

    async def test_no_market_data_yet_is_rejected_with_a_clear_reason(
        self, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session)
        # 没有先调用 on_mark_price/on_trade,引擎不知道任何价格。
        result = await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )
        assert not result.accepted
        assert result.rejection is not None and result.rejection.code == "no_market_data"

    async def test_new_position_opens_at_the_default_leverage_not_the_exchange_maximum(
        self, db_session: AsyncSession
    ) -> None:
        """呼应 Task 21 finding #3:开仓不该隐式吃满交易所上限(这里是 100x)。"""
        await _seed_symbol(db_session, max_leverage=100)
        engine, _ = await _make_engine(db_session)
        await engine.on_mark_price(BTC, Decimal(60000), T0)

        await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )
        position = engine.account.position(BTC)
        assert position is not None
        assert position.leverage == DEFAULT_OPENING_LEVERAGE
        assert position.leverage != 100


class TestPreviewOrder:
    """`preview_order`(Task 24.5,给下单面板用)只读推演,`self.account`
    自始至终不该变——每条测试都顺带断言这一点,不是只测返回值。
    """

    async def test_does_not_mutate_the_account(self, db_session: AsyncSession) -> None:
        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session)
        await engine.on_mark_price(BTC, Decimal(60000), T0)
        before = engine.account

        await engine.preview_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"),
        )
        assert engine.account is before
        assert engine.account.position(BTC) is None

    async def test_matches_placing_the_same_order_for_real(self, db_session: AsyncSession) -> None:
        """预估的强平价必须与真的下单之后 `positions()` 报出来的一致——
        不然这只是一个自说自话的数字,对用户没有意义。
        """
        await _seed_symbol(db_session)
        # 钱包要覆盖 0.1 BTC @ 60000 在 `DEFAULT_OPENING_LEVERAGE`(1x,新仓位
        # 实际开仓杠杆)下的所需保证金(6000)——这不是随便挑的余量,是代码
        # 审查发现修复后校验变严格的直接后果:修复前 `_validate_margin` 对
        # 无持仓订单错误地按 `spec.max_leverage`(100x)估算所需保证金,
        # 1000 的钱包能通过校验,但真的开仓后(1x 杠杆)其实早已保证金不足;
        # 修复后校验正确反映真实开仓杠杆,1000 的钱包会被正确拒绝。
        engine, _ = await _make_engine(db_session, wallet_balance=Decimal(10000))
        await engine.on_mark_price(BTC, Decimal(60000), T0)

        preview = await engine.preview_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"),
        )
        assert preview.accepted, preview.rejection
        assert preview.required_margin is not None

        result = await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )
        assert result.accepted
        [position] = await engine.positions()
        assert position.liquidation_price == preview.liquidation_price

    async def test_rejects_with_the_same_reason_as_place_order(self, db_session: AsyncSession) -> None:
        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session, wallet_balance=Decimal(10))
        await engine.on_mark_price(BTC, Decimal(60000), T0)

        preview = await engine.preview_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal(10),
        )
        assert not preview.accepted
        assert preview.rejection is not None
        assert preview.required_margin is None
        assert preview.liquidation_price is None

    async def test_no_market_data_is_rejected(self, db_session: AsyncSession) -> None:
        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session)
        preview = await engine.preview_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"),
        )
        assert not preview.accepted
        assert preview.rejection is not None and preview.rejection.code == "no_market_data"


class TestOnTrade:
    async def test_resting_limit_order_fills_as_maker_at_the_limit_price_not_the_touching_price(
        self, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session)
        await engine.on_mark_price(BTC, Decimal(60000), T0)
        await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.LIMIT,
            qty=Decimal("0.1"), price=Decimal(59000), ts=T0,
        )
        assert engine.account.position(BTC) is None

        await engine.on_trade(BTC, Decimal(58900), T0 + timedelta(seconds=1))

        position = engine.account.position(BTC)
        assert position is not None
        assert position.entry_price == Decimal(59000), "挂单成交价是挂单价,不是触及那一刻的价格"

    async def test_stop_market_order_triggers_on_a_later_tick(self, db_session: AsyncSession) -> None:
        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session)
        await engine.on_mark_price(BTC, Decimal(60000), T0)
        # 先开一个多头仓位,再挂止损卖单。
        await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )
        await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.SELL, order_type=OrderType.STOP_MARKET,
            qty=Decimal("0.1"), stop_price=Decimal(58000), reduce_only=True, ts=T0,
        )

        await engine.on_trade(BTC, Decimal(59000), T0 + timedelta(seconds=1))
        assert engine.account.position(BTC) is not None, "触发价还没到,止损不该动"

        await engine.on_trade(BTC, Decimal(57900), T0 + timedelta(seconds=2))
        position = engine.account.position(BTC)
        assert position is None or position.is_flat, "跌破止损价后应当平仓"

    async def test_untouched_resting_order_stays_on_the_book(self, db_session: AsyncSession) -> None:
        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session)
        await engine.on_mark_price(BTC, Decimal(60000), T0)
        await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.LIMIT,
            qty=Decimal("0.1"), price=Decimal(50000), ts=T0,
        )

        await engine.on_trade(BTC, Decimal(59900), T0 + timedelta(seconds=1))
        assert engine.account.position(BTC) is None
        assert engine._pending_by_symbol[BTC], "远离限价的行情不该触发成交"


class TestLiquidation:
    async def test_healthy_account_is_not_liquidated(self, db_session: AsyncSession) -> None:
        """反例先行:证明强平检测器在健康账户上确实不触发,不是随便什么
        价格更新都会误报。"""
        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session)
        await engine.on_mark_price(BTC, Decimal(60000), T0)
        await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.01"), ts=T0,  # 1x 杠杆,仓位相对 10 万钱包很小
        )

        await engine.on_mark_price(BTC, Decimal(59900), T0 + timedelta(seconds=1))
        position = engine.account.position(BTC)
        assert position is not None and not position.is_flat

    async def test_price_collapse_triggers_liquidation_and_cancels_resting_orders(
        self, db_session: AsyncSession
    ) -> None:
        """**换成逐仓,不是全仓,而且是刻意的——不是随手改的测试细节。**

        新仓位一律按 `DEFAULT_OPENING_LEVERAGE`(1x)开仓,`set_leverage` 只能
        在开仓**之后**调用(见 `app/engine/account.py::set_leverage` 的
        `无持仓,无法调整杠杆` 校验)。全仓模式下"杠杆"只是个展示字段,不
        改变账户的实际抵押物(是否强平只看权益 vs 维持保证金,与 leverage
        字段无关)——1x 开仓的全仓仓位,数学上不可能被"腰斩"这种量级的
        价格波动强平(0.1 BTC @ 60000 用 1x 开仓,等于拿 6000 USDT 全额
        抵押 6000 USDT 的名义价值,亏光需要价格几乎归零)。这正是代码审查
        发现修复前这条用例能通过的真正原因:`_validate_margin` 当时错误地
        用 `spec.max_leverage`(100x)估算所需保证金,1000 的钱包"看起来"
        够,但真实开仓杠杆是 1x,账户在开仓那一刻就已经保证金不足——测试
        能通过不是因为强平逻辑对,是因为验证逻辑错着放行了一个本不该被
        允许开出来的仓位。逐仓模式下 `isolated_margin` 会在 `set_leverage`
        时真的按新杠杆重新分配(释放多余保证金回钱包),用小额保证金撑起
        大仓位才是"高杠杆更容易被强平"这件事在这个引擎里的真实实现方式。
        """
        await _seed_symbol(db_session, max_leverage=100)
        engine, account_id = await _make_engine(
            db_session, wallet_balance=Decimal(10000), margin_mode=MarginMode.ISOLATED
        )
        await engine.on_mark_price(BTC, Decimal(60000), T0)
        opened = await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )
        assert opened.accepted, opened.rejection
        # 逐仓保证金按 AD-9 自动重定靶到 notional/leverage(120 = 6000/50),
        # 释放出来的差额回到钱包——仓位现在只有很薄一层保证金撑着。
        leverage_change = await engine.set_leverage(BTC, 50, T0)
        assert leverage_change.accepted, leverage_change.rejection
        # 挂一个止盈单,强平之后它应当被自动撤掉。
        await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.SELL, order_type=OrderType.LIMIT,
            qty=Decimal("0.1"), price=Decimal(70000), reduce_only=True, ts=T0,
        )
        assert engine._pending_by_symbol.get(BTC)

        await engine.on_mark_price(BTC, Decimal(30000), T0 + timedelta(seconds=1))  # 腰斩

        position = engine.account.position(BTC)
        assert position is None or position.is_flat, "应当已被强平平仓"
        assert not engine._pending_by_symbol.get(BTC), "强平后遗留的挂单应当被撤销"

        from sqlalchemy import select

        from app.models.account import LiquidationEvent as LiquidationEventRow

        result = await db_session.execute(
            select(LiquidationEventRow).where(LiquidationEventRow.account_id == account_id)
        )
        assert result.scalars().first() is not None, "强平必须留下审计记录"

    async def test_on_mark_price_called_sequentially_on_a_fresh_engine_can_false_positive(
        self, db_session: AsyncSession
    ) -> None:
        """反例:证明"用一个刚 `create()` 出来的无状态引擎、按合约顺序逐个调
        `on_mark_price`"这个看似无害的写法真的会算错——不是假设性风险。

        构造一个全仓账户:BTC 亏损很惨(单看它自己,连同钱包都已经资不抵债),
        ETH 浮盈很多(把 BTC 的亏损倒贴回来,账户整体其实很健康)。用一个
        全新引擎先调 `on_mark_price(BTC, ...)`——此时 `_marks` 里还没有 ETH
        的价格,`liquidate()` 会把 ETH 整个仓位从权益和维持保证金里都排除掉
        (`app/engine/account.py` 对缺失标记价的既有行为),判定退化成"只看
        BTC 这一个仓位健不健康",于是被误判强平——尽管把 ETH 也算进去,账户
        根本没有触发强平的理由。这正是 `refresh_marks()`(见下一条用例)存在
        的原因。
        """
        btc_id = await _seed_symbol(db_session, BTC, max_leverage=100)
        eth_id = await _seed_symbol(db_session, ETH, max_leverage=100)

        # 直接写仓位记录,不走 `place_order`——开仓时的保证金校验用的是
        # `DEFAULT_OPENING_LEVERAGE`(1x),要求的初始保证金等于满额名义
        # 价值,和这里想构造的"小钱包、高杠杆已持仓"场景对不上,属于另一个
        # 已知问题(见本次代码审查里 `_validate_margin` 的发现),不是这条
        # 用例要测的东西。这里只关心持仓已经存在之后,强平判定对"标记价
        # 集合不完整"这件事算不算得对。
        from app.engine.position import Position as DomainPosition

        _, account_id = await _make_engine(db_session, wallet_balance=Decimal(50))
        trading_repo = TradingRepository(db_session)
        await trading_repo.upsert_position(
            account_id, btc_id, DomainPosition(symbol=BTC, qty=Decimal("0.01"), entry_price=Decimal(60000), leverage=50)
        )
        await trading_repo.upsert_position(
            account_id, eth_id, DomainPosition(symbol=ETH, qty=Decimal(1), entry_price=Decimal(1000), leverage=50)
        )
        await db_session.commit()

        # 独立算一遍这组数字确实构造出了"分开看会误判、合起来看很健康"的
        # 局面,不是凭感觉挑的价格:
        # BTC 单独:权益 = 50 + 0.01×(30000−60000) = 50 − 300 = −250,
        #           维持保证金 = 30000×0.01×0.005 = 1.5 —— 权益 << 维持保证金,插判为应强平。
        # BTC+ETH 合并:权益 = 50 − 300 + 1×(4000−1000) = 2750,
        #           维持保证金 = 1.5 + 4000×0.005 = 21.5 —— 权益 >> 维持保证金,健康。
        fresh = await PaperTradingEngine.create(
            account_id, InstrumentRepository(db_session), TradingRepository(db_session)
        )
        await fresh.on_mark_price(BTC, Decimal(30000), T0 + timedelta(minutes=1))

        position = fresh.account.position(BTC)
        assert position is None or position.is_flat, (
            "复现了预期中的 bug:引擎在只知道 BTC 标记价、还不知道 ETH 浮盈的"
            "情况下被误判强平——这条断言证明问题真实存在,不是臆测"
        )

    async def test_refresh_marks_batches_before_checking_avoiding_the_false_positive(
        self, db_session: AsyncSession
    ) -> None:
        """与上一条用例完全相同的场景,唯一区别是用 `refresh_marks()` 一次性
        灌入两个合约的标记价——账户应当保持健康,不被误判强平。这就是
        `app/worker.py::_sweep_liquidations` 改用 `refresh_marks()` 而不是
        逐个合约调 `on_mark_price()` 的原因。
        """
        btc_id = await _seed_symbol(db_session, BTC, max_leverage=100)
        eth_id = await _seed_symbol(db_session, ETH, max_leverage=100)

        from app.engine.position import Position as DomainPosition

        _, account_id = await _make_engine(db_session, wallet_balance=Decimal(50))
        trading_repo = TradingRepository(db_session)
        await trading_repo.upsert_position(
            account_id, btc_id, DomainPosition(symbol=BTC, qty=Decimal("0.01"), entry_price=Decimal(60000), leverage=50)
        )
        await trading_repo.upsert_position(
            account_id, eth_id, DomainPosition(symbol=ETH, qty=Decimal(1), entry_price=Decimal(1000), leverage=50)
        )
        await db_session.commit()

        fresh = await PaperTradingEngine.create(
            account_id, InstrumentRepository(db_session), TradingRepository(db_session)
        )
        await fresh.refresh_marks(
            {BTC: Decimal(30000), ETH: Decimal(4000)}, T0 + timedelta(minutes=1)
        )

        btc_position = fresh.account.position(BTC)
        eth_position = fresh.account.position(ETH)
        assert btc_position is not None and not btc_position.is_flat
        assert eth_position is not None and not eth_position.is_flat


class TestFunding:
    async def test_settles_into_wallet_balance_and_position(self, db_session: AsyncSession) -> None:
        await _seed_symbol(db_session)
        engine, account_id = await _make_engine(db_session)
        await engine.on_mark_price(BTC, Decimal(100), T0)
        await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal(10), ts=T0,
        )
        wallet_before = engine.account.wallet_balance

        await engine.on_funding(BTC, Decimal("0.001"), Decimal(100), T0 + timedelta(hours=8))

        # 多头在正费率下支付:10 × 100 × 0.001 = 1
        assert engine.account.wallet_balance == wallet_before - Decimal(1)
        position = engine.account.position(BTC)
        assert position is not None and position.cum_funding == Decimal(-1)

        from sqlalchemy import select

        from app.models.account import FundingPayment as FundingPaymentRow

        result = await db_session.execute(
            select(FundingPaymentRow).where(FundingPaymentRow.account_id == account_id)
        )
        assert result.scalars().first() is not None

    async def test_no_position_is_a_no_op(self, db_session: AsyncSession) -> None:
        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session)
        # 不应该抛异常,也不应该凭空创建持仓。
        await engine.on_funding(BTC, Decimal("0.001"), Decimal(100), T0)
        assert engine.account.position(BTC) is None

    async def test_same_slot_settled_twice_does_not_double_charge_or_raise(
        self, db_session: AsyncSession
    ) -> None:
        """代码审查发现:`record_funding_payment` 曾经是普通 INSERT,幂等性
        只靠调用方先查 `funding_payment_exists` 再插——这是一个 check-then-act
        竞态窗口,多个 arq worker 副本(或未来重新接上的 `PaperTradingDriver`)
        并发结算同一槽位时会撞复合主键抛 `IntegrityError`,并中断整个扫描
        批次。这里不模拟真正的并发(没有必要,也没法可靠复现时序),直接
        对同一个 `(symbol, ts)` 槽位调用两次 `on_funding`——这正是竞态发生
        时两条并发路径各自会做的事:两边都判断"这个槽位还没结算过",都算出
        同一笔资金费,都尝试插入。断言:第二次调用不抛异常,钱包只被扣一次,
        `funding_payments` 表里这个槽位只有一行。
        """
        await _seed_symbol(db_session)
        engine, account_id = await _make_engine(db_session)
        await engine.on_mark_price(BTC, Decimal(100), T0)
        await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal(10), ts=T0,
        )
        wallet_before = engine.account.wallet_balance
        slot = T0 + timedelta(hours=8)

        await engine.on_funding(BTC, Decimal("0.001"), Decimal(100), slot)
        await engine.on_funding(BTC, Decimal("0.001"), Decimal(100), slot)

        assert engine.account.wallet_balance == wallet_before - Decimal(1)

        from sqlalchemy import select

        from app.models.account import FundingPayment as FundingPaymentRow

        result = await db_session.execute(
            select(FundingPaymentRow).where(FundingPaymentRow.account_id == account_id)
        )
        assert len(result.scalars().all()) == 1


class TestSetLeverage:
    async def test_adjusts_an_existing_position(self, db_session: AsyncSession) -> None:
        await _seed_symbol(db_session, max_leverage=100)
        engine, _ = await _make_engine(db_session)
        await engine.on_mark_price(BTC, Decimal(60000), T0)
        await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.01"), ts=T0,
        )

        result = await engine.set_leverage(BTC, 5, T0)
        assert result.accepted
        position = engine.account.position(BTC)
        assert position is not None and position.leverage == 5

    async def test_rejected_when_there_is_no_position(self, db_session: AsyncSession) -> None:
        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session)
        result = await engine.set_leverage(BTC, 5, T0)
        assert not result.accepted
        assert result.rejection is not None

    async def test_isolated_leverage_change_works_on_a_freshly_rebuilt_stateless_engine(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """**这是一个真实生产 bug 的回归测试,不是防御性加固。** 逐仓改杠杆
        需要标记价才能重新分配 `isolated_margin`(见 `app/engine/account.py::
        set_leverage`),但修复前 `PaperTradingEngine.set_leverage` 只读内存
        缓存 `_marks`——REST 层每次请求都无状态重建引擎(Task 24),`_marks`
        永远是空的,`PATCH /leverage` 对任何逐仓账户在真实部署里都会**每次
        必然失败**,不管交易所行情有没有数据。这里刻意不复用同一个 `engine`
        对象去开仓再调杠杆(那样 `_marks` 会因为开仓时调用过 `on_mark_price`
        而"恰好"是热的,掩盖问题)——开仓用一个引擎实例,调杠杆时重新
        `create()` 一个全新引擎,精确复现 REST 请求之间真的不共享状态这件事。
        """
        from app.services.realtime import MARK_PRICE_KEY

        await _seed_symbol(db_session, max_leverage=100)
        opener, account_id = await _make_engine(
            db_session, wallet_balance=Decimal(100_000), redis=real_redis, margin_mode=MarginMode.ISOLATED
        )
        await opener.on_mark_price(BTC, Decimal(60000), T0)
        opened = await opener.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )
        assert opened.accepted, opened.rejection

        await real_redis.hset(
            MARK_PRICE_KEY.format(exchange=EXCHANGE, symbol=BTC),
            mapping={
                "exchange": EXCHANGE, "symbol": BTC, "mark_price": "60000", "index_price": "",
                "ts": T0.isoformat(), "received_at": datetime.now(UTC).isoformat(),
            },
        )

        fresh = await PaperTradingEngine.create(
            account_id, InstrumentRepository(db_session), TradingRepository(db_session), redis=real_redis
        )
        result = await fresh.set_leverage(BTC, 50, T0)
        assert result.accepted, result.rejection
        position = fresh.account.position(BTC)
        assert position is not None and position.leverage == 50
        # 逐仓保证金真的按新杠杆重新分配了(notional/leverage = 6000/50 = 120),
        # 不是只改了个数字——这是 `kernel_set_leverage` 的既有行为,这里
        # 顺带确认标记价兜底生效后,这条既有行为在无状态重建的引擎上依然成立。
        assert position.isolated_margin == Decimal(120)


class TestRestartRecovery:
    """服务重启 = 重新 `PaperTradingEngine.create()`。这组测试真的构造第二个
    引擎实例(不是断言"代码看起来应该没问题"),证明状态确实从数据库里
    完整地拼了回来。
    """

    async def test_position_and_wallet_balance_survive_a_restart(
        self, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session)
        engine, account_id = await _make_engine(db_session)
        await engine.on_mark_price(BTC, Decimal(60000), T0)
        await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )
        wallet_after_fill = engine.account.wallet_balance

        restarted = await PaperTradingEngine.create(
            account_id, InstrumentRepository(db_session), TradingRepository(db_session)
        )

        assert restarted.account.wallet_balance == wallet_after_fill
        position = restarted.account.position(BTC)
        assert position is not None
        assert position.qty == Decimal("0.1")
        assert position.entry_price == Decimal(60000)

    async def test_pending_order_survives_a_restart_and_still_fills_on_a_later_tick(
        self, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session)
        engine, account_id = await _make_engine(db_session)
        await engine.on_mark_price(BTC, Decimal(60000), T0)
        await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.LIMIT,
            qty=Decimal("0.1"), price=Decimal(59000), ts=T0,
        )

        restarted = await PaperTradingEngine.create(
            account_id, InstrumentRepository(db_session), TradingRepository(db_session)
        )
        assert restarted._pending_by_symbol.get(BTC), "挂单必须在重启后仍然存在"

        await restarted.on_trade(BTC, Decimal(58900), T0 + timedelta(hours=1))
        position = restarted.account.position(BTC)
        assert position is not None and position.entry_price == Decimal(59000)

    async def test_leverage_change_survives_a_restart(self, db_session: AsyncSession) -> None:
        await _seed_symbol(db_session, max_leverage=100)
        engine, account_id = await _make_engine(db_session)
        await engine.on_mark_price(BTC, Decimal(60000), T0)
        await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.01"), ts=T0,
        )
        await engine.set_leverage(BTC, 7, T0)

        restarted = await PaperTradingEngine.create(
            account_id, InstrumentRepository(db_session), TradingRepository(db_session)
        )
        position = restarted.account.position(BTC)
        assert position is not None and position.leverage == 7

    async def test_a_fully_flat_account_restarts_with_no_positions(
        self, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session)
        engine, account_id = await _make_engine(db_session)
        restarted = await PaperTradingEngine.create(
            account_id, InstrumentRepository(db_session), TradingRepository(db_session)
        )
        assert restarted.account.positions == {}
        assert restarted.account.wallet_balance == engine.account.wallet_balance


class TestPositionsQuery:
    """`PaperTradingEngine.positions()`(Task 24)只是把已经单独测试过的
    `account_liquidation_prices`/`margin_ratio` 接起来——这里验证的是接线
    本身,不是重新验证那两个函数的公式(那是 `test_kernel_liquidation.py`/
    `test_kernel_account.py` 的职责)。
    """

    async def test_flat_positions_are_excluded(self, db_session: AsyncSession) -> None:
        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session)
        await engine.on_mark_price(BTC, Decimal(60000), T0)
        result = await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )
        assert result.accepted
        # 立刻反手平掉——账户里会留一条 qty=0 的记录,不该出现在查询结果里。
        await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.SELL, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0, reduce_only=True,
        )
        assert await engine.positions() == []

    async def test_cross_mode_reports_the_same_margin_ratio_for_every_position(
        self, db_session: AsyncSession
    ) -> None:
        from app.engine.account import margin_ratio as kernel_margin_ratio

        await _seed_symbol(db_session, BTC)
        await _seed_symbol(db_session, ETH)
        engine, _ = await _make_engine(db_session, margin_mode=MarginMode.CROSS)
        await engine.on_mark_price(BTC, Decimal(60000), T0)
        await engine.on_mark_price(ETH, Decimal(3000), T0)
        await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )
        await engine.place_order(
            exchange=EXCHANGE, symbol=ETH, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal(1), ts=T0,
        )

        views = await engine.positions()
        assert {v.symbol for v in views} == {BTC, ETH}
        expected_ratio = kernel_margin_ratio(
            engine.account, engine._specs, {BTC: Decimal(60000), ETH: Decimal(3000)}
        )
        assert expected_ratio is not None
        assert all(v.margin_ratio == expected_ratio for v in views)

    async def test_liquidation_price_matches_the_kernel_calculation(
        self, db_session: AsyncSession
    ) -> None:
        from app.engine.liquidation import account_liquidation_prices

        # 逐仓,不是全仓——理由与 `test_price_collapse_triggers_liquidation_
        # and_cancels_resting_orders` 完全一样:全仓下"杠杆"只是展示字段,
        # 用一个能覆盖 1x 开仓保证金(6000)的钱包背仓位,强平价必然无解
        # (钱包本身就是近乎全额抵押)。逐仓下 `set_leverage` 会真的把
        # `isolated_margin` 重定靶到 notional/leverage,只用一层薄保证金
        # 撑仓位,强平价才会落在有限区间内。
        await _seed_symbol(db_session)
        engine, _ = await _make_engine(
            db_session, wallet_balance=Decimal(10000), margin_mode=MarginMode.ISOLATED
        )
        await engine.on_mark_price(BTC, Decimal(60000), T0)
        opened = await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )
        assert opened.accepted, opened.rejection
        leverage_change = await engine.set_leverage(BTC, 50, T0)
        assert leverage_change.accepted, leverage_change.rejection

        views = await engine.positions()
        assert len(views) == 1
        expected = account_liquidation_prices(engine.account, engine._specs, {BTC: Decimal(60000)})
        assert views[0].liquidation_price == expected[BTC]
        assert views[0].liquidation_price is not None

    async def test_warns_when_a_held_position_has_no_mark_data(
        self, db_session: AsyncSession, caplog: pytest.LogCaptureFixture
    ) -> None:
        """代码审查发现:`equity`/`used_margin`/`total_maintenance_margin`
        对缺标记价的持仓是静默排除的——这条测试证明 `positions()` 真的把
        这件事记进日志了,不是只加了个没人调用的辅助函数。清空内存缓存
        并断掉 Redis 是为了确定性地制造"查不到价"的场景,不依赖共享的
        真实 dev Redis 里当时恰好有没有这个 symbol 的价格。
        """
        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session)
        await engine.on_mark_price(BTC, Decimal(60000), T0)
        opened = await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )
        assert opened.accepted, opened.rejection

        engine._marks.clear()
        engine._last_trade.clear()
        engine._redis = None

        with caplog.at_level("WARNING"):
            views = await engine.positions()
        assert views[0].mark_price is None
        assert any(BTC in record.message for record in caplog.records)

    async def test_isolated_mode_allocates_margin_on_open(self, db_session: AsyncSession) -> None:
        """曾经的已知缺口,现已修复(AD-9,`apply_fill_to_account`)——逐仓
        开仓时 `isolated_margin` 应该等于 `notional / leverage`,`margin_ratio`
        也该是一个真实数字而不是 None。0.1 BTC @ 60000,默认杠杆 1x →
        名义 6000,独立保证金 6000。
        """
        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session, margin_mode=MarginMode.ISOLATED)
        await engine.on_mark_price(BTC, Decimal(60000), T0)
        result = await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )
        assert result.accepted

        views = await engine.positions()
        assert len(views) == 1
        assert views[0].isolated_margin == Decimal(6000)
        assert views[0].margin_ratio is not None

    async def test_position_with_no_market_data_reports_none_for_derived_fields(
        self, db_session: AsyncSession
    ) -> None:
        await _seed_symbol(db_session)
        engine, account_id = await _make_engine(db_session)
        await engine.on_mark_price(BTC, Decimal(60000), T0)
        await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )

        # 模拟"无状态"的下一次 API 请求:全新引擎,没有 Redis,取不到任何价格。
        restarted = await PaperTradingEngine.create(
            account_id, InstrumentRepository(db_session), TradingRepository(db_session)
        )
        views = await restarted.positions()
        assert len(views) == 1
        view = views[0]
        assert view.qty == Decimal("0.1")
        assert view.mark_price is None
        assert view.unrealized_pnl is None
        assert view.liquidation_price is None
        assert view.margin_ratio is None


class TestAccountOverview:
    async def test_flat_account_has_no_margin_ratio(self, db_session: AsyncSession) -> None:
        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session, wallet_balance=Decimal(50_000))
        snapshot = await engine.account_overview()
        assert snapshot.equity == Decimal(50_000)
        assert snapshot.used_margin == 0
        assert snapshot.available_margin == Decimal(50_000)
        assert snapshot.margin_ratio is None

    async def test_matches_independently_called_kernel_functions(
        self, db_session: AsyncSession
    ) -> None:
        from app.engine.account import available_margin as kernel_available_margin
        from app.engine.account import equity as kernel_equity
        from app.engine.account import margin_ratio as kernel_margin_ratio
        from app.engine.account import used_margin as kernel_used_margin

        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session)
        await engine.on_mark_price(BTC, Decimal(60000), T0)
        await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )

        snapshot = await engine.account_overview()
        marks = {BTC: Decimal(60000)}
        assert snapshot.equity == kernel_equity(engine.account, engine._specs, marks)
        assert snapshot.available_margin == kernel_available_margin(engine.account, engine._specs, marks)
        assert snapshot.used_margin == kernel_used_margin(engine.account, engine._specs, marks)
        assert snapshot.margin_ratio == kernel_margin_ratio(engine.account, engine._specs, marks)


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

    # 真实 Redis 是跨测试共享的持久状态——上一条用例写的 last_trade/mark_price
    # 哈希不会自己消失,不清理就会让下一条用例读到"别人"的价格。
    keys = (LAST_TRADE_KEY.format(exchange=EXCHANGE, symbol=BTC), MARK_PRICE_KEY.format(exchange=EXCHANGE, symbol=BTC))
    await client.delete(*keys)
    yield client
    await client.delete(*keys)
    await client.aclose()


class TestStatelessPriceFallback:
    """Task 24 的前提:API 每次请求都重新 `create()` 一个引擎,`_marks`/
    `_last_trade` 因此总是空的——`_current_price` 必须能回 Redis 现取。
    """

    async def test_falls_back_to_the_last_trade_hash_when_nothing_is_cached(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        from app.services.realtime import LAST_TRADE_KEY

        await _seed_symbol(db_session)
        await real_redis.hset(
            LAST_TRADE_KEY.format(exchange=EXCHANGE, symbol=BTC),
            mapping={
                "exchange": EXCHANGE, "symbol": BTC, "price": "60123.4", "qty": "1",
                "ts": T0.isoformat(),
                # 必须是"刚刚":`_current_price` 按 `received_at` 判新鲜度,
                # 播一个固定的过去时刻,测的就是一条生产中不存在的路径。
                "received_at": datetime.now(UTC).isoformat(),
            },
        )
        engine, _ = await _make_engine(db_session, redis=real_redis)
        # 全新引擎,没调用过 on_mark_price/on_trade——_marks/_last_trade 都是空的。

        result = await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )
        assert result.accepted
        assert result.fill is not None and result.fill.fill_price == Decimal("60123.4")

    async def test_falls_back_to_the_mark_price_hash_when_no_trade_has_happened_yet(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        from app.services.realtime import MARK_PRICE_KEY

        await _seed_symbol(db_session)
        await real_redis.hset(
            MARK_PRICE_KEY.format(exchange=EXCHANGE, symbol=BTC),
            mapping={
                "exchange": EXCHANGE, "symbol": BTC, "mark_price": "59876.5", "index_price": "",
                "ts": T0.isoformat(), "received_at": datetime.now(UTC).isoformat(),
            },
        )
        engine, _ = await _make_engine(db_session, redis=real_redis)

        result = await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )
        assert result.accepted
        assert result.fill is not None and result.fill.fill_price == Decimal("59876.5")

    async def test_still_rejects_when_redis_also_has_nothing(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session, redis=real_redis)
        result = await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )
        assert not result.accepted
        assert result.rejection is not None and result.rejection.code == "no_market_data"


class TestEventPublishing:
    """WS(Task 24)靠订阅 `quant:paper:{account_id}` 频道转发这些事件——
    这里直接订阅同一个频道验证事件真的发出去了,而不是只读引擎内部状态。
    """

    async def test_fill_publishes_fill_and_position_events(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        import json

        from app.services.paper_engine import PAPER_ACCOUNT_CHANNEL

        await _seed_symbol(db_session)
        engine, account_id = await _make_engine(db_session, redis=real_redis)
        await engine.on_mark_price(BTC, Decimal(60000), T0)

        pubsub = real_redis.pubsub()
        await pubsub.subscribe(PAPER_ACCOUNT_CHANNEL.format(account_id=account_id))
        await pubsub.get_message(timeout=1)  # 吞掉订阅确认消息

        await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )

        events = []
        for _ in range(2):
            msg = await pubsub.get_message(timeout=1)
            if msg and msg["type"] == "message":
                events.append(json.loads(msg["data"]))
        await pubsub.aclose()

        types = {e["type"] for e in events}
        assert types == {"fill", "position"}
        fill_event = next(e for e in events if e["type"] == "fill")
        assert fill_event["symbol"] == BTC
        assert fill_event["price"] == "60000"

    async def test_liquidation_publishes_a_liquidation_event(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        import json

        from app.services.paper_engine import PAPER_ACCOUNT_CHANNEL

        # 逐仓,理由与 `TestLiquidation`/`TestPositionsQuery` 里的同名注释
        # 一致:全仓下"杠杆"只是展示字段,1x 开仓的全仓仓位不会被腰斩强平。
        await _seed_symbol(db_session, max_leverage=100)
        engine, account_id = await _make_engine(
            db_session, wallet_balance=Decimal(10000), redis=real_redis, margin_mode=MarginMode.ISOLATED
        )
        await engine.on_mark_price(BTC, Decimal(60000), T0)
        opened = await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )
        assert opened.accepted, opened.rejection
        leverage_change = await engine.set_leverage(BTC, 50, T0)
        assert leverage_change.accepted, leverage_change.rejection

        pubsub = real_redis.pubsub()
        await pubsub.subscribe(PAPER_ACCOUNT_CHANNEL.format(account_id=account_id))
        await pubsub.get_message(timeout=1)

        await engine.on_mark_price(BTC, Decimal(30000), T0 + timedelta(seconds=1))  # 腰斩

        events = []
        for _ in range(4):
            msg = await pubsub.get_message(timeout=1)
            if msg and msg["type"] == "message":
                events.append(json.loads(msg["data"]))
            elif msg is None:
                break
        await pubsub.aclose()

        assert any(e["type"] == "liquidation" for e in events)


class TestStalePriceIsNotUsed:
    """陈旧的成交价不能当"当前价"用——旁边有新鲜的标记价时尤其不能。

    **这一组对应的是一次真实发生过的错误定价。** 采集器的三条流各自独立
    重连,一条永久死掉时进程照样 Up:2026-09-02 13:56 成交流断了、标记价流
    还活着,而 `_current_price` 只在 `last_trade` 这个 key **不存在**时才回退
    到标记价,key 存在但**陈旧**时不会。于是 15:02 那轮自动调仓用 100 分钟前
    的价格下单——BTC 库里 77018.4(@13:56)vs 旁边新鲜的 77263.1(@15:36),
    那一轮的 H/USDT:USDT 成交在 0.07559,当时真实标记价 0.07892,差 4.4%。

    采集器写入侧一直带着时间戳,注释也写明了它的用途("消费方要靠它判断
    数据是否陈旧。没有它就无法区分'价格没变'和'数据流死了'")——缺的是
    消费侧真的去看它。
    """

    async def _seed(self, redis: Any, *, trade_age: timedelta | None,
                    mark_age: timedelta | None) -> None:
        from app.services.realtime import LAST_TRADE_KEY, MARK_PRICE_KEY

        now = datetime.now(UTC)
        if trade_age is not None:
            await redis.hset(
                LAST_TRADE_KEY.format(exchange=EXCHANGE, symbol=BTC),
                mapping={
                    "exchange": EXCHANGE, "symbol": BTC, "price": "60123.4", "qty": "1",
                    "ts": (now - trade_age).isoformat(),
                    "received_at": (now - trade_age).isoformat(),
                },
            )
        if mark_age is not None:
            await redis.hset(
                MARK_PRICE_KEY.format(exchange=EXCHANGE, symbol=BTC),
                mapping={
                    "exchange": EXCHANGE, "symbol": BTC, "mark_price": "59876.5",
                    "index_price": "", "ts": (now - mark_age).isoformat(),
                    "received_at": (now - mark_age).isoformat(),
                },
            )

    async def test_a_stale_trade_yields_to_a_fresh_mark_price(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        await _seed_symbol(db_session)
        await self._seed(real_redis, trade_age=timedelta(hours=2), mark_age=timedelta(seconds=5))
        engine, _ = await _make_engine(db_session, redis=real_redis)

        result = await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )

        assert result.accepted and result.fill is not None
        assert result.fill.fill_price == Decimal("59876.5"), (
            "两小时前的成交价不该压过 5 秒前的标记价;"
            f"实际成交在 {result.fill.fill_price}"
        )

    async def test_a_fresh_trade_still_wins(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """**反向那一半:不能把"拒绝陈旧"做成"永远不用成交价"。**

        成交价是撮合更真实的参考,新鲜时它就该赢——否则这道检查会变成一次
        静默的行为改变,比它要修的问题更难发现。
        """
        await _seed_symbol(db_session)
        await self._seed(real_redis, trade_age=timedelta(seconds=5), mark_age=timedelta(seconds=5))
        engine, _ = await _make_engine(db_session, redis=real_redis)

        result = await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )
        assert result.accepted and result.fill is not None
        assert result.fill.fill_price == Decimal("60123.4")

    async def test_both_stale_yields_no_price_at_all(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """两个都陈旧就没有价可用,不能退而求其次拿旧价顶上。

        调用方对 `None` 的处理是安全的:`plan_rebalance` 拿不到某个标的的价
        就跳过它——自动调仓因此少做一笔,而不是按虚构的价格做一笔。
        """
        await _seed_symbol(db_session)
        await self._seed(real_redis, trade_age=timedelta(hours=2), mark_age=timedelta(hours=2))
        engine, _ = await _make_engine(db_session, redis=real_redis)

        result = await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )
        assert not result.accepted, (
            "两个价格源都陈旧时不该成交 —— 成交了就说明拿旧价顶上了"
        )


class TestLongLivedCacheGoesStaleToo:
    """长驻引擎的内存缓存同样不能停在最后一个值上。

    **这一条补的是 `TestStalePriceIsNotUsed` 覆盖不到的那一半。** 那一组走的
    是"缓存空 → 回 Redis 现取"的路径(自动调仓每轮 `create()` 一个新引擎,
    走的正是它)。而 `PaperTradingDriver` 持有的是**长驻**引擎:`_last_trade`
    /`_marks` 靠推送更新,行情流死掉时不会有任何异常,它们只是停在最后一个
    值上——`_current_price` 开头的缓存捷径原本直接把那个冻结的值当"当前价"
    返回,连 Redis 那道检查都走不到。

    实测里成交流断了 100 分钟而进程照样 Up(标记价流还活着),受这条路径
    影响的是强平扫描与资金费结算。
    """

    async def test_a_frozen_cache_yields_to_fresh_redis_data(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        from app.services.collector_health import MAX_FEED_AGE
        from tests.conftest import seed_last_trade

        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session, redis=real_redis)

        # 推一笔成交进来(驱动器就是这么喂它的),然后把"学到的时刻"往回拨,
        # 模拟这条流之后就再也没有新消息了。
        await engine.on_trade(BTC, Decimal(50000), T0)
        engine._price_learned_at[BTC] = datetime.now(UTC) - MAX_FEED_AGE * 2
        # Redis 里是新鲜的价格 —— 流死掉的是成交,采集器的其它来源还活着。
        await seed_last_trade(real_redis, EXCHANGE, BTC, "61000")

        result = await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )

        assert result.accepted and result.fill is not None
        assert result.fill.fill_price == Decimal(61000), (
            "冻结的缓存价不该压过 Redis 里新鲜的价格;"
            f"实际成交在 {result.fill.fill_price}"
        )

    async def test_a_fresh_cache_is_still_used_without_touching_redis(
        self, db_session: AsyncSession, real_redis: Any
    ) -> None:
        """**反向那一半:不能把"缓存会过期"做成"缓存永远不算数"。**

        缓存新鲜时就该直接用,这正是长驻驱动器攒它的意义——每笔成交都回
        Redis 现取一次,是把一个推送驱动的设计退化成轮询。
        """
        from tests.conftest import seed_last_trade

        await _seed_symbol(db_session)
        engine, _ = await _make_engine(db_session, redis=real_redis)

        await engine.on_trade(BTC, Decimal(50000), T0)
        # Redis 里放一个不同的价:用到它就说明缓存被绕过了。
        await seed_last_trade(real_redis, EXCHANGE, BTC, "61000")

        result = await engine.place_order(
            exchange=EXCHANGE, symbol=BTC, side=OrderSide.BUY, order_type=OrderType.MARKET,
            qty=Decimal("0.1"), ts=T0,
        )

        assert result.accepted and result.fill is not None
        assert result.fill.fill_price == Decimal(50000), (
            "刚推进来的缓存价就该直接用,不该每笔都回 Redis 现取"
        )
