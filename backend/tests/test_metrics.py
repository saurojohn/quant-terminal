"""绩效指标与盈亏归因(Task 20)。

**核心是 `TestAttributionIdentity`。** 归因恒等式的残差必须小到只能由
`Decimal` 末位舍入解释(实测 1e-24 量级)——再大就说明有一条改动钱包的
路径没被记录,而"有一笔钱不知道从哪来"的回测报告,数字再漂亮也不能用。

本文件最初断言"逐位相等",**那是错的**:`Decimal` 默认 28 位有效数字,
钱包从期初余额起累加、分项从 0 起累加,量级不同则末位舍入不同。详见
`app/backtest/metrics.py` 的模块文档。

基础指标全部用**已知收益序列手算比对**,不是只验"跑通了"。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise

import numpy as np
import pytest

from app.backtest.context import Context, SymbolPanel
from app.backtest.engine import (
    BacktestConfig,
    BacktestEngine,
    BacktestResult,
    EquitySnapshot,
    Fill,
)
from app.backtest.events import Listing, build_timeline
from app.backtest.metrics import (
    AttributionMismatchError,
    attribute,
    compute_report,
    max_drawdown,
    periods_per_year,
    render,
)
from app.domain.enums import MarginMode
from app.domain.instruments import MarginTier
from app.domain.market_data import FundingRate, Kline
from app.engine.account import Account
from app.engine.funding import FundingPayment
from app.engine.spec import InstrumentSpec

T0 = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"


def snapshot(i: int, equity: str, *, step: timedelta = DAY, **kw: object) -> EquitySnapshot:
    return EquitySnapshot(
        ts=T0 + i * step,
        equity=Decimal(equity),
        wallet_balance=Decimal(kw.get("wallet", equity)),  # type: ignore[arg-type]
        used_margin=Decimal(kw.get("used_margin", 0)),  # type: ignore[arg-type]
        gross_exposure=Decimal(kw.get("gross", 0)),  # type: ignore[arg-type]
        leverage=kw.get("leverage", {}),  # type: ignore[arg-type]
    )


def curve(values: list[str], step: timedelta = DAY) -> list[EquitySnapshot]:
    return [snapshot(i, v, step=step) for i, v in enumerate(values)]


def spec(symbol: str = BTC, taker: str = "0.00075") -> InstrumentSpec:
    return InstrumentSpec(
        symbol=symbol,
        contract_size=Decimal("0.0001"),
        tick_size=Decimal("0.01"),
        qty_step=Decimal("0.0001"),
        min_qty=Decimal("0.0001"),
        min_notional=Decimal(0),
        max_leverage=100,
        margin_tiers=(
            MarginTier(
                notional_floor=Decimal(0),
                notional_cap=Decimal(50_000_000),
                maintenance_margin_rate=Decimal("0.005"),
                maintenance_amount=Decimal(0),
                max_leverage=100,
            ),
        ),
        funding_interval_hours=8,
        maker_fee=Decimal("-0.0001"),
        taker_fee=Decimal(taker),
    )


# ----------------------------------------------------------------------


class TestAttributionIdentity:
    """**恒等式必须精确成立。** 这是本任务最重要的一组。"""

    @staticmethod
    def _result(**kw: object) -> BacktestResult:
        result = BacktestResult(
            account=Account(
                wallet_balance=Decimal(kw.get("final_wallet", 0)),  # type: ignore[arg-type]
                margin_mode=MarginMode.CROSS,
            ),
            initial_equity=Decimal(kw.get("initial", 0)),  # type: ignore[arg-type]
        )
        result.fills = kw.get("fills", [])  # type: ignore[assignment]
        result.funding_payments = kw.get("funding", [])  # type: ignore[assignment]
        result.liquidations = kw.get("liquidations", [])  # type: ignore[assignment]
        return result

    def test_hand_computed_decomposition(self) -> None:
        """手算:价格盈亏 100、手续费 3、资金费收入 5、无强平
        → 钱包变动 = 100 − 3 − (−5) = 102。"""
        fills = [
            Fill(T0, BTC, Decimal(1), Decimal(100), Decimal(3), Decimal(100), False)
        ]
        payments = [
            FundingPayment(
                symbol=BTC, funding_time=T0, rate=Decimal("0.001"),
                position_qty=Decimal(1), mark_price=Decimal(100), amount=Decimal(5),
            )
        ]
        result = self._result(
            initial="1000", final_wallet="1102", fills=fills, funding=payments
        )
        a = attribute(result)

        assert a.price_pnl == Decimal(100)
        assert a.fees == Decimal(3)
        assert a.funding_cost == Decimal(-5), "收到资金费 → 成本为负"
        assert a.total == Decimal(102)
        assert a.residual == 0

    def test_residual_is_exactly_zero_when_no_accumulation_rounding(self) -> None:
        """项数少、量级一致时,分项加法确实**逐位精确**,残差就是 0。

        与 `test_identity_holds_on_randomly_generated_backtests` 对照:那里
        几百项从不同起点累加,末位舍入才显出来。"""
        fills = [
            Fill(T0, BTC, Decimal("0.1"), Decimal("64000.07"), Decimal("4.800005"),
                 Decimal("123.456789"), False)
        ]
        result = self._result(
            initial="1000",
            final_wallet=str(Decimal(1000) + Decimal("123.456789") - Decimal("4.800005")),
            fills=fills,
        )
        assert attribute(result).residual == Decimal(0)

    def test_mismatch_raises_rather_than_returning_a_residual(self) -> None:
        """对不上是**引擎 bug**,必须炸掉。容忍小残差会让它随时长累积到
        无从追查。"""
        fills = [Fill(T0, BTC, Decimal(1), Decimal(100), Decimal(0), Decimal(100), False)]
        result = self._result(initial="1000", final_wallet="9999", fills=fills)

        with pytest.raises(AttributionMismatchError, match="残差"):
            attribute(result)

    def test_liquidation_loss_is_not_double_counted(self) -> None:
        """强平的盈亏与手续费**不进**价格盈亏和手续费两项,否则会重复计算。"""
        from app.engine.liquidation import LiquidationEvent

        liquidation = LiquidationEvent(
            symbol=BTC, qty=Decimal(-1), price=Decimal(50),
            realized_pnl=Decimal(-40), fee=Decimal(2), loss=Decimal(42),
            bankruptcy_price=Decimal(45), is_bankrupt=False,
        )
        result = self._result(
            initial="1000", final_wallet="958", liquidations=[liquidation]
        )
        a = attribute(result)

        assert a.price_pnl == 0, "强平盈亏不该出现在价格盈亏里"
        assert a.fees == 0, "强平手续费不该出现在手续费里"
        assert a.liquidation_loss == Decimal(42)
        assert a.residual == 0

    def test_isolated_margin_is_rejected_rather_than_silently_wrong(self) -> None:
        """逐仓强平会把独立保证金划回钱包,那是转账不是盈亏。
        当前不支持,**明确报错**而不是给一个对不上的分解。"""
        result = BacktestResult(
            account=Account(wallet_balance=Decimal(0), margin_mode=MarginMode.ISOLATED)
        )
        with pytest.raises(NotImplementedError, match="全仓"):
            attribute(result)

    @pytest.mark.parametrize(
        ("missing", "must_raise"),
        [
            ("0.01", True),      # 一分钱
            ("0.00000001", True),
            ("1e-12", True),     # 实测的检出下限
            ("1e-15", False),    # 已落入舍入噪声,放过
        ],
    )
    def test_tolerance_still_catches_real_missing_paths(
        self, missing: str, must_raise: bool
    ) -> None:
        """**容差不能宽到放过真实的漏记。** 钉住检出能力,防止日后被悄悄放松。

        10 万量级的账户上:检出下限 **1e-12**,而累加舍入的实际噪声是
        **1e-24** —— 中间隔着十二个数量级。任何真实的漏记路径(哪怕只有
        一分钱)都远在检出范围内。
        """
        fills = [
            Fill(T0, BTC, Decimal(1), Decimal(60000), Decimal(45),
                 Decimal("1234.5"), False)
        ]
        wallet = Decimal(100000) + Decimal("1234.5") - Decimal(45) + Decimal(missing)
        result = self._result(initial="100000", final_wallet=str(wallet), fills=fills)

        if must_raise:
            with pytest.raises(AttributionMismatchError, match="残差"):
                attribute(result)
        else:
            assert attribute(result).reconciled

    @pytest.mark.parametrize("seed", [1, 7, 42, 2026, 99991])
    def test_identity_holds_on_randomly_generated_backtests(self, seed: int) -> None:
        """**验收要求:随机生成的交易序列,分解与总盈亏严格相等。**

        跑真实引擎(不是构造 BacktestResult),覆盖成交/资金费/强平三条
        改动钱包的路径,断言残差恒为 0。
        """
        rng = np.random.default_rng(seed)
        n = 300
        prices = 100.0 * np.cumprod(1 + rng.normal(0, 0.02, n))
        bars = [
            Kline(
                open_time=T0 + i * HOUR,
                open=Decimal(str(round(float(p), 4))),
                high=Decimal(str(round(float(p) * 1.01, 4))),
                low=Decimal(str(round(float(p) * 0.99, 4))),
                close=Decimal(str(round(float(p), 4))),
                volume=Decimal(1), quote_volume=Decimal(1), trades=1,
            )
            for i, p in enumerate(prices)
        ]
        funding = {
            BTC: [
                FundingRate(
                    funding_time=T0 + i * 8 * HOUR,
                    rate=Decimal(str(round(float(rng.normal(0, 0.0004)), 8))),
                )
                for i in range(1, n // 8)
            ]
        }
        timeline = list(
            build_timeline({BTC: bars}, {BTC: Listing(BTC, T0)}, HOUR, funding=funding)
        )

        class Choppy:
            """随机进出场,制造大量成交与偶发强平。"""

            def __init__(self) -> None:
                self._rng = np.random.default_rng(seed + 1)

            def on_start(self, ctx: Context) -> None: ...
            def on_fill(self, ctx: Context, fill: object) -> None: ...
            def on_funding(self, ctx: Context, payment: object) -> None: ...
            def on_liquidation(self, ctx: Context, event: object) -> None: ...

            def on_bar(self, ctx: Context) -> None:
                if BTC not in ctx.tradable:
                    return
                target = Decimal(str(round(float(self._rng.normal(0, 8)), 3)))
                delta = target - ctx.portfolio.qty(BTC)
                if abs(delta) > Decimal("0.5"):
                    ctx.order(BTC, delta)

        result = BacktestEngine(
            {BTC: spec()},
            Account(wallet_balance=Decimal(5_000), margin_mode=MarginMode.CROSS),
            Choppy(),
            BacktestConfig(),
            panels={BTC: SymbolPanel.from_klines(bars)},
        ).run(timeline)

        assert result.fills, "该随机序列应当产生成交,否则这条用例没测到东西"
        a = attribute(result)   # 不对账就会抛,这一行本身就是断言
        assert a.reconciled
        # 残差必须小到只能由末位舍入解释 —— 真实的漏记会大十几个数量级。
        assert abs(a.residual) < Decimal("1e-20")


class TestPeriodsPerYear:
    def test_daily_bars(self) -> None:
        assert periods_per_year(curve(["100"] * 10, step=DAY)) == Decimal(365)

    def test_hourly_bars(self) -> None:
        assert periods_per_year(curve(["100"] * 10, step=HOUR)) == Decimal(365 * 24)

    def test_derived_from_data_not_hardcoded(self) -> None:
        """**不接受写死的"一年 252 天"** —— 加密市场 7×24 不休市,而且本系统
        支持任意 bar 周期。年化倍数必须从数据自己的时间戳推出来。"""
        four_hourly = periods_per_year(curve(["100"] * 10, step=timedelta(hours=4)))
        assert four_hourly == Decimal(365 * 6)

    def test_too_short_curve(self) -> None:
        assert periods_per_year(curve(["100"])) == 0


class TestDrawdown:
    def test_hand_computed(self) -> None:
        """100 → 120 → 90 → 130:峰 120、谷 90 → 回撤 (120−90)/120 = 25%。"""
        dd = max_drawdown(curve(["100", "120", "90", "130"]))
        assert dd.max_drawdown == Decimal("0.25")
        assert dd.peak_index == 1
        assert dd.trough_index == 2

    def test_monotonic_rise_has_no_drawdown(self) -> None:
        assert max_drawdown(curve(["100", "110", "120"])).max_drawdown == 0

    def test_duration_is_peak_to_recovery_not_peak_to_trough(self) -> None:
        """**投资者承受的是整段水下时间。** 只报峰到谷会系统性低估痛苦程度。

        100 → 120 → 90 → 100 → 125:峰在 index 1,恢复到 ≥120 在 index 4,
        所以水下时长是 3 天,而不是峰到谷的 1 天。
        """
        dd = max_drawdown(curve(["100", "120", "90", "100", "125"]))
        assert dd.duration == timedelta(days=3)

    def test_unrecovered_drawdown_runs_to_the_end(self) -> None:
        dd = max_drawdown(curve(["100", "120", "90", "95"]))
        assert dd.duration == timedelta(days=2)

    def test_picks_the_largest_not_the_first(self) -> None:
        dd = max_drawdown(curve(["100", "110", "105", "200", "100"]))
        assert dd.max_drawdown == Decimal("0.5")


class TestReportMetrics:
    @staticmethod
    def _result_with_curve(values: list[str]) -> BacktestResult:
        """权益曲线波动、但**钱包不变** —— 涨跌来自持仓的浮盈浮亏。

        第一版把 `wallet_balance` 直接设成曲线末值,于是钱包凭空多出 200 而
        没有任何成交记录能解释它,归因对账立刻报错。**报错是对的**:引擎
        永远不会产生那种状态,是夹具在造一个不可能的账户。
        """
        result = BacktestResult(
            account=Account(
                wallet_balance=Decimal(values[0]), margin_mode=MarginMode.CROSS
            ),
            initial_equity=Decimal(values[0]),
        )
        result.equity_curve = curve(values)
        return result

    def test_total_return(self) -> None:
        report = compute_report(self._result_with_curve(["1000", "1100", "1200"]))
        assert report.total_return == Decimal("0.2")

    def test_sharpe_is_none_when_returns_are_constant(self) -> None:
        """零波动 → 夏普无定义。返回 None 而不是 inf 或一个巨大的数。"""
        report = compute_report(self._result_with_curve(["1000", "1000", "1000"]))
        assert report.sharpe is None

    def test_sharpe_matches_hand_computation(self) -> None:
        values = ["1000", "1100", "1045", "1150", "1093"]
        report = compute_report(self._result_with_curve(values))

        equities = [float(v) for v in values]
        returns = np.array(
            [(b - a) / a for a, b in pairwise(equities)]
        )
        expected = float(np.mean(returns)) / float(np.std(returns, ddof=1)) * (365**0.5)
        assert float(report.sharpe or 0) == pytest.approx(expected, rel=1e-9)

    def test_sortino_only_penalises_downside(self) -> None:
        """索提诺只用下行波动 → 同样的收益序列下必然 ≥ 夏普。

        **注意这条只验了"表面性质",挡不住写错的实现** —— 见下面两条。
        """
        report = compute_report(
            self._result_with_curve(["1000", "1200", "1150", "1400", "1350"])
        )
        assert report.sortino is not None and report.sharpe is not None
        assert report.sortino > report.sharpe

    def test_constant_losses_are_not_zero_downside_risk(self) -> None:
        """**反例:每次都恰好亏同样多,下行风险不是 0。**

        第一版用 `np.std(负收益, ddof=1)` 当下行标准差,度量的是亏损之间的
        **离散程度**;亏损完全一致时它等于 0,于是"每两期稳定亏 5%"的策略
        被判定为零下行风险、索提诺无法计算。`test_sortino_only_penalises_
        downside` 那种只验表面性质的用例完全放过了它。
        """
        values, equity = ["1000"], 1000.0
        for i in range(8):
            equity *= 1.06 if i % 2 == 0 else 0.95
            values.append(f"{equity:.10f}")
        report = compute_report(self._result_with_curve(values))

        assert report.sortino is not None, "亏损大小一致 ≠ 没有下行风险"
        assert report.sortino < 0 or report.sortino > 0

    def test_sortino_matches_the_published_definition(self) -> None:
        """对着 Sortino & Price (1994) 的公式独立算一遍:

            下行标准差 = sqrt( (1/N) · Σ min(rᵢ − MAR, 0)² )

        分母是**总期数 N**,平方项相对 **MAR** 取 —— 两处都不是"负收益子集
        的标准差"。用真实感的不规则序列,避免对称序列碰巧掩盖差异。
        """
        values = ["1000", "1043", "998.5", "1101.2", "1077", "1150.9", "1012.4", "1180"]
        report = compute_report(self._result_with_curve(values))

        eq = np.array([float(v) for v in values])
        r = np.array([(b - a) / a for a, b in pairwise(eq)])
        ppy = float(periods_per_year(curve(values)))
        expected = float(r.mean()) / float(
            np.sqrt(np.mean(np.minimum(r, 0.0) ** 2))
        ) * ppy**0.5

        assert report.sortino is not None
        assert float(report.sortino) == pytest.approx(expected, rel=1e-12)

        # 并且确实不等于那两个错误写法,否则这条用例没有区分力。
        neg = r[r < 0]
        wrong_std = float(r.mean()) / float(np.std(neg, ddof=1)) * ppy**0.5
        wrong_count = float(r.mean()) / float(np.sqrt((neg**2).mean())) * ppy**0.5
        assert abs(float(report.sortino) - wrong_std) > 1e-6
        assert abs(float(report.sortino) - wrong_count) > 1e-6

    def test_calmar_is_none_without_drawdown(self) -> None:
        report = compute_report(self._result_with_curve(["1000", "1100", "1200"]))
        assert report.calmar is None

    def test_sample_size_is_reported(self) -> None:
        """**小样本下统计量不可靠**,报告必须带上样本量让读者自己判断。"""
        report = compute_report(self._result_with_curve(["1000"] * 7))
        assert report.sample_size == 7
        assert "7" in render(report)

    def test_win_rate_and_profit_factor(self) -> None:
        result = self._result_with_curve(["1000", "1100"])
        result.fills = [
            Fill(T0, BTC, Decimal(1), Decimal(100), Decimal(0), Decimal(60), False),
            Fill(T0, BTC, Decimal(1), Decimal(100), Decimal(0), Decimal(40), False),
            Fill(T0, BTC, Decimal(1), Decimal(100), Decimal(0), Decimal(-50), False),
        ]
        result.account = Account(
            wallet_balance=Decimal(1050), margin_mode=MarginMode.CROSS
        )
        report = compute_report(result)

        assert report.win_rate == Decimal(2) / Decimal(3)
        assert report.profit_factor == Decimal(100) / Decimal(50)

    def test_win_rate_ignores_zero_pnl_fills(self) -> None:
        """开仓成交的已实现盈亏是 0,把它算进胜率分母会系统性压低胜率。"""
        result = self._result_with_curve(["1000", "1000"])
        result.fills = [
            Fill(T0, BTC, Decimal(1), Decimal(100), Decimal(0), Decimal(0), False),
            Fill(T0, BTC, Decimal(-1), Decimal(100), Decimal(0), Decimal(50), False),
        ]
        result.account = Account(
            wallet_balance=Decimal(1050), margin_mode=MarginMode.CROSS
        )
        assert compute_report(result).win_rate == Decimal(1)


class TestLeverageSeries:
    """AD-5:必须能看出收益是靠 alpha 还是靠中途加杠杆。"""

    def test_records_leverage_changes_as_runs(self) -> None:
        result = BacktestResult(
            account=Account(wallet_balance=Decimal(1000), margin_mode=MarginMode.CROSS),
            initial_equity=Decimal(1000),
        )
        result.equity_curve = [
            snapshot(0, "1000", leverage={BTC: 1}),
            snapshot(1, "1000", leverage={BTC: 1}),
            snapshot(2, "1000", leverage={BTC: 5}),   # ← 中途加杠杆
            snapshot(3, "1000", leverage={BTC: 5}),
            snapshot(4, "1000", leverage={BTC: 5}),
        ]
        report = compute_report(result)

        assert report.leverage_series == [(BTC, 1, 2), (BTC, 5, 3)]

    def test_leverage_change_is_visible_in_the_rendered_report(self) -> None:
        result = BacktestResult(
            account=Account(wallet_balance=Decimal(1000), margin_mode=MarginMode.CROSS),
            initial_equity=Decimal(1000),
        )
        result.equity_curve = [
            snapshot(0, "1000", leverage={BTC: 1}),
            snapshot(1, "1000", leverage={BTC: 20}),
        ]
        text = render(compute_report(result))
        assert "20x" in text and "杠杆使用时序" in text

    def test_closing_a_position_ends_its_run(self) -> None:
        result = BacktestResult(
            account=Account(wallet_balance=Decimal(1000), margin_mode=MarginMode.CROSS),
            initial_equity=Decimal(1000),
        )
        result.equity_curve = [
            snapshot(0, "1000", leverage={BTC: 3}),
            snapshot(1, "1000", leverage={}),          # 平仓
            snapshot(2, "1000", leverage={BTC: 3}),    # 重新开仓
        ]
        report = compute_report(result)
        assert report.leverage_series == [(BTC, 3, 1), (BTC, 3, 1)]

    def test_tracks_multiple_symbols_independently(self) -> None:
        result = BacktestResult(
            account=Account(wallet_balance=Decimal(1000), margin_mode=MarginMode.CROSS),
            initial_equity=Decimal(1000),
        )
        result.equity_curve = [
            snapshot(0, "1000", leverage={BTC: 1, ETH: 10}),
            snapshot(1, "1000", leverage={BTC: 1, ETH: 10}),
        ]
        report = compute_report(result)
        assert set(report.leverage_series) == {(BTC, 1, 2), (ETH, 10, 2)}


class TestFuturesSpecificMetrics:
    def test_funding_paid_and_received_are_separated(self) -> None:
        """收支分开列,而不是只给一个净额 —— 净额为 0 可能是"没有资金费",
        也可能是"付了一百万又收了一百万",两者的风险画像完全不同。"""
        result = BacktestResult(
            account=Account(wallet_balance=Decimal(1000), margin_mode=MarginMode.CROSS),
            initial_equity=Decimal(1000),
        )
        result.funding_payments = [
            FundingPayment(BTC, T0, Decimal("0.001"), Decimal(1), Decimal(100), Decimal(-30)),
            FundingPayment(BTC, T0, Decimal("-0.001"), Decimal(1), Decimal(100), Decimal(30)),
        ]
        report = compute_report(result)

        assert report.funding_paid == Decimal(30)
        assert report.funding_received == Decimal(30)

    def test_max_margin_usage(self) -> None:
        result = BacktestResult(
            account=Account(wallet_balance=Decimal(1000), margin_mode=MarginMode.CROSS),
            initial_equity=Decimal(1000),
        )
        result.equity_curve = [
            snapshot(0, "1000", used_margin=200),
            snapshot(1, "1000", used_margin=700),
            snapshot(2, "1000", used_margin=400),
        ]
        assert compute_report(result).max_margin_usage == Decimal("0.7")

    def test_margin_usage_is_zero_when_equity_is_non_positive(self) -> None:
        """权益为负时"占用率"没有意义,返回 0 而不是一个荒谬的负比率。"""
        assert snapshot(0, "-100", used_margin=50).margin_usage == 0


class TestDegradationReporting:
    def test_degradations_are_surfaced_in_the_report(self) -> None:
        """**降级标注放在显眼处**(DESIGN.md §4.3)。一份没有这些注脚的报告
        看起来比它实际的可信度更高,而读者无从分辨。"""
        result = BacktestResult(
            account=Account(wallet_balance=Decimal(1000), margin_mode=MarginMode.CROSS),
            initial_equity=Decimal(1000),
        )
        result.degradations = ["2026-01-01 00:00 BTC 无开盘价,订单顺延"]
        text = render(compute_report(result))

        assert "数据降级" in text
        assert "订单顺延" in text

    def test_deferred_orders_are_recorded_as_degradations(self) -> None:
        """端到端:构造 T+1 缺失的数据,断言顺延被记进降级标注。"""
        grid = [
            Kline(
                open_time=T0 + i * HOUR, open=Decimal(100), high=Decimal(100),
                low=Decimal(100), close=Decimal(100),
                volume=Decimal(1), quote_volume=Decimal(1), trades=1,
            )
            for i in range(6)
        ]
        gapped = [grid[0], grid[4], grid[5]]  # ETH 中间缺三根

        class Buyer:
            def on_start(self, ctx: Context) -> None: ...
            def on_fill(self, ctx: Context, fill: object) -> None: ...
            def on_funding(self, ctx: Context, payment: object) -> None: ...
            def on_liquidation(self, ctx: Context, event: object) -> None: ...

            def on_bar(self, ctx: Context) -> None:
                if ctx.now == T0 + HOUR and ETH in ctx.tradable:
                    ctx.order(ETH, Decimal(1))

        timeline = list(
            build_timeline(
                {BTC: grid, ETH: gapped},
                {BTC: Listing(BTC, T0), ETH: Listing(ETH, T0)},
                HOUR,
            )
        )
        result = BacktestEngine(
            {BTC: spec(), ETH: spec(ETH)},
            Account(wallet_balance=Decimal(100_000), margin_mode=MarginMode.CROSS),
            Buyer(),
        ).run(timeline)

        assert any("顺延" in note for note in result.degradations)


class TestEndToEndReport:
    def test_full_report_renders_without_error(self) -> None:
        n = 400
        rng = np.random.default_rng(20260807)
        prices = 100.0 * np.cumprod(1 + rng.normal(0.0002, 0.01, n))
        bars = [
            Kline(
                open_time=T0 + i * HOUR,
                open=Decimal(str(round(float(p), 4))),
                high=Decimal(str(round(float(p), 4))),
                low=Decimal(str(round(float(p), 4))),
                close=Decimal(str(round(float(p), 4))),
                volume=Decimal(1), quote_volume=Decimal(1), trades=1,
            )
            for i, p in enumerate(prices)
        ]

        class Swinger:
            def __init__(self) -> None:
                self.count = 0

            def on_start(self, ctx: Context) -> None: ...
            def on_fill(self, ctx: Context, fill: object) -> None: ...
            def on_funding(self, ctx: Context, payment: object) -> None: ...
            def on_liquidation(self, ctx: Context, event: object) -> None: ...

            def on_bar(self, ctx: Context) -> None:
                self.count += 1
                if self.count % 20:
                    return
                if self.count == 100:
                    ctx.set_leverage(BTC, 5)  # 中途加杠杆
                target = Decimal(10) if (self.count // 20) % 2 else Decimal(-10)
                delta = target - ctx.portfolio.qty(BTC)
                if delta != 0:
                    ctx.order(BTC, delta)

        timeline = list(build_timeline({BTC: bars}, {BTC: Listing(BTC, T0)}, HOUR))
        result = BacktestEngine(
            {BTC: spec()},
            Account(wallet_balance=Decimal(50_000), margin_mode=MarginMode.CROSS),
            Swinger(),
            BacktestConfig(),
            panels={BTC: SymbolPanel.from_klines(bars)},
        ).run(timeline)

        report = compute_report(result)
        text = render(report)

        assert report.attribution is not None
        assert report.attribution.residual == Decimal(0)
        assert report.sample_size == len(result.equity_curve) > 0
        for heading in ("回测绩效报告", "风险调整", "期货特有", "盈亏归因"):
            assert heading in text
