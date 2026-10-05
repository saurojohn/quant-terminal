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


@dataclass(frozen=True)
class CrossSectionalMomentum:
    """**横截面**动量:先算各标的的绝对动量,再转成同期截面上的 z-score。

    与 `Momentum` 的区别不是参数不同,是**问的问题不同**。`Momentum` 回答
    "这个币自己涨了多少",在全市场普涨/普跌时几乎所有标的都同号,对
    "选哪几个做多"这个决策提供不了区分度——多头组合本质上变成了做多 beta。
    这个因子回答"它比同期其他币强多少",把市场共同波动那部分抹掉,剩下的
    才是横截面选股真正想要的相对强弱。

    这也是本项目第一个**依赖截面而非仅依赖自身时序**的因子:`compute` 返回
    的 Series 里每个值都取决于同一时刻其他标的的值。
    """

    lookback: int = 20

    @property
    def name(self) -> str:
        return f"xs_momentum_{self.lookback}"

    @property
    def description(self) -> str:
        return f"过去 {self.lookback} 根 bar 收益率在同期横截面上的 z-score(剔除市场共同涨跌)"

    def compute(self, panel: Panel) -> pd.Series:
        close = panel.close
        if len(close.index) <= self.lookback:
            return _nan_series(panel)
        returns = close.iloc[-1] / close.iloc[-1 - self.lookback] - 1
        std = returns.std()
        if not np.isfinite(std) or std == 0:
            # 全部标的涨幅完全一致(或只有一个标的)——此时"相对强弱"没有
            # 任何信息量,返回 0 而不是 NaN:0 表示"跟大家一样",是真实结论;
            # NaN 会让这些标的被下游的排序/筛选整体丢弃。
            return pd.Series(0.0, index=returns.index)
        return (returns - returns.mean()) / std


@dataclass(frozen=True)
class VolatilityRegime:
    """短期波动率 / 长期波动率——衡量**波动率结构**,不是波动率水平本身。

    `Volatility` 告诉你"这个币最近有多颠",但那个绝对值在币种之间不可比
    (小市值币天然更颠)。比值把量纲消掉,回答的是"它现在比自己平时更
    颠还是更稳":> 1 表示波动在放大(常伴随趋势启动或事件冲击),< 1 表示
    在收敛(常见于盘整)。同一个数值对大币小币含义一致,可以直接横截面比较。
    """

    short_window: int = 5
    long_window: int = 60

    @property
    def name(self) -> str:
        return f"vol_regime_{self.short_window}_{self.long_window}"

    @property
    def description(self) -> str:
        return (
            f"最近 {self.short_window} 根 bar 的波动率 / 最近 {self.long_window} 根的波动率"
            "(>1 波动放大,<1 波动收敛)"
        )

    @property
    def lookback(self) -> int:
        return self.long_window

    def compute(self, panel: Panel) -> pd.Series:
        close = panel.close
        if len(close.index) <= self.long_window:
            return _nan_series(panel)
        returns = close.pct_change()
        short = returns.iloc[-self.short_window :].std()
        long = returns.iloc[-self.long_window :].std()
        return (short / long).replace([np.inf, -np.inf], np.nan)


@dataclass(frozen=True)
class Drawdown:
    """当前价格相对区间内最高价的回撤幅度(负值,越负回撤越深)。

    动量类因子只看首尾两点,中间怎么走完全看不见:一个先涨 50% 再跌回来的
    标的,和一个一路横盘的标的,20 日动量可能都接近 0。回撤把"离最高点
    多远"这个信息补上——它是做"抄底反弹"类策略的核心输入,也可以当作
    动量策略的风险过滤器(排除刚从高位崩下来的标的)。
    """

    lookback: int = 20

    @property
    def name(self) -> str:
        return f"drawdown_{self.lookback}"

    @property
    def description(self) -> str:
        return f"当前收盘价相对最近 {self.lookback} 根 bar 最高价的回撤(负值)"

    def compute(self, panel: Panel) -> pd.Series:
        close = panel.close
        if len(close.index) <= self.lookback:
            return _nan_series(panel)
        window = close.iloc[-self.lookback :]
        peak = window.max()
        return (close.iloc[-1] / peak - 1).replace([np.inf, -np.inf], np.nan)


@dataclass(frozen=True)
class FundingMomentum:
    """资金费率的**变化**,不是水平。

    `FundingRateFactor` 给的是"现在资金费多高",而这个因子给的是"它在往
    哪个方向走"。两者信息不重叠:持续高位的资金费意味着多头拥挤(反转
    信号),而快速**转正**的资金费更多反映情绪刚刚发生切换(趋势信号)。
    做资金费套利时,后者对"这笔套利还能持续多久"的判断更有用。

    **`lookback` 是 bar 数,不对齐任何资金费周期。** 第一版这里写的是 8,
    潜台词是"约等于一个 8 小时的资金费周期"——内核纯度扫描器
    (`tests/test_kernel_has_no_exchange_hardcoding.py`)当场把它标了出来,
    而且标得对:实测 Gate.io 有 38%、Binance 有 79% 的合约根本不是 8 小时
    结算。用一个基于错误假设的窗口去算"变化",在那些合约上算出来的是
    跨越了不同数量结算周期的均值,没有一致含义。改成 6 并不是为了绕开
    扫描器,而是承认这个窗口本来就只该是"最近若干根 bar"这个朴素含义;
    真要按资金费周期对齐,得从 `Instrument.funding_interval_hours` 拿,
    那是 adapter 的职责,不属于因子。
    """

    lookback: int = 6

    @property
    def name(self) -> str:
        return f"funding_momentum_{self.lookback}"

    @property
    def description(self) -> str:
        return f"当前资金费率 减去 最近 {self.lookback} 根 bar 的资金费率均值"

    def compute(self, panel: Panel) -> pd.Series:
        funding = panel.funding_rate
        if len(funding.index) <= self.lookback:
            return _nan_series(panel)
        return funding.iloc[-1] - funding.iloc[-self.lookback :].mean()


@dataclass(frozen=True)
class OpenInterestPriceDivergence:
    """持仓量变化方向 与 价格变化方向 的背离。

    单看持仓量增减无法判断多空:持仓量上升可能是多头进场,也可能是空头
    进场。**与价格方向结合**才有解释力,这正是本因子存在的理由:

    * 价涨 + 仓增 → 新多头进场,趋势有资金支撑(返回正值)
    * 价涨 + 仓减 → 空头平仓推动的上涨,缺乏新增买盘(返回负值)

    返回值是两者变化率的乘积符号加权,量纲上是"两个变化率的几何强度"。
    """

    lookback: int = 20

    @property
    def name(self) -> str:
        return f"oi_price_divergence_{self.lookback}"

    @property
    def description(self) -> str:
        return (
            f"最近 {self.lookback} 根 bar 的持仓量变化率 × 价格变化率"
            "(正=价量同向的趋势,负=平仓驱动的行情)"
        )

    def compute(self, panel: Panel) -> pd.Series:
        close, oi = panel.close, panel.open_interest
        if len(close.index) <= self.lookback or len(oi.index) <= self.lookback:
            return _nan_series(panel)
        price_change = close.iloc[-1] / close.iloc[-1 - self.lookback] - 1
        oi_change = oi.iloc[-1] / oi.iloc[-1 - self.lookback] - 1
        return (price_change * oi_change).replace([np.inf, -np.inf], np.nan)
