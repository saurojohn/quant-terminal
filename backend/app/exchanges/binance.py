"""Binance USDT 本位永续原生适配器。**次交易所**。

在本项目中的定位(见 DESIGN.md AD-2):一半价值在扩展覆盖,另一半在于
**作为 Gate.io 数据的交叉验证基准**——Task 7 的数据质量校验会拿同一标的
在两家的价格互相印证。

与 Gate.io 的形态差异恰好构成一组对照,验证了 `ExchangeAdapter` 协议
"对外统一以标的数量表达"的抽象确实吸收得住:

| | Gate.io | Binance USDM |
|---|---|---|
| 下单数量单位 | **张**(`quanto_multiplier` 换算) | **标的本身**(无合约乘数) |
| 最小名义价值 | 无此约束 | `MIN_NOTIONAL` = 50 USDT |
| 保证金速算额字段 | `deduction` | `cum` |
| 档位数据获取 | 公开端点 | **需签名鉴权** |

**关于 CCXT**:与 Gate.io 不同,CCXT 对 Binance 的归一化是准确的(已实测:
`contractSize`/`precision.amount`/`limits.cost.min` 全部与官方 `exchangeInfo`
一致)。Task 5 遇到的失真是 Gate.io 小数张迁移的特例,不是 CCXT 的普遍问题。
本适配器仍然从原始 payload 解析,理由是保持与 Gate.io 适配器一致的取数纪律,
而非因为 CCXT 在这里不可信。

**⚠️ 合约集合中混有非加密标的。** `fetch_instruments()` 返回全部线性永续,
其中 `info.contractType` 为 `TRADIFI_PERPETUAL` 的是**股票/指数永续**
(实测 850 个线性永续中有 153 个,例如 ASML 这类个股;Gate.io 上同样存在)。

本适配器**不做静默过滤**——标的池是用户自定义白名单(DESIGN.md §1),
由用户决定纳入什么比适配器替他做主更合适。但要清楚:这些标的的资金费
动态与交易时段效应和加密标的不同,若混入因子分析的横截面,结论会被污染。
`info.contractType` 是区分它们的字段。

**⚠️ 保证金档位需要 API 凭据。** 官方 `/fapi/v1/leverageBracket` 是签名端点
(已核对官方文档)。本项目当前没有配置 Binance 凭据,因此:

  - `fetch_margin_tiers()` 会走 CCXT 的鉴权调用,**无凭据时抛出可操作的错误**,
    而不是静默返回空档位——空档位会让强平判定完全失效。
  - 这**不阻塞项目**:Binance 在本项目的职责是价格数据的交叉验证(公开数据),
    真正用于回测的是 Gate.io 合约。
  - 解析逻辑针对官方响应形状编写,并用公开渠道的等价数据验证了数学
    (见 tests/test_binance_adapter.py 的字段对应说明)。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.domain.enums import ContractType, InstrumentStatus, MarginModel
from app.domain.instruments import Instrument, MarginTier
from app.exchanges.ccxt_adapter import CcxtAdapter, to_decimal
from app.exchanges.retention import NO_LIMIT, DataKind, RetentionWindow
from app.exchanges.retry import RetryPolicy, with_retry

OPEN_INTEREST_RETENTION_DAYS = 30
"""持仓量的可回溯天数(实测)。超出会报 `parameter 'startTime' is invalid`。
比 Gate.io 的 180 天更短——没有哪家交易所在所有数据维度上都更好。"""

EXCHANGE_NAME = "binance"
"""本系统内部的稳定交易所标识。与 CCXT 的 id(`binanceusdm`)刻意解耦——
见 gateio.py 中同名常量的说明。"""

DEFAULT_FUNDING_INTERVAL_HOURS = 8
"""`fundingInfo` 未覆盖某合约时的兜底值。

实测该端点覆盖了全部线性永续,所以这个兜底目前不会被触发;保留它是为了
新合约上市、端点尚未同步的窗口期。2026-08-16 实测 862 个合约的分布是
417 个 8h、444 个 4h、1 个 1h——**Binance 同样不能假设 8 小时**。

