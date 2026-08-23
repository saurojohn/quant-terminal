"""调仓器(Task 18)★。

DESIGN.md §5.3 点名的四个坑各有一组用例:合约粒度取整、最小下单量、
保证金不足缩减、**先减后加的顺序**。最后一个坑最隐蔽——它只在保证金紧张时
才发作,而最终状态明明是合法的,所以有专门一组构造"顺序错了就爆"的场景。

用**Gate.io 真实合约乘数**(BTC 每张 0.0001、SOL 每张 1、DOGE 每张 10)
验证小资金账户下的权重达成偏差,而不是自己编一个好看的乘数。
"""

import json
from decimal import Decimal
from pathlib import Path

import pytest

from app.backtest.rebalancer import plan_rebalance
from app.domain.enums import MarginMode, OrderSide, OrderType, TimeInForce
from app.domain.instruments import MarginTier
from app.engine.account import (
    Account,
    available_margin,
    would_be_liquidated,
)
from app.engine.position import Position
from app.engine.spec import InstrumentSpec

FIXTURES = Path(__file__).parent / "fixtures"
BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"
SOL = "SOL/USDT:USDT"


def real_precision() -> dict[str, dict[str, str]]:
    """Task 15 录制的 889 个合约的真实下单精度参数。"""
    return json.loads((FIXTURES / "gate_order_precision.json").read_text())


def spec(
    symbol: str = BTC,
    contract_size: str = "0.0001",
    qty_step: str = "0.0001",
    min_qty: str = "0.0001",
    min_notional: str = "0",
    max_leverage: int = 100,
) -> InstrumentSpec:
    return InstrumentSpec(
        symbol=symbol,
        contract_size=Decimal(contract_size),
        tick_size=Decimal("0.01"),
        qty_step=Decimal(qty_step),
        min_qty=Decimal(min_qty),
        min_notional=Decimal(min_notional),
        max_leverage=max_leverage,
        margin_tiers=(
            MarginTier(
                notional_floor=Decimal(0),
                notional_cap=Decimal(50_000_000),
                maintenance_margin_rate=Decimal("0.005"),
                maintenance_amount=Decimal(0),
                max_leverage=max_leverage,
            ),
        ),
        funding_interval_hours=8,
        maker_fee=Decimal(0),
        taker_fee=Decimal("0.00075"),
    )


#: 各标的的基准标记价。持仓的**开仓价默认等于标记价**——否则夹具会凭空
#: 带上巨额浮亏。第一版把所有标的的开仓价都写成 60000,ETH 在 3000 的标记价
#: 下于是背着 −114,000 的浮亏,权益直接变负,四个用例一起失败。
#: 那是夹具的问题,不是调仓器的问题。
MARKS = {BTC: Decimal(50000), ETH: Decimal(3000), SOL: Decimal(70)}


def account(wallet: str = "100000", **positions: str) -> Account:
    """构造账户。持仓的开仓价取该标的的基准标记价,即**初始浮盈为零**。

    想测浮盈浮亏的影响就显式传不同的 marks 给 `plan_rebalance`,而不是让
    夹具本身偷偷带一份巨额浮亏。
    """
    return Account(
        wallet_balance=Decimal(wallet),
        margin_mode=MarginMode.CROSS,
        positions={
            symbol: Position(
                symbol=symbol,
                qty=Decimal(qty),
                entry_price=MARKS.get(symbol, Decimal(50000)),
                leverage=10,
            )
            for symbol, qty in positions.items()
        },
    )


# ----------------------------------------------------------------------


