"""因子计算引擎(Task 27)。

**每个因子的预期值都是手算出来的,不是拿实现自己的输出去断言自己。**
`test_kernel_matching.py` 已经在这个项目里留下过反面教材:早期测试断言
写的是实现算出来的数字,真正的 bug(合约乘数多乘一次)因此完全没被
测试网住。这里的用例特意选好算的整数,断言时把公式在注释里重新写一遍。
"""

import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.domain.market_data import FundingRate, Kline, OpenInterestPoint
from app.factors.base import cross_sectional_rank
from app.factors.library import (
    RSI,
    CrossSectionalMomentum,
    Drawdown,
    FundingRateFactor,
    Momentum,
    OpenInterestChange,
    PriceVolumeDivergence,
    Volatility,
    VolatilityRegime,
    VolumeRatio,
)
from app.factors.panel import Panel, build_panel
from app.factors.registry import (
    UnknownFactorError,
    get_factor,
    list_factors,
    max_lookback,
)

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"


def bar(i: int, close: float, volume: float = 100.0) -> Kline:
    return Kline(
        open_time=T0 + i * HOUR,
        open=Decimal(str(close)), high=Decimal(str(close)), low=Decimal(str(close)),
        close=Decimal(str(close)), volume=Decimal(str(volume)),
        quote_volume=Decimal(str(close * volume)), trades=1,
    )


def panel_from_closes(closes: dict[str, list[float]], volumes: dict[str, list[float]] | None = None) -> Panel:
    klines = {
        symbol: [bar(i, c, (volumes or {}).get(symbol, [100.0] * len(series))[i])
                 for i, c in enumerate(series)]
        for symbol, series in closes.items()
    }
    return build_panel(klines)


class TestMomentum:
    def test_matches_hand_computed_cumulative_return(self) -> None:
        """21 根 bar,收盘价从 100 涨到 120:momentum_20 = 120/100 - 1 = 0.2。"""
        closes = [100.0 + i for i in range(21)]  # 100, 101, ..., 120
        panel = panel_from_closes({BTC: closes})

        result = Momentum(lookback=20).compute(panel)

        assert math.isclose(result[BTC], 0.2)

    def test_negative_return_when_price_falls(self) -> None:
        closes = [100.0] + [90.0] * 5  # 6 根,lookback=5:90/100 - 1 = -0.1
        panel = panel_from_closes({BTC: closes})

        result = Momentum(lookback=5).compute(panel)

        assert math.isclose(result[BTC], -0.1)

    def test_returns_nan_when_history_is_too_short(self) -> None:
        panel = panel_from_closes({BTC: [100.0, 101.0, 102.0]})  # 只有 3 根,lookback=20
        result = Momentum(lookback=20).compute(panel)
        assert math.isnan(result[BTC])

    def test_name_encodes_the_lookback_period(self) -> None:
        assert Momentum(lookback=7).name == "momentum_7"
        assert Momentum(lookback=60).name == "momentum_60"


class TestVolatility:
    def test_matches_hand_computed_sample_std_of_returns(self) -> None:
        """价格 100, 110, 100, 110:收益率 = [0.1, -1/11, 0.1]。
        样本标准差(ddof=1)手算:mean ≈ 0.03636,squared devs 求和/2 开方。
        """
        closes = [100.0, 110.0, 100.0, 110.0]
        panel = panel_from_closes({BTC: closes})

        returns = [110 / 100 - 1, 100 / 110 - 1, 110 / 100 - 1]
        mean = sum(returns) / len(returns)
        variance = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
        expected = math.sqrt(variance)

        result = Volatility(lookback=3).compute(panel)
        assert math.isclose(result[BTC], expected, rel_tol=1e-9)

    def test_returns_nan_when_history_is_too_short(self) -> None:
        panel = panel_from_closes({BTC: [100.0, 101.0]})
        result = Volatility(lookback=20).compute(panel)
        assert math.isnan(result[BTC])


