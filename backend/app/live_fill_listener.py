"""实盘成交实时监听服务(实盘 Phase 3)。

启动:
    uv run python -m app.live_fill_listener

**这是一个常驻进程,不是 arq 任务。** WebSocket 订阅需要一个长期存活的
连接,`app/worker.py` 的 cron 模型(每次调用都是全新进程状态、跑完就退出)
天生不适合承载它——这正是 `app/services/paper_driver.py::PaperTradingDriver`
的教训:那个驱动实现完整、测试也过,但全项目找不到任何地方真正把它跑
起来过,模拟盘资金费因此在生产环境里从未结算过(`app/worker.py::
_sweep_funding` 的文档字符串有完整背景)。这次不能重蹈覆辙——`docker-
compose.yml` 必须把这个模块声明成一个独立的、`restart: unless-stopped`
的服务,不能指望"以后有空了手动跑一下"。

**架构:每个实盘账户一条独立的订阅生命周期,互不影响。** 一个账户的
WebSocket 断线重连不应该打断另一个账户的监听;一个账户凭据失效不应该
让整个进程退出。顶层每隔 `ACCOUNT_REFRESH_INTERVAL_SECONDS` 重新扫一遍
`exchange_credentials` 表,为新建的实盘账户补上监听、为被删除的账户
收掉订阅——不需要重启这个进程就能感知账户增减。

**这条路径只负责"尽快把交易所的真实状态同步回本地",不是唯一真相来源。**
WebSocket 连接会断,断线期间的事件会丢——`app/worker.py::
sweep_live_reconciliation` 是断线时的安全网,定期用 REST 补一遍
`fetch_order_by_client_id`/`fetch_my_trades`。两条路径共用
`app/repositories/trading.py::record_live_fill`(靠 `exchange_fill_id`
唯一约束幂等去重),互相观测到同一笔成交是预期行为,不是 bug。
"""

import asyncio
import contextlib
import logging
import signal
import sys
from collections.abc import Callable

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.db import get_sessionmaker
from app.exchanges.base import ExchangeFill, ExchangeOrderAck, LiveExchangeAdapter
from app.models.account import Account as AccountRow
from app.models.account import ExchangeCredential as ExchangeCredentialRow
from app.observability import metrics
from app.observability.logging import configure_logging
from app.redis_client import get_redis
from app.repositories.trading import TradingRepository
from app.services.live_adapter_factory import build_authenticated_adapter
from app.services.live_health import (
    WS_HEARTBEAT_REFRESH_SECONDS,
    clear_ws_subscription,
    mark_ws_subscription_alive,
    ws_subscription_is_alive,
)

logger = logging.getLogger(__name__)

ACCOUNT_REFRESH_INTERVAL_SECONDS = 60.0
"""多久重新扫一遍全系统的实盘账户列表。新建实盘账户不需要重启这个进程
就能被监听到,不需要比这更短——比起"立刻生效",这里更看重不给数据库
添不必要的轮询压力。"""

RECONNECT_BACKOFF_SECONDS = 5.0
"""单个账户的订阅任务异常退出后,多久重新订阅一次。固定退避而非指数——
这是常驻服务不是一次性重试,没有"放弃"这个概念,固定间隔足够简单,也
不会让一个持续报错的账户长时间完全失联。"""


