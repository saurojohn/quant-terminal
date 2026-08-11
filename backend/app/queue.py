"""arq 队列客户端(Task 21)。

API 进程用它把回测任务入队;真正执行在 `app.worker.run_backtest`,由
`uv run arq app.worker.WorkerSettings` 起的独立进程消费。拆成单独模块,
是因为 API 进程不需要连带 import `app.worker` 里那些只有执行阶段才用得到
的回测组装逻辑。
"""

import asyncio

from arq import create_pool
from arq.connections import ArqRedis, RedisSettings

from app.config import get_settings

_pool: ArqRedis | None = None
_pool_lock = asyncio.Lock()


async def get_arq_pool() -> ArqRedis:
    """懒加载的单例连接池。`asyncio.Lock` 防止并发请求各自建一个连接池——
    `functools.lru_cache` 用不了,因为 `create_pool` 是协程。
    """
    global _pool
    if _pool is not None:
        return _pool
    async with _pool_lock:
        if _pool is None:
            settings = get_settings()
            _pool = await create_pool(
                RedisSettings(host=settings.redis_host, port=settings.redis_port)
            )
    return _pool
