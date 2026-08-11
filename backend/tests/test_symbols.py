"""符号注册表(Task 4)。"""

import pytest

from app.exchanges.symbols import SymbolNotFoundError, SymbolPair, SymbolRegistry

GATE_PAIRS = [
    SymbolPair("BTC/USDT:USDT", "BTC_USDT"),
    SymbolPair("ETH/USDT:USDT", "ETH_USDT"),
]
BINANCE_PAIRS = [
    SymbolPair("BTC/USDT:USDT", "BTCUSDT"),
    SymbolPair("ETH/USDT:USDT", "ETHUSDT"),
]


class TestRoundTrip:
    @pytest.mark.parametrize("pairs", [GATE_PAIRS, BINANCE_PAIRS], ids=["gate", "binance"])
    def test_round_trip_both_directions(self, pairs: list[SymbolPair]) -> None:
        registry = SymbolRegistry(pairs)
        for pair in pairs:
            assert registry.to_symbol(registry.to_raw(pair.symbol)) == pair.symbol
            assert registry.to_raw(registry.to_symbol(pair.raw_symbol)) == pair.raw_symbol

    def test_same_canonical_symbol_maps_to_different_raw_per_exchange(self) -> None:
        """同一个规范化符号在两家交易所有不同的原始形式——这正是内部统一
        用规范化符号的理由。"""
        assert SymbolRegistry(GATE_PAIRS).to_raw("BTC/USDT:USDT") == "BTC_USDT"
        assert SymbolRegistry(BINANCE_PAIRS).to_raw("BTC/USDT:USDT") == "BTCUSDT"


class TestRejectsAmbiguity:
    def test_duplicate_canonical_symbol_rejected(self) -> None:
        """重复键意味着映射不再可逆——与其静默丢掉一个合约,不如立刻失败。"""
        with pytest.raises(ValueError, match="规范化符号重复"):
            SymbolRegistry([SymbolPair("BTC/USDT:USDT", "A"), SymbolPair("BTC/USDT:USDT", "B")])

    def test_duplicate_raw_symbol_rejected(self) -> None:
        with pytest.raises(ValueError, match="原始符号重复"):
            SymbolRegistry([SymbolPair("A/USDT:USDT", "X"), SymbolPair("B/USDT:USDT", "X")])


class TestLookupFailures:
    def test_unknown_canonical_symbol(self) -> None:
        with pytest.raises(SymbolNotFoundError, match="未知的规范化符号"):
            SymbolRegistry(GATE_PAIRS).to_raw("NOPE/USDT:USDT")

    def test_unknown_raw_symbol(self) -> None:
        with pytest.raises(SymbolNotFoundError, match="未知的原始符号"):
            SymbolRegistry(GATE_PAIRS).to_symbol("NOPE_USDT")

    def test_symbol_not_found_is_a_key_error(self) -> None:
        """SymbolNotFoundError 继承自 KeyError,调用方按 KeyError 处理也不会漏。"""
        with pytest.raises(KeyError):
            SymbolRegistry(GATE_PAIRS).to_raw("NOPE/USDT:USDT")


class TestContainerProtocol:
    def test_len_and_contains(self) -> None:
        registry = SymbolRegistry(GATE_PAIRS)
        assert len(registry) == 2
        assert "BTC/USDT:USDT" in registry
        assert "NOPE/USDT:USDT" not in registry

    def test_symbols_lists_canonical_form(self) -> None:
        assert set(SymbolRegistry(GATE_PAIRS).symbols()) == {"BTC/USDT:USDT", "ETH/USDT:USDT"}

    def test_empty_registry(self) -> None:
        registry = SymbolRegistry([])
        assert len(registry) == 0
        assert registry.symbols() == []
