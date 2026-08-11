"""维持保证金档位的**推导**——补 CCXT 统一层缺失的速算额字段。

维持保证金的**计算**本身是领域逻辑,住在 `app/domain/margin.py`
(内核也要用,不该依赖 exchanges);这里只放"从档位表推导速算额"这件
纯粹为了绕开 CCXT 缺陷而存在的事,并转出计算函数供适配器使用。

**推导的依据**:deduction(速算额)存在的唯一目的,是让维持保证金函数在
档位边界处**连续**。在边界 B 处,第 i 档与第 i+1 档必须给出同一个值:

    B × rate_i − d_i = B × rate_{i+1} − d_{i+1}
    ⟹  d_{i+1} = B × (rate_{i+1} − rate_i) + d_i,  且 d_1 = 0

这一推导已用 Gate.io BTC/USDT:USDT 的真实 19 档数据逐档验证,与交易所自报的
`deduction` 字段完全一致(见 tests/test_margin.py)。

意义在于:CCXT 的统一档位结构**不暴露** deduction(只有 `info.deduction` 里有,
且字段名各家不同),但通用适配器仍然可以算出精确值,而不必退回"假设为 0"
——后者会高估维持保证金,让回测中的强平比现实来得更早。
"""

from decimal import Decimal

from app.domain.instruments import MarginTier
from app.domain.margin import maintenance_margin, select_tier

__all__ = ["derive_maintenance_amounts", "maintenance_margin", "select_tier"]


def derive_maintenance_amounts(tiers: list[MarginTier]) -> list[MarginTier]:
    """由档位的费率与边界推导每档的速算额,返回填好 maintenance_amount 的新档位表。

    输入的 tiers 必须按名义价值升序排列。第一档速算额恒为 0。
    """
    if not tiers:
        return []

    result: list[MarginTier] = []
    deduction = Decimal(0)
    previous_rate: Decimal | None = None

    for tier in tiers:
        if previous_rate is not None:
            deduction = tier.notional_floor * (tier.maintenance_margin_rate - previous_rate) + deduction
        result.append(
            MarginTier(
                notional_floor=tier.notional_floor,
                notional_cap=tier.notional_cap,
                maintenance_margin_rate=tier.maintenance_margin_rate,
                maintenance_amount=deduction,
                max_leverage=tier.max_leverage,
            )
        )
        previous_rate = tier.maintenance_margin_rate

    return result
