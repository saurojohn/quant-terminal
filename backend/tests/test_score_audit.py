"""调仓决策打分留痕的摘要(纯函数)。"""

import pytest

from app.services.score_audit import summarise


class TestSummarise:
    def test_empty_scores_is_none_not_a_zero_summary(self) -> None:
        """"没打分"和"打了分但都是 0"是两件事——后者说明模型在正常工作,
        只是此刻没有观点。"""
        assert summarise({}, []) is None

    def test_edge_is_how_much_better_than_picking_at_random(self) -> None:
        # 注意这个数只能和账户自己的历史比:top-N 取的是样本最大值,
        # 它必然高于均值,所以 edge 恒为正说明不了任何事。
        scores = {"A": 1.0, "B": 0.0, "C": -1.0}
        summary = summarise(scores, ["A"])
        assert summary is not None
        assert summary.universe_mean == pytest.approx(0.0)
        assert summary.selected_mean == pytest.approx(1.0)
        assert summary.edge == pytest.approx(1.0)

    def test_a_flat_universe_has_zero_edge(self) -> None:
        """全池同分时,排名纯粹由字母序决定——看起来像个决策,其实不是。"""
        summary = summarise({"A": 0.5, "B": 0.5, "C": 0.5}, ["A"])
        assert summary is not None
        assert summary.edge == pytest.approx(0.0)
        assert summary.dispersion == pytest.approx(0.0)

    def test_shorts_are_selections_too(self) -> None:
        """做空同样是一次"模型有观点"的表达,只是方向相反。但它会把 selected_mean
        往下拽——这正是 `edge` 在多空组合里要小心解读的地方。"""
        summary = summarise({"A": 1.0, "B": 0.0, "C": -1.0}, ["A", "C"])
        assert summary is not None
        assert summary.selected_size == 2
        assert summary.selected_mean == pytest.approx(0.0)

    def test_symbols_without_a_score_are_ignored(self) -> None:
        """目标权重里可能有因为行情缺失而根本没打上分的标的。"""
        summary = summarise({"A": 1.0, "B": 0.0}, ["A", "GHOST"])
        assert summary is not None
        assert summary.selected_size == 1
        assert summary.selected_mean == pytest.approx(1.0)

    def test_a_single_symbol_universe_has_zero_dispersion_not_a_crash(self) -> None:
        # `statistics.stdev` 在只有一个样本时直接抛异常;这里 0 才是对的答案。
        summary = summarise({"A": 1.0}, ["A"])
        assert summary is not None
        assert summary.dispersion == pytest.approx(0.0)

    def test_records_both_ends_of_the_ranking(self) -> None:
        summary = summarise({"A": 0.1, "B": 0.9, "C": -0.4}, ["B"])
        assert summary is not None
        assert (summary.top_symbol, summary.bottom_symbol) == ("B", "C")
        assert summary.top_score == pytest.approx(0.9)
        assert summary.bottom_score == pytest.approx(-0.4)

    def test_selecting_nothing_falls_back_to_the_universe_mean(self) -> None:
        """选中集为空时 edge 应当是 0(而不是拿 0 当 selected_mean,
        那会在全池均分不为 0 时凭空造出一个 edge)。"""
        summary = summarise({"A": 5.0, "B": 7.0}, [])
        assert summary is not None
        assert summary.edge == pytest.approx(0.0)
