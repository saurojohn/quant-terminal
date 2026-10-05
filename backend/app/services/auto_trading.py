"""模拟盘实时自动调仓的核心 tick 逻辑(Phase D)。

**这一层新增的自动化执行,是全项目里第一次由系统自己决定下单,不是用户
手动点的**——即便只是模拟盘,风险性质也和其余部分不同,所以设计上比
别处更保守(见下方每个安全阀的注释),也因此这里的每次 tick 都要留痕
(`app.repositories.auto_trade.AutoTradeRepository.record_run`):策略以为
调到了目标权重、实际没调成,或者这一轮压根没跑起来,不留痕这类偏差就
完全不可见。

**不复用 `app.strategies.rotation.RotationStrategy`**——那是回测专用的,
`_weights_for` 依赖 `Context.history()`(历史 bar 面板 + T+1 语义),没有
任何路径把它接到实时/当前数据上。这里直接写"打分排序 → top_n → 等权
分配"这几行选股逻辑(复用 `app.strategies.weighting` 里纯函数
`equal_weights`/`normalise`,那部分是内核、不挑历史/实时数据),不强行
套一个不匹配的基类。`plan_rebalance`(`app.backtest.rebalancer`)同样是
纯函数、不挑数据来源,原样复用。
"""

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.backtest.rebalancer import RebalancePlan, SkippedAdjustment, plan_rebalance
from app.domain.enums import MarginMode, OrderSide, OrderSource
from app.domain.market_data import Kline
from app.engine.spec import InstrumentSpec
from app.exchanges.retention import INTERVAL_SECONDS
from app.factors.panel import build_panel
from app.models.auto_trade import AutoTradeConfig
from app.repositories.instrument import InstrumentRepository
from app.repositories.market_data import MarketDataRepository
from app.repositories.trading import TradingRepository
from app.services.liquidity_guard import LiquidityBreach
from app.services.liquidity_guard import screen as screen_liquidity
from app.services.live_engine import LiveTradingEngine
from app.services.ml_registry import MLModelNotAvailableError, load_ml_factor
from app.services.paper_engine import UnknownSymbolError
from app.services.trading_engine_factory import create_engine_for
from app.services.universe_resolution import resolve_universe_members
from app.strategies.weighting import equal_weights, normalise

logger = logging.getLogger(__name__)


class AutoTradingSkipped(Exception):
    """这一轮 tick 是预期内的空转(标的池为空、模型不可用、打不出分、
    排名结果为空)——调用方据此只记一条审计行,不触发熔断。
    与真正未预期的异常(触发熔断的那种)是两个不同的处理分支。
    """

    def __init__(self, message: str, *, data_as_of: datetime | None = None) -> None:
        super().__init__(message)
        self.data_as_of = data_as_of
        """这一轮已经拿到的最新行情时刻,拿不到就是 None。

        **跳过的那条路径最需要这个值:数据陈旧本身就是跳过的原因。**
        少了它,审计行只能读到一句人写的理由,读不到那个可以被后来的人
        重新验算的数字。"""


class AutoTradingPartiallyExecuted(RuntimeError):
    """tick 在**已经向交易所真实提交了若干笔订单之后**才失败。

    **存在这个异常类型的唯一理由:审计流水不能说谎。** 下单循环里每一笔
    都由 `LiveTradingEngine.place_order` 各自 commit(幂等状态机要求提交前
    就落库),所以第 N 笔失败时,前 N-1 笔既撤不回交易所、本地订单行也已经
    落了。调用方(`app/worker.py::_run_auto_trading`)的 `except` 分支会
    `session.rollback()` —— 那句 rollback 对这些已提交的订单毫无作用,却很
    容易让人以为"这轮被回滚了,什么都没发生"。

    如果审计行继续无条件写 `order_count=0`,事后排查熔断的人看到的就是
    "这轮一单没下",而真实情况是仓位已经变了。把已提交笔数带出来,让
    `auto_trade_runs.order_count` 记录真实发生过的事。
    """

    def __init__(self, cause: BaseException, orders_submitted: int) -> None:
        super().__init__(
            f"自动调仓在已提交 {orders_submitted} 笔订单后失败:{cause}"
        )
        self.cause = cause
        self.orders_submitted = orders_submitted


