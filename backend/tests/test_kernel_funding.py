"""资金费结算(Task 14)。

三组用例对应三个**实测得来**的事实,而不是对着规范想出来的边界:

* 结算周期 8h 只占 61.5%,4h 占 38.0% —— 写死 8 会让近四成标的成本减半
* 结算时间戳带 1–2 秒抖动 —— 相等比较匹配不上
* 历史资金费不带标记价 —— 标记价必须外部传入,降级要留痕

以及一个最容易被漏掉的交互:**资金费扣款本身可以触发强平**。
"""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app.domain.enums import MarginMode
from app.domain.instruments import MarginTier
from app.engine.account import Account
from app.engine.funding import (
    UnalignedFundingIntervalError,
    annualized_funding_cost,
    funding_amount,
    funding_schedule,
    funding_time_drift,
    missing_funding_slots,
    normalize_funding_time,
    settle_funding,
    settle_funding_batch,
)
from app.engine.liquidation import liquidate, positions_at_risk
from app.engine.position import Position
from app.engine.spec import InstrumentSpec

FIXTURES = Path(__file__).parent / "fixtures"
SYMBOL = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"
T = datetime(2026, 8, 1, 8, 0, 0, tzinfo=UTC)

TIERS = (
    MarginTier(
        notional_floor=Decimal(0),
        notional_cap=Decimal(10_000_000),
        maintenance_margin_rate=Decimal("0.005"),
        maintenance_amount=Decimal(0),
        max_leverage=100,
    ),
)


def make_spec(symbol: str = SYMBOL, interval: int = 8) -> InstrumentSpec:
    return InstrumentSpec(
        symbol=symbol,
        contract_size=Decimal("0.0001"),
        tick_size=Decimal("0.1"),
        qty_step=Decimal("0.0001"),
        min_qty=Decimal("0.0001"),
        min_notional=Decimal(0),
        max_leverage=100,
        margin_tiers=TIERS,
        funding_interval_hours=interval,
        maker_fee=Decimal("0.0002"),
        taker_fee=Decimal("0.0005"),
    )


def account(qty: str = "1", wallet: str = "10000", symbol: str = SYMBOL) -> Account:
    return Account(
        wallet_balance=Decimal(wallet),
        margin_mode=MarginMode.CROSS,
        positions={
            symbol: Position(
                symbol=symbol, qty=Decimal(qty), entry_price=Decimal(60000), leverage=10
            )
        },
    )


class TestSignConvention:
    """**费率为正时多头付给空头。** 四个象限逐一钉死。"""

    RATE = Decimal("0.0001")

    def test_long_pays_when_rate_positive(self) -> None:
        amount = funding_amount(
            Position(symbol=SYMBOL, qty=Decimal(1), entry_price=Decimal(60000), leverage=10),
            self.RATE,
            Decimal(60000),
        )
        assert amount == Decimal(-6), "多头在正费率下支付 60000 × 0.0001 = 6"

    def test_short_receives_when_rate_positive(self) -> None:
        amount = funding_amount(
            Position(symbol=SYMBOL, qty=Decimal(-1), entry_price=Decimal(60000), leverage=10),
            self.RATE,
            Decimal(60000),
        )
        assert amount == Decimal(6)

    def test_long_receives_when_rate_negative(self) -> None:
        amount = funding_amount(
            Position(symbol=SYMBOL, qty=Decimal(1), entry_price=Decimal(60000), leverage=10),
            -self.RATE,
            Decimal(60000),
        )
        assert amount == Decimal(6)

    def test_short_pays_when_rate_negative(self) -> None:
        amount = funding_amount(
            Position(symbol=SYMBOL, qty=Decimal(-1), entry_price=Decimal(60000), leverage=10),
            -self.RATE,
            Decimal(60000),
        )
        assert amount == Decimal(-6)

    def test_longs_and_shorts_net_to_zero(self) -> None:
        """**守恒律**:同名义价值的多空,资金费一付一收精确抵消。

        这是资金费机制的定义性质,与我的实现无关——多头付的正是空头收的。
        """
        long = Position(symbol=SYMBOL, qty=Decimal(3), entry_price=Decimal(60000), leverage=10)
        short = Position(symbol=SYMBOL, qty=Decimal(-3), entry_price=Decimal(50000), leverage=5)
        rate = Decimal("0.00037")
        mark = Decimal(61234)

        assert funding_amount(long, rate, mark) + funding_amount(short, rate, mark) == 0

    def test_flat_position_pays_nothing(self) -> None:
        flat = Position(symbol=SYMBOL, qty=Decimal(0), entry_price=Decimal(0), leverage=10)
        assert funding_amount(flat, self.RATE, Decimal(60000)) == 0

    def test_uses_mark_price_not_entry_price(self) -> None:
        """结算按**标记价**,不是开仓均价——用均价会让资金费与持仓成本挂钩,
        而现实中它只取决于当时的名义价值。"""
        position = Position(
            symbol=SYMBOL, qty=Decimal(1), entry_price=Decimal(30000), leverage=10
        )
        assert funding_amount(position, self.RATE, Decimal(60000)) == Decimal(-6)


