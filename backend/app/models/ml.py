"""ML 收益预测模型的训练生命周期与结果表。

与 `app.models.strategy` 的 `BacktestRun`/`BacktestResult` 同一个设计:
`MLModelRun` 是带 `user_id` 的生命周期行(供 `ScopedRepository` 用),
`MLModelResult` 是无 `user_id` 的 1:1 详情行,归属通过 `model_id` 外键推导。
"""

import enum
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, SmallInteger, String, Text, func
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


class WalkForwardScheme(str, enum.Enum):
    """滚动训练里训练窗口怎么随折数移动(功能 #6)。

    切分逻辑本身在 `app/services/walk_forward.py`;枚举定义放这里是因为
    它要落库,与 `MLAlgorithm`/`MLModelStatus` 同一个理由——`app/models`
    是更底层,不该反过来依赖 `app/services`。
    """

    EXPANDING = "expanding"
    """训练窗口起点固定,随折数往后不断变长——每一折都用上全部历史。"""

    ROLLING = "rolling"
    """训练窗口长度固定,整体往后滑动——只用最近的一段历史。

    与 EXPANDING 的取舍是实打实的、没有普适答案的:滚动窗口丢掉了远期
    历史,但如果市场结构变了(这个市场几年之间变过不止一次),远期历史
    本来就是在教模型一件已经不成立的事。"""


class MLModelRun(Base):
    __tablename__ = "ml_models"
    __table_args__ = (
        # `ScopedRepository` 的每一次查询都带 user_id 过滤,外加删用户时的
        # ON DELETE CASCADE——Postgres 不会为外键自动建索引。
        Index("ix_ml_models_user_id", "user_id"),
        Index("ix_ml_models_sweep_id", "sweep_id"),
    )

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

    walk_forward_folds: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
    """把 `[val_start, val_end]` 切成几段做滚动样本外验证。

    **1 = 切分前的行为**,不是"关闭 walk-forward"的开关——单折就是把整个
    验证区间当成一段,与切分前逐字等价(见 `app/services/walk_forward.py`)。
    ≥2 才会得到多个互相独立的样本外观测。"""

    walk_forward_scheme: Mapped[WalkForwardScheme] = mapped_column(
        str_enum_column(WalkForwardScheme, "walk_forward_scheme"),
        nullable=False,
        default=WalkForwardScheme.EXPANDING,
    )

    hyperparams: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[MLModelStatus] = mapped_column(
        str_enum_column(MLModelStatus, "ml_model_status"),
        nullable=False,
        default=MLModelStatus.PENDING,
    )
    sweep_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("ml_model_sweeps.id", ondelete="CASCADE"), nullable=True
    )
    """属于哪一次超参搜索。单独提交的训练为 None——那是全部既有数据的形态。"""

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

    fold_metrics_json: Mapped[list[Any] | None] = mapped_column(JSONB, nullable=True)
    """walk-forward 每一折的样本外指标(功能 #6)。

    **`val_metrics_json` 是这些折的汇总,不是某一折的值**——一个模型"样本外
    表现如何"的答案是这几个数一起看,尤其是它们之间的离散程度:各折都
    差不多才说明模型有效,只有一折特别好说明那一折的行情碰巧适合它。
    单折(`walk_forward_folds = 1`)时这里只有一个元素,与 `val_metrics_json`
    的内容一致。"""


class MLModelSweep(Base):
    """一次超参网格搜索:同一份训练配置 × 一组超参的笛卡尔积。

    **这张表只存"这次搜索是什么",不存任何结果**——每个网格点都是一行普通的
    `ml_models`,通过 `ml_models.sweep_id` 指回来。与 `BacktestSweep` 同一个
    设计,理由也一样:进度和结论全部从子任务实时算出来,不存在"搜索表说完成
    了、子任务其实还在跑"这种两份状态对不上的可能;模型详情、因子重要性、
    walk-forward 各折指标这些既有功能对搜索出来的 run 也直接可用。
    """

    __tablename__ = "ml_model_sweeps"
    __table_args__ = (Index("ix_ml_model_sweeps_user_id", "user_id"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    algorithm: Mapped[MLAlgorithm] = mapped_column(
        str_enum_column(MLAlgorithm, "ml_algorithm"), nullable=False
    )
    grid: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    """被扫的超参轴,形如 `{"alpha": [0.1, 1.0, 10.0]}`。原样存下来——
    从子 run 的 `hyperparams` 反推"哪几个是被扫的"要做集合运算,而且轴上
    某个取值全部训练失败时就再也推不出来了。"""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