@dataclass(frozen=True)
class AutoTradeConfigSnapshot:
    """`AutoTradeConfig` 的只读快照——`app.worker._run_auto_trading` 一次
    扫描要在同一个 `session` 上依次处理多个账户,某个账户的 tick 失败会
    触发 `session.rollback()`;SQLAlchemy 的 rollback 会让**这个 session
    里全部** ORM 对象过期,不只是失败的那一个——而它的 asyncio 扩展不支持
    通过普通属性访问触发懒加载(需要显式 `await session.xxx()`),后面还
    没处理到的账户如果继续读原始 ORM 对象的属性,会直接炸
    `MissingGreenlet`(真实复现过,不是预防性设计)。在进入循环前把每个
    配置整个拷贝成这个不可变快照,循环体从此只读普通 Python 值,不再
    触碰任何可能过期的 ORM 属性。
    """

    account_id: int
    model_id: int
    universe_id: int
    top_n: int
    allow_short: bool
    leverage_cap: Decimal
    interval: str
    min_rebalance_interval_minutes: int
    margin_buffer: Decimal
    min_weight_change: Decimal
    last_run_at: datetime | None
    maker_offset_bps: Decimal | None = None
    """挂单调仓的偏移基点。`None`(默认)= 走市价单,与这个字段加入之前
    完全一样。

    给了数值就改下 post-only 限价单,挂在标记价 ± 该基点数处——省下的是
    taker 与 maker 的费差(Gate.io 的 maker 是**返佣**,两者差 0.00085),
    代价是**可能不成交**:这一轮没调到目标权重,下一轮会从实际持仓重新算。
    """

    min_score: Decimal | None = None
    """最低分门槛,`None` 表示关闭(默认)。

    见 `rank_targets`:top-N 排名永远会挑满一个组合,哪怕模型对全池都是
    负预测。开着这个门槛时,分数不够的名额留成现金而不是摊给够格的那几个。
    """

    max_notional_per_tick: Decimal | None = None
    """实盘专属安全阀(实盘 Phase 4)——模拟盘账户恒为 `None`,`None` 时
    不做任何名义价值限制。见 `AutoTradeConfig.max_notional_per_tick` 与
    `run_auto_trading_tick` 里这个字段的用法。"""

    max_bar_participation: Decimal | None = None
    """单个标的的加仓最多占该标的一根 bar 典型成交额的多少。`None` = 不限制。
    见 `app/services/liquidity_guard.py`。"""

    max_drawdown_pct: Decimal | None = None
    max_daily_loss_pct: Decimal | None = None
    """结果反馈型安全阀的两个阈值。**判定不在这个模块里**——它发生在
    `app/worker.py::_check_drawdown_guard` 的 tick 前置检查阶段,和
    `max_notional_per_tick`(在 tick *内部*按目标仓位判定)不同层:回撤要看
    的是账户的历史权益,而 `run_auto_trading_tick` 只认得当下这一轮的目标
    权重,没有、也不该有历史的概念。
    """


def snapshot_config(config: AutoTradeConfig) -> AutoTradeConfigSnapshot:
    return AutoTradeConfigSnapshot(
        account_id=config.account_id,
        model_id=config.model_id,
        universe_id=config.universe_id,
        top_n=config.top_n,
        allow_short=config.allow_short,
        leverage_cap=config.leverage_cap,
        interval=config.interval,
        min_rebalance_interval_minutes=config.min_rebalance_interval_minutes,
        margin_buffer=config.margin_buffer,
        min_weight_change=config.min_weight_change,
        min_score=config.min_score,
        maker_offset_bps=config.maker_offset_bps,
        last_run_at=config.last_run_at,
        max_notional_per_tick=config.max_notional_per_tick,
        max_bar_participation=config.max_bar_participation,
        max_drawdown_pct=config.max_drawdown_pct,
        max_daily_loss_pct=config.max_daily_loss_pct,
    )


