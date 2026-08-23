"""条件单(止损/止盈)—— `Context.stop_order` / `take_profit_order`。

**在这两个方法之前,策略根本下不出条件单。** 撮合内核里的触发逻辑、跳空
处理、以及实盘适配器把三种条件单映射到交易所触发价字段的那一整套,全都建好
也测过了,却没有任何公开入口够得着。

这补的是一个真实的风控缺口:内置策略的调仓间隔是 4h 到 1w,期间一个走反的
仓位没有任何手段被切掉;账户级的回撤熔断是事后的,而且明确不平仓。

本文件最要紧的一组是 `TestOrphanedStop`——一张失去了保护对象的止损单如果还
能成交,它开出的是一个**裸反向仓位**,而且是在价格已经走到止损价的时候开的。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import ClassVar

from app.backtest.context import Context
from app.backtest.engine import BacktestConfig, BacktestEngine
from app.backtest.events import Listing, build_timeline
from app.domain.enums import MarginMode
from app.domain.instruments import MarginTier
from app.domain.market_data import Kline
from app.engine.account import Account, Position
from app.engine.spec import InstrumentSpec

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"


def spec() -> InstrumentSpec:
    return InstrumentSpec(
        symbol=BTC,
        contract_size=Decimal("0.0001"), tick_size=Decimal("0.01"),
        qty_step=Decimal("0.0001"), min_qty=Decimal("0.0001"), min_notional=Decimal(0),
        max_leverage=100,
        margin_tiers=(
            MarginTier(
                notional_floor=Decimal(0), notional_cap=Decimal(50_000_000),
                maintenance_margin_rate=Decimal("0.005"),
                maintenance_amount=Decimal(0), max_leverage=100,
            ),
        ),
        funding_interval_hours=8,
        maker_fee=Decimal(0), taker_fee=Decimal(0),
    )


def bar(i: int, o: str, h: str, low: str, c: str) -> Kline:
    return Kline(
        open_time=T0 + i * HOUR,
        open=Decimal(o), high=Decimal(h), low=Decimal(low), close=Decimal(c),
        volume=Decimal(1), quote_volume=Decimal(1), trades=1,
    )


def long_account(qty: str = "0.01", entry: str = "100000") -> Account:
    return Account(
        wallet_balance=Decimal(1_000_000),
        margin_mode=MarginMode.CROSS,
        positions={
            BTC: Position(symbol=BTC, qty=Decimal(qty), entry_price=Decimal(entry), leverage=1)
        },
    )


class Script:
    """按 bar 序号执行一串动作的测试策略。"""

    def __init__(self, actions: dict[int, object]) -> None:
        self.actions = actions
        self.n = -1

    def on_start(self, ctx: Context) -> None:
        return None

    def on_bar(self, ctx: Context) -> None:
        self.n += 1
        action = self.actions.get(self.n)
        if action is not None:
            action(ctx)  # type: ignore[operator]

    def on_fill(self, ctx: Context, fill: object) -> None:
        return None

    def on_funding(self, ctx: Context, payment: object) -> None:
        return None

    def on_liquidation(self, ctx: Context, event: object) -> None:
        return None


def run(bars: list[Kline], actions: dict[int, object], *, account: Account | None = None,
        stop_resting_bars: int | None = None):
    timeline = build_timeline(
        {BTC: bars}, {BTC: Listing(symbol=BTC, listed_at=T0 - HOUR, delisted_at=None)}, HOUR
    )
    engine = BacktestEngine(
        {BTC: spec()},
        account or long_account(),
        Script(actions),
        BacktestConfig(stop_resting_bars=stop_resting_bars),
    )
    return engine.run(timeline)


class TestStopTriggers:
    #  多头 0.01,入场 100000,止损挂在 95000
    BARS: ClassVar[list[Kline]] = [
        bar(0, "100000", "100100", "99900", "100000"),
        bar(1, "100000", "100100", "99000", "99500"),   # 没跌破 95000
        bar(2, "99500", "99600", "94000", "94500"),     # 跌破了
    ]

    def test_it_rests_until_the_stop_is_breached(self) -> None:
        result = run(self.BARS, {0: lambda c: c.stop_order(BTC, Decimal("-0.01"), Decimal(95000))})
        assert len(result.fills) == 1
        assert result.fills[0].ts == T0 + 3 * HOUR   # 第 2 根(收盘 T0+3h)才触发

    def test_it_sells_the_position(self) -> None:
        result = run(self.BARS, {0: lambda c: c.stop_order(BTC, Decimal("-0.01"), Decimal(95000))})
        assert result.fills[0].qty < 0
        assert result.account.position(BTC) is None or result.account.position(BTC).is_flat

    def test_a_gap_through_fills_at_the_open_not_the_stop_price(self) -> None:
        """**跳空必须按跳空后的价格成交。** 仍按触发价算,会让"止损保护"
        在最该失效的行情里显得有效——那是回测里后果最严重的乐观之一。"""
        gapped = [
            bar(0, "100000", "100100", "99900", "100000"),
            bar(1, "90000", "90100", "89000", "89500"),   # 开盘直接跳空到 90000
        ]
        result = run(gapped, {0: lambda c: c.stop_order(BTC, Decimal("-0.01"), Decimal(95000))})
        assert len(result.fills) == 1
        assert result.fills[0].price == Decimal(90000)

    def test_an_untouched_stop_never_fills(self) -> None:
        calm = [bar(i, "100000", "100100", "99900", "100000") for i in range(5)]
        result = run(calm, {0: lambda c: c.stop_order(BTC, Decimal("-0.01"), Decimal(95000))})
        assert result.fills == []


class TestTakeProfit:
    def test_it_triggers_on_the_favourable_side(self) -> None:
        bars = [
            bar(0, "100000", "100100", "99900", "100000"),
            bar(1, "100000", "106000", "99900", "105000"),   # 冲到 106000
        ]
        result = run(bars, {0: lambda c: c.take_profit_order(BTC, Decimal("-0.01"), Decimal(105000))})
        assert len(result.fills) == 1
        assert result.fills[0].price >= Decimal(105000)


class TestOrphanedStop:
    """**这一组是条件单能安全存在的前提。**

    一张保护多头的止损卖单,如果它保护的仓位已经被平掉、而它自己还挂着,
    触发时会开出一个**裸空头**——策略从没打算持有的仓位,而且是在价格已经
    跌破止损价的时候开的。这是条件单最经典也最难查的一类事故。
    """

    BARS: ClassVar[list[Kline]] = [
        bar(0, "100000", "100100", "99900", "100000"),
        bar(1, "100000", "100100", "99800", "100000"),
        bar(2, "99000", "99100", "94000", "94500"),   # 跌破 95000
    ]

    def test_a_stop_whose_position_is_gone_is_voided(self) -> None:
        result = run(
            self.BARS,
            {
                0: lambda c: c.stop_order(BTC, Decimal("-0.01"), Decimal(95000)),
                1: lambda c: c.close_position(BTC),   # 仓位在止损触发之前就平掉了
            },
        )
        # 只应该有平仓那一笔,止损单不能再成交。
        assert len(result.fills) == 1
        assert any("持仓已不存在" in (c.reason or "") for c in result.canceled)

    def test_it_does_not_open_a_naked_reverse_position(self) -> None:
        result = run(
            self.BARS,
            {
                0: lambda c: c.stop_order(BTC, Decimal("-0.01"), Decimal(95000)),
                1: lambda c: c.close_position(BTC),
            },
        )
        position = result.account.position(BTC)
        assert position is None or position.is_flat, "止损单开出了一个裸反向仓位"

    def test_reduce_only_is_on_by_default(self) -> None:
        """默认 False 等于把上面那个事故设成默认行为。"""
        bars = [bar(0, "100000", "100100", "99900", "100000")]
        captured: list[object] = []
        run(bars, {0: lambda c: captured.append(c.stop_order(BTC, Decimal("-0.01"), Decimal(95000)))})
        assert captured[0].reduce_only is True  # type: ignore[union-attr]

    def test_the_quantity_is_clamped_to_the_position(self) -> None:
        """交易所对超量的只减仓单是截断而不是拒绝。"""
        result = run(
            self.BARS,
            {0: lambda c: c.stop_order(BTC, Decimal(-5), Decimal(95000))},
            account=long_account(qty="0.01"),
        )
        assert len(result.fills) == 1
        assert result.fills[0].qty == Decimal("-0.01")


class TestLifetime:
    BARS: ClassVar[list[Kline]] = [bar(i, "100000", "100100", "99900", "100000") for i in range(6)]

    def test_by_default_a_stop_rests_indefinitely(self) -> None:
        """**一张只活一根 bar 的止损单不是一个说得通的选择。** 它的全部意义
        就是待在那里等一个可能几天后才发生的事件。"""
        result = run(self.BARS, {0: lambda c: c.stop_order(BTC, Decimal("-0.01"), Decimal(95000))})
        assert result.canceled == []

    def test_an_explicit_budget_expires_it(self) -> None:
        result = run(
            self.BARS,
            {0: lambda c: c.stop_order(BTC, Decimal("-0.01"), Decimal(95000))},
            stop_resting_bars=2,
        )
        assert any("仍未成交" in (c.reason or "") for c in result.canceled)

    def test_the_limit_budget_does_not_govern_stops(self) -> None:
        """`limit_resting_bars` 默认 0(不成交即撤)。若条件单也走这个预算,
        止损单会在下一根就被撤掉,变成一个没有用的摆设。"""
        timeline = build_timeline(
            {BTC: self.BARS},
            {BTC: Listing(symbol=BTC, listed_at=T0 - HOUR, delisted_at=None)},
            HOUR,
        )
        engine = BacktestEngine(
            {BTC: spec()}, long_account(),
            Script({0: lambda c: c.stop_order(BTC, Decimal("-0.01"), Decimal(95000))}),
            BacktestConfig(limit_resting_bars=0),   # 限价预算为 0,条件单不受影响
        )
        assert engine.run(timeline).canceled == []
