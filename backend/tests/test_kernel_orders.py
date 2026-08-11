"""下单校验与精度取整(Task 15a)。

**本文件最重要的一组用例是 `TestDecimalContracts`。** 任务计划里写着
"下单数量必须换算为整数张",实测证明这条规则对 15 个合约是错的,而那 15 个
里有 ETH、SOL、XRP、TRX、PEPE。按计划实现会把这些标的的合法订单全部拒掉。
用例直接建立在真实合约参数上,防止有人"照着计划"把它改回去。
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import ClassVar

import pytest

from app.domain.enums import MarginMode, OrderSide, OrderType, TimeInForce
from app.domain.instruments import MarginTier
from app.engine.account import Account
from app.engine.orders import (
    Order,
    Rejection,
    is_valid_qty,
    round_price,
    round_qty,
    validate_order,
)
from app.engine.position import Position
from app.engine.spec import InstrumentSpec

FIXTURES = Path(__file__).parent / "fixtures"
SYMBOL = "BTC/USDT:USDT"

TIERS = (
    MarginTier(
        notional_floor=Decimal(0),
        notional_cap=Decimal(1_000_000),
        maintenance_margin_rate=Decimal("0.005"),
        maintenance_amount=Decimal(0),
        max_leverage=100,
    ),
)


def make_spec(
    contract_size: str = "0.0001",
    qty_step: str = "0.0001",
    min_qty: str = "0.0001",
    tick_size: str = "0.1",
    min_notional: str = "0",
) -> InstrumentSpec:
    return InstrumentSpec(
        symbol=SYMBOL,
        contract_size=Decimal(contract_size),
        tick_size=Decimal(tick_size),
        qty_step=Decimal(qty_step),
        min_qty=Decimal(min_qty),
        min_notional=Decimal(min_notional),
        max_leverage=100,
        margin_tiers=TIERS,
        funding_interval_hours=8,
        maker_fee=Decimal("-0.0001"),
        taker_fee=Decimal("0.00075"),
    )


def make_account(wallet: str = "100000", qty: str = "0", leverage: int = 10) -> Account:
    positions = {}
    if Decimal(qty) != 0:
        positions[SYMBOL] = Position(
            symbol=SYMBOL, qty=Decimal(qty), entry_price=Decimal(60000), leverage=leverage
        )
    return Account(
        wallet_balance=Decimal(wallet), margin_mode=MarginMode.CROSS, positions=positions
    )


def check(
    order: Order,
    spec: InstrumentSpec | None = None,
    account: Account | None = None,
    price: str = "60000",
) -> Rejection | None:
    spec = spec or make_spec()
    account = account or make_account()
    return validate_order(
        order, spec, account, {SYMBOL: spec}, {SYMBOL: Decimal(60000)}, Decimal(price)
    )


def buy(qty: str = "0.001", **kw: object) -> Order:
    return Order(symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.MARKET,
                 qty=Decimal(qty), **kw)  # type: ignore[arg-type]


# ----------------------------------------------------------------------


class TestDecimalContracts:
    """**"必须是整数张"这条规则是错的。** 用真实合约参数守住这个结论。

    实测 Gate.io 889 个 USDT 永续中,15 个开启了 `enable_decimal`,允许
    **0.1 张**粒度。适配器已把两种情况折进 `qty_step`,所以内核的判据是
    "qty 是 qty_step 的整数倍",而不是"qty / contract_size 是整数"。
    """

    DECIMAL_CONTRACTS: ClassVar[frozenset[str]] = frozenset({
        "ETH_USDT", "SOL_USDT", "XRP_USDT", "TRX_USDT", "PEPE_USDT",
        "ARIA_USDT", "ESPORTS_USDT", "JDON_USDT", "LAB_USDT", "M_USDT",
        "RAVE_USDT", "RIVER_USDT", "SIREN_USDT", "SOXS_USDT", "UB_USDT",
    })

    def test_eth_half_contract_is_valid(self) -> None:
        """ETH:contract_size 0.01,但 qty_step 0.001 —— 0.1 张是合法的。

        若按"整数张"校验,0.001 ETH = 0.1 张会被拒——而这正是 ETH 的
        **最小下单量**,等于禁掉整个合约。
        """
        eth = make_spec(contract_size="0.01", qty_step="0.001", min_qty="0.001")
        assert is_valid_qty(Decimal("0.001"), eth)
        assert Decimal("0.001") / eth.contract_size == Decimal("0.1"), "确实是 0.1 张"

    def test_sol_tenth_contract_is_valid(self) -> None:
        """SOL:contract_size 1,qty_step 0.1 —— 同样是 0.1 张。"""
        sol = make_spec(contract_size="1", qty_step="0.1", min_qty="0.1")
        assert is_valid_qty(Decimal("0.1"), sol)
        assert is_valid_qty(Decimal("2.3"), sol)

    def test_sub_step_quantity_still_rejected(self) -> None:
        """放宽到 0.1 张不等于放弃校验:比 qty_step 更细的量仍要拒。"""
        sol = make_spec(contract_size="1", qty_step="0.1", min_qty="0.1")
        assert not is_valid_qty(Decimal("0.15"), sol)

    def test_normal_contract_still_requires_whole_contracts(self) -> None:
        """普通合约 qty_step == contract_size,整数张的约束自动成立。"""
        btc = make_spec(contract_size="0.0001", qty_step="0.0001")
        assert is_valid_qty(Decimal("0.0002"), btc)
        assert not is_valid_qty(Decimal("0.00015"), btc)

    def test_real_fixture_confirms_two_granularity_regimes(self) -> None:
        """直接对录制的全市场 fixture 断言,而不是对我造的 spec 断言。"""
        raw = json.loads((FIXTURES / "gate_order_precision.json").read_text())
        ratios = {name: Decimal(r["qty_step"]) / Decimal(r["contract_size"])
                  for name, r in raw.items()}

        decimal_contracts = {n for n, ratio in ratios.items() if ratio != 1}
        assert decimal_contracts == self.DECIMAL_CONTRACTS, (
            "允许分数张的合约名单变了 —— 若新增合约,校验逻辑需复核"
        )
        assert set(ratios.values()) == {Decimal(1), Decimal("0.1")}, (
            "只应存在两种粒度:整张与 0.1 张"
        )

    def test_every_real_contract_min_qty_is_a_multiple_of_step(self) -> None:
        """最小下单量本身必须是合法数量 —— 否则最小单永远下不出去。"""
        raw = json.loads((FIXTURES / "gate_order_precision.json").read_text())
        for name, r in raw.items():
            step, min_qty = Decimal(r["qty_step"]), Decimal(r["min_qty"])
            assert (min_qty / step) % 1 == 0, f"{name} 的 min_qty 不是 qty_step 的整数倍"


class TestRounding:
    def test_qty_rounds_down_never_up(self) -> None:
        """向上取整会超出策略意图,在保证金刚够时直接导致失败。"""
        assert round_qty(Decimal("0.00019"), Decimal("0.0001")) == Decimal("0.0001")
        assert round_qty(Decimal("0.00011"), Decimal("0.0001")) == Decimal("0.0001")

    def test_qty_exact_multiple_is_unchanged(self) -> None:
        assert round_qty(Decimal("0.0002"), Decimal("0.0001")) == Decimal("0.0002")

    def test_qty_below_step_rounds_to_zero(self) -> None:
        """小于一个步长的量归零,由 min_qty 校验去拒掉,不在这里悄悄补足。"""
        assert round_qty(Decimal("0.00005"), Decimal("0.0001")) == Decimal(0)

    def test_buy_price_rounds_down(self) -> None:
        """买单向下取整 —— 朝**不利于成交**的方向,避免系统性乐观。"""
        assert round_price(Decimal("60000.17"), Decimal("0.1"), OrderSide.BUY) == Decimal(
            "60000.1"
        )

    def test_sell_price_rounds_up(self) -> None:
        assert round_price(Decimal("60000.11"), Decimal("0.1"), OrderSide.SELL) == Decimal(
            "60000.2"
        )

    def test_rounding_direction_never_favours_the_trader(self) -> None:
        """把"不对称"这条原则本身写成断言。"""
        raw = Decimal("60000.15")
        tick = Decimal("0.1")
        assert round_price(raw, tick, OrderSide.BUY) <= raw
        assert round_price(raw, tick, OrderSide.SELL) >= raw

    def test_zero_step_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            round_qty(Decimal(1), Decimal(0))
        with pytest.raises(ValueError):
            round_price(Decimal(1), Decimal(0), OrderSide.BUY)


class TestPrecisionValidation:
    def test_rejects_non_step_quantity(self) -> None:
        rejection = check(buy("0.00015"))
        assert rejection is not None and rejection.code == "qty_step"

    def test_rejects_quantity_below_min(self) -> None:
        spec = make_spec(min_qty="0.001")
        rejection = check(buy("0.0005"), spec=spec)
        assert rejection is not None and rejection.code == "below_min_qty"

    def test_rejects_non_positive_quantity(self) -> None:
        rejection = check(buy("0"))
        assert rejection is not None and rejection.code == "invalid_qty"

    def test_rejects_non_tick_price(self) -> None:
        order = Order(symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.LIMIT,
                      qty=Decimal("0.001"), price=Decimal("60000.05"))
        rejection = check(order)
        assert rejection is not None and rejection.code == "tick_size"

    def test_rejects_non_tick_stop_price(self) -> None:
        order = Order(symbol=SYMBOL, side=OrderSide.SELL, order_type=OrderType.STOP_MARKET,
                      qty=Decimal("0.001"), stop_price=Decimal("59999.05"))
        rejection = check(order)
        assert rejection is not None and rejection.code == "tick_size"

    def test_limit_order_without_price_is_rejected(self) -> None:
        order = Order(symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.LIMIT,
                      qty=Decimal("0.001"))
        rejection = check(order)
        assert rejection is not None and rejection.code == "missing_price"

    def test_stop_order_without_stop_price_is_rejected(self) -> None:
        order = Order(symbol=SYMBOL, side=OrderSide.SELL, order_type=OrderType.STOP_MARKET,
                      qty=Decimal("0.001"))
        rejection = check(order)
        assert rejection is not None and rejection.code == "missing_stop_price"

    def test_stop_limit_needs_both_prices(self) -> None:
        order = Order(symbol=SYMBOL, side=OrderSide.SELL, order_type=OrderType.STOP_LIMIT,
                      qty=Decimal("0.001"), stop_price=Decimal(59000))
        rejection = check(order)
        assert rejection is not None and rejection.code == "missing_price"

    def test_valid_order_passes(self) -> None:
        assert check(buy("0.001")) is None

    def test_min_notional_zero_disables_the_check(self) -> None:
        """实测全部 889 个合约的 min_notional 都是 0 —— 该检查实际不生效,
        但保留代码,因为其他交易所有这项约束。"""
        assert check(buy("0.0001"), spec=make_spec(min_notional="0")) is None

    def test_min_notional_is_enforced_when_present(self) -> None:
        rejection = check(buy("0.0001"), spec=make_spec(min_notional="100"))
        assert rejection is not None and rejection.code == "below_min_notional"


class TestMarginValidation:
    def test_rejects_when_margin_insufficient(self) -> None:
        """10x 杠杆下 1 BTC @60000 需要 6000 保证金,账户只有 1000。"""
        account = make_account(wallet="1000", qty="0.5")
        rejection = check(buy("1"), account=account)
        assert rejection is not None and rejection.code == "insufficient_margin"
        assert "需要保证金" in rejection.message

    def test_allows_when_margin_sufficient(self) -> None:
        assert check(buy("1"), account=make_account(wallet="100000", qty="0.5")) is None

    def test_reducing_order_skips_margin_check(self) -> None:
        """减仓不增加占用,即使可用保证金很低也该放行。"""
        account = Account(
            wallet_balance=Decimal(400),
            margin_mode=MarginMode.CROSS,
            positions={
                SYMBOL: Position(symbol=SYMBOL, qty=Decimal(1),
                                 entry_price=Decimal(60000), leverage=10)
            },
        )
        sell = Order(symbol=SYMBOL, side=OrderSide.SELL, order_type=OrderType.MARKET,
                     qty=Decimal("0.5"))
        assert check(sell, account=account) is None

    def test_rejects_beyond_risk_limit(self) -> None:
        """超过最高档名义价值上限 —— 交易所会拒,回测也必须拒。"""
        rejection = check(buy("20"), account=make_account(wallet="100000000"))
        assert rejection is not None and rejection.code == "risk_limit"


class TestReduceOnly:
    def test_rejects_when_no_position(self) -> None:
        order = Order(symbol=SYMBOL, side=OrderSide.SELL, order_type=OrderType.MARKET,
                      qty=Decimal("0.001"), reduce_only=True)
        rejection = check(order)
        assert rejection is not None and rejection.code == "reduce_only_no_position"

    def test_rejects_when_same_direction_as_position(self) -> None:
        """**这是 reduce_only 存在的全部意义**:它承诺不会开新仓。

        方向相同的"只减仓单"实际会加仓,静默放行会让平仓逻辑悄悄变成
        反向开仓——策略里极难排查的一类 bug。
        """
        order = Order(symbol=SYMBOL, side=OrderSide.BUY, order_type=OrderType.MARKET,
                      qty=Decimal("0.001"), reduce_only=True)
        rejection = check(order, account=make_account(qty="1"))
        assert rejection is not None and rejection.code == "reduce_only_wrong_side"

    def test_accepts_opposite_direction(self) -> None:
        order = Order(symbol=SYMBOL, side=OrderSide.SELL, order_type=OrderType.MARKET,
                      qty=Decimal("0.001"), reduce_only=True)
        assert check(order, account=make_account(qty="1")) is None

    def test_short_position_reduce_only_must_buy(self) -> None:
        order = Order(symbol=SYMBOL, side=OrderSide.SELL, order_type=OrderType.MARKET,
                      qty=Decimal("0.001"), reduce_only=True)
        rejection = check(order, account=make_account(qty="-1"))
        assert rejection is not None and rejection.code == "reduce_only_wrong_side"

    def test_reduce_only_ignores_margin(self) -> None:
        """账户保证金见底时,平仓单**必须**还能下出去——否则无法自救。"""
        account = Account(
            wallet_balance=Decimal(1),
            margin_mode=MarginMode.CROSS,
            positions={
                SYMBOL: Position(symbol=SYMBOL, qty=Decimal(1),
                                 entry_price=Decimal(60000), leverage=10)
            },
        )
        order = Order(symbol=SYMBOL, side=OrderSide.SELL, order_type=OrderType.MARKET,
                      qty=Decimal(1), reduce_only=True, time_in_force=TimeInForce.GTC)
        assert check(order, account=account) is None
