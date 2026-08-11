"""行情时序表。这四张表在迁移中被转换为 TimescaleDB hypertable(按时间列分区)。

hypertable 要求分区列必须包含在主键/唯一约束中——下面每个模型的复合主键
都以时间列收尾,正是为此。实际的建表 + `create_hypertable()` + 压缩策略
在 alembic 迁移脚本里通过原始 SQL 完成,SQLAlchemy 本身不理解 hypertable。
"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import BigInteger, DateTime, Float, ForeignKey, Integer, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

PRICE = Numeric(24, 8)
VOLUME = Numeric(32, 8)


class Kline(Base):
    __tablename__ = "klines"

    instrument_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    interval: Mapped[str] = mapped_column(String(8), primary_key=True)
    open_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    open: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    high: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    low: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    close: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    volume: Mapped[Decimal] = mapped_column(VOLUME, nullable=False)
    quote_volume: Mapped[Decimal] = mapped_column(VOLUME, nullable=False)
    trades: Mapped[int] = mapped_column(Integer, nullable=False)


class MarkPriceKline(Base):
    """标记价 K 线。未实现盈亏与强平判定必须用标记价,不是最新成交价(见 DESIGN.md §4.2)。"""

    __tablename__ = "mark_price_klines"

    instrument_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    interval: Mapped[str] = mapped_column(String(8), primary_key=True)
    open_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    open: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    high: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    low: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    close: Mapped[Decimal] = mapped_column(PRICE, nullable=False)


class FundingRate(Base):
    """资金费率历史。永续持仓成本的主要来源,回测中独立记账。"""

    __tablename__ = "funding_rates"

    instrument_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    funding_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    rate: Mapped[Decimal] = mapped_column(Numeric(14, 10), nullable=False)
    mark_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)


class OpenInterest(Base):
    __tablename__ = "open_interest"

    instrument_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    oi: Mapped[Decimal] = mapped_column(VOLUME, nullable=False)
    """持仓量,以标的数量计。"""

    oi_value: Mapped[Decimal] = mapped_column(VOLUME, nullable=False)
    """持仓量的名义价值(计价货币)。"""


# Float 而非 Decimal:因子是统计量,允许使用 float(见 DESIGN.md §5.4 注)。
class FactorValue(Base):
    """因子计算结果。也是一张按时间序列增长的表,但计算频率远低于行情数据,
    暂不做成 hypertable——如果未来数据量增长到需要,可以再迁移。"""

    __tablename__ = "factor_values"

    instrument_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    factor_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    value: Mapped[float] = mapped_column(Float, nullable=False)
    rank_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    """横截面分位数排名,0-1 之间;标的池样本量小,报告时需连同置信区间一起看。"""
