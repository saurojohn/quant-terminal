"""Walk-forward 切分(功能 #6)。

纯时间边界计算,不碰数据库——切错了的后果是"模型在训练时见过测试集",
这种错误在指标上表现为"效果特别好",最不容易被人发现。
"""

from datetime import UTC, datetime, timedelta

import pytest

from app.models.ml import WalkForwardScheme
from app.services.walk_forward import (
    MAX_WALK_FORWARD_FOLDS,
    WalkForwardError,
    build_folds,
    embargo_is_sufficient,
)

T0 = datetime(2026, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)


def _folds(**overrides: object) -> list[object]:
    kwargs: dict[str, object] = {
        "train_start": T0,
        "train_end": T0 + 100 * DAY,
        "val_start": T0 + 100 * DAY,
        "val_end": T0 + 130 * DAY,
        "folds": 3,
        "scheme": WalkForwardScheme.EXPANDING,
    }
    kwargs.update(overrides)
    return build_folds(**kwargs)  # type: ignore[arg-type]


class TestSingleFoldIsTheOldBehaviour:
    """**这是这个模块最重要的一条**:单折必须与切分前逐字等价,否则
    "加了 walk-forward" 就变成了"顺手改了所有既有模型的语义"。"""

    def test_one_fold_reproduces_the_original_windows_exactly(self) -> None:
        [fold] = _folds(folds=1)
        assert fold.train_start == T0
        assert fold.train_end == T0 + 100 * DAY  # 就是传进去的 train_end
        assert fold.test_start == T0 + 100 * DAY  # 就是 val_start
        assert fold.test_end == T0 + 130 * DAY  # 就是 val_end

    def test_holds_even_when_the_user_left_a_manual_embargo(self) -> None:
        """使用者把 val_start 往后推了 5 天(手工留的隔离带)——单折时这
        5 天仍然原样保留,不会被"自动 embargo"再扣一次。"""
        [fold] = _folds(
            folds=1, train_end=T0 + 100 * DAY, val_start=T0 + 105 * DAY, val_end=T0 + 130 * DAY
        )
        assert fold.train_end == T0 + 100 * DAY
        assert fold.test_start == T0 + 105 * DAY


class TestTestWindowsPartitionTheValidationRange:
    def test_segments_are_contiguous_and_cover_the_whole_range(self) -> None:
        folds = _folds(folds=3)
        assert folds[0].test_start == T0 + 100 * DAY
        assert folds[0].test_end == folds[1].test_start
        assert folds[1].test_end == folds[2].test_start
        assert folds[2].test_end == T0 + 130 * DAY

    def test_last_fold_ends_exactly_at_val_end_not_an_accumulated_sum(self) -> None:
        """7 折切 30 天除不尽——最后一折的终点必须是 val_end 本身,累加出来
        的值会差几微秒,悄悄丢掉最后一根 bar。"""
        folds = _folds(folds=7)
        assert folds[-1].test_end == T0 + 130 * DAY

    def test_fold_indices_are_sequential_from_zero(self) -> None:
        assert [f.index for f in _folds(folds=4)] == [0, 1, 2, 3]


class TestEmbargoIsAppliedToEveryFold:
    def test_each_training_window_stops_one_embargo_before_its_test_window(self) -> None:
        """使用者留的 `val_start - train_end` 就是 embargo,每一折都套用
        同一个宽度——不是只有第一折享受隔离,后面几折直接贴着测试集训练。"""
        embargo = 5 * DAY
        folds = _folds(
            folds=3, train_end=T0 + 100 * DAY, val_start=T0 + 100 * DAY + embargo,
            val_end=T0 + 130 * DAY + embargo,
        )
        for fold in folds:
            assert fold.test_start - fold.train_end == embargo

    def test_zero_embargo_means_training_ends_where_testing_begins(self) -> None:
        """没留隔离带就是没留——这里不替使用者补一个,但泄漏会被
        `embargo_is_sufficient` 记下来。"""
        for fold in _folds(folds=3):
            assert fold.train_end == fold.test_start