class TestWeightToQuantity:
    def test_converts_weight_to_signed_quantity(self) -> None:
        """权重 0.5、权益 10 万、1 倍杠杆、价格 5 万 → 名义 5 万 → 1 BTC。"""
        plan = plan_rebalance(
            {BTC: Decimal("0.5")},
            account(wallet="100000"),
            {BTC: spec()},
            {BTC: Decimal(50000)},
        )
        assert len(plan.orders) == 1
        assert plan.orders[0].side.value == "buy"
        assert plan.orders[0].qty == Decimal(1)

    def test_negative_weight_opens_a_short(self) -> None:
        plan = plan_rebalance(
            {BTC: Decimal("-0.5")},
            account(wallet="100000"),
            {BTC: spec()},
            {BTC: Decimal(50000)},
        )
        assert plan.orders[0].side.value == "sell"
        assert plan.orders[0].qty == Decimal(1)

    def test_leverage_scales_the_budget(self) -> None:
        """3 倍杠杆下同样的权重对应 3 倍敞口。"""
        plan = plan_rebalance(
            {BTC: Decimal("0.5")},
            account(wallet="100000"),
            {BTC: spec()},
            {BTC: Decimal(50000)},
            leverage=Decimal(3),
        )
        assert plan.orders[0].qty == Decimal(3)

    def test_symbol_absent_from_targets_is_closed_out(self) -> None:
        """**目标权重是完整的状态描述,不是增量指令。**

        没写进 targets 的持仓会被平掉。这一点容易误用,所以单独测住:
        想保留某个仓位就必须把它写进去。
        """
        plan = plan_rebalance(
            {ETH: Decimal("0.5")},
            account(wallet="100000", **{BTC: "1"}),
            {BTC: spec(), ETH: spec(ETH)},
            {BTC: Decimal(50000), ETH: Decimal(3000)},
        )
        btc_orders = [o for o in plan.orders if o.symbol == BTC]
        assert len(btc_orders) == 1
        assert btc_orders[0].side.value == "sell"
        assert btc_orders[0].qty == Decimal(1)


class TestRoundingTowardZero:
    """**取整必须朝零,不是向下。** 向下取整会放大空头敞口。"""

    def test_long_rounds_down_in_magnitude(self) -> None:
        # 权益 10 万 × 0.5 / 33333 = 1.50001…,步长 0.5 → 1.5
        plan = plan_rebalance(
            {BTC: Decimal("0.5")},
            account(wallet="100000"),
            {BTC: spec(qty_step="0.5", min_qty="0.5")},
            {BTC: Decimal(33333)},
        )
        assert plan.orders[0].qty == Decimal("1.5")

    def test_short_rounds_toward_zero_not_further_negative(self) -> None:
        """**这是本组的关键用例。**

        目标 −1.50001 手。向下取整(floor)会得到 −2,把空头敞口**放大**;
        朝零取整得到 −1.5。调仓永远只能朝"更小的敞口"取整。
        """
        plan = plan_rebalance(
            {BTC: Decimal("-0.5")},
            account(wallet="100000"),
            {BTC: spec(qty_step="0.5", min_qty="0.5")},
            {BTC: Decimal(33333)},
        )
        assert plan.orders[0].side.value == "sell"
        assert plan.orders[0].qty == Decimal("1.5"), (
            "朝零取整应得 1.5 手空头;若得到 2 就是用了 floor,空头敞口被放大"
        )

    def test_rounding_never_exceeds_the_target_exposure(self) -> None:
        """把这条原则本身写成断言,覆盖多空两侧。"""
        for weight in (Decimal("0.37"), Decimal("-0.37")):
            plan = plan_rebalance(
                {BTC: weight},
                account(wallet="100000"),
                {BTC: spec(qty_step="0.25", min_qty="0.25")},
                {BTC: Decimal(41111)},
            )
            achieved = plan.achieved_weights[BTC]
            assert abs(achieved) <= abs(weight), (
                f"目标 {weight} 实得 {achieved} —— 取整放大了敞口"
            )


