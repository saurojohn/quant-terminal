"""行情数据值对象。对应 DESIGN.md §4.2。

全部 frozen——这些是从交易所拉取的某一时刻的事实快照,不应被修改。
价格与数量用 Decimal(AD-7);时间戳一律 timezone-aware UTC。
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal


@dataclass(frozen=True)
class Kline:
    """一根 K 线。也用于标记价 K 线(此时 volume 相关字段为 None)。"""

    open_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal | None = None
    quote_volume: Decimal | None = None
    trades: int | None = None


@dataclass(frozen=True)
class FundingRate:
    """一次资金费结算的费率。

    注意结算周期按合约而定(Gate.io 上 8h/4h/1h 都有,且非 8h 占约四成),
    不可假设固定 8 小时——见 DESIGN.md AD-2。
    """

    funding_time: datetime
    rate: Decimal
    mark_price: Decimal | None = None


@dataclass(frozen=True)
class MarkPrice:
    """某一时刻的标记价快照。未实现盈亏与强平判定用它,不是最新成交价。"""

    ts: datetime
    mark_price: Decimal
    index_price: Decimal | None = None


@dataclass(frozen=True)
class OpenInterestPoint:
    ts: datetime
    oi: Decimal
    """持仓量,以标的数量计。"""

    oi_value: Decimal | None = None
    """持仓量的名义价值(计价货币)。"""


@dataclass(frozen=True)
class Trade:
    """一笔公开成交。"""

    ts: datetime
    price: Decimal
    qty: Decimal
    """以标的数量计,张数换算已由适配器完成。"""

    is_buyer_maker: bool | None = None
