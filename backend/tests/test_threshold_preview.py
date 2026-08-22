"""最低分门槛的历史回放(纯函数)。"""

import pytest

from app.services.threshold_preview import MIN_SCORED_ROUNDS, candidate_thresholds, preview


def rounds(*score_sets: dict[str, float]) -> list[dict[str, float]]:
    return list(score_sets)


class TestCandidateThresholds:
    def test_no_history_yields_no_candidates(self) -> None:
        """新账户、或打分留痕上线之前的账户——不编造。"""
        assert candidate_thresholds([]) == []

    def test_a_single_score_yields_no_candidates(self) -> None:
        """分位数在一个样本上没有意义。与其给一个假装有根据的数字,不如
        什么都不给。"""
        assert candidate_thresholds([{"BTC": 0.5}]) == []

    def test_candidates_follow_the_scale_of_the_data(self) -> None:
        """**写死 0.001/0.002 那种候选值只在我碰巧见过的那个尺度上成立。**
        换个目标变量,打分可能整体是 1e-1 量级。"""
        tiny = candidate_thresholds([{f"S{i}": i * 1e-5 for i in range(20)}])
        big = candidate_thresholds([{f"S{i}": i * 1e-1 for i in range(20)}])
        assert max(tiny) < 1e-3
        assert max(big) > 1.0

    def test_candidates_are_sorted_and_deduplicated(self) -> None:
        # 打分离散度小的时候多个分位数会撞在一起。
        result = candidate_thresholds([{"A": 1.0, "B": 1.0, "C": 1.0, "D": 2.0}])
        assert result == sorted(set(result))

    def test_zero_is_always_a_candidate(self) -> None:
        """**分位数取不到它,而它恰恰是最该被看到的那一个。** 全池打分都是
        负的时候(整个门槛功能就是为这种情况做的),最高的分位数候选也还是
        个负数,于是"只做预测会涨的"根本不会出现在表上。

        这就是账户 51 的真实形状。"""
        history = [{"ETH": -0.0011308, "BTC": -0.0012330} for _ in range(6)]
        assert 0.0 in candidate_thresholds(history)

    def test_zero_is_not_duplicated_when_the_data_already_reaches_it(self) -> None:
        history = [{"A": 0.0, "B": 0.0, "C": 1.0} for _ in range(6)]
        candidates = candidate_thresholds(history)
        assert candidates.count(0.0) == 1

    def test_candidates_come_from_the_whole_universe_not_just_the_picks(self) -> None:
        """门槛是拿来跟候选人比的,而候选人就是全池。"""
        result = candidate_thresholds([{"A": 10.0, "B": 1.0, "C": 1.0, "D": 1.0}])
        assert min(result) < 10.0


