"""arq worker:异步执行回测任务(Task 21)。

启动:
    uv run arq app.worker.WorkerSettings

**这个文件不在 `KERNEL_PACKAGES` 里,允许做 IO、读时钟。** 真正的回测计算
全部委派给 `app.backtest.engine.BacktestEngine`(纯函数内核,AD-1);这里
只做编排——取数据、组装、跑、落库——回测与模拟盘因此能共用同一套执行逻辑,
不会各自漂移。
"""

import asyncio
import contextlib
import logging
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from traceback import format_exception
from typing import Any, ClassVar, cast

import joblib
import numpy as np
import pandas as pd
from arq import cron
from arq.connections import RedisSettings
from arq.cron import CronJob
from redis.asyncio import Redis
from sklearn.base import RegressorMixin
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.inspection import permutation_importance
from sklearn.linear_model import Ridge
from sklearn.metrics import mean_absolute_error, r2_score, root_mean_squared_error
from sqlalchemy.ext.asyncio import AsyncSession

from app.backtest.context import SymbolPanel
from app.backtest.engine import BacktestConfig, BacktestEngine
from app.backtest.events import Listing, build_timeline
from app.backtest.metrics import compute_report
from app.backtest.serialize import (
    serialize_equity_curve,
    serialize_fills,
    serialize_rebalances,
    serialize_report,
)
from app.config import get_settings
from app.db import get_sessionmaker
from app.domain.enums import AccountMode, MarginMode, OrderStatus, PositionSide
from app.domain.instruments import Instrument
from app.domain.market_data import FundingRate, Kline
from app.engine.account import Account
from app.engine.matching import SlippageModel
from app.engine.spec import InstrumentSpec
from app.exchanges.base import ExchangeAdapter, LiveExchangeAdapter
from app.exchanges.retention import INTERVAL_SECONDS
from app.factors.evaluation import ICSummary, compute_ic_series, summarize_ic
from app.models.account import Account as AccountRow
from app.models.account import ExchangeCredential as ExchangeCredentialRow
from app.models.ml import MLAlgorithm, MLModelRun
from app.models.strategy import BacktestRun
from app.observability import metrics
from app.observability.notify import NotifyLevel, notify
from app.redis_client import get_redis
from app.repositories.auto_trade import AutoTradeRepository
from app.repositories.backtest import BacktestRunRepository
from app.repositories.instrument import InstrumentRepository
from app.repositories.market_data import MarketDataRepository
from app.repositories.ml_model import MLModelRunRepository
from app.repositories.reconciliation import ReconciliationRepository
from app.repositories.strategy import StrategyRepository
from app.repositories.trading import TradingRepository
from app.repositories.universe import UniverseRepository
from app.services.auto_trading import (
    AutoTradeConfigSnapshot,
    AutoTradingPartiallyExecuted,
    AutoTradingSkipped,
    is_due,
    run_auto_trading_tick,
    snapshot_config,
)
from app.services.coverage import (
    FundingCoverage,
    SymbolCoverage,
    coverage_notes,
    funding_coverage_notes,
)
from app.services.drawdown_guard import EquityPoint, GuardBreach, evaluate
from app.services.live_adapter_factory import build_authenticated_adapter
from app.services.live_health import ws_subscription_is_alive
from app.services.ml_training import (
    TrainingDataError,
    TrainingMatrix,
    assemble_panel,
    slice_matrix,
)
from app.services.paper_driver import last_settlement_slot
from app.services.paper_engine import PaperTradingEngine
from app.services.reconciliation_ledger import (
    BreakAction,
    ExistingBreak,
    decide,
    should_notify,
)
from app.services.tick_lock import acquire_tick_lock, release_tick_lock
from app.services.trading_engine_factory import create_engine_for
from app.services.walk_forward import WalkForwardError, build_folds, embargo_is_sufficient
from app.strategies.registry import build_strategy

logger = logging.getLogger(__name__)


class BacktestDataError(RuntimeError):
    """准备阶段发现的、用户可读的错误(标的池为空、无 K 线数据等)。

    与写代码写错了不是一回事——这类错误应当被完整地记进
    `backtest_runs.error`,但不需要区别对待,统一走下面的失败处理路径。
    """


async def run_backtest(ctx: dict[str, Any], run_id: int, user_id: int) -> None:
    """arq 任务入口。

    异常在这里被捕获、完整堆栈写进 `backtest_runs.error` 后**重新抛出**——
    写库让 API 能查到失败原因,重新抛出让 arq 自己的失败计数/日志也如实
    反映这次执行确实失败了。两者都做,任何一层单独看都是完整的真相。
    """
    session_factory = get_sessionmaker()
    async with session_factory() as session:
        repo = BacktestRunRepository(session, user_id)
        run = await repo.get_by_id(run_id)
        if run is None:
            return  # 找不到就没有状态可写,只能放弃——不存在的任务不算失败
        await repo.mark_running(run_id)
        await session.commit()

        try:
            payload = await _execute(session, run)
        except Exception as exc:
            await session.rollback()
            error_text = "".join(format_exception(type(exc), exc, exc.__traceback__))
            await repo.mark_failed(run_id, error=error_text, finished_at=datetime.now(UTC))
            await session.commit()
            raise

        await repo.save_result(run_id, **payload)
        await repo.mark_completed(run_id, finished_at=datetime.now(UTC))
        await session.commit()


async def _execute(session: AsyncSession, run: BacktestRun) -> dict[str, Any]:
    """准备数据、跑引擎、把结果序列化成可落库的字典。**不做任何提交**——
    提交时机由调用方(`run_backtest`)决定,这里失败时才好干净地回滚。
    """
    strategy_row = await StrategyRepository(session, run.user_id).get_by_id(run.strategy_id)
    if strategy_row is None:
        raise BacktestDataError(f"策略 id={run.strategy_id} 不存在")

    instrument_ids = await UniverseRepository(session, run.user_id).get_symbols_at(
        run.universe_id, run.start
    )
    if not instrument_ids:
        raise BacktestDataError("标的池在回测起始时刻为空,无法运行")

    interval = str(run.params.get("interval", "1h"))
    interval_seconds = INTERVAL_SECONDS.get(interval)
    if interval_seconds is None:
        raise BacktestDataError(
            f"未知的 K 线周期 {interval!r},可选:{', '.join(sorted(INTERVAL_SECONDS))}"
        )
    interval_delta = timedelta(seconds=interval_seconds)

    fee_config = run.fee_config
    if "maker_fee" not in fee_config or "taker_fee" not in fee_config:
        raise BacktestDataError("fee_config 必须显式给出 maker_fee 与 taker_fee")
    maker_fee = Decimal(str(fee_config["maker_fee"]))
    taker_fee = Decimal(str(fee_config["taker_fee"]))
    liquidation_fee_rate = Decimal(str(fee_config.get("liquidation_fee_rate", "0")))

    instrument_repo = InstrumentRepository(session)
    market_repo = MarketDataRepository(session)

    bars: dict[str, list[Kline]] = {}
    coverages: list[SymbolCoverage] = []
    funding_coverages: list[FundingCoverage] = []
    listings: dict[str, Listing] = {}
    funding: dict[str, list[FundingRate]] = {}
    specs: dict[str, InstrumentSpec] = {}

    for instrument_id in instrument_ids:
        instrument = await instrument_repo.get_by_id(instrument_id)
        if instrument is None:
            raise BacktestDataError(f"合约 id={instrument_id} 不存在(可能已被删除)")

        klines = await market_repo.load_klines(
            instrument.id, interval, start=run.start, end=run.end
        )
        if not klines:
            # 这段区间没有数据的标的直接跳过——一个标的没数据不该让整个
            # 回测报错,标的池里通常还有别的能跑。全部标的都没数据的情况
            # 在下面统一兜底。
            continue

        symbol = instrument.symbol
        bars[symbol] = klines
        coverages.append(
            SymbolCoverage(
                symbol=symbol,
                requested_start=run.start,
                first_bar=klines[0].open_time,
                listed_at=instrument.listed_at,
            )
        )
        listings[symbol] = Listing(
            symbol=symbol, listed_at=instrument.listed_at, delisted_at=instrument.delisted_at
        )
        # **右端交给查询,不要在 Python 里补一刀。** 这两种写法当前等价
        # (`end=` 就是 `funding_time <= end`),但把边界写进查询是**结构性**
        # 的:过滤那一行一旦被谁挪走或改写,回测就会看见 `run.end` 之后的
        # 资金费结算 —— 而因子值/权益曲线看着完全正常,查不出来。这正是
        # `load_funding_rates` 文档里说的"比策略逻辑里的未来函数更隐蔽"。
        funding[symbol] = await market_repo.load_funding_rates(
            instrument.id, start=run.start, end=run.end
        )
        funding_coverages.append(
            FundingCoverage(
                symbol=symbol,
                first_bar=klines[0].open_time,
                last_bar=klines[-1].open_time,
                settlements=len(funding[symbol]),
                interval_hours=instrument.funding_interval_hours,
                first_settlement=funding[symbol][0].funding_time if funding[symbol] else None,
                last_settlement=funding[symbol][-1].funding_time if funding[symbol] else None,
            )
        )
        specs[symbol] = InstrumentSpec.from_instrument(
            instrument, tuple(instrument.margin_tiers), maker_fee, taker_fee, liquidation_fee_rate
        )

    if not bars:
        raise BacktestDataError("标的池里没有任何合约在请求的时间区间内有 K 线数据")

    timeline = list(build_timeline(bars, listings, interval_delta, funding=funding))
    panels = {symbol: SymbolPanel.from_klines(klines) for symbol, klines in bars.items()}

    strategy_params = dict(run.params.get("strategy_params", {}))
    strategy = build_strategy(strategy_row.code_ref, strategy_params)

    slippage_bps = Decimal(str(run.slippage_config.get("bps", "0")))
    impact_bps = Decimal(str(run.slippage_config.get("impact_bps_at_full_bar", "0")))
    trade_through = bool(run.slippage_config.get("fill_requires_trade_through", False))
    default_leverage = int(run.params.get("leverage", 1))

    engine = BacktestEngine(
        specs,
        Account(wallet_balance=run.initial_capital, margin_mode=MarginMode.CROSS),
        strategy,
        BacktestConfig(
            slippage=SlippageModel(
                bps=slippage_bps, impact_bps_at_full_bar=impact_bps
            ),
            default_leverage=default_leverage,
            limit_resting_bars=int(run.slippage_config.get("limit_resting_bars", 0)),
            fill_requires_trade_through=trade_through,
        ),
        panels=panels,
    )
    result = engine.run(timeline)

    # **数据覆盖率放在降级清单的最前面。** 其余几条说的是"成交假设有多乐观",
    # 这一条说的是"你以为测了的那段时间根本没测"——后者是更根本的一种失真,
    # 读的人应该先看到它。
    result.degradations[:0] = coverage_notes(
        coverages, run.start, run.end
    ) + funding_coverage_notes(funding_coverages)

    # **零滑点是一个假设,不是一个中性的默认值。** 滑点是回测里唯一一个
    # 可以填 0 而不会被任何东西质疑的执行成本(手续费缺失会被硬拒),
    # 而 0 意味着"每一笔都按理想价成交"——高换手策略的回测收益会因此系统性
    # 偏高。把它记进降级清单,让结果自己带着这个前提,而不是让读结果的人
    # 去回忆当初表单里填了什么。
    if slippage_bps == 0 and impact_bps == 0:
        result.degradations.append(
            "滑点设为 0 —— 本次回测假设每笔成交都按理想价格达成。"
            "换手越高的策略,这个假设让收益偏高得越多。"
        )
    if not trade_through and int(run.slippage_config.get("limit_resting_bars", 0)) > 0:
        # **只在真的挂了单的回测上报。** 不挂单(默认 0)的回测里根本没有
        # "挂单成交"这回事,报一条与它无关的注脚只会稀释降级清单的价值。
        result.degradations.append(
            "挂单按「触及即成交」判定 —— 相当于假设你排在该价位队列的最前面"
            "且没有竞争者。现实里通常要价格穿过你的挂单价才轮得到,而穿过意味着"
            "行情正往对你不利的方向走。挂单越多的策略,这个假设让收益偏高得越多。"
        )

    if impact_bps == 0 and slippage_bps != 0:
        # **固定 bps 不等于把执行成本考虑进去了。** 它对 BTC 和对一个日成交额
        # 只有几千美元的小票收同样的滑点,而后者才是真正会把回测收益吃光的
        # 地方。填了固定滑点的人多半以为自己已经保守了,这条注脚就是说明
        # 保守的只有一半。
        result.degradations.append(
            "冲击成本未启用 —— 滑点与下单量无关。标的池里流动性差的标的,"
            "实际成交价会比这里假设的差得多。"
        )

    report = compute_report(result)

    return {
        "metrics_json": serialize_report(report),
        "equity_curve": serialize_equity_curve(result.equity_curve),
        "fills_json": serialize_fills([*result.fills, *result.delisted_closures]),
        "rebalances_json": serialize_rebalances(strategy.plans),
        "degradation_notes": {"items": list(result.degradations)},
    }


