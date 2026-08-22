"""训练超参的提交期校验(纯函数)。"""

import pytest

from app.models.ml import MLAlgorithm
from app.services.hyperparams import (
    UnknownHyperparamError,
    known_hyperparams,
    validate,
    validate_grid,
)


class TestKnownHyperparams:
    def test_asks_sklearn_rather_than_keeping_a_copy(self) -> None:
        """抄一份清单会随 sklearn 升级悄悄过时,而过时的方向恰好最糟:
        新版本支持的参数被我们拒掉,用户没法用还看不出为什么。"""
        from sklearn.linear_model import Ridge

        assert known_hyperparams(MLAlgorithm.RIDGE) == frozenset(Ridge().get_params())

    def test_the_two_algorithms_have_different_sets(self) -> None:
        ridge = known_hyperparams(MLAlgorithm.RIDGE)
        hgb = known_hyperparams(MLAlgorithm.HIST_GRADIENT_BOOSTING)
        assert "alpha" in ridge and "alpha" not in hgb
        assert "learning_rate" in hgb and "learning_rate" not in ridge


class TestValidate:
    def test_an_empty_dict_is_fine(self) -> None:
        validate(MLAlgorithm.RIDGE, {})

    def test_known_names_pass(self) -> None:
        validate(MLAlgorithm.RIDGE, {"alpha": 1.0, "fit_intercept": False})

    def test_a_typo_is_rejected_at_submit_time(self) -> None:
        """此前这会等 worker 跑到构造模型那一步才抛 TypeError,把一整条
        Python traceback 存进 `ml_model_runs.error`。"""
        with pytest.raises(UnknownHyperparamError):
            validate(MLAlgorithm.RIDGE, {"alpah": 1.0})

    def test_the_message_suggests_the_intended_name(self) -> None:
        """用户看到的应当是一句能直接照着改的话。"""
        with pytest.raises(UnknownHyperparamError, match="alpha"):
            validate(MLAlgorithm.RIDGE, {"alpah": 1.0})

    def test_a_missing_letter_is_also_caught_with_a_suggestion(self) -> None:
        with pytest.raises(UnknownHyperparamError, match="alpha"):
            validate(MLAlgorithm.RIDGE, {"alph": 1.0})

    def test_an_extra_letter_too(self) -> None:
        with pytest.raises(UnknownHyperparamError, match="alpha"):
            validate(MLAlgorithm.RIDGE, {"alphaa": 1.0})

    def test_a_wholly_unrelated_name_gets_no_bogus_suggestion(self) -> None:
        """放宽匹配会给出离谱的建议,那比不给建议更糟。"""
        with pytest.raises(UnknownHyperparamError) as excinfo:
            validate(MLAlgorithm.RIDGE, {"完全不相干": 1.0})
        assert "是不是想写" not in str(excinfo.value)

    def test_a_param_from_the_other_algorithm_is_rejected(self) -> None:
        """`learning_rate` 是合法的 sklearn 参数,但不是 Ridge 的——
        只看"是不是某个模型的参数"会放它过去。"""
        with pytest.raises(UnknownHyperparamError):
            validate(MLAlgorithm.RIDGE, {"learning_rate": 0.1})

    def test_every_unknown_name_is_listed_not_just_the_first(self) -> None:
        """只报第一个的话,用户改完一个再提交又被拦一次。"""
        with pytest.raises(UnknownHyperparamError) as excinfo:
            validate(MLAlgorithm.RIDGE, {"alpah": 1.0, "fit_interceptt": True})
        message = str(excinfo.value)
        assert "alpah" in message and "fit_interceptt" in message

    def test_the_message_lists_what_is_available(self) -> None:
        with pytest.raises(UnknownHyperparamError, match="solver"):
            validate(MLAlgorithm.RIDGE, {"nope": 1})

    def test_values_are_not_validated(self) -> None:
        """取值范围是 sklearn 自己的事(它会在 fit 时报清楚的错)。在这里
        复刻一份既容易写错,又会在 sklearn 放宽限制时变成假阳性。"""
        validate(MLAlgorithm.RIDGE, {"alpha": -5})


class TestValidateGrid:
    def test_each_axis_name_is_checked(self) -> None:
        """网格错一个名字会展开成几十次注定失败的训练,每次都白占 worker。"""
        with pytest.raises(UnknownHyperparamError, match="alpha"):
            validate_grid(MLAlgorithm.RIDGE, {"alpah": [0.1, 1.0, 10.0]})

    def test_a_valid_grid_passes(self) -> None:
        validate_grid(MLAlgorithm.RIDGE, {"alpha": [0.1, 1.0], "fit_intercept": [True, False]})
