"""Bybit USDT 本位永续适配器(功能 #8)。

**形态上属于"标的数量派",与 Binance 同侧、与 Gate.io/OKX 相反。** 实测
718 个线性永续的 `contractSize` 全部为 1,`create_order(qty=...)` 直接以
标的计——所以这里**不覆盖** `_to_exchange_amount`,通用实现的原样传递就是
对的。四家交易所两两分派,正好把 `ExchangeAdapter` "对外统一以标的数量
表达"这层抽象的两边都压上了实现。

实测确认的、必须覆盖通用实现的地方:

| | 通用 `CcxtAdapter` 的做法 | Bybit 的实际情况 |
|---|---|---|
| 资金费周期 | `info.funding_interval`(秒) | `info.fundingInterval`,单位是**分钟**——照秒解释会把 8 小时算成 8 分钟 |
| 最小名义价值 | `limits.cost.min` | ccxt 没填(为 `None`),真值在 `lotSizeFilter.minNotionalValue` |
| 维持保证金速算额 | 由"分段函数连续"推导 | 交易所自报 `mmDeduction`,**直接用自报值**,不去推 |

**⚠️ 资金费周期同样不能假设 8 小时。** 实测分布是 371 个 4h、346 个 8h、
1 个 1h——四家交易所全部证伪了"8 小时"这个假设。
"""

from dataclasses import replace
from typing import Any

from app.domain.enums import InstrumentStatus
from app.domain.instruments import Instrument, MarginTier
from app.exchanges.ccxt_adapter import CcxtAdapter, to_decimal
from app.exchanges.retry import RetryPolicy, with_retry

EXCHANGE_NAME = "bybit"
"""本系统内部的稳定交易所标识。见 `gateio.py` 同名常量的说明。"""

DEFAULT_FUNDING_INTERVAL_HOURS = 8
"""`fundingInterval` 缺失时的兜底值。实测 718 个合约全部有这个字段,所以
目前不会被触发。**它不是"Bybit 是 8 小时"的意思**——真实分布见模块文档。"""

_DELISTED_STATUSES = frozenset({"Delivering", "Closed"})
"""映射到 `DELISTED` 的 Bybit 合约状态。

采用"白名单之外皆下架"的反面写法(列出下架状态,其余算 TRADING),是因为
把新状态**误判为下架**的代价更大:`PreLaunch`(尚未开盘的新合约)错标成
DELISTED 会让它被永久排除在标的池之外,而它的可用性本来就由 `listed_at`
天然把关——与 `BinanceAdapter._instrument_status` 里 `PENDING_TRADING`
同一个理由。实测状态分布:`Trading` 713、`PreLaunch` 5。
"""


