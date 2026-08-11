"""合约与保证金分档表。对应 DESIGN.md §4.1 / §6。"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.models.base import Base, str_enum_column

# 价格/数量列统一用 Numeric(24, 8):24 位有效数字足够覆盖山寨币的极小面值,
# 8 位小数对齐主流交易所的最大精度。合约乘数(contract_size)单独用更高精度,
# 因为 Gate.io 式的 quanto_multiplier 可能是 0.0001 这类更细的数字。
PRICE = Numeric(24, 8)
CONTRACT_SIZE = Numeric(24, 12)


class Instrument(Base):
    __tablename__ = "instruments"
    __table_args__ = (
        UniqueConstraint("exchange", "symbol", name="uq_instruments_exchange_symbol"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    exchange: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    """规范化符号,CCXT 风格:"BTC/USDT:USDT"。"""

    raw_symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    """交易所原始符号,如 "BTC_USDT"(Gate.io)/ "BTCUSDT"(Binance)。"""

    contract_type: Mapped[ContractType] = mapped_column(
        str_enum_column(ContractType, "contract_type"), nullable=False
    )
    base: Mapped[str] = mapped_column(String(16), nullable=False)
    quote: Mapped[str] = mapped_column(String(16), nullable=False)
    settle: Mapped[str] = mapped_column(String(16), nullable=False)

    tick_size: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    qty_step: Mapped[Decimal] = mapped_column(CONTRACT_SIZE, nullable=False)
    min_qty: Mapped[Decimal] = mapped_column(CONTRACT_SIZE, nullable=False)
    min_notional: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    contract_size: Mapped[Decimal] = mapped_column(CONTRACT_SIZE, nullable=False)
    """合约乘数 / quanto_multiplier。见 DESIGN.md AD-2。"""

    max_leverage: Mapped[int] = mapped_column(Integer, nullable=False)
    margin_model: Mapped[MarginModel] = mapped_column(
        str_enum_column(MarginModel, "margin_model"), nullable=False
    )

    funding_interval_hours: Mapped[int] = mapped_column(Integer, nullable=False)
    """按合约实际读取,不可硬编码为 8。"""

    status: Mapped[InstrumentStatus] = mapped_column(
        str_enum_column(InstrumentStatus, "instrument_status"), nullable=False
    )
    listed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    delisted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MarginTier(Base):
    """维持保证金分档中的一档,按 tier 升序表示名义价值从低到高的档位。"""

    __tablename__ = "margin_tiers"

    instrument_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    tier: Mapped[int] = mapped_column(Integer, primary_key=True)
    notional_floor: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    notional_cap: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    maintenance_margin_rate: Mapped[Decimal] = mapped_column(Numeric(10, 8), nullable=False)
    maintenance_amount: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    """速算额。Gate.io 与 Binance 都有(Gate.io 字段名为 deduction),
    用于保证维持保证金分段函数在档位边界处连续。"""

    max_leverage: Mapped[int] = mapped_column(Integer, nullable=False)
