"""维持保证金的分档计算。**领域逻辑,不是交易所逻辑。**

放在 domain 而非 exchanges,是因为 Task 4 用真实数据证明了两家交易所用的是
**同一个分段线性函数**:

    maintenance_margin(N) = N × rate(N) − deduction(N)

差异只在**来源字段的名字**(Gate.io 叫 `deduction`,Binance 叫 `cum`),
而字段名的差异由适配器在边界上吸收掉。公式本身对内核是通用的。

这也让撮合内核不必依赖 `app/exchanges`——内核只拿到档位**数据**,
用这里的纯函数算出维持保证金,符合 AD-1(内核纯函数)与 AD-2(内核零交易所耦合)。

`deduction`(速算额)存在的唯一目的,是让函数在档位边界处**连续**——
否则名义价值跨过边界的瞬间,维持保证金会跳变,强平价也会跟着跳。
"""

from collections.abc import Sequence
from decimal import Decimal

from app.domain.instruments import MarginTier


def select_tier(tiers: Sequence[MarginTier], notional: Decimal) -> MarginTier:
    """选出名义价值所处的档位。

    超出最高档上限时返回最高档——交易所会拒绝开出超过风险限额的仓位,
    但内核在计算既有仓位时不应因此抛异常;真正的拦截发生在下单校验。
    """
    if not tiers:
        raise ValueError("档位表为空,无法计算维持保证金")

    for tier in tiers:
        if notional <= tier.notional_cap:
            return tier
    return tiers[-1]


def maintenance_margin(tiers: Sequence[MarginTier], notional: Decimal) -> Decimal:
    """maintenance_margin(N) = N × rate(N) − deduction(N),结果不小于 0。"""
    tier = select_tier(tiers, abs(notional))
    margin = abs(notional) * tier.maintenance_margin_rate - tier.maintenance_amount
    return max(margin, Decimal(0))
