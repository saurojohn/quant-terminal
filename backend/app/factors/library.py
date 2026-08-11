"""内置因子(DESIGN.md §5.4):多周期动量、波动率、成交量比、持仓量变化、
资金费率、价量背离、RSI。

**每个因子在数据不足时返回全 NaN,不是拿不完整窗口硬算一个数字**——
`len(panel.close.index) <= self.lookback` 这条判断在每个 `compute` 里
重复出现,是刻意的:错误的因子值比"这个标的暂时算不出来"危险得多,
排名/筛选阶段会把一个基于半截窗口算出的数字当成正常值处理。
"""

from dataclasses import dataclass

import numpy as np
import pandas as pd

from app.factors.panel import Panel


def _nan_series(panel: Panel) -> pd.Series:
    return pd.Series(float("nan"), index=panel.symbols)


@dataclass(frozen=True)
class Momentum:
    """过去 `lookback` 根 bar 的累计收益率——多周期动量通过实例化多个不同
    `lookback` 的 `Momentum` 达成(注册表里注册 momentum_7/20/60),不是
    因子类本身要感知"多周期"这个概念。
    """

    lookback: int = 20

    @property
    def name(self) -> str:
        return f"momentum_{self.lookback}"

    @property
    def description(self) -> str:
        return f"过去 {self.lookback} 根 bar 的累计收益率:close[-1] / close[-1-N] - 1"

    def compute(self, panel: Panel) -> pd.Series:
        close = panel.close
        if len(close.index) <= self.lookback:
            return _nan_series(panel)
        return close.iloc[-1] / close.iloc[-1 - self.lookback] - 1


@dataclass(frozen=True)
class Volatility:
    """过去 `lookback` 根 bar 收益率的标准差(已实现波动率,未年化——
    年化只是乘一个常数,横截面排名不受影响,不必引入 bar 周期这个额外
    输入)。
    """

    lookback: int = 20

    @property
    def name(self) -> str:
        return f"volatility_{self.lookback}"

    @property
    def description(self) -> str:
        return f"过去 {self.lookback} 根 bar 收益率的标准差"

    def compute(self, panel: Panel) -> pd.Series:
        close = panel.close
        if len(close.index) <= self.lookback:
            return _nan_series(panel)
        returns = close.pct_change().iloc[-self.lookback :]
        return returns.std()


@dataclass(frozen=True)
class VolumeRatio:
    """近期均量 / 更长周期均量——放量因子,>1 表示近期成交比历史均值活跃。"""

    short_window: int = 5
    long_window: int = 20

    @property
    def name(self) -> str:
        return f"volume_ratio_{self.short_window}_{self.long_window}"

    @property
    def description(self) -> str:
        return f"最近 {self.short_window} 根均量 / 最近 {self.long_window} 根均量"

    @property
    def lookback(self) -> int:
        return self.long_window

    def compute(self, panel: Panel) -> pd.Series:
        volume = panel.volume
        # 直接对原始成交量取滚动均值(不经 pct_change/diff),`long_window`
        # 根原始数据就够——不像 Momentum/Volatility 那类用了 pct_change 的
        # 因子需要多留一根做差分基准,这里用 `<=` 会白白多拒绝一根本该
        # 算得出来的边界情形。
        if len(volume.index) < self.long_window:
            return _nan_series(panel)
        short = volume.iloc[-self.short_window :].mean()
        long = volume.iloc[-self.long_window :].mean()
        return (short / long).replace([np.inf, -np.inf], np.nan)


@dataclass(frozen=True)
class OpenInterestChange:
    """持仓量相对 `lookback` 根 bar 前的变化率——加密永续特有的强因子,
    持仓量放大往往预示趋势的强度而非价格本身。
    """

    lookback: int = 20

    @property
    def name(self) -> str:
        return f"oi_change_{self.lookback}"

    @property
    def description(self) -> str:
        return f"持仓量相对 {self.lookback} 根 bar 前的变化率"

    def compute(self, panel: Panel) -> pd.Series:
        oi = panel.open_interest
        if len(oi.index) <= self.lookback:
            return _nan_series(panel)
        current = oi.iloc[-1]
        past = oi.iloc[-1 - self.lookback]
        return (current / past - 1).replace([np.inf, -np.inf], np.nan)


@dataclass(frozen=True)
class FundingRateFactor:
    """最近 `lookback` 根 bar 内(前向填充后)资金费率的均值——资金费率
    本身就是加密永续独有的强因子(DESIGN.md §5.4),不需要额外加工。
    """

    lookback: int = 3

    @property
    def name(self) -> str:
        return f"funding_rate_{self.lookback}"

    @property
    def description(self) -> str:
        return f"最近 {self.lookback} 根 bar 的资金费率均值(已前向填充对齐到 K 线时间轴)"

    def compute(self, panel: Panel) -> pd.Series:
        funding = panel.funding_rate
        # 同 VolumeRatio 的理由:直接对原始值取均值,不经 pct_change/diff,
        # `lookback` 根就够,不需要多留一根。
        if len(funding.index) < self.lookback:
            return _nan_series(panel)
        return funding.iloc[-self.lookback :].mean()


@dataclass(frozen=True)
class PriceVolumeDivergence:
    """价格收益率与成交量变化率的相关系数——接近 1 表示价涨量增/价跌量缩
    (量价配合),接近 -1 或 0 表示背离(价涨量缩这类走势缺乏确认)。
    """

    lookback: int = 20

    @property
    def name(self) -> str:
        return f"price_volume_divergence_{self.lookback}"

    @property
    def description(self) -> str:
        return f"过去 {self.lookback} 根 bar 价格收益率与成交量变化率的相关系数"

    def compute(self, panel: Panel) -> pd.Series:
        close = panel.close
        volume = panel.volume
        if len(close.index) <= self.lookback:
            return _nan_series(panel)
        price_returns = close.pct_change().iloc[-self.lookback :]
        volume_changes = volume.pct_change().iloc[-self.lookback :]
        return price_returns.corrwith(volume_changes)


@dataclass(frozen=True)
class RSI:
    """经典相对强弱指标,值域 [0, 100]。"""

    lookback: int = 14

    @property
    def name(self) -> str:
        return f"rsi_{self.lookback}"

    @property
    def description(self) -> str:
        return f"{self.lookback} 周期相对强弱指标"

    def compute(self, panel: Panel) -> pd.Series:
        close = panel.close
        if len(close.index) <= self.lookback:
            return _nan_series(panel)
        delta = close.diff()
        gain = delta.clip(lower=0)
        loss = -delta.clip(upper=0)
        avg_gain = gain.iloc[-self.lookback :].mean()
        avg_loss = loss.iloc[-self.lookback :].mean()
        rs = avg_gain / avg_loss
        return 100 - (100 / (1 + rs))
