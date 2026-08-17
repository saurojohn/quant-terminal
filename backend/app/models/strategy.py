"""策略与回测表。"""

import enum
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    SmallInteger,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, str_enum_column

MONEY = Numeric(32, 8)


class BacktestStatus(str, enum.Enum):
    """回测任务的工作流状态。这是持久化/编排层的概念,不属于 app.domain 的交易核心模型。"""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class Strategy(Base):
    __tablename__ = "strategies"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    code_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    """策略代码的引用路径,如模块路径或存储位置。"""

    params_schema: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class BacktestSweep(Base):
    """一次参数扫描:同一份回测配置 × 一组策略参数的笛卡尔积。

    **这张表只存"这次扫描是什么",不存任何结果**——每个网格点都是一行
    普通的 `backtest_runs`,通过 `backtest_runs.sweep_id` 指回来。这样扫描
    的进度和结论全部是从子任务实时算出来的,不存在"扫描表说完成了、子任务
    其实还在跑"这种两份状态对不上的可能;结果详情/对比视图这些既有功能
    对扫描出来的 run 也直接可用,不需要为它们另开一条读取路径。
    """

    __tablename__ = "backtest_sweeps"
    __table_args__ = (Index("ix_backtest_sweeps_user_id", "user_id"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    strategy_key: Mapped[str] = mapped_column(String(64), nullable=False)
    grid: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    """`{参数名: [取值...]}`。展开出来的每个点的实际参数存在子 run 的
    `params.strategy_params` 里;这里留着原始网格是为了知道**哪几个参数
    是被扫的**——只看子 run 的参数字典分不出哪些是变量、哪些是固定值。"""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class BacktestRun(Base):
    __tablename__ = "backtest_runs"
    __table_args__ = (
        # `ScopedRepository` 的每一次查询都带 user_id 过滤,外加删用户时的
        # ON DELETE CASCADE——Postgres 不会为外键自动建索引。
        Index("ix_backtest_runs_user_id", "user_id"),
        Index("ix_backtest_runs_sweep_id", "sweep_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    strategy_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("strategies.id", ondelete="CASCADE"), nullable=False
    )
    universe_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("universes.id", ondelete="CASCADE"), nullable=False
    )
    sweep_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("backtest_sweeps.id", ondelete="CASCADE"), nullable=True
    )
    """属于哪次参数扫描;单独提交的回测为 `NULL`。删掉扫描会连带删掉它的
    全部网格点——那些 run 单独看没有意义,留着只会让历史列表被几十行
    参数只差一格的记录淹没。"""

    params: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    initial_capital: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    fee_config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    slippage_config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[BacktestStatus] = mapped_column(
        str_enum_column(BacktestStatus, "backtest_status"),
        nullable=False,
        default=BacktestStatus.PENDING,
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    progress_pct: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class BacktestResult(Base):
    __tablename__ = "backtest_results"

    run_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("backtest_runs.id", ondelete="CASCADE"), primary_key=True
    )
    metrics_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    equity_curve: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    trades_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    degradation_notes: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    """数据降级情况(如标记价缺失回退收盘价)需在此显式标注。"""

    fills_json: Mapped[list[Any] | None] = mapped_column(JSONB, nullable=True)
    """逐笔成交明细(Task 21)。本项目规模下数据量不大,直接落 JSONB;
    `trades_ref`(外部存储引用)留给数据量真的大到需要那条路径时再用。"""

    rebalances_json: Mapped[list[Any] | None] = mapped_column(JSONB, nullable=True)
    """逐次调仓明细(Task 21):目标权重、实际达成权重、跳过的调整、时刻。"""