class AccountListener:
    """一个实盘账户的 `watch_orders` + `watch_my_trades` 订阅循环。

    两条订阅各自的推送节奏不同(有订单更新不代表有成交,反之亦然),因此
    分别起一个任务并发跑,而不是试图合并成一条流。任一条异常退出都会让
    `run()` 整体退出并向上抛,由调用方(`_supervise_account`)决定要不要
    重连——不能让一条订阅静默死掉、另一条还在正常推送,看起来"监听正常"
    实际上只覆盖了一半。
    """

    def __init__(self, account_id: int, adapter: LiveExchangeAdapter) -> None:
        self.account_id = account_id
        self.adapter = adapter

    async def run(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        orders_task = asyncio.create_task(self._watch_orders(session_factory))
        trades_task = asyncio.create_task(self._watch_my_trades(session_factory))
        try:
            done, _pending = await asyncio.wait(
                {orders_task, trades_task}, return_when=asyncio.FIRST_EXCEPTION
            )
            for task in done:
                exc = task.exception()
                if exc is not None:
                    raise exc
        finally:
            orders_task.cancel()
            trades_task.cancel()
            for task in (orders_task, trades_task):
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def _watch_orders(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        async for ack in self.adapter.watch_orders():
            try:
                await self._handle_order_ack(session_factory, ack)
            except Exception:
                logger.exception("账户 %d 处理订单更新失败,跳过这一条", self.account_id)

    async def _watch_my_trades(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        async for fill in self.adapter.watch_my_trades():
            try:
                await self._handle_fill(session_factory, fill)
            except Exception:
                logger.exception("账户 %d 处理成交推送失败,跳过这一条", self.account_id)

    async def _handle_order_ack(
        self, session_factory: async_sessionmaker[AsyncSession], ack: ExchangeOrderAck
    ) -> None:
        async with session_factory() as session:
            repo = TradingRepository(session)
            row = await repo.find_order_by_exchange_id(self.account_id, ack.exchange_order_id)
            if row is None and ack.client_order_id is not None:
                # 覆盖 `SUBMISSION_UNKNOWN`:本地从未成功回填过
                # `exchange_order_id`,但这笔提交其实已经被交易所受理了。
                row = await repo.find_order_by_client_order_id(self.account_id, ack.client_order_id)
            if row is None:
                # 不认识的订单(比如用户直接在交易所网页/App 上下的单)——
                # 不是本系统提交的,不属于这里管辖的范围,不落库。
                return
            if row.exchange_order_id is None:
                await repo.set_order_exchange_ack(
                    row.id, exchange_order_id=ack.exchange_order_id, status=ack.status
                )
            else:
                await repo.update_order_status(row.id, ack.status)
            await session.commit()

    async def _handle_fill(
        self, session_factory: async_sessionmaker[AsyncSession], fill: ExchangeFill
    ) -> None:
        if fill.exchange_order_id is None:
            logger.warning(
                "账户 %d 收到一笔没有 order id 的成交,跳过: exchange_fill_id=%s",
                self.account_id, fill.exchange_fill_id,
            )
            return
        async with session_factory() as session:
            repo = TradingRepository(session)
            row = await repo.find_order_by_exchange_id(self.account_id, fill.exchange_order_id)
            if row is None:
                logger.warning(
                    "账户 %d 收到一笔本地找不到对应订单的成交,跳过: exchange_order_id=%s",
                    self.account_id, fill.exchange_order_id,
                )
                return
            inserted = await repo.record_live_fill(
                account_id=self.account_id, order_id=row.id, fill=fill
            )
            await session.commit()
            if inserted:
                # 只统计真正插入的——同一笔成交被 WS 和对账 cron 都观测到是
                # 预期行为(靠唯一约束去重),重复计数会让"两条路径各自贡献
                # 了多少"这个比例失真,而那个比例正是这个指标的意义所在。
                metrics.live_fills_recorded.labels(
                    account_id=str(self.account_id), source="websocket"
                ).inc()


async def _heartbeat_while_subscribed(redis: Redis, account_id: int, stop: asyncio.Event) -> None:
    """`AccountListener.run()` 运行期间与它同生共死的心跳协程(实盘 Phase 5)。

    **"和订阅任务同生共死"是这个信号唯一的语义来源。** 心跳协程由
    `_supervise_account` 在调用 `listener.run()` 前启动、在它返回/抛异常后
    立刻取消——因此"心跳键还在"精确对应"这个账户的订阅任务正在运行且还
    没出错",断线后进入重连退避的那段时间没有任何刷新,键会自然过期。

    诚实地说明这个信号的边界:它无法区分"WebSocket 连着但长时间没有新
    事件"(健康)和"连接刚建立还没握手完"(尚未真正可用)——`ccxt.pro` 的
    `watch_orders()` 在没有推送时就是一直挂起,没有任何 API 能把这两者
    分开。这个几秒钟的窗口是已知的、可接受的不精确:真正长时间的故障会
    在 `WS_HEARTBEAT_TTL_SECONDS` 内暴露,这才是这条判据要防的东西。

    心跳写入失败只记日志不向上抛——Redis 抖一下不该把一条其实正常的
    订阅连带杀掉;真正持续写不进去的话,键会过期,读取方按不健康处理,
    结果依然是安全的那一侧。
    """
    while not stop.is_set():
        try:
            await mark_ws_subscription_alive(redis, account_id)
        except Exception:
            logger.exception("账户 %d 写入 WebSocket 存活心跳失败", account_id)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=WS_HEARTBEAT_REFRESH_SECONDS)


async def _supervise_account(
    account_id: int,
    adapter: LiveExchangeAdapter,
    session_factory: async_sessionmaker[AsyncSession],
    stop: asyncio.Event,
    redis: Redis | None = None,
) -> None:
    """`AccountListener.run()` 的重连外壳——断线/异常不让这个账户的监听
    永久停摆,固定退避后重新订阅,直到进程收到停止信号。

    `redis` 非空时,订阅运行期间并发跑一个心跳协程对外上报存活(实盘
    Phase 5,见 `app/services/live_health.py`)。
    """
    listener = AccountListener(account_id, adapter)
    while not stop.is_set():
        heartbeat = (
            asyncio.create_task(_heartbeat_while_subscribed(redis, account_id, stop))
            if redis is not None
            else None
        )
        try:
            await listener.run(session_factory)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "账户 %d 的实时监听断开,%.0f 秒后重连", account_id, RECONNECT_BACKOFF_SECONDS
            )
        finally:
            # 订阅已经不在运行了,心跳必须立刻停——多报哪怕几秒的"健康"
            # 都可能让自动调仓在成交回报已经断流的情况下多下一轮单。
            if heartbeat is not None:
                heartbeat.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat
        if stop.is_set():
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=RECONNECT_BACKOFF_SECONDS)


