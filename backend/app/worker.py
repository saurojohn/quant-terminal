"""arq worker:异步执行回测任务(Task 21)。

启动:
    uv run arq app.worker.WorkerSettings

**这个文件不在 `KERNEL_PACKAGES` 里,允许做 IO、读时钟。** 真正的回测计算
全部委派给 `app.backtest.engine.BacktestEngine`(纯函数内核,AD-1);这里
只做编排——取数据、组装、跑、落库——回测与模拟盘因此能共用同一套执行逻辑,
不会各自漂移。
"""

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from traceback import format_exception
from typing import Any, ClassVar, cast

import joblib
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
from app.domain.enums import MarginMode
from app.domain.market_data import FundingRate, Kline
from app.engine.account import Account
from app.engine.matching import SlippageModel
from app.engine.spec import InstrumentSpec
from app.exchanges.base import ExchangeAdapter
from app.exchanges.retention import INTERVAL_SECONDS
from app.factors.evaluation import compute_ic_series, summarize_ic
from app.models.ml import MLAlgorithm, MLModelRun
from app.models.strategy import BacktestRun
from app.redis_client import get_redis
from app.repositories.auto_trade import AutoTradeRepository
from app.repositories.backtest import BacktestRunRepository
from app.repositories.instrument import InstrumentRepository
from app.repositories.market_data import MarketDataRepository
from app.repositories.ml_model import MLModelRunRepository
from app.repositories.strategy import StrategyRepository
from app.repositories.trading import TradingRepository
from app.repositories.universe import UniverseRepository
from app.services.auto_trading import (
    AutoTradingSkipped,
    is_due,
    run_auto_trading_tick,
    snapshot_config,
)
from app.services.ml_training import assemble_training_matrix
from app.services.paper_driver import last_settlement_slot
from app.services.paper_engine import PaperTradingEngine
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
        listings[symbol] = Listing(
            symbol=symbol, listed_at=instrument.listed_at, delisted_at=instrument.delisted_at
        )
        rates = await market_repo.load_funding_rates(instrument.id, start=run.start)
        funding[symbol] = [r for r in rates if r.funding_time <= run.end]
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
    default_leverage = int(run.params.get("leverage", 1))

    engine = BacktestEngine(
        specs,
        Account(wallet_balance=run.initial_capital, margin_mode=MarginMode.CROSS),
        strategy,
        BacktestConfig(
            slippage=SlippageModel(bps=slippage_bps), default_leverage=default_leverage
        ),
        panels=panels,
    )
    result = engine.run(timeline)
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

    account_ids = await trading_repo.list_accounts_with_open_positions()
    for account_id in account_ids:
        try:
            engine = await PaperTradingEngine.create(
                account_id, instrument_repo, trading_repo, redis=redis
            )
        except ValueError:
            continue  # 账户在扫描过程中被删了,跳过

        marks: dict[str, Decimal] = {}
        for symbol, position in engine.account.positions.items():
            if position.is_flat:
                continue
            price = await engine.current_mark_price(symbol)
            if price is not None:
                marks[symbol] = price
        if not marks:
            continue  # 一个合约的行情都拿不到,这一轮没法判定,跳过

        before = {s for s, p in engine.account.positions.items() if not p.is_flat}
        await engine.refresh_marks(marks, resolved_now)
        after = {s for s, p in engine.account.positions.items() if not p.is_flat}
        liquidated_positions += len(before - after)
        checked_accounts += 1

    logger.info(
        "强平扫描完成: checked_accounts=%d liquidated_positions=%d", checked_accounts, liquidated_positions
    )
    return {"checked_accounts": checked_accounts, "liquidated_positions": liquidated_positions}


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


