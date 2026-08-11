"""领域枚举。对应 DESIGN.md §4 的类型定义。

这些枚举只描述业务概念,不携带任何交易所特定的常量或规则——那些规则
一律经 ExchangeAdapter 获取(见 AD-2)。
"""

from enum import Enum


class ContractType(str, Enum):
    """合约类型。本期只实现 LINEAR_PERP,其余预留。"""

    LINEAR_PERP = "linear_perp"
    INVERSE_PERP = "inverse_perp"
    LINEAR_FUTURES = "linear_futures"


class MarginModel(str, Enum):
    """维持保证金计算模型。内核只调用 adapter.maintenance_margin(),不感知具体模型。"""

    TIERED_DEDUCTION = "tiered_deduction"
    """分档 + 速算额,如 Binance。"""

    RISK_LIMIT = "risk_limit"
    """风险限额体系,如 Gate.io。"""


class InstrumentStatus(str, Enum):
    """合约生命周期状态,用于 point-in-time 标的池与回测。"""

    TRADING = "trading"
    DELISTED = "delisted"


class OrderSide(str, Enum):
    BUY = "buy"
    SELL = "sell"


class OrderType(str, Enum):
    MARKET = "market"
    LIMIT = "limit"
    STOP_MARKET = "stop_market"
    STOP_LIMIT = "stop_limit"
    TAKE_PROFIT = "take_profit"


class TimeInForce(str, Enum):
    GTC = "gtc"
    """Good-Til-Canceled。"""

    IOC = "ioc"
    """Immediate-Or-Cancel。"""

    FOK = "fok"
    """Fill-Or-Kill。"""

    POST_ONLY = "post_only"


class OrderStatus(str, Enum):
    NEW = "new"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELED = "canceled"
    REJECTED = "rejected"
    EXPIRED = "expired"


class PositionSide(str, Enum):
    """单向模式(one-way)下,持仓方向由 qty 的符号表达;此枚举用于展示与查询。"""

    LONG = "long"
    SHORT = "short"


class MarginMode(str, Enum):
    CROSS = "cross"
    ISOLATED = "isolated"


class PositionMode(str, Enum):
    """首期只实现单向模式,双向模式(可同时持多空)预留。"""

    ONE_WAY = "one_way"
    HEDGE = "hedge"


class AccountMode(str, Enum):
    """区分回测账户与模拟盘账户,两者共用同一套撮合内核(见 AD-1)。"""

    BACKTEST = "backtest"
    PAPER = "paper"