def _make_adapter(exchange: str) -> ExchangeAdapter:
    """与 `app/cli.py::_make_adapter` 同样的两行映射表,这里不去复用那份

    (它是 `cli.py` 的私有函数,而且绑着 `typer.BadParameter`——引入一个
    跨模块共享的小函数,不值得为两行代码新增一层抽象;三行重复好过一次
    过早的封装)。未知交易所直接抛,不静默跳过——資金费结算算错一次
    比"这个账户这次没结算"更糟。
    """
    from app.exchanges.binance import BinanceAdapter
    from app.exchanges.gateio import GateioAdapter

    adapters: dict[str, type[ExchangeAdapter]] = {"gateio": GateioAdapter, "binance": BinanceAdapter}
    if exchange not in adapters:
        raise ValueError(f"未知交易所 {exchange!r},可选: {', '.join(adapters)}")
    return adapters[exchange]()


async def settle_paper_funding(ctx: dict[str, Any]) -> dict[str, int]:
    """arq 定时任务入口。真实建库连接、真实交易所适配器——不可在 pytest

    进程里直接跑(会写脏开发库、会打真实网络请求),所以只做"开资源、
    调 `_sweep_funding`、关资源"这一层薄包装,和 `run_backtest`/`_execute`
    的分层方式一致:可测的核心逻辑接受注入的 `session`/`make_adapter`,
    留给单测;这层入口留给真实环境跑。
    """
    async with get_sessionmaker()() as session:
        try:
            return await _sweep_funding(session, make_adapter=_make_adapter, redis=get_redis())
        finally:
            await session.close()


async def _sweep_funding(
    session: AsyncSession,
    *,
    make_adapter: Callable[[str], ExchangeAdapter],
    redis: Redis | None,
    now: datetime | None = None,
) -> dict[str, int]:
    """定时扫描全部持有非空仓位的模拟盘账户,到点就结算资金费(Task 23)。

    **这不是重复实现 `app/services/paper_driver.py::PaperTradingDriver`,
    是给它补一条从未被接上的电线。** 那个驱动实现完整、测试也过,但全项目
    找不到任何地方真正 `PaperTradingDriver(...).run(...)` 过它——`app/main.py`
    不会在 FastAPI 生命周期里起它,`WorkerSettings.functions` 也只有
    `run_backtest`。结果是:只要没人手工跑一个脚本去实例化它,模拟盘持仓
    的资金费**永远不会结算**,`funding_payments` 表永远是空的——这原本是
    Task 23/Checkpoint 5 该覆盖但没能覆盖到的一个真实生产缺口(见
    `tasks/todo.md` 的实测发现),不是这次顺手加的新功能。

    没有直接复用 `PaperTradingDriver.run()` 的长驻事件循环 + 内存态
    `_last_settled`,是因为它的生命周期模型(一个引擎实例长期持有、靠
    Redis pub/sub 增量喂标记价)和 arq 定时任务(每次调用都是全新进程状态、
    需要一次性扫完所有账户)对不上——勉强套用会把"哪个账户该结算"这件事
    做成有状态、跨调用共享一个内存 dict,一旦 worker 重启就丢。这里改用
    `app/api/paper.py` 已经验证过的"每次都无状态重建 `PaperTradingEngine`"
    模式,幂等性也不再依赖内存 dict,而是直接查 `FundingPaymentRow` 的
    复合主键是否已存在(`funding_payment_exists`)——这样天然能扛住 worker
    重启、扛住同一槽位被扫到两次。判断"当前槽位"用的仍是 `paper_driver.py`
    的 `last_settlement_slot`,两处对"槽位"的定义不允许分叉。

    `make_adapter` 可注入(测试传一个不打真实网络的假适配器),`now` 可
    固定(测试断言"这个槽位该不该结算"时不必依赖真实时钟)。`redis` 同样
    不读全局单例 `get_redis()`——那是个 `@lru_cache` 缓存的客户端,绑定在
    第一次调用时所在的事件循环上;pytest-asyncio 每个测试函数起一个新
    事件循环,复用缓存的客户端会在第二个测试函数里炸出 `Event loop is
    closed`(写这份测试时原地踩中过一次)。调用方(`settle_paper_funding`)
    自己决定传真实单例还是测试用的 fixture 连接。
    """
    resolved_now = now if now is not None else datetime.now(UTC)
    trading_repo = TradingRepository(session)
    instrument_repo = InstrumentRepository(session)
    adapters: dict[str, ExchangeAdapter] = {}
    settled = 0
    skipped_accounts = 0
    try:
        account_ids = await trading_repo.list_accounts_with_open_positions()

        for account_id in account_ids:
            try:
                engine = await PaperTradingEngine.create(
                    account_id, instrument_repo, trading_repo, redis=redis
                )
            except ValueError:
                skipped_accounts += 1  # 账户在扫描过程中被删了,跳过
                continue

            for symbol in list(engine.account.positions):
                instrument = engine.instrument_for(symbol)
                if instrument is None:
                    continue
                slot = last_settlement_slot(instrument.funding_interval_hours, resolved_now)
                if await trading_repo.funding_payment_exists(account_id, instrument.id, slot):
                    continue

                mark = await engine.current_mark_price(symbol)
                if mark is None:
                    continue  # 还没有这个合约的行情,没法结算

                if instrument.exchange not in adapters:
                    adapters[instrument.exchange] = make_adapter(instrument.exchange)
                adapter = adapters[instrument.exchange]

                try:
                    rates = await adapter.fetch_funding_history(symbol, limit=1)
                except Exception:
                    logger.exception("拉取 %s/%s 的资金费率失败,这一槽位跳过", instrument.exchange, symbol)
                    continue
                if not rates:
                    continue

                await engine.on_funding(symbol, rates[-1].rate, mark, slot)
                # 与 `PaperTradingDriver._check_funding_settlements` 同样的顺序:
                # 资金费结算完必须补一次标记价驱动的强平判定,不能默认结算完就没事。
                await engine.on_mark_price(symbol, mark, slot)
                settled += 1
    finally:
        for adapter in adapters.values():
            await adapter.close()

    logger.info("资金费结算扫描完成: settled=%d skipped_accounts=%d", settled, skipped_accounts)
    return {"settled": settled}


async def sweep_liquidations(ctx: dict[str, Any]) -> dict[str, int]:
    """arq 定时任务入口。薄包装,理由与 `settle_paper_funding` 相同——真实

    建库连接不可在 pytest 进程里直接跑,核心逻辑接受注入的 `session`,
    留给单测。
    """
    async with get_sessionmaker()() as session:
        try:
            return await _sweep_liquidations(session, redis=get_redis())
        finally:
            await session.close()