class TestSettlement:
    def test_wallet_and_cum_funding_both_updated(self) -> None:
        acct, payment = settle_funding(account(), SYMBOL, Decimal("0.0001"), Decimal(60000), T)

        assert payment is not None
        assert acct.wallet_balance == Decimal(10000) - Decimal(6)
        assert acct.positions[SYMBOL].cum_funding == Decimal(-6)

    def test_cum_funding_accumulates_across_settlements(self) -> None:
        acct = account()
        for _ in range(3):
            acct, _ = settle_funding(acct, SYMBOL, Decimal("0.0001"), Decimal(60000), T)

        assert acct.positions[SYMBOL].cum_funding == Decimal(-18)
        assert acct.wallet_balance == Decimal(10000) - Decimal(18)

    def test_funding_does_not_touch_realized_pnl(self) -> None:
        """资金费与价格盈亏分开记账 —— 混在一起就做不了归因(DESIGN.md §7)。"""
        acct, _ = settle_funding(account(), SYMBOL, Decimal("0.0001"), Decimal(60000), T)
        assert acct.positions[SYMBOL].realized_pnl == Decimal(0)

    def test_no_position_yields_no_record(self) -> None:
        """没持仓不产生零金额记录 —— 那会把流水表淹没。"""
        acct = Account(wallet_balance=Decimal(10000))
        result, payment = settle_funding(acct, SYMBOL, Decimal("0.0001"), Decimal(60000), T)

        assert payment is None
        assert result == acct

    def test_flat_position_yields_no_record(self) -> None:
        acct = Account(
            wallet_balance=Decimal(10000),
            positions={
                SYMBOL: Position(
                    symbol=SYMBOL, qty=Decimal(0), entry_price=Decimal(0), leverage=10
                )
            },
        )
        _, payment = settle_funding(acct, SYMBOL, Decimal("0.0001"), Decimal(60000), T)
        assert payment is None

    def test_payment_records_inputs_for_audit(self) -> None:
        """每笔记录都要能独立复核 —— 存下当时的持仓量与标记价。"""
        _, payment = settle_funding(
            account("2"), SYMBOL, Decimal("0.0002"), Decimal(61000), T
        )
        assert payment is not None
        assert payment.position_qty == Decimal(2)
        assert payment.mark_price == Decimal(61000)
        assert payment.rate == Decimal("0.0002")
        assert payment.funding_time == T
        assert payment.is_payment

    def test_estimated_mark_price_is_flagged(self) -> None:
        """标记价降级为收盘价时必须留痕,供回测报告标注(DESIGN.md §4.3)。"""
        _, payment = settle_funding(
            account(), SYMBOL, Decimal("0.0001"), Decimal(60000), T,
            mark_price_is_estimated=True,
        )
        assert payment is not None and payment.mark_price_is_estimated

    def test_default_is_not_estimated(self) -> None:
        _, payment = settle_funding(account(), SYMBOL, Decimal("0.0001"), Decimal(60000), T)
        assert payment is not None and not payment.mark_price_is_estimated


