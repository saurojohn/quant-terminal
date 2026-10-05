"""OKX USDT 本位永续适配器(功能 #8)。

**形态上属于"张数派",与 Gate.io 同侧、与 Binance/Bybit 相反。** 这不是
细节而是这个适配器存在的主要理由:OKX 的 `create_order(sz=...)` 要的是
**张数**,`ctVal` 是每张对应的标的数量(实测:BTC 每张 0.01 个币、
ETH 每张 0.1 个、DOGE 每张 1000 个)。把标的数量原样当张数传出去,
DOGE 上就是 1000 倍的仓位。`_to_exchange_amount` 覆盖成 `to_contracts()`
就是为了这件事。

实测确认的几处与通用实现不符、必须覆盖的地方:

| | 通用 `CcxtAdapter` 的做法 | OKX 的实际情况 |
|---|---|---|
| `listed_at` | `market["created"]` | ccxt 填的是 `contTdSwTime`(集合竞价转连续交易的时刻),**不是** `listTime`。BTC 两者差了一年多(2019-11 vs 2021-01) |
| 资金费周期 | `info.funding_interval` | 合约元数据里根本没有,只能从资金费端点的 `fundingTime`/`nextFundingTime` 之差推出来 |
| 维持保证金速算额 | 由"分段函数连续"推导 | **OKX 没有速算额,推导会算出错的数**——见 `fetch_margin_tiers` |
| 下单数量 | 标的数量 | **张数** |

**⚠️ 资金费周期同样不能假设 8 小时。** 实测 567 个合约里 313 个 8 小时、
254 个 4 小时——与 Gate.io(38% 非 8h)、Binance(79% 非 8h)是同一个
结论的第三次印证。
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.domain.enums import InstrumentStatus, MarginModel
from app.domain.instruments import Instrument, MarginTier
from app.exchanges.ccxt_adapter import CcxtAdapter, to_decimal
from app.exchanges.retention import NO_LIMIT, DataKind, RetentionWindow
from app.exchanges.retry import RetryPolicy, with_retry

EXCHANGE_NAME = "okx"
"""本系统内部的稳定交易所标识。这里恰好与 CCXT 的 id 相同,但仍然单独
声明——见 `gateio.py` 同名常量:CCXT 的内部命名不该泄漏进数据库。"""

DEFAULT_FUNDING_INTERVAL_HOURS = 8
"""资金费端点没覆盖到某合约时的兜底值。

实测 567 个合约全部有覆盖,所以这个兜底目前不会被触发;保留它是为了新
合约上市、端点尚未同步的窗口期。**它不是"OKX 是 8 小时"的意思**——真实
分布是 313 个 8h、254 个 4h。
"""

FUNDING_RETENTION_DAYS = 90
"""资金费率的可回溯天数(2026-08-16 实测)。

实测边界约 95 天,取 90 留一点余量——这个数字不该卡在观测值上,交易所
随时可能把窗口收紧几天,而钳制发生时是**静默的**,没有报错可以提醒我们。"""

OPEN_INTEREST_RETENTION_DAYS = 30
"""持仓量的可回溯天数(实测)。45 天会被静默钳到 30 天,60 天硬报
`Illegal time range`(code 50030)。与 Binance 的 30 天巧合地一致。"""

_TRADABLE_STATES = frozenset({"live", "preopen"})
"""映射到 `TRADING` 的 OKX 合约状态。

`preopen`(尚未开始交易的新合约)**必须算 TRADING,不是 DELISTED**——与
`BinanceAdapter._instrument_status` 里 `PENDING_TRADING` 同一个理由:它的
可用性由 `listed_at`(未来时间)天然把关,错标成 DELISTED 会让新上市合约
被永久排除在标的池之外。其余状态(`suspend`/`test`)归 DELISTED:前者
是已停止交易,后者是测试合约,都不该进标的池。

