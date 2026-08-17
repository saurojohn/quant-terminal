"""按账户模式分发 `PaperTradingEngine`/`LiveTradingEngine`(实盘 Phase 2)。

**这是全项目里"要不要把这个账户当成实盘账户对待"这个判断唯一该做的地方。**
在此之前,所有构造引擎的调用点都按具体类名直接 `PaperTradingEngine.
create(...)`——那在项目里只有一种账户模式(模拟盘)时没有问题,但
`AccountMode.LIVE` 出现之后,继续到处按类名硬编码意味着新增一种账户
模式要在好几个文件里分别改。这个工厂把"选哪个引擎"收口成一次判断,
调用点只关心"给我这个账户对应的引擎",不必自己感知 `AccountMode`。

**不是所有调用点都要换成这个工厂。** `app/worker.py` 的资金费/强平定时
扫描建立在"本地持仓账本是权威状态"这个假设上——那对实盘账户从设计上就
不成立(见 `app/repositories/trading.py::list_accounts_with_open_
positions` 的文档字符串),继续靠该方法自己的过滤排除 `LIVE` 账户,不
经过这个工厂。`app/services/auto_trading.py` 的自动调仓 tick 逻辑**从
实盘 Phase 4 起改为经过这个工厂**——`LiveTradingEngine` 已经补齐了
`resolve_spec`/`instrument_for`/`current_mark_price`/`refresh_account`
这几个原本只有 `PaperTradingEngine` 才有的方法(见 `live_engine.py` 对应
方法的文档字符串,特别是 `refresh_account` 关于"为什么不能直接拿
`balance.total` 当 `wallet_balance`"的说明),两种引擎现在共享同一套
`plan_rebalance` 消费得了的接口形状。
"""

from collections.abc import Mapping

from redis.asyncio import Redis

from app.domain.enums import AccountMode
from app.domain.instruments import Instrument
from app.repositories.instrument import InstrumentRepository
from app.repositories.trading import TradingRepository
from app.services.live_engine import LiveTradingEngine
from app.services.paper_engine import PaperTradingEngine


async def create_engine_for(
    account_id: int,
    instrument_repo: InstrumentRepository,
    trading_repo: TradingRepository,
    *,
    redis: Redis | None = None,
    instrument_cache: Mapping[int, Instrument] | None = None,
) -> PaperTradingEngine | LiveTradingEngine:
    account_row = await trading_repo.get_account_row(account_id)
    if account_row is None:
        raise ValueError(f"账户 {account_id} 不存在")

    if account_row.mode is AccountMode.LIVE:
        # `instrument_cache` 对 `LiveTradingEngine` 没有意义(它不像
        # `PaperTradingEngine` 那样一次性预取持仓合约的元数据用于批量场景,
        # 见 fix #7 的背景),不传。`redis` 要传——`current_mark_price()`
        # 需要它读实时标记价(实盘 Phase 4 新增,自动调仓要用)。
        return await LiveTradingEngine.create(account_id, instrument_repo, trading_repo, redis=redis)

    return await PaperTradingEngine.create(
        account_id, instrument_repo, trading_repo, redis=redis, instrument_cache=instrument_cache
    )
