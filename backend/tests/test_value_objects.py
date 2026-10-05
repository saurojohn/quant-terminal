"""核心枚举与值对象测试(Task 2)。

覆盖:Decimal 取整边界用例、frozen 值对象的不可变性、可变值对象的字段完整性。
"""

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.domain.enums import (
    AccountMode,
    ContractType,
    InstrumentStatus,
    MarginMode,
    MarginModel,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionMode,
    PositionSide,
    TimeInForce,
)
from app.domain.instruments import Instrument, MarginTier
from app.domain.rounding import is_multiple_of_step, round_down_to_step
from app.domain.trading import (
    Account,
    FundingPayment,
    LeverageChange,
    Order,
    Position,
)


class TestRoundDownToStep:
    """round_down_to_step 的边界用例——这是下单前精度校验的地基。"""

    @pytest.mark.parametrize(
        ("value", "step", "expected"),
        [
            # 设计文档中的示例:qty_step=0.001 时 0.0015 -> 0.001
            (Decimal("0.0015"), Decimal("0.001"), Decimal("0.001")),
            # 恰好是整数倍,原样保留
            (Decimal("100.7"), Decimal("0.1"), Decimal("100.7")),
            # 略高于一个整数倍,向下取整丢弃余数
            (Decimal("0.00149999"), Decimal("0.001"), Decimal("0.001")),
            # 恰好半个 step,仍然向下取整为 0(不是四舍五入)
            (Decimal("0.0005"), Decimal("0.001"), Decimal("0.000")),
            # 小于一个 step,结果为 0
            (Decimal("0.00005"), Decimal("0.001"), Decimal("0.000")),
            # 值为 0
            (Decimal(0), Decimal("0.001"), Decimal("0.000")),
            # 更细的 step(Gate.io 式合约乘数量级)
            (Decimal(1), Decimal("0.0001"), Decimal("1.0000")),
        ],
    )
    def test_rounds_down_to_step_boundary(
        self, value: Decimal, step: Decimal, expected: Decimal
    ) -> None:
        assert round_down_to_step(value, step) == expected

    def test_rejects_non_positive_step(self) -> None:
        with pytest.raises(ValueError, match="step 必须为正数"):
            round_down_to_step(Decimal(1), Decimal(0))

    def test_rejects_negative_value(self) -> None:
        with pytest.raises(ValueError, match="value 必须非负"):
            round_down_to_step(Decimal(-1), Decimal("0.1"))


class TestIsMultipleOfStep:
    def test_true_when_exact_multiple(self) -> None:
        assert is_multiple_of_step(Decimal("0.003"), Decimal("0.001")) is True

    def test_false_when_not_exact_multiple(self) -> None:
        assert is_multiple_of_step(Decimal("0.0015"), Decimal("0.001")) is False

    def test_rejects_non_positive_step(self) -> None:
        with pytest.raises(ValueError, match="step 必须为正数"):
            is_multiple_of_step(Decimal(1), Decimal("-0.1"))


class TestEnums:
    """枚举值的存在性与字符串取值——回归保护,避免未来重命名破坏序列化。"""

    def test_contract_type_values(self) -> None:
        assert ContractType.LINEAR_PERP.value == "linear_perp"
        assert {c.value for c in ContractType} == {
            "linear_perp",
            "inverse_perp",
            "linear_futures",
        }

    def test_margin_model_covers_both_exchange_models(self) -> None:
        assert MarginModel.TIERED_DEDUCTION.value == "tiered_deduction"
        assert MarginModel.RISK_LIMIT.value == "risk_limit"

    def test_order_type_covers_all_five_types(self) -> None:
        assert {t.value for t in OrderType} == {
            "market",
            "limit",
            "stop_market",
            "stop_limit",
            "take_profit",
        }

    def test_time_in_force_covers_all_four(self) -> None:
        assert {t.value for t in TimeInForce} == {"gtc", "ioc", "fok", "post_only"}

    def test_order_status_covers_full_lifecycle(self) -> None:
        assert {s.value for s in OrderStatus} == {
            "new",
            "partially_filled",
            "filled",
            "canceled",
            "rejected",
            "expired",
            # 实盘 Phase 2 新增:幂等下单状态机专属,模拟盘/回测不会产生。
            "submitting",
            "submission_unknown",
        }

    def test_position_mode_defaults_to_one_way_first(self) -> None:
        assert PositionMode.ONE_WAY.value == "one_way"
        assert PositionMode.HEDGE.value == "hedge"

    def test_account_mode_distinguishes_backtest_and_paper(self) -> None:
        assert AccountMode.BACKTEST.value == "backtest"
        assert AccountMode.PAPER.value == "paper"


