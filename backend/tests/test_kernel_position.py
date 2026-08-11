"""持仓算术(Task 12)★★。

**加仓/减仓/反手的均价与已实现盈亏是本任务最易错的地方。** 尤其反手:
必须"先按原均价全平并结转盈亏,再以成交价开新仓";若当成"减仓到负数",
均价与盈亏会同时错掉,而且回测曲线照样画得出来。

所有数字都可以手算复核——这是刻意的:内核的正确性不能只靠"跑通了"。
"""

from decimal import Decimal

import pytest

from app.domain.instruments import MarginTier
from app.engine.position import (
    Position,
    apply_fill,
    flat_position,
    notional,
    unrealized_pnl,
)
from app.engine.spec import InstrumentSpec

SYMBOL = "BTC/USDT:USDT"


def make_spec(contract_size: str = "1", max_leverage: int = 100) -> InstrumentSpec:
    return InstrumentSpec(
        symbol=SYMBOL,
        contract_size=Decimal(contract_size),
        tick_size=Decimal("0.1"),
        qty_step=Decimal("0.001"),
        min_qty=Decimal("0.001"),
        min_notional=Decimal(0),
        max_leverage=max_leverage,
        margin_tiers=(
            MarginTier(
                notional_floor=Decimal(0),
                notional_cap=Decimal(1_000_000),
                maintenance_margin_rate=Decimal("0.004"),
                maintenance_amount=Decimal(0),
                max_leverage=max_leverage,
            ),
        ),
        funding_interval_hours=8,
        maker_fee=Decimal("0.0002"),
        taker_fee=Decimal("0.0005"),
    )


def long_position(qty: str = "1", entry: str = "100") -> Position:
    return Position(
        symbol=SYMBOL, qty=Decimal(qty), entry_price=Decimal(entry), leverage=10
    )


class TestOpen:
    def test_opens_long_from_flat(self) -> None:
        effect = apply_fill(flat_position(SYMBOL, 10), Decimal(2), Decimal(100))

        assert effect.position.qty == Decimal(2)
        assert effect.position.entry_price == Decimal(100)
        assert effect.realized_pnl == Decimal(0)
        assert effect.opened_qty == Decimal(2)
        assert effect.closed_qty == Decimal(0)

    def test_opens_short_from_flat(self) -> None:
        effect = apply_fill(flat_position(SYMBOL, 10), Decimal(-3), Decimal(100))

        assert effect.position.qty == Decimal(-3)
        assert effect.position.is_short
        assert effect.position.entry_price == Decimal(100)

    def test_zero_fill_is_noop(self) -> None:
        original = long_position()
        effect = apply_fill(original, Decimal(0), Decimal(200))
        assert effect.position == original
        assert effect.realized_pnl == Decimal(0)


class TestIncrease:
    def test_weighted_average_entry_on_add(self) -> None:
        """1 @ 100 加 1 @ 200 → 2 @ 150。"""
        effect = apply_fill(long_position("1", "100"), Decimal(1), Decimal(200))

        assert effect.position.qty == Decimal(2)
        assert effect.position.entry_price == Decimal(150)
        assert effect.realized_pnl == Decimal(0), "加仓不产生已实现盈亏"

    def test_weighted_average_is_quantity_weighted_not_simple(self) -> None:
        """1 @ 100 加 3 @ 200 → 4 @ 175(不是简单平均 150)。"""
        effect = apply_fill(long_position("1", "100"), Decimal(3), Decimal(200))

        assert effect.position.qty == Decimal(4)
        assert effect.position.entry_price == Decimal(175)

    def test_short_add_uses_magnitude_weighting(self) -> None:
        """空头持仓量为负,加权时必须用数量的**大小**而非带符号值。"""
        effect = apply_fill(long_position("-1", "100"), Decimal(-1), Decimal(200))

        assert effect.position.qty == Decimal(-2)
        assert effect.position.entry_price == Decimal(150)


