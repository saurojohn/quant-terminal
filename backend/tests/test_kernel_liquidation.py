"""强平引擎(Task 13)★★。

最重要的一组测试是 `TestSolverCrossValidation`:**解析解 vs 二分法**。
两者用完全不同的路径得到强平价——一个走档位代数,一个只反复调用真实的
不变量函数。如果我的分档推导在某个边界上错了,二分法不会跟着错。

这是刻意的方法论选择。Task 12 的教训是"测试对齐了实现就等于没测",所以
这里的基准要么来自**独立算法**,要么来自**交易所真实数据**,而不是来自
我自己算出来的数字。
"""

import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from app.domain.enums import MarginMode
from app.domain.instruments import MarginTier
from app.engine.account import (
    Account,
    equity,
    position_maintenance_margin,
    set_leverage,
    total_maintenance_margin,
)
from app.engine.liquidation import (
    account_liquidation_prices,
    bankruptcy_price,
    cross_backing,
    liquidate,
    liquidation_price,
    margin_surplus,
    positions_at_risk,
    verify_invariant_by_bisection,
)
from app.engine.position import Position
from app.engine.spec import InstrumentSpec

FIXTURES = Path(__file__).parent / "fixtures"
SYMBOL = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"

FLAT_TIERS = (
    MarginTier(
        notional_floor=Decimal(0),
        notional_cap=Decimal(10_000_000),
        maintenance_margin_rate=Decimal("0.005"),
        maintenance_amount=Decimal(0),
        max_leverage=100,
    ),
)


def real_tiers(contract: str) -> tuple[MarginTier, ...]:
    """Gate.io 官方 `risk_limit_tiers` 录制响应(Task 5),不是手写档位。"""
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


def make_spec(
    symbol: str = SYMBOL,
    tiers: tuple[MarginTier, ...] = FLAT_TIERS,
    taker_fee: str = "0",
) -> InstrumentSpec:
    return InstrumentSpec(
        symbol=symbol,
        contract_size=Decimal("0.0001"),
        tick_size=Decimal("0.1"),
        qty_step=Decimal("0.0001"),
        min_qty=Decimal("0.0001"),
        min_notional=Decimal(0),
        max_leverage=100,
        margin_tiers=tiers,
        funding_interval_hours=8,
        maker_fee=Decimal("0.0002"),
        taker_fee=Decimal(taker_fee),
    )


def pos(qty: str, entry: str = "60000", leverage: int = 10, isolated: str = "0") -> Position:
    return Position(
        symbol=SYMBOL,
        qty=Decimal(qty),
        entry_price=Decimal(entry),
        leverage=leverage,
        isolated_margin=Decimal(isolated),
    )


# ----------------------------------------------------------------------


class TestSolverCrossValidation:
    """**解析解必须与二分法一致。** 两条独立路径,任何一条错了都会分叉。

    用 Gate.io 真实档位(19 档,速算额非零),并刻意选取强平价与开仓名义
    价值**落在不同档位**的仓位——那正是"档位依赖价格、价格又是未知数"
    这个不动点问题真正咬人的地方。
    """

    TIERS = real_tiers("BTC_USDT")

    @pytest.mark.parametrize(
        ("qty", "entry", "backing"),
        [
            # 小仓位,首档内解出
            ("0.5", "60000", "3000"),
            ("-0.5", "60000", "3000"),
            # 大仓位:开仓名义 600 万,强平价会把名义压到更低的档位
            ("100", "60000", "600000"),
            ("-100", "60000", "600000"),
            # 跨多档:名义 3000 万
            ("500", "60000", "3000000"),
            ("-500", "60000", "3000000"),
            # 保证金很薄,强平价紧贴开仓价
            ("10", "60000", "6000"),
            ("-10", "60000", "6000"),
            # 保证金很厚,多头强平价被压得很低
            ("10", "60000", "500000"),
            ("-10", "60000", "500000"),
        ],
    )
    def test_analytic_matches_bisection(self, qty: str, entry: str, backing: str) -> None:
        spec = make_spec(tiers=self.TIERS)
        position = pos(qty, entry)
        back = Decimal(backing)

        analytic = liquidation_price(position, spec, back)
        numeric = verify_invariant_by_bisection(
            position, spec, back, low=Decimal("0.01"), high=Decimal(1_000_000)
        )

        assert analytic is not None, "该组参数应当存在强平价"
        assert numeric is not None, "二分法也应当找到根"
        # 二分 200 次的精度远高于此;放宽到 1e-6 相对误差以免被 Decimal 尾数绊住。
        assert abs(analytic - numeric) / numeric < Decimal("1e-6"), (
            f"解析解 {analytic} 与二分解 {numeric} 分叉——分档推导有误"
        )

    def test_solution_actually_zeroes_the_invariant(self) -> None:
        """把解回代进不变量,余量必须≈0。这是解的定义,直接验它。"""
        spec = make_spec(tiers=self.TIERS)
        position = pos("50", "60000")
        back = Decimal(300_000)

        price = liquidation_price(position, spec, back)
        assert price is not None
        surplus = margin_surplus(position, spec, price, back)
        assert abs(surplus) < Decimal("0.01"), f"回代余量应为 0,实得 {surplus}"

    def test_just_above_liquidation_price_survives(self) -> None:
        """强平价上方一点点(多头)必须**不**触发——守住不等式方向。"""
        spec = make_spec(tiers=self.TIERS)
        position = pos("50", "60000")
        back = Decimal(300_000)
        price = liquidation_price(position, spec, back)
        assert price is not None

        assert margin_surplus(position, spec, price * Decimal("1.001"), back) > 0
        assert margin_surplus(position, spec, price * Decimal("0.999"), back) < 0