class TestVolumeRatio:
    def test_matches_hand_computed_mean_ratio(self) -> None:
        """成交量 [10]*15 + [20]*5(共 20 根):short=5 根均量 20,
        long=20 根均量 = (15*10 + 5*20)/20 = 12.5。ratio = 20/12.5 = 1.6。
        """
        closes = [100.0] * 20
        volumes = [10.0] * 15 + [20.0] * 5
        panel = panel_from_closes({BTC: closes}, {BTC: volumes})

        result = VolumeRatio(short_window=5, long_window=20).compute(panel)

        assert math.isclose(result[BTC], 1.6)

    def test_lookback_property_is_the_long_window(self) -> None:
        assert VolumeRatio(short_window=5, long_window=30).lookback == 30

    def test_returns_nan_when_history_shorter_than_long_window(self) -> None:
        panel = panel_from_closes({BTC: [100.0] * 10}, {BTC: [10.0] * 10})
        result = VolumeRatio(short_window=5, long_window=20).compute(panel)
        assert math.isnan(result[BTC])

    def test_computes_at_exactly_long_window_bars_of_history(self) -> None:
        """**回归钉子**:VolumeRatio 直接对原始成交量取均值,不像 Momentum
        那样需要多留一根做差分基准——`long_window` 根历史正好够用,不该被
        拒绝。最初的实现用 `<=` 误判了这个边界,把本该算出来的结果错报成
        NaN,这条用例专门锁住这个边界。
        """
        closes = [100.0] * 20
        volumes = [10.0] * 20  # 全部相同:short 均量 = long 均量,ratio 应为 1.0
        panel = panel_from_closes({BTC: closes}, {BTC: volumes})

        result = VolumeRatio(short_window=5, long_window=20).compute(panel)

        assert math.isclose(result[BTC], 1.0)


class TestOpenInterestChange:
    def test_matches_hand_computed_change_ratio(self) -> None:
        """OI 从 1000 涨到 1500,21 个采样点(lookback=20):1500/1000 - 1 = 0.5。"""
        closes = [100.0] * 21
        klines = {BTC: [bar(i, c) for i, c in enumerate(closes)]}
        oi_values = [1000.0 + i * 25 for i in range(21)]  # 1000 -> 1500,线性
        oi_points = {
            BTC: [OpenInterestPoint(ts=T0 + i * HOUR, oi=Decimal(str(v))) for i, v in enumerate(oi_values)]
        }
        panel = build_panel(klines, oi_by_symbol=oi_points)

        result = OpenInterestChange(lookback=20).compute(panel)

        assert math.isclose(result[BTC], 0.5)

    def test_returns_nan_when_there_is_no_oi_data_at_all(self) -> None:
        """标的完全没有持仓量数据——`build_panel` 补的是全 NaN 列,不是 0。"""
        panel = panel_from_closes({BTC: [100.0] * 21})  # 没传 oi_by_symbol
        result = OpenInterestChange(lookback=20).compute(panel)
        assert math.isnan(result[BTC])


class TestFundingRateFactor:
    def test_matches_hand_computed_mean_after_forward_fill(self) -> None:
        """K 线是每小时一根(0..4 共 5 根),资金费只在第 0 根结算一次
        (rate=0.001)——前向填充后,5 根 bar 上资金费率全是 0.001,
        lookback=3 的均值自然也是 0.001。
        """
        closes = [100.0] * 5
        klines = {BTC: [bar(i, c) for i, c in enumerate(closes)]}
        funding = {BTC: [FundingRate(funding_time=T0, rate=Decimal("0.001"))]}
        panel = build_panel(klines, funding_by_symbol=funding)

        result = FundingRateFactor(lookback=3).compute(panel)

        assert math.isclose(result[BTC], 0.001)

    def test_returns_nan_when_there_is_no_funding_data_at_all(self) -> None:
        panel = panel_from_closes({BTC: [100.0] * 5})
        result = FundingRateFactor(lookback=3).compute(panel)
        assert math.isnan(result[BTC])

    def test_computes_at_exactly_lookback_bars_of_history(self) -> None:
        """同 VolumeRatio 的回归钉子:原始值取均值,`lookback` 根就够。"""
        closes = [100.0, 101.0, 102.0]
        klines = {BTC: [bar(i, c) for i, c in enumerate(closes)]}
        funding = {BTC: [FundingRate(funding_time=T0, rate=Decimal("0.0005"))]}
        panel = build_panel(klines, funding_by_symbol=funding)

        result = FundingRateFactor(lookback=3).compute(panel)

        assert math.isclose(result[BTC], 0.0005)


class TestPriceVolumeDivergence:
    def test_perfect_positive_correlation_when_price_and_volume_move_together(self) -> None:
        """价格与成交量按完全相同的比例同步上涨:相关系数必须是 1(线性正相关)。"""
        closes = [100.0 * (1.1**i) for i in range(10)]
        volumes = [100.0 * (1.1**i) for i in range(10)]
        panel = panel_from_closes({BTC: closes}, {BTC: volumes})

        result = PriceVolumeDivergence(lookback=9).compute(panel)

        assert math.isclose(result[BTC], 1.0, abs_tol=1e-9)

    def test_perfect_negative_correlation_when_they_move_oppositely(self) -> None:
        closes = [100.0 * (1.1**i) for i in range(10)]
        volumes = [100.0 * (1.1 ** (9 - i)) for i in range(10)]  # 反向排列
        panel = panel_from_closes({BTC: closes}, {BTC: volumes})

        result = PriceVolumeDivergence(lookback=9).compute(panel)

        assert result[BTC] < 0