async def _sweep_liquidations(
    session: AsyncSession,
    *,
    redis: Redis | None,
    now: datetime | None = None,
) -> dict[str, int]:
    """定时扫描全部持有非空仓位的模拟盘账户,按当前标记价补一次强平判定。

    **这是 `settle_paper_funding` 那个生产缺口(见 `tasks/todo.md`)的另一
    半,之前遗漏了。** `PaperTradingDriver`(`app/services/paper_driver.py`)
    是全项目里唯一会在标记价**实时更新**时调用强平判定的地方,但它从来
    没有在真实运行的服务里被实例化过——`settle_paper_funding` 补上的只是
    资金费结算,强平判定此前只会在"账户持仓的资金费结算槽位到点"这个
    时刻附带触发一次(`_sweep_funding` 结算完资金费后会调一次
    `on_mark_price`,这是它唯一被触发的路径)。资金费结算周期最短也是 1
    小时——意味着一个合约在两次结算之间无论亏损多深,强平判定在生产环境
    里实际上最长可以晚**一小时**才跑一次,这与"模拟盘要如实模拟真实交易所
    风险"的目标直接矛盾。这个函数不解决"实时"(仍然是轮询,不是标记价
    一变就查),但把检测粒度从"资金费结算周期"收紧到"这个 cron 的调度间隔"
    (`WorkerSettings.cron_jobs` 里配的是每分钟),作为在真正接上
    `PaperTradingDriver` 之前的过渡方案。

    **为什么不是对每个持仓合约挨个调 `engine.on_mark_price()`。**
    `on_mark_price` 每次调用都会立刻用**当前已知的全部**标记价跑一次全仓
    强平判定(`liquidate()`),而这里的引擎是每次扫描都无状态重建的
    (`_marks` 起始为空)——如果按合约顺序逐个调用,除最后一个合约之外的
    每一次判定都是拿着不完整的标记价集合在跑,可能得出错误结论(见
    `app/services/paper_engine.py::refresh_marks` 的文档字符串,那里有
    完整解释)。所以这里改用 `refresh_marks()`:先把这一轮扫描到的全部
    标记价一次性灌进引擎,再统一跑一次判定。

    与 `_sweep_funding` 共享同一套设计:无状态重建引擎、`redis` 显式注入
    （不读 `get_redis()` 全局单例,原因见 `_sweep_funding` 的文档字符串——
    pytest-asyncio 每个测试函数一个新事件循环,复用缓存的客户端会炸）。
    这里不需要交易所适配器(强平判定只需要已经在 Redis 里的标记价,不用
    再去问交易所要资金费率),所以比 `_sweep_funding` 简单一层。
    """
    resolved_now = now if now is not None else datetime.now(UTC)
    trading_repo = TradingRepository(session)
    instrument_repo = InstrumentRepository(session)
    checked_accounts = 0
    liquidated_positions = 0
    skipped_accounts = 0

    account_ids = await trading_repo.list_accounts_with_open_positions()
    for account_id in account_ids:
        try:
            engine = await PaperTradingEngine.create(
                account_id, instrument_repo, trading_repo, redis=redis
            )
        except ValueError:
            continue  # 账户在扫描过程中被删了,跳过

        held = {symbol for symbol, p in engine.account.positions.items() if not p.is_flat}
        marks: dict[str, Decimal] = {}
        for symbol in held:
            price = await engine.current_mark_price(symbol)
            if price is not None:
                marks[symbol] = price

        # **缺任何一个持仓合约的标记价,这一轮就整个跳过这个账户。**
        # 原先的守卫是"一个都拿不到才跳过",于是持 3 个仓只拿到 1 个价时,
        # 会拿着**不完整**的标记价集合去跑全仓强平判定——而
        # `PaperTradingEngine.refresh_marks` 的文档字符串正好写明了后果:
        # `_marks` 缺哪个合约,`account.py` 的风险计算就会**静默跳过**那个
        # 仓位对 equity/维持保证金的贡献。少算了抵押物或少算了风险,判定
        # 结果都可能反过来。
        #
        # **方向选"跳过"而不是"按现有的判"**:强平不可逆,而这个 cron 每分钟
        # 跑一次——该被强平的仓位晚一轮,代价是有限的;按错误的 equity 误杀
        # 一个其实健康的账户,代价是不可逆的。
        #
        # 但**停下来必须出声**:`skipped_accounts` 持续不为 0 意味着行情
        # 有缺口(采集器某条流死了、某个合约没在采集范围内),那是要人去看的,
        # 不是可以一直安静跳过的常态。
        missing = held - set(marks)
        if missing:
            logger.warning(
                "账户 %d 缺 %d/%d 个持仓合约的标记价(%s),本轮跳过强平判定",
                account_id, len(missing), len(held), ", ".join(sorted(missing)),
                extra={"account_id": account_id, "event": "liquidation_sweep_incomplete_marks"},
            )
            skipped_accounts += 1
            continue

        before = {s for s, p in engine.account.positions.items() if not p.is_flat}
        await engine.refresh_marks(marks, resolved_now)
        after = {s for s, p in engine.account.positions.items() if not p.is_flat}
        liquidated_positions += len(before - after)
        checked_accounts += 1

    logger.info(
        "强平扫描完成: checked_accounts=%d liquidated_positions=%d skipped_accounts=%d",
        checked_accounts, liquidated_positions, skipped_accounts,
    )
    return {
        "checked_accounts": checked_accounts,
        "liquidated_positions": liquidated_positions,
        "skipped_accounts": skipped_accounts,
    }


async def sweep_live_reconciliation(ctx: dict[str, Any]) -> dict[str, int]:
    """arq 定时任务入口。薄包装,理由与 `settle_paper_funding` 相同——真实
    建库连接不可在 pytest 进程里直接跑,核心逻辑接受注入的 `session`,
    留给单测。
    """
    async with get_sessionmaker()() as session:
        try:
            return await _sweep_live_reconciliation(session)
        finally:
            await session.close()


def _default_make_live_adapter(
    account: AccountRow, credentials: ExchangeCredentialRow
) -> LiveExchangeAdapter:
    return build_authenticated_adapter(account, credentials)


_reconciliation_failure_signatures: dict[int, str] = {}
"""每个实盘账户上一次对账失败的"长相"(异常类型 + 消息)。

**只用来决定"这次要不要再打一份完整堆栈",不参与任何业务判断。**
进程重启即清空——那时重新打印一次是对的,新进程的日志里应该能看到当前
正在发生什么,而不是靠读者去翻上一个进程的日志。
"""


def _note_reconciliation_failure(account_id: int, exc: BaseException) -> bool:
    """记下这次失败,返回它是不是"新情况"(值得打完整堆栈)。

    新情况 = 这个账户第一次失败,或者失败的**方式变了**(异常类型或消息不同)。
    方式变了必须重新打印:"凭据解不开"变成"连接超时"是两回事,压掉后者会让
    一个真正的新故障藏在旧故障的影子里。
    """
    signature = f"{type(exc).__name__}: {exc}"
    if _reconciliation_failure_signatures.get(account_id) == signature:
        return False
    _reconciliation_failure_signatures[account_id] = signature
    return True


async def _sweep_live_reconciliation(
    session: AsyncSession,
    *,
    make_adapter: Callable[
        [AccountRow, ExchangeCredentialRow], LiveExchangeAdapter
    ] = _default_make_live_adapter,
    now: datetime | None = None,
) -> dict[str, int]:
    """实盘账户的对账兜底(实盘 Phase 3)——`app/live_fill_listener.py` 的
    WebSocket 监听服务是主路径,这个 cron 是它断线期间的安全网:定期用
    REST 补一遍"本地还没有定论的订单现在到底是什么状态"与"本地可能漏掉
    的成交"。

    **不需要判断"WebSocket 是否正常"才决定要不要跑。** 两条路径共用
    `TradingRepository.set_order_exchange_ack`/`record_live_fill`,后者靠
    `exchange_fill_id` 唯一约束天然去重——同一笔成交被两条路径都观测到,
    只是多做一次无副作用的幂等写入,不是需要协调的竞争关系,这个 cron
    可以无条件地每轮都跑。

    单个账户失败(凭据失效、网络错误)只记日志并回滚这个账户在本轮的
    改动,不能因为一个账户出问题就让同一轮扫描里其它账户的对账全部
    中断——与 `_sweep_funding`/`_sweep_liquidations` 一致的隔离原则。

    **成功的每一轮都顺带盖一次"这把凭据健康"的时间戳(实盘 Phase 4)**——
    `TradingRepository.mark_credentials_verified`,`_run_auto_trading` 用它
    做实盘账户的 tick 前置检查。这不是这个 cron 的额外职责,而是它本来
    就在做的事情("成功查了一遍这个账户在交易所那边的真实状态")一个诚实
    的副产物:如果凭据失效/网络不通,上面 `adapter.fetch_instruments()`
    就会抛出、走进 `except` 分支,根本不会走到这一步。
    """
    resolved_now = now if now is not None else datetime.now(UTC)
    trading_repo = TradingRepository(session)
    instrument_repo = InstrumentRepository(session)
    accounts = await trading_repo.list_live_accounts_with_credentials()
    # 逐个账户脱离 session:某个账户失败后下面会 `session.rollback()`,
    # SQLAlchemy 的 rollback 会让仍挂在 session identity map 里的对象整体
    # 过期(expired)——`accounts` 列表里排在后面、还没处理到的 `AccountRow`
    # 也在其中。过期对象的属性访问会在下一次触碰时尝试同步惰性刷新,在
    # async 驱动下直接炸 `MissingGreenlet`(而不是干净地重新查一次)。
    # `expire_on_commit=False`(见 `db_session` fixture)只管 commit,不管
    # rollback,这里必须显式 `expunge` 让它们变成脱离 session 的普通对象,
    # 已经加载过的列值(`id`/`exchange`/...)不受后续 rollback 影响。
    for account in accounts:
        session.expunge(account)

    orders_refreshed = 0
    fills_recorded = 0
    accounts_failed = 0
    suppressed = 0

    for account in accounts:
        credentials = await trading_repo.get_credentials(account.id)
        if credentials is None:
            continue  # 防御性:上面的查询已经内连接过 exchange_credentials,理论上不会发生
        # **构造适配器也必须在 try 里面。** 它要解密凭据,而解密会失败——
        # 密钥是占位符、密文是用另一把密钥加密的、凭据行损坏,都会抛。放在
        # try 外面时这个异常直接冲出整个循环,**排在这个账户后面的实盘账户
        # 这一轮全都不会被对账**,而单个账户失败本来是设计好要"跳过、下一轮
        # 再试"的。实测:一个占位密钥就让 `sweep_live_reconciliation` 每 30 秒
        # 抛一次未捕获异常,对账对所有账户整体停摆。
        adapter = None
        try:
            adapter = make_adapter(account, credentials)
            await adapter.fetch_instruments()
            refreshed, recorded = await _reconcile_account(
                trading_repo, instrument_repo, account.id, adapter, resolved_now
            )
            orders_refreshed += refreshed
            fills_recorded += recorded
            await trading_repo.mark_credentials_verified(account.id, ts=resolved_now)
            await session.commit()
            metrics.live_reconciliation_runs.labels(outcome="ok").inc()
            if recorded:
                # `source="reconciliation"` 的占比持续走高 = 实时监听在悄悄
                # 失效(见 `metrics.live_fills_recorded` 的文档字符串)。
                metrics.live_fills_recorded.labels(
                    account_id=str(account.id), source="reconciliation"
                ).inc(recorded)
        except Exception as exc:
            # **同一个账户反复以同一种方式失败时,只打第一次的完整堆栈。**
            # 这个 cron 每 30 秒跑一轮,而"凭据解不开"这类配置错误在配置改掉
            # 之前**永远**不会成功——每轮每账户一份完整 traceback,实测 5 分钟
            # 刷出 280 条,把日志淹到无法用于排查(查另一个 bug 时就是因为
            # 这个噪声而找不到关键那一行,只能绕道去查数据库)。
            #
            # **但绝不能改成静默。** 下面 `_note_reconciliation_failure` 返回
            # 是否是"新情况":新情况(第一次,或错误类型/消息变了)照常打完整
            # 堆栈;重复的只累加计数,由这一轮结束时的汇总行统一报出来。
            # `accounts_failed` 与 `live_reconciliation_runs` 指标不受影响,
            # 一直如实计数——降的是重复日志的量,不是可见性。
            if _note_reconciliation_failure(account.id, exc):
                logger.exception(
                    "账户 %d 对账失败,这一轮跳过,下一轮再试",
                    account.id,
                    extra={"account_id": account.id},
                )
            else:
                suppressed += 1
            await session.rollback()
            accounts_failed += 1
            metrics.live_reconciliation_runs.labels(outcome="failed").inc()
        finally:
            if adapter is not None:
                await adapter.close()

    if suppressed:
        # **这一行是"被压掉的那些"唯一的出口,不能省。** 没有它,重复失败就
        # 真的变成静默了——而这个 cron 恰恰是实盘自动调仓判定"连接健康"所
        # 依赖的两条判据之一。
        logger.warning(
            "实盘对账:另有 %d 个账户以与上次相同的方式失败(完整堆栈只在第一次打印)",
            suppressed,
        )
    logger.info(
        "实盘对账扫描完成: orders_refreshed=%d fills_recorded=%d accounts_failed=%d",
        orders_refreshed, fills_recorded, accounts_failed,
    )
    return {
        "orders_refreshed": orders_refreshed,
        "fills_recorded": fills_recorded,
        "accounts_failed": accounts_failed,
    }