class TestLiquidationPriceDirection:
    def test_long_liquidation_is_below_entry(self) -> None:
        price = liquidation_price(pos("1", "60000"), make_spec(), Decimal(6000))
        assert price is not None and price < Decimal(60000)

    def test_short_liquidation_is_above_entry(self) -> None:
        price = liquidation_price(pos("-1", "60000"), make_spec(), Decimal(6000))
        assert price is not None and price > Decimal(60000)

    def test_more_backing_pushes_long_liquidation_lower(self) -> None:
        """加保证金必须让多头更安全 —— 单调性。"""
        spec = make_spec()
        thin = liquidation_price(pos("1", "60000"), spec, Decimal(6000))
        thick = liquidation_price(pos("1", "60000"), spec, Decimal(20000))
        assert thin is not None and thick is not None
        assert thick < thin

    def test_more_backing_pushes_short_liquidation_higher(self) -> None:
        spec = make_spec()
        thin = liquidation_price(pos("-1", "60000"), spec, Decimal(6000))
        thick = liquidation_price(pos("-1", "60000"), spec, Decimal(20000))
        assert thin is not None and thick is not None
        assert thick > thin

    def test_long_with_backing_exceeding_notional_cannot_be_liquidated(self) -> None:
        """保证金超过全部本金时,多头跌到零也不爆——返回 None 而非负价格。

        负价格在下游会被当成一个"很低的强平价"用于比较,反而显得危险,
        而事实恰恰相反。None 强制调用方显式处理"不会被强平"这个情形。
        """
        assert liquidation_price(pos("1", "60000"), make_spec(), Decimal(100_000)) is None

    def test_short_always_has_a_liquidation_price(self) -> None:
        """空头亏损无上界,再厚的保证金也有强平价。"""
        price = liquidation_price(pos("-1", "60000"), make_spec(), Decimal(10_000_000))
        assert price is not None and price > Decimal(60000)

    def test_flat_position_has_no_liquidation_price(self) -> None:
        assert liquidation_price(pos("0", "0"), make_spec(), Decimal(1000)) is None


class TestBankruptcyPrice:
    def test_bankruptcy_is_beyond_liquidation_for_long(self) -> None:
        """破产价必须比强平价更低(多头)——两者之差就是强平缓冲。"""
        spec = make_spec()
        position = pos("1", "60000")
        back = Decimal(6000)
        liq = liquidation_price(position, spec, back)
        bank = bankruptcy_price(position, back)
        assert liq is not None and bank is not None
        assert bank < liq, "破产价应在强平价之外,否则强平毫无缓冲"

    def test_bankruptcy_is_beyond_liquidation_for_short(self) -> None:
        spec = make_spec()
        position = pos("-1", "60000")
        back = Decimal(6000)
        liq = liquidation_price(position, spec, back)
        bank = bankruptcy_price(position, back)
        assert liq is not None and bank is not None
        assert bank > liq

    @pytest.mark.parametrize("mmr", ["0.003", "0.005", "0.01"])
    @pytest.mark.parametrize("side", ["1", "-1"])
    def test_buffer_ratio_equals_maintenance_margin_rate(self, mmr: str, side: str) -> None:
        """**独立恒等式**:(强平价 − 破产价) / 强平价 ≡ 维持保证金率。

        这条关系可以完全脱离本实现推导出来:
          强平价处   权益 = 维持保证金 = mmr × |qty| × P_liq
          破产价处   权益 = 0
          两点间权益差 = |qty| × |ΔP|
        令两者相等:|qty| × ΔP = mmr × |qty| × P_liq  ⟹  ΔP / P_liq = mmr。

        (首档速算额为 0 时严格成立。)之所以有价值,是因为它把强平价与
        破产价**绑在一起**检验——两个函数各自算错但恰好保持这个比值,
        实际上不可能。
        """
        rate = Decimal(mmr)
        tiers = (
            MarginTier(
                notional_floor=Decimal(0),
                notional_cap=Decimal(10_000_000),
                maintenance_margin_rate=rate,
                maintenance_amount=Decimal(0),
                max_leverage=100,
            ),
        )
        position = pos(side, "60000")
        back = Decimal(6000)

        liq = liquidation_price(position, make_spec(tiers=tiers), back)
        bank = bankruptcy_price(position, back)
        assert liq is not None and bank is not None

        assert abs(abs(liq - bank) / liq - rate) < Decimal("1e-20"), (
            f"缓冲比例应恒等于 mmr={rate},实得 {abs(liq - bank) / liq}"
        )

    def test_bankruptcy_price_zeroes_equity(self) -> None:
        """定义直验:破产价处 backing + 浮亏 = 0。1 BTC @60000 带 6000 保证金
        → 跌 6000 到 54000 时权益归零。"""
        assert bankruptcy_price(pos("1", "60000"), Decimal(6000)) == Decimal(54000)


