"""基于 CCXT 的通用交易所适配器。

覆盖广度用的兜底实现:任何 CCXT 支持的交易所都能接入。精度敏感的部分
(Gate.io 的合约乘数换算、各家的保证金字段差异)由原生适配器覆盖——
见 AD-2 与 Task 5。

**张 / 币 换算是本模块最容易出错的地方。** CCXT 在多个位置返回的数量都是
**张数**而非标的数量,已实测确认的有:

  - `market["precision"]["amount"]`  Gate.io 全部 889 个线性永续均为 1.0(整数张)
  - `market["limits"]["amount"]`     同上,以张计
  - OHLCV 的 volume 字段              以张计
  - `openInterestAmount`              以张计

本适配器对外一律输出**标的数量**,换算全部收口在这里。协议之外不应再出现
「张」这个概念。
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import ccxt.async_support as ccxt_async
import ccxt.pro as ccxt_pro

from app.domain.enums import (
    ContractType,
    InstrumentStatus,
    MarginMode,
    MarginModel,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    TimeInForce,
)
from app.domain.instruments import Instrument, MarginTier
from app.domain.market_data import FundingRate, Kline, MarkPrice, OpenInterestPoint, Trade
from app.domain.rounding import round_down_to_step
from app.exchanges.base import (
    ExchangeBalance,
    ExchangeFill,
    ExchangeOrderAck,
    ExchangePosition,
    UnsupportedOrderTypeError,
)
from app.exchanges.margin import derive_maintenance_amounts, maintenance_margin
from app.exchanges.retention import NO_LIMIT, DataKind, RetentionWindow
from app.exchanges.retry import RetryPolicy, with_retry
from app.exchanges.symbols import SymbolNotFoundError, SymbolPair, SymbolRegistry


class InstrumentsNotLoadedError(RuntimeError):
    """在 fetch_instruments() 之前调用了依赖合约规格的方法。"""


def to_decimal(value: object) -> Decimal:
    """float/int/str → Decimal。

    经 str() 中转而非直接 Decimal(float):后者会把 float 的二进制表示完整
    展开(Decimal(0.1) 得到 0.1000000000000000055511151231257827…),
    而 Decimal(str(0.1)) 得到干净的 0.1。CCXT 返回的都是 float,所以这一步
    是必经之路。
    """
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def ms_to_datetime(milliseconds: Any) -> datetime:
    """毫秒时间戳 → timezone-aware UTC datetime。参数类型为 Any:
    CCXT 返回的是未标注类型的原始数据,假装它有静态类型只会掩盖问题。"""
    return datetime.fromtimestamp(int(milliseconds) / 1000, tz=UTC)


def _datetime_to_ms(moment: datetime | None) -> int | None:
    return None if moment is None else int(moment.timestamp() * 1000)


def _until_params(until: datetime | None) -> dict[str, Any]:
    """窗口右端 → CCXT 的 `params`。

    CCXT 统一层用 `params["until"]`(毫秒)表达"只要这个时刻之前的数据",
    没有对应的位置参数。**为 None 时返回空字典而不是 `{"until": None}`**:
    后者会被原样塞进查询串,部分交易所会因为一个值为 null 的参数直接报错。
    """
    ms = _datetime_to_ms(until)
    return {} if ms is None else {"until": ms}


logger = logging.getLogger(__name__)

SETTLE_CURRENCY = "USDT"
"""本项目只做 USDT 本位线性永续(见 gateio.py/binance.py 模块文档字符串同
一约束),`fetch_balance` 只需要查这一个币种的钱包,不需要通用的多币种
遍历。"""

_CCXT_ORDER_TYPE = {
    OrderType.MARKET: "market",
    OrderType.LIMIT: "limit",
    # 条件单在 ccxt 统一层**不是独立的 order type**:仍然下 market/limit,
    # 靠 `params` 里的触发价字段把它变成条件单(见 `_TRIGGER_PARAM_BY_TYPE`)。
    OrderType.STOP_MARKET: "market",
    OrderType.STOP_LIMIT: "limit",
    OrderType.TAKE_PROFIT: "market",
}
"""本系统 `OrderType` → ccxt 的 `type` 参数。

**三种条件单映射到 market/limit 不是偷懒。** ccxt 的统一模型里,"这是不是
一张条件单"由 `params` 中有没有触发价字段决定,而 `type` 描述的是触发之后
用什么方式成交。Gate.io 与 Binance 的原生 API 在这一点上形状差异很大
(不同端点、不同字段名),统一层正是为了抹平它;这里如果自作聪明传
`type="stop_market"`,两家都不认。"""

_TRIGGER_PARAM_BY_TYPE = {
    OrderType.STOP_MARKET: "stopLossPrice",
    OrderType.STOP_LIMIT: "stopLossPrice",
    OrderType.TAKE_PROFIT: "takeProfitPrice",
}
"""条件单的触发价该填进 `params` 的哪个键。

