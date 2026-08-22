"""ExchangeAdapter 协议。对应 DESIGN.md §5.1。

这是系统与交易所之间的**唯一**边界。撮合内核、回测引擎、因子引擎都不直接
接触 ccxt 或任何交易所 SDK——它们只认这个协议(AD-2)。

**内核中零交易所常量硬编码**是一条硬性约束:维持保证金公式、合约乘数、
资金费周期都必须经本协议获取。新增一家交易所 = 新增一个实现类,系统其余
部分零改动。
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable

from app.domain.enums import (
    MarginMode,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    TimeInForce,
)
from app.domain.instruments import Instrument, MarginTier
from app.domain.market_data import FundingRate, Kline, MarkPrice, OpenInterestPoint, Trade
from app.exchanges.retention import DataKind, RetentionWindow


@runtime_checkable
class ExchangeAdapter(Protocol):
    """一家交易所的适配器。所有数量参数与返回值均以**标的数量**计,
    张数换算在实现内部完成,协议之外看不到「张」这个概念。"""

    name: str

    # --- 元数据 ---

    async def fetch_instruments(self) -> list[Instrument]:
        """拉取该交易所全部合约规格。实现应缓存结果供取整/换算方法使用。"""
        ...

    async def fetch_margin_tiers(self, symbol: str) -> list[MarginTier]:
        ...

    def retention(self, kind: DataKind, interval: str | None = None) -> RetentionWindow:
        """该类数据的可回溯范围。

        回填服务据此把请求区间钳制到实际可得的范围并如实报告,而不是撞上
        API 报错、或者拿到静默截断的结果还以为成功了。K 线类的保留期可能
        随周期变化(Gate.io 是"最近 N 根"),所以需要 interval 参数。
        """
        ...

    # --- 历史数据 ---

    # `until` 是**闭合窗口的右端**。不给的话交易所自己决定给哪一段:多数是
    # 从 `since` 往后取,但实测 Bybit 的持仓量端点在区间大于它的单次上限时
    # 返回的是**最新**一段而不是最旧一段(见 `app/services/backfill.py` 的
    # `_fetch_page`)。回填层靠收窄窗口把这个差异抹平,所以这四个方法都要
    # 能接受右端。
    async def fetch_klines(
        self,
        symbol: str,
        interval: str,
        since: datetime | None = None,
        limit: int | None = None,
        until: datetime | None = None,
    ) -> list[Kline]:
        ...

    async def fetch_funding_history(
        self,
        symbol: str,
        since: datetime | None = None,
        limit: int | None = None,
        until: datetime | None = None,
    ) -> list[FundingRate]:
        ...

    async def fetch_mark_price_klines(
        self,
        symbol: str,
        interval: str,
        since: datetime | None = None,
        limit: int | None = None,
        until: datetime | None = None,
    ) -> list[Kline]:
        ...

    async def fetch_open_interest_history(
        self,
        symbol: str,
        interval: str,
        since: datetime | None = None,
        limit: int | None = None,
        until: datetime | None = None,
    ) -> list[OpenInterestPoint]:
        ...

    # --- 实时流 ---
    #
    # 三个方法都返回 (symbol, 数据) 元组而非裸数据:多合约共用一条订阅时,
    # 一条不知道归属的成交/标记价是没有用的。历史接口不需要 symbol
    # (查询时已指定),流式接口必须要。

    def watch_trades(self, symbols: list[str]) -> AsyncIterator[tuple[str, Trade]]:
        ...

    def watch_mark_price(self, symbols: list[str]) -> AsyncIterator[tuple[str, MarkPrice]]:
        ...

    def watch_klines(
        self, symbols: list[str], interval: str
    ) -> AsyncIterator[tuple[str, Kline]]:
        ...

    # --- 规则(精度敏感,原生适配器必须覆盖) ---

    def round_price(self, symbol: str, price: Decimal) -> Decimal:
        """按 tick_size 向下取整。"""
        ...

    def round_qty(self, symbol: str, qty: Decimal) -> Decimal:
        """按 qty_step 向下取整。输入输出均为标的数量。"""
        ...

    def to_contracts(self, symbol: str, qty: Decimal) -> Decimal:
        """标的数量 → 张数。"""
        ...

    def from_contracts(self, symbol: str, contracts: Decimal) -> Decimal:
        """张数 → 标的数量。"""
        ...

    def maintenance_margin(self, symbol: str, notional: Decimal) -> Decimal:
        """按名义价值计算维持保证金。

        **内核只调用,不实现**——各交易所的分档规则不同,这是把差异挡在
        边界之外的关键一环(AD-2)。
        """
        ...

    def fee_rates(self, symbol: str) -> tuple[Decimal, Decimal]:
        """返回 (maker, taker) 费率。"""
        ...

    async def close(self) -> None:
        """释放底层连接。"""
        ...


@dataclass(frozen=True)
class ExchangeBalance:
    """真实交易所账户的合约钱包余额(实盘 Phase 1)——与
    `PaperTradingEngine.account_overview()` 的返回值刻意不是同一个类型:
    模拟盘的权益/保证金是本地按持仓推算的,这里是交易所自己上报的数字,
    混用会让人分不清一个值到底来自计算还是来自查询。"""

    currency: str
    total: Decimal
    free: Decimal
    used: Decimal


@dataclass(frozen=True)
class ExchangePosition:
    """真实交易所返回的一条持仓,已把张数换算成标的数量(与
    `ExchangeAdapter` 全文一致的"协议之外不出现张"约定)。"""

    symbol: str
    side: PositionSide
    qty: Decimal
    entry_price: Decimal
    leverage: int
    unrealized_pnl: Decimal
    mark_price: Decimal | None
    liquidation_price: Decimal | None

    maintenance_margin: Decimal | None = None
    """这条持仓当前占用的维持保证金。"""

    margin_ratio: Decimal | None = None
    """维持保证金 / 保证金余额,与 `app/engine/account.py::margin_ratio`
    同一个定义(越接近 1 越危险,≥1 触发强平),因此实盘与模拟盘的这个数字
    可以放在同一列里对比。

    **可空,而且"空"是有意义的**:不是每家交易所都给。取不到时必须是 None
    而不是 0 —— 0 会被下游读成"离强平极远",是所有取值里最危险的一个误读。
    """


@dataclass(frozen=True)
class ExchangeOrderAck:
    """交易所对一次下单/撤单/查询的响应,已归一化成本系统的 `OrderStatus`。

    `status` 只会是 `NEW`/`PARTIALLY_FILLED`/`FILLED`/`CANCELED`/`REJECTED`
    之一——`SUBMITTING`/`SUBMISSION_UNKNOWN` 是本地状态机独有的中间态,
    交易所自己的订单永远不会处于这两种状态(适配器层不产出它们,只有
    `LiveTradingEngine` 会在提交结果不确定时把本地行标成这两个值)。
    """

    exchange_order_id: str
    status: OrderStatus
    filled_qty: Decimal
    average_price: Decimal | None
    client_order_id: str | None = None
    """下单时提交的幂等键,原样带回(实盘 Phase 3)。`watch_orders`/
    `fetch_open_orders` 推送的订单更新不一定能提供本地已知的
    `exchange_order_id`(比如 `SUBMISSION_UNKNOWN` 那种提交结果本来就没确认
    过的订单)——这种情况下只能靠 `client_order_id` 把交易所事件与本地
    `Order` 行对上号。"""


@dataclass(frozen=True)
class ExchangeFill:
    """交易所上报的一笔真实成交(实盘 Phase 3)——`watch_my_trades`/
    `fetch_my_trades` 共用同一个形状,WebSocket 监听服务与对账 cron 都产出
    这个类型,落库逻辑(`app/repositories/trading.py::record_live_fill`)
    因此不用关心数据来自哪一条路径。

    刻意不带 `realized_pnl`——`LiveTradingEngine` 不维护本地持仓镜像
    (`positions()` 直接查交易所),没有本地持仓状态就无法诚实地算出这一笔
    成交的已实现盈亏是多少,伪造一个数字比留空更危险。
    """

    exchange_fill_id: str
    exchange_order_id: str | None
    symbol: str
    side: OrderSide
    qty: Decimal
    price: Decimal
    fee: Decimal
    is_maker: bool
    ts: datetime


class UnsupportedOrderTypeError(ValueError):
    """`order_type` 不被实盘下单支持,或条件单缺少必需的触发价。

    支持范围:`MARKET`/`LIMIT`,以及条件单 `STOP_MARKET`/`STOP_LIMIT`/
    `TAKE_PROFIT`(实盘 Phase 5 加,靠 ccxt 统一层的 `stopLossPrice`/
    `takeProfitPrice` 参数实现,见 `ccxt_adapter._TRIGGER_PARAM_BY_TYPE`)。

    `TimeInForce.POST_ONLY` 也走这个异常——ccxt 用独立的 `postOnly` 布尔
    参数表达它,不是 `timeInForce` 的取值,实盘尚未支持。"""


@runtime_checkable
class AuthenticatedExchangeAdapter(Protocol):
    """凭据构造出的适配器才实现的协议——账户级查询/配置动作在这里,
    与 `ExchangeAdapter`(纯只读行情,任何人都能构造、不需要凭据)刻意分开。
    调用方拿到一个 `ExchangeAdapter` 类型的引用时,不该以为它能查余额或
    改杠杆;拿到 `AuthenticatedExchangeAdapter` 才代表这是一个配了真实
    凭据的实例。

    下单/撤单(`place_order`/`cancel_order`/`fetch_order_by_client_id`,
    实盘 Phase 2)牵扯幂等提交这一整套单独的
    正确性要求,不属于"打通认证"这一步。
    """

    name: str

    async def fetch_balance(self) -> ExchangeBalance: ...

    async def fetch_positions(self) -> list[ExchangePosition]:
        """**要求已调用过 `fetch_instruments()`**——张数换算成标的数量
        需要合约乘数,与 `ExchangeAdapter.round_qty`/`to_contracts` 等方法
        的既有前提一致(未加载时抛 `InstrumentsNotLoadedError`)。"""
        ...

    async def set_position_mode(self, hedge_mode: bool) -> None:
        """`hedge_mode=False` 即单向持仓——本项目 `PositionMode` 目前只
        支持 `ONE_WAY`(见 `app/domain/enums.py`),调用方应恒传 `False`。"""
        ...

    async def set_margin_mode(self, symbol: str, mode: MarginMode) -> None: ...

    async def set_leverage(self, symbol: str, leverage: int) -> None: ...

    async def place_order(
        self,
        symbol: str,
        side: OrderSide,
        order_type: OrderType,
        qty: Decimal,
        *,
        price: Decimal | None = None,
        stop_price: Decimal | None = None,
        reduce_only: bool = False,
        client_order_id: str,
        time_in_force: TimeInForce = TimeInForce.GTC,
    ) -> ExchangeOrderAck:
        """提交一笔订单。**只允许调用方尝试一次,内部绝不做任何重试**——
        与本协议其余方法(内部靠 `with_retry` 自动重试 `NetworkError`)刻意
        不同:下单遇到网络类异常时,提交是否成功是未知的,盲目重试可能
        造成重复下单。异常必须原样向上抛给 `LiveTradingEngine`,由它决定
        "用同一个 `client_order_id` 查一遍再决定要不要重试"这套幂等确认
        流程——这个决定不属于适配器这一层。

        条件单(`STOP_MARKET`/`STOP_LIMIT`/`TAKE_PROFIT`)必须给 `stop_price`
        ——那是触发价。普通市价/限价单传了会被忽略。

        Raises:
            UnsupportedOrderTypeError: 不支持的 `order_type`,或条件单缺
                `stop_price`。
        """
        ...

    async def cancel_order(self, symbol: str, exchange_order_id: str) -> None: ...

    async def fetch_order_by_client_id(
        self, symbol: str, client_order_id: str
    ) -> ExchangeOrderAck | None:
        """用下单时生成的 `client_order_id` 查一笔订单当前状态——**不是**用
        交易所的 `exchange_order_id` 查(那要求已经拿到了提交结果,而这个
        方法存在的意义正是"提交结果没拿到"这种情况)。查到返回
        `ExchangeOrderAck`,确认没查到返回 `None`(调用方据此判断能否安全
        重试同一个 `client_order_id`)。
        """
        ...

    async def fetch_open_orders(self) -> list[tuple[str, ExchangeOrderAck]]:
        """账户当前全部未完结订单,按 `(symbol, ack)` 返回(实盘 Phase 3)——
        `sweep_live_reconciliation` 对账 cron 用它一次性核对本地"以为还
        挂着"的订单是否与交易所一致,不必逐个已知订单单独查一遍。"""
        ...

    async def fetch_my_trades(
        self, symbol: str, since: datetime | None = None
    ) -> list[ExchangeFill]:
        """指定合约的历史成交(实盘 Phase 3)——对账 cron 用它补齐 WebSocket
        监听服务可能因为断线而漏掉的成交。`since` 传对账游标(该合约本地
        已知的最新一笔成交时间),不省略是因为不带 `since` 的全量拉取在
        成交历史很长的合约上代价太大,而且没有必要——已经落库过的成交
        不需要再看一遍。"""
        ...

    def watch_orders(self) -> AsyncIterator[ExchangeOrderAck]:
        """订阅账户全部订单状态变化(实盘 Phase 3)——与
        `ExchangeAdapter.watch_trades` 同样的 CCXT 推送语义(每次调用返回
        自上次以来的增量,必须在循环里反复调用)。不按 `symbol` 过滤:
        一个账户可能同时在多个合约上有挂单,`LiveFillListener` 需要看到
        全部,不能预先假设只关心某几个合约。"""
        ...

    def watch_my_trades(self) -> AsyncIterator[ExchangeFill]:
        """订阅账户全部真实成交(实盘 Phase 3)——`LiveFillListener` 的主
        路径,`fetch_my_trades`/对账 cron 是它断线时的安全网,不是替代。"""
        ...

    async def close(self) -> None:
        """释放底层连接——凭据构造出的实例持有真实网络连接,调用方用完
        必须关闭,不能指望进程退出前它会被垃圾回收顺带清理。"""
        ...


@runtime_checkable
class LiveExchangeAdapter(ExchangeAdapter, AuthenticatedExchangeAdapter, Protocol):
    """两个协议的合并——`GateioAdapter`/`BinanceAdapter` 用凭据构造出的
    实例天生同时满足两者(同一个类实现了全部方法),但下单编排层
    (`app/services/live_engine.py::LiveTradingEngine`)两边的方法都要用:
    既要 `AuthenticatedExchangeAdapter` 的 `place_order`/`fetch_positions`,
    也要 `ExchangeAdapter` 的 `round_price`/`round_qty`/`fetch_instruments`
    (下单精度取整、张↔标的数量换算)。只用其中一个协议类型标注
    `self.adapter` 会让 mypy 看不到另一半方法。
    """