class TestIsolatedLiquidation:
    """逐仓:一个仓位爆掉不该牵连其他仓位。"""

    def _account(self) -> Account:
        return Account(
            wallet_balance=Decimal(10_000),
            margin_mode=MarginMode.ISOLATED,
            positions={
                SYMBOL: Position(
                    symbol=SYMBOL,
                    qty=Decimal(1),
                    entry_price=Decimal(60000),
                    leverage=10,
                    isolated_margin=Decimal(6000),
                ),
                ETH: Position(
                    symbol=ETH,
                    qty=Decimal(10),
                    entry_price=Decimal(3000),
                    leverage=10,
                    isolated_margin=Decimal(3000),
                ),
            },
        )

    def _specs(self) -> dict[str, InstrumentSpec]:
        return {SYMBOL: make_spec(), ETH: make_spec(symbol=ETH)}

    def test_only_the_failing_position_is_liquidated(self) -> None:
        account = self._account()
        # BTC 暴跌触发强平,ETH 原地不动。
        marks = {SYMBOL: Decimal(54100), ETH: Decimal(3000)}

        result = liquidate(account, self._specs(), marks)

        assert [e.symbol for e in result.events] == [SYMBOL]
        assert ETH in result.account.positions, "ETH 仓位不该被牵连"
        assert result.account.positions[ETH].qty == Decimal(10)

    def test_untouched_position_keeps_its_isolated_margin(self) -> None:
        account = self._account()
        marks = {SYMBOL: Decimal(54100), ETH: Decimal(3000)}
        result = liquidate(account, self._specs(), marks)
        assert result.account.positions[ETH].isolated_margin == Decimal(3000)

    def test_no_liquidation_when_all_healthy(self) -> None:
        result = liquidate(
            self._account(), self._specs(), {SYMBOL: Decimal(60000), ETH: Decimal(3000)}
        )
        assert not result.triggered
        assert result.account == self._account()

    def test_isolated_margin_returns_to_wallet_on_liquidation(self) -> None:
        """逐仓强平后,独立保证金扣掉亏损后的余额回到钱包。

        1 BTC @60000,独立保证金 6000,在 54100 强平:
        亏损 5900,剩 100 回钱包 → 10000 + 100 = 10100。
        """
        account = self._account()
        result = liquidate(account, self._specs(), {SYMBOL: Decimal(54100), ETH: Decimal(3000)})

        assert result.account.wallet_balance == Decimal(10100)
        assert result.events[0].realized_pnl == Decimal(-5900)

    def test_boundary_is_sharp_on_both_sides(self) -> None:
        """强平价上方不触发、下方触发。**不在精确根上断言**——那只是在测舍入。

        `liquidation_price` 返回的是 Decimal 除法的结果,末位必然带舍入误差;
        在这个点上余量是 +ε 还是 −ε 由舍入方向决定,断言它等于测不出任何
        关于强平逻辑的事。有意义的命题是两侧的行为不同,所以测两侧。
        """
        account = self._account()
        specs = self._specs()
        price = liquidation_price(account.positions[SYMBOL], specs[SYMBOL], Decimal(6000))
        assert price is not None

        safe = price * Decimal("1.0001")
        doomed = price * Decimal("0.9999")
        assert not positions_at_risk(account, specs, {SYMBOL: safe, ETH: Decimal(3000)})
        assert positions_at_risk(account, specs, {SYMBOL: doomed, ETH: Decimal(3000)}) == [SYMBOL]


