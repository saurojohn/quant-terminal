"""内置因子注册表(Task 27)。

新增因子的全部步骤:在 `library.py` 实现一个类,在这里加一行——不需要
改动服务层的批量计算逻辑或落库代码,那些代码只认 `Factor` 协议,不知道
具体因子有多少个、叫什么。
"""

from app.factors.base import Factor
from app.factors.library import (
    RSI,
    CrossSectionalMomentum,
    Drawdown,
    FundingMomentum,
    FundingRateFactor,
    Momentum,
    OpenInterestChange,
    OpenInterestPriceDivergence,
    PriceVolumeDivergence,
    Volatility,
    VolatilityRegime,
    VolumeRatio,
)

FACTORS: dict[str, Factor] = {
    f.name: f
    for f in (
        Momentum(lookback=7),
        Momentum(lookback=20),
        Momentum(lookback=60),
        Volatility(lookback=20),
        VolumeRatio(short_window=5, long_window=20),
        OpenInterestChange(lookback=20),
        FundingRateFactor(lookback=3),
        PriceVolumeDivergence(lookback=20),
        RSI(lookback=14),
        # 横截面/结构类(实盘 Phase 5 扩充)——前面那批全是"这个标的自己
        # 怎么样",这几个回答的是"它相对同期其他标的怎么样"和"它的波动/
        # 持仓结构在起什么变化",对横截面选股是不同维度的信息。
        CrossSectionalMomentum(lookback=20),
        CrossSectionalMomentum(lookback=60),
        VolatilityRegime(short_window=5, long_window=60),
        Drawdown(lookback=20),
        FundingMomentum(lookback=6),
        OpenInterestPriceDivergence(lookback=20),
    )
}


class UnknownFactorError(ValueError):
    """请求了注册表里不存在的因子 name。"""


def list_factors() -> list[Factor]:
    return [FACTORS[name] for name in sorted(FACTORS)]


def get_factor(name: str) -> Factor:
    factor = FACTORS.get(name)
    if factor is None:
        raise UnknownFactorError(f"未知因子 {name!r},可选:{', '.join(sorted(FACTORS))}")
    return factor


def max_lookback() -> int:
    """批量计算时用来决定至少要拉多少根历史 K 线——取所有已注册因子里
    最大的 `lookback`,不足这个长度的标的,再"最挑剔"的因子也算不出来。
    """
    return max(f.lookback for f in FACTORS.values())