async def _reconcile_account(
    trading_repo: TradingRepository,
    instrument_repo: InstrumentRepository,
    account_id: int,
    adapter: LiveExchangeAdapter,
    resolved_now: datetime,
) -> tuple[int, int]:
    """一个账户的对账核心逻辑,拆成独立函数纯粹是为了让
    `_sweep_live_reconciliation` 的 try/except 只包一次网络交互,不与"怎么
    对账"这个逻辑本身纠缠在一起。

    订单状态刷新只覆盖 `list_open_live_orders`(本地状态还没有定论的那些)
    ——已经是终态的订单交易所不会再更新,没有必要每轮都查一遍。成交
    回填的范围更宽:`open_orders` 之外还包含 `list_orders(limit=200)` 里
    最近的订单涉及的合约——一笔成交对应的本地订单可能在这笔成交到达前就
    已经被判定为终态了(比如 WebSocket 先收到订单 FILLED 事件、成交明细
    还没到),只看 open_orders 会漏掉这类合约。
    """
    open_orders = await trading_repo.list_open_live_orders(account_id)
    recent_orders = await trading_repo.list_orders(account_id, limit=200)
    all_instrument_ids = {row.instrument_id for row in open_orders} | {
        row.instrument_id for row in recent_orders
    }
    instruments = await instrument_repo.get_by_ids(list(all_instrument_ids))

    # `fetch_open_orders()` 一次批量查出账户当前全部未完结订单——多数轮次
    # 里,本地"还没有定论"的订单其实还在交易所挂着,一次批量调用就能核对
    # 完,不必对每一笔本地订单都单独发一次 `fetch_order_by_client_id`
    # 请求。批量结果按 `client_order_id` 建个索引;查不到的本地订单要么是
    # 批量查询本身失败了,要么是这笔单在交易所那边已经变成终态(不再
    # "未完结")——两种情况都需要逐笔 `fetch_order_by_client_id` 确认,不能
    # 直接当作"还没查到"跳过,那会让"已经成交/取消"的订单永远卡在本地的
    # 中间态。
    try:
        open_acks = await adapter.fetch_open_orders()
        acks_by_client_id = {
            ack.client_order_id: ack for _, ack in open_acks if ack.client_order_id is not None
        }
    except Exception:
        logger.exception("账户 %d 批量查询未完结订单失败,逐笔核对", account_id)
        acks_by_client_id = {}

    refreshed = 0
    for row in open_orders:
        instrument = instruments.get(row.instrument_id)
        if instrument is None:
            continue
        ack = acks_by_client_id.get(row.client_order_id)
        if ack is None:
            try:
                ack = await adapter.fetch_order_by_client_id(instrument.symbol, row.client_order_id)
            except Exception:
                logger.exception("账户 %d 订单 %d 查询失败,这一条跳过", account_id, row.id)
                continue
            if ack is None:
                # 交易所明确说"没见过这笔 client_order_id"。对 `SUBMITTING`
                # 来说这不是"还没查到",而是一个需要收尾的确定结论:进程在
                # "落 SUBMITTING 行"与"调交易所"之间崩掉时就是这个形状。
                # 不收尾的话这一行会永远留在待对账集合里,每 30 秒重查一次,
                # 永远查不到——对账工作量只增不减,而这个明确需要人知道的
                # 状态也从来不会被推到人面前。
                #
                # **必须带年龄门槛。** 一笔刚刚提交、此刻正在飞行中的订单,
                # 交易所同样会回"没见过"——没有门槛就会把正常在途的单误杀。
                # `_SUBMITTING_GIVE_UP_AFTER` 远大于任何一次正常提交耗时。
                if (
                    row.status is OrderStatus.SUBMITTING
                    and resolved_now - row.created_at >= _SUBMITTING_GIVE_UP_AFTER
                ):
                    await trading_repo.update_order_status(row.id, OrderStatus.REJECTED)
                    refreshed += 1
                    logger.warning(
                        "账户 %d 订单 %d 停在 SUBMITTING 超过 %s 且交易所确认从未收到,判定为提交失败",
                        account_id, row.id, _SUBMITTING_GIVE_UP_AFTER,
                        extra={
                            "account_id": account_id, "order_id": row.id,
                            "event": "submitting_gave_up",
                        },
                    )
                continue
        if row.exchange_order_id is None:
            await trading_repo.set_order_exchange_ack(
                row.id, exchange_order_id=ack.exchange_order_id, status=ack.status
            )
            refreshed += 1
        elif row.status != ack.status:
            await trading_repo.update_order_status(row.id, ack.status)
            refreshed += 1

    recorded = 0
    for instrument_id in all_instrument_ids:
        instrument = instruments.get(instrument_id)
        if instrument is None:
            continue
        latest_fill = await trading_repo.latest_fill_ts(account_id, instrument_id)
        # **游标要往回退一段,不能直接用最新成交时间。** 本地最新成交时间是 WS
        # 监听和这条对账路径共同推进的:监听漏了较早的一笔(断线、或成交先于
        # 订单 id 落库而被跳过),随后又记下了同一合约更晚的一笔,游标就越过了
        # 那笔缺失的成交——之后每一轮都从它后面开始拉,永远补不回来。成交靠
        # `exchange_fill_id` 唯一约束幂等去重,多拉一段重叠区间只是多读几行。
        since = None if latest_fill is None else latest_fill - _FILL_BACKFILL_OVERLAP
        try:
            fills = await adapter.fetch_my_trades(instrument.symbol, since=since)
        except Exception:
            logger.exception(
                "账户 %d 合约 %s 拉取成交历史失败,这一条跳过", account_id, instrument.symbol
            )
            continue
        for fill in fills:
            if fill.exchange_order_id is None:
                continue
            order_row = await trading_repo.find_order_by_exchange_id(
                account_id, fill.exchange_order_id
            )
            if order_row is None:
                continue
            if await trading_repo.record_live_fill(account_id=account_id, order_id=order_row.id, fill=fill):
                recorded += 1

    await _check_position_drift(
        trading_repo, instruments, account_id, adapter, resolved_now
    )
    return refreshed, recorded


