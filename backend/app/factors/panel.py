"""因子计算的统一输入:多标的 × 时间面板(DESIGN.md §5.4)。

**`build_panel` 是纯函数**——接受调用方已经查好的 K 线/资金费/持仓量列表,
不接触数据库。真正的查询在 `app/services`(不属于内核,允许 IO),这里只
负责把"若干标的各自一份时间序列"对齐成同一套时间坐标系下的 DataFrame,
因子实现因此不需要关心数据是从哪查来的、原始时间戳对不对得上。
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

import pandas as pd

from app.domain.market_data import FundingRate, Kline, OpenInterestPoint


@dataclass(frozen=True)
class Panel:
    """所有字段都是 index=时间戳(升序)、columns=symbol 的 DataFrame,
    同一套坐标系——因子实现只管按列取数,不需要自己对齐。

    `open_interest`/`funding_rate` 可能整列 NaN(某些标的没有这类数据),
    因子实现必须能容忍 NaN,而不是假设数据总是齐全的。
    """

    close: pd.DataFrame
    high: pd.DataFrame
    low: pd.DataFrame
    volume: pd.DataFrame
    open_interest: pd.DataFrame
    funding_rate: pd.DataFrame

    @property
    def symbols(self) -> list[str]:
        return list(self.close.columns)


def _to_float(value: Decimal | None) -> float:
    return float(value) if value is not None else float("nan")


def _price_frame(klines_by_symbol: Mapping[str, Sequence[Kline]], field: str) -> pd.DataFrame:
    series = {
        symbol: pd.Series(
            [_to_float(getattr(k, field)) for k in klines],
            index=[k.open_time for k in klines],
        )
        for symbol, klines in klines_by_symbol.items()
    }
    # `pd.DataFrame(dict_of_series)` 按各 Series 自己的 index 做外连接对齐——
    # 标的之间历史长度不一致(比如后上市的合约)是常态,缺的地方留 NaN,
    # 不是拿 0 或前值填充去冒充"这个时刻其实有数据"。
    return pd.DataFrame(series).sort_index()


def _sparse_frame(
    points_by_symbol: Mapping[str, Sequence[tuple[object, Decimal]]],
) -> pd.DataFrame:
    series = {
        symbol: pd.Series([float(v) for _, v in points], index=[ts for ts, _ in points])
        for symbol, points in points_by_symbol.items()
    }
    return pd.DataFrame(series).sort_index()


def build_panel(
    klines_by_symbol: Mapping[str, Sequence[Kline]],
    funding_by_symbol: Mapping[str, Sequence[FundingRate]] | None = None,
    oi_by_symbol: Mapping[str, Sequence[OpenInterestPoint]] | None = None,
) -> Panel:
    close = _price_frame(klines_by_symbol, "close")
    high = _price_frame(klines_by_symbol, "high")
    low = _price_frame(klines_by_symbol, "low")
    volume = _price_frame(klines_by_symbol, "volume")

    funding_raw = _sparse_frame(
        {
            symbol: [(f.funding_time, f.rate) for f in rates]
            for symbol, rates in (funding_by_symbol or {}).items()
        }
    )
    oi_raw = _sparse_frame(
        {
            symbol: [(p.ts, p.oi) for p in points]
            for symbol, points in (oi_by_symbol or {}).items()
        }
    )

    # 资金费/持仓量的采样频率通常低于 K 线(比如 8h 一次资金费 vs 1h 一根
    # K 线)——对齐到 K 线的时间轴上再前向填充,是"最近一次已知值持续生效
    # 到下一次结算/采样之前"的真实语义,不是插值臆造出中间点。
    # **列也要对齐到 `close.columns`**——某个标的完全没有资金费/持仓量数据
    # 时,`funding_raw`/`oi_raw` 里根本不会有它那一列,不显式补上就会在
    # 后续按 symbol 取值时直接 KeyError,而不是拿到预期中的整列 NaN。
    funding = (
        funding_raw.reindex(index=close.index, columns=close.columns).ffill()
        if not funding_raw.empty
        else pd.DataFrame(index=close.index, columns=close.columns, dtype=float)
    )
    open_interest = (
        oi_raw.reindex(index=close.index, columns=close.columns).ffill()
        if not oi_raw.empty
        else pd.DataFrame(index=close.index, columns=close.columns, dtype=float)
    )

    return Panel(
        close=close, high=high, low=low, volume=volume,
        open_interest=open_interest, funding_rate=funding,
    )
