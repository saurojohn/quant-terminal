"""账户保证金与杠杆调整(Task 12)★★。

覆盖两条最易出错的边界:

* **全仓 vs 逐仓**:两者的"这个仓位能动用多少钱"根本不同,混用公式是
  强平逻辑出错的常见根源。
* **杠杆调整的安全校验**(AD-5):降杠杆会抬高保证金占用,升杠杆会推近
  强平价。两个方向的失败必须都被拒绝,且给出可读的原因。

维持保证金另有一组对账测试,直接拿 Gate.io 真实档位数据核对(见文件末)。
"""

import itertools
import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from app.domain.enums import MarginMode
from app.domain.instruments import MarginTier
from app.engine.account import (
    Account,
    MissingMarginTiersError,
    apply_fill_to_account,
    available_margin,
    equity,
    margin_ratio,
    missing_mark_data_symbols,
    position_initial_margin,
    position_maintenance_margin,
    set_leverage,
    total_maintenance_margin,
    used_margin,
    would_be_liquidated,
)
from app.engine.position import Position, apply_fill, flat_position
from app.engine.spec import InstrumentSpec

FIXTURES = Path(__file__).parent / "fixtures"
SYMBOL = "BTC/USDT:USDT"

SIMPLE_TIERS = (
    MarginTier(
        notional_floor=Decimal(0),
        notional_cap=Decimal(500_000),
        maintenance_margin_rate=Decimal("0.004"),
        maintenance_amount=Decimal(0),
        max_leverage=100,
    ),
    MarginTier(
        notional_floor=Decimal(500_000),
        notional_cap=Decimal(1_000_000),
        maintenance_margin_rate=Decimal("0.005"),
        maintenance_amount=Decimal(500),
        max_leverage=50,
    ),
)


def make_spec(
    contract_size: str = "1",
    tiers: tuple[MarginTier, ...] = SIMPLE_TIERS,
    max_leverage: int = 100,
) -> InstrumentSpec:
    return InstrumentSpec(
        symbol=SYMBOL,
        contract_size=Decimal(contract_size),
        tick_size=Decimal("0.1"),
        qty_step=Decimal("0.001"),
        min_qty=Decimal("0.001"),
        min_notional=Decimal(0),
        max_leverage=max_leverage,
        margin_tiers=tiers,
        funding_interval_hours=8,
        maker_fee=Decimal("0.0002"),
        taker_fee=Decimal("0.0005"),
    )


def make_account(
    qty: str = "10",
    entry: str = "100",
    leverage: int = 10,
    balance: str = "1000",
    mode: MarginMode = MarginMode.CROSS,
    isolated_margin: str = "0",
) -> Account:
    position = Position(
        symbol=SYMBOL,
        qty=Decimal(qty),
        entry_price=Decimal(entry),
        leverage=leverage,
        isolated_margin=Decimal(isolated_margin),
    )
    return Account(
        wallet_balance=Decimal(balance),
        margin_mode=mode,
        positions={SYMBOL: position},
    )


def views(spec: InstrumentSpec, mark: str) -> tuple[dict[str, InstrumentSpec], dict[str, Decimal]]:
    return {SYMBOL: spec}, {SYMBOL: Decimal(mark)}


class TestPositionMargin:
    def test_initial_margin_is_notional_over_leverage(self) -> None:
        """10 @ 标记价 100,10x → 名义 1000,起始保证金 100。"""
        spec = make_spec()
        position = make_account(leverage=10).positions[SYMBOL]
        assert position_initial_margin(position, spec, Decimal(100)) == Decimal(100)

    def test_initial_margin_matches_real_world_magnitude(self) -> None:
        """0.1 BTC @ 64000,10x → 名义 6400 USDT,起始保证金 640 USDT。

        用现实敞口作基准,而不是用代码算出来的数字:名义价值**不含**合约乘数,
        因为 `Position.qty` 已经是标的数量(见 position.notional 的说明)。
        """
        spec = make_spec(contract_size="0.0001")
        position = Position(
            symbol=SYMBOL, qty=Decimal("0.1"), entry_price=Decimal(60000), leverage=10
        )
        assert position_initial_margin(position, spec, Decimal(64000)) == Decimal(640)

    def test_maintenance_margin_uses_tiers(self) -> None:
        """名义 1000 落在首档:1000 × 0.004 − 0 = 4。"""
        spec = make_spec()
        position = make_account().positions[SYMBOL]
        assert position_maintenance_margin(position, spec, Decimal(100)) == Decimal(4)

    def test_maintenance_margin_crosses_tier(self) -> None:
        """名义 600000 落在次档:600000 × 0.005 − 500 = 2500。"""
        spec = make_spec()
        position = make_account(qty="6000").positions[SYMBOL]
        assert position_maintenance_margin(position, spec, Decimal(100)) == Decimal(2500)

    def test_missing_tiers_raises_rather_than_returning_zero(self) -> None:
        """**返回 0 会让强平判定永不触发** —— 仓位可以无限亏损而不被平掉,
        是比崩溃危险得多的失败模式。"""
        spec = make_spec(tiers=())
        position = make_account().positions[SYMBOL]
        with pytest.raises(MissingMarginTiersError, match="强平判定永不触发"):
            position_maintenance_margin(position, spec, Decimal(100))

    def test_zero_leverage_raises(self) -> None:
        spec = make_spec()
        position = make_account(leverage=0).positions[SYMBOL]
        with pytest.raises(ValueError, match="杠杆必须为正"):
            position_initial_margin(position, spec, Decimal(100))