class TestCrossLiquidation:
    """全仓:账户级判定,可能连环强平。"""

    def _account(self, wallet: str = "10000") -> Account:
        return Account(
            wallet_balance=Decimal(wallet),
            margin_mode=MarginMode.CROSS,
            positions={
                SYMBOL: Position(
                    symbol=SYMBOL, qty=Decimal(1), entry_price=Decimal(60000), leverage=10
                ),
                ETH: Position(
                    symbol=ETH, qty=Decimal(10), entry_price=Decimal(3000), leverage=10
                ),
            },
        )

    def _specs(self) -> dict[str, InstrumentSpec]:
        return {SYMBOL: make_spec(), ETH: make_spec(symbol=ETH)}

    def test_other_position_profit_can_rescue_a_losing_one(self) -> None:
        """全仓的本质:ETH 的浮盈能撑住 BTC 的浮亏。

        同样的 BTC 价格,在逐仓下已经爆了,在全仓下靠 ETH 浮盈活着。
        """
        specs = self._specs()
        marks = {SYMBOL: Decimal(52000), ETH: Decimal(4000)}  # BTC −8000, ETH +10000

        assert not liquidate(self._account(), specs, marks).triggered

    def test_account_level_trigger_liquidates(self) -> None:
        specs = self._specs()
        marks = {SYMBOL: Decimal(45000), ETH: Decimal(2000)}  # 双杀

        result = liquidate(self._account(), specs, marks)
        assert result.triggered

    def test_cascade_stops_once_account_is_healthy(self) -> None:
        """连环强平必须逐个重判,而不是把清单一次平光。

        平掉风险最大的那个之后若账户已安全,剩下的仓位必须留着。
        """
        account = Account(
            wallet_balance=Decimal(8000),
            margin_mode=MarginMode.CROSS,
            positions={
                SYMBOL: Position(
                    symbol=SYMBOL, qty=Decimal(1), entry_price=Decimal(60000), leverage=10
                ),
                ETH: Position(
                    symbol=ETH, qty=Decimal(1), entry_price=Decimal(3000), leverage=10
                ),
            },
        )
        specs = self._specs()
        marks = {SYMBOL: Decimal(52200), ETH: Decimal(3000)}

        result = liquidate(account, specs, marks)

        assert len(result.events) == 1, "平一个就够了,不该继续"
        assert result.events[0].symbol == SYMBOL, "应先平维持保证金最大的仓位"
        assert ETH in result.account.positions

    def test_account_is_healthy_after_liquidation(self) -> None:
        """强平的目的就是让账户回到安全状态——事后必须真的安全。"""
        specs = self._specs()
        marks = {SYMBOL: Decimal(45000), ETH: Decimal(2000)}
        result = liquidate(self._account(), specs, marks)

        assert not positions_at_risk(result.account, specs, marks)
        remaining = result.account.positions
        if remaining:
            assert equity(result.account, specs, marks) >= total_maintenance_margin(
                result.account, specs, marks
            )

    def test_cross_backing_accounts_for_other_positions(self) -> None:
        account = self._account()
        specs = self._specs()
        marks = {SYMBOL: Decimal(60000), ETH: Decimal(4000)}
        # ETH 浮盈 10000,维持保证金 40000 × 0.005 = 200
        assert cross_backing(account, specs, marks, SYMBOL) == Decimal(10_000) + Decimal(
            10_000
        ) - Decimal(200)

    def test_cross_liquidation_price_moves_with_other_symbols(self) -> None:
        """全仓下 BTC 的强平价会随 ETH 价格变化——这是全仓的本质,不是 bug。"""
        account = self._account()
        specs = self._specs()

        with_eth_up = account_liquidation_prices(
            account, specs, {SYMBOL: Decimal(60000), ETH: Decimal(4000)}
        )[SYMBOL]
        with_eth_down = account_liquidation_prices(
            account, specs, {SYMBOL: Decimal(60000), ETH: Decimal(2000)}
        )[SYMBOL]

        assert with_eth_up is not None and with_eth_down is not None
        assert with_eth_up < with_eth_down, "ETH 涨,BTC 的强平价应被推低(更安全)"


class TestBankruptcy:
    """穿仓:账户余额为负,必须如实记录而非截断为 0(设计文档 §4.4)。"""

    def _account(self) -> Account:
        return Account(
            wallet_balance=Decimal(6000),
            margin_mode=MarginMode.CROSS,
            positions={
                SYMBOL: Position(
                    symbol=SYMBOL, qty=Decimal(1), entry_price=Decimal(60000), leverage=10
                )
            },
        )

    def test_wallet_can_go_negative(self) -> None:
        """跳空到破产价之下:1 BTC @60000,钱包 6000,直接跳到 50000。

        亏损 10000 > 全部资金 6000 → 余额 −4000。
        """
        result = liquidate(self._account(), {SYMBOL: make_spec()}, {SYMBOL: Decimal(50000)})

        assert result.account.wallet_balance == Decimal(-4000)
        assert result.is_bankrupt

    def test_bankruptcy_is_flagged_on_the_event(self) -> None:
        result = liquidate(self._account(), {SYMBOL: make_spec()}, {SYMBOL: Decimal(50000)})
        assert result.events[0].is_bankrupt

    def test_price_window_between_liquidation_and_bankruptcy(self) -> None:
        """先把三个价位的关系钉住,后面几个用例都依赖它。

        1 BTC @60000,钱包 6000,mmr 0.5%:
          强平价 = 54000 / 0.995 = 54271.36   ← 权益 = 维持保证金
          破产价 = 54000                       ← 权益 = 0
        两者之间的 271 点就是强平缓冲。55000 在缓冲之上,**账户仍然健康**。
        """
        specs = {SYMBOL: make_spec()}
        assert not liquidate(self._account(), specs, {SYMBOL: Decimal(55000)}).triggered
        assert liquidate(self._account(), specs, {SYMBOL: Decimal(54100)}).triggered

    def test_normal_liquidation_is_not_flagged_bankrupt(self) -> None:
        """在破产价之上强平不算穿仓——不能把每次强平都标成穿仓。"""
        result = liquidate(self._account(), {SYMBOL: make_spec()}, {SYMBOL: Decimal(54100)})

        assert result.triggered
        assert not result.events[0].is_bankrupt
        assert result.account.wallet_balance > 0

    def test_loss_is_recorded_for_attribution(self) -> None:
        """强平损失单独记账,供"总盈亏 = 价格盈亏 − 手续费 − 强平损失"归因。"""
        result = liquidate(self._account(), {SYMBOL: make_spec()}, {SYMBOL: Decimal(54100)})
        assert result.events[0].loss == Decimal(5900)
        assert result.total_loss == Decimal(5900)

    def test_negative_balance_equals_fee_when_loss_exactly_consumes_equity(self) -> None:
        """**独立恒等式**:亏损恰好吃光权益时,负余额应精确等于强平手续费。

        10x 杠杆下 10% 的不利波动,价格盈亏正好等于全部本金;此时余额若不为
        `−手续费`,说明手续费或盈亏其中一项串了。这条断言把两者钉在一起。
        """
        account = Account(
            wallet_balance=Decimal(10_000),
            margin_mode=MarginMode.CROSS,
            positions={
                SYMBOL: Position(
                    symbol=SYMBOL, qty=Decimal(2), entry_price=Decimal(50_000), leverage=10
                )
            },
        )
        spec = make_spec(taker_fee="0.00075")
        mark = Decimal(45_000)  # −10%,亏损 10000 = 全部钱包

        result = liquidate(account, {SYMBOL: spec}, {SYMBOL: mark})

        expected_fee = Decimal(2) * mark * Decimal("0.00075")
        assert result.events[0].fee == expected_fee
        assert result.account.wallet_balance == -expected_fee
        assert result.is_bankrupt

    def test_taker_fee_is_charged_on_liquidation(self) -> None:
        """强平是吃单成交,必须收 taker 费:54100 × 0.0005 = 27.05。"""
        spec = make_spec(taker_fee="0.0005")
        result = liquidate(self._account(), {SYMBOL: spec}, {SYMBOL: Decimal(54100)})

        assert result.events[0].fee == Decimal("27.05")
        assert result.account.wallet_balance == Decimal(6000) - Decimal(5900) - Decimal("27.05")


