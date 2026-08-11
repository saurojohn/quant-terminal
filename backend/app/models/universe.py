"""标的池表。用户直属资源(带 user_id),支持 point-in-time 快照以避免幸存者偏差(AD-8)。"""

from datetime import datetime

from sqlalchemy import ARRAY, BigInteger, Boolean, DateTime, ForeignKey, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Universe(Base):
    __tablename__ = "universes"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_adhoc: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    """`UniverseRepository.get_or_create_adhoc` 内部合成的标的池——回测 API 用它
    给一份直接给出的合约列表包一个真实的 `Universe` 外键(见本文件顶部模块
    docstring),不是用户在 Task 26 管理界面里创建的标的池。`list_visible`
    据此把它从用户可见列表里过滤掉。"""
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class UniverseSnapshot(Base):
    """标的池的历史成分快照。回测在时间 T 只能看到 T 时刻 effective_from <= T 的最新快照。"""

    __tablename__ = "universe_snapshots"

    universe_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("universes.id", ondelete="CASCADE"), primary_key=True
    )
    effective_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    instrument_ids: Mapped[list[int]] = mapped_column(ARRAY(BigInteger), nullable=False)