def _default_make_live_adapter(
    account: AccountRow, credentials: ExchangeCredentialRow
) -> LiveExchangeAdapter:
    return build_authenticated_adapter(account, credentials)


async def run(
    stop: asyncio.Event,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    *,
    make_adapter: Callable[
        [AccountRow, ExchangeCredentialRow], LiveExchangeAdapter
    ] = _default_make_live_adapter,
    redis: Redis | None = None,
) -> None:
    """顶层循环:定期同步"当前应该监听哪些实盘账户",为每个账户维护一个
    受监督的订阅任务,进程退出前关闭全部适配器连接。

    `session_factory`/`make_adapter`/`redis` 均可注入(测试传接到测试库的
    fixture、传不打真实网络的假适配器工厂、传假 Redis),默认分别用真实
    单例/`build_authenticated_adapter`/`get_redis()`——与 `app/worker.py::
    _sweep_funding` 同样的注入点设计,理由相同(见其文档字符串:测试环境
    不可打真实网络/写脏开发库)。
    """
    factory = session_factory if session_factory is not None else get_sessionmaker()
    resolved_redis = redis if redis is not None else get_redis()
    supervised: dict[int, asyncio.Task[None]] = {}
    adapters: dict[int, LiveExchangeAdapter] = {}
    try:
        while not stop.is_set():
            await _sync_listeners(
                factory, supervised, adapters, stop, make_adapter, resolved_redis
            )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=ACCOUNT_REFRESH_INTERVAL_SECONDS)
    finally:
        for task in supervised.values():
            task.cancel()
        for task in supervised.values():
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for adapter in adapters.values():
            await adapter.close()
        # 进程退出前主动清掉全部心跳——不留着让它们再"健康"一分钟。
        # 这一步失败不能盖过真正的退出原因(可能正在处理别的异常),
        # 因此单独吞掉异常。
        if resolved_redis is not None:
            for account_id in supervised:
                with contextlib.suppress(Exception):
                    await clear_ws_subscription(resolved_redis, account_id)


