"""撮合内核全链路集成(Checkpoint 3)★最关键。

前面每个 Task 的测试都只覆盖自己那一层。这里补两件**只有跨层才测得到**的事:

1. **一整条手工推算的交易序列**,含加仓、减仓、杠杆调整、反手、穿仓,
   每一步的持仓/均价/已实现盈亏/钱包余额都在文档字符串里逐行算好。
   任何一层算错都会在某一步对不上。

2. **合约乘数在整条链路上的一致性**(下单校验 → 撮合 → 持仓 → 保证金)。
   Task 12 的 bug 正是"乘数在某一层被多乘了一次",而当时每一层单独看都
   自洽——只有把链路串起来对着**真实敞口**验才能发现。
"""

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import ClassVar

import pytest

from app.domain.enums import MarginMode, OrderSide, OrderType
from app.domain.instruments import MarginTier
from app.domain.market_data import Kline
from app.engine.account import (
    Account,
    equity,
    position_initial_margin,
    position_maintenance_margin,
    set_leverage,
)
from app.engine.liquidation import bankruptcy_price, liquidate
from app.engine.matching import match_order
from app.engine.orders import Order, validate_order
from app.engine.position import apply_fill, flat_position, notional
from app.engine.spec import InstrumentSpec

FIXTURES = Path(__file__).parent / "fixtures"
SYMBOL = "BTC/USDT:USDT"
T = datetime(2026, 8, 1, tzinfo=UTC)

TAKER = Decimal("0.00075")
MMR = Decimal("0.005")

SPEC = InstrumentSpec(
    symbol=SYMBOL,
    contract_size=Decimal("0.0001"),
    tick_size=Decimal("0.1"),
    qty_step=Decimal("0.0001"),
    min_qty=Decimal("0.0001"),
    min_notional=Decimal(0),
    max_leverage=100,
    margin_tiers=(
        MarginTier(
            notional_floor=Decimal(0),
            notional_cap=Decimal(50_000_000),
            maintenance_margin_rate=MMR,
            maintenance_amount=Decimal(0),
            max_leverage=100,
        ),
    ),
    funding_interval_hours=8,
    maker_fee=Decimal("-0.0001"),
    taker_fee=TAKER,
)


def market(side: OrderSide, qty: str) -> Order:
    return Order(symbol=SYMBOL, side=side, order_type=OrderType.MARKET, qty=Decimal(qty))


def bar_at(price: str) -> Kline:
    p = Decimal(price)
    return Kline(open_time=T, open=p, high=p, low=p, close=p)


def execute(account: Account, order: Order, price: str) -> Account:
    """走完整链路:校验 → 撮合 → 应用成交 → 结算手续费。

    刻意不做任何捷径——集成测试的价值就在于它走的是真实路径。
    """
    mark = Decimal(price)
    rejection = validate_order(order, SPEC, account, {SYMBOL: SPEC}, {SYMBOL: mark}, mark)
    assert rejection is None, f"订单被拒:{rejection}"

    result = match_order(order, SPEC, bar_at(price))
    assert result.filled, f"应当成交,实得 {result.status}"
    assert result.fill_price == mark

    position = account.position(SYMBOL) or flat_position(SYMBOL, 10)
    effect = apply_fill(position, result.filled_qty, result.fill_price)
    return account.__class__(
        wallet_balance=account.wallet_balance + effect.realized_pnl - result.fee,
        margin_mode=account.margin_mode,
        position_mode=account.position_mode,
        positions={**account.positions, SYMBOL: effect.position},
    )