class TestLeverageInteraction:
    """与 Task 12 的集成:调杠杆后强平价必须立即重算。"""

    def test_liquidation_price_recomputed_after_leverage_change(self) -> None:
        """全仓下调高杠杆会释放保证金占用,把强平价推远。

        强平价不是仓位上的字段而是每次现算,正是为了让这件事自动成立。
        """
        account = Account(
            wallet_balance=Decimal(50_000),
            margin_mode=MarginMode.CROSS,
            positions={
                SYMBOL: Position(
                    symbol=SYMBOL, qty=Decimal(1), entry_price=Decimal(60000), leverage=5
                )
            },
        )
        specs = {SYMBOL: make_spec()}
        marks = {SYMBOL: Decimal(60000)}

        before = account_liquidation_prices(account, specs, marks)[SYMBOL]
        result = set_leverage(account, specs[SYMBOL], SYMBOL, 20, specs, marks)
        assert result.accepted
        after = account_liquidation_prices(result.account, specs, marks)[SYMBOL]

        assert before is not None and after is not None
        assert before == after, (
            "全仓强平价只取决于钱包与浮盈,与杠杆无关——杠杆影响的是可用保证金。"
            "这条断言把这个常见误解钉死:改杠杆并不会移动全仓强平价。"
        )

    def test_isolated_leverage_change_does_move_liquidation_price(self) -> None:
        """逐仓则相反:杠杆决定了划拨多少独立保证金,强平价随之移动。"""
        thin = liquidation_price(pos("1", "60000", isolated="3000"), make_spec(), Decimal(3000))
        thick = liquidation_price(
            pos("1", "60000", isolated="12000"), make_spec(), Decimal(12000)
        )
        assert thin is not None and thick is not None
        assert thick < thin


class TestRealExchangeReconciliation:
    """**对账测试**:用 Gate.io 真实档位手算强平价,与引擎逐位比对。

    手算过程写在下面,任何人都能独立复核——这是内核与交易所之间的数值契约。
    """

    def test_hand_computed_liquidation_price_first_tier(self) -> None:
        """Gate.io BTC 首档 mmr = 0.003,速算额 0。

        多头 1 BTC,均价 60000,保证金 6000:
            6000 + (P − 60000) × 1 = 0.003 × 1 × P
            6000 + P − 60000 = 0.003P
            P(1 − 0.003) = 54000
            P = 54000 / 0.997 = 54162.4874...
        名义价值 = 54162.49 < 首档上限,解自洽。
        """
        spec = make_spec(tiers=real_tiers("BTC_USDT"))
        price = liquidation_price(pos("1", "60000"), spec, Decimal(6000))

        assert price is not None
        expected = Decimal(54000) / Decimal("0.997")
        assert abs(price - expected) < Decimal("0.0001")

    def test_hand_computed_short_liquidation_price(self) -> None:
        """空头 1 BTC @60000,保证金 6000:
            6000 − (P − 60000) = 0.003P
            66000 = 1.003P
            P = 65802.5922...
        """
        spec = make_spec(tiers=real_tiers("BTC_USDT"))
        price = liquidation_price(pos("-1", "60000"), spec, Decimal(6000))

        assert price is not None
        expected = Decimal(66000) / Decimal("1.003")
        assert abs(price - expected) < Decimal("0.0001")

    def test_solution_lands_in_a_lower_tier_than_entry(self) -> None:
        """**不动点问题真正咬人的场景**:开仓时在高档,强平时掉到低档。

        若实现偷懒"用开仓名义价值选档、然后当常数解方程",这里就会错。
        用二分法独立验证,因为它压根不做选档这件事。
        """
        tiers = real_tiers("BTC_USDT")
        spec = make_spec(tiers=tiers)
        # 开仓名义 = 200 × 60000 = 1200 万 → 第 8 档(mmr 1%,速算额 31000)
        # 强平价 20000 → 名义 400 万 → 第 6 档(mmr 0.7%,速算额 8500),跨了两档。
        position = pos("200", "60000")
        back = Decimal(8_019_500)

        price = liquidation_price(position, spec, back)
        assert price is not None

        from app.domain.margin import select_tier

        entry_tier = select_tier(tiers, Decimal(200) * Decimal(60000))
        liq_tier = select_tier(tiers, Decimal(200) * price)
        assert liq_tier != entry_tier, "本用例应当跨档,否则测不到目标场景"

        numeric = verify_invariant_by_bisection(
            position, spec, back, low=Decimal("0.01"), high=Decimal(1_000_000)
        )
        assert numeric is not None
        assert abs(price - numeric) / numeric < Decimal("1e-6")