用 `stopLossPrice`/`takeProfitPrice` 而不是通用的 `triggerPrice`,是因为
**方向语义不同**:同样一个触发价,止损单要求"价格朝不利方向穿越时触发",
止盈单要求"朝有利方向穿越时触发"。`triggerPrice` 只说"到这个价触发",
把方向留给交易所按订单 side 猜——两家猜法不一致。实测确认 Gate.io 与
Binance 的 ccxt 实现都识别这两个更明确的字段(`create_order` 源码里都
出现了),用它们能让方向语义由我们显式指定,不依赖各家的默认推断。"""

_CCXT_TIME_IN_FORCE = {
    TimeInForce.GTC: "GTC",
    TimeInForce.IOC: "IOC",
    TimeInForce.FOK: "FOK",
}
"""`POST_ONLY` 故意不在这张表里——ccxt 统一层对 post-only 用的是独立的
`postOnly` 布尔参数,不是 `timeInForce` 的一个取值。见 `place_order` 里对
它的单独处理。"""

_CCXT_ORDER_STATUS = {
    "open": OrderStatus.NEW,
    "closed": OrderStatus.FILLED,
    "canceled": OrderStatus.CANCELED,
    "expired": OrderStatus.EXPIRED,
    "rejected": OrderStatus.REJECTED,
}
"""CCXT 统一订单状态("open"/"closed"/"canceled"/"expired"/"rejected")
到本系统 `OrderStatus` 的映射。"closed" 映射到 `FILLED` 而非区分"完全成交"
与"部分成交后失效"——ccxt 统一层用同一个 "closed" 表示"这张单不会再变化
了"(不管是撮合完还是被交易所判定结束),调用方(`LiveTradingEngine`)
应该用 `filled_qty` 而非这个状态本身去判断到底成交了多少,不能只看状态名。"""


def _position_margin_ratio(
    row: dict[str, Any], maintenance: Decimal | None
) -> Decimal | None:
    """从 ccxt 的统一持仓里取出保证金率——**取不到就返回 None,绝不编造**。

    四家的实际情况(实测 ccxt 源码,2026-08):

    | 交易所 | `marginRatio` | 备注 |
    |---|---|---|
    | Binance USDM | ✅ | 走 `parse_position_risk`(`fetchPositions` 的默认解析器) |
    | OKX | ✅ | |
    | Bybit | ✅ | |
    | **Gate.io** | ❌ 硬编码 `None` | 但 `maintenanceMargin` 与 `collateral` 都给 |

    所以对 Gate.io ——**本项目的主交易所**——退回到按定义自己算:
    `维持保证金 / 保证金余额`,与 `app/engine/account.py::margin_ratio`
    是同一条公式,不是另发明一个近似。

    `collateral <= 0` 时不算:那时"比率"没有意义(除零或符号翻转),与内核
    那个函数在权益非正时返回 None 是同一个判断。
    """
    reported = row.get("marginRatio")
    if reported is not None:
        return to_decimal(reported)

    collateral = row.get("collateral")
    if maintenance is None or collateral is None:
        return None
    collateral_value = to_decimal(collateral)
    if collateral_value <= 0:
        return None
    return maintenance / collateral_value


def _to_ccxt_order_type(order_type: OrderType) -> str:
    try:
        return _CCXT_ORDER_TYPE[order_type]
    except KeyError:
        raise UnsupportedOrderTypeError(f"实盘下单不支持 {order_type.value}") from None


def _from_ccxt_order_status(raw_status: str) -> OrderStatus:
    return _CCXT_ORDER_STATUS.get(raw_status, OrderStatus.NEW)



class CcxtAdapter:
    _exchange_client_order_id_prefix: str | None = None
    """交易所替我们的 client order id 补的前缀(回报里原样带着)。默认没有;
    Gate.io 要求 `t-`,见 `GateioAdapter` 与 `_local_client_order_id`。"""

    """实现 ExchangeAdapter 协议的 CCXT 通用后端。"""

    def __init__(
        self,
        exchange_id: str,
        *,
        retry_policy: RetryPolicy | None = None,
        exchange: Any = None,
        pro_exchange: Any = None,
    ) -> None:
        """
        Args:
            exchange_id: CCXT 交易所 id。注意 Gate.io 的 id 是 `gate` 而非 `gateio`。
            exchange: 注入点,测试中传入 fake 以避免真实网络请求。
            pro_exchange: WebSocket 侧的注入点。省略时复用 `exchange`。
        """
        self.name = exchange_id
        self._retry_policy = retry_policy
        if exchange is not None:
            self._exchange = exchange
            self._pro_exchange = pro_exchange if pro_exchange is not None else exchange
        else:
            exchange_class = getattr(ccxt_async, exchange_id)
            # 主动限速交给 CCXT——它内置了每家交易所的限额参数(见 retry.py)。
            self._exchange = exchange_class({"enableRateLimit": True})
            # WebSocket 用独立实例:REST 与 WS 的连接生命周期不同,
            # 共用一个实例会让关闭 REST 连接顺带断掉行情流。
            self._pro_exchange = getattr(ccxt_pro, exchange_id)()
        self._instruments: dict[str, Instrument] = {}
        self._registry: SymbolRegistry | None = None
        self._margin_tiers: dict[str, list[MarginTier]] = {}

    def _apply_credentials(
        self, *, api_key: str, api_secret: str, testnet: bool, passphrase: str | None = None
    ) -> None:
        """`authenticated()` 的共用尾段——不能在这里当 classmethod 直接
        `cls(...)`:`CcxtAdapter.__init__` 要求 `exchange_id` 位置参数,而
        `GateioAdapter`/`BinanceAdapter` 各自的 `__init__` 把它写死、不再
        对外暴露这个参数,两者签名不兼容,mypy strict 会在 `CcxtAdapter`
        这层就报"缺 exchange_id"。因此每个具体子类各自定义一个薄
        `authenticated()` classmethod(`cls(retry_policy=...)` 走子类自己的
        `__init__`,类型对得上),构造完成后调这个方法把凭据写进去。

        **`testnet=True` 必须真的切到沙盒环境,不是一个摆设参数。** 这是
        本项目"实盘功能开发阶段任何验证只对测试网做"这条硬约束在代码里
        唯一的强制执行点——上层任何调用 `authenticated()` 验证连接的代码,
        传 `testnet=False` 就等于在对主网发起真实请求。

        `passphrase` 是 CCXT 标准的**第三个凭据要素**(字段名 `password`),
        不是为某一家打的补丁:OKX/KuCoin/Coinbase 这一类交易所在 key+secret
        之外还要求它,Gate.io/Binance/Bybit 不要求。为 None 时不写入,
        让不需要它的交易所保持原样。
        """
        self._exchange.apiKey = api_key
        self._exchange.secret = api_secret
        self._pro_exchange.apiKey = api_key
        self._pro_exchange.secret = api_secret
        if passphrase is not None:
            self._exchange.password = passphrase
            self._pro_exchange.password = passphrase
        if testnet:
            self._exchange.set_sandbox_mode(True)
            self._pro_exchange.set_sandbox_mode(True)

    # ------------------------------------------------------------------
    # 元数据
    # ------------------------------------------------------------------

    async def fetch_instruments(self) -> list[Instrument]:
        """拉取全部**线性永续**合约。结果缓存,供取整与换算方法使用。

        **单个市场解析失败不能拖垮整批。** `load_markets()` 一次性返回交易所
        全部市场(Gate.io 实测 889 个线性永续),`_market_to_instrument` 假设
        了一套"正常"字段形状——交易所偶尔会有个别市场的元数据不完整或格式
        异常(下架过渡期、新上线还没补全字段等),之前没有 try/except 包住
        单个市场的转换,一个市场解析炸了,`backfill.py` 一次性拉取的全部
        合约就全军覆没,不是只丢一个合约。这里改成单个市场解析失败只记
        warning 并跳过,不影响其余市场——与 `_check_funding_settlements`/
        `_sweep_funding` 里"单个标的失败不中断整批扫描"是同一个思路。

        **只吞"这个市场的数值/字段格式有问题"这一类错误,不吞
        `KeyError`。** `BinanceAdapter._market_to_instrument`(见
        `app/exchanges/binance.py`)故意对缺失的 `PRICE_FILTER` 之类抛
        `KeyError`——那不是"这一个市场碰巧数据格式怪",而是"我们对交易所
        schema 的假设整体不成立",继续跑下去只会让精度校验静默失效,该
        场景明确要求整批硬失败(`test_missing_filter_raises_rather_than_
        silently_defaulting`)。两种失败的处置刻意不同:数值转换失败→跳过
        这一个,结构性假设不成立→整批炸出来让人立刻知道。
        """
        markets = await with_retry(self._exchange.load_markets, self._retry_policy)

        instruments: list[Instrument] = []
        pairs: list[SymbolPair] = []
        for symbol, market in markets.items():
            if not self._is_linear_perpetual(market):
                continue
            try:
                instrument = self._market_to_instrument(symbol, market)
            except (ValueError, TypeError, ArithmeticError, OverflowError, OSError):
                logger.exception("解析市场 %s/%s 失败,跳过这一个,不影响其余市场", self.name, symbol)
                continue
            instruments.append(instrument)
            pairs.append(SymbolPair(symbol=instrument.symbol, raw_symbol=instrument.raw_symbol))

        self._instruments = {i.symbol: i for i in instruments}
        self._registry = SymbolRegistry(pairs)
        return instruments

    @staticmethod
    def _is_linear_perpetual(market: dict[str, Any]) -> bool:
        return bool(market.get("swap")) and bool(market.get("linear"))

    def _market_to_instrument(self, symbol: str, market: dict[str, Any]) -> Instrument:
        contract_size = to_decimal(market.get("contractSize") or 1)
        precision = market.get("precision") or {}
        limits = market.get("limits") or {}
        amount_limits = limits.get("amount") or {}
        leverage_limits = limits.get("leverage") or {}
        cost_limits = limits.get("cost") or {}

        # precision.amount 与 limits.amount 以**张**计,乘上合约乘数换成标的数量。
        amount_precision = to_decimal(precision.get("amount") or 1)
        min_amount_contracts = to_decimal(amount_limits.get("min") or 1)

        return Instrument(
            id=0,  # 由持久化层分配
            exchange=self.name,
            symbol=symbol,
            raw_symbol=str(market.get("id") or symbol),
            contract_type=ContractType.LINEAR_PERP,
            base=str(market.get("base") or ""),
            quote=str(market.get("quote") or ""),
            settle=str(market.get("settle") or ""),
            tick_size=to_decimal(precision.get("price") or 0),
            qty_step=amount_precision * contract_size,
            min_qty=min_amount_contracts * contract_size,
            # Gate.io 全部线性永续的 limits.cost.min 均为 None——该交易所没有独立的
            # 最小名义价值约束,真正起作用的是 min_qty。此时置 0 表示「无此约束」。
            min_notional=to_decimal(cost_limits.get("min") or 0),
            contract_size=contract_size,
            max_leverage=int(to_decimal(leverage_limits.get("max") or 1)),
            margin_model=MarginModel.TIERED_DEDUCTION,
            margin_tiers=[],  # 按需经 fetch_margin_tiers 填充
            funding_interval_hours=self._funding_interval_hours(market),
            status=(
                InstrumentStatus.TRADING if market.get("active") else InstrumentStatus.DELISTED
            ),
            listed_at=ms_to_datetime(market.get("created") or 0),
            delisted_at=None,
        )

    @staticmethod
    def _funding_interval_hours(market: dict[str, Any]) -> int:
        """资金费结算周期(小时)。

        CCXT 的统一层不提供这个字段,只能从 `info` 里取。Gate.io 用
        `funding_interval`(秒);其他交易所字段名不同,取不到时退回 8 小时
        并**依赖原生适配器覆盖**——绝不能把 8 当作可靠默认值:实测 Gate.io
        889 个线性永续中有 342 个(38%)不是 8 小时。
        """
        info = market.get("info") or {}
        raw_seconds = info.get("funding_interval")
        if raw_seconds is None:
            return 8
        seconds = int(to_decimal(raw_seconds))
        return max(seconds // 3600, 1)

    async def fetch_margin_tiers(self, symbol: str) -> list[MarginTier]:
        """拉取保证金档位,并推导每档速算额。

        CCXT 的统一档位结构不含速算额(deduction),但它可以由「分段函数必须
        连续」这一性质精确推导——见 app/exchanges/margin.py。
        """
        raw_tiers = await with_retry(
            lambda: self._exchange.fetch_market_leverage_tiers(symbol), self._retry_policy
        )
        tiers = [
            MarginTier(
                notional_floor=to_decimal(tier.get("minNotional") or 0),
                notional_cap=to_decimal(tier.get("maxNotional") or 0),
                maintenance_margin_rate=to_decimal(tier.get("maintenanceMarginRate") or 0),
                maintenance_amount=Decimal(0),
                max_leverage=int(to_decimal(tier.get("maxLeverage") or 1)),
            )
            for tier in raw_tiers
        ]
        derived = derive_maintenance_amounts(tiers)
        self._margin_tiers[symbol] = derived
        return derived

    # ------------------------------------------------------------------
    # 历史数据
    # ------------------------------------------------------------------

    async def fetch_klines(
        self,
        symbol: str,
        interval: str,
        since: datetime | None = None,
        limit: int | None = None,
        until: datetime | None = None,
    ) -> list[Kline]:
        rows = await with_retry(
            lambda: self._exchange.fetch_ohlcv(
                symbol, interval, _datetime_to_ms(since), limit, _until_params(until)
            ),
            self._retry_policy,
        )
        contract_size = self._contract_size(symbol)
        return [self._row_to_kline(row, contract_size) for row in rows]

    async def fetch_mark_price_klines(
        self,
        symbol: str,
        interval: str,
        since: datetime | None = None,
        limit: int | None = None,
        until: datetime | None = None,
    ) -> list[Kline]:
        rows = await with_retry(
            lambda: self._exchange.fetch_mark_ohlcv(
                symbol, interval, _datetime_to_ms(since), limit, _until_params(until)
            ),
            self._retry_policy,
        )
        # 标记价 K 线的 volume 恒为 0(无意义),不做换算也不输出。
        return [
            Kline(
                open_time=ms_to_datetime(row[0]),
                open=to_decimal(row[1]),
                high=to_decimal(row[2]),
                low=to_decimal(row[3]),
                close=to_decimal(row[4]),
            )
            for row in rows
        ]

    @staticmethod
    def _row_to_kline(row: list[Any], contract_size: Decimal) -> Kline:
        # OHLCV 的 volume 以**张**计,换算成标的数量。
        volume = None if row[5] is None else to_decimal(row[5]) * contract_size
        close = to_decimal(row[4])
        # **CCXT 统一 OHLCV 数组只有 6 个元素,没有成交额这一项**——无论 Gate.io
        # 还是 Binance,`parse_ohlcv` 对 swap/future 都只从交易所响应里取
        # t/o/h/l/c/v 六个字段拼出标准数组(Gate 原始 K 线响应里干脆没有成交额,
        # 只有现货 K 线才带;Binance futures K 线原始响应其实带了成交额字段,
        # 但 CCXT 的统一数组格式照样把它丢在外面,不透传)。之前留空造成
        # `quote_volume` 在数据库里全为 0(实测:两家交易所、1h 与 1d 全部
        # 100% 是 0,不是某一家的问题)。
        #
        # 用 `volume × close` 近似成交额,而不是留空:精确成交额需要按每笔
        # 成交价格加权求和,K 线粒度下拿不到那份原始数据;用收盘价近似是
        # 行情看盘场景下的标准做法(涨跌不大的一根 bar 内,close 与真实成交
        # 均价的偏差通常在个位数基点),且明显优于恒为 0——0 在任何用到
        # 成交额排序/筛选的地方都是最坏的错误答案,近似值不是。
        quote_volume = None if volume is None else volume * close
        return Kline(
            open_time=ms_to_datetime(row[0]),
            open=to_decimal(row[1]),
            high=to_decimal(row[2]),
            low=to_decimal(row[3]),
            close=close,
            volume=volume,
            quote_volume=quote_volume,
        )

    async def fetch_funding_history(
        self,
        symbol: str,
        since: datetime | None = None,
        limit: int | None = None,
        until: datetime | None = None,
    ) -> list[FundingRate]:
        rows = await with_retry(
            lambda: self._exchange.fetch_funding_rate_history(
                symbol, _datetime_to_ms(since), limit, _until_params(until)
            ),
            self._retry_policy,
        )
        return [
            FundingRate(
                funding_time=ms_to_datetime(row["timestamp"]),
                rate=to_decimal(row["fundingRate"]),
            )
            for row in rows
        ]

    async def fetch_open_interest_history(
        self,
        symbol: str,
        interval: str,
        since: datetime | None = None,
        limit: int | None = None,
        until: datetime | None = None,
    ) -> list[OpenInterestPoint]:
        rows = await with_retry(
            lambda: self._exchange.fetch_open_interest_history(
                symbol, interval, _datetime_to_ms(since), limit, _until_params(until)
            ),
            self._retry_policy,
        )
        contract_size = self._contract_size(symbol)
        return [
            OpenInterestPoint(
                ts=ms_to_datetime(row["timestamp"]),
                # openInterestAmount 以**张**计。
                oi=to_decimal(row["openInterestAmount"]) * contract_size,
                oi_value=(
                    None
                    if row.get("openInterestValue") is None
                    else to_decimal(row["openInterestValue"])
                ),
            )
            for row in rows
        ]

    def retention(self, kind: DataKind, interval: str | None = None) -> RetentionWindow:
        """通用适配器不知道具体交易所的保留期,一律声明无限制。

        **这是乐观假设,原生适配器必须覆盖。** 若某交易所实际有限制而这里
        声明无限制,回填会撞上 API 报错——报错优于静默截断,但仍不如提前知道。
        """
        return NO_LIMIT

    # ------------------------------------------------------------------
    # 实时流
    # ------------------------------------------------------------------

    def _supports(self, capability: str) -> bool:
        """交易所是否支持某个 WS 能力。

        **方法存在 ≠ 支持**:ccxt.pro 在基类上定义了全部 `watch_*`,不支持的
        交易所调用时抛 `NotSupported`。真正的判据是 `has` 字典。实测差异:
        Gate.io 缺 `watchOHLCVForSymbols` 与 `watchMarkPrice`,Binance 都有。
        """
        return bool(getattr(self._pro, "has", {}).get(capability))

    async def _fan_in[T](
        self, factories: list[Callable[[], Awaitable[list[T]]]]
    ) -> AsyncIterator[T]:
        """把 N 条单合约订阅并成一条流。

        用于交易所不支持多合约变体时的降级路径——各合约各开一条订阅,
        结果汇入同一个队列。对调用方而言与多合约订阅无差别。
        """
        queue: asyncio.Queue[T] = asyncio.Queue()

        async def pump(factory: Callable[[], Awaitable[list[T]]]) -> None:
            while True:
                for item in await factory():
                    await queue.put(item)

        tasks = [asyncio.create_task(pump(f)) for f in factories]
        getter: asyncio.Task[T] | None = None
        try:
            while True:
                # **必须把"等队列"和"等订阅任务死掉"放在一起等。**
                # 早先的写法是先查一遍 `t.done()` 再 `await queue.get()`,
                # 那道检查只在取到一个元素之后才会再跑一次——而所有 pump
                # 同时死掉时(它们共用一条 WebSocket,超时会一起炸),队列
                # 再也不会有新元素,`queue.get()` 就永久阻塞在那里:检查到
                # 不了、异常抛不上去、`RealtimeCollector._supervise` 那个
                # "永不放弃"的重连循环压根不知道出了事。
                #
                # 实测形态:采集进程 Up 数十小时、容器健康检查绿(它看的是
                # 另一条还活着的流),而 K 线/成交流已经死了 35 小时,日志里
                # 只留下一句 `Future exception was never retrieved`——那正是
                # pump 的异常没有任何人取走的证据。这个会话里发生了四次。
                getter = asyncio.ensure_future(queue.get())
                finished, _ = await asyncio.wait(
                    [getter, *tasks], return_when=asyncio.FIRST_COMPLETED
                )
                dead = [t for t in tasks if t in finished]
                if dead:
                    # **订阅任务死了就立刻上抛,哪怕这一轮同时也取到了元素。**
                    # 丢掉那一个元素是可以接受的:上层会重连,K 线还有断线
                    # 回补;而晚一步发现"少订阅了一个合约"是不可接受的。
                    getter.cancel()
                    await dead[0]  # 重新抛出它的异常
                    raise RuntimeError(  # pragma: no cover — pump 是死循环,正常不会返回
                        "订阅任务在没有异常的情况下退出了"
                    )
                yield getter.result()
        finally:
            if getter is not None:
                getter.cancel()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def watch_trades(self, symbols: list[str]) -> AsyncIterator[tuple[str, Trade]]:
        """订阅成交流。

        `watch_*` 系列的 CCXT 语义是"每次调用返回自上次调用以来的增量",
        因此必须在循环里反复调用——这是 ccxt.pro 的推送模型,不是轮询。
        数量已换算成标的数量(张 → 币)。
        """
        if not self._supports("watchTradesForSymbols"):
            async for item in self._fan_in(
                [
                    lambda s=symbol: self._pro.watch_trades(s)  # type: ignore[misc]
                    for symbol in symbols
                ]
            ):
                yield self._to_trade(item)
            return

        while True:
            batch = await self._pro.watch_trades_for_symbols(symbols)
            for row in batch:
                symbol = str(row["symbol"])
                contract_size = self._contract_size(symbol)
                yield symbol, Trade(
                    ts=ms_to_datetime(row["timestamp"]),
                    price=to_decimal(row["price"]),
                    # 成交数量与 K 线 volume 同理,以张计。
                    qty=to_decimal(row["amount"]) * contract_size,
                    is_buyer_maker=(row.get("side") == "sell"),
                )

    async def watch_mark_price(
        self, symbols: list[str]
    ) -> AsyncIterator[tuple[str, MarkPrice]]:
        """订阅标记价流。

        标记价是强平判定与未实现盈亏的依据(DESIGN.md §4.2),
        不能用最新成交价替代。
        """
        while True:
            prices = await self._pro.watch_mark_prices(symbols)
            for symbol, row in prices.items():
                mark = row.get("markPrice") or row.get("last")
                if mark is None:
                    continue
                yield str(symbol), MarkPrice(
                    ts=ms_to_datetime(row["timestamp"]),
                    mark_price=to_decimal(mark),
                    index_price=(
                        to_decimal(row["indexPrice"])
                        if row.get("indexPrice") is not None
                        else None
                    ),
                )

    def _to_trade(self, row: dict[str, Any]) -> tuple[str, Trade]:
        symbol = str(row["symbol"])
        return symbol, Trade(
            ts=ms_to_datetime(row["timestamp"]),
            price=to_decimal(row["price"]),
            # 成交数量与 K 线 volume 同理,以张计。
            qty=to_decimal(row["amount"]) * self._contract_size(symbol),
            is_buyer_maker=(row.get("side") == "sell"),
        )

    async def watch_klines(
        self, symbols: list[str], interval: str
    ) -> AsyncIterator[tuple[str, Kline]]:
        """订阅 K 线流,返回 (symbol, kline)。

        与历史接口不同,这里必须带上 symbol:多合约共用一条订阅时,
        调用方需要知道每根 K 线属于谁。

        **Gate.io 不支持多合约 K 线订阅**(`watchOHLCVForSymbols` 抛
        `NotSupported`,实测),此时降级为每合约一条订阅再并流。
        """
        if not self._supports("watchOHLCVForSymbols"):
            async for symbol, rows in self._fan_in(
                [
                    lambda s=symbol: self._watch_one_symbol_ohlcv(s, interval)  # type: ignore[misc]
                    for symbol in symbols
                ]
            ):
                contract_size = self._contract_size(symbol)
                for row in rows:
                    yield symbol, self._row_to_kline(row, contract_size)
            return

        subscriptions = [[symbol, interval] for symbol in symbols]
        while True:
            batch = await self._pro.watch_ohlcv_for_symbols(subscriptions)
            for symbol, by_interval in batch.items():
                contract_size = self._contract_size(str(symbol))
                for rows in by_interval.values():
                    for row in rows:
                        yield str(symbol), self._row_to_kline(row, contract_size)

    async def _watch_one_symbol_ohlcv(
        self, symbol: str, interval: str
    ) -> list[tuple[str, list[list[Any]]]]:
        """单合约 K 线订阅,包装成 `_fan_in` 需要的批量形状。"""
        rows = await self._pro.watch_ohlcv(symbol, interval)
        return [(symbol, rows)]

    # ------------------------------------------------------------------
    # 认证操作 —— 需要凭据构造(实盘 Phase 1,见 base.py::AuthenticatedExchangeAdapter)
    # ------------------------------------------------------------------

    def _balance_params(self) -> dict[str, Any]:
        """通用实现假设默认钱包就是要查的钱包——多数交易所的 ccxt 子类
        (如 `binanceusdm`)本身就已经绑定到合约钱包。需要额外参数才能
        查到合约钱包的交易所(如 Gate.io)在各自的原生适配器里覆盖。"""
        return {}

    async def fetch_balance(self) -> ExchangeBalance:
        raw = await with_retry(
            lambda: self._exchange.fetch_balance(self._balance_params()), self._retry_policy
        )
        entry = raw.get(SETTLE_CURRENCY) or {}
        return ExchangeBalance(
            currency=SETTLE_CURRENCY,
            total=to_decimal(entry.get("total") or 0),
            free=to_decimal(entry.get("free") or 0),
            used=to_decimal(entry.get("used") or 0),
        )

    async def fetch_positions(self) -> list[ExchangePosition]:
        raw = await with_retry(
            lambda: self._exchange.fetch_positions(None, self._balance_params()),
            self._retry_policy,
        )
        return [
            self._to_exchange_position(row)
            for row in raw
            if to_decimal(row.get("contracts") or 0) != 0
        ]

    def _to_exchange_position(self, row: dict[str, Any]) -> ExchangePosition:
        symbol = str(row["symbol"])
        contract_size = self._contract_size(symbol)
        contracts = to_decimal(row.get("contracts") or 0)
        mark_price = row.get("markPrice")
        liquidation_price = row.get("liquidationPrice")
        raw_maintenance = row.get("maintenanceMargin")
        maintenance = to_decimal(raw_maintenance) if raw_maintenance is not None else None
        return ExchangePosition(
            symbol=symbol,
            side=PositionSide.LONG if row.get("side") == "long" else PositionSide.SHORT,
            # `contracts` 以张计,与本文件其余部分同一个换算规则(见模块文档字符串)。
            qty=contracts * contract_size,
            entry_price=to_decimal(row.get("entryPrice") or 0),
            leverage=int(to_decimal(row.get("leverage") or 1)),
            unrealized_pnl=to_decimal(row.get("unrealizedPnl") or 0),
            mark_price=to_decimal(mark_price) if mark_price is not None else None,
            liquidation_price=to_decimal(liquidation_price) if liquidation_price is not None else None,
            maintenance_margin=maintenance,
            margin_ratio=_position_margin_ratio(row, maintenance),
        )

    async def set_position_mode(self, hedge_mode: bool) -> None:
        await with_retry(
            lambda: self._exchange.set_position_mode(hedge_mode), self._retry_policy
        )

    async def set_margin_mode(self, symbol: str, mode: MarginMode) -> None:
        await with_retry(
            lambda: self._exchange.set_margin_mode(mode.value, symbol), self._retry_policy
        )

    async def set_leverage(self, symbol: str, leverage: int) -> None:
        await with_retry(
            lambda: self._exchange.set_leverage(leverage, symbol), self._retry_policy
        )

    def _to_exchange_amount(self, symbol: str, qty: Decimal) -> Decimal:
        """标的数量 → 传给 `create_order` 的 `amount` 参数。默认原样传递
        (标的数量 = 下单量,如 Binance)。Gate.io 覆盖这个钩子换算成张数——
        与 `_balance_params` 同一个"通用实现假设最常见的情形,Gate.io 单独
        覆盖"的模式。"""
        return qty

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
        ccxt_type = _to_ccxt_order_type(order_type)
        amount = self._to_exchange_amount(symbol, qty)
        params: dict[str, Any] = {"clientOrderId": client_order_id}
        if reduce_only:
            params["reduceOnly"] = True

        trigger_param = _TRIGGER_PARAM_BY_TYPE.get(order_type)
        if trigger_param is not None:
            if stop_price is None:
                # 条件单没有触发价是无意义的——在发出任何网络请求之前拒绝,
                # 与 `_to_ccxt_order_type` 拒绝不支持的类型是同一层防线。
                raise UnsupportedOrderTypeError(
                    f"{order_type.value} 是条件单,必须提供 stop_price(触发价)"
                )
            # 触发价同样要按合约的价格精度取整——交易所对触发价的 tick
            # 校验与限价一样严,不取整会被直接拒单。
            params[trigger_param] = float(self.round_price(symbol, stop_price))
        # `timeInForce` 对市价单没有意义(市价单本来就是"立即按当前价成交
        # 剩余部分自动取消",这正是 IOC 的语义)——只在限价单上设置,避免
        # 给市价单传一个 ccxt/交易所可能拒绝或忽略的多余参数。
        if order_type is OrderType.LIMIT:
            if time_in_force is TimeInForce.POST_ONLY:
                # ccxt 统一层对 post-only 用独立的布尔参数,**不能**同时再传
                # `timeInForce`——两者一起给的时候各家交易所的取舍不一致,
                # 有的忽略前者、有的直接拒单。
                #
                # post-only 的语义是"只做挂单":这张单如果会立即成交,交易所
                # 直接拒掉,而不是按吃单成交。挂单调仓的全部意义就在这里
                # ——宁可这一轮不交易,也不要拿着"我在赚返佣"的以为去付吃单费。
                params["postOnly"] = True
            else:
                try:
                    params["timeInForce"] = _CCXT_TIME_IN_FORCE[time_in_force]
                except KeyError:
                    # **现在 `TimeInForce` 的每个取值都有去处了**,这条分支
                    # 对真实枚举值已经走不到——它是给"日后加了新取值却忘了
                    # 映射"留的防线,要的是一个干净的错误而不是裸 `KeyError`
                    # 冒泡成 500。刻意不为它写测试:唯一能触发它的输入是一个
                    # 类型上就不合法的值,那种测试测的是错误消息怎么拼,
                    # 不是这里真正要保证的行为。
                    raise UnsupportedOrderTypeError(
                        f"实盘下单目前不支持 time_in_force={time_in_force.value}"
                    ) from None
        # **不经 with_retry**——见 base.py::AuthenticatedExchangeAdapter.place_order
        # 的文档字符串:下单遇到网络类异常时提交是否成功是未知的,这里只
        # 允许尝试一次,幂等确认交给 `LiveTradingEngine`。
        raw = await self._exchange.create_order(
            symbol, ccxt_type, side.value, float(amount), float(price) if price is not None else None, params
        )
        return self._to_order_ack(symbol, raw)

    async def cancel_order(self, symbol: str, exchange_order_id: str) -> None:
        # 撤单本身是幂等的(撤一个已经不存在/已撤销的订单,交易所直接报错,
        # 不会造成"重复撤单"这类副作用),与下单不同,允许 with_retry。
        await with_retry(
            lambda: self._exchange.cancel_order(exchange_order_id, symbol), self._retry_policy
        )

    async def fetch_order_by_client_id(
        self, symbol: str, client_order_id: str
    ) -> ExchangeOrderAck | None:
        rows = await with_retry(
            lambda: self._exchange.fetch_orders(symbol, None, 50), self._retry_policy
        )
        for row in rows:
            if self._local_client_order_id(row.get("clientOrderId")) == client_order_id:
                return self._to_order_ack(symbol, row)
        return None

    def _to_order_ack(self, symbol: str, raw: dict[str, Any]) -> ExchangeOrderAck:
        contract_size = self._contract_size(symbol)
        average = raw.get("average")
        return ExchangeOrderAck(
            exchange_order_id=str(raw["id"]),
            status=_from_ccxt_order_status(str(raw.get("status") or "open")),
            # `filled` 与 `_to_exchange_position` 里的 `contracts` 同理以张计
            # (本文件模块文档字符串已反复确认这类字段的单位),换算成标的数量。
            filled_qty=to_decimal(raw.get("filled") or 0) * contract_size,
            average_price=to_decimal(average) if average is not None else None,
            client_order_id=self._local_client_order_id(raw.get("clientOrderId")),
        )

    def _local_client_order_id(self, raw_client_order_id: Any) -> str | None:
        """把交易所回报里的 client order id 还原成我们提交时用的那一个。

        **Gate.io 会在我们的 id 前面补 `t-`**(ccxt `gate.createOrder` 对不以
        't' 开头的 id 一律补前缀,回报里的 `text` 也原样带着它)。不还原的话,
        本地存的 `client_order_id` 永远对不上交易所回报的那个——幂等确认路径
        (`fetch_order_by_client_id`)查不到自己刚提交的订单,WS 推送与对账也
        认不出它,`SUBMITTING` 的订单 5 分钟后会被误判成"提交失败"。

        以 `t-` 开头的 id 是调用方自己带来的前缀(ccxt 不会再补),无法与我们
        补的区分——所以 Gate.io 上不要使用以 `t-` 开头的自定义 id。
        """
        if raw_client_order_id is None:
            return None
        client_order_id = str(raw_client_order_id)
        prefix = self._exchange_client_order_id_prefix
        if prefix is not None and client_order_id.startswith(prefix):
            return client_order_id[len(prefix):]
        return client_order_id

    # ------------------------------------------------------------------
    # 实时成交监听 + 对账兜底(实盘 Phase 3)
    # ------------------------------------------------------------------

    async def fetch_open_orders(self) -> list[tuple[str, ExchangeOrderAck]]:
        rows = await with_retry(
            lambda: self._exchange.fetch_open_orders(None, None, None, self._balance_params()),
            self._retry_policy,
        )
        return [(str(row["symbol"]), self._to_order_ack(str(row["symbol"]), row)) for row in rows]

    async def fetch_my_trades(
        self, symbol: str, since: datetime | None = None
    ) -> list[ExchangeFill]:
        rows = await with_retry(
            lambda: self._exchange.fetch_my_trades(
                symbol, _datetime_to_ms(since), None, self._balance_params()
            ),
            self._retry_policy,
        )
        return [self._to_exchange_fill(row) for row in rows]

    def _watch_params(self) -> dict[str, Any]:
        """`watch_orders`/`watch_my_trades` 的额外参数。默认没有;Gate.io 覆盖——
        见 `GateioAdapter._watch_params`。"""
        return {}

    async def _prepare_watch(self) -> None:
        """订阅前的准备工作(每次订阅循环开始时调一次)。默认什么都不做;
        Gate.io 要先查出用户 uid,见 `GateioAdapter._prepare_watch`。"""

    async def watch_orders(self) -> AsyncIterator[ExchangeOrderAck]:
        await self._prepare_watch()
        while True:
            rows = await self._pro.watch_orders(None, None, None, self._watch_params())
            for row in rows:
                yield self._to_order_ack(str(row["symbol"]), row)

    async def watch_my_trades(self) -> AsyncIterator[ExchangeFill]:
        await self._prepare_watch()
        while True:
            rows = await self._pro.watch_my_trades(None, None, None, self._watch_params())
            for row in rows:
                yield self._to_exchange_fill(row)

    def _to_exchange_fill(self, raw: dict[str, Any]) -> ExchangeFill:
        symbol = str(raw["symbol"])
        contract_size = self._contract_size(symbol)
        fee = raw.get("fee") or {}
        order_id = raw.get("order")
        return ExchangeFill(
            exchange_fill_id=str(raw["id"]),
            exchange_order_id=str(order_id) if order_id is not None else None,
            symbol=symbol,
            side=OrderSide(raw["side"]),
            # `amount` 与本文件其余成交/持仓字段同理以张计,换算成标的数量。
            qty=to_decimal(raw.get("amount") or 0) * contract_size,
            price=to_decimal(raw["price"]),
            fee=to_decimal(fee.get("cost") or 0),
            is_maker=raw.get("takerOrMaker") == "maker",
            ts=ms_to_datetime(raw["timestamp"]),
        )

    # ------------------------------------------------------------------
    # 规则
    # ------------------------------------------------------------------

    def instrument(self, symbol: str) -> Instrument:
        if not self._instruments:
            raise InstrumentsNotLoadedError("请先调用 fetch_instruments()")
        try:
            return self._instruments[symbol]
        except KeyError as exc:
            raise SymbolNotFoundError(f"{self.name} 上未找到合约: {symbol}") from exc

    def _contract_size(self, symbol: str) -> Decimal:
        return self.instrument(symbol).contract_size

    def to_raw_symbol(self, symbol: str) -> str:
        if self._registry is None:
            raise InstrumentsNotLoadedError("请先调用 fetch_instruments()")
        return self._registry.to_raw(symbol)

    def to_symbol(self, raw_symbol: str) -> str:
        if self._registry is None:
            raise InstrumentsNotLoadedError("请先调用 fetch_instruments()")
        return self._registry.to_symbol(raw_symbol)

    def round_price(self, symbol: str, price: Decimal) -> Decimal:
        return round_down_to_step(price, self.instrument(symbol).tick_size)

    def round_qty(self, symbol: str, qty: Decimal) -> Decimal:
        return round_down_to_step(qty, self.instrument(symbol).qty_step)

    def to_contracts(self, symbol: str, qty: Decimal) -> Decimal:
        """标的数量 → 张数。"""
        return qty / self._contract_size(symbol)

    def from_contracts(self, symbol: str, contracts: Decimal) -> Decimal:
        """张数 → 标的数量。"""
        return contracts * self._contract_size(symbol)

    def maintenance_margin(self, symbol: str, notional: Decimal) -> Decimal:
        tiers = self._margin_tiers.get(symbol)
        if not tiers:
            raise InstrumentsNotLoadedError(
                f"{symbol} 的保证金档位尚未加载,请先调用 fetch_margin_tiers()"
            )
        return maintenance_margin(tiers, notional)

    def fee_rates(self, symbol: str) -> tuple[Decimal, Decimal]:
        """返回 (maker, taker)。

        取 CCXT 统一层的 `maker`/`taker`——它们反映账户实际适用的费率档位。
        注意 Gate.io 的 `info.maker_fee_rate`/`taker_fee_rate` 是合约的基准费率,
        与统一层的值**并不相同**(实测 BTC/USDT:USDT 分别为 -0.0001/0.00075
        与 0.0002/0.0005),不要混用。
        """
        market = self._exchange.market(symbol)
        return to_decimal(market.get("maker") or 0), to_decimal(market.get("taker") or 0)

    @property
    def _pro(self) -> Any:
        return self._pro_exchange

    async def close(self) -> None:
        await self._exchange.close()
        if self._pro_exchange is not self._exchange:
            await self._pro_exchange.close()