class TestMinimumThresholds:
    def test_target_below_min_qty_is_skipped_and_recorded(self) -> None:
        """够不着的目标要**记录偏差**,不能悄悄按 0 处理。"""
        # 权重 0.5(远超变化阈值,所以会走到 min_qty 检查),但 1000 USDT
        # 的账户在 60000 的价格上只买得起 0.0083 手,低于 1 手的最小下单量。
        plan = plan_rebalance(
            {BTC: Decimal("0.5")},
            account(wallet="1000"),
            {BTC: spec(min_qty="1", qty_step="1")},
            {BTC: Decimal(60000)},
        )
        assert plan.orders == []
        assert len(plan.skipped) == 1
        assert "够不着" in plan.skipped[0].reason
        assert plan.skipped[0].target_weight == Decimal("0.5")

    def test_delta_below_min_qty_is_skipped(self) -> None:
        """已有仓位、但增量太小下不出去 —— 同样要留痕。"""
        plan = plan_rebalance(
            {BTC: Decimal("0.51")},
            account(wallet="100000", **{BTC: "1"}),
            {BTC: spec(min_qty="0.5", qty_step="0.01")},
            {BTC: Decimal(50000)},
        )
        assert plan.orders == []
        assert plan.skipped and "最小下单量" in plan.skipped[0].reason

    def test_below_min_notional_is_skipped(self) -> None:
        # 权重 0.05 → 名义 5000,低于 10000 的最小名义价值;
        # 而 0.05 的权重变化本身是超过阈值的,所以确实走到了这个检查。
        plan = plan_rebalance(
            {BTC: Decimal("0.05")},
            account(wallet="100000"),
            {BTC: spec(min_notional="10000")},
            {BTC: Decimal(50000)},
        )
        assert plan.orders == []
        assert plan.skipped and "名义价值" in plan.skipped[0].reason

    def test_missing_spec_or_mark_is_recorded(self) -> None:
        plan = plan_rebalance(
            {BTC: Decimal("0.5")}, account(), {}, {}
        )
        assert plan.orders == []
        assert plan.skipped and "缺少合约规格" in plan.skipped[0].reason


class TestMinWeightChangeFilter:
    def test_tiny_weight_change_produces_no_order(self) -> None:
        """避免为了 0.1% 的偏差付一次手续费。"""
        # 当前 1 BTC @50000 = 名义 5 万 / 预算 10 万 = 权重 0.5
        plan = plan_rebalance(
            {BTC: Decimal("0.502")},
            account(wallet="100000", **{BTC: "1"}),
            {BTC: spec()},
            {BTC: Decimal(50000)},
        )
        assert plan.orders == []

    def test_change_above_threshold_produces_an_order(self) -> None:
        plan = plan_rebalance(
            {BTC: Decimal("0.6")},
            account(wallet="100000", **{BTC: "1"}),
            {BTC: spec()},
            {BTC: Decimal(50000)},
        )
        assert len(plan.orders) == 1

    def test_threshold_is_configurable(self) -> None:
        plan = plan_rebalance(
            {BTC: Decimal("0.502")},
            account(wallet="100000", **{BTC: "1"}),
            {BTC: spec()},
            {BTC: Decimal(50000)},
            min_weight_change=Decimal("0.0001"),
        )
        assert len(plan.orders) == 1


class TestReduceBeforeIncrease:
    """**先减后加。** 顺序错了会在中途保证金不足,而最终状态明明合法。"""

    def _plan(self):  # type: ignore[no-untyped-def]
        # 当前:BTC 满仓;目标:换成 ETH 满仓 —— 必须先平 BTC 才有钱买 ETH
        return plan_rebalance(
            {ETH: Decimal("0.9")},
            account(wallet="10000", **{BTC: "1"}),
            {BTC: spec(), ETH: spec(ETH)},
            {BTC: Decimal(50000), ETH: Decimal(3000)},
            leverage=Decimal(5),
        )

    def test_reductions_come_first_in_the_order_list(self) -> None:
        plan = self._plan()
        symbols = [o.symbol for o in plan.orders]

        assert BTC in symbols and ETH in symbols
        assert symbols.index(BTC) < symbols.index(ETH), (
            "必须先平掉 BTC 释放保证金,再买 ETH;顺序反了会在中途保证金不足"
        )

    def test_increase_is_sized_against_margin_freed_by_reductions(self) -> None:
        """加仓额度按**减仓之后**的可用保证金计算。

        若按减仓**之前**的可用保证金计算,轮动策略几乎永远换不动仓——
        钱都压在旧仓位上。这是"先减后加"真正的用处。
        """
        plan = self._plan()
        eth_orders = [o for o in plan.orders if o.symbol == ETH]
        assert eth_orders, "平掉 BTC 释放的保证金应当足以买入 ETH"
        assert eth_orders[0].qty > 0

    def test_short_reduction_is_classified_as_releasing(self) -> None:
        """空头减仓的 delta 是**正数**——按 delta 符号分类会把它错当成加仓。"""
        plan = plan_rebalance(
            {BTC: Decimal("-0.2"), ETH: Decimal("0.5")},
            account(wallet="100000", **{BTC: "-1"}),
            {BTC: spec(), ETH: spec(ETH)},
            {BTC: Decimal(50000), ETH: Decimal(3000)},
        )
        symbols = [o.symbol for o in plan.orders]
        assert symbols.index(BTC) < symbols.index(ETH), "空头减仓也应排在加仓之前"