class TestRSI:
    def test_all_gains_gives_rsi_of_100(self) -> None:
        """连续上涨、没有任何下跌:avg_loss = 0,RSI 定义上封顶在 100。"""
        closes = [100.0 + i for i in range(15)]  # 严格递增
        panel = panel_from_closes({BTC: closes})

        result = RSI(lookback=14).compute(panel)

        assert result[BTC] == 100.0

    def test_matches_hand_computed_value_for_a_mixed_series(self) -> None:
        """涨跌交替:100→110(+10)→100(-10)→110(+10)→100(-10)。
        4 次变动,avg_gain = (10+10)/4 = 5,avg_loss = (10+10)/4 = 5,
        RS = 1,RSI = 100 - 100/(1+1) = 50。
        """
        closes = [100.0, 110.0, 100.0, 110.0, 100.0]
        panel = panel_from_closes({BTC: closes})

        result = RSI(lookback=4).compute(panel)

        assert math.isclose(result[BTC], 50.0)


class TestCrossSectionalRank:
    def test_matches_hand_computed_percentile_ranks(self) -> None:
        import pandas as pd

        values = pd.Series({BTC: 3.0, ETH: 1.0, "SOL/USDT:USDT": 2.0})
        ranked = cross_sectional_rank(values)

        assert ranked[ETH] == 1 / 3
        assert ranked["SOL/USDT:USDT"] == 2 / 3
        assert ranked[BTC] == 1.0

    def test_nan_values_are_excluded_from_the_ranking_base(self) -> None:
        import pandas as pd

        values = pd.Series({BTC: 1.0, ETH: float("nan"), "SOL/USDT:USDT": 2.0})
        ranked = cross_sectional_rank(values)

        assert math.isnan(ranked[ETH])
        # 排名基数是 2(排除 NaN),不是 3——否则 BTC/SOL 的分位数会被稀释。
        assert ranked[BTC] == 0.5
        assert ranked["SOL/USDT:USDT"] == 1.0


class TestBuildPanel:
    def test_forward_fills_sparse_funding_data_onto_the_kline_timeline(self) -> None:
        klines = {BTC: [bar(i, 100.0) for i in range(5)]}
        funding = {BTC: [FundingRate(funding_time=T0, rate=Decimal("0.002"))]}
        panel = build_panel(klines, funding_by_symbol=funding)

        # 只在第 0 根结算过一次,之后 4 根都该沿用同一个值,而不是变成 NaN。
        assert list(panel.funding_rate[BTC]) == [0.002] * 5

    def test_symbols_with_no_funding_data_get_an_all_nan_column_not_a_missing_column(self) -> None:
        """至少一个标的有资金费数据、另一个完全没有——没有数据的那个标的
        必须仍然作为一列存在(全 NaN),不能在按 symbol 取值时直接 KeyError。
        """
        klines = {BTC: [bar(i, 100.0) for i in range(3)], ETH: [bar(i, 50.0) for i in range(3)]}
        funding = {BTC: [FundingRate(funding_time=T0, rate=Decimal("0.001"))]}
        panel = build_panel(klines, funding_by_symbol=funding)

        assert ETH in panel.funding_rate.columns
        assert panel.funding_rate[ETH].isna().all()

    def test_ragged_symbol_histories_are_aligned_with_nan_not_dropped(self) -> None:
        """ETH 比 BTC 晚上市(历史更短)——面板必须用两者时间戳的并集,
        BTC 缺 ETH 那部分历史的地方留 NaN,不能把 BTC 的早期数据整段砍掉。
        """
        btc_klines = [bar(i, 100.0) for i in range(5)]
        eth_klines = [bar(i, 50.0) for i in range(2, 5)]  # 从第 2 根才开始有数据
        panel = build_panel({BTC: btc_klines, ETH: eth_klines})

        assert len(panel.close.index) == 5
        assert panel.close[ETH].iloc[0] != panel.close[ETH].iloc[0]  # NaN != NaN
        assert panel.close[BTC].iloc[0] == 100.0