async def _sync_listeners(
    session_factory: async_sessionmaker[AsyncSession],
    supervised: dict[int, asyncio.Task[None]],
    adapters: dict[int, LiveExchangeAdapter],
    stop: asyncio.Event,
    make_adapter: Callable[[AccountRow, ExchangeCredentialRow], LiveExchangeAdapter],
    redis: Redis | None = None,
) -> None:
    async with session_factory() as session:
        trading_repo = TradingRepository(session)
        accounts = await trading_repo.list_live_accounts_with_credentials()
        # 见 `app/worker.py::_sweep_live_reconciliation` 同一处踩过的坑:
        # 后面查凭据的每一次 `session.get()` 都可能间接触发这个 session 的
        # 状态变化,`accounts` 里还没处理到的对象留在 identity map 里就有
        # 被意外过期的风险——脱离 session,只留下已经加载好的列值。
        for account in accounts:
            session.expunge(account)
        current_ids = {account.id for account in accounts}

        # 账户被删除/凭据被撤走——收掉对应的订阅任务与适配器连接,
        # 不能让它们悬空地继续跑一个已经不该存在的订阅。`cancel()` 只是
        # 提出取消请求,不代表任务已经停止——`_supervise_account` 内部的
        # `AccountListener.run()` 仍持有这个适配器,在任务真正收到
        # `CancelledError` 并退出之前就 `close()` 掉它,任务里下一次用到
        # 适配器的地方就会踩上一个正在关闭/已关闭的连接。必须先 `cancel()`
        # 再 `await` 等它真正退出,才能安全关闭——与 `run()` 顶层 `finally`
        # 块里"先全部 cancel、再全部 await、最后才 close"是同一个顺序。
        for account_id in list(supervised):
            if account_id not in current_ids:
                task = supervised.pop(account_id)
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                await adapters.pop(account_id).close()
                if redis is not None:
                    # 这个账户已经明确不再被监听——主动清掉心跳,不让它靠
                    # TTL 再"健康"一分钟(见 `live_health.clear_ws_subscription`)。
                    with contextlib.suppress(Exception):
                        await clear_ws_subscription(redis, account_id)

        for account in accounts:
            if account.id in supervised:
                continue
            credentials = await trading_repo.get_credentials(account.id)
            if credentials is None:
                continue  # 理论上不会发生(上面的查询已经内连接过),防御性跳过
            # `make_adapter`(解密凭据)和 `fetch_instruments()`(首次网络请求)
            # 都可能因为这一个账户的原因失败(密钥被换过导致解密失败、凭据
            # 过期、网络问题)——这不能让整个同步循环连带其它账户一起失败,
            # 与模块文档字符串"一个账户凭据失效不应该让整个进程退出"的
            # 设计目标是同一条要求。`_supervise_account` 内部的重连循环处理
            # 的是"订阅建立之后"断线,这里处理的是"订阅还没建立起来"这一步
            # 本身失败,两者是不同阶段,后者原来完全没有隔离。
            adapter: LiveExchangeAdapter | None = None
            try:
                adapter = make_adapter(account, credentials)
                await adapter.fetch_instruments()  # `_to_order_ack`/`_to_exchange_fill` 换算张数要用
            except Exception:
                logger.exception("账户 %d 建立实时监听失败,这一轮跳过,下一轮再试", account.id)
                # `make_adapter` 可能已经成功构造出适配器(只是随后的
                # `fetch_instruments()` 失败)——这种半构造出来的适配器不会
                # 被放进 `adapters` 字典,如果不在这里主动关掉,它持有的
                # 网络连接就会随着每一轮同步失败而不断泄漏。
                if adapter is not None:
                    with contextlib.suppress(Exception):
                        await adapter.close()
                continue
            adapters[account.id] = adapter
            supervised[account.id] = asyncio.create_task(
                _supervise_account(account.id, adapter, session_factory, stop, redis)
            )
            logger.info(
                "账户 %d 开始实时成交监听",
                account.id,
                extra={"account_id": account.id, "event": "subscription_started"},
            )



async def health_check(
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    redis: Redis | None = None,
) -> tuple[bool, str]:
    """`docker-compose.yml` 里 `live-fill-listener` 服务健康检查的判据。

    **判据是"每个该被监听的账户都有心跳",不是"进程还在"。** `restart:
    unless-stopped` 只能处理进程退出,而这个服务最危险的失效模式恰恰是
    "进程活得好好的,但一个订阅都没建立起来"——实测复现过(见
    `app/services/live_health.py` 模块文档字符串)。只检查进程存活的健康
    检查在那种状态下会一路报绿,这正是要避免的。

    没有任何实盘账户时判定为健康:这时候"零个订阅"是正确状态,不是故障。
    """
    factory = session_factory if session_factory is not None else get_sessionmaker()
    resolved_redis = redis if redis is not None else get_redis()
    async with factory() as session:
        accounts = await TradingRepository(session).list_live_accounts_with_credentials()
        expected = [account.id for account in accounts]

    if not expected:
        return True, "没有配置了凭据的实盘账户,无需监听"

    missing = [
        account_id
        for account_id in expected
        if not await ws_subscription_is_alive(resolved_redis, account_id)
    ]
    if missing:
        return False, f"{len(missing)}/{len(expected)} 个实盘账户没有在上报订阅存活: {missing}"
    return True, f"{len(expected)} 个实盘账户的订阅均在上报存活"


async def _run_health_check() -> int:
    try:
        healthy, detail = await health_check()
    except Exception as exc:  # noqa: BLE001
        # 健康检查自己炸了(连不上库/Redis)同样算不健康——这个进程离开
        # 数据库和 Redis 也确实没法工作。
        print(f"健康检查执行失败: {exc}")
        return 1
    print(detail)
    return 0 if healthy else 1


async def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    logger.info("实盘成交监听服务启动")
    await run(stop)
    logger.info("实盘成交监听服务已停止")


if __name__ == "__main__":
    if "--health-check" in sys.argv:
        raise SystemExit(asyncio.run(_run_health_check()))
    asyncio.run(main())
