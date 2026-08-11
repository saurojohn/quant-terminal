"""回测引擎的逐仓保证金分配(AD-9)。

`app/backtest/engine.py` 的两个成交落点(`_execute` 开仓成交、`_force_close`
下架强平)都改成调共享的 `apply_fill_to_account`——这个函数本身的公式已经在
`test_kernel_margin.py::TestApplyFillToAccount` 里逐条验证过,这里只需要证明
回测引擎**真的接上了**那条共享路径,不是接线本身有问题。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.backtest.context import Context
from app.backtest.engine import BacktestConfig, BacktestEngine
from app.backtest.events import Listing, build_timeline
from app.domain.enums import MarginMode
from app.domain.instruments import MarginTier
from app.domain.market_data import Kline
from app.engine.account import Account
from app.engine.position import Position
from app.engine.spec import InstrumentSpec

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"


def spec() -> InstrumentSpec:
    return InstrumentSpec(
        symbol=BTC,
        contract_size=Decimal("0.0001"),
        tick_size=Decimal("0.01"),
        qty_step=Decimal("0.0001"),
        min_qty=Decimal("0.0001"),
        min_notional=Decimal(0),
        max_leverage=100,
        margin_tiers=(
            MarginTier(
                notional_floor=Decimal(0), notional_cap=Decimal(50_000_000),
                maintenance_margin_rate=Decimal("0.005"), maintenance_amount=Decimal(0),
                max_leverage=100,
            ),
        ),
        funding_interval_hours=8,
        maker_fee=Decimal(0),
        taker_fee=Decimal(0),
    )


def bar(i: int, o: str, h: str, low: str, c: str) -> Kline:
    return Kline(
        open_time=T0 + i * HOUR,
        open=Decimal(o), high=Decimal(h), low=Decimal(low), close=Decimal(c),
        volume=Decimal(1), quote_volume=Decimal(1), trades=1,
    )


def listing(delisted_hours: int | None = None) -> Listing:
    return Listing(symbol=BTC, listed_at=T0, delisted_at=None if delisted_hours is None else T0 + delisted_hours * HOUR)


class FnStrategy:
    def __init__(self, fn) -> None:  # type: ignore[no-untyped-def]
        self._fn = fn

    def on_start(self, ctx: Context) -> None:
        return None

    def on_bar(self, ctx: Context) -> None:
        self._fn(ctx)

    def on_fill(self, ctx: Context, fill: object) -> None:
        return None

    def on_funding(self, ctx: Context, payment: object) -> None:
        return None

    def on_liquidation(self, ctx: Context, event: object) -> None:
        return None


def noop_strategy() -> FnStrategy:
    return FnStrategy(lambda _ctx: None)


class TestIsolatedMarginOnOpen:
    """开仓成交(`_execute`)接上 `apply_fill_to_account` 后,逐仓账户的
    `isolated_margin` 应该在成交那一刻就被分配,不再是 Task 23 findings 8
    记录的"永远是 0"。
    """

    def test_isolated_open_allocates_notional_over_leverage(self) -> None:
        bars = {BTC: [bar(0, "49000", "51000", "48000", "50000"), bar(1, "60000", "61000", "59000", "60000")]}
        timeline = list(build_timeline(bars, {BTC: listing()}, HOUR))

        placed = []

        def on_bar(ctx: Context) -> None:
            if not placed:
                placed.append(ctx.now)
                ctx.order(BTC, Decimal("0.1"))

        isolated_account = Account(wallet_balance=Decimal(100_000), margin_mode=MarginMode.ISOLATED)
        engine = BacktestEngine(
            {BTC: spec()}, isolated_account, FnStrategy(on_bar), BacktestConfig(default_leverage=1)
        )
        result = engine.run(timeline)

        position = result.account.positions[BTC]
        # 成交在 bar1 开盘价 60000(AD-4):名义 0.1 × 60000 = 6000,1x 杠杆
        # → 独立保证金应为 6000,钱包应恰好扣掉这 6000(手续费设为 0)。
        assert position.isolated_margin == Decimal(6000)
        assert result.account.wallet_balance == Decimal(100_000) - Decimal(6000)


class TestIsolatedMarginOnDelistingForceClose:
    """下架强平(`_force_close`)接上 `apply_fill_to_account` 后,逐仓仓位的
    独立保证金应当随平仓释放回钱包,而不是被悄悄吞掉或留在一个已经从
    `account.positions` 里移除的仓位上。
    """

    def test_releases_isolated_margin_back_to_the_wallet(self) -> None:
        bars = {BTC: [bar(i, "100", "110", "90", "105") for i in range(5)]}
        timeline = list(build_timeline(bars, {BTC: listing(delisted_hours=3)}, HOUR))

        held = Position(
            symbol=BTC, qty=Decimal(10), entry_price=Decimal(100), leverage=10,
            isolated_margin=Decimal(100),
        )
        isolated_account = Account(
            wallet_balance=Decimal(1000), margin_mode=MarginMode.ISOLATED, positions={BTC: held}
        )
        engine = BacktestEngine({BTC: spec()}, isolated_account, noop_strategy())
        result = engine.run(timeline)

        assert BTC not in result.account.positions
        closure = result.delisted_closures[0]
        # 钱包 = 原余额 1000 + 释放的独立保证金 100 + 本笔已实现盈亏(手续费为 0)。
        assert result.account.wallet_balance == Decimal(1000) + Decimal(100) + closure.realized_pnl