class TestRegistry:
    def test_at_least_seven_factors_are_registered(self) -> None:
        assert len(list_factors()) >= 7

    def test_covers_every_category_named_in_the_design_doc(self) -> None:
        names = {f.name for f in list_factors()}
        assert any(n.startswith("momentum_") for n in names)
        assert any(n.startswith("volatility_") for n in names)
        assert any(n.startswith("volume_ratio_") for n in names)
        assert any(n.startswith("oi_change_") for n in names)
        assert any(n.startswith("funding_rate_") for n in names)
        assert any(n.startswith("price_volume_divergence_") for n in names)
        assert any(n.startswith("rsi_") for n in names)

    def test_get_unknown_factor_raises(self) -> None:
        try:
            get_factor("does_not_exist")
            raise AssertionError("应当抛出 UnknownFactorError")
        except UnknownFactorError:
            pass

    def test_max_lookback_is_the_largest_registered_lookback(self) -> None:
        largest = max(f.lookback for f in list_factors())
        assert max_lookback() == largest


class TestCrossSectionalMomentum:
    """横截面动量:回答"它比同期其他币强多少",不是"它自己涨了多少"。
    市场普涨时绝对动量几乎所有标的同号,对"选哪几个"提供不了区分度。"""

    def test_market_wide_move_is_removed(self) -> None:
        """三个标的分别涨 10%/20%/30%——绝对动量全为正,但截面 z-score 必须
        有正有负(均值被减掉)。这正是它与 `Momentum` 的本质区别。"""
        panel = panel_from_closes({
            "A/USDT:USDT": [100.0] * 20 + [110.0],
            "B/USDT:USDT": [100.0] * 20 + [120.0],
            "C/USDT:USDT": [100.0] * 20 + [130.0],
        })

        result = CrossSectionalMomentum(lookback=20).compute(panel)

        assert result["A/USDT:USDT"] < 0
        assert math.isclose(result["B/USDT:USDT"], 0.0, abs_tol=1e-9)
        assert result["C/USDT:USDT"] > 0
        # 绝对动量对照:三个都是正的,毫无区分度。
        absolute = Momentum(lookback=20).compute(panel)
        assert all(absolute[s] > 0 for s in absolute.index)

    def test_identical_returns_give_zero_not_nan(self) -> None:
        """全部标的涨幅一致时"相对强弱"没有信息量——返回 0(真实结论:
        跟大家一样),不是 NaN(会让这些标的被下游整体丢弃)。"""
        panel = panel_from_closes({
            "A/USDT:USDT": [100.0] * 20 + [110.0],
            "B/USDT:USDT": [100.0] * 20 + [110.0],
        })
        result = CrossSectionalMomentum(lookback=20).compute(panel)
        assert all(v == 0.0 for v in result)


class TestVolatilityRegime:
    def test_greater_than_one_when_volatility_expands(self) -> None:
        # 前 55 根平静(±0.1),最后 5 根剧烈(±5)
        closes = [100.0 + (0.1 if i % 2 else -0.1) for i in range(56)]
        closes += [100.0 + (5.0 if i % 2 else -5.0) for i in range(5)]
        panel = panel_from_closes({BTC: closes})

        result = VolatilityRegime(short_window=5, long_window=60).compute(panel)

        assert result[BTC] > 1.0

    def test_lookback_is_the_long_window(self) -> None:
        """数据够不够由长窗口决定——短窗口够了但长窗口不够时结果没有意义。"""
        assert VolatilityRegime(short_window=5, long_window=60).lookback == 60


class TestDrawdown:
    def test_zero_at_a_new_high(self) -> None:
        panel = panel_from_closes({BTC: [100.0 + i for i in range(21)]})  # 一路新高
        result = Drawdown(lookback=20).compute(panel)
        assert math.isclose(result[BTC], 0.0)

    def test_negative_after_falling_from_the_peak(self) -> None:
        closes = [100.0] * 10 + [200.0] + [150.0] * 10  # 峰值 200,现价 150
        panel = panel_from_closes({BTC: closes})
        result = Drawdown(lookback=20).compute(panel)
        assert math.isclose(result[BTC], 150.0 / 200.0 - 1.0)

    def test_distinguishes_round_trip_from_flat(self) -> None:
        """动量看不出的区别:先涨后跌回原地 vs 一路横盘,累计收益都是 0,
        但回撤天差地别。"""
        round_trip = panel_from_closes({BTC: [100.0] * 5 + [200.0] + [100.0] * 15})
        flat = panel_from_closes({BTC: [100.0] * 21})

        assert Drawdown(lookback=20).compute(round_trip)[BTC] < -0.4
        assert math.isclose(Drawdown(lookback=20).compute(flat)[BTC], 0.0)
        # 动量对照:两者都是 0,区分不出来。
        assert math.isclose(Momentum(lookback=20).compute(round_trip)[BTC], 0.0)
        assert math.isclose(Momentum(lookback=20).compute(flat)[BTC], 0.0)
