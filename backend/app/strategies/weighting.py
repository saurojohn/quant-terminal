"""权重分配方案(Task 19)。

四种方案都是**纯函数**:输入打分/波动率/协方差,输出 `symbol -> 权重`。
与策略基类分开,是为了让数值本身能脱离整个回测单测——权重算错不会报错,
只会让组合悄悄变成另一个东西。

**关于 `INVERSE_VOL` 与 `RISK_PARITY` 的区别 —— 它们不是一回事。**

* **逆波动率**:`w_i ∝ 1/σ_i`,**完全忽略相关性**。两个高度相关的标的会
  各自拿到权重,组合实际承担的是双份同一个风险。
* **风险平价**:让每个标的的**风险贡献** `w_i·(Σw)_i` 相等,`Σ` 是协方差
  矩阵。相关性高的标的会被自动压低权重。

业界常把逆波动率叫作"朴素风险平价",两者只在**相关性矩阵为单位阵**时才
等价。设计文档把它们并列为两个选项,所以这里如实实现成两个不同的算法,
而不是给同一个算法起两个名字。

⚠️ **协方差估计在本项目的规模下是噪声很大的。** 标的池仅 10–20 个、回看窗口
通常几十到几百根 bar,估出来的相关性置信度有限。风险平价因此**不必然**优于
逆波动率——它只是把"我相信这份相关性估计"这个假设显式化了。
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from enum import Enum

import numpy as np
import numpy.typing as npt


class Weighting(str, Enum):
    EQUAL = "equal"
    SCORE_PROPORTIONAL = "score_proportional"
    INVERSE_VOL = "inverse_vol"
    RISK_PARITY = "risk_parity"


def equal_weights(symbols: Sequence[str]) -> dict[str, Decimal]:
    """等权。权重和为 1。"""
    if not symbols:
        return {}
    share = Decimal(1) / Decimal(len(symbols))
    return dict.fromkeys(symbols, share)


def score_proportional_weights(scores: Mapping[str, float]) -> dict[str, Decimal]:
    """按打分比例分配。

    **用打分减去最小值再归一化,而不是直接按打分归一化。** 打分可以是任意
    实数(动量可以是负的),直接归一化会让负分变成负权重——那不是"少配一点",
    而是**反向持仓**,与调用方的意图完全相反。平移到非负再归一化,保证
    "分越高配越多"这个唯一的语义。

    全部打分相同时退化为等权。
    """
    if not scores:
        return {}
    values = np.array(list(scores.values()), dtype=np.float64)
    shifted = values - values.min()
    total = shifted.sum()
    if total <= 0:  # 全部相同 → 等权
        return equal_weights(list(scores))
    return {
        symbol: Decimal(str(float(weight)))
        for symbol, weight in zip(scores, shifted / total, strict=True)
    }


def inverse_vol_weights(vols: Mapping[str, float]) -> dict[str, Decimal]:
    """逆波动率:`w_i ∝ 1/σ_i`,归一化到和为 1。

    波动率为 0(价格恒定)的标的会被**排除**而不是拿到无穷大权重。恒定价格
    要么是停牌、要么是数据问题,给它满仓是最坏的处理方式。全部为 0 时退化
    为等权。
    """
    usable = {s: v for s, v in vols.items() if v > 0}
    if not usable:
        return equal_weights(list(vols))

    inverse = {s: 1.0 / v for s, v in usable.items()}
    total = sum(inverse.values())
    return {s: Decimal(str(w / total)) for s, w in inverse.items()}


def risk_parity_weights(
    covariance: npt.NDArray[np.float64],
    symbols: Sequence[str],
    *,
    iterations: int = 500,
    tolerance: float = 1e-10,
) -> dict[str, Decimal]:
    """等风险贡献(ERC)。让每个标的的风险贡献 `w_i·(Σw)_i` 相等。

    用**几何阻尼**的不动点迭代:`w_i ← sqrt(w_i/(Σw)_i)`,每步归一化。

    不动点满足 `w_i ∝ 1/(Σw)_i`,于是 `w_i·(Σw)_i` 对所有 i 相等 —— 那正是
    ERC 的定义。所以这不是近似启发式,是在解真正的方程。

    **为什么必须加 sqrt 阻尼。** 直觉上更自然的写法是直接 `w_i ← 1/(Σw)_i`,
    它的不动点是对的,但**迭代本身以周期 2 振荡、永不收敛**。第一版就是
    这么写的,跑满 500 次(偶数)恰好回到起点的等权,于是四种权重方案里
    有一种悄悄退化成了另一种:

        对角协方差 diag(0.01, 0.04, 0.16),起点等权
          朴素迭代:[1/3,1/3,1/3] → [0.762,0.190,0.048] → [1/3,1/3,1/3] → …
          阻尼迭代:[1/3,1/3,1/3] → [0.571,0.286,0.143] → 收敛

    等权是个**看起来完全合理**的答案,所以只验"权重和为 1"的测试永远发现
    不了它。抓住它的是 `test_equal_risk_contribution_is_actually_achieved`
    ——直接验算法的**定义**,而不是验它的表面性质。

    协方差矩阵退化(全零、含 NaN)时退化为等权:此时"风险"没有可用的估计,
    假装算得出一个精细的权重比诚实地等权更危险。
    """
    n = len(symbols)
    if n == 0:
        return {}
    if n == 1:
        return {symbols[0]: Decimal(1)}
    if covariance.shape != (n, n) or not np.all(np.isfinite(covariance)):
        return equal_weights(symbols)

    variances = np.diag(covariance)
    if not np.any(variances > 0):
        return equal_weights(symbols)

    weights = np.full(n, 1.0 / n, dtype=np.float64)
    for _ in range(iterations):
        marginal = covariance @ weights
        if not np.all(np.isfinite(marginal)) or np.any(marginal <= 0):
            return equal_weights(symbols)
        # sqrt 是阻尼项:它把每步在对数空间的步长减半,消掉了朴素迭代的
        # 周期-2 振荡,同时保持不动点不变。
        updated = np.sqrt(weights / marginal)
        updated /= updated.sum()
        if np.max(np.abs(updated - weights)) < tolerance:
            weights = updated
            break
        weights = updated

    return {
        symbol: Decimal(str(float(w)))
        for symbol, w in zip(symbols, weights, strict=True)
    }


def risk_contributions(
    covariance: npt.NDArray[np.float64], weights: npt.NDArray[np.float64]
) -> npt.NDArray[np.float64]:
    """各标的对组合风险的贡献,按占比归一化。

    只用于**验证**风险平价解:ERC 解出来的贡献应当彼此相等。把这个检验
    单独暴露出来,测试才能直接验"它真的做到了等风险贡献",而不是只验
    "函数跑通了"。
    """
    portfolio_variance = float(weights @ covariance @ weights)
    if portfolio_variance <= 0:
        return np.zeros_like(weights)
    contributions = weights * (covariance @ weights)
    return contributions / portfolio_variance


def covariance_from_returns(
    returns: Mapping[str, npt.NDArray[np.float64]], symbols: Sequence[str]
) -> npt.NDArray[np.float64] | None:
    """由各标的的收益率序列估计协方差矩阵。

    **各标的的历史长度可能不同**(上市时间不一、数据缺失),所以取共同的
    最短长度并对齐到**最近**的那一段——用最新的重叠区间,而不是最早的。
    有效长度不足 2 时返回 None,由调用方退化为等权;在样本量不足时硬算一个
    协方差,得到的是噪声而不是信息。
    """
    series = [returns.get(s) for s in symbols]
    if any(s is None or len(s) < 2 for s in series):
        return None

    length = min(len(s) for s in series if s is not None)
    if length < 2:
        return None

    matrix = np.vstack([s[-length:] for s in series if s is not None])
    if not np.all(np.isfinite(matrix)):
        return None
    return np.cov(matrix)


def normalise(weights: Mapping[str, Decimal], gross: Decimal) -> dict[str, Decimal]:
    """把权重缩放到指定的**总敞口**(各权重绝对值之和)。

    用绝对值之和而不是代数和:多空组合的代数和可能接近 0,按它缩放会把
    权重放大到荒谬的量级。总敞口才是"这个组合用了多少资金"的正确度量。
    """
    total = sum(abs(w) for w in weights.values())
    if total == 0:
        return dict(weights)
    scale = gross / total
    return {s: w * scale for s, w in weights.items()}
