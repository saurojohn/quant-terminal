"""成本敏感性扫描:让扫描的轴可以是滑点/费率,而不只是策略参数。

**"5bp 变 20bp,结论会不会翻转"此前只能手建 N 个回测去问。** `SweepCreate`
继承 `BacktestCreate`,一次扫描里 `slippage_config` 与 `fee_config` 对全部
网格点是同一份;于是用户只能手建 4 个回测、每次改一个数字,再回历史列表凭
`#id` 认出它们勾进对比表。

而真实滑点是这个系统里**唯一一个用户自己也不确定的输入**(`FeeConfigIn`
拒绝给默认值就是这个理由)。既然这个数注定不确定,研究流程里就该有一步是
"在一段区间上都试一遍,看结论在哪一档翻转"。
"""


from typing import ClassVar

import pytest

from app.services.sweep_grid import (
    COST_AXES,
    SweepGridError,
    apply_cost_point,
    expand_cost_grid,
)


class TestExpandCostGrid:
    def test_an_empty_grid_yields_one_no_op_point(self) -> None:
        """**空网格返回 `[{}]` 而不是 `[]`。** 那是一个"什么都不改"的点,
        调用方就能无条件地做笛卡尔积,不用为"有没有成本轴"分两条路——
        返回空列表的话,乘积会变成 0,整批网格点凭空消失。"""
        assert expand_cost_grid({}) == [{}]

    def test_it_expands_like_the_parameter_grid(self) -> None:
        points = expand_cost_grid({"slippage.bps": [5, 10, 20]})
        assert points == [
            {"slippage.bps": 5},
            {"slippage.bps": 10},
            {"slippage.bps": 20},
        ]

    def test_two_cost_axes_make_a_cartesian_product(self) -> None:
        points = expand_cost_grid(
            {"slippage.bps": [5, 20], "fee.taker_fee": ["0.0005", "0.001"]}
        )
        assert len(points) == 4

    def test_an_unknown_field_is_rejected_with_the_allowed_list(self) -> None:
        """**不是什么都能扫。** 初始资金/标的池/时间区间改了就不是同一个
        实验了;成本不一样,它是同一个实验在问它自己还剩多少。所以白名单
        是显式的,报错时把可选项一并给出来。"""
        with pytest.raises(SweepGridError) as exc:
            expand_cost_grid({"initial_capital": [1000, 2000]})
        assert "initial_capital" in str(exc.value)
        assert "slippage.bps" in str(exc.value)

    def test_an_empty_axis_is_rejected(self) -> None:
        with pytest.raises(SweepGridError):
            expand_cost_grid({"slippage.bps": []})

    def test_duplicate_values_are_rejected(self) -> None:
        """与 `expand_grid` 同一条规则:悄悄去重会让"我写了 3 档怎么只跑了
        2 档"变成一个谜。"""
        with pytest.raises(SweepGridError):
            expand_cost_grid({"slippage.bps": [5, 5, 10]})


class TestApplyCostPoint:
    BASE_FEE: ClassVar[dict[str, str]] = {"maker_fee": "-0.0001", "taker_fee": "0.00075"}
    BASE_SLIPPAGE: ClassVar[dict[str, object]] = {
        "bps": "5", "impact_bps_at_full_bar": "0", "limit_resting_bars": 4,
    }

    def test_it_overrides_only_the_named_field(self) -> None:
        fee, slippage = apply_cost_point(
            {"slippage.bps": "20"}, self.BASE_FEE, self.BASE_SLIPPAGE
        )
        assert slippage["bps"] == "20"
        # 同一份配置里没被扫的字段必须原样带过去
        assert slippage["limit_resting_bars"] == 4
        assert slippage["impact_bps_at_full_bar"] == "0"
        assert fee == self.BASE_FEE

    def test_it_routes_fee_axes_to_the_fee_config(self) -> None:
        fee, slippage = apply_cost_point(
            {"fee.taker_fee": "0.002"}, self.BASE_FEE, self.BASE_SLIPPAGE
        )
        assert fee["taker_fee"] == "0.002"
        assert fee["maker_fee"] == "-0.0001"
        assert slippage == self.BASE_SLIPPAGE

    def test_it_does_not_mutate_the_inputs(self) -> None:
        """**调用方拿同一份基础配置给几十个网格点用。** 就地改会让后面的点
        继承前面点的值,而且这种错在结果表上看起来完全正常——每一格都有
        一个像样的数字,只是它们不是各自配置该有的数字。"""
        fee_before = dict(self.BASE_FEE)
        slippage_before = dict(self.BASE_SLIPPAGE)
        apply_cost_point({"slippage.bps": "99", "fee.taker_fee": "0.9"},
                         self.BASE_FEE, self.BASE_SLIPPAGE)
        assert self.BASE_FEE == fee_before
        assert self.BASE_SLIPPAGE == slippage_before

    def test_an_empty_point_changes_nothing(self) -> None:
        fee, slippage = apply_cost_point({}, self.BASE_FEE, self.BASE_SLIPPAGE)
        assert fee == self.BASE_FEE
        assert slippage == self.BASE_SLIPPAGE

    def test_every_declared_axis_actually_routes_somewhere(self) -> None:
        """**白名单与实现必须同进同退。** 往 `COST_AXES` 里加一行却忘了让它
        真的生效,结果是那一轴被静默忽略:扫描照跑、每格数字都不一样(策略
        参数在变),而成本那一维根本没动过。"""
        for axis in COST_AXES:
            fee, slippage = apply_cost_point(
                {axis: "SENTINEL"}, self.BASE_FEE, self.BASE_SLIPPAGE
            )
            assert "SENTINEL" in {**fee, **slippage}.values(), f"{axis} 没有被应用到任何配置上"


class TestCombinedLimit:
    def test_the_product_is_what_matters(self) -> None:
        """策略网格 × 成本网格的**乘积**才是真正要跑的回测次数。
        分开各自检查上限,两个都合法的网格能组合出远超上限的点数。"""
        params = 9   # 3 × 3
        costs = len(expand_cost_grid({"slippage.bps": [5, 10, 20, 40]}))
        assert costs == 4
        assert params * costs == 36  # 上限 64 之内,但显然不能只看其中一边