class TestMarginConstraint:
    def test_scales_down_proportionally_when_margin_is_short(self) -> None:
        """**按比例缩减,而不是砍掉其中几个。**

        按比例保住了组合的相对形状——轮动策略要的是"这几个标的按这个比例
        持有";砍掉一个会让实际组合变成策略从未打算持有的东西。
        """
        plan = plan_rebalance(
            {BTC: Decimal(5), ETH: Decimal(5)},  # 远超保证金能力
            account(wallet="10000"),
            {BTC: spec(), ETH: spec(ETH)},
            {BTC: Decimal(50000), ETH: Decimal(3000)},
        )
        assert plan.scaled_down is not None
        assert plan.scaled_down < 1
        # 两个标的都还在,只是都欠配
        assert {o.symbol for o in plan.orders} == {BTC, ETH}

    def test_scaled_plan_stays_within_available_margin(self) -> None:
        acct = account(wallet="10000")
        specs = {BTC: spec(), ETH: spec(ETH)}
        marks = {BTC: Decimal(50000), ETH: Decimal(3000)}
        plan = plan_rebalance({BTC: Decimal(5), ETH: Decimal(5)}, acct, specs, marks)

        required = sum(
            (o.qty * marks[o.symbol] / 100 for o in plan.orders), Decimal(0)
        )
        assert required <= available_margin(acct, specs, marks)

    def test_reserves_a_margin_buffer(self) -> None:
        """**不把保证金用到 100%。** 成交在下一根开盘价,与决策时的价格必有
        偏差,吃满保证金会把一次正常波动变成强平。"""
        acct = account(wallet="10000")
        specs, marks = {BTC: spec()}, {BTC: Decimal(50000)}

        greedy = plan_rebalance(
            {BTC: Decimal(100)}, acct, specs, marks, margin_buffer=Decimal(0)
        )
        careful = plan_rebalance(
            {BTC: Decimal(100)}, acct, specs, marks, margin_buffer=Decimal("0.5")
        )
        assert careful.orders[0].qty < greedy.orders[0].qty

    def test_records_symbols_dropped_by_scaling(self) -> None:
        """缩减后低于最小下单量的标的要留痕,不能悄悄消失。"""
        plan = plan_rebalance(
            {BTC: Decimal(50), ETH: Decimal(50)},
            account(wallet="1000"),
            {BTC: spec(min_qty="1"), ETH: spec(ETH, min_qty="1")},
            {BTC: Decimal(50000), ETH: Decimal(3000)},
        )
        assert plan.skipped, "被缩减到下不出去的标的必须记录"
        assert any("保证金不足" in s.reason for s in plan.skipped)

    def test_non_positive_equity_produces_no_orders(self) -> None:
        broke = Account(wallet_balance=Decimal(0), margin_mode=MarginMode.CROSS)
        plan = plan_rebalance(
            {BTC: Decimal("0.5")}, broke, {BTC: spec()}, {BTC: Decimal(50000)}
        )
        assert plan.orders == []
        assert plan.skipped and "权益非正" in plan.skipped[0].reason


