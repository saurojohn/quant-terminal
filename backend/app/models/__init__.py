"""ORM 模型汇总。导入本模块可确保所有模型都注册到 Base.metadata——
Alembic 的 env.py 依赖这一点做迁移。"""

from app.models.account import (
    Account,
    AccountEquitySnapshot,
    Fill,
    FundingPayment,
    LeverageChange,
    LiquidationEvent,
    Order,
    Position,
)
from app.models.auto_trade import AutoTradeConfig, AutoTradeRun
from app.models.base import Base
from app.models.instrument import Instrument, MarginTier
from app.models.market_data import FactorValue, FundingRate, Kline, MarkPriceKline, OpenInterest
from app.models.ml import MLAlgorithm, MLModelResult, MLModelRun, MLModelStatus, MLModelSweep
from app.models.reconciliation import ReconciliationBreak
from app.models.strategy import BacktestResult, BacktestRun, BacktestStatus, Strategy
from app.models.universe import Universe, UniverseSnapshot
from app.models.user import User

__all__ = [
    "Account",
    "AccountEquitySnapshot",
    "AutoTradeConfig",
    "AutoTradeRun",
    "BacktestResult",
    "BacktestRun",
    "BacktestStatus",
    "Base",
    "FactorValue",
    "Fill",
    "FundingPayment",
    "FundingRate",
    "Instrument",
    "Kline",
    "LeverageChange",
    "LiquidationEvent",
    "MLAlgorithm",
    "MLModelResult",
    "MLModelRun",
    "MLModelStatus",
    "MLModelSweep",
    "MarginTier",
    "MarkPriceKline",
    "OpenInterest",
    "Order",
    "Position",
    "ReconciliationBreak",
    "Strategy",
    "Universe",
    "UniverseSnapshot",
    "User",
]