class TestLiquidationFeeReserve:
    """**平仓手续费预留**——Checkpoint 3 唯一悬而未决的一项。

    强平的平仓成交本身要付手续费,所以交易所必须在权益跌到"恰好等于维持保证金"
    **之前**动手。`spec.liquidation_fee_rate` 默认 0(= 不预留,与引入这一项
    之前的行为一致),本组用例把两种假设的数值都钉死,让人工用官网计算器抽查时
    能一眼判定是哪一种,而不是只知道"对不上"。

    公式来源与证据强度见 `tasks/todo.md` Checkpoint 3。
    """

    FEE = Decimal("0.00075")

    @staticmethod
    def _spec(fee: Decimal) -> InstrumentSpec:
        tiers = (
            MarginTier(
                notional_floor=Decimal(0),
                notional_cap=Decimal(10_000_000),
                maintenance_margin_rate=Decimal("0.003"),  # 真实 BTC 首档
                maintenance_amount=Decimal(0),
                max_leverage=200,
            ),
        )
        base = make_spec(tiers=tiers)
        return replace(base, liquidation_fee_rate=fee)

    def test_default_is_zero_so_behaviour_is_unchanged(self) -> None:
        """默认值必须是 0 —— 引入这个字段不该悄悄改变任何既有结果。"""
        assert make_spec().liquidation_fee_rate == 0

    def test_liquidation_price_without_fee(self) -> None:
        """不预留:P = (60000 − 6000) / (1 − 0.003) = 54162.4874…"""
        price = liquidation_price(pos("1", "60000"), self._spec(Decimal(0)), Decimal(6000))
        assert price is not None
        assert abs(price - Decimal(54000) / Decimal("0.997")) < Decimal("0.0001")

    def test_liquidation_price_with_fee_is_reached_sooner(self) -> None:
        """预留 0.075%:有效费率变成 0.375%,强平价被推高 40.77 点。

        方向必须是"更早触发"——多头的强平价上移意味着价格还没跌那么多就爆仓。
        若实现写反(推低),回测会系统性地少爆仓,是典型的乐观偏差。
        """
        with_fee = liquidation_price(pos("1", "60000"), self._spec(self.FEE), Decimal(6000))
        without = liquidation_price(pos("1", "60000"), self._spec(Decimal(0)), Decimal(6000))
        assert with_fee is not None and without is not None

        assert abs(with_fee - Decimal(54000) / Decimal("0.99625")) < Decimal("0.0001")
        assert with_fee > without, "预留手续费必须让多头**更早**被强平"
        assert abs((with_fee - without) - Decimal("40.7748")) < Decimal("0.001")

    def test_short_liquidation_with_fee_is_also_reached_sooner(self) -> None:
        """空头方向相反:强平价被压低,同样是更早触发。"""
        with_fee = liquidation_price(pos("-1", "60000"), self._spec(self.FEE), Decimal(6000))
        without = liquidation_price(pos("-1", "60000"), self._spec(Decimal(0)), Decimal(6000))
        assert with_fee is not None and without is not None
        assert with_fee < without, "预留手续费必须让空头**更早**被强平"

    def test_bankruptcy_price_matches_published_exchange_formula(self) -> None:
        """**独立推导 vs 交易所公布公式。**

        我从"权益扣掉平仓手续费后归零"推出 `(entry − backing/q)/(1 − 费率)`;
        交易所帮助中心公布的逐仓多头破产价公式是
        `(均价 − 起始保证金/乘数/张数)/(1 − 清算费率)` —— 逐字同构。
        这条断言把"两条独立路径得到同一个式子"这件事固定下来。
        """
        price = bankruptcy_price(pos("1", "60000"), Decimal(6000), self.FEE)
        assert price is not None
        assert abs(price - Decimal(54000) / Decimal("0.99925")) < Decimal("0.0001")

    def test_bankruptcy_short_formula(self) -> None:
        """空头:`(entry + backing/q)/(1 + 费率)`,同样对应公布公式。"""
        price = bankruptcy_price(pos("-1", "60000"), Decimal(6000), self.FEE)
        assert price is not None
        assert abs(price - Decimal(66000) / Decimal("1.00075")) < Decimal("0.0001")

    def test_bankruptcy_still_beyond_liquidation_with_fee(self) -> None:
        """加了手续费之后,破产价仍必须在强平价之外——缓冲不能被吃掉变负。"""
        spec = self._spec(self.FEE)
        liq = liquidation_price(pos("1", "60000"), spec, Decimal(6000))
        bank = bankruptcy_price(pos("1", "60000"), Decimal(6000), self.FEE)
        assert liq is not None and bank is not None
        assert bank < liq

    def test_fee_flows_through_every_path_consistently(self) -> None:
        """**费率只在 `position_maintenance_margin` 里加一次**,所以全仓与逐仓
        两条路径必须自动一致。这条用例守住那个"单一注入点"的设计。

        直接验:维持保证金 = 分档值 + 费率 × 名义价值。
        """
        spec = self._spec(self.FEE)
        position = pos("1", "60000")
        mark = Decimal(60000)

        expected = Decimal(60000) * Decimal("0.003") + Decimal(60000) * self.FEE
        assert position_maintenance_margin(position, spec, mark) == expected

    def test_analytic_still_matches_bisection_with_fee(self) -> None:
        """**解析解与二分法在带手续费时仍须一致。**

        二分法走的是真实的 `margin_surplus`(经由 `position_maintenance_margin`
        自动带上费率),解析解走的是"把 mmr 换成 mmr + 费率"的代数捷径。
        两者吻合才说明那个代数化简是对的。
        """
        spec = self._spec(self.FEE)
        position = pos("50", "60000")
        back = Decimal(300_000)

        analytic = liquidation_price(position, spec, back)
        numeric = verify_invariant_by_bisection(
            position, spec, back, low=Decimal("0.01"), high=Decimal(1_000_000)
        )
        assert analytic is not None and numeric is not None
        assert abs(analytic - numeric) / numeric < Decimal("1e-6")


