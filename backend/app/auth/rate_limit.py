"""登录/注册接口的简单限流(代码审查发现:两个接口原来完全没有限流,
配合 bcrypt 比对本身的耗时,给了脚本化撞库/密码喷洒可乘之机)。

**固定窗口计数器,不是滑动窗口/漏桶。** 对"挡住脚本化批量尝试"这个目标
来说足够了——真正要防的是"1 秒内打几千次请求"这类粗暴攻击,不是精确到
毫秒的速率整形。Redis 已经是这个项目的既有依赖,`INCR` + `EXPIRE` 两条
命令换来的简单性值得这个不完全精确的代价(窗口边界上理论允许的峰值是
`2 × max_attempts`,可接受)。
"""

from fastapi import HTTPException
from redis.asyncio import Redis


async def enforce_rate_limit(
    redis: Redis, key: str, *, max_attempts: int, window_seconds: int
) -> None:
    """`key` 已经打过命名空间(如 `auth:login:<ip>`)。超过 `max_attempts`
    时抛 429,不做静默降级——限流失效应当让调用方知道,而不是假装通过。
    """
    full_key = f"ratelimit:{key}"
    count = await redis.incr(full_key)
    if count == 1:
        # 只有这一次请求真正创建了计数器,才需要给它设过期时间——后续
        # 请求复用同一个计数器,重复 EXPIRE 会不断把窗口往后推,等于窗口
        # 永远不关闭。
        await redis.expire(full_key, window_seconds)
    if count > max_attempts:
        raise HTTPException(status_code=429, detail="请求过于频繁,请稍后再试")