class TestNoAccidentalLiquidation:
    """验收标准:构造保证金紧张场景,断言调仓过程中不会触发意外强平。"""

    def test_account_is_not_liquidatable_after_applying_the_plan(self) -> None:
        from dataclasses import replace

        acct = account(wallet="10000", **{BTC: "1"})
        specs = {BTC: spec(), ETH: spec(ETH)}
        marks = {BTC: Decimal(50000), ETH: Decimal(3000)}

        plan = plan_rebalance(
            {ETH: Decimal("0.9")}, acct, specs, marks, leverage=Decimal(5)
        )

        # 把计划**按序**应用到账户上,每一步之后都检查
        current = acct
        for order in plan.orders:
            signed = order.qty if order.side.value == "buy" else -order.qty
            position = current.position(order.symbol)
            new_qty = (position.qty if position else Decimal(0)) + signed
            base = position or Position(
                symbol=order.symbol, qty=Decimal(0),
                entry_price=marks[order.symbol], leverage=10,
            )
            current = current.with_position(replace(base, qty=new_qty))

            assert not would_be_liquidated(current, specs, marks), (
                f"应用 {order.symbol} 的订单后账户进入强平状态 —— 调仓顺序有问题"
            )

    def test_order_sequence_matters_reversing_it_is_worse(self) -> None:
        """**反证:把顺序倒过来,保证金占用在中途会更高。**

        这条用例存在的意义是证明"先减后加"不是装饰——倒过来做,中途的
        保证金占用峰值确实更高。
        """
        from dataclasses import replace

        acct = account(wallet="10000", **{BTC: "1"})
        specs = {BTC: spec(), ETH: spec(ETH)}
        marks = {BTC: Decimal(50000), ETH: Decimal(3000)}
        plan = plan_rebalance(
            {ETH: Decimal("0.9")}, acct, specs, marks, leverage=Decimal(5)
        )

        def peak_usage(orders) -> Decimal:  # type: ignore[no-untyped-def]
            current, worst = acct, Decimal(0)
            for order in orders:
                signed = order.qty if order.side.value == "buy" else -order.qty
                position = current.position(order.symbol)
                base = position or Position(
                    symbol=order.symbol, qty=Decimal(0),
                    entry_price=marks[order.symbol], leverage=10,
                )
                current = current.with_position(
                    replace(base, qty=(position.qty if position else Decimal(0)) + signed)
                )
                free = available_margin(current, specs, marks)
                worst = min(worst, free) if worst else free
            return worst

        assert peak_usage(plan.orders) >= peak_usage(list(reversed(plan.orders))), (
            "先减后加的中途可用保证金应当不低于倒序执行 —— 否则排序没起作用"
        )


