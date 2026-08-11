"""ML 模型预测因子(Phase B)。

`app/factors/` 属于内核(AD-1,无 IO/无时钟),但训练好的模型对象来自
`joblib.load` 这类磁盘 IO。解法:这里只声明一个本地 `Predictor` Protocol
(`predict(X) -> ndarray`),不直接 import sklearn——模型对象由服务层
(`app.services.ml_registry`,允许 IO)加载好之后,作为已经在内存里的
数据注入 `MLFactor`,`compute()` 内部只是拼特征表 + 调用已加载对象的
`predict`,全程纯内存计算,不碰磁盘/网络,能通过 AD-1 纯度扫描。

**特征 = 已有因子的 `compute(panel)` 结果,不是重新查一遍原始数据**——
训练时(`app/services/ml_training.py`)与推理时用的是同一批 `Factor`
实例、同一个 `Panel`,结构上保证特征口径一致。
"""

from dataclasses import dataclass
from typing import Protocol

import numpy as np
import pandas as pd

from app.factors.panel import Panel
from app.factors.registry import get_factor


class Predictor(Protocol):
    """已训练模型的最小契约——不要求是 sklearn 的某个具体基类,只要求
    能 `predict`,内核因此不需要知道模型是用什么库训练出来的。
    """

    def predict(self, X: pd.DataFrame) -> np.ndarray: ...


@dataclass(frozen=True)
class MLFactor:
    """`name` 是 `f"ml_model_{model_id}"`——`app.services.factor_lookup`
    靠这个命名约定把因子名反解回 `model_id`,不是巧合。
    """

    model_id: int
    feature_factor_names: tuple[str, ...]
    model: Predictor

    @property
    def name(self) -> str:
        return f"ml_model_{self.model_id}"

    @property
    def description(self) -> str:
        return f"训练模型 #{self.model_id} 预测的未来收益率(特征:{', '.join(self.feature_factor_names)})"

    @property
    def lookback(self) -> int:
        return max(get_factor(name).lookback for name in self.feature_factor_names)

    def compute(self, panel: Panel) -> pd.Series:
        columns = {name: get_factor(name).compute(panel) for name in self.feature_factor_names}
        features = pd.DataFrame(columns, index=panel.symbols)[list(self.feature_factor_names)]

        result = pd.Series(float("nan"), index=panel.symbols)
        # 与训练时(`assemble_training_matrix`)同一个原则:任何一个特征
        # 缺失就整行不参与预测,不用 0/均值这类臆造值顶替——那样会让模型
        # 在一份它从没见过的输入分布上产出看似正常、实则没有依据的数字。
        valid = features.notna().all(axis=1)
        if not valid.any():
            return result

        predictions = self.model.predict(features.loc[valid])
        result.loc[valid] = predictions
        return result
