"""模拟盘 API 的请求/响应模型(Task 24)。

`Decimal` 保持 pydantic 默认的字符串序列化——与 `app/schemas/backtest.py`
同样的理由:经 float 中间态会引入原本不存在的误差。
"""

from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, Field, field_validator

from app.domain.enums import (
    AccountMode,
    MarginMode,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionMode,
    TimeInForce,
)


class FeeConfigIn(BaseModel):
    """没有默认值:手续费是交易所/账户等级特有的,不该替用户猜一个数字。"""

    maker_fee: Decimal
    taker_fee: Decimal
    fill_requires_trade_through: bool = Field(
        default=False,
        description=(
            "挂单要**穿过**挂单价才算成交(默认 false = 触及即成交,与这个字段"
            "加入之前完全一样)。它与 spread_bps 是互补的两半:价差只作用在吃单上,"
            "挂单那部分的真实成本来自队列位置与逆向选择。"
        ),
    )
    spread_bps: Decimal | None = Field(
        default=None,
        ge=0,
        le=1000,
        description=(
            "模拟盘撮合时按这个基点数收半价差。留空(默认)= 不收,与这个字段"
            "加入之前完全一样。**模拟盘此前完全不计价差**:同一瞬间市价买与"
            "市价卖拿到同一个价格。注意它补不上队列位置——挂单成交仍然按挂单价,"
            "现实里那部分逆向选择成本模拟不出来。"
        ),
    )
    liquidation_fee_rate: Decimal = Field(
        default=Decimal(0),
        description=(
            "留 0(默认)时,**实盘账户会按交易所自动推导**:gateio 取该账户的 "
            "taker 费率(Gate.io 官方强平价公式带 Taker Fee Rate 一项,已用其"
            "官方算例逐位核对),binance 及其他未查证的交易所留 0。模拟盘与"
            "回测**不推导**——那里的费率是建模选择,见 app/schemas/backtest.py "
            "同名字段。显式填了非 0 值则一律以填的为准。"
            "推导规则见 app/services/liquidation_fee.py。"
        ),
    )


class AccountCreate(BaseModel):
    name: str = Field(min_length=1)
    settle_currency: str = "USDT"
    wallet_balance: Decimal
    margin_mode: MarginMode = MarginMode.CROSS
    position_mode: PositionMode = PositionMode.ONE_WAY
    fee_config: FeeConfigIn

    @field_validator("wallet_balance")
    @classmethod
    def _positive_balance(cls, value: Decimal) -> Decimal:
        if value <= 0:
            raise ValueError("wallet_balance 必须为正")
        return value


class AccountOut(BaseModel):
    id: int
    name: str
    settle_currency: str
    margin_mode: MarginMode
    position_mode: PositionMode
    wallet_balance: Decimal
    equity: Decimal
    available_margin: Decimal
    used_margin: Decimal
    margin_ratio: Decimal | None
    maker_fee: Decimal
    taker_fee: Decimal
    liquidation_fee_rate: Decimal
    spread_bps: Decimal | None
    fill_requires_trade_through: bool
    mode: AccountMode
    """实盘 Phase 2 新增——前端靠这个字段区分模拟盘/实盘账户,驱动下单
    二次确认弹窗、真实资金警示横幅这类只在 `mode="live"` 时才该出现的
    UI(`GET /api/paper/accounts/{id}` 与模拟盘账户共用同一个响应模型,
    不单独开一套 schema,理由见 `app/api/paper.py::_load_engine` 的文档
    字符串:两种账户走的是同一批端点)。"""

    exchange: str | None
    """实盘账户必填、模拟盘账户恒为 None——见 `Account.exchange` 的文档
    字符串。"""


class OrderCreate(BaseModel):
    exchange: str
    symbol: str
    side: OrderSide
    order_type: OrderType
    qty: Decimal
    price: Decimal | None = None
    stop_price: Decimal | None = None
    reduce_only: bool = False
    time_in_force: TimeInForce = TimeInForce.GTC
    client_order_id: str | None = None

    @field_validator("qty")
    @classmethod
    def _positive_qty(cls, value: Decimal) -> Decimal:
        if value <= 0:
            raise ValueError("qty 必须为正")
        return value


class OrderPreviewOut(BaseModel):
    """下单前的估算,不产生任何持久化状态。"""

    accepted: bool
    required_margin: Decimal | None
    liquidation_price: Decimal | None
    rejection_code: str | None
    rejection_message: str | None


class FillOut(BaseModel):
    order_id: int
    symbol: str
    price: Decimal
    qty: Decimal
    fee: Decimal
    is_maker: bool
    realized_pnl: Decimal
    ts: datetime


