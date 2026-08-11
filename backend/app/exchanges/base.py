"""ExchangeAdapter 协议。对应 DESIGN.md §5.1。

这是系统与交易所之间的**唯一**边界。撮合内核、回测引擎、因子引擎都不直接
接触 ccxt 或任何交易所 SDK——它们只认这个协议(AD-2)。

**内核中零交易所常量硬编码**是一条硬性约束:维持保证金公式、合约乘数、
资金费周期都必须经本协议获取。新增一家交易所 = 新增一个实现类,系统其余
部分零改动。
"""

from collections.abc import AsyncIterator
from datetime import datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable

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

    async def fetch_klines(
        self, symbol: str, interval: str, since: datetime | None = None, limit: int | None = None
    ) -> list[Kline]:
        ...

    async def fetch_funding_history(
        self, symbol: str, since: datetime | None = None, limit: int | None = None
    ) -> list[FundingRate]:
        ...

    async def fetch_mark_price_klines(
        self, symbol: str, interval: str, since: datetime | None = None, limit: int | None = None
    ) -> list[Kline]:
        ...

    async def fetch_open_interest_history(
        self, symbol: str, interval: str, since: datetime | None = None, limit: int | None = None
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