class TestAccountAggregates:
    def test_equity_includes_unrealized(self) -> None:
        """余额 1000,持仓 10 @ 100,标记价 120 → 浮盈 200,权益 1200。"""
        spec, marks = views(make_spec(), "120")
        assert equity(make_account(), spec, marks) == Decimal(1200)

    def test_equity_reflects_unrealized_loss(self) -> None:
        spec, marks = views(make_spec(), "80")
        assert equity(make_account(), spec, marks) == Decimal(800)

    def test_available_margin_is_equity_minus_used(self) -> None:
        """权益 1200 − 已用(名义 1200 / 10x = 120)= 1080。"""
        spec, marks = views(make_spec(), "120")
        account = make_account()
        assert available_margin(account, spec, marks) == Decimal(1080)

    def test_available_margin_can_go_negative(self) -> None:
        """可用保证金为负是合法状态(已处危险区),不该被钳制成 0 ——
        钳制会掩盖问题,让调用方以为还有余量。"""
        spec, marks = views(make_spec(), "10")
        account = make_account(balance="50")
        assert available_margin(account, spec, marks) < 0

    def test_empty_account_aggregates_are_zero(self) -> None:
        account = Account(wallet_balance=Decimal(1000))
        spec, marks = views(make_spec(), "100")
        assert equity(account, spec, marks) == Decimal(1000)
        assert used_margin(account, spec, marks) == Decimal(0)
        assert total_maintenance_margin(account, spec, marks) == Decimal(0)

    def test_missing_mark_data_symbols_flags_positions_excluded_from_risk_calcs(self) -> None:
        """`equity`/`used_margin`/`total_maintenance_margin` 对缺 spec 或缺
        标记价的持仓是静默丢弃的(见 DESIGN.md §7 的优雅降级设计)——这个
        查询函数把"被静默丢弃了什么"暴露出来,而不改变那些函数本身的行为。"""
        other_symbol = "ETH/USDT:USDT"
        spec = make_spec()
        specs, marks = views(spec, "100")
        account = Account(
            wallet_balance=Decimal(1000),
            positions={
                SYMBOL: Position(symbol=SYMBOL, qty=Decimal(1), entry_price=Decimal(100), leverage=10),
                other_symbol: Position(
                    symbol=other_symbol, qty=Decimal(1), entry_price=Decimal(2000), leverage=10
                ),
            },
        )
        assert missing_mark_data_symbols(account, specs, marks) == frozenset({other_symbol})

    def test_missing_mark_data_symbols_ignores_flat_positions(self) -> None:
        """空仓(qty=0)哪怕缺 spec/标记价也不算"被排除的持仓"——本来就没有
        风险要算。"""
        other_symbol = "ETH/USDT:USDT"
        spec = make_spec()
        specs, marks = views(spec, "100")
        account = Account(
            wallet_balance=Decimal(1000),
            positions={
                SYMBOL: Position(symbol=SYMBOL, qty=Decimal(1), entry_price=Decimal(100), leverage=10),
                other_symbol: flat_position(other_symbol, leverage=10),
            },
        )
        assert missing_mark_data_symbols(account, specs, marks) == frozenset()

    def test_missing_mark_data_symbols_empty_when_all_priced(self) -> None:
        spec = make_spec()
        specs, marks = views(spec, "100")
        account = make_account()
        assert missing_mark_data_symbols(account, specs, marks) == frozenset()


