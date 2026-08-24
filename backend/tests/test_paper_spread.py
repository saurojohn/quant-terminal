"""模拟盘的价差(`accounts.spread_bps`)。

**模拟盘此前完全不计价差。** `PaperTradingEngine` 两处 `match_order_at_price`
调用都没传 `slippage`,成交按实时价原样撮合——实测同一瞬间市价买与市价卖
的成交价都是 100000,价差成本为 0。而挂单调仓
(`auto_trade_configs.maker_offset_bps`)正跑在这条路径上,于是模拟盘的表现
会系统性地优于回测与实盘,恰恰是本项目最在意的那种分叉。

**这个字段补的是价差,补不上队列位置。** `_touched` 用的是"触及即成交"
(`price <= order.price`),也就是假设你排在队首、且没有任何竞争者;现实里
通常要价格**穿过**你才轮得到,而穿过意味着行情正在往对你不利的方向走
(逆向选择)。那部分成本 tick 级模拟给不了,改判据又会同时改变所有既有回测
与模拟盘账户的结果,所以这里没有动它——如实记在这里,而不是假装补齐了。
"""

from decimal import Decimal

from app.domain.enums import OrderSide, OrderType, TimeInForce
from app.domain.instruments import MarginTier
from app.engine.matching import SlippageModel
from app.engine.orders import Order
from app.engine.realtime_matching import match_order_at_price
from app.engine.spec import InstrumentSpec

PRICE = Decimal(100_000)


def spec() -> InstrumentSpec:
    return InstrumentSpec(
        symbol="BTC/USDT:USDT", contract_size=Decimal("0.0001"),
        tick_size=Decimal("0.01"), qty_step=Decimal("0.0001"), min_qty=Decimal("0.0001"),
        min_notional=Decimal(0), max_leverage=100,
        margin_tiers=(
            MarginTier(notional_floor=Decimal(0), notional_cap=Decimal(500_000_000),
                       maintenance_margin_rate=Decimal("0.005"),
                       maintenance_amount=Decimal(0), max_leverage=100),
        ),
        funding_interval_hours=8,
        maker_fee=Decimal("-0.0001"), taker_fee=Decimal("0.00075"),
    )


def market(side: OrderSide) -> Order:
    return Order(symbol="BTC/USDT:USDT", side=side, qty=Decimal(1),
                 order_type=OrderType.MARKET, time_in_force=TimeInForce.IOC)


class TestDefaultIsUnchanged:
    def test_no_spread_means_both_sides_fill_at_the_same_price(self) -> None:
        """默认(`spread_bps` 为 NULL → `SlippageModel(bps=0)`)与这个字段
        加入之前逐字节等价。"""
        slip = SlippageModel(bps=Decimal(0))
        buy = match_order_at_price(market(OrderSide.BUY), spec(), PRICE, slippage=slip)
        sell = match_order_at_price(market(OrderSide.SELL), spec(), PRICE, slippage=slip)
        assert buy.fill_price == sell.fill_price == PRICE


class TestSpreadCosts:
    SLIP = SlippageModel(bps=Decimal(1))   # 半价差 1bp

    def test_a_market_buy_pays_up(self) -> None:
        buy = match_order_at_price(market(OrderSide.BUY), spec(), PRICE, slippage=self.SLIP)
        assert buy.fill_price is not None and buy.fill_price > PRICE

    def test_a_market_sell_gets_pushed_down(self) -> None:
        sell = match_order_at_price(market(OrderSide.SELL), spec(), PRICE, slippage=self.SLIP)
        assert sell.fill_price is not None and sell.fill_price < PRICE

    def test_an_instant_round_trip_now_costs_something(self) -> None:
        """**这是这个字段存在的理由。** 同一瞬间买入再卖出,此前价差成本
        恰好为 0——市价往返只付两次手续费,而不是现实里那样先吃掉一个价差。"""
        buy = match_order_at_price(market(OrderSide.BUY), spec(), PRICE, slippage=self.SLIP)
        sell = match_order_at_price(market(OrderSide.SELL), spec(), PRICE, slippage=self.SLIP)
        assert buy.fill_price is not None and sell.fill_price is not None
        assert buy.fill_price - sell.fill_price > 0


class TestWhatItDoesNotFix:
    def test_a_resting_maker_fill_still_gets_exactly_its_limit_price(self) -> None:
        """**如实记下这个字段补不上的那一半。**

        挂单成交仍然按挂单价、不计价差(这是对的:挂单是别人来吃你的价)。
        于是 maker 双边挂单往返在费率为负(返佣)的账户上依然是净收入——
        现实里那部分成本来自队列位置与逆向选择,不是价差,tick 级模拟给不了。

        写成测试是为了让这件事有个明确的落点:看到"加了价差"的人不会误以为
        模拟盘的挂单经济学已经真实了。
        """
        resting = Order(
            symbol="BTC/USDT:USDT", side=OrderSide.BUY, qty=Decimal(1),
            order_type=OrderType.LIMIT, price=PRICE, time_in_force=TimeInForce.GTC,
        )
        result = match_order_at_price(
            resting, spec(), PRICE, is_new_order=False, slippage=SlippageModel(bps=Decimal(5))
        )
        assert result.is_maker is True
        assert result.fill_price == PRICE
        assert result.fee < 0, "maker 费率为负时仍然是返佣"


class TestPlumbing:
    async def test_the_engine_picks_it_up_from_the_account_row(self, db_session) -> None:  # type: ignore[no-untyped-def]
        """字段要真的从账户行流到撮合里去——中间断一处,上面几条全是空测。"""
        from app.domain.enums import MarginMode, PositionMode
        from app.repositories.instrument import InstrumentRepository
        from app.repositories.trading import TradingRepository
        from app.scripts.seed import seed_default_user
        from app.services.paper_engine import PaperTradingEngine

        user = await seed_default_user(db_session)
        repo = TradingRepository(db_session)
        account = await repo.create_account(
            user_id=user.id, name="spread", settle_currency="USDT",
            wallet_balance=Decimal(100_000), margin_mode=MarginMode.CROSS,
            position_mode=PositionMode.ONE_WAY,
            maker_fee=Decimal("-0.0001"), taker_fee=Decimal("0.00075"),
            spread_bps=Decimal(2),
        )
        await db_session.commit()

        engine = await PaperTradingEngine.create(
            account.id, InstrumentRepository(db_session), repo
        )
        assert engine._slippage.bps == Decimal(2)

    async def test_it_defaults_to_zero_when_unset(self, db_session) -> None:  # type: ignore[no-untyped-def]
        from app.domain.enums import MarginMode, PositionMode
        from app.repositories.instrument import InstrumentRepository
        from app.repositories.trading import TradingRepository
        from app.scripts.seed import seed_default_user
        from app.services.paper_engine import PaperTradingEngine

        user = await seed_default_user(db_session)
        repo = TradingRepository(db_session)
        account = await repo.create_account(
            user_id=user.id, name="no-spread", settle_currency="USDT",
            wallet_balance=Decimal(100_000), margin_mode=MarginMode.CROSS,
            position_mode=PositionMode.ONE_WAY,
            maker_fee=Decimal("-0.0001"), taker_fee=Decimal("0.00075"),
        )
        await db_session.commit()
        engine = await PaperTradingEngine.create(
            account.id, InstrumentRepository(db_session), repo
        )
        assert engine._slippage.bps == Decimal(0)