class TestHandComputedFullSequence:
    """**一条手工推算的完整序列。** 合约乘数 0.0001,taker 0.075%,mmr 0.5%,全仓。

    起始:钱包 10000,无持仓,杠杆 10x。

    | 步 | 动作              | 持仓  | 均价  | 本步已实现 | 手续费  | 钱包       |
    |----|-------------------|-------|-------|-----------|---------|-----------|
    | 1  | 买 0.2 @ 50000    | +0.2  | 50000 |         0 |   7.500 |  9992.500 |
    | 2  | 买 0.2 @ 60000    | +0.4  | 55000 |         0 |   9.000 |  9983.500 |
    | 3  | 卖 0.1 @ 65000    | +0.3  | 55000 |     +1000 |   4.875 | 10978.625 |
    | 4  | 杠杆 10 → 4       | +0.3  | 55000 |         0 |       0 | 10978.625 |
    | 5  | 卖 0.5 @ 45000    | −0.2  | 45000 |     −3000 |  16.875 |  7961.750 |
    | 6  | 标记价 90000 强平 |     0 |     0 |     −9000 |  13.500 | −1051.750 |

    逐步算式:
      1. 费 = **本次成交量** 0.2×50000×0.00075 = 7.500
      2. 均价 (0.2×50000+0.2×60000)/0.4 = 55000;费 0.2×60000×0.00075 = 9.000
         —— 手续费按**本次成交**的名义价值算,不是按全仓名义。我第一遍手算时
         按全仓的 24000 算成了 18.00,断言立刻对不上;错的是手算,不是引擎。
      3. 已实现 (65000−55000)×0.1 = +1000;费 0.1×65000×0.00075 = 4.875
      4. 调杠杆本身不产生盈亏与费用,只改变保证金占用(0.3×65000/4 = 4875)
      5. 反手:先按原均价平 0.3(已实现 (45000−55000)×0.3 = −3000),
         再以成交价开空 0.2 @ 45000;费 0.5×45000×0.00075 = 16.875
      6. 空头 −0.2 @45000,标记价 90000 → 浮亏 9000 > 权益 7961.75 → 强平且穿仓
         费 0.2×90000×0.00075 = 13.500,余额 −1051.750
    """

    def test_full_sequence_matches_hand_computation(self) -> None:
        account = Account(
            wallet_balance=Decimal(10_000),
            margin_mode=MarginMode.CROSS,
            positions={},
        )

        # --- 1. 开仓 ---
        account = execute(account, market(OrderSide.BUY, "0.2"), "50000")
        assert account.positions[SYMBOL].qty == Decimal("0.2")
        assert account.positions[SYMBOL].entry_price == Decimal(50_000)
        assert account.wallet_balance == Decimal("9992.5")

        # --- 2. 加仓,均价按数量加权 ---
        account = execute(account, market(OrderSide.BUY, "0.2"), "60000")
        assert account.positions[SYMBOL].qty == Decimal("0.4")
        assert account.positions[SYMBOL].entry_price == Decimal(55_000)
        assert account.wallet_balance == Decimal("9983.5")

        # --- 3. 减仓,均价不变,按比例结转盈亏 ---
        account = execute(account, market(OrderSide.SELL, "0.1"), "65000")
        assert account.positions[SYMBOL].qty == Decimal("0.3")
        assert account.positions[SYMBOL].entry_price == Decimal(55_000), "减仓不改均价"
        assert account.positions[SYMBOL].realized_pnl == Decimal(1000)
        assert account.wallet_balance == Decimal("10978.625")

        # --- 4. 调杠杆(AD-5) ---
        marks = {SYMBOL: Decimal(65_000)}
        result = set_leverage(account, SPEC, SYMBOL, 4, {SYMBOL: SPEC}, marks)
        assert result.accepted, result.rejection
        assert result.change is not None
        assert (result.change.from_leverage, result.change.to_leverage) == (10, 4)
        account = result.account
        # 降杠杆抬高保证金占用:0.3×65000/4 = 4875
        assert position_initial_margin(
            account.positions[SYMBOL], SPEC, Decimal(65_000)
        ) == Decimal(4875)
        assert equity(account, {SYMBOL: SPEC}, marks) == Decimal("10978.625") + Decimal(3000)

        # --- 5. 反手 ---
        account = execute(account, market(OrderSide.SELL, "0.5"), "45000")
        position = account.positions[SYMBOL]
        assert position.qty == Decimal("-0.2"), "反手后应为空头"
        assert position.entry_price == Decimal(45_000), "反手后均价是成交价,不是混合价"
        assert position.leverage == 4, "反手不该重置杠杆"
        assert account.wallet_balance == Decimal("7961.75")

        # --- 6. 暴涨触发强平并穿仓 ---
        crash = {SYMBOL: Decimal(90_000)}
        bankruptcy = bankruptcy_price(position, account.wallet_balance)
        assert bankruptcy is not None
        assert Decimal(90_000) > bankruptcy, "标记价已越过破产价"

        liquidation = liquidate(account, {SYMBOL: SPEC}, crash)
        assert liquidation.triggered
        assert liquidation.events[0].is_bankrupt
        assert liquidation.is_bankrupt
        assert liquidation.account.wallet_balance == Decimal("-1051.75")
        assert liquidation.account.wallet_balance < 0, (
            "穿仓必须如实记为负余额,不能截断为 0(DESIGN.md §4.4)"
        )

    def test_sequence_is_reproducible(self) -> None:
        """同样的输入跑两遍必须完全一致 —— 内核无隐藏状态(AD-1)。"""
        self.test_full_sequence_matches_hand_computation()
        self.test_full_sequence_matches_hand_computation()