class TestSchemes:
    def test_expanding_keeps_the_start_fixed_and_grows(self) -> None:
        folds = _folds(folds=3, scheme=WalkForwardScheme.EXPANDING)
        assert all(f.train_start == T0 for f in folds)
        lengths = [f.train_end - f.train_start for f in folds]
        assert lengths[0] < lengths[1] < lengths[2]

    def test_rolling_keeps_the_length_fixed_and_slides(self) -> None:
        folds = _folds(folds=3, scheme=WalkForwardScheme.ROLLING)
        lengths = {f.train_end - f.train_start for f in folds}
        assert lengths == {100 * DAY}, "长度应当恒等于最初的训练窗口长度"
        assert folds[0].train_start < folds[1].train_start < folds[2].train_start

    def test_rolling_first_fold_matches_the_requested_window(self) -> None:
        """滚动模式第 0 折的窗口应当正好是使用者写的那一段,不多不少。"""
        [fold, *_] = _folds(folds=3, scheme=WalkForwardScheme.ROLLING)
        assert fold.train_start == T0
        assert fold.train_end == T0 + 100 * DAY


class TestValidation:
    def test_zero_folds_is_rejected(self) -> None:
        with pytest.raises(WalkForwardError, match="至少为 1"):
            _folds(folds=0)

    def test_too_many_folds_is_rejected(self) -> None:
        with pytest.raises(WalkForwardError, match="超过上限"):
            _folds(folds=MAX_WALK_FORWARD_FOLDS + 1)

    def test_exactly_at_the_cap_is_allowed(self) -> None:
        assert len(_folds(folds=MAX_WALK_FORWARD_FOLDS)) == MAX_WALK_FORWARD_FOLDS

    def test_val_end_before_val_start_is_rejected(self) -> None:
        with pytest.raises(WalkForwardError, match="val_end"):
            _folds(val_start=T0 + 130 * DAY, val_end=T0 + 100 * DAY)

    def test_val_start_before_train_end_is_rejected(self) -> None:
        """验证集不能与训练集在时间上重叠——否则模型在看过的数据上被评估。"""
        with pytest.raises(WalkForwardError, match="val_start"):
            _folds(train_end=T0 + 110 * DAY, val_start=T0 + 100 * DAY)

    def test_training_windows_are_never_empty_even_with_a_huge_embargo(self) -> None:
        """embargo 大得离谱(190 天隔离带 + 10 天训练窗口)时训练窗口仍然
        非空——embargo 的定义(`val_start - train_end`)让它在
        `test_start - embargo` 里被抵消掉,训练终点始终落在
        `train_end + k * 段长`。**时间窗口非空不代表窗口里有数据**,行数
        为零的情况由 `_execute_training` 拿到切片后单独拦。"""
        for scheme in WalkForwardScheme:
            folds = build_folds(
                train_start=T0,
                train_end=T0 + 10 * DAY,
                val_start=T0 + 200 * DAY,
                val_end=T0 + 230 * DAY,
                folds=2,
                scheme=scheme,
            )
            assert all(f.train_end > f.train_start for f in folds), scheme
            assert folds[0].train_end == T0 + 10 * DAY, "第 0 折仍然是使用者写的那一段"


class TestEmbargoSufficiency:
    """标签用的是 `close.shift(-horizon)`,训练窗口最后 `horizon` 根 bar 的
    标签取自窗口之后——隔离带比这窄,测试集开头就被训练集"看过"了。"""

    def test_a_gap_wider_than_the_horizon_is_sufficient(self) -> None:
        assert embargo_is_sufficient(
            train_end=T0, val_start=T0 + timedelta(hours=25), target_horizon=24,
            interval_seconds=3600,
        )

    def test_a_gap_exactly_equal_to_the_horizon_is_sufficient(self) -> None:
        assert embargo_is_sufficient(
            train_end=T0, val_start=T0 + timedelta(hours=24), target_horizon=24,
            interval_seconds=3600,
        )

    def test_no_gap_at_all_is_insufficient(self) -> None:
        # 这正是既有配置最常见的形态(train_end == val_start),所以它只被
        # 记录、不被拒绝——但必须被记录。
        assert not embargo_is_sufficient(
            train_end=T0, val_start=T0, target_horizon=1, interval_seconds=3600
        )

    def test_a_gap_narrower_than_the_horizon_is_insufficient(self) -> None:
        assert not embargo_is_sufficient(
            train_end=T0, val_start=T0 + timedelta(hours=5), target_horizon=24,
            interval_seconds=3600,
        )