async def _check_position_drift(
    trading_repo: TradingRepository,
    instruments: Mapping[int, Instrument],
    account_id: int,
    adapter: LiveExchangeAdapter,
    resolved_now: datetime,
) -> None:
    """把交易所的真实持仓与"本地成交流水累加出来的持仓"对一遍,不一致就告警。

    **这条检查抓的不是"下单会用错数据"**——实盘持仓每次都实时查交易所
    (`LiveTradingEngine.positions()`),本地没有会漂移的持仓镜像,调仓决策
    始终基于真实数据。它抓的是**审计完整性**:凡是没有经过本系统的仓位
    变化——交易所侧强平、ADL 自动减仓、你自己在交易所网页/App 上手工平的
    仓——都不会产生任何本地 `Fill` 行。于是本地成交流水与真实仓位之间出现
    一个永久性缺口,而现在没有任何东西会注意到。盈亏归因、税务记录、
    "这个策略到底赚没赚"都建立在那份流水上。

    **只告警,不自动"修正"。** 我们不知道那笔缺失的变化是什么价格、什么
    手续费、什么时间发生的——凭空补一行 `Fill` 就是编造财务数据(与
    `LiveTradingEngine` 不写 `Fill` 行是同一个原则)。这里的产出是一条
    足够定位问题的日志,由人去交易所核对。

    **每条差异只在第一次出现(或差额变了)时通知一次。** 这个 cron 每 30 秒
    跑一轮,而一个真实的差异永远不会自己消失——本地流水里那笔成交本来就不
    存在,补不回来。原先的写法会把同一条告警一天发 2880 次,告警于是变成
    背景噪音,真正新出现的差异反而淹没在里面。现在差异进 `reconciliation_
    breaks` 台账,通知与否交给 `app/services/reconciliation_ledger.py` 那个
    纯函数决定。
    """
    try:
        exchange_positions = await adapter.fetch_positions()
    except Exception:
        logger.exception("账户 %d 拉取持仓失败,跳过本轮持仓核对", account_id)
        return

    local = await trading_repo.net_qty_by_instrument(account_id)
    symbol_by_instrument = {iid: inst.symbol for iid, inst in instruments.items()}
    local_by_symbol = {
        symbol_by_instrument[iid]: qty for iid, qty in local.items() if iid in symbol_by_instrument
    }
    remote_by_symbol = {
        p.symbol: (p.qty if p.side is PositionSide.LONG else -p.qty) for p in exchange_positions
    }

    instrument_id_by_symbol = {inst.symbol: iid for iid, inst in instruments.items()}
    ledger = ReconciliationRepository(trading_repo.session)

    for symbol in sorted(set(local_by_symbol) | set(remote_by_symbol)):
        local_qty = local_by_symbol.get(symbol, Decimal(0))
        remote_qty = remote_by_symbol.get(symbol, Decimal(0))
        delta = remote_qty - local_qty

        instrument_id = instrument_id_by_symbol.get(symbol)
        if instrument_id is None:
            # 交易所上有仓、本地却从没交易过这个合约(纯手工开的仓)。台账
            # 按 instrument_id 建外键,进不去——但这恰恰是最该被看见的一种
            # 差异,不能因为记不进台账就静默。走老路径喊一声。
            if delta != 0:
                logger.warning(
                    "账户 %d 在交易所持有本系统从未交易过的合约 %s(数量 %s),"
                    "无法记入对账台账,需要人工核对",
                    account_id, symbol, remote_qty,
                    extra={
                        "account_id": account_id, "symbol": symbol,
                        "remote_qty": str(remote_qty), "event": "position_drift_unknown_symbol",
                    },
                )
                metrics.live_position_drift.labels(account_id=str(account_id)).inc()
            continue

        existing_row = await ledger.latest_for(account_id, instrument_id, _POSITION_DRIFT)
        existing = (
            None
            if existing_row is None
            else ExistingBreak(
                is_open=existing_row.resolved_at is None,
                acknowledged_delta=existing_row.acknowledged_delta,
            )
        )
        action = decide(delta, existing)

        if action is BreakAction.TOUCH and existing_row is not None:
            await ledger.touch(
                existing_row.id, ts=resolved_now, local_qty=local_qty, remote_qty=remote_qty
            )
        elif action is BreakAction.CLEAR and existing_row is not None:
            await ledger.resolve(
                existing_row.id, ts=resolved_now, resolution="disappeared",
                note="两边重新对上了。注意:这不代表当初那笔缺失的成交被补上了,"
                     "只代表此刻的净持仓一致。",
                acknowledged_delta=None,
            )
            logger.info(
                "账户 %d 合约 %s 的持仓差异已自行消失",
                account_id, symbol,
                extra={"account_id": account_id, "symbol": symbol, "event": "position_drift_cleared"},
            )
        elif action in (BreakAction.OPEN, BreakAction.REOPEN):
            await ledger.open_break(
                account_id, instrument_id, kind=_POSITION_DRIFT,
                ts=resolved_now, local_qty=local_qty, remote_qty=remote_qty,
            )
            logger.warning(
                "账户 %d 合约 %s 持仓与交易所不一致:本地成交流水累加 %s,交易所 %s"
                "(差额 %s)。可能的原因:交易所侧强平/ADL、在交易所端手工交易、"
                "或有成交未被本系统捕获——本地成交流水因此不完整,需要人工核对",
                account_id, symbol, local_qty, remote_qty, delta,
                extra={
                    "account_id": account_id, "symbol": symbol,
                    "local_qty": str(local_qty), "remote_qty": str(remote_qty),
                    "event": "position_drift",
                },
            )
            metrics.live_position_drift.labels(account_id=str(account_id)).inc()

        if should_notify(action):
            changed = "(差额较上次核销时已变化)" if action is BreakAction.REOPEN else ""
            await notify(
                NotifyLevel.WARNING,
                f"账户 {account_id} 持仓与交易所不一致{changed}",
                f"{symbol}:本地成交流水累加 {local_qty},交易所 {remote_qty}。"
                f"可能是交易所侧强平/ADL、或在交易所端手工交易——本地成交流水不完整。"
                f"\n\n这条差异已记入对账台账;核销之前不会再重复通知。",
            )


async def run_auto_trading(ctx: dict[str, Any]) -> dict[str, int]:
    """arq 定时任务入口。薄包装,理由与 `settle_paper_funding` 相同——真实

    建库连接不可在 pytest 进程里直接跑,核心逻辑接受注入的 `session`,
    留给单测。
    """
    async with get_sessionmaker()() as session:
        try:
            return await _run_auto_trading(session, redis=get_redis())
        finally:
            await session.close()


def _weights_to_json(weights: dict[str, Decimal]) -> dict[str, str]:
    return {s: str(w) for s, w in weights.items()}


_POSITION_DRIFT = "position_drift"
"""对账台账里持仓差异的类型标识。余额差异、成交笔数差异这些同类问题迟早也
要进同一个台账,它们的生命周期(发现 → 重复观测 → 人工核销)完全一样。"""

_SUBMITTING_GIVE_UP_AFTER = timedelta(minutes=5)
"""一笔订单停在 `SUBMITTING` 多久之后,若交易所仍确认从未收到过它,就判定
提交确实没成功。

这个门槛存在的唯一理由是**区分"崩在提交前"和"此刻正在飞行中"**——两者
在交易所那边看起来完全一样(都是"没见过这个 client_order_id")。5 分钟
远大于任何一次正常的下单往返(秒级),同时又不至于让一笔本该收尾的订单
在待对账集合里赖太久。

判 `REJECTED` 而不是 `SUBMISSION_UNKNOWN`:后者的语义是"提交结果不确定,
需要人工核实",而这里交易所已经明确回答了"我没收到"——结果是确定的,
不该塞给人去核实。"""

_FILL_BACKFILL_OVERLAP = timedelta(hours=1)
"""对账拉成交时,游标比本地最新成交时间提前多久。见 `_reconcile_account`。"""

LIVE_CONNECTION_FRESHNESS = timedelta(minutes=5)
"""实盘账户的 `exchange_credentials.last_verified_at` 超过这个时长没被
刷新过,就认为交易所连接状态不可信(实盘 Phase 4)——`sweep_live_
reconciliation` 每 30 秒跑一轮且成功时都会刷新这个时间戳,5 分钟给了大约
10 轮的容错空间(偶发的单轮失败不该立刻触发熔断),但不会让"上一次确认
这把 Key 还能用"是几个小时前这种情况被当作"一切正常"继续下单。"""


EQUITY_SAMPLE_RESOLUTION = timedelta(minutes=1)
"""权益采样点对齐到的粒度。

对齐是为了让"调仓 tick 顺手采一次"和"定时 cron 采一次"撞在同一分钟时能被
`(account_id, ts)` 唯一约束幂等吸收,而不是在库里留下两条相差几秒、画出来
看着像抖动的点。
"""


def align_sample_ts(moment: datetime) -> datetime:
    """把采样时刻对齐到整分钟(向下取整)。见 `EQUITY_SAMPLE_RESOLUTION`。"""
    return moment.replace(second=0, microsecond=0)


async def _check_drawdown_guard(
    session: AsyncSession, config: AutoTradeConfigSnapshot, now: datetime
) -> GuardBreach | None:
    """回撤 / 日亏熔断的取数与判定。

    **两个阈值都没配就直接返回**,一次数据库查询都不发:模拟盘账户通常不填
    这两项,不该为它们平白多查一次权益历史。

    判定本身在 `app/services/drawdown_guard.py`(纯函数),这里只负责取数。
    """
    if config.max_drawdown_pct is None and config.max_daily_loss_pct is None:
        return None

    trading_repo = TradingRepository(session)
    # 只取判定用得着的那一段:回撤要看历史高点(取满窗口),日亏只看 24 小时。
    # 用一个统一的、明显够长的回看窗口,避免为两条阈值各查一次。
    since = now - DRAWDOWN_LOOKBACK
    # **必须取最新的一段,不能取最早的一段。** 采样每 5 分钟一条,`list_equity_
    # snapshots` 升序取前 5000 条,账户跑过约 17 天后就只剩 90 天窗口里最老的
    # 那批——`history[-1]` 成了十几天前的权益,日亏基线也退回到更早的一条,
    # 熔断对近期亏损完全失明。峰值单独用聚合查询取,不依赖取回的行数。
    rows = await trading_repo.list_recent_equity_snapshots(config.account_id, since=since)
    if not rows:
        return None
    historical_peak = await trading_repo.max_equity_since(config.account_id, since)

    history = [EquityPoint(ts=r.ts, equity=r.equity) for r in rows]
    # 当前权益用最后一次采样,而不是再去交易所查一次:tick 前置检查要快,
    # 而采样与这一刻之间最多差一个 cron 周期。
    current = history[-1].equity
    return evaluate(
        history,
        current_equity=current,
        now=now,
        max_drawdown_pct=config.max_drawdown_pct,
        max_daily_loss_pct=config.max_daily_loss_pct,
        historical_peak=historical_peak,
    )


DRAWDOWN_LOOKBACK = timedelta(days=90)
"""回撤判定的回看窗口。

**不是"全部历史"**:一个跑了两年的账户会有几十万条采样,每个 tick 都全表
取回来只为算一个最大值是不划算的。90 天足够覆盖任何有意义的回撤周期,而且
与 Gate.io 资金费率的保留期同一个量级,不会出现"回撤基线比可用行情还长"
这种没有实际意义的比较。
"""


async def _live_connection_is_healthy(
    credentials: ExchangeCredentialRow | None, now: datetime, redis: Redis | None
) -> bool:
    """实盘账户自动调仓的连接健康判据——**两条独立的判据都必须通过**。

    1. `exchange_credentials.last_verified_at` 足够新:证明这把凭据最近确实
       连上过交易所(由 `sweep_live_reconciliation` 每轮成功时刷新)。
    2. 这个账户的 WebSocket 订阅最近上报过存活(实盘 Phase 5,见
       `app/services/live_health.py`)。

    **第 2 条不是第 1 条的冗余,是补上一个真实存在的盲区。** 只看第 1 条时,
    `live_fill_listener` 整个死掉/一个订阅都没建立起来的情况下,只要 REST
    对账 cron 还在正常跑,这里就会判定"连接健康"继续用真实资金下单——而
    实时成交同步这条主路径已经断了,系统对刚下的单能不能及时看到成交完全
    没有保证。计划文档里"WebSocket 掉线本身就应该触发熔断"这条要求,靠
    第 1 条是实现不了的:那个时间戳与 WebSocket 的死活完全无关。

    两条判据覆盖的是不同的故障:REST 能通但 WS 断(第 2 条抓)、WS 还连着
    但凭据已经失效/被撤权(第 1 条抓)。因此是"与"不是"或"。
    """
    if credentials is None or credentials.last_verified_at is None:
        return False
    if now - credentials.last_verified_at > LIVE_CONNECTION_FRESHNESS:
        return False
    return await ws_subscription_is_alive(redis, credentials.account_id)


