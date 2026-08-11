"""账户与交易表。回测与模拟盘共用同一套结构(由 accounts.mode 区分,见 AD-1)。"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.enums import (
    AccountMode,
    MarginMode,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionMode,
    PositionSide,
    TimeInForce,
)
from app.models.base import Base, str_enum_column

PRICE = Numeric(24, 8)
QTY = Numeric(32, 12)
"""持仓/成交数量用更高精度:合约乘数可能很细(如 0.0001),避免累计误差。"""
MONEY = Numeric(32, 8)
RATE = Numeric(14, 10)


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    mode: Mapped[AccountMode] = mapped_column(
        str_enum_column(AccountMode, "account_mode"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    settle_currency: Mapped[str] = mapped_column(String(16), nullable=False)
    wallet_balance: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    margin_mode: Mapped[MarginMode] = mapped_column(
        str_enum_column(MarginMode, "margin_mode"), nullable=False
    )
    position_mode: Mapped[PositionMode] = mapped_column(
        str_enum_column(PositionMode, "position_mode"), nullable=False
    )
    maker_fee: Mapped[Decimal] = mapped_column(RATE, nullable=False)
    taker_fee: Mapped[Decimal] = mapped_column(RATE, nullable=False)
    """两者都不给默认值——手续费是交易所/账户等级特有的,建账户时必须显式
    给出(Task 21 在 `FeeConfigIn` 定的同一条规矩)。"""

    liquidation_fee_rate: Mapped[Decimal] = mapped_column(RATE, nullable=False, default=Decimal(0))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Position(Base):
    """单向模式下同一账户+合约只有一条净持仓记录。"""

    __tablename__ = "positions"

    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    instrument_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    side: Mapped[PositionSide] = mapped_column(
        str_enum_column(PositionSide, "position_side"), nullable=False
    )
    qty: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    entry_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    leverage: Mapped[int] = mapped_column(Integer, nullable=False)
    """可随时调整(AD-5),调整需经安全校验。"""

    isolated_margin: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    realized_pnl: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    cum_funding: Mapped[Decimal] = mapped_column(MONEY, nullable=False)


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        UniqueConstraint("account_id", "client_order_id", name="uq_orders_account_client_order_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False
    )
    instrument_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )
    side: Mapped[OrderSide] = mapped_column(str_enum_column(OrderSide, "order_side"), nullable=False)
    type: Mapped[OrderType] = mapped_column(str_enum_column(OrderType, "order_type"), nullable=False)
    qty: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    price: Mapped[Decimal | None] = mapped_column(PRICE, nullable=True)
    stop_price: Mapped[Decimal | None] = mapped_column(PRICE, nullable=True)
    reduce_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    time_in_force: Mapped[TimeInForce] = mapped_column(
        str_enum_column(TimeInForce, "time_in_force"), nullable=False
    )
    status: Mapped[OrderStatus] = mapped_column(
        str_enum_column(OrderStatus, "order_status"), nullable=False
    )
    client_order_id: Mapped[str] = mapped_column(String(64), nullable=False)
    """幂等键。"""

    created_at_bar: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    """下单所在 bar 的时间戳,用于强制 T+1 开盘成交(AD-4)。"""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class Fill(Base):
    __tablename__ = "fills"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False
    )
    price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    qty: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    fee: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    fee_rate: Mapped[Decimal] = mapped_column(RATE, nullable=False)
    is_maker: Mapped[bool] = mapped_column(Boolean, nullable=False)
    realized_pnl: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class FundingPayment(Base):
    """独立记账,不混入 Fill,便于盈亏归因。"""

    __tablename__ = "funding_payments"

    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    instrument_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    funding_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    rate: Mapped[Decimal] = mapped_column(RATE, nullable=False)
    position_qty: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    mark_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    amount: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    """负数 = 支付,正数 = 收取。"""


class LeverageChange(Base):
    """杠杆变更审计记录(AD-5)。"""

    __tablename__ = "leverage_changes"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False
    )
    instrument_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    from_leverage: Mapped[int] = mapped_column(Integer, nullable=False)
    to_leverage: Mapped[int] = mapped_column(Integer, nullable=False)


class LiquidationEvent(Base):
    __tablename__ = "liquidation_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False
    )
    instrument_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    qty: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    loss: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