class TestIsolatedVsCross:
    """两种模式的"能动用多少钱"根本不同,公式必须分开。"""

    def test_isolated_used_margin_is_allocated_not_recomputed(self) -> None:
        """逐仓的已用保证金是**划拨出去的钱**,不随标记价重算。

        全仓下已用 = 名义/杠杆(随价格变);逐仓下已用 = 独立保证金(固定)。
        混用会让逐仓账户的可用保证金随行情漂移,这是错的。
        """
        spec, marks = views(make_spec(), "150")
        isolated = make_account(mode=MarginMode.ISOLATED, isolated_margin="100")
        cross = make_account(mode=MarginMode.CROSS)

        assert used_margin(isolated, spec, marks) == Decimal(100), "逐仓:固定为划拨额"
        assert used_margin(cross, spec, marks) == Decimal(150), "全仓:名义 1500 / 10x"

    def test_isolated_liquidation_is_per_position(self) -> None:
        """逐仓:仓位独立保证金 + 该仓位浮亏 < 该仓位维持保证金 → 强平。

        独立保证金 100,标记价跌到 90 → 浮亏 −100,仓位权益 0;
        维持保证金 = 900 × 0.004 = 3.6 → 0 < 3.6,触发。
        """
        spec, marks = views(make_spec(), "90")
        account = make_account(mode=MarginMode.ISOLATED, isolated_margin="100")
        assert would_be_liquidated(account, spec, marks)

    def test_isolated_healthy_position_not_liquidated(self) -> None:
        spec, marks = views(make_spec(), "99")
        account = make_account(mode=MarginMode.ISOLATED, isolated_margin="100")
        assert not would_be_liquidated(account, spec, marks)

    def test_cross_liquidation_is_account_level(self) -> None:
        """全仓:权益 < Σ 维持保证金 → 账户级强平。

        余额 1000,持仓 10 @ 100;标记价跌到 0.5 → 浮亏 −995,权益 5;
        维持保证金 = 5 × 0.004 = 0.02 → 5 > 0.02,尚未触发。
        跌到 0.1:浮亏 −999,权益 1;维持 = 1 × 0.004 = 0.004 → 仍未触发。
        真正触发需要权益跌破维持保证金,这里用余额更小的账户构造。
        """
        spec, marks = views(make_spec(), "50")
        thin = Account(
            wallet_balance=Decimal(10),
            margin_mode=MarginMode.CROSS,
            positions={
                SYMBOL: Position(
                    symbol=SYMBOL, qty=Decimal(10), entry_price=Decimal(100), leverage=10
                )
            },
        )
        # 浮亏 = (50−100)×10 = −500,权益 = 10 − 500 = −490 < 维持保证金
        assert would_be_liquidated(thin, spec, marks)

    def test_no_positions_never_liquidated(self) -> None:
        spec, marks = views(make_spec(), "100")
        assert not would_be_liquidated(Account(wallet_balance=Decimal(0)), spec, marks)