class OrderOut(BaseModel):
    accepted: bool
    order_id: int | None
    status: OrderStatus | None
    fill: FillOut | None
    rejection_code: str | None
    rejection_message: str | None


class PendingOrderOut(BaseModel):
    order_id: int
    symbol: str
    side: OrderSide
    order_type: OrderType
    qty: Decimal
    price: Decimal | None
    stop_price: Decimal | None
    reduce_only: bool
    time_in_force: TimeInForce


class AttentionOrderOut(BaseModel):
    """提交结果不确定、需要人去交易所后台核对的订单(实盘)。

    与 `PendingOrderOut` 分开是因为**它不是挂单**:这笔单在交易所那边到底
    有没有成立还没有定论,列进挂单表会让人以为有一张可以撤的单,而撤单
    需要 `exchange_order_id`——正是它缺的那个东西。
    """

    order_id: int
    symbol: str
    side: OrderSide
    order_type: OrderType
    qty: Decimal
    price: Decimal | None
    client_order_id: str
    """**去交易所后台核对时用的就是这个。** 提交前就已经写进本地行,
    所以即使 `exchange_order_id` 从未回填,它也一定存在。"""

    created_at: datetime


class EquityPointOut(BaseModel):
    """一次权益采样。字段名与 `backtest` 那侧的权益曲线刻意保持一致
    (`ts`/`equity`),前端才能用同一个图表组件画实盘净值和回测净值——
    "拿实盘曲线跟当初那条回测曲线比一比"是这张表最终要支撑的问题。"""

    ts: datetime
    equity: Decimal
    wallet_balance: Decimal
    margin_ratio: Decimal | None


class SymbolAttributionOut(BaseModel):
    symbol: str
    price_pnl: Decimal
    fees: Decimal
    """正数 = 成本(maker 返佣会让它为负)。"""

    funding: Decimal
    """正数 = 收到(净多头在正费率下通常为负)。"""

    net: Decimal
    fill_count: int


class CurveMetricsOut(BaseModel):
    points: int
    span_days: float
    sample_interval_seconds: float
    annualized_return: Decimal | None
    sharpe: Decimal | None
    max_drawdown: Decimal | None


class ComparisonOut(BaseModel):
    """账户 vs 回测的并排指标。

    **只放按周期归一化、因而可比的三个指标。** 总收益不在其中:回测跑三年、
    账户跑三周,放在一起没有意义。两边的 `span_days` 和 `points` 一并给出,
    读的人得知道自己在拿多长的样本做判断。
    """

    backtest: CurveMetricsOut | None
    live: CurveMetricsOut | None
    resampled_to_seconds: float | None
    """账户权益被重采样到的间隔(取自回测曲线)。不对齐采样频率的话,夏普
    系统性地让实盘显得更差,而那会让人去改一个根本没坏的策略。"""

    note: str | None


class AttributionOut(BaseModel):
    """盈亏归因。符号约定与回测报告(`compute_report`)逐字一致,两份可以
    直接并排比较——否则"实盘比回测差"永远说不清是策略退化还是口径不同。"""

    since: datetime
    until: datetime
    price_pnl: Decimal
    fees: Decimal
    funding: Decimal
    liquidation_loss: Decimal
    """强平损失(正数 = 损失)。模拟盘的强平不写成交行,所以它单独从
    `liquidation_events` 取;实盘的交易所强平以普通成交进 `fills`,已经
    计入 `price_pnl`,两者不重复计数。"""

    net: Decimal
    dominant_cost: str | None
    """四项里拖累最大的那一项(`price_pnl`/`fees`/`funding`/`liquidation`)。
    账户纯赚时为 null——那时不存在"最大拖累"这个问题。"""

    by_symbol: list[SymbolAttributionOut]


class PositionOut(BaseModel):
    """强平价/保证金率是随行情实时变动的派生量,不落库,每次查询现算。"""

    symbol: str
    qty: Decimal
    entry_price: Decimal
    mark_price: Decimal | None
    leverage: int
    isolated_margin: Decimal
    unrealized_pnl: Decimal | None
    liquidation_price: Decimal | None
    margin_ratio: Decimal | None


class FundingPaymentOut(BaseModel):
    symbol: str
    rate: Decimal
    amount: Decimal
    ts: datetime


class LeverageChangeIn(BaseModel):
    symbol: str
    leverage: int = Field(gt=0)


class LeverageChangeOut(BaseModel):
    accepted: bool
    rejection: str | None