async def _run_auto_trading(
    session: AsyncSession,
    *,
    redis: Redis | None,
    now: datetime | None = None,
) -> dict[str, int]:
    """定时扫描全部开启了自动调仓且没有触发熔断的模拟盘账户,各跑一次
    `app.services.auto_trading.run_auto_trading_tick`。

    **每个账户独立提交、独立处理异常**——一个账户的 tick 失败(触发熔断)
    不该连累同一轮扫描里其它账户的调仓被回滚掉;这与 `_sweep_funding`/
    `_sweep_liquidations` 的既有分层完全一致,唯一的区别是这里多了"失败
    要触发熔断"这一步。

    **`AutoTradingSkipped`(标的池为空/模型不可用/打不出分/排名为空/账户
    在扫描期间被删)与其它未预期异常走两条不同的分支**:前者只记一条
    审计行,后者除了记审计行之外还要把 `kill_switch_tripped` 置位——这个
    区分正是"熔断"这道安全阀存在的意义:预期内的空转不该被当成需要人工
    介入的故障。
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
    for config in configs:
        if not is_due(config, resolved_now):
            continue

        account_id = config.account_id
        account_row = await trading_repo.get_account_row(account_id)
        if account_row is None:
            continue  # 账户被删了——外键级联本该连带删掉这行配置,这里是防御性处理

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
            )
            await session.commit()
            skipped += 1
            continue
        except Exception as exc:
            await session.rollback()
            reason = "".join(format_exception(type(exc), exc, exc.__traceback__))
            await auto_repo.record_run(
                account_id, ts=resolved_now, target_weights={}, achieved_weights={},
                skipped=[], scaled_down=None, order_count=0, error=reason,
            )
            await auto_repo.trip_kill_switch(account_id, reason=reason)
            await session.commit()
            logger.exception("账户 %d 自动调仓 tick 抛出未预期异常,已触发熔断", account_id)
            tripped += 1
            continue

        await auto_repo.record_run(
            account_id, ts=resolved_now,
            target_weights=_weights_to_json(result.target_weights),
            achieved_weights=_weights_to_json(result.achieved_weights),
            skipped=result.skipped, scaled_down=result.scaled_down,
            order_count=result.order_count, error=None,
        )
        await auto_repo.update_last_run_at(account_id, resolved_now)
        await session.commit()
        processed += 1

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
        )
        await repo.mark_completed(
            model_id, artifact_path=payload["artifact_path"], finished_at=datetime.now(UTC)
        )
        await session.commit()


async def _execute_training(session: AsyncSession, run: MLModelRun) -> dict[str, Any]:
    """组装数据、训练、把结果序列化成可落库的字典。**不做任何提交**——
    提交时机由调用方(`train_model`)决定,与 `_execute`(回测那一侧)
    同一个理由。

    `.fit()`/`.predict()`/`permutation_importance`/`joblib.dump` 都是
    阻塞调用(CPU 计算或磁盘 IO),这个 worker 进程可能同一时刻还在跑
    资金费结算/强平扫描这类真正需要低延迟的 cron job——全部丢进
    `asyncio.to_thread`,不让训练一个模型顺带卡住其它任务。
    """
    matrix = await assemble_training_matrix(session, run.user_id, run)

    estimator = _build_estimator(run)
    await asyncio.to_thread(estimator.fit, matrix.X_train, matrix.y_train)

    artifact_path = str(Path(get_settings().model_artifact_dir) / f"{run.id}.joblib")
    await asyncio.to_thread(_dump_artifact, estimator, artifact_path)

    val_predictions = await asyncio.to_thread(estimator.predict, matrix.X_val)

    # 验证集预测值 pivot 回宽表(index=ts, columns=symbol),跑跟因子评价
    # (Task 28)一模一样的 IC 分析——留出的模型预测在结构上就是"某个因子在
    # 某些时间点的横截面取值",复用 `compute_ic_series`/`summarize_ic`
    # 是精确的,不是近似。
    pred_series = pd.Series(val_predictions, index=matrix.X_val.index)
    pred_wide = pred_series.unstack()
    actual_wide = matrix.y_val.unstack()
    ic_series, cross_section_sizes = compute_ic_series(pred_wide, actual_wide, method="spearman")
    ic_summary = summarize_ic(ic_series, cross_section_sizes)

    importance = await asyncio.to_thread(
        permutation_importance, estimator, matrix.X_val, matrix.y_val, n_repeats=5, random_state=0
    )
    feature_importance_json = dict(
        zip(matrix.feature_names, (float(v) for v in importance.importances_mean), strict=True)
    )

    val_metrics_json = {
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
        "rmse": _json_safe_float(root_mean_squared_error(matrix.y_val, val_predictions)),
        "mae": _json_safe_float(mean_absolute_error(matrix.y_val, val_predictions)),
        "r2": _json_safe_float(r2_score(matrix.y_val, val_predictions)),
        "train_row_count": len(matrix.X_train),
        "val_row_count": len(matrix.X_val),
    }
    ic_series_json = {
        cast("datetime", ts).isoformat(): float(v) for ts, v in ic_series.dropna().items()
    }

    return {
        "artifact_path": artifact_path,
        "val_metrics_json": val_metrics_json,
        "feature_importance_json": feature_importance_json,
        "ic_series_json": ic_series_json,
    }


def _dump_artifact(estimator: RegressorMixin, artifact_path: str) -> None:
    Path(artifact_path).parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(estimator, artifact_path)


class WorkerSettings:
    functions = (run_backtest, train_model)
    cron_jobs: ClassVar[list[CronJob]] = [
        cron(settle_paper_funding, minute=set(range(0, 60, 5))),
        cron(sweep_liquidations),
        cron(run_auto_trading, minute=set(range(0, 60, 5))),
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
    实际调仓频率,不需要比资金费结算更密。
    """
    redis_settings = RedisSettings(
        host=get_settings().redis_host, port=get_settings().redis_port
    )