class TestBatchSettlement:
    def _account(self) -> Account:
        return Account(
            wallet_balance=Decimal(10_000),
            margin_mode=MarginMode.CROSS,
            positions={
                SYMBOL: Position(
                    symbol=SYMBOL, qty=Decimal(1), entry_price=Decimal(60000), leverage=10
                ),
                ETH: Position(
                    symbol=ETH, qty=Decimal(-10), entry_price=Decimal(3000), leverage=10
                ),
            },
        )

    def test_settles_all_symbols(self) -> None:
        acct, payments = settle_funding_batch(
            self._account(),
            T,
            {SYMBOL: Decimal("0.0001"), ETH: Decimal("0.0001")},
            {SYMBOL: Decimal(60000), ETH: Decimal(3000)},
        )
        assert len(payments) == 2
        # BTC 多头付 6,ETH 空头收 3 → 净 −3
        assert acct.wallet_balance == Decimal(10_000) - Decimal(3)

    def test_result_is_independent_of_input_order(self) -> None:
        """可复现性:字典迭代顺序不该影响结果。"""
        rates = {SYMBOL: Decimal("0.0001"), ETH: Decimal("0.0002")}
        marks = {SYMBOL: Decimal(60000), ETH: Decimal(3000)}
        a, pa = settle_funding_batch(self._account(), T, rates, marks)
        b, pb = settle_funding_batch(
            self._account(), T, dict(reversed(list(rates.items()))), marks
        )
        assert a == b
        assert [p.symbol for p in pa] == [p.symbol for p in pb]

    def test_skips_symbols_without_mark_price(self) -> None:
        _, payments = settle_funding_batch(
            self._account(), T,
            {SYMBOL: Decimal("0.0001"), ETH: Decimal("0.0001")},
            {SYMBOL: Decimal(60000)},
        )
        assert [p.symbol for p in payments] == [SYMBOL]

    def test_estimated_marks_are_flagged_per_symbol(self) -> None:
        _, payments = settle_funding_batch(
            self._account(), T,
            {SYMBOL: Decimal("0.0001"), ETH: Decimal("0.0001")},
            {SYMBOL: Decimal(60000), ETH: Decimal(3000)},
            estimated_marks=frozenset({ETH}),
        )
        by_symbol = {p.symbol: p for p in payments}
        assert by_symbol[ETH].mark_price_is_estimated
        assert not by_symbol[SYMBOL].mark_price_is_estimated


