"""参数网格展开(功能 #5)。

纯函数,不碰数据库——网格展开出错的后果是"排了几十个不该排的任务",
在这一层就能挡住的东西不该留到 HTTP 层才发现。
"""

import pytest

from app.services.sweep_grid import MAX_SWEEP_POINTS, SweepGridError, expand_grid


class TestExpandGrid:
    def test_single_axis_becomes_one_point_per_value(self) -> None:
        assert expand_grid({"top_n": [1, 2, 3]}) == [
            {"top_n": 1},
            {"top_n": 2},
            {"top_n": 3},
        ]

    def test_two_axes_produce_the_cartesian_product(self) -> None:
        points = expand_grid({"top_n": [1, 2], "lookback": [10, 20]})
        # 参数名排序后 `lookback` 是外层轴,`top_n` 变化最快。
        assert points == [
            {"lookback": 10, "top_n": 1},
            {"lookback": 10, "top_n": 2},
            {"lookback": 20, "top_n": 1},
            {"lookback": 20, "top_n": 2},
        ]

    def test_order_is_deterministic_regardless_of_dict_insertion_order(self) -> None:
        """同一份网格提交两次必须得到同样顺序的点——结果表是按点顺序排的,
        顺序抖动会让人对着两次扫描比对时看错行。"""
        a = expand_grid({"b": [1, 2], "a": ["x", "y"]})
        b = expand_grid({"a": ["x", "y"], "b": [1, 2]})
        assert a == b

    def test_empty_grid_is_rejected(self) -> None:
        with pytest.raises(SweepGridError, match="为空"):
            expand_grid({})

    def test_axis_with_no_values_is_rejected(self) -> None:
        with pytest.raises(SweepGridError, match="没有给出任何取值"):
            expand_grid({"top_n": []})

    def test_duplicate_values_are_rejected_rather_than_silently_deduped(self) -> None:
        """悄悄去重会让"我明明写了 4 个取值,怎么只有 3 行"变成一个谜;
        照跑则会白白花一倍时间跑出两行一模一样的结果。两者都不如直说。"""
        with pytest.raises(SweepGridError, match="重复"):
            expand_grid({"top_n": [1, 2, 2]})

    def test_combination_count_over_the_cap_is_rejected(self) -> None:
        """**每个点都是一次完整回测。** 三个参数各取五档就是 125 次,提交的
        人多半没意识到自己按下的是多大一个按钮。"""
        grid = {"a": list(range(5)), "b": list(range(5)), "c": list(range(5))}
        with pytest.raises(SweepGridError, match="125 个点"):
            expand_grid(grid)

    def test_exactly_at_the_cap_is_allowed(self) -> None:
        """上限是"超过才拒绝",不是"接近就拒绝"。"""
        grid = {"a": list(range(8)), "b": list(range(8))}
        assert len(expand_grid(grid)) == MAX_SWEEP_POINTS

    def test_unhashable_values_are_handled(self) -> None:
        """参数 schema 不禁止列表型参数,去重不能假设取值可哈希。"""
        points = expand_grid({"weights": [[1, 2], [3, 4]]})
        assert points == [{"weights": [1, 2]}, {"weights": [3, 4]}]
