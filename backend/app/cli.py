"""统一 CLI 入口。

用法:
    uv run python -m app.cli seed
    uv run python -m app.cli backfill --exchange gateio --symbol BTC/USDT:USDT --since 2025-01-01
    uv run python -m app.cli quality --exchange gateio --symbol BTC/USDT:USDT
    uv run python -m app.cli collect --exchange gateio --symbol BTC/USDT:USDT --seconds 60
"""

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import typer

if TYPE_CHECKING:
    from app.exchanges.base import ExchangeAdapter

cli = typer.Typer(help="加密货币期货量化终端 — 运维/数据命令行工具")


@cli.callback()
def _callback() -> None:
    """空 callback:强制 Typer 保持"子命令名必填"的多命令模式,
    不因为当前只有一个命令就把 `seed` 折叠成隐式的顶层命令——
    避免以后加 `backfill` 等命令时接口悄悄发生变化。"""


@cli.command()
def seed() -> None:
    """创建默认用户(幂等)。"""
    from app.scripts.seed import run_seed

    user = asyncio.run(run_seed())
    typer.echo(f"默认用户就绪: id={user.id} email={user.email}")


@cli.command()
def backfill(
    exchange: str = typer.Option("gateio", help="交易所: gateio | binance"),
    symbol: list[str] = typer.Option(  # noqa: B008 — Typer 的参数声明方式
        ..., "--symbol", "-s", help="规范化符号,可重复。例: BTC/USDT:USDT"
    ),
    since: str = typer.Option(..., help="起始日期 YYYY-MM-DD(会被交易所保留期钳制)"),
    interval: list[str] = typer.Option(  # noqa: B008 — Typer 的参数声明方式
        ["1h", "1d"], "--interval", "-i", help="K 线周期,可重复。1m 数据量约为 1h 的 60 倍"
    ),
    skip_open_interest: bool = typer.Option(False, help="跳过持仓量回填"),
    concurrency: int = typer.Option(
        5, help="同时回填的合约数上限。标的池较大时调高能显著缩短总耗时"
    ),
) -> None:
    """回填历史 K线 / 标记价K线 / 资金费率 / 持仓量。

    重复运行是幂等的——已有数据不会重复写入。请求区间超出交易所保留期时
    会被自动钳制,并在报告中明确标注实际起点。多个合约之间有界并发执行
    (默认同时最多 5 个),不是逐个排队。
    """
    asyncio.run(
        _run_backfill(
            exchange, list(symbol), since, list(interval), not skip_open_interest, concurrency
        )
    )


async def _run_backfill(
    exchange: str,
    symbols: list[str],
    since_text: str,
    intervals: list[str],
    include_open_interest: bool,
    concurrency: int,
) -> None:
    from app.db import get_sessionmaker
    from app.services.backfill import BackfillService

    since = datetime.strptime(since_text, "%Y-%m-%d").replace(tzinfo=UTC)
    adapter = _make_adapter(exchange)
    sessionmaker = get_sessionmaker()
    try:
        async with sessionmaker() as session:
            service = BackfillService(adapter, session)
            report = await service.run(
                symbols,
                since,
                intervals=intervals,
                include_open_interest=include_open_interest,
                sessionmaker=sessionmaker,
                concurrency=concurrency,
            )
        typer.echo(report.render())
    finally:
        await adapter.close()


@cli.command()
def quality(
    exchange: str = typer.Option("gateio", help="交易所: gateio | binance"),
    symbol: list[str] = typer.Option(  # noqa: B008 — Typer 的参数声明方式
        ..., "--symbol", "-s", help="规范化符号,可重复"
    ),
    interval: list[str] = typer.Option(  # noqa: B008 — Typer 的参数声明方式
        ["1h"], "--interval", "-i", help="K 线周期,可重复"
    ),
    cross_check: list[str] = typer.Option(  # noqa: B008 — Typer 的参数声明方式
        [], "--cross-check", "-x",
        help="用于交叉验证的其它交易所,可重复,例: -x binance -x okx",
    ),
    threshold: float = typer.Option(0.01, help="跨交易所价差告警阈值(相对值)"),
    fill_gaps: bool = typer.Option(False, help="检测后自动补齐缺口"),
) -> None:
    """对已入库数据跑质量检查:缺口 / OHLC 逻辑 / 离群值 / 跨交易所价差。"""
    asyncio.run(
        _run_quality(
            exchange, list(symbol), list(interval), list(cross_check), threshold, fill_gaps
        )
    )