class TestContractSizeConsistencyAcrossTheChain:
    """**合约乘数在整条链路上只能出现在它该出现的地方。**

    Task 12 的 bug 是名义价值多乘了一次乘数,敞口差 10000 倍;当时每一层
    单独看都自洽。这里用三个乘数相差 5 个数量级的真实合约,把"下单量 →
    成交量 → 持仓量 → 名义价值 → 保证金"串起来,对着**现实敞口**验。
    """

    CASES: ClassVar[list[tuple[str, str, str, str, str, str]]] = [
        # (合约, 乘数, 步长, 下单量, 价格, 预期敞口)
        ("BTC", "0.0001", "0.0001", "0.1", "64000", "6400"),
        ("SOL", "1", "0.1", "50", "70", "3500"),
        ("DOGE", "10", "10", "10000", "0.2", "2000"),
    ]

    @staticmethod
    def _spec(contract_size: str, qty_step: str) -> InstrumentSpec:
        return InstrumentSpec(
            symbol=SYMBOL,
            contract_size=Decimal(contract_size),
            tick_size=Decimal("0.00001"),
            qty_step=Decimal(qty_step),
            min_qty=Decimal(qty_step),
            min_notional=Decimal(0),
            max_leverage=100,
            margin_tiers=SPEC.margin_tiers,
            funding_interval_hours=8,
            maker_fee=Decimal("-0.0001"),
            taker_fee=TAKER,
        )

    @pytest.mark.parametrize(("name", "cs", "step", "qty", "price", "exposure"), CASES)
    def test_exposure_survives_the_whole_chain(
        self, name: str, cs: str, step: str, qty: str, price: str, exposure: str
    ) -> None:
        """预期敞口是**现实世界的事实**,不是代码算出来的中间值。

        "0.1 个 BTC 在 64000 就是 6400 美元"这句话为真,与乘数是 0.0001
        还是 10 无关——这正是本测试要守住的东西。
        """
        spec = self._spec(cs, step)
        mark = Decimal(price)
        account = Account(wallet_balance=Decimal(1_000_000), margin_mode=MarginMode.CROSS)
        order = Order(
            symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.MARKET, qty=Decimal(qty)
        )

        # 下单校验
        assert validate_order(
            order, spec, account, {SYMBOL: spec}, {SYMBOL: mark}, mark
        ) is None

        # 撮合
        result = match_order(order, spec, bar_at(price))
        assert result.filled_qty == Decimal(qty), "成交量口径必须与下单量一致"

        # 持仓
        effect = apply_fill(flat_position(SYMBOL, 10), result.filled_qty, mark)
        assert effect.position.qty == Decimal(qty), "持仓量口径必须与成交量一致"

        # 名义价值 —— 对着现实敞口验
        assert notional(effect.position, mark) == Decimal(exposure), (
            f"{name} {qty} @ {price} 的敞口应为 {exposure} USDT"
        )

        # 保证金
        assert position_initial_margin(effect.position, spec, mark) == Decimal(exposure) / 10
        assert position_maintenance_margin(effect.position, spec, mark) == Decimal(
            exposure
        ) * MMR

        # 手续费同样按敞口计
        assert result.fee == Decimal(exposure) * TAKER

    @pytest.mark.parametrize(("name", "cs", "step", "qty", "price", "exposure"), CASES)
    def test_contract_count_is_an_integer_multiple_of_step(
        self, name: str, cs: str, step: str, qty: str, price: str, exposure: str
    ) -> None:
        """张数换算只在与交易所交换订单时才需要,且必须落在步长上。"""
        spec = self._spec(cs, step)
        contracts = Decimal(qty) / spec.contract_size
        assert (Decimal(qty) / spec.qty_step) % 1 == 0, f"{name} 下单量不在步长上"
        assert contracts > 0

    def test_real_specs_cover_five_orders_of_magnitude(self) -> None:
        """确认测试用的乘数跨度确实够大 —— 否则这组用例证明不了什么。"""
        raw = json.loads((FIXTURES / "gate_order_precision.json").read_text())
        sizes = {Decimal(r["contract_size"]) for r in raw.values()}
        assert min(sizes) <= Decimal("0.0001")
        assert max(sizes) >= Decimal(10_000)
