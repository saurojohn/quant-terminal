"""因子协议(DESIGN.md §5.4)。

**新增因子只需实现一个类,不改动其他任何代码**——`compute` 是唯一的
契约方法,`name`/`description`/`lookback` 是自描述元数据,注册表
(`app/factors/registry.py`)只是把实例塞进一个字典,不需要因子基类
知道自己会被怎么调用。
"""

from typing import Protocol

import pandas as pd

from app.factors.panel import Panel


class Factor(Protocol):
    """声明成只读 `@property`(而不是普通属性)——内置因子大多是
    `frozen=True` 的 dataclass,`name`/`description` 往往是由
    `lookback` 等构造参数派生出来的计算属性(比如 `momentum_20`),不是
    独立存储的字段。用普通属性声明协议会在 mypy 的可写性检查下拒绝这类
    只读实现,即便运行时行为完全等价。
    """

    @property
    def name(self) -> str:
        """唯一标识,同时是落库时 `factor_values.factor_name` 的值。"""
        ...

    @property
    def description(self) -> str: ...

    @property
    def lookback(self) -> int:
        """计算这个因子所需的最少历史 bar 数——数据不足时 `compute` 必须
        返回全 NaN,而不是用不完整的窗口凑一个看似正常、实则偏差很大的值。
        """
        ...

    def compute(self, panel: Panel) -> pd.Series:
        """返回 `symbol -> 因子值`(横截面,panel 最后一个时间点)。"""
        ...


def cross_sectional_rank(values: pd.Series) -> pd.Series:
    """横截面分位数排名,值域 (0, 1]。

    `Series.rank(pct=True)` 天然把 NaN 排除在排名基数之外、结果本身也是
    NaN——因子值缺失的标的不该在排名里凭空占一个名次,也不该拖累其他
    标的的排名分母。
    """
    return values.rank(pct=True)
