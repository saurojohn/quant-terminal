"""ML 模型训练 API 的请求/响应模型(Phase A)。

字段/校验风格与 `app/schemas/backtest.py` 的 `BacktestCreate` 同构——
同样是"提交只做校验,真正的计算在 arq worker 里异步跑"这套模式的另一个
实例。
"""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

from app.exchanges.retention import INTERVAL_SECONDS
from app.models.ml import MLAlgorithm, MLModelStatus, WalkForwardScheme
from app.services.walk_forward import MAX_WALK_FORWARD_FOLDS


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

    walk_forward_folds: int = Field(
        default=1,
        ge=1,
        le=MAX_WALK_FORWARD_FOLDS,
        description=(
            "把验证区间切成几段做滚动样本外验证。1 = 切分前的单窗口行为(逐字等价);"
            "≥2 得到多个互相独立的样本外观测,才看得出表现稳不稳定"
        ),
    )
    walk_forward_scheme: WalkForwardScheme = Field(
        default=WalkForwardScheme.EXPANDING,
        description="expanding=训练窗口不断变长(用全部历史);rolling=定长窗口往后滑(只用近期)",
    )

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
    walk_forward_folds: int
    walk_forward_scheme: WalkForwardScheme
    hyperparams: dict[str, Any]
    result: dict[str, Any] | None = None
    """存在时形如 `{val_metrics, feature_importance, ic_series}`——只有
    `status=completed` 才非空。"""


# ----------------------------------------------------------------------
# 超参网格搜索
# ----------------------------------------------------------------------


class HyperparamNamesOut(BaseModel):
    """某个算法认识的全部超参名,给前端的网格输入框做补全用。"""

    algorithm: MLAlgorithm
    names: list[str]


class MLSweepCreate(MLModelCreate):
    """搜索请求 = 一份普通训练配置 + 一张超参网格。

    继承 `MLModelCreate` 是有意的:除了被扫的那几个超参,一次搜索的其余配置
    (特征、标的池、时间窗口、walk-forward 折数)必须完全一致,否则各格之间
    的差异就不只来自超参了,这张表也就失去了意义。`hyperparams` 在这里的
    角色是**没被扫的超参的固定值**,网格里的键会覆盖它。
    """

    grid: dict[str, list[Any]] = Field(
        min_length=1,
        max_length=8,
        description="{超参名: [取值...]},展开成笛卡尔积。组合数上限见 MAX_SWEEP_POINTS",
    )

    @field_validator("grid")
    @classmethod
    def _bounded_axes(cls, value: dict[str, list[Any]]) -> dict[str, list[Any]]:
        # 与 `SweepCreate._bounded_axes` 同一条理由:组合总数的检查在
        # `expand_grid` 里,但那要先把列表读进来——一个带十万个元素的轴在
        # 到达那里之前就该被挡掉。
        for name, values in value.items():
            if not values:
                raise ValueError(f"超参 {name!r} 没有给出任何取值")
            if len(values) > 32:
                raise ValueError(f"超参 {name!r} 的取值超过 32 个")
        return value


class MLSweepPointOut(BaseModel):
    """网格里的一格。"""

    model_id: int
    status: MLModelStatus
    hyperparams: dict[str, Any] = Field(description="这一格被扫超参的取值,只含网格里的键")
    val_metrics: dict[str, Any] | None = Field(
        default=None, description="训练完才有;失败/进行中为 null"
    )
    error: str | None = None


class MLSweepSummaryOut(BaseModel):
    id: int
    name: str
    algorithm: MLAlgorithm
    grid: dict[str, list[Any]]
    created_at: datetime
    total_points: int
    completed_points: int
    failed_points: int


class MLSweepDetailOut(MLSweepSummaryOut):
    points: list[MLSweepPointOut]