class TestReduce:
    def test_partial_close_keeps_entry_price(self) -> None:
        """减仓不改变均价 —— 均价只在加仓时变化。"""
        effect = apply_fill(long_position("2", "100"), Decimal(-1), Decimal(150))

        assert effect.position.qty == Decimal(1)
        assert effect.position.entry_price == Decimal(100), "减仓不该改变均价"

    def test_partial_close_realizes_proportional_pnl(self) -> None:
        """多头 2 @ 100,平掉 1 @ 150 → 实现 (150−100)×1 = 50。"""
        effect = apply_fill(long_position("2", "100"), Decimal(-1), Decimal(150))

        assert effect.realized_pnl == Decimal(50)
        assert effect.closed_qty == Decimal(1)
        assert effect.opened_qty == Decimal(0)

    def test_short_profit_sign(self) -> None:
        """空头在价格下跌时盈利:-2 @ 100,买回 1 @ 80 → (80−100)×(−1)×1 = 20。"""
        effect = apply_fill(long_position("-2", "100"), Decimal(1), Decimal(80))

        assert effect.realized_pnl == Decimal(20)
        assert effect.position.qty == Decimal(-1)

    def test_short_loss_sign(self) -> None:
        effect = apply_fill(long_position("-2", "100"), Decimal(1), Decimal(120))
        assert effect.realized_pnl == Decimal(-20)

    def test_realized_pnl_accumulates_on_position(self) -> None:
        position = Position(
            symbol=SYMBOL,
            qty=Decimal(3),
            entry_price=Decimal(100),
            leverage=10,
            realized_pnl=Decimal(7),
        )
        effect = apply_fill(position, Decimal(-1), Decimal(150))
        assert effect.position.realized_pnl == Decimal(57), "应累加到既有的 7"
        assert effect.realized_pnl == Decimal(50), "本笔单独的盈亏仍是 50"


class TestFullClose:
    def test_full_close_clears_position(self) -> None:
        effect = apply_fill(long_position("2", "100"), Decimal(-2), Decimal(150))

        assert effect.position.is_flat
        assert effect.position.entry_price == Decimal(0), (
            "全平后均价应归零 —— 无持仓却带着均价是无意义的状态"
        )
        assert effect.realized_pnl == Decimal(100)
        assert effect.closed_qty == Decimal(2)


class TestFlip:
    """反手是最容易写错的一种:必须先平后开,新仓均价是成交价。"""

    def test_flip_long_to_short(self) -> None:
        """多头 1 @ 100,卖出 3 @ 150 → 平掉 1(实现 50),反手开空 2 @ 150。"""
        effect = apply_fill(long_position("1", "100"), Decimal(-3), Decimal(150))

        assert effect.position.qty == Decimal(-2)
        assert effect.position.entry_price == Decimal(150), (
            "反手后的均价必须是成交价,不是任何形式的混合价"
        )
        assert effect.realized_pnl == Decimal(50)
        assert effect.closed_qty == Decimal(1)
        assert effect.opened_qty == Decimal(2)

    def test_flip_short_to_long(self) -> None:
        """空头 -2 @ 100,买入 5 @ 80 → 平掉 2(实现 40),反手开多 3 @ 80。"""
        effect = apply_fill(long_position("-2", "100"), Decimal(5), Decimal(80))

        assert effect.position.qty == Decimal(3)
        assert effect.position.entry_price == Decimal(80)
        assert effect.realized_pnl == Decimal(40)
        assert effect.closed_qty == Decimal(2)
        assert effect.opened_qty == Decimal(3)

    def test_flip_does_not_blend_entry_price(self) -> None:
        """守护反手的核心不变量:若实现成"减仓到负数",均价会变成某个
        加权混合值 —— 这里断言它严格等于成交价。"""
        effect = apply_fill(long_position("10", "100"), Decimal(-11), Decimal(200))
        assert effect.position.entry_price == Decimal(200)
        assert effect.position.qty == Decimal(-1)