class BybitAdapter(CcxtAdapter):
    """Bybit USDT 本位永续适配器。"""

    def __init__(self, *, retry_policy: RetryPolicy | None = None, exchange: Any = None) -> None:
        super().__init__("bybit", retry_policy=retry_policy, exchange=exchange)
        self.name = EXCHANGE_NAME

    @classmethod
    def authenticated(
        cls,
        *,
        api_key: str,
        api_secret: str,
        testnet: bool = False,
        passphrase: str | None = None,
        retry_policy: RetryPolicy | None = None,
    ) -> "BybitAdapter":
        """用真实凭据构造。见 `CcxtAdapter._apply_credentials` 为什么这个
        classmethod 要在每个具体子类上各自定义一份薄封装。

        `testnet=True` 走 `set_sandbox_mode(True)`,对应 Bybit 的独立测试网
        账户体系(`api-testnet.bybit.com`)——与主网账户是两套账号,测试网
        Key 在主网上无效,反之亦然。

        `passphrase` 是为签名需要第三要素的交易所(OKX 等)保留的统一签名,
        这家不需要,传了也不会用——统一签名让 `build_authenticated_adapter`
        不必按交易所分支。
        """
        adapter = cls(retry_policy=retry_policy)
        adapter._apply_credentials(
            api_key=api_key, api_secret=api_secret, testnet=testnet, passphrase=passphrase
        )
        return adapter

    # ------------------------------------------------------------------
    # 合约规格
    # ------------------------------------------------------------------

    def _market_to_instrument(self, symbol: str, market: dict[str, Any]) -> Instrument:
        instrument = super()._market_to_instrument(symbol, market)
        info = market.get("info") or {}
        lot_size = info.get("lotSizeFilter") or {}
        return replace(
            instrument,
            status=(
                InstrumentStatus.DELISTED
                if str(info.get("status")) in _DELISTED_STATUSES
                else InstrumentStatus.TRADING
            ),
            # ccxt 没把这个映射到 `limits.cost.min`(实测为 None),不取原始
            # 字段的话最小名义价值会被当成"无此约束",下单校验就放过了会被
            # 交易所拒单的小单。
            min_notional=to_decimal(lot_size.get("minNotionalValue") or 0),
        )
        # 资金费周期不在这里覆盖:`_funding_interval_hours` 是对基类同名
        # 方法的重写,`super()._market_to_instrument()` 内部的
        # `self._funding_interval_hours(...)` 已经派发到下面这个实现了。
        # 在这里再写一次是死代码,而且会让人误以为"不写就会用错的值"。

    @staticmethod
    def _funding_interval_hours(market: dict[str, Any]) -> int:
        """`info.fundingInterval` 的单位是**分钟**,不是通用实现假设的秒。

        照秒解释的话 480 会被算成 0 小时(再被 `max(..., 1)` 兜成 1),
        8 小时的合约会被当成 1 小时结算——资金费成本直接差 8 倍,而且
        不会报任何错。
        """
        raw_minutes = (market.get("info") or {}).get("fundingInterval")
        if raw_minutes is None:
            return DEFAULT_FUNDING_INTERVAL_HOURS
        hours = int(to_decimal(raw_minutes)) // 60
        return max(hours, 1)

    # ------------------------------------------------------------------
    # 保证金档位
    # ------------------------------------------------------------------

    async def fetch_margin_tiers(self, symbol: str) -> list[MarginTier]:
        """拉取档位,速算额取交易所自报的 `mmDeduction`。

        Bybit 与 Gate.io(`deduction`)、Binance(`cum`)一样自报这个字段,
        所以**用自报值而不是推导值**:推导只在交易所不给的时候才是必要的
        妥协(见 `app/exchanges/margin.py`),给了就没有理由不信它。

        已用 BTCUSDT 的真实档位核对过两者一致:第一档 0–2,000,000 @ 0.5%,
        第二档 2,000,000–2,600,000 @ 0.56% 且 `mmDeduction = 1200`,而
        边界处 2,000,000 × 0.5% = 2,000,000 × 0.56% − 1200 = 10,000 —— 正是
        速算额让分段函数连续的那条恒等式。

        第一档的 `mmDeduction` 是**空字符串**而不是 "0"(实测),`to_decimal`
        对空串的处理不能想当然,所以这里显式兜底成 0。
        """
        raw_tiers = await with_retry(
            lambda: self._exchange.fetch_market_leverage_tiers(symbol), self._retry_policy
        )
        tiers = [
            MarginTier(
                notional_floor=to_decimal(tier.get("minNotional") or 0),
                notional_cap=to_decimal(tier.get("maxNotional") or 0),
                maintenance_margin_rate=to_decimal(tier.get("maintenanceMarginRate") or 0),
                maintenance_amount=to_decimal((tier.get("info") or {}).get("mmDeduction") or 0),
                max_leverage=int(to_decimal(tier.get("maxLeverage") or 1)),
            )
            for tier in raw_tiers
        ]
        self._margin_tiers[symbol] = tiers
        return tiers

    # 下单数量:**刻意不覆盖 `_to_exchange_amount`。** contractSize 恒为 1,
    # 通用实现的"原样传递标的数量"就是对的。写这条注释是因为"没有覆盖"
    # 和"忘了覆盖"在代码里长得一模一样,而这两者的后果差着几个数量级——
    # `tests/test_bybit_adapter.py` 里有一条测试专门钉住这个等价关系。
