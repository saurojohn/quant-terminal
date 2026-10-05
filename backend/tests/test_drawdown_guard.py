"""回撤 / 日亏熔断判定(纯函数)。

这个函数决定要不要停止一个正在用真实资金交易的账户。误判两个方向的代价
都很大:漏判 = 继续亏;误判 = 把一个健康账户停掉。所以两边都要钉住。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.services.drawdown_guard import EquityPoint, evaluate

NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)


def series(*pairs: tuple[int, str]) -> list[EquityPoint]:
    """`(小时前, 权益)` → 按时间升序的采样序列。"""
    return [
        EquityPoint(ts=NOW - timedelta(hours=h), equity=Decimal(v))
        for h, v in sorted(pairs, key=lambda p: -p[0])
    ]


def check(history, current, *, dd=None, daily=None):
    return evaluate(
        history,
        current_equity=Decimal(current),
        now=NOW,
        max_drawdown_pct=Decimal(dd) if dd else None,
        max_daily_loss_pct=Decimal(daily) if daily else None,
    )


class TestDrawdown:
    def test_breaches_when_the_drop_from_peak_reaches_the_limit(self) -> None:
        # 峰值 100000 → 现在 85000,跌 15%,阈值 15%
        breach = check(series((10, "100000"), (5, "95000")), "85000", dd="0.15")
        assert breach is not None
        assert breach.kind == "drawdown"
        assert breach.observed == Decimal("0.15")

    def test_does_not_breach_just_below_the_limit(self) -> None:
        assert check(series((10, "100000")), "85001", dd="0.15") is None

    def test_peak_is_the_historical_high_not_the_starting_point(self) -> None:
        """从 10 万涨到 15 万再跌回 12 万:相对起点还在赚,相对高点已经
        跌了 20%。**回撤看的是后者**——只盯起点会让一轮大涨之后的崩塌
        完全不触发。"""
        breach = check(series((10, "100000"), (5, "150000")), "120000", dd="0.15")
        assert breach is not None
        assert breach.observed == Decimal("0.20")

    def test_current_equity_counts_toward_the_peak(self) -> None:
        """两次采样之间账户可能创了新高——当前值也要参与取峰值,否则那段
        涨幅会被算成回撤。这里当前值就是最高点,跌幅为 0。"""
        assert check(series((10, "100000")), "200000", dd="0.15") is None

    def test_a_rising_account_never_breaches(self) -> None:
        assert check(series((10, "100000"), (5, "110000")), "120000", dd="0.15") is None


class TestDailyLoss:
    def test_breaches_on_a_fast_drop_within_the_window(self) -> None:
        breach = check(series((20, "100000")), "89000", daily="0.10")
        assert breach is not None
        assert breach.kind == "daily_loss"

    def test_ignores_points_older_than_the_window(self) -> None:
        """30 小时前的 20 万不该当作今天的基线——它在窗口之外。
        窗口内的基线是 10 万,现在 9.5 万,跌 5%,不到 10%。"""
        assert check(series((30, "200000"), (20, "100000")), "95000", daily="0.10") is None

    def test_uses_a_rolling_window_not_the_calendar_day(self) -> None:
        """自然日会制造一个午夜重置的漏洞:23:50 亏到边缘、00:00 基线一换、
        接着再亏一天。这里窗口起点是"此刻往前 24 小时",跨不跨午夜都一样。"""
        # 23 小时前(跨了午夜)的采样仍在窗口内,必须被当作基线。
        breach = check(series((23, "100000")), "85000", daily="0.10")
        assert breach is not None

    def test_falls_back_to_the_earliest_sample_when_the_window_is_empty(self) -> None:
        """采样刚开始、或 worker 停过一段时,窗口内可能一条都没有。
        **不能放弃判定**——那等于在系统刚恢复、最需要看住的时候开闸。"""
        breach = check(series((40, "100000")), "80000", daily="0.10")
        assert breach is not None
        assert breach.observed == Decimal("0.20")


class TestNoFalsePositives:
    def test_empty_history_never_breaches(self) -> None:
        """账户刚建、还没采过样:没有任何基线。**把"不知道"当成"出事了"
        会在每个新账户的第一次 tick 就把它停掉。**"""
        assert check([], "50000", dd="0.15", daily="0.10") is None

    def test_thresholds_left_unset_are_not_enforced(self) -> None:
        """两个阈值都可空(模拟盘账户可以不填)。不填 = 不检查,不是 = 0。"""
        assert check(series((10, "100000")), "1", dd=None, daily=None) is None

    def test_a_zero_threshold_is_treated_as_unset(self) -> None:
        """0 作为阈值意味着"跌 0% 就熔断",任何账户都会立刻停——那显然是
        误填而不是意图,按未设置处理。"""
        assert check(series((10, "100000")), "50000", dd="0") is None

    def test_a_zero_peak_does_not_divide_by_zero(self) -> None:
        assert check(series((10, "0")), "0", dd="0.15") is None


class TestPrecedence:
    def test_drawdown_is_reported_when_both_would_breach(self) -> None:
        """两条都命中时只报回撤:熔断是二元的,报两条不会让系统停得更彻底,
        只会让告警更难读。回撤衡量累计损失、量级更大,更贴近"发生了什么"。"""
        breach = check(series((10, "100000")), "50000", dd="0.15", daily="0.10")
        assert breach is not None
        assert breach.kind == "drawdown"

    def test_daily_loss_still_fires_when_drawdown_is_not_configured(self) -> None:
        breach = check(series((10, "100000")), "50000", dd=None, daily="0.10")
        assert breach is not None
        assert breach.kind == "daily_loss"


class TestReason:
    def test_the_reason_carries_both_numbers_and_the_limit(self) -> None:
        """这段文字会直接进 `kill_switch_reason` 和 Telegram 告警——
        看到它的人正在半夜排查,必须一眼看出跌了多少、阈值是多少。"""
        breach = check(series((10, "100000")), "85000", dd="0.15")
        assert breach is not None
        assert "100000" in breach.reason
        assert "85000" in breach.reason
        assert "15.00%" in breach.reason


class TestHistoricalPeak:
    """调用方只取最近一段采样时,更早的高点由 `historical_peak` 补上。"""

    def test_peak_older_than_the_fetched_history_still_counts(self) -> None:
        recent = series((20, "90"), (10, "88"))
        # 取回来的采样里最高 90,单看这段跌幅只有 ~4.4%;但窗口里更早有过 100。
        assert check(recent, "86", dd="0.1") is None
        breach = evaluate(
            recent,
            current_equity=Decimal(86),
            now=NOW,
            max_drawdown_pct=Decimal("0.1"),
            max_daily_loss_pct=None,
            historical_peak=Decimal(100),
        )
        assert breach is not None and breach.kind == "drawdown"

    def test_a_lower_historical_peak_changes_nothing(self) -> None:
        recent = series((20, "100"), (10, "95"))
        assert evaluate(
            recent,
            current_equity=Decimal(95),
            now=NOW,
            max_drawdown_pct=Decimal("0.1"),
            max_daily_loss_pct=None,
            historical_peak=Decimal(50),
        ) is None