async def _run_quality(
    exchange: str,
    symbols: list[str],
    intervals: list[str],
    cross_check: list[str],
    threshold: float,
    fill_gaps: bool,
) -> None:
    from decimal import Decimal

    from app.db import get_sessionmaker
    from app.services.quality_check import QualityCheckService, render_gap_fill

    async with get_sessionmaker()() as session:
        service = QualityCheckService(session)
        report = await service.check(
            exchange,
            symbols,
            intervals,
            cross_check_exchanges=cross_check,
            divergence_threshold=Decimal(str(threshold)),
        )
        typer.echo(report.render())

        if fill_gaps:
            adapter = _make_adapter(exchange)
            try:
                results = [
                    result
                    for symbol in symbols
                    for iv in intervals
                    if (result := await service.fill_gaps(adapter, symbol, iv)) is not None
                ]
            finally:
                await adapter.close()
            typer.echo("")
            typer.echo(render_gap_fill(results))


@cli.command()
def collect(
    exchange: str = typer.Option("gateio", help="交易所: gateio | binance"),
    symbol: list[str] = typer.Option(  # noqa: B008 — Typer 的参数声明方式
        ..., "--symbol", "-s", help="规范化符号,可重复"
    ),
    interval: str = typer.Option("1m", help="K 线周期"),
    seconds: int = typer.Option(60, help="运行时长(秒);0 表示一直跑"),
    store: bool = typer.Option(True, help="把已收盘 K 线落库"),
    health_check: bool = typer.Option(
        False,
        "--health-check",
        help="不采集,只检查行情流是否新鲜;健康退出 0,否则退出 1(供容器健康检查用)",
    ),
) -> None:
    """启动实时行情采集:成交 / 标记价 / K线 → Redis + 数据库。

    断线自动重连,并回补断线期间缺失的 K 线。

    **`--health-check` 存在的理由见 `app/services/collector_health.py`**:
    `restart: unless-stopped` 只管进程退出,管不了"进程活着但流断了"——
    而后者正是实测见过的症状(行情页最新价整列是 `—`,采集进程 Up)。
    """
    if health_check:
        raise typer.Exit(0 if asyncio.run(_check_feed(exchange, list(symbol))) else 1)
    asyncio.run(_run_collect(exchange, list(symbol), interval, seconds, store))


@cli.command()
def worker_health() -> None:
    """检查 arq worker 是否还在消费队列;健康退出 0,否则退出 1。

    **给 `docker-compose.yml` 的 worker 服务用。** 它和 backend 共用镜像,
    而镜像里的 `HEALTHCHECK` 是给 API 写的(打 HTTP),worker 不监听 HTTP,
    于是那条检查从构造上就永远失败——详见 `app/services/worker_health.py`。
    """
    raise typer.Exit(0 if asyncio.run(_check_worker()) else 1)


async def _check_worker() -> bool:
    import redis.asyncio as aioredis

    from app.config import get_settings
    from app.services.worker_health import worker_is_alive

    redis: aioredis.Redis = aioredis.from_url(get_settings().redis_url)  # type: ignore[no-untyped-call]
    try:
        return await worker_is_alive(redis)
    finally:
        await redis.aclose()


async def _check_feed(exchange: str, symbols: list[str]) -> bool:
    import redis.asyncio as aioredis

    from app.config import get_settings
    from app.services.collector_health import feed_is_fresh

    redis: aioredis.Redis = aioredis.from_url(get_settings().redis_url)  # type: ignore[no-untyped-call]
    try:
        return await feed_is_fresh(redis, exchange, symbols)
    finally:
        await redis.aclose()


