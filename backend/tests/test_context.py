"""策略上下文的其余部分:portfolio 视图、set_leverage、内存占用(Task 17)。

未来函数防护单独在 `test_no_lookahead.py`——那是本任务的重头戏,分开放
是为了让"这个文件在测什么"一眼看得出来。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.backtest.context import (
    BarView,
    Context,
    HistoryView,
    PortfolioView,
    SymbolPanel,
)
from app.domain.enums import MarginMode
from app.domain.instruments import MarginTier
from app.domain.market_data import Kline
from app.engine.account import Account
from app.engine.position import Position
from app.engine.spec import InstrumentSpec

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"


def spec(symbol: str = BTC, max_leverage: int = 100) -> InstrumentSpec:
    return InstrumentSpec(
        symbol=symbol,
        contract_size=Decimal("0.0001"),
        tick_size=Decimal("0.01"),
        qty_step=Decimal("0.0001"),
        min_qty=Decimal("0.0001"),
        min_notional=Decimal(0),
        max_leverage=max_leverage,
        margin_tiers=(
            MarginTier(
                notional_floor=Decimal(0),
                notional_cap=Decimal(50_000_000),
                maintenance_margin_rate=Decimal("0.005"),
                maintenance_amount=Decimal(0),
                max_leverage=max_leverage,
            ),
        ),
        funding_interval_hours=8,
        maker_fee=Decimal(0),
        taker_fee=Decimal("0.00075"),
    )


def bar(price: str) -> Kline:
    p = Decimal(price)
    return Kline(
        open_time=T0, open=p, high=p, low=p, close=p,
        volume=Decimal(1), quote_volume=p, trades=1,
    )


def make_context(
    account: Account,
    marks: dict[str, Decimal] | None = None,
    specs: dict[str, InstrumentSpec] | None = None,
) -> Context:
    resolved_specs = specs or {BTC: spec()}
    resolved_marks = marks or {BTC: Decimal(60000)}
    bars: dict[str, Kline | None] = {
        s: bar(str(resolved_marks[s])) for s in resolved_marks
    }
    return Context(
        now=T0,
        universe=sorted(resolved_specs),
        tradable=frozenset(resolved_specs),
        bars=BarView(bars),
        history=HistoryView({}, {}, T0),
        portfolio=PortfolioView(account, resolved_specs, resolved_marks),
        account=account,
        specs=resolved_specs,
        marks=resolved_marks,
    )


def long_btc(qty: str = "1", entry: str = "60000", leverage: int = 10) -> Account:
    return Account(
        wallet_balance=Decimal(100_000),
        margin_mode=MarginMode.CROSS,
        positions={
            BTC: Position(
                symbol=BTC, qty=Decimal(qty), entry_price=Decimal(entry),
                leverage=leverage,
            )
        },
    )


# ----------------------------------------------------------------------


class TestPortfolioView:
    def test_reports_wallet_equity_and_margins(self) -> None:
        ctx = make_context(long_btc(), marks={BTC: Decimal(66000)})
        p = ctx.portfolio

        assert p.wallet_balance == Decimal(100_000)
        # 浮盈 (66000 − 60000) × 1 = 6000
        assert p.equity == Decimal(106_000)
        # 起始保证金 = 名义 66000 / 杠杆 10
        assert p.used_margin == Decimal(6600)
        assert p.available_margin == Decimal(106_000) - Decimal(6600)

    def test_reports_current_leverage_not_the_opening_one(self) -> None:
        """AD-5:杠杆是可变状态,`portfolio.leverage` 必须反映**当前**值。"""
        ctx = make_context(long_btc(leverage=20))
        assert ctx.portfolio.leverage(BTC) == 20

    def test_qty_returns_zero_for_absent_position(self) -> None:
        """无持仓返回 0 而不是 None —— 省得每个策略都写一遍判空。"""
        ctx = make_context(Account(wallet_balance=Decimal(1000)))
        assert ctx.portfolio.qty(BTC) == 0
        assert ctx.portfolio.leverage(BTC) is None
        assert ctx.portfolio.position(BTC) is None

    def test_unrealized_pnl_per_symbol(self) -> None:
        ctx = make_context(long_btc(), marks={BTC: Decimal(61000)})
        assert ctx.portfolio.unrealized_pnl(BTC) == Decimal(1000)

    def test_margin_ratio_is_none_without_positions(self) -> None:
        """无持仓时"保证金率"没有意义,返回 None 而不是 0——0 会被下游
        读成"非常安全",那是误导。"""
        ctx = make_context(Account(wallet_balance=Decimal(1000)))
        assert ctx.portfolio.margin_ratio is None

    def test_liquidation_prices_are_computed_live(self) -> None:
        """保证金较薄时应当算得出强平价,且低于开仓价(多头)。"""
        thin = Account(
            wallet_balance=Decimal(6000),
            margin_mode=MarginMode.CROSS,
            positions={
                BTC: Position(
                    symbol=BTC, qty=Decimal(1), entry_price=Decimal(60000), leverage=10
                )
            },
        )
        prices = make_context(thin).portfolio.liquidation_prices()

        assert prices[BTC] is not None
        assert prices[BTC] < Decimal(60000), "多头强平价应低于开仓价"

    def test_liquidation_price_is_none_when_position_cannot_be_liquidated(self) -> None:
        """**保证金足以覆盖跌到零的全部损失时,强平价是 None,不是某个负数。**

        `long_btc()` 的钱包 10 万撑着 6 万的多头敞口——价格跌到 0 也爆不掉。
        Task 13 在这种情形返回 None 而不是一个负价格,因为负价格在下游会被
        当成"一个很低的强平价"参与比较,反而显得危险,而事实恰恰相反。
        """
        prices = make_context(long_btc()).portfolio.liquidation_prices()
        assert prices[BTC] is None

    def test_portfolio_values_are_not_cached_across_marks(self) -> None:
        """全仓下权益随任一标的价格变动,视图必须现算而不是缓存。"""
        cheap = make_context(long_btc(), marks={BTC: Decimal(60000)})
        rich = make_context(long_btc(), marks={BTC: Decimal(70000)})
        assert rich.portfolio.equity > cheap.portfolio.equity


class TestSetLeverage:
    """AD-5:失败返回 False 并记录原因,**不抛异常中断回测**。"""

    def test_accepts_a_valid_change(self) -> None:
        ctx = make_context(long_btc(leverage=10))
        assert ctx.set_leverage(BTC, 20) is True
        assert ctx.account.positions[BTC].leverage == 20

    def test_records_the_attempt(self) -> None:
        ctx = make_context(long_btc())
        ctx.set_leverage(BTC, 20)

        assert len(ctx.leverage_attempts) == 1
        assert ctx.leverage_attempts[0].requested == 20
        assert ctx.leverage_attempts[0].accepted is True

    def test_rejects_above_max_leverage_without_raising(self) -> None:
        ctx = make_context(long_btc(), specs={BTC: spec(max_leverage=50)})
        assert ctx.set_leverage(BTC, 500) is False
        assert ctx.leverage_attempts[0].reason is not None
        assert "上限" in ctx.leverage_attempts[0].reason

    def test_rejects_when_margin_would_go_negative(self) -> None:
        """降杠杆抬高保证金占用,钱不够就该拒绝——而不是让账户进入负可用保证金。"""
        thin = Account(
            wallet_balance=Decimal(1000),
            margin_mode=MarginMode.CROSS,
            positions={
                BTC: Position(
                    symbol=BTC, qty=Decimal(1), entry_price=Decimal(60000), leverage=100
                )
            },
        )
        ctx = make_context(thin)
        assert ctx.set_leverage(BTC, 1) is False
        assert ctx.leverage_attempts[0].accepted is False

    def test_rejects_unknown_symbol_without_raising(self) -> None:
        ctx = make_context(long_btc())
        assert ctx.set_leverage("NOPE/USDT:USDT", 10) is False

    def test_rejects_when_no_position(self) -> None:
        ctx = make_context(Account(wallet_balance=Decimal(100_000)))
        assert ctx.set_leverage(BTC, 20) is False

    def test_failure_never_raises(self) -> None:
        """把"不抛异常"这条本身写成断言——一次可预期的拒绝不该中断整个回测。"""
        ctx = make_context(long_btc())
        for leverage in (-1, 0, 999_999):
            assert ctx.set_leverage(BTC, leverage) is False


class TestOrdering:
    def test_order_is_queued_not_executed(self) -> None:
        """`ctx.order()` 只排队。策略拿不到撮合入口,也就没有"当根成交"的选项。"""
        ctx = make_context(Account(wallet_balance=Decimal(100_000)))
        ctx.order(BTC, Decimal("0.5"))

        assert ctx.portfolio.qty(BTC) == 0, "下单后持仓不该立刻变化"
        assert len(ctx.drain_orders()) == 1

    def test_signed_qty_maps_to_side(self) -> None:
        ctx = make_context(Account(wallet_balance=Decimal(100_000)))
        ctx.order(BTC, Decimal("0.5"))
        ctx.order(BTC, Decimal("-0.5"))
        orders = ctx.drain_orders()

        assert orders[0].side.value == "buy"
        assert orders[1].side.value == "sell"
        assert all(o.qty > 0 for o in orders), "订单层的 qty 是无符号的"

    def test_zero_qty_produces_no_order(self) -> None:
        ctx = make_context(Account(wallet_balance=Decimal(100_000)))
        assert ctx.order(BTC, Decimal(0)) is None
        assert ctx.drain_orders() == []

    def test_close_position_emits_opposite_order(self) -> None:
        ctx = make_context(long_btc(qty="2"))
        order = ctx.close_position(BTC)

        assert order is not None
        assert order.side.value == "sell"
        assert order.qty == Decimal(2)

    def test_close_position_without_position_returns_none(self) -> None:
        ctx = make_context(Account(wallet_balance=Decimal(1000)))
        assert ctx.close_position(BTC) is None

    def test_drain_empties_the_queue(self) -> None:
        ctx = make_context(Account(wallet_balance=Decimal(100_000)))
        ctx.order(BTC, Decimal(1))
        assert len(ctx.drain_orders()) == 1
        assert ctx.drain_orders() == [], "取走后队列应为空,避免重复下单"


class TestBarView:
    def test_missing_symbol_reads_as_none(self) -> None:
        view = BarView({BTC: bar("60000"), ETH: None})
        assert view[BTC] is not None
        assert view[ETH] is None
        assert view.close(ETH) is None

    def test_contains_includes_symbols_with_missing_data(self) -> None:
        """缺数据的标的**仍在** universe 里——它只是这根没有数据,
        不是不存在。两者混为一谈会让策略误判标的池。"""
        view = BarView({BTC: bar("60000"), ETH: None})
        assert ETH in view


class TestMemoryFootprint:
    """AD-3 的假设:标的池 10–20 个时全量面板可常驻内存。**实测,不是假设。**"""

    def test_full_panel_for_twenty_symbols_fits_comfortably(self) -> None:
        # 20 个标的 × 1 年 1h 数据(8760 根)—— 本项目的典型上限
        symbols, rows = 20, 8760
        bars = [
            Kline(
                open_time=T0 + i * HOUR,
                open=Decimal(60000), high=Decimal(60000),
                low=Decimal(60000), close=Decimal(60000),
                volume=Decimal(1), quote_volume=Decimal(1), trades=1,
            )
            for i in range(rows)
        ]
        panel = SymbolPanel.from_klines(bars)

        # 每个字段是一个 float64 数组;6 个字段(第 6 个是 `quote_volume`,
        # 冲击成本模型要拿它当流动性分母)。
        per_symbol = sum(col.nbytes for col in panel.columns.values())
        total_mb = per_symbol * symbols / 1024 / 1024

        assert total_mb < 50, (
            f"{symbols} 标的 × {rows} 根的全量面板占 {total_mb:.1f} MB,"
            "超出 AD-3 '可常驻内存' 的假设,需要重新评估架构"
        )
        # 实测约 8.0 MB —— 留出一个数量级的余量,AD-3 的假设成立。
        # (加进 `quote_volume` 之前是 5 个字段、6.7 MB;这条断言把数字钉死
        #  就是为了让"又多了一列"这种事必须被有意识地确认一次。)
        assert total_mb == pytest.approx(8.02, abs=0.5)

    def test_history_slicing_does_not_copy_the_panel(self) -> None:
        """切片返回**视图**而非副本——否则每根 bar 都复制一次历史,
        回测会退化成 O(n²) 的内存搅动。"""
        bars = [
            Kline(
                open_time=T0 + i * HOUR, open=Decimal(1), high=Decimal(1),
                low=Decimal(1), close=Decimal(i), volume=Decimal(1),
                quote_volume=Decimal(1), trades=1,
            )
            for i in range(1000)
        ]
        panel = SymbolPanel.from_klines(bars)
        view = HistoryView({BTC: panel}, {BTC: 1000}, T0)
        data = view(BTC, "close", lookback=500)

        assert data.base is not None, "应当是共享底层缓冲的视图,不是新分配的副本"
