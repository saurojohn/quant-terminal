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


class OrderSource(str, Enum):
    """这张单是谁下的。

    **存在的理由是"撤掉上一轮自己挂的单"这个动作必须精确。** 挂单调仓时,
    上一轮没成交的单会一直挂在盘口,下一轮必须先撤掉再重新挂;而"撤掉这个
    账户所有未完结的单"会把用户自己挂的限价单一起撤掉——那是在毁掉用户的
    意图。
    """

    MANUAL = "manual"
    """人在界面上下的单。**自动调仓永远不碰它们。**"""

    AUTO_TRADE = "auto_trade"
    """自动调仓下的单。"""

    EMERGENCY = "emergency"
    """紧急平仓下的单。与 `AUTO_TRADE` 分开,是因为"撤掉上一轮的调仓单"
    绝不该把一笔正在执行的紧急平仓也撤掉。"""


class OrderStatus(str, Enum):
    NEW = "new"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELED = "canceled"
    REJECTED = "rejected"
    EXPIRED = "expired"

    SUBMITTING = "submitting"
    """实盘下单专属(Phase 2)——`client_order_id` 已经生成、本地行已经落库,
    但还没拿到交易所对这笔提交的确定性结果(成功/失败)。模拟盘/回测不会
    产生这个状态:本地撮合是同步的,不存在"提交中"这个中间态。"""

    SUBMISSION_UNKNOWN = "submission_unknown"
    """实盘下单专属(Phase 2)——提交时遇到网络类超时,之后用同一个
    `client_order_id` 去 `fetch_order`/`fetch_open_orders` 确认也失败了。
    这是"提交结果不确定"的终态,不会被系统自动重试或改判,必须留给人看。"""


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
    """区分回测/模拟盘/实盘账户。三者共用同一套撮合内核结算逻辑(见 AD-1)——
    `LIVE` 账户的成交来自真实交易所而非本地撮合,但落库的 `Order`/`Fill`
    行结构与前两者完全一致。
    """

    BACKTEST = "backtest"
    PAPER = "paper"
    LIVE = "live"
