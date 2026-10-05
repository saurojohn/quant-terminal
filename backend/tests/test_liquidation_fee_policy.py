"""实盘账户的强平预留费率按交易所推导(`services/liquidation_fee.py`)。

这个策略的全部风险都在"什么时候**不**该推导"上:推错方向会悄悄改掉模拟盘
和回测的结果,而那两处的费率是用户自己的建模选择。
"""

from decimal import Decimal

import pytest

from app.domain.enums import AccountMode
from app.models.account import Account
from app.services.liquidation_fee import effective_liquidation_fee_rate


def account(
    mode: AccountMode = AccountMode.LIVE,
    exchange: str | None = "gateio",
    taker_fee: str = "0.00075",
    liquidation_fee_rate: str = "0",
) -> Account:
    return Account(
        mode=mode,
        exchange=exchange,
        taker_fee=Decimal(taker_fee),
        maker_fee=Decimal("-0.0001"),
        liquidation_fee_rate=Decimal(liquidation_fee_rate),
    )


class TestLiveGateio:
    def test_a_gateio_live_account_reserves_its_taker_fee(self) -> None:
        """**这条就是那 41 个点。** Gate.io 官方强平价公式带 Taker Fee Rate
        一项;不预留的话我们算出的强平价比 Gate 自己的低约 41 USDT,方向是
        低估风险。"""
        assert effective_liquidation_fee_rate(account()) == Decimal("0.00075")

    def test_it_follows_the_accounts_own_taker_fee_not_a_constant(self) -> None:
        # 费率是账户等级决定的;写死 0.00075 对一个 VIP 账户就是错的。
        assert effective_liquidation_fee_rate(account(taker_fee="0.0003")) == Decimal("0.0003")

    def test_an_explicit_value_is_respected_over_the_derivation(self) -> None:
        # 用户比这段代码更清楚自己的费率等级。
        rate = effective_liquidation_fee_rate(account(liquidation_fee_rate="0.001"))
        assert rate == Decimal("0.001")

    def test_a_negative_taker_fee_never_becomes_a_negative_reserve(self) -> None:
        """负费率(理论上只有 maker 才有返佣)会把预留变成"倒贴",反而把强平价
        推远——那是往低估风险的方向错。"""
        assert effective_liquidation_fee_rate(account(taker_fee="-0.0002")) == Decimal(0)


class TestEverythingElseIsUnchanged:
    """**这一组才是这次改动的安全边界。** 每一条还原都会让某个既有口径变味。"""

    @pytest.mark.parametrize("mode", [AccountMode.PAPER, AccountMode.BACKTEST])
    def test_paper_and_backtest_are_never_derived(self, mode: AccountMode) -> None:
        """回测/模拟盘的费率是建模选择,不替用户决定——`FeeConfigIn` 拒绝给
        默认值就是这个理由。**注意 exchange 特地给了 gateio**:光看交易所就
        推导会把这两类账户一起卷进去,那会悄悄改掉已有回测的结果。"""
        assert effective_liquidation_fee_rate(account(mode=mode)) == Decimal(0)

    @pytest.mark.parametrize("exchange", ["binance", "bybit", "okx", None])
    def test_only_exchanges_whose_docs_were_checked_are_derived(
        self, exchange: str | None
    ) -> None:
        """Binance 官方 FAQ 的强平价公式里没有这一项。没查过官方公式的交易所
        一律按不预留处理——"看着像就归一类"正是这次要避免的那种错。"""
        assert effective_liquidation_fee_rate(account(exchange=exchange)) == Decimal(0)
