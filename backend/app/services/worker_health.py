"""arq worker 的存活信号。

**这个模块存在是因为 worker 一直在撒谎地报"不健康"。** `worker` 服务和
`backend` 共用同一个镜像,而镜像里的 `HEALTHCHECK` 是给 API 写的
(打 `http://localhost:8000/health`);worker 跑的是 `arq`,根本不监听 HTTP,
于是它**从构造上就永远不可能通过健康检查**——`docker compose ps` 里它一直是
`unhealthy`,而它其实好好地在消费队列。

**一个永远红的健康信号比没有信号更糟。** 它会训练人忽略这一栏,而这一栏里
真正有意义的那条(`live-fill-listener` 报"14 个实盘账户全都没在上报订阅存活")
就此被埋掉。

arq 自己每隔 `health_check_interval` 会把一行统计写进 Redis 的
`<queue>:health-check`(带 TTL),内容形如
`j_complete=… j_failed=… j_ongoing=… queued=…`。**这个键存在就等于"worker
最近确实在跑循环"** —— 与采集器那条一样,判据是"它真的在干活"留下的痕迹,
不是"进程还在"。
"""

from arq.constants import default_queue_name, health_check_key_suffix
from redis.asyncio import Redis

WORKER_HEALTH_KEY = f"{default_queue_name}{health_check_key_suffix}"


async def worker_is_alive(redis: Redis) -> bool:
    """arq worker 最近是否写过健康记录。

    fail-closed:读不到 Redis、键不存在(TTL 过期即消失)一律判定为不健康,
    与 `live_health` / `collector_health` 同一条原则。
    """
    return await redis.get(WORKER_HEALTH_KEY) is not None
