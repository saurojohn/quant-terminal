"""选股筛选表达式(纯函数)。"""

import pytest

from app.services.screener_expr import (
    MAX_DEPTH,
    MAX_EXPRESSION_LENGTH,
    ScreenerExprError,
    matches,
    parse,
    referenced_factors,
)

# {因子名: (原始值, 横截面分位)}
VALUES: dict[str, tuple[float, float | None]] = {
    "momentum_7": (0.08, 0.9),
    "momentum_20": (0.05, 0.7),
    "volatility_20": (0.04, 0.2),
    "funding_rate": (-0.0012, 0.05),
    "no_rank": (1.0, None),
    "zero": (0.0, 0.5),
}


def ok(expression: str) -> bool:
    return matches(parse(expression), VALUES)


class TestArithmetic:
    """**旧的条件只能把一个因子和一个常数比。** 下面这些是量化选股里最基本
    的表达,此前一个都写不出来。"""

    def test_ratio_of_two_factors(self) -> None:
        """风险调整后的动量。0.08 / 0.04 = 2。"""
        assert ok("momentum_7 / volatility_20 > 1.9")
        assert not ok("momentum_7 / volatility_20 > 2.1")

    def test_comparing_two_factors_directly(self) -> None:
        """动量在加速。"""
        assert ok("momentum_7 > momentum_20")
        assert not ok("momentum_20 > momentum_7")

    def test_scaling_one_side(self) -> None:
        """持仓成本吃掉趋势没有。"""
        assert ok("funding_rate * 3 < momentum_7")

    def test_precedence_follows_arithmetic(self) -> None:
        # 2 + 3 * 4 = 14,不是 20。写错的话会得到一个完全合理但错误的筛选。
        assert ok("2 + 3 * 4 == 14")
        assert not ok("2 + 3 * 4 == 20")

    def test_parentheses_override_precedence(self) -> None:
        assert ok("(2 + 3) * 4 == 20")

    def test_unary_minus(self) -> None:
        assert ok("-momentum_7 < 0")
        assert ok("-(2 + 3) == -5")

    def test_scientific_notation(self) -> None:
        assert ok("funding_rate < 1e-3")


class TestBooleanStructure:
    """`(A and B) or C` —— 旧的 `logic` 字段是全局一个 and/or,这种形状
    根本表达不出来。"""

    def test_nested_groups(self) -> None:
        assert ok("(momentum_7 > 0 and rank(volatility_20) < 0.3) or funding_rate < -0.01")
        # 前半段成立就够了,后半段不成立。
        assert ok("(momentum_7 > 0 and volatility_20 < 1) or momentum_7 > 99")

    def test_and_binds_tighter_than_or(self) -> None:
        # `A or B and C` == `A or (B and C)`。搞反了会让筛选悄悄放宽或收紧。
        assert ok("momentum_7 > 99 or momentum_7 > 0 and volatility_20 < 1")
        assert not ok("momentum_7 > 99 or momentum_7 > 0 and volatility_20 > 99")

    def test_not(self) -> None:
        assert ok("not momentum_7 < 0")
        assert not ok("not momentum_7 > 0")

    def test_or_is_not_short_circuited_when_the_left_side_is_unavailable(self) -> None:
        """**`or` 的语义是"任一成立即可"。** 左边缺数据就直接判 False 的话,
        右边明明成立的标的会被筛掉。"""
        assert ok("missing_factor > 0 or momentum_7 > 0")

    def test_and_still_fails_when_either_side_is_unavailable(self) -> None:
        assert not ok("missing_factor > 0 and momentum_7 > 0")


class TestRank:
    def test_rank_reads_the_cross_sectional_quantile(self) -> None:
        assert ok("rank(momentum_7) > 0.8")
        assert not ok("rank(volatility_20) > 0.8")

    def test_a_factor_without_a_rank_is_unavailable_not_zero(self) -> None:
        """分位算不出来时当成 0 会让它悄悄通过 `< 0.3` 这类条件。"""
        assert not ok("rank(no_rank) < 0.3")

    def test_rank_needs_a_plain_factor_name(self) -> None:
        with pytest.raises(ScreenerExprError):
            parse("rank(momentum_7 + 1) > 0.5")