class TestInstrumentIsFrozen:
    """Instrument / MarginTier 必须不可变——它们代表某一时刻从交易所拉取的合约快照。"""

    def _make_margin_tier(self) -> MarginTier:
        return MarginTier(
            notional_floor=Decimal(0),
            notional_cap=Decimal(50000),
            maintenance_margin_rate=Decimal("0.004"),
            maintenance_amount=Decimal(0),
            max_leverage=125,
        )

    def _make_instrument(self, margin_tiers: list[MarginTier]) -> Instrument:
        return Instrument(
            id=1,
            exchange="gateio",
            symbol="BTC/USDT:USDT",
            raw_symbol="BTC_USDT",
            contract_type=ContractType.LINEAR_PERP,
            base="BTC",
            quote="USDT",
            settle="USDT",
            tick_size=Decimal("0.1"),
            qty_step=Decimal("0.0001"),
            min_qty=Decimal("0.0001"),
            min_notional=Decimal(5),
            contract_size=Decimal("0.0001"),
            max_leverage=125,
            margin_model=MarginModel.RISK_LIMIT,
            margin_tiers=margin_tiers,
            funding_interval_hours=8,
            status=InstrumentStatus.TRADING,
            listed_at=datetime(2019, 9, 1, tzinfo=UTC),
            delisted_at=None,
        )

    def test_margin_tier_rejects_attribute_assignment(self) -> None:
        tier = self._make_margin_tier()
        with pytest.raises(FrozenInstanceError):
            tier.max_leverage = 50  # type: ignore[misc]

    def test_instrument_rejects_attribute_assignment(self) -> None:
        instrument = self._make_instrument([self._make_margin_tier()])
        with pytest.raises(FrozenInstanceError):
            instrument.tick_size = Decimal(1)  # type: ignore[misc]

    def test_instrument_holds_its_margin_tiers(self) -> None:
        tier = self._make_margin_tier()
        instrument = self._make_instrument([tier])
        assert instrument.margin_tiers == [tier]
        assert instrument.contract_size == Decimal("0.0001")

    def test_funding_interval_is_not_hardcoded_to_eight(self) -> None:
        """断言 funding_interval_hours 是一个可自由设置的字段,而非隐含常量 8——
        这是 AD-2 里明确要求的:资金费周期不可硬编码。"""
        instrument = self._make_instrument([self._make_margin_tier()])
        four_hour_instrument = Instrument(
            **{**instrument.__dict__, "funding_interval_hours": 4}
        )
        assert four_hour_instrument.funding_interval_hours == 4
        assert instrument.funding_interval_hours == 8


class TestMutableTradingValueObjects:
    """Account/Position/Order/FundingPayment/LeverageChange 字段完整性。"""

    def test_account_fields(self) -> None:
        account = Account(
            id=1,
            user_id=1,
            mode=AccountMode.PAPER,
            settle_currency="USDT",
            wallet_balance=Decimal(10000),
            margin_mode=MarginMode.ISOLATED,
            position_mode=PositionMode.ONE_WAY,
        )
        assert account.wallet_balance == Decimal(10000)
        assert account.margin_mode is MarginMode.ISOLATED

    def test_position_leverage_is_mutable_field(self) -> None:
        """杠杆(AD-5)必须是可变字段——策略随时可调整。"""
        position = Position(
            account_id=1,
            instrument_id=1,
            side=PositionSide.LONG,
            qty=Decimal("0.5"),
            entry_price=Decimal(60000),
            leverage=10,
            isolated_margin=Decimal(3000),
            realized_pnl=Decimal(0),
            cum_funding=Decimal(0),
        )
        position.leverage = 20
        assert position.leverage == 20

    def test_order_carries_created_at_bar_for_t_plus_one_fill(self) -> None:
        """created_at_bar 是 T+1 开盘成交模型(AD-4)的基础字段。"""
        bar_time = datetime(2024, 1, 1, 0, 0, tzinfo=UTC)
        order = Order(
            id=1,
            account_id=1,
            instrument_id=1,
            side=OrderSide.BUY,
            type=OrderType.MARKET,
            qty=Decimal("0.1"),
            price=None,
            stop_price=None,
            reduce_only=False,
            time_in_force=TimeInForce.GTC,
            status=OrderStatus.NEW,
            client_order_id="cid-1",
            created_at_bar=bar_time,
        )
        assert order.created_at_bar == bar_time
        assert order.status is OrderStatus.NEW

    def test_funding_payment_sign_convention(self) -> None:
        """负数 = 支付,正数 = 收取(费率为正时多头支付)。"""
        payment = FundingPayment(
            account_id=1,
            instrument_id=1,
            funding_time=datetime(2024, 1, 1, 8, tzinfo=UTC),
            rate=Decimal("0.0001"),
            position_qty=Decimal(1),
            mark_price=Decimal(60000),
            amount=Decimal(-6),
        )
        assert payment.amount < 0

    def test_leverage_change_records_before_and_after(self) -> None:
        change = LeverageChange(
            account_id=1,
            instrument_id=1,
            ts=datetime(2024, 1, 1, tzinfo=UTC),
            from_leverage=10,
            to_leverage=20,
        )
        assert change.from_leverage == 10
        assert change.to_leverage == 20
