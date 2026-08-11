"""因子评价工具(DESIGN.md §5.4):IC/RankIC 时序、分层回测、衰减曲线、
相关性矩阵——让因子分析从"算个数"变成"能判断因子有没有用"。

**标的池只有 10-20 个,统计显著性天然偏弱。** 这条约束贯穿整个模块:
`ICSummary` 强制带上横截面样本量与置信区间,分层数给出合理性建议而不是
放任调用方选一个在小样本下毫无意义的层数。省略这些不确定性信息,会让
"这个因子有效"这句话看起来比实际靠谱得多。
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np
import pandas as pd
from scipy import stats


def forward_returns(close: pd.DataFrame, horizon: int) -> pd.DataFrame:
    """`horizon` 根 bar 之后的前瞻收益率——`shift(-horizon)` 把未来值搬到
    当前行,是这个函数**唯一**允许出现"未来"字样的地方:它产出的结果本身
    就是标注了"这是评价用的前瞻收益,不是可以喂给策略的信号"。
    """
    return close.shift(-horizon) / close - 1


def compute_ic_series(
    factor: pd.DataFrame, returns: pd.DataFrame, method: str = "pearson"
) -> tuple[pd.Series, pd.Series]:
    """逐个时间点算横截面相关系数(IC 用 `method="pearson"`,RankIC 用
    `"spearman"`)。返回 `(ic_series, cross_section_size)`——后者是每个
    时间点参与计算的标的数,用来算 `ICSummary` 里的平均横截面样本量。

    少于 3 个有效标的的时间点直接跳过——两点必然"相关"(相关系数 ±1 或
    未定义),三点是能谈"相关性"这个概念的最低门槛。
    """
    ic_values: dict[object, float] = {}
    sizes: dict[object, int] = {}
    common_index = factor.index.intersection(returns.index)
    for ts in common_index:
        f_row = factor.loc[ts]
        r_row = returns.loc[ts]
        valid = f_row.notna() & r_row.notna()
        n = int(valid.sum())
        if n < 3:
            continue
        ic = f_row[valid].corr(r_row[valid], method=method)
        ic_values[ts] = ic
        sizes[ts] = n
    return pd.Series(ic_values), pd.Series(sizes)


@dataclass(frozen=True)
class ICSummary:
    mean: float
    std: float
    ir: float
    """信息比率 = mean / std——IC 的"夏普比率"版本,越高说明预测力越稳定。"""

    t_stat: float
    p_value: float
    sample_periods: int
    """参与统计的**时间点数**,不是标的数——这是 t 检验的自由度来源。"""

    avg_cross_section_size: float
    """平均每个时间点参与计算的标的数——标的池小,这个数字天然就小,
    必须和 `mean`/`t_stat` 放在一起看,不能只看 IC 均值本身。
    """

    ci_low: float
    ci_high: float
    """95% 置信区间,用 t 分布(不是正态近似)——小样本下两者差异不小,
    标的池 10-20 个、评价窗口通常也就几十上百个时间点,用正态近似会
    系统性低估区间宽度,显得比实际更显著。
    """


def summarize_ic(ic_series: pd.Series, cross_section_size: pd.Series) -> ICSummary:
    clean = ic_series.dropna()
    n = len(clean)
    if n < 2:
        nan = float("nan")
        return ICSummary(
            mean=clean.iloc[0] if n == 1 else nan, std=nan, ir=nan, t_stat=nan, p_value=nan,
            sample_periods=n, avg_cross_section_size=cross_section_size.mean() if len(cross_section_size) else nan,
            ci_low=nan, ci_high=nan,
        )

    mean = float(clean.mean())
    std = float(clean.std(ddof=1))
    ir = mean / std if std > 0 else float("nan")
    se = std / np.sqrt(n)
    t_stat = mean / se if se > 0 else float("nan")
    p_value = float(2 * (1 - stats.t.cdf(abs(t_stat), df=n - 1))) if se > 0 else float("nan")
    critical = float(stats.t.ppf(0.975, df=n - 1))
    margin = critical * se
    return ICSummary(
        mean=mean, std=std, ir=ir, t_stat=t_stat, p_value=p_value, sample_periods=n,
        avg_cross_section_size=float(cross_section_size.reindex(clean.index).mean()),
        ci_low=mean - margin, ci_high=mean + margin,
    )


def recommended_quantile_count(typical_cross_section_size: int) -> int:
    """分层数的合理性建议:每层至少要有几个标的才谈得上"这一层的平均
    收益"是有意义的统计量,不是一两个标的的运气。经验阈值定在每层 ≥5 个
    标的——`app/factors` 的验收标准明确点名"标的池仅 10-20 个,N 建议 ≤3",
    这条公式在 15 个标的时给出 3,与验收标准的数字吻合不是巧合,是同一个
    "每层至少 5 个"的逻辑推出来的。
    """
    return max(1, typical_cross_section_size // 5)


@dataclass(frozen=True)
class QuantileBacktestResult:
    layer_returns: pd.DataFrame
    """index=时间,columns=层号(1=因子值最低,N=因子值最高)。"""

    n_quantiles: int
    recommended_n_quantiles: int
    is_n_reasonable: bool
    """`n_quantiles <= recommended_n_quantiles` 时为 True——超过建议值不
    强行拒绝(调用方可能有自己的理由),但要让"这个层数在当前标的池规模下
    统计意义存疑"这件事在结果里显式可见,不是只能靠看代码才知道。
    """


def quantile_backtest(
    factor: pd.DataFrame, returns: pd.DataFrame, n_quantiles: int
) -> QuantileBacktestResult:
    """按因子值把标的分成 `n_quantiles` 层,每层算横截面平均前瞻收益。

    层号按因子值**升序**分配(1 = 因子值最低的一层),与因子评价的惯例
    一致:一个"有效"的因子应该让层号与平均收益单调递增(或递减,取决于
    因子是正向还是反向指标),层与层之间收益的单调性正是分层回测存在的
    全部意义。
    """
    common_index = factor.index.intersection(returns.index)
    rows: dict[object, pd.Series] = {}
    typical_size = 0
    for ts in common_index:
        f_row = factor.loc[ts].dropna()
        r_row = returns.loc[ts]
        common_symbols = f_row.index.intersection(r_row.dropna().index)
        if len(common_symbols) < n_quantiles:
            continue
        typical_size = max(typical_size, len(common_symbols))
        ranks = f_row[common_symbols].rank(method="first")
        bins = pd.qcut(ranks, n_quantiles, labels=False) + 1
        rows[ts] = r_row[common_symbols].groupby(bins).mean()

    layer_returns = pd.DataFrame(rows).T.sort_index(axis=1) if rows else pd.DataFrame()
    recommended = recommended_quantile_count(typical_size) if typical_size else n_quantiles
    return QuantileBacktestResult(
        layer_returns=layer_returns, n_quantiles=n_quantiles, recommended_n_quantiles=recommended,
        is_n_reasonable=n_quantiles <= recommended,
    )


def factor_decay(
    factor: pd.DataFrame, close: pd.DataFrame, horizons: Sequence[int], method: str = "pearson"
) -> pd.Series:
    """因子预测力随持有期的变化——index=horizon,value=该持有期下的平均 IC。

    衰减曲线本身就是"这个因子该配多长的调仓周期"这个问题的答案:IC 在
    某个 horizon 见顶之后开始下降,通常就是该因子的有效预测窗口。
    """
    results: dict[int, float] = {}
    for horizon in horizons:
        ic_series, _ = compute_ic_series(factor, forward_returns(close, horizon), method=method)
        results[horizon] = float(ic_series.mean()) if not ic_series.empty else float("nan")
    return pd.Series(results)


def factor_correlation_matrix(factor_panels: Mapping[str, pd.DataFrame]) -> pd.DataFrame:
    """因子两两相关性矩阵——高相关的因子对彼此冗余,同时放进多因子模型
    只是多算了同一个信号两遍。

    每个因子的面板先 `.stack()` 成 `(时间, 标的)` 复合索引的 Series,
    再拼成一个 DataFrame——这样任意两个因子的相关系数,配对的是"同一个
    时间点、同一个标的"的两个值,不是先按时间或标的取均值再比较那种
    会抹掉横截面结构的做法。
    """
    stacked = {name: panel.stack() for name, panel in factor_panels.items()}
    combined = pd.DataFrame(stacked)
    return combined.corr()
