"""因子评价工具(Task 28)。

**两条锚点测试是这个文件存在的核心理由**(验收标准明确要求):用一个
"完美因子"(因子值就是未来收益本身)验证 IC 趋近 1,用一个随机因子验证
IC 趋近 0。两者都不是拿实现自己的输出断言自己——期望值来自因子构造方式
本身的数学性质(完美线性相关 → Pearson 相关系数恒为 1;独立随机变量的
样本相关系数依大数定律趋于 0),不依赖 `compute_ic_series` 的实现细节。
"""

import math

import numpy as np
import pandas as pd

from app.factors.evaluation import (
    compute_ic_series,
    factor_correlation_matrix,
    factor_decay,
    forward_returns,
    quantile_backtest,
    recommended_quantile_count,
    summarize_ic,
)

SYMBOLS = [f"SYM{i}" for i in range(15)]
PERIODS = 60


def _index() -> pd.RangeIndex:
    return pd.RangeIndex(PERIODS)


class TestForwardReturns:
    def test_matches_hand_computed_shifted_return(self) -> None:
        close = pd.DataFrame({"A": [100.0, 110.0, 121.0, 100.0]})
        result = forward_returns(close, horizon=1)
        # t=0 的 1 期前瞻收益 = close[1]/close[0] - 1 = 0.1
        assert math.isclose(result["A"].iloc[0], 0.1)
        assert math.isclose(result["A"].iloc[1], 0.1)
        # 最后一行没有"未来"可看,必须是 NaN,不能悄悄拿别的值顶替。
        assert math.isnan(result["A"].iloc[-1])


class TestPerfectFactor:
    """因子值就是未来收益本身——两者是同一份数据,Pearson 相关系数在数学
    上必须恒为 1(排除浮点误差),这是这条测试断言"IC ≈ 1"的全部依据。
    """

    def test_ic_is_approximately_one(self) -> None:
        rng = np.random.default_rng(42)
        returns = pd.DataFrame(
            rng.normal(size=(PERIODS, len(SYMBOLS))), index=_index(), columns=SYMBOLS
        )
        factor = returns.copy()  # 完美因子:因子值 = 未来收益

        ic_series, sizes = compute_ic_series(factor, returns)
        summary = summarize_ic(ic_series, sizes)

        assert summary.mean > 0.999
        assert summary.sample_periods == PERIODS
        assert summary.avg_cross_section_size == len(SYMBOLS)

    def test_rank_ic_is_also_approximately_one(self) -> None:
        """Spearman(RankIC)同理——顺序完全一致,秩相关系数也该是 1。"""
        rng = np.random.default_rng(7)
        returns = pd.DataFrame(
            rng.normal(size=(PERIODS, len(SYMBOLS))), index=_index(), columns=SYMBOLS
        )
        factor = returns.copy()

        ic_series, _ = compute_ic_series(factor, returns, method="spearman")

        assert ic_series.mean() > 0.999

    def test_top_quantile_earns_more_than_bottom_quantile(self) -> None:
        """分层回测的核心断言:完美因子下,层号越高(因子值越大,同时
        未来收益也越大)平均收益必须越高——单调性是分层回测存在的意义。
        """
        rng = np.random.default_rng(3)
        returns = pd.DataFrame(
            rng.normal(size=(PERIODS, len(SYMBOLS))), index=_index(), columns=SYMBOLS
        )
        factor = returns.copy()

        result = quantile_backtest(factor, returns, n_quantiles=3)

        mean_by_layer = result.layer_returns.mean()
        assert mean_by_layer[3] > mean_by_layer[1], "最高层的平均收益必须高于最低层"


class TestRandomFactor:
    """因子值与未来收益相互独立(各自独立采样的随机数)——依大数定律,
    样本相关系数应当在 0 附近波动,不会系统性偏向任何一个方向。
    """

    def test_ic_is_close_to_zero(self) -> None:
        rng = np.random.default_rng(123)
        returns = pd.DataFrame(
            rng.normal(size=(PERIODS, len(SYMBOLS))), index=_index(), columns=SYMBOLS
        )
        factor = pd.DataFrame(
            rng.normal(size=(PERIODS, len(SYMBOLS))), index=_index(), columns=SYMBOLS
        )

        ic_series, sizes = compute_ic_series(factor, returns)
        summary = summarize_ic(ic_series, sizes)

        assert abs(summary.mean) < 0.15
        # t 统计量不该显著——真随机因子被误判为"有效"是最危险的假阳性。
        assert abs(summary.t_stat) < 3.0


