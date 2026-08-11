"""维持保证金分档计算(Task 4)。

最重要的一个测试是 `test_derived_deductions_match_gate_real_data`:它拿
Gate.io BTC/USDT:USDT 的真实 19 档数据,验证「速算额可由分段函数连续性推导」
这一结论。这个推导让通用适配器无需交易所特供字段就能算出精确的维持保证金——
如果哪天它不成立了,这个测试必须立刻响。
"""

import json
from decimal import Decimal
from pathlib import Path

import pytest

from app.domain.instruments import MarginTier
from app.exchanges.margin import derive_maintenance_amounts, maintenance_margin, select_tier

FIXTURES = Path(__file__).parent / "fixtures"


def _tier(floor: str, cap: str, rate: str, amount: str = "0", leverage: int = 100) -> MarginTier:
    return MarginTier(
        notional_floor=Decimal(floor),
        notional_cap=Decimal(cap),
        maintenance_margin_rate=Decimal(rate),
        maintenance_amount=Decimal(amount),
        max_leverage=leverage,
    )


class TestDeriveMaintenanceAmounts:
    def test_derived_deductions_match_gate_real_data(self) -> None:
        """对照 Gate.io 真实档位数据逐档验证推导结果。

        这是本模块的立身之本:CCXT 统一层不暴露 deduction,若推导不可靠,
        通用适配器就只能假设为 0,从而高估维持保证金、让回测中的强平提前发生。
        """
        raw = json.loads((FIXTURES / "gate_leverage_tiers_btc.json").read_text())
        tiers = [
            _tier(
                floor=str(t["minNotional"]),
                cap=str(t["maxNotional"]),
                rate=str(t["maintenanceMarginRate"]),
                leverage=int(t["maxLeverage"]),
            )
            for t in raw
        ]
        expected = [Decimal(str(t["info"]["deduction"])) for t in raw]

        derived = derive_maintenance_amounts(tiers)

        assert len(derived) == 19
        for tier, want in zip(derived, expected, strict=True):
            assert tier.maintenance_amount == want

    def test_first_tier_deduction_is_zero(self) -> None:
        tiers = derive_maintenance_amounts(
            [_tier("0", "500000", "0.003"), _tier("500000", "1000000", "0.0035")]
        )
        assert tiers[0].maintenance_amount == Decimal(0)

    def test_deduction_makes_function_continuous_at_boundary(self) -> None:
        """速算额存在的意义就是让分段函数在边界处连续——直接验证这一点。"""
        tiers = derive_maintenance_amounts(
            [_tier("0", "500000", "0.003"), _tier("500000", "1000000", "0.0035")]
        )
        boundary = Decimal(500000)
        from_lower_tier = boundary * tiers[0].maintenance_margin_rate - tiers[0].maintenance_amount
        from_upper_tier = boundary * tiers[1].maintenance_margin_rate - tiers[1].maintenance_amount
        assert from_lower_tier == from_upper_tier

    def test_empty_tiers_returns_empty(self) -> None:
        assert derive_maintenance_amounts([]) == []


class TestSelectTier:
    def test_selects_tier_containing_notional(self) -> None:
        tiers = [_tier("0", "500000", "0.003"), _tier("500000", "1000000", "0.0035")]
        assert select_tier(tiers, Decimal(100)) is tiers[0]
        assert select_tier(tiers, Decimal(700000)) is tiers[1]

    def test_boundary_belongs_to_lower_tier(self) -> None:
        tiers = [_tier("0", "500000", "0.003"), _tier("500000", "1000000", "0.0035")]
        assert select_tier(tiers, Decimal(500000)) is tiers[0]

    def test_notional_beyond_top_tier_returns_top_tier(self) -> None:
        """超出最高档不应抛异常:拦截超限仓位是下单校验的职责,
        内核对既有仓位仍需给出一个可用的维持保证金。"""
        tiers = [_tier("0", "500000", "0.003")]
        assert select_tier(tiers, Decimal(999_999_999)) is tiers[0]

    def test_empty_tiers_raises(self) -> None:
        with pytest.raises(ValueError, match="档位表为空"):
            select_tier([], Decimal(1))


class TestMaintenanceMargin:
    def test_matches_gate_published_example(self) -> None:
        """Gate.io tier1: 名义 500000、费率 0.003、速算额 0 → 1500。"""
        tiers = derive_maintenance_amounts([_tier("0", "500000", "0.003")])
        assert maintenance_margin(tiers, Decimal(500000)) == Decimal(1500)

    def test_continuous_across_boundary(self) -> None:
        tiers = derive_maintenance_amounts(
            [_tier("0", "500000", "0.003"), _tier("500000", "1000000", "0.0035")]
        )
        just_below = maintenance_margin(tiers, Decimal("499999.99"))
        at_boundary = maintenance_margin(tiers, Decimal(500000))
        just_above = maintenance_margin(tiers, Decimal("500000.01"))
        assert just_below < at_boundary < just_above
        # 跨越边界时不应出现跳变——两侧差值应当极小。
        assert abs(just_above - at_boundary) < Decimal("0.01")

    def test_uses_absolute_notional_for_short_positions(self) -> None:
        """空头持仓的名义价值以负数表达时,维持保证金仍应为正。"""
        tiers = derive_maintenance_amounts([_tier("0", "500000", "0.003")])
        assert maintenance_margin(tiers, Decimal(-500000)) == Decimal(1500)

    def test_never_negative(self) -> None:
        tiers = [_tier("0", "1000000", "0.001", amount="999999")]
        assert maintenance_margin(tiers, Decimal(1000)) == Decimal(0)
