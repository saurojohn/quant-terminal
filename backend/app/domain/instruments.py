"""合约与保证金分档。对应 DESIGN.md §4.1。

这是整个系统正确性的地基:合约乘数(contract_size)、保证金分档、资金费周期
如果解析有误,会导致全部持仓在数量级或成本上出错。这里只定义数据结构,
具体数值由 ExchangeAdapter(Task 4/5)从交易所 API 获取——本模块不含任何
交易所特定的硬编码常量。
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from app.domain.enums import ContractType, InstrumentStatus, MarginModel


@dataclass(frozen=True)
class MarginTier:
    """维持保证金分档中的一档。

    `maintenance_amount`(速算额)存在的意义是让 `MM(N) = N × rate − amount`
    这个分段函数在档位边界处连续。Gate.io 与 Binance 都有(Gate.io 的字段名
    是 `deduction`),并非只有其中一家——详见 DESIGN.md AD-2。
    """

    notional_floor: Decimal
    notional_cap: Decimal
    maintenance_margin_rate: Decimal
    maintenance_amount: Decimal
    max_leverage: int


@dataclass(frozen=True)
class Instrument:
    """一个交易所上的一个合约。全局唯一标识为 (exchange, symbol)。"""

    id: int
    exchange: str
    """交易所标识,如 "gateio" | "binance"。"""

    symbol: str
    """规范化符号,CCXT 风格:"BTC/USDT:USDT"。"""

    raw_symbol: str
    """交易所原始符号,如 "BTC_USDT"(Gate.io)/ "BTCUSDT"(Binance)。"""

    contract_type: ContractType
    base: str
    quote: str
    settle: str

    # 交易规则 —— 下单前必须校验
    tick_size: Decimal
    qty_step: Decimal
    min_qty: Decimal
    min_notional: Decimal
    contract_size: Decimal
    """合约乘数 / quanto_multiplier。Gate.io: 1 张 = contract_size 个标的;
    策略层始终以「标的数量」思考,张数换算由 ExchangeAdapter 负责(见 AD-2)。"""

    # 保证金
    max_leverage: int
    margin_model: MarginModel
    margin_tiers: list[MarginTier]

    # 资金费
    funding_interval_hours: int
    """资金费结算周期,按合约实际读取,不可硬编码为 8。"""

    # 生命周期 —— point-in-time 回测必需
    status: InstrumentStatus
    listed_at: datetime
    delisted_at: datetime | None
