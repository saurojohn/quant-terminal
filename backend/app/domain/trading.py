"""交易核心值对象。对应 DESIGN.md §4.3。

Account/Position 是引擎在撮合过程中会产生新状态的可变对象(而非频繁重建的
frozen 对象),但撮合内核本身(Task 8+)必须是纯函数——接受这些对象的当前
状态与一个事件,返回新状态,不在内部产生 IO 副作用。

金额、价格、数量一律 Decimal(AD-7),禁止 float。
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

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


@dataclass
class Account:
    id: int
    user_id: int
    mode: AccountMode
    settle_currency: str
    wallet_balance: Decimal
    """钱包余额(已实现盈亏结算后)。"""

    margin_mode: MarginMode
    position_mode: PositionMode
    """首期只支持 ONE_WAY;HEDGE 预留。"""

    # 以下派生值由撮合内核实时计算,不落库、不作为构造参数持久化:
    #   equity             = wallet_balance + Σ unrealized_pnl
    #   used_margin         = Σ position initial_margin + Σ open_order margin
    #   available           = equity - used_margin
    #   maintenance_margin  = Σ adapter.maintenance_margin(position notional)


@dataclass
class Position:
    account_id: int
    instrument_id: int
    side: PositionSide
    """单向模式下由 qty 符号表达,此字段用于展示与查询。"""

    qty: Decimal
    """以标的数量计,非张数。"""

    entry_price: Decimal
    leverage: int
    """AD-5:可随时调整。调整需经安全校验(不立即触发强平、可用保证金非负)。"""

    isolated_margin: Decimal | None
    """逐仓模式下的独立保证金;全仓模式下为 None。"""

    realized_pnl: Decimal
    cum_funding: Decimal
    """累计资金费,单独记账,不与价格盈亏混淆,便于盈亏归因。"""


@dataclass
class Order:
    id: int
    account_id: int
    instrument_id: int
    side: OrderSide
    type: OrderType
    qty: Decimal
    price: Decimal | None
    stop_price: Decimal | None
    reduce_only: bool
    """只减仓,不开新仓。"""

    time_in_force: TimeInForce
    status: OrderStatus
    client_order_id: str
    """幂等键。"""

    created_at_bar: datetime
    """下单所在 bar 的时间戳,用于强制 T+1 开盘成交(AD-4)。"""


@dataclass
class Fill:
    order_id: int
    price: Decimal
    qty: Decimal
    fee: Decimal
    fee_rate: Decimal
    is_maker: bool
    realized_pnl: Decimal
    """该笔成交产生的已实现盈亏,平仓时非零。"""

    ts: datetime


@dataclass
class FundingPayment:
    """独立记账,不混入 Fill,便于盈亏归因(总盈亏 = 价格盈亏 − 手续费 − 资金费 − 强平损失)。"""

    account_id: int
    instrument_id: int
    funding_time: datetime
    rate: Decimal
    position_qty: Decimal
    mark_price: Decimal
    amount: Decimal
    """负数 = 支付,正数 = 收取。"""


@dataclass
class LeverageChange:
    """杠杆变更审计记录(AD-5)。"""

    account_id: int
    instrument_id: int
    ts: datetime
    from_leverage: int
    to_leverage: int