class TestRealContractSizes:
    """用 Gate.io **真实**合约参数验证小资金账户下的权重达成偏差。"""

    @staticmethod
    def _spec_from_fixture(name: str, symbol: str) -> InstrumentSpec:
        row = real_precision()[name]
        return spec(
            symbol=symbol,
            contract_size=row["contract_size"],
            qty_step=row["qty_step"],
            min_qty=row["min_qty"],
            min_notional=row["min_notional"],
        )

    @pytest.mark.parametrize(
        ("name", "symbol", "mark"),
        [("BTC_USDT", BTC, "64000"), ("SOL_USDT", SOL, "70"), ("DOGE_USDT", "DOGE/USDT:USDT", "0.2")],
    )
    def test_deviation_is_small_on_a_modest_account(
        self, name: str, symbol: str, mark: str
    ) -> None:
        """1 万 USDT 的账户、目标权重 0.5,三个乘数差 5 个数量级的合约,
        权重偏差都应在 1% 以内。"""
        instrument = self._spec_from_fixture(name, symbol)
        plan = plan_rebalance(
            {symbol: Decimal("0.5")},
            account(wallet="10000"),
            {symbol: instrument},
            {symbol: Decimal(mark)},
        )
        assert abs(plan.deviation(symbol)) < Decimal("0.01"), (
            f"{symbol}(乘数 {instrument.contract_size},步长 {instrument.qty_step})"
            f" 的权重偏差 {plan.deviation(symbol)} 超过 1%"
        )

    def test_tiny_account_on_a_coarse_contract_reports_large_deviation(self) -> None:
        """**反面**:小资金 + 粗粒度合约,偏差必然大,而且必须被如实报告。

        这不是 bug,是合约粒度的物理限制。危险的是**不报告**它——策略以为
        自己是 50% 仓位,实际可能是 0% 或 100%。
        """
        coarse = spec(symbol=SOL, contract_size="1", qty_step="1", min_qty="1")
        plan = plan_rebalance(
            {SOL: Decimal("0.5")},
            account(wallet="200"),
            {SOL: coarse},
            {SOL: Decimal(70)},
        )
        # 目标 100 USDT / 70 = 1.43 手 → 取整成 1 手 = 70 USDT = 权重 0.35
        assert plan.achieved_weights[SOL] == Decimal("0.35")
        assert abs(plan.deviation(SOL)) == Decimal("0.15")

    def test_buffer_not_granularity_dominates_deviation_on_large_accounts(self) -> None:
        """**把"2% 偏差从哪来"这件事钉成不变量。**

        实测发现权重五等分(合计 1.0)时,大账户的偏差恒为 2.0% 且不随资金
        增大而收敛 —— 那不是精度损失,是**保证金缓冲的直接后果**:
        权重合计 1.0 × 杠杆 1 需要占满全部保证金,被 10% 的缓冲按 0.9 缩减,
        于是每个 20% 变成 18%。

        两个误差源的标度方向相反:粒度误差随账户增大而收敛到 0,缓冲误差
        恒定。把它们分开断言,免得日后有人看到 2% 就去"修"精度。
        """
        specs = {BTC: spec(), ETH: spec(ETH)}
        marks = {BTC: Decimal(50000), ETH: Decimal(3000)}
        targets = {BTC: Decimal("0.5"), ETH: Decimal("0.5")}
        big = account(wallet="1000000")

        with_buffer = plan_rebalance(targets, big, specs, marks)
        without = plan_rebalance(targets, big, specs, marks, margin_buffer=Decimal(0))

        # 缓冲=0 时,大账户上粒度误差可以忽略
        assert without.max_deviation < Decimal("0.0001")
        # 缓冲=10% 时,偏差 ≈ 权重 × 缓冲 = 0.5 × 0.1 = 0.05
        assert with_buffer.max_deviation == pytest.approx(Decimal("0.05"), abs=Decimal("0.001"))
        assert with_buffer.scaled_down is not None
        assert with_buffer.scaled_down == pytest.approx(Decimal("0.9"), abs=Decimal("0.001"))

    def test_granularity_error_shrinks_as_the_account_grows(self) -> None:
        """粒度误差**随账户增大而单调收敛**——与缓冲误差恰好相反。"""
        specs = {SOL: spec(SOL, contract_size="1", qty_step="0.1", min_qty="0.1")}
        marks = {SOL: Decimal(73)}
        targets = {SOL: Decimal("0.5")}

        deviations = [
            abs(
                plan_rebalance(
                    targets, account(wallet=w), specs, marks, margin_buffer=Decimal(0)
                ).deviation(SOL)
            )
            for w in ("1000", "10000", "100000", "1000000")
        ]
        assert deviations == sorted(deviations, reverse=True), (
            f"粒度误差应随资金增大而收敛,实得 {deviations}"
        )

    def test_deviation_is_reported_for_every_target(self) -> None:
        plan = plan_rebalance(
            {BTC: Decimal("0.3"), ETH: Decimal("0.3")},
            account(wallet="100000"),
            {BTC: spec(), ETH: spec(ETH)},
            {BTC: Decimal(50000), ETH: Decimal(3000)},
        )
        assert set(plan.achieved_weights) >= {BTC, ETH}
        assert plan.max_deviation < Decimal("0.01")


class TestDeterminism:
    def test_same_input_produces_the_same_plan(self) -> None:
        """调仓必须可复现——订单顺序不能依赖字典迭代顺序。"""
        args = (
            {BTC: Decimal("0.3"), ETH: Decimal("0.3"), SOL: Decimal("0.3")},
            account(wallet="100000", **{BTC: "1"}),
            {BTC: spec(), ETH: spec(ETH), SOL: spec(SOL)},
            {BTC: Decimal(50000), ETH: Decimal(3000), SOL: Decimal(70)},
        )
        first = [(o.symbol, o.side, o.qty) for o in plan_rebalance(*args).orders]
        second = [(o.symbol, o.side, o.qty) for o in plan_rebalance(*args).orders]
        assert first == second

    def test_empty_targets_closes_everything(self) -> None:
        plan = plan_rebalance(
            {},
            account(wallet="100000", **{BTC: "1", ETH: "2"}),
            {BTC: spec(), ETH: spec(ETH)},
            {BTC: Decimal(50000), ETH: Decimal(3000)},
        )
        assert {o.symbol for o in plan.orders} == {BTC, ETH}
        assert all(o.side.value == "sell" for o in plan.orders)


