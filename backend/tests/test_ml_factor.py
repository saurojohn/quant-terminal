"""`MLFactor`(Phase B 内核类)——纯内存计算,不碰数据库/磁盘,用一个
手写的假 `Predictor` 而不是真的 sklearn 模型,这样断言的是 `MLFactor`
自己的拼接/NaN 处理逻辑,不是顺带验证了 sklearn 能不能跑。
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import numpy as np
import pandas as pd

from app.domain.market_data import Kline
from app.factors.ml import MLFactor
from app.factors.panel import Panel, build_panel

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"


def bar(i: int, close: float) -> Kline:
    p = Decimal(str(close))
    return Kline(open_time=T0 + i * HOUR, open=p, high=p, low=p, close=p, volume=Decimal(100), quote_volume=p * 100, trades=1)


def panel_from_closes(closes: dict[str, list[float]]) -> Panel:
    klines = {symbol: [bar(i, c) for i, c in enumerate(series)] for symbol, series in closes.items()}
    return build_panel(klines)


@dataclass(frozen=True)
class _SumPredictor:
    """手算得出的假模型:预测值 = 各特征列之和——断言时能直接复算,
    不依赖任何真实训练出来的系数。"""

    def predict(self, X: pd.DataFrame) -> np.ndarray:
        return X.sum(axis=1).to_numpy()


class TestMLFactorCompute:
    def test_predicts_only_for_symbols_with_complete_features(self) -> None:
        """BTC 30 根 bar(momentum_7/rsi_14 都算得出来),ETH 只有 5 根
        (两个因子都要求 lookback 以上的 bar 数,算不出来,全 NaN)——
        `MLFactor.compute` 必须只对 BTC 出预测,ETH 保持 NaN,不能用 0
        或均值顶替缺失特征去凑一个数字出来。
        """
        btc_closes = [100.0 + i for i in range(30)]
        eth_closes = [50.0, 51.0, 49.0, 52.0, 50.0]
        panel = panel_from_closes({BTC: btc_closes, ETH: eth_closes})

        factor = MLFactor(
            model_id=1, feature_factor_names=("momentum_7", "rsi_14"), model=_SumPredictor()
        )

        result = factor.compute(panel)

        assert result[ETH] != result[ETH], "特征不全的标的必须是 NaN"  # NaN != NaN
        assert result[BTC] == result[BTC], "特征齐全的标的必须给出真实预测值"

    def test_prediction_matches_hand_computed_sum_of_features(self) -> None:
        """不只测"有没有 NaN",还要核对喂给模型的特征值本身是不是对的——
        用 `_SumPredictor` 反推:预测值必须等于 momentum_7 + rsi_14 两个
        因子各自算出来的横截面值相加。
        """
        from app.factors.registry import get_factor

        closes = [100.0 + i for i in range(30)]
        panel = panel_from_closes({BTC: closes})
        factor = MLFactor(
            model_id=2, feature_factor_names=("momentum_7", "rsi_14"), model=_SumPredictor()
        )

        result = factor.compute(panel)

        expected = get_factor("momentum_7").compute(panel)[BTC] + get_factor("rsi_14").compute(panel)[BTC]
        assert result[BTC] == expected

    def test_name_encodes_the_model_id(self) -> None:
        factor = MLFactor(model_id=42, feature_factor_names=("momentum_7",), model=_SumPredictor())
        assert factor.name == "ml_model_42"

    def test_lookback_is_the_max_of_the_underlying_feature_factors(self) -> None:
        """momentum_7 的 lookback=7,rsi_14 的 lookback=14——`MLFactor` 需要
        两者都算得出来才能预测,所以自己的 lookback 必须是两者中较大的那个,
        不能只看第一个特征的 lookback。
        """
        factor = MLFactor(
            model_id=3, feature_factor_names=("momentum_7", "rsi_14"), model=_SumPredictor()
        )
        assert factor.lookback == 14