class TestDetectorCatchesInjectedDefects:
    """**证明这些测试真的会失败。** 通过的测试如果换成错误实现也通过,
    那它证明不了任何事。这里手工注入两种最可能的实现缺陷。
    """

    def test_ignoring_tier_deduction_produces_wrong_price(self) -> None:
        """注入缺陷:忽略速算额。二分法(真实不变量)会与之分叉。"""
        tiers = real_tiers("BTC_USDT")
        spec = make_spec(tiers=tiers)
        position = pos("200", "60000")
        back = Decimal(8_019_500)

        correct = liquidation_price(position, spec, back)
        assert correct is not None

        # 同样档位但速算额清零 —— 这是"忘了 deduction"的典型写法。
        broken_tiers = tuple(
            MarginTier(
                notional_floor=t.notional_floor,
                notional_cap=t.notional_cap,
                maintenance_margin_rate=t.maintenance_margin_rate,
                maintenance_amount=Decimal(0),
                max_leverage=t.max_leverage,
            )
            for t in tiers
        )
        broken = liquidation_price(position, make_spec(tiers=broken_tiers), back)

        assert broken is not None
        assert abs(broken - correct) > Decimal(1), (
            "忽略速算额必须产生可观测的偏差,否则本测试文件测不出这类错误"
        )

    def test_using_entry_notional_tier_produces_wrong_price(self) -> None:
        """注入缺陷:按开仓名义价值锁定档位,不做回代检验。"""
        from app.domain.margin import select_tier
        from app.engine.liquidation import _solve_for_tier

        tiers = real_tiers("BTC_USDT")
        spec = make_spec(tiers=tiers)
        position = pos("200", "60000")
        back = Decimal(8_019_500)

        correct = liquidation_price(position, spec, back)
        naive_tier = select_tier(tiers, Decimal(200) * Decimal(60000))
        naive = _solve_for_tier(position, naive_tier, back)

        assert correct is not None and naive is not None
        assert abs(naive - correct) > Decimal(1), (
            "锁定开仓档位必须产生可观测偏差,否则回代检验就是无用代码"
        )

    def test_bisection_finds_no_root_outside_the_bracket(self) -> None:
        """验证工具本身也要能失败:区间内无根时必须返回 None,而不是瞎给一个数。"""
        spec = make_spec()
        assert (
            verify_invariant_by_bisection(
                pos("1", "60000"), spec, Decimal(6000), low=Decimal(58000), high=Decimal(70000)
            )
            is None
        )