async def _run_collect(
    exchange: str, symbols: list[str], interval: str, seconds: int, store: bool
) -> None:
    import redis.asyncio as aioredis

    from app.config import get_settings
    from app.db import get_sessionmaker
    from app.repositories.instrument import InstrumentRepository
    from app.repositories.market_data import MarketDataRepository
    from app.services.realtime import RealtimeCollector, StreamWatchdogTrippedError

    watchdog_tripped = False
    adapter = _make_adapter(exchange)
    # redis-py 的 from_url 未标注类型;显式收窄一次,避免污染调用方。
    redis: aioredis.Redis = aioredis.from_url(get_settings().redis_url)  # type: ignore[no-untyped-call]
    session_factory = get_sessionmaker()

    try:
        instruments = await adapter.fetch_instruments()
        wanted = [i for i in instruments if i.symbol in symbols]
        missing = set(symbols) - {i.symbol for i in wanted}
        if missing:
            raise typer.BadParameter(f"{exchange} 上不存在这些合约: {', '.join(sorted(missing))}")

        async with session_factory() as session:
            instrument_repo = InstrumentRepository(session)
            ids = await instrument_repo.upsert_many(wanted)
            await session.commit()
            # **从库里读出每个合约最后一根已落库的线,传给采集器当起点。**
            # 不传的话新进程从零开始,补不上自己启动之前的洞——而看门狗
            # 上线之后,重启会变成常态而不是意外。
            last_bars: dict[str, datetime] = {}
            if store:
                by_instrument = await instrument_repo.last_bar_times(
                    list(ids.values()), interval
                )
                last_bars = {
                    symbol: by_instrument[instrument_id]
                    for symbol, instrument_id in ids.items()
                    if instrument_id in by_instrument
                }

        async with session_factory() as session:
            collector = RealtimeCollector(
                adapter,
                redis,
                symbols,
                interval=interval,
                market_data=MarketDataRepository(session) if store else None,
                instrument_ids=ids,
                last_stored_bars=last_bars,
            )
            stop = asyncio.Event()
            task = asyncio.create_task(collector.run(stop))
            typer.echo(f"采集中: {exchange} {', '.join(symbols)} ({interval})…")
            if seconds > 0:
                await asyncio.sleep(seconds)
                stop.set()
            try:
                await task
            except StreamWatchdogTrippedError as exc:
                # **非零退出是这条路径的全部意义。** 容器的 `restart` 策略只对
                # 进程退出生效,不会因为 unhealthy 重启;看门狗判定一条流已经
                # 救不回来时,必须让进程真的死掉,重启才会发生。
                # 统计照常打印——它是这次故障的现场。
                typer.echo(f"\n❌ {exc}", err=True)
                watchdog_tripped = True

        stats = collector.stats
        typer.echo("")
        typer.echo(f"成交   : {stats.trades.messages:>6} 条  重连 {stats.trades.reconnects}")
        typer.echo(f"标记价 : {stats.mark_prices.messages:>6} 条  重连 {stats.mark_prices.reconnects}")
        typer.echo(f"K线    : {stats.klines.messages:>6} 条  重连 {stats.klines.reconnects}")
        typer.echo(f"缺口回补: {stats.gap_bars_backfilled} 根")
        for error in stats.gap_backfill_errors:
            typer.echo(f"  ⚠️ 回补失败: {error}")
        if watchdog_tripped:
            raise typer.Exit(1)
    finally:
        await adapter.close()
        await redis.aclose()


def _make_adapter(exchange: str) -> "ExchangeAdapter":
    from app.exchanges.binance import BinanceAdapter
    from app.exchanges.bybit import BybitAdapter
    from app.exchanges.gateio import GateioAdapter
    from app.exchanges.okx import OkxAdapter

    adapters = {
        "gateio": GateioAdapter,
        "binance": BinanceAdapter,
        "okx": OkxAdapter,
        "bybit": BybitAdapter,
    }
    if exchange not in adapters:
        raise typer.BadParameter(f"未知交易所 {exchange!r},可选: {', '.join(adapters)}")
    return adapters[exchange]()


if __name__ == "__main__":
    cli()