@dataclass(frozen=True)
class AutoTradingTickResult:
    target_weights: dict[str, Decimal]
    achieved_weights: dict[str, Decimal]
    skipped: list[dict[str, Any]] = field(default_factory=list)
    scaled_down: Decimal | None = None
    order_count: int = 0

    scores: dict[str, float] = field(default_factory=dict)
    """模型对**全池**每个标的打的分,不只是被选中的那几个。

    落选的分同样要带出去:没有它们,审计行答不出"第 4 名和第 3 名差多少",
    也就分不清这一轮是模型真的看好前三名,还是它们只是最不烂的那几个。"""

    model_id: int | None = None
    """打出这批分的模型。配置里的 `model_id` 随时可改,审计行得自解释。"""

    data_as_of: datetime | None = None
    """这一轮实际用到的最新那根 K 线的时刻(`_common_as_of` 的结果)。

    `ts` 是"这一轮什么时候跑的",这一个是"它看到的世界停在什么时候"——
    两者之差就是决策依据有多旧。见 `AutoTradeRun.data_as_of`。"""


def rank_targets(
    scores: dict[str, float],
    *,
    top_n: int,
    allow_short: bool,
    min_score: float | None = None,
) -> dict[str, Decimal]:
    """打分 → 目标权重。与 `RotationStrategy._targets` 同一套算法(多空
    两条腿各占一半总敞口),但直接写成一个独立的纯函数——原方法是实例
    方法且依赖 `Context`,这里没有 `Context` 可用,复制这几行逻辑比硬凑
    一个假 `Context` 更清楚也更安全。

    `min_score` 是"分数不够就别做"的门槛,**默认关闭**。关闭时这个函数与
    加入这个参数之前逐字节等价(与 `build_folds` 在 `folds=1` 时的处理
    同一条纪律):既有账户的行为不能因为多了一个可选功能而悄悄变样。

    **门槛为什么必要:** top-N 排名永远会挑满一个组合。实测过一次真实的
    tick——全池两个标的分别是 -0.0011 和 -0.0012,模型预测两个**都要跌**,
    而策略照样 100% 做多了其中"没那么差"的那个。没有门槛,策略在没有机会
    的行情里也会一直满仓换手,白交手续费。

    **门槛对多空是对称的:** 做多要求 `score >= min_score`,做空要求
    `score <= -min_score`。做空的理由是"模型认为它要跌",跌得不够多同样
    不值得动手。
    """
    ranked = sorted(scores, key=lambda s: (-scores[s], s))
    longs = ranked[:top_n]
    shorts = ranked[-top_n:] if allow_short else []
    shorts = [s for s in shorts if s not in longs]

    if min_score is None:
        if not longs:
            return {}
        long_weights = equal_weights(longs)
        if not shorts:
            return normalise(long_weights, Decimal(1))
        short_weights = equal_weights(shorts)
        return {
            **normalise(long_weights, Decimal("0.5")),
            **{s: -w for s, w in normalise(short_weights, Decimal("0.5")).items()},
        }

    qualified_longs = [s for s in longs if scores[s] >= min_score]
    qualified_shorts = [s for s in shorts if scores[s] <= -min_score]
    return _gated_weights(
        qualified_longs, qualified_shorts, top_n=top_n, allow_short=allow_short
    )


def _gated_weights(
    longs: list[str], shorts: list[str], *, top_n: int, allow_short: bool
) -> dict[str, Decimal]:
    """门槛筛过之后的权重分配。

    **没通过门槛的那些名额留成现金,不摊给通过的那几个。** 三个名额里只有
    一个标的够格时,给它 100% 而不是 33%,等于把"机会变少了"读成了"信心
    变强了"——这两件事恰好相反,而前者的正确反应是**减少**敞口。这也是
    这个函数存在的全部理由:没有它,门槛会在最不该加杠杆的时候加杠杆。

    多空各占一半总敞口的约定不变(`allow_short` 时),所以一边没人够格
    时另一边也不会顶上来占满。
    """
    side_gross = Decimal(1) if not allow_short else Decimal("0.5")
    slots = Decimal(top_n)

    weights: dict[str, Decimal] = {}
    if longs:
        gross = side_gross * Decimal(len(longs)) / slots
        weights.update(normalise(equal_weights(longs), gross))
    if shorts:
        gross = Decimal("0.5") * Decimal(len(shorts)) / slots
        weights.update({s: -w for s, w in normalise(equal_weights(shorts), gross).items()})
    return weights


