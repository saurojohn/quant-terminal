"""账户盈亏归因(纯函数)。

**符号约定与 `app/backtest/metrics.py::compute_report` 对齐是这一层最要紧的
约束** —— 对不齐的话,"实盘比回测差"永远说不清是策略退化还是口径不同。
"""

from decimal import Decimal

from app.services.attribution import build

SYMBOLS = {1: "BTC/USDT:USDT", 2: "ETH/USDT:USDT", 3: "SOL/USDT:USDT"}


def row(instrument_id: int, price: str, fees: str, funding: str, count: int = 1):
    return (instrument_id, Decimal(price), Decimal(fees), Decimal(funding), count)


class TestSigns:
    """三项的符号各不相同,搞混任何一个都会让归因反过来。"""

    def test_fees_are_a_cost_so_they_subtract(self) -> None:
        result = build([row(1, "100", "10", "0")], SYMBOLS)
        assert result.net == Decimal(90)

    def test_funding_is_income_when_positive_so_it_adds(self) -> None:
        # `amount` 正数 = 收到(与 compute_report 里 `funding_cost = -sum(amount)`
        # 是同一个约定,只是这里直接以"净收"表达,不再翻一次符号)。
        result = build([row(1, "0", "0", "25")], SYMBOLS)
        assert result.net == Decimal(25)

    def test_negative_funding_is_a_cost(self) -> None:
        """净多头在正费率下长期是这种情况——慢性失血,单看价格盈亏看不见。"""
        result = build([row(1, "100", "0", "-30")], SYMBOLS)
        assert result.net == Decimal(70)

    def test_maker_rebates_make_fees_negative_and_thus_a_gain(self) -> None:
        # Gate.io 的 maker 费率就是负的,这不是边缘情况。
        result = build([row(1, "0", "-5", "0")], SYMBOLS)
        assert result.net == Decimal(5)


class TestPerSymbol:
    def test_sorted_by_net_contribution_descending(self) -> None:
        """读的人最想知道的是"谁在赚、谁在亏",不是合约的字母序。"""
        result = build(
            [row(1, "10", "0", "0"), row(2, "-50", "0", "0"), row(3, "100", "0", "0")],
            SYMBOLS,
        )
        assert [s.symbol for s in result.by_symbol] == [
            "SOL/USDT:USDT",
            "BTC/USDT:USDT",
            "ETH/USDT:USDT",
        ]

    def test_the_parts_add_up_to_the_account_total(self) -> None:
        """分项之和必须等于账户总数——对不上就说明归因漏了一条路径,那正是
        这张表最容易出错、也最难发现的地方。"""
        rows = [row(1, "100", "3", "-8"), row(2, "-40", "2", "5"), row(3, "7", "1", "0")]
        result = build(rows, SYMBOLS)
        assert result.net == sum((s.net for s in result.by_symbol), Decimal(0))
        assert result.price_pnl == Decimal(67)
        assert result.fees == Decimal(6)
        assert result.funding == Decimal(-3)

    def test_a_symbol_with_only_funding_still_appears(self) -> None:
        """长期持有不动的仓位,它的全部盈亏来源就是资金费。漏掉它,分项
        之和就对不上账户总数。"""
        result = build([row(2, "0", "0", "-120", count=0)], SYMBOLS)
        assert [s.symbol for s in result.by_symbol] == ["ETH/USDT:USDT"]
        assert result.by_symbol[0].fill_count == 0

    def test_an_unknown_instrument_is_kept_with_a_fallback_label(self) -> None:
        """合约被删了但历史成交还在——丢掉这行会让总数对不上。"""
        result = build([row(99, "10", "0", "0")], SYMBOLS)
        assert result.by_symbol[0].symbol == "#99"
        assert result.net == Decimal(10)

    def test_empty_input_is_all_zeros_not_an_error(self) -> None:
        result = build([], SYMBOLS)
        assert result.net == Decimal(0)
        assert result.by_symbol == []


