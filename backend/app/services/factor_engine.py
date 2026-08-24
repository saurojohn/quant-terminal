"""因子批量计算与落库(Task 27)。

**不属于内核**(`app/factors` 才是)——这里做数据库 IO,把"已经查好的数据"
喂给纯函数 `build_panel`/`Factor.compute`,内核因此不需要知道数据是从哪
查来的,也不需要知道 event loop 长什么样。
"""

import math
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.factors.base import Factor, cross_sectional_rank
from app.factors.panel import build_panel
from app.factors.registry import list_factors, max_lookback
from app.repositories.factor import FactorRepository, FactorValueInput
from app.repositories.instrument import InstrumentRepository
from app.repositories.market_data import MarketDataRepository


async def compute_and_store_factors(
    session: AsyncSession,
    instrument_ids: Sequence[int],
    interval: str,
    ts: datetime,
    factors: Sequence[Factor] | None = None,
) -> int:
    """给定标的池与截止时刻,拉取刚好够用的历史数据,跑一遍 `factors`
    (默认是全部已注册的内核因子),横截面排名后落库。返回写入的行数。

    **`end=ts` 贯穿三处查询(K 线/资金费/持仓量)**——这是这个函数唯一
    的正确性要害:任何一处漏掉 `end`,算出来的就是一个"提前看到了未来"
    的因子值,而这类 bug 在当下跑一次是看不出来的,只有拿去做历史回测式
    的 IC 分析(Task 28)时,数字会好看得不真实。

    `factors` 参数是 Phase B 加的:调用方(`app/api/factors.py`)按当前
    用户解析出"内核因子 ∪ 该用户已训练完成的 ML 模型"这份合并列表传进来,
    这个函数本身不关心某个因子是手写的还是训练出来的——`Factor` 协议已经
    抹平了这个差异。**ML 因子算出的值落进同一张无 `user_id` 的
    `factor_values` 表**——这是刻意的(它本来就是全用户共享的市场衍生
    数据存储),归属校验完全交给上游 `app.services.factor_lookup` 做,不
    在这一层重复。
    """
    instrument_repo = InstrumentRepository(session)
    market_repo = MarketDataRepository(session)

    factors = list(factors) if factors is not None else list_factors()
    lookback = max((f.lookback for f in factors), default=max_lookback())
    klines_by_symbol = {}
    funding_by_symbol = {}
    oi_by_symbol = {}
    symbol_to_id: dict[str, int] = {}

    # **四次查询批量化,而不是 N 个标的各来一轮。** 此前是逐标的
    # `get_by_id` + `load_klines` + `load_funding_rates` + `load_open_interest`
    # 四次串行 await,20 个标的就是 80 次往返。实测 20 个标的 569ms。
    #
    # 没有改成 `asyncio.gather` 并发:**一个 `AsyncSession` 不能被并发使用**,
    # 那样会踩到 SQLAlchemy 的并发保护(或者更糟,静默错乱)。要并发就得每个
    # 标的开一条连接,而这里真正的问题是往返次数,批量化是对症的那一个。
    instruments = await instrument_repo.get_by_ids(list(instrument_ids))
    known_ids = [i for i in instrument_ids if i in instruments]

    # `end=ts` 一个都不能漏:point-in-time 计算里"最新"必须是截止 ts 的最新,
    # 读到 ts 之后的数据是数据层面的未来函数(见 `load_funding_rates` 的
    # 文档字符串),而且因子值看着完全正常,查不出来。
    klines_by_id = await market_repo.load_klines_for(
        known_ids, interval, lookback + 1, end=ts
    )
    funding_by_id = await market_repo.load_funding_rates_for(
        known_ids, lookback + 1, end=ts
    )
    oi_by_id = await market_repo.load_open_interest_for(known_ids, lookback + 1, end=ts)

    for instrument_id in known_ids:
        klines = klines_by_id.get(instrument_id)
        if not klines:
            continue  # 这个标的在 ts 之前完全没有行情,算不出任何因子
        symbol = instruments[instrument_id].symbol
        symbol_to_id[symbol] = instrument_id
        klines_by_symbol[symbol] = klines
        funding_by_symbol[symbol] = funding_by_id.get(instrument_id, [])
        oi_by_symbol[symbol] = oi_by_id.get(instrument_id, [])

    if not klines_by_symbol:
        return 0

    panel = build_panel(klines_by_symbol, funding_by_symbol, oi_by_symbol)

    rows: list[FactorValueInput] = []
    for factor in factors:
        values = factor.compute(panel)
        ranked = cross_sectional_rank(values)
        for symbol in panel.symbols:
            value = values.get(symbol)
            if value is None or math.isnan(value):  # 数据不足,不落库半个结果
                continue
            rank = ranked.get(symbol)
            rows.append(
                FactorValueInput(
                    instrument_id=symbol_to_id[symbol],
                    factor_name=factor.name,
                    ts=ts,
                    value=float(value),
                    rank_pct=float(rank) if rank is not None and not math.isnan(rank) else None,
                )
            )

    return await FactorRepository(session).upsert_values(rows)