(这个数字会随合约上下架变化:上一次记录是 530 个合约、111 个 8h。趋势比
具体数值重要——非 8 小时的那一半从来没有小到可以忽略。)
"""


class MissingCredentialsError(RuntimeError):
    """所需数据只能从签名端点获取,但未配置 API 凭据。"""


class BinanceAdapter(CcxtAdapter):
    """Binance USDT 本位永续适配器。"""

    def __init__(self, *, retry_policy: RetryPolicy | None = None, exchange: Any = None) -> None:
        super().__init__("binanceusdm", retry_policy=retry_policy, exchange=exchange)
        # 对外用稳定短名,不暴露 CCXT 的内部 id。
        self.name = EXCHANGE_NAME
        self._funding_interval_hours_by_symbol: dict[str, int] = {}

    @classmethod
    def authenticated(
        cls,
        *,
        api_key: str,
        api_secret: str,
        testnet: bool = False,
        passphrase: str | None = None,
        retry_policy: RetryPolicy | None = None,
    ) -> "BinanceAdapter":
        """用真实凭据构造(实盘 Phase 1)。见 `CcxtAdapter._apply_credentials`
        为什么这个 classmethod 要在具体子类上各自定义一份薄封装。

        `testnet=True` 对应"经典独立测试网账户"(`testnet.binancefuture.com`)
        ——`binanceusdm` 的 `set_sandbox_mode(True)` 走的正是这条路径,不是
        主网账户上的"demo trading"模式(两者是完全不同的账户体系,后者不
        在本项目范围内)。"""
        adapter = cls(retry_policy=retry_policy)
        adapter._apply_credentials(
            api_key=api_key, api_secret=api_secret, testnet=testnet, passphrase=passphrase
        )
        return adapter

    # ------------------------------------------------------------------
    # 合约规格
    # ------------------------------------------------------------------

    async def fetch_instruments(self) -> list[Instrument]:
        """先取资金费周期,再解析合约。

        `fundingIntervalHours` 不在 `exchangeInfo` 里,必须单独调
        `/fapi/v1/fundingInfo`;所以这一步要在 `_market_to_instrument`
        被调用之前完成。
        """
        await self._load_funding_intervals()
        return await super().fetch_instruments()

    async def _load_funding_intervals(self) -> None:
        rows = await with_retry(
            self._exchange.fapiPublicGetFundingInfo, self._retry_policy
        )
        self._funding_interval_hours_by_symbol = {
            str(row["symbol"]): int(to_decimal(row["fundingIntervalHours"]))
            for row in rows
            if row.get("fundingIntervalHours") is not None
        }

    @staticmethod
    def _filter(info: dict[str, Any], filter_type: str) -> dict[str, Any]:
        for entry in info.get("filters") or []:
            if entry.get("filterType") == filter_type:
                result: dict[str, Any] = entry
                return result
        raise KeyError(f"{info.get('symbol')} 缺少 {filter_type} filter")

    def _market_to_instrument(self, symbol: str, market: dict[str, Any]) -> Instrument:
        info = market.get("info") or {}
        price_filter = self._filter(info, "PRICE_FILTER")
        lot_size = self._filter(info, "LOT_SIZE")
        min_notional = self._filter(info, "MIN_NOTIONAL")

        return Instrument(
            id=0,  # 由持久化层分配
            exchange=self.name,
            symbol=symbol,
            raw_symbol=str(info["symbol"]),
            contract_type=ContractType.LINEAR_PERP,
            base=str(info["baseAsset"]),
            quote=str(info["quoteAsset"]),
            settle=str(info["marginAsset"]),
            tick_size=to_decimal(price_filter["tickSize"]),
            # Binance USDM 的下单数量直接以标的计,没有合约乘数这一层——
            # 因此 stepSize/minQty 无需换算,contract_size 恒为 1。
            qty_step=to_decimal(lot_size["stepSize"]),
            min_qty=to_decimal(lot_size["minQty"]),
            min_notional=to_decimal(min_notional["notional"]),
            contract_size=Decimal(1),
            max_leverage=self._max_leverage(info),
            margin_model=MarginModel.TIERED_DEDUCTION,
            margin_tiers=[],  # 需签名端点,见 fetch_margin_tiers
            funding_interval_hours=self._funding_interval_hours_by_symbol.get(
                str(info["symbol"]), DEFAULT_FUNDING_INTERVAL_HOURS
            ),
            status=self._instrument_status(info),
            listed_at=datetime.fromtimestamp(int(info["onboardDate"]) / 1000, tz=UTC),
            delisted_at=None,
        )

    @staticmethod
    def _instrument_status(info: dict[str, Any]) -> InstrumentStatus:
        """把 Binance 的合约状态映射到本系统的两态。

        实测状态分布:`TRADING` 724、`SETTLING` 123、`PENDING_TRADING` 3。

        **`PENDING_TRADING` 必须映射为 TRADING,不是 DELISTED** ——尚未开始
        交易的新合约不等于已下架。它的可用性由 `listed_at`(未来时间)天然
        把关,这正是 point-in-time 标的池(AD-8)的工作方式;若错标成
        DELISTED,新上市合约会被永久排除在标的池之外。

        `SETTLING` 是正在结算退场,归为 DELISTED。
        """
        return (
            InstrumentStatus.DELISTED
            if info.get("status") == "SETTLING"
            else InstrumentStatus.TRADING
        )

    @staticmethod
    def _max_leverage(info: dict[str, Any]) -> int:
        """由 `requiredMarginPercent` 反推最大杠杆。

        `exchangeInfo` 不直接给最大杠杆,真正权威的来源是分档表里的
        `initialLeverage`(签名端点)。`requiredMarginPercent` 是起始
        保证金率的百分比表示,其倒数即为最大杠杆——对无凭据场景这是
        唯一可得的估计值,拿到分档表后应以分档表为准。
        """
        percent = to_decimal(info.get("requiredMarginPercent") or 0)
        if percent <= 0:
            return 1
        return int(Decimal(100) / percent)

    # ------------------------------------------------------------------
    # 数据保留期 —— 实测边界
    # ------------------------------------------------------------------

    def retention(self, kind: DataKind, interval: str | None = None) -> RetentionWindow:
        """Binance 的保留期,实测确认(Task 6)。

        与 Gate.io 恰成对照:K 线与资金费率能回到 2019 年,但**持仓量只有
        约 30 天**——比 Gate.io 的 180 天还短。没有哪家在所有维度上都更好,
        这也是保留期必须按"交易所 × 数据类型"分别声明的原因。
        """
        if kind is DataKind.OPEN_INTEREST:
            return RetentionWindow(
                limit=timedelta(days=OPEN_INTEREST_RETENTION_DAYS),
                reason=(
                    f"Binance 持仓量约 {OPEN_INTEREST_RETENTION_DAYS} 天"
                    "(startTime is invalid)"
                ),
            )
        return NO_LIMIT

    # ------------------------------------------------------------------
    # 保证金档位 —— 需签名鉴权
    # ------------------------------------------------------------------

    async def fetch_margin_tiers(self, symbol: str) -> list[MarginTier]:
        """从官方 `/fapi/v1/leverageBracket` 读取分档。

        字段映射(已对照官方文档核实):

            notionalFloor    → notional_floor
            notionalCap      → notional_cap
            maintMarginRatio → maintenance_margin_rate
            cum              → maintenance_amount(速算额)
            initialLeverage  → max_leverage

        `cum` 与 Gate.io 的 `deduction` 是同一个东西:让维持保证金分段函数
        在档位边界处连续的修正项。两家用的是同一个公式,内核因此不需要
        感知模型差异(见 DESIGN.md AD-2)。

        Raises:
            MissingCredentialsError: 未配置 API 凭据。这里**不返回空档位**——
                空档位会让强平判定静默失效,是比报错危险得多的失败模式。
        """
        if not getattr(self._exchange, "apiKey", None):
            raise MissingCredentialsError(
                "Binance 保证金档位来自签名端点 /fapi/v1/leverageBracket,需要 API 凭据。"
                "本项目里 Binance 目前只承担价格数据交叉验证,采集侧不配凭据;"
                "要让 Binance 合约能参与带强平判定的回测,请为采集配置一把"
                "**只读权限**的 API key(和实盘下单用的那把分开)。"
            )

        raw_symbol = self.to_raw_symbol(symbol)
        rows = await with_retry(
            lambda: self._exchange.fapiPrivateGetLeverageBracket({"symbol": raw_symbol}),
            self._retry_policy,
        )
        return self._parse_brackets(rows, symbol)

    def _parse_brackets(self, rows: Any, symbol: str) -> list[MarginTier]:
        """把官方响应解析成 MarginTier。

        响应形如 `[{symbol, notionalCoef, brackets: [...]}]`;按 symbol 过滤后
        取其 brackets。
        """
        raw_symbol = self.to_raw_symbol(symbol)
        entry = next(
            (row for row in rows if str(row.get("symbol")) == raw_symbol),
            None,
        )
        if entry is None:
            raise KeyError(f"响应中未找到 {raw_symbol} 的分档数据")

        tiers = [
            MarginTier(
                notional_floor=to_decimal(bracket["notionalFloor"]),
                notional_cap=to_decimal(bracket["notionalCap"]),
                maintenance_margin_rate=to_decimal(bracket["maintMarginRatio"]),
                maintenance_amount=to_decimal(bracket["cum"]),
                max_leverage=int(to_decimal(bracket["initialLeverage"])),
            )
            for bracket in sorted(entry["brackets"], key=lambda b: int(b["bracket"]))
        ]
        self._margin_tiers[symbol] = tiers
        return tiers
