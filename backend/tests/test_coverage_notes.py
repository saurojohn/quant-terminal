"""回测数据覆盖率注记(`services/coverage.py`)。

这个规则的全部风险在**假阳性**上:把"合约那时还没上市"报成"数据缺失",
降级清单就会在几乎每个含新标的的回测上多出一条噪声,而降级清单一旦被
当成噪声,真正重要的那几条也就没人看了。
"""

from datetime import UTC, datetime, timedelta

from app.services.coverage import (
    FundingCoverage,
    SymbolCoverage,
    coverage_notes,
    funding_coverage_notes,
)

START = datetime(2024, 1, 1, tzinfo=UTC)
END = datetime(2026, 8, 17, tzinfo=UTC)


def cov(
    symbol: str = "BTC/USDT:USDT",
    first_bar: datetime = START,
    listed_at: datetime | None = datetime(2019, 9, 8, tzinfo=UTC),
    requested_start: datetime = START,
) -> SymbolCoverage:
    return SymbolCoverage(
        symbol=symbol,
        requested_start=requested_start,
        first_bar=first_bar,
        listed_at=listed_at,
    )


class TestNoFalsePositives:
    def test_full_coverage_says_nothing(self) -> None:
        assert coverage_notes([cov()], START, END) == []

    def test_a_contract_listed_after_the_start_is_not_a_gap(self) -> None:
        """**这是这条规则最重要的一半。** 2025 年才上市的合约在 2024 年没有
        数据是**正确的 point-in-time 行为**,不是缺口。库里 AKE/WLFI/BEAT
        等新合约的首根 bar 与 `listed_at` 就是同一天。"""
        listed = datetime(2025, 9, 26, tzinfo=UTC)
        notes = coverage_notes([cov("AKE/USDT:USDT", first_bar=listed, listed_at=listed)], START, END)
        assert notes == []

    def test_a_few_hours_of_slack_is_not_reported(self) -> None:
        # 交易所之间"上市"的时刻定义本来就有出入(撮合开始 vs 公告)。
        listed = datetime(2025, 9, 26, tzinfo=UTC)
        notes = coverage_notes(
            [cov("AKE/USDT:USDT", first_bar=listed + timedelta(hours=6), listed_at=listed)],
            START, END,
        )
        assert notes == []

    def test_an_unknown_listing_date_falls_back_to_the_requested_start(self) -> None:
        # listed_at 缺失时不能当成"随便什么时候开始都行"——那会让真实缺口
        # 静默通过。
        notes = coverage_notes(
            [cov(first_bar=datetime(2025, 6, 15, tzinfo=UTC), listed_at=None)], START, END
        )
        assert len(notes) == 1


class TestRealGaps:
    def test_it_reports_the_missing_head_of_the_requested_window(self) -> None:
        """实测这一条:请求 2024-01-01 起的 BTC 回测,库里最早的 bar 是
        2025-06-15,而 BTC 的 listed_at 是 2019-09-08 —— 959 天里 531 天
        没有数据,此前降级清单里一个字都没提。"""
        notes = coverage_notes(
            [cov(first_bar=datetime(2025, 6, 15, tzinfo=UTC))], START, END
        )
        assert len(notes) == 1
        assert "2025-06-15" in notes[0]
        assert "55%" in notes[0], notes[0]
        # 必须说清楚指标是按哪个区间算的——否则读的人会拿它当"两年半的年化"。
        assert "实际跑过的区间" in notes[0]

    def test_the_headline_gap_follows_the_earliest_starting_symbol(self) -> None:
        """**是最早的那个,不是最晚的。** 引擎的时间轴从任意标的的第一根 bar
        开始,在那之前什么都没发生过——这条注记说的就是"前面这一截根本没被
        模拟"。写成最晚的话,下面"谁比它还晚"的筛选会永远是空集。"""
        notes = coverage_notes(
            [
                cov("BTC/USDT:USDT", first_bar=datetime(2025, 6, 15, tzinfo=UTC)),
                cov("SOL/USDT:USDT", first_bar=datetime(2025, 6, 26, tzinfo=UTC),
                    listed_at=datetime(2020, 11, 9, tzinfo=UTC)),
            ],
            START, END,
        )
        assert "2025-06-15" in notes[0]
        assert "BTC/USDT:USDT" in notes[0]

    def test_symbols_joining_late_get_their_own_note(self) -> None:
        """轮动/选股类策略的可选集会因此随时间变化,而变化的原因是数据不全,
        不是市场——这件事光看整段覆盖率是看不出来的。"""
        notes = coverage_notes(
            [
                cov("BTC/USDT:USDT", first_bar=datetime(2025, 6, 15, tzinfo=UTC)),
                cov("SOL/USDT:USDT", first_bar=datetime(2025, 6, 26, tzinfo=UTC),
                    listed_at=datetime(2020, 11, 9, tzinfo=UTC)),
            ],
            START, END,
        )
        assert len(notes) == 2
        assert "半路才进入标的池" in notes[1]
        assert "SOL/USDT:USDT" in notes[1]

    def test_a_degenerate_range_reports_nothing_instead_of_dividing_by_zero(self) -> None:
        assert coverage_notes([cov(first_bar=END)], START, START) == []


