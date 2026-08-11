"""策略与回测表。"""

import enum
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import BigInteger, DateTime, ForeignKey, Numeric, SmallInteger, String, Text, func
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


class BacktestRun(Base):
    __tablename__ = "backtest_runs"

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