async def _run_auto_trading(
    session: AsyncSession,
    *,
    redis: Redis | None,
    now: datetime | None = None,
) -> dict[str, int]:
    """定时扫描全部开启了自动调仓且没有触发熔断的账户(模拟盘 + 实盘,
    实盘 Phase 4 起),各跑一次 `app.services.auto_trading.
    run_auto_trading_tick`。

    **每个账户独立提交、独立处理异常**——一个账户的 tick 失败(触发熔断)
    不该连累同一轮扫描里其它账户的调仓被回滚掉;这与 `_sweep_funding`/
    `_sweep_liquidations` 的既有分层完全一致,唯一的区别是这里多了"失败
    要触发熔断"这一步。

    **`AutoTradingSkipped`(标的池为空/模型不可用/打不出分/排名为空/账户
    在扫描期间被删)与其它未预期异常走两条不同的分支**:前者只记一条
    审计行,后者除了记审计行之外还要把 `kill_switch_tripped` 置位——这个
    区分正是"熔断"这道安全阀存在的意义:预期内的空转不该被当成需要人工
    介入的故障。

    **实盘账户多一道 tick 前置检查:交易所连接健康状态是否新鲜
    (`_live_connection_is_healthy`)。** 这道检查在调
    `run_auto_trading_tick` 之前就做,不是让它自己去发现连接有问题——
    区别在于处理方式:连接不健康直接判定为需要人工介入的故障(熔断),
    不是"这一轮没什么可做"那种预期内的空转(`AutoTradingSkipped`)。计划
    文档原话:"断开与交易所的连接...本身就应该触发熔断,而不是当作还在
    正常运行,继续按上一次已知状态下单"。
    """
    resolved_now = now if now is not None else datetime.now(UTC)
    auto_repo = AutoTradeRepository(session)
    trading_repo = TradingRepository(session)

    processed = 0
    skipped = 0
    tripped = 0

    # **进循环前把全部配置一次性拷贝成不可变快照。** 任何一个账户的 tick
    # 抛未预期异常都会触发 `session.rollback()`,而 rollback 会让这个
    # session 里全部 ORM 对象过期——不只是失败的那一个。后面还没处理到的
    # 账户如果继续读原始 `AutoTradeConfig` 行的属性,会在懒加载时炸
    # `MissingGreenlet`(SQLAlchemy 的 asyncio 扩展不支持通过普通属性访问
    # 触发懒加载)。真实复现过,不是预防性写法——`snapshot_config` 的文档
    # 字符串有完整解释。
    configs = [snapshot_config(c) for c in await auto_repo.list_enabled()]

    # **被安全阀要求挡在门外的实盘账户,每轮都要吭一声。** 停下来是对的
    # (缺风控阈值不该拿真钱跑),但无声地停不对:用户会以为自动调仓还在
    # 跑,而它可能已经几天没动过了。
    for stalled in await auto_repo.list_live_missing_safety_valves():
        logger.warning(
            "账户 %d 已启用自动调仓但安全阀未配齐(max_notional_per_tick / "
            "max_drawdown_pct / max_daily_loss_pct 必须全部设置),本轮跳过",
            stalled.account_id,
            extra={
                "account_id": stalled.account_id,
                "event": "auto_trade_missing_safety_valves",
            },
        )
    for config in configs:
        if not is_due(config, resolved_now):
            continue

        account_id = config.account_id
        account_row = await trading_repo.get_account_row(account_id)
        if account_row is None:
            continue  # 账户被删了——外键级联本该连带删掉这行配置,这里是防御性处理

        if account_row.mode is AccountMode.LIVE:
            credentials = await trading_repo.get_credentials(account_id)
            if not await _live_connection_is_healthy(credentials, resolved_now, redis):
                reason = (
                    "实盘账户的交易所连接健康检查未通过(凭据最近 "
                    f"{int(LIVE_CONNECTION_FRESHNESS.total_seconds() // 60)} 分钟内未确认可用,"
                    "或实时成交监听服务未在上报存活),自动熔断"
                )
                await auto_repo.record_run(
                    account_id, ts=resolved_now, target_weights={}, achieved_weights={},
                    skipped=[], scaled_down=None, order_count=0, error=reason,
                )
                await auto_repo.trip_kill_switch(account_id, reason=reason)
                await session.commit()
                logger.warning(
                    "账户 %d 实盘连接健康检查未通过,已触发熔断: %s",
                    account_id, reason,
                    extra={"account_id": account_id, "event": "kill_switch_tripped"},
                )
                tripped += 1
                metrics.auto_trade_kill_switch_trips.labels(
                    account_id=str(account_id), reason="connection_unhealthy"
                ).inc()
                await notify(
                    NotifyLevel.WARNING,
                    f"账户 {account_id} 自动调仓已熔断",
                    "交易所连接健康检查未通过。复位前请先确认连接恢复正常。",
                )
                continue

        # **第二道 tick 前置检查:结果反馈型安全阀。**
        #
        # 上面那道检查的是"基础设施还好吗",这道检查的是"我到底在赚还是在
        # 亏"。另外四条安全阀(leverage_cap / margin_buffer /
        # max_notional_per_tick / min_rebalance_interval_minutes)全是单次
        # tick 的几何形状约束,没有一条读取盈亏——只要代码不报错、交易所
        # 连得上,系统就会一直下单,哪怕账户在过去六小时里跌掉四成,
        # `auto_trade_runs` 每行还都写着 error=None。
        breach = await _check_drawdown_guard(session, config, resolved_now)
        if breach is not None:
            await auto_repo.record_run(
                account_id, ts=resolved_now, target_weights={}, achieved_weights={},
                skipped=[], scaled_down=None, order_count=0, error=breach.reason,
            )
            await auto_repo.trip_kill_switch(account_id, reason=breach.reason)
            await session.commit()
            logger.warning(
                "账户 %d 触发%s熔断: %s",
                account_id, breach.kind, breach.reason,
                extra={
                    "account_id": account_id,
                    "event": "kill_switch_tripped",
                    "breach_kind": breach.kind,
                },
            )
            tripped += 1
            metrics.auto_trade_kill_switch_trips.labels(
                account_id=str(account_id), reason=breach.kind
            ).inc()
            # CRITICAL 而不是 WARNING:连接问题是"暂时干不了活",这个是
            # "钱已经少了一大截"——收件人该有的反应完全不同。
            await notify(
                NotifyLevel.CRITICAL,
                f"账户 {account_id} 自动调仓已熔断(亏损触及上限)",
                f"{breach.reason}\n\n"
                "**持仓没有被平掉**——熔断只阻止下一次调仓。请自行决定是否平仓,"
                "确认之后再复位熔断。",
            )
            continue

        # **账户级互斥锁,防的是上一轮 tick 还没跑完、这一轮又进来下第二套
        # 单**(见 `app/services/tick_lock.py` 的模块文档字符串:
        # `last_run_at` 要等全部下单结束才写,期间 `is_due()` 一直判定该跑,
        # 而 cron 本身没有超时)。拿不到锁就跳过这一轮,不等待——tick 是
        # 定时任务,等锁不如让下一个调度周期再来。
        lock_token: str | None = None
        if redis is not None:
            lock_token = await acquire_tick_lock(redis, account_id)
            if lock_token is None:
                logger.warning(
                    "账户 %d 的上一轮自动调仓还在进行中,跳过这一轮",
                    account_id,
                    extra={"account_id": account_id, "event": "tick_lock_busy"},
                )
                skipped += 1
                continue

        # `finally` 释放锁——三条出口(预期跳过 / 异常熔断 / 正常完成)都会
        # 经过它,包括 `except` 分支里的 `continue`。
        try:
            try:
                result = await run_auto_trading_tick(
                    session, config,
                    account_id=account_id, user_id=account_row.user_id,
                    ts=resolved_now, redis=redis,
                )
            except AutoTradingSkipped as exc:
                await auto_repo.record_run(
                    account_id, ts=resolved_now, target_weights={}, achieved_weights={},
                    skipped=[], scaled_down=None, order_count=0, error=str(exc),
                    # 跳过时这个值最要紧:数据陈旧本身就是跳过的原因,
                    # 而审计行需要那个能被后来的人重新验算的数字。
                    data_as_of=exc.data_as_of,
                )
                await session.commit()
                skipped += 1
                continue
            except Exception as exc:
                await session.rollback()
                # **`order_count` 不能硬编码 0。** 上面那句 rollback 撤不掉任何
                # 已经提交出去的订单——它们既在交易所那边真实存在,本地订单行
                # 也已经各自 commit 过了(幂等状态机要求提交前就落库)。写 0
                # 等于告诉事后排查的人"这轮什么都没发生",而仓位其实已经变了。
                submitted = (
                    exc.orders_submitted if isinstance(exc, AutoTradingPartiallyExecuted) else 0
                )
                reason = "".join(format_exception(type(exc), exc, exc.__traceback__))
                if submitted:
                    # 堆栈很长,把最要紧的一句放在最前面——熔断原因是给人看的。
                    reason = (
                        f"⚠ 本轮已向交易所提交 {submitted} 笔订单后才失败,"
                        f"仓位可能已变化\n\n{reason}"
                    )
                await auto_repo.record_run(
                    account_id, ts=resolved_now, target_weights={}, achieved_weights={},
                    skipped=[], scaled_down=None, order_count=submitted, error=reason,
                )
                await auto_repo.trip_kill_switch(account_id, reason=reason)
                await session.commit()
                logger.exception(
                    "账户 %d 自动调仓 tick 抛出未预期异常,已触发熔断",
                    account_id,
                    extra={"account_id": account_id, "event": "kill_switch_tripped"},
                )
                tripped += 1
                metrics.auto_trade_kill_switch_trips.labels(
                    account_id=str(account_id), reason="tick_failed"
                ).inc()
                continue

            await auto_repo.record_run(
                account_id, ts=resolved_now,
                target_weights=_weights_to_json(result.target_weights),
                achieved_weights=_weights_to_json(result.achieved_weights),
                skipped=result.skipped, scaled_down=result.scaled_down,
                order_count=result.order_count, error=None,
                scores=result.scores, model_id=result.model_id,
                data_as_of=result.data_as_of,
            )
            await auto_repo.update_last_run_at(account_id, resolved_now)
            await session.commit()
            processed += 1
        finally:
            if redis is not None and lock_token is not None:
                # 释放失败不能盖过正在传播的真实异常(如果有)——锁有 TTL,
                # 最坏情况是这个账户多等一会儿,比丢掉真正的错误信息强。
                with contextlib.suppress(Exception):
                    await release_tick_lock(redis, account_id, lock_token)

    logger.info(
        "自动调仓扫描完成: processed=%d skipped=%d tripped=%d", processed, skipped, tripped
    )
    return {"processed": processed, "skipped": skipped, "tripped": tripped}


