"""按标的的流动性安全阀(`app/services/liquidity_guard.py`)。

**此前实盘唯一的规模约束是 `max_notional_per_tick`,而它只看一次 tick 的
名义总额,不看任何单个标的撑不撑得住。** 上限设 5 万、top_n=3 等权,每个
标的约 1.67 万美元;库里 AKE 的 1h `quote_volume` 中位数是 8000 美元——
这一单是那个市场整整一小时全部成交额的 208%,而杠杆上限、保证金缓冲、
名义上限、回撤熔断会全部通过。

本文件最要紧的两组:

  - `TestNeverBlocksAnExit` —— **减仓与平仓永远放行。** 一个已经建起来的
    超额仓位,禁止它平仓比让它平掉危险得多。
  - `TestAgreesWithTheBacktestEngine` —— 回测与实盘对"参与率"必须是同一个
    定义,否则回测里安全的仓位到了实盘会被拦下,或者更糟,反过来。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.domain.enums import OrderSide, OrderType
from app.domain.market_data import Kline
from app.engine.orders import Order
from app.services.liquidity_guard import screen, typical_bar_notional

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
AKE = "AKE/USDT:USDT"
BTC = "BTC/USDT:USDT"


def bars(quote_volume: str, count: int = 20, symbol_price: str = "1") -> list[Kline]:
    p = Decimal(symbol_price)
    return [
        Kline(open_time=T0 + i * HOUR, open=p, high=p, low=p, close=p,
              volume=Decimal(quote_volume) / p, quote_volume=Decimal(quote_volume), trades=1)
        for i in range(count)
    ]


def buy(symbol: str, qty: str) -> Order:
    return Order(symbol=symbol, side=OrderSide.BUY, order_type=OrderType.MARKET, qty=Decimal(qty))


def sell(symbol: str, qty: str) -> Order:
    return Order(symbol=symbol, side=OrderSide.SELL, order_type=OrderType.MARKET, qty=Decimal(qty))


def run(orders, *, positions=None, marks=None, klines=None, cap="0.1"):
    return screen(
        orders,
        positions=positions or {},
        marks=marks or {AKE: Decimal(1), BTC: Decimal(100_000)},
        klines_by_symbol=klines if klines is not None else {AKE: bars("8000"), BTC: bars("257000000")},
        max_participation=Decimal(cap),
    )


class TestTheRealCase:
    """用实测到的真实数量级构造:AKE 一小时成交 8000 美元。"""

    def test_a_16700_dollar_order_into_an_8000_dollar_market_is_blocked(self) -> None:
        allowed, breaches = run([buy(AKE, "16700")])
        assert allowed == []
        assert len(breaches) == 1
        # 断言参与率本身,不断言那个百分号字符串——四舍五入到整百分比是
        # 展示细节,钉住它只会让改文案时冒出一次假失败。
        assert breaches[0].participation == Decimal(16700) / Decimal(8000)
        assert breaches[0].participation > Decimal(2), "这一单是整整一小时全部成交额的两倍"
        assert "超过上限" in breaches[0].reason

    def test_the_same_dollar_amount_into_btc_sails_through(self) -> None:
        """**这才是重点:闸是按标的分的,不是一刀切的名义上限。** 同样
        1.67 万美元,在 BTC 上是一根 bar 的 0.0065%。"""
        allowed, breaches = run([buy(BTC, "0.167")])
        assert breaches == []
        assert len(allowed) == 1

    def test_a_mixed_plan_keeps_the_liquid_legs(self) -> None:
        """一个微盘不该让整轮调仓都做不成——它只让**这一条腿**做不成。"""
        allowed, breaches = run([buy(BTC, "0.167"), buy(AKE, "16700")])
        assert [o.symbol for o in allowed] == [BTC]
        assert [b.symbol for b in breaches] == [AKE]


class TestNeverBlocksAnExit:
    """**减仓与平仓永远放行。**

    这条不是"顺手放宽",是这个安全阀能安全存在的前提:仓位已经建起来了,
    规模问题在那时就既成事实,而把人锁在里面是另一个更糟的问题。
    """

    def test_closing_an_oversized_position_is_allowed(self) -> None:
        allowed, breaches = run([sell(AKE, "16700")], positions={AKE: Decimal(16700)})
        assert breaches == []
        assert len(allowed) == 1

    def test_trimming_an_oversized_position_is_allowed(self) -> None:
        allowed, breaches = run([sell(AKE, "5000")], positions={AKE: Decimal(16700)})
        assert breaches == []
        assert len(allowed) == 1, "只断言「没被拦」是不够的:单被整个吞掉时也没有 breach"

    def test_closing_a_short_is_allowed_too(self) -> None:
        allowed, breaches = run([buy(AKE, "16700")], positions={AKE: Decimal(-16700)})
        assert breaches == []
        assert len(allowed) == 1

    def test_flipping_past_flat_into_a_bigger_reverse_position_is_blocked(self) -> None:
        """**翻过头去不算减仓。** 多头 1000 卖 20000 = 净空 19000,敞口变大了
        ——按绝对值判定,这种单一样受这个闸约束。"""
        allowed, breaches = run([sell(AKE, "20000")], positions={AKE: Decimal(1000)})
        assert allowed == []
        assert len(breaches) == 1

    def test_flipping_to_a_smaller_reverse_position_is_allowed(self) -> None:
        allowed, breaches = run([sell(AKE, "17000")], positions={AKE: Decimal(16700)})
        assert breaches == []   # 净空 300,比原来的多头 16700 小得多
        assert len(allowed) == 1


class TestMissingData:
    def test_no_volume_data_blocks_an_increase(self) -> None:
        """**估不出来就不放行加仓。** 这里和回测那边的冲击成本模型
        (缺 `quote_volume` 时退回只算固定滑点)选了相反的方向,是有意的:
        那边算错只是成本估得不准,这边放行的是真金白银的一单。"""
        no_qv = [
            Kline(open_time=T0 + i * HOUR, open=Decimal(1), high=Decimal(1),
                  low=Decimal(1), close=Decimal(1))
            for i in range(20)
        ]
        allowed, breaches = run([buy(AKE, "100")], klines={AKE: no_qv})
        assert allowed == []
        assert "估不出" in breaches[0].reason

    def test_no_volume_data_still_lets_an_exit_through(self) -> None:
        """数据缺失也不能把人锁在仓位里。"""
        allowed, breaches = run(
            [sell(AKE, "100")], positions={AKE: Decimal(100)}, klines={AKE: []}
        )
        assert breaches == []
        assert len(allowed) == 1

    def test_a_missing_mark_blocks_an_increase(self) -> None:
        allowed, breaches = run([buy(AKE, "100")], marks={BTC: Decimal(100_000)})
        assert allowed == []
        assert "标记价" in breaches[0].reason


class TestTypicalBarNotional:
    def test_it_takes_the_median_not_the_mean(self) -> None:
        """成交额是重尾的:一根放量 bar 能把均值抬高几倍,于是所有单都被
        判成"很容易成交"——那恰恰是最需要谨慎的地方。"""
        spiky = bars("8000", count=19) + [
            Kline(open_time=T0 + 19 * HOUR, open=Decimal(1), high=Decimal(1), low=Decimal(1),
                  close=Decimal(1), volume=Decimal(1), quote_volume=Decimal(100_000_000))
        ]
        assert typical_bar_notional(spiky) == Decimal(8000)

    def test_it_only_looks_at_the_last_n_bars(self) -> None:
        old_and_thick = bars("10000000", count=50) + bars("8000", count=20)
        assert typical_bar_notional(old_and_thick, lookback=20) == Decimal(8000)

    def test_zero_volume_bars_are_ignored_not_counted_as_zero(self) -> None:
        """整根没成交的 bar 计成 0 会把中位数拉到 0,于是任何单都超限——
        那是把"这段时间没人交易"读成了"这个市场不存在"。"""
        halted = bars("0", count=10) + bars("8000", count=10)
        assert typical_bar_notional(halted) == Decimal(8000)

    def test_no_data_at_all_is_none_not_zero(self) -> None:
        assert typical_bar_notional([]) is None


class TestAgreesWithTheBacktestEngine:
    """**回测与实盘对"参与率"必须是同一个定义。**

    两边的数据表示不同(回测是 numpy 面板列,实盘是 `Kline` 列表),没法
    共用同一个函数体,所以用一条测试把"两边对同一批输入给出同一个数"钉住
    ——这才是防止定义漂开的那道防线。
    """

    def test_both_compute_the_same_typical_bar_notional(self) -> None:
        import numpy as np

        from app.backtest.context import SymbolPanel
        from app.backtest.engine import BacktestConfig, BacktestEngine
        from app.domain.enums import MarginMode
        from app.engine.account import Account

        series = ["8000", "12000", "5000", "40000", "9000"] * 4   # 20 根,重尾
        klines = [
            Kline(open_time=T0 + i * HOUR, open=Decimal(1), high=Decimal(1), low=Decimal(1),
                  close=Decimal(1), volume=Decimal(v), quote_volume=Decimal(v), trades=1)
            for i, v in enumerate(series)
        ]

        class Noop:
            def on_start(self, ctx): return None
            def on_bar(self, ctx): return None
            def on_fill(self, ctx, fill): return None
            def on_funding(self, ctx, payment): return None
            def on_liquidation(self, ctx, event): return None

        engine = BacktestEngine(
            {}, Account(wallet_balance=Decimal(1), margin_mode=MarginMode.CROSS), Noop(),
            BacktestConfig(liquidity_lookback=20),
            panels={AKE: SymbolPanel.from_klines(klines)},
        )
        engine._cursors[AKE] = len(klines)

        from_engine = engine._trailing_liquidity(AKE)
        from_guard = typical_bar_notional(klines, lookback=20)
        assert from_engine is not None and from_guard is not None
        assert float(from_engine) == pytest.approx(float(from_guard))
        assert np.isclose(float(from_guard), 9000.0), "20 根的中位数应是 9000"


class TestDisabledByDefault:
    def test_an_empty_plan_is_a_no_op(self) -> None:
        assert run([]) == ([], [])