class TestMakerOffset:
    """挂单调仓。**默认关着**——`maker_offset_bps=None` 时与这个参数加入
    之前逐字节等价。"""

    def test_default_still_emits_market_orders(self) -> None:
        plan = plan_rebalance({BTC: Decimal("0.5")}, account(), {BTC: spec()}, MARKS)
        assert plan.orders
        assert all(o.order_type is OrderType.MARKET for o in plan.orders)
        assert all(o.price is None for o in plan.orders)

    def test_an_offset_emits_post_only_limits(self) -> None:
        plan = plan_rebalance(
            {BTC: Decimal("0.5")}, account(), {BTC: spec()}, MARKS,
            maker_offset_bps=Decimal(5),
        )
        assert plan.orders
        for order in plan.orders:
            assert order.order_type is OrderType.LIMIT
            assert order.time_in_force is TimeInForce.POST_ONLY

    def test_a_buy_rests_below_the_mark(self) -> None:
        """**挂在能立即成交的一侧就变成吃单了**,手续费从返佣变成成本,
        整件事的意义随之消失。"""
        plan = plan_rebalance(
            {BTC: Decimal("0.5")}, account(), {BTC: spec()}, MARKS,
            maker_offset_bps=Decimal(10),
        )
        buys = [o for o in plan.orders if o.side is OrderSide.BUY]
        assert buys
        for order in buys:
            assert order.price is not None
            assert order.price < MARKS[BTC]

    def test_a_sell_rests_above_the_mark(self) -> None:
        plan = plan_rebalance(
            {}, account(**{BTC: "1"}), {BTC: spec()}, MARKS,
            maker_offset_bps=Decimal(10),
        )
        sells = [o for o in plan.orders if o.side is OrderSide.SELL]
        assert sells
        for order in sells:
            assert order.price is not None
            assert order.price > MARKS[BTC]

    def test_the_offset_scales_the_distance(self) -> None:
        near = plan_rebalance(
            {BTC: Decimal("0.5")}, account(), {BTC: spec()}, MARKS,
            maker_offset_bps=Decimal(1),
        ).orders[0]
        far = plan_rebalance(
            {BTC: Decimal("0.5")}, account(), {BTC: spec()}, MARKS,
            maker_offset_bps=Decimal(50),
        ).orders[0]
        assert near.price is not None and far.price is not None
        # 偏移越大挂得越远——越不容易成交,但也越不容易变成吃单。
        assert far.price < near.price < MARKS[BTC]

    def test_prices_land_on_the_tick_grid(self) -> None:
        """交易所会直接拒绝不符合 tick 的价格。"""
        plan = plan_rebalance(
            {BTC: Decimal("0.5")}, account(), {BTC: spec()}, MARKS,
            maker_offset_bps=Decimal("3.7"),
        )
        tick = spec().tick_size
        for order in plan.orders:
            assert order.price is not None
            assert order.price % tick == 0

    def test_a_zero_offset_is_not_the_same_as_disabled(self) -> None:
        """`None` = 走市价;`0` = 挂在标记价上。后者是一个真实的策略立场
        (最激进的挂单位置),不是"没设置"。"""
        plan = plan_rebalance(
            {BTC: Decimal("0.5")}, account(), {BTC: spec()}, MARKS,
            maker_offset_bps=Decimal(0),
        )
        assert plan.orders[0].order_type is OrderType.LIMIT
        assert plan.orders[0].price == MARKS[BTC]

    def test_quantities_are_identical_to_market_mode(self) -> None:
        """挂单只改价格与订单类型,**不该改变下多少**——数量取整、最小
        下单量、保证金缩减那几条逻辑一步都没动。"""
        common = ({BTC: Decimal("0.5")}, account(), {BTC: spec()}, MARKS)
        market = plan_rebalance(*common)
        maker = plan_rebalance(*common, maker_offset_bps=Decimal(5))
        assert [(o.symbol, o.side, o.qty) for o in market.orders] == [
            (o.symbol, o.side, o.qty) for o in maker.orders
        ]
        assert market.achieved_weights == maker.achieved_weights
