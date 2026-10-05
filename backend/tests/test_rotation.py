"""轮动策略基类与权重分配(Task 19)。

四种权重方案**逐一做数值验证**,不是只验"跑通了"。其中风险平价单独验
"它真的做到了等风险贡献"——那是这个算法唯一的定义,若只验权重和为 1,
一个返回等权的假实现也能通过。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar

import numpy as np
import pytest

from app.backtest.context import Context, SymbolPanel
from app.backtest.engine import BacktestConfig, BacktestEngine
from app.backtest.events import Listing, build_timeline
from app.domain.enums import MarginMode
from app.domain.instruments import MarginTier
from app.domain.market_data import Kline
from app.engine.account import Account
from app.engine.spec import InstrumentSpec
from app.strategies.examples import (
    FundingCarry,
    MomentumRotation,
    VolatilityAdjustedMomentum,
)
from app.strategies.rotation import RotationStrategy, returns_from_closes
from app.strategies.schedule import RebalanceSchedule, bucket_of
from app.strategies.weighting import (
    Weighting,
    covariance_from_returns,
    equal_weights,
    inverse_vol_weights,
    normalise,
    risk_contributions,
    risk_parity_weights,
    score_proportional_weights,
)

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)


def spec(symbol: str) -> InstrumentSpec:
    return InstrumentSpec(
        symbol=symbol,
        contract_size=Decimal("0.0001"),
        tick_size=Decimal("0.01"),
        qty_step=Decimal("0.0001"),
        min_qty=Decimal("0.0001"),
        min_notional=Decimal(0),
        max_leverage=100,
        margin_tiers=(
            MarginTier(
                notional_floor=Decimal(0),
                notional_cap=Decimal(50_000_000),
                maintenance_margin_rate=Decimal("0.005"),
                maintenance_amount=Decimal(0),
                max_leverage=100,
            ),
        ),
        funding_interval_hours=8,
        maker_fee=Decimal(0),
        taker_fee=Decimal("0.00075"),
    )


def trending_bars(n: int, start: float, drift: float, seed: int) -> list[Kline]:
    """带漂移的随机游走。`drift` 决定这个标的的"动量强弱"。"""
    rng = np.random.default_rng(seed)
    prices = start * np.cumprod(1 + drift + rng.normal(0, 0.005, n))
    return [
        Kline(
            open_time=T0 + i * HOUR,
            open=Decimal(str(round(float(p), 4))),
            high=Decimal(str(round(float(p), 4))),
            low=Decimal(str(round(float(p), 4))),
            close=Decimal(str(round(float(p), 4))),
            volume=Decimal(1), quote_volume=Decimal(1), trades=1,
        )
        for i, p in enumerate(prices)
    ]


# ----------------------------------------------------------------------


class TestEqualWeighting:
    def test_splits_evenly(self) -> None:
        weights = equal_weights(["A", "B", "C", "D"])
        assert all(w == Decimal("0.25") for w in weights.values())
        assert sum(weights.values()) == Decimal(1)

    def test_empty_input(self) -> None:
        assert equal_weights([]) == {}


class TestScoreProportionalWeighting:
    def test_higher_score_gets_more_weight(self) -> None:
        weights = score_proportional_weights({"A": 3.0, "B": 1.0, "C": 0.0})
        assert weights["A"] > weights["B"] > weights["C"]
        assert sum(weights.values()) == pytest.approx(Decimal(1))

    def test_negative_scores_never_produce_negative_weights(self) -> None:
        """**打分可以是负的(动量常常是),但权重不能。**

        直接按打分归一化会让负分变成**负权重**——那不是"少配一点",而是
        反向持仓,与调用方的意图相反。平移到非负再归一化。
        """
        weights = score_proportional_weights({"A": 0.5, "B": -0.2, "C": -0.8})
        assert all(w >= 0 for w in weights.values())
        assert weights["A"] > weights["B"] > weights["C"]

    def test_hand_computed_values(self) -> None:
        """平移后 A=1.3、B=0.6、C=0,和 1.9 → 权重 13/19、6/19、0。"""
        weights = score_proportional_weights({"A": 0.5, "B": -0.2, "C": -0.8})
        assert float(weights["A"]) == pytest.approx(1.3 / 1.9)
        assert float(weights["B"]) == pytest.approx(0.6 / 1.9)
        assert float(weights["C"]) == pytest.approx(0.0)

    def test_identical_scores_degenerate_to_equal(self) -> None:
        weights = score_proportional_weights({"A": 1.0, "B": 1.0, "C": 1.0})
        assert all(w == Decimal(1) / Decimal(3) for w in weights.values())


class TestInverseVolWeighting:
    def test_lower_vol_gets_more_weight(self) -> None:
        weights = inverse_vol_weights({"A": 0.01, "B": 0.02, "C": 0.04})
        assert weights["A"] > weights["B"] > weights["C"]

    def test_hand_computed_values(self) -> None:
        """1/0.01 : 1/0.02 : 1/0.04 = 100 : 50 : 25,和 175。"""
        weights = inverse_vol_weights({"A": 0.01, "B": 0.02, "C": 0.04})
        assert float(weights["A"]) == pytest.approx(100 / 175)
        assert float(weights["B"]) == pytest.approx(50 / 175)
        assert float(weights["C"]) == pytest.approx(25 / 175)
        assert sum(weights.values()) == pytest.approx(Decimal(1))

    def test_zero_vol_symbol_is_excluded_not_given_infinite_weight(self) -> None:
        """价格恒定的标的要么停牌、要么数据有问题。给它满仓是最坏的处理。"""
        weights = inverse_vol_weights({"A": 0.0, "B": 0.02})
        assert "A" not in weights
        assert weights["B"] == Decimal(1)

    def test_all_zero_vol_degenerates_to_equal(self) -> None:
        weights = inverse_vol_weights({"A": 0.0, "B": 0.0})
        assert weights["A"] == weights["B"] == Decimal("0.5")


class TestRiskParityWeighting:
    """**风险平价与逆波动率不是一回事。** 前者用协方差,后者忽略相关性。"""

    def test_equal_risk_contribution_is_actually_achieved(self) -> None:
        """**这是风险平价唯一的定义,必须直接验。**

        只验"权重和为 1"的话,一个返回等权的假实现也能通过。
        """
        covariance = np.array(
            [[0.04, 0.01, 0.00], [0.01, 0.09, 0.02], [0.00, 0.02, 0.16]]
        )
        symbols = ["A", "B", "C"]
        weights = risk_parity_weights(covariance, symbols)

        vector = np.array([float(weights[s]) for s in symbols])
        contributions = risk_contributions(covariance, vector)
        assert contributions == pytest.approx(
            np.full(3, 1 / 3), abs=1e-6
        ), f"风险贡献应当彼此相等,实得 {contributions}"

    def test_differs_from_inverse_vol_when_correlations_are_nonzero(self) -> None:
        """**相关性不为零时两者必须给出不同的答案** —— 否则 `RISK_PARITY`
        就只是 `INVERSE_VOL` 的别名,枚举里并列两个就是误导。

        构造:A 与 B 高度相关、C 独立。风险平价应当压低 A/B 的合计权重。
        """
        covariance = np.array(
            [[0.04, 0.038, 0.0], [0.038, 0.04, 0.0], [0.0, 0.0, 0.04]]
        )
        symbols = ["A", "B", "C"]
        parity = risk_parity_weights(covariance, symbols)
        # 三者波动率相同 → 逆波动率会给等权
        vols = {s: float(np.sqrt(covariance[i, i])) for i, s in enumerate(symbols)}
        inverse = inverse_vol_weights(vols)

        assert inverse["A"] == inverse["C"], "波动率相同,逆波动率应给等权"
        assert parity["C"] > parity["A"], (
            "C 与其他标的不相关,风险平价应当给它更高权重;"
            "若与逆波动率一样是等权,说明相关性根本没被用上"
        )

    def test_higher_variance_gets_lower_weight(self) -> None:
        covariance = np.diag([0.01, 0.04, 0.16])
        weights = risk_parity_weights(covariance, ["A", "B", "C"])
        assert weights["A"] > weights["B"] > weights["C"]

    def test_diagonal_covariance_matches_inverse_vol(self) -> None:
        """**相关性为零时两者应当一致** —— 这是"逆波动率是朴素风险平价"
        这句话的确切含义,也是本实现的一致性检查。"""
        variances = [0.01, 0.04, 0.16]
        covariance = np.diag(variances)
        symbols = ["A", "B", "C"]
        parity = risk_parity_weights(covariance, symbols)
        inverse = inverse_vol_weights(
            {s: float(np.sqrt(v)) for s, v in zip(symbols, variances, strict=True)}
        )
        for s in symbols:
            assert float(parity[s]) == pytest.approx(float(inverse[s]), abs=1e-6)

    def test_degenerate_covariance_degenerates_to_equal(self) -> None:
        """协方差不可用时诚实地等权,而不是假装算得出一个精细的解。"""
        assert risk_parity_weights(np.zeros((3, 3)), ["A", "B", "C"]) == equal_weights(
            ["A", "B", "C"]
        )

    def test_nan_covariance_degenerates_to_equal(self) -> None:
        covariance = np.full((2, 2), np.nan)
        assert risk_parity_weights(covariance, ["A", "B"]) == equal_weights(["A", "B"])

    def test_single_symbol_gets_everything(self) -> None:
        assert risk_parity_weights(np.array([[0.04]]), ["A"]) == {"A": Decimal(1)}


class TestCovarianceEstimation:
    def test_returns_none_when_history_is_too_short(self) -> None:
        """样本量不足时返回 None —— 硬算出来的是噪声不是信息。"""
        returns = {"A": np.array([0.01]), "B": np.array([0.02])}
        assert covariance_from_returns(returns, ["A", "B"]) is None

    def test_aligns_to_the_most_recent_overlap(self) -> None:
        """历史长度不同的标的对齐到**最近**的重叠区间,不是最早的。"""
        returns = {
            "A": np.array([9.0, 9.0, 0.01, 0.02, 0.03]),
            "B": np.array([0.01, 0.02, 0.03]),
        }
        covariance = covariance_from_returns(returns, ["A", "B"])
        assert covariance is not None
        # 对齐到最近 3 个后两者完全相同 → 相关系数为 1
        assert covariance[0, 1] == pytest.approx(covariance[0, 0])

    def test_missing_symbol_returns_none(self) -> None:
        assert covariance_from_returns({"A": np.array([0.01, 0.02])}, ["A", "B"]) is None


class TestNormalise:
    def test_scales_to_target_gross_exposure(self) -> None:
        weights = normalise({"A": Decimal(1), "B": Decimal(1)}, Decimal("0.5"))
        assert sum(abs(w) for w in weights.values()) == Decimal("0.5")

    def test_uses_absolute_sum_not_algebraic_sum(self) -> None:
        """**多空组合的代数和可能接近 0**,按它缩放会把权重放大到荒谬的量级。

        总敞口(绝对值之和)才是"这个组合用了多少资金"的正确度量。
        """
        weights = normalise({"A": Decimal(1), "B": Decimal(-1)}, Decimal(1))
        assert sum(abs(w) for w in weights.values()) == Decimal(1)
        assert weights["A"] == Decimal("0.5")
        assert weights["B"] == Decimal("-0.5")


class TestRebalanceSchedule:
    def test_fires_on_the_first_call(self) -> None:
        """首次必须触发 —— 否则策略要白等一个完整周期才开始建仓。"""
        assert RebalanceSchedule("1d").should_rebalance(T0) is True

    def test_does_not_fire_twice_within_the_same_period(self) -> None:
        schedule = RebalanceSchedule("1d")
        schedule.should_rebalance(T0)
        assert schedule.should_rebalance(T0 + 5 * HOUR) is False

    def test_fires_again_in_the_next_period(self) -> None:
        schedule = RebalanceSchedule("1d")
        schedule.should_rebalance(T0)
        assert schedule.should_rebalance(T0 + 25 * HOUR) is True

    def test_missing_the_exact_boundary_bar_still_rebalances(self) -> None:
        """**桶比较对缺失数据鲁棒。**

        整点那根 bar 缺失时,用"时间戳能否整除周期"的写法会**整个跳过**
        这次调仓,而且悄无声息。桶比较则在新周期的第一根可用 bar 上触发。
        """
        schedule = RebalanceSchedule("1d")
        schedule.should_rebalance(T0)
        # 恰好 00:00 那根缺了,下一根可用的是 03:00
        assert schedule.should_rebalance(T0 + 27 * HOUR) is True

    def test_weekly_uses_iso_weeks_not_offset_from_start(self) -> None:
        """ISO 周让周界固定在周一,与回测起始日期无关 —— 否则同一个策略
        换个起点就在不同的星期几调仓,结果不可比。"""
        monday = datetime(2026, 1, 5, tzinfo=UTC)
        assert bucket_of(monday, "1w") != bucket_of(monday - timedelta(days=1), "1w")
        assert bucket_of(monday, "1w") == bucket_of(monday + timedelta(days=6), "1w")

    def test_four_hour_buckets(self) -> None:
        assert bucket_of(T0, "4h") == bucket_of(T0 + 3 * HOUR, "4h")
        assert bucket_of(T0, "4h") != bucket_of(T0 + 4 * HOUR, "4h")

    def test_predicate_is_supported(self) -> None:
        """谓词比 cron 更通用,且不引入依赖。"""
        schedule = RebalanceSchedule(lambda ts: ts.hour == 12)
        assert schedule.should_rebalance(T0.replace(hour=12)) is True
        assert schedule.should_rebalance(T0.replace(hour=11)) is False

    def test_unknown_period_is_rejected_loudly(self) -> None:
        with pytest.raises(ValueError, match="未知调仓周期"):
            RebalanceSchedule("3 weeks")


class TestReturnsFromCloses:
    def test_simple_returns(self) -> None:
        closes = np.array([100.0, 110.0, 99.0])
        assert returns_from_closes(closes) == pytest.approx([0.1, -0.1])

    def test_too_short_yields_empty(self) -> None:
        assert len(returns_from_closes(np.array([100.0]))) == 0

    def test_zero_price_does_not_blow_up(self) -> None:
        result = returns_from_closes(np.array([0.0, 100.0]))
        assert np.all(np.isfinite(result))


class TestRotationBaseClass:
    """基类把打分变成仓位,策略作者只写 `rank()`。"""

    SYMBOLS: ClassVar[list[str]] = [
        "A/USDT:USDT", "B/USDT:USDT", "C/USDT:USDT", "D/USDT:USDT", "E/USDT:USDT"
    ]

    def _run(self, strategy: RotationStrategy, n: int = 200):
        drifts = [0.004, 0.002, 0.0, -0.002, -0.004]  # A 最强、E 最弱
        bars = {
            s: trending_bars(n, 100.0, d, seed=1000 + i)
            for i, (s, d) in enumerate(zip(self.SYMBOLS, drifts, strict=True))
        }
        specs = {s: spec(s) for s in self.SYMBOLS}
        listings = {s: Listing(symbol=s, listed_at=T0) for s in self.SYMBOLS}
        timeline = list(build_timeline(bars, listings, HOUR))
        panels = {s: SymbolPanel.from_klines(bars[s]) for s in self.SYMBOLS}

        engine = BacktestEngine(
            specs,
            Account(wallet_balance=Decimal(1_000_000), margin_mode=MarginMode.CROSS),
            strategy,
            BacktestConfig(),
            panels=panels,
        )
        return engine.run(timeline)

    def test_only_rank_is_required(self) -> None:
        """子类只实现 `rank()` 就能跑 —— 这是基类存在的全部意义。"""

        class Minimal(RotationStrategy):
            top_n = 2

            def rank(self, ctx: Context) -> dict[str, float]:
                return {s: float(len(s)) for s in ctx.universe}

        result = self._run(Minimal(), n=60)
        assert result.fills, "只写 rank() 的策略也应当能建仓"

    def test_base_class_without_rank_raises(self) -> None:
        class Broken(RotationStrategy):
            pass

        with pytest.raises(NotImplementedError, match="rank"):
            self._run(Broken(), n=30)

    def test_holds_only_top_n_symbols(self) -> None:
        strategy = MomentumRotation()
        strategy.top_n = 2
        result = self._run(strategy)

        held = {s for s, p in result.account.positions.items() if not p.is_flat}
        assert len(held) <= 2

    def test_momentum_picks_the_strongest_trends(self) -> None:
        """漂移最强的 A、B 应当被选中,最弱的 E 不应当。"""
        strategy = MomentumRotation()
        strategy.top_n = 2
        result = self._run(strategy)

        held = {s for s, p in result.account.positions.items() if not p.is_flat}
        assert "A/USDT:USDT" in held
        assert "E/USDT:USDT" not in held

    def test_rebalance_period_controls_trade_frequency(self) -> None:
        """1d 调仓的成交次数应当明显少于 4h 调仓。"""

        class Daily(MomentumRotation):
            rebalance = "1d"

        class FourHourly(MomentumRotation):
            rebalance = "4h"

        daily = self._run(Daily())
        frequent = self._run(FourHourly())
        assert len(frequent.fills) > len(daily.fills)

    def test_records_every_rebalance_plan(self) -> None:
        """调仓计划要留档 —— 执行约束扭曲了组合而不自知是回测失真的常见来源。

        `plans` 存的是 `(时刻, 计划)` 二元组(Task 21:调仓明细要能按时间
        查看),不是裸的 `RebalancePlan` 列表。

        **`target_weights` 可以是空的,那不是"没留档"而是留档了"这一刻
        应当空仓"。** 预热期数据不足时 `rank()` 不给分(见 `MomentumRotation`
        的"数据不足就不给分"),此前这种 bar 直接不产出计划——那正是
        `tests/test_rotation_flat.py` 修掉的缺陷:策略想空仓却被静默地
        扛着仓位。所以这里只断言每条计划都带时刻,再单独确认确实产出过
        非空的目标权重(否则这个策略压根没交易过,别的测试早就该红)。
        """
        strategy = MomentumRotation()
        self._run(strategy)
        assert strategy.plans
        assert all(ts is not None for ts, _ in strategy.plans)
        assert any(plan.target_weights for _, plan in strategy.plans)

    def test_long_only_by_default(self) -> None:
        strategy = MomentumRotation()
        result = self._run(strategy)
        assert all(p.qty >= 0 for p in result.account.positions.values())

    def test_allow_short_opens_both_legs(self) -> None:
        class LongShort(MomentumRotation):
            top_n = 2
            allow_short = True

        result = self._run(LongShort())
        quantities = [p.qty for p in result.account.positions.values() if not p.is_flat]
        assert any(q > 0 for q in quantities), "应当有多头腿"
        assert any(q < 0 for q in quantities), "应当有空头腿"

    def test_short_leg_never_overlaps_the_long_leg(self) -> None:
        """标的不够分两腿时优先保住多头 —— "同时多空同一个标的"是自相矛盾的。"""

        class Greedy(MomentumRotation):
            top_n = 5  # 与标的池一样大,两腿必然重叠
            allow_short = True

        strategy = Greedy()
        self._run(strategy)
        for _ts, plan in strategy.plans:
            longs = {s for s, w in plan.target_weights.items() if w > 0}
            shorts = {s for s, w in plan.target_weights.items() if w < 0}
            assert not (longs & shorts)

    def test_all_four_weightings_run_end_to_end(self) -> None:
        for scheme in Weighting:
            class Configured(MomentumRotation):
                weighting = scheme

            result = self._run(Configured())
            assert result.fills, f"{scheme.value} 方案下应当能建仓"

    def test_leverage_scales_exposure(self) -> None:
        class Levered(MomentumRotation):
            leverage = Decimal(3)

        plain = self._run(MomentumRotation())
        levered = self._run(Levered())

        def gross(result) -> Decimal:  # type: ignore[no-untyped-def]
            return sum((abs(p.qty) for p in result.account.positions.values()), Decimal(0))

        assert gross(levered) > gross(plain)


class TestExampleStrategies:
    SYMBOLS = TestRotationBaseClass.SYMBOLS

    def test_volatility_adjusted_momentum_runs(self) -> None:
        result = TestRotationBaseClass()._run(VolatilityAdjustedMomentum(), n=300)
        assert result.fills

    def test_momentum_skips_symbols_with_insufficient_history(self) -> None:
        """**数据不足不给分,而不是给 0 分。**

        给 0 分会让刚上市、什么都没发生的标的排在所有下跌标的之前 ——
        纯噪声,而且系统性偏向新标的。
        """
        strategy = MomentumRotation()
        strategy.lookback = 500  # 远超可用历史
        result = TestRotationBaseClass()._run(strategy, n=100)
        assert result.fills == [], "历史不足时不该建任何仓位"

    def test_funding_carry_prefers_the_most_negative_rate(self) -> None:
        """费率为负时空头付钱给多头 → 应当做多费率最负的合约。"""
        strategy = FundingCarry()
        strategy.top_n = 1
        strategy.update_rates(
            {
                "A/USDT:USDT": 0.0010,
                "B/USDT:USDT": 0.0001,
                "C/USDT:USDT": -0.0008,   # 最负 → 应被选中做多
                "D/USDT:USDT": 0.0005,
                "E/USDT:USDT": 0.0003,
            }
        )
        result = TestRotationBaseClass()._run(strategy, n=60)
        held = {s for s, p in result.account.positions.items() if not p.is_flat}
        assert held == {"C/USDT:USDT"}


class _UniverseOnlyContext:
    """`FundingCarry.rank()` 只碰 `ctx.universe`,构造一整个 `Context`(要面板、
    游标、时间轴)只会把这几条测试埋进无关的搭建代码里。用最小替身,并且把
    "只用到 universe"这个前提写在这儿——哪天 rank() 开始用别的字段,这个替身
    会当场 AttributeError,而不是悄悄给出错误答案。"""

    def __init__(self, symbols: list[str]) -> None:
        self.universe = list(symbols)


def _ctx_with_universe(symbols: list[str]) -> Any:
    return _UniverseOnlyContext(symbols)


class TestFundingCarryRemembersRates:
    """**每个 `FundingEvent` 只带那一瞬间结算的几个合约**,而不同合约的结算
    周期不同(实测 Gate.io 有 8h/4h/1h),所以任何时刻通常只有两三个在结算。

    整个替换掉的话,策略在每个时刻只"知道"那两三个,`top_n` 就形同虚设。
    实测:标的池 16 个、top_n 设成 1/3/5,每次调仓的非零持仓数中位数**都是
    2**;`allow_short` 在 top_n=5 时空头权重是 **0** 个。
    """

    def test_rates_accumulate_across_settlements(self) -> None:
        strategy = FundingCarry()
        strategy.update_rates({"BTC/USDT:USDT": -0.001})
        strategy.update_rates({"ETH/USDT:USDT": 0.002})
        strategy.update_rates({"SOL/USDT:USDT": -0.003})

        ctx = _ctx_with_universe(["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"])
        scores = strategy.rank(ctx)
        # 三次结算各带一个合约 —— 合并之后三个都还在。
        assert set(scores) == {"BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"}
        # 打分是 −费率:费率最负的排最前(最该做多)。
        assert scores["SOL/USDT:USDT"] > scores["BTC/USDT:USDT"] > scores["ETH/USDT:USDT"]

    def test_a_newer_rate_overwrites_the_older_one_for_the_same_symbol(self) -> None:
        strategy = FundingCarry()
        strategy.update_rates({"BTC/USDT:USDT": -0.001})
        strategy.update_rates({"BTC/USDT:USDT": 0.005})

        ctx = _ctx_with_universe(["BTC/USDT:USDT"])
        assert strategy.rank(ctx)["BTC/USDT:USDT"] == -0.005

    def test_symbols_outside_the_universe_are_dropped(self) -> None:
        """保留旧值不能让已下架的标的一直挂着 —— `rank()` 按 `ctx.universe` 过滤。"""
        strategy = FundingCarry()
        strategy.update_rates({"BTC/USDT:USDT": -0.001, "DEAD/USDT:USDT": -0.9})
        ctx = _ctx_with_universe(["BTC/USDT:USDT"])
        assert set(strategy.rank(ctx)) == {"BTC/USDT:USDT"}
