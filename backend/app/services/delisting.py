"""下架检测:让"合约消失了"这件事真的被记下来。

**为什么这是回测里最要命的一类偏差。** 标的池如果只包含**今天仍在交易**的
合约,那么每一次回测都隐含了"我当初就知道哪些币能活下来"——期间下架的合约
连同它们通常极难看的收益一起从样本里消失了。这就是生存者偏差,它让轮动/选股
类策略的历史表现系统性偏高,而且**在任何指标上都看不出来**。

**实测到的状态:** 引擎这边其实早就准备好了——`Listing.delisted_at` →
`DelistingEvent` → `_force_close`(用最后已知标记价强平并单独记进
`delisted_closures`)整条链路都在,还有测试覆盖。但:

* `CcxtAdapter._to_instrument()` 把 `delisted_at` **写死成 None**;
* 库里 21 个合约**全部** `status='trading'`,`delisted_at` 无一非空。

于是 `build_timeline` 里那句 `if listing.delisted_at is not None` 永远为假,
**整条下架链路在生产中是不可达的**——它只被测试执行过。

这个模块补上缺的那一环:把"交易所的合约列表里不再有它"翻译成一条带时间的
下架记录。

**只能向前生效。** 在这套系统开始运行之前就已经下架的合约,交易所的接口里
也查不到了,历史上的生存者偏差无法追溯修复——这一点必须说清楚,不能让人以为
装了这个就干净了。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class StoredInstrument:
    """库里已知的一个合约,以及它最后一根 K 线的时刻。"""

    instrument_id: int
    symbol: str
    last_bar: datetime | None


@dataclass(frozen=True)
class DelistingCandidate:
    instrument_id: int
    symbol: str
    delisted_at: datetime
    """**取最后一根 K 线的时刻,而不是"发现它不见了"的时刻。**

    回测需要知道的是它**什么时候停止交易**:`_force_close` 要在那一刻用最后
    已知的标记价强平。用发现时刻会让仓位在一段根本没有行情的区间里继续持有,
    而那段区间的盈亏是凭空捏造的。

    没有任何 K 线时退回发现时刻——那种合约在回测里本来也用不上。
    """


@dataclass(frozen=True)
class DelistingScan:
    candidates: list[DelistingCandidate]
    refused: str | None = None
    """非空表示**拒绝判定**,原因在此。此时 `candidates` 必为空。"""


def detect_delistings(
    stored: Sequence[StoredInstrument],
    live_symbols: frozenset[str],
    observed_at: datetime,
    *,
    min_live_ratio: float = 0.5,
) -> DelistingScan:
    """库里有、而交易所当前列表里没有的合约 = 已下架。

    **`min_live_ratio` 这道闸是这个函数最重要的部分。** 判据是"交易所没返回
    它",而交易所没返回的原因可能是它下架了,**也可能是这次请求出了问题**
    ——超时重试后拿到半截列表、权限变化、接口改版。把一次异常的响应当成
    真相,后果是**整个标的池被一次性标成下架**,而且这个动作会安静地污染
    之后所有的回测。

    所以:当前列表覆盖不到库里已知合约的一半时,一条都不标,把原因报出来
    让人看。宁可漏报一次下架(下次扫描还会发现),也不要错报一片。
    """
    if not stored:
        return DelistingScan(candidates=[])
    if not live_symbols:
        return DelistingScan(
            candidates=[],
            refused="交易所返回了空的合约列表 —— 这几乎一定是请求出了问题,而不是全部下架",
        )

    known = {item.symbol for item in stored}
    still_live = len(known & live_symbols)
    if still_live < len(known) * min_live_ratio:
        return DelistingScan(
            candidates=[],
            refused=(
                f"交易所当前列表只覆盖了库里 {len(known)} 个已知合约中的 {still_live} 个"
                f"(低于 {min_live_ratio:.0%})—— 更像是这次请求不完整,"
                "而不是一次大规模下架。本次不做任何标记"
            ),
        )

    return DelistingScan(
        candidates=[
            DelistingCandidate(
                instrument_id=item.instrument_id,
                symbol=item.symbol,
                delisted_at=item.last_bar or observed_at,
            )
            for item in stored
            if item.symbol not in live_symbols
        ]
    )