def _build_estimator(run: MLModelRun) -> RegressorMixin:
    if run.algorithm is MLAlgorithm.RIDGE:
        return Ridge(**run.hyperparams)
    if run.algorithm is MLAlgorithm.HIST_GRADIENT_BOOSTING:
        return HistGradientBoostingRegressor(**run.hyperparams)
    raise AssertionError(f"未覆盖的算法:{run.algorithm}")  # 枚举穷举,mypy 需要这一行才能确认返回类型完整


def _json_safe_float(value: float) -> float | None:
    """样本太少时(比如验证窗口里横截面不足 3 个标的)`summarize_ic`
    按文档约定返回 NaN。Python 的 `float('nan')` 塞进一个普通 dict 直接交给
    JSONB 列会在 asyncpg 层炸掉(`Token "NaN" is invalid.`)——JSON 规范
    本身不允许裸 NaN,Postgres 的 JSONB 解析器照规范拒收。`/api/factor-eval`
    那条路径没有这个问题是因为它经过 `ICSummaryOut`(nullable float 字段),
    Pydantic 的 JSON 编码器会自动把 NaN 转成 `null`;这里是直接拼 dict 落库,
    绕过了 Pydantic,所以需要手动做同样的转换。
    """
    value = float(value)
    return None if value != value else value  # noqa: PLR0124 (NaN != NaN 是唯一可靠的写法)


async def train_model(ctx: dict[str, Any], model_id: int, user_id: int) -> None:
    """arq 任务入口。与 `run_backtest` 同一套状态机:异常在这里被捕获、
    完整堆栈写进 `ml_models.error` 后**重新抛出**——写库让 API 能查到失败
    原因,重新抛出让 arq 自己的失败计数/日志也如实反映这次执行确实失败了。
    """
    session_factory = get_sessionmaker()
    async with session_factory() as session:
        repo = MLModelRunRepository(session, user_id)
        run = await repo.get_by_id(model_id)
        if run is None:
            return  # 找不到就没有状态可写,只能放弃——不存在的任务不算失败
        await repo.mark_running(model_id)
        await session.commit()

        try:
            payload = await _execute_training(session, run)
        except Exception as exc:
            await session.rollback()
            error_text = "".join(format_exception(type(exc), exc, exc.__traceback__))
            await repo.mark_failed(model_id, error=error_text, finished_at=datetime.now(UTC))
            await session.commit()
            raise

        await repo.save_result(
            model_id,
            val_metrics_json=payload["val_metrics_json"],
            feature_importance_json=payload["feature_importance_json"],
            ic_series_json=payload["ic_series_json"],
            fold_metrics_json=payload["fold_metrics_json"],
        )
        await repo.mark_completed(
            model_id, artifact_path=payload["artifact_path"], finished_at=datetime.now(UTC)
        )
        await session.commit()


async def _execute_training(session: AsyncSession, run: MLModelRun) -> dict[str, Any]:
    """组装数据、逐折训练与评估、把结果序列化成可落库的字典。**不做任何
    提交**——提交时机由调用方(`train_model`)决定,与 `_execute`(回测
    那一侧)同一个理由。

    **每一折都单独 `fit` 一次,只在它自己的测试窗口上评估**(功能 #6)。
    折与折之间的模型互不相干,得到的是若干个互相独立的样本外观测;
    `walk_forward_folds = 1` 时只有一折,与切分前逐字等价。

    **落盘的 artifact 是最后一折的模型**——它训练用的数据最新,是拿去做
    实时预测时唯一说得通的选择。但**报出去的指标绝不是它自己在自己训练
    区间上的表现**,而是各折样本外结果的汇总。

    `.fit()`/`.predict()`/`permutation_importance`/`joblib.dump` 都是
    阻塞调用(CPU 计算或磁盘 IO),这个 worker 进程可能同一时刻还在跑
    资金费结算/强平扫描这类真正需要低延迟的 cron job——全部丢进
    `asyncio.to_thread`,不让训练一个模型顺带卡住其它任务。
    """
    panel = await assemble_panel(session, run.user_id, run)

    try:
        folds = build_folds(
            train_start=run.train_start,
            train_end=run.train_end,
            val_start=run.val_start,
            val_end=run.val_end,
            folds=run.walk_forward_folds,
            scheme=run.walk_forward_scheme,
        )
    except WalkForwardError as exc:
        raise TrainingDataError(str(exc)) from exc

    artifact_path = str(Path(get_settings().model_artifact_dir) / f"{run.id}.joblib")
    fold_metrics: list[dict[str, Any]] = []
    ic_series_by_fold: list[pd.Series] = []
    last_importance: dict[str, float] | None = None

    for window in folds:
        matrix = slice_matrix(
            panel,
            train_start=window.train_start,
            train_end=window.train_end,
            test_start=window.test_start,
            test_end=window.test_end,
        )
        if matrix.X_train.empty or matrix.X_val.empty:
            raise TrainingDataError(
                f"第 {window.index} 折没有数据(训练 {len(matrix.X_train)} 行 / "
                f"测试 {len(matrix.X_val)} 行)——请减少折数或拉长时间区间"
            )

        estimator = _build_estimator(run)
        await asyncio.to_thread(estimator.fit, matrix.X_train, matrix.y_train)
        predictions = await asyncio.to_thread(estimator.predict, matrix.X_val)

        # 预测值 pivot 回宽表(index=ts, columns=symbol),跑跟因子评价
        # (Task 28)一模一样的 IC 分析——留出的模型预测在结构上就是"某个因子在
        # 某些时间点的横截面取值",复用 `compute_ic_series`/`summarize_ic`
        # 是精确的,不是近似。
        pred_wide = pd.Series(predictions, index=matrix.X_val.index).unstack()
        actual_wide = matrix.y_val.unstack()
        ic_series, sizes = compute_ic_series(pred_wide, actual_wide, method="spearman")
        ic_summary = summarize_ic(ic_series, sizes)
        ic_series_by_fold.append(ic_series.dropna())

        importance = await asyncio.to_thread(
            permutation_importance,
            estimator,
            matrix.X_val,
            matrix.y_val,
            n_repeats=5,
            random_state=0,
        )
        last_importance = dict(
            zip(matrix.feature_names, (float(v) for v in importance.importances_mean), strict=True)
        )

        fold_metrics.append(
            {
                "fold": window.index,
                "train_start": window.train_start.isoformat(),
                "train_end": window.train_end.isoformat(),
                "test_start": window.test_start.isoformat(),
                "test_end": window.test_end.isoformat(),
                **_metrics_payload(ic_summary, matrix, predictions),
            }
        )

        # 最后一折的模型才落盘——它见过的数据最新。
        if window.index == folds[-1].index:
            await asyncio.to_thread(_dump_artifact, estimator, artifact_path)

    val_metrics_json = _aggregate_fold_metrics(fold_metrics)
    val_metrics_json["walk_forward"] = {
        "folds": len(folds),
        "scheme": run.walk_forward_scheme.value,
        # 隔离带不够宽时训练窗口末尾的标签取自测试窗口内部,报出来的指标
        # 会偏乐观——这正是 walk-forward 想挤掉的那种乐观,必须留痕。
        "embargo_sufficient": embargo_is_sufficient(
            train_end=run.train_end,
            val_start=run.val_start,
            target_horizon=run.target_horizon,
            interval_seconds=INTERVAL_SECONDS[run.interval],
        ),
    }

    combined_ic = pd.concat(ic_series_by_fold).sort_index() if ic_series_by_fold else pd.Series()
    ic_series_json = {
        cast("datetime", ts).isoformat(): float(v) for ts, v in combined_ic.items()
    }

    return {
        "artifact_path": artifact_path,
        "val_metrics_json": val_metrics_json,
        "feature_importance_json": last_importance,
        "ic_series_json": ic_series_json,
        "fold_metrics_json": fold_metrics,
    }


def _metrics_payload(
    ic_summary: ICSummary, matrix: TrainingMatrix, predictions: "np.ndarray[Any, Any]"
) -> dict[str, Any]:
    return {
        "ic_summary": {
            "mean": _json_safe_float(ic_summary.mean),
            "std": _json_safe_float(ic_summary.std),
            "ir": _json_safe_float(ic_summary.ir),
            "t_stat": _json_safe_float(ic_summary.t_stat),
            "p_value": _json_safe_float(ic_summary.p_value),
            "sample_periods": ic_summary.sample_periods,
            "avg_cross_section_size": _json_safe_float(ic_summary.avg_cross_section_size),
            "ci_low": _json_safe_float(ic_summary.ci_low),
            "ci_high": _json_safe_float(ic_summary.ci_high),
        },
        "rmse": _json_safe_float(root_mean_squared_error(matrix.y_val, predictions)),
        "mae": _json_safe_float(mean_absolute_error(matrix.y_val, predictions)),
        "r2": _json_safe_float(r2_score(matrix.y_val, predictions)),
        "train_row_count": len(matrix.X_train),
        "val_row_count": len(matrix.X_val),
    }