class TestSummarizeIC:
    def test_confidence_interval_contains_the_mean(self) -> None:
        ic_series = pd.Series([0.1, 0.15, 0.05, 0.2, 0.0, 0.12, 0.08])
        sizes = pd.Series([15] * len(ic_series))

        summary = summarize_ic(ic_series, sizes)

        assert summary.ci_low <= summary.mean <= summary.ci_high

    def test_wider_ci_for_fewer_periods_same_variance(self) -> None:
        """样本量越小,t 分布的临界值越大,置信区间理应更宽——这正是
        "标的池小、显著性天然偏弱"这条约束要求必须体现出来的地方。
        """
        small = summarize_ic(pd.Series([0.1, 0.2, 0.0]), pd.Series([15, 15, 15]))
        large = summarize_ic(pd.Series([0.1, 0.2, 0.0] * 10), pd.Series([15] * 30))

        small_width = small.ci_high - small.ci_low
        large_width = large.ci_high - large.ci_low
        assert small_width > large_width

    def test_single_period_has_undefined_std_and_ci(self) -> None:
        summary = summarize_ic(pd.Series([0.3]), pd.Series([15]))
        assert summary.sample_periods == 1
        assert math.isnan(summary.std)
        assert math.isnan(summary.ci_low)


class TestRecommendedQuantileCount:
    def test_matches_the_acceptance_criterion_example(self) -> None:
        """验收标准原话:"标的池仅 10-20 个,N 建议 ≤3"。"""
        assert recommended_quantile_count(15) <= 3
        assert recommended_quantile_count(10) <= 3

    def test_larger_universe_allows_more_layers(self) -> None:
        assert recommended_quantile_count(100) > recommended_quantile_count(15)


class TestQuantileBacktestReasonableness:
    def test_flags_n_quantiles_exceeding_the_recommendation_as_unreasonable(self) -> None:
        rng = np.random.default_rng(5)
        returns = pd.DataFrame(
            rng.normal(size=(PERIODS, len(SYMBOLS))), index=_index(), columns=SYMBOLS
        )
        # 15 个标的分 10 层——每层 1.5 个标的,明显超出合理范围。
        result = quantile_backtest(returns.copy(), returns, n_quantiles=10)
        assert result.is_n_reasonable is False

    def test_does_not_flag_a_reasonable_n(self) -> None:
        rng = np.random.default_rng(5)
        returns = pd.DataFrame(
            rng.normal(size=(PERIODS, len(SYMBOLS))), index=_index(), columns=SYMBOLS
        )
        result = quantile_backtest(returns.copy(), returns, n_quantiles=3)
        assert result.is_n_reasonable is True


class TestFactorDecay:
    def test_ic_stays_positive_across_horizons_for_a_persistent_signal(self) -> None:
        """构造一个"未来 20 根都不再变化"的常数漂移价格序列:漂移率越大,
        任意持有期的前瞻收益也越大——但 `compute_ic_series` 默认用 Pearson
        (线性相关),而复利公式 `(1+drift)^h` 是 drift 的**非线性**(虽然
        单调)函数,horizon 越长,曲率越明显,IC 因此没有理由精确等于 1,
        只要求"始终明显为正、不衰减到接近 0"这个更贴近真实意图的断言。
        漂移率限定在 (0, 0.05) 之间避免 (1+drift) 变号带来的病态行为
        (负数的偶次幂会打乱与 drift 本身的单调关系,那是另一个问题,不是
        这条测试要验证的)。
        """
        rng = np.random.default_rng(9)
        drift = rng.uniform(0.001, 0.05, size=len(SYMBOLS))
        close = pd.DataFrame(
            {s: [100 * (1 + drift[i]) ** t for t in range(40)] for i, s in enumerate(SYMBOLS)}
        )
        factor = pd.DataFrame([drift] * 40, columns=SYMBOLS)

        decay = factor_decay(factor, close, horizons=[1, 5, 10])

        assert (decay > 0.5).all(), f"衰减曲线不该在测试的 horizon 范围内跌到接近 0:{decay.to_dict()}"


class TestFactorCorrelationMatrix:
    def test_a_factor_is_perfectly_correlated_with_itself(self) -> None:
        rng = np.random.default_rng(1)
        panel = pd.DataFrame(rng.normal(size=(20, 5)), columns=[f"S{i}" for i in range(5)])

        matrix = factor_correlation_matrix({"a": panel, "b": panel})

        assert math.isclose(matrix.loc["a", "b"], 1.0)

    def test_a_factor_is_perfectly_anti_correlated_with_its_negation(self) -> None:
        rng = np.random.default_rng(1)
        panel = pd.DataFrame(rng.normal(size=(20, 5)), columns=[f"S{i}" for i in range(5)])

        matrix = factor_correlation_matrix({"a": panel, "b": -panel})

        assert math.isclose(matrix.loc["a", "b"], -1.0)

    def test_independent_factors_have_low_correlation(self) -> None:
        rng = np.random.default_rng(2)
        panel_a = pd.DataFrame(rng.normal(size=(200, 10)), columns=[f"S{i}" for i in range(10)])
        panel_b = pd.DataFrame(rng.normal(size=(200, 10)), columns=[f"S{i}" for i in range(10)])

        matrix = factor_correlation_matrix({"a": panel_a, "b": panel_b})

        assert abs(matrix.loc["a", "b"]) < 0.2
