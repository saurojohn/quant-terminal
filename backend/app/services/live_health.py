"""实盘 WebSocket 监听服务的存活信号(实盘 Phase 5)。

**这个模块存在的唯一理由:`live_fill_listener` 进程"活着"不等于它"在干活"。**
`docker-compose.yml` 的 `restart: unless-stopped` 只在进程**退出**时重启它,
而这个进程完全可能进程还在、却一个账户的订阅都没建立起来——凭据全部解密
失败、交易所整体不可达、`_sync_listeners` 每一轮都把所有账户跳过,都是这种
状态。实测复现过:6 个账户全部建立监听失败,进程 Up,容器健康检查通过,
外部零感知。

这正是 `app/services/paper_driver.py::PaperTradingDriver` 那个教训的变体
(那次是"写完了但没人启动它",这次是"启动了但没在工作"),因此不能只靠
"进程在不在"来判断,必须让**每个账户的订阅各自**主动上报自己还活着。

**写入方**:`app/live_fill_listener.py` —— 每个账户的订阅任务运行期间,
一个与它同生共死的心跳协程按 `WS_HEARTBEAT_REFRESH_SECONDS` 刷新这个键。
订阅任务因为断线进入重连退避时,心跳协程一并停止,键就会自然过期。

**读取方**:
- `app/worker.py::_live_connection_is_healthy` —— 实盘账户自动调仓的 tick
  前置检查。这是本模块最重要的用途:**没有这个信号,实时成交同步这条
  主路径整个死掉时,自动调仓仍然会认为"连接健康"继续下真单**(旧实现只看
  `exchange_credentials.last_verified_at`,而那个字段只由 REST 对账 cron
  刷新,与 WebSocket 监听的死活完全无关)。
- `GET /health` 以及 docker-compose 对 `live-fill-listener` 服务的健康检查。

**故意"没有信号 = 不健康"(fail-closed)。** 拿不到 Redis、键不存在、
键过期,一律判定为不健康。理由:这个信号服务的是"要不要用真实资金自动
下单"这个决定,不确定时停下来的代价(少做一次调仓)远小于猜"应该没事"
的代价(在成交回报断流的情况下继续加仓)。
"""

from redis.asyncio import Redis

WS_HEARTBEAT_KEY = "live:ws:heartbeat:{account_id}"

WS_HEARTBEAT_REFRESH_SECONDS = 15.0
"""心跳刷新间隔。比 TTL 短得多,留出足够的重试余量——偶发的一次 Redis
写入失败/事件循环卡顿不该让一个其实健康的订阅被误判成死了。"""

WS_HEARTBEAT_TTL_SECONDS = 60
"""心跳键的过期时间。约等于允许连续漏掉 3 次刷新——这个宽容度是刻意的:
判定"WebSocket 断了"会直接熔断自动调仓,误判的代价是停掉一个其实正常的
账户,所以宁可慢几十秒发现,也不要因为一次网络抖动就误杀。真正长时间的
断线仍然会在一分钟内被发现,远快于 `LIVE_CONNECTION_FRESHNESS`(5 分钟)
那条基于 REST 对账的兜底判据。"""


async def mark_ws_subscription_alive(redis: Redis, account_id: int) -> None:
    """上报"这个账户的 WebSocket 订阅此刻还活着"。

    每次都重设 TTL(而不是 `INCR` 那种累加语义)——这里要表达的是"最近
    一次确认存活是什么时候",不是"确认了多少次"。
    """
    await redis.set(
        WS_HEARTBEAT_KEY.format(account_id=account_id), "1", ex=WS_HEARTBEAT_TTL_SECONDS
    )


async def ws_subscription_is_alive(redis: Redis | None, account_id: int) -> bool:
    """这个账户的 WebSocket 订阅最近是否上报过存活。

    `redis is None` 返回 `False` 而不是 `True`——见模块文档字符串的
    fail-closed 说明。Redis 本身查询失败同样按不健康处理,不吞异常做静默
    降级:这条判据的意义就是"不确定就别自动下单"。
    """
    if redis is None:
        return False
    return bool(await redis.exists(WS_HEARTBEAT_KEY.format(account_id=account_id)))


async def clear_ws_subscription(redis: Redis, account_id: int) -> None:
    """主动清掉心跳——账户被移除监听时调用,不必等 TTL 自然过期。

    等 TTL 过期在正确性上也没问题(最多多等一分钟),但"这个账户已经明确
    不再被监听了"是一个已知事实,让它继续报告健康一分钟是没必要的谎。
    """
    await redis.delete(WS_HEARTBEAT_KEY.format(account_id=account_id))