class TestApplyFillToAccount:
    """AD-9:逐仓下开仓/加仓/减仓/平仓/反手都要经过同一条"目标保证金"公式,
    把差额在 wallet_balance 与 isolated_margin 之间转移——这里既验证每种
    情形转移的金额是否正确,也验证全仓下行为与改动前完全一致(回归钉子)。
    """

    def test_cross_mode_matches_the_old_hand_rolled_wallet_arithmetic(self) -> None:
        """全仓下这个函数必须与"调 apply_fill 再手动拼 wallet_balance"
        (改动前四个调用点的写法)结果完全一致——这是不破坏现有行为的证明,
        不是重新定义正确性。
        """
        spec = make_spec()
        account = make_account(mode=MarginMode.CROSS)
        position = account.positions[SYMBOL]
        fee = Decimal("1.5")

        new_account, effect = apply_fill_to_account(
            account, position, spec, Decimal(5), Decimal(110), fee
        )

        expected_effect = apply_fill(position, Decimal(5), Decimal(110))
        assert effect == expected_effect
        assert new_account.wallet_balance == account.wallet_balance + expected_effect.realized_pnl - fee
        assert new_account.positions[SYMBOL].isolated_margin == Decimal(0)

    def test_isolated_opening_a_position_allocates_margin_from_the_wallet(self) -> None:
        """空仓 → 买入 10 @ 100,10x:名义 1000,目标保证金 100,
        钱包应该恰好扣掉这 100(手续费另计,这里设为 0 便于对账)。
        """
        spec = make_spec()
        account = Account(wallet_balance=Decimal(1000), margin_mode=MarginMode.ISOLATED)
        position = flat_position(SYMBOL, leverage=10)

        new_account, _ = apply_fill_to_account(
            account, position, spec, Decimal(10), Decimal(100), Decimal(0)
        )

        new_position = new_account.positions[SYMBOL]
        assert new_position.isolated_margin == Decimal(100)
        assert new_account.wallet_balance == Decimal(900)

    def test_isolated_adding_to_a_position_allocates_only_the_incremental_margin(self) -> None:
        """已有 10 @ 100(已占 100 保证金),再买 10 @ 100:新名义 2000,
        目标保证金 200 —— 只应该从钱包再扣 100(增量),不是重新扣 200。
        """
        spec = make_spec()
        account = make_account(mode=MarginMode.ISOLATED, isolated_margin="100", balance="1000")
        position = account.positions[SYMBOL]

        new_account, _ = apply_fill_to_account(
            account, position, spec, Decimal(10), Decimal(100), Decimal(0)
        )

        new_position = new_account.positions[SYMBOL]
        assert new_position.qty == Decimal(20)
        assert new_position.isolated_margin == Decimal(200)
        assert new_account.wallet_balance == Decimal(900), "只扣增量 100,不是全额重扣"

    def test_isolated_partially_closing_releases_proportional_margin(self) -> None:
        """10 @ 100(占 100 保证金),卖出 5(减半):目标保证金按新名义
        500/10x = 50,应释放 50 回钱包(此处不含已实现盈亏,价格未变)。
        """
        spec = make_spec()
        account = make_account(mode=MarginMode.ISOLATED, isolated_margin="100", balance="1000")
        position = account.positions[SYMBOL]

        new_account, _ = apply_fill_to_account(
            account, position, spec, Decimal(-5), Decimal(100), Decimal(0)
        )

        new_position = new_account.positions[SYMBOL]
        assert new_position.qty == Decimal(5)
        assert new_position.isolated_margin == Decimal(50)
        assert new_account.wallet_balance == Decimal(1050)

    def test_isolated_fully_closing_releases_all_margin_to_wallet(self) -> None:
        spec = make_spec()
        account = make_account(mode=MarginMode.ISOLATED, isolated_margin="100", balance="1000")
        position = account.positions[SYMBOL]

        new_account, effect = apply_fill_to_account(
            account, position, spec, Decimal(-10), Decimal(100), Decimal(0)
        )

        assert SYMBOL not in new_account.positions, "全平后逐仓仓位应当从账户里移除"
        # 钱包 = 原余额 + 释放回来的独立保证金(100)+ 本笔已实现盈亏。
        assert new_account.wallet_balance == Decimal(1000) + Decimal(100) + effect.realized_pnl

    def test_isolated_reversing_a_position_reallocates_margin_for_the_new_direction(self) -> None:
        """多 10 @ 100(占 100 保证金),卖 30 → 反手为空 20:新名义
        2000/10x = 200,应该从钱包净扣 100(释放旧的 100,再占用新的 200,
        净变化 100)——一步到位,不需要先平后开两次调用。
        """
        spec = make_spec()
        account = make_account(mode=MarginMode.ISOLATED, isolated_margin="100", balance="1000")
        position = account.positions[SYMBOL]

        new_account, _ = apply_fill_to_account(
            account, position, spec, Decimal(-30), Decimal(100), Decimal(0)
        )

        new_position = new_account.positions[SYMBOL]
        assert new_position.qty == Decimal(-20)
        assert new_position.isolated_margin == Decimal(200)
        assert new_account.wallet_balance == Decimal(900)

    def test_does_not_mutate_the_input_account_or_position(self) -> None:
        spec = make_spec()
        account = make_account(mode=MarginMode.ISOLATED, isolated_margin="100")
        position = account.positions[SYMBOL]

        apply_fill_to_account(account, position, spec, Decimal(5), Decimal(100), Decimal(0))

        assert account.positions[SYMBOL].isolated_margin == Decimal(100)
        assert account.positions[SYMBOL].qty == Decimal(10)