class TestFundingCanTriggerLiquidation:
    """**最容易漏掉的交互**:资金费扣款把账户推过强平线。

    价格一动不动、策略什么都没做,仅仅因为付了资金费就被强平——这在高费率
    行情下是真实发生的。如果结算与强平判定没有串起来,回测会漏掉这类爆仓。
    """

    def _thin_account(self) -> Account:
        # 1 BTC @60000,钱包 350。维持保证金 = 60000 × 0.005 = 300,余量仅 50。
        return Account(
            wallet_balance=Decimal(350),
            margin_mode=MarginMode.CROSS,
            positions={
                SYMBOL: Position(
                    symbol=SYMBOL, qty=Decimal(1), entry_price=Decimal(60000), leverage=100
                )
            },
        )

    def test_account_is_safe_before_settlement(self) -> None:
        specs, marks = {SYMBOL: make_spec()}, {SYMBOL: Decimal(60000)}
        assert not positions_at_risk(self._thin_account(), specs, marks)

    def test_funding_payment_pushes_account_into_liquidation(self) -> None:
        specs, marks = {SYMBOL: make_spec()}, {SYMBOL: Decimal(60000)}
        # 费率 0.001 → 付 60 > 余量 50
        after, payment = settle_funding(
            self._thin_account(), SYMBOL, Decimal("0.001"), Decimal(60000), T
        )

        assert payment is not None and payment.amount == Decimal(-60)
        assert positions_at_risk(after, specs, marks) == [SYMBOL], (
            "价格未动,仅因资金费扣款就应触发强平"
        )
        assert liquidate(after, specs, marks).triggered

    def test_receiving_funding_can_rescue_an_account(self) -> None:
        """反向同样成立:收资金费能把濒临强平的账户拉回安全。"""
        specs, marks = {SYMBOL: make_spec()}, {SYMBOL: Decimal(60000)}
        acct = Account(
            wallet_balance=Decimal(290),  # < 维持保证金 300,已在强平线内
            margin_mode=MarginMode.CROSS,
            positions={
                SYMBOL: Position(
                    symbol=SYMBOL, qty=Decimal(-1), entry_price=Decimal(60000), leverage=100
                )
            },
        )
        assert positions_at_risk(acct, specs, marks) == [SYMBOL]

        after, _ = settle_funding(acct, SYMBOL, Decimal("0.001"), Decimal(60000), T)
        assert after.wallet_balance == Decimal(350)
        assert not positions_at_risk(after, specs, marks), "空头收到资金费后应脱离危险"


class TestSchedule:
    """结算时刻:周期按合约而定,且时间戳带抖动。"""

    def test_eight_hour_schedule_is_zero_eight_sixteen(self) -> None:
        slots = list(
            funding_schedule(
                8, datetime(2026, 8, 1, tzinfo=UTC), datetime(2026, 8, 2, tzinfo=UTC)
            )
        )
        assert [s.hour for s in slots] == [0, 8, 16, 0]

    def test_four_hour_schedule_has_six_slots_per_day(self) -> None:
        slots = list(
            funding_schedule(
                4, datetime(2026, 8, 1, tzinfo=UTC),
                datetime(2026, 8, 1, 23, 59, tzinfo=UTC),
            )
        )
        assert [s.hour for s in slots] == [0, 4, 8, 12, 16, 20]

    def test_one_hour_schedule(self) -> None:
        slots = list(
            funding_schedule(
                1, datetime(2026, 8, 1, tzinfo=UTC), datetime(2026, 8, 1, 5, tzinfo=UTC)
            )
        )
        assert len(slots) == 6

    def test_schedule_starts_at_or_after_start(self) -> None:
        slots = list(
            funding_schedule(
                8, datetime(2026, 8, 1, 9, tzinfo=UTC), datetime(2026, 8, 2, tzinfo=UTC)
            )
        )
        assert slots[0] == datetime(2026, 8, 1, 16, tzinfo=UTC)

    def test_non_dividing_interval_is_rejected(self) -> None:
        """5h 无法整除 24,零点对齐假设跨日就崩 —— 必须报错而非悄悄错位。"""
        with pytest.raises(UnalignedFundingIntervalError):
            list(
                funding_schedule(
                    5, datetime(2026, 8, 1, tzinfo=UTC), datetime(2026, 8, 2, tzinfo=UTC)
                )
            )

    def test_zero_interval_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            list(
                funding_schedule(
                    0, datetime(2026, 8, 1, tzinfo=UTC), datetime(2026, 8, 2, tzinfo=UTC)
                )
            )