def _skipped_to_json(plan: RebalancePlan) -> list[dict[str, Any]]:
    return [
        {
            "symbol": s.symbol,
            "reason": s.reason,
            "target_weight": str(s.target_weight),
            "achieved_weight": str(s.achieved_weight),
        }
        for s in plan.skipped
    ]


MAX_SCORE_BAR_AGE_INTERVALS = 3
"""打分所用的最新 K 线最多可以比本轮时间旧几个周期。

3 个周期是给采集/回填留的余量(1h 周期即 3 小时),再旧就不是"稍有延迟"
而是数据源停了。见 `run_auto_trading_tick` 里用到它的地方。
"""


def _common_as_of(klines_by_symbol: dict[str, list[Kline]]) -> datetime:
    """打分要用的共同 as-of 时刻:各标的最新 K 线时间的中位数。

    **不对齐的后果是一笔看起来完全正常、方向却相反的交易。**
    打分是横截面的:`build_panel` 按各标的自己的时间轴做外连接,因子取的是
    面板最后一行。只要有一个标的比别人多一根 K 线,最后一行就只有它有值,
    其余标的全是 NaN——而 `MLFactor.compute` 对"任何一个特征缺失就整行不参与
    预测"的处理本身是对的,于是整池只剩那一个还能打出分,`top_n` 形同虚设,
    组合 100% 压在它身上。

    实测:标的池 16 个标的,BTC 因为上一次回填多落了一根 1h 线,打分结果塌缩
    成只有 BTC,系统全仓买入;按共同时刻重算后 BTC 在 9 个有数据的标的里排
    第 7,第一名是另一个。数据参差不是异常,是常态(不同交易所、不同回填
    时间、薄标的的缺口都会造成)。

    取**中位数**而不是最小/最大值:跑在前面的单个标的拖不动它,落在后面的
    单个标的也拖不动它。真正在这个时刻没有数据的标的,自然在面板尾行是
    NaN 而被排除——这正是想要的语义,和"因为别人多一根线而被排除"完全不同。
    """
    latest = sorted(ks[-1].open_time for ks in klines_by_symbol.values())
    return latest[(len(latest) - 1) // 2]


async def run_auto_trading_tick(
    session: AsyncSession,
    config: AutoTradeConfigSnapshot,
    *,
    account_id: int,
    user_id: int,
    ts: datetime,
    redis: Any,
) -> AutoTradingTickResult:
    """跑一个账户的一次调仓 tick。

    `AutoTradingSkipped` 表示"这一轮没什么可做的",调用方不应把它当
    失败处理;任何其它异常都意味着真正未预期的情况,调用方
    (`app.worker.run_auto_trading`)会据此置位熔断——这个函数本身不知道
    熔断这件事,只管把一次 tick 的核心逻辑跑完或者抛出去。
    """
    try:
        ml_factor = await load_ml_factor(session, user_id, config.model_id)
    except MLModelNotAvailableError as exc:
        raise AutoTradingSkipped(f"模型不可用:{exc}") from exc

    universe = await resolve_universe_members(config.universe_id, None, ts, session, user_id)
    if not universe:
        raise AutoTradingSkipped("标的池为空")

    interval_seconds = INTERVAL_SECONDS.get(config.interval)
    if interval_seconds is None:
        raise AutoTradingSkipped(f"不支持的周期:{config.interval!r}")

    market_repo = MarketDataRepository(session)
    lookback = ml_factor.lookback
    klines_by_symbol = {}
    funding_by_symbol = {}
    oi_by_symbol = {}
    for instrument_id, ref in universe.items():
        klines = await market_repo.load_klines(instrument_id, config.interval, end=ts, limit=lookback + 1)
        if not klines:
            continue
        klines_by_symbol[ref.symbol] = klines
        funding_by_symbol[ref.symbol] = await market_repo.load_funding_rates(
            instrument_id, end=ts, limit=lookback + 1
        )
        oi_by_symbol[ref.symbol] = await market_repo.load_open_interest(
            instrument_id, end=ts, limit=lookback + 1
        )

    if not klines_by_symbol:
        # 这一处在 as_of 之前:一根线都没取到,自然也没有"数据停在什么时候"。
        raise AutoTradingSkipped("没有足够的行情数据打分")

    as_of = _common_as_of(klines_by_symbol)
    max_age = timedelta(seconds=interval_seconds) * MAX_SCORE_BAR_AGE_INTERVALS
    if ts - as_of > max_age:
        # **数据陈旧必须停手,不能照常下单。** `load_klines` 取的是"截止 ts 的
        # 最后 N 根",它对这些线有多旧一无所知——K 线表停止更新时(实测见过
        # 停在 1.5 天前),打分照常算得出来、订单照常下得出去,全程零异常,
        # 唯一的症状是系统在按一个和当下市场无关的快照持续交易。
        raise AutoTradingSkipped(
            f"行情数据陈旧:最新 {config.interval} K 线在 {as_of.isoformat()},"
            f"距本轮 {ts - as_of},超过上限 {max_age};本轮不下单",
            data_as_of=as_of,
        )

    # 跑在 as_of 前面的标的按 as_of **重新取一遍**,而不是把已取到的那批直接
    # 截断:`load_klines` 已经按 `lookback + 1` 限过量了,截断会让这些标的少
    # 一根线,于是变成它们自己算不出因子——universe 依然是错的,只是错的
    # 对象换了人(实测:改成截断后,"只有 BTC 有分"变成"只有 BTC 没分")。
    for instrument_id, ref in universe.items():
        bars = klines_by_symbol.get(ref.symbol)
        if bars is None or bars[-1].open_time <= as_of:
            continue
        refetched = await market_repo.load_klines(
            instrument_id, config.interval, end=as_of, limit=lookback + 1
        )
        if refetched:
            klines_by_symbol[ref.symbol] = refetched
        else:
            # 整段历史都晚于 as_of(刚上市的合约)。和第一遍取不到数据时
            # 一样直接剔除,不要留一个空列表进面板——那会变成一列 object
            # dtype 的空序列,而不是预期中的整列 NaN。
            del klines_by_symbol[ref.symbol]
    # 资金费/持仓量不用重取:`build_panel` 会把它们 reindex 到 K 线的时间轴上,
    # 而那条轴现在最晚就到 as_of,晚于 as_of 的采样点会被对齐掉。
    if not klines_by_symbol:
        raise AutoTradingSkipped("没有足够的行情数据打分", data_as_of=as_of)

    panel = build_panel(klines_by_symbol, funding_by_symbol, oi_by_symbol)
    raw_scores = ml_factor.compute(panel)
    scores = {str(s): float(v) for s, v in raw_scores.items() if not math.isnan(v)}
    if not scores:
        raise AutoTradingSkipped("模型对当前标的池全部打不出分", data_as_of=as_of)

    min_score = None if config.min_score is None else float(config.min_score)
    targets = rank_targets(
        scores, top_n=config.top_n, allow_short=config.allow_short, min_score=min_score
    )
    if not targets and min_score is not None:
        # **空仓是这一轮的正确答案,不是失败。** 门槛开着、没有任何标的够格,
        # 说明模型认为此刻没有值得做的机会——这正是门槛要达成的效果。仍然
        # 要走完后面的调仓流程(把已有仓位平掉),不能在这里 raise 掉:
        # `AutoTradingSkipped` 的含义是"这一轮什么都不用做",而这里恰恰
        # 相反,该做的是清仓。
        logger.info(
            "账户 %d 本轮没有标的达到最低分门槛 %s,目标为空仓",
            account_id, min_score,
            extra={"account_id": account_id, "event": "min_score_gate_flat"},
        )
    elif not targets:
        raise AutoTradingSkipped("排名结果为空", data_as_of=as_of)

    trading_repo = TradingRepository(session)
    try:
        engine = await create_engine_for(account_id, InstrumentRepository(session), trading_repo, redis=redis)
    except ValueError as exc:
        # 账户在这一轮扫描期间被删了(`auto_trade_configs` 通过 `account_id`
        # 外键级联删除,理论上不该再出现在 `list_enabled()` 的结果里,但
        # 扫描到处理之间存在时间窗)——与 `_sweep_funding`/`_sweep_liquidations`
        # 同一个理由,这是预期内会发生的竞态,不是需要熔断的 bug。
        raise AutoTradingSkipped(f"账户不存在:{exc}") from exc

    # `PaperTradingEngine.account` 从 `create()` 起就在内存里备好了,
    # `LiveTradingEngine.account` 要显式现查一次才有数据——`refresh_
    # account()` 在前者上是 no-op,在后者上是这次 tick 唯一一次账户/持仓
    # 查询(见其文档字符串关于 `wallet_balance` 换算的说明)。
    await engine.refresh_account()

    if isinstance(engine, LiveTradingEngine) and engine.account.margin_mode is MarginMode.ISOLATED:
        # `LiveTradingEngine` 的持仓快照里逐仓保证金恒为占位的 0(ccxt
        # 统一层没有可靠字段,见 `PositionView.isolated_margin` 的文档
        # 字符串)——`used_margin()` 在逐仓模式下直接读这个字段会把已用
        # 保证金算成 0,让调仓器误以为账户有远超实际的可用保证金。这是
        # `app/api/auto_trade.py::upsert_auto_trade_config` 已经在配置
        # 保存时挡过一次的同一条规则,这里是运行时的第二道防线——账户的
        # 保证金模式理论上不会在配置保存之后又发生变化,但不能把正确性
        # 完全押注在这一个假设上。
        raise AutoTradingSkipped("实盘账户处于逐仓保证金模式,自动调仓暂不支持,已跳过")

    exchange_by_symbol = {ref.symbol: ref.exchange for ref in universe.values()}
    held_symbols = {s for s, p in engine.account.positions.items() if not p.is_flat}
    candidate_symbols = set(targets) | held_symbols

    specs: dict[str, InstrumentSpec] = {}
    marks: dict[str, Decimal] = {}
    for symbol in candidate_symbols:
        exchange = exchange_by_symbol.get(symbol)
        if exchange is None:
            instrument = engine.instrument_for(symbol)
            exchange = instrument.exchange if instrument is not None else None
        if exchange is None:
            continue  # 既不在这次解析出的标的池里,也不是已知的持仓合约——跳过
        try:
            specs[symbol] = await engine.resolve_spec(exchange, symbol)
        except UnknownSymbolError:
            continue
        mark = await engine.current_mark_price(symbol)
        if mark is not None:
            marks[symbol] = mark

    # **挂单模式下必须先撤掉上一轮自己挂的单。** 上一轮没成交的单还在盘口,
    # 不撤就会和这一轮的单同时在场,两边都成交就是双倍仓位。市价模式下没有
    # 残留(市价单立即成交),这一步是空转。
    #
    # 只撤 `source=AUTO_TRADE` 的单——用户自己在界面上挂的限价单必须原样
    # 留着,撤掉它是在毁掉用户的意图。
    maker_offset = config.maker_offset_bps
    if maker_offset is not None:
        await _cancel_own_resting_orders(engine, trading_repo, account_id)
        # 撤单会改变可用保证金(挂单占用的保证金被释放),所以要在重新读一次
        # 账户之后再规划——拿撤单前的账户去算,可用保证金会被低估。
        await engine.refresh_account()

    plan = plan_rebalance(
        targets,
        engine.account,
        specs,
        marks,
        leverage=config.leverage_cap,
        min_weight_change=config.min_weight_change,
        margin_buffer=config.margin_buffer,
        maker_offset_bps=maker_offset,
    )

    # **流动性闸在名义总额闸之前跑。** 顺序不是随意的:被流动性拦下的单
    # 不会下出去,把它算进"本次调仓的名义总额"再拿去比总额上限,会因为一笔
    # 根本不会发生的下单而把整轮拒掉。
    liquidity_breaches: list[LiquidityBreach] = []
    if config.max_bar_participation is not None:
        plan.orders, liquidity_breaches = screen_liquidity(
            plan.orders,
            positions={
                symbol: position.qty for symbol, position in engine.account.positions.items()
            },
            marks=marks,
            klines_by_symbol=klines_by_symbol,
            max_participation=config.max_bar_participation,
        )
        for breach in liquidity_breaches:
            # 留痕走既有的 `skipped` 通道——策略以为自己调到了目标权重、实际
            # 没调成,是回测与实盘分叉的典型来源,静默跳过会让它完全不可见。
            plan.skipped.append(
                SkippedAdjustment(
                    symbol=breach.symbol,
                    reason=breach.reason,
                    target_weight=plan.target_weights.get(breach.symbol, Decimal(0)),
                    achieved_weight=plan.achieved_weights.get(breach.symbol, Decimal(0)),
                )
            )

    if config.max_notional_per_tick is not None:
        # 实盘专属安全阀(实盘 Phase 4)——`order.qty` 是无符号下单量
        # (`app/engine/orders.py::Order` 的既有约定),乘标记价直接得到
        # 名义价值,不需要再处理符号。**整单拒绝,不做部分执行**:调仓器
        # 已经按"先减后加、保证金不够就按比例缩减加仓"算出了它认为可行
        # 的一份计划,如果这份计划本身的名义价值就超过账户配置的上限,
        # 说明目标仓位本身就超出了这个账户愿意承担的风险,再从中截取一半
        # 执行没有意义,而且会让实际持仓落在一个模型从未评估过的中间态。
        # 这里加总的是**本轮下单的成交额**(平仓单 + 建仓单都算),不是调仓
        # 之后的目标持仓名义价值——两者差得很远:一轮完整换仓要先平掉旧仓再
        # 建新仓,下单成交额约等于目标仓位的两倍。提示语必须说清楚是哪一个,
        # 否则用户会照"目标仓位"的量级去配这道阀,而它在第一次换仓时就会
        # 触发(实测:权益 10 万、目标仓位 9 万,一轮换仓的成交额是 18 万)。
        total_notional = sum(
            (order.qty * marks.get(order.symbol, Decimal(0)) for order in plan.orders), Decimal(0)
        )
        if total_notional > config.max_notional_per_tick:
            raise AutoTradingSkipped(
                f"本次调仓下单成交额 {total_notional}(平仓+建仓合计,{len(plan.orders)} 笔)"
                f"超过账户上限 max_notional_per_tick={config.max_notional_per_tick},整单拒绝"
            )

    order_count = 0
    # **减仓没落地,就不能继续加仓。** 计划是"先减后加"排好的,而加仓单所用的
    # 保证金是按"减仓单都成交了"算出来的。某笔减仓被拒(精度、最小名义价值、
    # 限频)或提交结果未知时,后面的加仓照发,要么因保证金不足被拒,要么在全仓
    # 下照样成交——总敞口超出计划;提交结果未知的减仓可能其实已经成交,结果
    # 更无法预料。`place_order` 对这两种情况都只返回 `accepted=False`、不抛异常,
    # 所以必须在这里显式检查。
    held_qty = {symbol: position.qty for symbol, position in engine.account.positions.items()}
    reduction_failed = False
    for order in plan.orders:
        exchange = exchange_by_symbol.get(order.symbol)
        if exchange is None:
            instrument = engine.instrument_for(order.symbol)
            exchange = instrument.exchange if instrument is not None else None
        if exchange is None:
            continue
        current_qty = held_qty.get(order.symbol, Decimal(0))
        signed_qty = order.qty if order.side is OrderSide.BUY else -order.qty
        is_reducing = current_qty != 0 and (signed_qty > 0) != (current_qty > 0)
        target_weight = plan.target_weights.get(order.symbol, Decimal(0))
        achieved_weight = plan.achieved_weights.get(order.symbol, Decimal(0))
        if reduction_failed and not is_reducing:
            plan.skipped.append(
                SkippedAdjustment(
                    symbol=order.symbol,
                    reason="本轮有减仓单没有被接受,为避免敞口超出计划,跳过加仓",
                    target_weight=target_weight,
                    achieved_weight=achieved_weight,
                )
            )
            continue
        try:
            result = await engine.place_order(
                exchange=exchange,
                symbol=order.symbol,
                side=order.side,
                order_type=order.order_type,
                qty=order.qty,
                price=order.price,
                time_in_force=order.time_in_force,
                source=OrderSource.AUTO_TRADE,
                ts=ts,
            )
        except Exception as exc:
            # 已经提交出去的那几笔撤不回来了——把笔数带上去,别让审计行
            # 写成"一单没下"(见 `AutoTradingPartiallyExecuted` 的文档字符串)。
            raise AutoTradingPartiallyExecuted(exc, order_count) from exc
        if result.accepted:
            order_count += 1
        else:
            # 被拒/结果未知同样要留痕:否则审计行只有一个偏小的 order_count,
            # 看不出是哪一笔、为什么没下出去。
            message = result.rejection.message if result.rejection is not None else "未知原因"
            plan.skipped.append(
                SkippedAdjustment(
                    symbol=order.symbol,
                    reason=f"下单未被接受:{message}",
                    target_weight=target_weight,
                    achieved_weight=achieved_weight,
                )
            )
            if is_reducing:
                reduction_failed = True

    return AutoTradingTickResult(
        target_weights=plan.target_weights,
        achieved_weights=plan.achieved_weights,
        skipped=_skipped_to_json(plan),
        scaled_down=plan.scaled_down,
        order_count=order_count,
        scores=scores,
        model_id=config.model_id,
        data_as_of=as_of,
    )


async def _cancel_own_resting_orders(
    engine: Any, trading_repo: TradingRepository, account_id: int
) -> int:
    """撤掉这个账户上一轮自动调仓留下的挂单,返回撤掉几笔。

    **单笔撤单失败不中断整轮。** 一笔撤不掉(交易所侧已经成交、或者网络
    抖了一下)不该让整个 tick 失败——那会连带触发熔断,而实际上其余的单
    都撤干净了。撤不掉的那笔会在下一轮对账里被重新核对。

    但**撤不掉就必须留痕**:它意味着盘口上还挂着一笔这一轮没算进去的单,
    而那正是"双倍仓位"的来源。
    """
    resting = await trading_repo.list_open_orders_from_source(account_id, OrderSource.AUTO_TRADE)
    canceled = 0
    for row in resting:
        try:
            if await engine.cancel_order_by_id(row.id):
                canceled += 1
        except Exception:
            logger.exception(
                "账户 %d 撤销上一轮调仓挂单 %d 失败,盘口上可能仍挂着它",
                account_id, row.id,
                extra={
                    "account_id": account_id, "order_id": row.id,
                    "event": "stale_maker_order_cancel_failed",
                },
            )
    if canceled:
        logger.info(
            "账户 %d 撤掉上一轮调仓留下的 %d 笔挂单", account_id, canceled,
            extra={"account_id": account_id, "event": "stale_maker_orders_canceled"},
        )
    return canceled


def is_due(config: AutoTradeConfigSnapshot, ts: datetime) -> bool:
    """还没到这个账户配置的最小调仓间隔——直接跳过,连审计行都不占
    (这种"还没到点"的跳过极其频繁,cron 每几分钟跑一次、间隔通常是几十
    分钟起,不值得为每一次都写一行审计流水)。真正值得记录的"跳过"是
    标的池为空/模型不可用这类罕见、值得被看见的情况,由 `AutoTradingSkipped`
    单独处理。
    """
    if config.last_run_at is None:
        return True
    return ts - config.last_run_at >= timedelta(minutes=config.min_rebalance_interval_minutes)