class TestFundingCoverage:
    """资金费缺失比 K 线缺失更隐蔽:K 线缺了那段根本没被模拟,权益曲线自己会
    短一截;资金费缺了那段**照常模拟**,只是把一项真实成本当成了 0。"""

    def fc(
        self,
        settlements: int,
        symbol: str = "ADA/USDT:USDT",
        first_bar: datetime = datetime(2025, 7, 1, tzinfo=UTC),
        last_bar: datetime = datetime(2026, 8, 17, tzinfo=UTC),
        interval_hours: int = 8,
    ) -> FundingCoverage:
        return FundingCoverage(
            symbol=symbol, first_bar=first_bar, last_bar=last_bar,
            settlements=settlements, interval_hours=interval_hours,
        )

    def test_full_funding_coverage_says_nothing(self) -> None:
        assert funding_coverage_notes([self.fc(self.fc(0).expected)]) == []

    def test_a_few_missed_settlements_are_not_reported(self) -> None:
        # 交易所偶尔漏播一两次是正常的。
        expected = self.fc(0).expected
        assert funding_coverage_notes([self.fc(int(expected * 0.95))]) == []

    def test_zero_funding_data_is_called_out_explicitly(self) -> None:
        """**实测那一例:** ADA 的 funding_rates 行数是 0,跑一次 13.5 个月的
        回测(换手率 1.37,确实一直持仓),资金费支出和收入都是 0,而降级
        清单里一个字都没提。"""
        notes = funding_coverage_notes([self.fc(0)])
        assert len(notes) == 1
        assert "没有任何资金费数据" in notes[0]
        assert "被当成了 0" in notes[0]
        # 说出"本应有多少次",比只说"没有数据"更难被读者轻轻放过。
        assert str(self.fc(0).expected) in notes[0]

    def test_partial_coverage_reports_the_fraction(self) -> None:
        expected = self.fc(0).expected
        notes = funding_coverage_notes([self.fc(expected // 2)])
        assert len(notes) == 1
        assert "50%" in notes[0]

    def test_it_measures_against_the_simulated_span_not_the_requested_one(self) -> None:
        """没有 bar 的时段本来就不会产生持仓,那里缺资金费不构成失真——
        所以分母是首末 bar,不是请求区间。"""
        short = self.fc(
            0,
            first_bar=datetime(2026, 8, 1, tzinfo=UTC),
            last_bar=datetime(2026, 8, 2, tzinfo=UTC),
        )
        assert short.expected == 3  # 24 小时 / 8 小时
        assert len(funding_coverage_notes([short])) == 1

    def test_a_span_too_short_for_even_one_settlement_is_not_reported(self) -> None:
        tiny = self.fc(
            0,
            first_bar=datetime(2026, 8, 1, tzinfo=UTC),
            last_bar=datetime(2026, 8, 1, 4, tzinfo=UTC),
        )
        assert funding_coverage_notes([tiny]) == []

    def test_notes_are_sorted_by_symbol_so_the_list_is_stable(self) -> None:
        notes = funding_coverage_notes(
            [self.fc(0, symbol="XRP/USDT:USDT"), self.fc(0, symbol="ADA/USDT:USDT")]
        )
        assert notes[0].startswith("ADA/USDT:USDT")
        assert notes[1].startswith("XRP/USDT:USDT")

    def test_spacing_is_measured_from_the_data_not_the_stored_interval(self) -> None:
        """**库里那个配置值靠不住。** 实测:CXMT 存 1 小时、实际约 4.64 小时;
        ACE 存 4 小时、实际约 6.44 小时(Gate.io 对部分合约会动态调整结算
        频率)。拿存错的值当分母,一个数据其实是全的合约会被报成"只覆盖了
        25%"——降级清单里的假警报比没有警报更糟。"""
        first = datetime(2026, 3, 5, tzinfo=UTC)
        # 30 天,真实每 8 小时一次 = 90 次;而配置值错写成 2 小时。
        cov = FundingCoverage(
            symbol="ACE/USDT:USDT",
            first_bar=first,
            last_bar=first + timedelta(days=30),
            settlements=90,
            interval_hours=2,
            first_settlement=first,
            last_settlement=first + timedelta(days=30) - timedelta(hours=8),
        )
        assert round(cov.spacing_hours) == 8
        assert funding_coverage_notes([cov]) == []

    def test_with_no_data_at_all_it_falls_back_to_the_stored_interval(self) -> None:
        # 没得量,只能估——所以注记的措辞是"按 N 小时一次估算"。
        # 估歪了也不影响结论:0 就是 0。
        cov = self.fc(0)
        assert cov.spacing_hours == 8.0
        assert len(funding_coverage_notes([cov])) == 1

    def test_a_genuine_gap_is_still_caught_with_measured_spacing(self) -> None:
        """量出来的间距不能把真缺口也一起放过:ACE 的 bar 从 2025-06 起,
        而资金费只有 2026-03 之后的——这一条必须仍然报出来。"""
        cov = FundingCoverage(
            symbol="ACE/USDT:USDT",
            first_bar=datetime(2025, 6, 26, tzinfo=UTC),
            last_bar=datetime(2026, 8, 31, tzinfo=UTC),
            settlements=671,
            interval_hours=4,
            first_settlement=datetime(2026, 3, 5, tzinfo=UTC),
            last_settlement=datetime(2026, 8, 31, tzinfo=UTC),
        )
        notes = funding_coverage_notes([cov])
        assert len(notes) == 1
        assert "%" in notes[0]
