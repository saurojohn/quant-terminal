"""`RotationStrategy` 在"没有标的够格"时必须空仓,而不是扛着上一轮的仓位。

**这是一个正确性缺陷,不是缺功能。** 此前 `on_bar` 在 `rank()` 返回空时
直接 `return`,于是上一轮的持仓被一直扛着。整个"择时进出"类策略——趋势
过滤、regime 切换、打分门槛——在这个基类下全部退化成"只进不出",而且
**退化得没有任何提示**:调仓计划列表里只是少了几条记录,报告不会说
"策略想空仓但没空成"。

而且它让回测与实盘分叉:`app/services/auto_trading.py` 的 `min_score`
门槛明确实现了"没通过门槛的名额留成现金"——实盘能部分空仓,而这个行为
在回测里跑不出来。用户没法回测他实盘正在用的那个开关。
"""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.backtest.context import Context, SymbolPanel
from app.backtest.engine import BacktestConfig, BacktestEngine
from app.backtest.events import Listing, build_timeline
from app.domain.enums import MarginMode
from app.domain.instruments import MarginTier
from app.domain.market_data import Kline
from app.engine.account import Account
from app.engine.spec import InstrumentSpec
from app.strategies.rotation import RotationStrategy
from app.strategies.weighting import Weighting

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"


def spec() -> InstrumentSpec:
    return InstrumentSpec(
        symbol=BTC, contract_size=Decimal("0.0001"), tick_size=Decimal("0.01"),
        qty_step=Decimal("0.0001"), min_qty=Decimal("0.0001"), min_notional=Decimal(0),
        max_leverage=100,
        margin_tiers=(
            MarginTier(notional_floor=Decimal(0), notional_cap=Decimal(500_000_000),
                       maintenance_margin_rate=Decimal("0.005"),
                       maintenance_amount=Decimal(0), max_leverage=100),
        ),
        funding_interval_hours=8, maker_fee=Decimal(0), taker_fee=Decimal(0),
    )


class StopsScoring(RotationStrategy):
    """前 `until` 根给分(建仓),之后一律不给分 —— 意图是空仓避险。"""

    rebalance = "1h"
    top_n = 1
    weighting = Weighting.EQUAL
    leverage = Decimal(1)
    until = 3

    def __init__(self) -> None:
        super().__init__()
        self.seen = -1

    def rank(self, ctx: Context) -> Mapping[str, float]:
        self.seen += 1
        return {BTC: 1.0} if self.seen < self.until else {}


def run(prices: list[int]):
    bars = [
        Kline(open_time=T0 + i * HOUR, open=Decimal(p), high=Decimal(p),
              low=Decimal(p), close=Decimal(p), volume=Decimal(1),
              quote_volume=Decimal(1_000_000), trades=1)
        for i, p in enumerate(prices)
    ]
    timeline = build_timeline(
        {BTC: bars}, {BTC: Listing(symbol=BTC, listed_at=T0 - HOUR, delisted_at=None)}, HOUR
    )
    engine = BacktestEngine(
        {BTC: spec()},
        Account(wallet_balance=Decimal(100_000), margin_mode=MarginMode.CROSS),
        StopsScoring(), BacktestConfig(),
        panels={BTC: SymbolPanel.from_klines(bars)},
    )
    return engine.run(timeline), engine.strategy


CRASH = [100, 100, 100, 100, 90, 80, 70, 60, 50, 40, 30, 20]


class TestGoesFlat:
    def test_the_position_is_closed_not_carried(self) -> None:
        result, _ = run(CRASH)
        position = result.account.position(BTC)
        assert position is None or position.is_flat, "策略想空仓,却还扛着仓位"

    def test_it_does_not_eat_the_crash_it_tried_to_avoid(self) -> None:
        """**这条是整件事的意义。** 策略从第 3 根起就不再给分(意图=空仓),
        价格随后从 100 跌到 20。改之前权益 20080——白扛了 80% 的下跌。"""
        result, _ = run(CRASH)
        final = result.equity_curve[-1].equity
        assert final > Decimal(85_000), f"权益 {final},说明那段下跌被扛下来了"

    def test_it_keeps_rebalancing_after_the_scores_dry_up(self) -> None:
        """改之前调仓计划只有 3 条(建仓那几根),之后一条都没有——
        "少了几条记录"正是这个缺陷唯一的外部痕迹,不看仓位根本发现不了。"""
        _, strategy = run(CRASH)
        assert len(strategy.plans) == len(CRASH), (
            f"只产出了 {len(strategy.plans)} 条调仓计划,空仓那几根没有留下痕迹"
        )

    def test_a_strategy_that_never_scores_never_opens_anything(self) -> None:
        class NeverScores(StopsScoring):
            until = 0

        bars = [
            Kline(open_time=T0 + i * HOUR, open=Decimal(100), high=Decimal(100),
                  low=Decimal(100), close=Decimal(100), volume=Decimal(1),
                  quote_volume=Decimal(1_000_000), trades=1)
            for i in range(5)
        ]
        timeline = build_timeline(
            {BTC: bars}, {BTC: Listing(symbol=BTC, listed_at=T0 - HOUR, delisted_at=None)}, HOUR
        )
        result = BacktestEngine(
            {BTC: spec()},
            Account(wallet_balance=Decimal(100_000), margin_mode=MarginMode.CROSS),
            NeverScores(), BacktestConfig(),
            panels={BTC: SymbolPanel.from_klines(bars)},
        ).run(timeline)
        assert result.fills == []
        assert result.account.wallet_balance == Decimal(100_000)


class TestNormalPathUnchanged:
    """**空仓那条路不能把正常调仓弄坏。** 一直有分的策略行为必须原样。"""

    def test_a_strategy_that_always_scores_still_holds(self) -> None:
        class AlwaysScores(StopsScoring):
            until = 10_000

        bars = [
            Kline(open_time=T0 + i * HOUR, open=Decimal(100), high=Decimal(100),
                  low=Decimal(100), close=Decimal(100), volume=Decimal(1),
                  quote_volume=Decimal(1_000_000), trades=1)
            for i in range(6)
        ]
        timeline = build_timeline(
            {BTC: bars}, {BTC: Listing(symbol=BTC, listed_at=T0 - HOUR, delisted_at=None)}, HOUR
        )
        result = BacktestEngine(
            {BTC: spec()},
            Account(wallet_balance=Decimal(100_000), margin_mode=MarginMode.CROSS),
            AlwaysScores(), BacktestConfig(),
            panels={BTC: SymbolPanel.from_klines(bars)},
        ).run(timeline)
        position = result.account.position(BTC)
        assert position is not None and not position.is_flat