class TestMarginRatio:
    def test_ratio_is_maintenance_over_equity(self) -> None:
        """维持 = 1000×0.004 = 4,权益 1000 → 0.004。"""
        spec, marks = views(make_spec(), "100")
        assert margin_ratio(make_account(), spec, marks) == Decimal("0.004")

    def test_none_when_no_position(self) -> None:
        spec, marks = views(make_spec(), "100")
        assert margin_ratio(Account(wallet_balance=Decimal(1000)), spec, marks) is None

    def test_none_when_equity_non_positive(self) -> None:
        """权益 ≤ 0 时"比率"没有意义,返回数字会给出误导性的安全感。"""
        spec, marks = views(make_spec(), "1")
        account = make_account(balance="0")
        assert margin_ratio(account, spec, marks) is None


class TestSetLeverage:
    """AD-5:杠杆是可变状态,但两个方向的危险调整都必须被拒绝。"""

    def test_raising_leverage_succeeds_when_safe(self) -> None:
        spec = make_spec()
        specs, marks = views(spec, "100")
        result = set_leverage(make_account(), spec, SYMBOL, 20, specs, marks)

        assert result.accepted
        assert result.change is not None
        assert result.change.from_leverage == 10
        assert result.change.to_leverage == 20
        assert result.account.positions[SYMBOL].leverage == 20

    def test_lowering_leverage_raises_margin_usage(self) -> None:
        """降杠杆抬高保证金占用:10x → 5x,已用从 100 变 200。"""
        spec = make_spec()
        specs, marks = views(spec, "100")
        before = used_margin(make_account(), specs, marks)
        result = set_leverage(make_account(), spec, SYMBOL, 5, specs, marks)

        assert result.accepted
        assert used_margin(result.account, specs, marks) == before * 2

    def test_lowering_leverage_rejected_when_margin_insufficient(self) -> None:
        """余额 150,持仓名义 1000。降到 1x 需要 1000 保证金 → 拒绝。"""
        spec = make_spec()
        specs, marks = views(spec, "100")
        account = make_account(balance="150")

        result = set_leverage(account, spec, SYMBOL, 1, specs, marks)

        assert not result.accepted
        assert "保证金不足" in (result.rejection or "")
        assert result.account is account, "拒绝时账户必须原样返回"

    def test_raising_leverage_rejected_when_it_would_liquidate(self) -> None:
        """升杠杆推近强平价;推过头等于自己按下爆仓键,必须拒绝。

        构造:余额很薄且已有浮亏,升杠杆后维持保证金仍不变,但可用保证金
        转负 —— 两道校验里先触发哪一道都算拒绝成功,这里断言确实被拒。
        """
        spec = make_spec()
        specs, marks = views(spec, "91")
        account = Account(
            wallet_balance=Decimal(95),
            margin_mode=MarginMode.CROSS,
            positions={
                SYMBOL: Position(
                    symbol=SYMBOL, qty=Decimal(10), entry_price=Decimal(100), leverage=10
                )
            },
        )
        result = set_leverage(account, spec, SYMBOL, 100, specs, marks)

        assert not result.accepted
        assert result.account is account

    def test_rejects_leverage_above_instrument_max(self) -> None:
        spec = make_spec(max_leverage=50)
        specs, marks = views(spec, "100")
        result = set_leverage(make_account(), spec, SYMBOL, 51, specs, marks)

        assert not result.accepted
        assert "上限" in (result.rejection or "")

    @pytest.mark.parametrize("leverage", [0, -1])
    def test_rejects_non_positive_leverage(self, leverage: int) -> None:
        spec = make_spec()
        specs, marks = views(spec, "100")
        result = set_leverage(make_account(), spec, SYMBOL, leverage, specs, marks)
        assert not result.accepted
        assert "必须为正" in (result.rejection or "")

    def test_rejects_when_no_position(self) -> None:
        spec = make_spec()
        specs, marks = views(spec, "100")
        result = set_leverage(
            Account(wallet_balance=Decimal(1000)), spec, SYMBOL, 20, specs, marks
        )
        assert not result.accepted
        assert "无持仓" in (result.rejection or "")

    def test_same_leverage_is_accepted_noop(self) -> None:
        """调成当前值不该报错,但也不该产生变更记录。"""
        spec = make_spec()
        specs, marks = views(spec, "100")
        result = set_leverage(make_account(leverage=10), spec, SYMBOL, 10, specs, marks)

        assert result.accepted
        assert result.change is None

    def test_max_leverage_boundary_is_inclusive(self) -> None:
        spec = make_spec(max_leverage=50)
        specs, marks = views(spec, "100")
        result = set_leverage(make_account(), spec, SYMBOL, 50, specs, marks)
        assert result.accepted

    def test_rejection_does_not_mutate_original_account(self) -> None:
        """内核是纯函数:被拒绝的调整不能留下任何痕迹。"""
        spec = make_spec()
        specs, marks = views(spec, "100")
        account = make_account(balance="150")
        original_leverage = account.positions[SYMBOL].leverage

        set_leverage(account, spec, SYMBOL, 1, specs, marks)

        assert account.positions[SYMBOL].leverage == original_leverage


