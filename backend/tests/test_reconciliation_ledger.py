"""对账差异台账的决策逻辑(纯函数)。"""

from decimal import Decimal

import pytest

from app.services.reconciliation_ledger import (
    BreakAction,
    ExistingBreak,
    decide,
    should_notify,
)


def acked(delta: str) -> ExistingBreak:
    return ExistingBreak(is_open=False, acknowledged_delta=Decimal(delta))


OPEN = ExistingBreak(is_open=True, acknowledged_delta=None)


class TestDecide:
    def test_a_brand_new_difference_opens_a_break(self) -> None:
        assert decide(Decimal("-1.5"), None) is BreakAction.OPEN

    def test_the_same_difference_next_round_only_touches(self) -> None:
        """对账 cron 每 30 秒跑一轮。同一条差异重复通知 2880 次/天,告警
        就变成了背景噪音——而真正新出现的差异恰恰会淹没在里面。"""
        assert decide(Decimal("-1.5"), OPEN) is BreakAction.TOUCH

    def test_an_acknowledged_difference_stays_quiet(self) -> None:
        """人已经查过了:「是 8 月 20 日在 App 上手工平的仓」。"""
        assert decide(Decimal("-1.5"), acked("-1.5")) is BreakAction.IGNORE

    def test_a_changed_difference_reopens_even_after_acknowledgement(self) -> None:
        """核销只覆盖当时那个数额。在已知缺口之上又发生了新的事,必须重新
        报——否则一次核销就等于永久静音这个合约,那正是最危险的形状。"""
        assert decide(Decimal("-2.5"), acked("-1.5")) is BreakAction.REOPEN

    def test_a_difference_that_shrinks_also_reopens(self) -> None:
        # 变小同样是"变了"——人认的是 -1.5 这件事,不是"任何不超过 1.5 的差异"。
        assert decide(Decimal("-0.5"), acked("-1.5")) is BreakAction.REOPEN

    def test_a_sign_flip_reopens(self) -> None:
        assert decide(Decimal("1.5"), acked("-1.5")) is BreakAction.REOPEN

    def test_the_difference_vanishing_clears_an_open_break(self) -> None:
        assert decide(Decimal(0), OPEN) is BreakAction.CLEAR

    def test_nothing_to_do_when_there_never_was_a_difference(self) -> None:
        assert decide(Decimal(0), None) is BreakAction.IGNORE

    def test_a_resolved_break_is_not_cleared_again(self) -> None:
        """已经核销过的不该被反复改写成"已自行消失",那会把人写的核销
        说明覆盖掉。"""
        assert decide(Decimal(0), acked("-1.5")) is BreakAction.IGNORE

    def test_decimal_equality_is_by_value_not_by_scale(self) -> None:
        # 交易所返回的数量标度并不稳定,`-1.5` 和 `-1.50` 是同一个差异。
        assert decide(Decimal("-1.50"), acked("-1.5")) is BreakAction.IGNORE


class TestShouldNotify:
    @pytest.mark.parametrize("action", [BreakAction.OPEN, BreakAction.REOPEN])
    def test_new_and_changed_differences_notify(self, action: BreakAction) -> None:
        assert should_notify(action)

    def test_a_repeat_of_the_same_difference_does_not(self) -> None:
        """这条正是整个模块存在的理由。"""
        assert not should_notify(BreakAction.TOUCH)

    def test_an_acknowledged_difference_does_not(self) -> None:
        assert not should_notify(BreakAction.IGNORE)

    def test_a_difference_going_away_does_not_wake_anyone_up(self) -> None:
        """差异自己没了是好事,不值得半夜发通知;台账上留了记录。"""
        assert not should_notify(BreakAction.CLEAR)