class TestReconciliation:
    """**对账测试**:一组手工推算的交易序列,引擎输出须逐项完全一致。

    序列(合约乘数 1,单向模式):
      1. 买入 2 @ 100   → 持仓 +2,均价 100,累计已实现 0
      2. 买入 2 @ 200   → 持仓 +4,均价 150,累计已实现 0
      3. 卖出 1 @ 180   → 持仓 +3,均价 150,本笔 +30,累计 +30
      4. 卖出 5 @ 120   → 平 3(本笔 (120−150)×3 = −90),反手开空 2 @ 120
                          累计已实现 30 − 90 = −60
      5. 买入 2 @ 100   → 全平空头,本笔 (100−120)×(−1)×2 = +40,累计 −20
    """

    def test_hand_computed_sequence(self) -> None:
        position = flat_position(SYMBOL, 10)

        steps = [
            # (成交量, 成交价, 期望持仓, 期望均价, 期望本笔盈亏, 期望累计盈亏)
            (Decimal(2), Decimal(100), Decimal(2), Decimal(100), Decimal(0), Decimal(0)),
            (Decimal(2), Decimal(200), Decimal(4), Decimal(150), Decimal(0), Decimal(0)),
            (Decimal(-1), Decimal(180), Decimal(3), Decimal(150), Decimal(30), Decimal(30)),
            (Decimal(-5), Decimal(120), Decimal(-2), Decimal(120), Decimal(-90), Decimal(-60)),
            (Decimal(2), Decimal(100), Decimal(0), Decimal(0), Decimal(40), Decimal(-20)),
        ]

        for index, (qty, price, want_qty, want_entry, want_pnl, want_cum) in enumerate(
            steps, start=1
        ):
            effect = apply_fill(position, qty, price)
            position = effect.position
            assert position.qty == want_qty, f"第 {index} 步持仓不符"
            assert position.entry_price == want_entry, f"第 {index} 步均价不符"
            assert effect.realized_pnl == want_pnl, f"第 {index} 步本笔盈亏不符"
            assert position.realized_pnl == want_cum, f"第 {index} 步累计盈亏不符"

    def test_round_trip_pnl_equals_price_difference(self) -> None:
        """开仓再平仓,累计已实现盈亏必须恰好等于价差 × 数量。

        这是一条不变量:无论中间怎么加减仓,只要最终回到空仓,
        总盈亏就该等于各笔成交的加权结果。
        """
        position = flat_position(SYMBOL, 10)
        for qty, price in [
            (Decimal(3), Decimal(100)),
            (Decimal(2), Decimal(110)),
            (Decimal(-1), Decimal(130)),
            (Decimal(-4), Decimal(120)),
        ]:
            position = apply_fill(position, qty, price).position

        assert position.is_flat
        # 买入 3×100 + 2×110 = 520;卖出 1×130 + 4×120 = 610;差额 90。
        assert position.realized_pnl == Decimal(90)


class TestNotionalAndUnrealized:
    """**名义价值不含合约乘数** —— `Position.qty` 已经是标的数量。

    这些断言刻意用现实世界的事实作基准(「0.1 个 BTC 在 64000 就是 6400 美元
    敞口」),而不是用代码算出来的数字。我第一版把乘数多乘了一次,而测试
    因为对齐了实现而没抓到——测试必须锚在外部事实上才有意义。
    """

    def test_notional_is_quantity_times_price(self) -> None:
        """0.1 BTC @ 64000 = 6400 USDT 敞口。这是关于世界的事实,不是关于代码的。"""
        assert notional(long_position("0.1", "60000"), Decimal(64000)) == Decimal(6400)

    def test_notional_does_not_apply_contract_multiplier(self) -> None:
        """回归测试:合约乘数再乘一次会让敞口差 10000 倍(0.64 而非 6400)。

        乘数只用于与交易所交换订单时的张数换算,保证金计算里不该出现。
        """
        assert notional(long_position("0.1", "60000"), Decimal(64000)) != Decimal("0.64")

    def test_notional_uses_absolute_quantity(self) -> None:
        assert notional(long_position("-2", "100"), Decimal(50)) == Decimal(100)

    def test_unrealized_long_profit(self) -> None:
        assert unrealized_pnl(long_position("2", "100"), Decimal(150)) == Decimal(100)

    def test_unrealized_short_profit(self) -> None:
        """空头在价格下跌时浮盈:(80−100) × (−2) = +40。"""
        assert unrealized_pnl(long_position("-2", "100"), Decimal(80)) == Decimal(40)

    def test_unrealized_matches_real_world_magnitude(self) -> None:
        """持有 0.1 BTC,价格从 64000 涨到 65000 → 赚 100 USDT。"""
        position = long_position("0.1", "64000")
        assert unrealized_pnl(position, Decimal(65000)) == Decimal(100)

    def test_flat_position_has_no_unrealized(self) -> None:
        assert unrealized_pnl(flat_position(SYMBOL, 10), Decimal(999)) == Decimal(0)


class TestPositionPredicates:
    @pytest.mark.parametrize(
        ("qty", "is_long", "is_short", "is_flat", "sign"),
        [
            ("2", True, False, False, 1),
            ("-2", False, True, False, -1),
            ("0", False, False, True, 0),
        ],
    )
    def test_direction_predicates(
        self, qty: str, is_long: bool, is_short: bool, is_flat: bool, sign: int
    ) -> None:
        position = long_position(qty)
        assert position.is_long is is_long
        assert position.is_short is is_short
        assert position.is_flat is is_flat
        assert position.sign == Decimal(sign)