class TestDominantCost:
    """界面要用一句话点出"最该动手的是哪一项"。"""

    def test_identifies_funding_as_the_drag(self) -> None:
        # 价格上赚了,但资金费吃掉更多——这正是"长期净多头被慢性放血"那种
        # 单看权益曲线看不出来的情况。
        result = build([row(1, "100", "5", "-200")], SYMBOLS)
        assert result.dominant_cost == "funding"

    def test_identifies_fees_as_the_drag(self) -> None:
        result = build([row(1, "100", "300", "10")], SYMBOLS)
        assert result.dominant_cost == "fees"

    def test_identifies_the_model_being_wrong(self) -> None:
        result = build([row(1, "-500", "10", "20")], SYMBOLS)
        assert result.dominant_cost == "price_pnl"

    def test_an_all_positive_account_has_no_dominant_cost(self) -> None:
        """全部为正时不存在"最大拖累"这个问题——硬挑一个只会制造焦虑。"""
        result = build([row(1, "100", "-5", "20")], SYMBOLS)
        assert result.dominant_cost is None


class TestLiquidationLoss:
    """强平损失是第四项。

    **它此前完全不在这个分解里,后果不是"少一项"而是给出错误答案。**
    实测一个被强平的模拟盘账户:`liquidation_events` 里记着损失 598.10,
    而归因返回 `net: -0.45`、`dominant_cost: "fees"` —— 差约 1300 倍,还把
    原因甩给了手续费。用户会照着它去调手续费假设,而真正发生的是仓位被
    强平清掉了。

    根因:`PaperTradingEngine._check_liquidation` 不写 `Fill` 行,而这个分解
    完全建立在 fills 上。所以它单独从 `liquidation_events` 取,与另外三项
    互不重叠。
    """

    def test_it_subtracts_from_net(self) -> None:
        result = build([], {}, liquidation_loss=Decimal(598))
        assert result.liquidation_loss == Decimal(598)
        assert result.net == Decimal(-598)

    def test_it_can_become_the_dominant_cost(self) -> None:
        """**这是那个错误答案的正面版本。** 手续费 0.45 vs 强平 598,
        最大拖累必须是强平。"""
        result = build(
            [(1, Decimal(0), Decimal("0.45"), Decimal(0), 1)],
            {1: "BTC/USDT:USDT"},
            liquidation_loss=Decimal("598.10"),
        )
        assert result.dominant_cost == "liquidation"

    def test_without_it_the_same_numbers_blame_fees(self) -> None:
        """把强平那一项拿掉,同一批数字就会得出"手续费是主要拖累"——
        这正是改之前面板给出的结论。这条钉住的是"漏掉它会错得多离谱"。"""
        result = build(
            [(1, Decimal(0), Decimal("0.45"), Decimal(0), 1)], {1: "BTC/USDT:USDT"}
        )
        assert result.dominant_cost == "fees"
        assert result.net == Decimal("-0.45")

    def test_zero_liquidation_is_not_a_drag(self) -> None:
        """没爆过仓的账户不能因为多了这一项就凭空多一个"拖累"。"""
        result = build(
            [(1, Decimal(100), Decimal(0), Decimal(0), 1)], {1: "BTC/USDT:USDT"}
        )
        assert result.liquidation_loss == Decimal(0)
        assert result.dominant_cost is None

    def test_the_sign_convention_matches_the_backtest_report(self) -> None:
        """**符号约定必须与 `app/backtest/metrics.py::Attribution` 一致**,
        否则"实盘比回测差"永远说不清是策略退化还是口径不同。那边是
        `total = price_pnl - fees - funding_cost - liquidation_loss`,
        这边 funding 存的是"收到为正",所以是 `+ funding`。"""
        result = build(
            [(1, Decimal(100), Decimal(20), Decimal(-30), 4)],
            {1: "BTC/USDT:USDT"},
            liquidation_loss=Decimal(50),
        )
        assert result.net == Decimal(100) - Decimal(20) + Decimal(-30) - Decimal(50)
