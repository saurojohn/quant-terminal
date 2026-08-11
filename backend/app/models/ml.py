"""ML 收益预测模型的训练生命周期与结果表。

与 `app.models.strategy` 的 `BacktestRun`/`BacktestResult` 同一个设计:
`MLModelRun` 是带 `user_id` 的生命周期行(供 `ScopedRepository` 用),
`MLModelResult` 是无 `user_id` 的 1:1 详情行,归属通过 `model_id` 外键推导。
"""

import enum
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, ForeignKey, SmallInteger, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, str_enum_column


class MLAlgorithm(str, enum.Enum):
    """v1 只支持这两种——字符串参数选,不是大菜单。见 tasks/todo.md 的架构决策记录。"""

    RIDGE = "ridge"
    HIST_GRADIENT_BOOSTING = "hist_gradient_boosting"


class MLModelStatus(str, enum.Enum):
    """与 `BacktestStatus` 同一套工作流状态,持久化/编排层概念。"""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class MLModelRun(Base):
    __tablename__ = "ml_models"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    """用户给的标签,不是因子名——因子名是 `f"ml_model_{id}"`,见 `app/factors/ml.py`。"""

    algorithm: Mapped[MLAlgorithm] = mapped_column(
        str_enum_column(MLAlgorithm, "ml_algorithm"), nullable=False
    )
    feature_factor_names: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    """训练用哪些已注册因子的值当特征——不是 FK,是 `app.factors.registry` 里的 key。"""

    target_horizon: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    """预测目标:未来第几根 bar 的收益率(见 `app.factors.evaluation.forward_returns`)。"""

    universe_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("universes.id", ondelete="CASCADE"), nullable=False
    )
    interval: Mapped[str] = mapped_column(String(8), nullable=False)
    train_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    train_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    val_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    val_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sample_interval_hours: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=24)
    hyperparams: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[MLModelStatus] = mapped_column(
        str_enum_column(MLModelStatus, "ml_model_status"),
        nullable=False,
        default=MLModelStatus.PENDING,
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    progress_pct: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    artifact_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    """只在 status=COMPLETED 时非空——训练好的模型 joblib 文件路径。"""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MLModelResult(Base):
    __tablename__ = "ml_model_results"

    model_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("ml_models.id", ondelete="CASCADE"), primary_key=True
    )
    val_metrics_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    """`{ic_summary: {...ICSummary 字段...}, rmse, mae, r2, train_row_count, val_row_count}`。"""

    feature_importance_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    """`{factor_name: importance}`——两种算法统一用 permutation_importance 算,不按算法分叉。"""

    ic_series_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    """验证集上逐时间点的 IC,与 `FactorEvalResponse.ic_series` 同一个形状,
    前端可以直接复用因子分析页的时序图组件。"""