class TestJitterNormalization:
    """**实测:Gate.io 结算时间戳是 00:00:01 / 00:00:02,不是整点。**"""

    def test_positive_jitter_snaps_back(self) -> None:
        ts = datetime(2026, 8, 1, 8, 0, 2, tzinfo=UTC)
        assert normalize_funding_time(ts, 8) == datetime(2026, 8, 1, 8, tzinfo=UTC)

    def test_negative_jitter_snaps_forward(self) -> None:
        """`07:59:59` 必须归到 08:00 而不是 00:00 —— 按秒截断会归错。"""
        ts = datetime(2026, 8, 1, 7, 59, 59, tzinfo=UTC)
        assert normalize_funding_time(ts, 8) == datetime(2026, 8, 1, 8, tzinfo=UTC)

    def test_truncation_would_have_been_wrong(self) -> None:
        """把"截断"这个错误写法的后果直接写成断言,防止有人改回去。"""
        ts = datetime(2026, 8, 1, 7, 59, 59, tzinfo=UTC)
        truncated = ts.replace(hour=ts.hour // 8 * 8, minute=0, second=0)
        assert truncated == datetime(2026, 8, 1, 0, tzinfo=UTC)
        assert normalize_funding_time(ts, 8) != truncated

    def test_drift_is_reported_not_swallowed(self) -> None:
        ts = datetime(2026, 8, 1, 8, 0, 2, tzinfo=UTC)
        assert funding_time_drift(ts, 8) == timedelta(seconds=2)
        assert funding_time_drift(
            datetime(2026, 8, 1, 7, 59, 58, tzinfo=UTC), 8
        ) == timedelta(seconds=-2)

    def test_four_hour_jitter(self) -> None:
        ts = datetime(2026, 8, 1, 12, 0, 1, tzinfo=UTC)
        assert normalize_funding_time(ts, 4) == datetime(2026, 8, 1, 12, tzinfo=UTC)


class TestCompleteness:
    def test_detects_missing_settlement(self) -> None:
        """漏一次资金费,回测里对应的成本就凭空消失,且不会有任何报错。"""
        start, end = datetime(2026, 8, 1, tzinfo=UTC), datetime(2026, 8, 1, 16, tzinfo=UTC)
        observed = [
            datetime(2026, 8, 1, 0, 0, 1, tzinfo=UTC),
            datetime(2026, 8, 1, 16, 0, 2, tzinfo=UTC),
        ]
        assert missing_funding_slots(observed, 8, start, end) == [
            datetime(2026, 8, 1, 8, tzinfo=UTC)
        ]

    def test_complete_series_reports_nothing(self) -> None:
        start, end = datetime(2026, 8, 1, tzinfo=UTC), datetime(2026, 8, 1, 16, tzinfo=UTC)
        observed = [
            datetime(2026, 8, 1, 0, 0, 1, tzinfo=UTC),
            datetime(2026, 8, 1, 8, 0, 2, tzinfo=UTC),
            datetime(2026, 8, 1, 16, 0, 1, tzinfo=UTC),
        ]
        assert missing_funding_slots(observed, 8, start, end) == []

    def test_jittered_timestamps_are_not_reported_missing(self) -> None:
        """完整性检查必须先归一化,否则抖动会让每一次结算都被报成缺失。"""
        start, end = datetime(2026, 8, 1, tzinfo=UTC), datetime(2026, 8, 1, 8, tzinfo=UTC)
        observed = [
            datetime(2026, 7, 31, 23, 59, 59, tzinfo=UTC),
            datetime(2026, 8, 1, 8, 0, 2, tzinfo=UTC),
        ]
        assert missing_funding_slots(observed, 8, start, end) == []


class TestAnnualizedCost:
    """年化倍数必须用合约自己的周期 —— 4h 合约占 38%,按 8h 算成本减半。"""

    def test_eight_hour_annualization(self) -> None:
        position = Position(
            symbol=SYMBOL, qty=Decimal(1), entry_price=Decimal(60000), leverage=10
        )
        cost = annualized_funding_cost(
            position, make_spec(interval=8), Decimal("0.0001"), Decimal(60000)
        )
        # 0.01% × 3 次/天 × 365 = 10.95%
        assert cost == Decimal("0.1095")

    def test_four_hour_annualization_is_double(self) -> None:
        position = Position(
            symbol=SYMBOL, qty=Decimal(1), entry_price=Decimal(60000), leverage=10
        )
        eight = annualized_funding_cost(
            position, make_spec(interval=8), Decimal("0.0001"), Decimal(60000)
        )
        four = annualized_funding_cost(
            position, make_spec(interval=4), Decimal("0.0001"), Decimal(60000)
        )
        assert four == eight * 2, "同样的费率,4h 合约的年化成本是 8h 的两倍"

    def test_short_side_cost_is_negated(self) -> None:
        """空头在正费率下是收钱,年化"成本"应为负。"""
        short = Position(
            symbol=SYMBOL, qty=Decimal(-1), entry_price=Decimal(60000), leverage=10
        )
        cost = annualized_funding_cost(
            short, make_spec(interval=8), Decimal("0.0001"), Decimal(60000)
        )
        assert cost == Decimal("-0.1095")

    def test_flat_position_has_no_cost(self) -> None:
        flat = Position(symbol=SYMBOL, qty=Decimal(0), entry_price=Decimal(0), leverage=10)
        assert annualized_funding_cost(
            flat, make_spec(), Decimal("0.0001"), Decimal(60000)
        ) == 0


class TestAgainstRealExchangeData:
    """用 Task 5 录制的 Gate.io 真实合约元数据核对周期分布。

    断言的是**分布事实**,不是我算出来的数字:近四成合约不是 8h。
    如果哪天这条不成立了,说明市场结构变了,该被看见。
    """

    @staticmethod
    def _intervals() -> list[int]:
        """Gate.io 全部 889 个 USDT 永续的结算周期,录制自官方 contracts 端点。"""
        raw = json.loads((FIXTURES / "gate_funding_intervals.json").read_text())
        return [row["interval_hours"] for row in raw.values()]

    @staticmethod
    def _offsets() -> list[int]:
        raw = json.loads((FIXTURES / "gate_funding_intervals.json").read_text())
        return [row["offset_seconds"] for row in raw.values()]

    def test_all_contracts_currently_have_zero_offset(self) -> None:
        """守住 `funding_schedule` 的零点对齐前提。

        Gate.io 的合约元数据里**有** `funding_offset` 字段,即交易所支持非零
        偏移;实测当前 889 个合约全为 0,所以 `offset_seconds=0` 这个默认值
        成立。哪天出现非零合约,这条会失败——那时要改的是数据管线(把 offset
        带进 spec),而不是悄悄接受一个错位的结算时刻表。
        """
        offsets = set(self._offsets())
        assert offsets == {0}, (
            f"出现非零 funding_offset {offsets - {0}} —— 零点对齐假设失效,"
            "需把 offset 接入 InstrumentSpec 并传给 funding_schedule"
        )

    def test_non_eight_hour_contracts_are_a_large_minority(self) -> None:
        intervals = self._intervals()
        assert len(intervals) > 800, "fixture 应覆盖全市场,不是抽样"
        non_eight = sum(1 for h in intervals if h != 8)
        share = Decimal(non_eight) / Decimal(len(intervals))

        assert share > Decimal("0.3"), (
            f"非 8h 合约占比 {share:.1%} —— 写死 8 小时会让这部分标的成本算错一半"
        )

    def test_interval_distribution_is_one_four_eight(self) -> None:
        """实测只有 1h / 4h / 8h 三种。出现第四种说明市场结构变了,该被看见。"""
        assert set(self._intervals()) == {1, 4, 8}

    def test_every_real_interval_divides_24(self) -> None:
        """零点对齐假设的前提。实测只有 1/4/8 三种,全部整除 24。"""
        for hours in set(self._intervals()):
            assert 24 % hours == 0, f"实测出现无法整除 24 的周期 {hours}h,对齐假设失效"

    def test_schedule_works_for_every_real_interval(self) -> None:
        start, end = datetime(2026, 8, 1, tzinfo=UTC), datetime(2026, 8, 2, tzinfo=UTC)
        for hours in sorted(set(self._intervals())):
            slots = list(funding_schedule(hours, start, end))
            assert len(slots) == 24 // hours + 1, f"{hours}h 的一日槽位数不对"
