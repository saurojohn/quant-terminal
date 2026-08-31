"""下架检测(`services/delisting.py`)。

这个函数的全部风险在**错报**上:判据是"交易所没返回它",而没返回的原因也
可能是这次请求出了问题。错报一次的后果是整个标的池被标成下架,并且安静地
污染之后所有的回测。
"""

from datetime import UTC, datetime, timedelta

from app.services.delisting import StoredInstrument, detect_delistings

NOW = datetime(2026, 8, 31, tzinfo=UTC)


def stored(*symbols: str, last_bar: datetime | None = NOW - timedelta(days=7)) -> list[StoredInstrument]:
    return [
        StoredInstrument(instrument_id=i, symbol=s, last_bar=last_bar)
        for i, s in enumerate(symbols, start=1)
    ]


class TestDetection:
    def test_a_symbol_the_exchange_no_longer_lists_is_delisted(self) -> None:
        scan = detect_delistings(
            stored("BTC/USDT:USDT", "DEAD/USDT:USDT"),
            frozenset({"BTC/USDT:USDT"}),
            NOW,
        )
        assert [c.symbol for c in scan.candidates] == ["DEAD/USDT:USDT"]
        assert scan.refused is None

    def test_nothing_is_flagged_when_everything_is_still_listed(self) -> None:
        scan = detect_delistings(
            stored("BTC/USDT:USDT", "ETH/USDT:USDT"),
            frozenset({"BTC/USDT:USDT", "ETH/USDT:USDT"}),
            NOW,
        )
        assert scan.candidates == []

    def test_delisted_at_is_the_last_bar_not_the_moment_we_noticed(self) -> None:
        """**回测要知道的是它什么时候停止交易**,`_force_close` 要在那一刻用
        最后已知的标记价强平。用发现时刻会让仓位在一段根本没有行情的区间里
        继续持有,那段区间的盈亏是凭空捏造的。"""
        last = NOW - timedelta(days=40)
        scan = detect_delistings(
            stored("DEAD/USDT:USDT", last_bar=last), frozenset({"X/USDT:USDT"}) | frozenset(), NOW
        )
        # 上面这个 live 集合覆盖率为 0,会被闸拦下——单独构造一个够大的池子。
        big = stored(*[f"S{i}/USDT:USDT" for i in range(9)])
        big.append(StoredInstrument(instrument_id=99, symbol="DEAD/USDT:USDT", last_bar=last))
        scan = detect_delistings(
            big, frozenset(f"S{i}/USDT:USDT" for i in range(9)), NOW
        )
        [candidate] = scan.candidates
        assert candidate.delisted_at == last

    def test_without_any_bars_it_falls_back_to_the_observation_time(self) -> None:
        big = stored(*[f"S{i}/USDT:USDT" for i in range(9)])
        big.append(StoredInstrument(instrument_id=99, symbol="DEAD/USDT:USDT", last_bar=None))
        scan = detect_delistings(big, frozenset(f"S{i}/USDT:USDT" for i in range(9)), NOW)
        assert scan.candidates[0].delisted_at == NOW


class TestItRefusesToActOnASuspiciousListing:
    """**这一组才是这个函数存在的理由。** 宁可漏报一次下架(下次扫描还会
    发现),也不要错报一片。"""

    def test_an_empty_listing_marks_nothing(self) -> None:
        scan = detect_delistings(stored("BTC/USDT:USDT", "ETH/USDT:USDT"), frozenset(), NOW)
        assert scan.candidates == []
        assert scan.refused is not None
        assert "空的合约列表" in scan.refused

    def test_a_half_missing_listing_marks_nothing(self) -> None:
        """一次超时重试拿回半截列表,不能被当成"一半的合约同时下架了"。"""
        symbols = [f"S{i}/USDT:USDT" for i in range(10)]
        scan = detect_delistings(stored(*symbols), frozenset(symbols[:4]), NOW)
        assert scan.candidates == []
        assert scan.refused is not None and "不完整" in scan.refused

    def test_just_above_the_ratio_still_acts(self) -> None:
        # 10 个里还在的有 6 个 —— 超过 50%,正常判定其余 4 个下架。
        symbols = [f"S{i}/USDT:USDT" for i in range(10)]
        scan = detect_delistings(stored(*symbols), frozenset(symbols[:6]), NOW)
        assert scan.refused is None
        assert len(scan.candidates) == 4

    def test_an_empty_database_is_not_an_error(self) -> None:
        assert detect_delistings([], frozenset({"BTC/USDT:USDT"}), NOW).candidates == []