class TestIsolatedSetLeverage:
    """逐仓改杠杆(AD-9)不只是改一个字段——目标保证金要按新杠杆重算,
    差额在 wallet_balance 与 isolated_margin 之间转移。全仓那组
    `TestSetLeverage` 的用例全部走 `make_account()` 默认(CROSS),不受这里
    影响,这组只覆盖逐仓分支。
    """

    def test_raising_leverage_releases_margin_to_the_wallet(self) -> None:
        """10 @ 100,10x(占 100 保证金)→ 20x:目标变成 50,释放 50 回钱包。"""
        spec = make_spec()
        specs, marks = views(spec, "100")
        account = make_account(mode=MarginMode.ISOLATED, isolated_margin="100", balance="1000")

        result = set_leverage(account, spec, SYMBOL, 20, specs, marks)

        assert result.accepted
        new_position = result.account.positions[SYMBOL]
        assert new_position.isolated_margin == Decimal(50)
        assert result.account.wallet_balance == Decimal(1050)

    def test_lowering_leverage_pulls_margin_from_the_wallet(self) -> None:
        """10x(占 100)→ 5x:目标变成 200,从钱包再拉 100 过去。"""
        spec = make_spec()
        specs, marks = views(spec, "100")
        account = make_account(mode=MarginMode.ISOLATED, isolated_margin="100", balance="1000")

        result = set_leverage(account, spec, SYMBOL, 5, specs, marks)

        assert result.accepted
        new_position = result.account.positions[SYMBOL]
        assert new_position.isolated_margin == Decimal(200)
        assert result.account.wallet_balance == Decimal(900)

    def test_lowering_leverage_rejected_when_wallet_cannot_cover_the_top_up(self) -> None:
        """钱包只剩 50,降杠杆需要再拉 100 过去——现在 `isolated_margin`
        真的会被占用了,`available_margin` 的校验才第一次对逐仓有意义
        (改动前 `isolated_margin` 恒为 0,这条校验对逐仓账户从来没起过作用)。
        """
        spec = make_spec()
        specs, marks = views(spec, "100")
        account = make_account(
            mode=MarginMode.ISOLATED, isolated_margin="100", balance="50"
        )

        result = set_leverage(account, spec, SYMBOL, 5, specs, marks)

        assert not result.accepted
        assert "保证金不足" in (result.rejection or "")
        assert result.account is account

    def test_rejected_without_a_mark_price(self) -> None:
        spec = make_spec()
        account = make_account(mode=MarginMode.ISOLATED, isolated_margin="100")

        result = set_leverage(account, spec, SYMBOL, 20, {SYMBOL: spec}, {})

        assert not result.accepted
        assert "标记价" in (result.rejection or "")

    def test_does_not_affect_other_positions_isolated_margin(self) -> None:
        """逐仓的隔离性:调整一个仓位的杠杆不该动到另一个仓位的独立保证金。"""
        spec = make_spec()
        other = Position(
            symbol="ETH/USDT:USDT", qty=Decimal(5), entry_price=Decimal(50),
            leverage=10, isolated_margin=Decimal(25),
        )
        account = make_account(mode=MarginMode.ISOLATED, isolated_margin="100", balance="1000")
        account = replace(account, positions={**account.positions, "ETH/USDT:USDT": other})
        specs = {SYMBOL: spec, "ETH/USDT:USDT": spec}
        marks = {SYMBOL: Decimal(100), "ETH/USDT:USDT": Decimal(50)}

        result = set_leverage(account, spec, SYMBOL, 20, specs, marks)

        assert result.accepted
        assert result.account.positions["ETH/USDT:USDT"].isolated_margin == Decimal(25)


