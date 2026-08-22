"""实盘/模拟盘与回测的并排比较(纯函数)。

最要紧的一条在 `TestSamplingAlignment`:不先对齐采样频率,算出来的夏普
系统性地让实盘显得更差,而那会让人去改一个根本没坏的策略。
"""

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.live_vs_backtest import MIN_POINTS, MIN_SPAN_DAYS, compare, resample

T0 = datetime(2026, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Point:
    ts: datetime
    equity: Decimal


def curve(step: timedelta, equities: list[float]) -> list[Point]:
    return [Point(T0 + step * i, Decimal(str(e))) for i, e in enumerate(equities)]


def flat(step: timedelta, n: int, value: float = 100.0) -> list[Point]:
    return curve(step, [value] * n)


def wobbly(step: timedelta, n: int, amplitude: float = 1.0) -> list[Point]:
    """一条带确定性波动的曲线——`Math.random` 在测试里没法复现。"""
    return curve(step, [100.0 + amplitude * math.sin(i / 3) + i * 0.01 for i in range(n)])


class TestResample:
    def test_takes_the_last_sample_at_or_before_each_grid_point(self) -> None:
        """取"之前最近的一次"而不是插值:权益不是连续量,插值会凭空造出
        一条更平滑的曲线,而平滑正好会让夏普虚高。"""
        source = curve(timedelta(minutes=5), [100, 101, 102, 103, 104, 105, 106])
        out = resample(source, 900)  # 15 分钟
        assert [float(p.equity) for p in out] == [100, 103, 106]

    def test_a_non_positive_interval_returns_the_curve_untouched(self) -> None:
        source = curve(timedelta(minutes=5), [100, 101, 102])
        assert len(resample(source, 0)) == 3

    def test_a_curve_shorter_than_one_grid_step_is_untouched(self) -> None:
        assert len(resample(curve(timedelta(minutes=5), [100]), 900)) == 1

    def test_upsampling_repeats_rather_than_inventing_values(self) -> None:
        """格点比原始采样还密时,重复上一个已知值——不能凭空造出中间态。"""
        source = curve(timedelta(hours=1), [100, 110])
        out = resample(source, 1800)  # 30 分钟
        assert [float(p.equity) for p in out] == [100, 100, 110]


class TestSamplingAlignment:
    """**这个模块存在的核心理由。**"""

    def test_the_live_curve_is_resampled_to_the_backtest_interval(self) -> None:
        backtest = flat(timedelta(hours=1), 50)
        live = flat(timedelta(minutes=5), 50 * 12)

        result = compare(backtest, live)
        assert result.resampled_to_seconds == pytest.approx(3600)
        assert result.live is not None
        assert result.live.sample_interval_seconds == pytest.approx(3600)

    def test_without_alignment_the_live_sharpe_would_be_systematically_worse(self) -> None:
        """同一条走势,只是采得更密,夏普不该因此变差——它变差是采样频率
        的假象,不是策略退化。

        这里把"同一条走势"做成 5 分钟采样版和 1 小时采样版:对齐之后两边
        的夏普应当接近;不对齐的话高频那份会明显更低。
        """
        hourly = wobbly(timedelta(hours=1), 24 * 30)
        # 同样的走势,但每小时多采 11 个点(小时点上取值完全一致)。
        dense: list[Point] = []
        for i in range(24 * 30 - 1):
            for k in range(12):
                dense.append(
                    Point(
                        hourly[i].ts + timedelta(minutes=5 * k),
                        hourly[i].equity
                        + (hourly[i + 1].equity - hourly[i].equity) * Decimal(k) / 12,
                    )
                )
        dense.append(hourly[-1])

        aligned = compare(hourly, dense)
        assert aligned.backtest is not None and aligned.live is not None
        assert aligned.backtest.sharpe is not None and aligned.live.sharpe is not None
        # 对齐之后两边看的是同一批小时点,夏普应当非常接近。
        assert float(aligned.live.sharpe) == pytest.approx(float(aligned.backtest.sharpe), rel=0.05)

        # 而不对齐(把稠密曲线当成回测自己的曲线来算)会得到一个明显不同的数。
        unaligned = compare(dense, dense)
        assert unaligned.backtest is not None and unaligned.backtest.sharpe is not None
        assert float(unaligned.backtest.sharpe) != pytest.approx(
            float(aligned.backtest.sharpe), rel=0.05
        )


class TestSampleSizeGuards:
    def test_too_few_live_points_yields_no_metrics_and_says_why(self) -> None:
        """十几个点算出来的夏普是噪声,而它长得和一个真结论一模一样。"""
        backtest = flat(timedelta(hours=1), 100)
        live = flat(timedelta(minutes=5), 20)  # 重采样到 1h 之后只剩 2 个点

        result = compare(backtest, live)
        assert result.live is None
        assert result.backtest is not None
        assert result.note is not None
        assert "再跑一段时间" in result.note

    def test_too_short_a_backtest_is_called_out_separately(self) -> None:
        result = compare(flat(timedelta(hours=1), 5), flat(timedelta(hours=1), 100))
        assert result.backtest is None
        assert result.note is not None
        assert "回测" in result.note

    def test_both_too_short_says_both(self) -> None:
        result = compare(flat(timedelta(hours=1), 3), flat(timedelta(hours=1), 3))
        assert result.note is not None
        assert "两边" in result.note

    def test_exactly_at_the_threshold_is_enough(self) -> None:
        """门槛的语义是"至少要有这么多",不是"必须超过"。"""
        # 跨度也要够——这条测的是点数门槛,别被跨度门槛顺带挡掉。
        step = timedelta(days=1)
        result = compare(wobbly(step, MIN_POINTS), wobbly(step, MIN_POINTS))
        assert result.backtest is not None
        assert result.live is not None
        assert result.note is None


class TestSpanGuard:
    """**点数够不等于跨度够。**

    实测过一次:200 个采样点、跨度 8.3 天,算出来是"年化 3938%、夏普 107",
    而它旁边就摆着回测的"年化 -58%、夏普 -1.44"。数学上没错——把 8 天的走势
    复利到一年就是这个量级——但它没有任何意义,而且长得像一条极好的消息。
    """

    def test_a_short_span_suppresses_annualized_and_sharpe(self) -> None:
        short = wobbly(timedelta(hours=1), 200)  # 200 个点,约 8.3 天
        result = compare(short, short)
        assert result.backtest is not None
        assert result.backtest.points == 200
        assert result.backtest.span_days < MIN_SPAN_DAYS
        assert result.backtest.annualized_return is None
        assert result.backtest.sharpe is None

    def test_but_max_drawdown_is_still_reported(self) -> None:
        """最大回撤是对**观测窗口**的陈述,不是向一年的外推——"这段时间里
        最多回撤了这么多"跨度再短也成立。"""
        short = curve(timedelta(hours=1), [100.0] * 10 + [80.0] + [100.0] * 50)
        result = compare(short, short)
        assert result.backtest is not None
        assert result.backtest.span_days < MIN_SPAN_DAYS
        assert result.backtest.max_drawdown == pytest.approx(Decimal("0.2"))

    def test_the_note_explains_the_blank_cells(self) -> None:
        """不解释一句的话,界面上就是两个没有来由的"—"。"""
        result = compare(wobbly(timedelta(hours=1), 24 * 30), wobbly(timedelta(hours=1), 200))
        assert result.live is not None
        assert result.live.sharpe is None
        assert result.note is not None
        assert "账户" in result.note
        assert "回测" not in result.note.split("的样本跨度")[0]

    def test_a_long_enough_span_gets_everything(self) -> None:
        long = wobbly(timedelta(hours=1), 24 * 30)  # 30 天
        result = compare(long, long)
        assert result.backtest is not None
        assert result.backtest.span_days >= MIN_SPAN_DAYS
        assert result.backtest.annualized_return is not None
        assert result.backtest.sharpe is not None
        assert result.note is None


class TestMetrics:
    def test_a_flat_curve_has_no_sharpe_and_no_drawdown(self) -> None:
        """波动率为 0 时夏普是 0/0——不能报一个 inf,也不该报 0(那看起来
        像"策略不赚钱",而实际是"这个数算不出来")。"""
        result = compare(flat(timedelta(hours=1), 24 * 30), flat(timedelta(hours=1), 24 * 30))
        assert result.backtest is not None
        assert result.backtest.sharpe is None
        assert result.backtest.max_drawdown == Decimal(0)

    def test_drawdown_is_positive_for_a_decline(self) -> None:
        history = curve(timedelta(hours=1), [100.0] * 10 + [80.0] + [90.0] * 40)
        result = compare(history, history)
        assert result.backtest is not None
        assert result.backtest.max_drawdown == pytest.approx(Decimal("0.2"))

    def test_both_sides_go_through_the_same_metric_code(self) -> None:
        """两边各写一份指标,比较结果就是在骗人。同一条曲线喂给两边,
        每一个指标都必须逐字相同。"""
        history = wobbly(timedelta(hours=1), 24 * 30)
        result = compare(history, history)
        assert result.backtest is not None and result.live is not None
        assert result.backtest.sharpe == result.live.sharpe
        assert result.backtest.annualized_return == result.live.annualized_return
        assert result.backtest.max_drawdown == result.live.max_drawdown

    def test_span_days_is_reported_so_the_reader_can_judge(self) -> None:
        """三周的实盘对三年的回测,年化数字放在一起也需要读者知道这件事。"""
        result = compare(flat(timedelta(hours=1), 24 * 30), flat(timedelta(hours=1), 24 * 7))
        assert result.backtest is not None and result.live is not None
        assert result.backtest.span_days == pytest.approx(30, abs=1)
        assert result.live.span_days == pytest.approx(7, abs=1)


class TestSameCodeAsComputeReport:
    """**这一组是"比较结果可信"的全部依据。**

    实盘那边和回测那边各写一份指标,并排比较就是在骗人——而且是在一个人会
    据此决定"要不要继续跑这个策略"的地方骗人。这里把同一条曲线分别喂给
    `compute_report`(回测报告用的那条路径)和 `compare`,逐位比对。

    实测佐证:账户 51 对回测 #9 的比较结果里,回测那一侧算出的
    sharpe=-0.9397880422548702 / max_drawdown=0.1824444510896965 /
    annualized=-0.4310104600638659,与 `backtest_results.metrics_json` 里
    当初存下的那三个数逐位相同。
    """

    def test_sharpe_drawdown_and_annualized_match_digit_for_digit(self) -> None:
        from app.backtest.engine import BacktestResult, EquitySnapshot
        from app.backtest.metrics import compute_report
        from app.domain.enums import MarginMode
        from app.engine.account import Account

        snapshots = [
            EquitySnapshot(
                ts=point.ts, equity=point.equity, wallet_balance=point.equity,
                used_margin=Decimal(0), gross_exposure=Decimal(0), leverage={},
            )
            for point in wobbly(timedelta(hours=1), 24 * 30, amplitude=3.0)
        ]
        # 钱包余额保持在初始值:曲线的起伏全部来自**未实现**盈亏。
        # `compute_report` 会校验"钱包变动 == 归因分解之和",而这条曲线里
        # 没有任何成交/资金费可以解释钱包变动——让钱包不动才对得上,那也
        # 正是"持仓浮盈浮亏"的真实形状。
        result = BacktestResult(
            account=Account(wallet_balance=snapshots[0].equity, margin_mode=MarginMode.CROSS),
            initial_equity=snapshots[0].equity,
        )
        result.equity_curve = snapshots

        report = compute_report(result)
        comparison = compare(snapshots, snapshots)

        assert comparison.backtest is not None
        assert comparison.backtest.sharpe == report.sharpe
        assert comparison.backtest.max_drawdown == report.drawdown.max_drawdown
        assert comparison.backtest.annualized_return == report.annualized_return
