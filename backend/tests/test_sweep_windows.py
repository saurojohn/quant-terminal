"""多窗口样本外切分(`sweep_grid.split_windows`)。

这个模块是纯函数,不碰数据库,所以这里全是同步单测——真正过 API/worker 的
验证在 `test_backtest_api.py::TestWindowSweep`。
"""

from datetime import UTC, datetime, timedelta
from itertools import pairwise

import pytest

from app.services.sweep_grid import (
    MAX_SWEEP_WINDOWS,
    SweepWindowError,
    split_windows,
    window_label,
)

H1 = timedelta(hours=1)


def dt(month: int, day: int, hour: int = 0) -> datetime:
    return datetime(2025, month, day, hour, tzinfo=UTC)


class TestSplitWindows:
    def test_one_window_is_the_whole_range_unchanged(self) -> None:
        """段数 1 必须与"根本没开这个功能"逐字节一致。"""
        assert split_windows(dt(1, 1), dt(7, 1), 1, H1) == [(dt(1, 1), dt(7, 1))]

    def test_windows_are_contiguous_and_cover_the_whole_range(self) -> None:
        windows = split_windows(dt(1, 1), dt(7, 1), 3, H1)
        assert len(windows) == 3
        assert windows[0][0] == dt(1, 1)
        assert windows[-1][1] == dt(7, 1)

    def test_the_boundary_bar_belongs_to_exactly_one_window(self) -> None:
        """**决定性的一条。** `load_klines` 两端都是闭区间,照直等分切出来的
        相邻两段会共用边界那根 bar —— 一个自称"样本外"的功能里出现重叠样本。
        把右端点那句 `- interval_delta` 去掉,这条立刻变红。"""
        windows = split_windows(dt(1, 1), dt(7, 1), 4, H1)
        for (_, prev_end), (next_start, _) in pairwise(windows):
            assert prev_end < next_start, "相邻窗口的闭区间端点重叠了"
            assert next_start - prev_end == H1, "两段之间不该有除边界外的空洞"

    def test_the_gap_follows_the_interval_not_a_hardcoded_hour(self) -> None:
        # 5 分钟周期上退让一个小时会白扔掉 11 根 bar。
        windows = split_windows(dt(1, 1), dt(7, 1), 4, timedelta(minutes=5))
        assert windows[1][0] - windows[0][1] == timedelta(minutes=5)

    def test_rounding_remainder_lands_only_on_the_last_window(self) -> None:
        """每段从 `start + i*步长` 从头算,而不是"上一段终点 + 步长"。
        后者会把每次除法的余数一路攒起来,段数越多末尾偏得越离谱。"""
        # 7 段除不尽的区间:总长 100 天 + 7 小时。
        start, end = dt(1, 1), dt(1, 1) + timedelta(days=100, hours=7)
        windows = split_windows(start, end, 7, H1)
        assert windows[-1][1] == end
        # **必须把最后一段也算进来。** 第一版这里写的是 `windows[:-1]`,
        # 而余数正好只落在最后一段上——测试恰好瞎在唯一会出问题的地方,
        # 对着一个真会漂移的实现照样是绿的(实测末段 14天13小时 vs 其余
        # 14天6小时)。全部窗口一起比,漂移无处可藏。
        lengths = [w_end - w_start for w_start, w_end in windows]
        assert max(lengths) - min(lengths) <= H1

    def test_it_refuses_windows_too_short_to_warm_up_in(self) -> None:
        """每段都要重新预热(数据从这一段自己的 start 读起),段太短的话
        量到的主要是预热期而不是策略。"""
        with pytest.raises(SweepWindowError, match="预热"):
            split_windows(dt(1, 1), dt(1, 20), 10, H1)  # 每段约 45 根

    def test_the_short_window_check_counts_bars_not_days(self) -> None:
        # 同样是 19 天切 10 段,1 分钟周期上每段有 2700 根,完全够用。
        windows = split_windows(dt(1, 1), dt(1, 20), 10, timedelta(minutes=1))
        assert len(windows) == 10

    def test_a_single_window_is_never_rejected_for_being_short(self) -> None:
        """**这条约束是"切开"带来的,没切就不该管。** 拿它去拦一个整段跑的
        短区间回测,等于借着新功能给旧路径加了一条新门槛——那种区间此前一直
        能跑,而且用户根本没要求切分。(实测:它当场弄红了四个既有测试。)"""
        assert split_windows(dt(1, 1), dt(1, 5), 1, H1) == [(dt(1, 1), dt(1, 5))]

    @pytest.mark.parametrize("count", [0, -1, MAX_SWEEP_WINDOWS + 1])
    def test_it_rejects_out_of_range_counts(self, count: int) -> None:
        with pytest.raises(SweepWindowError):
            split_windows(dt(1, 1), dt(7, 1), count, H1)

    def test_it_rejects_a_backwards_range(self) -> None:
        with pytest.raises(SweepWindowError, match="晚于"):
            split_windows(dt(7, 1), dt(1, 1), 3, H1)


class TestWindowLabel:
    def test_it_carries_both_the_ordinal_and_the_dates(self) -> None:
        # 只有序号看不出这段是什么行情,只有日期在十几行里又对不齐顺序。
        label = window_label(0, 3, (dt(1, 1), dt(3, 1)))
        assert label == "1/3 2025-01-01 00:00→2025-03-01 00:00"

    def test_adjacent_labels_do_not_read_as_overlapping(self) -> None:
        """**只截到日期的话,相邻两段会显示成共用了一天**——而这个功能的
        全部卖点就是它们不重叠。实测切三段的真实边界是 07:00 与 08:00。"""
        windows = split_windows(dt(1, 1), dt(7, 1), 3, H1)
        labels = [window_label(i, 3, w) for i, w in enumerate(windows)]
        ends = [lb.split("→")[1] for lb in labels]
        starts = [lb.split("→")[0].split(" ", 1)[1] for lb in labels]
        for prev_end, next_start in zip(ends[:-1], starts[1:], strict=True):
            assert prev_end != next_start, f"{prev_end} 与 {next_start} 看起来重叠"

    def test_the_ordinal_is_one_based(self) -> None:
        assert window_label(2, 3, (dt(5, 1), dt(7, 1))).startswith("3/3")