class TestMaintenanceMarginAgainstRealExchangeData:
    """**对账测试**:用 Gate.io 真实档位数据核对维持保证金。

    这是内核与交易所之间唯一的数值契约。档位数据取自 Task 5 录制的官方
    `risk_limit_tiers` 响应,不是手写的。
    """

    @staticmethod
    def _real_tiers(contract: str) -> tuple[MarginTier, ...]:
        raw = json.loads((FIXTURES / "gate_native_risk_limit_tiers.json").read_text())[contract]
        tiers: list[MarginTier] = []
        floor = Decimal(0)
        for row in sorted(raw, key=lambda r: int(r["tier"])):
            cap = Decimal(row["risk_limit"])
            tiers.append(
                MarginTier(
                    notional_floor=floor,
                    notional_cap=cap,
                    maintenance_margin_rate=Decimal(row["maintenance_rate"]),
                    maintenance_amount=Decimal(row["deduction"]),
                    max_leverage=int(Decimal(row["leverage_max"])),
                )
            )
            floor = cap
        return tuple(tiers)

    @pytest.mark.parametrize(
        ("contract", "notional_value", "expected"),
        [
            # Gate.io BTC 首档:500000 × 0.003 − 0 = 1500
            ("BTC_USDT", "500000", "1500"),
            # 次档:1000000 × 0.0035 − 250 = 3250
            ("BTC_USDT", "1000000", "3250"),
            # 2Z 首档:5000 × 0.01 − 0 = 50
            ("2Z_USDT", "5000", "50"),
            # 2Z 次档:7000 × 0.015 − 25 = 80
            ("2Z_USDT", "7000", "80"),
        ],
    )
    def test_matches_hand_computed_from_official_tiers(
        self, contract: str, notional_value: str, expected: str
    ) -> None:
        spec = make_spec(tiers=self._real_tiers(contract))
        # 用数量 = 名义、价格 = 1、乘数 = 1,让名义价值精确等于目标值。
        position = Position(
            symbol=SYMBOL,
            qty=Decimal(notional_value),
            entry_price=Decimal(1),
            leverage=10,
        )
        assert position_maintenance_margin(position, spec, Decimal(1)) == Decimal(expected)

    @pytest.mark.parametrize("contract", ["BTC_USDT", "ETH_USDT", "2Z_USDT"])
    def test_continuous_across_every_tier_boundary(self, contract: str) -> None:
        """在每个档位边界上,相邻两档的公式必须给出**完全相同**的值。

        这是速算额存在的全部理由:不连续意味着名义价值跨过边界的瞬间维持
        保证金跳变,强平价随之跳变。

        **必须在边界那一点上比较两档公式**,而不是取边界两侧的样本点相减——
        后者测到的差值里混着合法的斜率变化(两档费率本就不同),会把正确的
        实现误判成不连续。我第一次就是这么写错的:2Z 在 1,000,000 处费率从
        0.45 跳到 0.6,两侧各取 0.01 偏移,光斜率就贡献了 0.012 的差。
        """
        tiers = self._real_tiers(contract)

        for lower, upper in itertools.pairwise(tiers):
            boundary = lower.notional_cap
            from_lower = (
                boundary * lower.maintenance_margin_rate - lower.maintenance_amount
            )
            from_upper = (
                boundary * upper.maintenance_margin_rate - upper.maintenance_amount
            )
            assert from_lower == from_upper, (
                f"{contract} 在名义价值 {boundary} 处不连续: "
                f"下档给出 {from_lower},上档给出 {from_upper}"
            )

    @pytest.mark.parametrize("contract", ["BTC_USDT", "ETH_USDT", "2Z_USDT"])
    def test_monotonically_increasing_in_notional(self, contract: str) -> None:
        """维持保证金必须随名义价值单调不减。

        若某处递减,意味着"仓位开大反而更安全",强平逻辑会出现荒谬行为。
        """
        spec = make_spec(tiers=self._real_tiers(contract))
        previous = Decimal(-1)
        for notional_value in (Decimal(10) ** exponent for exponent in range(2, 9)):
            position = Position(
                symbol=SYMBOL,
                qty=notional_value,
                entry_price=Decimal(1),
                leverage=10,
            )
            current = position_maintenance_margin(position, spec, Decimal(1))
            assert current >= previous, f"{contract} 在 {notional_value} 处维持保证金递减"
            previous = current