注:OKX 会把真正下架的合约直接从列表里移除,所以 DELISTED 这条分支在
实测数据里没有样本(431 个合约全是 `live`)。
"""


class OkxAdapter(CcxtAdapter):
    """OKX USDT 本位永续适配器。"""

    def __init__(self, *, retry_policy: RetryPolicy | None = None, exchange: Any = None) -> None:
        super().__init__("okx", retry_policy=retry_policy, exchange=exchange)
        self.name = EXCHANGE_NAME
        self._funding_interval_hours_by_id: dict[str, int] = {}

    @classmethod
    def authenticated(
        cls,
        *,
        api_key: str,
        api_secret: str,
        testnet: bool = False,
        passphrase: str | None = None,
        retry_policy: RetryPolicy | None = None,
    ) -> "OkxAdapter":
        """用真实凭据构造。

        **OKX 是四家里唯一需要第三个凭据要素的**:创建 API Key 时自己设的
        那串 passphrase。它由 `exchange_credentials.api_passphrase_encrypted`
        存储(可空——另外三家不需要),经 `build_authenticated_adapter` 传进来。

        没传 passphrase 时不在这里报错:OKX 会在第一次签名请求时返回明确的
        鉴权失败,那比在构造阶段抛一个自造的异常更接近真相——凭据对不对
        终究只有交易所说了算。
        """
        adapter = cls(retry_policy=retry_policy)
        adapter._apply_credentials(
            api_key=api_key, api_secret=api_secret, testnet=testnet, passphrase=passphrase
        )
        return adapter

    # ------------------------------------------------------------------
    # 合约规格
    # ------------------------------------------------------------------

    async def fetch_instruments(self) -> list[Instrument]:
        """先取资金费周期,再解析合约——与 `BinanceAdapter.fetch_instruments`
        同一个形状,同一个理由:周期不在合约元数据里,而
        `_market_to_instrument` 需要它。

        **一次批量请求覆盖全部合约**,不是每个合约问一次:`fetch_funding_rates()`
        无参调用返回全市场(实测 567 条),逐合约调用会是几百次网络往返。
        """
        await self._load_funding_intervals()
        return await super().fetch_instruments()

    async def _load_funding_intervals(self) -> None:
        rates = await with_retry(self._exchange.fetch_funding_rates, self._retry_policy)
        intervals: dict[str, int] = {}
        for entry in rates.values():
            info = entry.get("info") or {}
            current, following = info.get("fundingTime"), info.get("nextFundingTime")
            if not current or not following:
                continue
            hours = (int(following) - int(current)) // 3_600_000
            if hours > 0:
                intervals[str(info.get("instId"))] = hours
        self._funding_interval_hours_by_id = intervals

    def _market_to_instrument(self, symbol: str, market: dict[str, Any]) -> Instrument:
        instrument = super()._market_to_instrument(symbol, market)
        info = market.get("info") or {}
        return replace(
            instrument,
            # ccxt 的 `created` 取自 `contTdSwTime`(集合竞价转连续交易),
            # 不是上市时刻。BTC 上两者差一年多(2019-11 vs 2021-01),用错的话
            # point-in-time 标的池会在那一年多里凭空少掉这个合约——正是 AD-8
            # 要防的那类"看起来没问题"的错误。
            listed_at=self._listed_at(info),
            status=(
                InstrumentStatus.TRADING
                if str(info.get("state")) in _TRADABLE_STATES
                else InstrumentStatus.DELISTED
            ),
            # OKX 的维持保证金是"按仓位所处档位的费率乘全额名义价值"的阶梯
            # 函数,没有速算额——归到 RISK_LIMIT 更贴切。
            margin_model=MarginModel.RISK_LIMIT,
            funding_interval_hours=self._funding_interval_hours_by_id.get(
                str(info.get("instId")), DEFAULT_FUNDING_INTERVAL_HOURS
            ),
        )

    @staticmethod
    def _listed_at(info: dict[str, Any]) -> datetime:
        raw = info.get("listTime")
        if not raw:
            return datetime.fromtimestamp(0, tz=UTC)
        return datetime.fromtimestamp(int(raw) / 1000, tz=UTC)

    # ------------------------------------------------------------------
    # 保证金档位
    # ------------------------------------------------------------------

    async def fetch_margin_tiers(self, symbol: str) -> list[MarginTier]:
        """拉取档位,**速算额一律为 0**。

        这是本适配器与通用实现分歧最大、也最容易出错的一处。通用实现会调
        `derive_maintenance_amounts()`,由"分段函数必须在档位边界连续"反推
        速算额——那个推导对 Gate.io/Binance 成立(两家都自报该字段,推导值
        与自报值逐档一致),**但对 OKX 不成立**:OKX 的响应里根本没有对应
        字段,因为它的维持保证金就是

            MM = |名义价值| × mmr(所处档位)

        一个在边界处会跳变的阶梯函数,不连续本身就是它的定义。硬套连续性
        去推一个速算额,等于凭空减掉一笔并不存在的维持保证金,**会让回测里
        的强平比现实来得更晚**——比高估更危险的方向。

        速算额为 0 时内核的通用公式 `N × rate(N) − deduction(N)` 正好退化成
        OKX 的形式,所以内核不需要知道这个差异(AD-2)。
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
        self._margin_tiers[symbol] = tiers
        return tiers

    # ------------------------------------------------------------------
    # 数据保留期 —— 实测边界
    # ------------------------------------------------------------------

    def retention(self, kind: DataKind, interval: str | None = None) -> RetentionWindow:
        """OKX 的保留期,2026-08-16 实测确认。

        **两条都属于"不报错、只是少给"的类型**,这正是必须显式声明的理由:
        不声明的话通用实现返回 `NO_LIMIT`,回填会照单全收地请求一年,拿回
        三个月,然后报告"完成"——用户不会知道自己的回测少了四分之三的资金费。

        - 资金费率:请求 200 天/400 天都只返回从 ~95 天前开始的同一段,
          静默钳制,无任何错误。取 90 天作为安全边界。
        - 持仓量:≤30 天正常;45 天静默钳到 30 天;≥60 天硬报
          `Illegal time range`(code 50030)。

        K 线未观察到限制(回溯 1500 天正常),走通用实现的 `NO_LIMIT`。
        """
        if kind is DataKind.FUNDING_RATE:
            return RetentionWindow(
                limit=timedelta(days=FUNDING_RETENTION_DAYS),
                reason=(
                    f"OKX 资金费率约 {FUNDING_RETENTION_DAYS} 天"
                    "(超出部分被静默钳制,不报错)"
                ),
            )
        if kind is DataKind.OPEN_INTEREST:
            return RetentionWindow(
                limit=timedelta(days=OPEN_INTEREST_RETENTION_DAYS),
                reason=(
                    f"OKX 持仓量约 {OPEN_INTEREST_RETENTION_DAYS} 天"
                    "(再远报 Illegal time range)"
                ),
            )
        return NO_LIMIT

    # ------------------------------------------------------------------
    # 下单
    # ------------------------------------------------------------------

    def _to_exchange_amount(self, symbol: str, qty: Decimal) -> Decimal:
        """标的数量 → **张数**。

        与 Gate.io 同侧、与 Binance/Bybit 相反。漏掉这个覆盖不会报错,只会
        让仓位大小差一个 `ctVal` 倍——DOGE 上是 1000 倍。
        """
        return self.to_contracts(symbol, qty)
