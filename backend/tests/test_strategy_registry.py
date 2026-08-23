"""策略注册表(Task 21):字符串 key + 参数字典 → 可运行的策略实例。

**核心风险点**:`RotationStrategy.__init__` 在构造那一刻就用 `self.rebalance`
建好了 `RebalanceSchedule`。如果 `build_strategy` 先 `cls()` 再拿 `params`
逐个赋值给实例,`rebalance` 的覆盖值会在调度器建好之后才到达——配置本身
校验能过、生效检查也不报错,只是调仓周期悄悄还是类默认值。这组测试专门
盯着这条,而不是只检查属性值对不对。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.strategies.registry import (
    REGISTRY,
    InvalidStrategyParamsError,
    UnknownStrategyError,
    build_strategy,
    list_strategies,
    params_schema,
)
from app.strategies.weighting import Weighting

T0 = datetime(2026, 1, 1, tzinfo=UTC)


class TestBuildStrategy:
    def test_unknown_key_raises(self) -> None:
        with pytest.raises(UnknownStrategyError):
            build_strategy("does_not_exist", {})

    def test_unknown_param_raises(self) -> None:
        with pytest.raises(InvalidStrategyParamsError):
            build_strategy("momentum_rotation", {"not_a_real_field": 1})

    @pytest.mark.parametrize(
        ("params", "reason"),
        [
            ({"top_n": -1}, "top_n 必须为正"),
            ({"top_n": 0}, "top_n 不能是 0"),
            ({"leverage": "0"}, "杠杆必须为正"),
            ({"leverage": "-2"}, "杠杆不能为负"),
            ({"rebalance": "not-a-period"}, "格式非法的周期字符串"),
            ({"rebalance": "3x"}, "未知单位"),
            ({"weighting": "does_not_exist"}, "不是四种方案之一"),
            ({"allow_short": "yes"}, "不是真正的布尔值"),
        ],
    )
    def test_invalid_values_are_rejected(self, params: dict, reason: str) -> None:
        with pytest.raises(InvalidStrategyParamsError):
            build_strategy("momentum_rotation", params)

    def test_no_overrides_uses_class_defaults(self) -> None:
        strategy = build_strategy("momentum_rotation", {})
        assert strategy.top_n == 3
        assert strategy.rebalance == "1d"

    def test_overrides_change_the_reported_attribute(self) -> None:
        strategy = build_strategy("momentum_rotation", {"top_n": 5, "allow_short": True})
        assert strategy.top_n == 5
        assert strategy.allow_short is True

    def test_overridden_rebalance_actually_changes_the_schedule(self) -> None:
        """**不只查属性,查调度器的实际行为。**

        默认周期是 "1d";覆盖成 "4h" 后,若 `_schedule` 是拿覆盖前的默认值
        建的(前面文档字符串描述的那个坑),下面两次 `should_rebalance`
        判断会与"周期是 1d"的行为一致而不是"4h"——这条断言能把那种情况
        和"覆盖真的生效了"区分开。
        """
        default_strategy = build_strategy("momentum_rotation", {})
        overridden = build_strategy("momentum_rotation", {"rebalance": "4h"})

        # 同一天内隔 4 小时的两个时刻:1d 周期不该触发第二次调仓,
        # 4h 周期应当触发。
        t1, t2 = T0, T0 + timedelta(hours=4)

        assert default_strategy._schedule.should_rebalance(t1) is True
        assert default_strategy._schedule.should_rebalance(t2) is False, (
            "1d 周期里同一天不该二次触发"
        )

        assert overridden._schedule.should_rebalance(t1) is True
        assert overridden._schedule.should_rebalance(t2) is True, (
            "覆盖成 4h 后必须在 4 小时后再次触发——如果这里是 False,"
            "说明 _schedule 用的还是覆盖前的 '1d'"
        )

    def test_leverage_override_is_a_decimal_not_a_string(self) -> None:
        strategy = build_strategy("momentum_rotation", {"leverage": "2.5"})
        assert strategy.leverage == Decimal("2.5")
        assert isinstance(strategy.leverage, Decimal)

    def test_weighting_override_is_the_enum_member(self) -> None:
        strategy = build_strategy("momentum_rotation", {"weighting": "risk_parity"})
        assert strategy.weighting is Weighting.RISK_PARITY

    def test_instances_do_not_share_mutable_state(self) -> None:
        """两次构造出的策略是独立对象——一个的 `.plans` 不该被另一个污染。"""
        a = build_strategy("momentum_rotation", {"top_n": 1})
        b = build_strategy("momentum_rotation", {"top_n": 2})
        a.plans.append((T0, object()))  # type: ignore[arg-type]

        assert b.plans == []
        assert a.top_n == 1 and b.top_n == 2

    def test_funding_carry_builds_without_params(self) -> None:
        """`FundingCarry.__init__` 带一个可选参数,注册表路径必须兼容它。"""
        strategy = build_strategy("funding_carry", {})
        assert strategy.rebalance == "8h"


class TestParamsSchema:
    @pytest.mark.parametrize("key", sorted(REGISTRY))
    def test_schema_is_json_serialisable(self, key: str) -> None:
        import json

        schema = params_schema(key)
        json.dumps(schema)  # 序列化失败就说明混进了 Decimal/Enum 之类的非 JSON 类型

    @pytest.mark.parametrize("key", sorted(REGISTRY))
    def test_every_field_has_type_default_and_description(self, key: str) -> None:
        schema = params_schema(key)
        assert schema, f"{key} 的参数 schema 不该是空的"
        for name, field in schema.items():
            assert set(field) == {"type", "default", "description"}, name
            assert field["description"], f"{key}.{name} 缺少说明"

    def test_unknown_key_raises(self) -> None:
        with pytest.raises(UnknownStrategyError):
            params_schema("does_not_exist")


class TestListStrategies:
    def test_lists_all_built_ins(self) -> None:
        keys = {d.key for d in list_strategies()}
        assert keys == {
            "momentum_rotation",
            "volatility_adjusted_momentum",
            "funding_carry",
            # 实盘 Phase 5 扩充:反向效应 + 朴素基准 + 形状而非幅度的动量。
            "mean_reversion",
            "low_volatility",
            "breakout_momentum",
            # 多周期视图上线后新增:小周期挑入场、大周期定方向。
            "trend_filtered_momentum",
        }

    def test_every_registered_strategy_can_actually_be_built(self) -> None:
        """注册表里的每一条都必须能真的实例化出来——描述符与类不匹配
        (比如参数名写错)只有在真正 build 一次时才会暴露。"""
        for descriptor in list_strategies():
            strategy = build_strategy(descriptor.key, {})
            assert strategy is not None

    def test_order_is_deterministic(self) -> None:
        assert [d.key for d in list_strategies()] == [d.key for d in list_strategies()]