class TestGateOfficialWorkedExamples:
    """**对着 Gate.io 官方文档自己给出的算例逐位核对。**

    这个项目一直有一条空缺:强平价是全系统最安全关键的数字,而它此前只被
    *内部*交叉验证过(代数解 vs 二分法)。两条路径都是我写的——它们一起
    错的概率不高,但也不是零,而且它们对"口径"这件事完全没有发言权:
    如果我对"权益要不要覆盖平仓手续费"的理解整个是错的,两条路径会一致地
    错下去。

    交易所自己公布的算例是这个项目**唯一**能拿到的外部基准:输入和答案都
    是对方给的,我这边只负责把同一组输入喂进真实的求解器。

    (`gate.com/futures-calculator` 那个网页计算器**不是**合适的基准——
    它页面上自带一行免责声明 "When calculating liquidation price, we ignore
    current position and fees",算出来的数字与任一口径都对不上。真正权威的
    是帮助中心这份带公式和算例的文档。)

    出处:https://www.gate.com/help/futures/futures/27724/
    liquidation-price-and-bankruptcy-price-calculations,页面标注更新于
    2025-08-19 (UTC),2026-08-31 直接打开原文读取。
    """

    # 官方逐仓算例(USDT 本位,单向持仓,多头):
    #   均价 60,415 USDT / 数量 0.0131 BTC(131 张,乘数 0.0001)/ MMR 0.4%
    #   / taker 0.075% / 保证金 79.73722738 USDT
    #   Est. Liq. Price = (60415 − 79.73722738/0.0001/131)/[1−(0.004+0.00075)]
    #                   = 54587.4 USDT
    GATE_ISOLATED_TIERS = (
        MarginTier(
            notional_floor=Decimal(0),
            notional_cap=Decimal(1_000_000),
            maintenance_margin_rate=Decimal("0.004"),
            # 官方算例里没有速算额那一项(第一档本来就是 0)。
            maintenance_amount=Decimal(0),
            max_leverage=100,
        ),
    )

    def test_isolated_long_matches_gate_published_answer(self) -> None:
        """**这是整个项目第一个外部基准。**"""
        spec = replace(
            make_spec(tiers=self.GATE_ISOLATED_TIERS),
            liquidation_fee_rate=Decimal("0.00075"),
        )
        position = Position(
            symbol=SYMBOL,
            qty=Decimal("0.0131"),
            entry_price=Decimal(60415),
            leverage=10,
            isolated_margin=Decimal("79.73722738"),
        )
        price = liquidation_price(position, spec, backing=Decimal("79.73722738"))

        assert price is not None
        # **比到"页面印出来的那一位"为止,不能更严。** 官方印的是 54587.4
        # (一位小数),而按它自己的公式精确算是 54587.479276…——页面对这个
        # 算例是**截断**而不是四舍五入(四舍五入会印成 54587.5)。同一份文档
        # 的 ETH 算例又是四舍五入的(112.6395… → 112.64),两个算例的显示
        # 惯例并不一致。所以判据取"落在印出来那一位的一个 ulp 内",这在两种
        # 惯例下都成立,也不会因为对方多印一位就变红。
        assert abs(price - Decimal("54587.4")) < Decimal("0.1"), price

        # 更强的一条:把官方公式原样算一遍(与求解器完全无关的一条路径——
        # 它是代数直算,求解器要过分档、回代检验那一整套),两者必须重合到
        # 数值噪声级别。**这一步才真正验到了"口径",页面印的那一位验不到。**
        official = (
            Decimal(60415) - Decimal("79.73722738") / Decimal("0.0001") / Decimal(131)
        ) / (1 - (Decimal("0.004") + Decimal("0.00075")))
        assert abs(price - official) < Decimal("1e-20"), (price, official)

    def test_dropping_the_fee_reserve_misses_the_official_answer(self) -> None:
        """**同一组输入,不预留手续费就对不上了。**

        这条才是上面那条的意义所在:它证明官方算例真的能分辨这两种口径,
        而不是"怎么算都差不多"。`liquidation_fee_rate` 默认仍是 0(手续费
        是账户/合约特有的,内核不替用户猜),这条测试把"对齐 Gate.io 就得
        把它设成 taker 费率"这句话钉死成一个数。
        """
        spec = make_spec(tiers=self.GATE_ISOLATED_TIERS)  # liquidation_fee_rate=0
        position = Position(
            symbol=SYMBOL,
            qty=Decimal("0.0131"),
            entry_price=Decimal(60415),
            leverage=10,
            isolated_margin=Decimal("79.73722738"),
        )
        price = liquidation_price(position, spec, backing=Decimal("79.73722738"))

        assert price is not None
        # 实测 54546.37,与官方算例差约 41 USDT —— 是页面显示精度(0.1)的
        # 四百倍。这个算例**分辨得出**两种口径,不是"怎么算都差不多"。
        assert abs(price - Decimal("54587.4")) > Decimal(30), price

    def test_cross_margin_eth_example_matches_too(self) -> None:
        """官方全仓算例(ETH):均价 2524.45 / 数量 0.02 ETH / MMR 0.5% /
        taker 0.075% / Margin 48.24916278 → 112.64 USDT。

        换一个合约、换一档 MMR、换一个数量级(答案只有两位数),用的还是
        同一个求解器——一个只在 BTC 那组数字上碰巧对上的实现过不了这条。
        """
        tiers = (
            MarginTier(
                notional_floor=Decimal(0),
                notional_cap=Decimal(1_000_000),
                maintenance_margin_rate=Decimal("0.005"),
                maintenance_amount=Decimal(0),
                max_leverage=100,
            ),
        )
        spec = replace(
            make_spec(symbol=ETH, tiers=tiers),
            liquidation_fee_rate=Decimal("0.00075"),
        )
        position = Position(
            symbol=ETH,
            qty=Decimal("0.02"),
            entry_price=Decimal("2524.45"),
            leverage=10,
            isolated_margin=Decimal("48.24916278"),
        )
        price = liquidation_price(position, spec, backing=Decimal("48.24916278"))

        assert price is not None
        # 这个算例页面是四舍五入的(精确值 112.6395…),同样只比到印出来那一位。
        assert abs(price - Decimal("112.64")) < Decimal("0.01"), price
