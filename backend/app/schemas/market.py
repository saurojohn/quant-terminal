"""行情 API 的响应模型(Task 9)。

**Decimal 序列化为字符串,不是 float。** `Decimal` 经 JSON 序列化会先转成
float 再转字符串(`Decimal('0.1') → 0.1 → "0.1"`看似无害,但对价格量级差异
巨大的合约,浮点中间态会引入原本不存在的误差)。Pydantic 默认把 `Decimal`
序列化成字符串,这里保持默认行为,前端按字符串解析为定点数或直接展示。
"""

from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.enums import ContractType, InstrumentStatus, MarginModel


class InstrumentRef(BaseModel):
    exchange: str
    symbol: str


class InstrumentBatchRequest(BaseModel):
    """行情列表页批量轮询资金费率/持仓量用——避免每个合约单独发一次请求
    (代码审查发现,`MarketList.tsx` 之前就是这么做的,Gate.io 一家 889 个
    合约意味着每 30 秒上千次请求)。`max_length` 与 `app/schemas/universe.py`
    等处同一个考量:已鉴权/公开只读端点仍是真实资源耗尽面。
    """

    instruments: list[InstrumentRef] = Field(min_length=1, max_length=2000)


class InstrumentOut(BaseModel):
    exchange: str
    symbol: str
    contract_type: ContractType
    base: str
    quote: str
    settle: str
    tick_size: Decimal
    qty_step: Decimal
    min_qty: Decimal
    min_notional: Decimal
    contract_size: Decimal
    max_leverage: int
    margin_model: MarginModel
    funding_interval_hours: int
    status: InstrumentStatus
    listed_at: datetime
    delisted_at: datetime | None


class KlineOut(BaseModel):
    # `/klines` 那条 GET 直接 `return klines`(domain dataclass),由 FastAPI
    # 的 response_model 转换;批量端点要在 Python 里自己构造嵌套模型,
    # 那条路径不走 response_model 的宽松转换,所以这里显式开 from_attributes。
    model_config = ConfigDict(from_attributes=True)

    open_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    quote_volume: Decimal
    trades: int


MAX_BATCH_KLINE_ROWS = 50_000
"""`/klines/batch` 单次请求允许返回的总行数(合约数 × limit)。"""


class KlineBatchRequest(InstrumentBatchRequest):
    """行情列表页要给当前展示的**全部**合约各取最近若干根 K 线算 24h 涨跌。

    与 `/funding-status/batch` 同一个理由,也是同一个教训:那次已经把资金费
    改成批量了,`daily-stats` 这一路却留在了逐个请求的老路上。
    """

    interval: str
    limit: int = Field(ge=1, le=1000)

    @model_validator(mode="after")
    def _bounded_total_rows(self) -> "KlineBatchRequest":
        """**合约数与 limit 各自的上限挡不住它们的乘积。**

        `instruments` 继承自 `InstrumentBatchRequest` 的 `max_length=2000`,
        那个数字是按"每个合约回一行"(资金费/持仓量)定的;这里每个合约回
        `limit` 行,两者相乘就是 200 万行——一个未鉴权的 POST 就能让后端
        物化两百万个 `Kline`、序列化成几百 MB 的 JSON,再由 `GZipMiddleware`
        在事件循环上整段压缩,期间整个 API 进程不响应任何请求。

        实测 21 个合约 × 1000 根已经是 3.75 MB / 1.18s,而上限允许的是它的
        九十多倍。单合约的 `GET /klines` 有 `MAX_KLINE_LIMIT=5000` 的硬顶,
        批量端点在加上来的时候漏了对应的那一条。

        上限取 50000 = 2000 × 25:2000 是合约数上限,25 是行情页算 24h 涨跌
        真正要的根数(`KLINE_LOOKBACK`),也就是说**真实用法一格都不受影响**。
        """
        total = len(self.instruments) * self.limit
        if total > MAX_BATCH_KLINE_ROWS:
            raise ValueError(
                f"{len(self.instruments)} 个合约 × {self.limit} 根 = {total} 行,"
                f"超过单次批量上限 {MAX_BATCH_KLINE_ROWS} 行。请减少合约数或 limit"
            )
        return self


class SymbolKlinesOut(BaseModel):
    exchange: str
    symbol: str
    klines: list[KlineOut]


class FundingRateOut(BaseModel):
    funding_time: datetime
    rate: Decimal
    mark_price: Decimal


class FundingStatusOut(BaseModel):
    """列表页需要的"当前费率 + 下次结算"复合视图(DESIGN.md §8:期货终端的
    核心信息,现货看盘没有这一项)。"""

    exchange: str
    symbol: str
    current_rate: Decimal | None
    """最近一次已结算的费率。尚无历史时为 None。"""

    last_funding_time: datetime | None
    next_funding_time: datetime
    """按合约自己的 `funding_interval_hours` 推算,不是固定 8 小时(Task 14 实测)。"""


class OpenInterestOut(BaseModel):
    ts: datetime
    oi: Decimal
    oi_value: Decimal | None


class OpenInterestStatusOut(BaseModel):
    """批量持仓量端点用——单点查询(`/open-interest`)按 `(exchange, symbol)`
    定位,响应里不必带 exchange/symbol;批量端点一次返回多个合约,响应里
    必须带上才能对应回请求里的哪一项。**没有采集到 OI 数据的合约直接从
    列表里缺席**,不是返回一条全 null 的记录——语义与单点端点"可能是
    None"一致,只是批量场景下用"这一项不存在"表达同一件事。
    """

    exchange: str
    symbol: str
    ts: datetime
    oi: Decimal
    oi_value: Decimal | None



class ErrorOut(BaseModel):
    detail: str
