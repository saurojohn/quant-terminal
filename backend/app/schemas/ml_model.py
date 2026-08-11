"""ML 模型训练 API 的请求/响应模型(Phase A)。

字段/校验风格与 `app/schemas/backtest.py` 的 `BacktestCreate` 同构——
同样是"提交只做校验,真正的计算在 arq worker 里异步跑"这套模式的另一个
实例。
"""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

from app.exchanges.retention import INTERVAL_SECONDS
from app.models.ml import MLAlgorithm, MLModelStatus


class MLModelCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    algorithm: MLAlgorithm
    feature_factor_names: list[str] = Field(min_length=1, max_length=50)
    target_horizon: int = Field(gt=0, description="预测未来第几根 bar 的收益率")

    universe_id: int
    interval: str = "1h"

    train_start: datetime
    train_end: datetime
    val_start: datetime
    val_end: datetime
    sample_interval_hours: int = Field(default=24, gt=0)

    hyperparams: dict[str, Any] = Field(default_factory=dict)

    @field_validator("interval")
    @classmethod
    def _known_interval(cls, value: str) -> str:
        if value not in INTERVAL_SECONDS:
            raise ValueError(f"未知周期 {value!r},可选:{', '.join(sorted(INTERVAL_SECONDS))}")
        return value

    @model_validator(mode="after")
    def _windows_are_ordered(self) -> "MLModelCreate":
        if self.train_end <= self.train_start:
            raise ValueError("train_end 必须晚于 train_start")
        if self.val_end <= self.val_start:
            raise ValueError("val_end 必须晚于 val_start")
        if self.val_start < self.train_end:
            raise ValueError("val_start 不能早于 train_end——验证集不能与训练集重叠")
        return self


class MLModelSummaryOut(BaseModel):
    id: int
    name: str
    status: MLModelStatus
    algorithm: MLAlgorithm
    progress_pct: int
    universe_id: int
    target_horizon: int
    created_at: datetime
    finished_at: datetime | None
    error: str | None


class MLModelDetailOut(MLModelSummaryOut):
    feature_factor_names: list[str]
    interval: str
    train_start: datetime
    train_end: datetime
    val_start: datetime
    val_end: datetime
    sample_interval_hours: int
    hyperparams: dict[str, Any]
    result: dict[str, Any] | None = None
    """存在时形如 `{val_metrics, feature_importance, ic_series}`——只有
    `status=completed` 才非空。"""