class TestPreview:
    def test_no_history_returns_nothing(self) -> None:
        assert preview([], top_n=2, allow_short=False) == []

    def test_too_little_history_yields_nothing(self) -> None:
        """**一轮历史回答不了"这个门槛好不好"。** 实测过:账户只有 1 轮
        打分记录时,五个候选分位数全都落在那一轮仅有的两个分数之间,五行
        结果一模一样——一张看起来很像回事、实际什么都没测量的表。"""
        history = rounds({"A": 0.9, "B": 0.5}, {"A": 0.3, "B": 0.1})
        assert len(history) < MIN_SCORED_ROUNDS
        assert preview(history, top_n=1, allow_short=False) == []

    def test_an_explicit_threshold_is_evaluated_regardless_of_history_length(self) -> None:
        """显式传入门槛时不受这条限制——那是调用方自己指定的问题,不是
        "帮我挑一个"。"""
        history = rounds({"A": 0.9, "B": 0.5})
        assert preview(history, top_n=1, allow_short=False, thresholds=[0.0]) != []

    def test_candidates_with_identical_effects_collapse_to_one_row(self) -> None:
        """分位数挤在一起时会产出好几个结果完全一样的门槛,一行行列出来
        只会让人以为它们有区别。"""
        # 五个标的分数几乎相同 → 各分位数之间几乎没有差别。
        history = [{"A": 1.0, "B": 1.0, "C": 1.0, "D": 1.0, "E": 1.0} for _ in range(6)]
        outcomes = preview(history, top_n=2, allow_short=False)
        effects = [(o.flat_rounds, o.avg_gross) for o in outcomes]
        assert len(effects) == len(set(effects))

    def test_a_higher_threshold_never_increases_exposure(self) -> None:
        """门槛只该减少敞口。增加的那一刻它就从风控变成了加杠杆。"""
        history = rounds(
            {"A": 0.9, "B": 0.5, "C": 0.1, "D": -0.4},
            {"A": 0.2, "B": 0.1, "C": -0.3, "D": -0.8},
            {"A": -0.1, "B": -0.2, "C": -0.5, "D": -0.9},
            {"A": 0.7, "B": 0.3, "C": -0.1, "D": -0.6},
            {"A": 0.4, "B": 0.0, "C": -0.2, "D": -0.7},
            {"A": 0.6, "B": 0.2, "C": -0.4, "D": -1.0},
        )
        outcomes = preview(history, top_n=2, allow_short=False)
        grosses = [o.avg_gross for o in outcomes]
        assert grosses == sorted(grosses, reverse=True)

    def test_counts_the_rounds_that_would_have_been_flat(self) -> None:
        history = rounds({"A": -0.1, "B": -0.2}, {"A": 0.9, "B": 0.5})
        [outcome] = preview(history, top_n=1, allow_short=False, thresholds=[0.0])
        assert outcome.rounds == 2
        assert outcome.flat_rounds == 1

    def test_average_exposure_catches_what_flat_rounds_miss(self) -> None:
        """**"空仓轮数"只数极端情况。** 门槛更常见的作用是让某几个名额空着
        ——那不会体现在空仓轮数里,却实实在在改变了承担多少风险。"""
        history = rounds({"A": 0.9, "B": 0.1, "C": 0.05})
        [outcome] = preview(history, top_n=3, allow_short=False, thresholds=[0.5])
        assert outcome.flat_rounds == 0  # 还有 A 够格,不算空仓
        assert outcome.avg_gross == pytest.approx(1 / 3)  # 但只用了三分之一的敞口

    def test_replays_through_the_same_function_the_live_path_uses(self) -> None:
        """预览与实盘各写一份"差不多"的算法,这张表就是在骗人——而且是在
        一个人会照着它设风控参数的地方骗人。

        这里用一个只有 `rank_targets` 才会给出的结果来锁住这件事:多空
        对称的门槛 + 一边没人够格时另一边不顶上来占满。
        """
        history = rounds({"A": 0.9, "B": 0.5, "C": 0.4})
        [outcome] = preview(history, top_n=1, allow_short=True, thresholds=[0.8])
        # A 够格做多(0.5 敞口),没有标的低到 -0.8 够格做空——总敞口就是 0.5,
        # 不是 1.0。
        assert outcome.avg_gross == pytest.approx(0.5)

    def test_a_threshold_below_everything_matches_no_threshold_at_all(self) -> None:
        history = rounds({"A": 0.9, "B": 0.5, "C": 0.1})
        [outcome] = preview(history, top_n=2, allow_short=False, thresholds=[-99.0])
        assert outcome.avg_gross == pytest.approx(1.0)
        assert outcome.flat_rounds == 0

    def test_a_threshold_above_everything_is_always_flat(self) -> None:
        history = rounds({"A": 0.9, "B": 0.5}, {"A": 0.3, "B": 0.2})
        [outcome] = preview(history, top_n=2, allow_short=False, thresholds=[99.0])
        assert outcome.flat_rounds == 2
        assert outcome.avg_gross == pytest.approx(0.0)

    def test_the_zero_row_shows_up_for_an_all_negative_account(self) -> None:
        """账户 51 的真实形状:六轮全池都是负分。没有那条固定的 0 候选,
        整张表会说"任何门槛都改变不了什么",而事实是门槛设在 0 就会全部
        空仓——恰恰是最该被看见的那个答案。"""
        history = [{"ETH": -0.0011308, "BTC": -0.0012330} for _ in range(6)]
        outcomes = preview(history, top_n=1, allow_short=False)
        zero_rows = [o for o in outcomes if o.threshold == 0.0]
        assert len(zero_rows) == 1
        assert zero_rows[0].flat_rounds == 6

    def test_real_world_shape_from_account_51(self) -> None:
        """实测数据:模型对全池两个标的都给了负分,策略照样满仓做多。
        任何 >= -0.0011308 的门槛都会把这一轮拦成空仓。"""
        history = rounds({"ETH/USDT:USDT": -0.0011308, "BTC/USDT:USDT": -0.0012330})
        [gated] = preview(history, top_n=1, allow_short=False, thresholds=[0.0])
        assert gated.flat_rounds == 1
        [ungated] = preview(history, top_n=1, allow_short=False, thresholds=[-1.0])
        assert ungated.avg_gross == pytest.approx(1.0)
