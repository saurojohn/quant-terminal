"""符号规范化。

系统内部一律使用 CCXT 风格的规范化符号 `BASE/QUOTE:SETTLE`(如 `BTC/USDT:USDT`),
交易所原始符号(Gate.io 的 `BTC_USDT`、Binance 的 `BTCUSDT`)只在适配器边界出现。

**为什么用注册表而不是字符串规则**:Binance 的原始符号是无分隔符拼接的,
`BTCUSDT` 在不知道计价币列表的前提下无法唯一切分(`BTCUSD` + `T`? `BTC` + `USDT`?),
更别说新上市的计价币。Gate.io 的下划线分隔虽然可解析,但为两家交易所维护
两套解析规则、还要跟着交易所命名变化走,不如直接以"已加载的合约列表"为
唯一事实来源——双向映射天然可逆,且不会因为交易所改命名规则而悄悄出错。
"""

from dataclasses import dataclass


class SymbolNotFoundError(KeyError):
    """请求的符号不在该交易所已加载的合约列表中。"""


@dataclass(frozen=True)
class SymbolPair:
    """一个合约的规范化符号与交易所原始符号。"""

    symbol: str
    """规范化符号,如 "BTC/USDT:USDT"。"""

    raw_symbol: str
    """交易所原始符号,如 "BTC_USDT"(Gate.io)/ "BTCUSDT"(Binance)。"""


class SymbolRegistry:
    """某个交易所的规范化符号 ↔ 原始符号双向映射。

    由适配器在 `load_markets()` 后构建。构造时会拒绝任一方向上的重复键——
    重复意味着映射不再可逆,与其让它悄悄丢失一个合约,不如立刻失败。
    """

    def __init__(self, pairs: list[SymbolPair]) -> None:
        self._to_raw: dict[str, str] = {}
        self._to_symbol: dict[str, str] = {}
        for pair in pairs:
            if pair.symbol in self._to_raw:
                raise ValueError(f"规范化符号重复: {pair.symbol}")
            if pair.raw_symbol in self._to_symbol:
                raise ValueError(f"原始符号重复: {pair.raw_symbol}")
            self._to_raw[pair.symbol] = pair.raw_symbol
            self._to_symbol[pair.raw_symbol] = pair.symbol

    def to_raw(self, symbol: str) -> str:
        """规范化符号 → 交易所原始符号。"""
        try:
            return self._to_raw[symbol]
        except KeyError as exc:
            raise SymbolNotFoundError(f"未知的规范化符号: {symbol}") from exc

    def to_symbol(self, raw_symbol: str) -> str:
        """交易所原始符号 → 规范化符号。"""
        try:
            return self._to_symbol[raw_symbol]
        except KeyError as exc:
            raise SymbolNotFoundError(f"未知的原始符号: {raw_symbol}") from exc

    def symbols(self) -> list[str]:
        return list(self._to_raw)

    def __len__(self) -> int:
        return len(self._to_raw)

    def __contains__(self, symbol: object) -> bool:
        return symbol in self._to_raw