class TestUnavailableData:
    """算不出来一律判为"不满足",不是"跳过这个条件"——静默放行会让"筛选"
    这个动作失去意义(与旧实现同一条规则)。"""

    def test_a_missing_factor_fails_the_condition(self) -> None:
        assert not ok("never_registered > 0")

    def test_division_by_zero_fails_rather_than_returning_infinity(self) -> None:
        """**无穷会悄悄通过 `> 100`**,让一个分母恰好为 0 的标的出现在
        "风险调整动量最高"的结果里,而那纯粹是它的波动率没算出来。"""
        assert not ok("momentum_7 / zero > 100")

    def test_division_by_zero_does_not_pass_a_negated_condition_either(self) -> None:
        # `not (算不出来)` 也不该变成 True。
        assert not ok("not momentum_7 / zero > 100")


class TestEquality:
    def test_equality_is_approximate(self) -> None:
        """因子值是浮点数,精确相等几乎永远不成立;写 `== 0` 的人要的是
        "约等于 0"。"""
        assert ok("zero == 0")
        assert ok("0.1 + 0.2 == 0.3")

    def test_inequality(self) -> None:
        assert ok("momentum_7 != 0")
        assert not ok("zero != 0")


class TestErrors:
    def test_an_empty_expression_is_an_error(self) -> None:
        with pytest.raises(ScreenerExprError, match="空"):
            parse("")

    def test_a_bare_numeric_expression_is_not_a_condition(self) -> None:
        """`momentum_7 + 1` 不构成一个筛选条件。求值时得到一个说不清是什么
        意思的结果之前,解析期就该拒绝。"""
        with pytest.raises(ScreenerExprError, match="比较"):
            parse("momentum_7 + 1")

    def test_trailing_garbage_is_rejected(self) -> None:
        with pytest.raises(ScreenerExprError):
            parse("momentum_7 > 0 )")

    def test_an_unclosed_paren_is_rejected(self) -> None:
        with pytest.raises(ScreenerExprError):
            parse("(momentum_7 > 0")

    def test_an_unknown_character_points_at_its_position(self) -> None:
        with pytest.raises(ScreenerExprError, match="看不懂"):
            parse("momentum_7 $ 0")

    def test_a_keyword_cannot_be_used_as_a_factor_name(self) -> None:
        with pytest.raises(ScreenerExprError):
            parse("and > 0")

    def test_an_overlong_expression_is_rejected(self) -> None:
        """防的不是"复杂查询",是病态输入——几千个嵌套括号会把递归下降
        解析器的栈打穿,那是 500 而不是一句"你写错了"。"""
        with pytest.raises(ScreenerExprError, match="过长"):
            parse("a > 0 " + "or a > 0 " * MAX_EXPRESSION_LENGTH)

    def test_deep_nesting_is_rejected_rather_than_blowing_the_stack(self) -> None:
        with pytest.raises(ScreenerExprError):
            parse("(" * (MAX_DEPTH + 5) + "momentum_7" + ")" * (MAX_DEPTH + 5) + " > 0")

    def test_there_is_no_eval_surface(self) -> None:
        """表达式来自用户输入。词法上只认识因子名、数字、运算符和括号
        ——没有属性访问、没有下标、没有函数调用(除 rank 白名单)。"""
        for hostile in [
            "__import__('os').system('rm -rf /') > 0",
            "momentum_7.__class__ > 0",
            "open('/etc/passwd') > 0",
            "momentum_7[0] > 0",
        ]:
            with pytest.raises(ScreenerExprError):
                parse(hostile)


class TestReferencedFactors:
    def test_collects_every_referenced_name(self) -> None:
        """调用方据此决定要算哪些因子——**尤其是 ML 因子,一次引用就是一次
        真的模型推理**。"""
        node = parse("(momentum_7 / volatility_20 > 2 and rank(momentum_20) > 0.5) or funding_rate < 0")
        assert referenced_factors(node) == {
            "momentum_7",
            "volatility_20",
            "momentum_20",
            "funding_rate",
        }

    def test_numbers_contribute_nothing(self) -> None:
        assert referenced_factors(parse("1 + 2 > 0")) == set()

    def test_a_factor_referenced_both_raw_and_by_rank_counts_once(self) -> None:
        node = parse("momentum_7 > 0 and rank(momentum_7) > 0.5")
        assert referenced_factors(node) == {"momentum_7"}