def _aggregate_fold_metrics(fold_metrics: list[dict[str, Any]]) -> dict[str, Any]:
    """把各折的样本外指标汇总成一份"这个模型表现如何"的答案。

    **各折等权平均,不按行数加权**:每一折是一次独立的样本外观测,行数多
    的那一折并不因此更可信——按行数加权等于让时间跨度最长的那折说了算。

    额外报出 `ic_mean_std`(各折 IC 均值之间的标准差)和 `folds_positive`
    (IC 均值为正的折数)。**这两个数才是 walk-forward 相对单窗口验证多
    出来的信息**:平均 IC 好看但各折忽正忽负,说明模型没有稳定的边缘,
    只是某一折碰上了合适的行情。单折时 `ic_mean_std` 为 None——一个数
    没有离散程度可言,填 0 会假装它很稳定。
    """
    ic_means = [
        m["ic_summary"]["mean"] for m in fold_metrics if m["ic_summary"]["mean"] is not None
    ]
    aggregated: dict[str, Any] = {
        "ic_summary": {
            key: _mean_or_none([m["ic_summary"][key] for m in fold_metrics])
            for key in ("mean", "std", "ir", "t_stat", "p_value", "ci_low", "ci_high")
        },
        "rmse": _mean_or_none([m["rmse"] for m in fold_metrics]),
        "mae": _mean_or_none([m["mae"] for m in fold_metrics]),
        "r2": _mean_or_none([m["r2"] for m in fold_metrics]),
        "train_row_count": sum(m["train_row_count"] for m in fold_metrics),
        "val_row_count": sum(m["val_row_count"] for m in fold_metrics),
        "ic_mean_std": _json_safe_float(float(np.std(ic_means, ddof=1)))
        if len(ic_means) > 1
        else None,
        "folds_positive": sum(1 for v in ic_means if v > 0),
    }
    aggregated["ic_summary"]["sample_periods"] = sum(
        m["ic_summary"]["sample_periods"] for m in fold_metrics
    )
    aggregated["ic_summary"]["avg_cross_section_size"] = _mean_or_none(
        [m["ic_summary"]["avg_cross_section_size"] for m in fold_metrics]
    )
    return aggregated


def _mean_or_none(values: list[float | None]) -> float | None:
    """全是 None(如样本太少算不出 IC)时返回 None,而不是 0——0 会被读成
    "算出来了,恰好是零",与"算不出来"是完全不同的两件事。"""
    present = [v for v in values if v is not None]
    if not present:
        return None
    return _json_safe_float(sum(present) / len(present))


def _dump_artifact(estimator: RegressorMixin, artifact_path: str) -> None:
    Path(artifact_path).parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(estimator, artifact_path)


async def sample_account_equity(ctx: dict[str, Any]) -> None:
    """给需要的账户各记一次权益采样(回撤熔断的地基 + 净值曲线的数据源)。

    **这是系统里唯一记得"账户昨天值多少钱"的东西。** 在它之前,
    `accounts.wallet_balance` 是原地覆盖的当前值,权益是每次请求现算的
    `AccountSnapshot`(不落库),净值曲线只有回测有。

    **按账户隔离失败。** 一个实盘账户凭据失效/交易所不可达不该让其余账户
    这一轮的采样一起丢——权益序列有洞会让回撤基线偏移,而那正是这个
    cron 存在的意义。与 `live_fill_listener._sync_listeners` 同一个理由。

    采样点对齐到整分钟(`align_sample_ts`),与调仓 tick 顺手采的那次撞在
    同一分钟时由 `(account_id, ts)` 唯一约束幂等吸收。
    """
    now = align_sample_ts(datetime.now(UTC))
    redis = get_redis()
    async with get_sessionmaker()() as session:
        trading_repo = TradingRepository(session)
        account_ids = await trading_repo.list_accounts_for_equity_sampling()
        recorded = 0
        for account_id in account_ids:
            try:
                engine = await create_engine_for(
                    account_id, InstrumentRepository(session), trading_repo, redis=redis
                )
            except ValueError:
                continue  # 账户在扫描与处理之间被删了,与其它 sweep 同一个竞态
            try:
                await engine.refresh_account()
                snapshot = await engine.account_overview()
                await trading_repo.record_equity_snapshot(
                    account_id,
                    ts=now,
                    equity=snapshot.equity,
                    wallet_balance=engine.account_row.wallet_balance,
                    margin_ratio=snapshot.margin_ratio,
                )
                recorded += 1
            except Exception:
                # 采样失败不该中断整轮。实盘账户的失败原因通常是交易所侧
                # (限频、维护),下一轮就好了;记 exception 是为了失败**持续**
                # 时能从日志里看出来,而不是让权益曲线上出现无人知晓的洞。
                logger.exception(
                    "账户 %d 的权益采样失败,跳过这一轮",
                    account_id,
                    extra={"account_id": account_id, "event": "equity_sample_failed"},
                )
            finally:
                await engine.close()
        if recorded:
            await session.commit()


STALE_JOB_GIVE_UP_AFTER = timedelta(hours=2)
"""一个 `RUNNING` 的回测/训练任务超过这么久就判定为僵尸。

**这个阈值判断的是"久得不合常理",不是"确实死了"** —— 这两个任务都没有
心跳机制,进程被 kill 之后没有任何东西会去改那一行。阈值取得远大于任何
一次正常耗时(训练受 `MAX_SAMPLE_TIMESTAMPS=500` 与折数上限 12 约束,
回测受 `MAX_PAGES` 约束,都远到不了两小时),宁可让一个真慢的任务多活
一会儿,也不要把正在跑的任务误杀——误杀的代价是用户白等一场并且看到
一条假的失败原因。
"""


async def sweep_stale_jobs(ctx: dict[str, Any]) -> None:
    """把僵尸 `RUNNING` 行标成 FAILED。

    **为什么需要这个:** `run_backtest`/`train_model` 都是"先标 RUNNING,
    跑完再标终态"。worker 在中间被 kill(部署、OOM、Ctrl-C)时那行就永远
    停在 RUNNING —— 前端会一直转圈,用户既等不到结果也看不到失败原因。
    实际发生过:一个训练任务卡在 RUNNING 六天。

    与实盘那侧的 `_SUBMITTING_GIVE_UP_AFTER` 是同一个模式,也同样必须带
    年龄门槛,理由完全一样:没有门槛就会把正在跑的任务误杀。

    **不重新入队。** 失败原因写清楚是"进程中断",让人自己决定要不要重跑
    ——自动重试一个不知道为什么死掉的任务,很可能只是把同一个死法再演一遍。
    """
    cutoff = datetime.now(UTC) - STALE_JOB_GIVE_UP_AFTER
    reason = (
        f"任务在 RUNNING 状态停留超过 {STALE_JOB_GIVE_UP_AFTER},"
        "判定为 worker 进程中断导致的僵尸记录(不是计算本身失败)。可以重新提交。"
    )
    async with get_sessionmaker()() as session:
        backtests = BacktestRunRepository(session, user_id=0)
        models = MLModelRunRepository(session, user_id=0)
        now = datetime.now(UTC)
        swept = 0
        for backtest_row in await backtests.list_stale_running(cutoff):
            await backtests.force_fail(backtest_row.id, error=reason, finished_at=now)
            swept += 1
            logger.warning(
                "回测 %d 停在 RUNNING 超过 %s,判定为僵尸",
                backtest_row.id, STALE_JOB_GIVE_UP_AFTER,
                extra={"run_id": backtest_row.id, "event": "stale_job_swept"},
            )
        for model_row in await models.list_stale_running(cutoff):
            await models.force_fail(model_row.id, error=reason, finished_at=now)
            swept += 1
            logger.warning(
                "模型 %d 停在 RUNNING 超过 %s,判定为僵尸",
                model_row.id, STALE_JOB_GIVE_UP_AFTER,
                extra={"model_id": model_row.id, "event": "stale_job_swept"},
            )
        if swept:
            await session.commit()


class WorkerSettings:
    functions = (run_backtest, train_model)

    health_check_interval = 30
    """arq 写"我还活着"那个键的周期(秒)。**必须显式设,默认值撑不起我们的
    健康检查。**

    arq 的默认是 **3600 秒**,键的 TTL 是 `interval + 1` —— 也就是每小时刷新
    一次、只留一秒余量。而 `docker-compose.yml` 里 worker 的健康检查是
    **每 30 秒轮询、retries 3**,键一旦缺失 90 秒就判定容器不健康。
    **刷新周期是轮询周期的 120 倍**,任何一次写入延迟都会换来最长一小时的
    假死报告。实测遇到过:worker 明明每 30 秒在正常跑对账 cron,容器却报
    unhealthy,而 `arq:queue:health-check` 这个键根本不存在。

    30 秒让键的刷新比轮询更密,"键不在"从此真的等于"worker 不在"。
    见 `app/services/worker_health.py` —— 那个模块存在的理由就是镜像里那条
    HTTP 健康检查对 worker 从构造上永远失败;换来的替代品如果自己也报不准,
    等于没换。
    """

    cron_jobs: ClassVar[list[CronJob]] = [
        cron(settle_paper_funding, minute=set(range(0, 60, 5))),
        cron(sweep_liquidations),
        cron(run_auto_trading, minute=set(range(0, 60, 5))),
        cron(sweep_live_reconciliation, second=set(range(0, 60, 30))),
        # 每小时一次就够:它清的是"两小时前就该结束"的行,不是时间敏感的事。
        cron(sweep_stale_jobs, minute={7}),
        # 每 5 分钟一次,与 `settle_paper_funding` 同频。实盘账户每次采样
        # 都是一次交易所往返,再密没有意义——tick 间隔通常以小时计。
        cron(sample_account_equity, minute=set(range(0, 60, 5))),
    ]
    """`settle_paper_funding` 每 5 分钟扫一轮——资金费按小时级周期结算
    (最短 1h),5 分钟的检测延迟换来的是不用为每个账户/合约单独维护精确到
    秒的定时任务。`sweep_liquidations` 不传 `minute`/`second`,arq 的默认值
    是每分钟的第 0 秒跑一次——强平判定比资金费结算更时间敏感,值得更密的
    轮询粒度。都与 `PaperTradingDriver.FUNDING_POLL_INTERVAL_SECONDS`
    (30s,给长驻事件循环用)不是同一个数量级,因为这里没有长驻循环的额外
    开销可言——每次调用都是一次性扫完所有账户后退出。`run_auto_trading`
    与资金费结算同一个 5 分钟节奏——每个账户真正的调仓频率由
    `AutoTradeConfig.min_rebalance_interval_minutes` 单独控制(`is_due()`
    在 tick 内部判断),这个 cron 间隔只是"最快多久检测一次是否到点",不是
    实际调仓频率,不需要比资金费结算更密。`sweep_live_reconciliation` 每
    30 秒跑一轮——它是 `app/live_fill_listener.py` WebSocket 监听服务断线
    期间的安全网(计划文档里"15-30 秒"这个数量级要求的来源:WebSocket
    正常时这个 cron 大多数轮次都无事可做,只有断线窗口内才真正补上缺口,
    30 秒是"断线后多久能追平"与"没有必要更密"之间的取舍)。
    """
    redis_settings = RedisSettings(
        host=get_settings().redis_host, port=get_settings().redis_port
    )
